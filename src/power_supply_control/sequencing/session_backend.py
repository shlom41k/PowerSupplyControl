"""Power Cycling and Custom Profiles through the protected DeviceSession queue.

No new transport or driver's private I/O. Reserve one runtime session,
validate both channels of a common-output supply, await existing readbacks,
and give STOP the existing priority OFF path.
"""
from concurrent.futures import TimeoutError, CancelledError
from datetime import datetime, timezone
from math import isclose
from threading import Event
from time import monotonic

from .engine import Confirmation, OffResult, Rejected, SequenceFault
from .model import Action, Plan, Step, Target
from .custom import validate_transitions
from ..drivers.base import RegulationMode
from ..registry import OutputControlScope
from ..sessions import SessionStatus
from ..drivers.fnirsi_dps150 import FnirsiDPS150Driver
from ..transport.dps150_protocol import DPS150Protection


def cycle_plan(session, values, *, on_s, off_s, repeats):
    """values: ordered (channel ID or None, voltage, current limit) triples."""
    target = Target(session.session_id)
    setup = tuple(Step(Target(session.session_id, channel), Action.SET_VI,
                       voltage_v=v, current_limit_a=i) for channel, v, i in values)
    if on_s <= 0 or off_s <= 0:
        raise ValueError("ON/OFF times must be positive.")
    return Plan(setup=setup,
                steps=(Step(target, Action.OUTPUT_ON, on_s),
                       Step(target, Action.OUTPUT_OFF, off_s)),
                repeats=repeats, name="Power Cycling")


class SessionBackend:
    def __init__(self, session, *, record=True):
        self.session = session
        self.record = record

    def reserve(self, plan):
        session = self.session
        if plan.instruments != (session.session_id,):
            raise Rejected("Only one physical instrument per profile is supported.")
        channels = tuple(v.channel_id for v in session.channel_views) or (None,)
        try:
            validate_transitions(plan, channels, allow_live=len(channels) == 1)
        except ValueError as exc:
            raise Rejected(str(exc)) from exc
        try:
            token = session.reserve_profile(allow_binary=True) if session.snapshot.profile.family == "FNIRSI_DPS150" else session.reserve_profile()
        except Exception as exc:
            raise Rejected(str(exc)) from exc
        lease = _SessionLease(session, token, record=self.record)
        try:
            lease.prepare(plan)
            return lease
        except BaseException as exc:
            # Preflight sends no output or setpoint mutations. Release without
            # turning OFF an instrument that was already energized.
            lease.release()
            raise Rejected(str(exc) or type(exc).__name__) from exc


