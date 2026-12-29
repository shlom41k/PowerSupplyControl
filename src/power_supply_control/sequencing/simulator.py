"""In-memory simulator for Stage 1. Never imports serial, socket or any driver."""
from collections import deque
from dataclasses import dataclass, replace
from threading import RLock

from .engine import Confirmation, OffResult, Rejected, SequenceFault
from .model import Action, Plan, Step, Target, _number


@dataclass(frozen=True, slots=True)
class Channel:
    identifier: str | None = None
    maximum_v: float = 20.0
    maximum_a: float = 2.0
    ovp_v: float | None = 18.0
    ocp_a: float | None = None
    voltage_v: float = 0.0
    current_limit_a: float = 0.1

    def __post_init__(self):
        for label, value in (("maximum voltage", self.maximum_v), ("maximum current", self.maximum_a)):
            _number(value, label, positive=True)
        for label, value in (("OVP", self.ovp_v), ("OCP", self.ocp_a),
                             ("voltage", self.voltage_v), ("current limit", self.current_limit_a)):
            if value is None and label in ("OVP", "OCP"):
                continue
            _number(value, label)


@dataclass(frozen=True, slots=True)
class Instrument:
    identifier: str
    channels: tuple[Channel, ...] = (Channel(),)
    allow_live_changes: bool = True
    output_enabled: bool = False
    connected: bool = True
    fault: str = ""
    reject_off: bool = False  # failure injection only
    cv_blocked: bool = False  # simulate output ON but not yet in CV

    def __post_init__(self):
        Target(self.identifier)
        if not isinstance(self.channels, tuple) or not self.channels:
            raise ValueError("Instrument requires channels.")
        ids = tuple(c.identifier for c in self.channels)
        if len(ids) == 1 and ids != (None,):
            raise ValueError("Use channel=None for a single-output instrument.")
        if len(ids) > 1 and (None in ids or len(set(ids)) != len(ids)):
            raise ValueError("Multi-channel instrument requires distinct channel IDs.")
        for identifier in ids:
            Target(self.identifier, identifier)
        if len(ids) > 1 and self.allow_live_changes:
            raise ValueError("Stage 1 models shared-output E3648-style instruments as OFF-only for V/I.")


def _channel(device, target):
    for c in device.channels:
        if c.identifier == target.channel:
            return c
    raise Rejected(f"{target}: unknown or missing channel.")


def _validate_values(channel, voltage, current):
    if voltage > channel.maximum_v or current > channel.maximum_a:
        raise Rejected("V/I exceeds simulated range.")
    if channel.ovp_v is not None and voltage >= channel.ovp_v:
        raise Rejected("Voltage must be below active OVP.")
    if channel.ocp_a is not None and current > channel.ocp_a:
        raise Rejected("Current limit exceeds active OCP.")


def _transition(device, step, configured):
    """Pure state transition; used for preflight AND runtime validation."""
    if not device.connected or device.fault:
        raise SequenceFault(f"{device.identifier}: {device.fault or 'connection lost'}")
    if step.action == Action.WAIT_CV:
        if not device.output_enabled:
            raise Rejected("WAIT CV requires OUTPUT ON.")
        if step.target.channel is not None:
            _channel(device, step.target)
        return device
    if step.action == Action.SET_VI:
        c = _channel(device, step.target)
        if device.output_enabled and not device.allow_live_changes:
            raise Rejected("Both shared outputs must be OFF to set V/I.")
        _validate_values(c, step.voltage_v, step.current_limit_a)
        channels = tuple(replace(item, voltage_v=step.voltage_v, current_limit_a=step.current_limit_a)
                         if item.identifier == c.identifier else item for item in device.channels)
        configured.add(step.target)
        return replace(device, channels=channels)
    if step.action not in (Action.OUTPUT_ON, Action.OUTPUT_OFF):
        raise Rejected("Wait actions must be handled by the coordinator.")
    if step.target.channel is not None:
        raise Rejected("OUTPUT addresses the entire physical instrument in this simulator.")
    if step.action == Action.OUTPUT_ON:
        for c in device.channels:
            if Target(device.identifier, c.identifier) not in configured:
                raise Rejected(f"{device.identifier}: explicitly configure V/I for every channel before OUTPUT ON.")
            _validate_values(c, c.voltage_v, c.current_limit_a)
        return replace(device, output_enabled=True)
    if device.reject_off:
        raise SequenceFault(f"{device.identifier}: simulated OFF verification failed.")
    return replace(device, output_enabled=False)


