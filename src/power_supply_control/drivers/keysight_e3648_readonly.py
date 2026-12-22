"""E3648A Stage 2 read-only driver, for unloaded, output-OFF bench tests.

No output/setpoint/protection changes. Use only through an exclusively owned
remote RS-232 connection. Channel selection is verified and restored.
"""
from datetime import datetime, timezone
import re

from .base import (
    ControlRejected, DeviceState, InstrumentResponseError,
    OutputRange, RegulationMode, parse_boolean, parse_number,
)
from .multichannel import ChannelObservation, InstrumentObservation, MultiChannelReader
from ..protection import HardwareProtection
from ..registry import OutputControlScope, UnsupportedDevice


class E3648ReadOnlyReader(MultiChannelReader):
    def __init__(self, transport, profile):
        if (profile.model != "E3648A" or profile.family != "E364xA_DUAL"
                or profile.output_scope != OutputControlScope.INSTRUMENT
                or tuple(ch.identifier for ch in profile.channels) != ("1", "2")
                or any(ch.limits("LOW") != (8, 5) or ch.limits("HIGH") != (20, 2.5)
                       for ch in profile.channels)
                or not profile.capabilities.ovp or profile.capabilities.ocp):
            raise UnsupportedDevice("Only the verified E3648A profile is supported.")
        super().__init__(transport, profile)
        self.query_count = 0
        self.write_count = 0
        self._last_snapshot = None

    def _query(self, command):
        self.query_count += 1
        return self.transport.query(command)

    def _bool(self, command):
        return parse_boolean(command, self._query(command))

    def _number(self, command):
        return parse_number(command, self._query(command))

    def _require_off(self):
        if self._bool("OUTP?"):
            raise ControlRejected("Bench reader requires both outputs OFF.")

    def _selected(self):
        response = self._query("INST:NSEL?").strip()
        if not re.fullmatch(r"\+?[12]", response):
            raise InstrumentResponseError(f"INST:NSEL?: invalid channel {response!r}")
        return str(int(response))

    def _select(self, channel):
        self.profile.channel(channel)
        self.write_count += 1
        self.transport.write(f"INST:NSEL {channel}")
        if self._selected() != channel:
            raise InstrumentResponseError(f"Channel {channel} selection not verified.")

    def _range(self):
        value = self._query("VOLT:RANG?").strip().upper()
        try:
            return {"P8V": OutputRange.LOW, "LOW": OutputRange.LOW,
                    "P20V": OutputRange.HIGH, "HIGH": OutputRange.HIGH}[value]
        except KeyError as exc:
            raise InstrumentResponseError(f"Unexpected E3648A range {value!r}") from exc

    def _condition(self, channel):
        cmd = f"STAT:QUES:INST:ISUM{channel}:COND?"
        raw = self._query(cmd).strip()
        # Guide p. 109: 0 = OFF or UNR, 1 = CC, 2 = CV, 3 = hardware fault.
        if not re.fullmatch(r"\+?[0-3]", raw):
            raise InstrumentResponseError(f"{cmd}: unexpected condition {raw!r}")
        return int(raw)

    def _read_channel(self, channel, cached=None, *, output_enabled=False):
        ovp_trip = self._bool("VOLT:PROT:TRIP?")
        observer = getattr(self, "status_observer", None)
        if ovp_trip and observer is not None:
            # A confirmed hardware trip is sufficient to initiate OFF.
            # Do not wait even for the next status query.
            observer(channel, output_enabled, RegulationMode.FAULT, ("OVERVOLTAGE_PROTECTION",))
        condition = self._condition(channel)
        faults = (("OVERVOLTAGE_PROTECTION",) if ovp_trip else ())
        if condition == 3:
            faults += ("REGULATION_FAILURE",)
        if faults:
            mode = RegulationMode.FAULT
        elif output_enabled:
            mode = {0: RegulationMode.UNREGULATED, 1: RegulationMode.CC,
                    2: RegulationMode.CV}[condition]
        else:
            mode = RegulationMode.OFF if condition == 0 else RegulationMode.UNKNOWN
        if observer is not None:
            observer(channel, output_enabled, mode, faults)
        if cached is None:
            output_range = self._range()
            voltage = self._number("VOLT?")
            current = self._number("CURR?")
            protection = HardwareProtection(self._bool("VOLT:PROT:STAT?"),
                                            self._number("VOLT:PROT?"))
            settings_timestamp = datetime.now(timezone.utc)
        else:
            output_range = cached.state.output_range
            voltage = cached.state.voltage_setpoint
            current = cached.state.current_limit
            protection = cached.protection
            settings_timestamp = cached.settings_timestamp_utc
        measured_v = self._number("MEAS:VOLT?")
        measured_i = self._number("MEAS:CURR?")
        state = DeviceState(output_enabled, output_range, voltage, current, measured_v, measured_i,
                            mode, condition, faults, datetime.now(timezone.utc))
        return ChannelObservation(channel, state, protection, settings_timestamp)

    def _acquire(self, previous=None):
        # Deliberately do not enable even read-only GUI control yet.
        self._require_off()
        original = self._selected()
        changed = False
        try:
            tracking = self._bool("OUTP:TRAC?") if previous is None else previous.tracking_enabled
            coupled = self._bool("INST:COUP:TRIG?") if previous is None else previous.trigger_coupled
            channels = []
            for profile_channel in self.profile.channels:
                channel = profile_channel.identifier
                # Verify selection on every channel, including after failures.
                changed = True
                self._select(channel)
                cached = previous.channel(channel) if previous else None
                channels.append(self._read_channel(channel, cached))
            self._require_off()
        except BaseException:
            # Preserve the original read error. Transport may have invalidated
            # itself; do not reopen. A failed restoration invalidates the reader.
            if changed and getattr(self.transport, "is_connected", True):
                try:
                    self._select(original)
                except Exception:
                    try:
                        self.transport.close()
                    except Exception:
                        pass
            raise
        else:
            if changed:
                self._select(original)

        return InstrumentObservation(self.profile, tuple(channels),
                                     datetime.now(timezone.utc), tracking, coupled)

    def _read_snapshot(self):
        self._last_snapshot = None
        snapshot = self._acquire()
        self._last_snapshot = snapshot
        return snapshot

    def read_fast_snapshot(self):
        """Refresh readings and trip flags; reuse settings from this reader only.

        Intended for the unloaded bench, not for software protection or control.
        Always repeat a full snapshot after an external settings change.
        """
        with self._operation_lock:
            previous = self._last_snapshot
            self._last_snapshot = None  # failed acquisition invalidates cache
            if previous is None:
                raise ControlRejected("Read a complete snapshot first.")
            snapshot = self._acquire(previous)
            self._last_snapshot = snapshot
            return snapshot
