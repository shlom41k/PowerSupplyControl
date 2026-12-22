"""N5700 driver (Keysight manual 9018-04960, pp. 69, 76–80).

The shared legacy base supplies transaction helpers and snapshot assembly,
NOT the N5700-specific SCPI semantics. Overrides below prohibit legacy
range, APPL, display, memory and protection commands.
"""
from dataclasses import replace
from math import isclose, isfinite, ceil
from time import monotonic, sleep
import re

from .base import (CommandVerificationError, ControlRejected, InstrumentResponseError,
                   OutputRange, RegulationMode, parse_boolean)
from .keysight_scpi import KeysightScpiDriver
from ..protection import HardwareProtection, UNRPolicy


class KeysightN5700Driver(KeysightScpiDriver):
    supported_models = frozenset(f"N{n}A" for n in (*range(5741, 5753), *range(5761, 5773)))
    # Packed condition: low 16 bits = Questionable, high 16 = Operation.
    fault_bits = {1: "OVERVOLTAGE_PROTECTION", 2: "OVERCURRENT_PROTECTION",
                  4: "AC_FAIL", 16: "OVERTEMPERATURE", 512: "INHIBIT",
                  1024: "UNREGULATED"}
    display_max_chars = 0
    # Experimental settling budget after the first isolated UNR sample,
    # not a hardware guarantee. Do not spend it on initial SCPI verification.
    # N5767A data sheet (5989-1330): 80 ms up response at full resistive load.
    # Retry only an isolated UNR with output confirmed enabled; all other
    # status faults, including CC concurrently with UNR, remain immediate.
    startup_settle_seconds = 0.500
    startup_poll_seconds = 0.020
    startup_max_retries = 25
    unr_policy = UNRPolicy()

    def apply_unr_policy(self, policy: UNRPolicy):
        if not isinstance(policy, UNRPolicy):
            raise ControlRejected("Invalid UNR policy.")
        self.unr_policy = policy
        self.startup_settle_seconds = policy.timeout_ms / 1000
        self.startup_poll_seconds = policy.retry_delay_ms / 1000
        self.startup_max_retries = ceil(policy.timeout_ms / policy.retry_delay_ms)
    last_enable_trace = ()
    last_enable_preflight_ms = None
    ovp_bounds = dict(zip((6,8,12.5,20,30,40,60,80,100,150,300,600),
                          zip((.5,.5,1,1,2,2,5,5,5,5,5,5),
                              (7.5,10,15,24,36,44,66,88,110,165,330,660))))

    def _read_range(self):
        return OutputRange.FIXED

    def _read_register(self, command):
        self._poll_checkpoint()
        raw = self._query(command).strip()
        if not re.fullmatch(r"\+?[0-9]{1,5}", raw) or int(raw) > 65535:
            raise InstrumentResponseError(f"{command}: invalid register {raw!r}")
        return int(raw)

    def _read_condition(self):
        q = self._read_register("STAT:QUES:COND?")
        oper = self._read_register("STAT:OPER:COND?")
        return (oper << 16) | q

    def decode_condition(self, output, condition):
        q, oper = condition & 0xffff, condition >> 16
        unr = bool(q & 1024)
        faults = tuple(name for mask,name in self.fault_bits.items()
                       if q & mask and (mask != 1024 or self.unr_policy.enabled))
        if q & ~sum(self.fault_bits) or oper & ~(32|256|1024):
            faults += ("UNKNOWN_STATUS_BITS",)
        if oper & 32:
            faults += ("TRIGGER_WAIT",)  # unsupported trigger sequence
        if oper & 256 and oper & 1024:
            faults += ("CONFLICTING_REGULATION",)
        if faults:
            return RegulationMode.FAULT, faults
        if not output:
            return RegulationMode.OFF, ()
        if oper & 1024:
            return RegulationMode.CC, ()
        if unr and not self.unr_policy.enabled:
            return RegulationMode.UNREGULATED, ()
        if oper & 256:
            return RegulationMode.CV, ()
        # Do not infer CV when the instrument reports neither mode.
        return RegulationMode.UNKNOWN, ("UNKNOWN_REGULATION",)

    @property
    def verification_tolerances(self):
        # Provisional conservative setpoint readback tolerance; NOT accuracy.
        # Validate actual rounding on hardware before declaring support stable.
        v, i = self._limits(OutputRange.FIXED)
        return max(.001, v*.0001), max(.001, i*.0001)

    def _check_error(self, phase):
        raw = self._query("SYST:ERR?").strip()
        if not re.fullmatch(r'\+?0\s*,\s*"?NO ERROR"?', raw, flags=re.I):
            raise CommandVerificationError(f"{phase}: SCPI error or unexpected response {raw!r}")

    def _write_and_wait(self, command):
        super()._write_and_wait(command)
        self._check_error(command)

    def set_range(self, output_range, **kwargs):
        raise ControlRejected("N5700 has a fixed output range.")

    def validate_profile_voltage_window(self, minimum, maximum, hw):
        """Read-only validation of all requested levels using one UVL query."""
        low = self._read_number("VOLT:LIM:LOW?")
        if low < 0 or low > self._limits(OutputRange.FIXED)[0]:
            raise InstrumentResponseError("Invalid N5700 low voltage limit.")
        if minimum < low/.95 or maximum*1.05 > hw.ovp_voltage + 1e-9:
            raise ControlRejected("N5700 voltage must satisfy UVL / 0.95 and OVP / 1.05.")

    def _check_voltage_window(self, voltage, hw):
        self.validate_profile_voltage_window(voltage, voltage, hw)

    def set_setpoints(self, *, voltage=None, current=None, allow_live=False,
                      expected_output=None, expected_range=None, verified_before=None, compact=False):
        if voltage is None and current is None:
            raise ControlRejected("Specify at least one setpoint.")
        with self._operation_lock:
            # Fresh control values, including dynamic hardware limits, on every mutation.
            before = self.read_state()
            if not allow_live:
                self._require_output_off(before)
            if expected_output is not None and before.output_enabled != expected_output:
                raise ControlRejected("Output state changed since request.")
            if expected_range is not None and expected_range != OutputRange.FIXED:
                raise ControlRejected("Unexpected output range.")
            if before.faults or before.regulation_mode == RegulationMode.UNKNOWN:
                raise ControlRejected("Fault or unknown status blocks setting changes.")
            v = before.voltage_setpoint if voltage is None else voltage
            i = before.current_limit if current is None else current
            self._validate_setpoints(v, i, OutputRange.FIXED)
            hw = self.read_protection()
            self._check_voltage_window(v, hw)
            changes = []
            if v != before.voltage_setpoint:
                changes.append(("VOLT", v, before.voltage_setpoint))
            if i != before.current_limit:
                changes.append(("CURR", i, before.current_limit))
            # Lower setpoints before raising another. N5700 has separate
            # voltage/current commands; no assumption of atomic dual update.
            changes.sort(key=lambda item: item[1] > item[2])
            try:
                after = before
                for command, value, old in changes:
                    self._write_and_wait(f"{command} {value:.12g}")
                    after = self.read_control_state(after, setpoints=True)
                    if after.faults:
                        if self.monitor_protection:
                            return after
                        raise CommandVerificationError("Fault during N5700 setpoint update.")
                    if after.output_enabled != before.output_enabled:
                        raise CommandVerificationError("Output changed during setpoint update.")
                    # Verify the changed value immediately, full pair below.
                    actual = after.voltage_setpoint if command == "VOLT" else after.current_limit
                    tolerance = self.verification_tolerances[0 if command == "VOLT" else 1]
                    if not isclose(actual, value, rel_tol=0, abs_tol=tolerance):
                        raise CommandVerificationError(f"{command} readback mismatch.")
                after = self.read_control_state(before, setpoints=True) if compact else self.read_state()
                if after.output_enabled != before.output_enabled or after.faults:
                    raise CommandVerificationError("Unexpected state after N5700 Set.")
                self._verify_setpoints(after, v, i)
                self._validate_readback_setpoints(after)
                return after
            except BaseException:
                if before.output_enabled:
                    try:
                        self.set_output(False)
                    except Exception:
                        pass
                raise

    def switch_output_quick(self, enabled, before):
        # OFF retains priority. For unverified hardware, ON gets a fresh
        # independent state, exact setpoint pair and protection window check.
        if not enabled:
            return super().switch_output_quick(False, before)
        with self._operation_lock:
            self.last_enable_trace = []
            self.last_enable_preflight_ms = None
            preflight_started = monotonic()
            # Before ON we need control/protection values, NOT the measured
            # output voltage/current. Keep the old measurement timestamp and
            # readings; the session's background acquisition refreshes them.
            if self._read_output():
                raise ControlRejected("N5700 enable requires confirmed fault-free OFF.")
            actual = self.read_setpoints_only(replace(before, output_range=OutputRange.FIXED))
            self._validate_readback_setpoints(actual)
            self._verify_setpoints(actual, before.voltage_setpoint, before.current_limit)
            hw = self.read_protection()
            self._check_voltage_window(actual.voltage_setpoint, hw)
            # Check both status registers and confirm OFF immediately before
            # ON, after the other preflight requests (not before protection).
            condition = self._read_condition()
            output = self._read_output()
            mode, faults = self.decode_condition(output, condition)
            if output or faults or mode != RegulationMode.OFF:
                raise ControlRejected("N5700 enable requires confirmed fault-free OFF.")
            actual = replace(actual, output_enabled=output, condition_register=condition,
                             regulation_mode=mode, faults=faults)
            try:
                started = monotonic()
                self.last_enable_preflight_ms = round((started - preflight_started) * 1000, 3)
                self._write_and_wait("OUTP ON")
                def observe_startup():
                    state = self.read_control_state(actual)
                    self.last_enable_trace.append({
                        "elapsed_ms": round((monotonic() - started) * 1000, 3),
                        "output_enabled": state.output_enabled,
                        "questionable_register": state.condition_register & 0xffff,
                        "operation_register": state.condition_register >> 16,
                        "regulation_mode": state.regulation_mode.value,
                        "faults": list(state.faults),
                    })
                    return state

                after = observe_startup()
                # The initial OPC/error and three status queries can already
                # take more than 300 ms on real LAN hardware. Start the
                # bounded retry budget only after observing an actual UNR.
                deadline = monotonic() + self.startup_settle_seconds
                retries = 0
                # OPC means command completion, NOT analog output settling.
                # The two status registers are sampled sequentially, so CV
                # can already be set while the earlier QUES sample had UNR.
                while (retries < self.startup_max_retries
                       and after.output_enabled and after.faults == ("UNREGULATED",)
                       and not (after.condition_register & (1024 << 16))):
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        break
                    sleep(min(self.startup_poll_seconds, remaining))
                    if monotonic() >= deadline:
                        break
                    retries += 1
                    after = observe_startup()

                if after.faults:
                    if self.monitor_protection:
                        # The session latches the reason and immediately sends
                        # OFF before doing any additional measurements.
                        return after
                    raise CommandVerificationError(
                        "N5700 output enable fault: " + ", ".join(after.faults))
                accepted_modes = (RegulationMode.CV, RegulationMode.CC)
                if not self.unr_policy.enabled:
                    accepted_modes += (RegulationMode.UNREGULATED,)
                if not after.output_enabled or after.regulation_mode not in accepted_modes:
                    raise CommandVerificationError("N5700 output ON or regulation not confirmed.")
                return after
            except BaseException:
                try:
                    self.set_output(False)
                except Exception:
                    pass
                raise

    def _enable_output(self, expected_voltage, expected_current, expected_range=None, before_enable=None):
        if expected_voltage is None or expected_current is None:
            raise ControlRejected("Expected setpoints required.")
        actual = self.read_state()
        if expected_range is not None and expected_range != OutputRange.FIXED:
            raise ControlRejected("Unexpected fixed range.")
        self._validate_setpoints(expected_voltage, expected_current, OutputRange.FIXED)
        self._verify_setpoints(actual, expected_voltage, expected_current)
        if before_enable:
            before_enable(actual)
        after = self.switch_output_quick(True, actual)
        if after.faults:
            return after
        try:
            full = self.read_state()
            if not full.output_enabled or full.faults:
                raise CommandVerificationError("N5700 enable not confirmed by full readback.")
            self._verify_setpoints(full, expected_voltage, expected_current)
            return full
        except BaseException:
            try:
                self.set_output(False)
            except Exception:
                pass
            raise

    def read_protection(self):
        with self._operation_lock:
            ovp = self._read_number("VOLT:PROT:LEV?")
            low, high = self.ovp_bounds[self._limits(OutputRange.FIXED)[0]]
            if not low-.01 <= ovp <= high+.01:
                raise InstrumentResponseError("N5700 OVP readback outside documented limits.")
            ocp = parse_boolean("CURR:PROT:STAT?", self._query("CURR:PROT:STAT?"))
            # OVP cannot be disabled. OCP uses the current limit (CC), not
            # an independent programmed ampere threshold.
            return HardwareProtection(True, ovp, ocp, None)

    def set_protection(self, requested, *, voltage, current, verified_before=None):
        if not requested.ovp_enabled or requested.ocp_current is not None:
            raise ControlRejected("N5700 requires OVP ON; OCP follows CC, with no separate threshold.")
        with self._operation_lock:
            before = self.read_state()
            self._require_output_off(before)
            if before.faults:
                raise ControlRejected("Resolve hardware faults before editing protection.")
            self._verify_setpoints(before, voltage, current)
            low, high = self.ovp_bounds[self._limits(OutputRange.FIXED)[0]]
            if not isfinite(requested.ovp_voltage) or not max(low, before.voltage_setpoint*1.05) <= requested.ovp_voltage <= high:
                raise ControlRejected(f"OVP must be at least 105% of set voltage and within {low:g}–{high:g} V.")
            actual = self.read_protection()
            if actual.ovp_voltage != requested.ovp_voltage:
                self._write_and_wait(f"VOLT:PROT:LEV {requested.ovp_voltage:.12g}")
            if self._read_output():
                self.set_output(False)
                raise CommandVerificationError("Output changed while programming protection.")
            if actual.ocp_enabled != requested.ocp_enabled:
                self._write_and_wait("CURR:PROT:STAT " + ("ON" if requested.ocp_enabled else "OFF"))
            actual = self.read_protection()
            if (not isclose(actual.ovp_voltage, requested.ovp_voltage, rel_tol=0,
                            abs_tol=self.verification_tolerances[0]) or
                    actual.ocp_enabled != requested.ocp_enabled):
                raise CommandVerificationError("N5700 protection readback differs.")
            if self._read_output():
                self.set_output(False)
                raise CommandVerificationError("OFF not confirmed after protection edit.")
            return actual

    def clear_protection_trip(self):
        # OUTP:PROT:CLE may restore energized output (manual p. 76).
        # Never send it from an unvalidated driver. Software trips can be
        # reset after OFF; hardware trips require isolated manual recovery.
        with self._operation_lock:
            self.set_output(False)
            state = self.read_state()
            if state.output_enabled or state.faults or state.regulation_mode != RegulationMode.OFF:
                raise ControlRejected("N5700 hardware fault remains; isolate the load and resolve it manually. No auto-clear.")
            return state

    @property
    def supports_memory_names(self):
        return False

    def read_memory_slot(self, slot):
        raise ControlRejected("N5700 memory controls are deferred pending hardware validation.")

    def save_memory_slot(self, slot, **kwargs):
        raise ControlRejected("N5700 memory controls are deferred pending hardware validation.")

    def recall_memory_slot(self, slot, **kwargs):
        raise ControlRejected("N5700 memory controls are deferred pending hardware validation.")

    def show_message(self, text):
        return False

    def update_message(self, text):
        return None

    def clear_message(self):
        return None

    def beep(self):
        # No documented beeper for this family; no command is sent.
        return None