class SimulatedBackend:
    """Shared-output and single-output virtual instruments.

    Reservations are scoped to participating physical instruments; simulated
    hardware trips and disconnects can be injected from another thread.
    Recent command trace is bounded regardless of cycle count.
    """
    def __init__(self, *instruments: Instrument):
        self._devices = {d.identifier: d for d in instruments}
        if len(self._devices) != len(instruments):
            raise ValueError("Duplicate instrument identifiers.")
        self._lock = RLock()
        self._reserved = set()
        self._trace = deque(maxlen=256)
        self._commands = 0

    @property
    def command_count(self):
        with self._lock:
            return self._commands

    @property
    def recent_commands(self):
        with self._lock:
            return tuple(self._trace)

    def instrument(self, identifier):
        with self._lock:
            return self._devices[identifier]

    def inject_fault(self, identifier, reason="CC TIMEOUT", *, switch_off=True):
        with self._lock:
            d = self._devices[identifier]
            self._devices[identifier] = replace(d, fault=reason,
                                               output_enabled=False if switch_off else d.output_enabled)

    def set_cv_blocked(self, identifier, blocked=True):
        if type(blocked) is not bool:
            raise ValueError("Expected a boolean CV block.")
        with self._lock:
            self._devices[identifier] = replace(self._devices[identifier], cv_blocked=blocked)

    def disconnect(self, identifier):
        with self._lock:
            self._devices[identifier] = replace(self._devices[identifier], connected=False)

    def inject_off_failure(self, identifier):
        with self._lock:
            self._devices[identifier] = replace(self._devices[identifier], reject_off=True)

    def reserve(self, plan: Plan):
        with self._lock:
            keys = plan.instruments
            if any(key in self._reserved for key in keys):
                raise Rejected("Instrument already reserved by an active sequence.")
            if any(key not in self._devices for key in keys):
                raise Rejected("Unknown simulated instrument.")
            work = {k: self._devices[k] for k in keys}
            for d in work.values():
                if not d.connected or d.fault or d.output_enabled:
                    raise Rejected(f"{d.identifier}: start only from connected, fault-free, confirmed OFF.")
            configured = set()
            # Setup runs once. Run a second virtual cycle to validate boundary
            # conditions; repeating deterministic transitions are then stable.
            steps = plan.setup + plan.steps
            if plan.repeats is None or plan.repeats > 1:
                steps += plan.steps
            try:
                for step in steps:
                    if step.action in (Action.WAIT, Action.WAIT_USER):
                        continue
                    key = step.target.instrument
                    work[key] = _transition(work[key], step, configured)
            except SequenceFault as exc:
                raise Rejected(str(exc)) from exc
            self._reserved.update(keys)
            return _SimLease(self, keys)


class _SimLease:
    def __init__(self, backend, keys):
        self.backend = backend
        self.keys = keys
        self.configured = set()
        self.expected = {k: False for k in keys}
        self.closed = False

    def _check_open(self):
        if self.closed:
            raise SequenceFault("Reservation released.")

    def check_health(self):
        with self.backend._lock:
            self._check_open()
            for key in self.keys:
                d = self.backend._devices[key]
                if not d.connected or d.fault:
                    raise SequenceFault(f"{key}: {d.fault or 'connection lost'}")
                if d.output_enabled != self.expected[key]:
                    raise SequenceFault(f"{key}: unexpected output state.")

    def cv_ready(self, target):
        with self.backend._lock:
            self.check_health()
            if target.instrument not in self.keys:
                raise SequenceFault("Target outside reservation.")
            d = self.backend._devices[target.instrument]
            if target.channel is not None:
                _channel(d, target)
            if not d.output_enabled:
                raise SequenceFault("WAIT CV requires OUTPUT ON.")
            return not d.cv_blocked

    def apply(self, step, stop):
        if step.action in (Action.WAIT, Action.WAIT_CV, Action.WAIT_USER):
            raise SequenceFault("Waits must be handled by the sequence coordinator.")
        # The simulator is synchronous. A real adapter must explicitly handle
        # an already-in-flight command and keep OFF higher priority than ON.
        with self.backend._lock:
            self.check_health()
            if stop.is_set():
                # Report as a cancellation, not a verified operation. Engine
                # checks the stop flag after apply as well.
                return Confirmation(step.target, step.action, False, None)
            key = step.target.instrument
            if key not in self.keys:
                raise SequenceFault("Target outside reservation.")
            d = _transition(self.backend._devices[key], step, self.configured)
            self.backend._devices[key] = d
            self.expected[key] = d.output_enabled
            self.backend._commands += 1
            self.backend._trace.append(step)
            return Confirmation(step.target, step.action, True, d.output_enabled)

    def force_off(self):
        with self.backend._lock:
            self._check_open()
            reports = []
            for key in self.keys:
                d = self.backend._devices[key]
                if not d.connected or d.reject_off:
                    reports.append(OffResult(key, False, "Connection lost" if not d.connected else "Simulated OFF failure"))
                    continue
                # Simulated readback if already OFF; no duplicate write.
                if d.output_enabled:
                    self.backend._commands += 1
                    self.backend._trace.append(Step(Target(key), Action.OUTPUT_OFF))
                    self.backend._devices[key] = replace(d, output_enabled=False)
                self.expected[key] = False
                reports.append(OffResult(key, True, "Simulated OFF readback"))
            return tuple(reports)

    def release(self):
        with self.backend._lock:
            if not self.closed:
                self.closed = True
                self.backend._reserved.difference_update(self.keys)
