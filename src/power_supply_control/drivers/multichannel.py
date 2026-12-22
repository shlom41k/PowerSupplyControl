"""Channel-addressed, immutable observations; one transport per instrument.

The legacy GUI still uses DeviceState and PowerSupplyDriver. This separate
interface cannot accidentally be passed to the existing output controls.
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from threading import RLock

from .base import DeviceState
from ..protection import HardwareProtection
from ..registry import DeviceProfile, OutputControlScope
from ..transport.base import Transport


@dataclass(frozen=True, slots=True)
class ChannelObservation:
    channel_id: str
    state: DeviceState
    protection: HardwareProtection | None
    settings_timestamp_utc: datetime


@dataclass(frozen=True, slots=True)
class InstrumentObservation:
    """Sequentially measured channels, not a simultaneous hardware sample."""
    profile: DeviceProfile
    channels: tuple[ChannelObservation, ...]
    timestamp_utc: datetime
    tracking_enabled: bool | None = None
    trigger_coupled: bool | None = None
    measurements_fresh: bool = True
    settings_verification_pending: bool = False

    def __post_init__(self):
        expected = tuple(ch.identifier for ch in self.profile.channels)
        if tuple(ch.channel_id for ch in self.channels) != expected:
            raise ValueError("Observation must include every profile channel in order.")
        if self.profile.output_scope == OutputControlScope.INSTRUMENT:
            if len({ch.state.output_enabled for ch in self.channels}) != 1:
                raise ValueError("Inconsistent instrument-wide output state.")

    def channel(self, channel_id: str) -> ChannelObservation:
        for channel in self.channels:
            if channel.channel_id == channel_id:
                return channel
        raise ValueError(f"Unknown observed channel {channel_id!r}")

    @property
    def common_output_enabled(self) -> bool | None:
        if self.profile.output_scope == OutputControlScope.INSTRUMENT:
            return self.channels[0].state.output_enabled
        return None


class MultiChannelReader(ABC):
    """One owner and operation lock for the entire instrument, not each channel."""

    def __init__(self, transport: Transport, profile: DeviceProfile):
        if profile.channel_count < 2:
            raise ValueError("A multi-channel profile is required.")
        self.transport = transport
        self.profile = profile
        self._operation_lock = RLock()

    def read_snapshot(self) -> InstrumentObservation:
        with self._operation_lock:
            return self._read_snapshot()

    @abstractmethod
    def _read_snapshot(self) -> InstrumentObservation:
        ...
