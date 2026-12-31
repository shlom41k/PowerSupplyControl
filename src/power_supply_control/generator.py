"""33250A waveform, Burst, Sweep and Modulation model with isolated, in-memory simulator.

This is not a hardware driver. Limits are a conservative subset of the 33250A
User's Guide (output configuration, pulse waveforms, burst, sweep and modulation); no physical readback.
"""
from dataclasses import dataclass, replace
from enum import Enum
from math import isfinite, ceil, log
from time import monotonic
import numpy as np

from .arbitrary import ArbKind, ArbitraryShape, preview_cycle


class GeneratorValidationError(ValueError):
    """Validation failure with semantic setting names for field-level UI feedback."""
    def __init__(self, message, *setting_names):
        super().__init__(message)
        self.setting_names = setting_names


class Waveform(str, Enum):
    SINE = "Sine"
    SQUARE = "Square"
    RAMP = "Ramp"
    PULSE = "Pulse"
    NOISE = "Noise"
    DC = "DC"
    ARBITRARY = "Arbitrary"


class SignalMode(str, Enum):
    CONTINUOUS = "Continuous"
    BURST = "Burst"
    SWEEP = "Sweep"
    MODULATION = "Modulation"


class ModulationType(str, Enum):
    AM = "AM"
    FM = "FM"
    FSK = "FSK"


class ModulationSource(str, Enum):
    INTERNAL = "Internal"
    EXTERNAL = "External"


class ModulationShape(str, Enum):
    SINE = "Sine"
    SQUARE = "Square"
    RAMP = "Ramp"
    NEGATIVE_RAMP = "Negative ramp"
    TRIANGLE = "Triangle"
    NOISE = "Noise"


def mode_supported(waveform, mode):
    """Waveform-level compatibility, not the validation of all parameters."""
    if mode == SignalMode.CONTINUOUS:
        return isinstance(waveform, Waveform)
    if mode == SignalMode.BURST:
        return waveform in (Waveform.SINE, Waveform.SQUARE, Waveform.RAMP, Waveform.PULSE, Waveform.NOISE, Waveform.ARBITRARY)
    return (mode in (SignalMode.SWEEP, SignalMode.MODULATION)
            and waveform in (Waveform.SINE, Waveform.SQUARE, Waveform.RAMP, Waveform.ARBITRARY))


class SweepSpacing(str, Enum):
    LINEAR = "Linear"
    LOG = "Logarithmic"


class BurstType(str, Enum):
    TRIGGERED = "N Cycle"
    GATED = "Gated"


class TriggerSource(str, Enum):
    INTERNAL = "Internal"
    EXTERNAL = "External"
    BUS = "Bus"


class TriggerEdge(str, Enum):
    RISING = "Rising"
    FALLING = "Falling"


class GatePolarity(str, Enum):
    NORMAL = "Normal"
    INVERTED = "Inverted"


class Termination(str, Enum):
    OHM50 = "50 Ω"
    HIGH_Z = "High Z"

    @property
    def peak_limit(self):
        return 5.0 if self == Termination.OHM50 else 10.0


FREQUENCY_LIMITS = {
    Waveform.SINE: (1e-6, 80e6),
    Waveform.SQUARE: (1e-6, 80e6),
    Waveform.RAMP: (1e-6, 1e6),
    Waveform.PULSE: (5e-4, 50e6),
    Waveform.ARBITRARY: (1e-6, 25e6),
}


