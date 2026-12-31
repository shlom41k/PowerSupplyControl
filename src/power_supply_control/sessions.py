"""Persistent, independent device sessions; no Qt dependency."""

from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from enum import StrEnum
from math import isfinite
from threading import Condition, RLock, Thread
from time import monotonic, sleep
from typing import Callable, Sequence
from uuid import uuid4
import os
import re

from .activity_log import ActivityLog
from .discovery import open_identified_device, open_ethernet_identified_device
from .device_names import normalize_name
from .drivers.base import (
    ControlRejected, DeviceState, MemorySlotInfo, ScpiError,
    OutputRange, PowerSupplyDriver, RegulationMode, CommandVerificationError, RecalledSettings,
)
from .drivers.factory import create_driver
from .identity import DeviceIdentity
from .memory import (ConfigurationObservation, RecalledSlot, list_memory, recall_slots,
                     REFRESH_VOLTAGE, REFRESH_CURRENT)
from .protection import CCMonitor, DPS150CCPolicy, HardwareProtection, ProtectionStatus, UNRPolicy, validate_timeout
from .progress import MemoryProgress, ReadingProgress
from .recording import Recording
from .registry import DeviceProfile, DeviceRegistry
from .state_reader import acquire_state
from .transport.base import Transport, ConnectionInterface
from .transport.ethernet_transport import EthernetSettings, EthernetTransport
from .transport.serial_transport import SerialSettings, SerialTransport
from .transport.dps150_transport import DPS150Settings, DPS150Transport
from .transport.dps150_protocol import DPS150Snapshot, DPS150Protection
from .drivers.fnirsi_dps150 import FnirsiDPS150Driver


class PollingMode(StrEnum):
    SLOW = "SLOW"
    FAST = "FAST"


FULL_POLL_SECONDS = 2.0
SLOW_DELAYS_MS = (500, 1000, 2000, 5000, 10000)
FAST_DELAYS_MS = (20, 50, 100, 150, 200, 250, 500, 750, 1000, 2000, 5000, 10000)
DPS150_DELAYS_MS = (100, 200, 250, 500, 1000, 2000, 5000, 10000)


def validate_poll_interval(interval: float, mode: PollingMode = PollingMode.SLOW) -> float:
    minimum = 0.02 if mode == PollingMode.FAST else 0.1
    if isinstance(interval, bool) or not isfinite(interval) or interval < minimum:
        raise ValueError(f"Poll interval must be finite and at least {minimum:g} s for {mode.value}.")
    return float(interval)


class SessionStatus(StrEnum):
    CONNECTING = "CONNECTING"
    READY = "READY"
    DISCONNECTING = "DISCONNECTING"
    DISCONNECTED = "DISCONNECTED"
    ERROR = "ERROR"


class SessionUnavailable(RuntimeError):
    """No session is available for the requested operation."""


class SessionBusy(SessionUnavailable):
    """One user operation is already scheduled or running."""


@dataclass(frozen=True, slots=True)
class SessionSnapshot:
    port: str
    status: SessionStatus
    identity: DeviceIdentity | None = None
    profile: DeviceProfile | None = None
    state: DeviceState | None = None
    memory: tuple[MemorySlotInfo, ...] = ()
    progress: ReadingProgress | MemoryProgress | None = None
    operation: str | None = None
    error: str | None = None
    samples: int = 0
    configurations: tuple[ConfigurationObservation, ...] = ()
    full_state_timestamp: datetime | None = None
    protection: ProtectionStatus | None = None
    verification_pending: bool = False
    alias: str | None = None
    interface: ConnectionInterface = ConnectionInterface.RS232
    dps150: DPS150Snapshot | None = None

    @property
    def device_name(self) -> str | None:
        return self.alias or (self.identity.model if self.identity else None)

    @property
    def state_is_current(self) -> bool:
        # A busy, disconnected, or failed session must not present old values
        # as a current output state. Timestamps also tell the UI how old a sample is.
        return self.status == SessionStatus.READY and self.operation is None and self.state is not None


def canonical_port(port: str) -> str:
    port = port.strip()
    if not port:
        raise ValueError("Port must not be empty.")
    # Treat COM35, com35, and the Windows device-path form as the same port.
    prefix = "\\\\.\\"
    candidate = port[len(prefix):] if port.startswith(prefix) else port
    match = re.fullmatch(r"COM([0-9]+)", candidate, flags=re.IGNORECASE)
    if match:
        number = int(match[1])
        if number == 0:
            raise ValueError("COM port number must be positive.")
        return f"COM{number}"
    return os.path.realpath(port) if os.path.isabs(port) else port


@dataclass(frozen=True, slots=True)
class NetworkSessionSettings:
    """Compatibility session key separate from the numeric TCP port."""
    network: EthernetSettings

    @property
    def port(self):
        return f"TCP://{self.network.endpoint}"

    @property
    def timeout(self):
        return self.network.timeout


@dataclass(slots=True)
class _Result:
    value: object = None
    state: DeviceState | None = None
    memory: tuple[MemorySlotInfo, ...] | None = None
    partial: bool = False
    verify_after: str = ""  # all (full), status (compact), output (OFF only)
    await_measurements: bool = True
    refresh_now: bool = False


@dataclass(slots=True)
class _Request:
    name: str
    run: Callable[[PowerSupplyDriver], _Result]
    future: Future
    command_id: str
    submitted_at: float


class _PollInterrupted(Exception):
    """Yield between complete SCPI transactions for a waiting OFF command."""


# The token is private to a coordinator's submission context, not to the
# instrument worker. Every driver operation still goes through the same queue.
_profile_access = ContextVar("psc_profile_access", default=None)


