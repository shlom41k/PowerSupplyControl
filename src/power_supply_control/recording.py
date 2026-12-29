"""Independent in-memory graph capture; no Qt/numpy or instrument I/O dependency."""
from array import array
from dataclasses import dataclass, replace
import csv
from math import isfinite
from pathlib import Path
from threading import RLock
from .csv_io import atomic_csv, local_timestamp

COLUMNS = 5  # UTC epoch seconds, V, A, W, segment
CSV_COLUMNS = ("port", "model", "segment", "timestamp_local",
               "voltage_v", "current_a", "power_w")
EVENT_CSV_COLUMNS = CSV_COLUMNS + ("event_kind", "event_label")
PROTECTION_CSV_COLUMNS = EVENT_CSV_COLUMNS + ("event_sample_timestamp_local", "event_off_verified")
ANNOTATED_CSV_COLUMNS = PROTECTION_CSV_COLUMNS + ("marker_signal",)
GAP_SECONDS = 5.0
BLOCK_ROWS = 4096


@dataclass(frozen=True, slots=True)
class RecordingEvent:
    id: int
    timestamp: float
    reason: str
    sample: tuple[float, float, float, float] | None = None  # ts, V, A, W
    off_verified: bool | None = None
    kind: str = "protection"


def marker_caption(event: RecordingEvent) -> str | None:
    """Compact graph captions. Legacy nonessential sequence events stay hidden."""
    if event.kind == "sequence":
        text = event.reason.partition(" · ")[2] or event.reason
        if text.startswith("FAILED"):
            return "OFF?" if text.startswith("FAILED · OFF NOT VERIFIED") else "FAULT"
        if text.endswith("OUTPUT ON confirmed"):
            return "ON"
        if text.endswith("OUTPUT OFF confirmed") or text == "STOPPED · all OFF confirmed":
            return "OFF"
        return None
    if event.kind != "protection":
        return None
    reason = event.reason.upper()
    codes = {
        "OVERVOLTAGE_PROTECTION": "OVP", "OVERCURRENT_PROTECTION": "OCP",
        "CC TIMEOUT": "CC", "OVERTEMPERATURE": "OTP", "UNREGULATED": "UNR",
        "COMMUNICATION / VERIFICATION FAILURE": "COMM", "AC_FAIL": "AC FAIL",
        "INHIBIT": "INHIBIT",
    }
    matches = {code for key, code in codes.items() if key in reason}
    if not matches and reason in ("OVP", "OCP", "CC", "OPP", "OTP", "LVP", "REP", "UNR"):
        return reason
    return next(iter(matches)) if len(matches) == 1 else "FAULT"


def graph_events(events):
    return tuple(event for event in events if marker_caption(event) is not None)


def marker_label_ids(events, lo, hi, width, *, spacing_px=76):
    """Choose non-overlapping short captions; faults have priority.

    The markers themselves remain at exact timestamps. Zooming changes the
    label selection only, so detail returns without losing stored events.
    """
    if hi <= lo or width <= 0:
        return frozenset()
    distance = (hi - lo) * spacing_px / width
    candidates = [(e, marker_caption(e)) for e in events if lo <= e.timestamp <= hi]
    candidates = [(e, caption) for e, caption in candidates if caption is not None]
    candidates.sort(key=lambda item: (item[1] in ("ON", "OFF"), item[0].timestamp))
    chosen = []
    ids = set()
    for event, _ in candidates:
        if all(abs(event.timestamp - other) >= distance for other in chosen):
            chosen.append(event.timestamp)
            ids.add(event.id)
    return frozenset(ids)


@dataclass(frozen=True, slots=True, eq=False)
class RecordingBlock:
    """Immutable, identity-keyed chunk; views share sealed chunks without copies."""
    data: bytes
    count: int
    first: float
    last: float


@dataclass(frozen=True, slots=True)
class RecordingView:
    revision: int
    running: bool
    count: int
    blocks: tuple[RecordingBlock, ...]
    first: float | None
    last: float | None
    events: tuple[RecordingEvent, ...]

    def rows(self):
        for block in self.blocks:
            yield from _rows(block.data)


