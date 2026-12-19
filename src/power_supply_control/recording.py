"""Independent in-memory graph capture; no Qt/numpy or instrument I/O dependency."""
from array import array
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import csv
from math import isfinite
from pathlib import Path
from threading import RLock

COLUMNS = 5  # UTC epoch seconds, V, A, W, segment
CSV_COLUMNS = ("port", "model", "segment", "timestamp_local",
               "voltage_v", "current_a", "power_w")
GAP_SECONDS = 5.0
BLOCK_ROWS = 4096


@dataclass(frozen=True, slots=True)
class RecordingEvent:
    id: int
    timestamp: float
    reason: str
    sample: tuple[float, float, float, float] | None = None  # ts, V, A, W
    off_verified: bool | None = None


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

    def _tail(self):
        return RecordingBlock(self._values.tobytes(), len(self._values)//COLUMNS,
                              self._tail_first, self._tail_last)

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
        """Record detection only while RUN. No substitute for a missing measured sample."""
        with self._guard:
            if not self._running:
                return None
            self._event_id += 1
            event = RecordingEvent(self._event_id, timestamp, reason, sample)
            self._events.append(event)
            self._revision += 1
            return event.id

    def confirm_event(self, event_id, *, off_verified):
        if event_id is None:
            return
        with self._guard:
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


def export_csv(snapshot: RecordingSnapshot | RecordingView, path: str | Path, *, model: str, port: str):
    """Export ALL recorded points in acquisition order; events intentionally excluded."""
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
            writer.writerow((port, model, int(segment), local.isoformat(timespec="microseconds"),
                             repr(voltage), repr(current), repr(power)))
