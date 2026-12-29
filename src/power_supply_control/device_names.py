"""Per-instrument user names. No Qt, transport or instrument commands."""
import json
import unicodedata
from threading import RLock

from .identity import DeviceIdentity
from .transport.base import ConnectionInterface

MAX_NAME_LENGTH = 48
_PLACEHOLDER_SERIALS = {"", "NA", "NONE", "UNKNOWN", "NOTAVAILABLE", "NOTAPPLICABLE", "NULL", "UNSPECIFIED"}
_KEYSIGHT_VENDORS = {"hp", "hewlettpackard", "agilent", "agilenttechnologies",
                    "keysight", "keysighttechnologies"}


def normalize_name(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Instrument name must be text.")
    # Reject control characters and invisible direction controls, including
    # multiline text. Keep names as plain text in the interface and journal.
    if any(unicodedata.category(c).startswith("C") or
           unicodedata.category(c) in {"Zl", "Zp"} for c in value):
        raise ValueError("Use a single line of printable text.")
    value = value.strip()
    if len(value) > MAX_NAME_LENGTH:
        raise ValueError(f"Instrument name must contain at most {MAX_NAME_LENGTH} characters.")
    return value or None


def _manufacturer_key(manufacturer: str) -> str:
    key = "".join(c for c in manufacturer.casefold() if c.isalnum())
    return "keysight-hp-agilent" if key in _KEYSIGHT_VENDORS else key


def usable_serial(identity: DeviceIdentity) -> bool:
    serial = "".join(c for c in identity.serial_number.upper() if c.isalnum())
    return serial not in _PLACEHOLDER_SERIALS and bool(serial.strip("0"))


def instrument_key(identity: DeviceIdentity, endpoint: str,
                   interface: ConnectionInterface | None = None) -> str:
    """Names follow usable serial IDs; placeholders fall back to the endpoint.

    The key never controls command routing. Serial numbers are normalized for
    case/whitespace; endpoint is already canonicalized by the DeviceManager.
    """
    if interface is None:
        interface = (ConnectionInterface.ETHERNET if endpoint.startswith("TCP://") else
                     ConnectionInterface.USB if identity.manufacturer.casefold() == "fnirsi" and identity.model == "DPS-150"
                     else ConnectionInterface.RS232)
    prefix = [_manufacturer_key(identity.manufacturer), identity.model.strip().upper()]
    if usable_serial(identity):
        parts = ["serial", *prefix, identity.serial_number.strip().casefold()]
    else:
        parts = ["endpoint", *prefix, str(interface), endpoint]
    return json.dumps(parts, ensure_ascii=False, separators=(",", ":"))


class DeviceNames:
    """Lock-protected in-memory map, serialized by the GUI on its own thread."""
    def __init__(self, serialized: str = ""):
        self._lock = RLock()
        self._names = {}
        self.load_error = False
        if serialized:
            try:
                records = json.loads(serialized)
                if not isinstance(records, dict):
                    raise ValueError("Expected a name mapping")
                for key, value in records.items():
                    # Validate independently so one corrupt entry does not
                    # discard other saved names.
                    try:
                        name = normalize_name(value)
                        parts = json.loads(key)
                        if not isinstance(parts, list) or not parts or parts[0] not in {"serial", "endpoint"}:
                            raise ValueError("Invalid name key")
                        if not all(isinstance(part, str) for part in parts):
                            raise ValueError("Invalid name key")
                        if name is not None:
                            self._names[key] = name
                    except (TypeError, ValueError):
                        self.load_error = True
            except (TypeError, ValueError):
                self.load_error = True

    def get(self, identity: DeviceIdentity, endpoint: str) -> str | None:
        key = instrument_key(identity, endpoint)
        with self._lock:
            return self._names.get(key)

    def set(self, identity: DeviceIdentity, endpoint: str, value: str | None) -> str | None:
        name = normalize_name(value)
        key = instrument_key(identity, endpoint)
        with self._lock:
            if name is None:
                self._names.pop(key, None)
            else:
                self._names[key] = name
        return name

    def serialize(self) -> str:
        with self._lock:
            return json.dumps(self._names, ensure_ascii=False, sort_keys=True)


class PresetNames:
    """PC-only names for DPS-150 memory groups, keyed by instrument + slot."""
    def __init__(self, serialized=""):
        self._names = {}
        if serialized:
            try:
                records = json.loads(serialized)
                if isinstance(records, dict):
                    for key, value in records.items():
                        try:
                            base, slot = json.loads(key)
                            if not isinstance(base, str) or type(slot) is not int or not 1 <= slot <= 6:
                                continue
                            name = normalize_name(value)
                            if name is not None:
                                self._names[key] = name
                        except (ValueError, TypeError):
                            continue
            except (ValueError, TypeError):
                pass

    @staticmethod
    def _key(identity, endpoint, slot):
        if type(slot) is not int or not 1 <= slot <= 6:
            raise ValueError("Select M1–M6.")
        return json.dumps([instrument_key(identity, endpoint), slot], ensure_ascii=False, separators=(",", ":"))

    def get(self, identity, endpoint, slot):
        return self._names.get(self._key(identity, endpoint, slot))

    def set(self, identity, endpoint, slot, value):
        key = self._key(identity, endpoint, slot)
        name = normalize_name(value)
        if name is None:
            self._names.pop(key, None)
        else:
            self._names[key] = name
        return name

    def serialize(self):
        return json.dumps(self._names, ensure_ascii=False, sort_keys=True)
