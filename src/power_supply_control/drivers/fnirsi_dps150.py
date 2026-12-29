"""Binary driver for single-output DPS-150.

Uses the shared DeviceState and operation lock, but deliberately not the SCPI
driver or discovery path. Only confirmed V1.2 layout and commands are enabled.
Stage 4.2 supports verified hardware threshold writes while output is OFF.
Stage 4.3 adds verified OFF from an observed trip and read-only reset preflight.
Software CC timing belongs to the session worker. Stage 4.4 adds verified OFF-only presets.
"""
from dataclasses import replace
from math import isclose, isfinite
import struct
from time import monotonic, sleep
from typing import Callable

from .base import (
    PowerSupplyDriver, DeviceState, OutputRange, RegulationMode, ControlRejected,
    CommandVerificationError, InstrumentResponseError, MemorySlotInfo,
)
from ..identity import DeviceIdentity
from ..progress import ReadingProgress, ProgressCallback
from ..registry import DeviceProfile, DeviceCapabilities, OutputChannelProfile, RangeLimits, OutputControlScope
from ..transport.base import TransportError
from ..transport.dps150_protocol import (
    DPS150Snapshot, Register, ProtocolError, decode_snapshot, text_reply,
    DPS150Protection, PROTECTION_FIELDS, protection_values_match,
)
from ..transport.dps150_transport import DPS150Transport


# Capabilities enumerate implemented control features, not the instrument's
# theoretical abilities. Verified binary threshold support is enabled on
# identification; preset writes are also firmware-gated.
DPS150_PROFILE = DeviceProfile(
    "DPS-150", "FNIRSI_DPS150",
    (OutputChannelProfile("1", (RangeLimits("FIXED", 30.0, 5.0),)),),
    DeviceCapabilities(memory_slots=6, memory_names=False, display_text=False,
                       beep=False, ovp=False, ocp=False, cc_timeout=True),
    OutputControlScope.INSTRUMENT,
)


