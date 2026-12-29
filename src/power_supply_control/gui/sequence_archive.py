"""Read-only multi-instrument graphs for completed Power Sequencing sessions."""
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pyqtgraph as pg
from PySide6.QtCore import QDateTime, QPoint, QPointF, Qt
from PySide6.QtGui import QBrush, QColor, QCursor, QPainter, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDateTimeEdit, QDialog, QDialogButtonBox,
    QFileDialog, QFormLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QVBoxLayout, QWidget,
)

from ..offline_analysis import UserMarker, delta_text, MAX_MARKER_CAPTION
from ..sequence_csv import export_sequence_csv
from ..sequencing.run_recording import (
    SequenceAnnotation, nearest_sample, visible_markers, label_keys,
)
from .plot import (
    CHANNELS, INTERVALS, CURSOR_A, CURSOR_B, CompactPlotWidget, CombinedPlot, PcTimeAxis,
    _archive_cursor_line, _style_archive_line, _button, _muted, connectivity,
    envelope_indices, preview_rows, csv_destination,
)
from .theme import current_theme, themed, MUTED, FG, OFF_RED, set_property

DARK_COLORS = ("#83b8ff", "#64d7a7", "#e9bc78", "#c49af5", "#f28c8c", "#49d3dc",
               "#e9a7d5", "#bacb83")
LIGHT_COLORS = ("#2263a8", "#12805b", "#986015", "#8950ba", "#bd3948", "#087b8d",
                "#ab4787", "#62781c")


