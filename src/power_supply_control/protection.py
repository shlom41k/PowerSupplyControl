"""Per-session protection settings and sampled CC timeout (no GUI dependency)."""
from dataclasses import dataclass, asdict
import json
from threading import RLock

from .device_names import instrument_key, usable_serial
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
class UNRPolicy:
    """Software supervision only; the instrument's hardware protections remain active."""
    enabled: bool = True
    timeout_ms: int = 500
    retry_delay_ms: int = 20

    def __post_init__(self):
        if type(self.enabled) is not bool:
            raise ControlRejected("UNR enable must be Boolean.")
        if type(self.timeout_ms) is not int or not 0 <= self.timeout_ms <= 5000:
            raise ControlRejected("UNR timeout must be 0–5000 ms.")
        if type(self.retry_delay_ms) is not int or not 1 <= self.retry_delay_ms <= 1000:
            raise ControlRejected("UNR retry delay must be 1–1000 ms.")


class UNRPolicies:
    """Persist only confirmed settings for instruments with a usable serial ID."""
    def __init__(self, serialized=""):
        self._lock = RLock()
        self._policies = {}
        try:
            records = json.loads(serialized) if serialized else {}
            if isinstance(records, dict):
                for key, value in records.items():
                    try:
                        self._policies[key] = UNRPolicy(**value)
                    except (TypeError, ValueError, ControlRejected):
                        pass
        except (TypeError, ValueError):
            pass

    def get(self, identity, endpoint):
        if not usable_serial(identity):
            return UNRPolicy()
        with self._lock:
            return self._policies.get(instrument_key(identity, endpoint), UNRPolicy())

    def set(self, identity, endpoint, policy):
        if usable_serial(identity):
            with self._lock:
                self._policies[instrument_key(identity, endpoint)] = policy

    def serialize(self):
        with self._lock:
            return json.dumps({k: asdict(v) for k, v in self._policies.items()}, sort_keys=True)


@dataclass(frozen=True, slots=True)
class DPS150CCPolicy:
    """PC-side sampled CC supervision, independent of instrument protections."""
    enabled: bool = True
    timeout_ms: int = 50

    def __post_init__(self):
        if type(self.enabled) is not bool:
            raise ControlRejected("CC enable must be Boolean.")
        validate_timeout(self.timeout_ms)


class DPS150CCPolicies:
    """Thread-safe confirmed policies; follow serial ID or USB endpoint."""
    def __init__(self, serialized=""):
        self._lock = RLock()
        self._policies = {}
        try:
            records = json.loads(serialized) if serialized else {}
            if isinstance(records, dict):
                for key, value in records.items():
                    try:
                        self._policies[key] = DPS150CCPolicy(**value)
                    except (TypeError, ValueError, ControlRejected):
                        pass
        except (TypeError, ValueError):
            pass

    def get(self, identity, endpoint):
        with self._lock:
            return self._policies.get(instrument_key(identity, endpoint), DPS150CCPolicy())

    def set(self, identity, endpoint, policy):
        if not isinstance(policy, DPS150CCPolicy):
            raise TypeError("Expected DPS150CCPolicy.")
        with self._lock:
            self._policies[instrument_key(identity, endpoint)] = policy

    def serialize(self):
        with self._lock:
            return json.dumps({k: asdict(v) for k, v in self._policies.items()}, sort_keys=True)


@dataclass(frozen=True, slots=True)
class ProtectionStatus:
    hardware: HardwareProtection | None = None
    auto_thresholds: bool = True
    cc_enabled: bool = True
    cc_timeout_ms: int = 10
    trip_reason: str | None = None
    off_verified: bool = False
    unr_policy: UNRPolicy = UNRPolicy()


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
