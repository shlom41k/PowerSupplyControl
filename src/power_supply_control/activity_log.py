"""Asynchronous JSON Lines activity journal with opt-in daily append mode."""
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from pathlib import Path
from queue import Empty, Full, Queue
from threading import RLock, Thread
from time import monotonic
from uuid import uuid4
import json

STANDARD_INTERVAL_SECONDS = 1.0


@dataclass(frozen=True, slots=True)
class LogStatus:
    phase: str = "off"  # off, starting, running, stopping, error
    path: str = ""
    error: str = ""
    written: int = 0  # Records written in this run, not total records in the daily file.

    @property
    def accepting(self):
        return self.phase in ("starting", "running")


def _json_value(value):
    if isinstance(value, float) and not isfinite(value):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [_json_value(v) for v in value]
    if isinstance(value, dict):
        return {k: _json_value(v) for k, v in value.items()}
    return value


def daily_log_path(directory, timestamp_local):
    """Use the local date of the event, not the time at which disk I/O completes."""
    return Path(directory) / ("PowerSupplyControl_" + timestamp_local[:10].replace("-", "") + ".jsonl")


class ActivityLog:
    """One shared bounded queue and writer. No disk I/O in device workers.

    The GUI uses daily files, appending on restart and rotating by event date.
    The explicit legacy start(path) API still creates an exclusive new file
    and retains full logging for callers that rely on that behavior.
    """
    def __init__(self, capacity=8192, *, clock=None, elapsed=None):
        if capacity < 1:
            raise ValueError("Log queue capacity must be positive.")
        self._capacity = capacity
        self._lock = RLock()
        self._status = LogStatus()
        self._thread = None
        self._queue = Queue(maxsize=capacity)
        self._sequence = 0
        self._run_id = None
        self._clock = clock or (lambda: datetime.now().astimezone())
        self._elapsed = elapsed or monotonic
        self._events_only = None  # None = legacy full; True = events; False = standard
        self._last_measurements = {}

    @property
    def status(self):
        with self._lock:
            return self._status

    @property
    def alive(self):
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def _row(self, event, fields, *, now=None):
        self._sequence += 1
        return {"schema": 1, "log_id": self._run_id, "seq": self._sequence,
                "timestamp_local": (now or self._clock()).isoformat(timespec="microseconds"),
                "event": event, **fields}

    def start(self, path, *, demo=False):
        """Legacy explicit file creation (exclusive, every measurement)."""
        if not path:
            raise ValueError("Choose a log filename.")
        self._start(Path(path).absolute(), daily_directory=None, demo=demo, events_only=None)

    def start_daily(self, directory, *, demo=False, events_only=True):
        """Append to the local day's journal, creating its directory if needed."""
        if not directory:
            raise ValueError("Choose a log directory.")
        self._start(None, daily_directory=Path(directory).absolute(), demo=demo,
                    events_only=bool(events_only))

    def _start(self, path, *, daily_directory, demo, events_only):
        with self._lock:
            if self.alive:
                raise RuntimeError("Previous log is still closing.")
            self._queue = Queue(maxsize=self._capacity)
            self._sequence = 0
            self._run_id = uuid4().hex
            self._events_only = events_only
            self._last_measurements.clear()
            fields = {"demo": demo}
            if daily_directory is not None:
                fields.update(events_only=events_only,
                              measurement_interval_s=None if events_only else STANDARD_INTERVAL_SECONDS)
            begin = self._row("log_start", fields)
            if daily_directory is not None:
                path = daily_log_path(daily_directory, begin["timestamp_local"])
            self._status = LogStatus("starting", str(path))
            self._thread = Thread(target=self._write, args=(path, begin, daily_directory),
                                  name="PowerSupply-Log", daemon=False)
            self._thread.start()

    def _measurement_allowed(self, session_id, now):
        if self._events_only is True:
            return False
        if self._events_only is None:
            return True
        previous = self._last_measurements.get(session_id)
        return previous is None or now - previous >= STANDARD_INTERVAL_SECONDS

    def wants_measurement(self, session_id):
        """Cheap preliminary check, without consuming a sample slot."""
        with self._lock:
            return self._status.accepting and self._measurement_allowed(session_id, self._elapsed())

    def set_events_only(self, enabled):
        """Switch daily logging policy immediately; never change instrument polling."""
        with self._lock:
            enabled = bool(enabled)
            if self._events_only is enabled:
                return
            self._events_only = enabled
            self._last_measurements.clear()
            if self._status.accepting:
                self.emit("log_mode", events_only=enabled,
                          measurement_interval_s=None if enabled else STANDARD_INTERVAL_SECONDS)

    def emit(self, event, **fields):
        with self._lock:
            if not self._status.accepting:
                return False
            if event == "measurement":
                session_id = fields.get("session_id")
                now = self._elapsed()
                if not self._measurement_allowed(session_id, now):
                    return False  # Deliberately filtered by policy, not a write failure.
            row = self._row(event, fields)
            try:
                self._queue.put_nowait(row)
            except Full:
                self._status = LogStatus("stopping", self._status.path,
                                         "Log queue full; recording stopped. At least one event was not recorded.",
                                         self._status.written)
                return False
            if event == "measurement" and self._events_only is False:
                self._last_measurements[session_id] = now
            return True

    def stop(self):
        with self._lock:
            if self._status.accepting:
                self._status = LogStatus("stopping", self._status.path,
                                         self._status.error, self._status.written)

    def join(self, timeout=None):
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join(timeout)
        return not self.alive

    def _write(self, path, begin, daily_directory):
        written = 0
        error = ""
        current_path = path
        file = None
        try:
            def open_file(target):
                nonlocal file, current_path
                if file is not None:
                    file.close()
                    file = None
                current_path = target
                with self._lock:
                    self._status = LogStatus(self._status.phase, str(target),
                                             self._status.error, written)
                if daily_directory is not None:
                    daily_directory.mkdir(parents=True, exist_ok=True)
                    # Append, never truncate. A previous crash might have left an
                    # incomplete final row: separate it so new JSON rows are readable.
                    file = target.open("a+b")
                    if file.seek(0, 2):
                        file.seek(-1, 2)
                        if file.read(1) != b"\n":
                            file.write(b"\n")
                    file.seek(0, 2)
                else:
                    file = target.open("xb")

            def write(row):
                nonlocal written
                if daily_directory is not None:
                    target = daily_log_path(daily_directory, row["timestamp_local"])
                    if file is None or target != current_path:
                        open_file(target)
                elif file is None:
                    open_file(current_path)
                payload = json.dumps(_json_value(row), ensure_ascii=False,
                                     allow_nan=False, separators=(",", ":")) + "\n"
                file.write(payload.encode("utf-8"))
                written += 1

            write(begin)
            file.flush()
            last_flush = monotonic()
            with self._lock:
                if self._status.phase == "starting":
                    self._status = LogStatus("running", str(current_path), written=written)
            while True:
                try:
                    row = self._queue.get(timeout=.1)
                except Empty:
                    with self._lock:
                        if not self._queue.empty():
                            continue
                        if not self._status.accepting:
                            error = self._status.error
                            end = self._row("log_end", {"complete": not error, "error": error or None})
                            break
                        if daily_directory is None:
                            row = None
                        else:
                            now = self._clock()
                            target = daily_log_path(daily_directory, now.isoformat())
                            # Even an idle Events-only journal rotates at local midnight.
                            row = (self._row("log_rollover", {}, now=now)
                                   if target != current_path else None)
                if row is not None:
                    write(row)
                if monotonic() - last_flush >= .5:
                    file.flush()
                    last_flush = monotonic()
                    with self._lock:
                        self._status = LogStatus(self._status.phase, str(current_path),
                                                 self._status.error, written)
            write(end)
            file.flush()
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        finally:
            if file is not None:
                try:
                    file.close()
                except Exception as exc:
                    if not error:
                        error = f"{type(exc).__name__}: {exc}"
            with self._lock:
                # Clear unwritten entries after failure; never carry them to a new run.
                self._queue = Queue(maxsize=self._capacity)
                self._status = LogStatus("error" if error else "off", str(current_path), error, written)
