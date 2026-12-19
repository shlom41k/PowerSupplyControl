"""Per-session protection settings and sampled CC timeout (no GUI dependency)."""
from dataclasses import dataclass
from math import isfinite

from .drivers.base import ControlRejected, RegulationMode


@dataclass(frozen=True, slots=True)
class HardwareProtection:
    ovp_enabled: bool
    ovp_voltage: float
    ocp_enabled: bool = False
    ocp_current: float | None = None

    def check_setpoints(self, voltage: float, current: float) -> None:
        if self.ovp_enabled and voltage >= self.ovp_voltage:
            raise ControlRejected("Voltage must be below the active OVP threshold.")
        if self.ocp_enabled and self.ocp_current is not None and current > self.ocp_current:
            raise ControlRejected("Current limit exceeds the active OCP threshold.")


@dataclass(frozen=True, slots=True)
class ProtectionStatus:
    hardware: HardwareProtection | None = None
    auto_thresholds: bool = True
    cc_enabled: bool = True
    cc_timeout_ms: int = 10
    trip_reason: str | None = None
    off_verified: bool = False


def validate_timeout(ms: int) -> int:
    if isinstance(ms, bool) or not isinstance(ms, int) or not 0 <= ms <= 600000:
        raise ControlRejected("CC timeout must be an integer from 0 to 600000 ms.")
    return ms


class CCMonitor:
    """Time from the first observed CC sample, not physical onset."""
    def __init__(self):
        self.since: float | None = None

    def reset(self):
        self.since = None

    def observe(self, state, settings: ProtectionStatus, now: float) -> str | None:
        if state.faults:
            self.reset()
            return ", ".join(state.faults)
        if not settings.cc_enabled or not state.output_enabled or state.regulation_mode != RegulationMode.CC:
            self.reset()
            return None
        if self.since is None:
            self.since = now
        if (now - self.since) * 1000 + 1e-8 >= settings.cc_timeout_ms:
            return "CC TIMEOUT"
        return None
