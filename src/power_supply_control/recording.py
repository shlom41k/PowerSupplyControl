"""Independent, in-memory graph capture; no Qt/numpy or instrument I/O dependency."""
from array import array
from dataclasses import dataclass
from datetime import datetime, timezone
import csv
from math import isfinite
from pathlib import Path
from threading import RLock

# Native doubles are used only for transient in-process snapshots, never on disk.
COLUMNS = 5  # UTC epoch seconds, V, A, W, segment id
CSV_COLUMNS = ("timestamp_local", "timestamp_utc", "voltage_v", "current_a",
               "power_w", "segment", "model", "port")
GAP_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class RecordingSnapshot:
    revision: int
    running: bool
    count: int
    data: bytes

    def rows(self):
        values = array("d")
        values.frombytes(self.data)
        return (tuple(values[i:i+COLUMNS]) for i in range(0, len(values), COLUMNS))


class Recording:
    """Capture verified observations in acquisition order, not GUI poll order.

    Short synchronized memory operations only. START/STOP/CLEAR never issue SCPI
    commands. All data is retained until explicit clear or process termination.
    """
    def __init__(self, *, gap_seconds=GAP_SECONDS):
        self._guard = RLock()
        self._values = array("d")
        self._running = False
        self._revision = 0
        self._segment = 0
        self._gap_seconds = gap_seconds
        self._last_timestamp = None

    def status(self):
        with self._guard:
            return self._running, len(self._values)//COLUMNS, self._revision

    def start(self):
        with self._guard:
            if not self._running:
                self._running = True
                self._segment += 1
                self._last_timestamp = None
                self._revision += 1

    def stop(self):
        with self._guard:
            if self._running:
                self._running = False
                self._revision += 1

    def clear(self):
        with self._guard:
            self._values = array("d")
            self._segment = 1 if self._running else 0
            self._last_timestamp = None
            self._revision += 1

    def append(self, timestamp, voltage, current):
        with self._guard:
            if not self._running:
                return
            power = voltage * current
            if not all(isfinite(n) for n in (timestamp, voltage, current, power)):
                return
            if self._last_timestamp is not None and (
                timestamp <= self._last_timestamp or timestamp-self._last_timestamp > self._gap_seconds
            ):
                self._segment += 1
            self._values.extend((timestamp, voltage, current, power, float(self._segment)))
            self._last_timestamp = timestamp
            self._revision += 1

    def snapshot(self, *, since=None) -> RecordingSnapshot | None:
        with self._guard:
            if since == self._revision:
                return None
            return RecordingSnapshot(self._revision, self._running,
                                     len(self._values)//COLUMNS, self._values.tobytes())


def export_csv(snapshot: RecordingSnapshot, path: str | Path, *, model: str, port: str):
    """Export every recorded sample, including hidden channels/time ranges, in acquisition order."""
    if snapshot.running:
        raise ValueError("Stop the recording before exporting.")
    if not snapshot.count:
        raise ValueError("There are no recorded points.")
    with Path(path).open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file, delimiter=";")
        writer.writerow(CSV_COLUMNS)
        for ts, voltage, current, power, segment in snapshot.rows():
            utc = datetime.fromtimestamp(ts, timezone.utc)
            local = utc.astimezone()
            writer.writerow((local.isoformat(timespec="microseconds"), utc.isoformat(timespec="microseconds"),
                             repr(voltage), repr(current), repr(power), int(segment), model, port))
