"""Non-modal Power Cycling / Custom Profile dialog. No GUI-thread device I/O."""
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QPointF, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QGridLayout, QHBoxLayout,
    QLabel, QProgressBar, QPushButton, QSpinBox, QVBoxLayout, QWidget, QFileDialog, QMessageBox,
)

from ..sessions import SessionStatus
from ..drivers.base import RegulationMode
from ..sequencing import Phase, SequenceEngine, Action, Target
from ..sequencing.custom import ProfileRow, custom_plan
from ..sequencing.profile_file import (ProfileDocument, POWER_CYCLING, CUSTOM_PROFILE,
                                       read_profile, write_profile)
from .custom_profile_editor import CustomProfileEditor
from ..sequencing.session_backend import SessionBackend, cycle_plan
from .widgets import compact_button, action_icon


def _label(text="", name=None):
    w = QLabel(text)
    w.setTextFormat(Qt.TextFormat.PlainText)
    if name:
        w.setObjectName(name)
    return w


def _number(minimum, maximum, value, decimals=3):
    w = QDoubleSpinBox()
    w.setDecimals(decimals)
    w.setRange(minimum, maximum)
    w.setValue(value)
    w.setKeyboardTracking(False)
    return w


def _duration(seconds):
    seconds = max(0, int(seconds))
    h, tail = divmod(seconds, 3600)
    m, s = divmod(tail, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


class CyclePreview(QWidget):
    """Requested logical switch states, not a measured voltage trace."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.on_s, self.off_s = 10., 5.
        self.setMinimumHeight(108)

    def set_times(self, on_s, off_s):
        self.on_s, self.off_s = on_s, off_s
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        left, right = 52., float(w-12)
        upper, lower = 20., float(h-36)
        palette = self.palette()
        fg = palette.windowText().color()
        grid = QColor(fg)
        grid.setAlpha(55)
        p.setPen(QPen(grid, 1.))
        p.drawLine(QPointF(left, upper), QPointF(right, upper))
        p.drawLine(QPointF(left, lower), QPointF(right, lower))
        p.setPen(fg)
        p.drawText(7, int(upper+4), "ON")
        p.drawText(7, int(lower+4), "OFF")
        width = max(1., (right-left)/3.)
        fraction = self.on_s/(self.on_s+self.off_s)
        p.setPen(QPen(QColor("#438cc8"), 2.5))
        for index in range(3):
            x = left+index*width
            switch = x+fraction*width
            p.drawPolyline(QPolygonF([QPointF(x, lower), QPointF(x, upper),
                                      QPointF(switch, upper), QPointF(switch, lower),
                                      QPointF(x+width, lower)]))
        p.setPen(fg)
        for index in range(3):
            x = int(left+(index+.5)*width)
            text = f"Cycle {index+1}"
            p.drawText(x-p.fontMetrics().horizontalAdvance(text)//2, int(lower+22), text)
        p.end()


class OutputProfilesDialog(QDialog):
    def __init__(self, parent, manager, notify, on_start=None, blocked=None):
        super().__init__(parent)
        self.manager, self.notify = manager, notify
        self.on_start = on_start
        self.blocked = blocked
        self.setWindowTitle("Output profiles — Power Cycling")
        self._run_name = "Power Cycling"
        self._run_steps = ()
        self._run_row_count = 0
        self._plan_error = ""
        self._cycle_size = self._custom_size = None
        self._profile_files = {}
        self._app_profiles = Path(getattr(parent, "log_directory", Path.cwd() / "logs")).parent / "profiles"
        self._profile_directory = self._app_profiles
        self._file_busy = False
        self._loading_profile = False
        self.setMinimumWidth(540)
        self._sessions = {}
        self._choice_signature = ()
        self._binding_signature = None
        self._session = None
        self._fields = {}
        self._engine = self._future = None
        self._running_session = None
        self.last_result = None
        self._run_nominal = 0.
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 13, 14, 13)
        layout.setSpacing(8)
        device_row = QHBoxLayout()
        device_row.addWidget(_label("Device"))
        self.device = QComboBox()
        self.device.setMinimumContentsLength(22)
        device_row.addWidget(self.device, 1)
        layout.addLayout(device_row)
        self.device.currentIndexChanged.connect(self._selected)
        self.scope = _label("", "muted")
        self.scope.setWordWrap(True)
        layout.addWidget(self.scope)
        mode_row = QHBoxLayout()
        mode_row.addWidget(_label("Profile type"))
        self.mode = QComboBox()
        self.mode.addItems(["Power Cycling", "Custom Profile"])
        mode_row.addWidget(self.mode, 1)
        self.load_button = compact_button(QPushButton("Load"))
        self.save_button = compact_button(QPushButton("Save"))
        self.load_button.setAutoDefault(False)
        self.save_button.setAutoDefault(False)
        self.load_button.clicked.connect(self.choose_load_profile)
        self.save_button.clicked.connect(self.choose_save_profile)
        mode_row.addWidget(self.load_button)
        mode_row.addWidget(self.save_button)
        layout.addLayout(mode_row)
        self.cycle_settings = QWidget()
        self.settings_grid = QGridLayout(self.cycle_settings)
        self.settings_grid.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.cycle_settings)
        self.cycle_timing = QWidget()
        on_off = QGridLayout(self.cycle_timing)
        on_off.setContentsMargins(0, 0, 0, 0)
        self.on_time = _number(.001, 86400, 10)
        self.off_time = _number(.001, 86400, 5)
        self.on_time.setSuffix(" s")
        self.off_time.setSuffix(" s")
        self.cycles = QSpinBox()
        self.cycles.setRange(1, 1_000_000)
        self.cycles.setValue(10)
        self.continuous = QCheckBox("Continuous")
        self.record = QCheckBox("Record graphs")
        self.record.setChecked(True)
        on_off.addWidget(_label("ON time"), 0, 0)
        on_off.addWidget(self.on_time, 0, 1)
        on_off.addWidget(_label("OFF time"), 0, 2)
        on_off.addWidget(self.off_time, 0, 3)
        on_off.setColumnStretch(1, 1)
        on_off.setColumnStretch(3, 1)
        layout.addWidget(self.cycle_timing)
        self.custom = CustomProfileEditor(self)
        self.custom.hide()
        layout.addWidget(self.custom)
        timing = QGridLayout()
        timing.addWidget(_label("Cycles"), 1, 0)
        timing.addWidget(self.cycles, 1, 1)
        timing.addWidget(self.continuous, 1, 2)
        timing.addWidget(self.record, 1, 3)
        timing.setColumnStretch(1, 1)
        timing.setColumnStretch(3, 1)
        layout.addLayout(timing)
        self.preview = CyclePreview(self)
        layout.addWidget(self.preview)
        self.estimate = _label("", "muted")
        layout.addWidget(self.estimate)
        self.state = _label("READY", "sectionTitle")
        self.progress = QProgressBar()
        self.progress.setRange(0, 10)
        self.progress.setFormat("%v / %m")
        self.stats = _label("Elapsed: 00:00:00 · Remaining: —")
        self.detail = _label("Select a connected instrument.", "muted")
        self.detail.setWordWrap(True)
        self.confirm = QCheckBox("Load and protection settings checked")
        self._status_layout = QGridLayout()
        self._status_layout.setContentsMargins(0, 0, 0, 0)
        self._status_layout.setSpacing(8)
        self._status_layout.setColumnStretch(1, 1)
        layout.addLayout(self._status_layout)
        self._layout_status(custom=False)
        buttons = QHBoxLayout()
        self.run = compact_button(QPushButton("RUN"))
        self.run.setObjectName("primary")
        self.run.setIcon(action_icon("run"))
        self.run.setMinimumWidth(100)
        self.run.clicked.connect(self.start)
        self.stop = compact_button(QPushButton("STOP"))
        self.stop.setObjectName("outputOff")
        self.stop.setIcon(action_icon("stop"))
        self.stop.setMinimumWidth(100)
        self.stop.clicked.connect(self.request_stop)
        close = compact_button(QPushButton("Close"))
        close.clicked.connect(self.close)
        buttons.addWidget(self.run, 1)
        buttons.addWidget(self.stop, 1)
        buttons.addWidget(close)
        layout.addLayout(buttons)
        for widget in (self.on_time, self.off_time, self.cycles):
            widget.valueChanged.connect(self._edited)
        self.continuous.toggled.connect(self._edited)
        self.record.toggled.connect(self._edited)
        self.confirm.toggled.connect(self._update_controls)
        self.custom.changed.connect(self._edited)
        self.mode.currentIndexChanged.connect(self._mode_changed)
        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(100)
        self._tick_timer.timeout.connect(self.tick)
        self._tick_timer.start()
        self.refresh_devices()
        self._edited()

    @property
    def active(self):
        return self._future is not None and not self._future.done()

    def owns(self, session):
        return self.active and self._running_session is getattr(session, "physical_session", session)

    def show_for(self, session=None):
        self.refresh_devices()
        if not self.active and session is not None:
            owner = getattr(session, "physical_session", session)
            index = self.device.findData(owner.session_id)
            if index >= 0:
                self.device.setCurrentIndex(index)
        self.show()
        self.raise_()
        self.activateWindow()

    def refresh_devices(self):
        if self.active:
            return
        sessions, choices = {}, []
        for snapshot in self.manager.snapshots():
            if (snapshot.status != SessionStatus.READY or snapshot.identity is None or snapshot.state is None
                    or snapshot.profile is None):
                continue
            if (snapshot.profile.family == "FNIRSI_DPS150"
                    and not snapshot.profile.capabilities.binary_thresholds):
                continue
            session = self.manager.get(snapshot.port)
            sessions[session.session_id] = session
            name = snapshot.alias or snapshot.identity.model
            choices.append((session.session_id, f"{name} · {snapshot.port}"))
        self._sessions = sessions
        signature = tuple(choices)
        if signature != self._choice_signature:
            current = self.device.currentData()
            self.device.blockSignals(True)
            self.device.clear()
            for key, title in choices:
                self.device.addItem(title, key)
            index = self.device.findData(current)
            if index >= 0:
                self.device.setCurrentIndex(index)
            self.device.blockSignals(False)
            self._choice_signature = signature
        self._selected()

    def _selected(self, *_):
        if self.active:
            return
        session = self._sessions.get(self.device.currentData())
        views = (session.channel_views or (session,)) if session else ()
        snapshots = [(v, v.snapshot) for v in views]
        signature = (session, tuple((getattr(v, "channel_id", None),
                                     s.state.output_range if s.state else None)
                                    for v, s in snapshots))
        if signature != self._binding_signature:
            self._binding_signature = signature
            # The editor is rebound/reset on a device or range change.
            # Do not label those new default values as the old saved file.
            self._profile_files.clear()
            self._session = session
            self.confirm.setChecked(False)
            while self.settings_grid.count():
                item = self.settings_grid.takeAt(0)
                if item.widget():
                    item.widget().deleteLater()
            self._fields = {}
            specs = []
            for col, name in enumerate(("Channel / range", "Voltage, V", "Current limit, A")):
                self.settings_grid.addWidget(_label(name, "muted"), 0, col)
            for row, (view, s) in enumerate(snapshots, 1):
                if s.state is None:
                    continue
                ch = getattr(view, "channel_id", None)
                profile = s.profile.primary_channel if ch is None else s.profile.channel(ch)
                vmax, imax = profile.limits(s.state.output_range)
                specs.append((ch, s.state.output_range.value, vmax, imax,
                              s.state.voltage_setpoint, s.state.current_limit))
                self.settings_grid.addWidget(_label(f"{'Output' if ch is None else 'CH'+ch} · {s.state.output_range.value}"), row, 0)
                v = _number(0, vmax, s.state.voltage_setpoint, 6)
                i = _number(0, imax, s.state.current_limit, 6)
                self.settings_grid.addWidget(v, row, 1)
                self.settings_grid.addWidget(i, row, 2)
                self._fields[ch] = v, i
                v.valueChanged.connect(self._edited)
                i.valueChanged.connect(self._edited)
            self.custom.set_channels(specs)
            if self.is_custom and self.isVisible() and len(specs)>1:
                self.resize(max(self.width(), 820), self.height())
            self._update_scope()
            self._edited()
        self._update_controls()

    @property
    def is_custom(self):
        return self.mode.currentIndex() == 1

    def _update_scope(self):
        if not self._fields:
            self.scope.setText("")
        elif self._session is not None and self._session.snapshot.profile.family == "FNIRSI_DPS150":
            self.scope.setText("FIXED range · Full USB snapshots; all V/I steps checked against actual limits at RUN. "
                               "Adjacent ON steps update V/I independently; dwell starts after readback."
                               if self.is_custom else "Single USB output · dwell starts after readback. "
                               "Actual cycle includes USB command/verification time.")
        elif len(self._fields) > 1:
            ranges = ", ".join(f"CH{ch} {r}" for ch, r, *_ in self.custom.specs)
            self.scope.setText(f"{ranges} · Both outputs switch together. Add OFF before changing V/I. Changing device/range resets steps."
                               if self.is_custom else "Both channels switch together; set V/I for each.")
        elif self.is_custom:
            self.scope.setText(f"{self.custom.specs[0][1]} range · Adjacent ON steps can change V/I without switching OFF. Changing device/range resets steps.")
        else:
            self.scope.setText("Single physical output.")

    def _mode_changed(self, *_):
        if self.active:
            return
        custom = self.is_custom
        if custom:
            self._cycle_size = self.size()
        else:
            self._custom_size = self.size()
        self.cycle_settings.setVisible(not custom)
        self.cycle_timing.setVisible(not custom)
        self.preview.setVisible(not custom)
        self.custom.setVisible(custom)
        self._layout_status(custom)
        self._update_scope()
        self.layout().activate()
        if custom:
            size = self._custom_size or self.size()
            self.resize(max(size.width(), 820 if len(self._fields)>1 else 680),
                        max(size.height(), 600))
        elif self._cycle_size is not None:
            self.resize(self._cycle_size)
        self._edited()

    def _layout_status(self, custom):
        """Reuse status widgets; compact rows only in Custom Profile."""
        grid = self._status_layout
        for widget in (self.state, self.progress, self.stats, self.detail, self.confirm):
            grid.removeWidget(widget)
        right = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        left = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        self.stats.setAlignment(right if custom else left)
        self.stats.setWordWrap(custom)
        self.detail.setAlignment(right if custom else left)
        if custom:
            grid.addWidget(self.state, 0, 0)
            grid.addWidget(self.stats, 0, 1)
            grid.addWidget(self.progress, 1, 0, 1, 2)
            grid.addWidget(self.confirm, 2, 0)
            grid.addWidget(self.detail, 2, 1)
        else:
            for row, widget in enumerate(
                (self.state, self.progress, self.stats, self.detail, self.confirm)
            ):
                grid.addWidget(widget, row, 0, 1, 2)

    def _create_plan(self):
        repeats = None if self.continuous.isChecked() else self.cycles.value()
        if self.is_custom:
            return custom_plan(Target(self._session.session_id), self.custom.channels,
                               self.custom.rows(), repeats)
        return cycle_plan(self._session, [(ch, v.value(), i.value()) for ch,(v,i) in self._fields.items()],
                          on_s=self.on_time.value(), off_s=self.off_time.value(), repeats=repeats)

    def _edited(self, *_):
        if self.active or self._loading_profile:
            return
        self.confirm.setChecked(False)
        previous_error = self._plan_error
        self._plan_error = ""
        if self.is_custom:
            total = sum(r.duration_s for r in self.custom.rows())
            try:
                if self._session is not None:
                    self._create_plan()
            except ValueError as exc:
                self._plan_error = str(exc)
        else:
            self.preview.set_times(self.on_time.value(), self.off_time.value())
            total = self.on_time.value()+self.off_time.value()
        if previous_error and not self._plan_error and self.last_result is not None:
            p = self.last_result
            off = ("OUTPUT OFF confirmed" if p.off_verified else
                   "OUTPUT OFF NOT VERIFIED — check physical output" if p.off_results else
                   "No sequence output operation confirmed")
            self.detail.setText(off + (f" · {p.error}" if p.error else ""))
        self.estimate.setText(f"Cycle: {total:g} s · Nominal duration: " +
            ("Unlimited" if self.continuous.isChecked() else _duration(total*self.cycles.value())))
        self._update_file_title()
        self._update_controls()

    @property
    def _profile_type(self):
        return CUSTOM_PROFILE if self.is_custom else POWER_CYCLING

    def _file_target_ready(self):
        session = self._session
        return (session is not None and session.alive and not self.active
                and session.snapshot.status == SessionStatus.READY
                and bool(self.custom.channels)
                and set(self.custom.channels) == set(self._fields))

    def _document(self):
        if not self._file_target_ready():
            raise ValueError("Select a connected instrument first.")
        if self.is_custom:
            rows = self.custom.rows()
        else:
            values = tuple((ch, v.value(), i.value()) for ch, (v, i) in self._fields.items())
            rows = (ProfileRow(True, self.on_time.value(), values),
                    ProfileRow(False, self.off_time.value()))
        document = ProfileDocument(self._profile_type, self.custom.channels,
                                   self.cycles.value(), self.continuous.isChecked(),
                                   self.record.isChecked(), rows)
        self._check_profile_limits(document)
        return document

    def _check_profile_limits(self, document):
        # The actual editable maxima reflect the currently selected range.
        # Reject instead of allowing QDoubleSpinBox to clamp imported values.
        document.check_limits({ch: (v.maximum(), i.maximum())
                               for ch, (v, i) in self._fields.items()})

    def _update_file_title(self):
        title = f"Output profiles — {self.mode.currentText()}"
        saved = self._profile_files.get(self._profile_type)
        if saved is not None:
            path, original = saved
            try:
                dirty = self._document() != original
            except ValueError:
                dirty = True
            title += f" · {path.name}" + (" *" if dirty else "")
        self.setWindowTitle(title)

    def _initial_profile_directory(self):
        try:
            self._profile_directory.mkdir(parents=True, exist_ok=True)
            return self._profile_directory
        except OSError:
            # Installing the EXE in a protected folder should not prevent
            # manually choosing a writable location for the profile.
            return Path.home()

    def _file_dialog(self, *, saving, default_name=None):
        dialog = QFileDialog(self)
        dialog.setWindowTitle("Save output profile" if saving else "Load output profile")
        dialog.setNameFilter("Output profile (*.json)")
        dialog.setDirectory(str(self._initial_profile_directory()))
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave if saving
                             else QFileDialog.AcceptMode.AcceptOpen)
        dialog.setFileMode(QFileDialog.FileMode.AnyFile if saving else QFileDialog.FileMode.ExistingFile)
        dialog.setDefaultSuffix("json")
        if default_name is not None:
            dialog.selectFile(default_name)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                files = dialog.selectedFiles()
                return Path(files[0]) if files else None
            return None
        finally:
            dialog.deleteLater()

    def _report_file_error(self, exc):
        message = str(exc) or type(exc).__name__
        self.notify(message, True)
        QMessageBox.warning(self, "Output profile", message)

    def save_profile(self, path, *, expected_binding=None, expected_type=None):
        """Save a validated editor snapshot, not instrument settings."""
        if self.active:
            raise ValueError("Stop the active profile before saving.")
        self.refresh_devices()
        if ((expected_binding is not None and expected_binding != self._binding_signature)
                or (expected_type is not None and expected_type != self._profile_type)):
            raise ValueError("Selected instrument or profile type changed. Try saving again.")
        document = self._document()
        saved = write_profile(path, document)
        self._profile_directory = saved.absolute().parent
        self._profile_files[document.profile_type] = (saved, document)
        self._update_file_title()
        self.notify(f"Saved output profile: {saved.name}")
        return document

    def load_profile(self, path, *, expected_binding=None):
        """Parse and validate everything before replacing any editor field."""
        if self.active:
            raise ValueError("Stop the active profile before loading.")
        document = read_profile(path)
        self.refresh_devices()
        if expected_binding is not None and expected_binding != self._binding_signature:
            raise ValueError("Selected instrument or range changed. Select it and load again.")
        if not self._file_target_ready():
            raise ValueError("Select a connected instrument first.")
        self._check_profile_limits(document)

        self._loading_profile = True
        self.confirm.setChecked(False)
        try:
            # Loading never calls Set/OUTPUT, changes instrument range,
            # switches device or restores a previous RUN confirmation.
            self.mode.setCurrentIndex(1 if document.profile_type == CUSTOM_PROFILE else 0)
            self.cycles.setValue(document.cycles)
            self.continuous.setChecked(document.continuous)
            self.record.setChecked(document.record_graphs)
            if self.is_custom:
                self.custom._replace(document.rows, 0)
            else:
                for ch, v, i in document.rows[0].values:
                    vbox, ibox = self._fields[ch]
                    vbox.setValue(v)
                    ibox.setValue(i)
                self.on_time.setValue(document.rows[0].duration_s)
                self.off_time.setValue(document.rows[1].duration_s)
            self._profile_directory = Path(path).absolute().parent
            self._profile_files[document.profile_type] = (Path(path), document)
        finally:
            self._loading_profile = False
            self._edited()
        self.notify(f"Loaded output profile: {Path(path).name}")
        return document

    def choose_load_profile(self):
        if not self.load_button.isEnabled() or self._file_busy:
            return
        binding = self._binding_signature
        self._file_busy = True
        self._update_controls()
        try:
            path = self._file_dialog(saving=False)
            if path is not None:
                self.load_profile(path, expected_binding=binding)
        except (OSError, ValueError) as exc:
            self._report_file_error(exc)
        finally:
            self._file_busy = False
            self._update_controls()

    def choose_save_profile(self):
        if not self.save_button.isEnabled() or self._file_busy:
            return
        binding = self._binding_signature
        mode = self._profile_type
        self._file_busy = True
        self._update_controls()
        try:
            saved = self._profile_files.get(mode)
            name = saved[0].name if saved is not None else f"{mode}.json"
            path = self._file_dialog(saving=True, default_name=name)
            if path is not None:
                self.save_profile(path, expected_binding=binding, expected_type=mode)
        except (OSError, ValueError) as exc:
            self._report_file_error(exc)
        finally:
            self._file_busy = False
            self._update_controls()

    def _ready(self):
        s = self._session
        if s is None or s.profile_reserved or not s.alive or (self.blocked and self.blocked(s)):
            return False
        views = s.channel_views or (s,)
        if len(views) != len(self._fields):
            return False
        snapshots = tuple(v.snapshot for v in views)
        return all(snap.status == SessionStatus.READY
                   and snap.state is not None
                   and snap.operation is None and not snap.verification_pending
                   and snap.state.output_enabled is False
                   and snap.state.regulation_mode == RegulationMode.OFF
                   and not snap.state.faults and snap.protection is not None
                   and (snap.protection.hardware is not None or
                        (snap.profile.family == "FNIRSI_DPS150" and snap.profile.capabilities.binary_thresholds
                         and snap.dps150 is not None and snap.dps150.received_utc == snap.state.timestamp_utc))
                   and not snap.protection.trip_reason for snap in snapshots)

    def _update_controls(self, *_):
        active = self.active
        editable = not active and not self._file_busy and not self._loading_profile
        for w in (self.mode, self.custom, self.device, self.on_time, self.off_time, self.continuous, self.record, self.confirm):
            w.setEnabled(editable)
        for v, i in self._fields.values():
            v.setEnabled(editable)
            i.setEnabled(editable)
        self.cycles.setEnabled(editable and not self.continuous.isChecked())
        file_ready = editable and self._file_target_ready()
        self.load_button.setEnabled(file_ready)
        self.save_button.setEnabled(file_ready and not self._plan_error)
        ready = not active and self._ready()
        self.run.setEnabled(editable and ready and not self._plan_error and self.confirm.isChecked())
        if not active and self._plan_error:
            self.detail.setText(self._plan_error)
        elif not active and self.last_result is None:
            self.detail.setText("Ready. Check load and protection settings, then RUN."
                                if ready else "Select an idle, fault-free instrument with OUTPUT OFF.")
        self.stop.setEnabled(active and self.state.text() != "STOPPING")

    def start(self):
        if (self.active or self._file_busy or self._loading_profile or self._plan_error
                or not self._ready() or not self.confirm.isChecked()):
            return
        session = self._session
        try:
            plan = self._create_plan()
            self._run_name = plan.name
            self.custom.preview.set_active_row(None)
            self._run_steps = plan.steps
            self._run_row_count = sum(step.action != Action.SET_VI for step in plan.steps)
            profile_rows = [
                {"output_enabled": row.enabled, "duration_s": row.duration_s,
                 "settings": [{"channel": ch, "voltage_v": v, "current_limit_a": i}
                              for ch, v, i in row.values]}
                for row in self.custom.rows()
            ] if self.is_custom else None
            run_id = uuid4().hex
            def log_event(event):
                if event.name not in ("started", "cycle_completed", "finished"):
                    return
                progress = event.progress
                s = session.snapshot
                if session.activity_log is not None:
                    session.activity_log.emit("profile_"+event.name, session_id=session.session_id,
                        port=s.port, model=s.identity.model if s.identity else None, profile_run_id=run_id,
                        phase=progress.phase.value, completed_cycles=progress.completed_cycles,
                        total_cycles=progress.total_cycles, elapsed_s=progress.elapsed_s,
                        error=progress.error, off_results=[asdict(r) for r in progress.off_results],
                        profile_name=plan.name,
                        on_s=plan.steps[0].duration_s if profile_rows is None else None,
                        off_s=plan.steps[1].duration_s if profile_rows is None else None,
                        profile_rows=profile_rows if event.name == "started" else None,
                        settings=[{"channel": item.target.channel, "voltage_v": item.voltage_v,
                                   "current_limit_a": item.current_limit_a} for item in plan.setup]
                                 if event.name == "started" else None)
            self._engine = SequenceEngine(SessionBackend(session, record=self.record.isChecked()), event_sink=log_event)
            self._running_session = session
            self.last_result = None
            self._run_nominal = plan.nominal_cycle_s
            if self.on_start:
                self.on_start(session)
            self._future = self._engine.start(plan)
            self.confirm.setChecked(False)
            self.notify(f"{session.snapshot.port} · {plan.name} started.")
            self.tick()
        except Exception as exc:
            self.detail.setText(str(exc))
            self.notify(str(exc), True)

    def request_stop(self):
        if self.active and self._engine.request_stop():
            self.state.setText("STOPPING")
            self.custom.preview.set_active_row(None)
            self.detail.setText("Stopping; awaiting confirmed OUTPUT OFF…")
            self.stop.setEnabled(False)

    def tick(self):
        if self._future is not None:
            p = self._engine.snapshot
            stopping = self.state.text() == "STOPPING" and self.active
            if not stopping:
                self.state.setText(p.phase.value)
            if p.total_cycles is None:
                self.progress.setRange(0, 0 if self.active else 1)
                self.progress.setValue(0)
                self.progress.setFormat(f"{p.completed_cycles} cycles")
                remaining = "Unlimited"
            else:
                self.progress.setRange(0, p.total_cycles)
                self.progress.setValue(p.completed_cycles)
                self.progress.setFormat("%v / %m")
                # Approximate remaining based on measured completed cycles;
                # before first complete cycle only nominal time is known.
                rate = p.elapsed_s/p.completed_cycles if p.completed_cycles else self._run_nominal
                remaining = _duration(max(0, (p.total_cycles-p.completed_cycles)*rate))
            step = p.step.action.value if p.step else "—"
            # The engine reports one-based command indices, including
            # zero-duration V/I commands. Map them to the timed editor rows
            # using the existing row calculation, not elapsed wall-clock time.
            active_row = None
            if (not stopping and self.active and p.phase == Phase.RUNNING
                    and self._run_name == "Custom Profile" and p.step_number):
                active_row = sum(s.action != Action.SET_VI
                                 for s in self._run_steps[:p.step_number-1])
            self.custom.preview.set_active_row(active_row)
            self.stats.setText(f"Elapsed: {_duration(p.elapsed_s)} · Remaining: {remaining} · Cycles: {p.completed_cycles}")
            if not stopping and self.active:
                if active_row is not None:
                    row = active_row + 1
                    self.detail.setText(f"Step {row}/{self._run_row_count} · {step} · delays start after verified monitoring")
                    if self.custom.table.currentRow() != row-1:
                        self.custom.table.selectRow(row-1)
                        item = self.custom.table.item(row-1, 0)
                        if item is not None:
                            self.custom.table.scrollToItem(item)
                else:
                    self.detail.setText(f"{step} · delays start after verified monitoring")
            if self._future.done():
                self.custom.preview.set_active_row(None)
                self.last_result = self._future.result()
                p = self.last_result
                self._future = None
                self._running_session = None
                if p.off_results:
                    off = "OUTPUT OFF confirmed" if p.off_verified else "OUTPUT OFF NOT VERIFIED — check physical output"
                else:
                    off = "No sequence output operation confirmed"
                self.state.setText(p.phase.value)
                self.detail.setText(f"{off}" + (f" · {p.error}" if p.error else ""))
                self.notify(f"{self._run_name} · {p.phase.value} · {p.completed_cycles} cycles · {off}",
                            p.phase in (Phase.FAILED, Phase.REJECTED))
                self.refresh_devices()
        elif self.isVisible():
            self.refresh_devices()
        self._update_controls()
        if self.active and self.state.text() == "STOPPING":
            self.stop.setEnabled(False)

    def apply_theme(self):
        self.run.setIcon(action_icon("run"))
        self.stop.setIcon(action_icon("stop"))
        self.preview.update()
        self.custom.preview.update()

    def stop_and_wait(self):
        """Only for after the Qt event loop exits; never use on a live GUI."""
        if self._future is not None:
            self._engine.request_stop()
            self.last_result = self._future.result()
        return self.last_result

    def closeEvent(self, event):
        if self.active:
            self.request_stop()
            event.ignore()
        else:
            super().closeEvent(event)

    def reject(self):
        # Escape must not silently hide an active profile.
        if self.active:
            self.request_stop()
        else:
            super().reject()
