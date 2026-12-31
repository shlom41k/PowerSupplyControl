"""Qt presentation layer. Independent workers own all instrument I/O."""
from concurrent.futures import Future
from dataclasses import asdict, dataclass, replace
from threading import Thread
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
import json
import sys

from PySide6.QtCore import QSize, Qt, QTimer, QSettings
from PySide6.QtWidgets import (
    QBoxLayout, QButtonGroup, QRadioButton, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout,
    QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QApplication, QMainWindow, QMessageBox, QProgressBar, QPushButton, QScrollArea, QSizePolicy,
    QStackedWidget, QVBoxLayout, QWidget, QToolButton, QSpinBox, QMenu, QInputDialog,
)

from .. import __version__
from ..drivers.base import OutputRange, RegulationMode
from ..device_names import DeviceNames, PresetNames, normalize_name, usable_serial, instrument_key, MAX_NAME_LENGTH
from ..protection import DPS150CCPolicy, DPS150CCPolicies, HardwareProtection, UNRPolicy, UNRPolicies
from ..sessions import (DeviceManager, SessionSnapshot, SessionStatus, SessionUnavailable, PollingMode,
                        FAST_DELAYS_MS, SLOW_DELAYS_MS, DPS150_DELAYS_MS, canonical_port)
from ..transport.base import ConnectionInterface
from ..transport.ethernet_transport import EthernetSettings
from ..transport.dps150_transport import DPS150Settings, DPS150Transport, discover_dps150_ports
from ..transport.dps150_simulator import DPS150SimulatedSerial
from ..transport.dps150_protocol import DPS150Protection, PROTECTION_FIELDS
from ..ethernet_probe import identify_ethernet, identify_demo_ethernet
from .demo_n5700 import DemoN5700Transport
from .generator_connections import GeneratorConnections, GENERATOR_INTERFACE
from .generator_demo import describe
from ..transport.serial_transport import SerialSettings, GeneratorSerialSettings, list_ports
from .plot import GraphPanel, ArchiveDialog
from .output_profiles import OutputProfilesDialog
from .power_sequencing import PowerSequencingDialog
from .theme import set_property, apply_theme, current_theme
from .widgets import (CONFIG_ROLE, DEVICE_ROLE, TRIP_ROLE, ALIAS_ROLE, CHANNEL_ID_ROLE, CHANNEL_DATA_ROLE, GROUP_HEADER_ROLE, INTERFACE_ROLE, ConfigurationCombo, DeviceCardDelegate,
                      ElidedLabel, MetricLabel, OutputIndicator, PowerButton, compact_button, action_icon)



def default_log_directory():
    """Sibling of the installed EXE; in source mode, the project root, not cwd."""
    root = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[3]
    return root / "logs"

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
    return compact_button(result)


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
    def __init__(self, settings: SerialSettings | GeneratorSerialSettings, animate: bool, parent, *,
                 poll_mode=PollingMode.SLOW, poll_interval=1.0):
        super().__init__(parent)
        self.generator = isinstance(settings, GeneratorSerialSettings)
        self._original_settings = settings
        self.setWindowTitle("Connection settings" + (f" — {settings.port}" if settings.port != "PLACEHOLDER" else ""))
        form = QFormLayout(self)
        form.addRow(label("Settings apply to new connections only.", "muted", True))
        self.baud = QComboBox()
        self.baud.addItems([str(v) for v in GeneratorSerialSettings.BAUD_RATES] if self.generator else
                           ["300", "600", "1200", "2400", "4800", "9600"])
        self.baud.setCurrentText(str(settings.baudrate))
        self.parity = QComboBox()
        for text, value in ((("8N1", "N"), ("7E1", "E"), ("7O1", "O")) if self.generator else
                            (("8N2", "N"), ("7E2", "E"), ("7O2", "O"))):
            self.parity.addItem(text, value)
        self.parity.setCurrentIndex(self.parity.findData(settings.parity))
        self.timeout = QDoubleSpinBox()
        self.timeout.setRange(0.1, 30.0)
        self.timeout.setDecimals(1)
        self.timeout.setSuffix(" s")
        self.timeout.setValue(settings.timeout)
        self.poll_mode = QComboBox()
        self.poll_mode.addItem("Slow", PollingMode.SLOW)
        self.poll_mode.addItem("Fast", PollingMode.FAST)
        self.poll_mode.setCurrentIndex(self.poll_mode.findData(poll_mode))
        self.poll_delay = QComboBox()
        self._fill_delays(round(poll_interval*1000), allow_custom=True)
        self.poll_mode.currentIndexChanged.connect(self._poll_mode_changed)
        if self.generator:
            self.poll_delay.clear()
            delays = sorted(set((100, 200, 250, 500, 1000, 2000, 5000, 10000, settings.polling_delay_ms)))
            for delay in delays:
                self.poll_delay.addItem(f"{delay} ms", delay)
            self.poll_delay.setCurrentIndex(self.poll_delay.findData(settings.polling_delay_ms))
        self.poll_delay.setToolTip("Wait after each completed acquisition or command. Actual sample period also includes serial I/O.")
        self.poll_mode.setToolTip("Slow: full state every cycle. Fast: U/I/output/condition every cycle, full state periodically. "
                                  "Commands always use full verification.")
        def delay_spin(value, maximum, tooltip):
            field = QSpinBox()
            field.setRange(0, maximum)
            field.setSuffix(" ms")
            field.setValue(value)
            field.setToolTip(tooltip)
            return field
        self.port_settle = delay_spin(settings.port_settle_ms, 5000,
            "Wait after opening the COM port before starting SCPI communication.")
        self.remote_settle = delay_spin(settings.remote_settle_ms, 5000,
            "Minimum wait after SYST:REM before the next ordinary SCPI transaction.")
        self.scpi_delay = delay_spin(settings.scpi_delay_ms, 1000,
            "Minimum idle gap after each completed SCPI transaction. "
            "Adds to the acquisition period and can slow software protection. "
            "An OUTPUT OFF write bypasses this gap, but cannot interrupt in-flight I/O.")
        self.dtr = QCheckBox("DTR/DSR flow control")
        self.dtr.setChecked(settings.dsrdtr)
        if self.generator:
            self.handshake = QComboBox()
            self.handshake.addItems(GeneratorSerialSettings.HANDSHAKES)
            self.handshake.setCurrentText(settings.handshake)
        self.animate = QCheckBox("Show READING / LOADING on instrument display")
        self.animate.setChecked(animate)
        def group(title):
            # Keep a common label/field column across all three sections.
            header = QHBoxLayout()
            header.setContentsMargins(0, 4, 0, 0)
            header.setSpacing(8)
            header.addWidget(label(title, "section"))
            divider = QFrame()
            divider.setObjectName("settingsDivider")
            divider.setFixedHeight(1)
            header.addWidget(divider, 1, Qt.AlignmentFlag.AlignVCenter)
            form.addRow(header)

        group("Connection")
        form.addRow("Baud rate", self.baud)
        form.addRow("Framing", self.parity)
        if self.generator:
            form.addRow("Handshake", self.handshake)
        else:
            form.addRow(self.dtr)
        form.addRow("Port settle delay", self.port_settle)
        form.addRow("Remote settle delay", self.remote_settle)

        group("SCPI communication")
        form.addRow("Response timeout", self.timeout)
        form.addRow("SCPI command delay", self.scpi_delay)

        group("State polling")
        if not self.generator:
            form.addRow("Polling mode", self.poll_mode)
        form.addRow("Polling delay", self.poll_delay)
        actions = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        actions.accepted.connect(self.accept)
        actions.rejected.connect(self.reject)
        footer = QHBoxLayout()
        footer.setSpacing(6)
        if not self.generator:
            footer.addWidget(self.animate, alignment=Qt.AlignmentFlag.AlignVCenter)
        footer.addStretch()
        footer.addWidget(actions, alignment=Qt.AlignmentFlag.AlignVCenter)
        form.addRow(footer)
        if self.generator:
            self.dtr.hide()
            self.poll_mode.hide()
            self.animate.hide()
            self.poll_delay.setToolTip("Prepared interval for state readback; does not control the calculated waveform preview.")
            self.remote_settle.setToolTip("Wait after successful identification before state readback.")
            self.scpi_delay.setToolTip("Minimum idle gap between completed SCPI transactions.")
        self.adjustSize()
        self.resize(max(450, self.minimumSizeHint().width()), self.sizeHint().height())

    def _fill_delays(self, selected_ms, *, allow_custom=False):
        available = list(FAST_DELAYS_MS if self.poll_mode.currentData() == PollingMode.FAST else SLOW_DELAYS_MS)
        if allow_custom and selected_ms not in available:
            available = sorted(set(available + [selected_ms]))
        self.poll_delay.clear()
        for delay in available:
            self.poll_delay.addItem(f"{delay} ms", delay)
        if selected_ms not in available:
            selected_ms = 250 if self.poll_mode.currentData() == PollingMode.FAST else 1000
        self.poll_delay.setCurrentIndex(self.poll_delay.findData(selected_ms))

    def _poll_mode_changed(self, *_):
        # Intentional defaults for each new mode; delay can then be customized.
        self._fill_delays(250 if self.poll_mode.currentData() == PollingMode.FAST else 1000)

    def values(self):
        parity = self.parity.currentData()
        if self.generator:
            return GeneratorSerialSettings(self._original_settings.port, baudrate=int(self.baud.currentText()),
                bytesize=8 if parity == "N" else 7, parity=parity,
                timeout=self.timeout.value(), write_timeout=self.timeout.value(),
                handshake=self.handshake.currentText(), port_settle_ms=self.port_settle.value(),
                remote_settle_ms=self.remote_settle.value(), scpi_delay_ms=self.scpi_delay.value(),
                polling_delay_ms=self.poll_delay.currentData())
        return (SerialSettings("PLACEHOLDER", baudrate=int(self.baud.currentText()),
                              bytesize=8 if parity == "N" else 7, parity=parity,
                              timeout=self.timeout.value(), write_timeout=self.timeout.value(),
                              dsrdtr=self.dtr.isChecked(),
                              port_settle_ms=self.port_settle.value(),
                              remote_settle_ms=self.remote_settle.value(),
                              scpi_delay_ms=self.scpi_delay.value()), self.animate.isChecked(),
                              PollingMode(self.poll_mode.currentData()), self.poll_delay.currentData()/1000)



class DPS150SettingsDialog(QDialog):
    """Full binary snapshot polling; no SCPI or partial-mode options."""
    def __init__(self, settings, poll_interval, parent):
        super().__init__(parent)
        self.setWindowTitle(f"USB connection settings — {settings.port}")
        form = QFormLayout(self)
        form.addRow(label("Settings apply to new connections only.", "muted", True))
        form.addRow(label("Connection", "section"))
        form.addRow("Interface", label("USB · 115200 baud · 8N1 · RTS/CTS"))
        self.timeout = QDoubleSpinBox()
        self.timeout.setRange(.1, 10.)
        self.timeout.setDecimals(1)
        self.timeout.setSuffix(" s")
        self.timeout.setValue(settings.response_timeout)
        self.timeout.setToolTip("Maximum wait for a full reply. A timeout ends the session; output OFF may not be verifiable.")
        form.addRow("Response timeout", self.timeout)
        form.addRow(label("Polling", "section"))
        self.poll_delay = QComboBox()
        for ms in DPS150_DELAYS_MS:
            self.poll_delay.addItem(f"{ms} ms", ms)
        self.poll_delay.setCurrentIndex(self.poll_delay.findData(round(poll_interval*1000)))
        self.poll_delay.setToolTip("Delay after a complete snapshot or command. Actual period includes USB I/O. "
                                   "Long delays reduce software protection and graph sampling responsiveness.")
        form.addRow("Polling delay", self.poll_delay)
        form.addRow(label("All samples include status, protection and memory. Software CC is sampled, not a hardware protection.", "muted", True))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)
        self._settings = settings
        self.setMinimumWidth(400)

    def values(self):
        return replace(self._settings, response_timeout=self.timeout.value()), self.poll_delay.currentData()/1000


class ConnectionCard(QFrame):
    def __init__(self, port, cancel):
        super().__init__()
        self.setObjectName("card")
        self.port = port
        box = QVBoxLayout(self)
        box.setContentsMargins(10, 9, 10, 9)
        box.setSpacing(5)
        # The TCP endpoint plus the identified model can exceed the sidebar
        # width. QScrollArea's hidden horizontal bar does not constrain a
        # child's minimum width, so let both labels shrink and wrap instead.
        self.title = label(port, "section", True)
        self.detail = label("", "muted", True)
        for field in (self.title, self.detail):
            field.setMinimumWidth(0)
            field.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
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


class AdaptiveTitleBar(QWidget):
    """Keep all toolbar actions visible without increasing the window's
    minimum width. Reflow the three button groups onto two rows if needed.
    """
    def __init__(self, title, tools, status, parent=None):
        super().__init__(parent)
        self.title, self.tools, self.status = title, tools, status
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setHorizontalSpacing(10)
        self.grid.setVerticalSpacing(5)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._wide = None
        self._reflow(False)

    def _reflow(self, wide):
        if wide == self._wide:
            return
        self._wide = wide
        for w in (self.title, self.tools, self.status):
            self.grid.removeWidget(w)
        self.grid.setColumnStretch(0, 0)
        self.grid.setColumnStretch(1, 1)
        self.grid.setColumnStretch(2, 0)
        self.grid.addWidget(self.title, 0, 0, alignment=Qt.AlignmentFlag.AlignLeft)
        if wide:
            self.grid.addWidget(self.tools, 0, 1, alignment=Qt.AlignmentFlag.AlignLeft)
            self.grid.addWidget(self.status, 0, 2, alignment=Qt.AlignmentFlag.AlignRight)
        else:
            self.grid.addWidget(self.status, 0, 1, 1, 2, Qt.AlignmentFlag.AlignRight)
            self.grid.addWidget(self.tools, 1, 0, 1, 3, Qt.AlignmentFlag.AlignLeft)
        self.updateGeometry()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        required = sum(w.sizeHint().width() for w in (self.title,self.tools,self.status)) + 20
        self._reflow(self.width() >= required)

    def minimumSizeHint(self):
        return QSize(0, super().minimumSizeHint().height())


