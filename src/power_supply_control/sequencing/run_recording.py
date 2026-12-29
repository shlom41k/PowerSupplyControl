"""Run-local measured data, source identities and compact events, without Qt."""
from dataclasses import dataclass
from threading import RLock

from ..recording import COLUMNS, Recording, RecordingView, marker_caption
from ..offline_analysis import CursorPoint, UserMarker


@dataclass(frozen=True, slots=True)
class RunSeries:
    instrument: str
    channel: str | None
    title: str
    port: str
    model: str
    color_index: int
    channel_index: int
    recording: Recording

    @property
    def key(self):
        return self.instrument, self.channel


@dataclass(frozen=True, slots=True)
class RunMarker:
    key: tuple
    timestamp: float
    instrument: str | None
    channel: str | None
    caption: str
    detail: str

    @property
    def fault(self):
        return self.caption not in ("ON", "OFF")


@dataclass(frozen=True, slots=True)
class RunState:
    run_id: str
    started_at: float | None
    finished_at: float | None
    phase: str
    series: tuple[RunSeries, ...]
    markers: tuple[RunMarker, ...]


@dataclass(frozen=True, slots=True)
class ArchivedSeries:
    instrument: str
    channel: str | None
    title: str
    port: str
    model: str
    color_index: int
    channel_index: int
    view: RecordingView

    @property
    def key(self):
        return self.instrument, self.channel


@dataclass(frozen=True, slots=True)
class SequenceArchive:
    run_id: str
    name: str
    started_at: float
    finished_at: float
    phase: str
    series: tuple[ArchivedSeries, ...]
    markers: tuple[RunMarker, ...]

    @property
    def count(self):
        return sum(s.view.count for s in self.series)

    @property
    def bounds(self):
        first = min([self.started_at, self.finished_at] + [s.view.first for s in self.series if s.view.first is not None]
                    + [m.timestamp for m in self.markers])
        last = max([self.started_at, self.finished_at] + [s.view.last for s in self.series if s.view.last is not None]
                   + [m.timestamp for m in self.markers])
        return first, last


@dataclass(frozen=True, slots=True)
class SequenceAnnotation:
    source: tuple[str, str | None]
    marker: UserMarker


def nearest_sample(view, timestamp, lo, hi):
    """Return an exact original sample, independent of displayed envelopes."""
    best, distance = None, float("inf")
    for block in view.blocks:
        if block.last < lo or block.first > hi:
            continue
        if max(block.first-timestamp, timestamp-block.last, 0) > distance:
            continue
        values = memoryview(block.data).cast("d")
        for i in range(0, len(values), COLUMNS):
            stamp = values[i]
            if lo <= stamp <= hi and abs(stamp-timestamp) < distance:
                best = CursorPoint(*values[i:i+4])
                distance = abs(stamp-timestamp)
    return best


