"""Versioned multi-source Power Sequencing archive CSV; no Qt or instrument I/O."""
from array import array
from dataclasses import dataclass
from pathlib import Path
import csv

from .csv_io import atomic_csv, local_timestamp
from .csv_recording import ImportCancelled, _epoch, _measurements
from .offline_analysis import CursorPoint, UserMarker
from .recording import BLOCK_ROWS, COLUMNS, RecordingBlock, RecordingEvent, RecordingView
from .sequencing.run_recording import ArchivedSeries, RunMarker, SequenceAnnotation, SequenceArchive

# One rectangular, semicolon-delimited table. 'source' rows keep even channels
# with zero samples. Measurement rows repeat the human-readable identity so
# external CSV/Excel processing does not have to decode a runtime UUID.
SEQUENCE_CSV_COLUMNS = (
    "record_type", "format_version", "run_id", "run_name", "run_phase",
    "started_local", "finished_local", "instrument_id", "channel", "source_name",
    "port", "model", "color_index", "channel_index", "segment", "timestamp_local",
    "voltage_v", "current_a", "power_w", "event_caption", "event_label",
    "event_sample_timestamp_local", "event_off_verified", "marker_signal",
)
VERSION = "1"
TERMINAL_PHASES = ("COMPLETED", "STOPPED", "FAILED")
VALUES = ("voltage_v", "current_a", "power_w")
IDENTITY = ("instrument_id", "channel", "source_name", "port", "model")
COMMON = ("record_type", "format_version", "run_id")


@dataclass(frozen=True, slots=True)
class CsvSequenceRecording:
    path: Path
    archive: SequenceArchive
    user_markers: tuple[SequenceAnnotation, ...] = ()


def _point_values(values):
    return dict(zip(VALUES, map(repr, values)))


def _identity(s):
    return dict(instrument_id=s.instrument, channel=s.channel or "",
                source_name=s.title, port=s.port, model=s.model)


def _verified(value):
    return "" if value is None else "1" if value else "0"


def export_sequence_csv(archive, path, *, user_markers=()):
    """Write every original point, event and annotation, regardless of UI filters."""
    if archive.phase not in TERMINAL_PHASES or not archive.series:
        raise ValueError("Only completed sequence recordings can be exported.")
    sources = {s.key: s for s in archive.series}
    if len(sources) != len(archive.series) or any(s.view.running for s in archive.series):
        raise ValueError("Invalid sequence sources.")
    annotations = tuple(user_markers)
    missing = {}
    for a in annotations:
        if a.source not in sources:
            raise ValueError("Unknown user marker source.")
        p = a.marker.point
        missing.setdefault(a.source, set()).add((p.timestamp, p.voltage, p.current, p.power))

    with atomic_csv(path) as file:
        writer = csv.DictWriter(file, fieldnames=SEQUENCE_CSV_COLUMNS, delimiter=";")
        writer.writeheader()

        def write(kind, **fields):
            writer.writerow(dict(record_type=kind, format_version=VERSION,
                                 run_id=archive.run_id, **fields))

        write("run", run_name=archive.name, run_phase=archive.phase,
              started_local=local_timestamp(archive.started_at),
              finished_local=local_timestamp(archive.finished_at))
        for s in archive.series:
            write("source", **_identity(s), color_index=s.color_index, channel_index=s.channel_index)
        for s in archive.series:
            base = _identity(s)
            targets = missing.get(s.key)
            for ts, v, i, p, segment in s.view.rows():
                if targets:
                    targets.discard((ts,v,i,p))
                write("measurement", **base, segment=int(segment), timestamp_local=local_timestamp(ts),
                      **_point_values((v,i,p)))
            for event in s.view.events:
                if event.kind != "protection":
                    raise ValueError("Unexpected event in run-local trace.")
                sample = {}
                if event.sample is not None:
                    ts,*values = event.sample
                    sample = dict(event_sample_timestamp_local=local_timestamp(ts), **_point_values(values))
                write("protection", **base, timestamp_local=local_timestamp(event.timestamp),
                      event_label=event.reason, event_off_verified=_verified(event.off_verified), **sample)
        if any(missing.values()):
            raise ValueError("User marker does not reference an original recorded sample.")
        # These are graph events, already deduplicated and attributed by the
        # run capture. Raw per-channel protection samples above are retained
        # for analysis, not drawn again.
        for m in archive.markers:
            write("event", instrument_id=m.instrument or "", channel=m.channel or "",
                  timestamp_local=local_timestamp(m.timestamp), event_caption=m.caption, event_label=m.detail)
        for a in annotations:
            p,m = a.marker.point,a.marker
            write("user", **_identity(sources[a.source]), timestamp_local=local_timestamp(p.timestamp),
                  **_point_values((p.voltage,p.current,p.power)), event_label=m.caption, marker_signal=m.channel)


