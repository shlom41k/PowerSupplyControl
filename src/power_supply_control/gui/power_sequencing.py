"""Sequence editor, portable scenario files and verified execution."""
from dataclasses import replace
from pathlib import Path
from PySide6.QtCore import QCoreApplication, QEvent, QItemSelectionModel, QPointF, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPen, QWheelEvent
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QGridLayout, QHeaderView,
    QHBoxLayout, QLabel, QLineEdit, QListView, QMessageBox, QProgressBar, QPushButton, QScrollArea,
    QSpinBox, QStyledItemDelegate, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..sequencing import Action, Phase, SequenceEngine
from ..sequencing.multi_backend import MultiSessionBackend
from ..sequencing.capture import SequenceCapture
from ..sequencing.editor import (
    DraftRow, MAX_SEQUENCE_ROWS, MAX_DELAY_S,
    compile_draft, demo_draft, preview_timeline, targets_for, snapshot_specs,
)
from ..sequencing.scenario_file import (
    MAX_ROLE_NAME, default_role_names, document_from_plan, read_scenario,
    validate_role_names, write_scenario,
)
from .theme import current_theme, set_property
from .widgets import compact_button


def _label(text="", name=None, wrap=False):
    w = QLabel(text)
    w.setTextFormat(Qt.TextFormat.PlainText)
    if name:
        w.setObjectName(name)
    w.setWordWrap(wrap)
    return w


def _button(text, callback=None):
    w = compact_button(QPushButton(text))
    w.setAutoDefault(False)
    if callback is not None:
        w.clicked.connect(callback)
    return w


def _combo():
    w = QComboBox()
    w.setStyleSheet("QComboBox { combobox-popup: 0; }")
    w.setView(QListView(w))
    w.setItemDelegate(QStyledItemDelegate(w))
    w.setMaxVisibleItems(12)
    w.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    w.setMinimumContentsLength(1)
    return w


def _resize_popup(combo):
    metrics = combo.fontMetrics()
    width = max((metrics.horizontalAdvance(combo.itemText(i)) for i in range(combo.count())), default=0)+26
    for i in range(combo.count()):
        combo.setItemData(i, QSize(width, max(26, metrics.height()+8)), Qt.ItemDataRole.SizeHintRole)
    combo.view().setMinimumWidth(min(750, width))


def _number(value, maximum, decimals):
    w = QDoubleSpinBox()
    w.setDecimals(decimals)
    w.setRange(0, maximum)
    w.setValue(value)
    w.setKeyboardTracking(False)
    w.setButtonSymbols(QDoubleSpinBox.ButtonSymbols.NoButtons)
    return w


class SequencePreview(QWidget):
    """Stacked requested-voltage tracks; independent V scales / shared X."""
    COLORS = ("#438cc8", "#249b73", "#c88e26", "#9667d2", "#1399a7", "#d56b72")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.timeline = None
        self.selected = -1
        self.setMinimumHeight(100)

    def set_timeline(self, timeline, selected):
        self.timeline = timeline
        self.selected = selected
        count = len(timeline.rails) if timeline else 0
        self.setMinimumHeight(max(100, 32+count*50))
        self.updateGeometry()
        self.update()

    def set_selected(self, selected):
        self.selected = selected
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            fg = self.palette().windowText().color()
            p.setPen(fg)
            timeline = self.timeline
            if timeline is None:
                p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Complete a valid draft to preview the sequence.")
                return
            w = self.width()
            left, right = float(min(220, max(135, w*.24))), float(w-12)
            if right <= left or timeline.extent <= 0:
                return
            top, lane_h = 7., 50.
            bottom = top+lane_h*len(timeline.rails)
            def x(t):
                return left+(right-left)*t/timeline.extent
            # A manual pause is shown as an explicit step-width band, not
            # a fabricated number of seconds. Current-step amber overlays it.
            manual = QColor("#9471c8")
            manual.setAlpha(45 if current_theme()=="dark" else 32)
            for span in timeline.spans:
                if span.action == Action.WAIT_USER:
                    p.fillRect(QRectF(x(span.start),top,x(span.end)-x(span.start),bottom-top),manual)
            if 0 <= self.selected < len(timeline.spans):
                span = timeline.spans[self.selected]
                shade = QColor("#d99126")
                shade.setAlpha(55 if current_theme()=="dark" else 42)
                p.fillRect(QRectF(x(span.start), top, max(2., x(span.end)-x(span.start)), bottom-top), shade)
                shade.setAlpha(185)
                p.setPen(QPen(shade, 1.2))
                p.drawLine(QPointF(x(span.start), top), QPointF(x(span.start), bottom))
            grid = QColor(fg)
            grid.setAlpha(45)
            ticks = [timeline.extent*tick/4 for tick in range(5)]
            if timeline.by_step:
                ticks = sorted({round(t) for t in ticks})
            for t in ticks:
                p.setPen(QPen(grid, 1))
                p.drawLine(QPointF(x(t), top), QPointF(x(t), bottom))
                p.setPen(fg)
                text = f"{t:.4g}" if timeline.by_step else f"{t:.4g} s"
                tw = p.fontMetrics().horizontalAdvance(text)
                p.drawText(QPointF(max(3., min(w-tw-3., x(t)-tw/2)), bottom+17), text)
            if not timeline.by_step:
                # WAIT CV has unknown duration. Dashed boundaries mark only
                # its nominal position; no artificial width is invented.
                cv = QColor("#a17fca")
                cv.setAlpha(170)
                p.setPen(QPen(cv, 1., Qt.PenStyle.DashLine))
                for span in timeline.spans:
                    if span.action == Action.WAIT_CV:
                        p.drawLine(QPointF(x(span.start), top), QPointF(x(span.start), bottom))
            for n, rail in enumerate(timeline.rails):
                y_top = top+n*lane_h+7
                y_bottom = y_top+30
                raw_max = max((level.voltage for level in rail.levels), default=0.)
                scale = raw_max or 1.
                color = QColor(self.COLORS[n%len(self.COLORS)])
                p.setPen(QPen(grid, 1))
                p.drawLine(QPointF(left, y_bottom), QPointF(right, y_bottom))
                p.setPen(fg)
                label = p.fontMetrics().elidedText(rail.title, Qt.TextElideMode.ElideRight, int(left)-12)
                p.drawText(QPointF(5, y_top+8), label)
                p.drawText(QPointF(5, y_bottom-2), f"0 … {raw_max:.4g} V")
                previous = 0.
                for level in rail.levels:
                    y = y_bottom-(y_bottom-y_top)*level.voltage/scale
                    old_y = y_bottom-(y_bottom-y_top)*previous/scale
                    start, end = x(level.start), x(level.end)
                    if level.output_on and end>start:
                        # ON band also identifies a commanded ON at 0 V.
                        fill = QColor(color); fill.setAlpha(42)
                        p.fillRect(QRectF(start, y_top, end-start, y_bottom-y_top), fill)
                    p.setPen(QPen(color, 2.))
                    p.drawLine(QPointF(start, old_y), QPointF(start, y))
                    p.drawLine(QPointF(start, y), QPointF(end, y))
                    previous = level.voltage
        finally:
            p.end()