@dataclass(frozen=True, slots=True)
class GeneratorSettings:
    waveform: Waveform = Waveform.SQUARE
    frequency_hz: float = 1e6
    amplitude_vpp: float = 3.3
    offset_v: float = 1.65
    termination: Termination = Termination.HIGH_Z
    duty_percent: float = 50.0
    symmetry_percent: float = 50.0
    pulse_width_s: float = 250e-9
    edge_time_s: float = 5e-9
    sync_enabled: bool = True
    inverted: bool = False
    signal_mode: SignalMode = SignalMode.CONTINUOUS
    burst_type: BurstType = BurstType.TRIGGERED
    burst_count: int | None = 3
    burst_period_s: float = 10e-6
    burst_phase_deg: float = 0.
    trigger_source: TriggerSource = TriggerSource.INTERNAL
    trigger_delay_s: float = 0.
    trigger_edge: TriggerEdge = TriggerEdge.RISING
    trigger_out: bool = False
    trigger_out_edge: TriggerEdge = TriggerEdge.RISING
    gate_polarity: GatePolarity = GatePolarity.NORMAL
    sweep_spacing: SweepSpacing = SweepSpacing.LINEAR
    sweep_start_hz: float = 100.
    sweep_stop_hz: float = 1000.
    sweep_time_s: float = 1.
    sweep_marker_enabled: bool = False
    sweep_marker_hz: float = 500.
    modulation_type: ModulationType = ModulationType.AM
    am_source: ModulationSource = ModulationSource.INTERNAL
    am_shape: ModulationShape = ModulationShape.SINE
    am_frequency_hz: float = 100.
    am_depth_percent: float = 100.
    fm_source: ModulationSource = ModulationSource.INTERNAL
    fm_shape: ModulationShape = ModulationShape.SINE
    fm_frequency_hz: float = 10.
    fm_deviation_hz: float = 100.
    fsk_source: ModulationSource = ModulationSource.INTERNAL
    fsk_hop_hz: float = 100.
    fsk_rate_hz: float = 10.
    arbitrary: ArbitraryShape = ArbitraryShape()

    @property
    def mod_source(self):
        return {ModulationType.AM: self.am_source, ModulationType.FM: self.fm_source,
                ModulationType.FSK: self.fsk_source}[self.modulation_type]

    @property
    def mod_rate_hz(self):
        return {ModulationType.AM: self.am_frequency_hz, ModulationType.FM: self.fm_frequency_hz,
                ModulationType.FSK: self.fsk_rate_hz}[self.modulation_type]

    @property
    def mod_shape(self):
        return {ModulationType.AM: self.am_shape, ModulationType.FM: self.fm_shape,
                ModulationType.FSK: ModulationShape.SQUARE}[self.modulation_type]

    @property
    def mod_peak_v(self):
        """Worst-case AC peak, including AM depth (not measured)."""
        if self.waveform == Waveform.DC:
            return 0.
        if self.signal_mode == SignalMode.MODULATION and self.modulation_type == ModulationType.AM:
            # 33250A reduces the unmodulated carrier amplitude by one half in AM.
            return self.amplitude_vpp / 4 * (1 + self.am_depth_percent / 100)
        return self.amplitude_vpp / 2

    @property
    def output_high_v(self):
        return self.offset_v + self.mod_peak_v

    @property
    def output_low_v(self):
        return self.offset_v - self.mod_peak_v

    @property
    def sweep_center_hz(self):
        return (self.sweep_start_hz + self.sweep_stop_hz) / 2

    @property
    def sweep_span_hz(self):
        return self.sweep_stop_hz - self.sweep_start_hz

    @property
    def effective_sync_enabled(self):
        return self.sync_enabled or (self.signal_mode == SignalMode.SWEEP and self.sweep_marker_enabled)

    @property
    def period_s(self):
        return 1 / self.frequency_hz if self.waveform in FREQUENCY_LIMITS and self.frequency_hz > 0 else None

    @property
    def high_v(self):
        return self.offset_v + (0 if self.waveform == Waveform.DC else self.amplitude_vpp / 2)

    @property
    def low_v(self):
        return self.offset_v - (0 if self.waveform == Waveform.DC else self.amplitude_vpp / 2)

    @property
    def burst_duration_s(self):
        if (self.signal_mode != SignalMode.BURST or self.burst_type != BurstType.TRIGGERED
                or self.burst_count is None or self.period_s is None):
            return None
        return self.burst_count * self.period_s

    def with_levels(self, high_v, low_v):
        if high_v < low_v:
            raise GeneratorValidationError("High level must not be below low level.", "high_v", "low_v")
        return replace(self, amplitude_vpp=high_v - low_v, offset_v=(high_v + low_v) / 2)

    def validate(self):
        if not isinstance(self.arbitrary, ArbitraryShape):
            raise GeneratorValidationError("Invalid arbitrary shape.", "arbitrary")
        if not isinstance(self.waveform, Waveform) or not isinstance(self.termination, Termination):
            raise GeneratorValidationError("Unknown waveform or termination.", "waveform", "termination")
        numeric = ("frequency_hz", "amplitude_vpp", "offset_v", "duty_percent",
                   "symmetry_percent", "pulse_width_s", "edge_time_s")
        nonfinite = [name for name in numeric if not isfinite(getattr(self, name))]
        if nonfinite:
            raise GeneratorValidationError("Enter finite numeric values.", *nonfinite)
        if self.frequency_hz <= 0:
            raise GeneratorValidationError("Frequency must be positive.", "frequency_hz")
        if not isinstance(self.signal_mode, SignalMode):
            raise GeneratorValidationError("Unknown signal mode.", "signal_mode")
        if not mode_supported(self.waveform, self.signal_mode):
            raise GeneratorValidationError(f"{self.signal_mode.value} is not available for {self.waveform.value}.", "waveform", "signal_mode")
        if self.waveform in FREQUENCY_LIMITS and self.signal_mode != SignalMode.SWEEP:
            low, high = FREQUENCY_LIMITS[self.waveform]
            if not low <= self.frequency_hz <= high:
                raise GeneratorValidationError(f"Frequency must be {low:g}–{high:g} Hz for {self.waveform.value}.", "frequency_hz")
        if self.signal_mode == SignalMode.SWEEP:
            self._validate_sweep()
        elif self.signal_mode == SignalMode.MODULATION:
            self._validate_modulation()
        limit = self.termination.peak_limit
        if self.waveform != Waveform.DC:
            # Conservative rated amplitude floor, not every firmware-specific minimum.
            floor = 0.01 if self.termination == Termination.OHM50 else 0.02
            if self.amplitude_vpp < floor:
                raise GeneratorValidationError(f"Amplitude must be at least {floor:g} Vpp for this demo load.", "amplitude_vpp")
        if max(abs(self.high_v), abs(self.low_v)) > limit + 1e-10:
            raise GeneratorValidationError(f"High / low levels must stay within ±{limit:g} V for selected load.", "amplitude_vpp", "offset_v")
        if self.signal_mode == SignalMode.MODULATION and self.modulation_type == ModulationType.AM:
            if max(abs(self.output_high_v), abs(self.output_low_v)) > limit + 1e-10:
                raise GeneratorValidationError("AM peaks exceed the selected load's voltage limit.",
                                               "am_depth_percent", "amplitude_vpp", "offset_v")
        if self.waveform == Waveform.SQUARE:
            # Conservative duty limits apply throughout the modulation/sweep.
            frequency = (max(self.sweep_start_hz, self.sweep_stop_hz)
                         if self.signal_mode == SignalMode.SWEEP else self.frequency_hz)
            if self.signal_mode == SignalMode.MODULATION:
                if self.modulation_type == ModulationType.FM:
                    frequency += self.fm_deviation_hz
                elif self.modulation_type == ModulationType.FSK:
                    frequency = max(frequency, self.fsk_hop_hz)
            low = 50 if frequency > 50e6 else 40 if frequency >= 25e6 else 20
            if not low <= self.duty_percent <= 100 - low:
                names = ("duty_percent", "sweep_start_hz", "sweep_stop_hz") if self.signal_mode == SignalMode.SWEEP else ("duty_percent",)
                if self.signal_mode == SignalMode.MODULATION and self.modulation_type == ModulationType.FM:
                    names += ("frequency_hz", "fm_deviation_hz")
                elif self.signal_mode == SignalMode.MODULATION and self.modulation_type == ModulationType.FSK:
                    names += ("frequency_hz", "fsk_hop_hz")
                raise GeneratorValidationError(f"Duty cycle must be {low:g}–{100-low:g}% at this frequency.", *names)
        if self.waveform == Waveform.RAMP and not 0 <= self.symmetry_percent <= 100:
            raise GeneratorValidationError("Symmetry must be 0–100%.", "symmetry_percent")
        if self.waveform == Waveform.PULSE:
            period = self.period_s
            min_width = 10e-6 if period > 200 else 1e-6 if period > 20 else 8e-9
            if not min_width <= self.pulse_width_s <= 2000:
                raise GeneratorValidationError(f"Pulse width must be at least {min_width:g} s and at most 2000 s.", "pulse_width_s")
            if not 5e-9 <= self.edge_time_s <= 1e-3:
                raise GeneratorValidationError("Edge time must be 5 ns–1 ms.", "edge_time_s")
            if not self.pulse_width_s > 1.6 * self.edge_time_s:
                raise GeneratorValidationError("Pulse width must exceed 1.6 × edge time.", "pulse_width_s", "edge_time_s")
            if not period > self.pulse_width_s + 1.6 * self.edge_time_s:
                raise GeneratorValidationError("Period must exceed pulse width + 1.6 × edge time.", "frequency_hz", "pulse_width_s", "edge_time_s")
        if self.signal_mode == SignalMode.BURST:
            self._validate_burst()
        return self

    def _validate_burst(self):
        if not isinstance(self.burst_type, BurstType):
            raise GeneratorValidationError("Unknown burst mode.", "burst_type")
        if self.waveform == Waveform.DC or (self.waveform == Waveform.NOISE and self.burst_type != BurstType.GATED):
            raise GeneratorValidationError("DC does not support Burst; Noise requires Gated mode.", "waveform", "burst_type")
        if self.waveform not in (Waveform.PULSE, Waveform.NOISE):
            if not isfinite(self.burst_phase_deg) or not -360 <= self.burst_phase_deg <= 360:
                raise GeneratorValidationError("Start phase must be −360 to +360°.", "burst_phase_deg")
        if self.burst_type == BurstType.GATED:
            if not isinstance(self.gate_polarity, GatePolarity):
                raise GeneratorValidationError("Invalid gate polarity.", "gate_polarity")
            if self.trigger_out:
                raise GeneratorValidationError("Trigger Out unavailable in Gated mode.", "trigger_out", "burst_type")
            return
        if not isinstance(self.trigger_source, TriggerSource):
            raise GeneratorValidationError("Invalid trigger source.", "trigger_source")
        if not isfinite(self.trigger_delay_s) or not 0 <= self.trigger_delay_s <= 85:
            raise GeneratorValidationError("Trigger delay must be 0–85 s.", "trigger_delay_s")
        if self.trigger_source == TriggerSource.EXTERNAL:
            if not isinstance(self.trigger_edge, TriggerEdge):
                raise GeneratorValidationError("Invalid trigger slope.", "trigger_edge")
            if self.trigger_out:
                raise GeneratorValidationError("Trigger Out unavailable with External source.", "trigger_out", "trigger_source")
        elif self.trigger_out and not isinstance(self.trigger_out_edge, TriggerEdge):
            raise GeneratorValidationError("Invalid Trigger Out slope.", "trigger_out_edge")
        count = self.burst_count
        if count is not None and (type(count) is not int or not 1 <= count <= 1_000_000):
            raise GeneratorValidationError("Burst count must be 1–1,000,000 or Infinite.", "burst_count")
        if (count is not None and self.waveform in (Waveform.SINE, Waveform.SQUARE)
                and self.frequency_hz > 25e6):
            raise GeneratorValidationError("Above 25 MHz, Sine/Square require Infinite burst count.",
                                           "burst_count", "frequency_hz")
        if self.trigger_source == TriggerSource.INTERNAL:
            if self.frequency_hz < .002:
                raise GeneratorValidationError("Internal Burst requires frequency ≥ 2 mHz.", "frequency_hz", "trigger_source")
            if count is not None:
                if not isfinite(self.burst_period_s) or not 1e-6 <= self.burst_period_s <= 500:
                    raise GeneratorValidationError("Burst period must be 1 µs–500 s.", "burst_period_s")
                minimum = self.burst_duration_s + 200e-9
                if self.burst_period_s <= minimum:
                    raise GeneratorValidationError(f"Burst period must exceed {minimum:.9g} s (N/f + 200 ns).",
                                                   "burst_period_s", "burst_count", "frequency_hz")

    def _validate_sweep(self):
        if self.waveform not in (Waveform.SINE, Waveform.SQUARE, Waveform.RAMP, Waveform.ARBITRARY):
            raise GeneratorValidationError("Sweep requires Sine, Square, Ramp or Arbitrary.", "waveform", "signal_mode")
        if not isinstance(self.sweep_spacing, SweepSpacing):
            raise GeneratorValidationError("Unknown sweep spacing.", "sweep_spacing")
        low, high = FREQUENCY_LIMITS[self.waveform]
        if self.waveform == Waveform.ARBITRARY:
            low = max(low, 100e-6)
        for field in ("sweep_start_hz", "sweep_stop_hz"):
            value = getattr(self, field)
            if not isfinite(value) or not low <= value <= high:
                raise GeneratorValidationError(f"Sweep endpoints must be {low:g}–{high:g} Hz for {self.waveform.value}.", field)
        if not isfinite(self.sweep_time_s) or not .001 <= self.sweep_time_s <= 500.:
            raise GeneratorValidationError("Sweep time must be 1 ms–500 s.", "sweep_time_s")
        if self.sweep_marker_enabled:
            if not isfinite(self.sweep_marker_hz) or not min(self.sweep_start_hz, self.sweep_stop_hz) <= self.sweep_marker_hz <= max(self.sweep_start_hz, self.sweep_stop_hz):
                raise GeneratorValidationError("Marker frequency must be between the sweep endpoints.", "sweep_marker_hz")
        if not isinstance(self.trigger_source, TriggerSource):
            raise GeneratorValidationError("Invalid trigger source.", "trigger_source")
        if self.trigger_source == TriggerSource.EXTERNAL:
            if not isinstance(self.trigger_edge, TriggerEdge):
                raise GeneratorValidationError("Invalid trigger slope.", "trigger_edge")
            if self.trigger_out:
                raise GeneratorValidationError("Trigger Out unavailable with External source.", "trigger_out", "trigger_source")
        elif self.trigger_out and not isinstance(self.trigger_out_edge, TriggerEdge):
            raise GeneratorValidationError("Invalid Trigger Out slope.", "trigger_out_edge")

    def _validate_modulation(self):
        kind = self.modulation_type
        if not isinstance(kind, ModulationType):
            raise GeneratorValidationError("Unknown modulation type.", "modulation_type")
        prefix = kind.value.lower()
        source = self.mod_source
        if not isinstance(source, ModulationSource):
            raise GeneratorValidationError("Unknown modulation source.", prefix + "_source")
        if source == ModulationSource.INTERNAL:
            if kind != ModulationType.FSK and not isinstance(self.mod_shape, ModulationShape):
                raise GeneratorValidationError("Unknown modulation waveform.", prefix + "_shape")
            maximum = 100e3 if kind == ModulationType.FSK else 20e3
            if not isfinite(self.mod_rate_hz) or not .002 <= self.mod_rate_hz <= maximum:
                raise GeneratorValidationError(f"Internal rate must be 2 mHz–{maximum/1000:g} kHz.",
                                               "fsk_rate_hz" if kind == ModulationType.FSK else prefix + "_frequency_hz")
        if kind == ModulationType.AM:
            if not isfinite(self.am_depth_percent) or not 0 <= self.am_depth_percent <= 120:
                raise GeneratorValidationError("AM depth must be 0–120%.", "am_depth_percent")
        elif kind == ModulationType.FM:
            maximum = FREQUENCY_LIMITS[self.waveform][1]
            ceiling = min(550e3 if self.waveform == Waveform.RAMP else 40.05e6,
                          self.frequency_hz, maximum + 100e3 - self.frequency_hz)
            if not isfinite(self.fm_deviation_hz) or not 5 <= self.fm_deviation_hz <= ceiling:
                raise GeneratorValidationError(f"FM deviation must be 5 Hz–{ceiling:g} Hz at this carrier.",
                                               "fm_deviation_hz", "frequency_hz")
        else:
            low, high = FREQUENCY_LIMITS[self.waveform]
            if not isfinite(self.fsk_hop_hz) or not low <= self.fsk_hop_hz <= high:
                raise GeneratorValidationError(f"Hop frequency must be {low:g}–{high:g} Hz.",
                                               "fsk_hop_hz")



