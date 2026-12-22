"""Timed level editor and nominal voltage preview; no device I/O."""
from PySide6.QtCore import QEvent, QItemSelectionModel, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDoubleSpinBox, QHeaderView, QHBoxLayout,
    QLabel, QListView, QPushButton, QStyledItemDelegate, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..sequencing.custom import MAX_ROWS, ProfileRow
from .theme import set_property
from .widgets import compact_button


def number(maximum, value, *, minimum=0., decimals=6):
    widget = QDoubleSpinBox()
    widget.setDecimals(decimals)
    widget.setRange(minimum, maximum)
    widget.setValue(value)
    widget.setKeyboardTracking(False)
    widget.setButtonSymbols(QDoubleSpinBox.ButtonSymbols.NoButtons)
    return widget


def output_selector(enabled):
    """Keep the editor compact, but always use a two-item list popup."""
    widget = QComboBox()
    # Fusion's menu-style popup can place scroll arrows over items when
    # the combo itself is constrained to the height of a table cell.
    # List mode sizes the popup from the items instead of the editor.
    widget.setStyleSheet("QComboBox { combobox-popup: 0; }")
    view = QListView(widget)
    widget.setView(view)
    widget.setItemDelegate(QStyledItemDelegate(widget))
    widget.addItem("ON", True)
    widget.addItem("OFF", False)
    widget.setMaxVisibleItems(2)
    metrics = widget.fontMetrics()
    item_size = QSize(metrics.horizontalAdvance("OFF") + 16,
                      max(26, metrics.height() + 8))
    for index in range(widget.count()):
        widget.setItemData(index, item_size, Qt.ItemDataRole.SizeHintRole)
    widget.setCurrentIndex(0 if enabled else 1)
    return widget


class LevelPreview(QWidget):
    """Nominal commanded V in ON rows; OFF drawn at zero, not measured V."""
    COLORS = ("#438cc8", "#249b73")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows = ()
        self.channels = ()
        self.active_row: int | None = None
        self.setMinimumHeight(145)

    def set_profile(self, rows, channels):
        self.rows, self.channels = rows, channels
        self.active_row = None
        self.update()

    def set_active_row(self, row: int | None):
        """Highlight the executing row, never merely the selected editor row."""
        if row is not None and not 0 <= row < len(self.rows):
            row = None
        if row != self.active_row:
            self.active_row = row
            self.update()

    def active_interval(self):
        """Nominal time interval of the active row within one cycle."""
        if self.active_row is None:
            return None
        start = sum(r.duration_s for r in self.rows[:self.active_row])
        return start, start + self.rows[self.active_row].duration_s

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        fg = self.palette().windowText().color()
        painter.setPen(fg)
        painter.drawText(6, 15, "Requested voltage (OFF shown as 0 V)")
        if not self.rows:
            painter.end()
            return
        width, height = self.width(), self.height()
        total = sum(row.duration_s for row in self.rows)
        vmax = max((v for row in self.rows for _, v, _ in row.values), default=0.) or 1.
        left, right, top, bottom = 56., float(width-13), 43., float(height-25)
        def point(t, v):
            return QPointF(left+(right-left)*t/total, bottom-(bottom-top)*v/vmax)
        interval = self.active_interval()
        if interval is not None:
            x1 = point(interval[0], 0).x()
            x2 = point(interval[1], 0).x()
            # One translucent amber band spans both channels (also OFF
            # steps). Draw behind the original grid and voltage traces.
            amber = QColor("#d99126")
            amber.setAlpha(72 if self.palette().window().color().lightness() < 128 else 48)
            painter.fillRect(QRectF(x1, top, x2-x1, bottom-top), amber)
            amber.setAlpha(180)
            painter.setPen(QPen(amber, 1.2))
            painter.drawLine(QPointF(x1, top), QPointF(x1, bottom))
            painter.drawLine(QPointF(x2, top), QPointF(x2, bottom))
        grid = QColor(fg)
        grid.setAlpha(55)
        for v in (0., vmax/2, vmax):
            painter.setPen(QPen(grid, 1))
            painter.drawLine(point(0, v), point(total, v))
            painter.setPen(fg)
            painter.drawText(3, int(point(0, v).y()+4), f"{v:.3g} V")
        for t in (0., total/2, total):
            x = point(t, 0).x()
            painter.setPen(QPen(grid, 1))
            painter.drawLine(QPointF(x, top), QPointF(x, bottom))
            painter.setPen(fg)
            label = f"{t:.4g} s"
            tw = painter.fontMetrics().horizontalAdvance(label)
            painter.drawText(int(max(3, min(width-tw-3, x-tw/2))), height-6, label)
        for index, ch in enumerate(self.channels):
            color = QColor(self.COLORS[index % len(self.COLORS)])
            painter.setPen(QPen(color, 2.4, Qt.PenStyle.SolidLine if index == 0 else Qt.PenStyle.DashLine))
            t, previous = 0., 0.
            for row in self.rows:
                v = next((v for channel, v, _ in row.values if channel == ch), 0.)
                painter.drawLine(point(t, previous), point(t, v))
                painter.drawLine(point(t, v), point(t+row.duration_s, v))
                previous, t = v, t+row.duration_s
            x = int(left+index*105)
            painter.drawLine(QPointF(x, 29), QPointF(x+15, 29))
            painter.setPen(fg)
            painter.drawText(x+21, 33, "Voltage" if ch is None else f"CH{ch}")
        painter.end()