class _RoleDialog(QDialog):
    """Name logical source roles without changing device aliases."""
    def __init__(self,parent,keys,specs,names):
        super().__init__(parent)
        self.setWindowTitle("Save scenario — name sources")
        self.resize(620,min(500,200+len(keys)*40))
        layout=QVBoxLayout(self)
        layout.addWidget(_label("Choose logical names. Connection addresses and instrument identities are not saved.",wrap=True))
        scroll=QScrollArea()
        scroll.setWidgetResizable(True)
        panel=QWidget()
        grid=QGridLayout(panel)
        grid.addWidget(_label("Connected instrument","section"),0,0)
        grid.addWidget(_label("Logical source name","section"),0,1)
        grid.setColumnStretch(1,1)
        by_id={spec.identifier:spec for spec in specs}
        self.fields={}
        for row,key in enumerate(keys,1):
            grid.addWidget(_label(by_id[key].title,wrap=True),row,0)
            field=QLineEdit(names[key])
            field.setMaxLength(MAX_ROLE_NAME)
            field.textChanged.connect(self._changed)
            self.fields[key]=field
            grid.addWidget(field,row,1)
        grid.setRowStretch(len(keys)+1,1)
        scroll.setWidget(panel)
        layout.addWidget(scroll,1)
        self.issue=_label("","error",True)
        layout.addWidget(self.issue)
        self.buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Continue")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self._changed()

    def names(self):
        names={key:field.text().strip() for key,field in self.fields.items()}
        validate_role_names(names.values())
        return names

    def _changed(self,*_):
        try:
            self.names()
            message=""
        except ValueError as exc:
            message=str(exc)
        self.issue.setText(message)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(not message)


class ScenarioMappingDialog(QDialog):
    """Explicit, one-to-one mapping; no auto-selection even for exact names."""
    def __init__(self,parent,document,specs):
        super().__init__(parent)
        self.document,self.specs=document,tuple(specs)
        self.setWindowTitle("Load scenario — assign instruments")
        self.resize(780,min(560,210+len(document.roles)*59))
        layout=QVBoxLayout(self)
        layout.addWidget(_label("Assign each logical source to a different connected instrument. "
                               "Apply replaces the editor only; outputs are unchanged.",wrap=True))
        scroll=QScrollArea()
        scroll.setWidgetResizable(True)
        panel=QWidget()
        grid=QGridLayout(panel)
        for col,title in enumerate(("Logical source","Required channel layout / settings","Connected instrument")):
            grid.addWidget(_label(title,"section",True),0,col)
        grid.setColumnStretch(2,2)
        self.selectors={}
        self._unavailable=[]
        for row,role in enumerate(document.roles,1):
            label=_label(role.name,wrap=True)
            label.setToolTip(role.name)
            grid.addWidget(label,row,0)
            reqs="; ".join(f"{'Output' if ch is None else 'CH'+ch}: {v:g} V / {a:g} A"
                           for ch,v,a in document.requirements(role))
            grid.addWidget(_label(f"{role.layout} · {reqs}","muted",True),row,1)
            combo=_combo()
            combo.addItem("Select connected instrument",None)
            suitable=0
            reasons=[]
            for spec in self.specs:
                error=document.incompatibility(role,spec)
                combo.addItem(spec.title if not error else spec.title+" — "+error,spec.identifier)
                index=combo.count()-1
                combo.setItemData(index,error or spec.title,Qt.ItemDataRole.ToolTipRole)
                if error:
                    combo.model().item(index).setEnabled(False)
                    reasons.append(f"{spec.title}: {error}")
                else:
                    suitable+=1
            if not suitable:
                self._unavailable.append(role.name)
                combo.setItemText(0,"No compatible instrument")
                combo.setToolTip("\n".join(reasons) or "Connect a compatible instrument and load again.")
            combo.setCurrentIndex(0)
            _resize_popup(combo)
            self.selectors[role.identifier]=combo
            grid.addWidget(combo,row,2)
            combo.currentIndexChanged.connect(self._changed)
        grid.setRowStretch(len(document.roles)+1,1)
        scroll.setWidget(panel)
        layout.addWidget(scroll,1)
        self.issue=_label("","error",True)
        layout.addWidget(self.issue)
        self.buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Apply")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self._changed()

    def mapping(self):
        mapping={key:combo.currentData() for key,combo in self.selectors.items()}
        self.document.bind(mapping,self.specs)
        return mapping

    def _changed(self,*_):
        try:
            self.mapping()
            issue=""
        except ValueError as exc:
            issue=str(exc)
        if self._unavailable:
            issue=("No compatible instrument for: "+", ".join(self._unavailable)+
                   ". Connect suitable sources or change their ranges, then reopen this dialog.")
        self.issue.setText(issue)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(not issue)


