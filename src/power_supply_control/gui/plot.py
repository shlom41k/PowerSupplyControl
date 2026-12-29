"""Device-local recording controls and synchronized PC-time measurement graphs."""
from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from threading import Event
from math import ceil, floor, isfinite
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QDateTime, QPoint, QPointF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import (
    QBoxLayout, QButtonGroup, QCheckBox, QComboBox, QDateTimeEdit, QDialog, QFileDialog, QHBoxLayout,
    QDialogButtonBox, QFormLayout, QLabel, QLayout, QLineEdit, QMessageBox, QPushButton, QRadioButton, QSlider, QSizePolicy, QVBoxLayout, QWidget, QToolButton,
)

from ..recording import BLOCK_ROWS, COLUMNS, export_csv, graph_events, marker_caption, marker_label_ids
from ..csv_recording import load_offline_csv, ImportCancelled
from ..sequence_csv import CsvSequenceRecording
from ..offline_analysis import CursorPoint, UserMarker, delta_text, CHANNEL_UNITS, MAX_MARKER_CAPTION
from .theme import BLUE, GREEN, POWER, MUTED, OFF_RED, themed, set_property
from .widgets import compact_button, action_icon

CHANNELS = (
    ("voltage", "Voltage", "V", BLUE, 1),
    ("current", "Current", "A", GREEN, 2),
    ("power", "Power", "W", POWER, 3),
)
INTERVALS = (
    ("10 s", 10), ("30 s", 30), ("1 min", 60), ("5 min", 300),
    ("15 min", 900), ("30 min", 1800), ("1 hour", 3600),
    ("6 hours", 21600), ("12 hours", 43200), ("24 hours", 86400),
)
POINT_BUDGET = 4500
Y_SLIDER_STEPS = 10000
Y_LIMIT = 1e13
Y_MIN_SPAN = 1e-12
CURSOR_A = "#e8c67c"
CURSOR_B = "#c49af5"
USER_MARKER = "#49d3dc"


