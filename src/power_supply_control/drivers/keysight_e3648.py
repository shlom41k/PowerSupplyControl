"""E3648A control driver for one exclusive serial session.

Separate from the legacy single-output GUI factory. Shared output commands
must never be represented as independent channel commands. Mutations verify
both channels; setpoints/range/OVP can only be changed with OUTPUT OFF.
"""
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from math import isclose, isfinite
import re

from .base import (
    ScpiError,
    CommandVerificationError, ControlRejected, OutputRange, RegulationMode,
    MemoryOperationError, MemorySlotInfo, InstrumentResponseError,
)
from .keysight_e3648_readonly import E3648ReadOnlyReader
from .multichannel import ChannelObservation, InstrumentObservation
from ..protection import HardwareProtection
from ..memory import REFRESH_VOLTAGE, REFRESH_CURRENT


class KeysightE3648Driver(E3648ReadOnlyReader):
    poll_checkpoint = None
    status_observer = None
    _known_selection = None

    def _selected(self):
        self._known_selection = super()._selected()
        return self._known_selection

    def _query(self, command):
        if self.poll_checkpoint is not None:
            self.poll_checkpoint()
        return super()._query(command)

    def read_error(self) -> ScpiError:
        """Consume exactly one instrument-wide error queue entry."""
        with self._operation_lock:
            return ScpiError.parse(self._query("SYST:ERR?"))

    def _select(self, channel):
        # Keep a channel-selection write and its verification indivisible.
        checkpoint = self.poll_checkpoint
        if checkpoint is not None:
            checkpoint()
        self.poll_checkpoint = None
        try:
            self._known_selection = None
            return super()._select(channel)
        finally:
            self.poll_checkpoint = checkpoint

    def _restore_selection(self, channel):
        checkpoint = self.poll_checkpoint
        self.poll_checkpoint = None
        try:
            self._select(channel)
        finally:
            self.poll_checkpoint = checkpoint

    # Conservative readback tolerances for programmed (not measured) values.
    VOLTAGE_TOL = 0.005
    CURRENT_TOL = 0.001
    OVP_TOL = 0.01

    @staticmethod
    def _close(a, b, tolerance):
        return isclose(a, b, rel_tol=0, abs_tol=tolerance + 1e-12)

    @staticmethod
    def _finite(value, name):
        if (isinstance(value, bool) or not isinstance(value, (float, int))
                or not isfinite(value)):
            raise ControlRejected(f"{name} must be a finite number.")
        return float(value)

    def _write_wait(self, command):
        self.write_count += 1
        self.transport.write(command)
        if self._query("*OPC?").strip() != "1":
            raise CommandVerificationError(f"{command}: completion not confirmed.")

    @contextmanager
    def _preserve_selection(self):
        original = self._selected()
        try:
            yield original
        except BaseException as exc:
            try:
                if getattr(self.transport, "is_connected", True):
                    self._restore_selection(original)
                else:
                    exc.add_note("Connection lost; selected channel not restored.")
            except Exception as cleanup:
                exc.add_note(f"Channel restoration failed: {cleanup}")
            raise
        else:
            if self._known_selection != original:
                self._restore_selection(original)

    def _acquire(self, previous=None):
        output = self._bool("OUTP?")
        with self._preserve_selection() as original:
            # Read live global coupling flags even in FAST; settings are cached
            # only by the exclusive owner. A change invalidates the cache.
            tracking = self._bool("OUTP:TRAC?")
            coupled = self._bool("INST:COUP:TRIG?")
            if previous is not None and (
                output != previous.common_output_enabled
                or tracking != previous.tracking_enabled
                or coupled != previous.trigger_coupled
            ):
                previous = None
            channels = []
            selected = original
            # Start with the original channel, then restore it exactly once.
            order = sorted(self.profile.channels, key=lambda ch: ch.identifier != original)
            for channel in order:
                identifier = channel.identifier
                if selected != identifier:
                    self._select(identifier)
                    selected = identifier
                cached = previous.channel(identifier) if previous else None
                channels.append(self._read_channel(identifier, cached, output_enabled=output))
            if self._bool("OUTP?") != output:
                raise CommandVerificationError("Shared OUTPUT changed during acquisition.")
        channels.sort(key=lambda ch: ch.channel_id)
        return InstrumentObservation(self.profile, tuple(channels),
                                     datetime.now(timezone.utc), tracking, coupled)

    def _compact(self, previous, *, controls, require_off=False):
        """Read live control/status, never synthesize a new measurement."""
        output = self._bool("OUTP?")
        if require_off and output:
            raise ControlRejected("Both outputs must be OFF.")
        with self._preserve_selection() as original:
            tracking = self._bool("OUTP:TRAC?")
            coupled = self._bool("INST:COUP:TRIG?")
            if require_off and (tracking or coupled):
                raise ControlRejected("Disable Tracking and trigger coupling at the instrument first.")
            selected = original
            items = []
            for ch in sorted(self.profile.channels, key=lambda c: c.identifier != original):
                k = ch.identifier
                if selected != k:
                    self._select(k)
                    selected = k
                old = previous.channel(k)
                s = old.state
                r, v, i, p = s.output_range, s.voltage_setpoint, s.current_limit, old.protection
                settings_time = old.settings_timestamp_utc
                if controls is True or controls == "setpoints":
                    r, v, i = self._range(), self._number("VOLT?"), self._number("CURR?")
                if controls is True or controls == "protection":
                    p = HardwareProtection(self._bool("VOLT:PROT:STAT?"), self._number("VOLT:PROT?"))
                if controls is True:
                    settings_time = datetime.now(timezone.utc)
                trip = self._bool("VOLT:PROT:TRIP?")
                condition = self._condition(k)
                faults = (("OVERVOLTAGE_PROTECTION",) if trip else ()) + (
                    ("REGULATION_FAILURE",) if condition == 3 else ())
                mode = (RegulationMode.FAULT if faults else
                        {0: RegulationMode.UNREGULATED, 1: RegulationMode.CC, 2: RegulationMode.CV}[condition]
                        if output else RegulationMode.OFF if condition == 0 else RegulationMode.UNKNOWN)
                state = replace(s, output_enabled=output, output_range=r, voltage_setpoint=v,
                                current_limit=i, regulation_mode=mode, faults=faults,
                                condition_register=condition)
                items.append(ChannelObservation(k, state, p, settings_time))
        if self._bool("OUTP?") != output:
            raise CommandVerificationError("Shared OUTPUT changed during acquisition.")
        items.sort(key=lambda c: c.channel_id)
        obs = InstrumentObservation(self.profile, tuple(items), datetime.now(timezone.utc),
                                    tracking, coupled, measurements_fresh=False)
        if require_off:
            self._independent(obs)
            self._fault_free(obs)
        return obs

    def _quick_before(self, previous):
        self._last_snapshot = None
        if not isinstance(previous, InstrumentObservation) or previous.profile != self.profile:
            raise ControlRejected("Verified instrument snapshot required.")
        return self._compact(previous, controls=True, require_off=True)

    @staticmethod
    def _replace_channel(observation, channel, item):
        return replace(observation, channels=tuple(item if c.channel_id == channel else c
                                                  for c in observation.channels),
                       timestamp_utc=datetime.now(timezone.utc), measurements_fresh=False,
                       settings_verification_pending=True)

    def set_channel_ovp_quick(self, previous, channel, *, enabled, voltage):
        """Verify changed OVP settings immediately, cross-check all controls in
        the following full acquisition before allowing another enable/write."""
        self.profile.channel(channel)
        if type(enabled) is not bool:
            raise ControlRejected("OVP enable must be Boolean.")
        voltage = self._finite(voltage, "OVP threshold")
        if not 1 <= voltage <= 22:
            raise ControlRejected("OVP threshold must be in 1–22 V.")
        with self._operation_lock:
            before = self._quick_before(previous)
            old = before.channel(channel)
            s, initial = old.state, old.protection
            desired = HardwareProtection(enabled, voltage)
            self._validate_setpoints(channel, s.output_range, s.voltage_setpoint, s.current_limit)
            desired.check_setpoints(s.voltage_setpoint, s.current_limit)
            changed_threshold = initial.ovp_voltage != voltage
            changed_state = enabled != initial.ovp_enabled
            if not changed_threshold and not changed_state:
                self._last_snapshot = before
                return before
            sent = False
            try:
                with self._preserve_selection() as selected:
                    if selected != channel:
                        self._select(channel)
                    self._require_off()
                    if changed_state and not enabled:
                        sent = True
                        self._write_wait("VOLT:PROT:STAT OFF")
                        if self._bool("VOLT:PROT:STAT?"):
                            raise CommandVerificationError("OVP OFF not verified.")
                    if changed_threshold:
                        sent = True
                        self._write_wait(f"VOLT:PROT {voltage:.12g}")
                    actual_voltage = self._number("VOLT:PROT?")
                    if not self._close(actual_voltage, voltage, self.OVP_TOL):
                        raise CommandVerificationError("OVP threshold write not verified.")
                    if changed_state and enabled:
                        sent = True
                        self._write_wait("VOLT:PROT:STAT ON")
                    actual = HardwareProtection(self._bool("VOLT:PROT:STAT?"), actual_voltage)
                    if actual.ovp_enabled != enabled:
                        raise CommandVerificationError("OVP state not verified.")
                    if self._bool("OUTP?"):
                        raise CommandVerificationError("Shared OUTPUT unexpectedly ON.")
                actual.check_setpoints(s.voltage_setpoint, s.current_limit)
                return self._replace_channel(before, channel, replace(old, protection=actual))
            except BaseException as exc:
                if sent:
                    self._attempt_off_after_failure(exc)
                raise

    def set_channel_setpoints_quick(self, previous, channel, *, voltage, current):
        self.profile.channel(channel)
        with self._operation_lock:
            before = self._quick_before(previous)
            old = before.channel(channel)
            s = old.state
            v, i = self._validate_setpoints(channel, s.output_range, voltage, current)
            old.protection.check_setpoints(v, i)
            if v == s.voltage_setpoint and i == s.current_limit:
                self._last_snapshot = before
                return before
            sent = False
            try:
                with self._preserve_selection() as selected:
                    if selected != channel:
                        self._select(channel)
                    self._require_off()
                    sent = True
                    self._write_wait(f"APPL {v:.12g},{i:.12g}")
                    av, ai = self._number("VOLT?"), self._number("CURR?")
                    if not (self._close(av, v, self.VOLTAGE_TOL) and self._close(ai, i, self.CURRENT_TOL)):
                        raise CommandVerificationError(f"CH{channel}: setpoint mismatch.")
                    if self._bool("OUTP?"):
                        raise CommandVerificationError("Shared OUTPUT unexpectedly ON.")
                self._validate_setpoints(channel, s.output_range, av, ai)
                old.protection.check_setpoints(av, ai)
                state = replace(s, voltage_setpoint=av, current_limit=ai)
                return self._replace_channel(before, channel, replace(old, state=state))
            except BaseException as exc:
                if sent:
                    self._attempt_off_after_failure(exc)
                raise

    def set_channel_range_quick(self, previous, channel, output_range):
        self.profile.channel(channel)
        try:
            r = OutputRange(output_range)
        except ValueError as exc:
            raise ControlRejected("Expected LOW or HIGH.") from exc
        if r not in (OutputRange.LOW, OutputRange.HIGH):
            raise ControlRejected("Expected LOW or HIGH.")
        with self._operation_lock:
            before = self._quick_before(previous)
            old = before.channel(channel)
            s = old.state
            self._validate_setpoints(channel, r, s.voltage_setpoint, s.current_limit)
            old.protection.check_setpoints(s.voltage_setpoint, s.current_limit)
            if r == s.output_range:
                self._last_snapshot = before
                return before
            sent = False
            try:
                with self._preserve_selection() as selected:
                    if selected != channel:
                        self._select(channel)
                    self._require_off()
                    sent = True
                    self._write_wait(f"VOLT:RANG {r.value}")
                    if self._range() != r:
                        raise CommandVerificationError(f"CH{channel}: range mismatch.")
                    if self._bool("OUTP?"):
                        raise CommandVerificationError("Shared OUTPUT unexpectedly ON.")
                return self._replace_channel(before, channel, replace(old, state=replace(s, output_range=r)))
            except BaseException as exc:
                if sent:
                    self._attempt_off_after_failure(exc)
                raise

    def read_controls_quick(self, previous, *, controls=True):
        """Get controls of both channels without reading measurements."""
        with self._operation_lock:
            self._last_snapshot = None
            result = self._compact(previous, controls=controls)
            # Keep the age of the previous full settings read. A split GET
            # retains the other group's verified cache until the normal full
            # poll. If global state changed, invalidate the partial cache.
            globals_unchanged = (
                result.common_output_enabled == previous.common_output_enabled
                and result.tracking_enabled == previous.tracking_enabled
                and result.trigger_coupled == previous.trigger_coupled
            )
            self._last_snapshot = result if controls is True or globals_unchanged else None
            return result

    def set_output_quick(self, enabled, previous, *, expected=None):
        """OFF: confirm common state immediately. ON: full live preflight,
        common output and both channel status readback, deferred cross-check."""
        if type(enabled) is not bool:
            raise ControlRejected("Output state must be Boolean.")
        with self._operation_lock:
            if not enabled:
                self._disable()
                items = tuple(replace(ch, state=replace(ch.state, output_enabled=False,
                    regulation_mode=RegulationMode.FAULT if ch.state.faults else RegulationMode.OFF))
                    for ch in previous.channels)
                result = replace(previous, channels=items, timestamp_utc=datetime.now(timezone.utc),
                                 measurements_fresh=False, settings_verification_pending=previous.settings_verification_pending)
                if not result.settings_verification_pending:
                    # Use verified pre-OFF setpoints for the immediate short
                    # monitor refresh. Any output/coupling change upgrades it to full.
                    self._last_snapshot = result
                return result
            if (not isinstance(expected, InstrumentObservation) or expected.profile != self.profile
                    or expected.common_output_enabled is not False):
                raise ControlRejected("Explicit expected OFF snapshot of both channels required.")
            before = self._quick_before(previous)
            self._verify_unchanged(before, expected)
            for ch in before.channels:
                s, p = ch.state, ch.protection
                self._validate_setpoints(ch.channel_id, s.output_range, s.voltage_setpoint, s.current_limit)
                if not p.ovp_enabled:
                    raise ControlRejected(f"CH{ch.channel_id}: enable requires OVP ON.")
                p.check_setpoints(s.voltage_setpoint, s.current_limit)
            # _quick_before ended with a fresh OUTP? (after restoring selection).
            # No intervening SCPI exchange: do not repeat the identical query.
            try:
                self._write_wait("OUTP ON")
                after = self._compact(before, controls=False)
                if after.common_output_enabled is not True:
                    raise CommandVerificationError("Shared OUTPUT ON not confirmed.")
                self._independent(after)
                self._fault_free(after)
                if any(ch.state.regulation_mode not in (RegulationMode.CV, RegulationMode.CC)
                       for ch in after.channels):
                    raise CommandVerificationError("Regulation not verified on both channels.")
                return replace(after, settings_verification_pending=True)
            except BaseException as exc:
                self._attempt_off_after_failure(exc)
                raise

    def verify_deferred(self, expected, actual):
        """Check deferred settings once using a real full snapshot."""
        if actual.common_output_enabled != expected.common_output_enabled:
            raise CommandVerificationError("Shared output changed during background verification.")
        self._verify_unchanged(actual, expected)

    def _validate_setpoints(self, channel, output_range, voltage, current):
        voltage = self._finite(voltage, "Voltage")
        current = self._finite(current, "Current limit")
        vmax, imax = self.profile.channel(channel).limits(OutputRange(output_range).value)
        if not 0 <= voltage <= vmax or not 0 <= current <= imax:
            raise ControlRejected(f"CH{channel} exceeds nominal {vmax:g} V / {imax:g} A limits.")
        return voltage, current

    @staticmethod
    def _independent(snapshot):
        if snapshot.tracking_enabled is not False or snapshot.trigger_coupled is not False:
            raise ControlRejected("Disable Tracking and trigger coupling at the instrument first.")

    @staticmethod
    def _fault_free(snapshot):
        for item in snapshot.channels:
            if item.state.faults or item.state.regulation_mode in (
                RegulationMode.FAULT, RegulationMode.UNKNOWN,
            ):
                raise ControlRejected(f"CH{item.channel_id}: fault or unknown condition.")

    def _before_mutation(self):
        self._last_snapshot = None
        self._require_off()
        snapshot = self.read_snapshot()
        if snapshot.common_output_enabled is not False:
            raise ControlRejected("Both outputs must be OFF.")
        self._independent(snapshot)
        self._fault_free(snapshot)
        return snapshot

    def _verify_channel(self, observation, output_range, v, i, protection):
        s, p = observation.state, observation.protection
        if s.output_range != output_range:
            raise CommandVerificationError(f"CH{observation.channel_id}: range mismatch.")
        if not (self._close(s.voltage_setpoint, v, self.VOLTAGE_TOL)
                and self._close(s.current_limit, i, self.CURRENT_TOL)):
            raise CommandVerificationError(f"CH{observation.channel_id}: setpoint mismatch.")
        if (p is None or p.ovp_enabled != protection.ovp_enabled
                or not self._close(p.ovp_voltage, protection.ovp_voltage, self.OVP_TOL)):
            raise CommandVerificationError(f"CH{observation.channel_id}: OVP mismatch.")

    def _verify_unchanged(self, after, before, *, target=None, requested=None):
        self._independent(after)
        self._fault_free(after)
        for old in before.channels:
            channel = old.channel_id
            s = old.state
            desired = requested if channel == target else (
                s.output_range, s.voltage_setpoint, s.current_limit, old.protection)
            self._verify_channel(after.channel(channel), *desired)

    def _attempt_off_after_failure(self, exc):
        # Never mask original cause or claim OFF without readback.
        self._last_snapshot = None
        try:
            self._disable()
            exc.add_note("Shared OUTPUT OFF verified after failure.")
        except BaseException as cleanup:
            exc.add_note(f"Shared OUTPUT OFF NOT VERIFIED: {cleanup}. Check hardware immediately.")

    def _mutate(self, before, channel, commands, requested):
        sent = False
        try:
            with self._preserve_selection():
                self._select(channel)
                self._require_off()
                for command in commands:
                    sent = True
                    self._write_wait(command)
                    if command.startswith("VOLT:PROT "):
                        if not self._close(self._number("VOLT:PROT?"), requested[3].ovp_voltage, self.OVP_TOL):
                            raise CommandVerificationError("OVP threshold write not verified.")
                    elif command == "VOLT:PROT:STAT OFF" and self._bool("VOLT:PROT:STAT?"):
                        raise CommandVerificationError("OVP OFF not verified.")
            after = self.read_snapshot()
            if after.common_output_enabled is not False:
                raise CommandVerificationError("Shared OUTPUT unexpectedly ON.")
            self._verify_unchanged(after, before, target=channel, requested=requested)
            changed = after.channel(channel)
            self._validate_setpoints(channel, changed.state.output_range,
                                     changed.state.voltage_setpoint, changed.state.current_limit)
            changed.protection.check_setpoints(changed.state.voltage_setpoint,
                                               changed.state.current_limit)
            return after
        except BaseException as exc:
            self._last_snapshot = None
            if sent:
                self._attempt_off_after_failure(exc)
            raise

    def set_channel_setpoints(self, channel, *, voltage, current):
        """Program selected channel only with both outputs OFF."""
        self.profile.channel(channel)
        with self._operation_lock:
            before = self._before_mutation()
            old = before.channel(channel)
            r = old.state.output_range
            v, i = self._validate_setpoints(channel, r, voltage, current)
            old.protection.check_setpoints(v, i)
            return self._mutate(before, channel, [f"APPL {v:.12g},{i:.12g}"],
                                (r, v, i, old.protection))

    def set_channel_range(self, channel, output_range):
        self.profile.channel(channel)
        try:
            r = OutputRange(output_range)
        except ValueError as exc:
            raise ControlRejected("Expected LOW or HIGH.") from exc
        if r not in (OutputRange.LOW, OutputRange.HIGH):
            raise ControlRejected("Expected LOW or HIGH.")
        with self._operation_lock:
            before = self._before_mutation()
            old = before.channel(channel)
            v, i = self._validate_setpoints(channel, r, old.state.voltage_setpoint,
                                            old.state.current_limit)
            old.protection.check_setpoints(v, i)
            if r == old.state.output_range:
                return before
            return self._mutate(before, channel, [f"VOLT:RANG {r.value}"],
                                (r, v, i, old.protection))

    def set_channel_ovp(self, channel, *, enabled, voltage):
        self.profile.channel(channel)
        if type(enabled) is not bool:
            raise ControlRejected("OVP enable must be Boolean.")
        voltage = self._finite(voltage, "OVP threshold")
        if not 1 <= voltage <= 22:
            raise ControlRejected("OVP threshold must be in 1–22 V.")
        with self._operation_lock:
            before = self._before_mutation()
            old = before.channel(channel)
            s = old.state
            target = HardwareProtection(enabled, voltage)
            self._validate_setpoints(channel, s.output_range, s.voltage_setpoint,
                                     s.current_limit)
            target.check_setpoints(s.voltage_setpoint, s.current_limit)
            # When enabling, establish and verify the threshold before enabling.
            # When disabling, disable first; both outputs are confirmed OFF.
            commands = ([f"VOLT:PROT {voltage:.12g}", "VOLT:PROT:STAT ON"]
                        if enabled else ["VOLT:PROT:STAT OFF", f"VOLT:PROT {voltage:.12g}"])
            return self._mutate(before, channel, commands,
                                (s.output_range, s.voltage_setpoint, s.current_limit, target))

    def _disable(self):
        self._last_snapshot = None
        # OFF first, with no channel selection or pre-read.
        self._write_wait("OUTP OFF")
        if self._bool("OUTP?"):
            raise CommandVerificationError("Shared OUTPUT OFF not confirmed.")
        return False

    def set_output(self, enabled, *, expected=None):
        """Common output. Explicit expected snapshot of BOTH channels to enable.

        Stage 3 bench policy: both OVP circuits must be enabled. No software CC
        monitor is running here, and this is not intended for connected loads.
        """
        if type(enabled) is not bool:
            raise ControlRejected("Output state must be Boolean.")
        with self._operation_lock:
            if not enabled:
                return self._disable()
            if (not isinstance(expected, InstrumentObservation) or expected.profile != self.profile
                    or expected.common_output_enabled is not False):
                raise ControlRejected("Explicit expected OFF snapshot of both channels required.")
            before = self._before_mutation()
            self._verify_unchanged(before, expected)
            for ch in before.channels:
                s, p = ch.state, ch.protection
                self._validate_setpoints(ch.channel_id, s.output_range, s.voltage_setpoint,
                                         s.current_limit)
                if not p.ovp_enabled:
                    raise ControlRejected(f"CH{ch.channel_id}: enable requires OVP ON.")
                p.check_setpoints(s.voltage_setpoint, s.current_limit)
            self._require_off()
            try:
                self._write_wait("OUTP ON")
                after = self.read_snapshot()
                if after.common_output_enabled is not True:
                    raise CommandVerificationError("Shared OUTPUT ON not confirmed.")
                self._verify_unchanged(after, before)
                if any(ch.state.regulation_mode not in (RegulationMode.CV, RegulationMode.CC)
                       for ch in after.channels):
                    raise CommandVerificationError("Regulation not verified on both channels.")
                return after
            except BaseException as exc:
                self._attempt_off_after_failure(exc)
                raise

    def _validate_memory_slot(self, slot):
        if type(slot) is not int or not 1 <= slot <= self.profile.memory_locations:
            raise ControlRejected("Invalid shared memory slot.")

    def read_memory_slot(self, slot):
        self._validate_memory_slot(slot)
        raw = self._query(f"MEM:STAT:NAME? {slot}").strip()
        if len(raw) < 2 or raw[0] not in ('"', "'") or raw[-1] != raw[0]:
            raise InstrumentResponseError(f"Invalid memory name response: {raw!r}")
        return MemorySlotInfo(slot, True, raw[1:-1].strip())

    def read_memory_names(self):
        with self._operation_lock:
            return tuple(self.read_memory_slot(n) for n in range(1, self.profile.memory_locations + 1))

    def _check_memory_error(self, phase):
        raw = self._query("SYST:ERR?").strip()
        match = re.fullmatch(r"([+-]?\d+)\s*,\s*(.+)", raw)
        if match is None or int(match[1]) != 0:
            raise MemoryOperationError(f"{phase}: {raw} (error queue read).")

    def save_shared_slot(self, previous, slot, *, confirm_overwrite=False, expected=None):
        self._validate_memory_slot(slot)
        if confirm_overwrite is not True:
            raise ControlRejected("Explicit shared slot overwrite confirmation required.")
        with self._operation_lock:
            before = self._quick_before(previous)
            if expected is not None:
                self._verify_unchanged(before, expected)
            for item in before.channels:
                st = item.state
                self._validate_setpoints(item.channel_id, st.output_range, st.voltage_setpoint, st.current_limit)
                item.protection.check_setpoints(st.voltage_setpoint, st.current_limit)
            self._check_memory_error("Before SAVE")
            self._require_off()
            self._write_wait(f"*SAV {slot}")
            self._check_memory_error("SAVE")
            after = self._compact(before, controls=True, require_off=True)
            self._verify_unchanged(after, before)
            self._last_snapshot = after
            return after

    def recall_shared_slot(self, previous, slot, *, confirm_unloaded=False):
        self._validate_memory_slot(slot)
        if confirm_unloaded is not True:
            raise ControlRejected("Disconnect BOTH loads and external control wiring before recall.")
        with self._operation_lock:
            self._last_snapshot = None
            self._require_off()
            self._independent(previous)
            self._check_memory_error("Before RECALL")
            with self._preserve_selection():
                try:
                    # Recall may restore a stored ON state. OFF must be the
                    # next command on the wire, not a query or GUI operation.
                    self.write_count += 1
                    self._known_selection = None
                    self.transport.write(f"*RCL {slot}")
                    self._disable()
                    self._check_memory_error("RECALL")
                except BaseException as exc:
                    self._attempt_off_after_failure(exc)
                    raise
            after = self._compact(previous, controls=True)
            if after.common_output_enabled:
                raise CommandVerificationError("Shared OUTPUT unexpectedly ON after recall.")
            self._last_snapshot = after
            return after

    def reset_both_after_refresh(self, previous):
        """Set both channels to the common post-refresh V/I, without enabling."""
        voltage, current = REFRESH_VOLTAGE, REFRESH_CURRENT
        with self._operation_lock:
            before = self._quick_before(previous)
            # Validate both targets before making any changes.
            for item in before.channels:
                self._validate_setpoints(item.channel_id, item.state.output_range, voltage, current)
                item.protection.check_setpoints(voltage, current)
            try:
                with self._preserve_selection() as original:
                    for item in sorted(before.channels, key=lambda c: c.channel_id != original):
                        if (item.state.voltage_setpoint == voltage
                                and item.state.current_limit == current):
                            continue
                        if self._known_selection != item.channel_id:
                            self._select(item.channel_id)
                        self._require_off()
                        self._write_wait(f"APPL {voltage:.12g},{current:.12g}")
                after = self._compact(before, controls=True, require_off=True)
                for item in after.channels:
                    old = before.channel(item.channel_id)
                    self._verify_channel(item, old.state.output_range, voltage, current, old.protection)
                self._last_snapshot = after
                return after
            except BaseException as exc:
                self._attempt_off_after_failure(exc)
                raise

    def reset_shared_trip(self, previous):
        with self._operation_lock:
            self._disable()
            before = self._compact(previous, controls=True)
            self._independent(before)
            for item in before.channels:
                st = item.state
                if (st.faults and "OVERVOLTAGE_PROTECTION" not in st.faults
                        or st.regulation_mode == RegulationMode.UNKNOWN):
                    raise ControlRejected(f"CH{item.channel_id}: remove hardware fault manually first.")
                if "OVERVOLTAGE_PROTECTION" in st.faults:
                    if st.voltage_setpoint >= item.protection.ovp_voltage:
                        raise ControlRejected(f"CH{item.channel_id}: reduce setpoint below OVP at the instrument first.")
            try:
                with self._preserve_selection():
                    for item in before.channels:
                        if "OVERVOLTAGE_PROTECTION" not in item.state.faults:
                            continue
                        if self._known_selection != item.channel_id:
                            self._select(item.channel_id)
                        self._require_off()
                        self.write_count += 1
                        self.transport.write("VOLT:PROT:CLE")
                        self._disable()
                after = self._compact(before, controls=True, require_off=True)
                self._last_snapshot = after
                return after
            except BaseException as exc:
                self._attempt_off_after_failure(exc)
                raise
