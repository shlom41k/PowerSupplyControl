"""Stage 2.4: reusable generator panel in a hardware-free demonstration window."""
from dataclasses import asdict, fields, replace
import json
from math import isclose, isfinite
from time import monotonic

import pyqtgraph as pg
from PySide6.QtCore import Qt, Signal, QTimer, QSettings, QCoreApplication, QEvent
from PySide6.QtWidgets import (
    QApplication, QBoxLayout, QCheckBox, QComboBox, QFrame, QGridLayout,
    QHBoxLayout, QLabel, QLineEdit, QMainWindow, QPushButton, QScrollArea, QDoubleSpinBox,
    QSizePolicy, QVBoxLayout, QWidget, QToolButton, QDialog,
)

from .. import __version__
from ..arbitrary import ArbKind, ArbitraryShape
from .arbitrary_editor import ArbitraryEditor
from ..transport.serial_transport import GeneratorSerialSettings
from ..generator import (GeneratorSettings, GeneratorSimulator, Waveform,
                         Termination, waveform_preview, FREQUENCY_LIMITS, GeneratorValidationError,
                         SignalMode, BurstType, TriggerSource, TriggerEdge, GatePolarity, burst_preview,
                         SweepSpacing, sweep_preview, ModulationType, ModulationSource, ModulationShape,
                         mode_supported, modulation_preview)
from .theme import apply_theme, current_theme, themed, BLUE, CARD, FG, MUTED, RED, set_property
from .widgets import MetricLabel, OutputIndicator, PowerButton, compact_button, action_icon, ElidedLabel


def label(text="", name=None, wrap=False):
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    if name:
        widget.setObjectName(name)
    widget.setWordWrap(wrap)
    return widget


def button(text, callback, primary=False):
    b = compact_button(QPushButton(text))
    if primary:
        b.setObjectName("primary")
    b.clicked.connect(callback)
    return b


def card():
    frame = QFrame()
    frame.setObjectName("card")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(8, 8, 8, 8)
    layout.setSpacing(5)
    return frame, layout


def minimum_width(widget):
    # Explicit minimums (including fixed controls) also constrain layouts.
    return max(0, widget.minimumWidth(), widget.minimumSizeHint().width())


