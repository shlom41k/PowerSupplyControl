"""Instrument profiles: capabilities and channel limits, without transport or Qt."""
import json
from dataclasses import dataclass
from enum import StrEnum
from math import isfinite
from pathlib import Path

from .identity import DeviceIdentity


class UnsupportedDevice(ValueError):
    """The manufacturer or model is not in the supported registry."""


@dataclass(frozen=True, slots=True)
class RangeLimits:
    name: str
    voltage_max: float
    current_max: float


@dataclass(frozen=True, slots=True)
class OutputChannelProfile:
    identifier: str
    ranges: tuple[RangeLimits, ...]

    @property
    def switchable_range(self) -> bool:
        return len(self.ranges) > 1

    def limits(self, range_name: str) -> tuple[float, float]:
        for item in self.ranges:
            if item.name == range_name:
                return item.voltage_max, item.current_max
        raise ValueError(f"Channel {self.identifier}: unknown output range {range_name!r}")


@dataclass(frozen=True, slots=True)
class DeviceCapabilities:
    memory_slots: int
    memory_names: bool
    display_text: bool
    beep: bool
    ovp: bool
    ocp: bool
    cc_timeout: bool
    # Dedicated five-threshold binary path, not the SCPI OVP/OCP interface.
    binary_thresholds: bool = False
    # Binary memory writes/recall validated on V1.2 / DF V1.0.
    binary_presets: bool = False

    @property
    def has_memory(self) -> bool:
        return self.memory_slots > 0

    @property
    def hardware_protection(self) -> bool:
        return self.ovp or self.ocp


class OutputControlScope(StrEnum):
    """Whether a physical output command controls the instrument or a channel."""
    INSTRUMENT = "INSTRUMENT"
    CHANNEL = "CHANNEL"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class DeviceProfile:
    model: str
    family: str
    channels: tuple[OutputChannelProfile, ...]
    capabilities: DeviceCapabilities
    output_scope: OutputControlScope = OutputControlScope.UNKNOWN

    @property
    def channel_count(self) -> int:
        return len(self.channels)

    @property
    def primary_channel(self) -> OutputChannelProfile:
        return self.channels[0]

    def channel(self, identifier: str) -> OutputChannelProfile:
        for channel in self.channels:
            if channel.identifier == identifier:
                return channel
        raise ValueError(f"{self.model}: unknown output channel {identifier!r}")

    # Compatibility accessors for the current single-output driver and CLI.
    @property
    def memory_locations(self) -> int:
        return self.capabilities.memory_slots

    @property
    def low_voltage(self) -> float:
        return self.primary_channel.limits("LOW")[0]

    @property
    def low_current(self) -> float:
        return self.primary_channel.limits("LOW")[1]

    @property
    def high_voltage(self) -> float:
        return self.primary_channel.limits("HIGH")[0]

    @property
    def high_current(self) -> float:
        return self.primary_channel.limits("HIGH")[1]


def _vendor_key(name: str) -> str:
    return "".join(c for c in name.casefold() if c.isalnum())


def _limits(raw, field: str) -> float:
    value = raw[field]
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not isfinite(value) or value <= 0):
        raise ValueError(f"{field} must be a finite positive number")
    return value


def _parse_channel(raw) -> OutputChannelProfile:
    identifier = raw["id"]
    if not isinstance(identifier, str) or not identifier.strip():
        raise ValueError("Channel id must be a nonempty string")
    ranges = raw["ranges"]
    if not isinstance(ranges, dict) or not ranges:
        raise ValueError("Channel requires at least one output range")
    result = []
    for name, limits in ranges.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Range name must be a nonempty string")
        result.append(RangeLimits(name, _limits(limits, "voltage_max"),
                                  _limits(limits, "current_max")))
    return OutputChannelProfile(identifier, tuple(result))


def _parse_profile(model: str, entry: dict, families: dict) -> DeviceProfile:
    family = entry["family"]
    features = {**families[family], **entry.get("capabilities", {})}
    flags = ("memory_names", "display_text", "beep", "ovp", "ocp", "cc_timeout")
    if set(features) != set(flags) or any(type(features[name]) is not bool for name in flags):
        raise ValueError(f"{model}: capability flags must be explicit Boolean values")
    slots = entry["storage_depth"]
    if type(slots) is not int or slots < 0 or (slots == 0 and features["memory_names"]):
        raise ValueError(f"{model}: invalid memory capability")
    if "channels" in entry:
        if "ranges" in entry:
            raise ValueError(f"{model}: specify channels or legacy ranges, not both")
        raw_channels = entry["channels"]
    else:
        # The existing single-output registry entries retain their compact form.
        raw_channels = [{"id": "1", "ranges": entry["ranges"]}]
    if not isinstance(raw_channels, list) or not raw_channels:
        raise ValueError(f"{model}: at least one output channel is required")
    channels = tuple(_parse_channel(channel) for channel in raw_channels)
    if len(set(ch.identifier for ch in channels)) != len(channels):
        raise ValueError(f"{model}: duplicate channel IDs")
    default_scope = "INSTRUMENT" if len(channels) == 1 else "UNKNOWN"
    scope = OutputControlScope(entry.get("output_scope", default_scope))
    return DeviceProfile(model, family, channels, DeviceCapabilities(slots, **features), scope)


class DeviceRegistry:
    def __init__(self, path: Path | None = None):
        path = path or Path(__file__).parent / "config" / "devices.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        self._vendors = {_vendor_key(v) for v in data["manufacturers"]}
        families = data["family_capabilities"]
        self._profiles = {
            model: _parse_profile(model, entry, families)
            for model, entry in data["devices"].items()
        }

    def resolve(self, identity: DeviceIdentity) -> DeviceProfile:
        if _vendor_key(identity.manufacturer) not in self._vendors:
            raise UnsupportedDevice(f"Unknown manufacturer: {identity.manufacturer}")
        try:
            return self._profiles[identity.model]
        except KeyError as exc:
            raise UnsupportedDevice(f"Unknown model: {identity.model}") from exc