class _SourceReader:
    """Seal exact file-order samples into bounded immutable blocks."""
    def __init__(self, row):
        self.key = row["instrument_id"], row["channel"] or None
        self.identity = tuple(row[k] for k in IDENTITY)
        self.color = int(row["color_index"])
        self.channel_index = int(row["channel_index"])
        if not all(row[k].strip() for k in ("instrument_id","source_name","port","model")):
            raise ValueError("Incomplete source identity.")
        if not 0 <= self.color <= 1000000 or not 0 <= self.channel_index <= 1000000:
            raise ValueError("Invalid source color or channel index.")
        self.values = array("d")
        self.blocks = []
        self.events = []
        self.count = 0
        self.first = self.last = self.block_first = self.block_last = None

    def matches(self, row):
        return self.identity == tuple(row[k] for k in IDENTITY)

    def append(self, ts, values, segment):
        self.values.extend((ts,*values,float(segment)))
        self.count += 1
        self.first = ts if self.first is None else min(ts,self.first)
        self.last = ts if self.last is None else max(ts,self.last)
        self.block_first = ts if self.block_first is None else min(ts,self.block_first)
        self.block_last = ts if self.block_last is None else max(ts,self.block_last)
        if len(self.values) >= BLOCK_ROWS*COLUMNS:
            self.seal()

    def seal(self):
        if self.values:
            self.blocks.append(RecordingBlock(self.values.tobytes(),len(self.values)//COLUMNS,
                                              self.block_first,self.block_last))
            self.values = array("d")
            self.block_first = self.block_last = None

    def finish(self):
        self.seal()
        _,_,title,port,model = self.identity
        return ArchivedSeries(*self.key,title,port,model,self.color,self.channel_index,
            RecordingView(0,False,self.count,tuple(self.blocks),self.first,self.last,tuple(self.events)))


def _only(row, columns):
    allowed = set(COMMON).union(columns)
    if any(value for key,value in row.items() if key not in allowed):
        raise ValueError("Unexpected fields for " + row["record_type"] + " row.")


def _key(row):
    return row["instrument_id"], row["channel"] or None


