"""Offscreen end-to-end GUI tests using isolated simulated instruments."""
import os
import unittest
from time import monotonic

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QMessageBox
except ImportError:
    QApplication = None

if QApplication is not None:
    from src.power_supply_control.gui.demo import DEMO_PORTS, DemoTransport
    from src.power_supply_control.gui.theme import apply_theme
    from src.power_supply_control.gui.window import MainWindow
    from src.power_supply_control.sessions import DeviceManager, SessionStatus
    from src.power_supply_control.transport.base import TransportError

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
        self.window = MainWindow(self.manager, lambda: DEMO_PORTS, demo=True)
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
        QTest.qWait(40)

    def field(self, edit, value):
        edit.setFocus()
        edit.selectAll()
        QTest.keyClicks(edit, str(value))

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
        for instrument in self.created.values():
            self.assertFalse(any(c.startswith(("*RCL ", "*SAV ", "OUTP ")) for c in instrument.commands))

    def test_drafts_are_not_overwritten_by_polling_and_apply_is_explicit(self):
        self.ready("COM35")
        w = self.window
        self.field(w.voltage, "3.5")
        self.field(w.current, "0.2")
        QTest.qWait(300)
        self.assertEqual(w.voltage.text(), "3.5")
        self.assertTrue(w.apply.isEnabled())
        self.assertFalse(w.power_button.isEnabled())
        self.assertEqual(self.created["COM35"].voltage, 12)
        self.click(w.apply)
        self.wait(lambda: "Set setpoints completed" in w.notice.text())
        self.assertEqual(self.created["COM35"].voltage, 3.5)
        self.assertEqual(w.voltage.text(), "3.5")
        self.assertTrue(w.apply.isEnabled())
        self.assertFalse(w._draft_dirty)
        self.field(w.voltage, "1000")
        self.click(w.apply)
        self.assertIn("finite values", w.notice.text())
        self.assertEqual(self.created["COM35"].voltage, 3.5)
        self.field(w.voltage, "3.5")
        self.click(w.apply)
        self.wait(lambda: not w._draft_dirty and w.apply.isEnabled())
        self.assertEqual(w.voltage.text(), "3.5")

    def test_range_output_without_dialog_and_live_setpoints(self):
        self.ready("COM35")
        w = self.window
        self.click(w.high)
        self.wait(lambda: self.created["COM35"].range == "HIGH" and w.high.property("active"))
        self.assertEqual(w.power_button.property("action"), "off")
        w._confirm = lambda *args: self.fail("Unexpected confirmation dialog")
        self.click(w.power_button)
        self.wait(lambda: w.output_badge.text() == "OUTPUT ON")
        self.assertTrue(w.voltage.isEnabled())
        self.assertFalse(w.low.isEnabled())
        self.assertFalse(w.save.isEnabled())
        self.assertFalse(w.read_memory.isEnabled())
        self.assertEqual(w.power_button.text(), "Output OFF")
        self.assertEqual(w.power_button.property("action"), "on")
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

    def test_disconnect_dialog_width_and_default(self):
        dialog = self.window._confirmation_box("Disconnect", "Disconnect COM35?")
        try:
            self.assertGreaterEqual(dialog.button(QMessageBox.StandardButton.Yes).minimumWidth(), 110)
            self.assertGreaterEqual(dialog.button(QMessageBox.StandardButton.No).minimumWidth(), 110)
            self.assertIs(dialog.defaultButton(), dialog.button(QMessageBox.StandardButton.No))
        finally:
            dialog.deleteLater()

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
        w._archive_dialog.close()

    def test_stale_state_does_not_display_current_measurements(self):
        self.ready("COM35")
        w = self.window
        w._age = lambda _: 20.0
        w.tick()
        self.assertEqual(w.output_badge.text(), "OUTPUT UNKNOWN")
        self.assertEqual(w.metrics["voltage"].text(), "—")
        self.assertTrue(w.power_button.isEnabled())
        self.assertIs(w._displayed_output_action, False)
        self.assertFalse(w.apply.isEnabled())

    def test_shutdown_waits_and_does_not_turn_off_output(self):
        self.ready("COM35")
        self.ready("COM37")
        self.select("COM35")
        self.click(self.window.power_button)
        self.wait(lambda: self.window.output_badge.text() == "OUTPUT ON")
        self.window.close()
        self.wait(lambda: self.window._shutdown_complete)
        self.assertFalse(self.created["COM35"].open)
        self.assertFalse(self.created["COM37"].open)
        self.assertTrue(self.created["COM35"].output)
        self.assertEqual(self.created["COM35"].commands[-1], "SYST:LOC")


if __name__ == "__main__":
    unittest.main()