def csv_destination(parent, path):
    """Confirm an overwrite if automatic suffix insertion hid it from Qt."""
    if Path(path).suffix:
        return path
    target = path + ".csv"
    if Path(target).exists():
        answer = QMessageBox.question(parent, "Replace CSV?",
                                      f"Replace the existing file?\n{target}",
                                      QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                      QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return None
    return target


class _YLimitEdit(QLineEdit):
    """Apply the Y range without propagating Return to a dialog default button."""
    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.returnPressed.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class CompactPlotWidget(pg.PlotWidget):
    """The default QGraphicsView size hint is too tall for three stacked plots."""
    def sizeHint(self):
        return QSize(520, 118)

    def minimumSizeHint(self):
        return QSize(160, 118)


class PcTimeAxis(pg.DateAxisItem):
    """System-local wall time on the axis; UTC epoch seconds remain the data key."""
    def tickStrings(self, values, scale, spacing):
        result = []
        for value in values:
            try:
                dt = datetime.fromtimestamp(round(value*1000)/1000 if spacing < 1 else value)
                if spacing < 1:
                    result.append(dt.strftime("%H:%M:%S.%f")[:-3])
                elif spacing < 60:
                    result.append(dt.strftime("%H:%M:%S"))
                elif spacing < 86400:
                    result.append(dt.strftime("%d.%m %H:%M"))
                else:
                    result.append(dt.strftime("%d.%m.%Y"))
            except (OverflowError, OSError, ValueError):
                result.append("")
        return result


def data_array(snapshot):
    return np.frombuffer(snapshot.data, dtype=np.float64).reshape(-1, COLUMNS)


def filtered_rows(rows, lo, hi):
    if not len(rows):
        return rows
    times = rows[:, 0]
    if np.all(times[1:] >= times[:-1]):
        left = np.searchsorted(times, lo, side="left")
        right = np.searchsorted(times, hi, side="right")
        return rows[left:right]
    return rows[(times >= lo) & (times <= hi)]


def envelope_indices(rows, column, budget=POINT_BUDGET):
    """Peak envelope at original sample timestamps; preserve edges of every segment."""
    n = len(rows)
    if n <= budget:
        return np.arange(n, dtype=np.intp)
    chunk = max(2, ceil(n / max(1, budget//2)))
    full = n//chunk
    y = rows[:, column]
    blocks = y[:full*chunk].reshape(full, chunk)
    offsets = np.arange(full, dtype=np.intp)*chunk
    parts = [np.array([0, n-1], dtype=np.intp),
             offsets+blocks.argmin(axis=1), offsets+blocks.argmax(axis=1)]
    if full*chunk < n:
        tail = y[full*chunk:]
        parts.append(full*chunk+np.array([tail.argmin(), tail.argmax()], dtype=np.intp))
    changes = np.flatnonzero(rows[:-1, 4] != rows[1:, 4])
    if len(changes):
        parts.extend((changes, changes+1))
    return np.unique(np.concatenate(parts))



def preview_rows(view, lo, hi, cache):
    """Bounded main-window representation; retain exact count and real extrema.
    
    Only the selected time window is inspected. Full sealed chunks reuse their
    per-channel envelope; the mutable tail and partial boundary chunks do not.
    """
    blocks = [b for b in view.blocks if b.last >= lo and b.first <= hi]
    total = sum(b.count for b in blocks)
    budget = max(8, min(POINT_BUDGET, 2*POINT_BUDGET//max(1, len(blocks))))
    pieces, count = [], 0
    for block in blocks:
        rows = np.frombuffer(block.data, dtype=np.float64).reshape(-1, COLUMNS)
        whole = lo <= block.first and block.last <= hi
        if not whole:
            rows = filtered_rows(rows, lo, hi)
        count += len(rows)
        if total > POINT_BUDGET and len(rows) > budget:
            key = (block, budget)
            chosen = cache.get(key) if whole and block.count == BLOCK_ROWS else None
            if chosen is None:
                indices = np.unique(np.concatenate([envelope_indices(rows, col, budget)
                                                    for col in (1, 2, 3)]))
                chosen = rows[indices]
                if whole and block.count == BLOCK_ROWS:
                    cache[key] = chosen
            rows = chosen
        if len(rows):
            pieces.append(rows)
    # Drop old blocks (e.g. CLEAR or changed range) and old envelope budgets.
    # Cached candidates are compact; never retain obsolete raw history.
    valid = set(blocks)
    for key in tuple(cache):
        if key[0] not in valid or key[1] != budget:
            del cache[key]
    result = np.concatenate(pieces) if pieces else np.empty((0, COLUMNS))
    return result, count

def connectivity(rows):
    """Curve mask: do not join unrelated segments or backwards/equal timestamps."""
    result = np.zeros(len(rows), dtype=bool)
    if len(rows) > 1:
        result[:-1] = (rows[:-1, 4] == rows[1:, 4]) & (rows[1:, 0] > rows[:-1, 0])
    return result



class OverlayViewBox(pg.ViewBox):
    """Passive overlay. Only the primary ViewBox handles mouse navigation."""
    def __init__(self):
        super().__init__(enableMenu=False)
        self.disableAutoRange()
        self.setMouseEnabled(x=False, y=False)
        self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)

    def mouseDragEvent(self, event, axis=None):
        event.ignore()

    def mouseClickEvent(self, event):
        event.ignore()

    def wheelEvent(self, event, axis=None):
        event.ignore()


def _crosshair(view, color):
    horizontal = pg.InfiniteLine(angle=0, movable=False,
                                 pen=pg.mkPen(themed(color), width=1.1, style=Qt.PenStyle.DashLine))
    marker = pg.ScatterPlotItem(size=9, pen=pg.mkPen(themed(color), width=2),
                                brush=pg.mkBrush(themed("#19212b")))
    for item in (horizontal, marker):
        view.addItem(item, ignoreBounds=True)
        item.setZValue(25)
        item.hide()
    return horizontal, marker


def _style_crosshair(pair, color):
    horizontal, marker = pair
    horizontal.setPen(pg.mkPen(themed(color), width=1.1, style=Qt.PenStyle.DashLine))
    marker.setPen(pg.mkPen(themed(color), width=2))
    marker.setBrush(pg.mkBrush(themed("#19212b")))


def _archive_cursor_line(name):
    color = themed(CURSOR_A if name == "A" else CURSOR_B)
    style = Qt.PenStyle.DashLine if name == "A" else Qt.PenStyle.DashDotLine
    line = pg.InfiniteLine(angle=90, movable=True,
                           pen=pg.mkPen(color, width=1.5, style=style),
                           hoverPen=pg.mkPen(color, width=2.5),
                           label=name, labelOpts={"color": color,
                                                   "position": .96 if name == "A" else .88})
    line.setZValue(20 if name == "A" else 21)
    line.hide()
    return line


def _style_archive_line(line, name):
    color = themed(CURSOR_A if name == "A" else CURSOR_B)
    style = Qt.PenStyle.DashLine if name == "A" else Qt.PenStyle.DashDotLine
    line.setPen(pg.mkPen(color, width=1.5, style=style))
    line.setHoverPen(pg.mkPen(color, width=2.5))
    line.label.setColor(color)


class CombinedPlot(CompactPlotWidget):
    """Physical units on three independent Y axes, shared PC-time X axis."""
    def __init__(self):
        super().__init__(axisItems={"bottom": PcTimeAxis(orientation="bottom")},
                         background=themed("#19212b"))
        item = self.getPlotItem()
        item.setMenuEnabled(False)
        item.hideButtons()
        item.showGrid(x=True, y=False, alpha=.20)
        item.getAxis("bottom").setHeight(24)
        primary = item.vb
        primary.disableAutoRange()
        primary.setLimits(xMin=-2208988800.0, xMax=4102444800.0, minXRange=.01)
        primary.setMouseEnabled(x=True, y=False)
        current, power = OverlayViewBox(), OverlayViewBox()
        item.scene().addItem(current)
        item.scene().addItem(power)
        item.showAxis("right")
        power_axis = pg.AxisItem(orientation="right")
        item.layout.addItem(power_axis, 2, 3)
        self.views = {"voltage": primary, "current": current, "power": power}
        self.axes = {"voltage": item.getAxis("left"), "current": item.getAxis("right"),
                     "power": power_axis}
        self.curves, self.dots, self.crosshairs, self.crosshairs_b = {}, {}, {}, {}
        for key, title, unit, color, _ in CHANNELS:
            axis = self.axes[key]
            axis.unlinkFromView()
            axis.linkToView(self.views[key])
            axis.enableAutoSIPrefix(False)
            axis.setWidth(74)
            axis.setLabel(title, units=unit, color=themed(color), **{"font-size": "10pt"})
            curve = pg.PlotDataItem(pen=pg.mkPen(themed(color), width=1.7), connect="finite")
            curve.setDownsampling(ds=1, auto=False)
            dots = pg.ScatterPlotItem(pen=None, brush=pg.mkBrush(themed(color)), size=4)
            self.views[key].addItem(curve)
            self.views[key].addItem(dots, ignoreBounds=True)
            self.curves[key], self.dots[key] = curve, dots
            self.crosshairs[key] = _crosshair(self.views[key], color)
            self.crosshairs_b[key] = _crosshair(self.views[key], CURSOR_B)
        self.cursor = _archive_cursor_line("A")
        self.cursor_b = _archive_cursor_line("B")
        for line in (self.cursor, self.cursor_b):
            primary.addItem(line, ignoreBounds=True)
        primary.sigResized.connect(self._align_overlays)
        primary.sigXRangeChanged.connect(self._align_overlays)
        self.apply_theme()
        self._align_overlays()

    def _align_overlays(self, *_):
        primary = self.views["voltage"]
        span = primary.viewRange()[0]
        for key in ("current", "power"):
            view = self.views[key]
            view.setGeometry(primary.sceneBoundingRect())
            view.setXRange(*span, padding=0)

    def set_x(self, span):
        self.views["voltage"].setXRange(*span, padding=0)
        self._align_overlays()

    def set_y(self, key, span):
        self.views[key].setYRange(*span, padding=0)

    def set_channel_visible(self, key, shown):
        self.curves[key].setVisible(shown)
        self.dots[key].setVisible(shown)
        self.axes[key].setVisible(shown)

    def apply_theme(self):
        self.setBackground(themed("#19212b"))
        bottom = self.getPlotItem().getAxis("bottom")
        bottom.setTextPen(pg.mkPen(themed(MUTED)))
        bottom.setPen(pg.mkPen(themed("#455568")))
        for key, title, unit, color, _ in CHANNELS:
            ink = themed(color)
            axis = self.axes[key]
            axis.setTextPen(pg.mkPen(ink))
            axis.setPen(pg.mkPen(ink))
            axis.setLabel(title, units=unit, color=ink, **{"font-size": "10pt"})
            self.curves[key].setPen(pg.mkPen(ink, width=1.7))
            self.dots[key].setBrush(pg.mkBrush(ink))
            _style_crosshair(self.crosshairs[key], color)
            _style_crosshair(self.crosshairs_b[key], CURSOR_B)
        _style_archive_line(self.cursor, "A")
        _style_archive_line(self.cursor_b, "B")

    def dispose(self):
        primary = self.views["voltage"]
        primary.sigResized.disconnect(self._align_overlays)
        primary.sigXRangeChanged.disconnect(self._align_overlays)
        item = self.getPlotItem()
        scene = item.scene()
        for key in ("current", "power"):
            self.axes[key].unlinkFromView()
            if key == "power":
                item.layout.removeItem(self.axes[key])
                self.axes[key].close()
            view = self.views[key]
            view.close()
            scene.removeItem(view)
        self.close()


def _button(text, callback, name=None):
    b = QPushButton(text)
    if name:
        b.setObjectName(name)
    b.clicked.connect(callback)
    return compact_button(b)


def _muted(text):
    widget = QLabel(text)
    widget.setObjectName("muted")
    widget.setTextFormat(Qt.TextFormat.PlainText)
    return widget


class GraphPanel(QWidget):
    """Reusable plot panel. Never owns a transport or reads SCPI."""
    collapseChanged = Signal(bool)

    def __init__(self, parent=None, *, archive=False, notify=None):
        super().__init__(parent)
        self.archive = archive
        self.collapsed = False
        self.notify = notify or (lambda *args: None)
        self.session = None
        self.file_recording = None
        self._file_marker_binding = None
        self._file_marker_cache = ()
        self.combined_mode = False
        self.model = ""
        self.port = ""
        self.revision = None
        self.rows = np.empty((0, COLUMNS))
        self.filtered = self.rows
        self._recording_view = None
        self._archive_snapshot = None
        self._preview_cache = {}
        self._count = self._filtered_count = 0
        self.events = ()
        self._event_items = []
        self._event_signature = None
        self.running = False
        self._range_guard = False
        self._cursor_guard = False
        self._view = None
        self._cursor_time = None
        self._cursor_enabled = False
        self._offline_points = {"A": None, "B": None}
        self.user_markers = []
        self._user_marker_items = []
        self._user_marker_signature = None
        self._annotation_generation = 0
        self._disposed = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(35)
        self._timer.timeout.connect(self._draw_visible)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        root.setSpacing(6)

        commands = QHBoxLayout()
        commands.setSpacing(6)
        if not archive:
            self.graph_toggle = QToolButton()
            self.graph_toggle.setObjectName("graphToggle")
            self.graph_toggle.setText("Graphs")
            self.graph_toggle.setArrowType(Qt.ArrowType.DownArrow)
            self.graph_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            self.graph_toggle.clicked.connect(lambda: self.set_collapsed(not self.collapsed))
            commands.addWidget(self.graph_toggle)
            commands.addSpacing(5)
        self.run_button = _button("RUN", self.start, "primary")
        self.stop_button = _button("STOP", self.stop)
        self.clear_button = _button("CLEAR", self.clear)
        if not archive:
            commands.addWidget(self.run_button)
            commands.addWidget(self.stop_button)
        commands.addWidget(self.clear_button)
        self.capture_status = _muted("STOPPED · 0 points")
        self.capture_status.setObjectName("captureStatus")

        exports = QHBoxLayout()
        exports.setSpacing(5)
        self.save_png_button = _button("Save PNG", self.choose_png)
        self.save_csv_button = _button("Save CSV", self.choose_csv)
        if archive:
            # Preserve the offline viewer's existing compact toolbar/order.
            commands.addSpacing(5)
            commands.addWidget(self.capture_status)
            commands.addStretch(1)
            exports.addStretch()
            exports.addWidget(self.save_png_button)
            exports.addWidget(self.save_csv_button)
        else:
            # Main window: Graphs [RUN][STOP][CLEAR][Save CSV][Save PNG] ... status.
            # Fix the buttons to their natural size (Qt's smaller default
            # minimum can truncate text/icons). Compact horizontal padding
            # and a slightly smaller status fit the ordinary ~720 px panel.
            commands.setSpacing(3)
            self.graph_toggle.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            for control in (self.run_button, self.stop_button, self.clear_button,
                            self.save_csv_button, self.save_png_button):
                control.setStyleSheet("QPushButton { padding-left: 3px; padding-right: 3px; }")
                control.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            self.capture_status.setStyleSheet("font-size: 11px;")
            # Keep each natural-width group together; wrap status or exports on
            # truly narrow panels rather than forcing a wider scroll area.
            self._export_widget = QWidget()
            exports.setContentsMargins(0, 0, 0, 0)
            exports.addWidget(self.save_csv_button)
            exports.addWidget(self.save_png_button)
            self._export_widget.setLayout(exports)
            self._header_actions = QBoxLayout(QBoxLayout.Direction.TopToBottom)
            self._header_actions.setSpacing(5)
            self._header_actions.addLayout(commands)
            self._header_actions.addWidget(self._export_widget)
            self._header_actions.addStretch()
            self._header_status = QHBoxLayout()
            self._header_status.setSpacing(0)
            self._header_status.addStretch()
            self._header_status.addWidget(self.capture_status)
            self._command_header = QBoxLayout(QBoxLayout.Direction.TopToBottom)
            self._command_header.setSpacing(6)
            self._command_header.addLayout(self._header_actions, 1)
            self._command_header.addLayout(self._header_status)
            root.addLayout(self._command_header)

        self._expandable = QWidget()
        self.content_layout = QVBoxLayout(self._expandable)
        self.content_layout.setContentsMargins(0, 0, 0, 0)
        self.content_layout.setSpacing(6)
        root.addWidget(self._expandable, 1)
        options = QHBoxLayout()
        options.setSpacing(6)
        self.visibility = {}
        for key, title, _, color, _ in CHANNELS:
            check = QCheckBox(title)
            check.setStyleSheet(f"QCheckBox {{ color: {color}; }}")
            check.setChecked(archive or key == "power")
            check.toggled.connect(lambda checked, name=key: self._visibility_changed(name, checked))
            self.visibility[key] = check
            options.addWidget(check)
        options.addSpacing(6)
        self.cursor_check = QCheckBox("Cursor A" if archive else "Cursor")
        self.cursor_check.toggled.connect(self._toggle_cursor)
        if not archive:
            options.addWidget(self.cursor_check)
        self.events_check = QCheckBox("Events")
        self.events_check.setChecked(True)
        self.events_check.toggled.connect(lambda *_: self._draw_events())
        options.addWidget(self.events_check)
        options.addStretch(1)
        filters = QHBoxLayout()
        filters.setSpacing(4)
        filters.addStretch()
        self.mode = QComboBox()
        for title, key in (("All points", "all"), ("Last interval", "last"), ("Time range", "range")):
            self.mode.addItem(title, key)
        self.mode.setCurrentIndex(0 if archive else 1)
        self.mode.currentIndexChanged.connect(self._filter_changed)
        filters.addWidget(self.mode)
        self.interval = QComboBox()
        for title, seconds in INTERVALS:
            self.interval.addItem(title, seconds)
        self.interval.setCurrentIndex(2)
        self.interval.currentIndexChanged.connect(self._filter_changed)
        filters.addWidget(self.interval)
        self.reset_view_button = _button("Reset view", self.reset_view)
        filters.addWidget(self.reset_view_button)
        # Main window's second row contains only checkboxes and time filters.
        # Offline retains its original adaptive filter/export grouping.
        self._commands = commands
        self._options = options
        self._filters = filters
        self._exports = exports
        self._leading_controls = QBoxLayout(QBoxLayout.Direction.TopToBottom)
        self._leading_controls.setSpacing(6)
        if archive:
            self._leading_controls.addLayout(commands, 1)
        self._leading_controls.addLayout(options)
        self._right_controls = QBoxLayout(QBoxLayout.Direction.TopToBottom)
        self._right_controls.setSpacing(6)
        self._right_controls.addLayout(filters, 1)
        if archive:
            self._right_controls.addLayout(exports)
        self._toolbar = QBoxLayout(QBoxLayout.Direction.TopToBottom)
        self._toolbar.setSpacing(8)
        self._toolbar.addLayout(self._leading_controls, 1)
        self._toolbar.addLayout(self._right_controls)
        self.content_layout.addLayout(self._toolbar)

        if archive:
            analysis = QHBoxLayout()
            analysis.setSpacing(6)
            self.cursor_b_check = QCheckBox("Cursor B")
            self.cursor_b_check.toggled.connect(self._update_cursor)
            self.cursor_check.setToolTip("Drag A or click near A to select an original sample.")
            self.cursor_b_check.setToolTip("Drag B or click near B. Differences are B minus A.")
            analysis.addWidget(self.cursor_check)
            analysis.addWidget(self.cursor_b_check)
            analysis.addSpacing(5)
            self.add_marker_button = _button("Add marker", self._marker_mode_changed)
            self.add_marker_button.setCheckable(True)
            self.add_marker_button.setAutoDefault(False)
            self.add_marker_button.setToolTip("Click a graph to place a labelled marker on an original sample.")
            self.manage_markers_button = _button("Markers…", self._manage_markers)
            self.manage_markers_button.setAutoDefault(False)
            self.manage_markers_button.setToolTip("Rename or delete markers. Save CSV preserves them; Save PNG includes visible markers.")
            analysis.addWidget(self.add_marker_button)
            analysis.addWidget(self.manage_markers_button)
            analysis.addStretch()
            self.marker_status = _muted("0 markers")
            self.marker_status.setToolTip("Use Save CSV to keep annotations. Imported files are not changed automatically.")
            analysis.addWidget(self.marker_status)
            self.content_layout.addLayout(analysis)

        self.custom_range = QWidget()
        range_row = QHBoxLayout(self.custom_range)
        range_row.setContentsMargins(0, 0, 0, 0)
        range_row.setSpacing(7)
        now = QDateTime.currentDateTime()
        self.time_from = QDateTimeEdit(now.addSecs(-60))
        self.time_to = QDateTimeEdit(now)
        for edit in (self.time_from, self.time_to):
            edit.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
            edit.setCalendarPopup(True)
        range_row.addWidget(_muted("From"))
        range_row.addWidget(self.time_from, 1)
        range_row.addWidget(_muted("To"))
        range_row.addWidget(self.time_to, 1)
        self.apply_range = _button("Apply", self._apply_time_range)
        range_row.addWidget(self.apply_range)
        self.content_layout.addWidget(self.custom_range)
        self.custom_range.hide()
        self._custom_bounds = None

        self.combined_plot = None
        if archive:
            self.scale_controls = QWidget()
            scales = QVBoxLayout(self.scale_controls)
            scales.setContentsMargins(0, 0, 0, 0)
            scales.setSpacing(5)
            selection = QHBoxLayout()
            selection.setSpacing(7)
            self.apply_y = _button("Set Y", self._apply_y)
            self.auto_y = _button("Auto Y", self._auto_y)
            selection.addWidget(self.apply_y)
            selection.addWidget(self.auto_y)
            selection.addStretch()
            selection.addWidget(_muted("Y scale"))
            self.scale_group = QButtonGroup(self.scale_controls)
            self.scale_group.setExclusive(True)
            self.scale_buttons = {}
            for key, title, unit, _, _ in CHANNELS:
                radio = QRadioButton(f"{title} ({unit})")
                self.scale_group.addButton(radio)
                self.scale_buttons[key] = radio
                selection.addWidget(radio)
            self.scale_buttons["voltage"].setChecked(True)
            scales.addLayout(selection)

            bounds = QHBoxLayout()
            bounds.setSpacing(6)
            self.y_min = _YLimitEdit()
            self.y_max = _YLimitEdit()
            self.y_min_slider = QSlider(Qt.Orientation.Horizontal)
            self.y_max_slider = QSlider(Qt.Orientation.Horizontal)
            self._slider_domain = None
            self._slider_grid = None
            for label, edit, slider in (
                ("Min", self.y_min, self.y_min_slider),
                ("Max", self.y_max, self.y_max_slider),
            ):
                edit.setFixedWidth(114)
                edit.setStyleSheet("font-size: 13px;")
                edit.setAccessibleName(f"Y axis {label}")
                edit.returnPressed.connect(self._apply_y)
                slider.setRange(0, Y_SLIDER_STEPS)
                slider.setTracking(True)
                slider.setSingleStep(1)
                slider.setPageStep(100)
                slider.setMinimumWidth(65)
                slider.setFixedHeight(24)
                slider.setAccessibleName(f"Y axis {label} slider")
                bounds.addWidget(_muted(label))
                bounds.addWidget(edit)
                bounds.addWidget(slider, 1)
                if label == "Min":
                    bounds.addSpacing(8)
            scales.addLayout(bounds)
            self.y_min_slider.valueChanged.connect(lambda value: self._slider_changed("min", value))
            self.y_max_slider.valueChanged.connect(lambda value: self._slider_changed("max", value))
            for radio in self.scale_buttons.values():
                radio.toggled.connect(lambda checked: self._show_y_range() if checked else None)
            self.content_layout.addWidget(self.scale_controls)
            self.scale_controls.hide()

        self.plot_area = QWidget()
        self.plot_area.setObjectName("graphCanvas")
        self.plot_area.setStyleSheet("#graphCanvas { background: #19212b; }")
        graphs = QVBoxLayout(self.plot_area)
        graphs.setContentsMargins(0, 0, 0, 0)
        graphs.setSpacing(4)
        self.plots = {}
        self.curves = {}
        self.dots = {}
        self.cursors = {}
        self.crosshairs = {}
        self.cursors_b = {}
        self.crosshairs_b = {}
        for key, title, unit, color, _ in CHANNELS:
            axis = PcTimeAxis(orientation="bottom")
            plot = CompactPlotWidget(axisItems={"bottom": axis}, background="#19212b")
            plot.setMinimumHeight(118)
            plot.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
            item = plot.getPlotItem()
            item.setMenuEnabled(False)
            item.hideButtons()
            item.showGrid(x=True, y=True, alpha=.20)
            item.getAxis("left").setWidth(83)
            item.getAxis("left").enableAutoSIPrefix(False)
            for edge in ("left", "bottom"):
                item.getAxis(edge).setTextPen(pg.mkPen(MUTED))
                item.getAxis(edge).setPen(pg.mkPen("#455568"))
            item.setLabel("left", title, units=unit, color=color, **{"font-size": "10pt"})
            item.getAxis("bottom").setHeight(24)
            item.vb.disableAutoRange()
            item.vb.setMouseEnabled(x=False, y=False)
            item.vb.setLimits(xMin=-2208988800.0, xMax=4102444800.0, minXRange=.01)
            curve = item.plot(pen=pg.mkPen(color, width=1.5), connect="finite")
            curve.setDownsampling(ds=1, auto=False)
            dots = pg.ScatterPlotItem(pen=None, brush=pg.mkBrush(color), size=4)
            item.addItem(dots, ignoreBounds=True)
            line = (_archive_cursor_line("A") if archive else
                    pg.InfiniteLine(angle=90, movable=True,
                                    pen=pg.mkPen("#e8c67c", width=1.4, style=Qt.PenStyle.DashLine),
                                    hoverPen=pg.mkPen("#ffe1a2", width=2)))
            item.addItem(line, ignoreBounds=True)
            line.hide()
            line.sigPositionChanged.connect(lambda changed, k=key: self._line_moved(k, changed.value()))
            item.vb.sigXRangeChanged.connect(lambda vb, span, k=key: self._x_changed(k, span))
            plot.scene().sigMouseClicked.connect(lambda event, k=key: self._plot_clicked(k, event))
            self.plots[key], self.curves[key], self.dots[key], self.cursors[key] = plot, curve, dots, line
            if archive:
                self.crosshairs[key] = _crosshair(item.vb, color)
                self.crosshairs_b[key] = _crosshair(item.vb, CURSOR_B)
                line_b = _archive_cursor_line("B")
                item.addItem(line_b, ignoreBounds=True)
                line_b.sigPositionChanged.connect(
                    lambda changed, k=key: self._line_moved(k, changed.value(), "B"))
                self.cursors_b[key] = line_b
            graphs.addWidget(plot, 1)
            plot.setVisible(self.visibility[key].isChecked())
        if archive:
            self.combined_plot = CombinedPlot()
            self.combined_plot.setMinimumHeight(118)
            self.combined_plot.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
            self.combined_plot.views["voltage"].sigXRangeChanged.connect(
                lambda vb, span: self._x_changed("combined", span))
            self.combined_plot.cursor.sigPositionChanged.connect(
                lambda line: self._line_moved("combined", line.value()))
            self.combined_plot.cursor_b.sigPositionChanged.connect(
                lambda line: self._line_moved("combined", line.value(), "B"))
            self.combined_plot.scene().sigMouseClicked.connect(
                lambda event: self._plot_clicked("combined", event))
            graphs.addWidget(self.combined_plot, 1)
            self.combined_plot.hide()
        self.cursor_info = _muted("")
        self.cursor_info.setWordWrap(True)
        graphs.addWidget(self.cursor_info)
        self.cursor_info.hide()
        self.content_layout.addWidget(self.plot_area, 1)
        self.interval.setVisible(not archive)
        self.apply_theme()
        self._controls()
        self.reset_view()

    def apply_theme(self):
        for button, icon_name in ((self.run_button, "run"), (self.stop_button, "stop"),
                                  (self.clear_button, "clear")):
            button.setIconSize(QSize(14, 14))
            button.setIcon(action_icon(icon_name))
        bg = themed("#19212b")
        self.plot_area.setStyleSheet(f"#graphCanvas {{ background: {bg}; }}")
        for key, title, unit, ink, _ in CHANNELS:
            ink = themed(ink)
            self.visibility[key].setStyleSheet(f"QCheckBox {{ color: {ink}; }}")
            plot = self.plots[key]
            plot.setBackground(bg)
            item = plot.getPlotItem()
            for edge in ("left", "bottom"):
                item.getAxis(edge).setTextPen(pg.mkPen(themed(MUTED)))
                item.getAxis(edge).setPen(pg.mkPen(themed("#455568")))
            item.setLabel("left", title, units=unit, color=ink, **{"font-size": "10pt"})
            self.curves[key].setPen(pg.mkPen(ink, width=1.5))
            self.dots[key].setBrush(pg.mkBrush(ink))
            if self.archive:
                _style_archive_line(self.cursors[key], "A")
                _style_archive_line(self.cursors_b[key], "B")
                _style_crosshair(self.crosshairs[key], ink)
                _style_crosshair(self.crosshairs_b[key], CURSOR_B)
            else:
                self.cursors[key].setPen(pg.mkPen(themed("#e8c67c"), width=1.4, style=Qt.PenStyle.DashLine))
                self.cursors[key].setHoverPen(pg.mkPen(themed("#ffe1a2"), width=2))

        if self.combined_plot is not None:
            self.combined_plot.apply_theme()
            for key, _, _, color, _ in CHANNELS:
                self.scale_buttons[key].setStyleSheet(f"QRadioButton {{ color: {themed(color)}; }}")
            self._style_y_sliders()
        self._event_signature = None
        self._draw_events()
        self._user_marker_signature = None
        self._draw_user_markers()
        if self.archive:
            self.cursor_check.setStyleSheet(f"QCheckBox {{ color: {themed(CURSOR_A)}; }}")
            self.cursor_b_check.setStyleSheet(f"QCheckBox {{ color: {themed(CURSOR_B)}; }}")

    def set_layout_mode(self, combined):
        if self.combined_plot is None or self.combined_mode == bool(combined):
            return
        self.combined_mode = bool(combined)
        # Only the active offline layout needs full-resolution graphics buffers.
        # Keep the original recording, Y ranges and cursor; drop hidden curves.
        inactive_curves = self.curves if combined else self.combined_plot.curves
        inactive_dots = self.dots if combined else self.combined_plot.dots
        for key in inactive_curves:
            inactive_curves[key].setData([], [])
            inactive_dots[key].setData(x=[], y=[])
        for key, plot in self.plots.items():
            if combined:
                self.combined_plot.set_y(key, plot.getViewBox().viewRange()[1])
            else:
                plot.getViewBox().setYRange(*self.combined_plot.views[key].viewRange()[1], padding=0)
            shown = self.visibility[key].isChecked()
            plot.setVisible(shown and not combined)
            self.combined_plot.set_channel_visible(key, shown)
        self.combined_plot.setVisible(combined)
        self.scale_controls.setVisible(combined)
        self._synchronize_x(self._view)
        self._show_y_range()
        self._draw_visible()
        self._controls()

    @staticmethod
    def _y_range(rows, column):
        values = rows[:, column]
        if not len(values):
            return (0.0, 1.0)
        lo, hi = float(values.min()), float(values.max())
        pad = max(abs(hi-lo)*.08, 0.005 if column == 2 else 0.02)
        if hi-lo < 1e-9:
            pad = max(pad, abs(hi)*.02)
        return (lo-pad, hi+pad)

    def _scale_key(self):
        return next(key for key, button in self.scale_buttons.items() if button.isChecked())

    def _style_y_sliders(self):
        color = next(c for k, _, _, c, _ in CHANNELS if k == self._scale_key())
        style = (
            f"QSlider::groove:horizontal {{ height: 4px; background: {themed('#344151')}; border-radius: 2px; }}"
            f"QSlider::handle:horizontal {{ width: 14px; margin: -5px 0; background: {themed(color)}; border-radius: 7px; }}"
            f"QSlider::handle:horizontal:focus {{ border: 1px solid {themed('#eef2f6')}; }}"
            f"QSlider::handle:horizontal:disabled {{ background: {themed('#718194')}; }}"
        )
        for slider in (self.y_min_slider, self.y_max_slider):
            slider.setStyleSheet(style)

    @staticmethod
    def _format_y_limit(value):
        # Keep auto-fit values compact enough for the Min/Max fields.
        return f"{value:.1f}" if value == round(value, 1) else f"{value:.8g}"

    def _show_y_range(self, *, recenter=True, moved_edge=None):
        if self.combined_plot is None:
            return
        lo, hi = self.combined_plot.views[self._scale_key()].viewRange()[1]
        for edge, edit, endpoint in (("min", self.y_min, lo), ("max", self.y_max, hi)):
            if edge != moved_edge:
                try:
                    # Keep the full manually entered precision if it matches
                    # the actual axis limit (including the untouched bound).
                    if float(edit.text()) == endpoint:
                        continue
                except ValueError:
                    pass
            edit.setText(self._format_y_limit(endpoint))
            edit.setCursorPosition(0)
        if recenter:
            # Quantize the slider grid to decimal tenths, not just its label.
            # For narrow views allow a few tenths on either side so that
            # useful slider steps exist even when the manual span is < 0.1.
            # Freeze the mapping during a drag; Set/Auto/Reset rebuild it.
            span = hi-lo
            if isfinite(span) and -Y_LIMIT <= lo < hi <= Y_LIMIT:
                pad = max(span, 0.2)
                limit = int(Y_LIMIT*10)
                lower = max(-limit, floor((lo-pad)*10))
                upper = min(limit, ceil((hi+pad)*10))
                # Bound the number of slider positions for very wide ranges;
                # even then each position is a multiple of one tenth.
                step = max(1, (upper-lower+Y_SLIDER_STEPS-1)//Y_SLIDER_STEPS)
                self._slider_grid = tuple(tick/10 for tick in range(lower, upper, step)) + (upper/10,)
                self._slider_domain = (self._slider_grid[0], self._slider_grid[-1])
            else:
                self._slider_domain = self._slider_grid = None
            self._style_y_sliders()
        self._sync_y_sliders(lo, hi)

    def _sync_y_sliders(self, lo, hi):
        grid = self._slider_grid
        for slider in (self.y_min_slider, self.y_max_slider):
            slider.setEnabled(grid is not None)
        if grid is None:
            return
        for slider, endpoint in ((self.y_min_slider, lo), (self.y_max_slider, hi)):
            pos = min(len(grid)-1, bisect_left(grid, endpoint))
            if pos > 0 and endpoint-grid[pos-1] < grid[pos]-endpoint:
                pos -= 1
            blocked = slider.blockSignals(True)
            slider.setRange(0, len(grid)-1)
            slider.setPageStep(max(1, (len(grid)-1)//100))
            slider.setValue(pos)
            slider.blockSignals(blocked)

    def _slider_changed(self, edge, value):
        grid = self._slider_grid
        if not self.combined_mode or grid is None:
            return
        key = self._scale_key()
        lo, hi = self.combined_plot.views[key].viewRange()[1]
        # Clamp against the actual other endpoint. It may be a precise
        # manual value between ticks; never round or move it as a side effect.
        if edge == "min":
            pos = min(value, bisect_left(grid, hi)-1)
            if pos >= 0 and hi-grid[pos] < Y_MIN_SPAN:
                pos -= 1
            if pos >= 0 and hi-grid[pos] >= Y_MIN_SPAN:
                self._set_y(key, (grid[pos], hi))
        else:
            pos = max(value, bisect_right(grid, lo))
            if pos < len(grid) and grid[pos]-lo < Y_MIN_SPAN:
                pos += 1
            if pos < len(grid) and grid[pos]-lo >= Y_MIN_SPAN:
                self._set_y(key, (lo, grid[pos]))
        self._show_y_range(recenter=False, moved_edge=edge)

    def _set_y(self, key, span):
        self.plots[key].getViewBox().setYRange(*span, padding=0)
        if self.combined_plot is not None:
            self.combined_plot.set_y(key, span)

    def _apply_y(self):
        try:
            lo, hi = float(self.y_min.text()), float(self.y_max.text())
            if not (isfinite(lo) and isfinite(hi) and -Y_LIMIT <= lo < hi <= Y_LIMIT
                    and hi-lo >= Y_MIN_SPAN):
                raise ValueError("Y scale: enter finite Min < Max (span at least 1e-12).")
            self._set_y(self._scale_key(), (lo, hi))
            self._show_y_range()
        except ValueError as exc:
            self.notify(str(exc), True)

    def _auto_y(self):
        key = self._scale_key()
        column = next(c for k, _, _, _, c in CHANNELS if k == key)
        rows = filtered_rows(self.filtered, *self._view)
        self._set_y(key, self._y_range(rows, column))
        self._show_y_range()

    def set_collapsed(self, collapsed):
        if self.archive or self.collapsed == collapsed:
            return
        if collapsed:
            self._running_before_collapse = self.running
            # Do not hold old sealed blocks or large preview arrays while hidden.
            if self._count > POINT_BUDGET:
                self._recording_view = None
                self._preview_cache.clear()
                self.rows = self.filtered = np.empty((0, COLUMNS))
                self.revision = None
        else:
            self.running = self._running_before_collapse
        self.collapsed = collapsed
        self._timer.stop()
        self.graph_toggle.setArrowType(Qt.ArrowType.RightArrow if collapsed else Qt.ArrowType.DownArrow)
        self._expandable.setVisible(not collapsed)
        self._export_widget.setVisible(not collapsed)
        self.setSizePolicy(QSizePolicy.Policy.Expanding,
                           QSizePolicy.Policy.Fixed if collapsed else QSizePolicy.Policy.Expanding)
        if not collapsed:
            # A hidden view never takes snapshots. Fetch every sample accumulated
            # while hidden, including a STOP/CLEAR that occurred in the meantime.
            self.refresh(force=self.session is not None and self.session.recording.status()[2] != self.revision)
            if self._view is None:
                self.reset_view()
            self._draw_visible()
        self._controls()
        self.updateGeometry()
        self.collapseChanged.emit(collapsed)

    def minimumSizeHint(self):
        # The minimum must describe the wrapped layout, not the currently
        # expanded row; otherwise a QScrollArea cannot shrink the panel enough
        # to trigger reflow and hides its right-hand controls.
        hint = super().minimumSizeHint()
        if not hasattr(self, "_toolbar"):
            return hint
        if self.collapsed:
            width = max(self._commands.minimumSize().width(), self._header_status.minimumSize().width())
            return QSize(width, self._command_header.minimumSize().height())
        widths = [self._commands.minimumSize().width(),
                  self._options.minimumSize().width(),
                  self._filters.minimumSize().width(),
                  self._exports.minimumSize().width(), 160]
        if not self.archive:
            widths.append(self._header_status.minimumSize().width())
        if hasattr(self, "custom_range") and not self.custom_range.isHidden():
            widths.append(self.custom_range.minimumSizeHint().width())
        return QSize(max(widths), hint.height())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "_toolbar"):
            self._reflow_controls()
            if getattr(self, "events", ()):
                self._draw_events()

    def _reflow_controls(self):
        """Join natural-width groups when they actually fit the available space.

        Account for the current mode (the interval selector is conditional) and
        font/DPI-dependent size hints. When space is tight, stack whole groups
        rather than stretching, truncating, or hiding individual controls.
        """
        width = self.contentsRect().width()
        horizontal = QBoxLayout.Direction.LeftToRight
        vertical = QBoxLayout.Direction.TopToBottom

        def arrange(layout, single_row, gap=6):
            direction = horizontal if single_row else vertical
            spacing = gap if single_row else 6
            if layout.direction() != direction:
                layout.setDirection(direction)
            if layout.spacing() != spacing:
                layout.setSpacing(spacing)

        command_width = self._commands.minimumSize().width()
        option_width = self._options.minimumSize().width()
        filter_width = self._filters.minimumSize().width()
        export_width = self._exports.minimumSize().width()
        if not self.archive:
            visible_exports = 0 if self.collapsed else 5 + export_width
            actions_width = command_width + visible_exports
            actions_fit = actions_width <= width
            header_fits = actions_fit and actions_width + 6 + self._header_status.minimumSize().width() <= width
            if not header_fits:
                arrange(self._command_header, False, 6)
            arrange(self._header_actions, actions_fit, 5)
            if header_fits:
                arrange(self._command_header, True, 6)
            if self.collapsed:
                return
        right_width = filter_width + 16 + export_width if self.archive else filter_width
        left_width = command_width + 6 + option_width if self.archive else option_width
        right_fits = right_width <= width
        left_fits = left_width <= width
        # Only put both complete groups in the top row when they all fit.
        together = left_fits and right_fits and left_width + 8 + right_width <= width
        # Collapse the parent before changing its children on the way down.
        if not together:
            arrange(self._toolbar, False, 8)
        arrange(self._leading_controls, left_fits)
        arrange(self._right_controls, right_fits, 16)
        if together:
            arrange(self._toolbar, True, 8)

    def _reset_binding(self, session, model, port, file_recording=None):
        self._timer.stop()
        if self.archive and self.file_recording is not None:
            self._file_marker_binding = self.file_recording
            self._file_marker_cache = tuple(self.user_markers)
        # Previously hidden channels/layouts may still own graphics buffers.
        groups = [(self.curves, self.dots)]
        if self.combined_plot is not None:
            groups.append((self.combined_plot.curves, self.combined_plot.dots))
        for curves, dots in groups:
            for key in curves:
                curves[key].setData([], [])
                dots[key].setData(x=[], y=[])
        self.session, self.model, self.port = session, model, port
        self.file_recording = file_recording
        self.revision = None
        self.rows = np.empty((0, COLUMNS))
        self.filtered = self.rows
        self._recording_view = None
        self._archive_snapshot = None
        self._preview_cache.clear()
        self._count = self._filtered_count = 0
        self.events = ()
        self._event_signature = None
        self._clear_events()
        self._custom_bounds = None
        self._view = None
        self._cursor_time = None
        self.cursor_check.setChecked(False)
        if self.archive:
            self._reset_offline_analysis()
        self.running = False
        if self.collapsed:
            self._running_before_collapse = False

    def bind(self, session, *, model="", port=""):
        if session is self.session and self.file_recording is None:
            self.refresh()
            return
        self._reset_binding(session, model, port)
        if session is None:
            self.reset_view()
            self._controls()
        else:
            self.refresh(force=True)

    def bind_file(self, recording):
        if not self.archive:
            raise ValueError("CSV files can only be opened in Offline recordings.")
        if self.file_recording is recording:
            return
        self._reset_binding(None, recording.model, recording.port, recording)
        self.rows = data_array(recording.snapshot)
        self._count = len(self.rows)
        self.events = graph_events(recording.snapshot.events)
        if self._file_marker_binding is not recording:
            self._file_marker_binding = recording
            self._file_marker_cache = recording.user_markers
        self.user_markers.extend(self._file_marker_cache)
        if self.mode.currentData() == "range":
            self._init_custom_range()
        self._filter_rows()
        self.reset_view()
        self._controls()

    def refresh(self, force=False):
        if self.session is None:
            self._controls()
            return
        if self.collapsed:
            self._controls()
            return
        recording = self.session.recording
        _, _, revision = recording.status()
        if revision == self.revision and not force:
            return
        # Archive always uses full resolution. Main window shares immutable chunks.
        was_running = self.running
        if self.archive:
            snapshot = recording.snapshot(since=None if force else self.revision)
            if snapshot is None:
                return
            if self.revision is not None and snapshot.revision != self.revision:
                self._reset_offline_analysis()
            self.revision, self.running = snapshot.revision, snapshot.running
            self._archive_snapshot = snapshot
            self.rows = data_array(snapshot)
            self._count = snapshot.count
            self.events = graph_events(snapshot.events)
        else:
            mode = self.mode.currentData()
            view = recording.view(since=None if force else self.revision,
                                  bounds=self._custom_bounds if mode == "range" else None,
                                  last_seconds=float(self.interval.currentData()) if mode == "last" else None,
                                  all_if_small=POINT_BUDGET)
            if view is None:
                return
            self._recording_view = view
            self.revision, self.running = view.revision, view.running
            self._count = view.count
            self.events = graph_events(view.events)
            if mode == "range" and self._custom_bounds is None and view.count:
                self._init_custom_range()
            if view.count <= POINT_BUDGET:
                self.rows, _ = preview_rows(view, -np.inf, np.inf, self._preview_cache)
            else:
                self.rows, self._filtered_count = preview_rows(
                    view, *self._data_bounds(), self._preview_cache)
        previous_length = len(self.filtered)
        if self.running:
            self.cursor_check.setChecked(False)
        if self.mode.currentData() == "range" and self._custom_bounds is None and self._count:
            self._init_custom_range()
        self._filter_rows()
        if force or self.running or was_running or previous_length == 0 or not self._count:
            self.reset_view()
        else:
            self._draw_visible()
        self._controls()

    def start(self):
        if self.archive or self.session is None:
            return
        try:
            self.cursor_check.setChecked(False)
            self.session.start_recording()
            self.refresh(force=True)
        except Exception as exc:
            self.notify(str(exc), True)

    def stop(self):
        if self.session is not None:
            self.session.stop_recording()
            self.refresh()

    def clear(self):
        if self.session is not None:
            if self.archive:
                running, _, revision = self.session.recording.status()
                if running or revision != self.revision:
                    self.notify("Recording changed. Reopen Offline recordings before clearing.", True)
                    return
            self.session.clear_recording()
            self._cursor_time = None
            self.cursor_check.setChecked(False)
            if self.collapsed:
                self._recording_view = None
                self._preview_cache.clear()
                self.rows = self.filtered = np.empty((0, COLUMNS))
                self.events = ()
                self._clear_events()
            self.refresh(force=True)

    def _controls(self):
        has_session = self.session is not None
        has_source = has_session or self.file_recording is not None
        if self.collapsed:
            self.running, n, _ = self.session.recording.status() if has_session else (False, 0, 0)
            visible_n = 0
            event_count = self.session.recording.event_count() if has_session else 0
        else:
            event_count = len(self.events)
            n = self._count
            visible_n = self._filtered_count
        set_property(self.capture_status, "recording", "true" if self.running else "false")
        self.capture_status.setText(
            f"{'FILE' if self.file_recording is not None else 'RUNNING' if self.running else 'STOPPED'} · {n:,} points"
            + (f" ({visible_n:,} in filter)" if not self.collapsed and n and visible_n != n else "")
            + (f" · {event_count} event" + ("s" if event_count != 1 else "") if event_count else "")
        )
        self.run_button.setEnabled(has_session and not self.archive and not self.running)
        self.stop_button.setEnabled(has_session and not self.archive and self.running)
        self.clear_button.setEnabled(has_session and (n > 0 or event_count > 0) and not (self.archive and self.running))
        if self.collapsed:
            self.save_csv_button.setEnabled(False)
            self.save_png_button.setEnabled(False)
            if self.running:
                self.cursor_check.setChecked(False)
            self._reflow_controls()
            return
        self.save_csv_button.setEnabled(has_source and not self.running and
                                        (n > 0 or bool(self.events)))
        self.save_png_button.setEnabled(has_source and not self.running and visible_n > 0)
        self.cursor_check.setEnabled(has_source and not self.running and visible_n > 0)
        if not self.cursor_check.isEnabled():
            self.cursor_check.setChecked(False)
        if self.archive:
            self.cursor_b_check.setEnabled(self.cursor_check.isEnabled())
            self.add_marker_button.setEnabled(self.cursor_check.isEnabled())
            if not self.cursor_b_check.isEnabled():
                self.cursor_b_check.setChecked(False)
                self.add_marker_button.setChecked(False)
            self._marker_mode_changed()
        for plot in self.plots.values():
            plot.getViewBox().setMouseEnabled(x=has_source and not self.running,
                                              y=has_source and not self.running)
        if self.combined_plot is not None:
            self.combined_plot.views["voltage"].setMouseEnabled(x=has_source, y=False)
            self.scale_controls.setEnabled(has_source)
        self.interval.setVisible(self.mode.currentData() == "last")
        self.custom_range.setVisible(self.mode.currentData() == "range")
        self.events_check.setEnabled(bool(self.events))
        self._reflow_controls()

    def _visibility_changed(self, key, checked):
        if not any(box.isChecked() for box in self.visibility.values()):
            box = self.visibility[key]
            box.blockSignals(True)
            box.setChecked(True)
            box.blockSignals(False)
            return
        self.plots[key].setVisible(checked and not self.combined_mode)
        if self.combined_plot is not None:
            self.combined_plot.set_channel_visible(key, checked)
            if not checked:
                for curves, dots in ((self.curves, self.dots), (self.combined_plot.curves, self.combined_plot.dots)):
                    curves[key].setData([], [])
                    dots[key].setData(x=[], y=[])
        self._draw_visible()
        self._synchronize_x(self._view)
        self._update_cursor()

    @staticmethod
    def _epoch(edit):
        return edit.dateTime().toMSecsSinceEpoch()/1000.0

    def _init_custom_range(self):
        if self._recording_view is not None and self._recording_view.count:
            lo, hi = self._recording_view.first, self._recording_view.last
        elif len(self.rows):
            lo, hi = float(self.rows[:, 0].min()), float(self.rows[:, 0].max())
        elif self.events:
            lo = min(e.timestamp for e in self.events)
            hi = max(e.timestamp for e in self.events)
        else:
            hi = QDateTime.currentDateTime().toSecsSinceEpoch()
            lo = hi-60
        if self.events:
            lo = min(lo, min(e.timestamp for e in self.events))
            hi = max(hi, max(e.timestamp for e in self.events))
        if self._count or self.events:
            # QDateTimeEdit shows whole seconds; include the entire end second.
            lo, hi = int(np.floor(lo)), int(np.ceil(hi))
            hi = max(hi, lo+1)
        self.time_from.setDateTime(QDateTime.fromSecsSinceEpoch(lo))
        self.time_to.setDateTime(QDateTime.fromSecsSinceEpoch(hi))
        self._custom_bounds = (float(lo), float(hi))

    def _filter_changed(self, *_):
        if self.mode.currentData() == "range" and self._custom_bounds is None:
            self._init_custom_range()
        if self.session is not None and not self.archive:
            self.refresh(force=True)
        else:
            self._filter_rows()
            self.reset_view()
            self._controls()

    def _apply_time_range(self):
        lo, hi = self._epoch(self.time_from), self._epoch(self.time_to)
        if not lo < hi:
            self.notify("Time range: From must be before To.", True)
            return
        self._custom_bounds = (lo, hi)
        self._filter_changed()

    def _data_bounds(self):
        mode = self.mode.currentData()
        if mode == "range" and self._custom_bounds is not None:
            return self._custom_bounds
        if mode == "last":
            last = (self._recording_view.last if self._recording_view is not None
                    else float(self.rows[:, 0].max()) if len(self.rows) else None)
            if self.events:
                latest_event = max(e.timestamp for e in self.events)
                last = latest_event if last is None else max(last, latest_event)
            if last is not None:
                return last-float(self.interval.currentData()), last
        return -np.inf, np.inf

    def _filter_rows(self):
        if self._recording_view is not None and self._count > POINT_BUDGET:
            self.filtered = self.rows
            # Count was computed from original rows before any envelope.
        else:
            self.filtered = filtered_rows(self.rows, *self._data_bounds())
            self._filtered_count = len(self.filtered)

    def _filter_bounds(self):
        lo, hi = self._data_bounds()
        if isfinite(lo) and isfinite(hi):
            return lo, hi
        if self._recording_view is not None and self._recording_view.count:
            first, last = self._recording_view.first, self._recording_view.last
        elif len(self.rows):
            first, last = float(self.rows[:, 0].min()), float(self.rows[:, 0].max())
        elif self.events:
            first = last = self.events[0].timestamp
        else:
            now = QDateTime.currentDateTime().toMSecsSinceEpoch()/1000
            return now-60, now
        if self.events:
            first = min(first, min(e.timestamp for e in self.events))
            last = max(last, max(e.timestamp for e in self.events))
        padding = max(.05, (last-first)*.015) if last-first >= .1 else 1.0
        return first-padding, last+padding

    def reset_view(self):
        self._timer.stop()
        if self.collapsed:
            return
        self._view = self._filter_bounds()
        self._synchronize_x(self._view)
        for key, _, _, _, column in CHANNELS:
            self._set_y(key, self._y_range(self.filtered, column))
        self._show_y_range()
        self._draw_visible()

    def _synchronize_x(self, span):
        if span is None:
            return
        self._range_guard = True
        try:
            for plot in self.plots.values():
                plot.getViewBox().setXRange(float(span[0]), float(span[1]), padding=0)
            if self.combined_plot is not None:
                self.combined_plot.set_x(span)
        finally:
            self._range_guard = False

    def _x_changed(self, key, span):
        if self.collapsed or self._range_guard or self.running:
            return
        if key == "combined":
            if not self.combined_mode:
                return
        elif self.combined_mode or not self.visibility[key].isChecked():
            return
        self._view = (float(span[0]), float(span[1]))
        self._synchronize_x(self._view)
        self._timer.start()

    def _draw_visible(self):
        if self.collapsed or self._disposed or not self._view:
            return
        if not self.archive and self._recording_view is not None and self._count > POINT_BUDGET:
            lo, hi = self._data_bounds()
            # Recompute from original chunks when zooming, not from the coarse preview.
            if self._view == self._filter_bounds():
                rows = self.filtered
            else:
                rows, _ = preview_rows(self._recording_view, max(lo, self._view[0]),
                                       min(hi, self._view[1]), self._preview_cache)
        else:
            rows = filtered_rows(self.filtered, *self._view)
        curves = self.combined_plot.curves if self.combined_mode else self.curves
        dots = self.combined_plot.dots if self.combined_mode else self.dots
        for key, _, _, _, col in CHANNELS:
            if not self.visibility[key].isChecked():
                continue
            selected = rows if self.archive else rows[envelope_indices(rows, col)]
            mask = connectivity(selected)
            curves[key].setData(selected[:, 0], selected[:, col], connect=mask)
            if len(selected):
                # Isolated samples must remain visible even if no line touches them.
                isolated = ~mask.copy()
                isolated[1:] &= ~mask[:-1]
                if len(selected) <= 250:
                    isolated[:] = True
                points = selected[isolated]
                dots[key].setData(x=points[:, 0], y=points[:, col])
            else:
                dots[key].setData(x=[], y=[])
        self._draw_events()
        self._draw_user_markers()
        self._update_cursor()

    def _clear_events(self):
        for view, item in self._event_items:
            view.removeItem(item)
        self._event_items.clear()

    def _draw_events(self):
        if not hasattr(self, "plots") or self._disposed or self.collapsed:
            return
        lo, hi = self._filter_bounds() if self.mode.currentData() == "last" else self._data_bounds()
        events = tuple(e for e in self.events if lo <= e.timestamp <= hi) if self.events_check.isChecked() else ()
        # Dense continuous sequences can have thousands of markers. Draw only
        # the visible time region and bound scene items; zoom restores detail.
        seq = [e for e in events if e.kind == "sequence" and marker_caption(e) in ("ON", "OFF") and
               (self._view is None or self._view[0] <= e.timestamp <= self._view[1])]
        if len(seq) > 240:
            last = seq[-1]
            seq = seq[::ceil(len(seq)/240)]
            if seq[-1] != last:
                seq.append(last)
        seq_ids = {e.id for e in seq}
        events = tuple(e for e in events if e.kind != "sequence"
                       or marker_caption(e) not in ("ON", "OFF") or e.id in seq_ids)
        shown = tuple(key for key, check in self.visibility.items() if check.isChecked())
        span = self._view or self._filter_bounds()
        # Reserve readable caption spacing on the top visible chart.
        # Vertical markers remain synchronized on every shown chart.
        label_ids = marker_label_ids(events, *span, max(1, self.plot_area.width()-100))
        signature = (events, self.combined_mode, shown, label_ids)
        if signature == self._event_signature:
            return
        self._event_signature = signature
        self._clear_events()
        # Paint alarms last so that a nearby command cannot obscure them.
        for event in sorted(events, key=lambda e: marker_caption(e) not in ("ON", "OFF")):
            caption = marker_caption(event)
            ink = themed(GREEN if caption == "ON" else BLUE if caption == "OFF" else OFF_RED)
            local = datetime.fromtimestamp(event.timestamp).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            outcome = ("Output OFF confirmed" if event.off_verified is True else
                       "Output OFF NOT confirmed" if event.off_verified is False else "OFF verification pending")
            tip = (f"{event.reason} · {local}" if event.kind == "sequence"
                   else f"{event.reason} · {local} · {outcome}")
            def add(view, item):
                view.addItem(item, ignoreBounds=True)
                item.setZValue(30)
                item.setToolTip(tip)
                self._event_items.append((view, item))
            def line(view, *, show_label):
                label = caption if show_label and event.id in label_ids else None
                marker = pg.InfiniteLine(pos=event.timestamp, angle=90, movable=False,
                        pen=pg.mkPen(ink, width=1.5, style=Qt.PenStyle.DashLine),
                        label=label, labelOpts={"color": ink, "position": .86})
                # A status event without a measurement still has a visual marker,
                # fixed to the top of the line, not to an invented Y value.
                marker.addMarker("o", position=.94, size=9)
                add(view, marker)
            if self.combined_mode:
                line(self.combined_plot.views["voltage"], show_label=True)
            for key, _, _, _, column in CHANNELS:
                if key not in shown:
                    continue
                view = self.combined_plot.views[key] if self.combined_mode else self.plots[key].getViewBox()
                if not self.combined_mode:
                    line(view, show_label=bool(shown) and key == shown[0])
                if event.sample is not None:
                    ts, *values = event.sample
                    if lo <= ts <= hi:
                        add(view, pg.ScatterPlotItem(x=[ts], y=[values[column-1]],
                            size=11, symbol="d", pen=pg.mkPen(ink, width=2), brush=pg.mkBrush(ink)))

    def _point_in_view(self, point):
        if self._view is None:
            return False
        lo, hi = self._data_bounds()
        return max(lo, self._view[0]) <= point.timestamp <= min(hi, self._view[1])

    def _reset_offline_analysis(self):
        self._annotation_generation += 1
        self._offline_points = {"A": None, "B": None}
        self._cursor_time = None
        self.cursor_check.setChecked(False)
        self.cursor_b_check.setChecked(False)
        self.add_marker_button.setChecked(False)
        self.user_markers.clear()
        self._clear_user_marker_items()
        self._user_marker_signature = None
        self._marker_mode_changed()
        self._update_archive_cursors()

    def _update_archive_cursors(self):
        """Keep recorded A/B samples fixed on filter, pan, zoom and layout change."""
        if self._disposed:
            return
        self._cursor_guard = True
        try:
            texts = []
            selected = {}
            for name, check, lines, separate, combined_line, combined in (
                ("A", self.cursor_check, self.cursors, self.crosshairs,
                 self.combined_plot.cursor, self.combined_plot.crosshairs),
                ("B", self.cursor_b_check, self.cursors_b, self.crosshairs_b,
                 self.combined_plot.cursor_b, self.combined_plot.crosshairs_b),
            ):
                point = None
                if check.isChecked() and not self.running and self._view is not None:
                    point = self._offline_points[name]
                    if point is None and len(self.filtered):
                        lo, hi = self._view
                        target = lo + (hi-lo)*(.5 if name == "A" else .75)
                        row = self._nearest_visible_row(target)
                        if row is not None:
                            point = self._offline_points[name] = CursorPoint.from_row(row)
                    if point is None:
                        texts.append(f"Cursor {name} · No recorded point in the visible interval.")
                    else:
                        if name == "A":
                            self._cursor_time = point.timestamp
                        selected[name] = point
                        texts.append(point.reading_text(name) +
                                     ("" if self._point_in_view(point) else " · outside view"))

                visible = point is not None and self._point_in_view(point)
                # Do not hide/show an active line in mid-drag: the scene must
                # retain its mouse grab. Only change visibility when needed.
                for key, line in lines.items():
                    if point is not None:
                        line.setValue(point.timestamp)
                    line.setVisible(visible and not self.combined_mode and self.visibility[key].isChecked())
                if point is not None:
                    combined_line.setValue(point.timestamp)
                combined_line.setVisible(visible and self.combined_mode)
                for mode, pairs in ((False, separate), (True, combined)):
                    for key, (horizontal, marker) in pairs.items():
                        show = visible and mode == self.combined_mode and self.visibility[key].isChecked()
                        if show:
                            value = point.value(key)
                            horizontal.setValue(value)
                            marker.setData(x=[point.timestamp], y=[value])
                        horizontal.setVisible(show)
                        marker.setVisible(show)
            if "A" in selected and "B" in selected:
                texts.append(delta_text(selected["A"], selected["B"]))
            self.cursor_info.setText("\n".join(texts))
            self.cursor_info.setVisible(bool(texts))
        finally:
            self._cursor_guard = False

    def _marker_mode_changed(self, *_):
        active = self.add_marker_button.isChecked()
        set_property(self.add_marker_button, "active", "true" if active else "false")
        count = len(self.user_markers)
        self.marker_status.setText("Click a curve…" if active else
                                   f"{count} marker" + ("" if count == 1 else "s"))
        self.manage_markers_button.setEnabled(count > 0)

    def _place_marker(self, key, timestamp, scene_pos):
        if self.running or self._view is None or not self.add_marker_button.isEnabled():
            return
        row = self._nearest_visible_row(timestamp)
        if row is None:
            self.notify("No recorded point in the visible interval.", True)
            return
        point = CursorPoint.from_row(row)
        generation = self._annotation_generation
        self.add_marker_button.setChecked(False)
        self._marker_mode_changed()
        shown = [k for k, check in self.visibility.items() if check.isChecked()]
        if key == "combined":
            # Suggest the signal closest to the click in scene pixels, not
            # the numeric Y value (the combined curves have independent axes).
            suggested = min(shown, key=lambda k: abs(
                self.combined_plot.views[k].mapViewToScene(
                    QPointF(point.timestamp, point.value(k))).y() - scene_pos.y()))
            channels = shown
        else:
            suggested, channels = key, [key]
        marker = self._ask_new_marker(point, suggested, channels)
        if marker is not None and generation == self._annotation_generation and not self._disposed:
            self._add_user_marker(marker)

    def _ask_new_marker(self, point, suggested, channels):
        dialog = QDialog(self)
        dialog.setWindowTitle("Add marker")
        form = QFormLayout(dialog)
        form.addRow("Time", _muted(point.local_time()))
        channel = QComboBox()
        for key in channels:
            channel.addItem(f"{key.title()} · {point.value(key):.6g} {CHANNEL_UNITS[key]}", key)
        channel.setCurrentIndex(channel.findData(suggested))
        form.addRow("Signal", channel)
        caption = QLineEdit()
        caption.setMaxLength(MAX_MARKER_CAPTION)
        caption.setPlaceholderText("e.g. SSD power on")
        form.addRow("Caption", caption)
        actions = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        actions.accepted.connect(dialog.accept)
        actions.rejected.connect(dialog.reject)
        ok = actions.button(QDialogButtonBox.StandardButton.Ok)
        ok.setEnabled(False)
        caption.textChanged.connect(lambda value: ok.setEnabled(bool(value.strip())))
        form.addRow(actions)
        dialog.resize(max(360, dialog.minimumSizeHint().width()), dialog.sizeHint().height())
        caption.setFocus()
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                return UserMarker(point, channel.currentData(), caption.text())
            return None
        finally:
            dialog.deleteLater()

    def _add_user_marker(self, marker):
        if not self.archive:
            raise ValueError("User markers are available only in Offline recordings.")
        self.user_markers.append(marker)
        self._draw_user_markers()
        self._marker_mode_changed()

    def _rename_user_marker(self, index, caption):
        self.user_markers[index] = replace(self.user_markers[index], caption=caption)
        self._draw_user_markers()
        self._marker_mode_changed()

    def _delete_user_marker(self, index):
        del self.user_markers[index]
        self._draw_user_markers()
        self._marker_mode_changed()

    def _manage_markers(self):
        if not self.user_markers:
            return
        generation = self._annotation_generation
        dialog = QDialog(self)
        dialog.setWindowTitle("User markers")
        form = QFormLayout(dialog)
        selector = QComboBox()
        selector.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        selector.setMinimumContentsLength(26)
        form.addRow("Marker", selector)
        details = _muted("")
        details.setWordWrap(True)
        form.addRow(details)
        caption = QLineEdit()
        caption.setMaxLength(MAX_MARKER_CAPTION)
        form.addRow("Caption", caption)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        save = buttons.addButton("Save label", QDialogButtonBox.ButtonRole.ApplyRole)
        delete = buttons.addButton("Delete", QDialogButtonBox.ButtonRole.DestructiveRole)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)

        def select(*_):
            index = selector.currentIndex()
            valid = generation == self._annotation_generation and 0 <= index < len(self.user_markers)
            caption.setEnabled(valid)
            delete.setEnabled(valid)
            if valid:
                marker = self.user_markers[index]
                point = marker.point
                details.setText(f"{marker.channel.title()} · {point.local_time()} · "
                                f"{marker.value:.6g} {CHANNEL_UNITS[marker.channel]}")
                caption.setText(marker.caption)
            else:
                details.setText("No markers.")
                caption.clear()
            save.setEnabled(valid and bool(caption.text().strip()))

        def rebuild(index):
            selector.blockSignals(True)
            selector.clear()
            for i, marker in enumerate(self.user_markers, 1):
                selector.addItem(f"{i}. {marker.caption}")
            selector.setCurrentIndex(min(index, len(self.user_markers)-1))
            selector.blockSignals(False)
            select()

        def save_label():
            if generation == self._annotation_generation and selector.currentIndex() >= 0 and caption.text().strip():
                index = selector.currentIndex()
                self._rename_user_marker(index, caption.text())
                rebuild(index)

        def remove():
            if generation == self._annotation_generation and selector.currentIndex() >= 0:
                index = selector.currentIndex()
                self._delete_user_marker(index)
                rebuild(index)

        selector.currentIndexChanged.connect(select)
        caption.textChanged.connect(lambda value: save.setEnabled(
            generation == self._annotation_generation and selector.currentIndex() >= 0 and bool(value.strip())))
        save.clicked.connect(save_label)
        delete.clicked.connect(remove)
        rebuild(0)
        dialog.resize(max(420, dialog.minimumSizeHint().width()), dialog.sizeHint().height())
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _clear_user_marker_items(self):
        for view, item in self._user_marker_items:
            view.removeItem(item)
        self._user_marker_items.clear()

    def _draw_user_markers(self):
        if not self.archive or self._disposed or self._view is None:
            return
        middle = sum(self._view)/2
        lo, hi = self._data_bounds()
        lo, hi = max(lo, self._view[0]), min(hi, self._view[1])
        visible = tuple((m, m.point.timestamp > middle) for m in self.user_markers
                        if self.visibility[m.channel].isChecked() and lo <= m.point.timestamp <= hi)
        signature = (visible, self.combined_mode)
        if signature == self._user_marker_signature:
            return
        self._user_marker_signature = signature
        self._clear_user_marker_items()
        ink = themed(USER_MARKER)
        for marker, on_right in visible:
            view = (self.combined_plot.views[marker.channel] if self.combined_mode
                    else self.plots[marker.channel].getViewBox())
            ts, value = marker.point.timestamp, marker.value
            dot = pg.ScatterPlotItem(x=[ts], y=[value], size=12, symbol="d",
                                     pen=pg.mkPen(ink, width=2), brush=pg.mkBrush(ink))
            caption = pg.TextItem(text=marker.caption, color=ink,
                                  anchor=(1 if on_right else 0, 1),
                                  fill=pg.mkBrush(themed("#19212b")))
            caption.setPos(ts, value)
            for item in (dot, caption):
                view.addItem(item, ignoreBounds=True)
                item.setZValue(35)
                item.setToolTip(marker.description())
                self._user_marker_items.append((view, item))

    def _toggle_cursor(self, checked):
        self._cursor_enabled = bool(checked and not self.running and len(self.filtered))
        if self.archive:
            self._update_cursor()
            return
        if self._cursor_enabled:
            if self._cursor_time is None:
                self._cursor_time = sum(self._view)/2
            self._set_cursor(self._cursor_time)
        self._update_cursor()

    def _line_moved(self, key, timestamp, name="A"):
        visible = self.combined_mode if key == "combined" else not self.combined_mode and self.visibility[key].isChecked()
        enabled = self._cursor_enabled if name == "A" else self.archive and self.cursor_b_check.isChecked()
        if not self._cursor_guard and enabled and visible:
            self._set_cursor(float(timestamp), name)

    def _plot_clicked(self, key, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        active_plot = self.combined_mode if key == "combined" else (
            not self.combined_mode and self.visibility[key].isChecked())
        if not active_plot:
            return
        vb = self.combined_plot.views["voltage"] if key == "combined" else self.plots[key].getViewBox()
        if not vb.sceneBoundingRect().contains(event.scenePos()):
            return
        timestamp = vb.mapSceneToView(event.scenePos()).x()
        if self.archive and self.add_marker_button.isChecked():
            self._place_marker(key, timestamp, event.scenePos())
            return
        if self.archive:
            active = [name for name, checked in (("A", self.cursor_check.isChecked()),
                      ("B", self.cursor_b_check.isChecked())) if checked]
            if active:
                # A click moves the nearest enabled cursor; dragging either
                # line is always explicit. Prefer A for an exact tie.
                name = min(active, key=lambda n: abs(self._offline_points[n].timestamp-timestamp)
                           if self._offline_points[n] is not None else 0)
                self._set_cursor(timestamp, name)
        elif self._cursor_enabled:
            self._set_cursor(timestamp)

    def _nearest_visible_row(self, timestamp):
        lo, hi = self._view
        f_lo, f_hi = self._data_bounds()
        lo, hi = max(lo, f_lo), min(hi, f_hi)
        if self._recording_view is not None and self._count > POINT_BUDGET:
            best = None
            distance = np.inf
            for block in self._recording_view.blocks:
                if block.last < lo or block.first > hi:
                    continue
                if max(block.first-timestamp, timestamp-block.last, 0) > distance:
                    continue
                rows = filtered_rows(np.frombuffer(block.data, dtype=np.float64).reshape(-1, COLUMNS), lo, hi)
                if len(rows):
                    row = rows[int(np.argmin(np.abs(rows[:, 0]-timestamp)))]
                    delta = abs(row[0]-timestamp)
                    if delta < distance:
                        best, distance = row, delta
            return best
        rows = filtered_rows(self.filtered, lo, hi)
        return rows[int(np.argmin(np.abs(rows[:, 0]-timestamp)))] if len(rows) else None

    def _set_cursor(self, timestamp, name="A"):
        if not len(self.filtered) or self._view is None:
            return
        # Snap to the nearest original sample, never a rendered/downsampled point.
        row = self._nearest_visible_row(timestamp)
        if row is None:
            return
        if self.archive:
            point = CursorPoint.from_row(row)
            self._offline_points[name] = point
            if name == "A":
                self._cursor_time = point.timestamp
            self._update_cursor()
        else:
            self._cursor_time = float(row[0])
            self._update_cursor(row)

    def _hide_crosshairs(self):
        for pairs in (self.crosshairs, self.combined_plot.crosshairs if self.combined_plot is not None else {}):
            for horizontal, marker in pairs.values():
                horizontal.hide()
                marker.hide()

    def _update_cursor(self, row=None):
        if self.archive:
            self._update_archive_cursors()
            return
        self._hide_crosshairs()
        if not self._cursor_enabled or not len(self.filtered):
            for line in self.cursors.values():
                line.hide()
            if self.combined_plot is not None:
                self.combined_plot.cursor.hide()
            self.cursor_info.hide()
            return
        if row is None:
            at = self._cursor_time if self._cursor_time is not None else sum(self._view)/2
            row = self._nearest_visible_row(at)
            if row is None:
                self.cursor_info.setText("Cursor: no recorded point in the visible interval.")
                self.cursor_info.show()
                for line in self.cursors.values():
                    line.hide()
                if self.combined_plot is not None:
                    self.combined_plot.cursor.hide()
                return
            self._cursor_time = float(row[0])
        self._cursor_guard = True
        try:
            for key, line in self.cursors.items():
                line.setValue(self._cursor_time)
                line.setVisible(not self.combined_mode and self.visibility[key].isChecked())
            if self.combined_plot is not None:
                self.combined_plot.cursor.setValue(self._cursor_time)
                self.combined_plot.cursor.setVisible(self.combined_mode)
        finally:
            self._cursor_guard = False
        local = datetime.fromtimestamp(self._cursor_time).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        self.cursor_info.setText(f"Cursor · {local} · {row[1]:.3f} V · {row[2]:.3f} A · {row[3]:.3f} W")
        self.cursor_info.show()

    def dispose(self):
        """Close PyQtGraph ViewBoxes explicitly before Qt teardown."""
        if self._disposed:
            return
        self._disposed = True
        self._timer.stop()
        self._range_guard = self._cursor_guard = True
        self._clear_events()
        self._clear_user_marker_items()
        for plot in self.plots.values():
            plot.close()
        if self.combined_plot is not None:
            self.combined_plot.dispose()

    def _suggested_path(self, suffix):
        name = f"{self.model}_{self.port}_{datetime.now():%Y%m%d_%H%M%S}{suffix}"
        return str(Path.home()/name.translate(str.maketrans({c: "_" for c in '<>:"/\\|?*'})))

    def _csv_payload(self):
        if self.file_recording is not None:
            snapshot = self.file_recording.snapshot
        elif self.session is not None:
            snapshot = self._archive_snapshot if self.archive else self.session.recording.view()
        else:
            raise ValueError("No recording selected.")
        if snapshot is None or snapshot.running:
            raise ValueError("Stop recording before saving CSV.")
        markers = tuple(self.user_markers) if self.archive else ()
        return snapshot, self.model, self.port, markers

    def save_csv(self, path):
        snapshot, model, port, markers = self._csv_payload()
        export_csv(snapshot, path, model=model, port=port, user_markers=markers)

    def _png_image(self):
        if self.collapsed or self.running or not len(self.filtered):
            raise ValueError("Stop recording and select a non-empty time interval first.")
        # Include the device and actual visible time range so an exported graph
        # is identifiable when opened outside PowerSupplyControl.
        self._timer.stop()
        self._draw_visible()
        canvas = self.plot_area.grab()
        ratio = canvas.devicePixelRatio()
        header = int(29*ratio)
        pixmap = QPixmap(canvas.width(), canvas.height()+header)
        pixmap.setDevicePixelRatio(ratio)
        pixmap.fill(QColor(themed("#19212b")))
        painter = QPainter(pixmap)
        painter.setPen(QColor(themed("#eef2f6")))
        lo, hi = (datetime.fromtimestamp(t) for t in self._view)
        title = (f"{self.model} · {self.port}   |   PC local time: "
                 f"{lo:%Y-%m-%d %H:%M:%S} — {hi:%Y-%m-%d %H:%M:%S}")
        painter.drawText(QPoint(7, 18), title)
        painter.drawPixmap(QPoint(0, 29), canvas)
        painter.end()
        return pixmap

    def save_png(self, path):
        if self.file_recording is not None and Path(path).resolve() == self.file_recording.path:
            raise ValueError("Cannot overwrite the source measurement CSV.")
        if not self._png_image().save(str(path), "PNG"):
            raise OSError(f"Cannot save PNG: {path}")

    @staticmethod
    def _with_suffix(path, suffix):
        return path if Path(path).suffix else path+suffix

    def choose_csv(self):
        if not self.save_csv_button.isEnabled():
            return
        try:
            snapshot, model, port, markers = self._csv_payload()
        except Exception as exc:
            self.notify(str(exc), True)
            return
        suggested = self._suggested_path(".csv")
        if self.file_recording is not None:
            original = self.file_recording.path
            suggested = str(original.with_name(original.stem + "_annotated.csv"))
        path, _ = QFileDialog.getSaveFileName(self, "Save graph data", suggested,
                                              "CSV files (*.csv)")
        if path:
            try:
                path = csv_destination(self, path)
                if path is None:
                    return
                export_csv(snapshot, path, model=model, port=port, user_markers=markers)
                self.notify(f"Saved {snapshot.count:,} graph points to {path}")
            except Exception as exc:
                self.notify(str(exc), True)

    def choose_png(self):
        if not self.save_png_button.isEnabled():
            return
        # Capture the requested view before the dialog; a later selection change
        # must not retarget the file.
        try:
            pixmap = self._png_image()
        except Exception as exc:
            self.notify(str(exc), True)
            return
        protected_source = self.file_recording.path if self.file_recording is not None else None
        path, _ = QFileDialog.getSaveFileName(self, "Save graphs", self._suggested_path(".png"),
                                              "PNG images (*.png)")
        if path:
            try:
                path = self._with_suffix(path, ".png")
                if protected_source is not None and Path(path).resolve() == protected_source:
                    raise ValueError("Cannot overwrite the source measurement CSV.")
                if not pixmap.save(path, "PNG"):
                    raise OSError(f"Cannot save PNG: {path}")
                self.notify(f"Saved graph image to {path}")
            except Exception as exc:
                self.notify(str(exc), True)


class ArchiveDialog(QDialog):
    """Review disconnected sessions or one read-only CSV, without a transport."""
    def __init__(self, parent=None, *, notify=None):
        super().__init__(parent)
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.WindowTitleHint
                            | Qt.WindowType.WindowSystemMenuHint
                            | Qt.WindowType.WindowMinMaxButtonsHint
                            | Qt.WindowType.WindowCloseButtonHint)
        self.setWindowTitle("Offline recordings")
        screen = self.screen().availableGeometry()
        self.resize(min(1050, screen.width()-20), min(700, screen.height()-55))
        self.setMinimumSize(640, 400)
        self.setSizeGripEnabled(True)
        root = QVBoxLayout(self)
        self._entries = []
        self._sequence_entries = []
        self.sequence_panel = None
        self._file = None
        self._selected_entries = []
        self._notify = notify
        self._future = None
        self._cancel_import = Event()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="CSV-import")
        self._import_timer = QTimer(self)
        self._import_timer.setInterval(50)
        self._import_timer.timeout.connect(self._finish_import)
        self._disposed = False

        header = QHBoxLayout()
        self.open_csv_button = _button("Open CSV", self.choose_file, "primary")
        self.open_csv_button.setAutoDefault(False)
        self.open_csv_button.setDefault(False)
        self.selector = QComboBox()
        self.selector.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.selector.setMinimumContentsLength(14)
        self.selector.currentIndexChanged.connect(self._selected)
        self.display_mode = QComboBox()
        self.display_mode.addItem("Separate graphs", False)
        self.display_mode.addItem("Combined graph", True)
        header.addWidget(self.open_csv_button)
        header.addWidget(self.selector, 1)
        header.addSpacing(6)
        header.addWidget(self.display_mode)
        root.addLayout(header)
        self.panel = GraphPanel(archive=True, notify=self._report)
        root.addWidget(self.panel, 1)
        self.display_mode.currentIndexChanged.connect(
            self._layout_changed)
        self.notice = _muted("Open a measurement CSV or select a stopped session.")
        self.notice.setWordWrap(True)
        self.notice.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        root.addWidget(self.notice)
        self._rebuild_selector()

    def _report(self, message, error=False):
        self.notice.setText(message)
        self.notice.setObjectName("error" if error else "muted")
        self.notice.style().unpolish(self.notice)
        self.notice.style().polish(self.notice)
        if self._notify:
            self._notify(message, error)

    def set_entries(self, entries, sequence_entries=None):
        self._entries = list(entries)
        if sequence_entries is not None:
            self._sequence_entries = list(sequence_entries)
        self._rebuild_selector()

    def set_sequence_entries(self, entries):
        self._sequence_entries = list(entries)
        self._rebuild_selector()

    def _layout_changed(self, *_):
        combined = self.display_mode.currentData()
        if self.sequence_panel is not None and self.sequence_panel.recording is not None:
            self.sequence_panel.set_layout_mode(combined)
        else:
            self.panel.set_layout_mode(combined)

    def apply_theme(self):
        self.panel.apply_theme()
        if self.sequence_panel is not None:
            self.sequence_panel.apply_theme()

    def _show_sequence(self, recording, *, file_recording=None):
        if self.sequence_panel is None:
            # Instantiate the more expensive multi-source graphics only on demand.
            from .sequence_archive import SequenceArchivePanel
            self.sequence_panel = SequenceArchivePanel(self, notify=self._report)
            self.layout().insertWidget(self.layout().indexOf(self.panel)+1, self.sequence_panel, 1)
        self.panel.bind(None)
        self.panel.hide()
        self.sequence_panel.bind(recording, file_recording=file_recording)
        self.sequence_panel.show()
        self.sequence_panel.set_layout_mode(self.display_mode.currentData())

    def _show_ordinary(self):
        if self.sequence_panel is not None:
            self.sequence_panel.bind(None)
            self.sequence_panel.hide()
        self.panel.set_layout_mode(self.display_mode.currentData())
        self.panel.show()

    def _rebuild_selector(self, *, select_file=False):
        previous = ((self.sequence_panel.file_recording or self.sequence_panel.recording)
                    if self.sequence_panel is not None and self.sequence_panel.recording is not None else
                    self.panel.file_recording or self.panel.session)
        self.selector.blockSignals(True)
        self.selector.clear()
        self._selected_entries = []
        selected_index = -1
        if self._file is not None:
            data = self._file
            if isinstance(data, CsvSequenceRecording):
                self.selector.addItem(f"CSV · Sequence · {data.path.name} · {len(data.archive.series)} channels · "
                                      f"{data.archive.count:,} points")
                self._selected_entries.append(("sequence_file", data))
            else:
                self.selector.addItem(f"CSV · {data.model} · {data.port} · {data.path.name} · {data.snapshot.count:,} points")
                self._selected_entries.append(("file", data))
            if select_file or previous is data:
                selected_index = 0
        for sequence in reversed(self._sequence_entries):
            stamp = datetime.fromtimestamp(sequence.started_at).strftime("%d.%m %H:%M:%S")
            if sequence is previous and not select_file:
                selected_index = len(self._selected_entries)
            self.selector.addItem(f"Sequence · {stamp} · {sequence.run_id[:8]} · {sequence.phase} · "
                                  f"{len(sequence.series)} channels · {sequence.count:,} points")
            self._selected_entries.append(("sequence", sequence))
        for session, model, port in self._entries:
            running, count, _ = session.recording.status()
            if running or not (count or session.recording.event_count()):
                continue
            # Full recording bytes are only copied when a source is selected.
            if session is previous and selected_index < 0:
                selected_index = len(self._selected_entries)
            snapshot = getattr(session, "snapshot", None)
            alias = getattr(snapshot, "alias", None)
            title = f"{alias} · {model}" if alias else model
            self.selector.addItem(f"Session · {title} · {port} · {count:,} points")
            self._selected_entries.append(("session", (session, model, port)))
        if self._selected_entries:
            self.selector.setCurrentIndex(max(0, selected_index))
            self.selector.setEnabled(True)
        else:
            self.selector.addItem("No stopped recordings")
            self.selector.setEnabled(False)
        self.selector.blockSignals(False)
        self._selected()

    def _selected(self, *_):
        i = self.selector.currentIndex()
        if 0 <= i < len(self._selected_entries):
            kind, source = self._selected_entries[i]
            if kind == "sequence":
                self._show_sequence(source)
                self._report("Power Sequencing · completed run · PC local time · Save CSV to retain data and markers.")
                return
            if kind == "sequence_file":
                self._show_sequence(source.archive, file_recording=source)
                self._report(f"CSV · {source.path} · PC local time · changes saved only with Save CSV.")
                return
            self._show_ordinary()
            if kind == "file":
                self.panel.bind_file(source)
                self._report(f"CSV · {source.path} · PC local time · changes saved only with Save CSV.")
            else:
                session, model, port = source
                if session.recording.status()[0]:
                    self.panel.bind(None)
                    self._report("Stop the recording in the main window before opening it.", True)
                    return
                self.panel.bind(session, model=model, port=port)
                self._report("Session snapshot · original samples are held in memory until application exit.")
        else:
            self._show_ordinary()
            self.panel.bind(None)
            self._report("Open a measurement CSV or select a stopped session.")

    def choose_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Open graph recording", str(Path.home()),
                                             "Measurement CSV (*.csv)")
        if path:
            self.open_file(path)

    def open_file(self, path):
        if self._disposed or self._future is not None:
            return
        self._cancel_import = Event()
        self.open_csv_button.setEnabled(False)
        self._report(f"Reading {Path(path).name}…")
        self._future = self._executor.submit(load_offline_csv, path, cancelled=self._cancel_import.is_set)
        self._import_timer.start()

    def _finish_import(self):
        if self._future is None or not self._future.done():
            return
        future, self._future = self._future, None
        self._import_timer.stop()
        if self._disposed:
            return
        self.open_csv_button.setEnabled(True)
        try:
            recording = future.result()
        except ImportCancelled:
            self._report("CSV import cancelled.")
        except Exception as exc:
            self._report(f"Cannot open CSV: {exc}", True)
        else:
            if self._cancel_import.is_set():
                return
            # Only replace the previously loaded file after a successful import.
            self._file = recording
            self._rebuild_selector(select_file=True)

    def closeEvent(self, event):
        self._cancel_import.set()
        if not self._disposed and not self.panel._disposed:
            self.panel.bind(None)  # release full-resolution session graphics/snapshot
            if self.sequence_panel is not None:
                self.sequence_panel.bind(None)
                self.sequence_panel.hide()
        super().closeEvent(event)

    def dispose(self):
        if self._disposed:
            return
        self._disposed = True
        self._cancel_import.set()
        self._import_timer.stop()
        self._executor.shutdown(wait=False, cancel_futures=True)
        self.panel.dispose()
        if self.sequence_panel is not None:
            self.sequence_panel.dispose()