class SequenceRunRecording:
    """Retain exact samples and event timestamps for this run, not earlier graphs."""
    def __init__(self, run_id, sessions, name):
        self.run_id = run_id
        self._sessions = tuple(sessions)
        self._name = name
        self._lock = RLock()
        self._start = self._end = None
        self._phase = "PREPARING"
        self._series = ()
        self._markers = []
        self._attached = []

    def start(self, epoch):
        with self._lock:
            series = []
            try:
                for index, owner in enumerate(self._sessions):
                    for channel_index, view in enumerate(owner.channel_views or (owner,)):
                        source = view.recording
                        trace = source.attach_run_trace(epoch)
                        self._attached.append((source, trace))
                        channel = getattr(view, "channel_id", None)
                        identity = view.snapshot.identity
                        title = self._name(owner.session_id)
                        if channel is not None:
                            title += " · " + view.channel_name
                        series.append(RunSeries(owner.session_id, channel, title,
                                                owner.settings.port, identity.model if identity else "",
                                                index, channel_index, trace))
            except BaseException:
                self._detach()
                raise
            self._series = tuple(series)
            self._start, self._phase = epoch, "RUNNING"

    def _detach(self):
        for source, trace in self._attached:
            source.detach_run_trace(trace)
        self._attached.clear()

    def mark(self, epoch, instrument, caption, detail, channel=None):
        with self._lock:
            if self._start is not None and self._end is None:
                self._markers.append(RunMarker(("sequence", len(self._markers)), epoch,
                                               instrument, channel, caption, detail))

    def finish(self, epoch, phase):
        with self._lock:
            self._detach()
            self._end, self._phase = epoch, str(phase)
            # Do not retain live sessions after the run has ended.
            self._sessions = ()
            self._name = None

    def state(self):
        with self._lock:
            return RunState(self.run_id, self._start, self._end, self._phase,
                            self._series, tuple(self._markers))

    def archive(self, name):
        """Publish only a terminal run. Views retain immutable chunks, not sessions."""
        with self._lock:
            state = self.state()
            if state.started_at is None or state.finished_at is None:
                return None
            views = {s.key: s.recording.view() for s in state.series}
            series = tuple(ArchivedSeries(s.instrument, s.channel, s.title, s.port, s.model,
                                          s.color_index, s.channel_index, views[s.key])
                           for s in state.series)
            markers = combined_markers(state, views)
            # The global terminal error duplicates a specific recorded fault
            # when a protection trip has already been attributed to its source.
            if any(m.fault and m.instrument is not None for m in markers):
                markers = tuple(m for m in markers if m.instrument is not None)
            return SequenceArchive(state.run_id, name, state.started_at, state.finished_at,
                                   state.phase, series, markers)


def combined_markers(state, views):
    """One marker for a physical output; coalesce shared dual-channel faults.

    Preserve raw protection events in every series. A fault reported only by
    one channel remains attributed to that channel.
    """
    result = list(state.markers)
    groups = {}
    for series in state.series:
        view = views.get(series.key)
        if view is None:
            continue
        for event in view.events:
            caption = marker_caption(event)
            if caption is None or event.kind != "protection":
                continue
            key = (series.instrument, event.timestamp, event.reason)
            groups.setdefault(key, []).append((series, event, caption))
    for key, entries in groups.items():
        series, event, caption = entries[0]
        channels = {s.channel for s, _, _ in entries}
        channel = series.channel if len(channels) == 1 else None
        details = []
        for s, e, _ in entries:
            verification = ("OFF confirmed" if e.off_verified is True else
                            "OFF NOT VERIFIED" if e.off_verified is False else "OFF verification pending")
            detail = f"{s.title}: {e.reason} · {verification}"
            if e.sample is not None:
                _, v, i, w = e.sample
                detail += f" · {v:g} V / {i:g} A / {w:g} W"
            if detail not in details:
                details.append(detail)
        result.append(RunMarker(("protection", *key), event.timestamp,
                                series.instrument, channel, caption, "\n".join(details)))
    return tuple(sorted(result, key=lambda m: m.timestamp))


def visible_markers(markers, keys, lo, hi):
    """A shared output event is shown when any channel of its owner is visible."""
    owners = {owner for owner, _ in keys}
    return tuple(m for m in markers if lo <= m.timestamp <= hi and (
        m.instrument is None or (m.instrument in owners if m.channel is None
                                 else (m.instrument, m.channel) in keys)))


def label_keys(markers, lo, hi, width, spacing_px=80):
    """Space compact captions in screen coordinates; prefer faults."""
    if hi <= lo or width <= 0:
        return frozenset()
    distance = (hi-lo)*spacing_px/width
    selected = []
    for marker in sorted(markers, key=lambda m: (not m.fault, m.timestamp)):
        if lo <= marker.timestamp <= hi and all(
                abs(marker.timestamp-m.timestamp) >= distance for m in selected):
            selected.append(marker)
    return frozenset(m.key for m in selected)
