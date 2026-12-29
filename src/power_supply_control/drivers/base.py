from typing import Callable
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from math import isfinite
from threading import RLock
import re

from ..progress import ProgressCallback
from ..registry import DeviceProfile
from ..transport.base import Transport


class InstrumentResponseError(ValueError):
    """A complete response could not be interpreted as the expected value."""


class ControlRejected(ValueError):
    """An operation was refused before sending a setting command."""


class CommandVerificationError(InstrumentResponseError):
    """A sent setting command could not be confirmed by readback."""


class MemoryOperationError(InstrumentResponseError):
    """Memory operation could not be confirmed."""


@dataclass(frozen=True, slots=True)
class MemorySlotInfo:
    number: int
    name_supported: bool
    name: str | None = None
    # SCPI families use recall observations; binary DPS-150 supplies direct readback.


@dataclass(frozen=True, slots=True)
class ScpiError:
    code: int
    message: str

    @classmethod
    def parse(cls, raw: str) -> "ScpiError":
        # SCPI strings use doubled double quotes to escape a quote.
        # Also accept the unquoted form used by some firmware.
        match = re.fullmatch(r'\s*([+-]?\d+)\s*,\s*(?:"((?:[^"]|"")*)"|([^"]+))\s*', raw)
        if match is None:
            raise InstrumentResponseError(f"SYST:ERR?: malformed response {raw!r}")
        message = match[2].replace('""', '"') if match[2] is not None else match[3].strip()
        if not message.strip():
            raise InstrumentResponseError(f"SYST:ERR?: empty message {raw!r}")
        return cls(int(match[1]), message)

    @property
    def description(self):
        return f"{self.code} — {self.message}"


class OutputRange(StrEnum):
    LOW = "LOW"
    HIGH = "HIGH"
    FIXED = "FIXED"


class RegulationMode(StrEnum):
    OFF = "OFF"
    CV = "CV"
    CC = "CC"
    UNREGULATED = "UNREGULATED"
    FAULT = "FAULT"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class DeviceState:
    output_enabled: bool
    output_range: OutputRange
    voltage_setpoint: float
    current_limit: float
    measured_voltage: float
    measured_current: float
    regulation_mode: RegulationMode
    condition_register: int
    faults: tuple[str, ...]
    timestamp_utc: datetime

    @property
    def measured_power(self) -> float:
        # Power is calculated from sequential (not simultaneous) measurements.
        return self.measured_voltage * self.measured_current



@dataclass(frozen=True, slots=True)
class RecalledSettings:
    """Actual control values following a recall; no measured voltage/current."""
    output_enabled: bool
    output_range: OutputRange
    voltage_setpoint: float
    current_limit: float
    regulation_mode: RegulationMode
    condition_register: int
    faults: tuple[str, ...]
    timestamp_utc: datetime


def parse_number(command: str, response: str) -> float:
    try:
        value = float(response.strip())
    except ValueError as exc:
        raise InstrumentResponseError(f"{command}: invalid numeric response {response!r}") from exc
    if not isfinite(value):
        raise InstrumentResponseError(f"{command}: non-finite response {response!r}")
    return value


def parse_boolean(command: str, response: str) -> bool:
    value = response.strip()
    if value not in ("0", "1"):
        raise InstrumentResponseError(f"{command}: expected 0 or 1, received {response!r}")
    return value == "1"


class PowerSupplyDriver(ABC):
    def __init__(self, transport: Transport, profile: DeviceProfile):
        self.transport = transport
        self.profile = profile
        # One driver instance per instrument session. Serialize whole operations.
        self._operation_lock = RLock()

    @abstractmethod
    def read_state(self, *, on_progress: ProgressCallback | None = None) -> DeviceState:
        ...

    def read_fast_state(self, previous: DeviceState) -> DeviceState | None:
        """Refresh measurements/status only; None requests a complete read.
        
        Drivers without a short acquisition can always request a full read.
        """
        return None

    @abstractmethod
    def set_setpoints(self, *, voltage: float | None = None,
                      current: float | None = None, allow_live: bool = False,
                      expected_output: bool | None = None,
                      expected_range: OutputRange | None = None) -> DeviceState:
        ...

    @abstractmethod
    def set_range(self, output_range: OutputRange) -> DeviceState:
        ...

    @abstractmethod
    def set_output(self, enabled: bool, *, expected_voltage: float | None = None,
                   expected_current: float | None = None) -> bool:
        ...

    def set_output_state(self, enabled: bool, *, expected_voltage: float | None = None,
                         expected_current: float | None = None,
                         expected_range: OutputRange | None = None,
                         before_enable: Callable[[DeviceState], None] | None = None) -> DeviceState:
        """Set output and obtain a verified snapshot."""
        if enabled and before_enable is not None:
            before = self.read_state()
            if not before.output_enabled:
                before_enable(before)
        verified = self.set_output(enabled, expected_voltage=expected_voltage,
                                   expected_current=expected_current)
        state = self.read_state()
        if state.output_enabled != verified:
            raise CommandVerificationError("Output changed after verification.")
        return state

    @property
    @abstractmethod
    def supports_memory_names(self) -> bool:
        ...

    @abstractmethod
    def read_memory_slot(self, slot: int) -> MemorySlotInfo:
        ...

    @abstractmethod
    def save_memory_slot(self, slot: int, *, confirm_overwrite: bool = False) -> DeviceState:
        ...

    @abstractmethod
    def recall_memory_slot(self, slot: int, *, confirm_unloaded: bool = False,
                           settings_only: bool = False) -> DeviceState | RecalledSettings:
        ...

    @abstractmethod
    def show_message(self, text: str) -> bool:
        """Display a short message; False if the instrument display is off."""

    @abstractmethod
    def update_message(self, text: str) -> None:
        """Replace a previously displayed message without querying display state."""

    @abstractmethod
    def clear_message(self) -> None:
        ...

    @abstractmethod
    def beep(self) -> None:
        """Request an instrument identification beep; no output mutation."""
        ...
