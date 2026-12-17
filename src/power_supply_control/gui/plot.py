"""Device-local recording controls and synchronized PC-time measurement graphs."""
from datetime import datetime
from math import ceil
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QDateTime, QPoint, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDateTimeEdit, QDialog, QFileDialog, QHBoxLayout,
    QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from ..recording import COLUMNS, export_csv
from .theme import BLUE, GREEN, MUTED

CHANNELS = (
    ("voltage", "Voltage", "V", BLUE, 1),
    ("current", "Current", "A", GREEN, 2),
    ("power", "Power", "W", "#e9bc78", 3),
)
INTERVALS = (
    ("10 s", 10), ("30 s", 30), ("1 min", 60), ("5 min", 300),
    ("15 min", 900), ("30 min", 1800), ("1 hour", 3600),
    ("6 hours", 21600), ("12 hours", 43200), ("24 hours", 86400),
)
POINT_BUDGET = 4500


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


def connectivity(rows):
    """Curve mask: do not join unrelated segments or backwards/equal timestamps."""
    result = np.zeros(len(rows), dtype=bool)
    if len(rows) > 1:
        result[:-1] = (rows[:-1, 4] == rows[1:, 4]) & (rows[1:, 0] > rows[:-1, 0])
    return result


def _button(text, callback, name=None):
    b = QPushButton(text)
    if name:
        b.setObjectName(name)
    b.clicked.connect(callback)
    return b


def _muted(text):
    widget = QLabel(text)
    widget.setObjectName("muted")
    widget.setTextFormat(Qt.TextFormat.PlainText)
    return widget


