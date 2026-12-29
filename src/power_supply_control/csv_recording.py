"""Read-only import of the measurement CSV produced by Save CSV."""
from array import array
from dataclasses import dataclass
from datetime import datetime
import csv
from math import isfinite
from pathlib import Path

from .recording import (CSV_COLUMNS, EVENT_CSV_COLUMNS, PROTECTION_CSV_COLUMNS, ANNOTATED_CSV_COLUMNS,
                        COLUMNS, RecordingSnapshot, RecordingEvent)
from .offline_analysis import CursorPoint, UserMarker


@dataclass(frozen=True, slots=True)
class CsvRecording:
    path: Path
    port: str
    model: str
    snapshot: RecordingSnapshot
    user_markers: tuple[UserMarker, ...] = ()


class ImportCancelled(Exception):
    """The viewer closed while the file was being read."""


def _epoch(text):
    ts = datetime.fromisoformat(text)
    if ts.tzinfo is None or ts.utcoffset() is None:
        raise ValueError("Timestamp must include a UTC offset.")
    epoch = ts.timestamp()
    if not -2208988800.0 <= epoch <= 4102444800.0:
        raise ValueError("Timestamp is outside the supported graph range (1900–2100).")
    return epoch


def _measurements(row):
    values = tuple(float(row[c]) for c in CSV_COLUMNS[-3:])
    if not all(isfinite(n) for n in values):
        raise ValueError("Non-finite measurement.")
    if any(abs(n) > 1e12 for n in values):
        raise ValueError("Measurement exceeds the supported graph range.")
    return values


def load_csv(path, *, cancelled=lambda: False):
    """Preserve file order, all raw measurements, offsets and segment IDs.

    The exporter writes a single instrument/recording per file. Reject malformed
    rows instead of silently losing measurements or connecting unrelated traces.
    """
    path = Path(path)
    values = array("d")
    identity = None
    events = []
    annotations = []
    with path.open("r", encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file, delimiter=";", strict=True)
        if reader.fieldnames is None or tuple(reader.fieldnames) not in (CSV_COLUMNS, EVENT_CSV_COLUMNS, PROTECTION_CSV_COLUMNS, ANNOTATED_CSV_COLUMNS):
            raise ValueError("Invalid CSV header. Select a PowerSupplyControl measurement CSV "
                             "(port;model;segment;timestamp_local;voltage_v;current_a;power_w).")
        columns = tuple(reader.fieldnames)
        extended = columns != CSV_COLUMNS
        annotated = columns == ANNOTATED_CSV_COLUMNS
        with_protection = annotated or columns == PROTECTION_CSV_COLUMNS
        for row in reader:
            if cancelled():
                raise ImportCancelled()
            try:
                if None in row or any(row[column] is None for column in columns):
                    raise ValueError("Wrong number of fields.")
                port, model = row["port"], row["model"]
                if not port.strip() or not model.strip():
                    raise ValueError("Empty port or model.")
                if identity is None:
                    identity = (port, model)
                elif identity != (port, model):
                    raise ValueError("The file contains more than one instrument.")
                epoch = _epoch(row["timestamp_local"])
                if extended and row["event_kind"]:
                    kind = row["event_kind"]
                    if not row["event_label"].strip() or row["segment"]:
                        raise ValueError("Invalid event marker.")
                    sample_time = row.get("event_sample_timestamp_local", "")
                    verified = row.get("event_off_verified", "")
                    sample = None
                    off_verified = None
                    signal = row.get("marker_signal", "")
                    if kind == "user" and annotated:
                        if sample_time or verified:
                            raise ValueError("Invalid user marker metadata.")
                        annotations.append(UserMarker(CursorPoint(epoch, *_measurements(row)),
                                                      signal, row["event_label"]))
                        continue
                    if signal:
                        raise ValueError("Automatic event must not have a user marker signal.")
                    if kind == "sequence":
                        if sample_time or verified or any(row[c] for c in CSV_COLUMNS[-3:]):
                            raise ValueError("Invalid sequence marker.")
                    elif kind == "protection" and with_protection:
                        if verified not in ("", "0", "1"):
                            raise ValueError("Invalid OFF verification state.")
                        off_verified = None if verified == "" else verified == "1"
                        if sample_time:
                            sample = (_epoch(sample_time), *_measurements(row))
                        elif any(row[c] for c in CSV_COLUMNS[-3:]):
                            raise ValueError("Event sample timestamp missing.")
                    else:
                        raise ValueError("Invalid event kind.")
                    events.append(RecordingEvent(len(events)+1, epoch, row["event_label"],
                                                 sample, off_verified, kind))
                    continue
                if extended and any(row[c] for c in columns[len(CSV_COLUMNS):]):
                    raise ValueError("Measurement must not contain event fields.")
                segment = int(row["segment"])
                if not 1 <= segment <= 2**53:
                    raise ValueError("Invalid segment ID.")
                measurements = _measurements(row)
            except (ValueError, OverflowError, TypeError) as exc:
                raise ValueError(f"CSV line {reader.line_num}: {exc}") from exc
            values.extend((epoch, *measurements, float(segment)))
    if cancelled():
        raise ImportCancelled()
    if not values and not events:
        raise ValueError("CSV contains no measurement rows.")
    # Only index actual annotation targets; don't allocate a second full dataset.
    missing = {(m.point.timestamp, m.point.voltage, m.point.current, m.point.power) for m in annotations}
    if missing:
        for i in range(0, len(values), COLUMNS):
            if cancelled():
                raise ImportCancelled()
            missing.discard(tuple(values[i:i+4]))
            if not missing:
                break
        if missing:
            raise ValueError("User marker does not reference an original recorded sample.")
    return CsvRecording(path.resolve(), *identity,
                        RecordingSnapshot(0, False, len(values)//COLUMNS, values.tobytes(), tuple(events)),
                        tuple(annotations))


def load_offline_csv(path, *, cancelled=lambda: False):
    """Detect the exact versioned group header; otherwise use the legacy parser."""
    from .sequence_csv import SEQUENCE_CSV_COLUMNS, load_sequence_csv
    with Path(path).open("r", encoding="utf-8-sig", newline="") as file:
        header = next(csv.reader(file, delimiter=";", strict=True), ())
    if cancelled():
        raise ImportCancelled()
    if tuple(header) == SEQUENCE_CSV_COLUMNS:
        return load_sequence_csv(path, cancelled=cancelled)
    return load_csv(path, cancelled=cancelled)

