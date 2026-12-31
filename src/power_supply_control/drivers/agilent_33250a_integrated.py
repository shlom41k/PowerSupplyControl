"""33250A production-session ARB integration, built on the bench-tested path.

When reading memory, the instrument returns attributes but not source samples.
Only a custom waveform uploaded during this connection can retain its local
preview; matching metadata is not a bit-for-bit readback. Never overwrite a
named nonvolatile waveform. No implicit output enable or reconnect.
"""
from dataclasses import dataclass
from math import isclose

from .agilent_33250a import (
    Agilent33250ADriver, GeneratorControlError, GeneratorProtocolError,
    WAVES, MODE_STATES, _bool, _number, _differences, compile_mode,
    GeneratorMemorySlot,
)
from .agilent_33250a_arb import (
    Agilent33250AArbDriver, ArbCatalog, BUILTINS, RESERVED, arb_name, dac_codes,
)
from ..arbitrary import ArbKind, ArbitraryShape, ArbAttributes
from ..generator import Waveform, Termination, SignalMode, FREQUENCY_LIMITS


@dataclass(frozen=True, slots=True)
class ArbInventory:
    catalog: ArbCatalog
    attributes: tuple[ArbAttributes, ...]

    def attribute(self, name):
        return next((x for x in self.attributes if x.name == name), None)


class ArbRejected(GeneratorControlError):
    """Read-only preflight rejection. The worker can keep the connection."""


def shape_name(shape):
    if shape.kind == ArbKind.CUSTOM:
        return "VOLATILE"
    if shape.kind == ArbKind.STORED:
        return shape.reference.name
    return BUILTINS[shape.kind]


def volatile_shape(settings):
    return settings.waveform == Waveform.ARBITRARY and shape_name(settings.arbitrary) == "VOLATILE"


