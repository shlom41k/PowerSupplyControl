"""Experimental 33250A SCPI driver, independent of Qt and PSU DeviceState.

Stage 3.1: tested only against scripted transport replies. This module is not
registered in the real application. No implicit output enable, reset, auto
recall, error-queue clearing, or front-panel lockout. Mutations are opt-in.
"""
from dataclasses import dataclass, replace
from math import isclose, isfinite
import re
from threading import RLock
from time import sleep

from ..generator import (
    GeneratorSettings, Waveform, Termination, SignalMode, BurstType,
    TriggerSource, TriggerEdge, GatePolarity, SweepSpacing,
    ModulationType, ModulationSource, ModulationShape, FREQUENCY_LIMITS,
)
from ..identity import DeviceIdentity
from ..transport.base import Transport


class GeneratorProtocolError(RuntimeError):
    """Unexpected or unrepresentable response."""


class GeneratorControlError(RuntimeError):
    """Operation rejected or not verified; inspect physical output if applicable."""


@dataclass(frozen=True, slots=True)
class GeneratorState:
    settings: GeneratorSettings
    output_enabled: bool


@dataclass(frozen=True, slots=True)
class GeneratorMemorySlot:
    number: int
    valid: bool
    name: str = ""


@dataclass(frozen=True, slots=True)
class GeneratorError:
    code: int
    message: str


WAVES = {Waveform.SINE: "SIN", Waveform.SQUARE: "SQU", Waveform.RAMP: "RAMP",
         Waveform.PULSE: "PULS", Waveform.NOISE: "NOIS", Waveform.DC: "DC"}
MOD_SHAPES = dict(zip(ModulationShape, ("SIN", "SQU", "RAMP", "NRAM", "TRI", "NOIS"), strict=True))
SOURCES = {TriggerSource.INTERNAL: "IMM", TriggerSource.EXTERNAL: "EXT", TriggerSource.BUS: "BUS"}
MOD_SOURCES = {ModulationSource.INTERNAL: "INT", ModulationSource.EXTERNAL: "EXT"}
EDGES = {TriggerEdge.RISING: "POS", TriggerEdge.FALLING: "NEG"}
GATES = {GatePolarity.NORMAL: "NORM", GatePolarity.INVERTED: "INV"}
BURSTS = {BurstType.TRIGGERED: "TRIG", BurstType.GATED: "GAT"}
SWEEPS = {SweepSpacing.LINEAR: "LIN", SweepSpacing.LOG: "LOG"}
MODE_STATES = {"BURS:STAT": SignalMode.BURST, "SWE:STAT": SignalMode.SWEEP,
               "AM:STAT": ModulationType.AM, "FM:STAT": ModulationType.FM,
               "FSK:STAT": ModulationType.FSK}


def _number(value):
    if not isfinite(value):
        raise GeneratorProtocolError("Non-finite numeric setting.")
    return f"{value:.15g}"


def _bool(value):
    return "ON" if value else "OFF"


def _read_number(reply):
    try:
        value = float(reply)
    except (ValueError, TypeError) as exc:
        raise GeneratorProtocolError(f"Invalid numeric response: {reply!r}") from exc
    if not isfinite(value):
        raise GeneratorProtocolError(f"Non-finite response: {reply!r}")
    return value


def _read_bool(reply):
    value = reply.strip().upper()
    if value in ("0", "OFF"):
        return False
    if value in ("1", "ON"):
        return True
    raise GeneratorProtocolError(f"Invalid state response: {reply!r}")


def _decode_enum(reply, mapping):
    for key, token in mapping.items():
        if reply.strip().upper() == token:
            return key
    raise GeneratorProtocolError(f"Unsupported response: {reply!r}")


def _is_infinity(reply):
    return reply.upper() in ("INF", "INFINITY") or isclose(_read_number(reply), 9.9e37, rel_tol=1e-6)


def _read_load(reply):
    if _is_infinity(reply):
        return Termination.HIGH_Z
    if isclose(_read_number(reply), 50., rel_tol=1e-6):
        return Termination.OHM50
    raise GeneratorProtocolError("Only 50 ohm and High Z are currently supported.")


def _read_count(reply):
    if _is_infinity(reply):
        return None
    count = _read_number(reply)
    if not count.is_integer() or not 1 <= count <= 1_000_000:
        raise GeneratorProtocolError(f"Invalid burst count: {reply!r}")
    return int(count)