class FnirsiDPS150Driver(PowerSupplyDriver):
    """Binary driver for Stage 2 independent bench tests.

    Control is disabled by default. The caller must opt in explicitly. No
    write occurs during connect/disconnect, apart from session start/end.
    The snapshot timestamp denotes host reception, not ADC sample time.
    """
    voltage_tolerance = 0.0005  # provisional readback comparison, not accuracy
    current_tolerance = 0.0005

    def __init__(self, transport: DPS150Transport, *, allow_control=False,
                 write_settle_s=0.15, verify_window_s=0.5, protection_settle_s=0.2):
        if not isinstance(transport, DPS150Transport):
            raise TypeError("DPS150 requires the dedicated binary transport.")
        if type(allow_control) is not bool:
            raise ValueError("allow_control must be Boolean.")
        if not (isfinite(write_settle_s) and 0 <= write_settle_s <= 2
                and isfinite(verify_window_s) and 0 <= verify_window_s <= 2
                and isfinite(protection_settle_s) and 0 <= protection_settle_s <= 2):
            raise ValueError("Invalid write verification timings.")
        super().__init__(transport, DPS150_PROFILE)
        self.allow_control = allow_control
        self.write_settle_s = write_settle_s
        self.verify_window_s = verify_window_s
        self.protection_settle_s = protection_settle_s
        self.identity: DeviceIdentity | None = None
        self.version_df: str | None = None
        self._control_blocked = False
        self.last_snapshot: DPS150Snapshot | None = None
        self.last_off_verified = False
        self.failure_off_attempted = False
        self.failure_observation: DPS150Snapshot | None = None

    @property
    def query_count(self):
        return self.transport.query_count

    @property
    def write_count(self):
        return self.transport.write_count

    def connect(self) -> DeviceIdentity:
        with self._operation_lock:
            if self.identity is not None and self.transport.is_connected:
                if self.transport.poisoned:
                    raise TransportError("Reconnect the DPS-150 transport.")
                return self.identity
            self.identity = None
            self.version_df = None
            self.last_snapshot = None
            self.last_off_verified = False
            self.failure_off_attempted = False
            self.failure_observation = None
            self._control_blocked = False
            try:
                self.transport.connect()
                model = text_reply(self.transport.query_register(Register.MODEL), Register.MODEL)
                if model != "DPS-150":
                    raise ControlRejected(f"Unexpected binary instrument: {model}.")
                fw = text_reply(self.transport.query_register(Register.FIRMWARE), Register.FIRMWARE)
                self.version_df = text_reply(self.transport.query_register(Register.VERSION_DF), Register.VERSION_DF)
                if fw != "V1.2":
                    raise ControlRejected(f"DPS-150 firmware {fw} not validated with Stage 2.")
                self.profile = replace(DPS150_PROFILE, capabilities=replace(
                    DPS150_PROFILE.capabilities, binary_thresholds=self.version_df == "V1.0",
                    binary_presets=self.version_df == "V1.0"))
                # USB descriptor serial, not an asserted instrument *IDN? serial.
                self.identity = DeviceIdentity("FNIRSI", model, self.transport.usb_serial or "0", fw)
                self.read_snapshot()
                return self.identity
            except BaseException:
                self.identity = None
                try:
                    self.transport.close()
                except Exception:
                    pass
                raise

    def close(self):
        """Release the remote session; does not change the output state."""
        with self._operation_lock:
            try:
                self.transport.close()
            finally:
                self.identity = None

    def _require_identity(self):
        if self.identity is None:
            raise ControlRejected("Identify and connect the DPS-150 first.")

    def _require_control(self, *, off=False):
        self._require_identity()
        if not self.allow_control:
            raise ControlRejected("DPS-150 experimental control not authorized.")
        if self._control_blocked and not off:
            raise ControlRejected("Previous control operation failed; reconnect before another write.")

    def read_snapshot(self) -> DPS150Snapshot:
        with self._operation_lock:
            self._require_identity()
            try:
                self.last_snapshot = decode_snapshot(self.transport.query_register(Register.SNAPSHOT))
            except ProtocolError as exc:
                self.last_snapshot = None
                self.last_off_verified = False
                self._control_blocked = True
                raise InstrumentResponseError(str(exc)) from exc
            except BaseException:
                self.last_snapshot = None
                self.last_off_verified = False
                self._control_blocked = True
                raise
            self.last_off_verified = not self.last_snapshot.output_enabled
            return self.last_snapshot

    @staticmethod
    def device_state(s: DPS150Snapshot) -> DeviceState:
        faults = (s.protection,) if s.protection_code != 0 else ()
        if faults:
            mode = RegulationMode.FAULT
        elif s.mode_raw not in (0, 1):
            mode = RegulationMode.UNKNOWN
            faults = ("UNKNOWN_REGULATION",)
        elif not s.output_enabled:
            mode = RegulationMode.OFF
        elif s.mode_raw == 1:
            mode = RegulationMode.CV
        else:
            mode = RegulationMode.CC
        return DeviceState(s.output_enabled, OutputRange.FIXED, s.set_v, s.set_i,
                           s.measured_v, s.measured_i, mode, s.protection_code,
                           faults, s.received_utc)

    def read_state(self, *, on_progress: ProgressCallback | None = None) -> DeviceState:
        with self._operation_lock:
            if on_progress:
                on_progress(ReadingProgress(0))
            state = self.device_state(self.read_snapshot())
            if on_progress:
                on_progress(ReadingProgress(5))
            return state

    def read_fast_state(self, previous: DeviceState) -> DeviceState:
        # Full packet is ~1–31 ms on the tested firmware. Unsolicited frames
        # observed in Stage 1 do not report OUTPUT/protection in every cycle.
        # Never merge a fresh measurement with stale status.
        return self.read_state()

    @staticmethod
    def _number(value, label):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
            raise ControlRejected(f"Invalid {label}.")
        return float(value)

    @classmethod
    def _matches(cls, actual_v, actual_i, target_v, target_i):
        return (isclose(actual_v, target_v, rel_tol=0, abs_tol=cls.voltage_tolerance)
                and isclose(actual_i, target_i, rel_tol=0, abs_tol=cls.current_tolerance))

    @staticmethod
    def _check_health(s):
        if s.protection_code:
            raise ControlRejected(f"DPS-150 protection active: {s.protection}.")
        if s.mode_raw not in (0, 1):
            raise ControlRejected("Unknown regulation status.")

    @classmethod
    def _validate_limits(cls, s, voltage, current):
        cls._check_health(s)
        # Nominal maxima from manufacturer; firmware reported 5.1 A in the
        # trace, which is not used to expand the published 5 A rating.
        if not 0 <= voltage <= min(30.0, s.limit_v):
            raise ControlRejected(f"Voltage outside dynamic limit {min(30.0, s.limit_v):.3f} V.")
        if not 0 <= current <= min(5.0, s.limit_i):
            raise ControlRejected(f"Current outside dynamic limit {min(5.0, s.limit_i):.3f} A.")
        if not voltage < s.ovp_v or not current <= s.ocp_a:
            raise ControlRejected("Setpoint conflicts with reported OVP/OCP.")
        if voltage * current > min(150.0, s.opp_w):
            raise ControlRejected("Setpoint product exceeds rated/reported power limit.")
        if not (5 <= s.input_v <= 30 and s.input_v > max(voltage, s.lvp_v)):
            raise ControlRejected("Input voltage outside recommended range or insufficient headroom.")
        if not s.temperature_c < s.otp_c:
            raise ControlRejected("Temperature at/above reported OTP threshold.")

    @staticmethod
    def _validate_range(expected_range):
        if expected_range is not None and expected_range != OutputRange.FIXED:
            raise ControlRejected("DPS-150 has a fixed output range.")

    def _abort_mutation(self, cause):
        """Stop further writes; best-effort OFF with honest verification status."""
        self._control_blocked = True
        # Preserve an actually observed hardware fault before OFF readback can
        # replace it with a healthy snapshot. Never infer a code from a timeout.
        if self.last_snapshot is not None and self.device_state(self.last_snapshot).faults:
            self.failure_observation = self.last_snapshot
        self.failure_off_attempted = True
        self.last_off_verified = False
        detail = "OFF could not be verified; check front panel."
        try:
            self.transport.emergency_output_off()
            if not self.transport.poisoned:
                sleep(self.write_settle_s)
                after = self.read_snapshot()
                if not after.output_enabled:
                    detail = "OUTPUT OFF flag verified; residual voltage may remain."
        except Exception as off_error:
            detail += f" Cleanup: {off_error}"
        return CommandVerificationError(f"{cause} {detail}")

    def _write_verified(self, reg, value, *, output, v, i, profile_thresholds=None):
        """Transmit once. On mismatch, only repeat readbacks (never the write)."""
        self.last_off_verified = False
        try:
            self.transport.write_setting(reg, value)
            sleep(self.write_settle_s)
            deadline = monotonic() + self.verify_window_s
            while True:
                s = self.read_snapshot()
                if profile_thresholds is not None and DPS150Protection.from_snapshot(s) != profile_thresholds:
                    raise CommandVerificationError("DPS-150 thresholds changed during profile write.")
                # Faults always abort enabling/setpoint changes, but OFF must
                # remain possible in a trip; do not conflate OFF with no fault.
                if (reg != Register.OUTPUT or value is True) and (s.protection_code or s.mode_raw not in (0, 1)):
                    raise CommandVerificationError(f"Protection/unknown state after write: {self.device_state(s).faults}; raw={s.protection_code}.")
                if s.output_enabled != output and reg != Register.OUTPUT:
                    raise CommandVerificationError("Unexpected output change during setpoint update.")
                # OFF readback is sufficient to confirm the output command,
                # regardless of a coincident change in stored setpoints.
                if s.output_enabled == output and (
                    (reg == Register.OUTPUT and value is False)
                    or self._matches(s.set_v, s.set_i, v, i)
                ):
                    if reg != Register.OUTPUT or value is True:
                        self._validate_limits(s, s.set_v, s.set_i)
                    return s
                if monotonic() >= deadline:
                    raise CommandVerificationError("Readback did not confirm the output/setpoints.")
                sleep(min(0.04, max(0, deadline-monotonic())))
        except BaseException as exc:
            self._control_blocked = True
            if reg == Register.OUTPUT and value is False:
                self.failure_off_attempted = True
                # OFF was already sent once; do not repeatedly write.
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                raise CommandVerificationError(
                    f"OUTPUT OFF transaction not verified: {exc}. Physically check output.") from exc
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                self._abort_mutation(exc)
                raise
            raise self._abort_mutation(exc) from exc

    def read_thresholds(self) -> DPS150Snapshot:
        """One full binary snapshot reads all five actual thresholds."""
        return self.read_snapshot()

    @staticmethod
    def _protection_match(a, b):
        return protection_values_match(a, b)

    @classmethod
    def _check_protection_invariants(cls, before, after, field):
        cls._check_health(after)
        if after.output_enabled:
            raise CommandVerificationError("Output unexpectedly enabled during protection write.")
        if (not cls._matches(after.set_v, after.set_i, before.set_v, before.set_i)
                or before.presets != after.presets
                or before.brightness_raw != after.brightness_raw
                or before.volume_raw != after.volume_raw
                or before.metering_raw != after.metering_raw
                or before.device_index_raw != after.device_index_raw):
            raise CommandVerificationError("Unrelated instrument settings changed during protection write.")
        for p in PROTECTION_FIELDS:
            if p != field and not cls._protection_match(getattr(before, p.name), getattr(after, p.name)):
                raise CommandVerificationError(f"Unexpected change of {p.label} during {field.label} write.")

    def set_thresholds(self, desired: DPS150Protection, *, expected: DPS150Protection) -> DPS150Snapshot:
        """Only changed thresholds; one write then readback each, no blind rollback.

        Preflight uses a fresh instrument snapshot. The caller supplies the
        observed baseline to reject stale drafts. SET is OFF-only, and uses
        the conservative 200 ms delay confirmed on V1.2 / DF V1.0.
        """
        with self._operation_lock:
            self._require_control()
            if self.version_df != "V1.0":
                raise ControlRejected("Protection writes validated only with DPS-150 DF V1.0.")
            if not isinstance(desired, DPS150Protection) or not isinstance(expected, DPS150Protection):
                raise ControlRejected("Protection values and observed baseline required.")
            try:
                desired = desired.wire_values()
            except ProtocolError as exc:
                raise ControlRejected(str(exc)) from exc
            for p in PROTECTION_FIELDS:
                self._number(getattr(expected, p.name), "observed " + p.label)
            before = self.read_snapshot()
            self._check_health(before)
            if before.output_enabled:
                raise ControlRejected("Switch OUTPUT OFF before changing protection thresholds.")
            baseline = DPS150Protection.from_snapshot(before)
            if not baseline.values_match(expected):
                raise ControlRejected("Protection thresholds changed since editing. Press Get and review.")
            changes = [(p, getattr(desired, p.name)) for p in PROTECTION_FIELDS
                       if not self._protection_match(getattr(desired, p.name), getattr(before, p.name))]
            # Validate final and all intermediate combinations before the
            # first write; never silently modify the voltage/current setpoints.
            planned = before
            for p, value in changes:
                planned = replace(planned, **{p.name: value})
                self._validate_limits(planned, planned.set_v, planned.set_i)
            if not changes:
                return before
            actual = before
            completed = []
            field = changes[0][0]
            try:
                for field, value in changes:
                    # Recheck live input/temperature and limits from the latest readback.
                    proposed = replace(actual, **{field.name: value})
                    self._validate_limits(proposed, actual.set_v, actual.set_i)
                    previous = actual
                    self.last_off_verified = False
                    self.transport.write_setting(field.register, value)
                    sleep(self.protection_settle_s)
                    deadline = monotonic() + self.verify_window_s
                    while True:
                        observed = self.read_snapshot()
                        self._check_protection_invariants(previous, observed, field)
                        observed_value = getattr(observed, field.name)
                        if self._protection_match(observed_value, value):
                            self._validate_limits(observed, observed.set_v, observed.set_i)
                            actual = observed
                            completed.append(field.label)
                            break
                        if not self._protection_match(observed_value, getattr(previous, field.name)):
                            raise CommandVerificationError(f"{field.label}: unexpected readback {observed_value:g}.")
                        if monotonic() >= deadline:
                            raise CommandVerificationError(f"{field.label}: requested value not confirmed.")
                        sleep(min(.04, max(0, deadline-monotonic())))
                # Unchanged fields have been compared on every full snapshot.
                if not DPS150Protection.from_snapshot(actual).values_match(desired):
                    raise CommandVerificationError("Final threshold readback differs from requested values.")
                return actual
            except BaseException as exc:
                detail = (f"Protection SET stopped at {field.label}; confirmed: "
                          f"{', '.join(completed) or 'none'}. {exc} "
                          "No automatic rollback; review actual thresholds before using the output.")
                error = self._abort_mutation(detail)
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                raise error from exc

    @classmethod
    def _plan_setpoint_changes(cls, before, v, i, *, change_v=True, change_i=True):
        """Validate requested and float32 intermediate V/I using actual limits."""
        cls._validate_limits(before, v, i)
        changes = []
        if change_v and not isclose(v, before.set_v, abs_tol=0.000001, rel_tol=0):
            changes.append((Register.VOLTAGE, v, v < before.set_v))
        if change_i and not isclose(i, before.set_i, abs_tol=0.000001, rel_tol=0):
            changes.append((Register.CURRENT, i, i < before.set_i))
        # Independent writes: reduce before increasing, then current first.
        changes.sort(key=lambda x: (not x[2], x[0] != Register.CURRENT))
        vv, ii = before.set_v, before.set_i
        for reg, value, _ in changes:
            value = struct.unpack("<f", struct.pack("<f", value))[0]
            vv, ii = (value, ii) if reg == Register.VOLTAGE else (vv, value)
            cls._validate_limits(before, vv, ii)
        return changes, vv, ii

    def validate_profile_pairs(self, pairs):
        """Fresh read-only preflight of every planned SET, including repeat boundary."""
        with self._operation_lock:
            self._require_control()
            if not self.profile.capabilities.binary_thresholds:
                raise ControlRejected("Output Profiles require DPS-150 V1.2 / DF V1.0.")
            raw = self.read_snapshot()
            self._check_health(raw)
            if raw.output_enabled:
                raise ControlRejected("Initial OUTPUT OFF not confirmed.")
            planned = raw
            for index, (v, i) in enumerate(pairs, 1):
                try:
                    _, v, i = self._plan_setpoint_changes(planned, v, i)
                except ControlRejected as exc:
                    raise ControlRejected(f"Profile V/I transition {index}: {exc}") from exc
                planned = replace(planned, set_v=v, set_i=i)
            return raw

    @staticmethod
    def _check_profile_guard(raw, guard, *, enabling=False):
        if guard is None:
            return
        thresholds, voltage, current = guard
        if DPS150Protection.from_snapshot(raw) != thresholds:
            raise ControlRejected("DPS-150 thresholds changed since profile verification.")
        if (raw.set_v, raw.set_i) != (voltage, current):
            raise ControlRejected("DPS-150 working V/I changed since profile verification.")
        if enabling and raw.output_enabled:
            raise ControlRejected("DPS-150 output unexpectedly ON before profile enable.")

    def set_setpoints(self, *, voltage=None, current=None, allow_live=False,
                      expected_output=None, expected_range=None, profile_guard=None) -> DeviceState:
        with self._operation_lock:
            self._require_control()
            if type(allow_live) is not bool:
                raise ControlRejected("Live authorization must be Boolean.")
            self._validate_range(expected_range)
            before = self.read_snapshot()
            self._check_profile_guard(before, profile_guard)
            if expected_output is not None and (type(expected_output) is not bool
                                                or before.output_enabled != expected_output):
                raise ControlRejected("Output changed since caller's last confirmation.")
            if before.output_enabled and not allow_live:
                raise ControlRejected("Live setpoint changes require explicit authorization.")
            v = before.set_v if voltage is None else self._number(voltage, "voltage")
            i = before.set_i if current is None else self._number(current, "current")
            self._validate_limits(before, v, i)
            changes, _, _ = self._plan_setpoint_changes(before, v, i,
                change_v=voltage is not None, change_i=current is not None)
            after = before
            written = False
            for reg, value, _ in changes:
                vv, ii = ((value, after.set_i) if reg == Register.VOLTAGE
                          else (after.set_v, value))
                try:
                    self._validate_limits(after, vv, ii)
                except ControlRejected as exc:
                    if written and before.output_enabled:
                        raise self._abort_mutation(exc) from exc
                    raise
                after = self._write_verified(reg, value, output=before.output_enabled, v=vv, i=ii,
                                             profile_thresholds=profile_guard[0] if profile_guard else None)
                written = True
            return self.device_state(after)

    def set_output_state(self, enabled, *, expected_voltage=None, expected_current=None,
                         expected_range=None, before_enable: Callable[[DeviceState], None] | None = None,
                         profile_guard=None):
        if type(enabled) is not bool:
            raise ControlRejected("Output command must be Boolean.")
        with self._operation_lock:
            self._require_control(off=not enabled)
            self._validate_range(expected_range)
            try:
                before = self.read_snapshot()
            except Exception as exc:
                if not enabled:
                    raise self._abort_mutation(exc) from exc
                raise
            if enabled:
                self._check_profile_guard(before, profile_guard, enabling=True)
                v = before.set_v if expected_voltage is None else self._number(expected_voltage, "voltage")
                i = before.set_i if expected_current is None else self._number(expected_current, "current")
                self._validate_limits(before, before.set_v, before.set_i)
                if not self._matches(before.set_v, before.set_i, v, i):
                    raise ControlRejected("Setpoints differ from caller's expected values.")
                if not before.output_enabled and before_enable is not None:
                    before_enable(self.device_state(before))
                    before = self.read_snapshot()
                    self._validate_limits(before, before.set_v, before.set_i)
                    if before.output_enabled or not self._matches(before.set_v, before.set_i, v, i):
                        raise ControlRejected("State changed during enable preparation.")
            if before.output_enabled == enabled:
                return self.device_state(before)
            # Do not wait for analog settling or assume 0 V when OFF.
            after = self._write_verified(Register.OUTPUT, enabled, output=enabled,
                                         v=before.set_v, i=before.set_i,
                                         profile_thresholds=profile_guard[0] if enabled and profile_guard else None)
            return self.device_state(after)

    def shutdown_observed_trip(self, state: DeviceState) -> DeviceState:
        """Use the worker's exact current binary observation, no extra pre-read.

        One OFF packet only if the output was observed ON. The packet must be
        followed by a full snapshot confirming the output flag. Faults may
        remain active after OFF and are not cleared by this method.
        """
        with self._operation_lock:
            self._require_control(off=True)
            raw = self.last_snapshot
            if raw is None or state.timestamp_utc != raw.received_utc or state.output_enabled != raw.output_enabled:
                raise ControlRejected("No matching fresh binary observation for trip shutdown.")
            if not raw.output_enabled:
                return self.device_state(raw)
            after = self._write_verified(Register.OUTPUT, False, output=False,
                                         v=raw.set_v, i=raw.set_i)
            return self.device_state(after)

    def reset_software_latch_preflight(self) -> DeviceState:
        """No hardware reset command; require a fresh healthy OFF snapshot."""
        with self._operation_lock:
            self._require_control()
            raw = self.read_snapshot()
            if raw.output_enabled:
                raise ControlRejected("OUTPUT must be OFF before resetting the software latch.")
            if raw.protection_code:
                raise ControlRejected(f"Instrument still reports {raw.protection} (code {raw.protection_code}). "
                                      "Clear the fault at the instrument; no remote hardware reset is implemented.")
            self._check_health(raw)
            return self.device_state(raw)

    def set_output(self, enabled, *, expected_voltage=None, expected_current=None):
        return self.set_output_state(enabled, expected_voltage=expected_voltage,
                                     expected_current=expected_current).output_enabled

    def set_range(self, output_range):
        self._validate_range(output_range)
        if output_range != OutputRange.FIXED:
            raise ControlRejected("DPS-150 has a fixed output range.")
        return self.read_state()

    @property
    def supports_memory_names(self):
        return False

    def read_presets(self):
        """One non-destructive snapshot reads all six stored pairs."""
        return self.read_snapshot().presets

    @staticmethod
    def _check_slot(slot):
        if type(slot) is not int or not 1 <= slot <= 6:
            raise ControlRejected("Select memory M1–M6.")

    def read_memory_slot(self, slot):
        self._check_slot(slot)
        # Slot metadata only; actual V/I comes from the single full snapshot.
        return MemorySlotInfo(slot, False)

    def _preset_preflight(self, slot):
        self._require_control()
        self._check_slot(slot)
        if not self.profile.capabilities.binary_presets:
            raise ControlRejected("Preset control validated only on DPS-150 V1.2 / DF V1.0.")
        raw = self.read_snapshot()
        self._check_health(raw)
        if raw.output_enabled:
            raise ControlRejected("Switch OUTPUT OFF before saving or recalling configurations.")
        return raw

    @staticmethod
    def _pair(raw, slot):
        if slot == 0:
            return raw.set_v, raw.set_i
        p = raw.presets[slot-1]
        return p.voltage, p.current

    @classmethod
    def _pair_matches(cls, a, b):
        return cls._matches(*a, *b)

    @classmethod
    def _check_preset_invariants(cls, before, after, slot, field):
        cls._check_health(after)
        if after.output_enabled:
            raise CommandVerificationError("Output unexpectedly enabled during preset operation.")
        for p in PROTECTION_FIELDS:
            if getattr(before, p.name) != getattr(after, p.name):
                raise CommandVerificationError(f"Unexpected change of {p.label} during preset operation.")
        for attr in ("brightness_raw", "volume_raw", "metering_raw", "device_index_raw"):
            if getattr(before, attr) != getattr(after, attr):
                raise CommandVerificationError(f"Unexpected change of {attr} during preset operation.")
        for n in range(7):
            for j in (0, 1):
                if (n, j) != (slot, field) and cls._pair(before, n)[j] != cls._pair(after, n)[j]:
                    label = "working" if n == 0 else f"M{n}"
                    raise CommandVerificationError(f"Unexpected change of {label} {'V' if j == 0 else 'I'}.")

    def _write_preset_pair(self, raw, slot, values):
        """Verify every independent field; never retry a SET or roll back blindly.

        slot 0 is the C1/C2 working pair (Recall); 1..6 are memory.
        Always require healthy OFF; all other decoded settings must be unchanged.
        """
        v, i = values
        self._validate_limits(raw, v, i)
        target = tuple(struct.unpack("<f", struct.pack("<f", x))[0] for x in values)
        self._validate_limits(raw, *target)
        old = self._pair(raw, slot)
        changes = [j for j in (0, 1) if old[j] != target[j]]
        changes.sort(key=lambda j: (target[j] >= old[j], j != 1))
        # Both fields have independent writes. Try the preferred safe order
        # first; a different order may be needed if old memory is above a
        # current limit. Never attempt an invalid intermediate pair.
        for candidate in (changes, list(reversed(changes))):
            planned = list(old)
            try:
                for j in candidate:
                    planned[j] = target[j]
                    self._validate_limits(raw, *planned)
            except ControlRejected:
                continue
            changes = candidate
            break
        else:
            raise ControlRejected("No safe intermediate preset values; check input and protection limits.")
        actual = raw
        completed = []
        label = "Recall" if slot == 0 else f"Save M{slot}"
        try:
            for j in changes:
                planned = list(self._pair(actual, slot))
                planned[j] = target[j]
                self._validate_limits(actual, *planned)
                previous = actual
                reg = Register((0xC1 if slot == 0 else 0xC5 + 2*(slot-1)) + j)
                self.last_off_verified = False
                # Hardware bench confirmed 200 ms for both C5..D0 and C1/C2.
                self.transport.write_setting(reg, target[j])
                sleep(self.protection_settle_s)
                deadline = monotonic() + self.verify_window_s
                while True:
                    observed = self.read_snapshot()
                    self._check_preset_invariants(previous, observed, slot, j)
                    got = self._pair(observed, slot)[j]
                    if abs(got - target[j]) <= (self.current_tolerance if j else self.voltage_tolerance):
                        self._validate_limits(observed, *self._pair(observed, slot))
                        actual = observed
                        completed.append("I" if j else "V")
                        break
                    if got != self._pair(previous, slot)[j] or monotonic() >= deadline:
                        raise CommandVerificationError(f"{label}: requested {'I' if j else 'V'} not confirmed.")
                    sleep(min(.04, max(0, deadline-monotonic())))
            if not self._pair_matches(self._pair(actual, slot), target):
                raise CommandVerificationError(f"{label}: final pair differs from requested values.")
            return self.device_state(actual)
        except BaseException as exc:
            error = self._abort_mutation(f"{label} stopped; confirmed: {', '.join(completed) or 'none'}. "
                                         f"{exc} No automatic rollback; review working V/I and memory.")
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            raise error from exc

    def save_memory_slot(self, slot, *, confirm_overwrite=False, expected=None, expected_working=None):
        if confirm_overwrite is not True:
            raise ControlRejected("Explicit memory overwrite confirmation required.")
        with self._operation_lock:
            raw = self._preset_preflight(slot)
            if expected is not None and raw.presets[slot-1] != expected:
                raise ControlRejected("Stored configuration changed since selection. Refresh and review.")
            if expected_working is not None and self._pair(raw, 0) != expected_working:
                raise ControlRejected("Working setpoints changed since confirmation.")
            return self._write_preset_pair(raw, slot, self._pair(raw, 0))

    def recall_memory_slot(self, slot, *, confirm_unloaded=False, settings_only=False, expected=None):
        if confirm_unloaded is not True:
            raise ControlRejected("Explicit unloaded-bench confirmation required.")
        with self._operation_lock:
            raw = self._preset_preflight(slot)
            if expected is not None and raw.presets[slot-1] != expected:
                raise ControlRejected("Stored configuration changed since selection. Refresh and review.")
            # Copy the freshly read V/I pair to working C1/C2. No native
            # group-select command, stored threshold mutation or OUTPUT ON.
            return self._write_preset_pair(raw, 0, self._pair(raw, slot))

    def show_message(self, text):
        return False

    def update_message(self, text):
        return None

    def clear_message(self):
        return None

    def beep(self):
        raise ControlRejected("Identification beep not supported.")
