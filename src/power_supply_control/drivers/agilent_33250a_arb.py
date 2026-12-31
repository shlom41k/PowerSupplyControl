"""Stage 4.3B: isolated 33250A ARB bench driver.

The main application deliberately does not use this experimental path until
the serial exchange has been checked on a physical 33250A. No output enable,
delete, reset, recall, or overwrite of nonvolatile ARB names.
"""
from dataclasses import dataclass
from math import isclose
import csv
import re
import struct
from time import monotonic, sleep

from .agilent_33250a import (
    Agilent33250ADriver, GeneratorControlError, GeneratorProtocolError,
    _read_load,
)
from ..arbitrary import ArbKind, ArbitraryShape, ArbAttributes, MAX_POINTS
from ..generator import GeneratorSettings, Waveform, Termination
from ..generator_session import GeneratorTraceTransport, LOG
from ..transport.base import TransportError, TransportTimeout
from ..transport.serial_transport import GeneratorSerialSettings


BUILTINS = dict(zip(
    (ArbKind.EXP_RISE, ArbKind.EXP_FALL, ArbKind.NEG_RAMP, ArbKind.SINC, ArbKind.CARDIAC),
    ("EXP_RISE", "EXP_FALL", "NEG_RAMP", "SINC", "CARDIAC"), strict=True))
RESERVED = frozenset((*BUILTINS.values(), "VOLATILE"))
TEST_BASE = GeneratorSettings(waveform=Waveform.SINE, frequency_hz=1000,
                              amplitude_vpp=.5, offset_v=0,
                              termination=Termination.HIGH_Z,
                              inverted=False, sync_enabled=False).validate()


def arb_name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,11}", value, re.ASCII):
        raise ValueError("ARB name: 1–12 letters/digits/underscores, starting with a letter.")
    return value.upper()


def catalog_names(reply, *, allow_empty=False):
    if allow_empty and reply.strip() in ('""', '" "', ''):
        return ()
    # The documented reply is a comma-separated series of quoted names.
    if not re.fullmatch(r'\s*"[A-Za-z][A-Za-z0-9_]{0,11}"(?:\s*,\s*"[A-Za-z][A-Za-z0-9_]{0,11}")*\s*', reply, re.ASCII):
        raise GeneratorProtocolError(f"Invalid ARB catalog: {reply!r}")
    names = tuple(arb_name(n.strip().strip('"')) for n in next(csv.reader([reply.strip()], skipinitialspace=True)))
    if len(set(names)) != len(names):
        raise GeneratorProtocolError("Duplicate names in ARB catalog.")
    return names


def dac_codes(shape):
    if not isinstance(shape, ArbitraryShape) or shape.kind != ArbKind.CUSTOM:
        raise ValueError("Upload requires an explicitly prepared custom shape.")
    return tuple(round(v*2047) for v in shape.samples)


def binary_parts(codes, order):
    if order not in ("NORM", "SWAP"):
        raise ValueError("Unknown binary byte order.")
    if not 2 <= len(codes) <= MAX_POINTS or any(type(v) is not int or not -2047 <= v <= 2047 for v in codes):
        raise ValueError("Invalid DAC code array.")
    payload = struct.pack((">" if order == "NORM" else "<") + f"{len(codes)}h", *codes)
    length = str(len(payload)).encode("ascii")
    return b"DATA:DAC VOLATILE, #" + str(len(length)).encode("ascii") + length, payload


class ArbBenchTransport(GeneratorTraceTransport):
    """Bounded transfer with separated binary header and data, no raw data logs."""

    def _response_timeout(self, command):
        return max(60., self.settings.timeout) if command.strip().upper() == "*OPC?" else super()._response_timeout(command)

    def _wait_drained(self, deadline):
        ser = self._require_serial()
        while ser.out_waiting:
            if monotonic() >= deadline:
                raise TransportTimeout("ARB serial transmit queue did not drain.")
            sleep(.005)

    def write_arb(self, codes, *, binary=False, order="NORM"):
        s = self.settings
        if not isinstance(s, GeneratorSerialSettings):
            raise ValueError("ARB transfer requires generator serial settings.")
        header, data = binary_parts(codes, order)
        if binary and (s.framing != "8N1" or s.xonxoff):
            raise ValueError("Binary transfer requires 8N1 and no XON/XOFF.")
        if s.baudrate < 9600:
            raise ValueError("Bench ARB upload requires at least 9600 baud.")
        if not binary:
            header, data = b"DATA:DAC VOLATILE, ", ",".join(str(v) for v in codes).encode("ascii")
        # Datasheet transfer times are longer than wire time; include generous
        # bounded margin for hardware pacing. Normal SCPI timeout is unchanged.
        budget = max(30., 5*(len(header)+len(data)+1)*12/s.baudrate + 20.)
        start = monotonic()
        deadline = start + budget
        chunk_size = max(1, min(512, int(s.baudrate/12*s.write_timeout/4)))
        LOG.info("%s > DATA:DAC VOLATILE: %s, %d points, %d payload bytes",
                 s.port, "binary "+order if binary else "ASCII integer", len(codes), len(data))
        with self._lock:
            self._pace("DATA:DAC VOLATILE")
            try:
                self._write(header)
                if binary:
                    self._wait_drained(deadline)
                    sleep(.010)  # manual calls for approximately 1 ms after header
                for start_at in range(0,len(data),chunk_size):
                    if monotonic() >= deadline:
                        raise TransportTimeout("ARB upload deadline exceeded.")
                    self._write(data[start_at:start_at+chunk_size])
                self._write(b"\n")
                self._wait_drained(deadline)
                self._last_completed = monotonic()
            except BaseException as exc:
                # An interrupted/incomplete block cannot safely be followed by
                # another SCPI command. Never retry or send an OFF into it.
                self._invalidate()
                if isinstance(exc, (KeyboardInterrupt, SystemExit, TransportError)):
                    raise
                raise TransportError(f"ARB transfer failed: {exc}") from exc
        LOG.info("%s ARB bytes transmitted in %.2f s; device verification pending",
                 s.port, monotonic()-start)