class GraphPanel(QWidget):
    """Reusable plot panel. Never owns a transport or reads SCPI."""
    def __init__(self, parent=None, *, archive=False, notify=None):
        super().__init__(parent)
        self.archive = archive
        self.notify = notify or (lambda *args: None)
        self.session = None
        self.model = ""
        self.port = ""
        self.revision = None
        self.rows = np.empty((0, COLUMNS))
        self.filtered = self.rows
        self.running = False
        self._range_guard = False
        self._cursor_guard = False
        self._view = None
        self._cursor_time = None
        self._cursor_enabled = False
        self._disposed = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(35)
        self._timer.timeout.connect(self._draw_visible)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        commands = QHBoxLayout()
        commands.setSpacing(6)
        self.run_button = _button("RUN", self.start, "primary")
        self.stop_button = _button("STOP", self.stop)
        self.clear_button = _button("CLEAR", self.clear)
        self.clear_button.setToolTip("Delete all captured points for this recording; RUN continues if active.")
        if not archive:
            commands.addWidget(self.run_button)
            commands.addWidget(self.stop_button)
        commands.addWidget(self.clear_button)
        commands.addSpacing(5)
        self.capture_status = _muted("STOPPED · 0 points")
        commands.addWidget(self.capture_status)
        commands.addStretch(1)
        self.save_png_button = _button("Save PNG", self.choose_png)
        self.save_csv_button = _button("Save CSV", self.choose_csv)
        self.save_csv_button.setToolTip("Export ALL recorded samples, irrespective of channel visibility, filter and zoom.")
        self.save_png_button.setToolTip("Export the visible plots, with their displayed scales and cursor.")
        commands.addWidget(self.save_png_button)
        commands.addWidget(self.save_csv_button)
        root.addLayout(commands)

        options = QHBoxLayout()
        options.setSpacing(6)
        self.visibility = {}
        for key, title, _, color, _ in CHANNELS:
            check = QCheckBox(title)
            check.setStyleSheet(f"QCheckBox {{ color: {color}; }}")
            check.setChecked(True)
            check.toggled.connect(lambda checked, name=key: self._visibility_changed(name, checked))
            self.visibility[key] = check
            options.addWidget(check)
        options.addSpacing(6)
        self.cursor_check = QCheckBox("Cursor")
        self.cursor_check.toggled.connect(self._toggle_cursor)
        options.addWidget(self.cursor_check)
        options.addStretch(1)
        self.mode = QComboBox()
        for title, key in (("All points", "all"), ("Last interval", "last"), ("Time range", "range")):
            self.mode.addItem(title, key)
        self.mode.currentIndexChanged.connect(self._filter_changed)
        options.addWidget(self.mode)
        self.interval = QComboBox()
        for title, seconds in INTERVALS:
            self.interval.addItem(title, seconds)
        self.interval.setCurrentIndex(2)
        self.interval.currentIndexChanged.connect(self._filter_changed)
        options.addWidget(self.interval)
        self.reset_view_button = _button("Reset view", self.reset_view)
        options.addWidget(self.reset_view_button)
        root.addLayout(options)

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
        root.addWidget(self.custom_range)
        self.custom_range.hide()
        self._custom_bounds = None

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
            dots = pg.ScatterPlotItem(pen=None, brush=pg.mkBrush(color), size=4)
            item.addItem(dots, ignoreBounds=True)
            line = pg.InfiniteLine(angle=90, movable=True,
                                   pen=pg.mkPen("#e8c67c", width=1.4, style=Qt.PenStyle.DashLine),
                                   hoverPen=pg.mkPen("#ffe1a2", width=2))
            item.addItem(line, ignoreBounds=True)
            line.hide()
            line.sigPositionChanged.connect(lambda changed, k=key: self._line_moved(k, changed.value()))
            item.vb.sigXRangeChanged.connect(lambda vb, span, k=key: self._x_changed(k, span))
            plot.scene().sigMouseClicked.connect(lambda event, k=key: self._plot_clicked(k, event))
            self.plots[key], self.curves[key], self.dots[key], self.cursors[key] = plot, curve, dots, line
            graphs.addWidget(plot, 1)
        self.cursor_info = _muted("")
        self.cursor_info.setWordWrap(True)
        graphs.addWidget(self.cursor_info)
        self.cursor_info.hide()
        root.addWidget(self.plot_area, 1)
        self.interval.setVisible(False)
        self._controls()
        self.reset_view()

    def bind(self, session, *, model="", port=""):
        if session is self.session:
            self.refresh()
            return
        self._timer.stop()
        self.session, self.model, self.port = session, model, port
        self.revision = None
        self.rows = np.empty((0, COLUMNS))
        self.filtered = self.rows
        self._custom_bounds = None
        self._view = None
        self._cursor_time = None
        self.cursor_check.setChecked(False)
        self.running = False
        if session is None:
            self.reset_view()
            self._controls()
        else:
            self.refresh(force=True)

    def refresh(self, force=False):
        if self.session is None:
            self._controls()
            return
        snapshot = self.session.recording.snapshot(since=None if force else self.revision)
        if snapshot is None:
            return
        was_running = self.running
        previous_length = len(self.rows)
        self.revision, self.running = snapshot.revision, snapshot.running
        self.rows = data_array(snapshot)
        if self.running:
            self.cursor_check.setChecked(False)
        if self.mode.currentData() == "range" and self._custom_bounds is None and len(self.rows):
            self._init_custom_range()
        self._filter_rows()
        if force or self.running or was_running or previous_length == 0 or not len(self.rows):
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
            self.session.clear_recording()
            self._cursor_time = None
            self.cursor_check.setChecked(False)
            self.refresh(force=True)

    def _controls(self):
        has_session = self.session is not None
        n = len(self.rows)
        visible_n = len(self.filtered)
        self.capture_status.setText(
            f"{'RUNNING' if self.running else 'STOPPED'} · {n:,} points"
            + (f" ({visible_n:,} in filter)" if n and visible_n != n else "")
        )
        self.capture_status.setToolTip("Graph recording only. Live instrument monitoring is independent.")
        self.run_button.setEnabled(has_session and not self.archive and not self.running)
        self.stop_button.setEnabled(has_session and not self.archive and self.running)
        self.clear_button.setEnabled(has_session and n > 0)
        self.save_csv_button.setEnabled(has_session and not self.running and n > 0)
        self.save_png_button.setEnabled(has_session and not self.running and visible_n > 0)
        self.cursor_check.setEnabled(has_session and not self.running and visible_n > 0)
        if not self.cursor_check.isEnabled():
            self.cursor_check.setChecked(False)
        for plot in self.plots.values():
            plot.getViewBox().setMouseEnabled(x=has_session and not self.running,
                                              y=has_session and not self.running)
        self.interval.setVisible(self.mode.currentData() == "last")
        self.custom_range.setVisible(self.mode.currentData() == "range")

    def _visibility_changed(self, key, checked):
        if not any(box.isChecked() for box in self.visibility.values()):
            box = self.visibility[key]
            box.blockSignals(True)
            box.setChecked(True)
            box.blockSignals(False)
            return
        self.plots[key].setVisible(checked)
        self._draw_visible()
        self._synchronize_x(self._view)
        self._update_cursor()

    @staticmethod
    def _epoch(edit):
        return edit.dateTime().toMSecsSinceEpoch()/1000.0

    def _init_custom_range(self):
        if len(self.rows):
            lo, hi = float(self.rows[:, 0].min()), float(self.rows[:, 0].max())
            # QDateTimeEdit shows whole seconds; include the entire end second.
            lo, hi = int(np.floor(lo)), int(np.ceil(hi))
            hi = max(hi, lo+1)
        else:
            hi = QDateTime.currentDateTime().toSecsSinceEpoch()
            lo = hi-60
        self.time_from.setDateTime(QDateTime.fromSecsSinceEpoch(lo))
        self.time_to.setDateTime(QDateTime.fromSecsSinceEpoch(hi))
        self._custom_bounds = (float(lo), float(hi))

    def _filter_changed(self, *_):
        if self.mode.currentData() == "range" and self._custom_bounds is None:
            self._init_custom_range()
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

    def _filter_rows(self):
        mode = self.mode.currentData()
        if mode == "last" and len(self.rows):
            end = float(self.rows[:, 0].max())
            self.filtered = filtered_rows(self.rows, end-float(self.interval.currentData()), end)
        elif mode == "range" and self._custom_bounds is not None:
            self.filtered = filtered_rows(self.rows, *self._custom_bounds)
        else:
            self.filtered = self.rows

    def _filter_bounds(self):
        mode = self.mode.currentData()
        if mode == "range" and self._custom_bounds is not None:
            return self._custom_bounds
        if len(self.rows):
            last = float(self.rows[:, 0].max())
            if mode == "last":
                return last-float(self.interval.currentData()), last
            first = float(self.rows[:, 0].min())
            padding = max(.05, (last-first)*.015)
            if last-first < .1:
                padding = 1.0
            return first-padding, last+padding
        now = QDateTime.currentDateTime().toMSecsSinceEpoch()/1000
        return now-60, now

    def reset_view(self):
        self._timer.stop()
        self._view = self._filter_bounds()
        self._synchronize_x(self._view)
        for key, _, _, _, column in CHANNELS:
            values = self.filtered[:, column]
            if len(values):
                lo, hi = float(values.min()), float(values.max())
                pad = max(abs(hi-lo)*.08, 0.005 if column == 2 else 0.02)
                if hi-lo < 1e-9:
                    pad = max(pad, abs(hi)*.02)
                y_range = (lo-pad, hi+pad)
            else:
                y_range = (0.0, 1.0)
            self.plots[key].getViewBox().setYRange(*y_range, padding=0)
        self._draw_visible()

    def _synchronize_x(self, span):
        if span is None:
            return
        self._range_guard = True
        try:
            for plot in self.plots.values():
                plot.getViewBox().setXRange(float(span[0]), float(span[1]), padding=0)
        finally:
            self._range_guard = False

    def _x_changed(self, key, span):
        if self._range_guard or self.running or not self.visibility[key].isChecked():
            return
        self._view = (float(span[0]), float(span[1]))
        self._synchronize_x(self._view)
        self._timer.start()

    def _draw_visible(self):
        if self._disposed or not self._view:
            return
        rows = filtered_rows(self.filtered, *self._view)
        for key, _, _, _, col in CHANNELS:
            if not self.visibility[key].isChecked():
                continue
            selected = rows[envelope_indices(rows, col)]
            mask = connectivity(selected)
            self.curves[key].setData(selected[:, 0], selected[:, col], connect=mask)
            if len(selected):
                # Isolated samples must remain visible even if no line touches them.
                isolated = ~mask.copy()
                isolated[1:] &= ~mask[:-1]
                if len(selected) <= 250:
                    isolated[:] = True
                points = selected[isolated]
                self.dots[key].setData(x=points[:, 0], y=points[:, col])
            else:
                self.dots[key].setData(x=[], y=[])
        self._update_cursor()

    def _toggle_cursor(self, checked):
        self._cursor_enabled = bool(checked and not self.running and len(self.filtered))
        if self._cursor_enabled:
            if self._cursor_time is None:
                self._cursor_time = sum(self._view)/2
            self._set_cursor(self._cursor_time)
        self._update_cursor()

    def _line_moved(self, key, timestamp):
        if not self._cursor_guard and self._cursor_enabled and self.visibility[key].isChecked():
            self._set_cursor(float(timestamp))

    def _plot_clicked(self, key, event):
        if not self._cursor_enabled or event.button() != Qt.MouseButton.LeftButton:
            return
        vb = self.plots[key].getViewBox()
        if vb.sceneBoundingRect().contains(event.scenePos()):
            self._set_cursor(vb.mapSceneToView(event.scenePos()).x())

    def _set_cursor(self, timestamp):
        if not len(self.filtered):
            return
        # Snap to the nearest original sample, never a rendered/downsampled point.
        visible = filtered_rows(self.filtered, *self._view)
        if not len(visible):
            return
        row = visible[int(np.argmin(np.abs(visible[:, 0]-timestamp)))]
        self._cursor_time = float(row[0])
        self._update_cursor(row)

    def _update_cursor(self, row=None):
        if not self._cursor_enabled or not len(self.filtered):
            for line in self.cursors.values():
                line.hide()
            self.cursor_info.hide()
            return
        if row is None:
            visible = filtered_rows(self.filtered, *self._view)
            if not len(visible):
                self.cursor_info.setText("Cursor: no recorded point in the visible interval.")
                self.cursor_info.show()
                for line in self.cursors.values():
                    line.hide()
                return
            at = self._cursor_time if self._cursor_time is not None else sum(self._view)/2
            row = visible[int(np.argmin(np.abs(visible[:, 0]-at)))]
            self._cursor_time = float(row[0])
        self._cursor_guard = True
        try:
            for key, line in self.cursors.items():
                line.setValue(self._cursor_time)
                line.setVisible(self.visibility[key].isChecked())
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
        for plot in self.plots.values():
            plot.close()

    def _suggested_path(self, suffix):
        name = f"{self.model}_{self.port}_{datetime.now():%Y%m%d_%H%M%S}{suffix}"
        return str(Path.home()/name.replace("/", "_").replace("\\", "_"))

    def save_csv(self, path):
        if self.session is None:
            raise ValueError("No recording selected.")
        snapshot = self.session.recording.snapshot()
        export_csv(snapshot, path, model=self.model, port=self.port)

    def _png_image(self):
        if self.running or not len(self.filtered):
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
        pixmap.fill(QColor("#19212b"))
        painter = QPainter(pixmap)
        painter.setPen(QColor("#eef2f6"))
        lo, hi = (datetime.fromtimestamp(t) for t in self._view)
        title = (f"{self.model} · {self.port}   |   PC local time: "
                 f"{lo:%Y-%m-%d %H:%M:%S} — {hi:%Y-%m-%d %H:%M:%S}")
        painter.drawText(QPoint(7, 18), title)
        painter.drawPixmap(QPoint(0, 29), canvas)
        painter.end()
        return pixmap

    def save_png(self, path):
        if not self._png_image().save(str(path), "PNG"):
            raise OSError(f"Cannot save PNG: {path}")

    @staticmethod
    def _with_suffix(path, suffix):
        return path if Path(path).suffix else path+suffix

    def choose_csv(self):
        if not self.save_csv_button.isEnabled():
            return
        snapshot = self.session.recording.snapshot()
        model, port = self.model, self.port
        path, _ = QFileDialog.getSaveFileName(self, "Save graph data", self._suggested_path(".csv"),
                                              "CSV files (*.csv)")
        if path:
            try:
                path = self._with_suffix(path, ".csv")
                export_csv(snapshot, path, model=model, port=port)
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
        path, _ = QFileDialog.getSaveFileName(self, "Save graphs", self._suggested_path(".png"),
                                              "PNG images (*.png)")
        if path:
            try:
                path = self._with_suffix(path, ".png")
                if not pixmap.save(path, "PNG"):
                    raise OSError(f"Cannot save PNG: {path}")
                self.notify(f"Saved graph image to {path}")
            except Exception as exc:
                self.notify(str(exc), True)


