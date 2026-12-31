"""Offscreen end-to-end GUI tests using isolated simulated instruments."""
import os
import json
from dataclasses import replace
from pathlib import Path
import unittest
from unittest.mock import patch
from time import monotonic

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import Qt, QSettings, QPoint
    from tempfile import TemporaryDirectory
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QDialogButtonBox, QBoxLayout, QFileDialog, QWidget, QFrame, QInputDialog, QLabel
except ImportError:
    QApplication = None

if QApplication is not None:
    from src.power_supply_control.gui.demo import DEMO_PORTS, DemoTransport
    from src.power_supply_control.gui.theme import apply_theme, current_theme, themed, POWER, OFF_RED, GREEN, UNKNOWN_GRAY
    from src.power_supply_control.gui.window import MainWindow, SettingsDialog, ConnectionCard
    from src.power_supply_control.gui.widgets import DEVICE_ROLE, TRIP_ROLE, ALIAS_ROLE
    from src.power_supply_control.sessions import PollingMode, FAST_DELAYS_MS, SLOW_DELAYS_MS
    from src.power_supply_control.sessions import DeviceManager, SessionStatus, SessionSnapshot
    from src.power_supply_control.identity import DeviceIdentity
    from src.power_supply_control.transport.base import TransportError
    from src.power_supply_control.registry import RangeLimits, OutputChannelProfile

    class RecordingDemo(DemoTransport):
        def __init__(self, settings):
            super().__init__(settings)
            self.commands = []
            self.fail = False

        def write(self, cmd):
            self.commands.append(cmd)
            super().write(cmd)

        def query(self, cmd):
            self.commands.append(cmd)
            if self.fail:
                raise TransportError("Simulated broken connection")
            return super().query(cmd)