def fitting_columns(widths, spacing, available):
    """Keep one row if possible; otherwise fit the actual column maxima."""
    if not widths:
        return 1
    if sum(widths) + spacing * (len(widths)-1) <= available:
        return len(widths)
    for cols in range((len(widths)+1)//2, 0, -1):
        required = sum(max(widths[i::cols]) for i in range(cols)) + spacing * (cols-1)
        if required <= available:
            return cols
    return 1


class NoWheelCombo(QComboBox):
    def __init__(self, parent=None):
        super().__init__(parent)
        # Local styling only: leave PSU and popup-view sizing untouched.
        self.setStyleSheet("QComboBox { min-height: 18px; padding: 2px 5px; }")
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

    def wheelEvent(self, event):
        event.ignore()


def number(value):
    b = QLineEdit(f"{value:.12g}")
    b.setMaxLength(24)
    b.setMinimumWidth(38)
    b.setStyleSheet("QLineEdit { min-height: 18px; padding: 2px 5px; font-size: 14px; }")
    b.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    b.setAlignment(Qt.AlignmentFlag.AlignLeft)
    return b


def set_editor_status(widget, status):
    """Keep base sizing and apply only local, theme-aware edit feedback."""
    base = getattr(widget, "_generator_base_style", None)
    if base is None:
        base = widget.styleSheet()
        widget._generator_base_style = base
    color = themed(RED if status == "invalid" else "#d6a365")
    if status == "clean":
        style = base
    elif isinstance(widget, QCheckBox):
        style = base + f" QCheckBox {{ color: {color}; }}"
    else:
        selector = "QComboBox" if isinstance(widget, QComboBox) else "QPushButton" if isinstance(widget, QPushButton) else "QLineEdit"
        style = base + f" {selector} {{ border-color: {color}; }}"
    widget.setProperty("generatorEdit", status)
    if widget.styleSheet() != style:
        widget.setStyleSheet(style)
        widget.update()


def parse(text):
    try:
        value = float(text.strip().replace(",", "."))
    except ValueError:
        raise ValueError("Enter valid numeric values.") from None
    if not isfinite(value):
        raise ValueError("Enter finite numeric values.")
    return value


class UnitField(QWidget):
    changed = Signal()

    def __init__(self, units, value, parent=None):
        super().__init__(parent)
        self.units = units
        self._updating = False
        self.edit = number(0)
        self.unit = NoWheelCombo()
        for text, factor in units:
            self.unit.addItem(text, factor)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        layout.addWidget(self.edit, 1)
        layout.addWidget(self.unit)
        self.set_value(value)
        self.edit.textChanged.connect(self._changed)
        self.unit.currentIndexChanged.connect(self._unit_changed)

    def _update_value_tooltip(self):
        text = self.edit.text()
        self.edit.setToolTip(f"{text} {self.unit.currentText()}" if text else "")

    def _changed(self, *_):
        if not self._updating:
            self._update_value_tooltip()
            self.changed.emit()

    def _unit_changed(self, *_):
        if self._updating:
            return
        self._updating = True
        try:
            value = parse(self.edit.text()) * self._scale
            self.edit.setText(f"{value / self.unit.currentData():.12g}")
            self.edit.setCursorPosition(0)
        except ValueError:
            pass
        finally:
            self._scale = self.unit.currentData()
            self._updating = False
        self._update_value_tooltip()
        self.changed.emit()

    def value(self):
        return parse(self.edit.text()) * self.unit.currentData()

    def set_value(self, value):
        self._updating = True
        try:
            idx = max((i for i, (_, f) in enumerate(self.units) if abs(value) >= f), default=0)
            self.unit.setCurrentIndex(idx)
            self._scale = self.unit.currentData()
            self.edit.setText(f"{value / self._scale:.12g}")
            # A reciprocal can need more digits than a compact field displays:
            # show leading significant digits, with the full value in tooltip.
            self.edit.setCursorPosition(0)
            self._update_value_tooltip()
        finally:
            self._updating = False


FREQ_UNITS = (("µHz", 1e-6), ("mHz", 1e-3), ("Hz", 1.), ("kHz", 1e3), ("MHz", 1e6))
TIME_UNITS = (("ns", 1e-9), ("µs", 1e-6), ("ms", 1e-3), ("s", 1.))


def quantity(value, units):
    if value is None:
        return "—"
    idx = max((i for i, (_, f) in enumerate(units) if abs(value) >= f), default=0)
    text, factor = units[idx]
    return f"{value/factor:.6g} {text}"


def same_settings(a, b):
    if a is None or b is None:
        return a is b
    for field in fields(a):
        x, y = getattr(a, field.name), getattr(b, field.name)
        if isinstance(x, float) and isinstance(y, float):
            if not isclose(x, y, rel_tol=1e-11, abs_tol=1e-15):
                return False
        elif x != y:
            return False
    return True


def describe(s):
    if s.waveform == Waveform.ARBITRARY:
        return f"ARB · {s.arbitrary.label} · {quantity(s.frequency_hz, FREQ_UNITS)} · {s.amplitude_vpp:.5g} Vpp"
    if s.signal_mode == SignalMode.SWEEP:
        return (f"{s.waveform.value} · {quantity(s.sweep_start_hz, FREQ_UNITS)} → "
                f"{quantity(s.sweep_stop_hz, FREQ_UNITS)} · {s.amplitude_vpp:.5g} Vpp")
    suffix = (" · " + s.modulation_type.value if s.signal_mode == SignalMode.MODULATION else
              " · Burst" if s.signal_mode == SignalMode.BURST else "")
    f = quantity(s.frequency_hz, FREQ_UNITS) if s.period_s else "—"
    if s.waveform == Waveform.DC:
        return f"DC · {s.offset_v:.5g} V"
    return (f"{s.waveform.value} · {f} · {s.amplitude_vpp:.5g} Vpp" if s.period_s else f"Noise · {s.amplitude_vpp:.5g} Vpp") + suffix


class GeneratorPanel(QWidget):
    """All edits target a local draft. Set changes the simulator only."""
    changed = Signal()
    notice = Signal(str)

    def __init__(self, simulator, parent=None, *, allow_arbitrary=True):
        super().__init__(parent)
        self.allow_arbitrary = allow_arbitrary
        self._arb_refs = {}
        self._arb_custom = (-1.0, 1.0, 0.4, -0.5)
        self.simulator = simulator
        self._updating = True
        self._level_mode = 0
        self._last_preview = None
        self._timing_source = "frequency"
        self._phase = 0.0
        self._animation_epoch = monotonic()
        self._valid_draft = None
        self._dirty = False
        self._changed_entries = set()
        self._invalid_entries = set()
        self._layout_wave = None
        self._signal_mode = SignalMode.CONTINUOUS
        self._burst_layout_key = None
        self._available_width = 874
        self._sync_forced = False
        self._sync_preference = True
        self._sweep_preview_data = None
        self._mod_preview_data = None
        self._last_mod_input = None
        self._preview_choices_key = None
        self._burst_preview_data = None
        self._burst_visual_started = None
        self._packet_regions = []
        body = self.body = QVBoxLayout(self)
        body.setContentsMargins(9, 8, 9, 8)
        body.setSpacing(5)

        header = QHBoxLayout()
        header.addWidget(label("33250A", "deviceTitle"))
        divider = QFrame()
        divider.setObjectName("deviceDivider")
        divider.setFixedWidth(1)
        header.addWidget(divider)
        metadata = self.metadata = label("Agilent Technologies · COM19 · RS-232 (simulated)\n"
                         "80 MHz Function / Arbitrary Waveform Generator", "muted", True)
        header.addWidget(metadata, 1)
        self.indicator = OutputIndicator()
        header.addWidget(self.indicator)
        body.addLayout(header)

        self.control_cards = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.control_cards.setSpacing(6)
        self.output_card, out = card()
        out_header = QHBoxLayout()
        out_header.setSpacing(5)
        out_header.addWidget(label("Output settings", "section"))
        self.applied = ElidedLabel()
        self.applied.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        out_header.addWidget(self.applied, 1)
        out.addLayout(out_header)
        row = QHBoxLayout()
        row.setSpacing(6)
        left = QVBoxLayout()
        left.setSpacing(5)
        fields = QGridLayout()
        fields.setHorizontalSpacing(6)
        fields.setVerticalSpacing(3)
        self.shape = NoWheelCombo()
        for wave in Waveform:
            if wave == Waveform.ARBITRARY and not self.allow_arbitrary:
                self.shape.addItem("Arbitrary (later)", wave.value)
                self.shape.model().item(self.shape.count()-1).setEnabled(False)
            else:
                self.shape.addItem(wave.value, wave.value)
        self.load = NoWheelCombo()
        for t in Termination:
            self.load.addItem(t.value, t.value)
        self.frequency = UnitField(FREQ_UNITS, 1e6)
        self.period = UnitField(TIME_UNITS, 1e-6)
        self.level_format = NoWheelCombo()
        self.level_format.addItems(["Amplitude / Offset", "High / Low"])
        self.voltage_a = number(3.3)
        self.voltage_b = number(1.65)
        self.duty = number(50)
        self.symmetry = number(50)
        for edit in (self.voltage_a, self.voltage_b, self.duty, self.symmetry):
            edit.setMaximumWidth(112)
        self.width_field = UnitField(TIME_UNITS, 250e-9)
        self.edge_field = UnitField(TIME_UNITS, 5e-9)
        self._groups = {}
        def field(key, caption, widget, r, col, span=1):
            box = QWidget()
            v = QVBoxLayout(box)
            v.setContentsMargins(0, 0, 0, 0)
            v.setSpacing(2)
            heading = label(caption, "muted")
            v.addWidget(heading)
            v.addWidget(widget)
            fields.addWidget(box, r, col, 1, span)
            self._groups[key] = (box, heading)
        field("shape", "Waveform", self.shape, 0, 0)
        field("frequency", "Frequency", self.frequency, 0, 1)
        field("period", "Period", self.period, 0, 2)
        field("format", "Voltage entry", self.level_format, 1, 0)
        field("a", "Amplitude, Vpp", self.voltage_a, 1, 1)
        field("b", "Offset, V", self.voltage_b, 1, 2)
        field("load", "Load", self.load, 2, 0)
        field("duty", "Duty cycle, %", self.duty, 2, 1)
        field("symmetry", "Symmetry, %", self.symmetry, 2, 1)
        field("width", "Pulse width", self.width_field, 2, 1)
        field("edge", "Edge time", self.edge_field, 2, 2)
        self.arb_kind = NoWheelCombo()
        for kind in ArbKind:
            if kind != ArbKind.STORED:
                self.arb_kind.addItem(kind.value, kind.value)
        self.arb_edit = button("Edit…", self.edit_arbitrary)
        self.arb_box = QWidget()
        ar = QHBoxLayout(self.arb_box)
        ar.setContentsMargins(0, 0, 0, 0)
        ar.setSpacing(4)
        ar.addWidget(self.arb_kind, 1)
        ar.addWidget(self.arb_edit)
        field("arb", "Arbitrary shape", self.arb_box, 3, 0, 2)
        self.field_grid = fields
        for col in range(3):
            fields.setColumnStretch(col, 1)
        left.addLayout(fields)
        self.actions = QWidget()
        actions = QHBoxLayout(self.actions)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(5)
        self.set_button = button("Set", self.apply, True)
        self.get_button = button("Get", self.get, True)
        actions.addWidget(self.set_button)
        actions.addWidget(self.get_button)
        actions.addStretch(1)
        self.actions.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        row.addLayout(left, 1)
        self.power = PowerButton(self.toggle_output)
        self.power.setFixedSize(95, 108)
        self.power_column = QWidget()
        self.power_layout = QVBoxLayout(self.power_column)
        self.power_layout.setContentsMargins(0, 0, 0, 0)
        self.power_layout.addStretch(1)
        self.power_layout.addWidget(self.power)
        self.power_layout.addStretch(1)
        row.addWidget(self.power_column, 0)
        out.addLayout(row)
        self.validation = label("", "muted", True)
        out.addWidget(self.validation)
        self.control_cards.addWidget(self.output_card, 1)

        self.memory_card, saved = card()
        saved.setContentsMargins(7, 8, 7, 8)
        saved.addWidget(label("Saved configurations", "section"))
        self.slot = NoWheelCombo()
        self.slot.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.slot.setMinimumContentsLength(12)
        saved.addWidget(self.slot)
        memory_actions = self.memory_actions = QHBoxLayout()
        memory_actions.setSpacing(5)
        self.save_button = button("Save", self.save)
        self.recall_button = button("Recall", self.recall)
        self.refresh_button = button("Refresh", self.refresh_slots)
        for b in (self.save_button, self.recall_button, self.refresh_button):
            # Keep button height and text/icons; trim only side padding.
            b.setStyleSheet("QPushButton { padding-left: 4px; padding-right: 4px; }")
            memory_actions.addWidget(b)
        memory_actions.addStretch()
        saved.addLayout(memory_actions)
        self.slot_detail = label("", "muted", True)
        self.slot_detail.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        saved.addWidget(self.slot_detail)
        saved.addStretch()
        self.control_cards.addWidget(self.memory_card, 0)
        body.addLayout(self.control_cards)

        stats = QGridLayout()
        stats.setSpacing(5)
        self.metrics = {}
        self.metric_frames = {}
        self.metric_titles = {}
        for i, (name, title, kind) in enumerate((("period", "PERIOD", "voltage"), ("high", "HIGH LEVEL", "current"),
                                                ("low", "LOW LEVEL", "power"), ("mode", "OUTPUT MODE", "mode"))):
            frame, content = card()
            content.setContentsMargins(10, 5, 10, 5)
            content.setSpacing(2)
            self.metric_titles[name] = label(title, "metricLabel", True)
            content.addWidget(self.metric_titles[name])
            value = MetricLabel("—")
            value.setProperty("kind", kind)
            content.addWidget(value)
            frame.setMinimumHeight(56)
            stats.addWidget(frame, 0, i)
            stats.setColumnStretch(i, 5 if name == "mode" else 6)
            self.metrics[name] = value
            self.metric_frames[name] = frame
        body.addLayout(stats)

        self.mode_card, mode_layout = card()
        mode_layout.setContentsMargins(8, 5, 8, 5)
        self.mode_row = mode_row = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        mode_row.setSpacing(5)
        self.mode_nav = QWidget()
        nav = QBoxLayout(QBoxLayout.Direction.LeftToRight, self.mode_nav)
        nav.setContentsMargins(0, 0, 0, 0)
        nav.setSpacing(5)
        self.mode_toggle = self._section_toggle("Signal mode")
        nav.addWidget(self.mode_toggle)
        self.mode_summary = label("Continuous", "muted")
        self.mode_summary.hide()
        self.mode_buttons_widget = QWidget()
        nav.addWidget(self.mode_buttons_widget)
        nav.addStretch(1)
        self.mode_checks = QWidget()
        self.mode_checks_layout = checks = QHBoxLayout(self.mode_checks)
        checks.setContentsMargins(0, 0, 0, 0)
        checks.setSpacing(5)
        checks.addStretch(1)
        self.sync = QCheckBox("Sync output")
        self.invert = QCheckBox("Invert polarity")
        mode_row.addWidget(self.mode_nav, 1)
        mode_row.addWidget(self.mode_checks)
        mode_layout.addLayout(mode_row)
        self.mode_content = QWidget()
        mode_body = QVBoxLayout(self.mode_content)
        mode_body.setContentsMargins(2, 0, 2, 0)
        mode_body.setSpacing(4)
        self.mode_button_grid = mode_buttons = QGridLayout(self.mode_buttons_widget)
        mode_buttons.setContentsMargins(0, 0, 0, 0)
        mode_buttons.setSpacing(5)
        self.continuous_button = button("Continuous", lambda: self.select_mode(SignalMode.CONTINUOUS))
        self.burst_button = button("Burst", lambda: self.select_mode(SignalMode.BURST))
        mode_buttons.addWidget(self.continuous_button, 0, 0)
        mode_buttons.addWidget(self.burst_button, 0, 1)
        self.sweep_button = button("Sweep", lambda: self.select_mode(SignalMode.SWEEP))
        mode_buttons.addWidget(self.sweep_button, 0, 2)
        self.modulation_button = button("Modulation", lambda: self.select_mode(SignalMode.MODULATION))
        mode_buttons.addWidget(self.modulation_button, 0, 3)
        self._mode_button_columns = 4
        self._mode_buttons = {SignalMode.CONTINUOUS: self.continuous_button,
                              SignalMode.BURST: self.burst_button, SignalMode.SWEEP: self.sweep_button,
                              SignalMode.MODULATION: self.modulation_button}
        self.burst_runtime = label("", "muted")
        self.burst_runtime.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        checks.addWidget(self.burst_runtime)
        checks.addWidget(self.sync)
        checks.addWidget(self.invert)
        self.burst_runtime.hide()

        self.burst_content = QWidget()
        self.burst_grid = QGridLayout(self.burst_content)
        self.burst_grid.setContentsMargins(0, 0, 0, 0)
        self.burst_grid.setHorizontalSpacing(4)
        self.burst_grid.setVerticalSpacing(4)
        self._burst_fields = {}
        def enum_combo(enum):
            combo = NoWheelCombo()
            for item in enum:
                combo.addItem(item.value, item.value)
            return combo
        def burst_field(key, title, widget):
            group = QWidget()
            layout = QVBoxLayout(group)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(2)
            layout.addWidget(label(title, "muted"))
            layout.addWidget(widget)
            self._burst_fields[key] = group
            group.hide()
        self.burst_type = enum_combo(BurstType)
        self.trigger_source = enum_combo(TriggerSource)
        self.burst_count = number(3)
        self.burst_infinite = QCheckBox("∞")
        self.burst_infinite.setToolTip("Infinite burst count: no automatic end after a trigger.")
        count_box = QWidget()
        count_layout = QHBoxLayout(count_box)
        count_layout.setContentsMargins(0, 0, 0, 0)
        count_layout.setSpacing(4)
        count_layout.addWidget(self.burst_count, 1)
        count_layout.addWidget(self.burst_infinite)
        self.burst_phase = number(0)
        self.burst_period = UnitField(TIME_UNITS, 10e-6)
        self.trigger_delay = UnitField(TIME_UNITS, 0)
        self.trigger_edge = enum_combo(TriggerEdge)
        self.gate_polarity = enum_combo(GatePolarity)
        self.trigger_out = NoWheelCombo()
        self.trigger_out.addItem("Off", None)
        for edge in TriggerEdge:
            self.trigger_out.addItem(edge.value, edge.value)
        for key, title, widget in (
            ("type", "Burst type", self.burst_type),
            ("source", "Trigger source", self.trigger_source),
            ("count", "Cycles", count_box),
            ("phase", "Start phase, °", self.burst_phase),
            ("period", "Burst period", self.burst_period),
            ("delay", "Trigger delay", self.trigger_delay),
            ("edge", "Trigger slope", self.trigger_edge),
            ("gate", "Gate polarity", self.gate_polarity),
            ("out", "Trigger Out", self.trigger_out),
        ):
            burst_field(key, title, widget)
        self.sweep_spacing = enum_combo(SweepSpacing)
        self.sweep_start = UnitField(FREQ_UNITS, 100.)
        self.sweep_stop = UnitField(FREQ_UNITS, 1000.)
        self.sweep_time = UnitField(TIME_UNITS, 1.)
        self.sweep_marker = UnitField(FREQ_UNITS, 500.)
        self.sweep_marker_enabled = QCheckBox("Marker")
        self.sweep_marker_enabled.setToolTip("Enable the Sync frequency marker.")
        checks.addWidget(self.sweep_marker_enabled)
        marker_box = QWidget()
        marker_layout = QHBoxLayout(marker_box)
        marker_layout.setContentsMargins(0, 0, 0, 0)
        marker_layout.setSpacing(3)
        marker_layout.addWidget(self.sweep_marker)
        self.sweep_marker.setToolTip("Marker frequency; enabled by Marker checkbox in the header.")
        for key, title, widget in (
            ("spacing", "Sweep spacing", self.sweep_spacing),
            ("start", "Start frequency", self.sweep_start),
            ("stop", "Stop frequency", self.sweep_stop),
            ("time", "Sweep time", self.sweep_time),
            ("marker", "Marker frequency", marker_box),
        ):
            burst_field(key, title, widget)
        self.modulation_type = enum_combo(ModulationType)
        self.am_source = enum_combo(ModulationSource)
        self.am_shape = enum_combo(ModulationShape)
        self.am_frequency = UnitField(FREQ_UNITS, 100.)
        self.am_depth = number(100)
        self.fm_source = enum_combo(ModulationSource)
        self.fm_shape = enum_combo(ModulationShape)
        self.fm_frequency = UnitField(FREQ_UNITS, 10.)
        self.fm_deviation = UnitField(FREQ_UNITS, 100.)
        self.fsk_source = enum_combo(ModulationSource)
        self.fsk_hop = UnitField(FREQ_UNITS, 100.)
        self.fsk_rate = UnitField(FREQ_UNITS, 10.)
        for key, title, widget in (
            ("mod_type", "Modulation", self.modulation_type),
            ("am_source", "Source", self.am_source),
            ("am_shape", "Modulating shape", self.am_shape),
            ("am_frequency", "Modulating frequency", self.am_frequency),
            ("am_depth", "Depth, %", self.am_depth),
            ("fm_source", "Source", self.fm_source),
            ("fm_shape", "Modulating shape", self.fm_shape),
            ("fm_frequency", "Modulating frequency", self.fm_frequency),
            ("fm_deviation", "Peak deviation", self.fm_deviation),
            ("fsk_source", "Source", self.fsk_source),
            ("fsk_hop", "Hop frequency", self.fsk_hop),
            ("fsk_rate", "FSK rate", self.fsk_rate),
        ):
            burst_field(key, title, widget)
        mode_body.addWidget(self.burst_content)
        self.runtime_controls = QWidget()
        options = QHBoxLayout(self.runtime_controls)
        options.setContentsMargins(0, 0, 0, 0)
        self.sweep_marker_enabled.hide()
        options.addStretch(1)
        self.trigger_button = button("Trigger", self.fire_trigger, True)
        self.gate_button = button("Gate ON", self.toggle_gate, True)
        options.addWidget(self.trigger_button)
        options.addWidget(self.gate_button)
        self.mod_input_box = QWidget()
        input_layout = QHBoxLayout(self.mod_input_box)
        input_layout.setContentsMargins(0, 0, 0, 0)
        input_layout.setSpacing(4)
        input_layout.addWidget(label("Sim input, V", "muted"))
        self.mod_input = QDoubleSpinBox()
        self.mod_input.setRange(-5., 5.)
        self.mod_input.setDecimals(2)
        self.mod_input.setSingleStep(.5)
        self.mod_input.setKeyboardTracking(False)
        self.mod_input.setFixedWidth(90)
        self.mod_input.setToolTip("Simulated held voltage on Modulation In; not an instrument setting.")
        self.mod_input.valueChanged.connect(self.change_mod_input)
        input_layout.addWidget(self.mod_input)
        options.addWidget(self.mod_input_box)
        self.fsk_input_button = button("Sim input LOW", self.toggle_fsk_input, True)
        self.fsk_input_button.setToolTip("Simulate the logic level at the rear-panel Trig In connector.")
        options.addWidget(self.fsk_input_button)
        self.mod_input_box.hide()
        self.fsk_input_button.hide()
        self.trigger_button.hide()
        self.gate_button.hide()
        self.burst_runtime.hide()
        mode_body.addWidget(self.runtime_controls)
        self.runtime_controls.hide()
        mode_layout.addWidget(self.mode_content)
        body.addWidget(self.mode_card)
        self.mode_toggle.clicked.connect(lambda: self.set_mode_collapsed(not self.mode_content.isHidden()))

        self.graph_card, graph_layout = card()
        graph_layout.setContentsMargins(8, 5, 8, 5)
        self.graph_header = graph_header = QGridLayout()
        graph_header.setSpacing(5)
        graph_header.setColumnStretch(1, 1)
        self._preview_header_wrapped = False
        self.preview_toggle = self._section_toggle("Waveform preview")
        graph_header.addWidget(self.preview_toggle, 0, 0)
        self.preview_note = label("", "muted", True)
        graph_header.addWidget(self.preview_note, 0, 1)
        self.preview_kind = NoWheelCombo()
        self.preview_kind.addItems(["Frequency", "Waveform"])
        self.preview_kind.setToolTip("Select frequency, amplitude envelope or nominal voltage waveform.")
        self.preview_kind.hide()
        graph_header.addWidget(self.preview_kind, 0, 2)
        self.reset_view = button("Reset view", self.reset_plot)
        graph_header.addWidget(self.reset_view, 0, 3)
        graph_layout.addLayout(graph_header)
        self.graph_content = QWidget()
        graph_body = QVBoxLayout(self.graph_content)
        graph_body.setContentsMargins(0, 0, 0, 0)
        graph_body.setSpacing(0)
        self.plot = pg.PlotWidget()
        self.plot.setMinimumHeight(119)
        self.plot.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self.plot.setLabel("left", "Voltage", units="V")
        self.plot.setLabel("bottom", "Time", units="s")
        self.plot.showGrid(x=True, y=True, alpha=0.25)
        self.curve = self.plot.plot()
        self.mod_lower_curve = self.plot.plot()
        self.mod_lower_curve.hide()
        self.high_line = pg.InfiniteLine(angle=0, movable=False)
        self.low_line = pg.InfiniteLine(angle=0, movable=False)
        self.plot.addItem(self.high_line, ignoreBounds=True)
        self.plot.addItem(self.low_line, ignoreBounds=True)
        self.burst_cursor = pg.InfiniteLine(angle=90, movable=False)
        self.plot.addItem(self.burst_cursor, ignoreBounds=True)
        self.burst_cursor.hide()
        self.sweep_marker_line = pg.InfiniteLine(angle=90, movable=False)
        self.plot.addItem(self.sweep_marker_line, ignoreBounds=True)
        self.sweep_marker_line.hide()
        graph_body.addWidget(self.plot, 1)
        graph_layout.addWidget(self.graph_content, 1)
        body.addWidget(self.graph_card, 1)
        body.addStretch(0)
        self.preview_toggle.clicked.connect(lambda: self.set_preview_collapsed(not self.graph_content.isHidden()))
        self.animation_timer = QTimer(self)
        self.animation_timer.setInterval(50)
        self.animation_timer.timeout.connect(self._animate)
        self.burst_status_timer = QTimer(self)
        self.burst_status_timer.setInterval(100)
        self.burst_status_timer.timeout.connect(self._update_burst_runtime)
        self.set_mode_collapsed(False)
        self.set_preview_collapsed(False)

        for w in (self.shape, self.load, self.arb_kind):
            w.currentIndexChanged.connect(self.update_draft)
        for w in (self.voltage_a, self.voltage_b, self.duty, self.symmetry):
            w.textChanged.connect(self.update_draft)
        self.frequency.changed.connect(lambda: self._sync_timing("frequency"))
        self.period.changed.connect(lambda: self._sync_timing("period"))
        for w in (self.width_field, self.edge_field):
            w.changed.connect(self.update_draft)
        for w in (self.sync, self.invert):
            w.toggled.connect(self.update_draft)
        self.level_format.currentIndexChanged.connect(self.change_level_format)
        for combo in (self.burst_type, self.trigger_source, self.trigger_edge, self.gate_polarity, self.trigger_out):
            combo.currentIndexChanged.connect(self.update_draft)
        self.burst_count.textChanged.connect(self.update_draft)
        self.burst_phase.textChanged.connect(self.update_draft)
        self.burst_infinite.toggled.connect(self.update_draft)
        self.burst_period.changed.connect(self.update_draft)
        self.trigger_delay.changed.connect(self.update_draft)
        self.sweep_spacing.currentIndexChanged.connect(self.update_draft)
        for w in (self.sweep_start, self.sweep_stop, self.sweep_time, self.sweep_marker):
            w.changed.connect(self.update_draft)
        self.sweep_marker_enabled.toggled.connect(self.update_draft)
        for combo in (self.modulation_type, self.am_source, self.am_shape, self.fm_source, self.fm_shape, self.fsk_source):
            combo.currentIndexChanged.connect(self.update_draft)
        self.am_depth.textChanged.connect(self.update_draft)
        for w in (self.am_frequency, self.fm_frequency, self.fm_deviation, self.fsk_hop, self.fsk_rate):
            w.changed.connect(self.update_draft)
        self.preview_kind.currentIndexChanged.connect(self._change_preview_kind)
        self.slot.currentIndexChanged.connect(self.update_slot)
        self._updating = False
        self.load_settings(simulator.settings)
        self.refresh_slots()
        self.apply_theme()

    @staticmethod
    def _section_toggle(title):
        toggle = QToolButton()
        toggle.setObjectName("graphToggle")
        toggle.setText(title)
        toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        toggle.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        return toggle

    def set_mode_collapsed(self, collapsed):
        self.mode_content.setVisible(not collapsed)
        self.mode_buttons_widget.show()
        self.mode_toggle.setArrowType(Qt.ArrowType.RightArrow if collapsed else Qt.ArrowType.DownArrow)
        self.mode_summary.hide()
        self._fit_mode_header()
        # Runtime status and the common checkboxes stay in the header.

    def set_preview_collapsed(self, collapsed):
        self.graph_content.setVisible(not collapsed)
        self.reset_view.setVisible(not collapsed)
        self.preview_kind.setVisible(not collapsed and self._last_preview is not None
                                     and self._last_preview.signal_mode in (SignalMode.SWEEP, SignalMode.MODULATION))
        self.preview_toggle.setArrowType(Qt.ArrowType.RightArrow if collapsed else Qt.ArrowType.DownArrow)
        self.graph_card.setSizePolicy(QSizePolicy.Policy.Preferred,
                                      QSizePolicy.Policy.Fixed if collapsed else QSizePolicy.Policy.Expanding)
        self.body.setStretchFactor(self.graph_card, 0 if collapsed else 1)
        self.body.setStretch(self.body.count()-1, 1 if collapsed else 0)
        if not self._updating:
            self._refresh_preview()

    def _fit_mode_header(self):
        # Keep common header controls in one row when possible. At narrow
        # widths wrap the header itself, never move them into the collapse area.
        available = max(1, self._available_width - 46)
        nav = self.mode_nav.layout()
        grid = self.mode_button_grid
        buttons = tuple(self._mode_buttons.values())
        widths = [minimum_width(b) for b in buttons]
        button_row_width = sum(widths) + grid.horizontalSpacing() * (len(buttons)-1)
        nav_width = minimum_width(self.mode_toggle) + nav.spacing() + button_row_width
        cols = fitting_columns(widths, grid.horizontalSpacing(), available)
        changed = cols != self._mode_button_columns
        if changed:
            self._mode_button_columns = cols
            for i, b in enumerate(buttons):
                grid.removeWidget(b)
                grid.addWidget(b, i // cols, i % cols)
            grid.invalidate()
        nav_direction = (QBoxLayout.Direction.LeftToRight if nav_width <= available
                         else QBoxLayout.Direction.TopToBottom)
        if nav.direction() != nav_direction:
            nav.setDirection(nav_direction)
            changed = True
        self.mode_checks_layout.invalidate()
        needed = nav_width + minimum_width(self.mode_checks) + self.mode_row.spacing()
        direction = (QBoxLayout.Direction.LeftToRight if needed <= available
                     else QBoxLayout.Direction.TopToBottom)
        if self.mode_row.direction() != direction:
            self.mode_row.setDirection(direction)
            changed = True
        nav.invalidate()
        if changed:
            self.mode_row.invalidate()
            self.updateGeometry()

    def _fit_preview_header(self):
        # A long note plus the mode-specific selector may otherwise force the
        # entire scroll-area child wider. Move the note below the controls.
        grid = self.graph_header
        items = [w for w in (self.preview_toggle, self.preview_note, self.preview_kind,
                             self.reset_view) if not w.isHidden()]
        needed = sum(minimum_width(w) for w in items) + grid.horizontalSpacing() * (len(items)-1)
        wrapped = needed > self._available_width - 46
        if wrapped != self._preview_header_wrapped:
            self._preview_header_wrapped = wrapped
            grid.removeWidget(self.preview_note)
            if wrapped:
                grid.addWidget(self.preview_note, 1, 0, 1, 4)
            else:
                grid.addWidget(self.preview_note, 0, 1)
            grid.invalidate()
            self.updateGeometry()

    def _sync_timing(self, source):
        if self._updating:
            return
        self._timing_source = source
        origin, target = (self.frequency, self.period) if source == "frequency" else (self.period, self.frequency)
        try:
            v = origin.value()
            reciprocal = 1 / v if v > 0 else 0
            if not isfinite(reciprocal) or reciprocal <= 0:
                raise ValueError("Frequency and period must be positive and finite.")
            target.set_value(reciprocal)
        except (ValueError, OverflowError):
            # Do not leave a stale reciprocal displayed after an invalid edit.
            blocked = target.edit.blockSignals(True)
            target.edit.clear()
            target._update_value_tooltip()
            target.edit.blockSignals(blocked)
        self.update_draft()

    def _frequency_hz(self):
        if self._timing_source == "frequency":
            value = self.frequency.value()
        else:
            period = self.period.value()
            if period <= 0:
                raise ValueError("Period must be positive.")
            value = 1 / period
        if not isfinite(value) or value <= 0:
            raise ValueError("Frequency must be positive and finite.")
        return value

    def _sync_scroll_geometry(self, *, reflow=False):
        """Commit new size hints and let the owning scroll area resize us."""
        # QScrollArea reparents its content to the viewport. Standalone
        # panels and panels still being constructed have no owning scroll.
        viewport = self.parentWidget()
        scroll = viewport.parentWidget() if viewport is not None else None
        if (not isinstance(scroll, QScrollArea) or scroll.widget() is not self
                or not scroll.widgetResizable() or not self.isVisible()
                or getattr(self, "_syncing_scroll_geometry", False)):
            return
        # A delayed LayoutRequest may arrive after the viewport has already
        # shrunk. Recheck only when the new minimum actually allows shrinking;
        # legitimate horizontal overflow in the main window must remain.
        if not reflow and not (
                self.width() > viewport.width() >= minimum_width(self)):
            return
        self._syncing_scroll_geometry = True
        try:
            if reflow:
                # Direction/column changes invalidate child layouts first.
                # Flush their size-hint caches bottom-up; otherwise the top
                # layout and QScrollArea can still see the previous wide row.
                for widget in (self.mode_buttons_widget, self.mode_nav,
                               self.mode_checks, self.burst_content, self.mode_content,
                               self.mode_card, self.output_card, self.memory_card,
                               self.graph_card):
                    widget.layout().invalidate()
                    widget.updateGeometry()
                self.body.invalidate()
                self.body.activate()
                self.updateGeometry()
            # Send only the owning scroll area's layout request, not a nested
            # general event loop. Qt honours its normal minimum/maximum sizes
            # and updates both the child geometry and the scrollbar range.
            QCoreApplication.sendEvent(scroll, QEvent(QEvent.Type.LayoutRequest))
        finally:
            self._syncing_scroll_geometry = False

    def event(self, event):
        result = super().event(event)
        if event.type() == QEvent.Type.LayoutRequest:
            self._sync_scroll_geometry()
        return result

    def fit_width(self, width):
        # Use the viewport/shell width, not the panel minimum width: a scroll
        # area may keep its child wider when the cards no longer fit.
        width_changed = width != self._available_width
        self._available_width = width
        if hasattr(self, "burst_grid"):
            self._layout_burst_controls(Waveform(self.shape.currentData()))
        if hasattr(self, "graph_header"):
            self._fit_preview_header()
        memory_width = self.memory_card.minimumSizeHint().width()
        required = self.output_card.minimumSizeHint().width() + memory_width + 24 + 9
        # Match the PSU measurement-card sizing by available window width.
        pixels = 17 if width < 670 else 20 if width < 874 else 25
        for value in self.metrics.values():
            value.set_preferred_pixels(pixels)
        direction = QBoxLayout.Direction.LeftToRight if width >= required else QBoxLayout.Direction.TopToBottom
        if direction == QBoxLayout.Direction.LeftToRight:
            if self.memory_card.minimumWidth() != memory_width or self.memory_card.maximumWidth() != memory_width:
                self.memory_card.setFixedWidth(memory_width)
        else:
            self.memory_card.setMinimumWidth(0)
            self.memory_card.setMaximumWidth(16777215)
        cards_changed = self.control_cards.direction() != direction
        if cards_changed:
            self.control_cards.setDirection(direction)
            self.layout().invalidate()
            self.updateGeometry()
        if width_changed or cards_changed:
            self._sync_scroll_geometry(reflow=True)

    def load_settings(self, s):
        self._updating = True
        try:
            self.shape.setCurrentIndex(self.shape.findData(s.waveform.value))
            if s.arbitrary.kind == ArbKind.STORED:
                ref = s.arbitrary.reference
                key = "stored:" + ref.name
                self._arb_refs[ref.name] = ref
                if self.arb_kind.findData(key) < 0:
                    self.arb_kind.addItem(ref.name, key)
            else:
                key = s.arbitrary.kind.value
            self.arb_kind.setCurrentIndex(self.arb_kind.findData(key))
            if s.arbitrary.kind == ArbKind.CUSTOM:
                self._arb_custom = s.arbitrary.custom
            self.load.setCurrentIndex(self.load.findData(s.termination.value))
            self.frequency.set_value(s.frequency_hz)
            self.period.set_value(1 / s.frequency_hz)
            self._timing_source = "frequency"
            self.duty.setText(f"{s.duty_percent:.12g}")
            self.symmetry.setText(f"{s.symmetry_percent:.12g}")
            self.width_field.set_value(s.pulse_width_s)
            self.edge_field.set_value(s.edge_time_s)
            self._sync_forced = False
            self._sync_preference = s.sync_enabled
            self.sync.setChecked(s.sync_enabled)
            self.invert.setChecked(s.inverted)
            self._signal_mode = s.signal_mode
            self.burst_type.setCurrentIndex(self.burst_type.findData(s.burst_type.value))
            self.trigger_source.setCurrentIndex(self.trigger_source.findData(s.trigger_source.value))
            self.burst_infinite.setChecked(s.burst_count is None)
            if s.burst_count is not None:
                self.burst_count.setText(str(s.burst_count))
            self.burst_phase.setText(f"{s.burst_phase_deg:.12g}")
            self.burst_period.set_value(s.burst_period_s)
            self.trigger_delay.set_value(s.trigger_delay_s)
            self.trigger_edge.setCurrentIndex(self.trigger_edge.findData(s.trigger_edge.value))
            self.gate_polarity.setCurrentIndex(self.gate_polarity.findData(s.gate_polarity.value))
            self.trigger_out.setCurrentIndex(self.trigger_out.findData(s.trigger_out_edge.value) if s.trigger_out else 0)
            self.sweep_spacing.setCurrentIndex(self.sweep_spacing.findData(s.sweep_spacing.value))
            self.sweep_start.set_value(s.sweep_start_hz)
            self.sweep_stop.set_value(s.sweep_stop_hz)
            self.sweep_time.set_value(s.sweep_time_s)
            self.sweep_marker_enabled.setChecked(s.sweep_marker_enabled)
            self.sweep_marker.set_value(s.sweep_marker_hz)
            for name in ("modulation_type", "am_source", "am_shape", "fm_source", "fm_shape", "fsk_source"):
                combo = getattr(self, name)
                combo.setCurrentIndex(combo.findData(getattr(s, name).value))
            self.am_depth.setText(f"{s.am_depth_percent:.12g}")
            for widget, value in ((self.am_frequency,s.am_frequency_hz), (self.fm_frequency,s.fm_frequency_hz),
                                  (self.fm_deviation,s.fm_deviation_hz),(self.fsk_hop,s.fsk_hop_hz),(self.fsk_rate,s.fsk_rate_hz)):
                widget.set_value(value)
            self._write_levels(s)
            self._prev_wave = s.waveform
        finally:
            self._updating = False
        self.update_draft()

    def _arbitrary_shape(self):
        key = self.arb_kind.currentData()
        if isinstance(key, str) and key.startswith("stored:"):
            ref = self._arb_refs.get(key[7:])
            if ref is None:
                raise ValueError("Waveform no longer in memory. Select another shape.")
            return ArbitraryShape(ArbKind.STORED, reference=ref)
        kind = ArbKind(key)
        return ArbitraryShape(kind, self._arb_custom if kind == ArbKind.CUSTOM else ())

    def edit_arbitrary(self, *_):
        if not self.allow_arbitrary or self.arb_kind.currentData() != ArbKind.CUSTOM.value:
            return
        dialog = ArbitraryEditor(self._arb_custom, self)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.result_shape is not None:
            self._arb_custom = dialog.result_shape.custom
            self.update_draft()

    def _write_levels(self, s):
        high_low = self._level_mode == 1 and s.waveform != Waveform.DC
        self.voltage_a.setText(f"{s.high_v if high_low else s.amplitude_vpp:.12g}")
        self.voltage_b.setText(f"{s.low_v if high_low else s.offset_v:.12g}")

    def change_level_format(self, index):
        if self._updating:
            return
        try:
            draft = self._read_draft()
        except ValueError:
            self._updating = True
            self.level_format.setCurrentIndex(self._level_mode)
            self._updating = False
            self.notice.emit("Correct the current voltage fields before changing entry format.")
            return
        self._updating = True
        self._level_mode = index
        self._write_levels(draft)
        self._updating = False
        self.update_draft()

    def select_mode(self, mode):
        if self._updating or not mode_supported(Waveform(self.shape.currentData()), mode):
            return
        self._signal_mode = mode
        self.update_draft()

    def _layout_burst_controls(self, wave):
        """Single compact row when it fits; wrap at the available viewport width."""
        is_burst = self._signal_mode == SignalMode.BURST
        is_sweep = self._signal_mode == SignalMode.SWEEP
        is_mod = self._signal_mode == SignalMode.MODULATION
        mode = BurstType(self.burst_type.currentData())
        source = TriggerSource(self.trigger_source.currentData())
        infinite = self.burst_infinite.isChecked()
        for mode_, button_ in self._mode_buttons.items():
            compatible = mode_supported(wave, mode_)
            button_.setEnabled(compatible)
            set_property(button_, "active", mode_ == self._signal_mode)
            button_.setToolTip(f"{mode_.value} unavailable for {wave.value}." if not compatible else
                               "Noise supports Gated Burst only." if wave == Waveform.NOISE and mode_ == SignalMode.BURST else "")
        self.mode_summary.setText(self._signal_mode.value)
        self.burst_content.setVisible(is_burst or is_sweep or is_mod)
        self.burst_count.setEnabled(not infinite)
        self.sweep_marker_enabled.setVisible(is_sweep)
        self._fit_mode_header()
        marker_active = is_sweep and self.sweep_marker_enabled.isChecked()
        self.sweep_marker.setEnabled(marker_active)
        # Indicate effective Sync ON, but do not overwrite the user's preference.
        if marker_active != self._sync_forced:
            if marker_active:
                self._sync_preference = self.sync.isChecked()
            blocked = self.sync.blockSignals(True)
            self.sync.setChecked(True if marker_active else self._sync_preference)
            self.sync.blockSignals(blocked)
            self._sync_forced = marker_active
        self.sync.setEnabled(not marker_active)
        self.sync.setToolTip("Sync is forced on by the enabled Sweep marker." if marker_active else "")
        if is_mod:
            kind = ModulationType(self.modulation_type.currentData())
            prefix = kind.value.lower()
            source_ = ModulationSource(getattr(self, prefix+"_source").currentData())
            keys = ["mod_type", prefix+"_source"]
            if kind == ModulationType.FSK:
                keys.append("fsk_hop")
                if source_ == ModulationSource.INTERNAL:
                    keys.append("fsk_rate")
            else:
                if source_ == ModulationSource.INTERNAL:
                    keys.extend([prefix+"_shape", prefix+"_frequency"])
                keys.append("am_depth" if kind == ModulationType.AM else "fm_deviation")
        elif is_sweep:
            keys = ["spacing", "start", "stop", "time", "marker", "source",
                    "edge" if source == TriggerSource.EXTERNAL else "out"]
        elif is_burst:
            keys = ["type"]
            use_phase = wave not in (Waveform.PULSE, Waveform.NOISE)
            if mode == BurstType.GATED:
                if use_phase:
                    keys.append("phase")
                keys.append("gate")
            else:
                keys.extend(["source", "count"])
                if use_phase:
                    keys.append("phase")
                if source == TriggerSource.INTERNAL and not infinite:
                    keys.append("period")
                keys.append("delay")
                keys.append("edge" if source == TriggerSource.EXTERNAL else "out")
        else:
            keys = []
        # Measure natural minimums rather than forcing fields to clip. Reserve
        # card margins and scrollbar room. Only wrap if the entire row won't fit.
        widths = [minimum_width(self._burst_fields[k]) for k in keys]
        available = max(1, self._available_width - 46)
        spacing = self.burst_grid.horizontalSpacing()
        cols = fitting_columns(widths, spacing, available)
        layout_key = (tuple(keys), cols)
        if self._burst_layout_key == layout_key:
            return
        self._burst_layout_key = layout_key
        for group in self._burst_fields.values():
            self.burst_grid.removeWidget(group)
            group.hide()
        for col in range(7):
            self.burst_grid.setColumnStretch(col, 1 if col < cols else 0)
        for i, key in enumerate(keys):
            group = self._burst_fields[key]
            self.burst_grid.addWidget(group, i // cols, i % cols)
            group.show()
        self.burst_grid.invalidate()

    def _count_value(self):
        if self.burst_infinite.isChecked():
            return None
        value = parse(self.burst_count.text())
        if not value.is_integer() or not 1 <= value <= 1_000_000:
            raise ValueError("Burst count must be an integer from 1 to 1,000,000.")
        return int(value)

    def _burst_readers(self, base, wave):
        result = {"signal_mode": (lambda: self._signal_mode, base.signal_mode)}
        if self._signal_mode != SignalMode.BURST:
            return result
        kind = BurstType(self.burst_type.currentData())
        source = TriggerSource(self.trigger_source.currentData())
        result["burst_type"] = (lambda: kind, base.burst_type)
        if wave not in (Waveform.PULSE, Waveform.NOISE):
            result["burst_phase_deg"] = (lambda: parse(self.burst_phase.text()), base.burst_phase_deg)
        if kind == BurstType.GATED:
            result["gate_polarity"] = (lambda: GatePolarity(self.gate_polarity.currentData()), base.gate_polarity)
            result["trigger_out"] = (lambda: False, base.trigger_out)
            return result
        result.update(
            trigger_source=(lambda: source, base.trigger_source),
            burst_count=(self._count_value, base.burst_count),
            trigger_delay_s=(self.trigger_delay.value, base.trigger_delay_s),
        )
        if source == TriggerSource.INTERNAL and not self.burst_infinite.isChecked():
            result["burst_period_s"] = (self.burst_period.value, base.burst_period_s)
        if source == TriggerSource.EXTERNAL:
            result["trigger_edge"] = (lambda: TriggerEdge(self.trigger_edge.currentData()), base.trigger_edge)
            result["trigger_out"] = (lambda: False, base.trigger_out)
        else:
            result["trigger_out"] = (lambda: self.trigger_out.currentData() is not None, base.trigger_out)
            if self.trigger_out.currentData() is not None:
                result["trigger_out_edge"] = (lambda: TriggerEdge(self.trigger_out.currentData()), base.trigger_out_edge)
        return result

    def _sweep_readers(self, base):
        if self._signal_mode != SignalMode.SWEEP:
            return {}
        source = TriggerSource(self.trigger_source.currentData())
        result = {
            "sweep_spacing": (lambda: SweepSpacing(self.sweep_spacing.currentData()), base.sweep_spacing),
            "sweep_start_hz": (self.sweep_start.value, base.sweep_start_hz),
            "sweep_stop_hz": (self.sweep_stop.value, base.sweep_stop_hz),
            "sweep_time_s": (self.sweep_time.value, base.sweep_time_s),
            "sweep_marker_enabled": (self.sweep_marker_enabled.isChecked, base.sweep_marker_enabled),
            "trigger_source": (lambda: source, base.trigger_source),
        }
        if self.sweep_marker_enabled.isChecked():
            result["sweep_marker_hz"] = (self.sweep_marker.value, base.sweep_marker_hz)
        if source == TriggerSource.EXTERNAL:
            result["trigger_edge"] = (lambda: TriggerEdge(self.trigger_edge.currentData()), base.trigger_edge)
            result["trigger_out"] = (lambda: False, base.trigger_out)
        else:
            result["trigger_out"] = (lambda: self.trigger_out.currentData() is not None, base.trigger_out)
            if self.trigger_out.currentData() is not None:
                result["trigger_out_edge"] = (lambda: TriggerEdge(self.trigger_out.currentData()), base.trigger_out_edge)
        return result

    def _mod_readers(self, base):
        if self._signal_mode != SignalMode.MODULATION:
            return {}
        kind = ModulationType(self.modulation_type.currentData())
        prefix = kind.value.lower()
        source = ModulationSource(getattr(self, prefix+"_source").currentData())
        readers = {"modulation_type": (lambda: kind, base.modulation_type),
                   prefix+"_source": (lambda: source, getattr(base, prefix+"_source"))}
        if kind == ModulationType.FSK:
            readers["fsk_hop_hz"] = (self.fsk_hop.value, base.fsk_hop_hz)
            if source == ModulationSource.INTERNAL:
                readers["fsk_rate_hz"] = (self.fsk_rate.value, base.fsk_rate_hz)
        else:
            if source == ModulationSource.INTERNAL:
                readers[prefix+"_shape"] = (lambda: ModulationShape(getattr(self,prefix+"_shape").currentData()), getattr(base,prefix+"_shape"))
                readers[prefix+"_frequency_hz"] = (getattr(self,prefix+"_frequency").value, getattr(base,prefix+"_frequency_hz"))
            if kind == ModulationType.AM:
                readers["am_depth_percent"] = (lambda: parse(self.am_depth.text()), base.am_depth_percent)
            else:
                readers["fm_deviation_hz"] = (self.fm_deviation.value, base.fm_deviation_hz)
        return readers

    def _capture_entries(self):
        """Read visible semantic values independently, even if another field is invalid."""
        base = self.simulator.settings
        wave = Waveform(self.shape.currentData())
        readers = {
            "waveform": (lambda: wave, base.waveform),
            "termination": (lambda: Termination(self.load.currentData()), base.termination),
            "sync_enabled": (lambda: self._sync_preference if self._sync_forced else self.sync.isChecked(), base.sync_enabled),
            "inverted": (self.invert.isChecked, base.inverted),
        }
        if wave == Waveform.ARBITRARY:
            readers["arbitrary"] = (self._arbitrary_shape, base.arbitrary)
        readers.update(self._burst_readers(base, wave))
        readers.update(self._sweep_readers(base))
        readers.update(self._mod_readers(base))
        if wave in FREQUENCY_LIMITS and self._signal_mode != SignalMode.SWEEP:
            readers["frequency_hz"] = (self._frequency_hz, base.frequency_hz)
        if wave == Waveform.SQUARE:
            readers["duty_percent"] = (lambda: parse(self.duty.text()), base.duty_percent)
        if wave == Waveform.RAMP:
            readers["symmetry_percent"] = (lambda: parse(self.symmetry.text()), base.symmetry_percent)
        if wave == Waveform.PULSE:
            readers["pulse_width_s"] = (self.width_field.value, base.pulse_width_s)
            readers["edge_time_s"] = (self.edge_field.value, base.edge_time_s)
        if wave == Waveform.DC:
            readers["offset_v"] = (lambda: parse(self.voltage_b.text()), base.offset_v)
        elif self._level_mode == 1:
            readers["high_v"] = (lambda: parse(self.voltage_a.text()), base.offset_v + base.amplitude_vpp/2)
            readers["low_v"] = (lambda: parse(self.voltage_b.text()), base.offset_v - base.amplitude_vpp/2)
        else:
            readers["amplitude_vpp"] = (lambda: parse(self.voltage_a.text()), base.amplitude_vpp)
            readers["offset_v"] = (lambda: parse(self.voltage_b.text()), base.offset_v)
        values, changed, errors = {}, set(), {}
        for name, (reader, old) in readers.items():
            try:
                value = reader()
                if isinstance(value, float) and not isfinite(value):
                    raise ValueError("Enter finite numeric values.")
                values[name] = value
                equal = isclose(value, old, rel_tol=1e-11, abs_tol=1e-15) if isinstance(value, float) else value == old
                if not equal:
                    changed.add(name)
            except (ValueError, TypeError, OverflowError) as exc:
                errors[name] = str(exc)
        return values, changed, errors

    def _read_draft(self, captured=None):
        entries, _, errors = captured if captured is not None else self._capture_entries()
        if errors:
            name, message = next(iter(errors.items()))
            raise GeneratorValidationError(message, name)
        values = dict(entries)
        high = values.pop("high_v", None)
        low = values.pop("low_v", None)
        s = replace(self.simulator.settings, **values)
        if s.waveform == Waveform.ARBITRARY and not self.allow_arbitrary:
            raise GeneratorValidationError("Arbitrary waveform is demo-only in this stage.", "waveform")
        if high is not None:
            s = s.with_levels(high, low)
        return s.validate()

    def _entry_widgets(self, name):
        wave = Waveform(self.shape.currentData())
        high_low = self._level_mode == 1 and wave != Waveform.DC
        if name in ("amplitude_vpp", "offset_v") and high_low:
            return (self.voltage_a, self.voltage_b)
        return {
            "waveform": (self.shape,),
            "arbitrary": (self.arb_kind, self.arb_edit),
            "termination": (self.load,),
            "frequency_hz": (self.frequency.edit, self.period.edit),
            "amplitude_vpp": () if wave == Waveform.DC else (self.voltage_a,),
            "offset_v": (self.voltage_b,),
            "high_v": (self.voltage_a,),
            "low_v": (self.voltage_b,),
            "duty_percent": (self.duty,),
            "symmetry_percent": (self.symmetry,),
            "pulse_width_s": (self.width_field.edit,),
            "edge_time_s": (self.edge_field.edit,),
            "sync_enabled": (self.sync,),
            "inverted": (self.invert,),
            "signal_mode": (self._mode_buttons[self._signal_mode],),
            "burst_type": (self.burst_type,),
            "burst_count": (self.burst_infinite,) if self.burst_infinite.isChecked() else (self.burst_count,),
            "burst_phase_deg": (self.burst_phase,),
            "burst_period_s": (self.burst_period.edit,),
            "trigger_source": (self.trigger_source,),
            "trigger_delay_s": (self.trigger_delay.edit,),
            "trigger_edge": (self.trigger_edge,),
            "trigger_out": (self.trigger_out,),
            "trigger_out_edge": (self.trigger_out,),
            "gate_polarity": (self.gate_polarity,),
            "sweep_spacing": (self.sweep_spacing,),
            "sweep_start_hz": (self.sweep_start.edit,),
            "sweep_stop_hz": (self.sweep_stop.edit,),
            "sweep_time_s": (self.sweep_time.edit,),
            "sweep_marker_enabled": (self.sweep_marker_enabled,),
            "sweep_marker_hz": (self.sweep_marker.edit,),
            "modulation_type": (self.modulation_type,),
            "am_source": (self.am_source,), "am_shape": (self.am_shape,),
            "am_frequency_hz": (self.am_frequency.edit,), "am_depth_percent": (self.am_depth,),
            "fm_source": (self.fm_source,), "fm_shape": (self.fm_shape,),
            "fm_frequency_hz": (self.fm_frequency.edit,), "fm_deviation_hz": (self.fm_deviation.edit,),
            "fsk_source": (self.fsk_source,), "fsk_hop_hz": (self.fsk_hop.edit,), "fsk_rate_hz": (self.fsk_rate.edit,),
        }.get(name, ())

    def _refresh_editor_status(self):
        dirty_widgets = {w for name in self._changed_entries for w in self._entry_widgets(name)}
        invalid_widgets = {w for name in self._invalid_entries for w in self._entry_widgets(name)}
        editors = (self.shape, self.load, self.arb_kind, self.arb_edit, self.frequency.edit, self.period.edit, self.voltage_a, self.voltage_b,
                   self.duty, self.symmetry, self.width_field.edit, self.edge_field.edit, self.sync, self.invert,
                   self.continuous_button, self.burst_button, self.burst_type, self.burst_count,
                   self.burst_infinite, self.burst_phase, self.burst_period.edit, self.trigger_source,
                   self.trigger_delay.edit, self.trigger_edge, self.trigger_out, self.gate_polarity,
                   self.sweep_button, self.sweep_spacing, self.sweep_start.edit, self.sweep_stop.edit,
                   self.sweep_time.edit, self.sweep_marker_enabled, self.sweep_marker.edit,
                   self.modulation_type, self.am_source, self.am_shape, self.am_frequency.edit, self.am_depth,
                   self.fm_source, self.fm_shape, self.fm_frequency.edit, self.fm_deviation.edit,
                   self.fsk_source, self.fsk_hop.edit, self.fsk_rate.edit)
        for editor in editors:
            status = "invalid" if editor in invalid_widgets else "dirty" if editor in dirty_widgets else "clean"
            if editor not in self._mode_buttons.values():
                set_editor_status(editor, status)
        wave = Waveform(self.shape.currentData())
        for mode, widget in self._mode_buttons.items():
            selected = mode == self._signal_mode
            compatible = mode_supported(wave, mode)
            status = "invalid" if not compatible else "dirty" if widget in dirty_widgets else "clean"
            widget.setProperty("generatorEdit", status)
            if not compatible:
                style = (f"QPushButton:disabled {{ background: {themed('#3c2429')}; color: {themed(RED)}; "
                         f"border-color: {themed('#9c4649')}; }}")
            elif selected:
                border = themed("#d6a365") if status == "dirty" else themed("#377c65")
                style = (f"QPushButton {{ background: {themed('#193b33')}; color: {themed('#64d7a7')}; "
                         f"border-color: {border}; }}")
            else:
                style = ""
            if widget.styleSheet() != style:
                widget.setStyleSheet(style)

    def _layout_fields(self, wave):
        sweep = self._signal_mode == SignalMode.SWEEP
        layout_key = (wave, sweep)
        if self._layout_wave == layout_key:
            return
        self._layout_wave = layout_key
        grid = self.field_grid
        # Reuse widgets, not their values; inactive fields remain available if
        # the user returns to this waveform. Remove all hidden layout items.
        for box, _ in self._groups.values():
            grid.removeWidget(box)
            box.hide()
        grid.removeWidget(self.actions)
        self.arb_box.layout().removeWidget(self.actions)
        self.actions.setParent(self.output_card)
        for r in range(4):
            grid.setRowStretch(r, 0)
        if wave == Waveform.DC:
            positions = {"shape": (0, 0), "load": (0, 1), "b": (0, 2)}
            action_pos = (1, 0, 1, 3)
            grid.setRowStretch(1, 1)
        elif sweep and wave in (Waveform.SINE, Waveform.SQUARE, Waveform.RAMP):
            positions = {"shape": (0, 0), "load": (0, 1), "format": (0, 2),
                         "a": (1, 0), "b": (1, 1)}
            if wave in (Waveform.SQUARE, Waveform.RAMP):
                positions["duty" if wave == Waveform.SQUARE else "symmetry"] = (1, 2)
                action_pos = (2, 0, 1, 3)
            else:
                action_pos = (1, 2, 1, 1)
        elif wave == Waveform.NOISE:
            positions = {"shape": (0, 0), "load": (0, 1), "format": (0, 2),
                         "a": (1, 0), "b": (1, 1)}
            action_pos = (1, 2, 1, 1)
        else:
            positions = {"shape": (0, 0), "frequency": (0, 1), "period": (0, 2),
                         "format": (1, 0), "a": (1, 1), "b": (1, 2), "load": (2, 0)}
            if wave == Waveform.ARBITRARY:
                positions["arb"] = (2, 1)
                action_pos = None
            elif wave == Waveform.PULSE:
                positions.update(width=(2, 1), edge=(2, 2))
                action_pos = (3, 0, 1, 3)
            elif wave in (Waveform.SQUARE, Waveform.RAMP):
                positions["duty" if wave == Waveform.SQUARE else "symmetry"] = (2, 1)
                action_pos = (2, 2, 1, 1)
            else:
                action_pos = (2, 1, 1, 2)
        for key, (r, col) in positions.items():
            box = self._groups[key][0]
            grid.addWidget(box, r, col, 1, 2 if key == "arb" else 1)
            box.show()
        if action_pos is None:
            self.arb_box.layout().addWidget(self.actions, 0)
        else:
            grid.addWidget(self.actions, *action_pos, Qt.AlignmentFlag.AlignBottom)
        self.actions.show()
        grid.invalidate()
        # The Pulse Set/Get row is outside the vertical area used for OUTPUT.
        pulse = wave == Waveform.PULSE
        top = self._groups["shape"][1].sizeHint().height() + 1 if pulse else 0
        self.power_layout.setContentsMargins(0, top, 0, 0)
        self.power_layout.setStretch(0, 0 if pulse else 1)
        self.power_layout.setStretch(2, 1)

    def _visibility(self):
        wave = Waveform(self.shape.currentData())
        if wave == Waveform.ARBITRARY:
            self._signal_mode = SignalMode.CONTINUOUS
            self.arb_edit.setVisible(self.arb_kind.currentData() == ArbKind.CUSTOM.value)
            self.arb_kind.setToolTip("Built-in previews are illustrative; stored waveform samples cannot be read back.")
        previous = getattr(self, "_prev_wave", wave)
        # Preserve the voltage offset when toggling DC in high/low mode.
        if self._level_mode == 1 and previous != wave and (previous == Waveform.DC or wave == Waveform.DC):
            self._updating = True
            if wave == Waveform.DC:
                try:
                    offset = (parse(self.voltage_a.text()) + parse(self.voltage_b.text())) / 2
                except ValueError:
                    offset = self.simulator.settings.offset_v
                try:
                    self._dc_previous_amplitude = parse(self.voltage_a.text()) - parse(self.voltage_b.text())
                except ValueError:
                    self._dc_previous_amplitude = self.simulator.settings.amplitude_vpp
                self.voltage_a.setText(f"{self._dc_previous_amplitude:.12g}")
                self.voltage_b.setText(f"{offset:.12g}")
            else:
                try:
                    offset = parse(self.voltage_b.text())
                except ValueError:
                    offset = self.simulator.settings.offset_v
                amp = getattr(self, "_dc_previous_amplitude", self.simulator.settings.amplitude_vpp)
                self.voltage_a.setText(f"{offset+amp/2:.12g}")
                self.voltage_b.setText(f"{offset-amp/2:.12g}")
            self._updating = False
        self._prev_wave = wave
        self._layout_fields(wave)
        self._layout_burst_controls(wave)
        high_low = self._level_mode == 1 and wave != Waveform.DC
        am = self._signal_mode == SignalMode.MODULATION and self.modulation_type.currentData() == ModulationType.AM.value
        self._groups["a"][1].setText(("Carrier high, V" if am else "High level, V") if high_low else ("Carrier amp., Vpp" if am else "Amplitude, Vpp"))
        self._groups["b"][1].setText(("Carrier low, V" if am else "Low level, V") if high_low else "Offset, V")

    def update_draft(self, *_):
        if self._updating:
            return
        self._visibility()
        captured = self._capture_entries()
        _, changed, failures = captured
        invalid = set(failures)
        try:
            draft = self._read_draft(captured)
            error = ""
        except GeneratorValidationError as exc:
            draft = None
            error = str(exc)
            invalid.update(exc.setting_names)
        except (ValueError, TypeError, OverflowError) as exc:
            draft = None
            error = str(exc)
        self._valid_draft = draft
        self._dirty = not same_settings(draft, self.simulator.settings)
        self._changed_entries = changed if self._dirty else set()
        self._invalid_entries = invalid
        self._refresh_editor_status()
        self.applied.setText("Applied: " + describe(self.simulator.settings))
        self.validation.setText(error)
        self.validation.setVisible(bool(error))
        self.validation.setObjectName("error")
        self.validation.style().unpolish(self.validation)
        self.validation.style().polish(self.validation)
        sweep = self._signal_mode == SignalMode.SWEEP
        mod = self._signal_mode == SignalMode.MODULATION
        am = mod and self.modulation_type.currentData() == ModulationType.AM.value
        self.metric_titles["period"].setText("SWEEP TIME" if sweep else "CARRIER PERIOD" if mod else "PERIOD")
        self.metric_titles["high"].setText("MAX HIGH LEVEL" if am else "HIGH LEVEL")
        self.metric_titles["low"].setText("MIN LOW LEVEL" if am else "LOW LEVEL")
        for k, text in (("period", quantity(draft.sweep_time_s if sweep else draft.period_s, TIME_UNITS) if draft else "—"),
                        ("high", f"{draft.output_high_v:.5g} V" if draft else "—"),
                        ("low", f"{draft.output_low_v:.5g} V" if draft else "—"),
                        ("mode", "SWEEP" if sweep else self.modulation_type.currentData() if mod else "BURST" if self._signal_mode == SignalMode.BURST else "CONT.")):
            self.metrics[k].setText(text)
        self.update_state()

    def _preview_settings(self):
        # An enabled output displays the currently applied waveform, NOT the
        # parameters being edited. OFF previews the local draft.
        return self.simulator.settings if self.simulator.output_enabled else self._valid_draft

    def _clear_burst_graph(self):
        for item in self._packet_regions:
            self.plot.removeItem(item)
        self._packet_regions = []
        self._burst_preview_data = None
        self.burst_cursor.hide()

    def _render_burst(self, settings):
        self._clear_burst_graph()
        preview = burst_preview(settings)
        self._burst_preview_data = preview
        self.curve.setData(preview.time_s, preview.voltage_v, connect="finite")
        color = pg.mkColor(themed(BLUE))
        color.setAlpha(32)
        for start, end in preview.packets:
            region = pg.LinearRegionItem(values=(start, end), movable=False,
                                         brush=pg.mkBrush(color), pen=pg.mkPen(None))
            region.setZValue(-10)
            self.plot.addItem(region, ignoreBounds=True)
            self._packet_regions.append(region)

    def _change_preview_kind(self, *_):
        if self._sweep_preview_data is not None:
            self._render_sweep_plot(self._last_preview)
        elif self._mod_preview_data is not None:
            self._render_mod_plot(self._last_preview)
        else:
            return
        self.reset_plot()
        self._refresh_preview()

    def _set_preview_choices(self, settings):
        key = None
        if settings is not None:
            if settings.signal_mode == SignalMode.SWEEP:
                key = "Sweep"
            elif settings.signal_mode == SignalMode.MODULATION:
                key = settings.modulation_type.value
        if key != self._preview_choices_key:
            self._preview_choices_key = key
            choices = ["Envelope", "Waveform"] if key == "AM" else ["Frequency", "Waveform"]
            blocked = self.preview_kind.blockSignals(True)
            self.preview_kind.clear()
            self.preview_kind.addItems(choices)
            self.preview_kind.blockSignals(blocked)
        self.preview_kind.setVisible(key is not None and not self.graph_content.isHidden())

    def _render_mod_plot(self, settings):
        preview = self._mod_preview_data
        view = self.preview_kind.currentText()
        self.mod_lower_curve.hide()
        self.high_line.hide()
        self.low_line.hide()
        if view == "Frequency":
            self.plot.setLabel("left", "Frequency", units="Hz")
            self.curve.setData(preview.time_s, preview.frequency_hz, connect="finite")
        elif view == "Envelope":
            self.plot.setLabel("left", "Voltage", units="V")
            self.curve.setData(preview.time_s, preview.upper_v, connect="finite")
            self.mod_lower_curve.setData(preview.time_s, preview.lower_v, connect="finite")
            self.mod_lower_curve.show()
        else:
            self.plot.setLabel("left", "Voltage", units="V")
            self.curve.setData(preview.waveform_time_s, preview.voltage_v, connect="finite")
            if settings.modulation_type == ModulationType.AM:
                # Draw nominal amplitude bounds, not a measured signal.
                self.high_line.setValue(settings.output_high_v)
                self.low_line.setValue(settings.output_low_v)
            else:
                self.high_line.setValue(settings.high_v)
                self.low_line.setValue(settings.low_v)
            self.high_line.show()
            self.low_line.show()

    def _render_sweep_plot(self, settings):
        preview = self._sweep_preview_data
        frequency_view = self.preview_kind.currentText() == "Frequency"
        if frequency_view:
            self.plot.setLabel("left", "Frequency", units="Hz")
            self.curve.setData(preview.time_s, preview.frequency_hz, connect="finite")
            self.high_line.hide()
            self.low_line.hide()
        else:
            self.plot.setLabel("left", "Voltage", units="V")
            self.curve.setData(preview.waveform_time_s, preview.voltage_v, connect="finite")
            self.high_line.setValue(settings.high_v)
            self.low_line.setValue(settings.low_v)
            self.high_line.show()
            self.low_line.setVisible(settings.high_v != settings.low_v)
        self.sweep_marker_line.setVisible(preview.marker_time_s is not None)
        if preview.marker_time_s is not None:
            self.sweep_marker_line.setValue(preview.marker_time_s)

    def _burst_animation_enabled(self, settings):
        if settings.burst_type == BurstType.GATED:
            return self.simulator.gate_active or self.simulator.burst_status() == "FINISH CYCLE"
        if settings.trigger_source == TriggerSource.INTERNAL:
            return True
        if self._burst_visual_started is None:
            return False
        return (self.simulator.burst_status() in ("DELAY", "BURST ACTIVE")
                or monotonic() - self._burst_visual_started < 3.)

    def _refresh_preview(self):
        sim = self.simulator
        settings = self._preview_settings()
        visible = not self.graph_content.isHidden() and self.isVisible()
        unknown_arb = (settings is not None and settings.waveform == Waveform.ARBITRARY
                       and settings.arbitrary.kind == ArbKind.STORED)
        is_burst = settings is not None and settings.signal_mode == SignalMode.BURST
        is_sweep = settings is not None and settings.signal_mode == SignalMode.SWEEP
        is_mod = settings is not None and settings.signal_mode == SignalMode.MODULATION
        external_input = sim.modulation_input if is_mod and sim.output_enabled and settings.mod_source == ModulationSource.EXTERNAL else 0.
        self._set_preview_choices(None if unknown_arb else settings)
        if settings != self._last_preview or (is_mod and external_input != self._last_mod_input):
            self._phase = 0.0
            self._animation_epoch = monotonic()
            self._last_preview = settings
            self._clear_burst_graph()
            self._sweep_preview_data = None
            self._mod_preview_data = None
            self._last_mod_input = external_input
            self.mod_lower_curve.hide()
            self.sweep_marker_line.hide()
            self.plot.setLabel("left", "Voltage", units="V")
            if settings is None or unknown_arb:
                self.curve.setData([], [])
                self.high_line.hide()
                self.low_line.hide()
            elif is_sweep:
                self._sweep_preview_data = sweep_preview(settings)
                self._render_sweep_plot(settings)
            elif is_mod:
                self._mod_preview_data = modulation_preview(settings, external_input)
                self._render_mod_plot(settings)
            else:
                if is_burst:
                    self._render_burst(settings)
                else:
                    self._draw_preview(settings, 0.0)
                self.high_line.setValue(settings.high_v)
                self.low_line.setValue(settings.low_v)
                self.high_line.show()
                self.low_line.setVisible(settings.high_v != settings.low_v)
            if settings is not None:
                self.reset_plot()
        run = bool(sim.connected and sim.output_enabled and settings is not None
                   and settings.waveform != Waveform.DC and visible and not unknown_arb
                   and (not is_burst or self._burst_animation_enabled(settings))
                   and (not is_sweep or sim.sweep_status() == "SWEEP ACTIVE"))
        if run:
            if not self.animation_timer.isActive():
                self._animation_epoch = monotonic()
                self.animation_timer.start()
        elif self.animation_timer.isActive():
            self.animation_timer.stop()
            self.burst_cursor.hide()
            if settings is not None and not (is_burst or is_sweep or is_mod):
                self._draw_preview(settings, 0.0)
        if not run:
            self.burst_cursor.hide()
        if settings is None:
            note = "Invalid draft"
        else:
            note = ("Disconnected" if not sim.connected else "ON · applied" if sim.output_enabled
                    else "Draft" if self._dirty else "OFF")
            if unknown_arb:
                ref = settings.arbitrary.reference
                note += f" · {ref.name} · {ref.points} pts · samples unavailable"
            elif is_sweep:
                preview = self._sweep_preview_data
                note += " · " + settings.sweep_spacing.value
                if self.preview_kind.currentText() == "Waveform" and preview.truncated:
                    note += " · middle cycles omitted"
                if preview.marker_time_s is not None:
                    note += " · marker " + quantity(preview.marker_time_s, TIME_UNITS)
            elif is_mod:
                note += " · " + settings.modulation_type.value
                if settings.mod_source == ModulationSource.EXTERNAL:
                    note += " · held simulated input"
                if self.preview_kind.currentText() == "Waveform" and self._mod_preview_data.short_window:
                    note += " · short carrier window"
                if self._mod_preview_data.illustrative:
                    note += " · illustrative preview"
                if run:
                    note += " · slow preview"
            elif is_burst:
                note += " · " + self._burst_preview_data.note
                if run:
                    note += " · slow preview"
            elif settings.waveform == Waveform.ARBITRARY:
                if unknown_arb:
                    ref = settings.arbitrary.reference
                    note += f" · {ref.name} · {ref.points} pts · samples unavailable"
                else:
                    note += (" · local custom samples" if settings.arbitrary.kind == ArbKind.CUSTOM
                             else " · approximate built-in shape")
            elif settings.waveform == Waveform.NOISE:
                note += " · illustrative noise"
            elif settings.waveform == Waveform.PULSE:
                note += " · pulse model"
            elif settings.waveform == Waveform.DC:
                note += " · DC"
            if settings.waveform == Waveform.ARBITRARY and not unknown_arb and (is_burst or is_sweep or is_mod):
                note += " · local custom samples" if settings.arbitrary.kind == ArbKind.CUSTOM else " · approximate built-in shape"
            if run and not (is_burst or is_sweep or is_mod):
                note += " · slow animation"
            note += " · not measured"
        self.preview_note.setText(note)
        self._fit_preview_header()
        self.preview_note.setToolTip(
            "Calculated waveform, not a measurement. Burst shading marks calculated packet intervals. "
            "Burst cursor is a slow visualization; Sweep cursor follows the simulator clock at GUI refresh rate. "
            "Sweep uses nominal continuous interpolation, not firmware DDS steps. Large sweeps omit middle cycles. "
            "Modulation is a nominal formula; external input is a held simulated value. "
            "Pulse edges, noise and gate timing are illustrative.")

    def _draw_preview(self, settings, phase):
        preview = waveform_preview(settings, phase_cycles=phase)
        self.curve.setData(preview.time_s, preview.voltage_v, connect="finite")

    def _animate(self):
        if not (self.isVisible() and not self.graph_content.isHidden()
                and self.simulator.connected and self.simulator.output_enabled):
            self.animation_timer.stop()
            self.burst_cursor.hide()
            return
        settings = self.simulator.settings
        if settings.signal_mode == SignalMode.SWEEP:
            if self.simulator.sweep_status() != "SWEEP ACTIVE":
                self._refresh_preview()
                self._update_burst_runtime()
                return
            self.burst_cursor.setValue(self.simulator.sweep_position_s())
            self.burst_cursor.show()
            return
        if settings.signal_mode == SignalMode.MODULATION:
            p = self._mod_preview_data
            if p is None:
                self._refresh_preview()
                return
            end = p.waveform_time_s[-1] if self.preview_kind.currentText() == "Waveform" else p.time_s[-1]
            self.burst_cursor.setValue(((monotonic()-self._animation_epoch)/3 % 1.)*end)
            self.burst_cursor.show()
            return
        if settings.signal_mode == SignalMode.BURST:
            if not self._burst_animation_enabled(settings):
                self._refresh_preview()
                return
            elapsed = monotonic() - (self._burst_visual_started if self._burst_visual_started is not None
                                     else self._animation_epoch)
            self.burst_cursor.setValue((elapsed / 3. % 1.) * self._burst_preview_data.time_s[-1])
            self.burst_cursor.show()
            return
        self._phase = ((monotonic() - self._animation_epoch) * .7) % 1.0
        self._draw_preview(settings, self._phase)

    def _update_burst_runtime(self):
        # Shared runtime UI (timer name retained for prior regressions).
        sim = self.simulator
        s = sim.settings
        is_burst = self._signal_mode == SignalMode.BURST
        is_sweep = self._signal_mode == SignalMode.SWEEP
        is_mod = self._signal_mode == SignalMode.MODULATION
        applied = s.signal_mode in (SignalMode.BURST, SignalMode.SWEEP, SignalMode.MODULATION)
        kind = BurstType(self.burst_type.currentData())
        source = TriggerSource(self.trigger_source.currentData())
        show_trigger = (is_sweep or (is_burst and kind == BurstType.TRIGGERED)) and source != TriggerSource.INTERNAL
        show_gate = is_burst and kind == BurstType.GATED
        self.trigger_button.setVisible(show_trigger)
        self.gate_button.setVisible(show_gate)
        if self.burst_runtime.isHidden():
            self.burst_runtime.show()
        status = (sim.sweep_status() if s.signal_mode == SignalMode.SWEEP else
                  sim.modulation_status() if s.signal_mode == SignalMode.MODULATION else sim.burst_status())
        if not sim.output_enabled:
            text = "OFF"
        elif s.signal_mode != self._signal_mode:
            text = "Not applied"
        else:
            text = status
        if self.burst_runtime.text() != text:
            self.burst_runtime.setText(text)
            self._fit_mode_header()
        ready = sim.connected and sim.output_enabled and s.signal_mode == self._signal_mode and not self._dirty
        self.trigger_button.setText("Trigger" if source == TriggerSource.BUS else "Simulate trigger")
        self.trigger_button.setEnabled(bool(ready and show_trigger and status == "WAIT TRIGGER"))
        self.gate_button.setText("Gate OFF" if sim.gate_active else "Gate ON")
        self.gate_button.setEnabled(bool(ready and show_gate))
        mod_kind = ModulationType(self.modulation_type.currentData())
        mod_source = ModulationSource(getattr(self,mod_kind.value.lower()+"_source").currentData())
        show_external = is_mod and mod_source == ModulationSource.EXTERNAL
        show_fsk = show_external and mod_kind == ModulationType.FSK
        self.mod_input_box.setVisible(show_external and not show_fsk)
        self.fsk_input_button.setVisible(show_fsk)
        self.runtime_controls.setVisible(show_trigger or show_gate or show_external)
        self.mod_input.setEnabled(bool(ready and show_external and not show_fsk))
        self.fsk_input_button.setEnabled(bool(ready and show_fsk))
        # Display external input only for the applied external mode; changing
        # a draft must not change the simulator's held input.
        same_external = (sim.output_enabled and show_external
                         and s.signal_mode == SignalMode.MODULATION
                         and s.modulation_type == mod_kind
                         and s.mod_source == ModulationSource.EXTERNAL)
        value = sim.modulation_input if same_external else 0.
        if show_external and not show_fsk and self.mod_input.value() != value:
            blocked = self.mod_input.blockSignals(True)
            self.mod_input.setValue(value)
            self.mod_input.blockSignals(blocked)
        if show_fsk:
            self.fsk_input_button.setText("Sim input HIGH" if value == 1. else "Sim input LOW")
        if sim.connected and sim.output_enabled and applied:
            if not self.burst_status_timer.isActive():
                self.burst_status_timer.start()
        elif self.burst_status_timer.isActive():
            self.burst_status_timer.stop()

    def change_mod_input(self, value):
        if self._updating or self._dirty:
            return
        s = self.simulator.settings
        if (not self.simulator.output_enabled or s.signal_mode != SignalMode.MODULATION
                or s.mod_source != ModulationSource.EXTERNAL or s.modulation_type == ModulationType.FSK):
            return
        self.simulator.set_modulation_input(value)
        self._refresh_preview()

    def toggle_fsk_input(self, *_):
        if self._dirty or not self.simulator.output_enabled:
            return
        s = self.simulator.settings
        if s.signal_mode != SignalMode.MODULATION or s.modulation_type != ModulationType.FSK or s.mod_source != ModulationSource.EXTERNAL:
            return
        self.simulator.set_modulation_input(0. if self.simulator.modulation_input else 1.)
        self._update_burst_runtime()
        self._refresh_preview()

    def fire_trigger(self, *_):
        if self._dirty:
            return
        source = TriggerSource(self.trigger_source.currentData())
        if self.simulator.trigger(source):
            self._burst_visual_started = monotonic()
            self.notice.emit("Demo: trigger accepted (no hardware).")
            self._refresh_preview()
        else:
            self.notice.emit("Demo: instrument busy; trigger ignored.")
        self._update_burst_runtime()

    def toggle_gate(self, *_):
        if self._dirty:
            return
        active = not self.simulator.gate_active
        self.simulator.set_gate(active)
        self._burst_visual_started = monotonic() if active else None
        self.notice.emit("Demo: simulated gate " + ("active" if active else "inactive") + ".")
        self._update_burst_runtime()
        self._refresh_preview()

    def showEvent(self, event):
        super().showEvent(event)
        if hasattr(self, "animation_timer") and not self._updating:
            self._refresh_preview()

    def hideEvent(self, event):
        super().hideEvent(event)
        if hasattr(self, "animation_timer"):
            self.animation_timer.stop()

    def reset_plot(self, *_):
        self.plot.getViewBox().autoRange(padding=.06)

    def apply_theme(self):
        self.plot.setBackground(themed(CARD))
        for axis in ("left", "bottom"):
            self.plot.getAxis(axis).setPen(pg.mkPen(themed(MUTED)))
            self.plot.getAxis(axis).setTextPen(pg.mkPen(themed(FG)))
        self.curve.setPen(pg.mkPen(themed(BLUE), width=2))
        self.mod_lower_curve.setPen(pg.mkPen(themed(BLUE), width=2))
        pen = pg.mkPen(themed(MUTED), width=1, style=Qt.PenStyle.DashLine)
        self.high_line.setPen(pen)
        self.low_line.setPen(pen)
        self.burst_cursor.setPen(pg.mkPen(themed("#d6a365"), width=2))
        self.sweep_marker_line.setPen(pg.mkPen(themed("#429d83"), width=2, style=Qt.PenStyle.DashLine))
        for b, icon in ((self.save_button, "save"), (self.recall_button, "recall"), (self.refresh_button, "refresh")):
            b.setIcon(action_icon(icon))
        # Exact width of the button row, including both inter-button gaps.
        buttons = (self.save_button, self.recall_button, self.refresh_button)
        for b in buttons:
            b.setFixedWidth(b.sizeHint().width())
        self.slot.setFixedWidth(sum(b.width() for b in buttons) + 2 * self.memory_actions.spacing())
        if self._burst_preview_data is not None and self._last_preview is not None:
            self._render_burst(self._last_preview)
        self._refresh_editor_status()
        self.update_state()
        # Theme/font/icon changes may alter the exact fixed button-row width.
        self.memory_card.layout().invalidate()
        self.fit_width(self._available_width)

    def update_state(self):
        sim = self.simulator
        kind = "on" if sim.output_enabled else "off" if sim.connected else "unknown"
        state = "OUTPUT ON" if sim.output_enabled else "OUTPUT OFF" if sim.connected else "DISCONNECTED"
        self.indicator.set_status(state, kind)
        self.power.update_appearance(state, kind)
        self.power.setEnabled(sim.connected and (sim.output_enabled or not self._dirty))
        arb_transition = (sim.settings.waveform == Waveform.ARBITRARY or
                          (self._valid_draft is not None and self._valid_draft.waveform == Waveform.ARBITRARY))
        self.set_button.setEnabled(sim.connected and self._valid_draft is not None
                                   and not (arb_transition and sim.output_enabled))
        self.set_button.setToolTip("Switch OUTPUT OFF before applying ARB settings." if arb_transition and sim.output_enabled else "")
        self.get_button.setEnabled(sim.connected)
        self.save_button.setEnabled(sim.connected and not sim.output_enabled and not self._dirty)
        self.recall_button.setEnabled(sim.connected and not sim.output_enabled and
                                      self.slot.currentData() is not None and sim.slots.get(self.slot.currentData()) is not None)
        self.refresh_button.setEnabled(sim.connected)
        if not sim.output_enabled:
            self._burst_visual_started = None
        self._update_burst_runtime()
        self._refresh_preview()
        self.changed.emit()

    def apply(self, *_):
        if self._valid_draft is None or not self.set_button.isEnabled():
            return
        if not same_settings(self._valid_draft, self.simulator.settings):
            self._burst_visual_started = None
        self.simulator.apply(self._valid_draft)
        self.load_settings(self.simulator.get())
        self.notice.emit("Demo: settings applied. Output state unchanged.")

    def get(self, *_):
        self.load_settings(self.simulator.get())
        self.notice.emit("Demo: applied settings read back.")

    def toggle_output(self, *_):
        if not self.simulator.output_enabled and self._dirty:
            return
        self._burst_visual_started = None
        self.simulator.set_output(not self.simulator.output_enabled)
        self.update_state()
        self.notice.emit("Demo: OUTPUT " + ("ON" if self.simulator.output_enabled else "OFF") + " — no hardware.")

    def refresh_slots(self, *_):
        selected = self.slot.currentData() or 1
        blocked = self.slot.blockSignals(True)
        self.slot.clear()
        for n, s in self.simulator.slots.items():
            self.slot.addItem(f"Slot {n} · {s.modulation_type.value if s and s.signal_mode == SignalMode.MODULATION else s.signal_mode.value if s and s.signal_mode == SignalMode.SWEEP else s.waveform.value if s else 'Empty'}", n)
        self.slot.setCurrentIndex(self.slot.findData(selected))
        self.slot.blockSignals(blocked)
        self.update_slot()

    def update_slot(self, *_):
        s = self.simulator.slots.get(self.slot.currentData())
        self.slot_detail.setText(describe(s) if s else "Empty slot")
        self.update_state()

    def save(self, *_):
        if self._dirty:
            return
        self.simulator.save(self.slot.currentData())
        self.refresh_slots()
        self.notice.emit("Demo: configuration saved in memory.")

    def recall(self, *_):
        if self.simulator.slots.get(self.slot.currentData()) is None:
            return
        self.load_settings(self.simulator.recall(self.slot.currentData()))
        self.notice.emit("Demo: configuration recalled; output remains OFF.")


class GeneratorDemoWindow(QMainWindow):
    """Dedicated prototype shell: no discovery, serial I/O, or PSU manager."""
    def __init__(self, parent=None, *, connection_store=None):
        super().__init__(parent)
        self.connection_store = connection_store
        self.connection_settings = self._read_connection_settings("COM19")
        self.active_connection_settings = self.connection_settings
        self.sim = GeneratorSimulator()
        self.sim.connect()
        self.setWindowTitle("PowerSupplyControl — 33250A DEMO")
        self.resize(1050, 730)
        self.setMinimumSize(840, 550)
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        toolbar = QFrame()
        toolbar.setObjectName("toolbar")
        top = QVBoxLayout(toolbar)
        top.setContentsMargins(15, 10, 15, 10)
        top.setSpacing(7)
        title = QHBoxLayout()
        title.addWidget(label("Power Supply Control", "appTitle"))
        title.addWidget(label("DEMO", "warning"))
        title.addStretch()
        self.count = label("1 device connected", "muted")
        title.addWidget(self.count)
        top.addLayout(title)
        controls = QHBoxLayout()
        controls.addWidget(label("RS-232", "muted"))
        self.demo_port = ElidedLabel()
        self.demo_port.setText("COM19 — Simulated 33250A")
        controls.addWidget(self.demo_port, 1)
        self.connection_summary = label("", "muted")
        controls.addWidget(self.connection_summary)
        self.settings_button = button("Settings", self.open_connection_settings)
        controls.addWidget(self.settings_button)
        self.connect_button = button("Connect", self.connect_sim, True)
        self.disconnect_button = button("Disconnect", self.disconnect_sim)
        controls.addWidget(self.connect_button)
        controls.addWidget(self.disconnect_button)
        controls.addSpacing(9)
        self.theme = NoWheelCombo()
        self.theme.addItems(["Light", "Dark"])
        self.theme.setCurrentText(current_theme().title())
        controls.addWidget(label("Theme", "muted"))
        controls.addWidget(self.theme)
        top.addLayout(controls)
        outer.addWidget(toolbar)

        row = QHBoxLayout()
        row.setSpacing(0)
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(176)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(8, 12, 8, 10)
        side.setSpacing(8)
        side.addWidget(label("DEVICES", "muted"))
        self.device_card, device_layout = card()
        dev = QHBoxLayout()
        dev.addWidget(label("33250A", "section"), 1)
        self.side_indicator = OutputIndicator()
        dev.addWidget(self.side_indicator)
        device_layout.addLayout(dev)
        device_layout.addWidget(label("COM19 · RS-232", "muted"))
        self.side_output = label("Output OFF")
        device_layout.addWidget(self.side_output)
        self.side_values = label("", "muted", True)
        device_layout.addWidget(self.side_values)
        side.addWidget(self.device_card)
        side.addWidget(label("CONNECTION STATUS", "muted"))
        self.connection_status = label("Connected · simulator", "success", True)
        side.addWidget(self.connection_status)
        side.addStretch()
        side.addWidget(label("No physical ports are opened.\nNo measurements are collected.", "muted", True))
        row.addWidget(sidebar)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.panel = GeneratorPanel(self.sim)
        self.scroll.setWidget(self.panel)
        row.addWidget(self.scroll, 1)
        outer.addLayout(row, 1)
        footer = QHBoxLayout()
        footer.setContentsMargins(11, 5, 11, 5)
        self.status = label("33250A simulator ready. No hardware communication.", "muted", True)
        footer.addWidget(self.status, 1)
        footer.addWidget(label(f"v{__version__}", "muted"))
        outer.addLayout(footer)
        self.panel.changed.connect(self.update_card)
        self.panel.notice.connect(self.status.setText)
        self.theme.currentTextChanged.connect(self.change_theme)
        self.update_card()
        self.panel.fit_width(self.width() - 176)

    def _read_connection_settings(self, port):
        if self.connection_store is not None:
            try:
                raw = self.connection_store.value(f"generator_demo_serial_settings/{port}", "", type=str)
                if raw:
                    data = json.loads(raw)
                    data["port"] = port
                    return GeneratorSerialSettings(**data)
            except (ValueError, TypeError, KeyError):
                pass
        return GeneratorSerialSettings(port)

    def open_connection_settings(self, *_):
        from .window import SettingsDialog
        dialog = SettingsDialog(self.connection_settings, False, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.apply_connection_settings(dialog.values())

    def apply_connection_settings(self, settings):
        if not isinstance(settings, GeneratorSerialSettings) or settings.port != self.connection_settings.port:
            raise ValueError("Settings must refer to the simulated generator port.")
        self.connection_settings = settings
        saved = True
        if self.connection_store is not None:
            self.connection_store.setValue(f"generator_demo_serial_settings/{settings.port}", json.dumps(asdict(settings)))
            self.connection_store.sync()
            saved = self.connection_store.status() == QSettings.Status.NoError
        self.update_card()
        self.status.setText(("Demo settings saved." if saved else "Settings updated, but could not be saved.")
                            + (" Reconnect to apply." if self.sim.connected else ""))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "panel"):
            self.panel.fit_width(self.width() - 176)

    def update_card(self):
        sim = self.sim
        settings = self.active_connection_settings if sim.connected else self.connection_settings
        self.connection_summary.setText(f"{settings.baudrate} · {settings.framing} · {settings.handshake}")
        self.connection_summary.setToolTip(f"Demo connection · Polling {settings.polling_delay_ms} ms (prepared, not real I/O)")
        self.panel.metadata.setText(f"Agilent Technologies · {settings.port} · RS-232 (simulated)\n"
                                    f"80 MHz Function / Arbitrary Waveform Generator · {settings.baudrate} {settings.framing}")
        self.device_card.setVisible(sim.connected)
        self.count.setText("1 device connected" if sim.connected else "0 devices connected")
        self.connect_button.setEnabled(not sim.connected)
        self.disconnect_button.setEnabled(sim.connected)
        self.side_output.setText("Output ON" if sim.output_enabled else "Output OFF")
        self.side_output.setObjectName("success" if sim.output_enabled else "error")
        self.side_output.style().unpolish(self.side_output)
        self.side_output.style().polish(self.side_output)
        self.side_indicator.set_status(self.side_output.text(), "on" if sim.output_enabled else "off")
        self.side_values.setText(describe(sim.settings))
        self.connection_status.setText("Connected · simulator" if sim.connected else "Disconnected")
        self.panel.setEnabled(sim.connected)
        self.panel.fit_width(self.width() - 176)

    def connect_sim(self, *_):
        self.active_connection_settings = self.connection_settings
        self.panel.load_settings(self.sim.connect())
        self.status.setText("Simulated instrument connected.")

    def disconnect_sim(self, *_):
        self.sim.disconnect()
        self.panel.update_state()
        self.status.setText("Simulated instrument disconnected.")

    def change_theme(self, mode):
        apply_theme(QApplication.instance(), mode.lower())
        self.panel.apply_theme()
        self.side_indicator.update()

    def closeEvent(self, event):
        self.sim.disconnect()
        self.panel.animation_timer.stop()
        self.panel.burst_status_timer.stop()
        super().closeEvent(event)