class ArbProductionTransport(ArbBenchTransport):
    """Use the long OPC deadline only for the ARB memory mutations."""
    _arb_pending = False

    def _response_timeout(self, command):
        if self._arb_pending and command.strip().upper() == "*OPC?":
            return max(60., self.settings.timeout)
        return self.settings.timeout

    def write(self, command):
        super().write(command)
        if command.upper().startswith(("DATA:COPY ", "DATA:DEL ")):
            self._arb_pending = True

    def write_arb(self, codes, *, binary=False, order="NORM"):
        super().write_arb(codes, binary=binary, order=order)
        self._arb_pending = True

    def query(self, command):
        try:
            return super().query(command)
        finally:
            if command.strip().upper() == "*OPC?":
                self._arb_pending = False


@dataclass(frozen=True, slots=True)
class ArbCatalog:
    names: tuple[str, ...]
    nonvolatile: tuple[str, ...]
    free: int

    @property
    def volatile(self):
        return "VOLATILE" in self.names


@dataclass(frozen=True, slots=True)
class ArbSelection:
    name: str
    attributes: ArbAttributes
    frequency_hz: float
    amplitude_vpp: float
    offset_v: float
    output_enabled: bool


class Agilent33250AArbDriver(Agilent33250ADriver):
    """Opt-in ARB operations using the existing identity and OFF guards."""

    def set_output(self, enabled, **kwargs):
        if enabled is not False:
            raise GeneratorControlError("ARB bench driver never enables the output.")
        return super().set_output(False, **kwargs)

    def save(self, slot):
        raise GeneratorControlError("Configuration memory writes are not allowed in ARB bench tests.")

    def recall(self, slot, **kwargs):
        raise GeneratorControlError("Configuration recall is not allowed in ARB bench tests.")

    def catalog(self):
        with self._lock:
            names = catalog_names(self._query("DATA:CAT?"))
            nv = catalog_names(self._query("DATA:NVOL:CAT?"), allow_empty=True)
            free = self._value("DATA:NVOL:FREE?")
            if not set(BUILTINS.values()) <= set(names) or set(nv) & RESERVED:
                raise GeneratorProtocolError("Unexpected built-in or nonvolatile ARB catalog.")
            if not free.is_integer() or not 0 <= free <= 4 or len(nv)+free != 4:
                raise GeneratorProtocolError("Inconsistent ARB free slots.")
            if set(names) - RESERVED != set(nv):
                raise GeneratorProtocolError("ARB catalogs disagree.")
            return ArbCatalog(names, nv, int(free))

    def attributes(self, name):
        with self._lock:
            name = arb_name(name)
            count = self._value(f"DATA:ATTR:POIN? {name}")
            peak = self._value(f"DATA:ATTR:PTP? {name}")
            avg = self._value(f"DATA:ATTR:AVER? {name}")
            if not count.is_integer() or not 1 <= count <= MAX_POINTS or not 0 <= peak <= 1.000001:
                raise GeneratorProtocolError("Invalid ARB attributes.")
            if not -1.000001 <= avg <= 1.000001:
                raise GeneratorProtocolError("Invalid normalized ARB average.")
            return ArbAttributes(name, int(count), peak, avg)

    def selected(self):
        with self._lock:
            if self._query("FUNC?").upper() != "USER":
                return None
            output = self._state("OUTP?")
            name = arb_name(self._query("FUNC:USER?").strip('"'))
            attrs = self.attributes(name)
            if self._query("VOLT:UNIT?").upper() != "VPP":
                raise GeneratorProtocolError("ARB inspection requires VPP units.")
            result = ArbSelection(name, attrs, self._value("FREQ?"), self._value("VOLT?"),
                                  self._value("VOLT:OFFS?"), output)
            if self._state("OUTP?") != output:
                raise GeneratorProtocolError("Output changed during ARB read.")
            return result

    def _mutation_failure(self, exc):
        self._invalidate()
        off = self._best_effort_off() if self.transport.is_connected else False
        return GeneratorControlError(f"{exc}; OUTPUT OFF {'confirmed' if off else 'NOT confirmed'}. Check at instrument.")

    def upload(self, shape, *, binary=False, replace_volatile=False):
        with self._lock:
            self._require_control()
            codes = dac_codes(shape)
            self._verify_off()
            before = self.catalog()
            if before.volatile and replace_volatile is not True:
                raise GeneratorControlError("VOLATILE is occupied; explicit overwrite permission required.")
            if not callable(getattr(self.transport, "write_arb", None)):
                raise GeneratorControlError("Transport does not support ARB block writes.")
            if binary:
                settings = getattr(self.transport, "settings", None)
                if settings is not None and (settings.framing != "8N1" or settings.xonxoff):
                    raise GeneratorControlError("Binary upload requires 8N1 and no XON/XOFF.")
                order = self._query("FORM:BORD?").upper()
                if order not in ("NORM","SWAP"):
                    raise GeneratorProtocolError("Unknown binary byte order.")
            else:
                order = "NORM"
            self._check_error()
            # Establish a known standard waveform with output OFF first; no
            # active volatile waveform is being replaced on the output.
            self.apply(TEST_BASE)
            self._verify_off()
            try:
                self.transport.write_arb(codes, binary=binary, order=order)
                self._complete()
                after = self.catalog()
                if not after.volatile or set(before.nonvolatile) != set(after.nonvolatile) or before.free != after.free:
                    raise GeneratorControlError("Unexpected ARB catalog after upload.")
                result = self.attributes("VOLATILE")
                expanded = 16384 if len(codes) <= 16384 else 65536
                if result.points not in (len(codes), expanded):
                    raise GeneratorControlError(f"Unexpected point count: {result.points}; sent {len(codes)}.")
                if result.peak_to_peak < .95:
                    raise GeneratorControlError(f"Unexpected full-span PTP: {result.peak_to_peak}.")
                self._check_error()
                self._verify_off()
                return result
            except KeyboardInterrupt as exc:
                self._mutation_failure(exc)
                raise
            except Exception as exc:
                raise self._mutation_failure(exc) from exc

    def select(self, name):
        """Select an already cataloged waveform at the fixed bench settings."""
        with self._lock:
            self._require_control()
            name = arb_name(name)
            self._verify_off()
            if name not in self.catalog().names:
                raise GeneratorControlError("ARB name is not in the device catalog.")
            self._check_error()
            self.apply(TEST_BASE)
            self._verify_off()
            try:
                for cmd in (f"FUNC:USER {name}", "FUNC USER", "FREQ 1000", "VOLT 0.5", "VOLT:OFFS 0"):
                    self.transport.write(cmd)
                self._complete()
                state = self.selected()
                if (state is None or state.name != name or state.output_enabled
                        or not isclose(state.frequency_hz,1000,rel_tol=1e-6)
                        or not isclose(state.amplitude_vpp,.5,rel_tol=1e-6)
                        or abs(state.offset_v)>1e-9):
                    raise GeneratorControlError("ARB selection readback mismatch.")
                for cmd in ("AM:STAT?", "FM:STAT?", "FSK:STAT?", "BURS:STAT?", "SWE:STAT?", "OUTP:SYNC?"):
                    if self._state(cmd):
                        raise GeneratorControlError(f"Unexpected enabled state: {cmd}.")
                if self._query("OUTP:POL?").upper() != "NORM" or _read_load(self._query("OUTP:LOAD?")) != Termination.HIGH_Z:
                    raise GeneratorControlError("Unexpected polarity/load after ARB selection.")
                self._check_error()
                self._verify_off()
                return state
            except KeyboardInterrupt as exc:
                self._mutation_failure(exc)
                raise
            except Exception as exc:
                raise self._mutation_failure(exc) from exc

    def copy_new(self, name):
        """Explicitly save VOLATILE under a NEW name; never overwrite/delete."""
        with self._lock:
            self._require_control()
            name = arb_name(name)
            self._verify_off()
            before = self.catalog()
            if name in RESERVED or name in before.names or not before.free or not before.volatile:
                raise GeneratorControlError("Copy requires a new name, available slot and VOLATILE waveform.")
            src = self.attributes("VOLATILE")
            self._check_error()
            self._verify_off()
            try:
                self.transport.write(f"DATA:COPY {name}, VOLATILE")
                self._complete()
                after = self.catalog()
                dst = self.attributes(name)
                if (set(after.nonvolatile) != set(before.nonvolatile)|{name}
                    or after.free != before.free-1 or dst.points != src.points
                    or not isclose(dst.peak_to_peak,src.peak_to_peak,abs_tol=1e-6)
                    or not isclose(dst.average,src.average,abs_tol=1e-6)):
                    raise GeneratorControlError("Copied ARB metadata or catalog mismatch.")
                self._check_error()
                self._verify_off()
                return dst
            except KeyboardInterrupt as exc:
                self._mutation_failure(exc)
                raise
            except Exception as exc:
                raise self._mutation_failure(exc) from exc