class _SessionLease:
    def __init__(self, session, token, *, record):
        self.session = session
        self.token = token
        self.record = record
        self.views = {v.channel_id: v for v in session.channel_views} or {None: session}
        self.group_view = next(iter(self.views.values()))
        self.binary = session.snapshot.profile.family == "FNIRSI_DPS150"
        self.binary_thresholds = None
        self.expected = {}
        self.requested = {}
        self.policy = {}
        self.expected_on = False
        self.last_off = False
        self.recordings_started = []
        self.closed = False

    def _snapshots(self):
        # Snapshot the complete physical instrument under its existing lock.
        with self.session._condition:
            return {key: view.snapshot for key, view in self.views.items()}

    def _age_limit(self):
        # Existing polling is asynchronous and deferred verification may need
        # a full instrument read. This is a stale-data watchdog, not a
        # short-circuit or physical response-time guarantee.
        return max(10.0, self.session.poll_interval*3 + 2*self.session.settings.timeout)

    def _ensure_ready(self, snapshots, *, check_output=True, check_fresh=True):
        if not self.session.alive or self.closed:
            raise SequenceFault("Session no longer available.")
        for key, s in snapshots.items():
            name = "Output" if key is None else f"CH{key}"
            if s.status != SessionStatus.READY or s.state is None or s.protection is None:
                raise SequenceFault(f"{name}: session not READY; output unknown.")
            if s.protection.trip_reason or s.state.faults:
                raise SequenceFault(f"{name}: {s.protection.trip_reason or ', '.join(s.state.faults)}")
            if s.state.regulation_mode in (RegulationMode.UNKNOWN, RegulationMode.FAULT):
                raise SequenceFault(f"{name}: invalid regulation condition.")
            if check_output and s.state.output_enabled is not self.expected_on:
                raise SequenceFault(f"{name}: unexpected output state.")
            if not s.state.output_enabled and s.state.regulation_mode != RegulationMode.OFF:
                raise SequenceFault(f"{name}: OFF not confirmed.")
            if check_fresh:
                age = (datetime.now(timezone.utc)-s.state.timestamp_utc).total_seconds()
                if age > self._age_limit() or age < -2:
                    raise SequenceFault(f"{name}: stale measurement/state.")
            if self.binary:
                raw = s.dps150
                if (raw is None or raw.received_utc != s.state.timestamp_utc
                        or not s.profile.capabilities.binary_thresholds):
                    raise SequenceFault("No complete verified DPS-150 snapshot.")
                if self.binary_thresholds is not None:
                    if DPS150Protection.from_snapshot(raw) != self.binary_thresholds:
                        raise SequenceFault("DPS-150 hardware thresholds changed during profile.")
                    if s.state.output_enabled:
                        try:
                            FnirsiDPS150Driver._validate_limits(raw, raw.set_v, raw.set_i)
                        except ValueError as exc:
                            raise SequenceFault(str(exc)) from exc
            if key in self.policy:
                if s.protection != self.policy[key]:
                    raise SequenceFault(f"{name}: protection policy changed.")
            if check_output and key in self.expected:
                v, i, r = self.expected[key]
                if (r != s.state.output_range or
                        not isclose(v, s.state.voltage_setpoint, rel_tol=1e-9, abs_tol=1e-8) or
                        not isclose(i, s.state.current_limit, rel_tol=1e-9, abs_tol=1e-8)):
                    raise SequenceFault(f"{name}: verified setpoints or range changed.")
        if len(self.views) > 1:
            obs = self.session.instrument_observation
            if obs is None or obs.tracking_enabled is not False or obs.trigger_coupled is not False:
                raise SequenceFault("Disable Tracking and Trigger coupling before running a profile.")

    def _submit(self, fn, stop=None):
        if stop is not None and stop.is_set():
            return None
        with self.session.profile_access(self.token):
            # Only accesses the normal single outstanding command queue.
            if stop is not None and stop.is_set():
                return None
            future = fn()
        while True:
            if stop is not None and stop.is_set():
                if self.session.cancel_profile_queued(self.token, future):
                    return None
            # Once dispatched, await the actual completion before issuing OFF.
            # Do not cancel a running command, release the lease or open a
            # second transport. A timeout exception raised BY the command
            # must not be mistaken for a Future polling timeout.
            try:
                return future.result(timeout=0.05)
            except TimeoutError:
                if future.done():
                    return future.result()
                if not self.session.alive:
                    raise SequenceFault("Session worker ended with a pending command.")
            except CancelledError:
                if stop is not None and stop.is_set():
                    return None
                raise SequenceFault("Session command cancelled.")

    def _settle(self, stop=None):
        deadline = monotonic() + self._age_limit()
        while True:
            if stop is not None and stop.is_set():
                return False
            self.check_health()
            snaps = self._snapshots()
            if all(not s.verification_pending and s.operation is None for s in snaps.values()):
                return True
            if monotonic() >= deadline:
                raise SequenceFault("Deferred monitoring/verification did not finish.")
            (stop or Event()).wait(0.02)

    def prepare(self, plan):
        initial = self._snapshots()
        self._ensure_ready(initial)
        if any(s.verification_pending or s.operation for s in initial.values()):
            raise Rejected("Wait for confirmed measurements.")
        profile = self.session.snapshot.profile
        if len(self.views) > 1 and profile.output_scope != OutputControlScope.INSTRUMENT:
            raise Rejected("Unsupported multi-channel output scope.")
        if self.binary:
            # All planned working pairs including the repeat boundary. This
            # single queue operation validates independent-write transitions
            # from actual working V/I, with no SCPI or output changes.
            sequence = plan.setup + plan.steps
            if plan.repeats is None or plan.repeats > 1:
                sequence += plan.steps
            pairs = tuple((step.voltage_v, step.current_limit_a) for step in sequence
                          if step.action == Action.SET_VI)
            raw = self._submit(lambda: self.session.validate_dps150_profile(pairs))
            self._settle()
            snaps = self._snapshots()
            self._ensure_ready(snaps)
            s = snaps[None]
            self.binary_thresholds = DPS150Protection.from_snapshot(raw)
            if (DPS150Protection.from_snapshot(s.dps150) != self.binary_thresholds
                    or (s.dps150.set_v, s.dps150.set_i) != (raw.set_v, raw.set_i)):
                raise Rejected("DPS-150 settings changed during preflight.")
            self.policy[None] = s.protection
            self.expected[None] = (s.state.voltage_setpoint, s.state.current_limit, s.state.output_range)
            self.last_off = True
            return
        # One fresh V/I/status + protection acquisition before the scenario.
        # Dual Get methods observe both channels via the same connection.
        if len(self.views) == 1:
            self._submit(self.session.refresh)
        else:
            self._submit(self.group_view.get_setpoints)
        self._submit(self.group_view.get_hardware_protection)
        self._settle()
        snaps = self._snapshots()
        self._ensure_ready(snaps)
        for key, s in snaps.items():
            hw = s.protection.hardware
            if hw is None:
                raise Rejected("Read hardware protection before starting.")
            if len(self.views) > 1 and not hw.ovp_enabled:
                raise Rejected(f"CH{key}: enable hardware OVP before starting.")
            self.policy[key] = s.protection
            self.expected[key] = (s.state.voltage_setpoint, s.state.current_limit, s.state.output_range)
        all_sets = []
        row = 1
        for step in plan.setup + plan.steps:
            if step.action != Action.SET_VI:
                row += 1
                continue
            key = step.target.channel
            s = snaps[key]
            limits = (profile.primary_channel if key is None else profile.channel(key)).limits(s.state.output_range)
            if not (0 <= step.voltage_v <= limits[0] and 0 <= step.current_limit_a <= limits[1]):
                raise Rejected(f"Step {row}: {step.target}: setpoints outside current range.")
            try:
                s.protection.hardware.check_setpoints(step.voltage_v, step.current_limit_a)
            except ValueError as exc:
                raise Rejected(f"Step {row}: {step.target}: {exc}") from exc
            all_sets.append(step.voltage_v)
        # N5700 also enforces a dynamic UVL and an OVP margin. Read UVL once
        # through the normal session queue, and check the ENTIRE profile.
        if profile.family == "N5700" and all_sets:
            self._submit(lambda: self.session.validate_profile_voltage_window(min(all_sets), max(all_sets)))
            self._settle()
        self.last_off = True

    def check_health(self):
        self._ensure_ready(self._snapshots())

    def cv_ready(self, target):
        if target.instrument != self.session.session_id:
            raise SequenceFault("Target outside reservation.")
        snaps = self._snapshots()
        self._ensure_ready(snaps)
        if not self.expected_on:
            raise SequenceFault("WAIT CV requires OUTPUT ON.")
        if target.channel is not None:
            if target.channel not in snaps:
                raise SequenceFault("Unknown WAIT CV channel.")
            snaps = {target.channel: snaps[target.channel]}
        return all(s.state.regulation_mode == RegulationMode.CV
                   and not s.verification_pending and s.operation is None
                   for s in snaps.values())

    def apply(self, step, stop):
        if step.action not in (Action.SET_VI, Action.OUTPUT_ON, Action.OUTPUT_OFF):
            raise SequenceFault("Wait actions must be handled by the sequence coordinator.")
        if step.target.instrument != self.session.session_id:
            raise SequenceFault("Target outside reservation.")
        self.check_health()
        if stop.is_set():
            return Confirmation(step.target, step.action, False, None)
        if step.action == Action.SET_VI:
            key = step.target.channel
            desired = (step.voltage_v, step.current_limit_a)
            # Compare original requests, not quantized readbacks. Health
            # checking above separately compares the actual verified values.
            if self.requested.get(key) == desired:
                return Confirmation(step.target, step.action, True, self.expected_on)
            if self.expected_on and len(self.views) > 1:
                raise SequenceFault("Both outputs must be OFF before changing V/I.")
            self.last_off = False
            view = self.views[key]
            voltage, current, expected_range = self.expected[key]
            guard = ({"profile_guard": (self.binary_thresholds, voltage, current)} if self.binary else {})
            result = self._submit(lambda: view.set_setpoints(
                voltage=step.voltage_v, current=step.current_limit_a,
                allow_live=self.expected_on, expected_output=self.expected_on, expected_range=expected_range, **guard), stop)
            if result is None:
                return Confirmation(step.target, step.action, False, None)
            # Use driver's actual verified readback, including quantization.
            self.expected[key] = (result.voltage_setpoint, result.current_limit, expected_range)
            self.requested[key] = desired
        else:
            enabled = step.action == Action.OUTPUT_ON
            if enabled == self.expected_on:
                # Adjacent ON levels are not a power cycle. Adjacent OFF
                # levels likewise require no extra SCPI write.
                if not self._settle(stop):
                    return Confirmation(step.target, step.action, False, None)
                self.last_off = not enabled
                return Confirmation(step.target, step.action, True, enabled)
            self.last_off = False
            view = self.group_view
            if enabled:
                if self.record:
                    for item in self.views.values():
                        if not item.recording.status()[0]:
                            item.start_recording()
                            self.recordings_started.append(item)
                key = getattr(view, "channel_id", None)
                voltage, current, output_range = self.expected[key]
                shared = ({"expected_instrument": self.session.instrument_observation}
                          if len(self.views) > 1 else
                          {"profile_guard": (self.binary_thresholds, voltage, current)} if self.binary else {})
                result = self._submit(lambda: view.set_output(True, confirm_output_on=True,
                    expected_voltage=voltage, expected_current=current, expected_range=output_range,
                    auto_record=False, **shared), stop)
            else:
                result = self._submit(lambda: view.set_output(False), stop)
            if result is None:
                return Confirmation(step.target, step.action, False, None)
            if result.output_enabled is not enabled:
                raise SequenceFault("Expected OUTPUT state was not confirmed.")
            self.expected_on = enabled
        # Require the existing deferred monitor to finish before confirming
        # each step. Short pulses therefore cannot starve sampled protection.
        # STOP skips this wait and uses the priority OFF path below.
        if not self._settle(stop):
            return Confirmation(step.target, step.action, False, None)
        if step.action == Action.OUTPUT_OFF:
            self.last_off = True
        return Confirmation(step.target, step.action, True, self.expected_on)

    def force_off(self):
        key = self.session.session_id
        try:
            snaps = self._snapshots()
            if self.last_off and all(s.status == SessionStatus.READY and s.state is not None
                    and s.state.output_enabled is False and not s.verification_pending
                    and not s.state.faults and not s.protection.trip_reason
                    and s.operation is None
                    and (datetime.now(timezone.utc)-s.state.timestamp_utc).total_seconds() <= self._age_limit()
                    for s in snaps.values()):
                return (OffResult(key, True, "Last step confirmed OFF; no redundant write."),)
            if not self.session.alive or any(s.status != SessionStatus.READY for s in snaps.values()):
                return (OffResult(key, False, "Session lost; check physical output."),)
            # Priority OFF in DeviceSession/dual controller independently of
            # faults, stale measurements or pending background verification.
            result = self._submit(lambda: self.group_view.set_output(False))
            confirmed = result is not None and result.output_enabled is False
            return (OffResult(key, confirmed, "OFF readback" if confirmed else "OFF NOT VERIFIED"),)
        except Exception as exc:
            return (OffResult(key, False, str(exc)),)

    def release(self):
        if not self.closed:
            try:
                for view in self.recordings_started:
                    view.stop_recording()
            finally:
                self.closed = True
                self.session.release_profile(self.token)
