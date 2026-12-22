"""Portable, versioned output-profile files. Never opens a device connection."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .custom import MAX_ROWS, ProfileRow, custom_plan
from .model import Target


FORMAT = "PowerSupplyControl.output-profile"
VERSION = 1
POWER_CYCLING = "power_cycling"
CUSTOM_PROFILE = "custom_profile"
MAX_FILE_BYTES = 256 * 1024
MAX_CYCLES = 1_000_000


@dataclass(frozen=True, slots=True)
class ProfileDocument:
    profile_type: str
    channels: tuple[str | None, ...]
    cycles: int
    continuous: bool
    record_graphs: bool
    rows: tuple[ProfileRow, ...]

    def __post_init__(self):
        if self.profile_type not in (POWER_CYCLING, CUSTOM_PROFILE):
            raise ValueError("Unknown profile type.")
        if not isinstance(self.channels, tuple) or self.channels not in ((None,), ("1", "2")):
            raise ValueError("Unsupported channel layout (expected one output or CH1/CH2).")
        if type(self.cycles) is not int or not 1 <= self.cycles <= MAX_CYCLES:
            raise ValueError("Cycles must be an integer from 1 to 1000000.")
        if type(self.continuous) is not bool or type(self.record_graphs) is not bool:
            raise ValueError("Continuous and Record graphs must be Boolean.")
        if (not isinstance(self.rows, tuple) or not 1 <= len(self.rows) <= MAX_ROWS
                or not all(isinstance(row, ProfileRow) for row in self.rows)):
            raise ValueError(f"Profile requires 1–{MAX_ROWS} steps.")
        if self.profile_type == POWER_CYCLING and (
                len(self.rows) != 2 or not self.rows[0].enabled or self.rows[1].enabled):
            raise ValueError("Power Cycling requires one ON and one OFF step.")
        # Reject values that the editor would silently round or truncate.
        # OFF rows have no numeric V/I, even when those cells are disabled.
        for n, row in enumerate(self.rows, 1):
            if row.duration_s != round(row.duration_s, 3):
                raise ValueError(f"Step {n}: duration must have at most 3 decimal places.")
            for _, v, i in row.values:
                if v != round(v, 6) or i != round(i, 6):
                    raise ValueError(f"Step {n}: V/I must have at most 6 decimal places.")
        # Reuse the existing sequence model for channel completeness,
        # shared-output transitions and the repeat boundary. A placeholder
        # runtime identity never gets serialized and cannot address a device.
        custom_plan(Target("file"), self.channels, self.rows,
                    None if self.continuous else self.cycles)
        # Channel IDs, not JSON array order, define the mapping. Normalize
        # after validation so a round trip through the editor is exact.
        normalized = []
        for row in self.rows:
            if row.enabled:
                settings = {ch: (v, i) for ch, v, i in row.values}
                row = ProfileRow(True, row.duration_s,
                                 tuple((ch, *settings[ch]) for ch in self.channels))
            normalized.append(row)
        object.__setattr__(self, "rows", tuple(normalized))

    def check_limits(self, limits):
        """Check against selected channel/range maxima, not hardware I/O.

        No clamping, range changes, channel mapping or protection changes.
        Actual protection and state are still verified by the engine on RUN.
        """
        if set(limits) != set(self.channels):
            raise ValueError("Profile channel layout does not match the selected instrument.")
        for n, row in enumerate(self.rows, 1):
            for ch, v, i in row.values:
                vmax, imax = limits[ch]
                if v > vmax or i > imax:
                    label = "Output" if ch is None else f"CH{ch}"
                    raise ValueError(f"Step {n}, {label}: exceeds selected range "
                                     f"({vmax:g} V / {imax:g} A).")


def _object(value, fields, label):
    if not isinstance(value, dict) or set(value) != set(fields):
        raise ValueError(f"Invalid {label} fields.")
    return value


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON field: {key}")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError(f"Non-finite JSON number: {value}")


def encode_profile(document: ProfileDocument) -> bytes:
    if not isinstance(document, ProfileDocument):
        raise TypeError("Expected a validated ProfileDocument.")
    payload = {
        "format": FORMAT,
        "version": VERSION,
        "profile_type": document.profile_type,
        "channels": list(document.channels),
        "cycles": document.cycles,
        "continuous": document.continuous,
        "record_graphs": document.record_graphs,
        "steps": [
            {"output_enabled": row.enabled, "duration_s": row.duration_s,
             "settings": [{"channel": ch, "voltage_v": v, "current_limit_a": i}
                          for ch, v, i in row.values]}
            for row in document.rows
        ],
    }
    return (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def decode_profile(data: bytes) -> ProfileDocument:
    if not isinstance(data, bytes) or len(data) > MAX_FILE_BYTES:
        raise ValueError("Profile file must be no larger than 256 KiB.")
    try:
        payload = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique_object,
                             parse_constant=_invalid_constant)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("Invalid profile JSON.") from exc
    if not isinstance(payload, dict) or payload.get("format") != FORMAT:
        raise ValueError("Not a PowerSupplyControl output profile.")
    if type(payload.get("version")) is not int or payload["version"] != VERSION:
        raise ValueError("Unsupported output profile file version.")
    _object(payload, ("format", "version", "profile_type", "channels", "cycles",
                      "continuous", "record_graphs", "steps"), "profile")
    channels = payload["channels"]
    if not isinstance(channels, list) or channels not in ([None], ["1", "2"]):
        raise ValueError("Unsupported profile channel layout.")
    raw_steps = payload["steps"]
    if not isinstance(raw_steps, list) or not 1 <= len(raw_steps) <= MAX_ROWS:
        raise ValueError(f"Profile requires 1–{MAX_ROWS} steps.")
    rows = []
    for n, raw in enumerate(raw_steps, 1):
        try:
            _object(raw, ("output_enabled", "duration_s", "settings"), "step")
            if not isinstance(raw["settings"], list) or len(raw["settings"]) > len(channels):
                raise ValueError("Invalid channel settings.")
            settings = []
            for entry in raw["settings"]:
                _object(entry, ("channel", "voltage_v", "current_limit_a"), "channel")
                settings.append((entry["channel"], entry["voltage_v"], entry["current_limit_a"]))
            rows.append(ProfileRow(raw["output_enabled"], raw["duration_s"], tuple(settings)))
        except ValueError as exc:
            raise ValueError(f"Step {n}: {exc}") from exc
    return ProfileDocument(payload["profile_type"], tuple(channels), payload["cycles"],
                           payload["continuous"], payload["record_graphs"], tuple(rows))


def read_profile(path) -> ProfileDocument:
    with Path(path).open("rb") as source:
        return decode_profile(source.read(MAX_FILE_BYTES + 1))


def write_profile(path, document: ProfileDocument):
    """Atomic replacement: leave any previous profile intact on write failure."""
    path = Path(path)
    payload = encode_profile(document)
    temporary = None
    try:
        with NamedTemporaryFile(mode="wb", dir=path.parent, prefix=".psc-profile-",
                                suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return path