def _rows(data):
    values = memoryview(data).cast("d")
    for i in range(0, len(values), COLUMNS):
        yield tuple(values[i:i+COLUMNS])


@dataclass(frozen=True, slots=True)
class RecordingSnapshot:
    revision: int
    running: bool
    count: int
    data: bytes
    events: tuple[RecordingEvent, ...] = ()

    def rows(self):
        return _rows(self.data)


class Recording:
    """Retain every original point; seal bounded mutable tails into immutable blocks.

    Only the tail is copied on a live view. Explicit full snapshots and CSV exports
    operate on immutable references after releasing the acquisition lock.
    """
    def __init__(self, *, gap_seconds=GAP_SECONDS):
        self._guard = RLock()
        self._blocks = []
        self._values = array("d")
        self._tail_first = self._tail_last = None
        self._first = self._last = None
        self._count = 0
        self._running = False
        self._revision = 0
        self._segment = 0
        self._gap_seconds = gap_seconds
        self._last_timestamp = None
        self._events = []
        self._event_id = 0
        self._generation = 0  # changes on each new RUN, not on CLEAR
        self._run_trace = None
        self._run_since = None
        self._run_event_ids = {}

    def attach_run_trace(self, since):
        """Mirror existing acquisition into a run-local recording (no I/O)."""
        with self._guard:
            if self._run_trace is not None:
                raise RuntimeError("A sequence trace is already attached.")
            trace = Recording(gap_seconds=self._gap_seconds)
            trace.start()
            self._run_trace = trace
            self._run_since = since
            self._run_event_ids = {}
            return trace

    def detach_run_trace(self, trace):
        with self._guard:
            if trace is self._run_trace:
                self._run_trace = self._run_since = None
                self._run_event_ids.clear()
                trace.stop()

    def status(self):
        with self._guard:
            return self._running, self._count, self._revision

    def event_count(self):
        with self._guard:
            return len(self._events)

    def bounds(self):
        with self._guard:
            return self._first, self._last

    def start(self):
        with self._guard:
            if not self._running:
                self._running = True
                self._generation += 1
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
            self._blocks.clear()
            self._values = array("d")
            self._tail_first = self._tail_last = self._first = self._last = None
            self._count = 0
            self._events.clear()
            self._segment = 1 if self._running else 0
            self._last_timestamp = None
            self._revision += 1

    def begin_sequence_capture(self, *, auto_start):
        """Atomically attach to an existing capture or start a new segment.

        Return generation/ownership; a subsequent manual STOP/RUN is a new
        generation and must never be stopped by the old sequence.
        """
        with self._guard:
            owned = not self._running and auto_start
            if owned:
                self.start()
            return (self._generation, owned) if self._running else None

    def sequence_marker(self, generation, timestamp, label, *, terminal=False):
        with self._guard:
            if generation != self._generation or (not self._running and not terminal):
                return
            self._event_id += 1
            self._events.append(RecordingEvent(self._event_id, timestamp, label, kind="sequence"))
            self._revision += 1

    def stop_sequence_capture(self, generation):
        with self._guard:
            if generation == self._generation:
                self.stop()

    def _tail(self):
        return RecordingBlock(self._values.tobytes(), len(self._values)//COLUMNS,
                              self._tail_first, self._tail_last)

    def append(self, timestamp, voltage, current):
        with self._guard:
            if self._run_trace is not None and timestamp >= self._run_since:
                self._run_trace.append(timestamp, voltage, current)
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
            self._first = timestamp if self._first is None else min(self._first, timestamp)
            self._last = timestamp if self._last is None else max(self._last, timestamp)
            self._tail_first = timestamp if self._tail_first is None else min(self._tail_first, timestamp)
            self._tail_last = timestamp if self._tail_last is None else max(self._tail_last, timestamp)
            self._count += 1
            if len(self._values) >= BLOCK_ROWS*COLUMNS:
                self._blocks.append(self._tail())
                self._values = array("d")
                self._tail_first = self._tail_last = None
            self._revision += 1

    def add_event(self, timestamp, reason, *, sample=None):
        """Record detection during local RUN or a sequence trace; never invent samples."""
        with self._guard:
            mirror = self._run_trace is not None and timestamp >= self._run_since
            if not self._running and not mirror:
                return None
            self._event_id += 1
            event = RecordingEvent(self._event_id, timestamp, reason, sample)
            if self._running:
                self._events.append(event)
                self._revision += 1
            if mirror:
                self._run_event_ids[event.id] = self._run_trace.add_event(timestamp, reason, sample=sample)
            return event.id

    def confirm_event(self, event_id, *, off_verified):
        if event_id is None:
            return
        with self._guard:
            if self._run_trace is not None and event_id in self._run_event_ids:
                self._run_trace.confirm_event(self._run_event_ids[event_id], off_verified=off_verified)
            for i, event in enumerate(self._events):
                if event.id == event_id:
                    if event.off_verified is not bool(off_verified):
                        self._events[i] = replace(event, off_verified=bool(off_verified))
                        self._revision += 1
                    break

    def view(self, *, since=None, bounds=None, last_seconds=None, all_if_small=0):
        """Share relevant blocks; metadata always describes the whole recording."""
        with self._guard:
            if since == self._revision:
                return None
            if last_seconds is not None:
                last = self._last
                if self._events:
                    latest_event = max(e.timestamp for e in self._events)
                    last = latest_event if last is None else max(last, latest_event)
                if last is not None:
                    bounds = (last-last_seconds, last)
            if self._count <= all_if_small:
                bounds = None
            blocks = tuple(b for b in self._blocks
                           if bounds is None or b.last >= bounds[0] and b.first <= bounds[1])
            if self._values and (bounds is None or
                    self._tail_last >= bounds[0] and self._tail_first <= bounds[1]):
                blocks += (self._tail(),)
            return RecordingView(self._revision, self._running, self._count, blocks,
                                 self._first, self._last, tuple(self._events))

    def snapshot(self, *, since=None) -> RecordingSnapshot | None:
        view = self.view(since=since)
        if view is None:
            return None
        return RecordingSnapshot(view.revision, view.running, view.count,
                                 b"".join(b.data for b in view.blocks), view.events)


