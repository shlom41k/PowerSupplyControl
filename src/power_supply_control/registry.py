import json
from dataclasses import dataclass
from pathlib import Path

from .identity import DeviceIdentity


@dataclass(frozen=True, slots=True)
class DeviceProfile:
    model: str
    family: str
    memory_locations: int
    low_voltage: float
    low_current: float
    high_voltage: float
    high_current: float


class UnsupportedDevice(ValueError):
    """The manufacturer or model is not in the supported registry."""


def _vendor_key(name: str) -> str:
    return "".join(c for c in name.casefold() if c.isalnum())


class DeviceRegistry:
    def __init__(self, path: Path | None = None):
        path = path or Path(__file__).parent / "config" / "devices.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        self._vendors = {_vendor_key(v) for v in data["manufacturers"]}
        self._profiles = {
            model: DeviceProfile(
                model=model,
                family=entry["family"],
                memory_locations=entry["storage_depth"],
                low_voltage=entry["ranges"]["LOW"]["voltage_max"],
                low_current=entry["ranges"]["LOW"]["current_max"],
                high_voltage=entry["ranges"]["HIGH"]["voltage_max"],
                high_current=entry["ranges"]["HIGH"]["current_max"],
            )
            for model, entry in data["devices"].items()
        }

    def resolve(self, identity: DeviceIdentity) -> DeviceProfile:
        if _vendor_key(identity.manufacturer) not in self._vendors:
            raise UnsupportedDevice(f"Unknown manufacturer: {identity.manufacturer}")
        try:
            return self._profiles[identity.model]
        except KeyError as exc:
            raise UnsupportedDevice(f"Unknown model: {identity.model}") from exc
