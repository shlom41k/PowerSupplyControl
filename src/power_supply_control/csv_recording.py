"""Read-only import of the measurement CSV produced by Save CSV."""
from array import array
from dataclasses import dataclass
from datetime import datetime
import csv
from math import isfinite
from pathlib import Path

from .recording import CSV_COLUMNS, COLUMNS, RecordingSnapshot


@dataclass(frozen=True, slots=True)
class CsvRecording:
    path: Path
    port: str
    model: str
    snapshot: RecordingSnapshot


class ImportCancelled(Exception):
    """The viewer closed while the file was being read."""


def load_csv(path, *, cancelled=lambda: False):
    """Preserve file order, all raw measurements, offsets and segment IDs.

    The exporter writes a single instrument/recording per file. Reject malformed
    rows instead of silently losing measurements or connecting unrelated traces.
    """
    path = Path(path)
    values = array("d")
    identity = None
    with path.open("r", encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file, delimiter=";", strict=True)
        if reader.fieldnames is None or tuple(reader.fieldnames) != CSV_COLUMNS:
            raise ValueError("Invalid CSV header. Select a PowerSupplyControl measurement CSV "
                             "(port;model;segment;timestamp_local;voltage_v;current_a;power_w).")
        for row in reader:
            if cancelled():
                raise ImportCancelled()
            try:
                if None in row or any(row[column] is None for column in CSV_COLUMNS):
                    raise ValueError("Wrong number of fields.")
                port, model = row["port"], row["model"]
                if not port.strip() or not model.strip():
                    raise ValueError("Empty port or model.")
                if identity is None:
                    identity = (port, model)
                elif identity != (port, model):
                    raise ValueError("The file contains more than one instrument.")
                segment = int(row["segment"])
                if not 1 <= segment <= 2**53:
                    raise ValueError("Invalid segment ID.")
                ts = datetime.fromisoformat(row["timestamp_local"])
                if ts.tzinfo is None or ts.utcoffset() is None:
                    raise ValueError("Timestamp must include a UTC offset.")
                epoch = ts.timestamp()
                if not -2208988800.0 <= epoch <= 4102444800.0:
                    raise ValueError("Timestamp is outside the supported graph range (1900–2100).")
                measurements = tuple(float(row[c]) for c in CSV_COLUMNS[-3:])
                if not all(isfinite(n) for n in measurements):
                    raise ValueError("Non-finite measurement.")
                # Real instrument data is many orders of magnitude smaller.
                # Reject hostile/out-of-domain numbers that can overflow plotting math.
                if any(abs(n) > 1e12 for n in measurements):
                    raise ValueError("Measurement exceeds the supported graph range.")
            except (ValueError, OverflowError, TypeError) as exc:
                raise ValueError(f"CSV line {reader.line_num}: {exc}") from exc
            values.extend((epoch, *measurements, float(segment)))
    if cancelled():
        raise ImportCancelled()
    if not values:
        raise ValueError("CSV contains no measurement rows.")
    return CsvRecording(path.resolve(), *identity,
                        RecordingSnapshot(0, False, len(values)//COLUMNS, values.tobytes()))
