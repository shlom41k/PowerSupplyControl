"""Qt presentation layer. The DeviceManager remains the only serial I/O owner."""
from concurrent.futures import Future
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from math import isfinite

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtWidgets import (
    QBoxLayout, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout,
    QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMainWindow, QMessageBox, QProgressBar, QPushButton, QScrollArea, QSizePolicy,
    QStackedWidget, QVBoxLayout, QWidget,
)

from ..drivers.base import OutputRange, RegulationMode
from ..sessions import DeviceManager, SessionSnapshot, SessionStatus, canonical_port
from ..transport.serial_transport import SerialSettings, list_ports
from .plot import GraphPanel, ArchiveDialog
from .theme import set_property
from .widgets import (CONFIG_ROLE, DEVICE_ROLE, ConfigurationCombo, DeviceCardDelegate,
                      ElidedLabel, PowerButton)


def label(text="", name=None, wrap=False):
    result = QLabel(text)
    result.setTextFormat(Qt.TextFormat.PlainText)
    if name:
        result.setObjectName(name)
    result.setWordWrap(wrap)
    return result


def button(text, callback=None, name=None):
    result = QPushButton(text)
    if name:
        result.setObjectName(name)
    if callback:
        result.clicked.connect(callback)
    return result


def card():
    frame = QFrame()
    frame.setObjectName("card")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(12, 10, 12, 10)
    layout.setSpacing(7)
    return frame, layout


def fmt(number):
    return f"{number:.9g}"


def measured(number):
    value = f"{number:.3f}"
    return "0.000" if value == "-0.000" else value


@dataclass(slots=True)
class Pending:
    session: object
    future: Future
    action: str
    reset_fields: bool = False


class SettingsDialog(QDialog):
    def __init__(self, settings: SerialSettings, animate: bool, parent):
        super().__init__(parent)
        self.setWindowTitle("Connection settings")
        self.resize(690, 245)
        self.setMinimumWidth(650)
        form = QFormLayout(self)
        form.addRow(label("Settings apply to new connections only.", "muted", True))
        self.baud = QComboBox()
        self.baud.addItems(["300", "600", "1200", "2400", "4800", "9600"])
        self.baud.setCurrentText(str(settings.baudrate))
        self.parity = QComboBox()
        for text, value in (("8N2", "N"), ("7E2", "E"), ("7O2", "O")):
            self.parity.addItem(text, value)
        self.parity.setCurrentIndex(self.parity.findData(settings.parity))
        self.timeout = QDoubleSpinBox()
        self.timeout.setRange(0.1, 30.0)
        self.timeout.setDecimals(1)
        self.timeout.setSuffix(" s")
        self.timeout.setValue(settings.timeout)
        self.dtr = QCheckBox("DTR/DSR flow control")
        self.dtr.setChecked(settings.dsrdtr)
        self.animate = QCheckBox("Show READING / LOADING on instrument display")
        self.animate.setChecked(animate)
        form.addRow("Baud rate", self.baud)
        form.addRow("Framing", self.parity)
        form.addRow("Response timeout", self.timeout)
        form.addRow(self.dtr)
        actions = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        actions.accepted.connect(self.accept)
        actions.rejected.connect(self.reject)
        footer = QHBoxLayout()
        footer.setSpacing(12)
        footer.addWidget(self.animate, alignment=Qt.AlignmentFlag.AlignVCenter)
        footer.addStretch()
        footer.addWidget(actions, alignment=Qt.AlignmentFlag.AlignVCenter)
        form.addRow(footer)

    def values(self):
        parity = self.parity.currentData()
        return SerialSettings("PLACEHOLDER", baudrate=int(self.baud.currentText()),
                              bytesize=8 if parity == "N" else 7, parity=parity,
                              timeout=self.timeout.value(), write_timeout=self.timeout.value(),
                              dsrdtr=self.dtr.isChecked()), self.animate.isChecked()


class ConnectionCard(QFrame):
    def __init__(self, port, cancel):
        super().__init__()
        self.setObjectName("card")
        self.port = port
        box = QVBoxLayout(self)
        box.setContentsMargins(10, 9, 10, 9)
        box.setSpacing(5)
        self.title = label(port, "section")
        self.detail = label("", "muted", True)
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setTextVisible(True)
        self.cancel = button("Cancel connection", lambda: cancel(port))
        box.addWidget(self.title)
        box.addWidget(self.detail)
        box.addWidget(self.bar)
        box.addWidget(self.cancel)

    def render(self, s):
        model = f" · {s.identity.model}" if s.identity else ""
        self.title.setText(s.port + model)
        name = "error" if s.status == SessionStatus.ERROR else "muted"
        if self.detail.objectName() != name:
            self.detail.setObjectName(name)
            self.detail.style().unpolish(self.detail)
            self.detail.style().polish(self.detail)
        if s.status == SessionStatus.ERROR:
            self.detail.setText(f"ERROR\n{s.error or 'Connection failed'}\nCheck the real output and control mode.")
            self.bar.hide()
            self.cancel.hide()
        elif s.status == SessionStatus.DISCONNECTING:
            self.detail.setText("Disconnecting · waiting for current operation")
            self.bar.hide()
            self.cancel.hide()
        else:
            progress = s.progress
            self.detail.setText(
                f"{progress.text}  ·  {progress.description}" if progress
                else (s.operation or "Connecting")
            )
            self.bar.show()
            if progress:
                self.bar.setRange(0, 100)
                self.bar.setValue(progress.percent)
            else:
                self.bar.setRange(0, 0)
            self.cancel.show()