class GeneratorSimulator:
    """Independent simulated device, without a serial transport or PSU session."""
    def __init__(self, clock=monotonic):
        self._clock = clock
        self._burst_epoch = None
        self._trigger_at = None
        self._gate_at = None
        self._gate_stop = None
        self._mod_input = 0.
        self.settings = GeneratorSettings().validate()
        self.connected = False
        self.output_enabled = False
        self.slots = {n: None for n in range(1, 5)}
        self.slots[1] = self.settings
        self.slots[2] = replace(self.settings, waveform=Waveform.SINE,
                                frequency_hz=1000, amplitude_vpp=2, offset_v=0)

    def connect(self):
        self.connected = True
        self.output_enabled = False
        self._reset_burst()
        return self.settings

    def disconnect(self):
        self.output_enabled = False
        self.connected = False
        self._reset_burst()

    def _reset_burst(self):
        self._burst_epoch = self._clock() if self.output_enabled else None
        self._trigger_at = self._gate_at = self._gate_stop = None
        self._mod_input = 0.

    @property
    def gate_active(self):
        return self._gate_at is not None and self._gate_stop is None

    def burst_status(self):
        """Logical simulator state based on monotonic time; not device readback."""
        s = self.settings
        if not self.connected or not self.output_enabled:
            return "OFF"
        if s.signal_mode != SignalMode.BURST:
            return "CONT."
        now = self._clock()
        if s.burst_type == BurstType.GATED:
            if self._gate_at is None or (self._gate_stop is not None and now >= self._gate_stop):
                return "WAIT GATE"
            return "BURST ACTIVE" if self._gate_stop is None else "FINISH CYCLE"
        if s.trigger_source == TriggerSource.INTERNAL:
            elapsed = now - self._burst_epoch - s.trigger_delay_s
            if elapsed < 0:
                return "DELAY"
            if s.burst_count is None:
                return "BURST ACTIVE"
            return "BURST ACTIVE" if elapsed % s.burst_period_s < s.burst_duration_s else "INTERVAL"
        if self._trigger_at is None:
            return "WAIT TRIGGER"
        elapsed = now - self._trigger_at - s.trigger_delay_s
        if elapsed < 0:
            return "DELAY"
        return "BURST ACTIVE" if s.burst_count is None or elapsed < s.burst_duration_s else "WAIT TRIGGER"

    def trigger(self, source):
        """Simulated Bus/External event; reject additional triggers while busy."""
        self._require_connected()
        s = self.settings
        triggerable = (s.signal_mode == SignalMode.SWEEP or
                       (s.signal_mode == SignalMode.BURST and s.burst_type == BurstType.TRIGGERED))
        if (not self.output_enabled or not triggerable
                or s.trigger_source != source or source == TriggerSource.INTERNAL):
            raise RuntimeError("This trigger is not available for the applied output settings.")
        status = self.sweep_status() if s.signal_mode == SignalMode.SWEEP else self.burst_status()
        if status != "WAIT TRIGGER":
            return False
        self._trigger_at = self._clock()
        return True

    def sweep_status(self):
        """Logical state; external/Bus triggers are ignored during sweep/rearm."""
        s = self.settings
        if not self.connected or not self.output_enabled:
            return "OFF"
        if s.signal_mode != SignalMode.SWEEP:
            return "CONT."
        if s.trigger_source == TriggerSource.INTERNAL:
            return "SWEEP ACTIVE"
        if self._trigger_at is None:
            return "WAIT TRIGGER"
        elapsed = self._clock() - self._trigger_at
        if elapsed < s.sweep_time_s:
            return "SWEEP ACTIVE"
        # Conservative 1 ms rearm interval from the trigger-period requirement.
        if elapsed < s.sweep_time_s + .001:
            return "REARM"
        return "WAIT TRIGGER"

    def sweep_position_s(self):
        """Nominal simulator time within the sweep, zero when waiting."""
        s = self.settings
        if not self.connected or not self.output_enabled or s.signal_mode != SignalMode.SWEEP:
            return None
        if s.trigger_source == TriggerSource.INTERNAL:
            return max(0., self._clock() - self._burst_epoch) % s.sweep_time_s
        if self._trigger_at is not None and self.sweep_status() == "SWEEP ACTIVE":
            return max(0., self._clock() - self._trigger_at)
        return 0.

    def sweep_frequency_hz(self):
        position = self.sweep_position_s()
        return None if position is None else float(sweep_frequency(self.settings, position))

    @property
    def modulation_input(self):
        return self._mod_input

    def modulation_status(self):
        if not self.connected or not self.output_enabled:
            return "OFF"
        if self.settings.signal_mode != SignalMode.MODULATION:
            return "CONT."
        return self.settings.modulation_type.value + (" EXT" if self.settings.mod_source == ModulationSource.EXTERNAL else " ACTIVE")

    def set_modulation_input(self, value):
        """Hold a simulated external voltage (AM/FM) or logic state (FSK)."""
        self._require_connected()
        s = self.settings
        if not self.output_enabled or s.signal_mode != SignalMode.MODULATION or s.mod_source != ModulationSource.EXTERNAL:
            raise RuntimeError("External modulation is not active.")
        self._mod_input = _validate_mod_input(s, value)

    def set_gate(self, active):
        self._require_connected()
        s = self.settings
        if not self.output_enabled or s.signal_mode != SignalMode.BURST or s.burst_type != BurstType.GATED:
            raise RuntimeError("Gated burst output is not enabled.")
        now = self._clock()
        if active:
            if self._gate_at is None or (self._gate_stop is not None and now >= self._gate_stop):
                self._gate_at = now
            self._gate_stop = None
        elif self.gate_active:
            if s.period_s is None:
                self._gate_stop = now
            else:
                cycles = ceil(max(0., now - self._gate_at) / s.period_s)
                self._gate_stop = self._gate_at + cycles * s.period_s

    def _require_connected(self):
        if not self.connected:
            raise RuntimeError("Generator simulator is disconnected.")

    def get(self):
        self._require_connected()
        return self.settings

    def apply(self, settings):
        self._require_connected()
        validated = settings.validate()
        if self.output_enabled and (validated.waveform == Waveform.ARBITRARY or
                                    self.settings.waveform == Waveform.ARBITRARY):
            raise RuntimeError("Switch OUTPUT OFF before applying an ARB setting.")
        if validated != self.settings:
            self.settings = validated
            self._reset_burst()
        return self.settings

    def set_output(self, enabled):
        self._require_connected()
        self.settings.validate()
        enabled = bool(enabled)
        if enabled != self.output_enabled:
            self.output_enabled = enabled
            self._reset_burst()

    def save(self, slot):
        self._require_connected()
        if self.output_enabled:
            raise RuntimeError("Switch OUTPUT OFF before saving.")
        if slot not in self.slots:
            raise ValueError("Invalid memory slot.")
        self.slots[slot] = self.settings

    def recall(self, slot):
        self._require_connected()
        if self.output_enabled:
            raise RuntimeError("Switch OUTPUT OFF before recalling.")
        if slot not in self.slots or self.slots[slot] is None:
            raise ValueError("The selected slot is empty.")
        self.settings = self.slots[slot]
        self._reset_burst()
        return self.settings