class DeviceSession:
    """One owner thread for the transport, driver and all instrument operations.

    Snapshot reads and command submission do not perform serial I/O. A Future can
    be polled by a GUI timer; completion callbacks may run on the worker and must
    not block or call join(). At most one user command is outstanding per device.
    """

    def __init__(self, settings: SerialSettings | NetworkSessionSettings | DPS150Settings, registry: DeviceRegistry,
                 transport_factory: Callable[..., Transport],
                 *, poll_interval: float, display: bool, refresh_on_connect: bool = False,
                 poll_mode: PollingMode = PollingMode.SLOW, activity_log: ActivityLog | None = None,
                 protect: bool = False, previous_protection: ProtectionStatus | None = None,
                 name_lookup: Callable[[DeviceIdentity, str], str | None] | None = None,
                 unr_lookup: Callable[[DeviceIdentity, str], UNRPolicy] | None = None,
                 dps150_cc_lookup: Callable[[DeviceIdentity, str], DPS150CCPolicy] | None = None):
        self.settings = settings
        self.activity_log = activity_log
        self.session_id = uuid4().hex
        self._registry = registry
        self._name_lookup = name_lookup
        self._unr_lookup = unr_lookup
        self._dps150_cc_lookup = dps150_cc_lookup
        self._transport_factory = transport_factory
        self._poll_mode = PollingMode(poll_mode)
        self._interval = validate_poll_interval(poll_interval, self._poll_mode)
        self._display = display
        self._refresh_on_connect = refresh_on_connect
        self._condition = Condition(RLock())
        self.recording = Recording(gap_seconds=max(5.0, poll_interval*3))
        self._snapshot = SessionSnapshot(settings.port, SessionStatus.CONNECTING,
                                         operation="Connect", interface=ConnectionInterface.ETHERNET
                                         if isinstance(settings, NetworkSessionSettings) else ConnectionInterface.USB
                                         if isinstance(settings, DPS150Settings) else ConnectionInterface.RS232)
        self._dps150_driver = None
        # _protect retains its SCPI-only meaning. Binary supervision and
        # single-device profiles never enter a SCPI short-poll/control path.
        self._binary_protect = isinstance(settings, DPS150Settings)
        self._protect = protect and not self._binary_protect
        self._cc_monitor = CCMonitor()
        if self._binary_protect:
            policy = (replace(previous_protection, hardware=None, off_verified=False, auto_thresholds=False)
                      if previous_protection else
                      ProtectionStatus(auto_thresholds=False, cc_enabled=DPS150CCPolicy().enabled,
                                       cc_timeout_ms=DPS150CCPolicy().timeout_ms))
            self._snapshot = replace(self._snapshot, protection=policy)
        elif protect:
            self._snapshot = replace(self._snapshot, protection=
                replace(previous_protection, hardware=None, off_verified=False) if previous_protection else ProtectionStatus())
        self._dual = None
        self._stop = False
        self._request: _Request | None = None
        self._running = False
        self._profile_token = None
        self._protection_uncertain = False
        self._expected_control = None
        self._failure_event = None
        self._active_trip_event = None
        self._thread = Thread(target=self._worker, name=f"PowerSupply-{settings.port}", daemon=False)

    @property
    def poll_interval(self) -> float:
        return self._interval

    @property
    def poll_mode(self) -> PollingMode:
        return self._poll_mode

    @property
    def snapshot(self) -> SessionSnapshot:
        with self._condition:
            return self._dual.snapshot() if self._dual else self._snapshot

    @property
    def channel_views(self):
        with self._condition:
            return self._dual.views if self._dual else ()

    def channel_view(self, channel):
        return next(v for v in self.channel_views if v.channel_id == channel)

    def channel_snapshot(self, channel):
        with self._condition:
            if not self._dual:
                raise SessionUnavailable("No multi-channel controller.")
            return self._dual.snapshot(channel)

    @property
    def instrument_observation(self):
        with self._condition:
            return self._dual.observed if self._dual else None

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()

    def _log(self, event, **fields):
        if self.activity_log is not None:
            snapshot = self._snapshot
            self.activity_log.emit(event, port=self.settings.port,
                                   model=snapshot.identity.model if snapshot.identity else None,
                                   device_name=snapshot.device_name, interface=snapshot.interface.value,
                                   session_id=self.session_id, **fields)

    def set_alias(self, alias: str | None) -> None:
        """Change local metadata only; do not queue or send a SCPI operation."""
        alias = normalize_name(alias)
        with self._condition:
            if self._dual:
                return self._dual.set_alias(alias)
            before = self._snapshot
            if before.status != SessionStatus.READY or before.identity is None:
                raise SessionUnavailable("The instrument is no longer connected.")
            if before.alias != alias:
                self._publish(alias=alias)
                self._log("device_renamed", previous_name=before.device_name,
                          previous_alias=before.alias, alias=alias)

    def _log_context(self, event="session_context"):
        with self._condition:
            if self._dual:
                return self._dual.log_context()
            s = self._snapshot
            connection = ({"host": self.settings.network.host, "tcp_port": self.settings.network.port}
                          if isinstance(self.settings, NetworkSessionSettings) else
                          {"baudrate": 115200, "framing": "8N1", "rtscts": True, "protocol": "DPS150 binary"}
                          if isinstance(self.settings, DPS150Settings) else
                          {"baudrate": self.settings.baudrate,
                           "framing": f"{self.settings.bytesize}{self.settings.parity}{self.settings.stopbits}",
                           "dsrdtr": self.settings.dsrdtr,
                           "port_settle_ms": self.settings.port_settle_ms,
                           "remote_settle_ms": self.settings.remote_settle_ms,
                           "scpi_delay_ms": self.settings.scpi_delay_ms})
            self._log(event, status=s.status.value,
                      identity=asdict(s.identity) if s.identity else None,
                      polling_mode=self._poll_mode.value, polling_delay_ms=self._interval * 1000,
                      response_timeout_s=self.settings.timeout, **connection,
                      refresh_on_connect=self._refresh_on_connect,
                      protection=asdict(s.protection) if s.protection else None)

    def _log_state(self, state, *, sample=None, full_state_timestamp=None, event="measurement", **fields):
        if self.activity_log is None or not self.activity_log.status.accepting:
            return
        if event == "measurement" and not self.activity_log.wants_measurement(self.session_id):
            return
        self._log(event, sample=sample,
                  sampled_at_local=state.timestamp_utc.astimezone().isoformat(timespec="microseconds"),
                  voltage_v=state.measured_voltage, current_a=state.measured_current,
                  power_w=state.measured_power, output_enabled=state.output_enabled,
                  voltage_setpoint_v=state.voltage_setpoint, current_limit_a=state.current_limit,
                  output_range=state.output_range.value, regulation_mode=state.regulation_mode.value,
                  faults=state.faults, condition_register=state.condition_register,
                  full_state_at_local=full_state_timestamp.astimezone().isoformat(timespec="microseconds") if full_state_timestamp else None,
                  **fields)

    def _start(self) -> None:
        self._log_context("connect_requested")
        self._thread.start()

    @staticmethod
    def _binary_observations(raw):
        return tuple(ConfigurationObservation(p.number, p.voltage, p.current,
                    OutputRange.FIXED, raw.received_utc, "read") for p in raw.presets)

    def _publish(self, **changes) -> None:
        with self._condition:
            previous = self._snapshot
            if self._dps150_driver is not None and "state" in changes:
                raw = self._dps150_driver.last_snapshot
                changes["dps150"] = (raw if changes["state"] is not None and raw is not None
                                     and raw.received_utc == changes["state"].timestamp_utc else None)
                # Every genuine full DPS snapshot already contains M1–M6.
                # Publish atomic V/I + memory together, never SCPI-style
                # recall scanning or a separate read of each slot.
                observed = changes["dps150"]
                changes["memory"] = (tuple(MemorySlotInfo(p.number, False) for p in observed.presets)
                                     if observed is not None else ())
                changes["configurations"] = (self._binary_observations(observed)
                                             if observed is not None else ())
            self._snapshot = replace(previous, **changes)
            current = self._snapshot
            if current.status != SessionStatus.READY:
                self.recording.stop()
            elif current.samples > previous.samples and current.state is not None:
                state = current.state
                self.recording.append(state.timestamp_utc.timestamp(),
                                      state.measured_voltage, state.measured_current)
            if current.identity is not None and current.identity != previous.identity:
                self._log_context("identified")
            if current.status != previous.status or current.error != previous.error:
                self._log("session_status", status=current.status.value, error=current.error)
            if current.operation != previous.operation:
                self._log("operation", operation=current.operation)
            if (current.state is not None and current.state is not previous.state
                    and self.activity_log is not None and self.activity_log.status.accepting):
                def controls(state):
                    if state is None:
                        return None
                    return dict(output_enabled=state.output_enabled,
                                voltage_setpoint_v=state.voltage_setpoint,
                                current_limit_a=state.current_limit,
                                output_range=state.output_range.value,
                                regulation_mode=state.regulation_mode.value,
                                condition_register=state.condition_register, faults=state.faults)
                observed = controls(current.state)
                if observed != controls(previous.state):
                    self._log("state_changed", **observed, verification_pending=current.verification_pending)
            if current.samples > previous.samples and current.state is not None:
                self._log_state(current.state, sample=current.samples,
                                full_state_timestamp=current.full_state_timestamp)
            self._condition.notify_all()

    def start_recording(self) -> None:
        with self._condition:
            if self._stop or self._snapshot.status != SessionStatus.READY:
                raise SessionUnavailable("Recording requires a connected device.")
            self.recording.start()
            self._log("graph_run")

    def stop_recording(self) -> None:
        self.recording.stop()
        self._log("graph_stop")

    def clear_recording(self) -> None:
        self.recording.clear()
        self._log("graph_clear")

    def _progress(self, event: ReadingProgress | MemoryProgress) -> None:
        self._publish(progress=event)

    @property
    def profile_reserved(self) -> bool:
        with self._condition:
            return self._profile_token is not None

    def reserve_profile(self, *, allow_binary=False):
        """Exclusive physical-session ownership for an output profile."""
        with self._condition:
            controller = self._dual or self
            snap = self.snapshot
            binary_supported = (allow_binary is True and self._binary_protect and snap.profile is not None
                                and snap.profile.capabilities.binary_thresholds and snap.dps150 is not None)
            if (not (self._protect or binary_supported) or self._stop or snap.status != SessionStatus.READY
                    or snap.operation is not None or snap.verification_pending
                    or controller._request is not None or controller._running
                    or self._profile_token is not None):
                raise SessionBusy("Power profile requires an idle, protected READY session.")
            self._profile_token = object()
            return self._profile_token

    @contextmanager
    def profile_access(self, token):
        with self._condition:
            if self._profile_token is None or self._profile_token is not token:
                raise SessionBusy("Profile no longer owns this session.")
        context = _profile_access.set(token)
        try:
            yield
        finally:
            _profile_access.reset(context)

    def _check_profile_access(self):
        # Caller holds the physical session condition lock.
        if self._profile_token is not None and _profile_access.get() is not self._profile_token:
            raise SessionBusy("Output profile owns this instrument. Stop the profile first.")

    def release_profile(self, token):
        with self._condition:
            if self._profile_token is not token:
                raise SessionBusy("Invalid profile reservation.")
            self._profile_token = None
            self._condition.notify_all()

    def cancel_profile_queued(self, token, future):
        """Remove only this profile's not-yet-dispatched command atomically."""
        with self._condition:
            if self._profile_token is not token:
                return False
            controller = self._dual or self
            pending = controller._request
            if pending is None or (pending[4] if self._dual else pending.future) is not future:
                return False  # already dispatched; wait for bounded completion
            controller._request = None
            if self._dual:
                controller.status(operation=None, progress=None)
                controller.log("command_result", channel=pending[0], command=pending[1], outcome="cancelled")
            else:
                self._publish(operation=None, progress=None)
                self._log("command_result", command=pending.name, command_id=pending.command_id, outcome="cancelled")
        future.cancel()
        return True

    def request_disconnect(self) -> None:
        """Stop after the currently executing bounded operation; cancel queued work."""
        pending = None
        with self._condition:
            self._check_profile_access()
            if self._dual:
                return self._dual.request_disconnect()
            if self._snapshot.status in (SessionStatus.ERROR, SessionStatus.DISCONNECTED):
                return
            if not self._stop:
                self._log("disconnect_requested")
            self._stop = True
            pending, self._request = self._request, None
            self._publish(status=SessionStatus.DISCONNECTING, progress=None)
        if pending is not None:
            pending.future.cancel()
            self._log("command_result", command=pending.name, command_id=pending.command_id,
                      outcome="cancelled", error="Disconnected before execution.")

    def join(self, timeout: float | None = None) -> bool:
        """Wait for worker exit (and serial close). Not for use on the GUI thread."""
        self._thread.join(timeout)
        return not self.alive

    def _binary_trip_blocks(self, name):
        return (self._binary_protect and self.snapshot.protection.trip_reason
                and name in ("Output ON", "Setpoints", "Set DPS-150 protection",
                             "Set CC protection", "Range", "Save slot", "Recall slots"))

    def _submit(self, name: str, fn: Callable[[PowerSupplyDriver], _Result], *, start_capture=False,
                parameters=None) -> Future:
        with self._condition:
            if self._dual:
                raise ControlRejected("Select an individual channel for this instrument.")
            command_id = uuid4().hex
            self._log("command_requested", command=name, command_id=command_id, parameters=parameters or {})
            try:
                self._check_profile_access()
                if self._stop or self._snapshot.status != SessionStatus.READY:
                    raise SessionUnavailable(f"{self.settings.port}: session is not READY.")
                if (self._protect and self._snapshot.protection.trip_reason and
                        name in ("Output ON", "Range", "Save slot", "Recall slots", "Refresh configurations")):
                    raise SessionUnavailable("TRIPPED: reset protection first.")
                if self._binary_trip_blocks(name):
                    raise ControlRejected("TRIPPED: reset protection first.")
                if self._request is not None or self._running:
                    raise SessionBusy(f"{self.settings.port}: another command is in progress.")
            except (SessionUnavailable, ControlRejected) as exc:
                self._log("command_result", command=name, command_id=command_id,
                          outcome="rejected", error=str(exc))
                raise
            future = Future()
            if start_capture:
                if not self.recording.status()[0]:
                    self.recording.start()
                    state = self._snapshot.state
                    # Record a real cached pre-ON measurement, never fabricate a sample.
                    if (self._protect or self._binary_protect) and state is not None and not self._snapshot.verification_pending:
                        self.recording.append(state.timestamp_utc.timestamp(),
                                              state.measured_voltage, state.measured_current)
                    self._log("graph_run", automatic=True)
            self._request = _Request(name, fn, future, command_id, monotonic())
            self._publish(operation=name, error=None, progress=None)
            return future

    @staticmethod
    def _state_result(state: DeviceState) -> _Result:
        return _Result(value=state, state=state)

    def refresh(self) -> Future[DeviceState]:
        return self._submit("Read state", lambda d: self._state_result(d.read_state()))

    def _confirmed_state(self, d, *, for_enable=False):
        """Use a recent observed snapshot, otherwise refresh before mutation."""
        snap = self.snapshot
        limit = max(2.5, self._interval * 1.5)
        now = datetime.now(timezone.utc)
        fresh = (snap.state is not None and snap.full_state_timestamp is not None
                 and not snap.verification_pending
                 and (now-snap.state.timestamp_utc).total_seconds() <= limit
                 and (now-snap.full_state_timestamp).total_seconds() <= limit)
        if not fresh or (for_enable and self._protection_uncertain):
            state = self._observe(d, d.read_state())
            self._publish(state=state, samples=self.snapshot.samples+1,
                          full_state_timestamp=state.timestamp_utc, verification_pending=False)
            if for_enable:
                self._read_protection(d)
        else:
            state = snap.state
        return state

    def get_setpoints(self) -> Future[DeviceState]:
        def run(d):
            if isinstance(d, FnirsiDPS150Driver):
                return self._state_result(d.read_state())
            before = self.snapshot.state
            state = d.read_setpoints_only(before)
            if (state.voltage_setpoint, state.current_limit) != (before.voltage_setpoint, before.current_limit):
                self._protection_uncertain = True
            return _Result(value=state, state=state, partial=True, await_measurements=False,
                           refresh_now=state.output_enabled)
        return self._submit("Get setpoints", run)

    def _update_protection(self, **changes):
        if self._protect or self._binary_protect:
            previous = self.snapshot.protection
            updated = replace(previous, **changes)
            if updated != previous:
                self._publish(protection=updated)
                self._log("protection_status", **asdict(updated))

    def _read_protection(self, d):
        if self._protect:
            hardware = d.read_protection()
            self._update_protection(hardware=hardware)
            self._protection_uncertain = False
            return hardware

    def get_hardware_protection(self) -> Future[HardwareProtection]:
        """Read actual protection without changing output or thresholds."""
        if not self._protect:
            raise ControlRejected("Protection not enabled for this session.")
        return self._submit("Read hardware protection",
                            lambda d: _Result(value=self._read_protection(d)))

    def validate_dps150_profile(self, pairs):
        """Single read-only command, executed under the normal reservation."""
        if not self._binary_protect:
            raise ControlRejected("DPS-150 profile validation requires a binary session.")
        pairs = tuple(pairs)
        def run(d):
            raw = d.validate_profile_pairs(pairs)
            return _Result(value=raw, state=d.device_state(raw))
        return self._submit("Validate binary profile", run)

    def validate_profile_voltage_window(self, minimum, maximum):
        """Read dynamic N5700 voltage limits without changing any settings."""
        def run(d):
            d.validate_profile_voltage_window(minimum, maximum, self.snapshot.protection.hardware)
            return _Result(value=True)
        return self._submit("Validate profile voltage window", run)

    def _observe(self, d, state, *, sampled=True):
        if self._binary_protect:
            return self._observe_binary(d, state)
        if not self._protect:
            return state
        settings = self.snapshot.protection
        if settings.trip_reason:
            # A hardware/front-panel change must not re-energize a latched session.
            if state.output_enabled:
                return self._shutdown_trip(d, state, settings.trip_reason, sampled=sampled)
            self.recording.confirm_event(self._active_trip_event, off_verified=True)
            self._update_protection(off_verified=True)
            return state
        reason = self._cc_monitor.observe(state, settings, monotonic())
        return self._shutdown_trip(d, state, reason, sampled=sampled) if reason else state

    def _latch_binary_trip(self, reason, state=None):
        """One latch and one marker (when recording); use only actual samples."""
        if self.snapshot.protection.trip_reason is not None:
            return
        self._cc_monitor.reset()
        detection = datetime.now(timezone.utc).timestamp()
        sample = (state.timestamp_utc.timestamp(), state.measured_voltage,
                  state.measured_current, state.measured_power) if state is not None else None
        self._active_trip_event = self.recording.add_event(detection, reason, sample=sample)
        self._update_protection(trip_reason=reason, off_verified=False)
        self._log("protection_trip", reason=reason,
                  output_enabled=state.output_enabled if state is not None else None,
                  condition_register=state.condition_register if state is not None else None,
                  faults=state.faults if state is not None else None,
                  regulation_mode=state.regulation_mode.value if state is not None else None,
                  voltage_v=state.measured_voltage if state is not None else None,
                  current_a=state.measured_current if state is not None else None)

    def _confirm_binary_off(self, verified):
        self.recording.confirm_event(self._active_trip_event, off_verified=verified)
        previous = self.snapshot.protection.off_verified
        self._update_protection(off_verified=verified)
        if verified != previous:
            self._log("protection_shutdown", output_off_verified=verified)

    def _latch_binary_failure(self, driver):
        raw = driver.failure_observation
        if raw is not None:
            state = driver.device_state(raw)
            reason = ", ".join(state.faults) or "COMMUNICATION / VERIFICATION FAILURE"
            self._latch_binary_trip(reason, state)
        else:
            self._latch_binary_trip("COMMUNICATION / VERIFICATION FAILURE")
        # Loss of a fresh reply invalidates previous confirmation until the
        # failure shutdown path establishes another real OFF flag.
        self._confirm_binary_off(False)

    def _observe_binary(self, d, state):
        settings = self.snapshot.protection
        reason = settings.trip_reason
        if not reason:
            reason = self._cc_monitor.observe(state, settings, monotonic())
            if not reason:
                return state
            self._latch_binary_trip(reason, state)
        if not state.output_enabled:
            # Already OFF (including hardware that shut itself down), so no
            # redundant OFF packet or speculative hardware fault clear.
            self._confirm_binary_off(True)
            return state
        self._confirm_binary_off(False)
        # Preserve an actual ON sample and explicitly avoid a SCPI status
        # pre-read/partial synthetic state. The driver owns the OFF packet.
        self._publish(state=state, samples=self.snapshot.samples+1,
                      full_state_timestamp=state.timestamp_utc)
        try:
            after = d.shutdown_observed_trip(state)
            if after.output_enabled:
                raise CommandVerificationError("Output resumed after trip shutdown.")
        except Exception:
            self._confirm_binary_off(False)
            raise
        self._confirm_binary_off(True)
        return after

    def _shutdown_trip(self, d, state, reason, *, sampled=True):
        # One event per latch, even if OFF enforcement must be repeated.
        # A status-only observation has no new measurement; never attach stale V/I.
        fresh = sampled and isinstance(state, DeviceState)
        detection = datetime.now(timezone.utc).timestamp()
        if not self.snapshot.protection.trip_reason:
            sample = (state.timestamp_utc.timestamp(), state.measured_voltage,
                      state.measured_current, state.measured_power) if fresh else None
            self._active_trip_event = self.recording.add_event(detection, reason, sample=sample)
        event_id = self._active_trip_event
        self._update_protection(trip_reason=reason, off_verified=False)
        self._log("protection_trip", reason=reason, output_enabled=state.output_enabled,
                  condition_register=state.condition_register,
                  faults=state.faults, regulation_mode=state.regulation_mode.value,
                  voltage_v=state.measured_voltage if fresh else None,
                  current_a=state.measured_current if fresh else None)
        # Preserve the last genuinely acquired energized sample before OFF.
        if fresh:
            self._publish(state=state, samples=self.snapshot.samples+1)
        try:
            d.set_output(False)
            self.recording.confirm_event(event_id, off_verified=True)
            self._update_protection(off_verified=True)
            partial = state if isinstance(state, DeviceState) else self.snapshot.state
            if partial is not None:
                self._publish(state=replace(partial, output_enabled=False, regulation_mode=RegulationMode.OFF),
                              verification_pending=True)
            self._log("protection_shutdown", output_off_verified=True)
            after = d.read_state()
            if after.output_enabled:
                raise RuntimeError("Output resumed after protection shutdown.")
        except Exception as exc:
            self.recording.confirm_event(event_id, off_verified=False)
            self._update_protection(off_verified=False)
            self._log("protection_shutdown", output_off_verified=False, error=str(exc))
            raise RuntimeError(f"TRIPPED: {reason}; output OFF NOT confirmed: {exc}") from exc
        try:
            if d.profile.capabilities.beep:
                d.beep()
        except Exception as exc:
            self._log("protection_beep_error", error=str(exc))
            # A failed serial command may leave an uncertain stream; fail closed.
            raise
        return after

    def set_software_protection(self, *, enabled: bool, timeout_ms: int,
                                unr_policy: UNRPolicy | None = None) -> Future:
        validate_timeout(timeout_ms)
        if not (self._protect or self._binary_protect):
            raise ControlRejected("Protection not enabled for this session.")
        if not isinstance(enabled, bool):
            raise ControlRejected("CC enable must be Boolean.")
        def run(d):
            # Apply a binary policy only after a fresh observation under the
            # old policy. A due trip cannot be erased by changing its timer.
            state = (self._observe(d, d.read_state()) if self._binary_protect
                     else self._confirmed_state(d))
            if self.snapshot.protection.trip_reason:
                raise ControlRejected("Reset trip before changing CC settings.")
            policy = self.snapshot.protection
            changes = {"cc_enabled": enabled, "cc_timeout_ms": timeout_ms}
            if unr_policy is not None:
                if not hasattr(d, "apply_unr_policy") or not isinstance(unr_policy, UNRPolicy):
                    raise ControlRejected("UNR settings are unsupported by this instrument.")
                if state.output_enabled and unr_policy != policy.unr_policy:
                    raise ControlRejected("Switch output OFF before changing UNR protection.")
                d.apply_unr_policy(unr_policy)
                changes["unr_policy"] = unr_policy
            self._update_protection(**changes)
            if (policy.cc_enabled, policy.cc_timeout_ms) != (enabled, timeout_ms):
                self._cc_monitor.reset()
            # Binary result is a genuine snapshot; the common result path
            # observes it under the new policy and immediately polls again.
            return (_Result(value=state, state=state, refresh_now=True) if self._binary_protect
                    else _Result(value=state, refresh_now=True))
        return self._submit("Set CC protection", run, parameters={"enabled": enabled, "timeout_ms": timeout_ms,
                                                               "unr_policy": asdict(unr_policy) if unr_policy else None})

    def set_hardware_protection(self, hardware: HardwareProtection, *, auto_thresholds: bool) -> Future:
        if not self._protect:
            raise ControlRejected("Protection not enabled for this session.")
        def run(d):
            state = self._confirmed_state(d)
            if self.snapshot.protection.trip_reason:
                raise ControlRejected("Reset trip before changing hardware protection.")
            state = d.read_setpoints_only(state)
            actual = d.set_protection(hardware, voltage=state.voltage_setpoint, current=state.current_limit, verified_before=state)
            self._update_protection(hardware=actual, auto_thresholds=bool(auto_thresholds))
            self._protection_uncertain = False
            return _Result(value=state, refresh_now=True)
        return self._submit("Set hardware protection", run, parameters={
            **asdict(hardware), "auto_thresholds": auto_thresholds})

    def reset_trip(self) -> Future:
        if not (self._protect or self._binary_protect) or not self.snapshot.protection.trip_reason:
            raise ControlRejected("No latched protection trip.")
        def run(d):
            if self._binary_protect:
                state = d.reset_software_latch_preflight()
            else:
                state = d.clear_protection_trip()
                self._read_protection(d)
            self._cc_monitor.reset()
            self._active_trip_event = None
            self._update_protection(trip_reason=None, off_verified=True)
            self._log("protection_reset", output_off_verified=True)
            return self._state_result(state)
        return self._submit("Reset trip", run)

    def set_setpoints(self, *, voltage: float | None = None,
                      current: float | None = None, allow_live: bool = False,
                      expected_output: bool | None = None,
                      expected_range: OutputRange | None = None, profile_guard=None) -> Future[DeviceState]:
        def run(d):
            if self._protect:
                before = self._confirmed_state(d)
                observed = d.read_control_state(before)
                observed = self._observe(d, observed, sampled=False)
                before = replace(observed, output_range=d._read_range())
                if expected_output is not None and before.output_enabled != expected_output:
                    raise ControlRejected("Output changed since request.")
                if expected_range is not None and before.output_range != expected_range:
                    raise ControlRejected("Range changed since request.")
                v = before.voltage_setpoint if voltage is None else voltage
                i = before.current_limit if current is None else current
                d._validate_setpoints(v, i, before.output_range)
                # Use the last confirmed policy. The GUI can propose new
                # thresholds, but this command never programs protection.
                settings = self.snapshot.protection
                hw = settings.hardware
                if settings.trip_reason and before.output_enabled:
                    raise ControlRejected("Output must be OFF after trip.")
                hw.check_setpoints(v, i)
                state = d.set_setpoints(voltage=voltage, current=current, allow_live=allow_live,
                             expected_output=expected_output, expected_range=expected_range,
                             verified_before=before, compact=True)
                return _Result(value=state, state=state, partial=True, verify_after="status")
            return self._state_result(d.set_setpoints(voltage=voltage, current=current, allow_live=allow_live,
                            expected_output=expected_output, expected_range=expected_range,
                            **({"profile_guard": profile_guard} if self._binary_protect and profile_guard is not None else {})))
        return self._submit("Setpoints", run,
            parameters={"voltage_v": voltage, "current_limit_a": current, "allow_live": allow_live,
                        "expected_output": expected_output, "expected_range": expected_range})

    def set_range(self, output_range: OutputRange) -> Future[DeviceState]:
        def run(d):
            if not self._protect:
                return self._state_result(d.set_range(output_range))
            before = self._confirmed_state(d)
            if self.snapshot.protection.trip_reason:
                raise ControlRejected("TRIPPED: reset protection first.")
            state = d.set_range(output_range, verified_before=before, compact=True)
            return _Result(value=state, state=state, partial=True, verify_after="status")
        return self._submit("Range", run, parameters={"range": output_range})

    def set_output(self, enabled: bool, *, confirm_output_on: bool = False,
                   expected_voltage: float | None = None,
                   expected_current: float | None = None,
                   expected_range: OutputRange | None = None,
                   auto_record: bool = False, profile_guard=None) -> Future[DeviceState]:
        if not isinstance(enabled, bool):
            raise ControlRejected("Output state must be a Boolean.")
        if enabled and confirm_output_on is not True:
            raise ControlRejected("Enabling output requires explicit confirmation.")

        def pre_enable(state: DeviceState) -> None:
            # Use the actual fully verified pre-ON acquisition already made by
            # the driver, without querying the instrument a second time.
            self._publish(state=state, samples=self.snapshot.samples+1,
                          full_state_timestamp=state.timestamp_utc)

        def run(d: PowerSupplyDriver) -> _Result:
            if self._binary_protect and not enabled:
                # Observe the actual pre-OFF flag and any fault before the
                # instrument can clear it on OFF. Reuse that same observation
                # for shutdown rather than issuing a second preflight.
                before = self._observe(d, d.read_state())
                if before.output_enabled:
                    before = d.shutdown_observed_trip(before)
                return self._state_result(before)
            if self._protect:
                if not enabled:
                    # Never insert a pre-read ahead of OFF. The last measured
                    # values are marked stale until a real background acquisition.
                    state = d.switch_output_quick(False, self.snapshot.state)
                    return _Result(value=state, state=state, partial=True, verify_after="output")
                before = self._confirmed_state(d, for_enable=True)
                p = self.snapshot.protection
                if p.trip_reason or before.faults or before.regulation_mode == RegulationMode.UNKNOWN:
                    raise ControlRejected("Output enable blocked by trip, fault or unknown state.")
                if expected_voltage is None or expected_current is None:
                    raise ControlRejected("Enabling requires expected setpoints.")
                if expected_range is not None and before.output_range != expected_range:
                    raise ControlRejected("Range changed since output request.")
                d._validate_setpoints(expected_voltage, expected_current, before.output_range)
                d._validate_readback_setpoints(before)
                try:
                    d._verify_setpoints(before, expected_voltage, expected_current)
                except CommandVerificationError as exc:
                    raise ControlRejected(str(exc)) from exc
                p.hardware.check_setpoints(before.voltage_setpoint, before.current_limit)
                if before.output_enabled:
                    return _Result(value=before)
                try:
                    state = d.switch_output_quick(True, before)
                finally:
                    # N5700 startup trace is status-only, captured from
                    # existing queries; do not issue extra SCPI requests.
                    trace = getattr(d, "last_enable_trace", ())
                    if trace:
                        self._log("output_enable_trace", samples=trace,
                                  preflight_ms=d.last_enable_preflight_ms,
                                  retry_budget_ms=d.startup_settle_seconds * 1000,
                                  unr_policy=asdict(d.unr_policy))
                return _Result(value=state, state=state, partial=True, verify_after="all")
            return self._state_result(d.set_output_state(
                enabled, expected_voltage=expected_voltage,
                expected_current=expected_current, expected_range=expected_range,
                before_enable=pre_enable if enabled and auto_record else None,
                **({"profile_guard": profile_guard} if self._binary_protect and profile_guard is not None else {})))

        return self._submit("Output ON" if enabled else "Output OFF", run,
                            start_capture=enabled and auto_record,
                            parameters={"enabled": enabled, "expected_voltage_v": expected_voltage,
                                        "expected_current_a": expected_current, "expected_range": expected_range})

    def read_memory(self, *, display: bool = False) -> Future[tuple[MemorySlotInfo, ...]]:
        def run(d: PowerSupplyDriver) -> _Result:
            if self._binary_protect:
                raw = d.read_snapshot()
                slots = tuple(MemorySlotInfo(p.number, False) for p in raw.presets)
                return _Result(value=slots, state=d.device_state(raw), memory=slots)
            slots = tuple(list_memory(d, display=display, on_progress=self._progress))
            return _Result(value=slots, memory=slots)
        return self._submit("Read memory names", run)

    def _forget_observations(self, slots: Sequence[int]) -> None:
        with self._condition:
            remaining = tuple(item for item in self._snapshot.configurations
                              if item.number not in slots)
            self._publish(configurations=remaining)

    def _remember_observation(self, slot: int, state: DeviceState | RecalledSettings, source: str) -> None:
        with self._condition:
            records = {item.number: item for item in self._snapshot.configurations}
            records[slot] = ConfigurationObservation.from_state(slot, state, source)
            self._publish(configurations=tuple(records[n] for n in sorted(records)))
            if isinstance(state, RecalledSettings):
                self._log("memory_observation", slot=slot, source=source,
                          sampled_at_local=state.timestamp_utc.astimezone().isoformat(timespec="microseconds"),
                          voltage_setpoint_v=state.voltage_setpoint, current_limit_a=state.current_limit,
                          output_range=state.output_range.value, output_enabled=state.output_enabled,
                          condition_register=state.condition_register, faults=state.faults,
                          regulation_mode=state.regulation_mode.value)
            else:
                self._log_state(state, full_state_timestamp=state.timestamp_utc,
                                event="memory_observation", slot=slot, source=source)

    def save_slot(self, slot: int, *, confirm_overwrite: bool = False,
                  expected=None, expected_working=None) -> Future[DeviceState]:
        def run(d: PowerSupplyDriver) -> _Result:
            if self._binary_protect:
                state = d.save_memory_slot(slot, confirm_overwrite=confirm_overwrite,
                                           expected=expected, expected_working=expected_working)
                self._log("memory_observation", slot=slot, source="save",
                          voltage_setpoint_v=state.voltage_setpoint, current_limit_a=state.current_limit)
                return self._state_result(state)
            # A failed overwrite can leave content uncertain. Drop previous observation.
            if confirm_overwrite is True:
                self._forget_observations((slot,))
            state = d.save_memory_slot(slot, confirm_overwrite=confirm_overwrite)
            self._remember_observation(slot, state, "save")
            return self._state_result(state)
        return self._submit("Save slot", run, parameters={"slot": slot})

    def recall_slots(self, slots: Sequence[int], *, confirm_unloaded: bool = False,
                     display: bool = False, expected=None) -> Future[tuple[RecalledSlot, ...]]:
        selected = tuple(slots)
        def run(d: PowerSupplyDriver) -> _Result:
            if self._binary_protect:
                if len(selected) != 1:
                    raise ControlRejected("Recall exactly one DPS-150 memory slot.")
                slot = selected[0]
                state = d.recall_memory_slot(slot, confirm_unloaded=confirm_unloaded, expected=expected)
                self._log("memory_observation", slot=slot, source="recall",
                          voltage_setpoint_v=state.voltage_setpoint, current_limit_a=state.current_limit)
                return _Result(value=(RecalledSlot(slot, state),), state=state)
            if confirm_unloaded is True:
                self._forget_observations(selected)
            def completed(r):
                self._remember_observation(r.number, r.state, "recall")
                if self._protect:
                    self._observe(d, r.state)
                    if self.snapshot.protection.trip_reason:
                        raise ControlRejected("Recall stopped: protection tripped.")
            result = tuple(recall_slots(d, selected, confirm_unloaded=confirm_unloaded,
                                        display=display, on_progress=self._progress,
                                        on_slot=completed))
            return _Result(value=result, state=result[-1].state)
        return self._submit("Recall slots", run, parameters={"slots": selected})

    def _scan_configurations(self, d: PowerSupplyDriver, *, display: bool) -> _Result:
        if not d.profile.capabilities.has_memory:
            raise ControlRejected("Saved configurations are not supported for this driver.")
        slots = tuple(range(1, d.profile.memory_locations + 1))
        self._forget_observations(slots)

        def before_slot(slot: int) -> None:
            with self._condition:
                if self._stop:
                    raise ControlRejected("Configuration refresh cancelled.")

        def completed(r: RecalledSlot) -> None:
            self._remember_observation(r.number, r.state, "recall")
            if self._protect:
                self._observe(d, r.state, sampled=isinstance(r.state, DeviceState))
                if self.snapshot.protection.trip_reason:
                    raise ControlRejected("Refresh stopped: protection tripped.")
            info = d.read_memory_slot(r.number)
            with self._condition:
                names = {item.number: item for item in self._snapshot.memory}
                names[info.number] = info
                self._publish(memory=tuple(names[n] for n in sorted(names)))

        result = tuple(recall_slots(d, slots, confirm_unloaded=True,
                                    display=display, on_progress=self._progress,
                                    on_slot=completed, before_slot=before_slot, settings_only=self._protect))
        # Every recalled slot was verified OFF. Do not enable the output.
        self._publish(operation="Set 0 V / 0.1 A", progress=None)
        # Guard the final setpoint write against unexpected controls again,
        # but read only controls before it; final verification is still strict.
        before = d.read_recalled_settings() if self._protect else None
        if before is not None:
            self._observe(d, before, sampled=False)
            if self.snapshot.protection.trip_reason:
                raise ControlRejected("Refresh stopped: protection tripped.")
        state = d.set_setpoints(voltage=REFRESH_VOLTAGE, current=REFRESH_CURRENT, expected_output=False,
                                expected_range=result[-1].state.output_range,
                                verified_before=before)
        return _Result(value=result, state=state)

    def refresh_configurations(self, *, confirm_unloaded: bool = False,
                               display: bool = True) -> Future[tuple[RecalledSlot, ...] | tuple[ConfigurationObservation, ...]]:
        if self._binary_protect:
            def read_binary(d):
                raw = d.read_snapshot()
                return _Result(value=self._binary_observations(raw), state=d.device_state(raw))
            return self._submit("Refresh configurations", read_binary)
        if confirm_unloaded is not True:
            raise ControlRejected("Explicit unloaded-bench confirmation required.")
        return self._submit("Refresh configurations",
                            lambda d: self._scan_configurations(d, display=display))

    def _identification_dwell(self, d):
        if not self._protect:
            sleep(1.0)
            return
        deadline = monotonic() + 1.0
        while monotonic() < deadline:
            state = self._observe(d, d.read_state())
            self._publish(state=state, samples=self.snapshot.samples+1,
                          full_state_timestamp=state.timestamp_utc)
            if self.snapshot.protection.trip_reason or self._stop:
                break
            sleep(min(self._interval, max(0, deadline-monotonic())))

    def get_dps150_protection(self) -> Future[DPS150Protection]:
        def run(d):
            if not isinstance(d, FnirsiDPS150Driver):
                raise ControlRejected("Binary protection controls require DPS-150.")
            raw = d.read_thresholds()
            return _Result(value=DPS150Protection.from_snapshot(raw), state=d.device_state(raw))
        return self._submit("Get DPS-150 protection", run)

    def set_dps150_protection(self, desired: DPS150Protection, *, expected: DPS150Protection) -> Future[DPS150Protection]:
        def run(d):
            if not isinstance(d, FnirsiDPS150Driver):
                raise ControlRejected("Binary protection controls require DPS-150.")
            raw = d.set_thresholds(desired, expected=expected)
            return _Result(value=DPS150Protection.from_snapshot(raw), state=d.device_state(raw))
        return self._submit("Set DPS-150 protection", run, parameters={
            "desired": asdict(desired), "expected": asdict(expected)})

    def read_error(self) -> Future[ScpiError]:
        def run(d):
            if isinstance(d, FnirsiDPS150Driver):
                raise ControlRejected("DPS-150 has no SCPI error queue.")
            entry = d.read_error()
            self._log("instrument_error_read", code=entry.code, message=entry.message)
            return _Result(value=entry, refresh_now=True)
        return self._submit("Read error", run)

    def say_hello(self) -> Future[bool]:
        def run(d: PowerSupplyDriver) -> _Result:
            if not d.show_message("HELLO WORLD"):
                raise ControlRejected("Instrument display is OFF; it was not enabled automatically.")
            try:
                self._identification_dwell(d)
            finally:
                d.clear_message()
            return _Result(value=True, state=d.read_state())
        return self._submit("Say Hello", run)

    def say_beep(self) -> Future[None]:
        def run(d: PowerSupplyDriver) -> _Result:
            shown = d.show_message("BEEP")
            try:
                d.beep()
                if shown:
                    self._identification_dwell(d)
            finally:
                if shown:
                    d.clear_message()
            return _Result(state=d.read_state())
        return self._submit("Say BEEP", run)

    def _finish_request(self, req: _Request, result: _Result | None,
                        error: Exception | None, **diagnostics) -> None:
        with self._condition:
            self._running = False
            updates = dict(operation=None, progress=None)
            if error is not None:
                updates["error"] = str(error)
            if result is not None:
                if result.state is not None:
                    updates["state"] = result.state
                    updates["verification_pending"] = result.partial and result.await_measurements
                    if result.partial and result.verify_after == "status":
                        updates["full_state_timestamp"] = datetime.now(timezone.utc)
                    if not result.partial:
                        updates["full_state_timestamp"] = result.state.timestamp_utc
                        updates["samples"] = self._snapshot.samples + 1
                if result.memory is not None:
                    updates["memory"] = result.memory
            self._publish(**updates)
            self._log("command_result", command=req.name, command_id=req.command_id,
                      outcome="completed" if error is None else "rejected", error=str(error) if error else None, **diagnostics)
        # Completing a Future may invoke arbitrary callbacks; never hold locks.
        if error is None:
            req.future.set_result(result.value)
        else:
            req.future.set_exception(error)

    def _initialise(self, driver: PowerSupplyDriver) -> None:
        self._publish(operation="Read initial state")
        # Fast preflight only for protected GUI sessions. Never animate a live output.
        if self._protect:
            if self._display:
                output = driver._read_output()
                condition = driver._read_condition()
                mode, faults = driver.decode_condition(output, condition)
                safe_to_animate = not (output or faults or mode == RegulationMode.UNKNOWN
                                       or self.snapshot.protection.trip_reason)
                state = acquire_state(driver, display=safe_to_animate, on_progress=self._progress)
            else:
                state = acquire_state(driver, display=False, on_progress=self._progress)
        else:
            state = acquire_state(driver, display=self._display, on_progress=self._progress)
        self._log_state(state, full_state_timestamp=state.timestamp_utc, event="initial_observation")
        if self._protect:
            state = self._observe(driver, state)
        with self._condition:
            if self._stop:
                return
        warning = None
        if self._protect:
            self._read_protection(driver)
        protection = self.snapshot.protection
        skip_scan = bool(protection is not None and protection.trip_reason)
        if self._refresh_on_connect and not state.output_enabled and not skip_scan:
            self._publish(operation="Refresh configurations", progress=None)
            try:
                result = self._scan_configurations(driver, display=self._display)
            except ControlRejected:
                with self._condition:
                    if self._stop:
                        return
                raise
            state = result.state
            if self._protect:
                state = self._observe(driver, state)
                self._read_protection(driver)
            slots = self.snapshot.memory
        else:
            # An ordinary connection is non-destructive. Never scan an already ON supply.
            self._publish(operation="Read memory names", progress=None)
            slots = tuple(list_memory(driver, display=self._display and not (self._protect and (state.output_enabled or skip_scan)), on_progress=self._progress))
            if self._refresh_on_connect:
                warning = ("Auto-refresh skipped: protection tripped. Disconnect load and confirm before manual refresh."
                           if skip_scan else "Auto-refresh skipped: output already ON. Switch OFF before refresh.")
        with self._condition:
            if not self._stop:
                self._publish(status=SessionStatus.READY, state=state, memory=slots,
                              samples=1, operation=None, progress=None, error=warning, verification_pending=False,
                              full_state_timestamp=state.timestamp_utc)

    def _process(self, driver: PowerSupplyDriver) -> None:
        next_poll = monotonic() + self._interval
        next_full = monotonic() + FULL_POLL_SECONDS
        while True:
            with self._condition:
                while not self._stop and self._request is None and not self._snapshot.verification_pending:
                    remaining = next_poll - monotonic()
                    if remaining <= 0:
                        break
                    self._condition.wait(remaining)
                if self._stop and not self._snapshot.verification_pending:
                    return
                if self._snapshot.verification_pending and (self._request is None or self._request.name != "Output OFF"):
                    request = None
                else:
                    request, self._request = self._request, None
                if request is not None:
                    # This transition is atomic with respect to request_disconnect.
                    if not request.future.set_running_or_notify_cancel():
                        self._publish(operation=None, progress=None)
                        self._log("command_result", command=request.name, command_id=request.command_id,
                                  outcome="cancelled", error="Cancelled before execution.")
                        continue
                    self._running = True
                    self._log("command_started", command=request.name, command_id=request.command_id)
                    started = monotonic()
                    q0, w0 = driver.query_count, driver.write_count

            if request is None:
                previous = self.snapshot.state
                verifying = self.snapshot.verification_pending
                verification_mode = self._expected_control[1] if verifying and self._expected_control else ""
                short = (previous is not None and (
                    (verifying and verification_mode in ("status", "output")) or
                    (not verifying and self._poll_mode == PollingMode.FAST and monotonic() < next_full)))
                def checkpoint():
                    with self._condition:
                        if self._request is not None and self._request.name == "Output OFF":
                            raise _PollInterrupted()
                driver.poll_checkpoint = checkpoint
                observed = False
                try:
                    if self._protect and not verifying and previous is not None:
                        control = driver.read_control_state(previous)
                        # Detect sampled CC/hardware faults before extra measurement
                        # or setpoint queries. The protection OFF path is not cancellable.
                        driver.poll_checkpoint = None
                        state = self._observe(driver, control, sampled=False)
                        observed = True
                        if state is not control:
                            full = True  # shutdown took a fresh strict snapshot
                        else:
                            driver.poll_checkpoint = checkpoint
                            full = not short or control.output_enabled != previous.output_enabled
                            state = driver.read_monitor_sample(control, full=full)
                    else:
                        state = driver.read_fast_state(previous) if short else None
                        full = state is None
                        if full:
                            state = driver.read_state()
                except _PollInterrupted:
                    continue
                finally:
                    driver.poll_checkpoint = None
                unexpected = previous is not None and (
                    state.output_enabled != previous.output_enabled or
                    state.output_range != previous.output_range or
                    state.voltage_setpoint != previous.voltage_setpoint or
                    state.current_limit != previous.current_limit)
                if unexpected and self._protect:
                    self._protection_uncertain = True
                if not observed:
                    state = self._observe(driver, state)
                if verifying and self._expected_control is not None:
                    expected, mode = self._expected_control
                    if not (self._protect and self.snapshot.protection.trip_reason):
                        if state.output_enabled != expected.output_enabled:
                            raise CommandVerificationError("Output changed during background verification.")
                        if mode != "output":
                            if state.output_range != expected.output_range:
                                raise CommandVerificationError("Range changed during background verification.")
                            driver._verify_setpoints(state, expected.voltage_setpoint, expected.current_limit)
                    self._expected_control = None
                if full:
                    next_full = monotonic() + FULL_POLL_SECONDS
                    self._publish(state=state, samples=self.snapshot.samples + 1,
                                  full_state_timestamp=state.timestamp_utc, verification_pending=False)
                else:
                    self._publish(state=state, samples=self.snapshot.samples + 1, verification_pending=False)
            else:
                try:
                    if (self._protect and self.snapshot.protection.trip_reason and
                            request.name in ("Output ON", "Range", "Save slot", "Recall slots", "Refresh configurations")):
                        raise ControlRejected("TRIPPED: reset protection first.")
                    if self._binary_trip_blocks(request.name):
                        raise ControlRejected("TRIPPED: reset protection first.")
                    prior_trip = self.snapshot.protection.trip_reason if (self._protect or self._binary_protect) else None
                    result = request.run(driver)
                    if result.state is not None:
                        original = result.state
                        if not result.partial or result.await_measurements:
                            result.state = self._observe(driver, original, sampled=not result.partial)
                        if result.partial and result.state is not original:
                            # Trip shutdown returned a fresh full acquisition.
                            result.partial = False
                            result.verify_after = False
                        if isinstance(result.value, DeviceState):
                            result.value = result.state
                        if self._protect and request.name in ("Recall slots", "Refresh configurations"):
                            self._read_protection(driver)
                        if ((self._protect or self._binary_protect) and self.snapshot.protection.trip_reason and
                                (request.name == "Output ON" or (request.name == "Setpoints" and not prior_trip))):
                            raise ControlRejected(f"TRIPPED: {self.snapshot.protection.trip_reason}; output stopped.")
                except ControlRejected as exc:
                    # A guard rejected a command; refresh actual state before exposing
                    # controls again. If refresh fails, transition to a fatal error.
                    try:
                        previous = self.snapshot.state
                        # A binary preflight may have just observed a fault
                        # which disappears on the next poll. Latch that real
                        # sample first instead of losing the evidence.
                        if self._binary_protect and driver.last_snapshot is not None:
                            observed = driver.device_state(driver.last_snapshot)
                            if observed.faults:
                                self._observe(driver, observed)
                        state = self._observe(driver, driver.read_state())
                        if self._protect and previous is not None and (
                                state.output_enabled != previous.output_enabled or
                                state.output_range != previous.output_range or
                                state.voltage_setpoint != previous.voltage_setpoint or
                                state.current_limit != previous.current_limit):
                            self._protection_uncertain = True
                        if self._protect and request.name in (
                                "Recall slots", "Refresh configurations", "Set hardware protection", "Reset trip"):
                            self._read_protection(driver)
                    except Exception as refresh_error:
                        self._fatal_request(request, refresh_error)
                        raise
                    self._expected_control = None
                    self._finish_request(request, self._state_result(state), exc,
                                         duration_ms=(monotonic()-started)*1000,
                                         queue_ms=(started-request.submitted_at)*1000,
                                         **{("binary_queries" if isinstance(driver, FnirsiDPS150Driver) else "scpi_queries"): driver.query_count-q0,
                                            ("binary_writes" if isinstance(driver, FnirsiDPS150Driver) else "scpi_writes"): driver.write_count-w0})
                    next_full = monotonic() + FULL_POLL_SECONDS
                except Exception as exc:
                    self._fatal_request(request, exc)
                    raise
                else:
                    self._expected_control = (result.state, result.verify_after) if result.verify_after else None
                    self._finish_request(request, result, None,
                                         duration_ms=(monotonic()-started)*1000,
                                         queue_ms=(started-request.submitted_at)*1000,
                                         **{("binary_queries" if isinstance(driver, FnirsiDPS150Driver) else "scpi_queries"): driver.query_count-q0,
                                            ("binary_writes" if isinstance(driver, FnirsiDPS150Driver) else "scpi_writes"): driver.write_count-w0})
                    if result.verify_after == "status":
                        next_full = monotonic() + FULL_POLL_SECONDS
                    if (result.partial and result.await_measurements) or result.refresh_now:
                        next_poll = monotonic()
                        continue
                    if result.state is not None and not result.partial:
                        next_full = monotonic() + FULL_POLL_SECONDS
            # No catch-up burst / overlapping polling when an operation takes longer.
            next_poll = monotonic() + self._interval

    def _fatal_request(self, request: _Request, exc: Exception) -> None:
        # Block new work before notifying the failing Future.
        with self._condition:
            if self._binary_protect:
                self._latch_binary_failure(self._dps150_driver)
            elif self._protect and self._snapshot.protection.trip_reason is None:
                self._failure_event = self.recording.add_event(datetime.now(timezone.utc).timestamp(),
                                                               "COMMUNICATION / VERIFICATION FAILURE")
            self._stop = True
            self._running = False
            self._publish(status=SessionStatus.DISCONNECTING, state=None, operation=None,
                          progress=None, verification_pending=False, error=str(exc))
            self._log("command_result", command=request.name, command_id=request.command_id,
                      outcome="failed", error=str(exc))
        request.future.set_exception(exc)

    def _run_dps150(self, transport) -> None:
        """Binary-only startup and shared worker; no SCPI or destructive memory scan.

        Reuse the actual snapshot acquired at identification. A healthy
        instrument is not altered on connect or disconnect; an existing
        latched trip or an observed fault is supervised immediately.
        """
        driver = self._dps150_driver = FnirsiDPS150Driver(transport, allow_control=True)
        failed = False
        try:
            identity = driver.connect()
            # Restore the confirmed PC policy before the first observation,
            # retaining any existing trip latch for this session.
            if self._dps150_cc_lookup is not None:
                policy = self._dps150_cc_lookup(identity, self.settings.port)
                self._update_protection(cc_enabled=policy.enabled, cc_timeout_ms=policy.timeout_ms)
            alias = self._name_lookup(identity, self.settings.port) if self._name_lookup else None
            self._publish(identity=identity, profile=driver.profile, alias=normalize_name(alias))
            with self._condition:
                if self._stop:
                    return
            self._publish(operation="Read initial state")
            initial = driver.device_state(driver.last_snapshot)
            self._log_state(initial, full_state_timestamp=initial.timestamp_utc, event="initial_observation")
            state = self._observe(driver, initial)
            with self._condition:
                if self._stop:
                    return
                self._publish(status=SessionStatus.READY, state=state, memory=(),
                              samples=self.snapshot.samples+1, operation=None, progress=None,
                              verification_pending=False, full_state_timestamp=state.timestamp_utc)
            self._process(driver)
        except Exception as exc:
            failed = True
            if driver.identity is not None:
                self._latch_binary_failure(driver)
                # Never retry an ambiguous write, including a failed OFF.
                # On poll failure try one best-effort shutdown. The flag from
                # a fresh full snapshot, not the attempted command, confirms OFF.
                if not driver.failure_off_attempted:
                    try:
                        driver.set_output(False)
                    except Exception:
                        pass
                self._confirm_binary_off(driver.last_off_verified)
                self._log("binary_failure_shutdown", output_off_verified=driver.last_off_verified)
                detail = ("OUTPUT OFF flag verified; residual voltage may remain."
                          if driver.last_off_verified else "OUTPUT OFF not verified; check front panel.")
                raise CommandVerificationError(f"{exc} {detail}") from exc
            raise
        finally:
            try:
                driver.close()
            except Exception:
                self._log("binary_disconnect_error", output_off_verified=False)
                if not failed:
                    raise

    def _worker(self) -> None:
        error = None
        try:
            transport = self._transport_factory(self.settings)
            with self._condition:
                if self._stop:
                    return
            if isinstance(self.settings, DPS150Settings):
                self._run_dps150(transport)
                return
            discovery = (open_ethernet_identified_device(transport, self._registry)
                         if isinstance(self.settings, NetworkSessionSettings)
                         else open_identified_device(transport, self._registry))
            with discovery as device:
                alias = (self._name_lookup(device.identity, self.settings.port)
                         if self._name_lookup is not None else None)
                self._publish(identity=device.identity, profile=device.profile,
                              alias=normalize_name(alias))
                with self._condition:
                    if self._stop:
                        return
                if device.profile.family == "E364xA_DUAL":
                    # Route only the validated model, on this existing serial
                    # connection. Never instantiate the legacy single-output driver.
                    from .drivers.keysight_e3648 import KeysightE3648Driver
                    from .multichannel_session import DualChannelController
                    driver = KeysightE3648Driver(transport, device.profile)
                    with self._condition:
                        if self._stop:
                            return
                        self._dual = DualChannelController(self, device.identity, device.profile,
                            simulated=getattr(transport, "is_simulation", False))
                    self._dual.run(driver)
                    return
                try:
                    driver = create_driver(transport, device.profile)
                    driver.monitor_protection = self._protect
                    if hasattr(driver, "apply_unr_policy"):
                        policy = (self._unr_lookup(device.identity, self.settings.port)
                                  if self._unr_lookup is not None else UNRPolicy())
                        driver.apply_unr_policy(policy)
                        self._update_protection(unr_policy=policy)
                    self._initialise(driver)
                    self._process(driver)
                except Exception as exc:
                    if self._protect:
                        p = self.snapshot.protection
                        if p.trip_reason is None:
                            if self._failure_event is None:
                                self._failure_event = self.recording.add_event(
                                    datetime.now(timezone.utc).timestamp(), "COMMUNICATION / VERIFICATION FAILURE")
                            self._update_protection(trip_reason="COMMUNICATION / VERIFICATION FAILURE", off_verified=False)
                        # Best-effort only; response timeout or broken link may
                        # prevent this from working. Do not imply physical OFF.
                        event_id = self._active_trip_event if p.trip_reason else self._failure_event
                        try:
                            driver.set_output(False)
                        except Exception:
                            self.recording.confirm_event(event_id, off_verified=False)
                            self._update_protection(off_verified=False)
                            self._log("protection_shutdown", output_off_verified=False)
                        else:
                            self.recording.confirm_event(event_id, off_verified=True)
                            self._update_protection(off_verified=True)
                            self._log("protection_shutdown", output_off_verified=True)
                    with self._condition:
                        self._stop = True
                        self._publish(status=SessionStatus.DISCONNECTING, state=None,
                                      operation=None, progress=None, error=str(exc))
                    raise
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        finally:
            if self._dual:
                self._dual.finish(error)
            else:
                # A poll can fail with a user command pending. Fail/cancel that Future
                # without executing it; no automatic reconnect or deferred replay.
                with self._condition:
                    self._stop = True
                    pending, self._request = self._request, None
                    self._running = False
                    self._publish(status=SessionStatus.ERROR if error else SessionStatus.DISCONNECTED,
                                  state=None, operation=None, progress=None, error=error)
                if pending is not None:
                    self._log("command_result", command=pending.name, command_id=pending.command_id,
                              outcome="cancelled", error=error or "Session closed before command execution.")
                    if pending.future.set_running_or_notify_cancel():
                        pending.future.set_exception(SessionUnavailable(
                            error or "Session closed before command execution."))