class MainWindow(QMainWindow):
    """An asynchronous GUI; all Qt widget changes happen on the main thread."""

    MAX_AGE_SECONDS = 10.0

    def __init__(self, manager: DeviceManager | None = None, port_provider=list_ports,
                 *, demo=False, parent=None):
        super().__init__(parent)
        self.manager = manager or DeviceManager()
        self.port_provider = port_provider
        self.demo = demo
        self.settings = SerialSettings("PLACEHOLDER")
        self.animate = True
        self._port_cache = ()
        self._port_error = None
        self._device_ports = ()
        self._selected = None
        self._selected_session = None
        self._draft_dirty = False
        self._memory_key = None
        self._archives = {}
        self._archive_dialog = None
        self._pending = {}
        self._tasks = {}
        self._snapshots = {}
        self._last_status = {}
        self._dismissed_errors = {}
        self._unloaded_sessions = set()
        self._closing = False
        self._shutdown_complete = False
        self._build()
        self.refresh_ports()
        self.timer = QTimer(self)
        self.timer.setInterval(75)
        self.timer.timeout.connect(self.tick)
        self.timer.start()
        self.port_timer = QTimer(self)
        self.port_timer.setInterval(2500)
        self.port_timer.timeout.connect(self.refresh_ports)
        self.port_timer.start()
        self.tick()

    def _build(self):
        self.setWindowTitle("PowerSupplyControl" + (" — DEMO" if self.demo else ""))
        self.resize(1220, 890)
        self.setMinimumSize(910, 600)
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        overall = QVBoxLayout(root)
        overall.setContentsMargins(0, 0, 0, 0)
        overall.setSpacing(0)
        toolbar = QFrame()
        toolbar.setObjectName("toolbar")
        top = QVBoxLayout(toolbar)
        top.setContentsMargins(18, 12, 18, 11)
        top.setSpacing(9)
        title_row = QHBoxLayout()
        title_row.addWidget(label("Power Supply Control", "appTitle"))
        if self.demo:
            title_row.addWidget(label("DEMO · simulated instruments only", "warning"))
        title_row.addStretch()
        self.auto_refresh = QCheckBox("Auto-refresh on connect")
        self.auto_refresh.setChecked(True)
        self.auto_refresh.setToolTip("Enabled by default. Before each Connect, verify that the selected instrument "
                                     "has NO load or external relay/trigger wiring. Recall may briefly energize its output. "
                                     "After successful scan: 0 V, output OFF. Uncheck to connect without recalls.")
        title_row.addWidget(self.auto_refresh)
        title_row.addSpacing(12)
        self.connection_count = label("0 devices connected", "muted")
        title_row.addWidget(self.connection_count)
        top.addLayout(title_row)
        actions = QHBoxLayout()
        actions.addWidget(label("COM port", "muted"))
        self.ports = QComboBox()
        self.ports.setObjectName("portSelector")
        self.ports.setMinimumWidth(180)
        self.ports.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.ports.setMinimumContentsLength(16)
        self.ports.currentIndexChanged.connect(self._update_connect_button)
        self.connect_button = button("Connect", self.connect_selected, "primary")
        self.connect_button.setToolTip("Connect to the selected instrument and switch it to REMOTE.")
        self.refresh_button = button("Refresh", self.refresh_ports)
        self.disconnect_button = button("Disconnect", self.disconnect_selected)
        self.settings_button = button("Settings", self.open_settings)
        actions.addWidget(self.ports, 1)
        actions.addWidget(self.refresh_button)
        actions.addWidget(self.settings_button)
        actions.addSpacing(18)
        actions.addWidget(self.connect_button)
        actions.addWidget(self.disconnect_button)
        actions.addSpacing(10)
        self.auto_refresh_warning = label(
            "Disconnect load & control wiring.\nRecall may energize output.",
            "warning", True)
        self.auto_refresh_warning.setMinimumWidth(205)
        self.auto_refresh_warning.setMaximumWidth(310)
        actions.addWidget(self.auto_refresh_warning, 1)
        self.auto_refresh.toggled.connect(self.auto_refresh_warning.setVisible)
        top.addLayout(actions)
        overall.addWidget(toolbar)

        middle = QHBoxLayout()
        middle.setSpacing(0)
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(265)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(12, 14, 12, 12)
        side.setSpacing(8)
        side.addWidget(label("DEVICES", "muted"))
        self.devices = QListWidget()
        self.devices.setObjectName("devicesList")
        self.devices.setItemDelegate(DeviceCardDelegate(self.devices))
        self.devices.setMouseTracking(True)
        self.devices.setFixedHeight(82)
        self.devices.currentItemChanged.connect(self._selection_changed)
        side.addWidget(self.devices)
        self.empty_devices = label("Connect an instrument using the COM port above.", "muted", True)
        side.addWidget(self.empty_devices)
        self.archives_button = button("Offline recordings", self.open_archives)
        self.archives_button.setToolTip("Review and export graph recordings from disconnected devices.")
        self.archives_button.hide()
        side.addWidget(self.archives_button)
        self.tasks_label = label("CONNECTION STATUS", "muted")
        task_heading = QHBoxLayout()
        task_heading.addWidget(self.tasks_label)
        task_heading.addStretch()
        self.clear_errors = button("Clear", self.clear_connection_errors)
        self.clear_errors.setToolTip("Dismiss completed connection errors; active connections are not affected.")
        task_heading.addWidget(self.clear_errors)
        side.addLayout(task_heading)
        task_scroll = QScrollArea()
        task_scroll.setWidgetResizable(True)
        task_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        task_scroll.setMinimumHeight(80)
        task_body = QWidget()
        task_body.setObjectName("taskBody")
        self.task_layout = QVBoxLayout(task_body)
        self.task_layout.setContentsMargins(0, 0, 0, 0)
        self.task_layout.setSpacing(7)
        self.task_layout.addStretch()
        task_scroll.setWidget(task_body)
        self.task_scroll = task_scroll
        side.addWidget(task_scroll, 1)
        side.addWidget(label("Disconnect returns the instrument to LOCAL. It does not turn off its output.", "muted", True))
        middle.addWidget(sidebar)

        self.stack = QStackedWidget()
        empty = QWidget()
        empty_layout = QVBoxLayout(empty)
        empty_layout.setContentsMargins(36, 25, 36, 25)
        empty_layout.addStretch()
        empty_title = label("No connected devices", "deviceTitle")
        empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_hint = label("Select an available COM port and click Connect.", "muted", True)
        empty_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(empty_title)
        empty_layout.addWidget(empty_hint)
        empty_layout.addStretch()
        self.stack.addWidget(empty)
        panel_scroll = QScrollArea()
        panel_scroll.setWidgetResizable(True)
        panel_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        panel = QWidget()
        self.detail_layout = QVBoxLayout(panel)
        self.detail_layout.setContentsMargins(16, 15, 16, 16)
        self.detail_layout.setSpacing(10)
        self._build_detail()
        panel_scroll.setWidget(panel)
        self.stack.addWidget(panel_scroll)
        middle.addWidget(self.stack, 1)
        overall.addLayout(middle, 1)
        self.notice = label("Select a COM port to connect. No instruments are probed automatically.", "muted", True)
        self.notice.setMinimumHeight(30)
        self.notice.setContentsMargins(14, 5, 14, 5)
        overall.addWidget(self.notice)

    def _build_detail(self):
        body = self.detail_layout
        header = QHBoxLayout()
        header.setSpacing(8)
        self.model_label = label("", "deviceTitle")
        self.metadata = ElidedLabel()
        header.addWidget(self.model_label, 0, Qt.AlignmentFlag.AlignVCenter)
        header.addSpacing(8)  # 8 px layout spacing + 8 px = at least 16 px.
        header.addWidget(self.metadata, 1, Qt.AlignmentFlag.AlignVCenter)
        self.hello = button("Say Hello", self.say_hello)
        self.beep = button("Say BEEP", self.say_beep)
        header.addWidget(self.hello, 0, Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self.beep, 0, Qt.AlignmentFlag.AlignVCenter)
        self.output_badge = label("OUTPUT —", "statusPill")
        header.addWidget(self.output_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        body.addLayout(header)
        self.faults = label("", "warning", True)
        self.faults.hide()
        body.addWidget(self.faults)

        controls = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.controls_layout = controls
        controls.setSpacing(9)
        output, out = card()
        out.addWidget(label("Output settings", "section"))
        out_row = QHBoxLayout()
        out_row.setSpacing(9)
        left = QVBoxLayout()
        left.setSpacing(7)
        range_row = QHBoxLayout()
        range_row.addWidget(label("Range", "muted"))
        self.low = button("LOW", lambda: self.change_range(OutputRange.LOW))
        self.high = button("HIGH", lambda: self.change_range(OutputRange.HIGH))
        range_row.addWidget(self.low)
        range_row.addWidget(self.high)
        self.limits = label("—", "muted")
        range_row.addWidget(self.limits)
        range_row.addStretch()
        left.addLayout(range_row)
        fields = QGridLayout()
        fields.setHorizontalSpacing(8)
        fields.setVerticalSpacing(4)
        fields.addWidget(label("Voltage, V", "muted"), 0, 0)
        fields.addWidget(label("Current limit, A", "muted"), 0, 1)
        self.voltage = QLineEdit()
        self.voltage.setObjectName("voltageInput")
        self.voltage.setMaxLength(20)
        self.voltage.setFixedWidth(128)
        self.current = QLineEdit()
        self.current.setObjectName("currentInput")
        self.current.setMaxLength(20)
        self.current.setFixedWidth(143)
        for edit in (self.voltage, self.current):
            edit.textEdited.connect(self._mark_dirty)
        fields.addWidget(self.voltage, 1, 0)
        fields.addWidget(self.current, 1, 1)
        self.apply = button("Set", self.apply_setpoints, "primary")
        self.apply.setToolTip("Write and verify the displayed setpoints, even if they have not changed.")
        self.apply.setFixedWidth(100)
        fields.addWidget(self.apply, 1, 2)
        fields.setColumnStretch(3, 1)
        left.addLayout(fields)
        self.applied = label("Applied: —", "muted", True)
        left.addWidget(self.applied)
        out_row.addLayout(left, 1)
        self._displayed_output_action = None
        self.power_button = PowerButton(self.toggle_output)
        self.power_button.setToolTip("Enable or disable the selected output after verified state. Not an emergency stop.")
        out_row.addWidget(self.power_button, 0, Qt.AlignmentFlag.AlignVCenter)
        out.addLayout(out_row)
        controls.addWidget(output, 3)

        memory, mem = card()
        mem.addWidget(label("Saved configurations", "section"))
        self.memory_slot = ConfigurationCombo()
        self.memory_slot.setObjectName("memorySlot")
        self.memory_slot.currentIndexChanged.connect(self._update_controls)
        mem.addWidget(self.memory_slot)
        self.memory_hint = label("Last observed values only · Unknown until saved or read.", "muted", True)
        mem.addWidget(self.memory_hint)
        mem_actions = QHBoxLayout()
        mem_actions.setSpacing(6)
        self.save = button("Save", self.save_slot)
        self.recall = button("Recall", self.recall_slot)
        self.read_memory = button("Refresh configurations", self.refresh_memory)
        self.save.setFixedWidth(60)
        self.recall.setFixedWidth(68)
        mem_actions.addWidget(self.save)
        mem_actions.addWidget(self.recall)
        mem_actions.addSpacing(12)
        mem_actions.addStretch()
        mem_actions.addWidget(self.read_memory)
        mem.addLayout(mem_actions)
        self.unloaded = QCheckBox("Load and relay/trigger wiring disconnected")
        self.unloaded.setToolTip("Required for recalls. Uncheck before connecting a load or external wiring.")
        self.unloaded.toggled.connect(self._unloaded_changed)
        mem.addWidget(self.unloaded)
        self.memory_note = label("Recall can briefly energize the output.", "warning", True)
        mem.addWidget(self.memory_note)
        mem.addStretch()
        controls.addWidget(memory, 2)
        body.addLayout(controls)

        grid = QGridLayout()
        grid.setSpacing(9)
        self.metrics = {}
        for i, (key, title, kind) in enumerate((
            ("voltage", "MEASURED VOLTAGE", "voltage"), ("current", "MEASURED CURRENT", "current"),
            ("power", "CALCULATED POWER", "power"), ("mode", "REGULATION MODE", "mode"),
        )):
            frame, layout = card()
            layout.addWidget(label(title, "metricLabel", True))
            value = label("—", "metricValue")
            value.setProperty("kind", kind)
            value.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            layout.addWidget(value)
            frame.setMinimumHeight(78)
            grid.addWidget(frame, 0, i)
            grid.setColumnStretch(i, 1)
            self.metrics[key] = value
        body.addLayout(grid)
        operation, op = card()
        self.op_label = label("", "muted")
        self.op_progress = QProgressBar()
        self.op_progress.setRange(0, 100)
        op.addWidget(self.op_label)
        op.addWidget(self.op_progress)
        self.operation_card = operation
        operation.hide()
        body.addWidget(operation)

        plot_card, plots = card()
        plot_header = QHBoxLayout()
        plot_header.addWidget(label("Graphs", "section"))
        plot_header.addStretch()
        plot_header.addWidget(label("PC local time", "muted"))
        plots.addLayout(plot_header)
        self.plot = GraphPanel(notify=self._notify)
        plots.addWidget(self.plot, 1)
        self.sample_status = label("Waiting for live measurements", "muted")
        plots.addWidget(self.sample_status)
        body.addWidget(plot_card, 1)

    def _notify(self, text, error=False):
        self.notice.setText(text)
        self.notice.setObjectName("error" if error else "muted")
        self.notice.style().unpolish(self.notice)
        self.notice.style().polish(self.notice)

    def refresh_ports(self):
        if self._closing:
            return
        try:
            ports = tuple((canonical_port(p), d) for p, d in self.port_provider())
            self._port_error = None
        except Exception as exc:
            ports = ()
            if self._port_error != str(exc):
                self._notify(f"Cannot enumerate serial ports: {exc}", True)
            self._port_error = str(exc)
        current = self.ports.currentData()
        self._port_cache = ports
        self._populate_ports(current)

    def _populate_ports(self, current=None):
        if current is None:
            current = self.ports.currentData()
        owned = {
            s.port for s in self.manager.snapshots()
            if self.manager.get(s.port).alive
        }
        available = [(p, d) for p, d in dict(self._port_cache).items() if p not in owned]
        existing = [(self.ports.itemData(i), self.ports.itemText(i)) for i in range(self.ports.count())]
        target = [(p, f"{p} — {d}") for p, d in available] or [(None, "No available COM ports")]
        if existing != target:
            self.ports.blockSignals(True)
            self.ports.clear()
            for port, text in target:
                self.ports.addItem(text, port)
            if current is not None:
                index = self.ports.findData(current)
                if index >= 0:
                    self.ports.setCurrentIndex(index)
            self.ports.blockSignals(False)
        self._update_connect_button()

    def _update_connect_button(self, *_):
        self.connect_button.setEnabled(not self._closing and self.ports.currentData() is not None)

    def connect_selected(self):
        port = self.ports.currentData()
        if self._closing or not port:
            return
        try:
            # Each explicit Connect uses the current visible auto-refresh preference.
            # Do not reset it after connecting one instrument.
            authorized = self.auto_refresh.isChecked()
            self._dismissed_errors.pop(port, None)
            session = self.manager.connect(replace(self.settings, port=port), allow_remote=True,
                                           display=self.animate, refresh_on_connect=authorized)
            if authorized:
                self._unloaded_sessions.add(session)
            self._notify(f"{port}: connecting at {session.settings.baudrate} baud.")
            self.tick()
        except Exception as exc:
            self._notify(f"{port}: {exc}", True)

    def disconnect_port(self, port):
        try:
            self.manager.disconnect(port)
            self._notify(f"{port}: disconnect requested; output is not automatically disabled.")
            self.tick()
        except Exception as exc:
            self._notify(f"{port}: {exc}", True)

    def disconnect_selected(self):
        session = self._session()
        if session is None:
            return
        s = session.snapshot
        recording_running, count, _ = session.recording.status()
        extra = "\nGraph capture stops; captured data remains in Offline recordings." if recording_running or count else ""
        if self._confirm("Disconnect",
                         f"Disconnect {s.port}?\nThe output is not automatically disabled.{extra}"):
            if self.manager.get(s.port) is session:
                self.disconnect_port(s.port)
            else:
                self._notify(f"{s.port}: session changed; disconnect cancelled.", True)

    def open_settings(self):
        dialog = SettingsDialog(self.settings, self.animate, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.settings, self.animate = dialog.values()
            self._notify("Connection settings updated for new connections only.")

    def _session(self):
        return self._selected_session

    def _selection_changed(self, *_):
        item = self.devices.currentItem()
        port = item.data(Qt.ItemDataRole.UserRole) if item else None
        selected_session = self.manager.get(port) if port else None
        if port != self._selected or selected_session is not self._selected_session:
            self._selected = port
            self._selected_session = selected_session
            self._draft_dirty = False
            self._memory_key = None
            self.unloaded.blockSignals(True)
            self.unloaded.setChecked(selected_session in self._unloaded_sessions)
            self.unloaded.blockSignals(False)
            self._render_selected()

    def _reconcile_devices(self, snapshots):
        ready = tuple(s.port for s in snapshots if s.status == SessionStatus.READY)
        if ready != self._device_ports:
            previous = self._selected
            self.devices.blockSignals(True)
            self.devices.clear()
            for port in ready:
                item = QListWidgetItem()
                item.setData(Qt.ItemDataRole.UserRole, port)
                item.setSizeHint(QSize(0, 83))
                self.devices.addItem(item)
            self._device_ports = ready
            self.devices.setFixedHeight(min(310, max(82, 86 * len(ready))))
            if ready:
                self.devices.setCurrentRow(ready.index(previous) if previous in ready else 0)
            self.devices.blockSignals(False)
            self._selection_changed()
        for row, port in enumerate(ready):
            s = self._snapshots[port]
            if s.operation:
                status, kind = s.operation, "busy"
            elif not self._usable(s):
                status, kind = "Output unknown", "unknown"
            else:
                status, kind = ("Output ON", "on") if s.state.output_enabled else ("Output OFF", "off")
            model = s.identity.model if s.identity else "Unknown"
            item = self.devices.item(row)
            data = (model, port, status, kind)
            if item.data(DEVICE_ROLE) != data:
                item.setData(DEVICE_ROLE, data)
                item.setText(f"{model}\n{port} · RS-232\n{status}")
                item.setToolTip(f"{model} · {port} · {status}")
        self.empty_devices.setVisible(not ready)
        self.connection_count.setText(f"{len(ready)} device{'s' if len(ready) != 1 else ''} connected")

    def _unloaded_changed(self, checked):
        session = self._session()
        if session is not None:
            if checked:
                self._unloaded_sessions.add(session)
            else:
                self._unloaded_sessions.discard(session)
        self._update_controls()

    def clear_connection_errors(self):
        for s in self.manager.snapshots():
            if s.status == SessionStatus.ERROR:
                self._dismissed_errors[s.port] = self.manager.get(s.port)
        self._notify("Completed connection errors cleared.")
        self.tick()

    def _reconcile_tasks(self, snapshots):
        active = {s.port: s for s in snapshots if s.status in (
            SessionStatus.CONNECTING, SessionStatus.DISCONNECTING, SessionStatus.ERROR)
            and not (s.status == SessionStatus.ERROR
                     and self._dismissed_errors.get(s.port) is self.manager.get(s.port))}
        for port in list(self._tasks):
            if port not in active:
                widget = self._tasks.pop(port)
                self.task_layout.removeWidget(widget)
                widget.deleteLater()
        for port, snap in active.items():
            if port not in self._tasks:
                widget = ConnectionCard(port, self.disconnect_port)
                self._tasks[port] = widget
                self.task_layout.insertWidget(self.task_layout.count()-1, widget)
            self._tasks[port].render(snap)
        self.tasks_label.setVisible(bool(active))
        self.clear_errors.setVisible(bool(active))
        self.clear_errors.setEnabled(any(s.status == SessionStatus.ERROR for s in active.values()))
        # Keep the expanding area even when empty, so Devices stays at the top.
        self.task_scroll.setVisible(True)

    @staticmethod
    def _age(s):
        if s.state is None:
            return float("inf")
        return max(0.0, (datetime.now(timezone.utc) - s.state.timestamp_utc).total_seconds())

    def _usable(self, s):
        return s is not None and s.state_is_current and self._age(s) <= self.MAX_AGE_SECONDS

    def open_archives(self):
        entries = [value for session, value in self._archives.items() if session.recording.status()[1]]
        if not entries:
            self.archives_button.hide()
            return
        if self._archive_dialog is None:
            self._archive_dialog = ArchiveDialog(self, notify=self._notify)
        self._archive_dialog.set_entries(entries)
        self._archive_dialog.show()
        self._archive_dialog.raise_()
        self._archive_dialog.activateWindow()

    def _collect_futures(self):
        for port, pending in list(self._pending.items()):
            if not pending.future.done():
                continue
            self._pending.pop(port)
            try:
                pending.future.result()
            except Exception as exc:
                self._notify(f"{port} · {pending.action}: {exc}", True)
            else:
                if pending.reset_fields and self._session() is pending.session:
                    self._draft_dirty = False
                suffix = (
                    " (stored content cannot be independently read)" if pending.action == "Save"
                    else " · check instrument" if pending.action in ("Say Hello", "Say BEEP")
                    else " · 0 V setpoint / output OFF verified" if pending.action == "Refresh configurations"
                    else " · verified by readback"
                )
                self._notify(f"{port} · {pending.action} completed{suffix}.")

    def tick(self):
        snapshots = self.manager.snapshots()
        self._snapshots = {s.port: s for s in snapshots}
        for s in snapshots:
            session = self.manager.get(s.port)
            status_key = (session, s.status)
            if self._last_status.get(s.port) != status_key:
                self._last_status[s.port] = status_key
                if s.status in (SessionStatus.ERROR, SessionStatus.DISCONNECTED):
                    self._unloaded_sessions.discard(session)
                    if session.recording.status()[1]:
                        self._archives[session] = (session, s.identity.model if s.identity else "Unknown", s.port)
                if s.status == SessionStatus.READY:
                    if s.error:
                        self._notify(f"{s.port}: {s.error}", True)
                    else:
                        self._notify(f"{s.port} · {s.identity.model}: connected and initialized.")
                elif s.status == SessionStatus.ERROR:
                    self._notify(f"{s.port}: {s.error or 'Connection failed'} · Check the physical output.", True)
                elif s.status == SessionStatus.DISCONNECTED and not self._closing:
                    self._notify(f"{s.port}: disconnected. Output state is not monitored.")
        self._collect_futures()
        self.archives_button.setVisible(any(session.recording.status()[1] for session in self._archives))
        self._reconcile_devices(snapshots)
        self._selection_changed()
        self._reconcile_tasks(snapshots)
        self._populate_ports()
        self._render_selected()
        if self._closing and not any(self.manager.get(s.port).alive for s in snapshots):
            self._shutdown_complete = True
            self.close()

    def _mark_dirty(self, *_):
        self._draft_dirty = True
        self._apply_dirty_style()
        self._update_controls()

    def _apply_dirty_style(self):
        for edit in (self.voltage, self.current):
            set_property(edit, "dirty", self._draft_dirty)

    def _render_selected(self):
        session = self._session()
        if session is None or session.snapshot.status != SessionStatus.READY:
            self.stack.setCurrentIndex(0)
            self.disconnect_button.setEnabled(False)
            self.plot.bind(None)
            return
        s = session.snapshot
        self.stack.setCurrentIndex(1)
        self.disconnect_button.setEnabled(not self._closing)
        identity, settings = s.identity, session.settings
        self.model_label.setText(identity.model)
        self.metadata.setText(f"{identity.manufacturer} · {s.port} · {settings.baudrate} baud · "
                              f"{settings.bytesize}{settings.parity}{settings.stopbits} · FW {identity.firmware_version}")
        usable = self._usable(s)
        state = s.state
        if usable:
            if state.output_enabled and self.unloaded.isChecked():
                self.unloaded.setChecked(False)
            self.metrics["voltage"].setText(f"{measured(state.measured_voltage)} V")
            self.metrics["current"].setText(f"{measured(state.measured_current)} A")
            self.metrics["power"].setText(f"{measured(state.measured_power)} W")
            self.metrics["mode"].setText(state.regulation_mode.value)
            self.output_badge.setText("OUTPUT ON" if state.output_enabled else "OUTPUT OFF")
            set_property(self.output_badge, "state", "on" if state.output_enabled else "off")
            self.faults.setText("Faults: " + ", ".join(state.faults) if state.faults else "")
            self.faults.setVisible(bool(state.faults))
            self.applied.setText(f"Applied: {fmt(state.voltage_setpoint)} V  /  {fmt(state.current_limit)} A"
                                 + ("  ·  unsaved edits" if self._draft_dirty else ""))
            if not self._draft_dirty:
                self.voltage.setText(fmt(state.voltage_setpoint))
                self.current.setText(fmt(state.current_limit))
            low = state.output_range == OutputRange.LOW
            set_property(self.low, "active", low)
            set_property(self.high, "active", not low)
            vmax, imax = self._limits(s)
            self.limits.setText(f"≤ {vmax:g} V / {imax:g} A")
            self.sample_status.setText(
                f"Live sample #{s.samples} · PC time {state.timestamp_utc.astimezone().strftime('%H:%M:%S')} · age {self._age(s):.1f} s")
        else:
            for value in self.metrics.values():
                value.setText("—")
            self.output_badge.setText("BUSY" if s.operation else "OUTPUT UNKNOWN")
            set_property(self.output_badge, "state", "busy" if s.operation else "unknown")
            self.faults.hide()
            self.applied.setText("Waiting for verified state")
            self.limits.setText("—")
            set_property(self.low, "active", False)
            set_property(self.high, "active", False)
            if not self._draft_dirty:
                self.voltage.clear()
                self.current.clear()
            self.sample_status.setText("Current measurements unavailable; plot contains historical samples only.")
        self._apply_dirty_style()
        key = (s.port, s.memory, s.configurations)
        if key != self._memory_key:
            previous = self.memory_slot.currentData() if self._memory_key and self._memory_key[0] == s.port else None
            self.memory_slot.blockSignals(True)
            self.memory_slot.clear()
            observed = {record.number: record for record in s.configurations}
            for slot in s.memory:
                name = f"Slot {slot.number}"
                if slot.name_supported:
                    name += " · " + (slot.name or "Unnamed")
                record = observed.get(slot.number)
                values = (f"{fmt(record.voltage)} V / {fmt(record.current)} A"
                          if record else "Unknown")
                range_text = record.output_range.value if record else ""
                full = " · ".join(x for x in (name, values, range_text) if x)
                self.memory_slot.addItem(full, slot.number)
                i = self.memory_slot.count()-1
                self.memory_slot.setItemData(i, (name, values, range_text), CONFIG_ROLE)
                tooltip = (f"{full}\nLast {'saved' if record.source == 'save' else 'recalled'} values at "
                           f"{record.timestamp_utc.isoformat()} (not a live query of stored contents)."
                           if record else full+"\nStored values have not been read.")
                self.memory_slot.setItemData(i, tooltip, Qt.ItemDataRole.ToolTipRole)
            if previous is not None:
                index = self.memory_slot.findData(previous)
                if index >= 0:
                    self.memory_slot.setCurrentIndex(index)
            self.memory_slot.blockSignals(False)
            self._memory_key = key
        # Show a progress panel only for actual multi-step progress, never a
        # marquee for a quick output toggle, setpoint change or identification.
        self.operation_card.setVisible(s.operation is not None and s.progress is not None)
        if s.operation and s.progress is not None:
            progress = s.progress
            self.op_label.setText(f"{progress.text} · {progress.description}" if progress else s.operation)
            if progress:
                self.op_progress.setRange(0, 100)
                self.op_progress.setValue(progress.percent)
            else:
                self.op_progress.setRange(0, 0)
        self.plot.bind(session, model=s.identity.model, port=s.port)
        self._update_controls()

    @staticmethod
    def _limits(s):
        p = s.profile
        return (p.low_voltage, p.low_current) if s.state.output_range == OutputRange.LOW else (p.high_voltage, p.high_current)

    def _update_controls(self, *_):
        session = self._session()
        s = session.snapshot if session else None
        idle = (not self._closing and s is not None and s.status == SessionStatus.READY
                and s.operation is None and s.port not in self._pending)
        valid = idle and self._usable(s)
        off = valid and not s.state.output_enabled
        safe_condition = valid and not s.state.faults and s.state.regulation_mode != RegulationMode.UNKNOWN
        slot = self.memory_slot.currentData() is not None
        editable = valid and (off or safe_condition)
        for edit in (self.voltage, self.current):
            edit.setEnabled(bool(editable))
        self.apply.setEnabled(bool(editable))
        for b, r in ((self.low, OutputRange.LOW), (self.high, OutputRange.HIGH)):
            b.setEnabled(bool(off and not self._draft_dirty and s.state.output_range != r))
        self.hello.setEnabled(bool(idle))
        self.beep.setEnabled(bool(idle))
        if s is not None and s.operation:
            self._displayed_output_action = None
            text = "Switching…" if s.operation.startswith("Output ") else "Busy"
            self.power_button.update_appearance(text, "busy")
            self.power_button.setEnabled(False)
        elif valid and s.state.output_enabled:
            self._displayed_output_action = False
            self.power_button.update_appearance("Output OFF", "on")
            self.power_button.setEnabled(True)
        elif off:
            self._displayed_output_action = True
            self.power_button.update_appearance("Output ON", "off")
            self.power_button.setEnabled(bool(safe_condition and not self._draft_dirty))
        elif idle:
            # Preserve the earlier safe OFF-only behavior when a sample is stale.
            self._displayed_output_action = False
            self.power_button.update_appearance("Output OFF", "unknown")
            self.power_button.setEnabled(True)
        else:
            self._displayed_output_action = None
            self.power_button.update_appearance("Unavailable", "unknown")
            self.power_button.setEnabled(False)
        self.memory_slot.setEnabled(bool(idle))
        self.save.setEnabled(bool(off and safe_condition and slot and not self._draft_dirty))
        self.unloaded.setEnabled(bool(idle))
        authorized = session in self._unloaded_sessions
        self.recall.setEnabled(bool(authorized and off and slot and not self._draft_dirty))
        self.read_memory.setEnabled(bool(authorized and off and not self._draft_dirty and s.profile))

    def _require(self, *, off=False, clean=False, usable=True):
        session = self._session()
        if self._closing or session is None:
            raise ValueError("No active device selected.")
        s = session.snapshot
        if s.status != SessionStatus.READY or s.operation is not None or s.port in self._pending:
            raise ValueError("Selected device is not idle and READY.")
        if usable and not self._usable(s):
            raise ValueError("No recent verified state. Wait for monitoring.")
        if off and (s.state is None or s.state.output_enabled):
            raise ValueError("Output must be confirmed OFF.")
        if clean and self._draft_dirty:
            raise ValueError("Set edited setpoints or select the device again to discard edits.")
        return session, s

    def _submit(self, session, action, operation, *, reset_fields=False):
        try:
            if self._closing or self._session() is not session:
                raise ValueError("Selected session changed; command cancelled.")
            future = operation()
            self._pending[session.settings.port] = Pending(session, future, action, reset_fields)
            self._notify(f"{session.settings.port} · {action}: waiting for verification.")
            self._render_selected()
        except Exception as exc:
            self._notify(f"{session.settings.port} · {action}: {exc}", True)

    def apply_setpoints(self):
        try:
            session, s = self._require()
            voltage, current = float(self.voltage.text()), float(self.current.text())
            vmax, imax = self._limits(s)
            if not all(isfinite(x) for x in (voltage, current)) or not (0 <= voltage <= vmax and 0 <= current <= imax):
                raise ValueError(f"Use finite values from 0 to {vmax:g} V / {imax:g} A for this range.")
            self._submit(session, "Set setpoints",
                         lambda: session.set_setpoints(voltage=voltage, current=current,
                             allow_live=True, expected_output=s.state.output_enabled,
                             expected_range=s.state.output_range), reset_fields=True)
        except Exception as exc:
            self._notify(str(exc), True)

    def change_range(self, target):
        try:
            session, _ = self._require(off=True, clean=True)
            self._submit(session, f"Range {target.value}", lambda: session.set_range(target), reset_fields=True)
        except Exception as exc:
            self._notify(str(exc), True)

    def _confirmation_box(self, title, text):
        dialog = QMessageBox(self)
        dialog.setWindowTitle(title)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(text)
        dialog.setIcon(QMessageBox.Icon.Question)
        dialog.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        dialog.setDefaultButton(QMessageBox.StandardButton.No)
        if title == "Disconnect":
            for code in (QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No):
                dialog.button(code).setMinimumWidth(110)
        return dialog

    def _confirm(self, title, text):
        dialog = self._confirmation_box(title, text)
        result = dialog.exec()
        dialog.deleteLater()
        return result == QMessageBox.StandardButton.Yes

    def toggle_output(self):
        # Use the displayed action, never invert an unobserved or stale state.
        action = self._displayed_output_action
        if action is not None and self.power_button.isEnabled():
            self.change_output(action)

    def change_output(self, enabled):
        try:
            session, s = self._require(off=enabled, clean=enabled, usable=enabled)
            if enabled:
                state = s.state
                if state.faults or state.regulation_mode == RegulationMode.UNKNOWN:
                    raise ValueError("Enabling blocked by faults or unknown regulation condition.")
                # A deliberate enable ends the current unloaded-bench authorization.
                self.unloaded.setChecked(False)
                # The dedicated button click is the explicit enable request.
                self._submit(session, "Output ON", lambda: session.set_output(
                    True, confirm_output_on=True, expected_voltage=state.voltage_setpoint,
                    expected_current=state.current_limit, expected_range=state.output_range))
            else:
                self._submit(session, "Output OFF", lambda: session.set_output(False))
        except Exception as exc:
            self._notify(str(exc), True)

    def save_slot(self):
        try:
            session, s = self._require(off=True, clean=True)
            slot = self.memory_slot.currentData()
            if slot is None:
                raise ValueError("Select a memory slot.")
            if not self._confirm("Overwrite memory slot",
                f"{s.identity.model} ({s.port}) · Slot {slot}\n\n"
                f"Save the current instrument configuration and overwrite this slot?\n"
                f"Voltage: {fmt(s.state.voltage_setpoint)} V · Current limit: {fmt(s.state.current_limit)} A\n"
                "An unnamed slot may already contain valuable settings."):
                return
            again, latest = self._require(off=True, clean=True)
            if again is not session or self.memory_slot.currentData() != slot or (
                latest.state.output_range, latest.state.voltage_setpoint, latest.state.current_limit
            ) != (s.state.output_range, s.state.voltage_setpoint, s.state.current_limit):
                raise ValueError("Target or displayed settings changed; save cancelled.")
            self._submit(session, "Save", lambda: session.save_slot(slot, confirm_overwrite=True))
        except Exception as exc:
            self._notify(str(exc), True)

    def recall_slot(self):
        try:
            session, s = self._require(off=True, clean=True)
            slot = self.memory_slot.currentData()
            if slot is None:
                raise ValueError("Select a memory slot.")
            if session not in self._unloaded_sessions:
                raise ValueError("Confirm unloaded bench using the checkbox in Saved configurations.")
            self._submit(session, "Recall", lambda: session.recall_slots(
                (slot,), confirm_unloaded=True, display=self.animate), reset_fields=True)
        except Exception as exc:
            self._notify(str(exc), True)

    def refresh_memory(self):
        try:
            session, s = self._require(off=True, clean=True)
            if session not in self._unloaded_sessions:
                raise ValueError("Confirm unloaded bench using the checkbox in Saved configurations.")
            self._submit(session, "Refresh configurations", lambda: session.refresh_configurations(
                confirm_unloaded=True, display=self.animate), reset_fields=True)
        except Exception as exc:
            self._notify(str(exc), True)

    def say_hello(self):
        try:
            session, _ = self._require(usable=False)
            self._submit(session, "Say Hello", session.say_hello)
        except Exception as exc:
            self._notify(str(exc), True)

    def say_beep(self):
        try:
            session, _ = self._require(usable=False)
            self._submit(session, "Say BEEP", session.say_beep)
        except Exception as exc:
            self._notify(str(exc), True)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "controls_layout"):
            direction = (QBoxLayout.Direction.TopToBottom if self.width() < 1170
                         else QBoxLayout.Direction.LeftToRight)
            self.controls_layout.setDirection(direction)
            if hasattr(self, "metrics"):
                size = 21 if self.width() < 1050 else 26
                for value in self.metrics.values():
                    value.setStyleSheet(f"font-size: {size}px;")

    def _dispose_graphs(self):
        self.timer.stop()
        self.plot.dispose()
        if self._archive_dialog is not None:
            self._archive_dialog.panel.dispose()

    def closeEvent(self, event):
        if self._shutdown_complete:
            self._dispose_graphs()
            event.accept()
            return
        if self._closing:
            event.ignore()
            return
        active = any(self.manager.get(s.port).alive for s in self.manager.snapshots())
        sessions = {self.manager.get(s.port) for s in self.manager.snapshots()} | set(self._archives)
        recorded = any(session.recording.status()[1] for session in sessions)
        warning = "Disconnect all sessions and exit?\n\nInstrument outputs are NOT automatically turned off."
        if recorded:
            warning += "\n\nIn-memory graph recordings will be lost. Export CSV before exiting."
        if (active or recorded) and not self._confirm("Close PowerSupplyControl", warning):
            event.ignore()
            return
        self._closing = True
        if self._archive_dialog is not None:
            self._archive_dialog.close()
        self.port_timer.stop()
        self.manager.request_close()
        for widget in (self.ports, self.connect_button, self.refresh_button,
                       self.disconnect_button, self.settings_button, self.auto_refresh, self.devices):
            widget.setEnabled(False)
        self._update_controls()
        self._notify("Closing sessions. Waiting for active operations and serial port cleanup...")
        if active:
            event.ignore()
        else:
            self._shutdown_complete = True
            self._dispose_graphs()
            event.accept()