class CustomProfileEditor(QWidget):
    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        # (channel id, range name, voltage max, current max, initial V, initial I)
        self.specs = ()
        self._rebuilding = False
        self._highlighted_row = -1
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)
        self.table = QTableWidget()
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setMinimumHeight(175)
        rows = self.table.verticalHeader()
        rows.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        rows.setMinimumSectionSize(26)
        rows.setDefaultSectionSize(26)
        # Override only vertical sizing of the cell editors; both themes retain
        # their normal colours, borders and horizontal padding.
        self.table.setStyleSheet("""
            QComboBox, QDoubleSpinBox, QDoubleSpinBox QLineEdit {
                min-height: 0px;
                padding-top: 0px;
                padding-bottom: 0px;
            }
        """)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table)
        toolbar = QHBoxLayout()
        self.add = compact_button(QPushButton("+ Step"))
        self.delete = compact_button(QPushButton("Remove"))
        self.up = compact_button(QPushButton("Move up"))
        self.down = compact_button(QPushButton("Move down"))
        for button, fn in ((self.add, self.add_row), (self.delete, self.remove_row),
                           (self.up, lambda: self.move_row(-1)), (self.down, lambda: self.move_row(1))):
            toolbar.addWidget(button)
            button.clicked.connect(fn)
        toolbar.addStretch()
        self.count = QLabel()
        self.count.setObjectName("muted")
        toolbar.addWidget(self.count)
        layout.addLayout(toolbar)
        self.preview = LevelPreview(self)
        layout.addWidget(self.preview)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.table.currentCellChanged.connect(self._selection_changed)
        self._buttons()

    @property
    def channels(self):
        return tuple(spec[0] for spec in self.specs)

    def set_channels(self, specs):
        self.specs = tuple(specs)
        self.table.setMinimumWidth(700 if len(self.specs) > 1 else 0)
        headers = ["Output", "Duration, s"]
        for ch, *_ in specs:
            label = "" if ch is None else f"CH{ch} "
            headers.extend((f"{label}Voltage, V", f"{label}Limit, A"))
        self._rebuilding = True
        self.table.setRowCount(0)
        self.table.setColumnCount(len(headers))
        self.table.setHorizontalHeaderLabels(headers)
        values = self.default_values()
        rows = (ProfileRow(True, 1., values), ProfileRow(False, 1.)) if specs else ()
        self._replace(rows, 0)

    def default_values(self):
        return tuple((ch, v, i) for ch, _, _, _, v, i in self.specs)

    def rows(self):
        rows = []
        for row in range(self.table.rowCount()):
            enabled = bool(self.table.cellWidget(row, 0).currentData())
            duration = self.table.cellWidget(row, 1).value()
            values = tuple(
                (spec[0], self.table.cellWidget(row, 2+2*j).value(),
                 self.table.cellWidget(row, 3+2*j).value())
                for j, spec in enumerate(self.specs)
            ) if enabled else ()
            rows.append(ProfileRow(enabled, duration, values))
        return tuple(rows)

    def _replace(self, rows, selected):
        self._rebuilding = True
        self._highlighted_row = -1
        try:
            self.table.setRowCount(0)
            for row in rows:
                self._append(row)
            if rows:
                self._select_cell(max(0, min(selected, len(rows)-1)), 0)
        finally:
            self._rebuilding = False
        self._update_selection_highlight()
        self._changed()

    def _append(self, level):
        row = self.table.rowCount()
        self.table.insertRow(row)
        for col in range(self.table.columnCount()):
            self.table.setItem(row, col, QTableWidgetItem())
        output = output_selector(level.enabled)
        duration = number(86400, level.duration_s, minimum=.001, decimals=3)
        self.table.setCellWidget(row, 0, output)
        self.table.setCellWidget(row, 1, duration)
        values = {ch: (v, i) for ch, v, i in level.values}
        widgets = []
        for j, (ch, _, vmax, imax, initial_v, initial_i) in enumerate(self.specs):
            v, i = values.get(ch, (initial_v, initial_i))
            for col, limit, value in ((2+2*j, vmax, v), (3+2*j, imax, i)):
                widget = number(limit, value)
                self.table.setCellWidget(row, col, widget)
                widget.setEnabled(level.enabled)
                widgets.append(widget)
                widget.valueChanged.connect(self._changed)
        def state_changed(*_):
            for widget in widgets:
                widget.setEnabled(bool(output.currentData()))
            self._changed()
        output.currentIndexChanged.connect(state_changed)
        duration.valueChanged.connect(self._changed)
        for widget in (output, duration, *widgets):
            widget.installEventFilter(self)
            if isinstance(widget, QDoubleSpinBox):
                widget.lineEdit().installEventFilter(self)

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.Type.FocusIn, QEvent.Type.MouseButtonPress) and not self._rebuilding:
            widget = obj
            if not isinstance(widget, (QComboBox, QDoubleSpinBox)):
                widget = widget.parentWidget()
            if widget is not None:
                position = widget.mapTo(self.table.viewport(), widget.rect().center())
                index = self.table.indexAt(position)
                if index.isValid() and (self.table.currentIndex() != index
                        or not self.table.selectionModel().isSelected(index)):
                    self._select_cell(index.row(), index.column())
        return super().eventFilter(obj, event)

    def _select_cell(self, row, column):
        flags = (QItemSelectionModel.SelectionFlag.ClearAndSelect
                 | QItemSelectionModel.SelectionFlag.Rows)
        self.table.setCurrentCell(row, column, flags)

    def _selection_changed(self, *_):
        if not self._rebuilding:
            self._update_selection_highlight()
            self._buttons()

    def _update_selection_highlight(self):
        # Every table cell contains a real editor, so ordinary item:selected
        # painting is hidden behind it. Style the editors themselves instead.
        index = self.table.currentIndex()
        row = index.row() if index.isValid() and self.table.selectionModel().isSelected(index) else -1
        column = index.column() if row >= 0 else -1
        previous, self._highlighted_row = self._highlighted_row, row
        for r in {previous, row}:
            if not 0 <= r < self.table.rowCount():
                continue
            for c in range(self.table.columnCount()):
                widget = self.table.cellWidget(r, c)
                if widget is None:
                    continue
                state = ("active" if c == column else "row") if r == row else "none"
                set_property(widget, "profileSelection", state)
                if isinstance(widget, QDoubleSpinBox):
                    set_property(widget.lineEdit(), "profileSelection", state)

    def _changed(self, *_):
        if not self._rebuilding:
            self.preview.set_profile(self.rows(), self.channels)
            self._buttons()
            self.changed.emit()

    def _buttons(self):
        count, selected = self.table.rowCount(), self.table.currentRow()
        self.add.setEnabled(bool(self.specs) and count < MAX_ROWS)
        self.delete.setEnabled(count > 1 and 0 <= selected < count)
        self.up.setEnabled(0 < selected < count)
        self.down.setEnabled(0 <= selected < count-1)
        self.count.setText(f"{count} steps")

    def add_row(self):
        rows = list(self.rows())
        if not self.specs or len(rows) >= MAX_ROWS:
            return
        selected = self.table.currentRow()
        index = selected+1 if selected >= 0 else len(rows)
        # New ON step copies the last selected ON values when possible.
        values = rows[selected].values if selected >= 0 and rows[selected].enabled else self.default_values()
        rows.insert(index, ProfileRow(True, 1., values))
        self._replace(tuple(rows), index)

    def remove_row(self):
        rows, selected = list(self.rows()), self.table.currentRow()
        if len(rows) > 1 and 0 <= selected < len(rows):
            rows.pop(selected)
            self._replace(tuple(rows), selected)

    def move_row(self, delta):
        rows, selected = list(self.rows()), self.table.currentRow()
        dest = selected+delta
        if 0 <= selected < len(rows) and 0 <= dest < len(rows):
            rows[selected], rows[dest] = rows[dest], rows[selected]
            self._replace(tuple(rows), dest)