class SequenceArchivePanel(QWidget):
    """No transport, live polling or changes to the original device recordings."""
    def __init__(self, parent=None, *, notify=None):
        super().__init__(parent)
        self.notify = notify or (lambda *_: None)
        self.recording = None
        self.file_recording = None
        self._file_marker_binding = None
        self._file_markers = []
        self.combined_mode = False
        self._guard = False
        self._cursor_guard = False
        self._span = None
        self._custom = None
        self._cache = {}
        self._series = {}
        self._items = {}
        self._curves = {}
        self._event_items = []
        self._user_items = []
        self._annotations = {}  # preserved when switching completed sessions
        self._cursor_times = {"A": None, "B": None}
        self._cursor_points = {"A": None, "B": None}
        self._generation = 0
        self._disposed = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)
        top = QHBoxLayout()
        self.status = _muted("No sequence recording")
        top.addWidget(self.status, 1)
        self.save_png_button = _button("Save PNG", self.choose_png)
        self.save_csv_button = _button("Save CSV", self.choose_csv)
        self.save_csv_button.setEnabled(False)
        self.save_csv_button.setToolTip("Save all participating sources, events and user markers, independent of filters.")
        top.addWidget(self.save_png_button)
        top.addWidget(self.save_csv_button)
        root.addLayout(top)

        options = QHBoxLayout()
        self.visibility = {}
        for key, title, _, _, _ in CHANNELS:
            check = QCheckBox(title)
            check.setChecked(True)
            check.toggled.connect(self._visibility_changed)
            self.visibility[key] = check
            options.addWidget(check)
        self.events_check = QCheckBox("Events")
        self.events_check.setChecked(True)
        self.events_check.toggled.connect(self._draw_events)
        options.addWidget(self.events_check)
        options.addStretch(1)
        self.mode = QComboBox()
        for title, key in (("All points", "all"), ("Last interval", "last"), ("Time range", "range")):
            self.mode.addItem(title, key)
        self.interval = QComboBox()
        for title, seconds in INTERVALS:
            self.interval.addItem(title, seconds)
        self.interval.setCurrentIndex(2)
        self.reset_view_button = _button("Reset view", self.reset_view)
        options.addWidget(self.mode)
        options.addWidget(self.interval)
        options.addWidget(self.reset_view_button)
        root.addLayout(options)

        self.custom_range = QWidget()
        times = QHBoxLayout(self.custom_range)
        times.setContentsMargins(0, 0, 0, 0)
        self.time_from = QDateTimeEdit()
        self.time_to = QDateTimeEdit()
        for name, edit in (("From", self.time_from), ("To", self.time_to)):
            edit.setDisplayFormat("yyyy-MM-dd HH:mm:ss.zzz")
            edit.setCalendarPopup(True)
            times.addWidget(_muted(name))
            times.addWidget(edit, 1)
        times.addWidget(_button("Apply", self._apply_custom))
        root.addWidget(self.custom_range)
        self.custom_range.hide()
        self.mode.currentIndexChanged.connect(self._filter_changed)
        self.interval.currentIndexChanged.connect(self._filter_changed)

        analysis = QHBoxLayout()
        self.analysis_source = QComboBox()
        self.analysis_source.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.analysis_source.setMinimumContentsLength(10)
        self.analysis_source.setToolTip("Both cursors and new markers use original samples of this source/channel.")
        self.analysis_source.currentIndexChanged.connect(self._analysis_changed)
        analysis.addWidget(_muted("Analysis source"))
        analysis.addWidget(self.analysis_source, 1)
        self.cursor_check = QCheckBox("Cursor A")
        self.cursor_b_check = QCheckBox("Cursor B")
        self.cursor_check.toggled.connect(self._update_cursors)
        self.cursor_b_check.toggled.connect(self._update_cursors)
        for check in (self.cursor_check, self.cursor_b_check):
            analysis.addWidget(check)
        self.add_marker_button = _button("Add marker", self._marker_mode)
        self.add_marker_button.setCheckable(True)
        self.add_marker_button.setAutoDefault(False)
        self.add_marker_button.setToolTip("Select Analysis source, then click a signal graph to annotate an exact sample.")
        self.manage_markers_button = _button("Markers…", self._manage_markers)
        for button in (self.add_marker_button, self.manage_markers_button):
            analysis.addWidget(button)
        self.marker_status = _muted("0 markers")
        analysis.addWidget(self.marker_status)
        root.addLayout(analysis)

        self.cursor_readout = QLabel()
        self.cursor_readout.setTextFormat(Qt.TextFormat.PlainText)
        self.cursor_readout.setWordWrap(True)
        self.cursor_readout.setObjectName("muted")
        self.cursor_readout.hide()
        root.addWidget(self.cursor_readout)

        self.plot_area = QWidget()
        body = QHBoxLayout(self.plot_area)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(6)
        self.sources = QListWidget()
        self.sources.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.sources.setStyleSheet("QListWidget::item { padding: 3px 4px; margin: 0px 0px 2px 0px; }")
        self.sources.setMinimumWidth(125)
        self.sources.setMaximumWidth(220)
        self.sources.setToolTip("Check the sources/channels to display. Colors identify instruments.")
        self.sources.itemChanged.connect(self._sources_changed)
        body.addWidget(self.sources, 1)
        self.canvas = QWidget()
        plots = QVBoxLayout(self.canvas)
        plots.setContentsMargins(0, 0, 0, 0)
        plots.setSpacing(4)
        self.plots = {}
        self._lines = {}
        self._cursor_dots = {}
        for key, title, unit, color, _ in CHANNELS:
            plot = CompactPlotWidget(axisItems={"bottom": PcTimeAxis(orientation="bottom")},
                                     background=themed("#19212b"))
            item = plot.getPlotItem()
            item.setMenuEnabled(False)
            item.hideButtons()
            item.showGrid(x=True, y=True, alpha=.20)
            item.getAxis("left").setWidth(83)
            item.getAxis("left").enableAutoSIPrefix(False)
            item.getAxis("bottom").setHeight(24)
            item.setLabel("left", title, units=unit, color=themed(color))
            view = item.vb
            view.disableAutoRange()
            view.setMouseEnabled(x=True, y=False)
            view.setLimits(xMin=-2208988800.0, xMax=4102444800.0, minXRange=.01)
            view.sigXRangeChanged.connect(lambda _, span, k=key: self._x_changed(k, span))
            plot.scene().sigMouseClicked.connect(lambda event, k=key: self._plot_clicked(k, event))
            self.plots[key] = plot
            for name in ("A", "B"):
                line = _archive_cursor_line(name)
                view.addItem(line, ignoreBounds=True)
                line.sigPositionChanged.connect(lambda line, k=key, n=name: self._line_moved(k, n, line.value()))
                self._lines[key, name] = line
            plots.addWidget(plot, 1)
        self.combined_plot = CombinedPlot()
        for key, *_ in CHANNELS:
            # Use its independent axes, not the ordinary single-source traces.
            self.combined_plot.curves[key].hide()
            self.combined_plot.dots[key].hide()
        self._lines["combined", "A"] = self.combined_plot.cursor
        self._lines["combined", "B"] = self.combined_plot.cursor_b
        for name in ("A", "B"):
            self._lines["combined", name].sigPositionChanged.connect(
                lambda line, n=name: self._line_moved("combined", n, line.value()))
        self.combined_plot.views["voltage"].sigXRangeChanged.connect(
            lambda _, span: self._x_changed("combined", span))
        self.combined_plot.scene().sigMouseClicked.connect(lambda event: self._plot_clicked("combined", event))
        plots.addWidget(self.combined_plot, 1)
        self.combined_plot.hide()
        # Highlight the actual sample corresponding to each cursor on every
        # visible signal, without introducing an interpolated reading.
        for combined in (False, True):
            for key, *_ in CHANNELS:
                view = self._view(key, combined)
                for name in ("A", "B"):
                    dot=pg.ScatterPlotItem(size=9, symbol="o",
                                          pen=pg.mkPen(themed(CURSOR_A if name=="A" else CURSOR_B), width=2),
                                          brush=pg.mkBrush(themed("#19212b")))
                    dot.hide()
                    dot.setZValue(32)
                    view.addItem(dot, ignoreBounds=True)
                    self._cursor_dots[combined,key,name]=dot
        body.addWidget(self.canvas, 5)
        root.addWidget(self.plot_area, 1)
        self.apply_theme()
        self._filter_changed()
        self._update_controls()

    @property
    def user_markers(self):
        if self.file_recording is not None:
            return self._file_markers
        return self._annotations.setdefault(self.recording.run_id, []) if self.recording else []

    def _color(self, index):
        palette = LIGHT_COLORS if current_theme() == "light" else DARK_COLORS
        if index < len(palette):
            return palette[index]
        return QColor.fromHsv((index * 137) % 360,
                              165 if current_theme() == "dark" else 210,
                              235 if current_theme() == "dark" else 165).name()

    def _pen(self, series, key=None):
        pen = pg.mkPen(self._color(series.color_index), width=1.6 if series.channel_index == 0 else 1.8)
        if key is None:
            if series.channel_index:
                pen.setStyle(Qt.PenStyle.DashLine)
        else:
            # Combined view: distinct patterns for V/I/P and for the two channels.
            patterns = {
                "voltage": (None, [7, 3]),
                "current": ([1, 3], [7, 3, 1, 3]),
                "power": ([3, 3], [8, 3, 3, 3]),
            }
            pattern = patterns[key][int(bool(series.channel_index))]
            if pattern is not None:
                pen.setDashPattern(pattern)
        return pen

    def _view(self, key, combined=None):
        if combined is None:
            combined = self.combined_mode
        return self.combined_plot.views[key] if combined else self.plots[key].getViewBox()

    def _active_keys(self):
        return [key for key, *_ in CHANNELS if self.visibility[key].isChecked()]

    def _visible_sources(self):
        return {key for key, item in self._items.items() if item.checkState() == Qt.CheckState.Checked}

    def _clear_items(self, items):
        for view, item in items:
            view.removeItem(item)
        items.clear()

    def bind(self, recording, *, file_recording=None):
        if recording is self.recording and file_recording is self.file_recording:
            return
        # A CSV may share the original run ID but contain a different set of
        # annotations. Its working labels must not mutate the in-memory run.
        if file_recording is not None and file_recording is not self._file_marker_binding:
            self._file_marker_binding = file_recording
            self._file_markers = list(file_recording.user_markers)
        self.file_recording = file_recording
        self._guard = True
        self._generation += 1
        try:
            self._clear_items(self._event_items)
            self._clear_items(self._user_items)
            for view, curve, dots in self._curves.values():
                view.removeItem(curve)
                view.removeItem(dots)
            self._curves.clear()
            self._cache.clear()
            self._items.clear()
            self._series.clear()
            self.recording = recording
            self._span = self._custom = None
            self._cursor_times = {"A": None, "B": None}
            self._cursor_points = {"A": None, "B": None}
            self.cursor_check.setChecked(False)
            self.cursor_b_check.setChecked(False)
            self.add_marker_button.setChecked(False)
            self.sources.blockSignals(True)
            try:
                self.sources.clear()
                if recording is not None:
                    for s in recording.series:
                        self._series[s.key] = s
                        self._cache[s.key] = {}
                        item = QListWidgetItem(("━ " if not s.channel_index else "┄ ") + s.title)
                        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                        item.setCheckState(Qt.CheckState.Checked)
                        item.setForeground(QBrush(QColor(self._color(s.color_index))))
                        item.setToolTip(f"{s.title}\n{s.model} · {s.port} · {s.view.count:,} points")
                        self.sources.addItem(item)
                        self._items[s.key] = item
                        for combined in (False, True):
                            for key, *_ in CHANNELS:
                                view = self._view(key, combined)
                                curve = pg.PlotDataItem(pen=self._pen(s, key if combined else None))
                                curve.setDownsampling(ds=1, auto=False)
                                dots = pg.ScatterPlotItem(pen=None, brush=pg.mkBrush(self._color(s.color_index)), size=4)
                                view.addItem(curve)
                                view.addItem(dots, ignoreBounds=True)
                                self._curves[combined, s.key, key] = view, curve, dots
                    lo, hi = recording.bounds
                    self._custom = (lo, max(lo+.01, hi))
                    self.time_from.setDateTime(QDateTime.fromMSecsSinceEpoch(round(lo*1000)))
                    self.time_to.setDateTime(QDateTime.fromMSecsSinceEpoch(round(max(lo+.01,hi)*1000)))
            finally:
                self.sources.blockSignals(False)
            self._rebuild_analysis_sources()
        finally:
            self._guard = False
        self._marker_mode()
        self.reset_view()

    def _rebuild_analysis_sources(self):
        old = self.analysis_source.currentData()
        self.analysis_source.blockSignals(True)
        try:
            self.analysis_source.clear()
            for s in self._series.values():
                if s.key in self._visible_sources():
                    # Store an index as itemData to avoid tuple/QVariant conversions.
                    self.analysis_source.addItem(s.title, list(self._series).index(s.key))
            i = self.analysis_source.findData(old)
            self.analysis_source.setCurrentIndex(i if i >= 0 else 0)
        finally:
            self.analysis_source.blockSignals(False)

    def _analysis_key(self):
        index = self.analysis_source.currentData()
        keys = list(self._series)
        return keys[index] if isinstance(index, int) and 0 <= index < len(keys) else None

    def _sources_changed(self, *_):
        if self._guard:
            return
        self._rebuild_analysis_sources()
        self._redraw()

    def _analysis_changed(self, *_):
        self._update_controls()
        self._update_cursors()

    def _visibility_changed(self, *_):
        if self._guard:
            return
        self._update_plot_visibility()
        self._redraw()

    def _update_plot_visibility(self):
        active = self._active_keys()
        for key in self.plots:
            self.plots[key].setVisible(not self.combined_mode and key in active)
            self.combined_plot.axes[key].setVisible(key in active)
        self.combined_plot.setVisible(self.combined_mode and bool(active))

    def set_layout_mode(self, combined):
        self.combined_mode = bool(combined)
        self._guard = True
        try:
            self._update_plot_visibility()
            self._synchronize_x()
        finally:
            self._guard = False
        self._redraw()

    def _bounds(self):
        if self.recording is None:
            return None
        lo, hi = self.recording.bounds
        mode = self.mode.currentData()
        if mode == "last":
            lo = max(lo, hi-float(self.interval.currentData()))
        elif mode == "range" and self._custom is not None:
            lo, hi = self._custom
        return lo, hi

    def _filter_changed(self, *_):
        mode = self.mode.currentData()
        self.interval.setVisible(mode == "last")
        self.custom_range.setVisible(mode == "range")
        if not self._guard:
            self.reset_view()

    def _apply_custom(self):
        lo, hi = (edit.dateTime().toMSecsSinceEpoch()/1000 for edit in (self.time_from, self.time_to))
        if hi <= lo:
            self.notify("The end time must be later than the start time.", True)
            return
        self._custom = lo, hi
        self.reset_view()

    def reset_view(self):
        bounds = self._bounds()
        if bounds is not None:
            lo, hi = bounds
            pad = max(.05, (hi-lo)*.015)
            self._span = lo-pad, hi+pad
            self._synchronize_x()
        self._redraw()

    def _synchronize_x(self):
        if self._span is None:
            return
        old, self._guard = self._guard, True
        try:
            for plot in self.plots.values():
                plot.getViewBox().setXRange(*self._span, padding=0)
            self.combined_plot.set_x(self._span)
        finally:
            self._guard = old

    def _x_changed(self, key, span):
        if self._guard or self.recording is None or self._disposed:
            return
        if (key == "combined") != self.combined_mode or (key != "combined" and key not in self._active_keys()):
            return
        self._span = tuple(map(float, span))
        self._synchronize_x()
        self._redraw()

    def _visible_bounds(self):
        if self._span is None or self._bounds() is None:
            return 1., 0.
        lo, hi = self._bounds()
        return max(lo, self._span[0]), min(hi, self._span[1])

    def _redraw(self):
        if self._guard or self._disposed:
            return
        self._guard = True
        try:
            lo, hi = self._visible_bounds()
            keys, signals = self._visible_sources(), self._active_keys()
            visible = {}
            count = 0
            if lo <= hi:
                for key in keys:
                    rows, n = preview_rows(self._series[key].view, lo, hi, self._cache[key])
                    visible[key] = rows
                    count += n
            for (combined, source, signal), (_, curve, dots) in self._curves.items():
                shown = combined == self.combined_mode and source in visible and signal in signals
                curve.setVisible(shown)
                dots.setVisible(shown)
                if not shown:
                    # Free hidden render buffers; the immutable original data
                    # is retained in the archive itself.
                    if curve.xData is not None and len(curve.xData):
                        curve.setData([], [])
                        dots.setData(x=[], y=[])
                    continue
                col = next(c for k, _, _, _, c in CHANNELS if k == signal)
                rows = visible[source]
                selected = rows[envelope_indices(rows, col)]
                mask = connectivity(selected)
                curve.setData(selected[:, 0], selected[:, col], connect=mask)
                isolated = ~mask.copy()
                if len(isolated):
                    isolated[1:] &= ~mask[:-1]
                    if len(isolated) <= 250:
                        isolated[:] = True
                dots.setData(x=selected[isolated, 0], y=selected[isolated, col])
            for key, _, _, _, col in CHANNELS:
                data = [r[:, col] for r in visible.values() if len(r)]
                if data:
                    vmin, vmax = min(float(r.min()) for r in data), max(float(r.max()) for r in data)
                    pad = max((vmax-vmin)*.08, .005 if col == 2 else .02, abs(vmax)*.02 if vmax==vmin else 0)
                    span = vmin-pad, vmax+pad
                else:
                    span = (0, 1)
                self._view(key).setYRange(*span, padding=0)
            if self.recording:
                self.status.setText(f"{self.recording.phase} · {self.recording.count:,} points "
                                    f"({count:,} visible) · {len(self.recording.markers)} events")
            else:
                self.status.setText("No sequence recording")
            self._draw_events()
            self._draw_user_markers()
            self._update_cursors()
            self._update_controls()
        finally:
            self._guard = False

    def _draw_events(self, *_):
        self._clear_items(self._event_items)
        if not self.recording or not self.events_check.isChecked() or not self._active_keys():
            return
        lo, hi = self._visible_bounds()
        if hi < lo:
            return
        keys = self._visible_sources()
        if not keys:
            return
        shown = visible_markers(self.recording.markers, keys, lo, hi)
        active = self._active_keys()
        targets = [self.combined_plot.views["voltage"]] if self.combined_mode else [self._view(k) for k in active]
        width = max(1, targets[0].width())
        labels = label_keys(shown, *self._span, width)
        # Reduce only rendered geometry in very dense areas; all markers remain
        # in the immutable archive, and zooming restores distinct events.
        bins = {}
        for m in sorted(shown, key=lambda m: (not m.fault, m.timestamp)):
            pixel = int((m.timestamp-self._span[0])/max(self._span[1]-self._span[0], 1e-9)*width/4)
            bins.setdefault((m.instrument, m.channel, pixel), m)
        selected = {m.key: m for m in bins.values()}
        selected.update((m.key, m) for m in shown if m.key in labels)
        same_time = {}
        for m in sorted(selected.values(), key=lambda m: m.timestamp):
            same_time.setdefault(m.timestamp, []).append(m)
        colors = {s.instrument: self._color(s.color_index) for s in self._series.values()}
        for stamp, events in same_time.items():
            detail = datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            detail += "\n" + "\n".join(m.detail for m in events)
            for index, m in enumerate(events):
                ink = colors.get(m.instrument, themed(OFF_RED))
                for i, view in enumerate(targets):
                    line = pg.InfiniteLine(pos=stamp, angle=90, movable=False,
                        pen=pg.mkPen(ink, width=2 if m.fault else 1.3, style=Qt.PenStyle.DashLine),
                        label=m.caption if i == 0 and m.key in labels else None,
                        labelOpts={"color": ink, "position": max(.25, .85-index*.08)})
                    # Same timestamp: keep the actual X and stagger colored dots.
                    line.addMarker("o", position=max(.3,.94-index*.07), size=10 if m.fault else 8)
                    line.setToolTip(detail)
                    line.setZValue(25)
                    view.addItem(line, ignoreBounds=True)
                    self._event_items.append((view, line))

    def _cursor_enabled(self, name):
        return (self.cursor_check if name == "A" else self.cursor_b_check).isChecked()

    def _point(self, timestamp):
        key = self._analysis_key()
        if key is None:
            return None
        return nearest_sample(self._series[key].view, timestamp, *self._visible_bounds())

    def _update_cursors(self, *_):
        if self._cursor_guard or self._disposed:
            return
        self._cursor_guard = True
        try:
            lo, hi = self._visible_bounds()
            readings = []
            for name in ("A", "B"):
                point = None
                if self._cursor_enabled(name) and self._analysis_key() is not None and lo <= hi and self._active_keys():
                    timestamp = self._cursor_times[name]
                    if timestamp is None:
                        timestamp = lo+(hi-lo)*(1/3 if name=="A" else 2/3)
                    if lo <= timestamp <= hi:
                        point = self._point(timestamp)
                    if point is not None:
                        self._cursor_times[name] = point.timestamp
                        readings.append(point.reading_text(name))
                    else:
                        readings.append(f"Cursor {name} · no sample in view")
                self._cursor_points[name] = point
                for (key, n), line in self._lines.items():
                    if n != name:
                        continue
                    visible = point is not None and ((key=="combined" and self.combined_mode)
                               or (not self.combined_mode and key in self._active_keys()))
                    if visible:
                        line.setValue(point.timestamp)
                    line.setVisible(visible)
                    if visible:
                        line.setToolTip(self._series[self._analysis_key()].title+" · "+point.reading_text(name))
                for (combined,key,n),dot in self._cursor_dots.items():
                    if n != name:
                        continue
                    visible = point is not None and combined==self.combined_mode and key in self._active_keys()
                    if visible:
                        dot.setData(x=[point.timestamp],y=[point.value(key)])
                    dot.setVisible(visible)
            a, b = self._cursor_points.values()
            if a is not None and b is not None:
                readings.append(delta_text(a,b))
            self.cursor_readout.setText("\n".join(readings))
            self.cursor_readout.setVisible(bool(readings))
        finally:
            self._cursor_guard = False

    def _line_moved(self, key, name, timestamp):
        if self._cursor_guard or self._guard or not self._cursor_enabled(name):
            return
        if (key == "combined") != self.combined_mode:
            return
        lo,hi = self._visible_bounds()
        if lo <= hi:
            self._cursor_times[name] = min(hi,max(lo,float(timestamp)))
            self._update_cursors()

    def _plot_clicked(self, key, event):
        if self.recording is None or event.button() != Qt.MouseButton.LeftButton:
            return
        if (key=="combined") != self.combined_mode or (key!="combined" and key not in self._active_keys()):
            return
        view = self.combined_plot.views["voltage"] if key=="combined" else self._view(key)
        if not view.sceneBoundingRect().contains(event.scenePos()):
            return
        timestamp = view.mapSceneToView(event.scenePos()).x()
        if self.add_marker_button.isChecked():
            self._place_marker(key, timestamp, event.scenePos())
            return
        active = [n for n in ("A","B") if self._cursor_enabled(n)]
        if active:
            name = min(active, key=lambda n: abs((self._cursor_times[n] if self._cursor_times[n] is not None
                                                  else timestamp)-timestamp))
            self._line_moved(key,name,timestamp)

    def _marker_mode(self, *_):
        self._update_controls()
        active = self.add_marker_button.isChecked()
        set_property(self.add_marker_button, "active", "true" if active else "false")
        cursor = QCursor(Qt.CursorShape.CrossCursor if active else Qt.CursorShape.ArrowCursor)
        for plot in (*self.plots.values(), self.combined_plot):
            plot.setCursor(cursor)

    def _place_marker(self, signal, timestamp, scene_pos):
        point, key = self._point(timestamp), self._analysis_key()
        generation = self._generation
        if point is None or key is None:
            self.notify("No recorded sample for the selected source in this interval.", True)
            return
        self.add_marker_button.setChecked(False)
        self._marker_mode()
        if signal == "combined":
            signal = min(self._active_keys(), key=lambda k: abs(
                self._view(k).mapViewToScene(QPointF(point.timestamp,point.value(k))).y()-scene_pos.y()))
        caption, ok = QInputDialog.getText(self, "Add marker",
            f"{self._series[key].title} · {signal.title()}\n{point.local_time()}\nCaption:")
        if ok and generation == self._generation:
            try:
                self.user_markers.append(SequenceAnnotation(key, UserMarker(point, signal, caption)))
                self._draw_user_markers()
                self._update_controls()
            except ValueError as exc:
                self.notify(str(exc), True)

    def _draw_user_markers(self):
        self._clear_items(self._user_items)
        lo, hi = self._visible_bounds()
        keys, active = self._visible_sources(), self._active_keys()
        for annotation in self.user_markers:
            m = annotation.marker
            if annotation.source not in keys or m.channel not in active or not lo <= m.point.timestamp <= hi:
                continue
            s = self._series[annotation.source]
            color = self._color(s.color_index)
            view = self._view(m.channel)
            dot = pg.ScatterPlotItem(x=[m.point.timestamp], y=[m.value], size=12, symbol="d",
                                     pen=pg.mkPen(color, width=2), brush=pg.mkBrush(color))
            label = pg.TextItem(text=m.caption, color=color,
                                anchor=(1 if m.point.timestamp > (lo+hi)/2 else 0, 1),
                                fill=pg.mkBrush(themed("#19212b")))
            label.setPos(m.point.timestamp,m.value)
            for item in (dot,label):
                view.addItem(item,ignoreBounds=True)
                item.setToolTip(s.title+" · "+m.description())
                item.setZValue(35)
                self._user_items.append((view,item))

    def _manage_markers(self):
        if not self.user_markers:
            return
        generation = self._generation
        dialog = QDialog(self)
        dialog.setWindowTitle("User markers")
        form = QFormLayout(dialog)
        selector = QComboBox()
        selector.setMinimumContentsLength(22)
        form.addRow("Marker",selector)
        info = _muted("")
        info.setWordWrap(True)
        form.addRow(info)
        caption = QLineEdit()
        caption.setMaxLength(MAX_MARKER_CAPTION)
        form.addRow("Caption",caption)
        actions = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        save = actions.addButton("Save label",QDialogButtonBox.ButtonRole.ApplyRole)
        delete = actions.addButton("Delete",QDialogButtonBox.ButtonRole.DestructiveRole)
        actions.rejected.connect(dialog.reject)
        form.addRow(actions)

        def selected(*_):
            i=selector.currentIndex()
            valid=generation==self._generation and 0<=i<len(self.user_markers)
            save.setEnabled(valid)
            delete.setEnabled(valid)
            caption.setEnabled(valid)
            if valid:
                a=self.user_markers[i]
                info.setText(self._series[a.source].title+" · "+a.marker.description())
                caption.setText(a.marker.caption)
            else:
                caption.clear()
                info.clear()

        def rebuild(i):
            selector.blockSignals(True)
            selector.clear()
            for a in self.user_markers:
                selector.addItem(a.marker.caption)
            selector.setCurrentIndex(min(i,len(self.user_markers)-1))
            selector.blockSignals(False)
            selected()

        def edit(remove=False):
            i=selector.currentIndex()
            if generation!=self._generation or not 0<=i<len(self.user_markers):
                return
            if remove:
                del self.user_markers[i]
            else:
                try:
                    old=self.user_markers[i]
                    self.user_markers[i]=replace(old,marker=replace(old.marker,caption=caption.text()))
                except ValueError as exc:
                    self.notify(str(exc),True)
                    return
            rebuild(i)
            self._draw_user_markers()
            self._update_controls()

        selector.currentIndexChanged.connect(selected)
        save.clicked.connect(lambda:edit())
        delete.clicked.connect(lambda:edit(True))
        rebuild(0)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _update_controls(self):
        source = self._analysis_key()
        has_source = source is not None and self._series[source].view.count>0 and bool(self._active_keys())
        for w in (self.cursor_check,self.cursor_b_check,self.add_marker_button):
            w.setEnabled(has_source)
        self.manage_markers_button.setEnabled(bool(self.user_markers))
        self.marker_status.setText("Click a curve…" if self.add_marker_button.isChecked()
                                   else f"{len(self.user_markers)} markers")
        self.save_png_button.setEnabled(bool(self.recording and self._visible_sources() and self._active_keys()))
        self.save_csv_button.setEnabled(self.recording is not None)

    def apply_theme(self):
        old, self._guard = self._guard, True
        try:
            self.plot_area.setStyleSheet(f"background: {themed('#19212b')};")
            for key, title, unit, color, _ in CHANNELS:
                plot = self.plots[key]
                plot.setBackground(themed("#19212b"))
                plot.setLabel("left",title,units=unit,color=themed(color))
                for edge in ("left","bottom"):
                    axis=plot.getAxis(edge)
                    axis.setTextPen(pg.mkPen(themed(MUTED)))
                    axis.setPen(pg.mkPen(themed("#455568")))
            self.combined_plot.apply_theme()
            for (key,name),line in self._lines.items():
                _style_archive_line(line,name)
            for (_,_,name),dot in self._cursor_dots.items():
                dot.setPen(pg.mkPen(themed(CURSOR_A if name=="A" else CURSOR_B),width=2))
                dot.setBrush(pg.mkBrush(themed("#19212b")))
            self.sources.blockSignals(True)
            try:
                for s in self._series.values():
                    color=self._color(s.color_index)
                    self._items[s.key].setForeground(QBrush(QColor(color)))
                    for combined in (False,True):
                        for k, *_ in CHANNELS:
                            _,curve,dots=self._curves[combined,s.key,k]
                            curve.setPen(self._pen(s,k if combined else None))
                            dots.setBrush(pg.mkBrush(color))
            finally:
                self.sources.blockSignals(False)
        finally:
            self._guard=old
        self._redraw()

    def showEvent(self, event):
        super().showEvent(event)
        if self.recording is not None:
            self._draw_events()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not self._guard and self.recording is not None and self._span is not None:
            self._draw_events()

    def _png_image(self):
        if not self.recording or not self._active_keys() or not self._visible_sources():
            raise ValueError("Select a recording and at least one visible trace.")
        self._redraw()
        canvas=self.plot_area.grab()
        ratio=canvas.devicePixelRatio()
        pixmap=QPixmap(canvas.width(), canvas.height()+int(30*ratio))
        pixmap.setDevicePixelRatio(ratio)
        pixmap.fill(QColor(themed("#19212b")))
        painter=QPainter(pixmap)
        try:
            painter.setPen(QColor(themed(FG)))
            lo,hi=(datetime.fromtimestamp(x) for x in self._span)
            painter.drawText(QPoint(7,18),f"Power Sequencing · {self.recording.run_id[:8]} · "
                             f"{lo:%Y-%m-%d %H:%M:%S} — {hi:%Y-%m-%d %H:%M:%S} · PC local time")
            painter.drawPixmap(QPoint(0,30),canvas)
        finally:
            painter.end()
        return pixmap

    def save_csv(self,path):
        if self.recording is None:
            raise ValueError("No sequence recording selected.")
        export_sequence_csv(self.recording,path,user_markers=tuple(self.user_markers))

    def choose_csv(self):
        if self.recording is None:
            return
        recording,markers=self.recording,tuple(self.user_markers)
        suggested=Path.home()/f"Sequence_{recording.run_id[:8]}.csv"
        if self.file_recording is not None:
            original=self.file_recording.path
            suggested=original.with_name(original.stem+"_annotated.csv")
        path,_=QFileDialog.getSaveFileName(self,"Save sequence data",str(suggested),"CSV files (*.csv)")
        if path:
            try:
                path=csv_destination(self,path)
                if path is None:
                    return
                export_sequence_csv(recording,path,user_markers=markers)
                self.notify(f"Saved {recording.count:,} sequence points and {len(markers)} user markers to {path}")
            except Exception as exc:
                self.notify(str(exc),True)

    def save_png(self,path):
        if self.file_recording is not None and Path(path).resolve()==self.file_recording.path:
            raise ValueError("Cannot overwrite the source measurement CSV.")
        if not self._png_image().save(str(path),"PNG"):
            raise OSError(f"Cannot save PNG: {path}")

    def choose_png(self):
        try:
            pixmap=self._png_image()
        except Exception as exc:
            self.notify(str(exc),True)
            return
        source_path=self.file_recording.path if self.file_recording is not None else None
        path,_=QFileDialog.getSaveFileName(self,"Save sequence graphs",
            str(Path.home()/f"Sequence_{self.recording.run_id[:8]}.png"),"PNG images (*.png)")
        if path:
            path=path if Path(path).suffix else path+".png"
            if source_path is not None and Path(path).resolve()==source_path:
                self.notify("Cannot overwrite the source measurement CSV.",True)
                return
            if pixmap.save(path,"PNG"):
                self.notify(f"Saved sequence graph image to {path}")
            else:
                self.notify(f"Cannot save PNG: {path}",True)

    def dispose(self):
        if self._disposed:
            return
        self.bind(None)
        self._disposed=True
        self._annotations.clear()
        self._file_marker_binding = None
        self._file_markers.clear()
        self.combined_plot.dispose()