@dataclass(frozen=True)
class WaveformPreview:
    time_s: np.ndarray
    voltage_v: np.ndarray
    illustrative: bool = False


def arbitrary_levels(shape, phase):
    """Periodic interpolation of known samples; no fabricated stored carrier."""
    if shape.kind == ArbKind.STORED:
        return np.full_like(phase, np.nan, dtype=float)
    samples = np.asarray(shape.samples, dtype=float)
    return np.interp(phase, np.arange(len(samples))/len(samples), samples, period=1.)


def waveform_preview(settings, cycles=3, *, phase_cycles=0.0):
    """Nominal setpoint preview, never a sampled or measured output trace.

    Square and pulse transitions use explicit vertices; long periods or narrow
    duty cycles do not require excessive sample counts. Pulse edge ramps are
    an illustrative linear 10%-90% approximation, not actual analog fidelity.
    Optional phase_cycles translates the waveform visually without changing the
    time window or physical setpoints. For noise it shifts the sample window.
    """
    s = settings.validate()
    if not isinstance(cycles, int) or not 1 <= cycles <= 20:
        raise ValueError("Preview cycles must be 1–20.")
    if not isfinite(phase_cycles):
        raise ValueError("Preview phase must be finite.")
    shift = phase_cycles % 1.0
    w = s.waveform
    period = s.period_s
    if w == Waveform.DC:
        t = np.array([0., .001])
        return WaveformPreview(t, np.full_like(t, s.offset_v), True)
    if w == Waveform.NOISE:
        rng = np.random.default_rng(33250)
        t = np.linspace(0, .001, 1200)
        levels = np.clip(rng.normal(0, .32, len(t)), -1, 1)
        if shift:
            levels = np.roll(levels, -int(shift * len(levels)))
    elif w == Waveform.ARBITRARY:
        if s.arbitrary.kind == ArbKind.STORED:
            return WaveformPreview(np.array([]), np.array([]), True)
        phase, level = preview_cycle(s.arbitrary, shift)
        t = np.concatenate([(phase[:-1] + i)*period for i in range(cycles)] +
                           [np.array([cycles*period])])
        levels = np.concatenate([np.tile(level[:-1],cycles),level[-1:]])
    elif w in (Waveform.SQUARE, Waveform.RAMP, Waveform.PULSE):
        if w == Waveform.SQUARE:
            d = s.duty_percent / 100
            phase, level = [0, d, d, 1, 1], [1, 1, -1, -1, 1]
        elif w == Waveform.RAMP:
            d = s.symmetry_percent / 100
            phase, level = [0, d, 1, 1], [-1, 1, -1, -1]
            if d == 0:
                phase, level = [0, 0, 1], [-1, 1, -1]
            elif d == 1:
                phase, level = [0, 1, 1], [-1, 1, -1]
        else:
            d = s.pulse_width_s / period
            # Shift the rising edge into the window. Width measured between
            # the 50% points; a full linear edge is 1.25 × 10–90% edge time.
            edge = 1.25 * s.edge_time_s / period
            phase, level = [0, edge, d, d+edge, 1], [-1, 1, 1, -1, -1]
        repeats = cycles + int(bool(shift))
        t = np.concatenate([(np.array(phase) + n) * period for n in range(repeats)])
        levels = np.tile(level, repeats)
        if shift:
            # Translate the analytic vertices, retaining sharp transitions even
            # for very narrow pulses. Interpolate the two cropped boundaries.
            start, end = shift * period, (cycles + shift) * period
            visible = (t > start) & (t < end)
            boundary = np.interp([start, end], t, levels)
            levels = np.concatenate(([boundary[0]], levels[visible], [boundary[1]]))
            t = np.concatenate(([0.], t[visible] - start, [cycles * period]))
    else:
        t = np.linspace(0, cycles * period, cycles * 400 + 1)
        levels = np.sin(2 * np.pi * (t / period + shift))
    if s.inverted:
        levels = -levels
    return WaveformPreview(t, s.offset_v + s.amplitude_vpp / 2 * levels,
                           w in (Waveform.NOISE, Waveform.PULSE, Waveform.ARBITRARY))