def export_csv(snapshot: RecordingSnapshot | RecordingView, path: str | Path, *, model: str,
               port: str, user_markers=()):
    """Export original samples and events; use the extended header only for annotations."""
    if snapshot.running:
        raise ValueError("Stop the recording before exporting.")
    annotations = tuple(user_markers)
    markers = graph_events(snapshot.events)
    with_protection = bool(annotations) or any(e.kind == "protection" for e in markers)
    columns = (ANNOTATED_CSV_COLUMNS if annotations else PROTECTION_CSV_COLUMNS if with_protection
               else EVENT_CSV_COLUMNS if markers else CSV_COLUMNS)
    if not snapshot.count and not markers:
        raise ValueError("There are no recorded points.")
    missing = {(m.point.timestamp, m.point.voltage, m.point.current, m.point.power) for m in annotations}
    with atomic_csv(path) as file:
        writer = csv.writer(file, delimiter=";")
        writer.writerow(columns)
        for ts, voltage, current, power, segment in snapshot.rows():
            missing.discard((ts, voltage, current, power))
            row = (port, model, int(segment), local_timestamp(ts),
                   repr(voltage), repr(current), repr(power))
            writer.writerow(row + ("",) * (len(columns) - len(CSV_COLUMNS)))
        if missing:
            raise ValueError("User marker does not reference an original recorded sample.")
        for event in markers:
            measurements = ("", "", "")
            sample_time = ""
            if event.sample is not None:
                ts, *values = event.sample
                sample_time = local_timestamp(ts)
                measurements = tuple(map(repr, values))
            row = (port, model, "", local_timestamp(event.timestamp),
                   *measurements, event.kind, event.reason)
            if with_protection:
                verified = "" if event.off_verified is None else "1" if event.off_verified else "0"
                row += (sample_time, verified)
            if annotations:
                row += ("",)
            writer.writerow(row)
        for marker in annotations:
            point = marker.point
            writer.writerow((port, model, "", local_timestamp(point.timestamp),
                             repr(point.voltage), repr(point.current), repr(point.power),
                             "user", marker.caption, "", "", marker.channel))