def _parse_error(reply):
    match = re.fullmatch(r'\s*([+-]?\d+)\s*,\s*"((?:[^"]|"")*)"\s*', reply)
    if not match:
        raise GeneratorProtocolError(f"Invalid error response: {reply!r}")
    return GeneratorError(int(match[1]), match[2].replace('""', '"'))


def compile_settings(settings: GeneratorSettings) -> tuple[str, ...]:
    """Compile a validated OFF-only configuration; never emits output enable.

    The caller MUST independently establish OUTPUT OFF and remote ownership.
    Intermediate transitions are conservative but not yet bench-qualified.
    """
    s = settings.validate()
    if s.waveform == Waveform.ARBITRARY:
        raise GeneratorControlError("Arbitrary waveform control is simulation-only in this stage.")
    commands = [f"{command} OFF" for command in MODE_STATES]
    commands += ["OUTP:TRIG OFF", "MARK OFF", "VOLT:UNIT VPP", "VOLT:OFFS 0",
                 "OUTP:LOAD " + ("INF" if s.termination == Termination.HIGH_Z else "50"),
                 "FUNC " + WAVES[s.waveform]]
    if s.waveform == Waveform.SQUARE:
        commands += ["FUNC:SQU:DCYC 50"]
    elif s.waveform == Waveform.PULSE:
        # Reduce width/edge before shortening the period, then program target.
        commands += ["PULS:TRAN MIN", "PULS:WIDT MIN",
                     "PULS:PER " + _number(1/s.frequency_hz),
                     "PULS:WIDT " + _number(s.pulse_width_s),
                     "PULS:TRAN " + _number(s.edge_time_s)]
    if s.waveform in FREQUENCY_LIMITS and s.waveform != Waveform.PULSE and s.signal_mode != SignalMode.SWEEP:
        commands.append("FREQ " + _number(s.frequency_hz))
    if s.waveform != Waveform.DC:
        commands.append("VOLT " + _number(s.amplitude_vpp))
    commands += ["VOLT:OFFS " + _number(s.offset_v),
                 "OUTP:POL " + ("INV" if s.inverted else "NORM"),
                 "OUTP:SYNC " + _bool(s.effective_sync_enabled)]
    if s.waveform == Waveform.SQUARE:
        commands.append("FUNC:SQU:DCYC " + _number(s.duty_percent))
    elif s.waveform == Waveform.RAMP:
        commands.append("FUNC:RAMP:SYMM " + _number(s.symmetry_percent))

    commands.extend(compile_mode(s))
    return tuple(commands)


def compile_mode(s):
    """Program advanced mode after carrier setup and with modes disabled."""
    commands = []

    def trigger_commands():
        commands.append("TRIG:SOUR " + SOURCES[s.trigger_source])
        if s.trigger_source == TriggerSource.EXTERNAL:
            commands.append("TRIG:SLOP " + EDGES[s.trigger_edge])
        elif s.trigger_out:
            commands.append("OUTP:TRIG:SLOP " + EDGES[s.trigger_out_edge])
            commands.append("OUTP:TRIG ON")

    if s.signal_mode == SignalMode.BURST:
        commands.append("BURS:MODE " + BURSTS[s.burst_type])
        if s.waveform not in (Waveform.PULSE, Waveform.NOISE):
            commands += ["UNIT:ANGL DEG", "BURS:PHAS " + _number(s.burst_phase_deg)]
        if s.burst_type == BurstType.GATED:
            commands.append("BURS:GATE:POL " + GATES[s.gate_polarity])
        else:
            commands.append("BURS:NCYC " + ("INF" if s.burst_count is None else str(s.burst_count)))
            if s.trigger_source == TriggerSource.INTERNAL and s.burst_count is not None:
                commands.append("BURS:INT:PER " + _number(s.burst_period_s))
            commands.append("TRIG:DEL " + _number(s.trigger_delay_s))
            trigger_commands()
        commands.append("BURS:STAT ON")
    elif s.signal_mode == SignalMode.SWEEP:
        commands += ["FREQ:STAR " + _number(s.sweep_start_hz), "FREQ:STOP " + _number(s.sweep_stop_hz),
                     "SWE:SPAC " + SWEEPS[s.sweep_spacing], "SWE:TIME " + _number(s.sweep_time_s)]
        if s.sweep_marker_enabled:
            commands += ["MARK:FREQ " + _number(s.sweep_marker_hz), "MARK ON"]
        trigger_commands()
        commands.append("SWE:STAT ON")
    elif s.signal_mode == SignalMode.MODULATION:
        kind = s.modulation_type.value
        commands.append(f"{kind}:SOUR " + MOD_SOURCES[s.mod_source])
        if kind == "FSK":
            commands.append("FSK:FREQ " + _number(s.fsk_hop_hz))
            if s.mod_source == ModulationSource.INTERNAL:
                commands.append("FSK:INT:RATE " + _number(s.fsk_rate_hz))
        else:
            if s.mod_source == ModulationSource.INTERNAL:
                commands += [f"{kind}:INT:FUNC " + MOD_SHAPES[s.mod_shape],
                             f"{kind}:INT:FREQ " + _number(s.mod_rate_hz)]
            commands.append("AM:DEPT " + _number(s.am_depth_percent) if kind == "AM"
                            else "FM:DEV " + _number(s.fm_deviation_hz))
        commands.append(f"{kind}:STAT ON")
    return tuple(commands)