@dataclass(frozen=True)
class BurstPreview:
    time_s: np.ndarray
    voltage_v: np.ndarray
    packets: tuple[tuple[float, float], ...]
    idle_v: float
    note: str
    truncated: bool = False


def burst_preview(settings):
    """Show packet timing to scale with bounded sample count.

    A NaN gap marks omitted middle cycles in large packets. Gated and infinite
    modes have no predetermined stop time; their finite visible windows are
    labeled illustrative. Pulse/noise phase is intentionally ignored.
    """
    s = settings.validate()
    if s.signal_mode != SignalMode.BURST:
        raise ValueError("Burst mode required.")
    if s.waveform == Waveform.ARBITRARY and s.arbitrary.kind == ArbKind.STORED:
        return BurstPreview(np.array([]), np.array([]), (), float("nan"), "Stored waveform samples unavailable")
    phase = 0.0 if s.waveform in (Waveform.PULSE, Waveform.NOISE) else s.burst_phase_deg / 360
    if s.waveform == Waveform.RAMP:
        # Manual defines 0° at the rising offset crossing, unlike the
        # continuous preview whose origin is at the ramp minimum.
        phase += s.symmetry_percent / 200
    if s.waveform == Waveform.NOISE:
        idle = s.offset_v
    else:
        idle = float(waveform_preview(s, 1, phase_cycles=phase).voltage_v[0])
    if s.burst_type == BurstType.GATED:
        segment = waveform_preview(s, 3, phase_cycles=phase)
        dur = segment.time_s[-1]
        start, end = dur / 3, dur * 4/3
        t = np.concatenate(([0., start], segment.time_s + start, [end, end + start]))
        v = np.concatenate(([idle, idle], segment.voltage_v, [idle, idle]))
        return BurstPreview(np.maximum.accumulate(t), v, ((start, end),), idle, "Illustrative gate window; duration set by gate")
    delay = s.trigger_delay_s
    if s.burst_count is None:
        segment = waveform_preview(s, 3, phase_cycles=phase)
        end = delay + segment.time_s[-1]
        t = np.concatenate(([0., delay], segment.time_s + delay))
        v = np.concatenate(([idle, idle], segment.voltage_v))
        return BurstPreview(t, v, ((delay, end),), idle, "Infinite · first 3 cycles shown")
    count = s.burst_count
    duration = s.burst_duration_s
    truncated = count > 20
    heads = waveform_preview(s, min(count, 20 if not truncated else 10), phase_cycles=phase)
    if truncated:
        tail = waveform_preview(s, 10, phase_cycles=phase)
        tail_start = duration - tail.time_s[-1]
        wave_t = np.concatenate((heads.time_s, [heads.time_s[-1], tail_start], tail.time_s + tail_start))
        wave_v = np.concatenate((heads.voltage_v, [np.nan, np.nan], tail.voltage_v))
    else:
        wave_t, wave_v = heads.time_s, heads.voltage_v
    starts = [delay]
    if s.trigger_source == TriggerSource.INTERNAL:
        starts.append(delay + s.burst_period_s)
        end = delay + 2 * s.burst_period_s
    else:
        end = delay + duration + max(s.period_s, duration/3)
    t, v = [np.array([0.])], [np.array([idle])]
    for start in starts:
        t.append(np.concatenate(([start], wave_t + start, [start + duration])))
        v.append(np.concatenate(([idle], wave_v, [idle])))
    t.append(np.array([end]))
    v.append(np.array([idle]))
    # Avoid tiny rounding reversals at concatenated segment boundaries.
    timeline = np.maximum.accumulate(np.concatenate(t))
    return BurstPreview(timeline, np.concatenate(v), tuple((x, x + duration) for x in starts),
                        idle, f"{count:,} cycles" + (" · middle cycles omitted" if truncated else ""), truncated)


