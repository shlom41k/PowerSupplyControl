from dataclasses import replace
from datetime import datetime, timezone
from math import isfinite, isclose
import re

from ..protection import HardwareProtection
from ..progress import ProgressCallback, ReadingProgress

from .base import (
    ScpiError,
    CommandVerificationError, ControlRejected, DeviceState, InstrumentResponseError,
    MemoryOperationError, MemorySlotInfo, OutputRange, PowerSupplyDriver,
    RecalledSettings, RegulationMode, parse_boolean, parse_number,
)


class KeysightScpiDriver(PowerSupplyDriver):
    """Common SCPI queries and guarded control for the E363xA/E364xA families."""

    display_max_chars: int
    fault_bits: dict[int, str]
    monitor_protection = False
    poll_checkpoint = None
    query_count = 0
    write_count = 0

    def _query(self, command):
        self.query_count += 1
        return self.transport.query(command)

    def read_error(self) -> ScpiError:
        """Consume exactly one instrument-wide error queue entry."""
        with self._operation_lock:
            return ScpiError.parse(self._query("SYST:ERR?"))

    def _write(self, command):
        self.write_count += 1
        return self.transport.write(command)

    def _poll_checkpoint(self):
        if self.poll_checkpoint is not None:
            self.poll_checkpoint()


    def _read_output(self) -> bool:
        self._poll_checkpoint()
        command = "OUTP?"
        return parse_boolean(command, self._query(command))

    def _read_range(self) -> OutputRange:
        self._poll_checkpoint()
        command = "VOLT:RANG?"
        response = self._query(command).strip().upper()
        if response in ("LOW", f"P{self.profile.low_voltage:g}V"):
            return OutputRange.LOW
        if response in ("HIGH", f"P{self.profile.high_voltage:g}V"):
            return OutputRange.HIGH
        raise InstrumentResponseError(
            f"{command}: unexpected range {response!r} for {self.profile.model}"
        )

    def _read_number(self, command: str) -> float:
        self._poll_checkpoint()
        return parse_number(command, self._query(command))

    def _read_condition(self) -> int:
        self._poll_checkpoint()
        command = "STAT:QUES:COND?"
        response = self._query(command).strip()
        if not re.fullmatch(r"\+?[0-9]{1,5}", response):
            raise InstrumentResponseError(f"{command}: invalid register value {response!r}")
        value = int(response)
        if not 0 <= value <= 65535:
            raise InstrumentResponseError(f"{command}: register value out of range: {value}")
        return value

    def decode_condition(self, output: bool, condition: int) -> tuple[RegulationMode, tuple[str, ...]]:
        faults = tuple(name for mask, name in self.fault_bits.items() if condition & mask)
        if condition & 3 == 3:
            faults += ("REGULATION_FAILURE",)
        if faults:
            return RegulationMode.FAULT, faults
        known_mask = 3
        for mask in self.fault_bits:
            known_mask |= mask
        if condition & ~known_mask:
            return RegulationMode.UNKNOWN, ()
        if not output:
            return RegulationMode.OFF, ()
        return {
            0: RegulationMode.UNREGULATED,
            1: RegulationMode.CC,
            2: RegulationMode.CV,
        }[condition & 3], ()

    def read_state(self, *, on_progress: ProgressCallback | None = None) -> DeviceState:
        with self._operation_lock:
            return self._read_state(on_progress=on_progress)

    def _read_state(self, *, on_progress: ProgressCallback | None = None) -> DeviceState:
        def report(completed: int) -> None:
            if on_progress is not None:
                on_progress(ReadingProgress(completed))

        report(0)
        # Read output/range at both ends to detect changes during acquisition.
        output = self._read_output()
        output_range = self._read_range()
        report(1)
        set_voltage = self._read_number("VOLT?")
        current_limit = self._read_number("CURR?")
        report(2)
        measured_voltage = self._read_number("MEAS:VOLT?")
        measured_current = self._read_number("MEAS:CURR?")
        report(3)
        condition = self._read_condition()
        report(4)
        final_range = self._read_range()
        final_output = self._read_output()
        if output_range != final_range or (output != final_output and not (self.monitor_protection and condition & sum(self.fault_bits))):
            raise InstrumentResponseError("Output state or range changed during acquisition. Read again.")
        mode, faults = self.decode_condition(final_output, condition)
        state = DeviceState(
            output_enabled=final_output,
            output_range=final_range,
            voltage_setpoint=set_voltage,
            current_limit=current_limit,
            measured_voltage=measured_voltage,
            measured_current=measured_current,
            regulation_mode=mode,
            condition_register=condition,
            faults=faults,
            timestamp_utc=datetime.now(timezone.utc),
        )

        report(5)
        return state

    def read_fast_state(self, previous: DeviceState) -> DeviceState | None:
        """Four queries; cached setpoints/range from the last complete read.
        
        If the output has changed, abandon the short sample and request a full
        acquisition. All state-changing operations still use read_state().
        """
        with self._operation_lock:
            voltage = self._read_number("MEAS:VOLT?")
            current = self._read_number("MEAS:CURR?")
            output = self._read_output()
            condition = self._read_condition()
            if output != previous.output_enabled:
                return None
            mode, faults = self.decode_condition(output, condition)
            return replace(previous, measured_voltage=voltage, measured_current=current,
                           output_enabled=output, regulation_mode=mode,
                           condition_register=condition, faults=faults,
                           timestamp_utc=datetime.now(timezone.utc))

    def read_monitor_sample(self, control: DeviceState, *, full: bool) -> DeviceState:
        """Complete a routine status-first poll with only the required queries.
        
        Not a mutation verification: the worker checked output/condition first;
        full polls refresh setpoints/range. Strict read_state remains available.
        """
        with self._operation_lock:
            if full:
                control = replace(control, output_range=self._read_range())
                control = self.read_setpoints_only(control)
            voltage = self._read_number("MEAS:VOLT?")
            current = self._read_number("MEAS:CURR?")
            return replace(control, measured_voltage=voltage, measured_current=current,
                           timestamp_utc=datetime.now(timezone.utc))

    def read_recalled_settings(self) -> RecalledSettings:
        """Read five real control values after verified OFF, without measurements."""
        with self._operation_lock:
            output_range = self._read_range()
            voltage = self._read_number("VOLT?")
            current = self._read_number("CURR?")
            condition = self._read_condition()
            output = self._read_output()
            mode, faults = self.decode_condition(output, condition)
            if output:
                raise CommandVerificationError("Output OFF not confirmed after recall.")
            return RecalledSettings(output, output_range, voltage, current, mode,
                                    condition, faults, datetime.now(timezone.utc))

    def read_setpoints_only(self, previous: DeviceState) -> DeviceState:
        """Read programmed values, not measurements; preserve sample timestamp."""
        with self._operation_lock:
            v, i = self._read_number("VOLT?"), self._read_number("CURR?")
            return replace(previous, voltage_setpoint=v, current_limit=i)

    def read_control_state(self, previous: DeviceState, *, setpoints=False) -> DeviceState:
        """Status first. No synthetic measurement or sample timestamp."""
        output = self._read_output()
        condition = self._read_condition()
        mode, faults = self.decode_condition(output, condition)
        state = replace(previous, output_enabled=output, condition_register=condition,
                        regulation_mode=mode, faults=faults)
        if setpoints and (not faults or (previous.faults and not previous.output_enabled and not output)):
            state = replace(state, output_range=self._read_range())
            state = self.read_setpoints_only(state)
        return state

    def switch_output_quick(self, enabled: bool, before: DeviceState) -> DeviceState:
        """Session has already validated a recent, confirmed control snapshot."""
        with self._operation_lock:
            if not enabled:
                self.set_output(False)  # OFF write, OPC?, OUTP?
                return replace(before, output_enabled=False,
                               regulation_mode=RegulationMode.OFF)
            try:
                self._write_and_wait("OUTP ON")
                after = self.read_control_state(before)
                if self.monitor_protection and after.faults:
                    return after
                if not after.output_enabled or after.regulation_mode == RegulationMode.UNKNOWN:
                    raise CommandVerificationError("Output ON or known status was not confirmed.")
                return after
            except BaseException:
                try:
                    self.set_output(False)
                except Exception:
                    pass
                raise

    @property
    def verification_tolerances(self) -> tuple[float, float]:
        # These are setpoint readback tolerances, not measured-output accuracy.
        # Use one documented programming-resolution increment.
        if self.profile.family == "E364xA":
            return 0.005, 0.001
        return {
            "E3632A": (0.001, 0.0005),
            "E3633A": (0.001, 0.001),
            "E3634A": (0.003, 0.0005),
        }[self.profile.model]

    def _limits(self, output_range: OutputRange) -> tuple[float, float]:
        return self.profile.primary_channel.limits(output_range)

    def _validate_setpoints(self, voltage: float, current: float,
                            output_range: OutputRange) -> None:
        v_max, i_max = self._limits(output_range)
        for name, value, limit, unit in (
            ("Voltage", voltage, v_max, "V"),
            ("Current limit", current, i_max, "A"),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
                raise ControlRejected(f"{name} must be a finite number.")
            if not 0 <= value <= limit:
                raise ControlRejected(
                    f"{name} {value:g} {unit} outside nominal {output_range.value} range (0–{limit:g} {unit})."
                )

    def _validate_readback_setpoints(self, state: DeviceState) -> None:
        try:
            self._validate_setpoints(state.voltage_setpoint, state.current_limit, state.output_range)
        except ControlRejected as exc:
            raise CommandVerificationError(f"Readback outside nominal limits: {exc}") from exc

    @staticmethod
    def _require_output_off(state: DeviceState) -> None:
        if state.output_enabled:
            raise ControlRejected("Output must be confirmed OFF before changing setpoints or range.")

    def _write_and_wait(self, command: str) -> None:
        self._write(command)
        # *OPC? signals command completion, not acceptance. Verify by readback too.
        if self._query("*OPC?").strip() != "1":
            raise CommandVerificationError(f"{command}: unexpected *OPC? response.")

    def _verify_setpoints(self, state: DeviceState, voltage: float, current: float) -> None:
        v_tol, i_tol = self.verification_tolerances
        if not isclose(state.voltage_setpoint, voltage, rel_tol=0.0, abs_tol=v_tol + 1e-12):
            raise CommandVerificationError(
                f"Voltage readback {state.voltage_setpoint:g} V differs from requested {voltage:g} V "
                f"(tolerance {v_tol:g} V)."
            )
        if not isclose(state.current_limit, current, rel_tol=0.0, abs_tol=i_tol + 1e-12):
            raise CommandVerificationError(
                f"Current readback {state.current_limit:g} A differs from requested {current:g} A "
                f"(tolerance {i_tol:g} A)."
            )

    def _verify_off_and_range(self, state: DeviceState, output_range: OutputRange) -> None:
        if state.output_enabled or state.output_range != output_range:
            raise CommandVerificationError("Output or range changed unexpectedly. Check the instrument.")

    def set_setpoints(self, *, voltage: float | None = None,
                      current: float | None = None, allow_live: bool = False,
                      expected_output: bool | None = None,
                      expected_range: OutputRange | None = None,
                      verified_before: DeviceState | None = None, compact=False) -> DeviceState:
        if voltage is None and current is None:
            raise ControlRejected("Specify at least one setpoint.")
        with self._operation_lock:
            before = verified_before if verified_before is not None else self.read_state()
            if not allow_live:
                self._require_output_off(before)
            if expected_output is not None and before.output_enabled != expected_output:
                raise ControlRejected("Output state changed since setpoint request.")
            if expected_range is not None and before.output_range != expected_range:
                raise ControlRejected("Range changed since setpoint request.")
            if before.output_enabled and (before.faults or before.regulation_mode == RegulationMode.UNKNOWN):
                raise ControlRejected("Live setpoint change blocked by fault or unknown condition.")
            target_v = before.voltage_setpoint if voltage is None else voltage
            target_i = before.current_limit if current is None else current
            self._validate_setpoints(target_v, target_i, before.output_range)
            if voltage is not None and current is not None:
                command = f"APPL {target_v:.12g},{target_i:.12g}"
            elif voltage is not None:
                command = f"VOLT {target_v:.12g}"
            else:
                command = f"CURR {target_i:.12g}"
            try:
                self._write_and_wait(command)
                after = self.read_control_state(before, setpoints=True) if compact else self.read_state()
                if self.monitor_protection and before.output_enabled and after.faults:
                    return after
                if after.output_enabled != before.output_enabled or after.output_range != before.output_range:
                    raise CommandVerificationError("Output or range changed unexpectedly.")
                self._verify_setpoints(after, target_v, target_i)
                self._validate_readback_setpoints(after)
                if before.output_enabled and (after.faults or after.regulation_mode == RegulationMode.UNKNOWN):
                    raise CommandVerificationError("Fault or unknown condition after live setpoint change.")
                return after
            except BaseException:
                if before.output_enabled:
                    # If a live change partially succeeded or cannot be verified, try OFF.
                    try:
                        self.set_output(False)
                    except Exception:
                        pass
                raise

    def set_range(self, output_range: OutputRange, *, verified_before=None, compact=False) -> DeviceState:
        try:
            requested = OutputRange(output_range)
        except ValueError as exc:
            raise ControlRejected("Range must be LOW or HIGH.") from exc
        if requested not in (OutputRange.LOW, OutputRange.HIGH):
            raise ControlRejected("Range must be LOW or HIGH.")
        with self._operation_lock:
            before = verified_before if verified_before is not None else self.read_state()
            self._require_output_off(before)
            # Do not silently clamp existing setpoints or let the instrument choose.
            self._validate_setpoints(before.voltage_setpoint, before.current_limit, requested)
            if requested == before.output_range:
                return before
            if verified_before is not None and self._read_output():
                raise ControlRejected("Output must be confirmed OFF before changing range.")
            self._write_and_wait(f"VOLT:RANG {requested.value}")
            after = self.read_control_state(before, setpoints=True) if compact else self.read_state()
            self._verify_off_and_range(after, requested)
            self._verify_setpoints(after, before.voltage_setpoint, before.current_limit)
            self._validate_setpoints(after.voltage_setpoint, after.current_limit, requested)
            return after

    def set_output(self, enabled: bool, *, expected_voltage: float | None = None,
                   expected_current: float | None = None) -> bool:
        if not isinstance(enabled, bool):
            raise ControlRejected("Output state must be a Boolean.")
        with self._operation_lock:
            if not enabled:
                self._write_and_wait("OUTP OFF")
                if self._read_output():
                    raise CommandVerificationError("Output OFF was not confirmed.")
                return False
            return self._enable_output(expected_voltage, expected_current).output_enabled

    def set_output_state(self, enabled: bool, *, expected_voltage: float | None = None,
                         expected_current: float | None = None,
                         expected_range: OutputRange | None = None,
                         before_enable=None) -> DeviceState:
        """Return the verified snapshot directly, avoiding duplicate full reads."""
        if not isinstance(enabled, bool):
            raise ControlRejected("Output state must be a Boolean.")
        with self._operation_lock:
            if not enabled:
                self.set_output(False)
                after = self.read_state()
                if after.output_enabled:
                    raise CommandVerificationError("Output changed after verification.")
                return after
            return self._enable_output(expected_voltage, expected_current, expected_range, before_enable)

    def _enable_output(self, expected_voltage, expected_current, expected_range=None, before_enable=None) -> DeviceState:
        if expected_voltage is None or expected_current is None:
            raise ControlRejected("Enabling output requires explicit expected voltage and current.")
        before = self.read_state()
        if expected_range is not None and before.output_range != expected_range:
            raise ControlRejected("Range changed since output request.")
        self._validate_setpoints(expected_voltage, expected_current, before.output_range)
        self._validate_setpoints(before.voltage_setpoint, before.current_limit, before.output_range)
        if before.faults or before.regulation_mode == RegulationMode.UNKNOWN:
            raise ControlRejected("Output enable blocked: fault or unknown condition register.")
        try:
            self._verify_setpoints(before, expected_voltage, expected_current)
        except CommandVerificationError as exc:
            raise ControlRejected(f"Output enable blocked: {exc}") from exc
        if before.output_enabled:
            return before
        if before_enable is not None:
            before_enable(before)

        try:
            self._write_and_wait("OUTP ON")
            after = self.read_state()
            if self.monitor_protection and after.faults:
                return after
            if not after.output_enabled or after.output_range != before.output_range:
                raise CommandVerificationError("Output ON or expected range was not confirmed.")
            self._verify_setpoints(after, expected_voltage, expected_current)
            self._validate_readback_setpoints(after)
            if after.faults or after.regulation_mode == RegulationMode.UNKNOWN:
                raise CommandVerificationError("Fault or unknown state after enabling output.")
            return after
        except BaseException:
            # Best-effort disable after a failed enable attempt. The transport may be
            # closed or the instrument unreachable. Never claim OFF without readback.
            try:
                self.set_output(False)
            except Exception:
                pass
            raise

    @property
    def supports_ocp(self) -> bool:
        return self.profile.capabilities.ocp

    def read_protection(self) -> HardwareProtection:
        with self._operation_lock:
            def enabled(prefix):
                command = prefix + ":PROT:STAT?"
                return parse_boolean(command, self._query(command))
            return HardwareProtection(
                enabled("VOLT"), self._read_number("VOLT:PROT?"),
                enabled("CURR") if self.supports_ocp else False,
                self._read_number("CURR:PROT?") if self.supports_ocp else None)

    def set_protection(self, requested: HardwareProtection, *,
                       voltage: float, current: float, verified_before=None) -> HardwareProtection:
        """Only change protection on a confirmed OFF output; verify all values."""
        with self._operation_lock:
            if verified_before is None:
                self._require_output_off(self.read_state())
            elif self._read_output():
                raise ControlRejected("Output must be confirmed OFF before changing protection.")
            requested.check_setpoints(voltage, current)
            if not self.supports_ocp and (requested.ocp_enabled or requested.ocp_current is not None):
                raise ControlRejected("OCP not supported by this instrument.")
            before = self.read_protection()
            quantities = [("VOLT", requested.ovp_voltage, requested.ovp_enabled,
                           before.ovp_voltage, before.ovp_enabled)]
            if self.supports_ocp:
                quantities.append(("CURR", requested.ocp_current, requested.ocp_enabled,
                                   before.ocp_current, before.ocp_enabled))
            for prefix, level, enabled, previous, previous_enabled in quantities:
                lo = self._read_number(prefix + ":PROT? MIN")
                hi = self._read_number(prefix + ":PROT? MAX")
                if level is None or not isfinite(level) or not lo <= level <= hi:
                    raise ControlRejected(f"{prefix} protection must be between {lo:g} and {hi:g}.")
            for prefix, level, enabled, previous, previous_enabled in quantities:
                if self._read_output():
                    raise CommandVerificationError("Output changed during protection programming.")
                if level != previous:
                    self._write_and_wait(f"{prefix}:PROT {level:.12g}")
                if enabled != previous_enabled:
                    self._write_and_wait(f"{prefix}:PROT:STAT {'ON' if enabled else 'OFF'}")
            actual = self.read_protection()
            # Readback programming resolution is distinct from protection accuracy.
            if (actual.ovp_enabled != requested.ovp_enabled or
                not isclose(actual.ovp_voltage, requested.ovp_voltage, rel_tol=0, abs_tol=.01) or
                actual.ocp_enabled != requested.ocp_enabled or
                (self.supports_ocp and not isclose(actual.ocp_current, requested.ocp_current,
                                                    rel_tol=0, abs_tol=.01))):
                raise CommandVerificationError("Protection readback differs from requested values.")
            actual.check_setpoints(voltage, current)
            if self._read_output():
                raise CommandVerificationError("Output OFF not confirmed after protection programming.")
            return actual

    def clear_protection_trip(self) -> DeviceState:
        """Clear only after OFF and compatible setpoints; never re-enable output."""
        with self._operation_lock:
            self.set_output(False)
            state = self.read_state()
            hardware = self.read_protection()
            hardware.check_setpoints(state.voltage_setpoint, state.current_limit)
            for prefix in (("VOLT", "CURR") if self.supports_ocp else ("VOLT",)):
                command = prefix + ":PROT:TRIP?"
                # Documented abbreviated form TRIPped; verify after clear.
                if parse_boolean(command, self._query(command)):
                    threshold = hardware.ovp_voltage if prefix == "VOLT" else hardware.ocp_current
                    setpoint = state.voltage_setpoint if prefix == "VOLT" else state.current_limit
                    if setpoint >= threshold:
                        raise ControlRejected(f"Lower {prefix} setpoint below the trip threshold before reset.")
                    self._write_and_wait(prefix + ":PROT:CLE")
                    self.set_output(False)
                    if parse_boolean(command, self._query(command)):
                        raise ControlRejected(f"{prefix} protection remains tripped.")
            after = self.read_state()
            if after.output_enabled or after.faults or after.regulation_mode == RegulationMode.UNKNOWN:
                raise ControlRejected("Cannot reset: output OFF and fault-free state not confirmed.")
            return after

    @property
    def supports_memory_names(self) -> bool:
        return self.profile.capabilities.memory_names

    def _validate_memory_slot(self, slot: int) -> None:
        if isinstance(slot, bool) or not isinstance(slot, int) or not 1 <= slot <= self.profile.memory_locations:
            raise ControlRejected(
                f"Memory slot must be an integer from 1 to {self.profile.memory_locations}."
            )

    def read_memory_slot(self, slot: int) -> MemorySlotInfo:
        self._validate_memory_slot(slot)
        with self._operation_lock:
            if not self.supports_memory_names:
                # No documented non-destructive state/name query for this family.
                return MemorySlotInfo(slot, False)
            raw = self._query(f"MEM:STAT:NAME? {slot}").strip()
            if len(raw) < 2 or raw[0] not in ('"', "'") or raw[-1] != raw[0]:
                raise InstrumentResponseError(f"Invalid memory name response: {raw!r}")
            return MemorySlotInfo(slot, True, raw[1:-1].strip())

    def _check_memory_error(self, phase: str) -> None:
        # SYST:ERR? removes one queue entry. Only use during explicitly authorized
        # memory changes, report a nonzero entry instead of silently draining it.
        response = self._query("SYST:ERR?").strip()
        match = re.fullmatch(r"([+-]?[0-9]+)\s*,\s*(.+)", response)
        if match is None:
            raise MemoryOperationError(f"{phase}: invalid error-queue response {response!r}")
        if int(match[1]) != 0:
            raise MemoryOperationError(f"{phase}: device reported {response} (one queue entry consumed).")

    def save_memory_slot(self, slot: int, *, confirm_overwrite: bool = False) -> DeviceState:
        self._validate_memory_slot(slot)
        if confirm_overwrite is not True:
            raise ControlRejected("Saving requires explicit permission to overwrite the chosen slot.")
        with self._operation_lock:
            before = self.read_state()
            self._require_output_off(before)
            self._validate_setpoints(before.voltage_setpoint, before.current_limit, before.output_range)
            if before.faults or before.regulation_mode == RegulationMode.UNKNOWN:
                raise ControlRejected("Saving blocked: fault or unknown condition register.")
            self._check_memory_error("Before SAVE")
            self._write_and_wait(f"*SAV {slot}")
            self._check_memory_error("After SAVE")
            after = self.read_state()
            self._verify_off_and_range(after, before.output_range)
            self._verify_setpoints(after, before.voltage_setpoint, before.current_limit)
            return after

    def recall_memory_slot(self, slot: int, *, confirm_unloaded: bool = False,
                           settings_only: bool = False) -> DeviceState | RecalledSettings:
        self._validate_memory_slot(slot)
        if confirm_unloaded is not True:
            raise ControlRejected("Recall may energize output and change protections. Disconnect the load and authorize recall.")
        with self._operation_lock:
            # Read output only; no presumed knowledge of the saved state.
            if self._read_output():
                raise ControlRejected("Output must be confirmed OFF before recall.")
            self._check_memory_error("Before RECALL")
            try:
                # *RCL can restore OUTP ON. Send OFF immediately, without inserting
                # queries, display commands, waits or other work between the two writes.
                self._write(f"*RCL {slot}")
                self.set_output(False)
                self._check_memory_error("After RECALL/OFF")
                state = self.read_recalled_settings() if settings_only else self.read_state()
                if state.output_enabled:
                    raise CommandVerificationError("Output OFF not confirmed after recall.")
                # Actual stored values can exceed nominal application limits;
                # report this state rather than modifying it automatically.
                return state
            except BaseException:
                # Best effort only. A disconnected port cannot guarantee output OFF.
                try:
                    self.set_output(False)
                except Exception:
                    pass
                raise

    def _validate_message(self, text: str) -> None:
        # The manuals say periods share the preceding display position.
        # Limit both ordinary display positions and extra decimal points.
        cells = len(text.replace(".", ""))
        if (
            not re.fullmatch(r"[A-Z0-9 -][A-Z0-9 .-]*", text)
            or not 1 <= cells <= self.display_max_chars
            or text.count(".") > 5
        ):
            raise ValueError(
                f"Display text must fit {self.display_max_chars} positions "
                "using uppercase ASCII and at most five periods."
            )

    def show_message(self, text: str) -> bool:
        self._validate_message(text)
        if not parse_boolean("DISP?", self._query("DISP?")):
            return False
        self.update_message(text)
        return True

    def update_message(self, text: str) -> None:
        self._validate_message(text)
        self._write(f'DISP:TEXT "{text}"')

    def clear_message(self) -> None:
        self._write("DISP:TEXT:CLE")


    def beep(self) -> None:
        # The legacy project and both instrument families use SYSTem:BEEPer.
        # Completion does not establish that an audible sound was heard.
        with self._operation_lock:
            self._write_and_wait("SYST:BEEP")