class PowerSequencingDialog(QDialog):
    """Editable planner with asynchronous, protected session execution."""
    def __init__(self, parent, manager, *, demo=False, on_start=None, on_change=None, notify=None, blocked=None, on_recording=None):
        super().__init__(parent)
        self.manager, self.demo = manager, demo
        self.on_start, self.on_change, self.notify, self.blocked = on_start, on_change, notify, blocked
        self.on_recording = on_recording
        self._capture = None
        self._engine = self._future = None
        self._running_sessions = ()
        self._run_plan = None
        self._run_names = {}
        self._stop_requested = False
        self._next_wait = None
        self._confirmation_key = None
        self._file_busy = False
        self._role_names = {}
        self._scenario_path = None
        self._saved_document = None
        self._scenario_directory = Path(getattr(parent,"log_directory",Path.cwd()/"logs")).parent/"sequences"
        self.last_result = None
        self.setWindowTitle("Power Sequencing" + (" — DEMO" if demo else ""))
        self.setMinimumSize(720, 440)
        screen = self.screen().availableGeometry()
        self.resize(min(1040, max(720, screen.width()-30)),
                    min(735, max(440, screen.height()-60)))
        self.specs = ()
        self.plan = None
        self._editor_rows = []
        self._known_names = {}
        self._rebuilding = False
        self._selecting = False
        self._updating_selection = False
        self._forwarding_wheel = False
        self._highlight_theme = None
        root = QVBoxLayout(self)
        root.setContentsMargins(13, 11, 13, 11)
        root.setSpacing(7)
        header = QHBoxLayout()
        self.devices = _label("No connected instruments", "muted", True)
        header.addWidget(self.devices, 1)
        self.refresh_button = _button("Refresh devices", self.refresh_devices)
        header.addWidget(self.refresh_button)
        self.example = _button("Demo example", self.load_example)
        self.example.setVisible(demo)
        header.addWidget(self.example)
        self.load_button = _button("Load",self.choose_load_scenario)
        self.save_button = _button("Save",self.choose_save_scenario)
        header.addWidget(self.load_button)
        header.addWidget(self.save_button)
        root.addLayout(header)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(("Device / channel", "Action", "Voltage, V",
                                              "Limit, A", "Delay, s", "CV timeout, s"))
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setMinimumHeight(125)
        vertical = self.table.verticalHeader()
        vertical.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        vertical.setMinimumSectionSize(24)
        vertical.setDefaultSectionSize(24)
        headings = self.table.horizontalHeader()
        headings.setMinimumSectionSize(60)
        headings.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col, width in enumerate((0, 116, 91, 91, 90, 103)):
            if col:
                headings.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
                self.table.setColumnWidth(col, width)
        self.table.setStyleSheet("""
            QTableWidget, QHeaderView::section, QComboBox, QDoubleSpinBox,
            QDoubleSpinBox QLineEdit, QListView { font-size: 8pt; }
            QComboBox, QDoubleSpinBox, QDoubleSpinBox QLineEdit {
                min-height: 0px; padding-top: 0px; padding-bottom: 0px;
            }
        """)
        root.addWidget(self.table, 3)
        toolbar = QHBoxLayout()
        self.add = _button("+ Step", self.add_row)
        self.remove = _button("Remove", self.remove_row)
        self.up = _button("Move up", lambda: self.move_row(-1))
        self.down = _button("Move down", lambda: self.move_row(1))
        for b in (self.add, self.remove, self.up, self.down):
            toolbar.addWidget(b)
        toolbar.addStretch()
        self.step_count = _label("0 steps", "muted")
        toolbar.addWidget(self.step_count)
        root.addLayout(toolbar)
        self.target_hint = _label("", "muted", True)
        root.addWidget(self.target_hint)

        root.addWidget(_label("Requested voltage — first cycle", "section"))
        self.preview = SequencePreview()
        preview_scroll = QScrollArea()
        preview_scroll.setWidgetResizable(True)
        preview_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        preview_scroll.setMinimumHeight(118)
        preview_scroll.setWidget(self.preview)
        root.addWidget(preview_scroll, 4)
        self.timing_note = _label("Fixed delays only; WAIT CV and communication time are not included. Shading = requested ON.", "muted", True)
        root.addWidget(self.timing_note)
        cycles_row = QHBoxLayout()
        cycles_row.addWidget(_label("Cycles"))
        self.cycles = QSpinBox()
        self.cycles.setRange(1, 1_000_000)
        self.cycles.setValue(1)
        self.continuous = QCheckBox("Continuous")
        cycles_row.addWidget(self.cycles)
        cycles_row.addWidget(self.continuous)
        self.record = QCheckBox("Record graphs")
        self.record.setChecked(True)
        self.record.setToolTip("Record every participating channel from RUN through final OFF verification; keep existing recordings running.")
        cycles_row.addWidget(self.record)
        cycles_row.addStretch()
        self.duration = _label("", "muted")
        cycles_row.addWidget(self.duration)
        root.addLayout(cycles_row)
        self.validation = _label("Add a step to begin.", "muted", True)
        root.addWidget(self.validation)
        progress_row = QHBoxLayout()
        self.state = _label("IDLE")
        self.run_stats = _label("", "muted", True)
        progress_row.addWidget(self.state)
        progress_row.addStretch()
        progress_row.addWidget(self.run_stats)
        root.addLayout(progress_row)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.progress.setFormat("0 cycles")
        root.addWidget(self.progress)
        self.result = _label("", "muted", True)
        self.result.setVisible(False)
        root.addWidget(self.result)
        footer = QHBoxLayout()
        self.run = _button("RUN", self.start)
        self.stop = _button("STOP", self.request_stop)
        self.next_step = _button("Next step", self.request_next_step)
        self.next_step.setObjectName("primary")
        self.next_step.setEnabled(False)
        self.next_step.setToolTip("Continue only from WAIT USER; verified commands and timed/CV waits cannot be skipped.")
        self.stop.setEnabled(False)
        self.run.setObjectName("primary")
        self.run.setEnabled(False)
        self.run.setToolTip("Execute only after confirming the plan and connected outputs. "
                            "All participating instruments must start with OUTPUT OFF.")
        self.confirm = QCheckBox("Simulated outputs checked" if demo else "Load and protection settings checked")
        self.confirm.setToolTip("Verify all participating instruments, wiring, setpoints, ranges and protection "
                                "settings before RUN. Shared outputs energize together. "
                                "STOP is not a hardware emergency stop.")
        self.confirm.toggled.connect(self._update_run_controls)
        footer.addWidget(self.run)
        footer.addWidget(self.next_step)
        footer.addWidget(self.stop)
        footer.addWidget(self.confirm)
        footer.addWidget(_label("DEMO" if demo else "Live outputs", "muted"), 1)
        self.close_button = _button("Close", self.close)
        footer.addWidget(self.close_button)
        root.addLayout(footer)

        self.table.currentCellChanged.connect(self._selection_changed)
        self.cycles.valueChanged.connect(self._edited)
        self.continuous.toggled.connect(self._edited)
        self.record.toggled.connect(self._edited)
        self._timer = QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self.tick)
        self.refresh_devices()
        self._edited()

    def show_for(self):
        if not self.isVisible() and not self.active:
            self.confirm.setChecked(False)
        self.refresh_devices()
        self.show()
        self.raise_()
        self.activateWindow()

    def showEvent(self, event):
        super().showEvent(event)
        self._timer.start()

    def hideEvent(self, event):
        if not self.active:
            self._timer.stop()
        super().hideEvent(event)

    def apply_theme(self):
        self._highlight()
        self.preview.update()

    @property
    def active(self):
        # Retain ownership until the GUI has consumed the terminal result.
        return self._future is not None

    @property
    def stopping(self):
        return bool(self.active and (self._stop_requested or self._engine.snapshot.phase == Phase.STOPPING))

    def owns(self, session):
        owner = getattr(session, "physical_session", session)
        return self.active and any(owner is s for s in self._running_sessions)

    def refresh_devices(self):
        if self.active:
            return
        new = snapshot_specs(self.manager)
        if new == self.specs:
            self.devices.setText(f"{len(new)} connected instrument(s)" if new else "No connected instruments — connect a device first.")
            self.example.setEnabled(self.demo and bool(new))
            self._update_run_controls()
            return
        choices_changed = tuple((d.identifier, d.title, d.channels, d.output_scope_supported)
                                for d in new) != tuple((d.identifier, d.title, d.channels, d.output_scope_supported)
                                                       for d in self.specs)
        self.specs = new
        for spec in new:
            for action in (Action.SET_VI, Action.OUTPUT_ON, Action.WAIT_CV):
                self._known_names.update(targets_for(action, (self._display_spec(spec),)))
        self.devices.setText(f"{len(new)} connected instrument(s)" if new else "No connected instruments — connect a device first.")
        self.example.setEnabled(self.demo and bool(new))
        if choices_changed:
            self._rebuilding = True
            try:
                for widgets in self._editor_rows:
                    self._populate_target(widgets, self._target(widgets), preserve_missing=True)
            finally:
                self._rebuilding = False
        self._edited()

    @staticmethod
    def _action(widgets):
        return Action(widgets[1].currentData())

    @staticmethod
    def _target(widgets):
        selector = widgets[0]
        index = selector.currentIndex()
        return selector._targets[index] if 0 <= index < len(selector._targets) else None

    def rows(self):
        return tuple(DraftRow(self._action(w), self._target(w), w[2].value(), w[3].value(),
                              w[4].value(), w[5].value()) for w in self._editor_rows)

    def _populate_target(self, widgets, wanted, *, preserve_missing=False):
        selector = widgets[0]
        action = self._action(widgets)
        options = list(targets_for(action, self._display_specs()))
        selector.blockSignals(True)
        try:
            selector.clear()
            if action in (Action.WAIT, Action.WAIT_USER):
                items = [(None, "All instruments (wait)")]
            else:
                items = [(None, "Select instrument / channel")] + options
                if wanted is not None and wanted not in [t for t, _ in options] and preserve_missing:
                    name = self._known_names.get(wanted, str(wanted))
                    items.append((wanted, "Unavailable: "+name))
            selector._targets = [target for target, _ in items]
            for _, title in items:
                selector.addItem(title)
            idx = next((n for n, target in enumerate(selector._targets) if target == wanted), 0)
            selector.setCurrentIndex(idx)
            selector.setToolTip(selector.currentText())
            _resize_popup(selector)
            selector.setEnabled(action not in (Action.WAIT, Action.WAIT_USER))
        finally:
            selector.blockSignals(False)
        widgets[2].setEnabled(action == Action.SET_VI)
        widgets[3].setEnabled(action == Action.SET_VI)
        widgets[4].setEnabled(action != Action.WAIT_USER)
        widgets[4].setSpecialValueText("—" if action == Action.WAIT_USER else "")
        if action == Action.WAIT_USER:
            widgets[4].setValue(0.)
        widgets[5].setEnabled(action == Action.WAIT_CV)

    def _append(self, row):
        n = self.table.rowCount()
        self.table.insertRow(n)
        target, action = _combo(), _combo()
        target._targets = []
        for a in Action:
            # Store enum value as text, reconstruct from currentData.
            action.addItem(a.value, a.value)
        action.setCurrentIndex(list(Action).index(row.action))
        _resize_popup(action)
        widgets = (target, action, _number(row.voltage_v, 1000000, 6),
                   _number(row.current_limit_a, 1000000, 6),
                   _number(row.delay_s, MAX_DELAY_S, 3), _number(row.timeout_s, MAX_DELAY_S, 3))
        self._editor_rows.append(widgets)
        self._populate_target(widgets, row.target, preserve_missing=True)
        for col, widget in enumerate(widgets):
            self.table.setItem(n,col,QTableWidgetItem())
            self.table.setCellWidget(n,col,widget)
            widget.installEventFilter(self)
            if isinstance(widget,QDoubleSpinBox):
                widget.lineEdit().installEventFilter(self)
                widget.valueChanged.connect(self._edited)
        def target_changed(*_):
            target.setToolTip(target.currentText())
            self._edited()
        def action_changed(*_):
            old_target = self._target(widgets)
            self._populate_target(widgets, old_target)
            if self._action(widgets)==Action.WAIT and widgets[4].value()==0:
                widgets[4].setValue(.1)
            self._edited()
        target.currentIndexChanged.connect(target_changed)
        action.currentIndexChanged.connect(action_changed)

    def set_rows(self, rows, selected=0):
        if self.active:
            return
        rows = tuple(rows)
        if len(rows)>MAX_SEQUENCE_ROWS:
            raise ValueError("Too many sequence steps.")
        self._rebuilding = True
        try:
            self._editor_rows = []
            self.table.setRowCount(0)
            for row in rows:
                self._append(row)
            if rows:
                self._select(min(max(0,selected),len(rows)-1),0)
        finally:
            self._rebuilding = False
        self._edited()

    def _select(self, row, col):
        # FocusIn is delivered synchronously by Qt while changing the current
        # item. Selecting the row a second time inside that event used to cause
        # recursive focus/selection changes (especially on Windows).
        if self._selecting or self._updating_selection:
            return
        index = self.table.model().index(row, col)
        if not index.isValid():
            return
        selection = self.table.selectionModel()
        if self.table.currentRow() == row and selection.isSelected(index):
            return
        self._selecting = True
        try:
            flags = (QItemSelectionModel.SelectionFlag.ClearAndSelect |
                     QItemSelectionModel.SelectionFlag.Rows)
            selection.setCurrentIndex(index, flags)
        finally:
            self._selecting = False

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Wheel and isinstance(obj, QWidget):
            # Only table editors and their spin-box line edits install this
            # filter. A combo's popup view is NOT filtered: it still scrolls
            # and selects normally when explicitly opened.
            if self._forwarding_wheel:
                # A forwarded wheel event must never re-enter an editor.
                event.accept()
                return True
            if not (isinstance(obj, QComboBox) and obj.view().isVisible()):
                viewport = self.table.viewport()
                pos = QPointF(viewport.mapFromGlobal(event.globalPosition().toPoint()))
                forwarded = QWheelEvent(pos, event.globalPosition(), event.pixelDelta(),
                                        event.angleDelta(), event.buttons(), event.modifiers(),
                                        event.phase(), event.inverted())
                self._forwarding_wheel = True
                try:
                    QCoreApplication.sendEvent(viewport, forwarded)
                finally:
                    self._forwarding_wheel = False
                event.accept()
                return True
        if (not self._rebuilding and not self._selecting and not self._updating_selection
                and not self.active and event.type() in (QEvent.Type.FocusIn,QEvent.Type.MouseButtonPress)):
            for n, widgets in enumerate(self._editor_rows):
                for col, widget in enumerate(widgets):
                    if obj is widget or (isinstance(widget,QDoubleSpinBox) and obj is widget.lineEdit()):
                        self._select(n,col)
                        return False
        return super().eventFilter(obj,event)

    def add_row(self):
        rows = list(self.rows())
        if len(rows) >= MAX_SEQUENCE_ROWS:
            return
        index = self.table.currentRow()+1 if self.table.currentRow()>=0 else len(rows)
        rows.insert(index,DraftRow())
        self.set_rows(rows,index)

    def remove_row(self):
        rows = list(self.rows())
        index = self.table.currentRow()
        if 0<=index<len(rows):
            del rows[index]
            self.set_rows(rows,index)

    def move_row(self, offset):
        rows = list(self.rows())
        i = self.table.currentRow()
        j = i+offset
        if 0<=i<len(rows) and 0<=j<len(rows):
            rows[i],rows[j] = rows[j],rows[i]
            self.set_rows(rows,j)

    def load_example(self):
        if self.active or self._file_busy or not self.demo or not self.specs:
            return
        if self._editor_rows and QMessageBox.question(
                self, "Replace draft?", "Replace the current draft with the demo example?",
                QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:
            return
        try:
            rows=demo_draft(self.specs)
            self._role_names={}
            self._scenario_path=self._saved_document=None
            self.set_rows(rows)
        except ValueError as exc:
            QMessageBox.warning(self,"Demo example",str(exc))

    def _status(self,text,kind):
        self.validation.setText(text)
        if self.validation.objectName()!=kind:
            self.validation.setObjectName(kind)
            self.validation.style().unpolish(self.validation)
            self.validation.style().polish(self.validation)

    def _edited(self,*_):
        if self._rebuilding or self.active:
            return
        rows = self.rows()
        self.cycles.setEnabled(not self.continuous.isChecked())
        self.plan = None
        timeline = None
        try:
            if not rows:
                raise ValueError("Add a step or load the demo example.")
            self.plan = compile_draft(rows,self.specs,None if self.continuous.isChecked() else self.cycles.value())
            timeline = preview_timeline(self.plan,self._display_specs())
            issues = [f"{d.title}: {d.start_issue}" for d in self.specs
                      if d.identifier in self.plan.instruments and d.start_issue]
            if issues:
                self._status("Draft valid; not ready — "+ "; ".join(issues),"warning")
            else:
                self._status("Draft valid · fresh preflight required before execution","success")
        except ValueError as exc:
            self.plan = None
            self._status(str(exc),"error" if rows else "muted")
        manual = bool(timeline and any(span.action == Action.WAIT_USER for span in timeline.spans))
        self.duration.setText((f"Fixed dwell: {timeline.requested_s:g} s"
                               + (" + user wait" if manual else "") + " / cycle")
                              if timeline else "Fixed dwell: —")
        if manual:
            self.timing_note.setText("Step-index view (WAIT USER has unknown duration). Purple = manual wait; "
                                     "rail shading = requested ON. Actual durations and final OFF are not plotted.")
        else:
            self.timing_note.setText(
                ("Step-index view (no fixed dwell); " if timeline and timeline.by_step else "Nominal timeline; ")
                +"WAIT CV / communication time and final OFF are not plotted. Shading = requested ON.")
        self.preview.set_timeline(timeline,self.table.currentRow())
        key = (self.plan, tuple(d for d in self.specs if self.plan and d.identifier in self.plan.instruments))
        if key != self._confirmation_key:
            self._confirmation_key = key
            self.confirm.setChecked(False)
        self._update_file_title()
        self._selection_changed()
        self._update_run_controls()

    def _selection_changed(self,*_):
        if self._rebuilding or self._updating_selection:
            return
        self._updating_selection = True
        try:
            self._refresh_selection()
        finally:
            self._updating_selection = False

    def _refresh_selection(self):
        i,n = self.table.currentRow(),len(self._editor_rows)
        self.step_count.setText(f"{n} step{'s' if n!=1 else ''}")
        editable=not self.active and not self._file_busy
        self.add.setEnabled(editable and n<MAX_SEQUENCE_ROWS)
        self.remove.setEnabled(editable and 0<=i<n)
        self.up.setEnabled(editable and 0<i<n)
        self.down.setEnabled(editable and 0<=i<n-1)
        self.preview.set_selected(i)
        self._highlight()
        hint = ""
        if 0<=i<n:
            row = self.rows()[i]
            if row.action == Action.WAIT_USER:
                hint = "Hold current output states until Next step; polling and protections remain active."
            elif row.target is not None:
                spec = next((d for d in self.specs if d.identifier==row.target.instrument),None)
                if spec:
                    selected = tuple(c for c in spec.channels if row.target.channel is None or c.channel==row.target.channel)
                    hint = " · ".join(f"{c.label} {c.range_name}: ≤ {c.maximum_v:g} V / {c.maximum_a:g} A"
                                      for c in selected)
                    if spec.shared and row.action in (Action.OUTPUT_ON,Action.OUTPUT_OFF):
                        hint += " · Both channels switch together"
        self.target_hint.setText(hint)
        self.target_hint.setVisible(bool(hint))

    def _highlight(self):
        i = self.table.currentRow()
        theme = current_theme()
        style_key = (theme, self.active)
        if style_key != self._highlight_theme:
            self._highlight_theme = style_key
            color = "#d99126" if self.active else ("#3d6393" if theme=="dark" else "#649bd0")
            self.table.setStyleSheet("""
                QTableWidget, QHeaderView::section, QComboBox, QDoubleSpinBox,
                QDoubleSpinBox QLineEdit, QListView { font-size: 8pt; }
                QComboBox, QDoubleSpinBox, QDoubleSpinBox QLineEdit {
                    min-height: 0px; padding-top: 0px; padding-bottom: 0px;
                }
                QComboBox[seqSelected="true"], QDoubleSpinBox[seqSelected="true"] {
                    border: 1px solid """+color+"""; }
            """)
        for n,widgets in enumerate(self._editor_rows):
            for widget in widgets:
                set_property(widget,"seqSelected",n==i)


    def _display_spec(self,spec):
        name=self._role_names.get(spec.identifier)
        return replace(spec,title=f"{name} → {spec.title}") if name else spec

    def _display_specs(self):
        return tuple(self._display_spec(spec) for spec in self.specs)

    def _refresh_role_labels(self):
        self._rebuilding=True
        try:
            for spec in self._display_specs():
                for action in (Action.SET_VI,Action.OUTPUT_ON,Action.WAIT_CV):
                    self._known_names.update(targets_for(action,(spec,)))
            for widgets in self._editor_rows:
                self._populate_target(widgets,self._target(widgets),preserve_missing=True)
        finally:
            self._rebuilding=False
        self._edited()

    def _draft_for_file(self):
        specs=snapshot_specs(self.manager)
        cycles,continuous=self.cycles.value(),self.continuous.isChecked()
        plan=compile_draft(self.rows(),specs,None if continuous else cycles)
        return specs,plan,cycles,continuous,self.record.isChecked()

    def _update_file_title(self):
        title="Power Sequencing"
        if self._scenario_path is not None:
            dirty=True
            if self.plan is not None:
                try:
                    names=default_role_names(self.plan.instruments,self._role_names)
                    document=document_from_plan(self.plan,self.specs,self.cycles.value(),
                                                self.continuous.isChecked(),names,record_graphs=self.record.isChecked())
                    dirty=document!=self._saved_document
                except ValueError:
                    pass
            title+=f" · {self._scenario_path.name}"+(" *" if dirty else "")
        if self.demo:
            title+=" — DEMO"
        self.setWindowTitle(title)

    def _file_dialog(self,*,saving,default_name=None):
        directory=self._scenario_directory
        try:
            directory.mkdir(parents=True,exist_ok=True)
        except OSError:
            directory=Path.home()
        dialog=QFileDialog(self)
        dialog.setWindowTitle("Save power sequence" if saving else "Load power sequence")
        dialog.setNameFilter("Power sequence (*.json)")
        dialog.setDirectory(str(directory))
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave if saving else QFileDialog.AcceptMode.AcceptOpen)
        dialog.setFileMode(QFileDialog.FileMode.AnyFile if saving else QFileDialog.FileMode.ExistingFile)
        dialog.setDefaultSuffix("json")
        if default_name:
            dialog.selectFile(default_name)
        try:
            if dialog.exec()==QDialog.DialogCode.Accepted:
                paths=dialog.selectedFiles()
                return Path(paths[0]) if paths else None
            return None
        finally:
            dialog.deleteLater()

    def _report_file_error(self,error):
        message=str(error) or type(error).__name__
        if self.notify:
            self.notify(message,True)
        QMessageBox.warning(self,"Power sequence",message)

    def save_scenario(self,path,*,role_names=None,expected_signature=None):
        """Save current draft using document-local role IDs, no hardware writes."""
        if self.active:
            raise ValueError("Stop the sequence before saving.")
        specs,plan,cycles,continuous,record=self._draft_for_file()
        if expected_signature is not None and (plan,cycles,continuous,record)!=expected_signature:
            raise ValueError("The draft or its instrument binding changed; try saving again.")
        names=default_role_names(plan.instruments,self._role_names) if role_names is None else role_names
        document=document_from_plan(plan,specs,cycles,continuous,names,record_graphs=record)
        path=write_scenario(path,document)
        self._scenario_path,self._saved_document=path,document
        self._scenario_directory=path.absolute().parent
        self._role_names=dict(names)
        self.refresh_devices()
        self._refresh_role_labels()
        if self.notify:
            self.notify(f"Saved power sequence: {path.name}")
        return document

    def _apply_scenario(self,document,mapping,path):
        if self.active:
            raise ValueError("Stop the sequence before loading.")
        # Re-read cached snapshots after the modal mapping dialog. No silent
        # replacement of a lost/reconnected session or a changed range.
        specs=snapshot_specs(self.manager)
        rows=document.bind(mapping,specs)
        plan=compile_draft(rows,specs,document.repeats)
        names={mapping[role.identifier]:role.name for role in document.roles}
        canonical=document_from_plan(plan,specs,document.cycles,document.continuous,names,record_graphs=document.record_graphs)
        # All validation is complete. Only editor data is changed below.
        self._rebuilding=True
        try:
            self._role_names=names
            self.specs=specs
            self._scenario_path=Path(path)
            self._scenario_directory=Path(path).absolute().parent
            self._saved_document=canonical
            self.confirm.setChecked(False)
            self.cycles.setValue(document.cycles)
            self.continuous.setChecked(document.continuous)
            self.record.setChecked(document.record_graphs)
        finally:
            self._rebuilding=False
        self.set_rows(rows)
        self._refresh_role_labels()
        self.refresh_devices()
        if self.notify:
            self.notify(f"Loaded power sequence: {Path(path).name}; check assignments before RUN")
        return document

    def load_scenario(self,path,mapping):
        """Load a file with a caller-supplied explicit runtime assignment."""
        return self._apply_scenario(read_scenario(path),mapping,path)

    def choose_save_scenario(self):
        if not self.save_button.isEnabled() or self._file_busy:
            return
        self._file_busy=True
        self._update_run_controls()
        try:
            specs,plan,cycles,continuous,record=self._draft_for_file()
            names=default_role_names(plan.instruments,self._role_names)
            dialog=_RoleDialog(self,plan.instruments,specs,names)
            try:
                if dialog.exec()!=QDialog.DialogCode.Accepted:
                    return
                names=dialog.names()
            finally:
                dialog.deleteLater()
            path=self._file_dialog(saving=True,default_name=self._scenario_path.name
                                   if self._scenario_path is not None else "power_sequence.json")
            if path is not None:
                self.save_scenario(path,role_names=names,expected_signature=(plan,cycles,continuous,record))
        except (OSError,ValueError) as exc:
            self._report_file_error(exc)
        finally:
            self._file_busy=False
            self._update_run_controls()

    def choose_load_scenario(self):
        if not self.load_button.isEnabled() or self._file_busy:
            return
        self._file_busy=True
        self._update_run_controls()
        try:
            path=self._file_dialog(saving=False)
            if path is None:
                return
            document=read_scenario(path)
            dialog=ScenarioMappingDialog(self,document,snapshot_specs(self.manager))
            try:
                if dialog.exec()!=QDialog.DialogCode.Accepted:
                    return
                mapping=dialog.mapping()
            finally:
                dialog.deleteLater()
            self._apply_scenario(document,mapping,path)
        except (OSError,ValueError) as exc:
            self._report_file_error(exc)
        finally:
            self._file_busy=False
            self._update_run_controls()

    def _participants(self, plan):
        """Resolve exactly the runtime IDs in the validated plan."""
        owners = {}
        for snap in self.manager.snapshots():
            try:
                session = self.manager.get(snap.port)
            except (KeyError, ValueError, RuntimeError):
                continue
            if session.session_id in plan.instruments:
                owners[session.session_id] = session
        if set(owners) != set(plan.instruments):
            raise ValueError("A participating instrument is no longer connected.")
        if any(self.blocked and self.blocked(s) for s in owners.values()):
            raise ValueError("A participating instrument is busy or owned by another profile.")
        return tuple(owners[key] for key in plan.instruments)

    def _execution_allowed(self):
        # The application selects one manager at launch. Never label a real
        # DeviceManager as DEMO, or permit a mismatched manager/dialog mode.
        from ..multichannel_demo_session import DemoMultiDeviceManager
        from ..sessions import DeviceManager
        return (isinstance(self.manager, DeviceManager)
                and self.demo == isinstance(self.manager, DemoMultiDeviceManager))

    def _ready(self):
        if not self._execution_allowed() or self.plan is None:
            return False
        if any(d.start_issue for d in self.specs if d.identifier in self.plan.instruments):
            return False
        try:
            self._participants(self.plan)
        except (ValueError, RuntimeError):
            return False
        return True

    def _update_run_controls(self, *_):
        if self._rebuilding:
            return
        editable = not self.active and not self._file_busy
        self.load_button.setEnabled(editable)
        self.save_button.setEnabled(editable and self.plan is not None)
        for widget in (self.table, self.refresh_button, self.continuous, self.record, self.confirm):
            widget.setEnabled(editable)
        self.cycles.setEnabled(editable and not self.continuous.isChecked())
        self.example.setEnabled(editable and self.demo and bool(self.specs))
        self.run.setEnabled(editable and self.confirm.isChecked() and self._ready())
        self.stop.setEnabled(self.active and not self.stopping)
        if not self.active or self.stopping:
            self._next_wait = None
            self.next_step.setEnabled(False)
        self._selection_changed()

    def start(self):
        if self.active or self._file_busy or not self._execution_allowed() or not self.confirm.isChecked():
            return
        self.refresh_devices()
        if not self.confirm.isChecked() or not self._ready():
            return
        try:
            plan = compile_draft(self.rows(), self.specs,
                                 None if self.continuous.isChecked() else self.cycles.value())
            owners = self._participants(plan)
            names = {d.identifier: d.title for d in self.specs if d.identifier in plan.instruments}
            capture = SequenceCapture(owners, plan, record_graphs=self.record.isChecked(),
                                      names=names, roles=self._role_names, activity_log=self.manager.activity_log)
            engine = SequenceEngine(MultiSessionBackend(owners, record=False), event_sink=capture)
            if self.on_start:
                for owner in owners:
                    self.on_start(owner)
            self._engine, self._run_plan, self._run_names = engine, plan, names
            self._running_sessions = owners
            self._stop_requested = False
            self._next_wait = None
            self.next_step.setEnabled(False)
            self.last_result = None
            self.result.hide()
            self._future = engine.start(plan)
            self._capture = capture
            self.confirm.setChecked(False)
            self._timer.setInterval(100)
            self._timer.start()
            self._status("Draft locked during execution", "muted")
            self._update_run_controls()
            if self.on_change:
                self.on_change()
            self.tick()
        except Exception as exc:
            self._status(str(exc), "error")
            if self.notify:
                self.notify(str(exc), True)

    def request_stop(self):
        if self.active and self._engine.request_stop():
            self._stop_requested = True
            self.state.setText("STOPPING")
            self.stop.setEnabled(False)
            self._next_wait = None
            self.next_step.setEnabled(False)
            if self.on_change:
                self.on_change()

    def request_next_step(self):
        # Use the last rendered wait identity, not a newly arrived step.
        # An early or duplicate click must never release a different pause.
        wait = self._next_wait
        self._next_wait = None
        self.next_step.setEnabled(False)
        if self.active and wait is not None and not self.stopping:
            self._engine.request_next_step(*wait)

    def _render_progress(self, p):
        self.state.setText("STOPPING" if self.stopping else p.phase.value)
        total = p.total_cycles
        if total is None:
            self.progress.setRange(0, 0 if self.active else 1)
            self.progress.setValue(0)
            self.progress.setFormat(f"{p.completed_cycles} cycles completed")
        else:
            self.progress.setRange(0, max(1, total))
            self.progress.setValue(p.completed_cycles)
            self.progress.setFormat("%v / %m cycles")
        waiting = bool(self.active and not self.stopping and p.phase == Phase.WAITING_USER)
        self._next_wait = (p.completed_cycles,p.step_number) if waiting else None
        self.next_step.setEnabled(waiting)
        if p.step_number and p.phase in (Phase.RUNNING, Phase.WAITING_USER) and not self.stopping:
            row = p.step_number - 1
            if row != self.table.currentRow():
                self._select(row, 0)
                self.table.scrollToItem(self.table.item(row, 0))
            self.preview.set_selected(row)
            cycle = f"{p.completed_cycles+1}" + (f"/{total}" if total else "")
            step = f"Cycle {cycle} · Step {p.step_number}/{len(self._run_plan.steps)} · {p.step.action.value}"
            if waiting:
                step += " — click Next step to continue"
        else:
            self.preview.set_selected(-1)
            step = f"{p.completed_cycles} cycles completed"
        self.run_stats.setText(f"{step} · Elapsed {p.elapsed_s:.1f} s")
        self.stop.setEnabled(self.active and not self.stopping)

    def tick(self):
        if not self.active:
            self.refresh_devices()
            return
        self._render_progress(self._engine.snapshot)
        if not self._future.done():
            return
        p = self._future.result()
        self.last_result = p
        self._future = None
        # The existing editor remains unchanged. Publish the finite run only
        # after the coordinator has finished shutdown and detached all traces.
        capture, self._capture = self._capture, None
        if capture is not None and capture.run_recording is not None and self.on_recording is not None:
            try:
                archived = capture.run_recording.archive(self._run_plan.name)
                if archived is not None:
                    self.on_recording(archived)
            except Exception as exc:
                if self.notify:
                    self.notify(f"Cannot archive sequence measurements: {exc}", True)
        self._running_sessions = ()
        self._stop_requested = False
        self._render_progress(p)
        if p.off_results:
            lines = [f"{self._run_names.get(r.instrument, r.instrument)}: "
                     + ("OFF confirmed" if r.confirmed else "OFF NOT VERIFIED")
                     + (f" — {r.detail}" if not r.confirmed and r.detail else "")
                     for r in p.off_results]
            headline = "All participating outputs OFF confirmed" if p.off_verified else "OUTPUT OFF NOT VERIFIED"
        else:
            lines = []
            headline = "No final OFF verification (execution did not acquire a lease)"
        self.result.setText(headline + (" · " + p.error if p.error else "")
                            + ("\n" + " | ".join(lines) if lines else "")
                            + (f"\nRecording/log event errors: {p.event_errors}" if p.event_errors else ""))
        self.result.setVisible(True)
        self.result.setObjectName("success" if p.off_verified else "error" if p.phase in (Phase.FAILED, Phase.REJECTED) else "muted")
        self.result.style().unpolish(self.result)
        self.result.style().polish(self.result)
        self._timer.setInterval(500)
        if not self.isVisible():
            self._timer.stop()
        self.refresh_devices()
        self._edited()
        self.preview.set_selected(-1)
        if self.on_change:
            self.on_change()
        if self.notify:
            self.notify(f"Power Sequencing · {p.phase.value} · {headline}",
                        p.phase in (Phase.FAILED, Phase.REJECTED))

    def stop_and_wait(self):
        """Used only after the Qt event loop exits."""
        if self.active:
            self._engine.request_stop()
            self.last_result = self._future.result()
        return self.last_result

    def closeEvent(self, event):
        if self.active:
            self.request_stop()
            event.ignore()
        else:
            self.confirm.setChecked(False)
            super().closeEvent(event)

    def reject(self):
        if self.active:
            self.request_stop()
        else:
            self.confirm.setChecked(False)
            super().reject()