def load_sequence_csv(path, *, cancelled=lambda: False):
    """Validate the entire file before exposing it to Offline recordings."""
    path = Path(path)
    run = None
    readers = {}
    markers = []
    annotations = []
    seen_data = False
    owners = {}
    colors = {}
    used_channels = set()
    with path.open("r", encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file,delimiter=";",strict=True)
        if tuple(reader.fieldnames or ()) != SEQUENCE_CSV_COLUMNS:
            raise ValueError("Invalid sequence CSV header.")
        for row in reader:
            if cancelled():
                raise ImportCancelled()
            try:
                if None in row or any(row[k] is None for k in SEQUENCE_CSV_COLUMNS):
                    raise ValueError("Wrong number of fields.")
                if row["format_version"] != VERSION or not row["run_id"].strip():
                    raise ValueError("Unsupported sequence CSV version or missing run ID.")
                kind = row["record_type"]
                if run is None:
                    if kind != "run":
                        raise ValueError("Missing run metadata.")
                    _only(row,("run_name","run_phase","started_local","finished_local"))
                    if not row["run_name"].strip() or row["run_phase"] not in TERMINAL_PHASES:
                        raise ValueError("Invalid completed-run metadata.")
                    run = (row["run_id"],row["run_name"],_epoch(row["started_local"]),
                           _epoch(row["finished_local"]),row["run_phase"])
                    continue
                if row["run_id"] != run[0]:
                    raise ValueError("Mixed sequence runs in one CSV.")
                if kind == "source":
                    if seen_data:
                        raise ValueError("Source definitions must precede data.")
                    _only(row,(*IDENTITY,"color_index","channel_index"))
                    source = _SourceReader(row)
                    instrument,channel = source.key
                    if source.key in readers or (instrument,source.channel_index) in used_channels:
                        raise ValueError("Duplicate source or channel index.")
                    owner = (source.color,row["port"],row["model"])
                    if instrument in owners and owners[instrument] != owner:
                        raise ValueError("Inconsistent common instrument metadata.")
                    if source.color in colors and colors[source.color] != instrument:
                        raise ValueError("Color index assigned to multiple instruments.")
                    if ((instrument,None) in readers or
                            channel is None and instrument in owners):
                        raise ValueError("Conflicting single- and multi-channel definitions.")
                    owners[instrument] = owner
                    colors[source.color] = instrument
                    used_channels.add((instrument,source.channel_index))
                    readers[source.key] = source
                    continue
                seen_data = True
                if not readers:
                    raise ValueError("Missing source definitions.")
                key = _key(row)
                stamp = _epoch(row["timestamp_local"])
                if kind == "event":
                    _only(row,("instrument_id","channel","timestamp_local","event_caption","event_label"))
                    instrument,channel = key
                    caption,detail = row["event_caption"],row["event_label"]
                    if not caption.strip() or not detail.strip():
                        raise ValueError("Invalid graph event.")
                    if instrument:
                        if instrument not in owners or (channel is not None and key not in readers):
                            raise ValueError("Unknown event source.")
                    elif channel is not None or caption in ("ON","OFF"):
                        raise ValueError("Invalid unattributed event.")
                    markers.append(RunMarker(("csv",len(markers)),stamp,instrument or None,channel,caption,detail))
                    continue
                if key not in readers or not readers[key].matches(row):
                    raise ValueError("Unknown or inconsistent data source.")
                source = readers[key]
                if kind == "measurement":
                    _only(row,(*IDENTITY,"segment","timestamp_local",*VALUES))
                    segment = int(row["segment"])
                    if not 1 <= segment <= 2**53:
                        raise ValueError("Invalid segment ID.")
                    source.append(stamp,_measurements(row),segment)
                elif kind == "protection":
                    _only(row,(*IDENTITY,"timestamp_local",*VALUES,"event_label",
                               "event_sample_timestamp_local","event_off_verified"))
                    verify = row["event_off_verified"]
                    if verify not in ("","0","1") or not row["event_label"].strip():
                        raise ValueError("Invalid protection event.")
                    sample = None
                    if row["event_sample_timestamp_local"]:
                        sample = (_epoch(row["event_sample_timestamp_local"]),*_measurements(row))
                    elif any(row[k] for k in VALUES):
                        raise ValueError("Missing protection sample timestamp.")
                    source.events.append(RecordingEvent(len(source.events)+1,stamp,row["event_label"],
                                        sample,None if verify=="" else verify=="1"))
                elif kind == "user":
                    _only(row,(*IDENTITY,"timestamp_local",*VALUES,"event_label","marker_signal"))
                    annotations.append(SequenceAnnotation(key,UserMarker(
                        CursorPoint(stamp,*_measurements(row)),row["marker_signal"],row["event_label"])))
                else:
                    raise ValueError("Invalid sequence row type.")
            except (ValueError,OverflowError,TypeError) as exc:
                raise ValueError(f"CSV line {reader.line_num}: {exc}") from exc

    if cancelled():
        raise ImportCancelled()
    if not run or not readers:
        raise ValueError("CSV contains no completed sequence sources.")
    series = tuple(s.finish() for s in readers.values())
    missing = {}
    for a in annotations:
        p = a.marker.point
        missing.setdefault(a.source,set()).add((p.timestamp,p.voltage,p.current,p.power))
    for s in series:
        targets=missing.get(s.key)
        if targets:
            for row in s.view.rows():
                if cancelled():
                    raise ImportCancelled()
                targets.discard(row[:4])
                if not targets:
                    break
    if any(missing.values()):
        raise ValueError("User marker does not reference an original recorded sample.")
    archive=SequenceArchive(*run,series,tuple(markers))
    return CsvSequenceRecording(path.resolve(),archive,tuple(annotations))