@dataclass(frozen=True)
class SweepPreview:
    time_s: np.ndarray
    frequency_hz: np.ndarray
    waveform_time_s: np.ndarray
    voltage_v: np.ndarray
    marker_time_s: float | None
    cycles: float
    truncated: bool


def sweep_frequency(settings, time_s):
    """Nominal continuous interpolation, rather than firmware's discrete DDS steps."""
    s = settings
    x = np.clip(np.asarray(time_s, dtype=float) / s.sweep_time_s, 0., 1.)
    a, b = s.sweep_start_hz, s.sweep_stop_hz
    if s.sweep_spacing == SweepSpacing.LINEAR:
        # Convex combination avoids loss of the small endpoint on down-sweeps.
        return a * (1 - x) + b * x
    return np.exp(np.log(a) * (1 - x) + np.log(b) * x)


def _sweep_cycles(a, b, duration, spacing):
    if spacing == SweepSpacing.LINEAR:
        return (a + b) / 2 * duration
    k = log(b / a)
    if abs(k) < 1e-10:
        return a * duration
    return (b - a) / k * duration


def _time_from_cycles(cycles, a, b, duration, spacing):
    """Inverse phase integral. Used on at most half the sweep from either end."""
    if spacing == SweepSpacing.LINEAR:
        k = (b - a) / duration
        return 2 * cycles / (a + np.sqrt(np.maximum(0., a*a + 2*k*cycles)))
    k = log(b / a) / duration
    if abs(k * duration) < 1e-10:
        return cycles / a
    return np.log1p(cycles * k / a) / k