class ArchiveDialog(QDialog):
    """Review recorded data from disconnected sessions until app exit."""
    def __init__(self, parent=None, *, notify=None):
        super().__init__(parent)
        self.setWindowTitle("Offline recordings")
        self.resize(1050, 700)
        self.setMinimumSize(640, 400)
        root = QVBoxLayout(self)
        self.selector = QComboBox()
        self.selector.currentIndexChanged.connect(self._selected)
        root.addWidget(self.selector)
        self.panel = GraphPanel(archive=True, notify=self._report)
        root.addWidget(self.panel, 1)
        self.notice = _muted("Recordings are held in memory until the application exits.")
        self.notice.setWordWrap(True)
        root.addWidget(self.notice)
        self._notify = notify
        self._entries = []

    def _report(self, message, error=False):
        self.notice.setText(message)
        if self._notify:
            self._notify(message, error)

    def set_entries(self, entries):
        self._entries = entries
        self.selector.blockSignals(True)
        self.selector.clear()
        for session, model, port in entries:
            snap = session.recording.snapshot()
            rows = data_array(snap)
            first = datetime.fromtimestamp(rows[0, 0]).strftime("%Y-%m-%d %H:%M:%S") if len(rows) else "Empty"
            self.selector.addItem(f"{model} · {port} · {first} · {snap.count:,} points")
        self.selector.blockSignals(False)
        self._selected()

    def _selected(self, *_):
        i = self.selector.currentIndex()
        if 0 <= i < len(self._entries):
            session, model, port = self._entries[i]
            self.panel.bind(session, model=model, port=port)
        else:
            self.panel.bind(None)