class Integrated33250ADriver(Agilent33250AArbDriver):
    """Normal generator state operations plus validated ARB and verified deltas."""

    def __init__(self, transport, *, allow_control=False):
        super().__init__(transport, allow_control=allow_control)
        self.inventory = None
        self._uploaded = None  # (local custom shape, verified metadata), session only

    def close(self):
        try:
            super().close()
        finally:
            self.inventory = None
            self._uploaded = None

    def refresh_inventory(self, *, full=True):
        with self._lock:
            cat = self.catalog()
            old = self.inventory
            attrs = []
            for name in cat.names:
                known = old.attribute(name) if old else None
                attrs.append(self.attributes(name) if known is None or
                             (name not in BUILTINS.values() and (full or name == "VOLATILE")) else known)
            self.inventory = ArbInventory(cat, tuple(attrs))
            if self._uploaded and self.inventory.attribute("VOLATILE") != self._uploaded[1]:
                self._uploaded = None
            return self.inventory

    def _remember_attr(self, attr):
        if self.inventory is None or attr.name not in self.inventory.catalog.names:
            self.refresh_inventory(full=False)
        if attr.name not in self.inventory.catalog.names:
            raise GeneratorProtocolError("Selected ARB absent from the current catalog.")
        self.inventory = ArbInventory(self.inventory.catalog, tuple(
            attr if a.name == attr.name else a for a in self.inventory.attributes))
        if attr.name == "VOLATILE" and self._uploaded and attr != self._uploaded[1]:
            self._uploaded = None

    def _read_waveform(self):
        return self._enum("FUNC?", {**WAVES, Waveform.ARBITRARY:"USER"})

    def _read_arbitrary(self, base):
        name = arb_name(self._query("FUNC:USER?").strip('"'))
        builtin = next((k for k,v in BUILTINS.items() if v == name), None)
        if builtin is not None:
            self._builtin_attribute(name)
            return ArbitraryShape(builtin)
        attr = self.attributes(name)
        self._remember_attr(attr)
        # Cache is only a local copy. Do not attach it to a newly selected
        # named reference, or to anything loaded in a previous connection.
        if (name == "VOLATILE" and self._uploaded and attr == self._uploaded[1]
                and base.arbitrary.kind == ArbKind.CUSTOM
                and base.arbitrary == self._uploaded[0]):
            return self._uploaded[0]
        return ArbitraryShape(ArbKind.STORED, reference=attr)

    def _builtin_attribute(self, name):
        # Factory waveforms are read-only. Cache only for this connection.
        known = self.inventory.attribute(name) if self.inventory else None
        if known is not None:
            return known
        attr = self.attributes(name)
        self._remember_attr(attr)
        return attr

    def set_output(self, enabled, **kwargs):
        # The bench driver forbids ON; the regular state-verified driver
        # permits explicit ON, including an ARB readback and SCPI error check.
        return Agilent33250ADriver.set_output(self, enabled, **kwargs)

    def save(self, slot):
        with self._lock:
            self._require_control()
            actual = self.last_state or self.get()
            if volatile_shape(actual.settings):
                raise ArbRejected("VOLATILE samples are not saved in configuration slots. Store ARB under a new name first.")
            Agilent33250ADriver.save(self, slot)
            # Base save has already confirmed this slot is valid.
            return GeneratorMemorySlot(slot, True, self._query(f"MEM:STAT:NAME? {slot}").strip('"'))

    def recall(self, slot, **kwargs):
        return Agilent33250ADriver.recall(self, slot, **kwargs)

    @staticmethod
    def check_span(settings, attr):
        # PTP is normalized to the full DAC range, not volts. Actual voltage
        # setting is Vpp. The offset constraint is separately model-validated.
        maximum = 2*settings.termination.peak_limit*min(1.,attr.peak_to_peak)
        # Firmware reports rounded metadata (e.g. SINC=0.6086956).
        if settings.amplitude_vpp > maximum + 1e-5:
            raise ArbRejected(f"{attr.name}: maximum amplitude about {maximum:.5g} Vpp for the selected load.")

    def _cached_custom(self, shape):
        if self._uploaded is None or self._uploaded[0] != shape:
            return False
        cat = self.catalog()
        if not cat.volatile:
            self._uploaded = None
            return False
        actual = self.attributes("VOLATILE")
        self._remember_attr(actual)
        return self._uploaded is not None and actual == self._uploaded[1]

    def _upload_custom(self, settings, replace_volatile):
        shape = settings.arbitrary
        cat = self.catalog()
        if cat.volatile and not replace_volatile:
            raise ArbRejected("VOLATILE already contains a waveform; explicit overwrite permission required.")
        serial = getattr(self.transport, "settings", None)
        if not callable(getattr(self.transport,"write_arb",None)):
            raise ArbRejected("This connection does not support ARB upload.")
        if serial is not None and serial.baudrate < 9600:
            raise ArbRejected("ARB upload requires at least 9600 baud.")
        binary = serial is None or (serial.framing == "8N1" and not serial.xonxoff)
        self._uploaded = None
        attr = self.upload(shape, binary=binary, replace_volatile=replace_volatile)
        codes = dac_codes(shape)
        expected_avg = sum(codes)/len(codes)/2047
        if not isclose(attr.average, expected_avg, abs_tol=.01):
            raise self._mutation_failure(GeneratorProtocolError(
                f"Uploaded ARB average mismatch: {attr.average:g} vs {expected_avg:g}."))
        self._uploaded = (shape,attr)
        self.refresh_inventory(full=False)
        self._remember_attr(attr)
        return attr

    def _full_commands(self, s, name, attr):
        # Safe transition via a continuous sine with low amplitude, zero
        # offset and known frequency, as established in the bench test.
        commands = [f"{cmd} OFF" for cmd in MODE_STATES] + [
            "OUTP:TRIG OFF", "MARK OFF", "VOLT:UNIT VPP", "VOLT:OFFS 0",
            "OUTP:LOAD " + ("INF" if s.termination == Termination.HIGH_Z else "50"),
            "FUNC SIN", "VOLT " + _number(min(.5,s.amplitude_vpp,2*s.termination.peak_limit*attr.peak_to_peak)), "FREQ 1000",
            "OUTP:SYNC OFF", f"FUNC:USER {name}", "FUNC USER",
        ]
        if s.signal_mode != SignalMode.SWEEP:
            commands.append("FREQ " + _number(s.frequency_hz))
        commands += ["VOLT " + _number(s.amplitude_vpp),
            "VOLT:OFFS " + _number(s.offset_v),
            "OUTP:POL " + ("INV" if s.inverted else "NORM"),
            "OUTP:SYNC " + _bool(s.effective_sync_enabled)]
        commands.extend(compile_mode(s))
        return commands

    @staticmethod
    def _can_delta(old, new):
        if not old or old.output_enabled:
            return False
        s = old.settings
        if (s.signal_mode != SignalMode.CONTINUOUS or new.signal_mode != SignalMode.CONTINUOUS
                or s.waveform != new.waveform or s.termination != new.termination):
            return False
        if new.waveform == Waveform.ARBITRARY and s.arbitrary != new.arbitrary:
            return False
        if new.waveform == Waveform.PULSE and any(getattr(s,k) != getattr(new,k) for k in
                                                  ("frequency_hz","pulse_width_s","edge_time_s")):
            return False  # coupled timing: use the established safe full compiler
        if new.waveform == Waveform.SQUARE and s.frequency_hz != new.frequency_hz and s.duty_percent != new.duty_percent:
            return False  # coupled frequency/duty limits
        return True

    def _delta_commands(self, old, new):
        commands = []
        if new.waveform in FREQUENCY_LIMITS and not isclose(old.frequency_hz,new.frequency_hz,rel_tol=1e-6,abs_tol=1e-12):
            commands.append("FREQ "+_number(new.frequency_hz))
        if new.waveform != Waveform.DC and not isclose(old.amplitude_vpp,new.amplitude_vpp,rel_tol=1e-6,abs_tol=1e-12):
            # Clear a nonzero offset before changing amplitude. Avoid redundant
            # zero writes for the frequent zero-offset case.
            if old.offset_v != 0:
                commands.append("VOLT:OFFS 0")
            commands.append("VOLT "+_number(new.amplitude_vpp))
            if new.offset_v != 0:
                commands.append("VOLT:OFFS "+_number(new.offset_v))
        elif not isclose(old.offset_v,new.offset_v,rel_tol=1e-6,abs_tol=1e-12):
            commands.append("VOLT:OFFS "+_number(new.offset_v))
        if new.waveform == Waveform.SQUARE and old.duty_percent != new.duty_percent:
            commands.append("FUNC:SQU:DCYC "+_number(new.duty_percent))
        if new.waveform == Waveform.RAMP and old.symmetry_percent != new.symmetry_percent:
            commands.append("FUNC:RAMP:SYMM "+_number(new.symmetry_percent))
        if old.inverted != new.inverted:
            commands.append("OUTP:POL "+("INV" if new.inverted else "NORM"))
        if old.effective_sync_enabled != new.effective_sync_enabled:
            commands.append("OUTP:SYNC "+_bool(new.effective_sync_enabled))
        return commands

    def _apply_commands(self, s, commands):
        # Only the command plan uses the last verified snapshot. The output
        # flag, SCPI errors and ALL active settings are always read back live.
        self._verify_off()
        self._check_error()
        try:
            for command in commands:
                self.transport.write(command)
            if commands:
                self._complete()
            observed = self.get(s)
            mismatches = _differences(s, observed.settings)
            if observed.output_enabled or mismatches:
                raise GeneratorControlError("Unverified settings: "+", ".join(mismatches or ["output"]))
            return observed
        except Exception as exc:
            raise self._mutation_failure(exc) from exc

    def apply(self, settings, *, replace_volatile=False):
        if settings.waveform != Waveform.ARBITRARY:
            with self._lock:
                self._require_control()
                s = settings.validate()
                if self._can_delta(self.last_state, s):
                    return self._apply_commands(s, self._delta_commands(self.last_state.settings, s))
                return Agilent33250ADriver.apply(self,s)
        with self._lock:
            self._require_control()
            s = settings.validate()
            if self._state("OUTP?"):
                raise ArbRejected("Switch OUTPUT OFF before applying ARB.")
            shape = s.arbitrary
            name = shape_name(shape)
            if self.inventory is None:
                self.refresh_inventory()
            # Validate against current instrument metadata before any writes.
            uploaded_new = False
            if shape.kind == ArbKind.CUSTOM:
                if self._cached_custom(shape):
                    attr = self._uploaded[1]
                else:
                    # Full-span data has full rated amplitude. Upload returns
                    # actual metadata and does not select or energize output.
                    attr = self._upload_custom(s,replace_volatile)
                    uploaded_new = True
            elif shape.kind == ArbKind.STORED:
                cat = self.catalog()
                if name not in cat.names:
                    raise ArbRejected(f"{name} is no longer in memory. Refresh and choose again.")
                attr = self.attributes(name)
                self._remember_attr(attr)
                if attr != shape.reference:
                    raise ArbRejected(f"{name} attributes changed. Refresh and choose it again.")
            else:
                attr = self._builtin_attribute(name)
            try:
                self.check_span(s,attr)
            except ArbRejected as exc:
                if uploaded_new:
                    raise self._mutation_failure(exc) from exc
                raise
            # No second full pre-read: last verified state is a plan, not
            # an assertion of current hardware state. Always verify after Set.
            old = self.last_state
            if not uploaded_new and self._can_delta(old, s):
                commands = self._delta_commands(old.settings,s)
            else:
                commands = self._full_commands(s,name,attr)
            return self._apply_commands(s, commands)

    def store_volatile(self, name):
        with self._lock:
            self._require_control()
            name = arb_name(name)
            cat = self.catalog()
            if name in RESERVED or name in cat.names or not cat.free or not cat.volatile:
                raise ArbRejected("A new name, free ARB slot and VOLATILE waveform are required. Existing names are never overwritten.")
            if self._state("OUTP?"):
                raise ArbRejected("Switch OUTPUT OFF before storing ARB.")
            old = self.last_state
            actual = self.get()
            if (actual.output_enabled or not volatile_shape(actual.settings) or
                    old is None or _differences(old.settings, actual.settings)):
                raise ArbRejected("Select and verify VOLATILE with Get before copying.")
            result = self.copy_new(name)
            self.refresh_inventory(full=False)
            self._remember_attr(result)
            return result

    def delete_stored(self, name, expected):
        """Delete exactly one explicitly selected nonvolatile user waveform."""
        with self._lock:
            self._require_control()
            try:
                name = arb_name(name)
            except ValueError as exc:
                raise ArbRejected(str(exc)) from exc
            if name in RESERVED or not isinstance(expected, ArbAttributes) or expected.name != name:
                raise ArbRejected("Select a named user waveform from ARB memory.")
            if self._state("OUTP?"):
                raise ArbRejected("Switch OUTPUT OFF before deleting ARB.")
            before = self.catalog()
            if name not in before.nonvolatile:
                raise ArbRejected(f"{name} is no longer stored. Refresh and choose again.")
            current = self.attributes(name)
            self._remember_attr(current)
            if current != expected:
                raise ArbRejected(f"{name} attributes changed. Refresh and confirm again.")
            actual = self.get()
            if (actual.output_enabled or
                    (actual.settings.waveform == Waveform.ARBITRARY and
                     shape_name(actual.settings.arbitrary) == name)):
                raise ArbRejected("Switch OUTPUT OFF and apply another waveform before deleting the active ARB.")
            self._check_error()
            if self._state("OUTP?"):
                raise ArbRejected("Switch OUTPUT OFF before deleting ARB.")
            try:
                # No bulk delete, selection change, recall, reset or retry.
                self.transport.write(f"DATA:DEL {name}")
                self._complete()
                after = self.refresh_inventory(full=False).catalog
                if (set(after.names) != set(before.names) - {name}
                        or set(after.nonvolatile) != set(before.nonvolatile) - {name}
                        or after.free != before.free + 1):
                    raise GeneratorControlError("Unexpected ARB catalog after deletion.")
                observed = self.get()
                if observed.output_enabled or _differences(actual.settings, observed.settings):
                    raise GeneratorControlError("Generator settings changed during ARB deletion.")
                self._check_error()
                self._verify_off()
                return observed
            except Exception as exc:
                raise self._mutation_failure(exc) from exc