@unittest.skipIf(QApplication is None, "Install PySide6 from requirements.txt for GUI tests.")
class GuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)
        apply_theme(cls.app)

    def setUp(self):
        self.created = {}
        def factory(settings):
            instrument = RecordingDemo(settings)
            self.created[settings.port] = instrument
            return instrument
        self.manager = DeviceManager(transport_factory=factory, poll_interval=0.1)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.log_directory = Path(temp.name)/"logs"
        self.window = MainWindow(self.manager, lambda: DEMO_PORTS, demo=True, log_directory=self.log_directory)
        self.window.animate = False  # Most tests exercise behavior without display dwell.
        self.window._confirm = lambda *args: True
        self.window.show()
        self.addCleanup(self.cleanup)
        QTest.qWait(30)

    def cleanup(self):
        self.window._confirm = lambda *args: True
        self.window.close()
        timeout = monotonic() + 5
        while any(self.manager.get(s.port).alive for s in self.manager.snapshots()) and monotonic() < timeout:
            QTest.qWait(20)
        self.assertEqual(self.manager.close(timeout=2), ())
        QTest.qWait(100)
        self.window.deleteLater()
        QTest.qWait(20)

    def wait(self, predicate, message="GUI condition", timeout=5):
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            if predicate():
                return
            QTest.qWait(20)
        self.fail(f"Timed out: {message}")

    def click(self, widget):
        self.assertTrue(widget.isEnabled(), f"Disabled widget: {widget.text()}")
        QTest.mouseClick(widget, Qt.MouseButton.LeftButton)

    def connect(self, port, *, auto=False):
        if auto is not None:
            self.window.auto_refresh.setChecked(auto)
        index = self.window.ports.findData(port)
        self.assertGreaterEqual(index, 0)
        self.window.ports.setCurrentIndex(index)
        self.click(self.window.connect_button)

    def ready(self, port, *, auto=False):
        self.connect(port, auto=auto)
        self.wait(lambda: port in self.window._device_ports, f"{port} READY")
        self.select(port)
        self.wait(lambda: self.window._usable(self.manager.get(port).snapshot), "usable state")

    def select(self, port):
        row = self.window._device_ports.index(port)
        self.window.devices.setCurrentRow(row)
        self.window.devices.itemClicked.emit(self.window.devices.item(row))
        QTest.qWait(40)

    def field(self, edit, value):
        edit.setFocus()
        edit.selectAll()
        QTest.keyClicks(edit, str(value))

    def test_application_version_visible_independently_of_status(self):
        from src.power_supply_control import __version__

        w = self.window
        for mode in ("light", "dark"):
            w.theme_buttons[mode].click()
            QTest.qWait(40)
            for message, error in (("Connected", False),
                                   ("Connection error. " * 20, True)):
                w._notify(message, error=error)
                QTest.qWait(40)
                self.assertEqual(w.notice.text(), message)
                self.assertEqual(w.version_label.text(), f"v{__version__}")
                self.assertTrue(w.version_label.isVisible())
                self.assertEqual(w.version_label.objectName(), "muted")
                self.assertTrue(w.version_label.alignment() & Qt.AlignmentFlag.AlignRight)
                self.assertGreaterEqual(w.version_label.geometry().left(),
                                        w.notice.geometry().right())
                self.assertGreaterEqual(w.version_label.width(),
                                        w.version_label.sizeHint().width())
        w._notify("Ready")

    def test_read_one_scpi_error_from_selected_device(self):
        w = self.window
        self.ready("COM35")
        instrument = self.created["COM35"]
        original_query = instrument.query
        entries = ['-410,"Query INTERRUPTED"', '+0,"No error"']
        def query(command):
            if command == "SYST:ERR?":
                instrument.commands.append(command)
                return entries.pop(0)
            return original_query(command)
        before = instrument.commands.count("SYST:ERR?")
        with patch.object(instrument, "query", side_effect=query):
            self.click(w.read_error_button)
            self.wait(lambda: "-410 — Query INTERRUPTED" in w.notice.text())
            self.assertEqual(w.notice.objectName(), "error")
            self.wait(w.read_error_button.isEnabled)
            self.click(w.read_error_button)
            self.wait(lambda: "0 — No error" in w.notice.text())
            self.assertEqual(w.notice.objectName(), "success")
        self.assertEqual(instrument.commands.count("SYST:ERR?")-before, 2)
        self.assertEqual(self.manager.get("COM35").snapshot.status, SessionStatus.READY)

    def test_serial_settings_per_port_and_persistence(self):
        w = self.window
        with TemporaryDirectory() as directory:
            settings_path = str(Path(directory)/"serial.ini")
            w.theme_settings = QSettings(settings_path, QSettings.Format.IniFormat)
            dialog = SettingsDialog(w._serial_settings_for("COM35"), w.animate, w)
            try:
                dialog.port_settle.setValue(300)
                dialog.remote_settle.setValue(200)
                dialog.scpi_delay.setValue(25)
                dialog.dtr.setChecked(True)
                selected, *_ = dialog.values()
                w._save_serial_settings("COM35", selected)
            finally:
                dialog.deleteLater()
            self.assertEqual(w._serial_settings_for("COM37").scpi_delay_ms, 0)
            w._serial_settings_by_port.clear()
            w.theme_settings = QSettings(settings_path, QSettings.Format.IniFormat)
            saved = w._serial_settings_for("COM35")
            self.assertEqual((saved.port_settle_ms, saved.remote_settle_ms,
                              saved.scpi_delay_ms, saved.dsrdtr), (300, 200, 25, True))
            self.ready("COM35")
            self.assertEqual(self.manager.get("COM35").settings, saved)
            self.ready("COM37")
            self.assertEqual(self.manager.get("COM37").settings.scpi_delay_ms, 0)
        w.theme_settings = None

    def test_user_instrument_names_and_journal(self):
        w = self.window
        self.ready("COM35")
        self.ready("COM37")
        session = self.manager.get("COM35")
        self.assertEqual(w._selected, "COM37")
        original = session.snapshot.identity
        self.assertEqual(session.snapshot.device_name, original.model)
        with patch.object(QInputDialog, "getText", return_value=("FPGA Core", True)):
            w.rename_instrument(session)
        self.assertEqual(w._selected, "COM37")
        self.assertEqual(session.snapshot.identity, original)
        self.assertEqual(session.snapshot.device_name, "FPGA Core")
        item = w.devices.item(w._device_ports.index("COM35"))
        self.assertEqual(item.data(ALIAS_ROLE), "FPGA Core")
        self.assertIn(original.model, item.text())
        self.select("COM35")
        self.assertEqual(w.model_label.text(), "FPGA Core")
        self.assertIn(original.model, w.metadata.text())
        self.assertIn("COM35", w.metadata.text())
        with patch.object(QInputDialog, "getText", return_value=("ignored", False)):
            w.rename_instrument(session)
        self.assertEqual(session.snapshot.alias, "FPGA Core")
        self.assertIsNone(self.manager.get("COM37").snapshot.alias)
        # Active graph acquisition and identity are unaffected by a rename.
        w.plot.start()
        self.wait(lambda: session.recording.status()[1] > 0)
        w._set_instrument_name(session, "Питание FPGA")
        self.assertTrue(session.recording.status()[0])
        self.assertEqual(session.snapshot.alias, "Питание FPGA")
        w._set_instrument_name(session, None)
        self.assertEqual(session.snapshot.device_name, original.model)
        self.assertIsNone(item.data(ALIAS_ROLE))
        self.assertEqual(w.model_label.text(), original.model)
        self.assertTrue(session.recording.status()[0])
        path = Path(self.manager.activity_log.status.path)
        self.manager.activity_log.stop()
        self.wait(lambda: not self.manager.activity_log.alive)
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        renames = [r for r in records if r["event"] == "device_renamed"]
        self.assertEqual([r["device_name"] for r in renames],
                         ["FPGA Core", "Питание FPGA", original.model])
        self.assertEqual([r["previous_name"] for r in renames],
                         [original.model, "FPGA Core", "Питание FPGA"])
        self.assertTrue(all(r["model"] == original.model and r["port"] == "COM35" for r in renames))
        self.assertTrue(any(r["event"] == "graph_run" and r["device_name"] == "FPGA Core"
                            for r in records))

    def test_user_instrument_names_restored_in_new_window(self):
        w = self.window
        self.ready("COM35")
        with TemporaryDirectory() as folder:
            filename = folder + "/gui.ini"
            w.theme_settings = QSettings(filename, QSettings.Format.IniFormat)
            w._set_instrument_name(self.manager.get("COM35"), "FPGA AUX")
            self.assertIsNotNone(w.theme_settings.value("demo_device_names"))
            self.assertIsNone(w.theme_settings.value("device_names"))
            manager = DeviceManager(transport_factory=DemoTransport, poll_interval=0.1)
            other = MainWindow(manager, lambda: DEMO_PORTS, demo=True,
                               theme_settings=QSettings(filename, QSettings.Format.IniFormat),
                               log_directory=Path(folder)/"logs")
            other.animate = False
            other.show()
            try:
                other.auto_refresh.setChecked(False)
                other.ports.setCurrentIndex(other.ports.findData("COM35"))
                other.connect_button.click()
                self.wait(lambda: "COM35" in other._device_ports)
                self.assertEqual(manager.get("COM35").snapshot.alias, "FPGA AUX")
                self.assertEqual(other.model_label.text(), "FPGA AUX")
                self.assertIn("E3645A", other.metadata.text())
                path = Path(manager.activity_log.status.path)
                manager.activity_log.stop()
                self.wait(lambda: not manager.activity_log.alive)
                records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
                self.assertTrue(any(r["event"] == "identified" and r["device_name"] == "FPGA AUX"
                                    for r in records))
            finally:
                other.close()
                manager.close()
                other.deleteLater()
                QTest.qWait(100)
                w.theme_settings = None

    def test_connection_interface_selector_preserves_serial_workflow(self):
        w = self.window
        selector = w.interface_selector
        self.assertEqual([selector.itemText(i) for i in range(selector.count())],
                         ["RS-232", "Ethernet", "UART", "USB", "Generator"])
        self.assertEqual(w.connection_interface, "RS-232")
        self.assertTrue(selector.model().item(0).isEnabled())
        self.assertTrue(selector.model().item(1).isEnabled())
        self.assertFalse(selector.model().item(2).isEnabled())
        self.assertTrue(selector.model().item(3).isEnabled())
        selector.setCurrentIndex(2)
        self.assertEqual(w.connection_interface, "RS-232")
        self.assertEqual(self.manager.snapshots(), ())
        # The selector and all connection controls fit the existing compact window.
        for width in (980, 850):
            w.resize(width, 700)
            QTest.qWait(40)
            self.assertEqual(w.width(), width)
            for widget in (selector, w.ports, w.refresh_button, w.settings_button,
                           w.connect_button, w.disconnect_button, w.appearance):
                self.assertGreaterEqual(widget.mapTo(w, widget.rect().topLeft()).x(), 0)
                self.assertLess(widget.mapTo(w, widget.rect().topRight()).x(), w.width())
            self.assertEqual(selector.mapTo(w, selector.rect().center()).y(),
                             w.ports.mapTo(w, w.ports.rect().center()).y())
        self.ready("COM35")
        self.assertTrue(w.disconnect_button.isEnabled())
        self.ready("COM37")
        self.assertEqual(set(w._device_ports), {"COM35", "COM37"})
        self.assertEqual(w.connection_interface, "RS-232")

    def test_dps150_usb_demo_manual_control_and_interface_switch(self):
        w = self.window
        # A known USB candidate must not appear in the RS-232 selector.
        w.port_provider = lambda: [*DEMO_PORTS, ("COM29", "USB Serial Device")]
        w.refresh_ports()
        self.assertEqual(w.ports.findData("COM29"), -1)
        self.ready("COM35")
        w.interface_selector.setCurrentIndex(w.interface_selector.findData("USB"))
        self.assertFalse(w.disconnect_button.isEnabled())
        self.assertTrue(w.auto_refresh.isHidden())
        self.assertFalse(w.settings_button.isHidden())
        self.assertEqual(w.ports.currentData(), "COM29")
        from src.power_supply_control.gui.window import DPS150SettingsDialog
        from src.power_supply_control.transport.dps150_transport import DPS150Settings
        dialog = DPS150SettingsDialog(DPS150Settings("COM29"), .5, w)
        dialog.poll_delay.setCurrentIndex(dialog.poll_delay.findData(200))
        dialog.timeout.setValue(1.5)
        configured, delay = dialog.values()
        w._save_dps150_settings("COM29", configured, delay)
        dialog.deleteLater()
        self.ready("COM29", auto=None)
        self.assertEqual(self.manager.get("COM29").poll_interval, .2)
        self.assertEqual(self.manager.get("COM29").settings.response_timeout, 1.5)
        self.assertTrue(w.unloaded.isChecked())
        self.assertFalse(w.memory_card.isHidden())
        self.assertEqual(w.memory_slot.count(), 6)
        self.assertIn("M1", w.memory_slot.currentText())
        self.assertTrue(w.rename_memory.isVisible())
        self.assertTrue(w.read_memory.isEnabled())
        self.assertIn("one snapshot", w.read_memory.toolTip())
        self.assertIn("working V/I", w.save.toolTip())
        self.assertIn("output must be OFF", w.recall.toolTip())
        self.assertTrue(w.protection_card.isHidden())
        self.assertTrue(w.low.isHidden())
        self.assertTrue(w.read_error_button.isHidden())
        self.assertFalse(w.dps150_card.isHidden())
        self.assertIn("Input:", w.dps150_readings.toolTip())
        self.assertTrue(w.dps150_readings.isVisible())
        self.assertFalse(w.dps150_card.isAncestorOf(w.dps150_readings))
        self.field(w.voltage, "3.3")
        self.field(w.current, "0.1")
        self.click(w.apply)
        s = self.manager.get("COM29")
        self.wait(lambda: s.snapshot.operation is None and not w._pending
                  and abs(s.snapshot.state.voltage_setpoint-3.3) < .001)
        w.memory_slot.setCurrentIndex(w.memory_slot.findData(3))
        self.click(w.save)
        self.wait(lambda: not w._pending and abs(s.snapshot.configurations[2].voltage-3.3) < .001
                  and abs(s.snapshot.configurations[2].current-.1) < .001)
        with patch.object(QInputDialog, "getText", return_value=("FPGA test", True)):
            self.click(w.rename_memory)
        self.assertIn("FPGA test", w.memory_slot.currentText())
        self.field(w.voltage, "1")
        self.click(w.apply)
        self.wait(lambda: not w._pending and s.snapshot.state.voltage_setpoint == 1.)
        self.assertTrue(w.recall.isEnabled())
        w.unloaded.setChecked(False)
        self.assertFalse(w.recall.isEnabled())
        w.unloaded.setChecked(True)
        self.click(w.recall)
        self.wait(lambda: not w._pending and abs(s.snapshot.state.voltage_setpoint-3.3)<.001)
        self.assertFalse(s.snapshot.state.output_enabled)
        self.click(w.power_button)
        self.wait(lambda: s.snapshot.state.output_enabled and not w._pending)
        self.assertFalse(w.save.isEnabled())
        self.assertFalse(w.recall.isEnabled())
        self.click(w.read_memory)
        self.wait(lambda: not w._pending)
        self.assertTrue(s.snapshot.state.output_enabled)
        self.assertAlmostEqual(s.snapshot.state.voltage_setpoint, 3.3, places=4)
        self.click(w.power_button)
        self.wait(lambda: not s.snapshot.state.output_enabled and not w._pending)
        self.select("COM35")
        self.assertEqual(w.connection_interface, "RS-232")
        self.assertTrue(w.dps150_card.isHidden())
        self.assertTrue(w.dps150_readings.isHidden())
        self.assertFalse(w.memory_card.isHidden())
        self.assertFalse(w.read_error_button.isHidden())
        for widget in (w.save, w.recall, w.read_memory):
            self.assertEqual(widget.toolTip(), "")
        self.assertIn("energize", w.unloaded.toolTip())
        self.assertFalse(w.recall_warning.isHidden())
        self.select("COM29")
        self.assertEqual(w.connection_interface, "USB")
        self.assertIn("one snapshot", w.read_memory.toolTip())
        self.assertIn("working V/I", w.save.toolTip())
        self.assertIn("output must be OFF", w.recall.toolTip())
        self.assertTrue(w.disconnect_button.isEnabled())
        self.click(w.disconnect_button)
        self.wait(lambda: s.snapshot.status == SessionStatus.DISCONNECTED)
        self.assertEqual(self.manager.get("COM35").snapshot.status, SessionStatus.READY)

    def test_dps150_header_readings_next_to_indicator(self):
        w = self.window
        self.ready("COM35")
        w.interface_selector.setCurrentIndex(w.interface_selector.findData("USB"))
        self.ready("COM29", auto=None)
        s = self.manager.get("COM29").snapshot
        readings = w.dps150_readings
        self.wait(lambda: readings.text().startswith("Input: 24.400 V"))
        self.assertEqual(readings.text(), "Input: 24.400 V\nTemperature: 27.0 °C")
        self.assertTrue(readings.alignment() & Qt.AlignmentFlag.AlignLeft)
        self.assertTrue(readings.isVisible())

        def check_geometry():
            left = readings.mapTo(w, readings.rect().topLeft()).x()
            right = readings.mapTo(w, readings.rect().topRight()).x()
            badge_left = w.output_badge.mapTo(w, w.output_badge.rect().topLeft()).x()
            metadata_right = w.metadata.mapTo(w, w.metadata.rect().topRight()).x()
            self.assertLess(metadata_right, left)
            self.assertGreater(badge_left, right)
            self.assertLessEqual(badge_left - right, 12)
            self.assertLessEqual(abs(readings.mapTo(w, readings.rect().center()).y()
                                    - w.output_badge.mapTo(w, w.output_badge.rect().center()).y()), 2)
            self.assertGreaterEqual(readings.width(), max(
                readings.fontMetrics().horizontalAdvance(line)
                for line in readings.text().splitlines()))
            return left, readings.width()

        for theme in ("light", "dark"):
            w.theme_buttons[theme].click()
            for width in (850, 980, 1220):
                w.resize(width, 700)
                QTest.qWait(60)
                check_geometry()

        # Digit changes or unavailable samples must not move the column.
        # Render copies only; the simulated instrument itself is not changed.
        w.timer.stop()
        try:
            original_geometry = check_geometry()
            changed = replace(s, dps150=replace(s.dps150, input_v=9.9, temperature_c=9.5))
            w._render_dps150_protection(changed, True)
            QTest.qWait(30)
            self.assertEqual(readings.text(), "Input: 9.900 V\nTemperature: 9.5 °C")
            self.assertEqual(check_geometry(), original_geometry)
            w._render_dps150_protection(s, False)
            QTest.qWait(30)
            self.assertEqual(readings.text(), "Input: —\nTemperature: —")
            self.assertEqual(check_geometry(), original_geometry)
        finally:
            w.timer.start()
        self.select("COM35")
        self.assertTrue(readings.isHidden())
        self.select("COM29")
        self.wait(lambda: readings.isVisible() and readings.text().startswith("Input: 24.400 V"))

    def test_dps150_protection_panel_and_edit_lifecycle(self):
        w = self.window
        self.ready("COM35")
        w.interface_selector.setCurrentIndex(w.interface_selector.findData("USB"))
        self.ready("COM29", auto=None)
        s = self.manager.get("COM29")
        w._collapse_dps150(False)
        QTest.qWait(40)
        self.assertTrue(w.protection_card.isHidden())
        self.assertTrue(w.dps150_content.isVisible())
        self.assertIn("Input:", w.dps150_readings.toolTip())
        edits = w.dps150_edits
        self.assertEqual(set(edits), {"ovp_v", "ocp_a", "opp_w", "otp_c", "lvp_v"})
        controls = [*edits.values(), w.dps150_set, w.dps150_get]
        # Every field and both buttons share a horizontal grid row.
        grid = w.dps150_content.layout()
        self.assertEqual({grid.getItemPosition(grid.indexOf(c))[0] for c in controls}, {2})
        for key, value in (("ovp_v", "29.5"), ("ocp_a", "5"), ("opp_w", "145"),
                           ("otp_c", "79"), ("lvp_v", "5.5")):
            self.field(edits[key], value)
        self.assertTrue(w._dps150_edit_base is not None)
        self.assertFalse(w.power_button.isEnabled())
        QTest.qWait(700)  # background polling must not replace a draft
        self.assertEqual(edits["ovp_v"].text(), "29.5")
        self.assertIn("30", w.dps150_badges["ovp_v"].text())
        self.click(w.dps150_set)
        self.wait(lambda: not w._pending and abs(s.snapshot.dps150.opp_w-145)<.001, "binary SET")
        self.assertIsNone(w._dps150_edit_base)
        self.assertIn("29.5", w.dps150_badges["ovp_v"].text())
        self.field(edits["ovp_v"], "20")
        self.click(w.dps150_get)
        self.wait(lambda: not w._pending and edits["ovp_v"].text()=="29.5", "Get discards draft")
        self.assertIsNone(w._dps150_edit_base)
        self.click(w.power_button)
        self.wait(lambda: s.snapshot.state.output_enabled and not w._pending)
        self.assertFalse(w.dps150_set.isEnabled())
        self.assertTrue(w.dps150_get.isEnabled())
        self.assertFalse(edits["ovp_v"].isEnabled())
        self.click(w.power_button)
        self.wait(lambda: not s.snapshot.state.output_enabled and not w._pending)
        self.field(edits["ovp_v"], "20")
        self.select("COM35")
        self.assertTrue(w.dps150_card.isHidden())
        self.assertFalse(w.protection_card.isHidden())
        self.select("COM29")
        self.assertIsNone(w._dps150_edit_base)
        self.assertEqual(edits["ovp_v"].text(), "29.5")

    def test_dps150_cc_and_trip_reset(self):
        w = self.window
        w.interface_selector.setCurrentIndex(w.interface_selector.findData("USB"))
        self.ready("COM29", auto=None)
        s = self.manager.get("COM29")
        w._collapse_dps150(False)
        self.assertTrue(w.dps150_cc_enabled.isChecked())
        self.assertEqual(w.dps150_cc_timeout.value(), 50)
        grid = w.dps150_content.layout()
        controls = [*w.dps150_edits.values(), w.dps150_set, w.dps150_get,
                    w.dps150_cc_timeout, w.dps150_cc_set]
        self.assertEqual({grid.getItemPosition(grid.indexOf(c))[0] for c in controls}, {2})
        w.dps150_cc_timeout.setValue(0)
        self.assertFalse(w.power_button.isEnabled())
        self.click(w.dps150_cc_set)
        self.wait(lambda: not w._pending and s.snapshot.protection.cc_enabled)
        self.assertIn("CC 0 ms", w.dps150_cc_badge.text())
        fake = s._dps150_driver.transport._serial
        self.click(w.power_button)
        self.wait(lambda: s.snapshot.state.output_enabled and not w._pending)
        fake.mode = 0
        self.wait(lambda: s.snapshot.protection.trip_reason == "CC TIMEOUT"
                  and w.dps150_reset.isVisible() and w.dps150_reset.isEnabled())
        self.assertFalse(w.power_button.isEnabled())
        w._collapse_dps150(True)
        self.assertTrue(w.dps150_reset.isVisible())
        self.click(w.dps150_reset)
        self.wait(lambda: not w._pending and not s.snapshot.protection.trip_reason
                  and w.dps150_reset.isHidden())
        self.assertFalse(s.snapshot.state.output_enabled)
        fake.protection = 1
        self.wait(lambda: s.snapshot.protection.trip_reason == "OVP" and w.dps150_reset.isVisible())
        self.assertFalse(w.dps150_reset.isEnabled())
        fake.protection = 0
        self.wait(lambda: w.dps150_reset.isEnabled())
        self.click(w.dps150_reset)
        self.wait(lambda: not w._pending and not s.snapshot.protection.trip_reason)
        self.assertFalse(fake.output)

    def test_dps150_cc_policy_saved_and_restored_in_new_window(self):
        w = self.window
        with TemporaryDirectory() as folder:
            filename = str(Path(folder)/"gui.ini")
            w.theme_settings = QSettings(filename, QSettings.Format.IniFormat)
            w.interface_selector.setCurrentIndex(w.interface_selector.findData("USB"))
            self.ready("COM29", auto=None)
            w._collapse_dps150(False)
            self.assertTrue(w.dps150_cc_enabled.isChecked())
            self.assertEqual(w.dps150_cc_timeout.value(), 50)
            self.click(w.dps150_cc_enabled)
            w.dps150_cc_timeout.setValue(75)
            self.click(w.dps150_cc_set)
            self.wait(lambda: not w._pending and
                      not self.manager.get("COM29").snapshot.protection.cc_enabled)
            self.assertIsNotNone(w.theme_settings.value("demo_dps150_cc_policies"))
            self.assertIsNone(w.theme_settings.value("dps150_cc_policies"))
            # An uncommitted checkbox change must not overwrite the policy.
            self.click(w.dps150_cc_enabled)
            manager = DeviceManager(transport_factory=DemoTransport, poll_interval=.1)
            other = MainWindow(manager, lambda: DEMO_PORTS, demo=True,
                               theme_settings=QSettings(filename, QSettings.Format.IniFormat),
                               log_directory=Path(folder)/"other_logs")
            other.show()
            try:
                other.interface_selector.setCurrentIndex(other.interface_selector.findData("USB"))
                other.ports.setCurrentIndex(other.ports.findData("COM29"))
                other.connect_button.click()
                self.wait(lambda: "COM29" in other._device_ports)
                self.wait(lambda: other._usable(manager.get("COM29").snapshot))
                self.assertFalse(other.dps150_cc_enabled.isChecked())
                self.assertEqual(other.dps150_cc_timeout.value(), 75)
                self.assertEqual(other.dps150_cc_badge.text(), "CC OFF")
            finally:
                other.close()
                manager.close(5)
                other.deleteLater()
                QTest.qWait(100)
                w.theme_settings = None

    def test_ethernet_identification_keeps_serial_session_and_is_demo_only(self):
        from threading import Event
        w = self.window
        self.ready("COM35")
        session = self.manager.get("COM35")
        w.plot.start()
        self.wait(lambda: session.recording.status()[1] > 0)
        before = session.recording.status()[1]
        auto = w.auto_refresh.isChecked()
        selector = w.interface_selector
        selector.setCurrentIndex(selector.findData("Ethernet"))
        self.assertTrue(w.connect_button.isHidden())
        self.assertTrue(w.ethernet_connect_button.isVisible())
        self.assertTrue(w.ports.isHidden())
        self.assertTrue(w.auto_refresh.isHidden())
        self.assertTrue(w.ethernet_host.isVisible())
        self.assertFalse(w.connect_button.isEnabled())
        self.assertFalse(w.disconnect_button.isEnabled())
        self.assertEqual(w.ethernet_port.value(), 5025)
        w.ethernet_host.setText("192.0.2.1")
        self.assertFalse(w.disconnect_button.isEnabled())
        for width in (980, 850):
            w.resize(width, 700)
            QTest.qWait(40)
            self.assertEqual(w.width(), width)
            for widget in (selector, w.ethernet_host, w.ethernet_port,
                           w.ethernet_connect_button, w.disconnect_button, w.appearance):
                self.assertGreaterEqual(widget.mapTo(w, widget.rect().topLeft()).x(), 0)
                self.assertLess(widget.mapTo(w, widget.rect().topRight()).x(), w.width())
        w._identify_ethernet()
        self.wait(lambda: w._ethernet_future is None)
        self.assertIn("N5767A", w.ethernet_status.text())
        self.assertIn("DEMO-LAN", w.ethernet_status.text())
        self.assertFalse(w.disconnect_button.isEnabled())
        w.disconnect_selected()  # Direct invocation is also guarded.
        self.assertEqual(session.snapshot.status, SessionStatus.READY)
        self.assertEqual(w._device_ports, ("COM35",))
        self.assertIs(self.manager.get("COM35"), session)
        self.assertTrue(session.recording.status()[0])
        self.wait(lambda: session.recording.status()[1] > before)
        self.click(w.clear_errors)
        self.assertTrue(w.ethernet_status.isHidden())
        selector.setCurrentIndex(selector.findData("RS-232"))
        self.assertTrue(w.ethernet_host.isHidden())
        self.assertEqual(w.auto_refresh.isChecked(), auto)
        self.assertEqual(w.connect_button.text(), "Connect")
        self.assertTrue(w.ports.isVisible())

    def test_ethernet_identification_async_error_and_shutdown(self):
        from threading import Event
        w = self.window
        w.interface_selector.setCurrentIndex(w.interface_selector.findData("Ethernet"))
        w.ethernet_host.setText("not-an-ip")
        w._identify_ethernet()
        self.assertIsNone(w._ethernet_future)
        self.assertIn("Invalid endpoint", w.ethernet_status.text())
        started, release = Event(), Event()
        self.addCleanup(release.set)
        def slow_probe(settings):
            started.set()
            if not release.wait(2):
                raise TransportError("probe wait expired")
            raise TransportError("Test timeout")
        w._ethernet_probe = slow_probe
        w.ethernet_host.setText("127.0.0.1")
        w._identify_ethernet()
        self.wait(started.is_set)
        self.assertFalse(w.connect_button.isEnabled())
        self.assertIsNotNone(w._ethernet_future)
        self.assertEqual(self.manager.snapshots(), ())
        w.close()
        self.assertFalse(w._shutdown_complete)
        release.set()
        self.wait(lambda: w._shutdown_complete)
        self.assertIsNone(w._ethernet_future)
        self.assertIn("Test timeout", w.ethernet_status.text())

    def test_released_n5767a_gui_connects_without_opt_in(self):
        from src.power_supply_control.gui.demo_n5700 import DemoN5700Transport
        with TemporaryDirectory() as folder:
            manager=DeviceManager(ethernet_transport_factory=DemoN5700Transport)
            w=MainWindow(manager, lambda: [], log_directory=Path(folder)/"logs")
            w.show()
            try:
                w.interface_selector.setCurrentIndex(w.interface_selector.findData("Ethernet"))
                w.ethernet_host.setText("192.0.2.1")
                self.assertTrue(w.ethernet_connect_button.isVisible())
                self.assertTrue(w.ethernet_connect_button.isEnabled())
                w._connect_ethernet()
                self.wait(lambda: "TCP://192.0.2.1:5025" in w._device_ports)
                snapshot = manager.get("TCP://192.0.2.1:5025").snapshot
                self.assertEqual(snapshot.identity.model, "N5767A")
                self.assertNotIn("EXPERIMENTAL", w.firmware_label.text())
            finally:
                w.close()
                manager.close()
                w.deleteLater()
                QTest.qWait(100)

    def test_connection_card_does_not_force_sidebar_overflow(self):
        w = self.window
        endpoint = "TCP://169.254.139.58:5025"
        card = ConnectionCard(endpoint, lambda port: None)
        w.task_layout.insertWidget(0, card)
        try:
            snapshot = SessionSnapshot(endpoint, SessionStatus.CONNECTING,
                                       identity=DeviceIdentity("Agilent Technologies", "N5767A", "SN1", "1"),
                                       operation="Read initial protection")
            card.render(snapshot)
            for mode in ("light", "dark"):
                apply_theme(self.app, mode)
                for width in (980, 850):
                    w.resize(width, 560)
                    QTest.qWait(50)
                    viewport = w.task_scroll.viewport()
                    self.assertLessEqual(w.task_scroll.widget().width(), viewport.width())
                    self.assertLessEqual(card.mapTo(viewport, card.rect().topRight()).x(),
                                         viewport.rect().right())
                    self.assertIn("N5767A", card.title.text())
        finally:
            w.task_layout.removeWidget(card)
            card.deleteLater()
            apply_theme(self.app, "dark")

    def test_both_protection_separators_and_profile_switching(self):
        w = self.window
        self.ready("COM35")
        w._collapse_protection(False)
        self.assertTrue(w.protection_separator.isVisible())
        self.assertTrue(w.unr_separator.isVisible())
        self.assertTrue(w.unr_group.isHidden())
        w.interface_selector.setCurrentIndex(w.interface_selector.findData("Ethernet"))
        w.ethernet_host.setText("192.0.2.1")
        self.click(w.ethernet_connect_button)
        endpoint = "TCP://192.0.2.1:5025"
        self.wait(lambda: endpoint in w._device_ports)
        self.select(endpoint)
        QTest.qWait(40)
        for widget in (w.protection_separator, w.unr_group, w.unr_separator):
            self.assertTrue(widget.isVisible())
        self.assertLess(w.protection_separator.geometry().right(), w.unr_group.geometry().left())
        self.assertLess(w.unr_group.geometry().right(), w.unr_separator.geometry().left())
        self.assertLess(w.unr_separator.geometry().right(), w.software_heading.geometry().left())
        for column in (4, 6, 8, 10):
            self.assertEqual(w.protection_grid.columnStretch(column), 1)
        self.select("COM35")
        self.assertTrue(w.unr_group.isHidden())
        self.assertTrue(w.unr_separator.isVisible())
        self.assertEqual(w.protection_grid.columnStretch(4), 0)
        self.assertEqual(w.protection_grid.columnStretch(10), 0)

    def test_n5700_unr_settings_and_groups(self):
        w = self.window
        w.interface_selector.setCurrentIndex(w.interface_selector.findData("Ethernet"))
        w.ethernet_host.setText("192.0.2.1")
        self.click(w.ethernet_connect_button)
        endpoint = "TCP://192.0.2.1:5025"
        self.wait(lambda: endpoint in w._device_ports)
        self.select(endpoint)
        w._collapse_protection(False)
        QTest.qWait(30)
        self.assertTrue(w.unr_group.isVisible())
        self.assertTrue(w.unr_separator.isVisible())
        self.assertTrue(w.unr_enabled.isChecked())
        self.assertEqual(w.unr_timeout.value(), 500)
        self.assertEqual(w.unr_retry.value(), 20)
        w.unr_timeout.setValue(1200)
        w.unr_retry.setValue(40)
        self.click(w.unr_enabled)
        self.assertFalse(w.unr_timeout.isEnabled())
        self.click(w.cc_set)
        session = self.manager.get(endpoint)
        self.wait(lambda: endpoint not in w._pending)
        policy = session.snapshot.protection.unr_policy
        self.assertEqual((policy.enabled, policy.timeout_ms, policy.retry_delay_ms),
                         (False, 1200, 40))
        self.assertEqual(w.protection_badges["unr"].text(), "UNR OFF")

    def test_ethernet_connect_does_not_show_confirmation(self):
        w = self.window
        w.interface_selector.setCurrentIndex(w.interface_selector.findData("Ethernet"))
        w.ethernet_host.setText("192.0.2.1")
        w.demo = False
        # No real socket; exercise production confirmation path.
        from src.power_supply_control.gui.demo_n5700 import DemoN5700Transport
        with patch.object(w.manager, "connect", wraps=w.manager.connect) as connect,              patch.object(w, "_confirm", side_effect=AssertionError("Unexpected confirmation")):
            with patch.object(w.manager, "_ethernet_transport_factory", DemoN5700Transport):
                self.click(w.ethernet_connect_button)
                self.wait(lambda: "TCP://192.0.2.1:5025" in w._device_ports)
            self.assertEqual(connect.call_count, 1)
        w.demo = True

    def test_n5700_demo_control_and_gui_adaptation(self):
        w=self.window
        self.ready("COM35")
        serial=self.manager.get("COM35")
        w.interface_selector.setCurrentIndex(w.interface_selector.findData("Ethernet"))
        w.ethernet_host.setText("192.0.2.1")
        self.assertTrue(w.ethernet_connect_button.isVisible())
        self.click(w.ethernet_connect_button)
        endpoint="TCP://192.0.2.1:5025"
        self.wait(lambda: endpoint in w._device_ports)
        self.select(endpoint)
        s=self.manager.get(endpoint)
        self.assertEqual(s.snapshot.identity.model,"N5767A")
        self.assertEqual(s.snapshot.state.output_range.value,"FIXED")
        self.assertTrue(w.memory_card.isHidden())
        self.assertTrue(w.low.isHidden())
        self.assertTrue(w.high.isHidden())
        self.assertTrue(w.hello.isHidden())
        self.assertTrue(w.beep.isHidden())
        self.assertTrue(w.ovp_enabled.isChecked())
        self.assertFalse(w.ovp_enabled.isEnabled())
        self.assertTrue(w.ocp.isHidden())
        self.assertTrue(w.ocp_enabled.isEnabled())
        self.assertIn("CC trip",w.ocp_enabled.text())
        self.assertIn("60 V / 25 A",w.limits.text())
        self.assertEqual(w.ovp_enabled.text(), "OVP, V")
        self.assertEqual(w.output_heading.getItemPosition(w.output_heading.indexOf(w.limits)), (0, 1, 1, 2))
        self.assertEqual(w.protection_grid.getItemPosition(w.protection_grid.indexOf(w.ocp_enabled))[:2], (2, 1))
        w._collapse_protection(False)
        for width in (980, 850):
            w.resize(width, 700)
            QTest.qWait(40)
            self.assertEqual(w.width(), width)
            title = w.output_heading.itemAtPosition(0, 0).widget()
            self.assertLessEqual(abs(title.mapTo(w, title.rect().center()).y() -
                                     w.limits.mapTo(w, w.limits.rect().center()).y()), 3)
            self.assertLess(w.limits.mapTo(w, w.limits.rect().topLeft()).x() -
                            title.mapTo(w, title.rect().topRight()).x(), 24)
            self.assertLessEqual(abs(w.ocp_enabled.mapTo(w, w.ocp_enabled.rect().center()).y() -
                                     w.ovp.mapTo(w, w.ovp.rect().center()).y()), 3)
        self.field(w.voltage,"10")
        self.field(w.current,"0.5")
        self.click(w.apply)
        self.wait(lambda: s.snapshot.state.voltage_setpoint==10 and not s.snapshot.verification_pending and not w._draft_dirty)
        self.click(w.power_button)
        self.wait(lambda: s.snapshot.state.output_enabled and not s.snapshot.verification_pending)
        self.wait(lambda: s.recording.status()[1]>1)
        self.assertFalse(serial.snapshot.state.output_enabled)
        self.assertNotRegex(Path(w.plot._suggested_path(".csv")).name, r'[<>:"/\\|?*]')

        self.wait(w.power_button.isEnabled)
        self.click(w.power_button)
        self.wait(lambda: not s.snapshot.state.output_enabled and not s.snapshot.verification_pending)
        with TemporaryDirectory() as folder:
            path=Path(folder)/"network.csv"
            w.plot.stop()
            w.plot.save_csv(path)
            self.assertIn(endpoint,path.read_text(encoding="utf-8-sig"))
        self.select("COM35")
        self.assertTrue(w.memory_card.isVisible())
        self.assertTrue(w.low.isVisible())
        self.assertTrue(w.hello.isVisible())
        self.assertTrue(w.ovp_enabled.isEnabled())
        self.assertEqual(w.ocp_enabled.text(),"OCP, A")
        self.assertEqual(w.output_heading.getItemPosition(w.output_heading.indexOf(w.limits)), (1, 1, 1, 2))
        self.assertEqual(w.protection_grid.getItemPosition(w.protection_grid.indexOf(w.ocp_enabled))[:2], (1, 1))
        self.select(endpoint)
        self.assertEqual(w.protection_grid.getItemPosition(w.protection_grid.indexOf(w.ocp_enabled))[:2], (2, 1))

    def test_disconnect_follows_selected_card_and_matching_interface(self):
        w = self.window
        self.ready("COM35")
        self.ready("COM37")
        serial = self.manager.get("COM35")
        other_serial = self.manager.get("COM37")
        self.select("COM35")
        self.assertIsNone(w.ports.currentData())
        self.assertTrue(w.disconnect_button.isEnabled())
        w.interface_selector.setCurrentIndex(w.interface_selector.findData("Ethernet"))
        self.assertFalse(w.disconnect_button.isEnabled())
        w.ethernet_host.setText("192.0.2.1")
        w._identify_ethernet()  # diagnostic helper (not exposed in toolbar)
        self.wait(lambda: w._ethernet_future is None)
        self.assertFalse(w.disconnect_button.isEnabled())
        w.disconnect_selected()
        self.assertEqual(serial.snapshot.status, SessionStatus.READY)
        self.click(w.ethernet_connect_button)
        endpoint = "TCP://192.0.2.1:5025"
        self.wait(lambda: endpoint in w._device_ports)
        net = self.manager.get(endpoint)
        self.select("COM35")
        self.assertEqual(w.connection_interface, "RS-232")
        self.assertTrue(w.disconnect_button.isEnabled())
        self.assertEqual(net.snapshot.status, SessionStatus.READY)
        self.select(endpoint)
        self.assertTrue(w.disconnect_button.isEnabled())
        for host, port in (("192.0.2.2", 5025), ("192.0.2.1", 5026), ("invalid", 5025)):
            w.ethernet_host.setText(host)
            w.ethernet_port.setValue(port)
            # The address fields are for Connect/Identify, not Disconnect.
            self.assertTrue(w.disconnect_button.isEnabled())
        w.interface_selector.setCurrentIndex(w.interface_selector.findData("RS-232"))
        self.assertFalse(w.disconnect_button.isEnabled())
        w.disconnect_selected()
        self.assertEqual(net.snapshot.status, SessionStatus.READY)
        self.select("COM35")
        self.assertTrue(w.disconnect_button.isEnabled())
        self.click(w.disconnect_button)
        self.wait(lambda: not serial.alive and "COM35" not in w._device_ports)
        self.assertEqual(other_serial.snapshot.status, SessionStatus.READY)
        self.assertEqual(net.snapshot.status, SessionStatus.READY)
        self.select(endpoint)
        self.assertEqual(w.connection_interface, "Ethernet")
        self.assertEqual(w.ethernet_host.text(), "192.0.2.1")
        self.assertTrue(w.disconnect_button.isEnabled())
        self.click(w.disconnect_button)
        self.wait(lambda: not net.alive and endpoint not in w._device_ports)
        self.assertEqual(other_serial.snapshot.status, SessionStatus.READY)
        self.assertFalse(w.disconnect_button.isEnabled())  # only serial card remains
        count = other_serial.snapshot.samples
        self.wait(lambda: other_serial.snapshot.samples > count)

    def test_two_ethernet_sessions_same_address_different_ports(self):
        w = self.window
        w.interface_selector.setCurrentIndex(w.interface_selector.findData("Ethernet"))
        w.ethernet_host.setText("192.0.2.1")
        for port in (5025, 5026):
            w.ethernet_port.setValue(port)
            self.assertTrue(w.ethernet_connect_button.isEnabled())
            self.click(w.ethernet_connect_button)
            key = f"TCP://192.0.2.1:{port}"
            self.wait(lambda: key in w._device_ports)
        a = self.manager.get("TCP://192.0.2.1:5025")
        b = self.manager.get("TCP://192.0.2.1:5026")
        self.select(a.snapshot.port)
        self.assertTrue(w.disconnect_button.isEnabled())
        self.assertEqual(w.ethernet_port.value(), 5025)
        self.click(w.disconnect_button)
        self.wait(lambda: not a.alive and a.snapshot.port not in w._device_ports)
        self.assertEqual(b.snapshot.status, SessionStatus.READY)
        self.assertTrue(w.disconnect_button.isEnabled())  # remaining selected LAN card
        self.assertTrue(w.ethernet_connect_button.isEnabled())  # toolbar on now-free 5025
        w.ethernet_port.setValue(5025)
        self.assertTrue(w.disconnect_button.isEnabled())
        self.assertTrue(w.ethernet_connect_button.isEnabled())  # 5025 now free
        self.click(w.disconnect_button)
        self.wait(lambda: not b.alive and w.devices.count() == 0)
        self.assertFalse(w.disconnect_button.isEnabled())

    def test_ethernet_endpoint_persistence_without_autoconnection(self):
        with TemporaryDirectory() as folder:
            ini = str(Path(folder) / "settings.ini")
            for demo, expected, new in (
                (True, ("", 5025), ("192.0.2.1", 5026)),
                (False, ("", 5025), ("2001:db8::1", 5030)),
                (True, ("192.0.2.1", 5026), ("192.0.2.2", 5027)),
                (False, ("2001:db8::1", 5030), ("2001:db8::2", 5031)),
            ):
                manager = DeviceManager(transport_factory=RecordingDemo)
                settings = QSettings(ini, QSettings.Format.IniFormat)
                settings.setValue("log_to_file", False)
                w = MainWindow(manager, lambda: DEMO_PORTS, demo=demo, theme_settings=settings)
                try:
                    w.show()
                    w.interface_selector.setCurrentIndex(w.interface_selector.findData("Ethernet"))
                    self.assertEqual((w.ethernet_host.text(), w.ethernet_port.value()), expected)
                    self.assertFalse(w.disconnect_button.isEnabled())
                    w.ethernet_host.setText(new[0])
                    w.ethernet_port.setValue(new[1])
                    self.assertEqual(manager.snapshots(), ())
                    self.assertIsNone(w._ethernet_future)
                finally:
                    w.close()
                    manager.close()
                    w.deleteLater()
                    QTest.qWait(20)

    def test_profile_presentation_and_existing_device_switching(self):
        self.ready("COM35")
        w = self.window
        w._collapse_protection(False)
        existing = self.manager.get("COM35").snapshot.profile
        self.assertTrue(w.memory_card.isVisible())
        self.assertTrue(w.low.isVisible())
        self.assertTrue(w.hello.isVisible())
        self.assertTrue(w.beep.isVisible())
        self.assertEqual(w.ocp.text(), "N/A")
        self.assertFalse(w.ocp.isEnabled())
        # Exercise pure presentation on a future profile, never connect it.
        future = replace(existing, model="UI_FIXTURE",
            channels=(OutputChannelProfile("1", (RangeLimits("FIXED", 28, 2),)),),
            capabilities=replace(existing.capabilities, memory_slots=0,
                memory_names=False, display_text=False, beep=False, ovp=False, ocp=False))
        before = tuple(self.created["COM35"].commands)
        w._apply_profile_capabilities(future)
        for widget in (w.memory_card, w.low, w.high, w.range_label, w.hello, w.beep,
                       w.hardware_heading, w.ovp, w.ocp, w.protection_set, w.protection_get):
            self.assertTrue(widget.isHidden())
        self.assertTrue(w.software_heading.isVisible())
        self.assertTrue(w.cc_timeout.isVisible())
        w._apply_profile_capabilities(existing)
        # No setting commands may be emitted by capability presentation.
        self.assertFalse(any(x.startswith(("APPL ", "VOLT ", "CURR ", "OUTP ", "*RCL", "*SAV"))
                             for x in self.created["COM35"].commands[len(before):]))
        self.ready("COM37")
        self.assertTrue(w.memory_card.isVisible())
        self.assertTrue(w.low.isVisible())
        self.assertTrue(w.hello.isVisible())
        self.assertTrue(w.ocp.isEnabled())
        self.select("COM35")
        self.assertFalse(w.ocp.isEnabled())
        self.assertEqual(w.ocp.text(), "N/A")
        self.assertEqual(w._presentation_profile, existing)

    def test_get_and_compact_protection_controls(self):
        self.ready("COM35")
        w = self.window
        s = self.manager.get("COM35")
        d = self.created["COM35"]
        self.field(w.voltage, "20")
        self.field(w.current, "1")
        n = len(d.commands)
        self.click(w.get)
        self.wait(lambda: not w._draft_dirty and w.get.isEnabled())
        self.assertEqual((w.voltage.text(), w.current.text()), ("12", "0.5"))
        self.assertFalse(any(c.startswith(("APPL ", "VOLT ", "CURR ", "OUTP ")) for c in d.commands[n:]))
        self.assertTrue(w.protection_content.isHidden())
        self.click(w.protection_toggle)
        self.assertFalse(w.protection_content.isHidden())
        self.assertTrue(w.cc_enabled.isChecked())
        self.assertEqual(w.cc_timeout.value(), 10)
        self.assertFalse(w.ocp.isEnabled())
        self.assertEqual(w.ocp.text(), "N/A")
        self.field(w.ovp, "15")
        self.click(w.ovp_enabled)
        self.click(w.protection_set)
        self.wait(lambda: not w._protection_dirty and w.protection_set.isEnabled())
        self.assertTrue(s.snapshot.protection.hardware.ovp_enabled)
        self.assertEqual(d.ovp, 15)
        self.assertEqual(w.voltage.width(), w.current.width())
        self.assertLessEqual(w.metrics["voltage"].parentWidget().height(), 65)
        self.ready("COM37")
        self.assertTrue(w.ocp.isEnabled())
        self.assertFalse(w.ovp_enabled.isChecked())
        self.assertEqual(w.cc_timeout.value(), 10)

    def test_independent_output_and_protection_drafts(self):
        self.ready("COM37")
        w = self.window
        d = self.created["COM37"]
        self.click(w.protection_toggle)
        self.assertEqual(w.protection_badges["ovp"].text(), "OVP OFF")
        self.assertEqual(w.protection_badges["ocp"].text(), "OCP OFF")
        self.assertEqual(w.protection_badges["cc"].text(), "CC 10 ms")
        old = (d.ovp, d.ocp)
        self.field(w.voltage, "4.5")
        self.field(w.current, ".15")
        n = len(d.commands)
        self.click(w.apply)
        self.wait(lambda: not w._draft_dirty and w.apply.isEnabled())
        self.assertEqual((w.ovp.text(), w.ocp.text()), ("5", "0.15"))
        self.assertEqual((d.ovp, d.ocp), old)
        self.assertTrue(w._protection_dirty)
        self.assertEqual(w.protection_badges["ovp"].text(), "OVP OFF")
        self.assertFalse(any(c.startswith(("VOLT:PROT", "CURR:PROT")) for c in d.commands[n:]))
        self.click(w.ovp_enabled)
        self.click(w.ocp_enabled)
        self.assertTrue(w.apply.isEnabled())
        self.click(w.protection_set)
        self.wait(lambda: not w._protection_dirty and w.protection_set.isEnabled())
        self.assertEqual((d.ovp, d.ocp), (5, .15))
        self.assertEqual(w.protection_badges["ovp"].text(), "OVP 5 V")
        self.assertEqual(w.protection_badges["ocp"].text(), "OCP 0.15 A")
        self.click(w.auto_thresholds)
        self.field(w.voltage, "4")
        self.click(w.apply)
        self.wait(lambda: not w._draft_dirty and w.apply.isEnabled())
        self.assertEqual(w.ovp.text(), "5")
        self.assertFalse(w.auto_thresholds.isChecked())
        self.field(w.ovp, "18")
        self.click(w.get)
        self.wait(lambda: w.get.isEnabled())
        self.assertEqual(w.ovp.text(), "18")
        self.click(w.protection_get)
        self.wait(lambda: not w._protection_dirty and w.protection_get.isEnabled())
        self.assertEqual(w.ovp.text(), "5")
        self.assertFalse(w.auto_thresholds.isChecked())
        self.click(w.protection_toggle)
        self.assertTrue(w.protection_content.isHidden())
        self.assertTrue(w.protection_badges["ovp"].isVisible())

    def test_protection_collapse_preference_restored_both_states(self):
        with TemporaryDirectory() as folder:
            filename = folder + "/gui.ini"
            for initial in (False, True):
                settings = QSettings(filename, QSettings.Format.IniFormat)
                self.window.theme_settings = settings
                self.window._collapse_protection(initial)
                settings.sync()
                manager = DeviceManager(transport_factory=DemoTransport)
                other = MainWindow(manager, lambda: DEMO_PORTS, demo=True,
                                   theme_settings=QSettings(filename, QSettings.Format.IniFormat),
                                   log_directory=Path(folder)/"logs")
                try:
                    self.assertEqual(other.protection_content.isHidden(), initial)
                    self.assertEqual(other.protection_toggle.arrowType(),
                                     Qt.ArrowType.RightArrow if initial else Qt.ArrowType.DownArrow)
                    other._collapse_protection(not initial)
                    settings.sync()
                    self.assertEqual(settings.value("protection_collapsed", type=bool), not initial)
                finally:
                    other.close()
                    manager.close()
                    other.deleteLater()
                    QTest.qWait(30)
            self.window.theme_settings = None

    def test_trip_visible_when_protection_collapsed_and_reset_off(self):
        self.ready("COM35")
        w = self.window
        s = self.manager.get("COM35")
        d = self.created["COM35"]
        self.assertTrue(w.protection_content.isHidden())
        self.click(w.power_button)
        self.wait(lambda: d.output)
        d.resistance_override = 2
        self.wait(lambda: w.metrics["mode"].text() == "TRIPPED" and not d.output)
        self.assertFalse(w.power_button.isEnabled())
        self.assertTrue(w.reset_trip_button.isVisible())
        self.assertIn("TRIPPED", w.devices.item(0).data(DEVICE_ROLE)[2])
        self.assertEqual(w.devices.item(0).data(TRIP_ROLE),
                         ("CC PROTECTION TRIPPED", "Output OFF · confirmed", True))
        self.assertGreater(w.devices.item(0).sizeHint().height(), 83)
        self.click(w.reset_trip_button)
        self.wait(lambda: s.snapshot.protection.trip_reason is None and w.power_button.isEnabled())
        self.assertFalse(d.output)
        self.assertIsNone(w.devices.item(0).data(TRIP_ROLE))

    def test_settings_delay_lists_and_new_session_independence(self):
        w = self.window
        dialog = SettingsDialog(w.settings, True, w)
        self.assertEqual(dialog.poll_mode.currentData(), PollingMode.SLOW)
        self.assertEqual(dialog.poll_delay.currentData(), 1000)
        self.assertEqual(tuple(dialog.poll_delay.itemData(i) for i in range(dialog.poll_delay.count())), SLOW_DELAYS_MS)
        dialog.poll_mode.setCurrentIndex(dialog.poll_mode.findData(PollingMode.FAST))
        self.assertEqual(tuple(dialog.poll_delay.itemData(i) for i in range(dialog.poll_delay.count())), FAST_DELAYS_MS)
        self.assertEqual(dialog.poll_delay.currentData(), 250)
        dialog.poll_delay.setCurrentIndex(dialog.poll_delay.findData(20))
        w.settings, w.animate, w.poll_mode, w.poll_interval = dialog.values()
        w.animate = False
        self.ready("COM35")
        dialog.poll_mode.setCurrentIndex(dialog.poll_mode.findData(PollingMode.SLOW))
        w.settings, w.animate, w.poll_mode, w.poll_interval = dialog.values()
        w.animate = False
        self.ready("COM37")
        a,b = self.manager.get("COM35"), self.manager.get("COM37")
        self.assertEqual((a.poll_mode, a.poll_interval), (PollingMode.FAST, .02))
        self.assertEqual((b.poll_mode, b.poll_interval), (PollingMode.SLOW, 1.))
        dialog.deleteLater()

    def test_device_cards_show_live_measurements_on_inactive_device_and_when_off(self):
        w = self.window
        self.ready("COM35")
        a = self.manager.get("COM35")
        self.assertEqual(w.devices.item(0).data(DEVICE_ROLE)[4:], ("0.000 V", "0.000 A"))
        st = a.snapshot.state
        a.set_output(True, confirm_output_on=True, expected_voltage=st.voltage_setpoint,
                     expected_current=st.current_limit, expected_range=st.output_range).result(2)
        self.ready("COM37")
        self.select("COM37")
        self.wait(lambda: w.devices.item(0).data(DEVICE_ROLE)[4] == "12.000 V")
        old = w.devices.item(0).data(DEVICE_ROLE)[4:]
        a.set_setpoints(voltage=4, current=.2, allow_live=True).result(2)
        self.wait(lambda: w.devices.item(0).data(DEVICE_ROLE)[4] == "4.000 V")
        self.assertNotEqual(w.devices.item(0).data(DEVICE_ROLE)[4:], old)
        self.assertEqual(w._selected, "COM37")
        a.set_output(False).result(2)
        self.wait(lambda: w.devices.item(0).data(DEVICE_ROLE)[4:] == ("0.000 V", "0.000 A"))

    def test_narrow_window_and_compact_buttons(self):
        w = self.window
        self.ready("COM35")
        w.resize(1220, 890)
        QTest.qWait(80)
        w.plot.mode.setCurrentIndex(w.plot.mode.findData("last"))
        QTest.qWait(50)
        hello_width = w.hello.width()
        beep_width = w.beep.width()
        self.assertLessEqual(w.hello.height(), 31)
        self.assertLessEqual(w.beep.height(), 31)
        self.assertEqual(w.power_button.height(), 108)
        self.assertEqual((w.output_badge.width(), w.output_badge.height()), (30, 30))
        self.assertEqual((w.voltage.width(), w.current.width(), w.apply.width()), (86, 86, 52))
        self.assertEqual(w.read_memory.text(), "Refresh")
        self.assertLess(w.metrics["mode"].parentWidget().width(), w.metrics["power"].parentWidget().width())
        self.assertEqual(w.power_button.width(), 125)
        self.assertEqual(w.output_badge.toolTip(), "OUTPUT OFF")
        self.assertEqual(w.output_badge.grab().toImage().pixelColor(15, 15).name(), themed(OFF_RED))
        for widget in (w.plot.run_button, w.plot.stop_button, w.plot.clear_button):
            self.assertFalse(widget.icon().isNull())
            self.assertLessEqual(widget.height(), 31)
        w.resize(1024, 720)
        QTest.qWait(80)
        self.assertEqual(w.controls_layout.direction(), QBoxLayout.Direction.LeftToRight)
        self.assertEqual(w.output_card.y(), w.memory_card.y())
        self.assertLess(w.applied.mapTo(w, w.applied.rect().center()).y(),
                        w.voltage.mapTo(w, w.voltage.rect().center()).y())
        w.resize(850, 720)
        QTest.qWait(100)
        self.assertEqual(w.width(), 850)
        self.assertLessEqual(w.hello.width(), 125)
        self.assertLessEqual(w.beep.width(), 125)
        self.assertLessEqual(w.apply.width(), 125)
        self.assertLessEqual(w.stack.currentWidget().widget().width(), w.stack.currentWidget().viewport().width())
        # Test every filter at narrow width, including the date selectors.
        for mode in ("range", "all", "last"):
            w.plot.mode.setCurrentIndex(w.plot.mode.findData(mode))
            QTest.qWait(40)
            self.assertLessEqual(w.stack.currentWidget().widget().width(), w.stack.currentWidget().viewport().width())
            self.assertLess(w.plot.save_csv_button.mapTo(w.plot, w.plot.save_csv_button.rect().topRight()).x(), w.plot.width())
        w.resize(1220, 890)
        QTest.qWait(100)
        self.assertEqual(w.hello.width(), hello_width)
        self.assertEqual(w.beep.width(), beep_width)

    def test_compact_start_header_and_adaptive_metric_fonts(self):
        w = self.window
        screen = w.screen().availableGeometry()
        self.assertEqual(w.width(), max(850, min(980, screen.width() - 20)))
        self.assertEqual(w.height(), max(560, min(700, screen.height() - 55)))
        w.resize(980, 700)
        self.ready("COM35")
        QTest.qWait(100)
        self.assertEqual((w.width(), w.height()), (980, 700))
        self.assertEqual(w.controls_layout.direction(), QBoxLayout.Direction.LeftToRight)
        self.assertEqual(w.output_card.y(), w.memory_card.y())
        self.assertEqual(w.metadata.toolTip(),
                         "Agilent Technologies · COM35 · 9600 baud · 8N2 · SLOW / 100 ms")
        self.assertEqual(w.firmware_label.toolTip(), "FW DEMO")
        self.assertEqual(w.firmware_label.text(), "FW DEMO")
        self.assertNotIn("FW", w.metadata.text())
        center = lambda x: x.mapTo(w, x.rect().center()).y()
        self.assertLess(center(w.metadata), center(w.firmware_label))
        for widget in (w.hello, w.beep, w.output_badge):
            self.assertLessEqual(abs(center(widget) - center(w.model_label)), 2)
        for width, size in ((980, 25), (920, 20), (850, 17), (980, 25)):
            w.resize(width, 700)
            QTest.qWait(80)
            self.assertEqual(w.width(), width)
            for value in w.metrics.values():
                self.assertEqual(value.font().pixelSize(), size)
            detail = w.stack.currentWidget()
            self.wait(lambda: detail.widget().width() <= detail.viewport().width(),
                      f"detail panel reflows at {width}px", timeout=2)
        mode = w.metrics["mode"]
        self.window.timer.stop()
        try:
            mode.setText("UNREGULATED")
            self.assertLess(mode.font().pixelSize(), 25)
            self.assertLessEqual(mode.fontMetrics().horizontalAdvance(mode.text()),
                                 mode.contentsRect().width())
            mode.setText("OFF")
            self.assertEqual(mode.font().pixelSize(), 25)
        finally:
            self.window.timer.start()
        self.ready("COM37")
        self.assertIn("COM37", w.metadata.toolTip())
        self.assertNotIn("COM35", w.metadata.toolTip())
        self.assertEqual(w.firmware_label.toolTip(), "FW DEMO")

    def test_output_setpoint_text_bold_in_both_themes(self):
        w = self.window
        self.ready("COM35")
        for mode in ("light", "dark"):
            w.theme_buttons[mode].click()
            QTest.qWait(40)
            self.assertTrue(w.voltage.font().bold())
            self.assertTrue(w.current.font().bold())
            self.assertEqual((w.voltage.width(), w.current.width()), (86, 86))
        self.field(w.voltage, "3.3")
        self.field(w.current, "0.4")
        self.assertTrue(w.voltage.font().bold())
        self.assertTrue(w.current.font().bold())
        self.assertTrue(w.voltage.property("dirty"))
        self.assertTrue(w.current.property("dirty"))
        self.click(w.apply)
        self.wait(lambda: "Set setpoints completed" in w.notice.text())
        self.assertTrue(w.voltage.font().bold())
        self.assertFalse(w.voltage.property("dirty"))

    def test_file_dialog_import_and_requested_tooltips_removed(self):
        w = self.window
        # Daily logging starts without a save dialog.
        with patch.object(QFileDialog, "getSaveFileName", side_effect=AssertionError("No log dialog")):
            self.assertTrue(w.log_checkbox.isChecked())
            self.assertTrue(w.events_only_checkbox.isChecked())
            self.wait(lambda: self.manager.activity_log.status.phase == "running")
        self.assertTrue(w.archives_button.isVisible())
        self.click(w.archives_button)
        self.assertTrue(w._archive_dialog.isVisible())
        self.assertTrue(w._archive_dialog.open_csv_button.isEnabled())
        w._archive_dialog.close()
        self.ready("COM35")
        controls = [w.connect_button, w.disconnect_button, *w.theme_buttons.values(),
                    w.power_button, w.apply, w.voltage, w.current,
                    w.save, w.recall, w.read_memory, w.memory_slot]
        for widget in controls:
            self.assertEqual(widget.toolTip(), "", str(widget))
        self.assertEqual(w.devices.item(0).toolTip(), "")
        for i in range(w.memory_slot.count()):
            self.assertFalse(w.memory_slot.itemData(i, Qt.ItemDataRole.ToolTipRole))
        for widget in w.findChild(QFrame, "sidebar").findChildren(QWidget):
            self.assertEqual(widget.toolTip(), "", str(widget))
        for widget in w.plot.findChildren(QWidget):
            if widget.isVisible():
                self.assertEqual(widget.toolTip(), "", str(widget))
        self.assertIn("Recall may briefly energize", w.auto_refresh.toolTip())
        self.assertIn("energize", w.unloaded.toolTip())

    def test_log_checkbox_stop_and_close_flush(self):
        w = self.window
        self.wait(lambda: self.manager.activity_log.status.phase == "running")
        self.assertTrue(w.log_checkbox.isChecked())
        self.assertTrue(w.events_only_checkbox.isChecked())
        self.ready("COM35")
        path = Path(self.manager.activity_log.status.path)
        self.assertEqual(path.parent, self.log_directory)
        self.assertRegex(path.name, r"^PowerSupplyControl_\d{8}\.jsonl$")
        self.addCleanup(self.manager.activity_log.stop)

        def click_check(widget):
            self.assertTrue(widget.isEnabled())
            QTest.mouseClick(widget, Qt.MouseButton.LeftButton, pos=QPoint(7, widget.height() // 2))

        self.assertFalse(w.plot.running)
        self.field(w.voltage, "2")
        self.click(w.apply)
        self.wait(lambda: "Set setpoints completed" in w.notice.text())
        click_check(w.log_checkbox)
        self.wait(lambda: not self.manager.activity_log.alive and w.log_checkbox.isEnabled())
        prefix = path.read_bytes()
        rows = [json.loads(line) for line in prefix.splitlines()]
        self.assertTrue(any(r["event"] == "command_result" for r in rows))
        self.assertFalse(any(r["event"] == "measurement" for r in rows))
        self.assertEqual(rows[-1]["event"], "log_end")

        click_check(w.events_only_checkbox)  # Standard (still logging off)
        with patch.object(QFileDialog, "getSaveFileName", side_effect=AssertionError("No log dialog")):
            click_check(w.log_checkbox)
            self.wait(lambda: self.manager.activity_log.status.phase == "running")
        self.assertEqual(Path(self.manager.activity_log.status.path), path)
        self.wait(lambda: any(json.loads(line)["event"] == "measurement"
                              for line in path.read_bytes()[len(prefix):].splitlines() if line.endswith(b"}")),
                  "standard measurement in appended daily file")
        w.close()
        self.wait(lambda: w._shutdown_complete)
        self.assertTrue(path.read_bytes().startswith(prefix))
        rows = [json.loads(line) for line in path.read_bytes()[len(prefix):].splitlines()]
        self.assertTrue(any(r["event"] == "session_status" and r["status"] == "DISCONNECTED" for r in rows))
        self.assertEqual(rows[-1]["event"], "log_end")
        self.assertTrue(rows[-1]["complete"])

    def test_graph_collapse_preference_restored_by_new_window(self):
        with TemporaryDirectory() as folder:
            settings = QSettings(folder + "/gui.ini", QSettings.Format.IniFormat)
            w = self.window
            w.theme_settings = settings
            self.assertFalse(w.plot.collapsed)
            w.plot.set_collapsed(True)
            self.assertTrue(settings.value("graphs_collapsed", type=bool))
            manager = DeviceManager(transport_factory=DemoTransport)
            other = MainWindow(manager, lambda: DEMO_PORTS, demo=True, theme_settings=settings,
                               log_directory=Path(folder)/"logs")
            try:
                other.show()
                QTest.qWait(50)
                self.assertTrue(other.plot.collapsed)
                self.assertFalse(other.plot.run_button.isEnabled())
                other.plot.set_collapsed(False)
                self.assertFalse(settings.value("graphs_collapsed", type=bool))
                self.assertTrue(other.log_checkbox.isChecked())
            finally:
                other.close()
                manager.close()
                other.deleteLater()
                QTest.qWait(30)
                w.theme_settings = None

    def test_empty_start_and_two_independent_devices(self):
        w = self.window
        self.assertEqual(self.manager.snapshots(), ())
        self.assertEqual(w.devices.count(), 0)
        self.assertEqual(w.ports.count(), 2)
        self.connect("COM35")
        self.connect("COM37")
        self.wait(lambda: w.devices.count() == 2)
        self.select("COM35")
        self.assertIn("E3645A", w.model_label.text())
        self.assertEqual(w.memory_slot.count(), 5)
        self.assertEqual(w.voltage.text(), "12")
        self.select("COM37")
        self.assertIn("E3634A", w.model_label.text())
        self.assertEqual(w.memory_slot.count(), 3)
        self.assertFalse(w.read_memory.isEnabled())
        self.assertEqual(w.voltage.text(), "5")
        self.assertIsNone(w.ports.currentData())
        self.assertFalse(w.connect_button.isEnabled())
        self.assertTrue(w.disconnect_button.isEnabled())
        for instrument in self.created.values():
            self.assertFalse(any(c.startswith(("*RCL ", "*SAV ", "OUTP ")) for c in instrument.commands))

    def test_drafts_are_not_overwritten_by_polling_and_apply_is_explicit(self):
        self.ready("COM35")
        w = self.window
        old_applied = w.applied.text()
        self.field(w.voltage, "3.5")
        self.field(w.current, "0.2")
        QTest.qWait(300)
        self.assertEqual(w.voltage.text(), "3.5")
        self.assertEqual(w.applied.text(), old_applied)
        self.assertNotIn("unsaved edits", w.applied.text().lower())
        self.assertTrue(w._draft_dirty)
        self.assertTrue(w.voltage.property("dirty"))
        self.assertTrue(w.current.property("dirty"))
        self.assertTrue(w.apply.isEnabled())
        self.assertFalse(w.power_button.isEnabled())
        self.assertEqual(self.created["COM35"].voltage, 12)
        self.click(w.apply)
        self.wait(lambda: "Set setpoints completed" in w.notice.text())
        self.assertEqual(self.created["COM35"].voltage, 3.5)
        self.assertEqual(w.voltage.text(), "3.5")
        self.assertTrue(w.apply.isEnabled())
        self.assertFalse(w._draft_dirty)
        self.assertFalse(w.voltage.property("dirty"))
        self.assertFalse(w.current.property("dirty"))
        self.assertIn("3.5 V", w.applied.text())
        self.assertIn("0.2 A", w.applied.text())
        self.field(w.voltage, "1000")
        self.click(w.apply)
        self.assertIn("finite values", w.notice.text())
        self.assertEqual(self.created["COM35"].voltage, 3.5)
        self.field(w.voltage, "3.5")
        self.click(w.apply)
        self.wait(lambda: not w._draft_dirty and w.apply.isEnabled())
        self.assertEqual(w.voltage.text(), "3.5")

    def test_mouse_drag_selection_survives_polling(self):
        self.ready("COM35")
        w = self.window
        for edit in (w.voltage, w.current):
            original = edit.text()
            y = edit.height() // 2
            QTest.mousePress(edit, Qt.MouseButton.LeftButton, pos=QPoint(10, y))
            QTest.mouseMove(edit, QPoint(edit.width()-5, y))
            QTest.qWait(250)
            QTest.mouseRelease(edit, Qt.MouseButton.LeftButton, pos=QPoint(edit.width()-5, y))
            self.assertTrue(edit.hasSelectedText(), edit.objectName())
            selected = edit.selectedText()
            QTest.qWait(300)
            self.assertEqual(edit.selectedText(), selected)
            self.assertEqual(edit.text(), original)
        w._collapse_protection(False)
        QTest.qWait(40)
        for control in (w.protection_set, w.protection_get, w.cc_set):
            self.assertGreaterEqual(control.width(), 55)

    def test_range_output_without_dialog_and_live_setpoints(self):
        self.ready("COM35")
        w = self.window
        self.click(w.high)
        self.wait(lambda: self.created["COM35"].range == "HIGH" and w.high.property("active"))
        self.assertEqual(w.power_button.property("action"), "off")
        self.assertEqual(w.power_button.text(), "OUTPUT")
        self.assertIn("Output is OFF", w.power_button.accessibleDescription())
        self.assertEqual(w.power_button.toolTip(), "")
        w._confirm = lambda *args: self.fail("Unexpected confirmation dialog")
        self.click(w.power_button)
        self.wait(lambda: w.output_badge.text() == "OUTPUT ON")
        self.assertTrue(w.voltage.isEnabled())
        self.assertFalse(w.low.isEnabled())
        self.assertFalse(w.save.isEnabled())
        self.assertFalse(w.read_memory.isEnabled())
        self.assertEqual(w.power_button.text(), "OUTPUT")
        self.assertEqual(w.power_button.property("action"), "on")
        self.assertIn("Output is ON", w.power_button.accessibleDescription())
        self.assertEqual(w.power_button.toolTip(), "")
        self.assertFalse(w.operation_card.isVisible())
        self.field(w.voltage, "2.5")
        self.field(w.current, "0.3")
        self.click(w.apply)
        self.wait(lambda: "Set setpoints completed" in w.notice.text())
        self.assertTrue(self.created["COM35"].output)
        self.assertEqual((self.created["COM35"].voltage, self.created["COM35"].current), (2.5, .3))
        self.click(w.power_button)
        self.wait(lambda: w.output_badge.text() == "OUTPUT OFF")
        self.assertTrue(w.voltage.isEnabled())
        self.assertEqual(w.power_button.property("action"), "off")
        self.assertFalse(w.operation_card.isVisible())

    def test_output_action_targets_selected_device(self):
        self.ready("COM35")
        self.ready("COM37")
        self.select("COM35")
        w = self.window
        w._confirm = lambda *args: self.fail("Unexpected confirmation dialog")
        self.click(w.power_button)
        self.select("COM37")
        self.wait(lambda: self.created["COM35"].output)
        self.assertFalse(self.created["COM37"].output)

    def test_memory_save_recall_and_cancellation(self):
        self.ready("COM35")
        w = self.window
        w.memory_slot.setCurrentIndex(4)
        w._confirm = lambda *args: False
        self.click(w.save)
        self.assertFalse(w.recall.isEnabled())
        self.assertFalse(any(c.startswith(("*SAV ", "*RCL ")) for c in self.created["COM35"].commands))
        w._confirm = lambda *args: True
        self.click(w.save)
        self.wait(lambda: "Save completed" in w.notice.text())
        self.field(w.voltage, "2")
        self.field(w.current, "0.1")
        self.click(w.apply)
        self.wait(lambda: "Set setpoints completed" in w.notice.text())
        w.unloaded.setChecked(True)
        w._confirm = lambda *args: self.fail("Unexpected recall dialog")
        self.click(w.recall)
        self.wait(lambda: "Recall completed" in w.notice.text())
        instrument = self.created["COM35"]
        self.assertIn("*SAV 5", instrument.commands)
        self.assertIn("*RCL 5", instrument.commands)
        self.assertEqual(instrument.commands[instrument.commands.index("*RCL 5") + 1], "OUTP OFF")
        self.assertEqual(w.voltage.text(), "12")
        self.assertFalse(instrument.output)
        self.assertIn("12 V / 0.5 A", w.memory_slot.currentText())
        self.assertIn("LOW", w.memory_slot.currentText())
        # Set remains available after recall, despite no field edits.
        self.assertFalse(w._draft_dirty)
        self.assertTrue(w.apply.isEnabled())
        n = len(instrument.commands)
        self.click(w.apply)
        self.wait(lambda: "Set setpoints completed" in w.notice.text())
        commands = instrument.commands[n:]
        self.assertIn("APPL 12,0.5", commands)
        self.assertIn("VOLT?", commands)
        self.assertIn("CURR?", commands)
        self.assertFalse(instrument.output)
        self.assertTrue(w.apply.isEnabled())

    def test_refresh_requires_unloaded_checkbox_and_isolated_selection(self):
        self.ready("COM35")
        self.ready("COM37")
        self.select("COM35")
        w = self.window
        self.assertIn("Unknown", w.memory_slot.currentText())
        self.assertFalse(w.read_memory.isEnabled())
        self.assertFalse(any(c.startswith("*RCL ") for c in self.created["COM35"].commands))
        w.unloaded.setChecked(True)
        w._confirm = lambda *args: self.fail("Unexpected refresh dialog")
        self.click(w.read_memory)
        self.select("COM37")
        self.wait(lambda: "Refresh configurations completed" in w.notice.text())
        self.assertIn("Unknown", w.memory_slot.currentText())
        self.assertFalse(any(c.startswith("*RCL ") for c in self.created["COM37"].commands))
        self.select("COM35")
        self.assertNotIn("Unknown", w.memory_slot.currentText())
        self.assertEqual(w.voltage.text(), "0")
        self.assertFalse(self.created["COM35"].output)
        self.assertEqual([c for c in self.created["COM35"].commands if c.startswith("*RCL ")],
                         [f"*RCL {i}" for i in range(1, 6)])

    def test_identification_actions_only_target_selected_device(self):
        self.ready("COM35")
        self.ready("COM37")
        w = self.window
        self.select("COM35")
        self.click(w.hello)
        self.wait(lambda: self.created["COM35"].display == "HELLO WORLD")
        self.select("COM37")
        self.click(w.beep)
        self.wait(lambda: "SYST:BEEP" in self.created["COM37"].commands)
        self.assertEqual(self.created["COM37"].display, "BEEP")
        self.wait(lambda: self.created["COM35"].display == "")
        self.wait(lambda: self.created["COM37"].display == "")
        self.assertNotIn("SYST:BEEP", self.created["COM35"].commands)
        self.assertNotIn('DISP:TEXT "HELLO WORLD"', self.created["COM37"].commands)
        self.assertTrue(all(not instrument.output for instrument in self.created.values()))

    def test_auto_refresh_defaults_to_enabled_for_multiple_connections(self):
        w = self.window
        self.assertTrue(w.auto_refresh.isChecked())
        self.assertTrue(w.auto_refresh_warning.isVisible())
        self.ready("COM35", auto=None)
        self.assertTrue(w.auto_refresh.isChecked())
        self.assertTrue(w.unloaded.isChecked())
        self.assertTrue(w.recall.isEnabled())
        self.assertTrue(w.read_memory.isEnabled())
        self.assertEqual(w.voltage.text(), "0")
        self.assertNotIn("Unknown", w.memory_slot.currentText())
        self.assertEqual(len(self.manager.get("COM35").snapshot.configurations), 5)
        self.ready("COM37", auto=None)
        self.assertTrue(w.auto_refresh.isChecked())
        self.assertTrue(w.unloaded.isChecked())
        self.assertTrue(w.recall.isEnabled())
        self.assertTrue(w.read_memory.isEnabled())
        self.assertNotIn("Unknown", w.memory_slot.currentText())
        self.assertEqual(len(self.manager.get("COM37").snapshot.configurations), 3)
        self.assertEqual(w.voltage.text(), "0")
        self.assertFalse(self.created["COM37"].output)
        w.unloaded.setChecked(False)
        self.assertFalse(w.recall.isEnabled())
        self.select("COM35")
        self.assertTrue(w.unloaded.isChecked())
        self.select("COM37")
        self.assertFalse(w.unloaded.isChecked())

    def test_auto_refresh_can_be_disabled_and_stays_disabled(self):
        w = self.window
        w.auto_refresh.setChecked(False)
        self.assertFalse(w.auto_refresh_warning.isVisible())
        for port in ("COM35", "COM37"):
            self.ready(port, auto=None)
            self.assertFalse(w.auto_refresh.isChecked())
            self.assertFalse(w.unloaded.isChecked())
            self.assertFalse(w.read_memory.isEnabled())
            self.assertIn("Unknown", w.memory_slot.currentText())
            self.assertFalse(any(c.startswith("*RCL ") for c in self.created[port].commands))

    def test_disconnect_without_confirmation_preserves_output_and_archives(self):
        self.ready("COM35")
        self.ready("COM37")
        self.select("COM35")
        w = self.window
        a, b = self.manager.get("COM35"), self.manager.get("COM37")
        self.click(w.power_button)
        self.wait(lambda: w.output_badge.text() == "OUTPUT ON")
        self.assertEqual(w.output_badge.grab().toImage().pixelColor(15, 15).name(), themed(GREEN))
        self.wait(lambda: a.recording.status()[1] >= 2)
        w._confirm = lambda *args: self.fail("Disconnect must not show a confirmation dialog")
        self.click(w.disconnect_button)
        self.wait(lambda: w.devices.count() == 1 and "COM35" in w._archives.get(a, (None, "", ""))[2])
        self.assertTrue(self.created["COM35"].output)
        self.assertEqual(self.created["COM35"].commands[-1], "SYST:LOC")
        self.assertFalse(self.created["COM35"].open)
        self.assertFalse(a.recording.status()[0])
        self.assertTrue(w.archives_button.isVisible())
        self.assertEqual(w._selected, "COM37")
        seq = b.snapshot.samples
        self.wait(lambda: b.snapshot.samples > seq)

    def test_compact_connection_dialog(self):
        w = self.window
        for mode in ("dark", "light"):
            w.theme_buttons[mode].click()
            dialog = SettingsDialog(w.settings, True, w)
            dialog.show()
            try:
                QTest.qWait(30)
                self.assertGreaterEqual(dialog.width(), 450)
                self.assertLess(dialog.width(), 500)
                # Section headings and separators are visible in both themes;
                # fields stay aligned and in their intended visual groups.
                headings = [field for field in dialog.findChildren(QLabel)
                            if field.objectName() == "section"]
                self.assertEqual([field.text() for field in headings],
                                 ["Connection", "SCPI communication", "State polling"])
                self.assertEqual(len(dialog.findChildren(QFrame, "settingsDivider")), 3)
                ordered = [headings[0], dialog.baud, dialog.parity, dialog.dtr,
                           dialog.port_settle, dialog.remote_settle,
                           headings[1], dialog.timeout, dialog.scpi_delay,
                           headings[2], dialog.poll_mode, dialog.poll_delay]
                positions = [field.mapTo(dialog, field.rect().center()).y()
                             for field in ordered]
                self.assertTrue(all(a < b for a, b in zip(positions, positions[1:])))
                fields = [dialog.baud, dialog.parity, dialog.port_settle,
                          dialog.remote_settle, dialog.timeout, dialog.scpi_delay,
                          dialog.poll_mode, dialog.poll_delay]
                self.assertEqual(len({field.mapTo(dialog, field.rect().topLeft()).x()
                                      for field in fields}), 1)
                buttons = dialog.findChild(QDialogButtonBox)
                centers = [widget.mapTo(dialog, widget.rect().center()).y() for widget in
                           (dialog.animate, buttons.button(QDialogButtonBox.StandardButton.Ok),
                            buttons.button(QDialogButtonBox.StandardButton.Cancel))]
                self.assertLessEqual(max(centers)-min(centers), 2)
                self.assertLess(buttons.mapTo(dialog, buttons.rect().topRight()).x(), dialog.width())
            finally:
                dialog.close()
                dialog.deleteLater()
        w.theme_buttons["dark"].click()

    def test_clear_errors_does_not_hide_a_new_error(self):
        self.ready("COM35")
        self.created["COM35"].fail = True
        self.wait(lambda: "COM35" in self.window._tasks)
        self.wait(lambda: self.window.clear_errors.isEnabled())
        self.click(self.window.clear_errors)
        QTest.qWait(200)
        self.assertNotIn("COM35", self.window._tasks)
        self.ready("COM35")
        self.created["COM35"].fail = True
        self.wait(lambda: "COM35" in self.window._tasks)
        self.assertTrue(self.window.clear_errors.isEnabled())

    def test_connection_progress_is_model_specific(self):
        w = self.window
        w.animate = True
        self.connect("COM35")
        self.connect("COM37")
        seen = {port: set() for port in ("COM35", "COM37")}
        deadline = monotonic() + 6
        while monotonic() < deadline:
            for s in self.manager.snapshots():
                if s.progress:
                    seen[s.port].add(s.progress.text)
            if w.devices.count() == 2:
                break
            QTest.qWait(30)
        self.assertEqual(w.devices.count(), 2)
        self.assertTrue(any(x.startswith("READING") for x in seen["COM35"]))
        self.assertTrue(any(x.startswith("READING") for x in seen["COM37"]))
        self.assertIn("LOADING.....", seen["COM35"])
        self.assertFalse(any(x.startswith("LOADING") for x in seen["COM37"]))
        self.assertIn('DISP:TEXT "LOADING....."', self.created["COM35"].commands)
        self.assertFalse(any("LOADING" in x for x in self.created["COM37"].commands))

    def test_independent_disconnect_and_explicit_reconnect(self):
        self.ready("COM35")
        self.ready("COM37")
        self.select("COM35")
        w = self.window
        previous = self.manager.get("COM35")
        self.click(w.disconnect_button)
        self.wait(lambda: w.devices.count() == 1 and w.ports.findData("COM35") >= 0)
        self.assertEqual(w._selected, "COM37")
        count = self.manager.get("COM37").snapshot.samples
        self.wait(lambda: self.manager.get("COM37").snapshot.samples > count)
        self.ready("COM35")
        self.assertIsNot(previous, self.manager.get("COM35"))
        self.assertEqual(w.devices.count(), 2)

    def test_link_failure_removes_device_keeps_other_monitoring(self):
        self.ready("COM35")
        self.ready("COM37")
        self.select("COM35")
        self.created["COM35"].fail = True
        self.wait(lambda: self.manager.get("COM35").snapshot.status == SessionStatus.ERROR
                  and "COM35" in self.window._tasks)
        self.assertEqual(self.window._selected, "COM37")
        self.assertEqual(self.window.devices.count(), 1)
        self.assertNotIn("COM35", self.window._device_ports)
        count = self.manager.get("COM37").snapshot.samples
        self.wait(lambda: self.manager.get("COM37").snapshot.samples > count)
        self.assertIn("ERROR", self.window._tasks["COM35"].detail.text())

    def test_graph_recording_independent_and_disconnect_archives_data(self):
        self.ready("COM35")
        self.ready("COM37")
        self.select("COM35")
        w = self.window
        a, b = self.manager.get("COM35"), self.manager.get("COM37")
        self.assertEqual(a.recording.status()[:2], (False, 0))
        self.click(w.plot.run_button)
        self.wait(lambda: a.recording.status()[1] >= 2)
        self.select("COM37")
        self.assertFalse(w.plot.running)
        self.click(w.plot.run_button)
        old_count = a.recording.status()[1]
        self.wait(lambda: b.recording.status()[1] >= 2 and a.recording.status()[1] > old_count)
        self.click(w.plot.stop_button)
        count = b.recording.status()[1]
        seq = b.snapshot.samples
        self.wait(lambda: b.snapshot.samples > seq + 1)
        self.assertEqual(b.recording.status()[1], count)
        self.select("COM35")
        self.assertTrue(w.plot.running)
        self.click(w.disconnect_button)
        self.wait(lambda: "COM35" in w._archives.get(a, (None, "", ""))[2]
                  and w.archives_button.isVisible())
        self.assertFalse(a.recording.status()[0])
        self.click(w.archives_button)
        QTest.qWait(60)
        self.assertTrue(w._archive_dialog.isVisible())
        self.assertEqual(w._archive_dialog.panel.session, a)
        self.assertTrue(w._archive_dialog.panel.save_csv_button.isEnabled())
        self.assertFalse(w._archive_dialog.panel.run_button.isEnabled())
        w.theme_buttons["light"].click()
        self.assertEqual(w._archive_dialog.panel.plots["power"].backgroundBrush().color().name(), "#ffffff")
        w.theme_buttons["dark"].click()
        w.resize(850, 720)
        QTest.qWait(40)
        self.assertLess(w.connection_count.mapTo(w, w.connection_count.rect().topRight()).x(), w.width())
        self.assertLess(w.archives_button.mapTo(w, w.archives_button.rect().topRight()).x(),
                        w.auto_refresh.mapTo(w, w.auto_refresh.rect().topLeft()).x())
        self.assertLess(w.archives_button.mapTo(w, w.archives_button.rect().topLeft()).x(), w.width() * .53)
        w._archive_dialog.close()

    def test_stale_state_does_not_display_current_measurements(self):
        self.ready("COM35")
        w = self.window
        w._age = lambda _: 20.0
        w.tick()
        self.assertEqual(w.output_badge.text(), "OUTPUT UNKNOWN")
        self.assertEqual(w.output_badge.grab().toImage().pixelColor(15, 15).name(), themed(UNKNOWN_GRAY))
        self.assertEqual(w.metrics["voltage"].text(), "—")
        self.assertTrue(w.power_button.isEnabled())
        self.assertIs(w._displayed_output_action, False)
        self.assertFalse(w.apply.isEnabled())

    def test_theme_switch_and_persist_without_disconnect(self):
        self.ready("COM35")
        w = self.window
        session = self.manager.get("COM35")
        w.plot.start()
        self.wait(lambda: session.recording.status()[1] >= 1)
        with TemporaryDirectory() as folder:
            w.theme_settings = QSettings(folder+"/theme.ini", QSettings.Format.IniFormat)
            try:
                original_icon = w.plot.clear_button.icon().cacheKey()
                w.theme_buttons["light"].click()
                self.assertTrue(w.theme_buttons["light"].isChecked())
                self.assertFalse(w.theme_buttons["dark"].isChecked())
                self.assertNotEqual(w.plot.clear_button.icon().cacheKey(), original_icon)
                self.assertEqual(w.output_badge.grab().toImage().pixelColor(15, 15).name(), themed(OFF_RED))
                self.assertEqual(w.metrics["power"].palette().color(w.metrics["power"].foregroundRole()).name(), themed(POWER))
                self.assertEqual(w.plot.curves["power"].opts["pen"].color().name(), themed(POWER))
                self.assertEqual(current_theme(), "light")
                self.assertEqual(w.theme_settings.value("appearance"), "light")
                self.assertEqual(w.plot.plots["power"].backgroundBrush().color().name(), "#ffffff")
                self.assertIs(self.manager.get("COM35"), session)
                self.assertTrue(session.recording.status()[0])
                self.assertFalse(w.save.icon().isNull())
                w.theme_buttons["dark"].click()
                self.assertEqual(current_theme(), "dark")
                self.assertTrue(w.theme_buttons["dark"].isChecked())
                self.assertFalse(w.theme_buttons["light"].isChecked())
                self.assertEqual(w.metrics["power"].palette().color(w.metrics["power"].foregroundRole()).name(), themed(POWER))
                self.assertEqual(w.plot.plots["power"].backgroundBrush().color().name(), "#19212b")
            finally:
                apply_theme(self.app, "dark")
                w.theme_settings = None

    def test_auto_run_captures_verified_off_and_on_and_keeps_running_after_off(self):
        self.ready("COM35")
        self.ready("COM37")
        self.select("COM35")
        w = self.window
        a, b = self.manager.get("COM35"), self.manager.get("COM37")
        self.assertFalse(a.recording.status()[0])
        w.plot.set_collapsed(True)
        self.click(w.power_button)
        self.wait(lambda: w.output_badge.text() == "OUTPUT ON")
        rows = list(a.recording.snapshot().rows())
        self.assertGreaterEqual(len(rows), 2)
        self.assertEqual(rows[0][1], 0.0)
        self.assertGreater(rows[1][1], 0.0)
        self.assertEqual(b.recording.status()[:2], (False, 0))
        self.click(w.power_button)
        self.wait(lambda: w.output_badge.text() == "OUTPUT OFF")
        self.assertTrue(a.recording.status()[0])
        self.assertEqual(list(a.recording.snapshot().rows())[-1][1], 0.)
        self.click(w.plot.stop_button)
        self.assertFalse(a.recording.status()[0])
        w.plot.set_collapsed(False)
        self.assertGreaterEqual(len(w.plot.rows), 3)
        old_count = len(w.plot.rows)
        self.click(w.power_button)
        self.wait(lambda: w.output_badge.text() == "OUTPUT ON")
        self.wait(lambda: a.recording.status()[1] >= old_count + 2)
        self.click(w.plot.stop_button)
        self.assertFalse(a.recording.status()[0])
        self.click(w.power_button)
        self.wait(lambda: w.output_badge.text() == "OUTPUT OFF")
        self.assertFalse(a.recording.status()[0])
        self.assertGreaterEqual(a.recording.status()[1], old_count + 2)

    def test_shutdown_waits_and_does_not_turn_off_output(self):
        self.ready("COM35")
        self.ready("COM37")
        self.select("COM35")
        self.click(self.window.power_button)
        self.wait(lambda: self.window.output_badge.text() == "OUTPUT ON")
        self.window._confirm = lambda *args: self.fail("Close must not ask for confirmation")
        self.window.close()
        self.wait(lambda: self.window._shutdown_complete)
        self.assertFalse(self.created["COM35"].open)
        self.assertFalse(self.created["COM37"].open)
        self.assertTrue(self.created["COM35"].output)
        self.assertEqual(self.created["COM35"].commands[-1], "SYST:LOC")


if __name__ == "__main__":
    unittest.main()