def sweep_preview(settings):
    """Single-pass frequency and voltage previews, with bounded phase sampling.

    For more than 1000 cycles, only the first and last eight cycles are sampled;
    the omitted middle is a NaN gap rather than an aliased waveform. Both
    views use the actual nominal time axis. This is not hardware readback.
    """
    s = settings.validate()
    if s.signal_mode != SignalMode.SWEEP:
        raise ValueError("Sweep mode required.")
    a, b, duration = s.sweep_start_hz, s.sweep_stop_hz, s.sweep_time_s
    time = np.linspace(0., duration, 513)
    frequency = sweep_frequency(s, time)
    frequency[0], frequency[-1] = a, b
    marker = None
    if s.sweep_marker_enabled:
        if a == b:
            marker = 0.
        elif s.sweep_spacing == SweepSpacing.LINEAR:
            marker = duration * (s.sweep_marker_hz - a) / (b - a)
        else:
            marker = duration * (log(s.sweep_marker_hz / a) / log(b / a))
        marker = min(duration, max(0., marker))
    cycles = _sweep_cycles(a, b, duration, s.sweep_spacing)
    truncated = cycles > 1000
    if truncated:
        head = np.linspace(0., 8., 8*48+1)
        tail = np.linspace(8., 0., 8*48+1)
        head_time = _time_from_cycles(head, a, b, duration, s.sweep_spacing)
        tail_time = duration - _time_from_cycles(tail, b, a, duration, s.sweep_spacing)
        t = np.concatenate((head_time, [head_time[-1], tail_time[0]], tail_time))
        phase = np.concatenate((head, [np.nan, np.nan], cycles-tail))
    else:
        phase = np.linspace(0., cycles, max(201, int(ceil(cycles * 48))+1))
        t = np.empty_like(phase)
        first = phase <= cycles/2
        t[first] = _time_from_cycles(phase[first], a, b, duration, s.sweep_spacing)
        t[~first] = duration - _time_from_cycles(cycles-phase[~first], b, a, duration, s.sweep_spacing)
    t[0], t[-1] = 0., duration
    t = np.maximum.accumulate(np.clip(t, 0., duration))
    frac = np.mod(phase, 1.)
    if s.waveform == Waveform.SINE:
        voltage = np.sin(2*np.pi*frac)
    elif s.waveform == Waveform.SQUARE:
        voltage = np.where(frac < s.duty_percent/100, 1., -1.)
    elif s.waveform == Waveform.ARBITRARY:
        voltage = arbitrary_levels(s.arbitrary, frac)
    else:
        symmetry = s.symmetry_percent/100
        if symmetry == 0.:
            voltage = 1.-2.*frac
        elif symmetry == 1.:
            voltage = -1.+2.*frac
        else:
            voltage = np.where(frac < symmetry, -1.+2.*frac/symmetry,
                               1.-2.*(frac-symmetry)/(1.-symmetry))
    voltage[np.isnan(phase)] = np.nan
    if s.inverted:
        voltage = -voltage
    voltage = s.offset_v + s.amplitude_vpp/2*voltage
    return SweepPreview(time, frequency, t, voltage, marker, cycles, truncated)


def _validate_mod_input(settings, value):
    value = float(value)
    if not isfinite(value):
        raise ValueError("Simulated input must be finite.")
    if settings.modulation_type == ModulationType.FSK:
        if value not in (0., 1.):
            raise ValueError("Simulated FSK input must be LOW (0) or HIGH (1).")
    elif not -5 <= value <= 5:
        raise ValueError("Simulated AM/FM input must be within ±5 V.")
    return value


@dataclass(frozen=True)
class ModulationPreview:
    time_s: np.ndarray
    modulator: np.ndarray
    frequency_hz: np.ndarray
    upper_v: np.ndarray
    lower_v: np.ndarray
    waveform_time_s: np.ndarray
    voltage_v: np.ndarray
    short_window: bool
    illustrative: bool


# Deterministic periodic illustrative noise, not an instrument noise spectrum.
_rng = np.random.default_rng(33250)
_NOISE = np.clip(_rng.normal(0, .45, 128), -1., 1.)
_NOISE -= _NOISE.mean()
_NOISE /= max(1., np.max(np.abs(_NOISE)))
_NOISE_INTEGRAL = np.concatenate(([0.], np.cumsum(_NOISE)/len(_NOISE)))


def _mod_value_integral(shape, cycles):
    """Normalized modulator and integral in units of modulation periods."""
    x = np.mod(cycles, 1.)
    if shape == ModulationShape.SINE:
        return np.sin(2*np.pi*x), (1-np.cos(2*np.pi*x))/(2*np.pi)
    if shape == ModulationShape.SQUARE:
        return np.where(x < .5, 1., -1.), np.minimum(x, 1-x)
    if shape == ModulationShape.RAMP:
        return 2*x-1, x*x-x
    if shape == ModulationShape.NEGATIVE_RAMP:
        return 1-2*x, x-x*x
    if shape == ModulationShape.TRIANGLE:
        return (np.where(x < .5, 4*x-1, 3-4*x),
                np.where(x < .5, 2*x*x-x, -2*x*x+3*x-1))
    n = len(_NOISE)
    index = np.minimum((x*n).astype(int), n-1)
    return _NOISE[index], _NOISE_INTEGRAL[index] + _NOISE[index]*(x-index/n)