class DeviceManager:
    """Reserve COM ports, start independent sessions and coordinate shutdown."""

    def __init__(self, *, registry: DeviceRegistry | None = None,
                 transport_factory: Callable[[SerialSettings], Transport] = SerialTransport,
                 ethernet_transport_factory: Callable[[EthernetSettings], Transport] = EthernetTransport,
                 dps150_transport_factory: Callable[[DPS150Settings], DPS150Transport] = DPS150Transport,
                 poll_interval: float = 1.0, poll_mode: PollingMode = PollingMode.SLOW):
        self._registry = registry or DeviceRegistry()
        self._transport_factory = transport_factory
        self._ethernet_transport_factory = ethernet_transport_factory
        self._dps150_transport_factory = dps150_transport_factory
        self._poll_mode = PollingMode(poll_mode)
        self._interval = validate_poll_interval(poll_interval, self._poll_mode)
        self._lock = RLock()
        self._sessions: dict[str, DeviceSession] = {}
        self._external_serial_owners = {}
        self._closed = False
        self.activity_log = ActivityLog()

    def start_log(self, path, *, demo=False):
        self.activity_log.start(path, demo=demo)
        self._log_session_contexts()

    def start_daily_log(self, directory, *, demo=False, events_only=True):
        self.activity_log.start_daily(directory, demo=demo, events_only=events_only)
        self._log_session_contexts()

    def _log_session_contexts(self):
        with self._lock:
            sessions = tuple(self._sessions.values())
        for session in sessions:
            if session.alive:
                session._log_context()

    @property
    def poll_interval(self) -> float:
        return self._interval

    @property
    def poll_mode(self) -> PollingMode:
        return self._poll_mode

    def reserve_external_serial(self, port):
        """Reserve a canonical port for a non-PSU session without exposing it
        to PSU acquisition, profiles, protection or sequencing."""
        port = canonical_port(port)
        with self._lock:
            if self._closed:
                raise SessionUnavailable("Device manager is closed.")
            previous = self._sessions.get(port)
            if port in self._external_serial_owners or (previous is not None and previous.alive):
                raise SessionUnavailable(f"{port}: a session already owns this port.")
            token = object()
            self._external_serial_owners[port] = token
            return token

    def release_external_serial(self, port, token):
        with self._lock:
            port = canonical_port(port)
            if port in self._external_serial_owners and self._external_serial_owners[port] is token:
                del self._external_serial_owners[port]

    @property
    def external_serial_ports(self):
        with self._lock:
            return frozenset(self._external_serial_owners)

    def connect(self, settings: SerialSettings | EthernetSettings | DPS150Settings, *, allow_remote: bool = False,
                display: bool = True, refresh_on_connect: bool = False,
                poll_interval: float | None = None,
                poll_mode: PollingMode | None = None, protect: bool = False,
                name_lookup: Callable[[DeviceIdentity, str], str | None] | None = None,
                unr_lookup: Callable[[DeviceIdentity, str], UNRPolicy] | None = None,
                dps150_cc_lookup: Callable[[DeviceIdentity, str], DPS150CCPolicy] | None = None,
                allow_experimental: bool = False,  # compatibility; supported N5700 enabled normally
                ethernet_transport_factory: Callable[[EthernetSettings], Transport] | None = None,
                dps150_transport_factory: Callable[[DPS150Settings], DPS150Transport] | None = None) -> DeviceSession:
        if allow_remote is not True:
            raise ControlRejected("Connection requires permission to switch REMOTE/LOCAL mode.")
        if isinstance(settings, EthernetSettings):
            if protect is not True:
                raise ControlRejected("Ethernet control requires protection monitoring.")
            session_settings = NetworkSessionSettings(settings)
            port = session_settings.port
            factory = ethernet_transport_factory or self._ethernet_transport_factory
            transport_factory = lambda wrapped: factory(wrapped.network)
            display = refresh_on_connect = False
        elif isinstance(settings, DPS150Settings):
            port = canonical_port(settings.port)
            session_settings = replace(settings, port=port)
            transport_factory = dps150_transport_factory or self._dps150_transport_factory
            # Binary software supervision is automatic, independent of the
            # SCPI _protect flag. Each poll always reads one full snapshot.
            display = refresh_on_connect = protect = False
            poll_mode = PollingMode.SLOW
            # Retain the established default of at least 500 ms. An explicit
            # USB setting may request a faster full-snapshot interval.
            poll_interval = (max(0.5, self._interval) if poll_interval is None
                             else validate_poll_interval(poll_interval, PollingMode.SLOW))
            if poll_interval > 10:
                raise ValueError("USB polling delay must be 100–10000 ms.")
        else:
            port = canonical_port(settings.port)
            session_settings = replace(settings, port=port)
            transport_factory = self._transport_factory
        mode = self._poll_mode if poll_mode is None else PollingMode(poll_mode)
        interval = validate_poll_interval(self._interval if poll_interval is None else poll_interval, mode)
        with self._lock:
            if self._closed:
                raise SessionUnavailable("Device manager is closed.")
            previous = self._sessions.get(port)
            if port in self._external_serial_owners or (previous is not None and previous.alive):
                raise SessionUnavailable(f"{port}: a session already owns this port.")
            session = DeviceSession(session_settings, self._registry,
                                    transport_factory, poll_interval=interval, poll_mode=mode,
                                    display=display, refresh_on_connect=refresh_on_connect,
                                    activity_log=self.activity_log, protect=protect,
                                    previous_protection=(previous.snapshot.protection if previous is not None and
                                        (previous.snapshot.interface == ConnectionInterface.USB) ==
                                        isinstance(session_settings, DPS150Settings) else None),
                                    name_lookup=name_lookup, unr_lookup=unr_lookup,
                                    dps150_cc_lookup=dps150_cc_lookup)
            self._sessions[port] = session
            session._start()
            return session

    def get(self, port: str) -> DeviceSession:
        with self._lock:
            key = canonical_port(port)
            try:
                return self._sessions[key]
            except KeyError as exc:
                raise SessionUnavailable(f"{key}: no session.") from exc

    def snapshots(self) -> tuple[SessionSnapshot, ...]:
        with self._lock:
            sessions = tuple(self._sessions.values())
        return tuple(s.snapshot for s in sessions)

    def disconnect(self, port: str) -> None:
        self.get(port).request_disconnect()

    def request_close(self) -> None:
        """Non-blocking shutdown initiation; GUI may poll snapshots/alive thereafter."""
        with self._lock:
            sessions = tuple(self._sessions.values())
            if any(session.profile_reserved for session in sessions):
                raise SessionBusy("Stop active output profiles before closing sessions.")
            self._closed = True
        for session in sessions:
            session.request_disconnect()

    def close(self, timeout: float | None = None) -> tuple[str, ...]:
        """Wait for all workers after requesting stop on all first.

        Returns still-running ports on timeout; never force-terminates threads.
        Disconnect sends LOCAL on a recognized healthy connection, not OUTP OFF.
        """
        self.request_close()
        with self._lock:
            sessions = tuple(self._sessions.values())
        deadline = None if timeout is None else monotonic() + timeout
        for session in sessions:
            remaining = None if deadline is None else max(0.0, deadline - monotonic())
            session.join(remaining)
        remaining_ports = tuple(s.settings.port for s in sessions if s.alive)
        if not remaining_ports:
            self.activity_log.stop()
            remaining = None if deadline is None else max(0.0, deadline - monotonic())
            self.activity_log.join(remaining)
        return remaining_ports