def relevant_fields(s: GeneratorSettings):
    """Only compare active fields, not values that the hardware ignores."""
    names = {"waveform", "termination", "offset_v", "inverted", "signal_mode"}
    if not (s.signal_mode == SignalMode.SWEEP and s.sweep_marker_enabled):
        names.add("sync_enabled")
    if s.waveform != Waveform.DC:
        names.add("amplitude_vpp")
    if s.waveform in FREQUENCY_LIMITS and s.signal_mode != SignalMode.SWEEP:
        names.add("frequency_hz")
    if s.waveform == Waveform.ARBITRARY:
        names.add("arbitrary")
    if s.waveform == Waveform.SQUARE:
        names.add("duty_percent")
    elif s.waveform == Waveform.RAMP:
        names.add("symmetry_percent")
    elif s.waveform == Waveform.PULSE:
        names |= {"pulse_width_s", "edge_time_s"}
    if s.signal_mode == SignalMode.BURST:
        names.add("burst_type")
        if s.waveform not in (Waveform.PULSE, Waveform.NOISE):
            names.add("burst_phase_deg")
        if s.burst_type == BurstType.GATED:
            names.add("gate_polarity")
        else:
            names |= {"burst_count", "trigger_delay_s", "trigger_source", "trigger_out"}
            if s.trigger_source == TriggerSource.INTERNAL and s.burst_count is not None:
                names.add("burst_period_s")
    elif s.signal_mode == SignalMode.SWEEP:
        names |= {"sweep_spacing", "sweep_start_hz", "sweep_stop_hz", "sweep_time_s",
                  "sweep_marker_enabled", "trigger_source", "trigger_out"}
        if s.sweep_marker_enabled:
            names.add("sweep_marker_hz")
    if "trigger_source" in names:
        if s.trigger_source == TriggerSource.EXTERNAL:
            names.add("trigger_edge")
        elif s.trigger_out:
            names.add("trigger_out_edge")
    if s.signal_mode == SignalMode.MODULATION:
        names.add("modulation_type")
        prefix = s.modulation_type.value.lower()
        names.add(prefix + "_source")
        if prefix == "fsk":
            names.add("fsk_hop_hz")
            if s.mod_source == ModulationSource.INTERNAL:
                names.add("fsk_rate_hz")
        else:
            if s.mod_source == ModulationSource.INTERNAL:
                names |= {prefix+"_shape", prefix+"_frequency_hz"}
            names.add("am_depth_percent" if prefix == "am" else "fm_deviation_hz")
    return names


def _differences(expected, observed):
    mismatches = []
    for name in sorted(relevant_fields(expected)):
        a, b = getattr(expected, name), getattr(observed, name)
        # Provisional SCPI numeric readback tolerance, NOT analog accuracy.
        if isinstance(a, float):
            equal = isinstance(b, (float, int)) and isclose(a, b, rel_tol=1e-6, abs_tol=1e-12)
        else:
            equal = a == b
        if not equal:
            mismatches.append(name)
    if expected.effective_sync_enabled != observed.effective_sync_enabled and "sync_enabled" not in mismatches:
        mismatches.append("effective_sync_enabled")
    return mismatches