def _modulation_at(s, t, external_input):
    """Return normalized signal, instantaneous frequency, phase in cycles, gain."""
    kind = s.modulation_type
    external = s.mod_source == ModulationSource.EXTERNAL
    if external:
        value = external_input if kind == ModulationType.FSK else external_input/5
        m = np.full_like(t, value)
        integral = m*t
    elif kind == ModulationType.FSK:
        cycles = t*s.fsk_rate_hz
        frac = np.mod(cycles, 1.)
        m = (frac >= .5).astype(float)  # LOW = carrier, HIGH = hop
        integral = (.5*np.floor(cycles) + np.maximum(frac-.5, 0.))/s.fsk_rate_hz
    else:
        m, integral = _mod_value_integral(s.mod_shape, t*s.mod_rate_hz)
        integral = integral/s.mod_rate_hz
    if kind == ModulationType.FM:
        f = s.frequency_hz + s.fm_deviation_hz*m
        phase = f*t if external else s.frequency_hz*t + s.fm_deviation_hz*integral
    elif kind == ModulationType.FSK:
        delta = s.fsk_hop_hz-s.frequency_hz
        f = s.frequency_hz + delta*m
        phase = f*t if external else s.frequency_hz*t + delta*integral
    else:
        f = np.full_like(t, s.frequency_hz)
        phase = s.frequency_hz*t
    gain = .5*(1+s.am_depth_percent/100*m) if kind == ModulationType.AM else np.ones_like(t)
    return m, f, phase, gain


def modulation_preview(settings, external_input=0.):
    """Two modulation periods or held external input, with a bounded carrier view.

    High carrier/modulator ratios use a short initial time window instead of
    aliasing the carrier. AM envelope and FM/FSK frequency still cover the
    entire nominal window. Negative AM gain models overmodulation.
    """
    s = settings.validate()
    if s.signal_mode != SignalMode.MODULATION:
        raise ValueError("Modulation mode required.")
    external = s.mod_source == ModulationSource.EXTERNAL
    kind = s.modulation_type
    if external:
        external_input = _validate_mod_input(s, external_input)
        _, f, _, _ = _modulation_at(s, np.array([0.]), external_input)
        duration = 3/f[0] if f[0] > 0 else .001
        time = np.linspace(0., duration, 513)
    else:
        duration = 2/s.mod_rate_hz
        # Exact step transitions in frequency/envelope plots. Duplicate
        # samples with left/right values at discontinuities.
        cycles = np.linspace(0., 2., 1025)
        time = cycles/s.mod_rate_hz
        if kind == ModulationType.FSK or s.mod_shape in (ModulationShape.SQUARE, ModulationShape.RAMP, ModulationShape.NEGATIVE_RAMP):
            transitions = (.5,1.,1.5,2.) if kind == ModulationType.FSK or s.mod_shape == ModulationShape.SQUARE else (1.,2.)
            time = np.sort(np.concatenate((time, np.array(transitions)/s.mod_rate_hz)))
            # Evaluate previous sample just to the left of each repeated boundary.
            # Build analytic left-limit value below, so rounding cannot flip edges.
    m, f, _, gain = _modulation_at(s, time, external_input)
    if not external and (kind == ModulationType.FSK or s.mod_shape in (ModulationShape.SQUARE, ModulationShape.RAMP, ModulationShape.NEGATIVE_RAMP)):
        for boundary in transitions:
            matches = np.flatnonzero(np.isclose(time, boundary/s.mod_rate_hz, rtol=1e-13, atol=0.))
            if len(matches) >= 2:
                if kind == ModulationType.FSK:
                    left = 0. if boundary % 1 else 1.
                    right = 1. if boundary % 1 else 0.
                elif s.mod_shape == ModulationShape.SQUARE:
                    left = 1. if boundary % 1 else -1.
                    right = -left
                else:
                    left = 1. if s.mod_shape == ModulationShape.RAMP else -1.
                    right = -left
                for i, value in ((matches[0],left),(matches[-1],right)):
                    m[i] = value
                    if kind == ModulationType.AM:
                        gain[i] = .5*(1+s.am_depth_percent/100*value)
                    elif kind == ModulationType.FM:
                        f[i] = s.frequency_hz+s.fm_deviation_hz*value
                    else:
                        f[i] = s.frequency_hz if value == 0 else s.fsk_hop_hz
    peak = s.amplitude_vpp/2*np.abs(gain)
    max_freq = max(s.frequency_hz, s.fsk_hop_hz) if kind == ModulationType.FSK else (
        s.frequency_hz+s.fm_deviation_hz if kind == ModulationType.FM else s.frequency_hz)
    if external:
        max_freq = float(f[0])
    cycles_bound = max_freq*duration
    short = cycles_bound > 1000
    waveform_duration = min(duration, 12/max_freq) if short else duration
    # Also resolve the modulating signal (up to two periods); bound by 48k.
    n = max(1025, min(48001, int(ceil(max_freq*waveform_duration*48))+1))
    wt = np.linspace(0., waveform_duration, n)
    _, _, phi, g = _modulation_at(s, wt, external_input)
    frac = np.mod(phi, 1.)
    if s.waveform == Waveform.SINE:
        carrier = np.sin(2*np.pi*frac)
    elif s.waveform == Waveform.SQUARE:
        carrier = np.where(frac < s.duty_percent/100, 1., -1.)
    elif s.waveform == Waveform.ARBITRARY:
        carrier = arbitrary_levels(s.arbitrary, frac)
    else:
        symmetry = s.symmetry_percent/100
        if symmetry == 0:
            carrier = 1.-2.*frac
        elif symmetry == 1:
            carrier = -1.+2.*frac
        else:
            carrier = np.where(frac < symmetry, -1.+2.*frac/symmetry,
                               1.-2.*(frac-symmetry)/(1.-symmetry))
    if s.inverted:
        carrier = -carrier
    volts = s.offset_v + s.amplitude_vpp/2*g*carrier
    return ModulationPreview(time, m, f, s.offset_v+peak, s.offset_v-peak, wt, volts,
                             short, s.waveform == Waveform.ARBITRARY or (not external and kind != ModulationType.FSK and s.mod_shape == ModulationShape.NOISE))