class MainWindow(QMainWindow):
    """An asynchronous GUI; all Qt widget changes happen on the main thread."""

    MAX_AGE_SECONDS = 10.0
    DEFAULT_WIDTH = 980
    DEFAULT_HEIGHT = 700
    SUPPORTED_INTERFACES = frozenset({ConnectionInterface.RS232, ConnectionInterface.ETHERNET, ConnectionInterface.USB})

    def __init__(self, manager: DeviceManager | None = None, port_provider=list_ports,
                 *, demo=False, parent=None, theme_settings=None, log_directory=None,
                 ethernet_probe=None, experimental_n5700=False, usb_port_provider=None, generator_session_factory=None):
        super().__init__(parent)
        self.manager = manager or DeviceManager()
        self.port_provider = port_provider
        self.demo = demo
        self._generator_session_factory = generator_session_factory
        self._generator_enabled = not demo or generator_session_factory is not None
        self._generator_settings_by_port = {}
        self._selected_generator = None
        self.usb_port_provider = usb_port_provider or (
            (lambda: (("COM29", "Simulated DPS-150"),)) if demo else
            (lambda: tuple((p.port, p.description) for p in discover_dps150_ports())))
        self._usb_port_cache = ()
        self._usb_port_error = None
        self._ethernet_probe = ethernet_probe or (identify_demo_ethernet if demo else identify_ethernet)
        self._ethernet_future = None
        self._ethernet_endpoint = None
        self._ethernet_result_visible = False
        self.theme_settings = theme_settings
        # Separate simulator names from real bench instruments even if the
        # model and COM port happen to match.
        self._names_settings_key = "demo_device_names" if demo else "device_names"
        self.device_names = DeviceNames(
            theme_settings.value(self._names_settings_key, "", type=str)
            if theme_settings is not None else "")
        self._preset_names_settings_key = "demo_dps150_preset_names" if demo else "dps150_preset_names"
        self.preset_names = PresetNames(
            theme_settings.value(self._preset_names_settings_key, "", type=str)
            if theme_settings is not None else "")
        self._unr_settings_key = "demo_unr_policies" if demo else "unr_policies"
        self.unr_policies = UNRPolicies(
            theme_settings.value(self._unr_settings_key, "", type=str)
            if theme_settings is not None else "")
        self._dps150_cc_settings_key = "demo_dps150_cc_policies" if demo else "dps150_cc_policies"
        self.dps150_cc_policies = DPS150CCPolicies(
            theme_settings.value(self._dps150_cc_settings_key, "", type=str)
            if theme_settings is not None else "")
        self.log_directory = Path(log_directory).absolute() if log_directory is not None else default_log_directory()
        self._logging_requested = (theme_settings.value("log_to_file", True, type=bool)
                                   if theme_settings is not None else True)
        self._log_events_only = (theme_settings.value("events_only", True, type=bool)
                                 if theme_settings is not None else True)
        self.settings = SerialSettings("PLACEHOLDER")
        self._dps150_settings_by_port = {}
        self._dps150_settings_prefix = "demo_dps150_settings" if demo else "dps150_settings"
        self._serial_settings_by_port = {}
        self._serial_settings_prefix = "demo_serial_settings" if demo else "serial_settings"
        self.animate = True
        self.poll_mode = self.manager.poll_mode
        self.poll_interval = self.manager.poll_interval
        self._port_cache = ()
        self._port_error = None
        self._device_ports = ()
        self._device_rows = ()
        self._selected = None
        self._selected_channel = None
        self._selected_session = None
        self._draft_dirty = False
        self._protection_dirty = False
        self._dps150_displayed = None
        self._dps150_edit_base = None
        self._auto_threshold_preferences = {}
        self._cc_dirty = False
        self._last_trip = {}
        self._memory_key = None
        self._presentation_profile = None
        self._archives = {}
        self._sequence_archives = []
        self._archive_dialog = None
        self._profile_dialog = None
        self._sequence_dialog = None
        self._profile_close_pending = False
        self._pending = {}
        self._tasks = {}
        self._snapshots = {}
        self._last_status = {}
        self._dismissed_errors = {}
        self._unloaded_sessions = set()
        self._closing = False
        self._shutdown_complete = False
        self._last_log_status = None
        self._build()
        kwargs = ({"factory": generator_session_factory} if generator_session_factory is not None else {})
        self.generators = GeneratorConnections(self.manager, self.stack, self._notify, **kwargs)
        if self._logging_requested:
            self._start_daily_log()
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
        screen = self.screen().availableGeometry()
        self.resize(min(self.DEFAULT_WIDTH, screen.width()-20),
                    min(self.DEFAULT_HEIGHT, screen.height()-55))
        self.setMinimumSize(850, 560)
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
        title_group = QWidget()
        title_row = QHBoxLayout(title_group)
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.addWidget(label("Power Supply Control", "appTitle"))
        if self.demo:
            demo_label = label("DEMO", "warning")
            demo_label.setToolTip("Simulated instruments only")
            title_row.addWidget(demo_label)
        tool_group = QWidget()
        tools_row = QHBoxLayout(tool_group)
        tools_row.setContentsMargins(0, 0, 0, 0)
        self.archives_button = button("Offline recordings", self.open_archives)
        self.archives_button.setAccessibleDescription("Review disconnected recordings or open a measurement CSV.")
        tools_row.addWidget(self.archives_button)
        self.profiles_button = button("Output profiles", self.open_profiles)
        tools_row.addWidget(self.profiles_button)
        self.sequencing_button = button("Power Sequencing", self.open_sequencing)
        tools_row.addWidget(self.sequencing_button)
        status_group = QWidget()
        status_row = QHBoxLayout(status_group)
        status_row.setContentsMargins(0, 0, 0, 0)
        self.auto_refresh = QCheckBox("Auto-refresh on connect")
        self.auto_refresh.setChecked(True)
        self.auto_refresh.setToolTip("Enabled by default. Skipped when output is ON or protection is tripped. Before each Connect, verify that the selected instrument "
                                     "has NO load or external relay/trigger wiring (on ALL channels). Recall may briefly energize outputs. "
                                     "After successful scan: 0 V / 0.1 A on all channels, output OFF. Uncheck to connect without recalls.")
        status_row.addWidget(self.auto_refresh)
        self.auto_refresh_warning = label("⚠", "warning")
        self.auto_refresh_warning.setToolTip(self.auto_refresh.toolTip())
        status_row.addWidget(self.auto_refresh_warning)
        self.auto_refresh.toggled.connect(lambda checked: self.auto_refresh_warning.setVisible(
            checked and self.connection_interface == ConnectionInterface.RS232))
        status_row.addSpacing(12)
        self.connection_count = label("0 devices connected", "muted")
        status_row.addWidget(self.connection_count)
        self.title_bar = AdaptiveTitleBar(title_group, tool_group, status_group, toolbar)
        top.addWidget(self.title_bar)
        actions = QHBoxLayout()
        self.interface_selector = QComboBox()
        self.interface_selector.setObjectName("interfaceSelector")
        self.interface_selector.setAccessibleName("Connection interface")
        for interface in ConnectionInterface:
            self.interface_selector.addItem(interface.value, interface.value)
            idx = self.interface_selector.count() - 1
            item = self.interface_selector.model().item(idx)
            item.setEnabled(interface in self.SUPPORTED_INTERFACES)
        self.interface_selector.addItem("Generator", GENERATOR_INTERFACE)
        self.interface_selector.model().item(self.interface_selector.count()-1).setEnabled(self._generator_enabled)
        self.interface_selector.setItemData(self.interface_selector.count()-1,
            "Agilent 33250A · RS-232", Qt.ItemDataRole.ToolTipRole)
        self.interface_selector.setCurrentIndex(
            self.interface_selector.findData(ConnectionInterface.RS232.value))
        self.interface_selector.currentIndexChanged.connect(self._on_interface_changed)
        actions.addWidget(self.interface_selector)
        self.ports = QComboBox()
        self.ports.setAccessibleName("COM port")
        self.ports.setObjectName("portSelector")
        self.ports.setMinimumWidth(170)
        self.ports.setMaximumWidth(475)
        self.ports.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.ports.setMinimumContentsLength(16)
        self.ports.currentIndexChanged.connect(self._update_connect_button)
        self.ethernet_host = QLineEdit()
        self.ethernet_host.setPlaceholderText("Instrument IP address")
        self.ethernet_host.setAccessibleName("Instrument IP address")
        self.ethernet_host.setMinimumWidth(150)
        self.ethernet_host.setMaximumWidth(475)
        self.ethernet_host.setMaxLength(64)
        self._endpoint_settings_prefix = "demo_ethernet" if self.demo else "ethernet"
        if self.theme_settings is not None:
            self.ethernet_host.setText(self.theme_settings.value(
                self._endpoint_settings_prefix + "_host", "", type=str))
        self.ethernet_host.returnPressed.connect(self.connect_selected)
        self.ethernet_port = QSpinBox()
        self.ethernet_port.setRange(1, 65535)
        try:
            saved_port = (int(self.theme_settings.value(self._endpoint_settings_prefix + "_port", 5025))
                          if self.theme_settings is not None else 5025)
        except (TypeError, ValueError, OverflowError):
            saved_port = 5025
        self.ethernet_port.setValue(saved_port if 1 <= saved_port <= 65535 else 5025)
        self.ethernet_port.setPrefix("Port ")
        self.ethernet_port.setAccessibleName("SCPI TCP port")
        self.ethernet_port.setFixedWidth(108)
        self.ethernet_host.textChanged.connect(self._endpoint_changed)
        self.ethernet_port.valueChanged.connect(self._endpoint_changed)
        self.ethernet_host.hide()
        self.ethernet_port.hide()
        self.connect_button = button("Connect", self.connect_selected, "primary")
        self.ethernet_connect_button = button("Connect", self._connect_ethernet, "primary")
        self.ethernet_connect_button.hide()
        self.refresh_button = button("Refresh", self.refresh_ports)
        self.disconnect_button = button("Disconnect", self.disconnect_selected)
        self.settings_button = button("Settings", self.open_settings)
        actions.addWidget(self.ports, 1)
        actions.addWidget(self.ethernet_host, 1)
        actions.addWidget(self.ethernet_port)
        actions.addWidget(self.refresh_button)
        actions.addWidget(self.settings_button)
        actions.addSpacing(18)
        actions.addWidget(self.connect_button)
        actions.addWidget(self.ethernet_connect_button)
        actions.addWidget(self.disconnect_button)
        actions.addStretch()
        self.appearance = QWidget()
        appearance_row = QHBoxLayout(self.appearance)
        appearance_row.setContentsMargins(0, 0, 0, 0)
        appearance_row.setSpacing(7)
        appearance_row.addWidget(label("Theme", "muted"))
        self.theme_group = QButtonGroup(self.appearance)
        self.theme_buttons = {}
        for mode, title in (("light", "Light"), ("dark", "Dark")):
            radio = QRadioButton(title)
            self.theme_group.addButton(radio)
            self.theme_buttons[mode] = radio
            radio.setChecked(mode == current_theme())
            radio.toggled.connect(lambda checked, m=mode: self._change_theme(m) if checked else None)
            appearance_row.addWidget(radio)
        actions.addWidget(self.appearance)
        top.addLayout(actions)
        overall.addWidget(toolbar)

        middle = QHBoxLayout()
        middle.setSpacing(0)
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(230)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(8, 14, 8, 12)
        side.setSpacing(8)
        side.addWidget(label("DEVICES", "muted"))
        self.devices = QListWidget()
        self.devices.setObjectName("devicesList")
        self.devices.setItemDelegate(DeviceCardDelegate(self.devices))
        self.devices.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.devices.setMouseTracking(True)
        self.devices.setFixedHeight(82)
        self.devices.currentItemChanged.connect(self._user_device_selection)
        self.devices.itemClicked.connect(self._user_device_selection)
        self.devices.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.devices.customContextMenuRequested.connect(self._device_menu)
        side.addWidget(self.devices)
        self.empty_devices = label("Connect an instrument using the COM port above.", "muted", True)
        side.addWidget(self.empty_devices)
        self.tasks_label = label("CONNECTION STATUS", "muted")
        task_heading = QHBoxLayout()
        task_heading.addWidget(self.tasks_label)
        task_heading.addStretch()
        self.clear_errors = button("Clear", self.clear_connection_errors)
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
        self.ethernet_status = label("", "muted", True)
        self.ethernet_status.hide()
        self.task_layout.addWidget(self.ethernet_status)
        self.task_layout.addStretch()
        task_scroll.setWidget(task_body)
        self.task_scroll = task_scroll
        side.addWidget(task_scroll, 1)
        self.log_checkbox = QCheckBox("Log to file")
        self.log_checkbox.setChecked(self._logging_requested)
        self.log_checkbox.toggled.connect(self._toggle_log)
        self.events_only_checkbox = QCheckBox("Events only")
        self.events_only_checkbox.setChecked(self._log_events_only)
        self.events_only_checkbox.toggled.connect(self._toggle_events_only)
        log_options = QHBoxLayout()
        log_options.setSpacing(10)
        log_options.addWidget(self.log_checkbox)
        log_options.addWidget(self.events_only_checkbox)
        log_options.addStretch()
        side.addLayout(log_options)
        self.log_state = label("", "muted", True)
        self.log_state.hide()
        side.addWidget(self.log_state)
        side.addWidget(label("Disconnect returns the instrument to LOCAL. It does not turn off its output.", "muted", True))
        middle.addWidget(sidebar)

        self.stack = QStackedWidget()
        empty = QWidget()
        empty_layout = QVBoxLayout(empty)
        empty_layout.setContentsMargins(36, 25, 36, 25)
        empty_layout.addStretch()
        empty_title = label("No connected devices", "deviceTitle")
        empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_hint = empty_hint = label("Select a connection interface and available instrument, then click Connect.", "muted", True)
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
        self.detail_layout.setContentsMargins(10, 15, 10, 16)
        self.detail_layout.setSpacing(10)
        self._build_detail()
        panel_scroll.setWidget(panel)
        self.stack.addWidget(panel_scroll)
        middle.addWidget(self.stack, 1)
        overall.addLayout(middle, 1)
        self.notice = label("Select a COM port to connect. No instruments are probed automatically.", "muted", True)
        self.notice.setMinimumHeight(30)
        self.notice.setContentsMargins(14, 5, 0, 5)
        self.version_label = label(f"v{__version__}", "muted")
        self.version_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.version_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        self.version_label.setContentsMargins(0, 5, 14, 5)
        self.version_label.setToolTip("PowerSupplyControl version")
        # Keep the version visible independently of connection/status messages.
        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(12)
        footer.addWidget(self.notice, 1)
        footer.addWidget(self.version_label)
        overall.addLayout(footer)

    def _build_detail(self):
        body = self.detail_layout
        header = QHBoxLayout()
        header.setSpacing(6)
        self.model_label = label("", "deviceTitle")
        self.channel_label = label("", "muted")
        self.channel_label.hide()
        self.metadata = ElidedLabel()
        self.firmware_label = ElidedLabel()
        title_column = QVBoxLayout()
        title_column.setSpacing(0)
        title_column.addWidget(self.model_label)
        title_column.addWidget(self.channel_label)
        header.addLayout(title_column)
        divider = QFrame()
        divider.setObjectName("deviceDivider")
        divider.setFixedWidth(1)
        header.addWidget(divider)
        information = QVBoxLayout()
        information.setContentsMargins(2, 0, 0, 0)
        information.setSpacing(2)
        information.addWidget(self.metadata)
        information.addWidget(self.firmware_label)
        header.addLayout(information, 1)
        self.hello = button("Say Hello", self.say_hello)
        self.beep = button("Say BEEP", self.say_beep)
        self.read_error_button = button("Read error", self.read_error)
        self.read_error_button.setToolTip("Read and remove one entry from the instrument SCPI error queue (SYST:ERR?).")
        header.addWidget(self.hello, 0, Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self.beep, 0, Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self.read_error_button, 0, Qt.AlignmentFlag.AlignVCenter)
        # Keep the live USB readings in a separate, compact right-hand
        # column. Only the identity/firmware column receives stretch.
        self.dps150_readings = label("Input: —\nTemperature: —", "muted")
        self.dps150_readings.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.dps150_readings.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        self.dps150_readings.hide()
        header.addWidget(self.dps150_readings, 0, Qt.AlignmentFlag.AlignVCenter)
        self.output_badge = OutputIndicator()
        header.addWidget(self.output_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        body.addLayout(header)
        self.faults = label("", "warning", True)
        self.faults.hide()
        body.addWidget(self.faults)

        controls = QBoxLayout(QBoxLayout.Direction.TopToBottom)
        self.controls_layout = controls
        controls.setSpacing(5)
        output, out = card()
        self.output_card = output
        out.setContentsMargins(5, 10, 5, 10)
        out.setSpacing(5)
        out_row = QHBoxLayout()
        out_row.setSpacing(4)
        left = QVBoxLayout()
        left.setSpacing(7)
        heading = self.output_heading = QGridLayout()
        heading.setHorizontalSpacing(4)
        heading.setVerticalSpacing(4)
        heading.addWidget(label("Output settings", "section"), 0, 0)
        self.low = button("LOW", lambda: self.change_range(OutputRange.LOW))
        self.high = button("HIGH", lambda: self.change_range(OutputRange.HIGH))
        heading.addWidget(self.low, 0, 1)
        heading.addWidget(self.high, 0, 2)
        self.range_label = label("Range", "muted")
        heading.addWidget(self.range_label, 0, 3)
        self.applied = label("Applied: —", "muted", True)
        self.applied.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        heading.addWidget(self.applied, 1, 0)
        self.limits = label("—", "muted")
        self.limits.setAlignment(Qt.AlignmentFlag.AlignCenter)
        # Reserve the width of the longest supported range summary, even while busy.
        self.limits.setMinimumWidth(self.limits.fontMetrics().horizontalAdvance("≤ 60 V / 2.2 A") + 2)
        heading.addWidget(self.limits, 1, 1, 1, 2)
        heading.setColumnStretch(0, 1)
        left.addLayout(heading)
        fields = QGridLayout()
        fields.setHorizontalSpacing(4)
        fields.setVerticalSpacing(4)
        fields.addWidget(label("Voltage, V", "muted"), 0, 0)
        fields.addWidget(label("Current limit, A", "muted"), 0, 1)
        self.voltage = QLineEdit()
        self.voltage.setObjectName("voltageInput")
        self.voltage.setMaxLength(20)
        self.voltage.setFixedWidth(86)
        self.current = QLineEdit()
        self.current.setObjectName("currentInput")
        self.current.setMaxLength(20)
        self.current.setFixedWidth(86)
        for edit in (self.voltage, self.current):
            edit.textEdited.connect(self._mark_dirty)
        fields.addWidget(self.voltage, 1, 0)
        fields.addWidget(self.current, 1, 1)
        self.apply = button("Set", self.apply_setpoints, "primary")
        self.apply.setFixedWidth(52)
        fields.addWidget(self.apply, 1, 2)
        self.get = button("Get", self.get_setpoints, "primary")
        self.get.setFixedWidth(46)
        fields.addWidget(self.get, 1, 3)
        fields.setColumnStretch(4, 1)
        left.addLayout(fields)
        out_row.addLayout(left, 1)
        self._displayed_output_action = None
        self.power_button = PowerButton(self.toggle_output)
        out_row.addWidget(self.power_button, 0, Qt.AlignmentFlag.AlignVCenter)
        out.addLayout(out_row)
        controls.addWidget(output, 3)

        memory, mem = card()
        self.memory_card = memory
        mem.setContentsMargins(7, 10, 7, 10)
        mem.setSpacing(5)
        self.memory_title = label("Saved configurations", "section")
        memory_header = QHBoxLayout()
        memory_header.addWidget(self.memory_title)
        memory_header.addStretch()
        self.rename_memory = button("Rename", self.rename_preset)
        self.rename_memory.setToolTip("Give the selected DPS-150 memory group a name on this PC.")
        self.rename_memory.hide()
        memory_header.addWidget(self.rename_memory)
        mem.addLayout(memory_header)
        self.memory_slot = ConfigurationCombo()
        self.memory_slot.setObjectName("memorySlot")
        self.memory_slot.currentIndexChanged.connect(self._update_controls)
        mem.addWidget(self.memory_slot)
        mem_actions = QHBoxLayout()
        mem_actions.setSpacing(6)
        self.save = button("Save", self.save_slot)
        self.recall = button("Recall", self.recall_slot)
        self.read_memory = button("Refresh", self.refresh_memory)
        self._update_action_icons()
        mem_actions.addWidget(self.save)
        mem_actions.addWidget(self.recall)
        mem_actions.addSpacing(8)
        mem_actions.addStretch()
        mem_actions.addWidget(self.read_memory)
        mem.addLayout(mem_actions)
        self.unloaded = QCheckBox("Load && control wiring disconnected")
        self.unloaded.setStyleSheet("spacing: 5px;")
        warning = "Recall can briefly energize the output. Disconnect load and relay/trigger wiring before recalls or scanning memory."
        self.unloaded.setToolTip(warning + " Uncheck before connecting a load or external wiring.")
        self.unloaded.toggled.connect(self._unloaded_changed)
        unloaded_row = self.unloaded_row = QHBoxLayout()
        unloaded_row.setSpacing(2)
        unloaded_row.addWidget(self.unloaded)
        self.recall_warning = recall_warning = label("⚠", "warning")
        recall_warning.setToolTip(warning)
        unloaded_row.addWidget(recall_warning)
        unloaded_row.addStretch()
        mem.addLayout(unloaded_row)
        mem.addStretch()
        controls.addWidget(memory, 2)
        body.addLayout(controls)

        grid = QGridLayout()
        grid.setSpacing(5)
        self.metrics = {}
        for i, (key, title, kind) in enumerate((
            ("voltage", "MEASURED VOLTAGE", "voltage"), ("current", "MEASURED CURRENT", "current"),
            ("power", "CALCULATED POWER", "power"), ("mode", "REGULATION MODE", "mode"),
        )):
            frame, layout = card()
            layout.setContentsMargins(10, 5, 10, 5)
            layout.setSpacing(2)
            layout.addWidget(label(title, "metricLabel", True))
            value = MetricLabel("—")
            value.setProperty("kind", kind)
            layout.addWidget(value)
            frame.setMinimumHeight(56)
            grid.addWidget(frame, 0, i)
            grid.setColumnStretch(i, 5 if key == "mode" else 6)
            self.metrics[key] = value
        body.addLayout(grid)
        self._build_protection(body)
        self._build_dps150_protection(body)
        operation, op = card()
        self.op_label = label("", "muted")
        self.op_progress = QProgressBar()
        self.op_progress.setRange(0, 100)
        op.addWidget(self.op_label)
        op.addWidget(self.op_progress)
        self.operation_card = operation
        operation.hide()
        body.addWidget(operation)

        self.plot_card, plots = card()
        self.plot = GraphPanel(notify=self._notify)
        plots.addWidget(self.plot, 1)
        self.sample_status = label("Waiting for live measurements", "muted", True)
        self.plot.content_layout.addWidget(self.sample_status)
        body.addWidget(self.plot_card, 1)
        body.addStretch(0)
        self.plot.collapseChanged.connect(self._graph_collapsed)
        if self.theme_settings is not None:
            self.plot.set_collapsed(self.theme_settings.value("graphs_collapsed", False, type=bool))

    def _build_protection(self, body):
        self.protection_card, layout = card()
        layout.setContentsMargins(8, 5, 8, 5)
        header = QHBoxLayout()
        header.setSpacing(5)
        self.protection_toggle = QToolButton()
        self.protection_toggle.setObjectName("graphToggle")
        self.protection_toggle.setText("Protection")
        self.protection_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.protection_toggle.clicked.connect(lambda: self._collapse_protection(not self.protection_content.isHidden()))
        header.addWidget(self.protection_toggle)
        self.protection_summary = ElidedLabel()
        header.addWidget(self.protection_summary, 1)
        self.protection_badges = {}
        for key in ("ovp", "ocp", "unr", "cc", "trip"):
            badge = QLabel()
            badge.setObjectName("protectionBadge")
            badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.protection_badges[key] = badge
            header.addWidget(badge)
        self.protection_badges["trip"].hide()
        self.reset_trip_button = button("Reset trip", self.reset_trip)
        self.reset_trip_button.hide()
        header.addWidget(self.reset_trip_button)
        layout.addLayout(header)
        self.protection_content = QWidget()
        grid = self.protection_grid = QGridLayout(self.protection_content)
        grid.setContentsMargins(2, 0, 2, 0)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(3)
        self.hardware_heading = label("Hardware protection", "section")
        grid.addWidget(self.hardware_heading, 0, 0, 1, 2)
        self.auto_thresholds = QCheckBox("Auto thresholds")
        self.auto_thresholds.setToolTip("Output Set calculates proposed thresholds only. Protection Set writes them to the instrument. "
                                        "This is not an independent maximum voltage/current for the load.")
        grid.addWidget(self.auto_thresholds, 0, 2, 1, 2)
        self.software_heading = label("Software protection", "section")
        grid.addWidget(self.software_heading, 0, 11, 1, 2)
        self.ovp_enabled = QCheckBox("OVP, V")
        self.ocp_enabled = QCheckBox("OCP, A")
        self.ovp = QLineEdit()
        self.ocp = QLineEdit()
        for edit in (self.ovp, self.ocp):
            edit.setFixedWidth(76)
            edit.setMaxLength(20)
            edit.textEdited.connect(self._mark_protection_dirty)
        for check in (self.ovp_enabled, self.ocp_enabled):
            check.clicked.connect(self._mark_protection_dirty)
        self.auto_thresholds.clicked.connect(self._toggle_auto_thresholds)
        grid.addWidget(self.ovp_enabled, 1, 0)
        grid.addWidget(self.ocp_enabled, 1, 1)
        grid.addWidget(self.ovp, 2, 0)
        grid.addWidget(self.ocp, 2, 1)
        self.protection_set = button("Set", self.set_hardware_protection, "primary")
        self.protection_get = button("Get", self.get_hardware_protection, "primary")
        hardware_actions = QHBoxLayout()
        hardware_actions.setSpacing(5)
        hardware_actions.addWidget(self.protection_set)
        hardware_actions.addWidget(self.protection_get)
        hardware_actions.addStretch()
        for control in (self.protection_set, self.protection_get):
            control.setFixedWidth(round(control.sizeHint().width() * 1.5))
        grid.addLayout(hardware_actions, 2, 2, 1, 2)
        self.protection_separator = QFrame()
        self.protection_separator.setFrameShape(QFrame.Shape.VLine)
        grid.addWidget(self.protection_separator, 0, 5, 3, 1)
        self.unr_group = QWidget()
        unr_layout = QGridLayout(self.unr_group)
        unr_layout.setContentsMargins(0, 0, 0, 0)
        unr_layout.setHorizontalSpacing(5)
        unr_layout.setVerticalSpacing(3)
        self.unr_enabled = QCheckBox("UNR Protection")
        self.unr_enabled.setChecked(True)
        unr_layout.addWidget(self.unr_enabled, 0, 0, 1, 2)
        self.unr_timeout = QSpinBox()
        self.unr_timeout.setRange(0, 5000)
        self.unr_timeout.setValue(500)
        self.unr_retry = QSpinBox()
        self.unr_retry.setRange(1, 1000)
        self.unr_retry.setValue(20)
        for column, (title, control) in enumerate((("Timeout, ms", self.unr_timeout),
                                                    ("Retry delay, ms", self.unr_retry))):
            control.setFixedWidth(76)
            unr_layout.addWidget(label(title), 1, column)
            unr_layout.addWidget(control, 2, column)
            control.valueChanged.connect(self._mark_cc_dirty)
        self.unr_enabled.clicked.connect(self._mark_cc_dirty)
        grid.addWidget(self.unr_group, 0, 7, 3, 1)
        self.unr_separator = QFrame()
        self.unr_separator.setFrameShape(QFrame.Shape.VLine)
        grid.addWidget(self.unr_separator, 0, 9, 3, 1)
        for column in (4, 6, 8, 10):
            grid.setColumnStretch(column, 1)
        self.cc_enabled = QCheckBox("CC timeout, ms")
        self.cc_timeout = QSpinBox()
        self.cc_timeout.setRange(0, 600000)
        self.cc_timeout.setFixedWidth(100)
        self.cc_enabled.clicked.connect(self._mark_cc_dirty)
        self.cc_timeout.valueChanged.connect(self._mark_cc_dirty)
        grid.addWidget(self.cc_enabled, 1, 11, 1, 2)
        grid.addWidget(self.cc_timeout, 2, 11)
        self.cc_set = button("Set", self.set_cc_protection, "primary")
        grid.addWidget(self.cc_set, 2, 12)
        self.cc_set.setFixedWidth(round(self.cc_set.sizeHint().width() * 1.5))
        timing_help = ("Sampled CC supervision: timeout starts at the first detected CC sample. "
                       "Physical shutdown time depends on serial polling and response latency.")
        self.cc_enabled.setToolTip(timing_help)
        self.cc_timeout.setToolTip(timing_help)
        layout.addWidget(self.protection_content)
        body.addWidget(self.protection_card)
        collapsed = self.theme_settings.value("protection_collapsed", True, type=bool) if self.theme_settings is not None else True
        self._collapse_protection(collapsed)

    def _build_dps150_protection(self, body):
        """Keep the SCPI hardware/CC layout untouched; a compact binary group."""
        self.dps150_card, layout = card()
        layout.setContentsMargins(8, 5, 8, 5)
        header = QHBoxLayout()
        header.setSpacing(4)
        self.dps150_toggle = QToolButton()
        self.dps150_toggle.setObjectName("graphToggle")
        self.dps150_toggle.setText("Protection")
        self.dps150_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.dps150_toggle.clicked.connect(
            lambda: self._collapse_dps150(not self.dps150_content.isHidden()))
        header.addWidget(self.dps150_toggle)
        self.dps150_summary = ElidedLabel()
        header.addWidget(self.dps150_summary, 1)
        self.dps150_badges = {}
        for field in PROTECTION_FIELDS:
            badge = QLabel()
            badge.setObjectName("protectionBadge")
            badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
            badge.setToolTip("Actual threshold reported by DPS-150 (not verification of trip behavior).")
            self.dps150_badges[field.name] = badge
            header.addWidget(badge)
        self.dps150_cc_badge = QLabel()
        self.dps150_cc_badge.setObjectName("protectionBadge")
        self.dps150_cc_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.dps150_cc_badge.setToolTip("Software CC settings, not instrument hardware protection.")
        header.addWidget(self.dps150_cc_badge)
        self.dps150_reset = button("Reset trip", self.reset_trip)
        self.dps150_reset.hide()
        header.addWidget(self.dps150_reset)
        layout.addLayout(header)
        self.dps150_content = QWidget()
        grid = QGridLayout(self.dps150_content)
        grid.setContentsMargins(2, 0, 2, 0)
        grid.setHorizontalSpacing(5)
        grid.setVerticalSpacing(3)
        grid.addWidget(label("Hardware protection", "section"), 0, 0, 1, 3)
        self.dps150_edits = {}
        for col, field in enumerate(PROTECTION_FIELDS):
            edit = QLineEdit()
            edit.setObjectName("dps150_" + field.name)
            edit.setAccessibleName(field.label + ", " + field.unit)
            edit.setMaxLength(20)
            edit.setFixedWidth(66)
            edit.setStyleSheet("padding: 3px 5px;")
            edit.setToolTip(f"{field.label}: positive threshold, up to {field.maximum:g} {field.unit}. "
                            "Editing requires OUTPUT OFF; zero/disable is not supported.")
            edit.textEdited.connect(self._mark_dps150_dirty)
            self.dps150_edits[field.name] = edit
            grid.addWidget(label(f"{field.label}, {field.unit}"), 1, col)
            grid.addWidget(edit, 2, col)
        self.dps150_set = button("Set", self.set_dps150_protection, "primary")
        self.dps150_get = button("Get", self.get_dps150_protection, "primary")
        self.dps150_set.setToolTip("Write changed thresholds only, then verify each by readback. OUTPUT must be OFF.")
        self.dps150_get.setToolTip("Read all five thresholds from one snapshot and discard any unsaved edits.")
        for column, control in ((5, self.dps150_set), (6, self.dps150_get)):
            control.setFixedWidth(54)
            grid.addWidget(control, 2, column)
        grid.setColumnStretch(7, 1)
        separator = QFrame()
        separator.setFrameShape(QFrame.Shape.VLine)
        grid.addWidget(separator, 0, 8, 3, 1)
        grid.addWidget(label("Software protection", "section"), 0, 9, 1, 2)
        self.dps150_cc_enabled = QCheckBox("CC timeout, ms")
        self.dps150_cc_enabled.setChecked(DPS150CCPolicy().enabled)
        self.dps150_cc_timeout = QSpinBox()
        self.dps150_cc_timeout.setRange(0, 600000)
        self.dps150_cc_timeout.setValue(DPS150CCPolicy().timeout_ms)
        self.dps150_cc_timeout.setFixedWidth(91)
        self.dps150_cc_set = button("Set", self.set_dps150_cc_protection, "primary")
        self.dps150_cc_set.setFixedWidth(54)
        timing_help = ("Sampled software supervision: timing starts at the first observed CC sample. "
                       "0 ms means trip on the first observation. With 500 ms polling, physical OFF "
                       "may occur later than the selected timeout; hardware protection remains independent.")
        for widget in (self.dps150_cc_enabled, self.dps150_cc_timeout, self.dps150_cc_set):
            widget.setToolTip(timing_help)
        self.dps150_cc_enabled.clicked.connect(self._mark_cc_dirty)
        self.dps150_cc_timeout.valueChanged.connect(self._mark_cc_dirty)
        grid.addWidget(self.dps150_cc_enabled, 1, 9, 1, 2)
        grid.addWidget(self.dps150_cc_timeout, 2, 9)
        grid.addWidget(self.dps150_cc_set, 2, 10)
        layout.addWidget(self.dps150_content)
        body.addWidget(self.dps150_card)
        collapsed = (self.theme_settings.value("dps150_protection_collapsed", False, type=bool)
                     if self.theme_settings is not None else False)
        self._collapse_dps150(collapsed)
        self.dps150_card.hide()

    def _collapse_dps150(self, collapsed):
        self.dps150_content.setVisible(not collapsed)
        self.dps150_toggle.setArrowType(Qt.ArrowType.RightArrow if collapsed else Qt.ArrowType.DownArrow)
        if self.theme_settings is not None:
            self.theme_settings.setValue("dps150_protection_collapsed", collapsed)
            self.theme_settings.sync()

    @staticmethod
    def _threshold_text(value):
        # Strip float32 representation noise but keep fractional thresholds.
        return f"{value:.6g}"

    def _mark_dps150_dirty(self, *_):
        if self._dps150_edit_base is None:
            self._dps150_edit_base = self._dps150_displayed
        self._update_controls()

    def _render_dps150_protection(self, s, usable):
        raw = s.dps150 if usable else None
        readings = (f"Input: {raw.input_v:.3f} V\nTemperature: {raw.temperature_c:.1f} °C"
                    if raw else "Input: —\nTemperature: —")
        # Reserve space for normal digit-count changes and missing samples.
        # The font is queried after styling, so DPI/theme changes are respected.
        fm = self.dps150_readings.fontMetrics()
        width = max(fm.horizontalAdvance("Input: 99.999 V"),
                    fm.horizontalAdvance("Temperature: -99.9 °C")) + 2
        if self.dps150_readings.minimumWidth() != width:
            self.dps150_readings.setMinimumWidth(width)
        if self.dps150_readings.text() != readings:
            self.dps150_readings.setText(readings)
            self.dps150_readings.setToolTip(readings)
        actual = DPS150Protection.from_snapshot(raw) if raw is not None else None
        for field in PROTECTION_FIELDS:
            edit = self.dps150_edits[field.name]
            badge = self.dps150_badges[field.name]
            value = self._threshold_text(getattr(actual, field.name)) if actual is not None else "?"
            badge.setText(f"{field.label} {value} {field.unit}")
            set_property(badge, "kind", "trip" if raw and raw.protection == field.label
                         else "on" if raw and raw.protection_code == 0 and getattr(raw, field.name) > 0 else "off")
            if self._dps150_edit_base is None:
                text = value if actual is not None else ""
                if edit.text() != text:
                    edit.setText(text)
            base = self._dps150_edit_base
            set_property(edit, "dirty", bool(base is not None and
                edit.text() != self._threshold_text(getattr(base, field.name))))
        if self._dps150_edit_base is None:
            self._dps150_displayed = actual
        p = s.protection
        trip = p.trip_reason if p else None
        self.dps150_cc_badge.setText(f"CC {p.cc_timeout_ms} ms" if p and p.cc_enabled else "CC OFF")
        set_property(self.dps150_cc_badge, "kind", "on" if p and p.cc_enabled else "off")
        # Keep Reset accessible even with the card collapsed. Swap it for the
        # CC badge on a trip so the compact header does not grow unnecessarily.
        self.dps150_cc_badge.setVisible(not bool(trip))
        self.dps150_reset.setVisible(bool(trip))
        if p and not self._cc_dirty:
            self.dps150_cc_timeout.blockSignals(True)
            self.dps150_cc_timeout.setValue(p.cc_timeout_ms)
            self.dps150_cc_timeout.blockSignals(False)
            self.dps150_cc_enabled.setChecked(p.cc_enabled)
        set_property(self.dps150_cc_timeout, "dirty", self._cc_dirty)
        summary = ""
        if trip:
            summary = ("Clear fault at instrument" if raw and (raw.protection_code or raw.mode_raw not in (0, 1))
                       else "TRIPPED · OFF confirmed" if p.off_verified and raw and not raw.output_enabled
                       else "TRIPPED · OFF not confirmed")
            self.dps150_reset.setToolTip(
                "Clear the hardware fault at the instrument first. Reset only clears the software latch."
                if raw and (raw.protection_code or raw.mode_raw not in (0, 1)) else
                "Reset the software latch after a fresh healthy OFF readback. Never enables the output.")
        elif self._dps150_edit_base is not None:
            summary = ("Thresholds changed — Get" if actual and not actual.values_match(self._dps150_edit_base)
                       else "Edits pending")
        elif self._cc_dirty:
            summary = "CC edits pending"
        elif not usable:
            summary = "Waiting for readback"
        elif not s.profile.capabilities.binary_thresholds:
            summary = "Read-only firmware"
        self.dps150_summary.setText(summary)
        self.dps150_summary.setToolTip(summary)

    def set_dps150_cc_protection(self):
        try:
            session, s = self._require()
            if s.profile.family != "FNIRSI_DPS150":
                raise ValueError("Select the DPS-150 first.")
            self._require_feature(s, "cc_timeout")
            enabled = self.dps150_cc_enabled.isChecked()
            timeout = self.dps150_cc_timeout.value()
            self._submit(session, "Set CC protection", lambda: session.set_software_protection(
                enabled=enabled, timeout_ms=timeout))
        except Exception as exc:
            self._notify(str(exc), True)

    def get_dps150_protection(self):
        try:
            session, s = self._require()
            if s.profile.family != "FNIRSI_DPS150":
                raise ValueError("Select the DPS-150 first.")
            self._submit(session, "Get DPS-150 protection", session.get_dps150_protection)
        except Exception as exc:
            self._notify(str(exc), True)

    def set_dps150_protection(self):
        try:
            session, s = self._require(off=True)
            if s.profile.family != "FNIRSI_DPS150" or s.dps150 is None:
                raise ValueError("No confirmed DPS-150 state.")
            if not s.profile.capabilities.binary_thresholds:
                raise ValueError("Protection writes are not validated for this firmware.")
            expected = self._dps150_edit_base or self._dps150_displayed
            if expected is None:
                raise ValueError("Press Get to read protection thresholds.")
            # Preserve unedited fields exactly (float32 readback), not rounded
            # display text. This also prevents incidental writes on Set.
            desired = DPS150Protection(*(
                float(self.dps150_edits[p.name].text().replace(",", "."))
                if self.dps150_edits[p.name].text() != self._threshold_text(getattr(expected, p.name))
                else getattr(expected, p.name)
                for p in PROTECTION_FIELDS))
            desired.validate()
            self._submit(session, "Set DPS-150 protection",
                         lambda: session.set_dps150_protection(desired, expected=expected))
        except Exception as exc:
            self._notify(str(exc), True)

    def _collapse_protection(self, collapsed):
        self.protection_content.setVisible(not collapsed)
        self.protection_toggle.setArrowType(Qt.ArrowType.RightArrow if collapsed else Qt.ArrowType.DownArrow)
        if self.theme_settings is not None:
            self.theme_settings.setValue("protection_collapsed", collapsed)
            self.theme_settings.sync()

    def _mark_protection_dirty(self, *_):
        self._protection_dirty = True
        self._update_controls()

    def _toggle_auto_thresholds(self, checked):
        session = self._session()
        if session is not None:
            self._auto_threshold_preferences[session] = checked
        self._update_controls()

    def _propose_thresholds(self, state, hw):
        """Edit GUI proposals only; no transport or session command."""
        session = self._session()
        if session is not None and session.snapshot.profile.family == "N5700":
            from ..drivers.keysight_n5700 import KeysightN5700Driver
            minimum, maximum = KeysightN5700Driver.ovp_bounds[self._limits(session.snapshot)[0]]
            # Round UP to millivolt precision to preserve the 5% requirement.
            from math import ceil
            self.ovp.setText(fmt(min(maximum, ceil(max(minimum, state.voltage_setpoint+.5,
                                                       state.voltage_setpoint*1.05)*1000)/1000)))
        else:
            self.ovp.setText(fmt(max(1.0, state.voltage_setpoint + .5)))
        if hw.ocp_current is not None:
            self.ocp.setText(fmt(state.current_limit))
        self._protection_dirty = (
            float(self.ovp.text()) != hw.ovp_voltage
            or self.ovp_enabled.isChecked() != hw.ovp_enabled
            or self.ocp_enabled.isChecked() != hw.ocp_enabled
            or (hw.ocp_current is not None and float(self.ocp.text()) != hw.ocp_current))

    def _mark_cc_dirty(self, *_):
        self._cc_dirty = True
        self._update_controls()

    def _render_protection(self, session, s):
        p = s.protection
        cap = s.profile.capabilities
        hw = p.hardware if p else None
        trip = p.trip_reason if p else None
        def badge(key, text, kind):
            widget = self.protection_badges[key]
            widget.setText(text)
            set_property(widget, "kind", kind)

        # A missing hardware readback must never obscure a latched trip or
        # the observed software protection status.
        self.protection_card.setVisible(bool(cap.hardware_protection or cap.cc_timeout or trip))
        badge("trip", "TRIPPED", "trip")
        self.protection_badges["trip"].setVisible(bool(trip))
        self.reset_trip_button.setVisible(bool(trip))
        if hw is not None:
            badge("ovp", f"OVP {fmt(hw.ovp_voltage)} V" if hw.ovp_enabled else "OVP OFF",
                  "on" if hw.ovp_enabled else "off")
            badge("ocp", ("OCP ON" if hw.ocp_enabled else "OCP OFF") if s.profile.family == "N5700" else
                  "OCP N/A" if hw.ocp_current is None else
                  f"OCP {fmt(hw.ocp_current)} A" if hw.ocp_enabled else "OCP OFF",
                  "on" if hw.ocp_enabled else "off")
            for edit in (self.ovp, self.ocp):
                set_property(edit, "dirty", self._protection_dirty and (edit is self.ovp or hw.ocp_current is not None))
            if p is not None:
                self.auto_thresholds.setChecked(self._auto_threshold_preferences.get(session, p.auto_thresholds))
            if not self._protection_dirty:
                self.ovp.setText(fmt(hw.ovp_voltage))
                self.ocp.setText("N/A" if hw.ocp_current is None else fmt(hw.ocp_current))
                self.ovp_enabled.setChecked(hw.ovp_enabled)
                self.ocp_enabled.setChecked(hw.ocp_enabled)
        else:
            badge("ovp", "OVP ?", "off")
            badge("ocp", "OCP ?" if cap.ocp else "OCP N/A", "off")
            for edit in (self.ovp, self.ocp):
                edit.clear()
                set_property(edit, "dirty", False)
            self.ovp_enabled.setChecked(False)
            self.ocp_enabled.setChecked(False)
        if p is not None:
            badge("cc", f"CC {p.cc_timeout_ms} ms" if p.cc_enabled else "CC OFF",
                  "on" if p.cc_enabled else "off")
            badge("unr", "UNR ON" if p.unr_policy.enabled else "UNR OFF",
                  "on" if p.unr_policy.enabled else "off")
            if not self._cc_dirty:
                self.unr_enabled.setChecked(p.unr_policy.enabled)
                for control, value in ((self.unr_timeout, p.unr_policy.timeout_ms),
                                       (self.unr_retry, p.unr_policy.retry_delay_ms)):
                    control.blockSignals(True)
                    control.setValue(value)
                    control.blockSignals(False)
                self.cc_timeout.blockSignals(True)
                self.cc_timeout.setValue(p.cc_timeout_ms)
                self.cc_timeout.blockSignals(False)
                self.cc_enabled.setChecked(p.cc_enabled)
        else:
            badge("cc", "CC ?", "off")
            self.cc_enabled.setChecked(False)
        unavailable = (cap.hardware_protection and hw is None) or (cap.cc_timeout and p is None)
        hardware_fault = s.profile.family == "N5700" and trip and s.state is not None and s.state.faults
        self.protection_summary.setText("Manual recovery required" if hardware_fault else
                                        "Protection unavailable" if unavailable else
                                        "Edits pending" if self._protection_dirty or self._cc_dirty else "")

    def get_setpoints(self):
        try:
            session, _ = self._require()
            self._submit(session, "Get setpoints", session.get_setpoints, reset_fields=True)
        except Exception as exc:
            self._notify(str(exc), True)

    def get_hardware_protection(self):
        try:
            session, s = self._require()
            self._require_feature(s, "hardware_protection")
            self._submit(session, "Get hardware protection", session.get_hardware_protection)
        except Exception as exc:
            self._notify(str(exc), True)

    def set_hardware_protection(self):
        try:
            session, s = self._require(off=True)
            self._require_feature(s, "hardware_protection")
            hw = s.protection.hardware if s.protection else None
            if hw is None:
                raise ValueError("Hardware protection readback unavailable.")
            candidate = HardwareProtection(self.ovp_enabled.isChecked(), float(self.ovp.text()),
                                           self.ocp_enabled.isChecked() if (hw.ocp_current is not None or s.profile.family == "N5700") else False,
                                           float(self.ocp.text()) if hw.ocp_current is not None else None)
            self._submit(session, "Set hardware protection", lambda: session.set_hardware_protection(
                candidate, auto_thresholds=self.auto_thresholds.isChecked()))
        except Exception as exc:
            self._notify(str(exc), True)

    def set_cc_protection(self):
        try:
            session, s = self._require()
            self._require_feature(s, "cc_timeout")
            policy = (UNRPolicy(self.unr_enabled.isChecked(), self.unr_timeout.value(), self.unr_retry.value())
                      if s.profile.family == "N5700" else None)
            self._submit(session, "Set CC protection", lambda: session.set_software_protection(
                enabled=self.cc_enabled.isChecked(), timeout_ms=self.cc_timeout.value(),
                unr_policy=policy))
        except Exception as exc:
            self._notify(str(exc), True)

    def reset_trip(self):
        try:
            session, snapshot = self._require(off=True)
            dual = getattr(session, "channel_id", None)
            message = ("Remove the fault cause and disconnect BOTH loads and external sources. "
                       "Clearing hardware OVP may briefly energize the outputs; both will be commanded OFF."
                       if dual else "Remove the fault cause and any external voltage/current source. "
                       "Confirm the bench is safe. Output will remain OFF.")
            if snapshot.profile.family == "FNIRSI_DPS150":
                message = ("Remove the fault cause and any external voltage/current source. "
                           "Hardware faults must be cleared at the instrument first. "
                           "This only clears the software latch after a healthy OFF readback.")
            if self._confirm("Reset trip", message):
                again, _ = self._require(off=True)
                if again is not session:
                    raise ValueError("Selected session changed; reset cancelled.")
                self._submit(session, "Reset trip", session.reset_trip, reset_fields=True)
        except Exception as exc:
            self._notify(str(exc), True)

    def _graph_collapsed(self, collapsed):
        self.plot_card.setSizePolicy(QSizePolicy.Policy.Expanding,
                                    QSizePolicy.Policy.Fixed if collapsed else QSizePolicy.Policy.Expanding)
        self.detail_layout.setStretch(self.detail_layout.indexOf(self.plot_card), 0 if collapsed else 1)
        self.detail_layout.setStretch(self.detail_layout.count()-1, 1 if collapsed else 0)
        if self.theme_settings is not None:
            self.theme_settings.setValue("graphs_collapsed", collapsed)
            self.theme_settings.sync()

    def _save_logging_preferences(self):
        if self.theme_settings is not None:
            self.theme_settings.setValue("log_to_file", self._logging_requested)
            self.theme_settings.setValue("events_only", self._log_events_only)
            self.theme_settings.sync()

    def _start_daily_log(self):
        try:
            self.manager.start_daily_log(self.log_directory, demo=self.demo,
                                         events_only=self._log_events_only)
        except Exception as exc:
            self._logging_requested = False
            self._save_logging_preferences()
            self._notify(f"Cannot start logging: {exc}", True)
        self._update_log_status(force=True)

    def _toggle_log(self, checked):
        self._logging_requested = bool(checked)
        self._save_logging_preferences()
        if checked:
            self._start_daily_log()
        else:
            self.manager.activity_log.stop()
            self._update_log_status(force=True)

    def _toggle_events_only(self, checked):
        self._log_events_only = bool(checked)
        self._save_logging_preferences()
        self.manager.activity_log.set_events_only(checked)

    def _update_log_status(self, *, force=False):
        status = self.manager.activity_log.status
        alive = self.manager.activity_log.alive
        key = (status, alive)
        if not force and key == self._last_log_status:
            return
        previous = self._last_log_status[0] if self._last_log_status else None
        self._last_log_status = key
        self.log_checkbox.blockSignals(True)
        self.log_checkbox.setChecked(status.accepting)
        self.log_checkbox.blockSignals(False)
        self.log_checkbox.setEnabled(not self._closing and status.phase != "stopping"
                                     and not (alive and status.phase in ("off", "error")))
        self.log_state.setVisible(bool(status.path or status.error))
        if status.error:
            message = f"Logging failed: {status.error}"
            if previous is None or previous.error != status.error:
                if not self._closing:
                    self._logging_requested = False
                    self._save_logging_preferences()
                self._notify(f"Logging stopped: {status.error}", True)
        elif status.phase == "starting":
            message = "Opening log…"
        elif status.phase == "running":
            message = f"Logging · {status.written} records"
        elif status.phase == "stopping":
            message = "Finalizing log…"
        else:
            message = f"Log saved · {status.written} records"
        self.log_state.setText(message)
        self.log_state.setAccessibleDescription(status.path + ("\n" + status.error if status.error else ""))
        self.log_state.setObjectName("error" if status.error else "muted")
        self.log_state.style().unpolish(self.log_state)
        self.log_state.style().polish(self.log_state)

    def _update_action_icons(self):
        for widget, name in ((self.save, "save"), (self.recall, "recall"), (self.read_memory, "refresh")):
            widget.setIconSize(QSize(16, 16))
            widget.setIcon(action_icon(name))

    def _change_theme(self, mode):
        apply_theme(QApplication.instance(), mode)
        if self.theme_settings is not None:
            self.theme_settings.setValue("appearance", mode)
            self.theme_settings.sync()
        self._update_action_icons()
        if self._profile_dialog is not None:
            self._profile_dialog.apply_theme()
        if self._sequence_dialog is not None:
            self._sequence_dialog.apply_theme()
        if self.power_button._appearance:
            text, kind, _ = self.power_button._appearance
            self.power_button.update_appearance(text, kind)
        self.plot.apply_theme()
        for entry in self.generators.entries.values():
            entry.panel.apply_theme()
        if self._archive_dialog is not None:
            self._archive_dialog.apply_theme()
        self.output_badge.update()
        self.devices.viewport().update()
        self.memory_slot.update()
        self.memory_slot.view().viewport().update()
        self._update_controls()

    def _notify(self, text, error=False, *, success=False):
        if error:
            self.manager.activity_log.emit("ui_error", selected_port=self._selected, message=text)
        self.notice.setText(text)
        self.notice.setObjectName("error" if error else "success" if success else "muted")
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
        try:
            usb_ports = tuple((canonical_port(p), d) for p, d in self.usb_port_provider())
            self._usb_port_error = None
        except Exception as exc:
            usb_ports = ()
            if self._usb_port_error != str(exc):
                self._notify(f"Cannot enumerate DPS-150 USB ports: {exc}", True)
            self._usb_port_error = str(exc)
        current = self.ports.currentData()
        self._usb_port_cache = usb_ports
        # Never offer a known binary USB instrument for SCPI identification.
        self._port_cache = tuple((p, d) for p, d in ports if p not in dict(usb_ports))
        self._populate_ports(current)

    def _populate_ports(self, current=None):
        if current is None:
            current = self.ports.currentData()
        owned = {
            s.port for s in self.manager.snapshots()
            if self.manager.get(s.port).alive
        }
        owned.update(self.manager.external_serial_ports)
        usb = self.connection_interface == ConnectionInterface.USB
        cache = self._usb_port_cache if usb else self._port_cache
        available = [(p, d) for p, d in dict(cache).items() if p not in owned]
        existing = [(self.ports.itemData(i), self.ports.itemText(i)) for i in range(self.ports.count())]
        target = [(p, f"{p} — {d}") for p, d in available] or [(None, "No DPS-150 USB ports" if usb else "No available COM ports")]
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

    @property
    def connection_interface(self):
        return self.interface_selector.currentData()

    def _on_interface_changed(self, *_):
        if (self.connection_interface not in self.SUPPORTED_INTERFACES
                and not (self.connection_interface == GENERATOR_INTERFACE and self._generator_enabled)):
            self.interface_selector.setCurrentIndex(
                self.interface_selector.findData(ConnectionInterface.RS232.value))
        if not hasattr(self, "ethernet_status"):
            return
        ethernet = self.connection_interface == ConnectionInterface.ETHERNET
        self.ports.setVisible(not ethernet)
        self.refresh_button.setVisible(not ethernet)
        serial = self.connection_interface == ConnectionInterface.RS232
        generator = self.connection_interface == GENERATOR_INTERFACE
        self.settings_button.setVisible(serial or generator or self.connection_interface == ConnectionInterface.USB)
        self.ethernet_host.setVisible(ethernet)
        self.ethernet_port.setVisible(ethernet)
        self.auto_refresh.setVisible(serial)
        self.auto_refresh_warning.setVisible(serial and self.auto_refresh.isChecked())
        self.connect_button.setVisible(not ethernet)
        self.ethernet_connect_button.setVisible(ethernet)
        if ethernet:
            if self.demo:
                side_hint = "Connect to the N5700 simulator."
                main_hint = "Enter an IP address and click Connect for simulated N5767A control."
            else:
                side_hint = "Connect an N5700 using its IP address."
                main_hint = "Enter the instrument IP address and click Connect."
        elif generator:
            side_hint = "Connect an Agilent 33250A via RS-232."
            main_hint = "Select the generator COM port and click Connect."
        elif not serial:
            side_hint = "Connect an FNIRSI DPS-150 via USB."
            main_hint = "Select a DPS-150 USB port and click Connect."
        else:
            side_hint = "Connect an instrument using the COM port above."
            main_hint = "Select a connection interface and available instrument, then click Connect."
        self.empty_devices.setText(side_hint)
        self.empty_hint.setText(main_hint)
        if not ethernet:
            self._populate_ports()
        self._update_connect_button()

    def _endpoint_changed(self, *_):
        if self.theme_settings is not None:
            prefix = self._endpoint_settings_prefix
            self.theme_settings.setValue(prefix + "_host", self.ethernet_host.text())
            self.theme_settings.setValue(prefix + "_port", self.ethernet_port.value())
        self._update_connect_button()

    def _connection_target(self):
        """Canonical endpoint displayed in the toolbar; never the Devices selection."""
        if self.connection_interface in (ConnectionInterface.RS232, ConnectionInterface.USB, GENERATOR_INTERFACE):
            return self.ports.currentData()
        if self.connection_interface == ConnectionInterface.ETHERNET:
            try:
                return "TCP://" + EthernetSettings(self.ethernet_host.text(),
                                                   self.ethernet_port.value()).endpoint
            except ValueError:
                return None
        return None

    def _connection_session(self):
        key = self._connection_target()
        if key is None:
            return None
        try:
            session = self.manager.get(key)
        except SessionUnavailable:
            return None
        if (session.alive and session.snapshot.interface == self.connection_interface):
            return session
        return None

    def _update_connect_button(self, *_):
        if not hasattr(self, "disconnect_button"):
            return
        session = self._connection_session()
        ethernet = self.connection_interface == ConnectionInterface.ETHERNET
        if ethernet:
            # Identify may report a malformed nonempty address without opening
            # any socket. Do not open a second socket to a managed endpoint.
            enabled = (self._ethernet_future is None and bool(self.ethernet_host.text().strip())
                       and session is None)
        else:
            port = self._connection_target()
            enabled = (self.connection_interface in (ConnectionInterface.RS232, ConnectionInterface.USB, GENERATOR_INTERFACE)
                       and port is not None and session is None
                       and port not in self.manager.external_serial_ports
                       and (self.connection_interface != GENERATOR_INTERFACE or self._generator_enabled))
        self.connect_button.setEnabled(not self._closing and enabled and not ethernet)
        self.settings_button.setEnabled(not self._closing and (self.connection_interface not in (ConnectionInterface.USB, GENERATOR_INTERFACE)
                                                               or self._connection_target() is not None))
        self.ethernet_connect_button.setEnabled(bool(
            not self._closing and ethernet and enabled
            and self._connection_target() is not None))
        self._update_disconnect_button()

    def _disconnect_session(self):
        """Return only the currently selected live device on the active interface."""
        if self._closing:
            return None
        session = self._session()
        if session is None or not session.alive:
            return None
        snapshot = session.snapshot
        if (snapshot.status != SessionStatus.READY or
                snapshot.interface != self.connection_interface):
            return None
        # The session may have been replaced after the last GUI tick.
        try:
            owner = getattr(session, "physical_session", session)
            if self.manager.get(snapshot.port) is owner and not self._profile_owns(owner):
                return owner
        except SessionUnavailable:
            pass
        return None

    def _update_disconnect_button(self):
        entry = self._selected_generator
        generator_ready = (not self._closing and entry is not None and entry.ready
                           and not entry.busy and self.connection_interface == GENERATOR_INTERFACE)
        self.disconnect_button.setEnabled(bool(generator_ready or self._disconnect_session() is not None))

    def _set_ethernet_status(self, text, *, error=False):
        self._ethernet_result_visible = True
        self.ethernet_status.setText(text)
        self.ethernet_status.setObjectName("error" if error else "muted")
        self.ethernet_status.style().unpolish(self.ethernet_status)
        self.ethernet_status.style().polish(self.ethernet_status)
        self.ethernet_status.show()
        self.tasks_label.show()
        self.clear_errors.show()
        self.clear_errors.setEnabled(self._ethernet_future is None)

    def _identify_ethernet(self):
        if self._closing or self._ethernet_future is not None:
            return
        try:
            settings = EthernetSettings(self.ethernet_host.text(), self.ethernet_port.value())
        except ValueError as exc:
            self._set_ethernet_status(f"Ethernet · Invalid endpoint\n{exc}", error=True)
            self._notify(str(exc), True)
            return
        if any(s.port == "TCP://" + settings.endpoint and self.manager.get(s.port).alive
               for s in self.manager.snapshots()):
            self._notify("Disconnect the managed Ethernet session before identifying the same endpoint.", True)
            return
        future = Future()
        self._ethernet_future = future
        self._ethernet_endpoint = settings.endpoint
        self._set_ethernet_status(f"Ethernet · {settings.endpoint}\nIdentifying…")
        self._notify(f"Ethernet {settings.endpoint}: reading *IDN? only.")
        self.manager.activity_log.emit("ethernet_probe_started",
                                       interface="Ethernet", endpoint=settings.endpoint)
        probe = self._ethernet_probe

        def worker():
            try:
                future.set_result(probe(settings))
            except Exception as exc:
                future.set_exception(exc)

        try:
            Thread(target=worker, name="ethernet-identify", daemon=False).start()
        except RuntimeError as exc:
            future.set_exception(exc)
        self._update_connect_button()

    def _connect_ethernet(self):
        if self._closing or self._ethernet_future is not None:
            return
        if self.connection_interface != ConnectionInterface.ETHERNET or self._connection_session() is not None:
            return
        try:
            settings = EthernetSettings(self.ethernet_host.text(), self.ethernet_port.value())
            key = "TCP://" + settings.endpoint
            self._dismissed_errors.pop(key, None)
            self.manager.connect(settings, allow_remote=True, display=False, refresh_on_connect=False,
                                 poll_mode=self.poll_mode, poll_interval=self.poll_interval, protect=True,
                                 name_lookup=self.device_names.get,
                                 unr_lookup=self.unr_policies.get,
                                 ethernet_transport_factory=DemoN5700Transport if self.demo else None)
            self._notify(f"{key}: connecting to instrument.")
            self.tick()
        except Exception as exc:
            self._notify(f"Ethernet: {exc}", True)

    def _collect_ethernet_probe(self):
        future = self._ethernet_future
        if future is None or not future.done():
            return
        self._ethernet_future = None
        endpoint = self._ethernet_endpoint
        try:
            identity = future.result()
            self._set_ethernet_status(
                f"Ethernet · {endpoint}\nIDENTIFIED — diagnostic only\n"
                f"{identity.model}\n{identity.manufacturer}\n"
                f"Serial: {identity.serial_number}\nFW: {identity.firmware_version}")
            self.manager.activity_log.emit("ethernet_probe_result", interface="Ethernet",
                                           endpoint=endpoint, outcome="identified", identity=asdict(identity))
            self._notify(f"Ethernet {endpoint}: {identity.model} identified. Socket closed; no control session.")
        except Exception as exc:
            self._set_ethernet_status(f"Ethernet · {endpoint}\nERROR\n{exc}", error=True)
            self.manager.activity_log.emit("ethernet_probe_result", interface="Ethernet",
                                           endpoint=endpoint, outcome="error", error=str(exc))
            self._notify(f"Ethernet {endpoint}: {exc}", True)
        self._update_connect_button()

    def connect_selected(self):
        if self._closing:
            return
        if self.connection_interface == ConnectionInterface.ETHERNET:
            self._connect_ethernet()
            return
        port = self.ports.currentData()
        if self.connection_interface == GENERATOR_INTERFACE:
            if not port or not self._generator_enabled or port not in dict(self._port_cache):
                return
            try:
                self.generators.connect(self._generator_settings_for(port), self.stack.width())
                # Do not resurrect a stale PSU connection error for a port
                # now explicitly being used for a generator.
                try:
                    previous = self.manager.get(port)
                except SessionUnavailable:
                    pass
                else:
                    if previous.snapshot.status == SessionStatus.ERROR:
                        self._dismissed_errors[port] = previous
                self.tick()
            except Exception as exc:
                self._notify(f"{port}: {exc}", True)
            return
        if not port or self.connection_interface not in (ConnectionInterface.RS232, ConnectionInterface.USB) or self._connection_session() is not None:
            return
        self.generators.errors.pop(port, None)
        if self.connection_interface == ConnectionInterface.USB:
            try:
                if port not in dict(self._usb_port_cache):
                    raise ValueError("Select a detected DPS-150 USB port.")
                self._dismissed_errors.pop(port, None)
                def demo_factory(settings):
                    return DPS150Transport(settings, serial_factory=DPS150SimulatedSerial)
                settings, poll_interval = self._dps150_settings_for(port)
                self.manager.connect(settings, allow_remote=True, display=False,
                                     refresh_on_connect=False, poll_interval=poll_interval,
                                     name_lookup=self.device_names.get,
                                     dps150_cc_lookup=self.dps150_cc_policies.get,
                                     dps150_transport_factory=demo_factory if self.demo else None)
                self._notify(f"{port}: connecting to DPS-150 via USB.")
                self.tick()
            except Exception as exc:
                self._notify(f"{port}: {exc}", True)
            return
        try:
            # Each explicit Connect uses the current visible auto-refresh preference.
            # Do not reset it after connecting one instrument.
            authorized = self.auto_refresh.isChecked()
            self._dismissed_errors.pop(port, None)
            session = self.manager.connect(self._serial_settings_for(port), allow_remote=True,
                                           display=self.animate, refresh_on_connect=authorized,
                                           poll_mode=self.poll_mode, poll_interval=self.poll_interval, protect=True,
                                           name_lookup=self.device_names.get)
            if authorized:
                self._unloaded_sessions.add(session)
            self._notify(f"{port}: connecting at {session.settings.baudrate} baud.")
            self.tick()
        except Exception as exc:
            self._notify(f"{port}: {exc}", True)

    def disconnect_port(self, port):
        entry = self.generators.entries.get(port)
        if entry is not None:
            entry.disconnect()
            self.tick()
            return
        try:
            if self._profile_owns(self.manager.get(port)):
                raise ValueError("Stop the running profile or sequence before disconnecting this instrument.")
            self.manager.disconnect(port)
            self._notify(f"{port}: disconnect requested; output is not automatically disabled.")
            self.tick()
        except Exception as exc:
            self._notify(f"{port}: {exc}", True)

    def disconnect_selected(self):
        # Recheck the selected card and interface even if invoked directly or
        # the connection state has changed since the button was last painted.
        entry = self._selected_generator
        if (not self._closing and entry is not None and entry.ready and not entry.busy
                and self.connection_interface == GENERATOR_INTERFACE):
            self.disconnect_port(entry.port)
            return
        session = self._disconnect_session()
        if session is None:
            self._update_disconnect_button()
            return
        self.disconnect_port(session.snapshot.port)

    def _serial_settings_for(self, port):
        port = canonical_port(port)
        if port in self._serial_settings_by_port:
            return self._serial_settings_by_port[port]
        if self.theme_settings is not None:
            raw = self.theme_settings.value(f"{self._serial_settings_prefix}/{port}", "", type=str)
            if raw:
                try:
                    values = json.loads(raw)
                    saved = SerialSettings(port, **values)
                except (ValueError, TypeError):
                    # Invalid settings must never prevent a new connection.
                    self._notify(f"{port}: invalid saved serial settings; using defaults.", True)
                else:
                    self._serial_settings_by_port[port] = saved
                    return saved
        return replace(self.settings, port=port)

    def _save_serial_settings(self, port, settings):
        port = canonical_port(port)
        saved = replace(settings, port=port)
        self._serial_settings_by_port[port] = saved
        if self.theme_settings is not None:
            values = asdict(saved)
            values.pop("port")
            self.theme_settings.setValue(f"{self._serial_settings_prefix}/{port}", json.dumps(values))
            self.theme_settings.sync()

    def _dps150_settings_for(self, port):
        port = canonical_port(port)
        if port in self._dps150_settings_by_port:
            return self._dps150_settings_by_port[port]
        if self.theme_settings is not None:
            saved = self.theme_settings.value(f"{self._dps150_settings_prefix}/{port}", "", type=str)
            if saved:
                try:
                    data = json.loads(saved)
                    delay = data["polling_delay_ms"]
                    if type(delay) is not int or delay not in DPS150_DELAYS_MS:
                        raise ValueError("Unsupported polling delay")
                    settings = DPS150Settings(port, response_timeout=data["response_timeout"])
                    if settings.response_timeout < .1:
                        raise ValueError("Unsupported response timeout")
                    result = (settings, delay/1000)
                    self._dps150_settings_by_port[port] = result
                    return result
                except (KeyError, TypeError, ValueError):
                    self._notify(f"{port}: invalid saved USB settings; using defaults.", True)
        return DPS150Settings(port), .5

    def _save_dps150_settings(self, port, settings, poll_interval):
        port = canonical_port(port)
        delay = round(poll_interval*1000)
        if delay not in DPS150_DELAYS_MS:
            raise ValueError("Unsupported USB polling delay.")
        self._dps150_settings_by_port[port] = (replace(settings, port=port), delay/1000)
        if self.theme_settings is not None:
            self.theme_settings.setValue(f"{self._dps150_settings_prefix}/{port}", json.dumps({
                "response_timeout": settings.response_timeout, "polling_delay_ms": delay}))
            self.theme_settings.sync()

    def _generator_settings_for(self, port):
        port = canonical_port(port)
        if port not in self._generator_settings_by_port:
            config = GeneratorSerialSettings(port, handshake="DTR/DSR",
                                             port_settle_ms=800, scpi_delay_ms=100)
            if self.theme_settings is not None:
                raw = self.theme_settings.value(f"generator_serial_settings/{port}", "", type=str)
                if raw:
                    try:
                        data = json.loads(raw)
                        data["port"] = port
                        config = GeneratorSerialSettings(**data)
                    except (ValueError, TypeError, KeyError):
                        self._notify(f"{port}: invalid generator settings; using defaults.", True)
            self._generator_settings_by_port[port] = config
        return self._generator_settings_by_port[port]

    def open_settings(self):
        port = self.ports.currentData()
        if self.connection_interface == GENERATOR_INTERFACE:
            if not port:
                return
            dialog = SettingsDialog(self._generator_settings_for(port), False, self)
            if dialog.exec() == QDialog.DialogCode.Accepted:
                settings = dialog.values()
                self._generator_settings_by_port[port] = settings
                if self.theme_settings is not None:
                    self.theme_settings.setValue(f"generator_serial_settings/{port}", json.dumps(asdict(settings)))
                    self.theme_settings.sync()
                self._notify(f"{port}: generator settings updated for new connections only.")
            return
        if self.connection_interface == ConnectionInterface.USB:
            if not port:
                return
            settings, delay = self._dps150_settings_for(port)
            dialog = DPS150SettingsDialog(settings, delay, self)
            if dialog.exec() == QDialog.DialogCode.Accepted:
                selected, interval = dialog.values()
                self._save_dps150_settings(port, selected, interval)
                self._notify(f"{port}: USB settings updated for new connections only.")
            return
        settings = self._serial_settings_for(port) if port else self.settings
        dialog = SettingsDialog(settings, self.animate, self,
                                poll_mode=self.poll_mode, poll_interval=self.poll_interval)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            selected, self.animate, self.poll_mode, self.poll_interval = dialog.values()
            if port:
                self._save_serial_settings(port, selected)
                self._notify(f"{port}: connection settings updated for new connections only.")
            else:
                self.settings = selected
                self._notify("Default connection settings updated for new connections only.")

    def _session(self):
        return self._selected_session

    def _user_device_selection(self, *_):
        self._selection_changed()
        if self._selected_generator is not None and not self._closing:
            self.interface_selector.setCurrentIndex(self.interface_selector.findData(GENERATOR_INTERFACE))
            self._update_connect_button()
            return
        session = self._session()
        if session is None or self._closing:
            return
        snapshot = session.snapshot
        index = self.interface_selector.findData(snapshot.interface.value)
        if index >= 0:
            self.interface_selector.setCurrentIndex(index)
        if snapshot.interface == ConnectionInterface.ETHERNET:
            settings = session.settings.network
            self.ethernet_host.setText(settings.host)
            self.ethernet_port.setValue(settings.port)
        else:
            index = self.ports.findData(snapshot.port)
            if index >= 0:
                self.ports.setCurrentIndex(index)
        self._update_connect_button()

    def _selection_changed(self, *_):
        item = self.devices.currentItem()
        port = item.data(Qt.ItemDataRole.UserRole) if item else None
        channel = item.data(CHANNEL_ID_ROLE) if item else None
        entry = self.generators.entries.get(port)
        old_generator = self._selected_generator
        self._selected_generator = entry if entry and entry.ready else None
        owner = self.manager.get(port) if port and entry is None else None
        selected_session = owner.channel_view(channel) if owner and channel else owner
        if owner and not channel and getattr(owner, "channel_views", ()):
            selected_session = owner.channel_views[0]
            channel = selected_session.channel_id
        if (port != self._selected or selected_session is not self._selected_session
                or old_generator is not self._selected_generator):
            old_port = self._selected
            self._selected = port
            self._selected_channel = channel
            self._selected_session = selected_session
            self._draft_dirty = False
            self._protection_dirty = self._cc_dirty = False
            self._dps150_edit_base = self._dps150_displayed = None
            if old_port != port:
                self._memory_key = None
            self.unloaded.blockSignals(True)
            self.unloaded.setChecked(owner in self._unloaded_sessions)
            self.unloaded.blockSignals(False)
            self._render_selected()

    def _device_menu(self, pos):
        item = self.devices.itemAt(pos)
        if item is None or self._closing or item.data(Qt.ItemDataRole.UserRole) in self.generators.entries:
            return
        try:
            session = self.manager.get(item.data(Qt.ItemDataRole.UserRole))
        except Exception:
            return
        snapshot = session.snapshot
        if snapshot.status != SessionStatus.READY or snapshot.identity is None:
            return
        channel = item.data(CHANNEL_ID_ROLE)
        if channel:
            view = session.channel_view(channel)
            menu = QMenu(self)
            rename = menu.addAction("Rename channel…")
            reset = menu.addAction("Restore channel name")
            reset.setEnabled(view.channel_alias is not None)
            action = menu.exec(self.devices.viewport().mapToGlobal(pos))
            if action == rename:
                text, accepted = QInputDialog.getText(
                    self, "Rename channel", f"CH{channel} name:", QLineEdit.EchoMode.Normal,
                    view.channel_alias or "")
                if accepted:
                    self._set_channel_alias(view, text)
            elif action == reset:
                self._set_channel_alias(view, None)
            menu.deleteLater()
            return
        menu = QMenu(self)
        rename = menu.addAction("Rename instrument…")
        reset = menu.addAction("Restore model name")
        reset.setEnabled(snapshot.alias is not None)
        action = menu.exec(self.devices.viewport().mapToGlobal(pos))
        if action == rename:
            self.rename_instrument(session)
        elif action == reset:
            self._set_instrument_name(session, None)
        menu.deleteLater()

    def rename_instrument(self, session):
        snapshot = session.snapshot
        if snapshot.status != SessionStatus.READY or snapshot.identity is None:
            return
        identity = snapshot.identity
        binding = ("Name follows the instrument serial number."
                   if usable_serial(identity) else
                   "No usable serial number: name is linked to this model and connection endpoint.")
        text, accepted = QInputDialog.getText(
            self, "Rename instrument",
            f"{identity.model} · {snapshot.port}\n{binding}\n"
            f"Instrument name (max. {MAX_NAME_LENGTH} characters; blank restores model):",
            QLineEdit.EchoMode.Normal, snapshot.alias or "")
        if accepted:
            self._set_instrument_name(session, text)

    def _set_instrument_name(self, session, text):
        try:
            name = normalize_name(text)
            snapshot = session.snapshot
            if (self._closing or self.manager.get(snapshot.port) is not session
                    or snapshot.status != SessionStatus.READY or snapshot.identity is None):
                raise ValueError("Instrument disconnected; name change cancelled.")
            key = instrument_key(snapshot.identity, snapshot.port)
            # Valid serial IDs are expected to be unique. Refuse an ambiguous
            # rename if two currently connected instruments report the same key.
            for other in self.manager.snapshots():
                if (other.port != snapshot.port and other.identity is not None
                        and other.status in (SessionStatus.CONNECTING, SessionStatus.READY)
                        and instrument_key(other.identity, other.port) == key):
                    raise ValueError("Duplicate instrument serial number. Name change cancelled to avoid ambiguity.")
            session.set_alias(name)
            self.device_names.set(snapshot.identity, snapshot.port, name)
            saved = True
            if self.theme_settings is not None:
                self.theme_settings.setValue(self._names_settings_key, self.device_names.serialize())
                self.theme_settings.sync()
                saved = self.theme_settings.status() == QSettings.Status.NoError
            self.tick()
            if not saved:
                self._notify(f"{snapshot.port}: name changed, but settings could not be saved.", True)
            else:
                self._notify(f"{snapshot.port}: name set to {name or snapshot.identity.model}.")
        except Exception as exc:
            self._notify(str(exc), True)

    def _update_device_card(self, item, s):
        port = s.port
        item.setData(INTERFACE_ROLE, s.interface.value)
        if s.protection and s.protection.trip_reason:
            status, kind = "TRIPPED", "off"
        elif s.interface == ConnectionInterface.USB and self._usable(s) and s.state.faults:
            status, kind = "FAULT", "off" if not s.state.output_enabled else "on"
        elif s.operation:
            status, kind = s.operation, "busy"
        elif not self._usable(s):
            status, kind = "Output unknown", "unknown"
        else:
            status, kind = ("Output ON", "on") if s.state.output_enabled else ("Output OFF", "off")
        model = s.identity.model if s.identity else "Unknown"
        usable = self._usable(s)
        measured_now = usable and not s.verification_pending
        voltage = f"{measured(s.state.measured_voltage)} V" if measured_now else "—"
        current = f"{measured(s.state.measured_current)} A" if measured_now else "—"
        if item.data(GROUP_HEADER_ROLE):
            voltage = current = ""
        trip_data = None
        if s.protection and s.protection.trip_reason:
            reason = s.protection.trip_reason
            reason = {"CC TIMEOUT": "CC PROTECTION TRIPPED",
                      "OVERVOLTAGE_PROTECTION": "OVP TRIPPED",
                      "OVERCURRENT_PROTECTION": "OCP TRIPPED"}.get(reason, reason.replace("_", " "))
            confirmed = bool(s.protection.off_verified and s.state is not None and not s.state.output_enabled)
            detail = "Output OFF · confirmed" if confirmed else "OFF NOT confirmed"
            trip_data = (reason, detail, confirmed)
        trip_changed = item.data(TRIP_ROLE) != trip_data
        if trip_changed:
            item.setData(TRIP_ROLE, trip_data)
            item.setSizeHint(QSize(0, 112 if trip_data else 83))
        data = (model, port, status, kind, voltage, current)
        alias_changed = item.data(ALIAS_ROLE) != s.alias
        if alias_changed:
            item.setData(ALIAS_ROLE, s.alias)
        if item.data(DEVICE_ROLE) != data or trip_changed or alias_changed:
            item.setData(DEVICE_ROLE, data)
            title = s.alias or model
            endpoint = port.removeprefix("TCP://")
            subtitle = (f"{model} · {endpoint}" if s.alias else
                        endpoint if s.interface == ConnectionInterface.ETHERNET else f"{endpoint} · {s.interface.value}")
            item.setText(f"{title}\n{subtitle}\n{status}   {voltage}   {current}" +
                         (f"\n{trip_data[0]}\n{trip_data[1]}" if trip_data else ""))

    def _channel_alias_key(self, view):
        if self.demo:
            return f"demo_channel_alias/{view.settings.port}/{view.channel_id}"
        from hashlib import sha256
        s = view.snapshot
        key = sha256(instrument_key(s.identity, s.port).encode("utf-8")).hexdigest()
        return f"channel_alias/{key}/{view.channel_id}"

    def _set_channel_alias(self, view, text):
        try:
            name = normalize_name(text)
            if view.snapshot.status != SessionStatus.READY:
                raise ValueError("Instrument disconnected.")
            view.channel_alias = name
            if self.theme_settings is not None:
                self.theme_settings.setValue(self._channel_alias_key(view), name or "")
                self.theme_settings.sync()
            self.tick()
        except Exception as exc:
            self._notify(str(exc), True)

    def _update_channel_card(self, item, view):
        s = view.snapshot
        usable = self._usable(s) and not s.verification_pending
        v = f"{measured(s.state.measured_voltage)} V" if usable else "—"
        i = f"{measured(s.state.measured_current)} A" if usable else "—"
        mode = "TRIPPED" if s.protection and s.protection.trip_reason else s.state.regulation_mode.value if usable else "—"
        last = view is view.physical_session.channel_views[-1]
        data = (view.channel_name, mode, v, i, last)
        if item.data(CHANNEL_DATA_ROLE) != data:
            item.setData(CHANNEL_DATA_ROLE, data)
            item.setText(f"{view.channel_name}   {mode}\n{v}    {i}")
        item.setSizeHint(QSize(0, 55))

    def _update_generator_card(self, item, entry):
        state = entry.snapshot.state
        status, kind = ("Busy", "busy") if entry.busy else (
            ("Output ON", "on") if state.output_enabled else ("Output OFF", "off"))
        # Setpoint information only, never measured PSU voltage/current.
        item.setData(INTERFACE_ROLE, "RS-232")
        settings = state.settings
        level = (f"{settings.offset_v:.4g} V DC" if settings.waveform.value == "DC"
                 else f"{settings.amplitude_vpp:.4g} Vpp")
        data = ("33250A", entry.port, status, kind, level, "")
        if item.data(DEVICE_ROLE) != data:
            item.setData(DEVICE_ROLE, data)
        item.setData(Qt.ItemDataRole.ToolTipRole, "Requested signal: " + describe(state.settings))
        item.setText(f"33250A\n{entry.port} · RS-232\n{status}")
        item.setSizeHint(QSize(0, 83))

    def _update_main_card(self, item, port):
        entry = self.generators.entries.get(port)
        if entry is not None:
            self._update_generator_card(item, entry)
        else:
            self._update_device_card(item, self._snapshots[port])

    def _reconcile_devices(self, snapshots):
        ready = (tuple(s.port for s in snapshots if s.status == SessionStatus.READY)
                 + tuple(port for port, entry in self.generators.entries.items() if entry.ready))
        rows = []
        for port in ready:
            if port in self.generators.entries:
                rows.append((port, None, False))
                continue
            owner = self.manager.get(port)
            views = getattr(owner, "channel_views", ())
            if views:
                rows.append((port, None, True))
                rows.extend((port, view.channel_id, False) for view in views)
            else:
                rows.append((port, None, False))
        rows = tuple(rows)
        rebuilding = rows != self._device_rows
        if rebuilding:
            previous = (self._selected, self._selected_channel)
            signals = self.devices.blockSignals(True)
            updates = self.devices.updatesEnabled()
            self.devices.setUpdatesEnabled(False)
            try:
                self.devices.clear()
                for port, channel, header in rows:
                    item = QListWidgetItem()
                    item.setData(Qt.ItemDataRole.UserRole, port)
                    item.setData(CHANNEL_ID_ROLE, channel)
                    item.setData(GROUP_HEADER_ROLE, header)
                    if header:
                        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsSelectable)
                    if channel:
                        view = self.manager.get(port).channel_view(channel)
                        if self.theme_settings is not None:
                            view.channel_alias = normalize_name(self.theme_settings.value(
                                self._channel_alias_key(view), "", type=str))
                        self._update_channel_card(item, view)
                    else:
                        item.setSizeHint(QSize(0, 83))
                        self._update_main_card(item, port)
                    self.devices.addItem(item)
                self._device_ports = ready
                self._device_rows = rows
                selectable = [i for i, (port, channel, header) in enumerate(rows) if not header]
                if selectable:
                    row = next((i for i in selectable if rows[i][:2] == previous), selectable[0])
                    self.devices.setCurrentRow(row)
                self._fit_devices_height()
            finally:
                self.devices.blockSignals(signals)
                self.devices.setUpdatesEnabled(updates)
        else:
            for row, (port, channel, header) in enumerate(rows):
                item = self.devices.item(row)
                if channel:
                    self._update_channel_card(item, self.manager.get(port).channel_view(channel))
                else:
                    self._update_main_card(item, port)
            self._fit_devices_height()
        self.empty_devices.setVisible(not ready)
        self.connection_count.setText(f"{len(ready)} device{'s' if len(ready) != 1 else ''} connected")
        if rebuilding:
            was_generator = self._selected_generator is not None
            self._selection_changed()
            if was_generator != (self._selected_generator is not None):
                self._user_device_selection()

    def _fit_devices_height(self):
        height = min(310, max(82, sum(self.devices.item(i).sizeHint().height()+3
                                    for i in range(self.devices.count()))))
        if self.devices.height() != height:
            self.devices.setFixedHeight(height)

    def _unloaded_changed(self, checked):
        session = self._session()
        if session is not None:
            owner = getattr(session, "physical_session", session)
            if checked:
                self._unloaded_sessions.add(owner)
            else:
                self._unloaded_sessions.discard(owner)
        self._update_controls()

    def clear_connection_errors(self):
        if self._ethernet_future is None:
            self._ethernet_result_visible = False
            self.ethernet_status.hide()
        self.generators.errors.clear()
        for s in self.manager.snapshots():
            if s.status == SessionStatus.ERROR:
                self._dismissed_errors[s.port] = self.manager.get(s.port)
        self._notify("Completed connection status cleared.")
        self.tick()

    def _reconcile_tasks(self, snapshots):
        active = {s.port: s for s in snapshots if s.status in (
            SessionStatus.CONNECTING, SessionStatus.DISCONNECTING, SessionStatus.ERROR)
            and not (s.status == SessionStatus.ERROR
                     and self._dismissed_errors.get(s.port) is self.manager.get(s.port))}
        for port, snap in self.generators.errors.items():
            if port not in active and port not in self._device_ports:
                active[port] = snap
        for port, entry in self.generators.entries.items():
            if not entry.ready:
                active[port] = entry.task_snapshot()
            else:
                active.pop(port, None)
        for port in list(self._tasks):
            if port not in active:
                widget = self._tasks.pop(port)
                self.task_layout.removeWidget(widget)
                widget.hide()
                widget.deleteLater()
        for port, snap in active.items():
            if port not in self._tasks:
                widget = ConnectionCard(port, self.disconnect_port)
                self._tasks[port] = widget
                self.task_layout.insertWidget(self.task_layout.count()-1, widget)
            self._tasks[port].render(snap)
        self.tasks_label.setVisible(bool(active) or self._ethernet_result_visible)
        self.clear_errors.setVisible(bool(active) or self._ethernet_result_visible)
        self.clear_errors.setEnabled(any(s.status == SessionStatus.ERROR for s in active.values())
                                     or (self._ethernet_result_visible and self._ethernet_future is None))
        # Keep the expanding area even when empty, so Devices stays at the top.
        self.task_scroll.setVisible(True)

    @staticmethod
    def _age(s):
        if s.state is None:
            return float("inf")
        return max(0.0, (datetime.now(timezone.utc) - s.state.timestamp_utc).total_seconds())

    def _usable(self, s):
        if s is None or not s.state_is_current:
            return False
        session = self.manager.get(s.port)
        # Allow the intentionally longer intervals without labelling every 10 s
        # recording stale just before its next scheduled read.
        limit = max(self.MAX_AGE_SECONDS, session.poll_interval*1.5)
        return self._age(s) <= limit

    def _profile_owns(self, session):
        owner = getattr(session, "physical_session", session)
        return owner is not None and (getattr(owner, "profile_reserved", False)
            or (self._profile_dialog is not None and self._profile_dialog.owns(owner))
            or self._sequence_owns(owner))

    def _sequence_owns(self, session):
        return bool(self._sequence_dialog is not None and self._sequence_dialog.owns(session))

    def _sequence_blocked(self, owner):
        return (self._closing or self._profile_close_pending
                or owner.snapshot.port in self._pending
                or (self._profile_dialog is not None and self._profile_dialog.owns(owner)))

    def _sequence_changed(self):
        self._update_controls()
        self._update_disconnect_button()

    def _on_profile_start(self, owner):
        # A profile can energize the load even if an entire short cycle falls
        # between GUI ticks. Revoke the prior memory-recall authorization.
        self._unloaded_sessions.discard(owner)
        selected = self._session()
        if getattr(selected, "physical_session", selected) is owner:
            self.unloaded.setChecked(False)
            self._draft_dirty = False

    def open_profiles(self):
        if self._closing or self._profile_close_pending:
            return
        if self._profile_dialog is None:
            self._profile_dialog = OutputProfilesDialog(self, self.manager, self._notify,
                                                         on_start=self._on_profile_start,
                                                         blocked=lambda owner: self._closing or self._profile_close_pending or self._sequence_owns(owner))
        self._profile_dialog.show_for(self._session())

    def open_sequencing(self):
        if self._closing or self._profile_close_pending:
            return
        if self._sequence_dialog is None:
            self._sequence_dialog = PowerSequencingDialog(self, self.manager, demo=self.demo,
                on_start=self._on_profile_start, on_change=self._sequence_changed,
                notify=self._notify, blocked=self._sequence_blocked,
                on_recording=self._archive_sequence)
        self._sequence_dialog.show_for()

    def _archive_sequence(self, recording):
        self._sequence_archives.append(recording)
        if self._archive_dialog is not None and self._archive_dialog.isVisible():
            self._archive_dialog.set_sequence_entries(self._sequence_archives)

    def open_archives(self):
        entries = [value for session, value in self._archives.items() if session.recording.status()[1] or session.recording.event_count()]
        for snapshot in self.manager.snapshots():
            if snapshot.status == SessionStatus.READY:
                session = self.manager.get(snapshot.port)
                for view in (getattr(session, "channel_views", ()) or (session,)):
                    running, count, _ = view.recording.status()
                    if not running and (count or view.recording.event_count()):
                        suffix = f"-CH{view.channel_id}" if hasattr(view, "channel_id") else ""
                        entries.append((view, snapshot.identity.model, snapshot.port + suffix))
        if self._archive_dialog is None:
            self._archive_dialog = ArchiveDialog(self, notify=self._notify)
        self._archive_dialog.set_entries(entries, self._sequence_archives)
        self._archive_dialog.show()
        self._archive_dialog.raise_()
        self._archive_dialog.activateWindow()

    def _collect_futures(self):
        for port, pending in list(self._pending.items()):
            if not pending.future.done():
                continue
            self._pending.pop(port)
            try:
                result = pending.future.result()
            except Exception as exc:
                self._notify(f"{port} · {pending.action}: {exc}", True)
            else:
                if pending.action == "Read error":
                    self._notify(f"{port} · SCPI error queue: {result.description}",
                                 error=result.code != 0, success=result.code == 0)
                    continue
                if pending.action == "Set CC protection":
                    snapshot = pending.session.snapshot
                    if snapshot.profile.family == "N5700":
                        self.unr_policies.set(snapshot.identity, snapshot.port, snapshot.protection.unr_policy)
                        if self.theme_settings is not None:
                            self.theme_settings.setValue(self._unr_settings_key, self.unr_policies.serialize())
                            self.theme_settings.sync()
                    elif snapshot.profile.family == "FNIRSI_DPS150":
                        self.dps150_cc_policies.set(snapshot.identity, snapshot.port,
                            DPS150CCPolicy(snapshot.protection.cc_enabled, snapshot.protection.cc_timeout_ms))
                        if self.theme_settings is not None:
                            self.theme_settings.setValue(self._dps150_cc_settings_key, self.dps150_cc_policies.serialize())
                            self.theme_settings.sync()
                if self._session() is pending.session:
                    if pending.reset_fields:
                        self._draft_dirty = False
                    if pending.action in ("Set hardware protection", "Get hardware protection", "Recall", "Refresh configurations", "Reset trip"):
                        self._protection_dirty = False
                    elif pending.action == "Set setpoints" and self.auto_thresholds.isChecked():
                        p = pending.session.snapshot.protection
                        if p is not None and p.hardware is not None:
                            self._propose_thresholds(result, p.hardware)
                    if pending.action == "Set CC protection":
                        self._cc_dirty = False
                    if (pending.action in ("Set DPS-150 protection", "Get DPS-150 protection")
                            or (pending.action == "Reset trip" and
                                pending.session.snapshot.profile.family == "FNIRSI_DPS150")):
                        self._dps150_edit_base = self._dps150_displayed = None
                        if pending.action == "Reset trip":
                            self._cc_dirty = False
                binary = pending.session.snapshot.profile.family == "FNIRSI_DPS150"
                suffix = (
                    " · stored V/I verified by readback" if binary and pending.action == "Save"
                    else " · all six groups read; working values unchanged" if binary and pending.action == "Refresh configurations"
                    else " (stored content cannot be independently read)" if pending.action == "Save"
                    else " · check instrument" if pending.action in ("Say Hello", "Say BEEP")
                    else " · 0 V / 0.1 A / output OFF verified" if pending.action == "Refresh configurations"
                    else " · software policy applied" if pending.action == "Set CC protection"
                    else " · verified by readback"
                )
                self._notify(f"{port} · {pending.action} completed{suffix}.")

    def tick(self):
        self.generators.tick()
        snapshots = self.manager.snapshots()
        self._snapshots = {s.port: s for s in snapshots}
        for s in snapshots:
            session = self.manager.get(s.port)
            trip = s.protection.trip_reason if s.protection else None
            if trip and self._last_trip.get(session) != trip:
                self._notify(f"{s.port} · TRIPPED: {trip}. Check output. Reset required.", True)
            self._last_trip[session] = trip
            status_key = (session, s.status)
            if self._last_status.get(s.port) != status_key:
                self._last_status[s.port] = status_key
                if s.status in (SessionStatus.ERROR, SessionStatus.DISCONNECTED):
                    self._unloaded_sessions.discard(session)
                    self._auto_threshold_preferences.pop(session, None)
                    for view in (getattr(session, "channel_views", ()) or (session,)):
                        self._auto_threshold_preferences.pop(view, None)
                        if view.recording.status()[1] or view.recording.event_count():
                            suffix = f"-CH{view.channel_id}" if hasattr(view, "channel_id") else ""
                            self._archives[view] = (view, s.identity.model if s.identity else "Unknown", s.port + suffix)
                if s.status == SessionStatus.READY:
                    # Like the existing memory UX: preselect only on initial
                    # healthy OFF connection. Recall on DPS-150 only copies V/I
                    # and never energizes the output. ON/profile revokes it.
                    if (s.interface == ConnectionInterface.USB and s.state is not None
                            and not s.state.output_enabled and not s.state.faults
                            and s.protection is not None and not s.protection.trip_reason
                            and s.state.regulation_mode == RegulationMode.OFF):
                        self._unloaded_sessions.add(session)
                    if s.error:
                        if s.error.startswith("Auto-refresh skipped"):
                            self._unloaded_sessions.discard(session)
                        self._notify(f"{s.port}: {s.error}", True)
                    else:
                        self._notify(f"{s.port} · {s.identity.model}: connected and initialized.")
                elif s.status == SessionStatus.ERROR:
                    self._notify(f"{s.port}: {s.error or 'Connection failed'} · Check the physical output.", True)
                elif s.status == SessionStatus.DISCONNECTED and not self._closing:
                    self._notify(f"{s.port}: disconnected. Output state is not monitored.")
        self._collect_futures()
        self._collect_ethernet_probe()
        self._reconcile_devices(snapshots)
        self._selection_changed()
        self._reconcile_tasks(snapshots)
        self._populate_ports()
        self._render_selected()
        self._update_log_status()
        if self._profile_close_pending and not self._runs_active():
            self._profile_close_pending = False
            dialogs = (self._profile_dialog, self._sequence_dialog)
            for dialog in dialogs:
                if dialog is not None:
                    dialog.tick()
            results = [d.last_result for d in dialogs if d is not None]
            if any(r and r.off_results and not r.off_verified for r in results):
                self._notify("OUTPUT OFF NOT VERIFIED. Check physical output before closing.", True)
            else:
                QTimer.singleShot(0, self.close)
        if (self._closing and self._ethernet_future is None and not self.generators.entries
                and not any(self.manager.get(s.port).alive for s in snapshots)):
            self.manager.activity_log.stop()
            if not self.manager.activity_log.alive:
                self._shutdown_complete = True
                self.close()

    def _mark_dirty(self, *_):
        self._draft_dirty = True
        self._apply_dirty_style()
        self._update_controls()

    def _apply_dirty_style(self):
        for edit in (self.voltage, self.current):
            set_property(edit, "dirty", self._draft_dirty)

    def _apply_profile_capabilities(self, profile):
        """Update presentation only when the identified profile changes.

        Multi-channel views reuse the same widgets; capabilities are further
        restricted to the controls supported by the active session.
        """
        if profile == self._presentation_profile:
            return
        self._presentation_profile = profile
        cap = profile.capabilities
        channel = profile.primary_channel
        switchable = channel.switchable_range
        self.low.setVisible(switchable and any(r.name == "LOW" for r in channel.ranges))
        self.high.setVisible(switchable and any(r.name == "HIGH" for r in channel.ranges))
        self.range_label.setVisible(switchable)
        # Move the same widgets rather than creating alternate controls:
        # signals, draft values and verification remain unchanged.
        heading = self.output_heading
        heading.removeWidget(self.limits)
        heading.removeWidget(self.applied)
        heading.setHorizontalSpacing(4 if switchable else 18)
        if switchable:
            heading.setColumnStretch(0, 1)
            heading.setColumnStretch(3, 0)
            self.limits.setAlignment(Qt.AlignmentFlag.AlignCenter)
            heading.addWidget(self.applied, 1, 0)
            heading.addWidget(self.limits, 1, 1, 1, 2)
        else:
            heading.setColumnStretch(0, 0)
            heading.setColumnStretch(3, 1)
            self.limits.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            heading.addWidget(self.limits, 0, 1, 1, 2, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            heading.addWidget(self.applied, 1, 0, 1, 4)
        n5700 = profile.family == "N5700"
        self.ovp_enabled.setText("OVP, V")
        self.ocp_enabled.setText("OCP (CC trip)" if n5700 else "OCP, A")
        grid = self.protection_grid
        grid.removeWidget(self.ocp_enabled)
        grid.addWidget(self.ocp_enabled, 2 if n5700 else 1, 1, Qt.AlignmentFlag.AlignVCenter)
        self.memory_card.setVisible(cap.has_memory)
        binary = profile.family == "FNIRSI_DPS150"
        self.dps150_readings.setVisible(binary)
        self.rename_memory.setVisible(binary)
        self.recall_warning.setVisible(not binary)
        self.unloaded.setToolTip(
            "Confirm the output wiring is disconnected before loading new V/I. Refresh only reads memory."
            if binary else "Recall can briefly energize the output. Disconnect load and relay/trigger wiring before recalls or scanning memory.")
        # The memory widgets are shared by all profiles. Keep the DPS-150
        # explanations for its different memory semantics, but clear them
        # when returning to SCPI instruments (including after a USB switch).
        # The SCPI safety warning remains on the unloaded checkbox and icon.
        self.read_memory.setToolTip("Read all 6 groups in one snapshot; no output or setting changes." if binary else "")
        self.save.setToolTip("Save actual working V/I to the selected memory group." if binary else "")
        self.recall.setToolTip("Copy the selected stored V/I to working values; output must be OFF." if binary else "")
        self.hello.setVisible(cap.display_text)
        self.beep.setVisible(cap.beep)
        self.read_error_button.setVisible(profile.family != "FNIRSI_DPS150")
        self.dps150_card.setVisible(profile.family == "FNIRSI_DPS150")
        for widget in (self.hardware_heading, self.auto_thresholds,
                       self.protection_set, self.protection_get):
            widget.setVisible(cap.hardware_protection)
        for widget in (self.ovp, self.ovp_enabled):
            widget.setVisible(cap.ovp)
        # Preserve the familiar disabled OCP N/A fields on the current
        # OVP-only E364xA instruments. No hardware group means no OCP fields.
        self.ocp.setVisible(cap.hardware_protection and profile.family != "N5700")
        self.ocp_enabled.setVisible(cap.hardware_protection)
        for widget in (self.software_heading, self.cc_enabled, self.cc_timeout, self.cc_set):
            widget.setVisible(cap.cc_timeout)
        self.protection_badges["ovp"].setVisible(cap.ovp)
        self.protection_badges["ocp"].setVisible(cap.hardware_protection)
        self.protection_badges["cc"].setVisible(cap.cc_timeout)
        self.protection_badges["unr"].setVisible(n5700)
        self.unr_group.setVisible(n5700)
        self.unr_separator.setVisible(cap.hardware_protection and cap.cc_timeout)
        # With no UNR group, leave the stretch between the dividers.
        for column in (4, 10):
            grid.setColumnStretch(column, 1 if n5700 else 0)
        self.protection_separator.setVisible(cap.hardware_protection and cap.cc_timeout)
        self.controls_layout.invalidate()
        self._fit_control_cards()

    def _render_selected(self):
        self._update_disconnect_button()
        entry = self._selected_generator
        if entry is not None and entry.ready:
            self.stack.setCurrentWidget(entry.scroll)
            self.plot.bind(None)
            return
        session = self._session()
        if session is None or session.snapshot.status != SessionStatus.READY:
            self.stack.setCurrentIndex(0)
            self.plot.bind(None)
            return
        s = session.snapshot
        self.stack.setCurrentIndex(1)
        self._apply_profile_capabilities(s.profile)
        identity, settings = s.identity, session.settings
        title = s.device_name or identity.model
        self.model_label.setText(self.model_label.fontMetrics().elidedText(
            title, Qt.TextElideMode.ElideRight, 178) if s.alias else identity.model)
        self.model_label.setAccessibleName(title)
        channel_id = getattr(session, "channel_id", None)
        self.memory_title.setText("Saved configurations (shared)" if channel_id else "Saved configurations")
        self.unloaded.setText("Both loads && control wiring disconnected" if channel_id else "Load && control wiring disconnected")
        self.channel_label.setVisible(channel_id is not None)
        self.channel_label.setText(getattr(session, "channel_name", ""))
        identity_line = (f"{identity.model} · {s.port} · {identity.manufacturer}" if s.alias else
                         f"{identity.manufacturer} · {s.port}")
        transport_text = ("Ethernet · TCP" if s.interface == ConnectionInterface.ETHERNET else
                          "USB · 115200 baud · 8N1" if s.interface == ConnectionInterface.USB else
                          f"{settings.baudrate} baud · {settings.bytesize}{settings.parity}{settings.stopbits}")
        poll_label = session.poll_mode.value
        self.metadata.setText(f"{identity_line} · {transport_text} · "
                              f"{poll_label} / {session.poll_interval*1000:g} ms")
        self.firmware_label.setText(f"FW {identity.firmware_version}")
        usable = self._usable(s)
        state = s.state
        if s.profile.family == "FNIRSI_DPS150":
            self.protection_card.hide()  # dedicated binary hardware and CC group
            self._render_dps150_protection(s, usable)
        else:
            self._render_protection(session, s)
        tripped = bool(s.protection and s.protection.trip_reason)
        if usable:
            if state.output_enabled and self.unloaded.isChecked():
                self.unloaded.setChecked(False)
            self.metrics["voltage"].setText("—" if s.verification_pending else f"{measured(state.measured_voltage)} V")
            self.metrics["current"].setText("—" if s.verification_pending else f"{measured(state.measured_current)} A")
            self.metrics["power"].setText("—" if s.verification_pending else f"{measured(state.measured_power)} W")
            self.metrics["mode"].setText("TRIPPED" if tripped else state.regulation_mode.value)
            set_property(self.metrics["mode"], "trip", tripped)
            set_property(self.metrics["mode"], "unregulated", not tripped and state.regulation_mode == RegulationMode.UNREGULATED)
            self.output_badge.set_status("TRIPPED" if tripped else "OUTPUT ON" if state.output_enabled else "OUTPUT OFF",
                                         "off" if tripped else "on" if state.output_enabled else "off")
            self.faults.setText(("TRIPPED: " + s.protection.trip_reason +
                                 (" · OFF verified" if s.protection.off_verified and not state.output_enabled
                                  else " · OFF NOT confirmed"))
                                if tripped else "Faults: " + ", ".join(state.faults) if state.faults else "")
            self.faults.setVisible(tripped or bool(state.faults))
            format_set = (lambda x: f"{x:.6f}".rstrip("0").rstrip(".") or "0") if s.interface == ConnectionInterface.USB else fmt
            self.applied.setText(f"Applied: {format_set(state.voltage_setpoint)} V  /  {format_set(state.current_limit)} A")
            if not self._draft_dirty:
                # Qt setText resets the cursor/selection, including while the
                # mouse is held. Do not rewrite identical values every GUI tick.
                for edit, value in ((self.voltage, state.voltage_setpoint),
                                    (self.current, state.current_limit)):
                    text = format_set(value)
                    if edit.text() != text:
                        edit.setText(text)
            low = state.output_range == OutputRange.LOW
            set_property(self.low, "active", low)
            set_property(self.high, "active", not low)
            vmax, imax = self._limits(s)
            self.limits.setText(f"≤ {vmax:g} V / {imax:g} A")
            full = s.full_state_timestamp
            full_age = max(0., (datetime.now(timezone.utc)-full).total_seconds()) if full is not None else 0.
            self.applied.setToolTip(self.applied.text() + "\nLast full setpoint/range readback" + (f": {full.astimezone().isoformat(timespec='seconds')}" if full else ""))
            background = (session.physical_session.instrument_observation if channel_id else None)
            self.sample_status.setText(
                ("Verifying settings and measurements…" if background and background.settings_verification_pending
                 else "Updating measurements…") if s.verification_pending else
                f"{poll_label} · {session.poll_interval*1000:g} ms delay · Sample #{s.samples} · "
                f"{state.timestamp_utc.astimezone().strftime('%H:%M:%S')} · age {self._age(s):.1f} s"
                + (f" · full read {full_age:.1f} s ago" if session.poll_mode == PollingMode.FAST else ""))
        else:
            for value in self.metrics.values():
                value.setText("—")
            self.output_badge.set_status("BUSY" if s.operation else "OUTPUT UNKNOWN",
                                         "busy" if s.operation else "unknown")
            self.faults.hide()
            self.applied.setText("Waiting for verified state")
            self.limits.setText("—")
            set_property(self.low, "active", False)
            set_property(self.high, "active", False)
            self.sample_status.setText("Current measurements unavailable; plot contains historical samples only.")
        self._apply_dirty_style()
        binary_memory = s.profile.family == "FNIRSI_DPS150"
        if binary_memory:
            # Full snapshots arrive every poll. Avoid rebuilding the combo or
            # closing its popup just because the observation timestamp changed.
            names = tuple(self.preset_names.get(s.identity, s.port, n) for n in range(1, 7))
            key = (s.port, s.memory, tuple((r.number, r.voltage, r.current) for r in s.configurations), names)
        else:
            key = (s.port, s.memory, s.configurations)
        if key != self._memory_key:
            previous = self.memory_slot.currentData() if self._memory_key and self._memory_key[0] == s.port else None
            self.memory_slot.blockSignals(True)
            self.memory_slot.clear()
            observed = {record.number: record for record in s.configurations}
            for slot in s.memory:
                name = f"M{slot.number}" if binary_memory else f"Slot {slot.number}"
                if binary_memory and names[slot.number-1]:
                    name += " · " + names[slot.number-1]
                elif slot.name_supported:
                    name += " · " + (slot.name or "Unnamed")
                record = observed.get(slot.number)
                display_value = self._threshold_text if binary_memory else fmt
                values = (f"{display_value(record.voltage)} V / {display_value(record.current)} A"
                          if record else "Unknown")
                range_text = record.output_range.value if record and not binary_memory else ""
                full = " · ".join(x for x in (name, values, range_text) if x)
                self.memory_slot.addItem(full, slot.number)
                i = self.memory_slot.count()-1
                self.memory_slot.setItemData(i, (name, values, range_text), CONFIG_ROLE)
                tooltip = (f"{full}\nLast {'saved' if record.source == 'save' else 'recalled'} values at "
                           f"{record.timestamp_utc.isoformat()} (not a live query of stored contents)."
                           if record else full+"\nStored values have not been read.")
                if binary_memory and record:
                    tooltip = full + "\nActual stored V/I from instrument readback. Custom name is PC-only."

                self.memory_slot.setItemData(i, tooltip, Qt.ItemDataRole.AccessibleDescriptionRole)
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
        self.plot.bind(session, model=s.identity.model,
                       port=f"{s.port}-CH{channel_id}" if channel_id else s.port)
        self._update_controls()

    @staticmethod
    def _limits(s):
        vmax, imax = s.profile.primary_channel.limits(s.state.output_range)
        if s.dps150 is not None:
            # Clamp to rated and live firmware limits without rounding upward.
            vmax, imax = min(vmax, s.dps150.limit_v), min(imax, s.dps150.limit_i)
        return vmax, imax

    def _update_controls(self, *_):
        session = self._session()
        s = session.snapshot if session else None
        profile_owned = self._profile_owns(session)
        idle = (not self._closing and not profile_owned and s is not None and s.status == SessionStatus.READY
                and s.operation is None and s.port not in self._pending)
        usable = idle and self._usable(s)
        valid = usable and not s.verification_pending
        off = valid and not s.state.output_enabled
        p = s.protection if s else None
        tripped = bool(p and p.trip_reason)
        safe_condition = valid and not tripped and not s.state.faults and s.state.regulation_mode != RegulationMode.UNKNOWN
        hw = p.hardware if p else None
        profile = s.profile if s else None
        cap = profile.capabilities if profile else None
        has_memory = bool(cap and cap.has_memory)
        hardware_editable = bool(off and not tripped and hw is not None and cap and cap.hardware_protection)
        for widget in (self.ovp, self.ovp_enabled):
            widget.setEnabled(bool(hardware_editable and cap.ovp))
        n5700 = bool(profile and profile.family == "N5700")
        if n5700:
            self.ovp_enabled.setEnabled(False)
        self.protection_set.setEnabled(hardware_editable)
        self.ocp.setEnabled(bool(hardware_editable and cap.ocp and hw.ocp_current is not None))
        self.ocp_enabled.setEnabled(bool(hardware_editable and cap.ocp and (n5700 or hw.ocp_current is not None)))
        for widget in (self.cc_enabled, self.cc_timeout, self.cc_set):
            widget.setEnabled(bool(valid and not tripped and p and cap and cap.cc_timeout))
        unr_editable = bool(off and not tripped and p and n5700)
        self.unr_enabled.setEnabled(unr_editable)
        self.unr_timeout.setEnabled(unr_editable and self.unr_enabled.isChecked())
        self.unr_retry.setEnabled(unr_editable and self.unr_enabled.isChecked())
        self.auto_thresholds.setEnabled(bool(valid and hw is not None and cap and cap.hardware_protection))
        self.protection_get.setEnabled(bool(valid and hw is not None and cap and cap.hardware_protection))
        dps150 = bool(profile and profile.family == "FNIRSI_DPS150")
        binary_editable = bool(dps150 and cap.binary_thresholds and off and safe_condition and s.dps150 is not None)
        for edit in self.dps150_edits.values():
            edit.setEnabled(binary_editable)
        self.dps150_set.setEnabled(binary_editable)
        self.dps150_get.setEnabled(bool(dps150 and valid and s.dps150 is not None))
        binary_cc = bool(dps150 and valid and p and not tripped and s.dps150 is not None)
        for widget in (self.dps150_cc_enabled, self.dps150_cc_timeout, self.dps150_cc_set):
            widget.setEnabled(binary_cc)
        self.dps150_reset.setEnabled(bool(dps150 and off and tripped and s.dps150 is not None
                                          and s.dps150.protection_code == 0
                                          and s.dps150.mode_raw in (0, 1)))
        self.reset_trip_button.setEnabled(bool(off and tripped and not (n5700 and s.state.faults)))
        self.get.setEnabled(bool(valid))
        slot = self.memory_slot.currentData() is not None
        editable = valid and (off or safe_condition)
        if s and s.interface == ConnectionInterface.USB:
            editable = safe_condition
        for edit in (self.voltage, self.current):
            edit.setEnabled(bool(editable))
        self.apply.setEnabled(bool(editable))
        for b, r in ((self.low, OutputRange.LOW), (self.high, OutputRange.HIGH)):
            supported = bool(profile and profile.primary_channel.switchable_range
                             and any(item.name == r for item in profile.primary_channel.ranges))
            b.setEnabled(bool(supported and off and not tripped and not self._draft_dirty and s.state.output_range != r))
        self.hello.setEnabled(bool(idle and not tripped and cap and cap.display_text))
        self.beep.setEnabled(bool(idle and not tripped and cap and cap.beep))
        # Diagnostics remain available after TRIPPED; no reset or state change.
        self.read_error_button.setEnabled(bool(idle and session and s.interface != ConnectionInterface.USB and hasattr(session, "read_error")))
        set_property(self.power_button, "confirmedPending", bool(usable and s.verification_pending))
        if s is not None and s.operation:
            self._displayed_output_action = None
            text = "Switching…" if s.operation.startswith("Output ") else "Busy"
            self.power_button.update_appearance(text, "busy")
            self.power_button.setEnabled(False)
        elif usable and s.state.output_enabled:
            self._displayed_output_action = False
            self.power_button.update_appearance("Output OFF", "on")
            self.power_button.setEnabled(True)
        elif usable and not s.state.output_enabled:
            self._displayed_output_action = True
            self.power_button.update_appearance("Output ON", "off")
            self.power_button.setEnabled(bool(safe_condition and not self._draft_dirty
                                               and not (dps150 and (self._dps150_edit_base is not None or self._cc_dirty))))
        elif idle:
            # Preserve the earlier safe OFF-only behavior when a sample is stale.
            self._displayed_output_action = False
            self.power_button.update_appearance("Output OFF", "unknown")
            self.power_button.setEnabled(True)
        else:
            self._displayed_output_action = None
            self.power_button.update_appearance("Unavailable", "unknown")
            self.power_button.setEnabled(False)
        self.memory_slot.setEnabled(bool(idle and has_memory))
        self.save.setEnabled(bool(has_memory and off and safe_condition and slot and not self._draft_dirty))
        self.unloaded.setEnabled(bool(idle and has_memory))
        authorized = getattr(session, "physical_session", session) in self._unloaded_sessions
        self.recall.setEnabled(bool(has_memory and authorized and off and not tripped and slot and not self._draft_dirty))
        self.read_memory.setEnabled(bool(has_memory and authorized and off and not tripped and not self._draft_dirty))
        self.rename_memory.setEnabled(bool(dps150 and idle and slot))
        if dps150:
            can_write = bool(cap.binary_presets and off and safe_condition and slot and not self._draft_dirty
                             and s.dps150 is not None)
            self.save.setEnabled(can_write)
            self.recall.setEnabled(can_write and authorized)
            # Reading never changes the output, so it is also available ON
            # and TRIPPED, independent of unloaded confirmation or draft V/I.
            self.read_memory.setEnabled(bool(valid and has_memory))
        if getattr(session, "channel_id", None):
            # Shared memory and per-channel CC are enabled; retain unloaded
            # write policy and independent-channel guard.
            self.hello.setEnabled(bool(self.hello.isEnabled() and off))
            for widget in (self.voltage, self.current, self.apply):
                widget.setEnabled(bool(off and not tripped))
            peers = [v.snapshot for v in session.physical_session.channel_views]
            obs = session.physical_session.instrument_observation
            independent = (obs is not None and obs.tracking_enabled is False and obs.trigger_coupled is False)
            if not independent:
                for widget in (self.voltage, self.current, self.apply, self.low, self.high,
                               self.ovp, self.ovp_enabled, self.protection_set, self.save,
                               self.recall, self.read_memory, self.reset_trip_button):
                    widget.setEnabled(False)
            if off and (not independent or not all(
                    peer.state is not None and peer.protection and not peer.protection.trip_reason
                    and peer.protection.hardware and peer.protection.hardware.ovp_enabled
                    and not peer.state.faults and peer.state.regulation_mode == RegulationMode.OFF
                    for peer in peers)):
                self.power_button.setEnabled(False)

        if profile_owned:
            # All manual control actions are locked, but STOP remains
            # reachable right from the selected device's existing power button.
            self._displayed_output_action = False
            sequence_owned = self._sequence_owns(session)
            text = "STOP SEQUENCE" if sequence_owned else "STOP PROFILE"
            self.power_button.update_appearance(text, "busy")
            self.power_button.setText(text)
            self.power_button.setAccessibleName("Stop power sequence" if sequence_owned else "Stop output profile")
            self.power_button.setEnabled(bool(not self._closing and (
                (sequence_owned and not self._sequence_dialog.stopping)
                or (not sequence_owned and self._profile_dialog and self._profile_dialog.owns(session)))))
            self.disconnect_button.setEnabled(False)

    def _require(self, *, off=False, clean=False, usable=True):
        session = self._session()
        if self._closing or session is None:
            raise ValueError("No active device selected.")
        if self._profile_owns(session):
            raise ValueError("An output profile or power sequence owns this instrument. Stop it first.")
        s = session.snapshot
        if s.status != SessionStatus.READY or s.operation is not None or s.port in self._pending:
            raise ValueError("Selected device is not idle and READY.")
        if usable and (not self._usable(s) or s.verification_pending):
            raise ValueError("No recent verified state. Wait for monitoring.")
        if off and (s.state is None or s.state.output_enabled):
            raise ValueError("Output must be confirmed OFF.")
        if clean and self._draft_dirty:
            raise ValueError("Set edited setpoints or select the device again to discard edits.")
        return session, s

    @staticmethod
    def _require_feature(snapshot, feature):
        if snapshot.profile is None or not getattr(snapshot.profile.capabilities, feature):
            raise ValueError("This function is not supported by the selected instrument.")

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
            session, s = self._require(off=True, clean=True)
            channel = s.profile.primary_channel
            if not channel.switchable_range or not any(r.name == target for r in channel.ranges):
                raise ValueError("The selected output range is not supported.")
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
        if self._profile_owns(self._session()):
            if not enabled and self._sequence_owns(self._session()):
                self._sequence_dialog.request_stop()
            elif not enabled and self._profile_dialog is not None and self._profile_dialog.owns(self._session()):
                self._profile_dialog.request_stop()
            else:
                self._notify("An output profile or power sequence owns this instrument. Stop it first.", True)
            return
        try:
            session, s = self._require(off=enabled, clean=enabled, usable=enabled)
            if enabled:
                if s.profile.family == "FNIRSI_DPS150":
                    if self._dps150_edit_base is not None:
                        raise ValueError("Set edited protection thresholds or press Get to discard them.")
                    if self._cc_dirty:
                        raise ValueError("Apply edited software protection settings before enabling output.")
                state = s.state
                if state.faults or state.regulation_mode == RegulationMode.UNKNOWN:
                    raise ValueError("Enabling blocked by faults or unknown regulation condition.")
                expected_instrument = None
                if getattr(session, "channel_id", None) and not self.demo:
                    expected_instrument = session.physical_session.instrument_observation
                    if expected_instrument is None or expected_instrument.common_output_enabled is not False:
                        raise ValueError("No verified shared OFF state.")
                    lines = ["Both channels will energize together.",
                             "Check BOTH loads and their voltage/current limits.",
                             "CC protection is sampled; it is not a hardware safety guarantee.", ""]
                    for ch in expected_instrument.channels:
                        st, hw = ch.state, ch.protection
                        policy = session.physical_session.channel_view(ch.channel_id).snapshot.protection
                        ovp = f"OVP {fmt(hw.ovp_voltage)} V" if hw.ovp_enabled else "OVP OFF"
                        cc = f"CC {policy.cc_timeout_ms} ms" if policy.cc_enabled else "CC OFF"
                        lines.append(f"CH{ch.channel_id}: {fmt(st.voltage_setpoint)} V / "
                                     f"{fmt(st.current_limit)} A · {st.output_range.value} · {ovp} · {cc}")
                    if not self._confirm("Enable both outputs?", "\n".join(lines)):
                        return
                    again, latest = self._require(off=True, clean=True)
                    if again is not session:
                        raise ValueError("Selected instrument changed; enable cancelled.")
                # A deliberate enable ends the current unloaded-bench authorization.
                self.unloaded.setChecked(False)
                # The dedicated button click is the explicit enable request.
                self._submit(session, "Output ON", lambda: session.set_output(
                    True, confirm_output_on=True, expected_voltage=state.voltage_setpoint,
                    expected_current=state.current_limit, expected_range=state.output_range, auto_record=True,
                    **({"expected_instrument": expected_instrument} if expected_instrument is not None else {})))
            else:
                self._submit(session, "Output OFF", lambda: session.set_output(False))
        except Exception as exc:
            self._notify(str(exc), True)

    def rename_preset(self):
        try:
            session, s = self._require(usable=False)
            if s.profile.family != "FNIRSI_DPS150":
                return
            slot = self.memory_slot.currentData()
            if slot is None:
                raise ValueError("Select a memory group.")
            text, accepted = QInputDialog.getText(self, f"Rename M{slot}",
                "Name stored on this PC (blank restores M-number):",
                QLineEdit.EchoMode.Normal, self.preset_names.get(s.identity, s.port, slot) or "")
            if not accepted:
                return
            again, _ = self._require(usable=False)
            if again is not session or self.memory_slot.currentData() != slot:
                raise ValueError("Memory group changed; rename cancelled.")
            self._set_preset_name(session, slot, text)
        except Exception as exc:
            self._notify(str(exc), True)

    def _set_preset_name(self, session, slot, text):
        s = session.snapshot
        if s.profile.family != "FNIRSI_DPS150" or s.status != SessionStatus.READY:
            raise ValueError("DPS-150 session unavailable.")
        name = self.preset_names.set(s.identity, s.port, slot, text)
        if self.theme_settings is not None:
            self.theme_settings.setValue(self._preset_names_settings_key, self.preset_names.serialize())
            self.theme_settings.sync()
            if self.theme_settings.status() != QSettings.Status.NoError:
                self._notify("Name updated for this session; settings could not be saved.", True)
                self._render_selected()
                return
        self._render_selected()
        self._notify(f"{s.port} · M{slot}: {name or f'M{slot}'}.")

    def save_slot(self):
        try:
            session, s = self._require(off=True, clean=True)
            self._require_feature(s, "has_memory")
            slot = self.memory_slot.currentData()
            if slot is None:
                raise ValueError("Select a memory slot.")
            expected = None
            if getattr(session, "channel_id", None):
                expected = session.physical_session.instrument_observation
                details = "\n".join(f"CH{c.channel_id}: {fmt(c.state.voltage_setpoint)} V / "
                    f"{fmt(c.state.current_limit)} A · {c.state.output_range.value} · "
                    f"OVP {'ON' if c.protection.ovp_enabled else 'OFF'} {fmt(c.protection.ovp_voltage)} V"
                    for c in expected.channels)
            else:
                details = f"Voltage: {fmt(s.state.voltage_setpoint)} V · Current limit: {fmt(s.state.current_limit)} A"
            if not self._confirm("Overwrite memory slot",
                f"{s.identity.model} ({s.port}) · Slot {slot}\n\n"
                f"{'Save working V/I and overwrite this group?' if s.profile.family == 'FNIRSI_DPS150' else 'Save the current instrument configuration and overwrite this slot?'}\n"
                f"{details}\nAn unnamed slot may already contain valuable settings."):
                return
            again, latest = self._require(off=True, clean=True)
            if again is not session or self.memory_slot.currentData() != slot or (
                latest.state.output_range, latest.state.voltage_setpoint, latest.state.current_limit
            ) != (s.state.output_range, s.state.voltage_setpoint, s.state.current_limit):
                raise ValueError("Target or displayed settings changed; save cancelled.")
            if s.profile.family == "FNIRSI_DPS150":
                self._require_feature(s, "binary_presets")
                if s.dps150 is None:
                    raise ValueError("No verified memory contents.")
                self._submit(session, "Save", lambda: session.save_slot(slot, confirm_overwrite=True,
                    expected=s.dps150.presets[slot-1],
                    expected_working=(s.state.voltage_setpoint, s.state.current_limit)))
            else:
                self._submit(session, "Save", lambda: session.save_slot(slot, confirm_overwrite=True,
                    **({"expected_instrument": expected} if expected is not None else {})))
        except Exception as exc:
            self._notify(str(exc), True)

    def recall_slot(self):
        try:
            session, s = self._require(off=True, clean=True)
            self._require_feature(s, "has_memory")
            slot = self.memory_slot.currentData()
            if slot is None:
                raise ValueError("Select a memory slot.")
            if getattr(session, "physical_session", session) not in self._unloaded_sessions:
                raise ValueError("Confirm unloaded bench using the checkbox in Saved configurations.")
            if getattr(session, "channel_id", None):
                if not self._confirm("Recall both channels", "The slot restores BOTH channels. Stored OUTPUT ON may briefly energize both. "
                                     "Disconnect both loads and external wiring/sources. Continue?"):
                    return
                again, _ = self._require(off=True, clean=True)
                if (again is not session or self.memory_slot.currentData() != slot
                        or session.physical_session not in self._unloaded_sessions):
                    raise ValueError("Recall target or authorization changed.")
            if s.profile.family == "FNIRSI_DPS150":
                self._require_feature(s, "binary_presets")
                if s.dps150 is None:
                    raise ValueError("No verified memory contents.")
                self._submit(session, "Recall", lambda: session.recall_slots(
                    (slot,), confirm_unloaded=True, display=False, expected=s.dps150.presets[slot-1]), reset_fields=True)
            else:
                self._submit(session, "Recall", lambda: session.recall_slots(
                    (slot,), confirm_unloaded=True, display=self.animate), reset_fields=True)
        except Exception as exc:
            self._notify(str(exc), True)

    def refresh_memory(self):
        try:
            session, s = self._require()
            self._require_feature(s, "has_memory")
            if s.profile.family == "FNIRSI_DPS150":
                self._submit(session, "Refresh configurations", session.refresh_configurations)
                return
            session, s = self._require(off=True, clean=True)
            if getattr(session, "physical_session", session) not in self._unloaded_sessions:
                raise ValueError("Confirm unloaded bench using the checkbox in Saved configurations.")
            self._submit(session, "Refresh configurations", lambda: session.refresh_configurations(
                confirm_unloaded=True, display=self.animate), reset_fields=True)
        except Exception as exc:
            self._notify(str(exc), True)

    def read_error(self):
        try:
            session, _ = self._require(usable=False)
            self._submit(session, "Read error", session.read_error)
        except Exception as exc:
            self._notify(str(exc), True)

    def say_hello(self):
        try:
            session, s = self._require(usable=False)
            self._require_feature(s, "display_text")
            self._submit(session, "Say Hello", session.say_hello)
        except Exception as exc:
            self._notify(str(exc), True)

    def say_beep(self):
        try:
            session, s = self._require(usable=False)
            self._require_feature(s, "beep")
            self._submit(session, "Say BEEP", session.say_beep)
        except Exception as exc:
            self._notify(str(exc), True)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "controls_layout"):
            self._fit_control_cards()
        if hasattr(self, "generators"):
            for entry in self.generators.entries.values():
                entry.panel.fit_width(self.width()-230)
        if hasattr(self, "metrics"):
            size = 17 if self.width() < 900 else 20 if self.width() < self.DEFAULT_WIDTH else 25
            for value in self.metrics.values():
                value.set_preferred_pixels(size)

    def _fit_control_cards(self):
        """Prefer the side-by-side cards, keeping the full safety checkbox text.

        Fonts differ across platforms. At the requested compact startup size,
        try a slightly smaller font for that one long label only when needed;
        if the cards still cannot fit, stack them rather than clip any control.
        """
        available = self.width() - 230 - 20 - 9
        regular = "spacing: 5px;"
        compact = "spacing: 3px; font-size: 11px;"

        if self.memory_card.isHidden():
            self.controls_layout.setDirection(QBoxLayout.Direction.LeftToRight)
            return

        def required_width():
            return (self.output_card.minimumSizeHint().width()
                    + self.memory_card.minimumSizeHint().width()
                    + self.controls_layout.spacing())

        def checkbox_style(style):
            if self.unloaded.styleSheet() != style:
                self.unloaded.setStyleSheet(style)
                self.unloaded.updateGeometry()
                self.unloaded_row.invalidate()
                self.memory_card.layout().invalidate()
                self.memory_card.updateGeometry()

        checkbox_style(regular)
        if available < required_width() and self.width() >= self.DEFAULT_WIDTH:
            checkbox_style(compact)
        fits = available >= required_width()
        if not fits:
            checkbox_style(regular)
        self.controls_layout.setDirection(QBoxLayout.Direction.LeftToRight if fits
                                          else QBoxLayout.Direction.TopToBottom)

    def _runs_active(self):
        return any(d is not None and d.active for d in (self._profile_dialog, self._sequence_dialog))

    def _stop_runs(self):
        for dialog in (self._profile_dialog, self._sequence_dialog):
            if dialog is not None:
                dialog.request_stop()

    def request_app_quit(self):
        if self._runs_active():
            self._stop_runs()
        else:
            self.generators.request_close()
            self.manager.request_close()

    def finish_app_quit(self):
        # Stop both coordinators before waiting; never disconnect their sessions
        # until pending I/O and final OFF attempts have settled.
        self._stop_runs()
        for dialog in (self._profile_dialog, self._sequence_dialog):
            if dialog is not None:
                result = dialog.stop_and_wait()
                if result is not None and result.off_results and not result.off_verified:
                    print("OUTPUT OFF NOT VERIFIED. Check physical output.", file=sys.stderr)
        self.generators.finish()
        self.manager.close()

    def _dispose_graphs(self):
        self.timer.stop()
        self.plot.dispose()
        if self._archive_dialog is not None:
            self._archive_dialog.dispose()
        if self._profile_dialog is not None:
            self._profile_dialog._tick_timer.stop()
        if self._sequence_dialog is not None:
            self._sequence_dialog._timer.stop()

    def closeEvent(self, event):
        if self._shutdown_complete:
            self._dispose_graphs()
            event.accept()
            return
        if self._closing:
            event.ignore()
            return
        if self._runs_active():
            # Do not disconnect participating sessions until both coordinators
            # have settled in-flight work and attempted verified shutdown.
            self._profile_close_pending = True
            self._stop_runs()
            self._notify("Stopping output profiles and sequences before closing...")
            event.ignore()
            return
        active = (bool(self.generators.entries) or self._ethernet_future is not None or self.manager.activity_log.alive
                  or any(self.manager.get(s.port).alive for s in self.manager.snapshots()))
        self._closing = True
        if self.theme_settings is not None:
            self.theme_settings.sync()
        if self._archive_dialog is not None:
            self._archive_dialog.close()
        if self._profile_dialog is not None:
            self._profile_dialog.close()
        if self._sequence_dialog is not None:
            self._sequence_dialog.close()
        self.port_timer.stop()
        self.generators.request_close()
        self.manager.request_close()
        for widget in (self.interface_selector, self.ports, self.ethernet_host, self.ethernet_port,
                       self.connect_button, self.ethernet_connect_button, self.refresh_button,
                       self.disconnect_button, self.settings_button, self.auto_refresh, self.devices, self.appearance, self.log_checkbox, self.events_only_checkbox, self.archives_button, self.profiles_button, self.sequencing_button):
            widget.setEnabled(False)
        self._update_controls()
        self._notify("Closing sessions. Waiting for active operations and connection cleanup...")
        if active:
            event.ignore()
        else:
            self._shutdown_complete = True
            self._dispose_graphs()
            event.accept()