class Agilent33250ADriver:
    """Synchronous transport-injected driver; future worker owns this instance."""

    def __init__(self, transport: Transport, *, allow_control=False):
        if type(allow_control) is not bool:
            raise ValueError("allow_control must be Boolean.")
        self.transport = transport
        self.allow_control = allow_control
        self.identity: DeviceIdentity | None = None
        self.last_state: GeneratorState | None = None
        self.control_blocked = False
        self._lock = RLock()

    def connect(self):
        """Identify, without reset, remote lockout or output writes."""
        with self._lock:
            if self.identity is not None:
                return self.identity
            self.last_state = None
            self.control_blocked = False
            try:
                self.transport.connect()
                identity = DeviceIdentity.parse(self.transport.query("*IDN?"))
                vendor = "".join(c for c in identity.manufacturer.casefold() if c.isalnum())
                if identity.model != "33250A" or vendor not in {
                    "agilent", "agilenttechnologies", "keysight", "keysighttechnologies",
                    "hewlettpackard", "hp",
                }:
                    raise GeneratorProtocolError(f"Unexpected instrument: {identity.manufacturer} {identity.model}")
                self.identity = identity
                # Unlike PSUs, 33250A does not document SYST:REM. Do not use
                # SYST:RWL (locks the front panel). Optional settle after ID.
                delay = getattr(getattr(self.transport, "settings", None), "remote_settle_ms", 0)
                if delay:
                    sleep(delay/1000)
                return identity
            except BaseException:
                self.identity = None
                self.transport.close()
                raise

    def close(self):
        """Return local control, leaving the output state unchanged."""
        with self._lock:
            try:
                if self.identity is not None:
                    self.transport.write("SYST:LOC")
            finally:
                self.identity = None
                self.last_state = None
                self.transport.close()

    def _require_identity(self):
        if self.identity is None:
            raise GeneratorControlError("Connect and identify the generator first.")

    def _require_control(self, *, off=False):
        self._require_identity()
        if not self.allow_control:
            raise GeneratorControlError("Experimental generator writes are disabled.")
        if self.control_blocked and not off:
            raise GeneratorControlError("Previous verification failed; reconnect before another write.")

    def _query(self, query):
        self._require_identity()
        return self.transport.query(query).strip()

    def _state(self, query):
        return _read_bool(self._query(query))

    def _value(self, query):
        return _read_number(self._query(query))

    def _enum(self, query, mapping):
        return _decode_enum(self._query(query), mapping)

    def read_error(self):
        """Consume exactly one error; never silently clear the error queue."""
        with self._lock:
            return _parse_error(self._query("SYST:ERR?"))

    def _check_error(self):
        error = self.read_error()
        if error.code:
            raise GeneratorControlError(f"Instrument error {error.code}: {error.message} (one entry read).")

    def _complete(self):
        if not self._state("*OPC?"):
            raise GeneratorProtocolError("Operation completion was not confirmed.")
        self._check_error()

    def get(self, base=None):
        """Read applicable SCPI settings and output flag; no measured values."""
        with self._lock:
            self._require_identity()
            try:
                observed = self._get(base)
                self.last_state = observed
                return observed
            except Exception:
                self.last_state = None
                self.control_blocked = True
                raise

    def _read_waveform(self):
        return self._enum("FUNC?", WAVES)

    def _read_arbitrary(self, base):
        raise GeneratorProtocolError("Arbitrary waveform readback is unavailable on this driver.")

    def _get(self, base):
        base = base or (self.last_state.settings if self.last_state else GeneratorSettings())
        output = self._state("OUTP?")
        wave = self._read_waveform()
        active = [mode for command, mode in MODE_STATES.items() if self._state(command+"?")]
        if len(active)>1:
            raise GeneratorProtocolError("Multiple incompatible signal modes reported.")
        mode = active[0] if active else SignalMode.CONTINUOUS
        values = dict(waveform=wave, termination=_read_load(self._query("OUTP:LOAD?")),
                      offset_v=self._value("VOLT:OFFS?"), inverted=self._enum("OUTP:POL?", {False:"NORM",True:"INV"}),
                      sync_enabled=self._state("OUTP:SYNC?"))
        if wave != Waveform.DC:
            if self._query("VOLT:UNIT?").upper() != "VPP":
                raise GeneratorProtocolError("Set voltage units to Vpp on the instrument; other units not supported yet.")
            values["amplitude_vpp"] = self._value("VOLT?")
        if wave in FREQUENCY_LIMITS and mode != SignalMode.SWEEP:
            values["frequency_hz"] = self._value("FREQ?")
        if wave == Waveform.ARBITRARY:
            values["arbitrary"] = self._read_arbitrary(base)
        if wave == Waveform.SQUARE:
            values["duty_percent"] = self._value("FUNC:SQU:DCYC?")
        elif wave == Waveform.RAMP:
            values["symmetry_percent"] = self._value("FUNC:RAMP:SYMM?")
        elif wave == Waveform.PULSE:
            values.update(pulse_width_s=self._value("PULS:WIDT?"), edge_time_s=self._value("PULS:TRAN?"))

        def read_trigger():
            source = self._enum("TRIG:SOUR?", SOURCES)
            values["trigger_source"] = source
            values["trigger_out"] = self._state("OUTP:TRIG?")
            if source == TriggerSource.EXTERNAL:
                values["trigger_edge"] = self._enum("TRIG:SLOP?", EDGES)
            elif values["trigger_out"]:
                values["trigger_out_edge"] = self._enum("OUTP:TRIG:SLOP?", EDGES)

        if mode == SignalMode.BURST:
            kind = self._enum("BURS:MODE?", BURSTS)
            values["burst_type"] = kind
            if wave not in (Waveform.PULSE, Waveform.NOISE):
                phase = self._value("BURS:PHAS?")
                units = self._query("UNIT:ANGL?").upper()
                if units == "RAD":
                    from math import degrees
                    phase = degrees(phase)
                elif units != "DEG":
                    raise GeneratorProtocolError("Unsupported angle unit.")
                values["burst_phase_deg"] = phase
            if kind == BurstType.GATED:
                values.update(gate_polarity=self._enum("BURS:GATE:POL?", GATES), trigger_out=False)
            else:
                count = _read_count(self._query("BURS:NCYC?"))
                values.update(burst_count=count, trigger_delay_s=self._value("TRIG:DEL?"))
                read_trigger()
                if count is not None and values["trigger_source"] == TriggerSource.INTERNAL:
                    values["burst_period_s"] = self._value("BURS:INT:PER?")
        elif mode == SignalMode.SWEEP:
            values.update(sweep_spacing=self._enum("SWE:SPAC?", SWEEPS),
                          sweep_start_hz=self._value("FREQ:STAR?"), sweep_stop_hz=self._value("FREQ:STOP?"),
                          sweep_time_s=self._value("SWE:TIME?"), sweep_marker_enabled=self._state("MARK?"))
            if values["sweep_marker_enabled"]:
                values["sweep_marker_hz"] = self._value("MARK:FREQ?")
                if not values["sync_enabled"]:
                    raise GeneratorProtocolError("Sweep marker enabled but Sync is OFF.")
                # Hardware confirms effective Sync, not the saved UI preference.
                values["sync_enabled"] = base.sync_enabled
            read_trigger()
        elif isinstance(mode, ModulationType):
            kind = mode.value
            prefix = kind.lower()
            source = self._enum(f"{kind}:SOUR?", MOD_SOURCES)
            values.update(modulation_type=mode, **{prefix+"_source": source})
            if mode == ModulationType.FSK:
                values["fsk_hop_hz"] = self._value("FSK:FREQ?")
                if source == ModulationSource.INTERNAL:
                    values["fsk_rate_hz"] = self._value("FSK:INT:RATE?")
            else:
                if source == ModulationSource.INTERNAL:
                    values[prefix+"_shape"] = self._enum(f"{kind}:INT:FUNC?", MOD_SHAPES)
                    values[prefix+"_frequency_hz"] = self._value(f"{kind}:INT:FREQ?")
                field, query = ("am_depth_percent", "AM:DEPT?") if mode == ModulationType.AM else ("fm_deviation_hz", "FM:DEV?")
                values[field] = self._value(query)
            mode = SignalMode.MODULATION
        values["signal_mode"] = mode
        # If output changed during the read, do not present a coherent snapshot.
        if self._state("OUTP?") != output:
            raise GeneratorProtocolError("Output changed during settings read.")
        try:
            settings = replace(base, **values).validate()
        except ValueError as exc:
            raise GeneratorProtocolError(f"Settings outside supported model: {exc}") from exc
        return GeneratorState(settings, output)

    def _verify_off(self):
        if self._state("OUTP?"):
            raise GeneratorControlError("Switch OUTPUT OFF before this operation.")

    def _invalidate(self):
        self.last_state = None
        self.control_blocked = True

    def _best_effort_off(self):
        """Do not reconnect or claim OFF following a failed command."""
        try:
            self.transport.write("OUTP OFF")
            return not self._state("OUTP?")
        except Exception:
            return False

    def apply(self, settings):
        with self._lock:
            self._require_control()
            commands = compile_settings(settings)
            self._verify_off()
            self._check_error()
            try:
                for command in commands:
                    self.transport.write(command)
                self._complete()
                observed = self.get(settings)
                mismatches = _differences(settings, observed.settings)
                if observed.output_enabled or mismatches:
                    raise GeneratorControlError("Unverified settings: " + ", ".join(mismatches or ["output"]))
                return observed
            except Exception as exc:
                self._invalidate()
                off = self._best_effort_off()
                raise GeneratorControlError(f"{exc} Output OFF {'confirmed' if off else 'NOT confirmed'}; reconnect.") from exc

    def read_output(self):
        """Lightweight verified output flag (not an analog measurement)."""
        with self._lock:
            self._require_identity()
            return self._state("OUTP?")

    def set_output(self, enabled, *, expected_settings=None):
        with self._lock:
            if type(enabled) is not bool:
                raise ValueError("Output state must be Boolean.")
            self._require_control(off=not enabled)
            if enabled:
                current = self.get()  # refuse unsupported or invalid settings
                if expected_settings is not None and _differences(expected_settings, current.settings):
                    raise GeneratorControlError("Instrument settings changed; use Get before enabling.")
                self._check_error()
            try:
                self.transport.write("OUTP " + _bool(enabled))
                self._complete()
                if self._state("OUTP?") != enabled:
                    raise GeneratorControlError("Output flag does not match requested state.")
                self.last_state = (replace(self.last_state, output_enabled=enabled) if self.last_state else None)
                return enabled
            except Exception as exc:
                self._invalidate()
                # Never repeat an ambiguous OFF; an ambiguous ON gets one OFF attempt.
                off = self._best_effort_off() if enabled else False
                raise GeneratorControlError(f"{exc} Output OFF {'confirmed' if off else 'NOT confirmed'}; reconnect.") from exc

    @staticmethod
    def _slot(slot):
        if type(slot) is not int or not 1 <= slot <= 4:
            raise ValueError("Select a user slot (1–4); slot 0 reserved.")
        return slot

    def refresh_slots(self):
        """Read validity and names without destructive recall scanning."""
        with self._lock:
            self._require_identity()
            entries = []
            for slot in range(1,5):
                valid = self._state(f"MEM:STAT:VAL? {slot}")
                name = self._query(f"MEM:STAT:NAME? {slot}").strip('"') if valid else ""
                entries.append(GeneratorMemorySlot(slot, valid, name))
            return tuple(entries)

    def save(self, slot):
        with self._lock:
            self._require_control()
            slot = self._slot(slot)
            self._verify_off()
            self._check_error()
            try:
                self.transport.write(f"*SAV {slot}")
                self._complete()
                if not self._state(f"MEM:STAT:VAL? {slot}"):
                    raise GeneratorControlError("Saved slot was not confirmed valid.")
            except Exception:
                self._invalidate()
                raise

    def recall(self, slot, *, confirm_disconnected=False):
        with self._lock:
            self._require_control()
            slot = self._slot(slot)
            if confirm_disconnected is not True:
                raise GeneratorControlError("Recall may alter outputs. Confirm disconnected load and control wiring.")
            self._verify_off()
            if not self._state(f"MEM:STAT:VAL? {slot}"):
                raise GeneratorControlError("Empty memory slot.")
            self._check_error()
            try:
                self.transport.write(f"*RCL {slot}")
                self.transport.write("OUTP OFF")
                self._complete()
                observed = self.get()
                if observed.output_enabled:
                    raise GeneratorControlError("Recall OUTPUT OFF not verified.")
                return observed
            except Exception as exc:
                self._invalidate()
                off = self._best_effort_off()
                raise GeneratorControlError(f"{exc} Output OFF {'confirmed' if off else 'NOT confirmed'}; reconnect.") from exc

    def trigger(self):
        """Bus trigger only. Simulated external signals never map to SCPI."""
        with self._lock:
            self._require_control()
            state = self.get()
            s = state.settings
            if (not state.output_enabled or s.trigger_source != TriggerSource.BUS
                    or not (s.signal_mode == SignalMode.SWEEP or
                            (s.signal_mode == SignalMode.BURST and s.burst_type == BurstType.TRIGGERED))):
                raise GeneratorControlError("Bus trigger is not available for the current state.")
            self._check_error()
            try:
                self.transport.write("*TRG")
                # Do not wait for a potentially long sweep/burst via *OPC?.
                self._check_error()
            except Exception:
                self._invalidate()
                raise

    def say_beep(self):
        """Request one built-in audible beep, without changing the output."""
        with self._lock:
            self._require_control()
            self.transport.write("SYST:BEEP")
