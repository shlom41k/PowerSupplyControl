"""Mixed-device integration using fake SCPI transports; no real ports."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import unittest
import json
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from threading import Event
from pathlib import Path

from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QSettings
from src.power_supply_control.gui.window import MainWindow
from src.power_supply_control.gui.demo import DemoTransport
from src.power_supply_control.gui.generator_connections import GENERATOR_INTERFACE
from src.power_supply_control.generator_session import GeneratorSession
from src.power_supply_control.sessions import DeviceManager, SessionUnavailable
from src.power_supply_control.transport.serial_transport import SerialSettings
from test_generator_hardware import MemoryTransport


class IntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.manager = DeviceManager(transport_factory=DemoTransport, poll_interval=.1)
        self.fake = MemoryTransport()
        store = QSettings(str(Path(self.tmp.name)/"settings.ini"), QSettings.Format.IniFormat)
        store.setValue("log_to_file", False)
        self.w = MainWindow(self.manager, lambda: [("COM35","PSU"), ("COM25","Generator")],
            demo=True, theme_settings=store, log_directory=self.tmp.name,
            generator_session_factory=lambda settings: GeneratorSession(settings, transport_factory=lambda _: self.fake))
        self.w.show()

    def tearDown(self):
        self.w.finish_app_quit()
        self.w._shutdown_complete = True
        self.w.close()
        self.w.deleteLater()
        self.app.processEvents()
        self.tmp.cleanup()

    def wait(self, predicate):
        deadline = monotonic()+6
        while not predicate() and monotonic()<deadline:
            self.app.processEvents()
            self.w.tick()
            sleep(.005)
        self.assertTrue(predicate())

    def connect_generator(self):
        w = self.w
        w.interface_selector.setCurrentIndex(w.interface_selector.findData(GENERATOR_INTERFACE))
        w.ports.setCurrentIndex(w.ports.findData("COM25"))
        self.assertTrue(w.connect_button.isEnabled())
        self.assertFalse(w.auto_refresh.isVisible())
        config = w._generator_settings_for("COM25")
        self.assertEqual((config.baudrate, config.framing, config.handshake), (115200, "8N1", "DTR/DSR"))
        w.connect_button.click()
        self.wait(lambda: "COM25" in w._device_ports)
        return w.generators.entries["COM25"]

    def select(self, port):
        self.w.devices.setCurrentRow(self.w._device_ports.index(port))
        self.w._user_device_selection()

    def test_arb_from_main_window(self):
        from test_generator_arb_bench import ArbFake
        from src.power_supply_control.arbitrary import ArbKind
        from src.power_supply_control.generator import Waveform
        self.fake = ArbFake()
        entry = self.connect_generator()
        self.select("COM25")
        p = entry.panel
        p.shape.setCurrentIndex(p.shape.findData(Waveform.ARBITRARY.value))
        p.arb_kind.setCurrentIndex(p.arb_kind.findData(ArbKind.CUSTOM.value))
        self.assertTrue(p.set_button.isEnabled())
        p.set_button.click()
        self.wait(lambda: not entry.busy and entry.view.settings.waveform == Waveform.ARBITRARY)
        self.assertEqual(entry.view.settings.arbitrary.kind, ArbKind.CUSTOM)
        self.assertFalse(p._dirty)
        self.assertFalse(p.save_button.isEnabled())
        self.assertTrue(p.arb_copy.isEnabled())
        p.power.click()
        self.wait(lambda: not entry.busy and entry.view.output_enabled)
        self.assertFalse(p.set_button.isEnabled())
        p.power.click()
        self.wait(lambda: not entry.busy and not entry.view.output_enabled)
        p.arb_kind.setCurrentIndex(p.arb_kind.findData("stored:PREVIOUS"))
        p.set_button.click()
        self.wait(lambda: not entry.busy and entry.view.settings.arbitrary.kind == ArbKind.STORED)
        self.assertIn("samples unavailable",p.preview_note.text())
        self.assertTrue(p.save_button.isEnabled())
        self.assertFalse(p.arb_copy.isEnabled())
        self.assertEqual(set(self.fake.nv),{"PREVIOUS"})

    def test_arb_delete_and_refresh_from_main_window(self):
        from unittest.mock import patch
        from PySide6.QtWidgets import QMessageBox
        from test_generator_arb_bench import ArbFake
        from src.power_supply_control.generator import Waveform
        self.fake = ArbFake()
        self.fake.nv["OTHER"] = (16384,1.,0.)
        entry = self.connect_generator()
        self.select("COM25")
        p = entry.panel
        p.shape.setCurrentIndex(p.shape.findData(Waveform.ARBITRARY.value))
        p.arb_slot.setCurrentIndex(p.arb_slot.findData("OTHER"))
        with patch.object(QMessageBox,"question",return_value=QMessageBox.StandardButton.Yes):
            p.arb_delete.click()
        self.wait(lambda: not entry.busy and "OTHER" not in entry.view.arb_inventory.catalog.names)
        self.assertEqual(entry.view.settings.waveform, Waveform.SINE)
        self.assertEqual(p.shape.currentData(),Waveform.ARBITRARY.value)
        self.assertIsNone(p.arb_slot.currentData())
        self.assertEqual(p.arb_free.text(),"3 / 4 free")
        self.assertEqual(self.fake.writes,["DATA:DEL OTHER"])
        self.fake.nv["REPLACEMENT"]=(16384,1.,0.)
        p.arb_refresh.click()
        self.wait(lambda: not entry.busy and "REPLACEMENT" in entry.view.arb_inventory.catalog.names)
        self.assertEqual(p.arb_free.text(),"2 / 4 free")
        self.assertEqual(self.fake.writes,["DATA:DEL OTHER"])

    def test_mixed_connections_beep_and_shutdown(self):
        w = self.w
        w.auto_refresh.setChecked(False)
        w.ports.setCurrentIndex(w.ports.findData("COM35"))
        w.connect_button.click()
        self.wait(lambda: "COM35" in w._device_ports)
        psu = self.manager.get("COM35")
        entry = self.connect_generator()
        self.assertEqual(set(w._device_ports), {"COM25", "COM35"})
        self.assertEqual(self.manager.external_serial_ports, {"COM25"})
        self.assertEqual([s.port for s in self.manager.snapshots()], ["COM35"])
        self.assertEqual(self.fake.writes, [])
        with self.assertRaises(SessionUnavailable):
            self.manager.connect(SerialSettings("com25"), allow_remote=True)
        with self.assertRaises(SessionUnavailable):
            self.manager.reserve_external_serial("COM35")
        self.select("COM25")
        self.assertIs(w.stack.currentWidget(), entry.scroll)
        self.assertEqual(w.connection_interface, GENERATOR_INTERFACE)
        self.assertIsNone(w._session())
        self.assertTrue(w.disconnect_button.isEnabled())
        # BEEP shall neither mutate the output nor discard an unapplied draft.
        entry.panel.voltage_a.setText("0.6")
        self.assertTrue(entry.panel._dirty)
        entry.panel.beep_button.click()
        self.wait(lambda: "SYST:BEEP" in self.fake.writes and not entry.busy)
        self.assertTrue(entry.panel._dirty)
        self.assertEqual(self.fake.writes, ["SYST:BEEP"])
        self.select("COM35")
        self.assertIs(w._session(), psu)
        self.assertEqual(w.connection_interface, "RS-232")
        self.assertEqual(w.ports.findData("COM25"), -1)
        self.select("COM25")
        self.assertTrue(entry.panel._dirty)
        w.disconnect_button.click()
        self.wait(lambda: "COM25" not in w._device_ports and not w.generators.entries)
        self.assertTrue(psu.alive)
        self.assertEqual(self.fake.writes, ["SYST:BEEP", "SYST:LOC"])
        self.assertEqual(self.manager.external_serial_ports, frozenset())

    def test_shared_log_records_generator_commands(self):
        path = Path(self.tmp.name)/"activity.jsonl"
        self.manager.start_log(path, demo=True)
        entry = self.connect_generator()
        entry.panel.beep_button.click()
        self.wait(lambda: "SYST:BEEP" in self.fake.writes and not entry.busy)
        self.w.finish_app_quit()
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any(row.get("event") == "generator_command" and
                            row.get("action") == "beep" and row.get("port") == "COM25" for row in rows))
        self.assertTrue(any(row.get("event") == "generator_result" and
                            row.get("action") == "beep" and not row.get("error") for row in rows))

    def test_wrong_identity_releases_port_and_reports_error(self):
        self.fake.values["*IDN?"] = "Agilent Technologies,E3645A,0,2.4"
        w = self.w
        w.interface_selector.setCurrentIndex(w.interface_selector.findData(GENERATOR_INTERFACE))
        w.ports.setCurrentIndex(w.ports.findData("COM25"))
        w.connect_button.click()
        self.wait(lambda: "COM25" in w.generators.errors)
        self.assertFalse(self.manager.external_serial_ports)
        self.assertNotIn("COM25", w._device_ports)
        self.assertEqual(self.fake.writes, [])
        self.assertIn("COM25", w._tasks)
        w.clear_connection_errors()
        self.assertNotIn("COM25", w._tasks)

    def test_shutdown_while_poll_is_in_flight(self):
        entry = self.connect_generator()
        self.fake.poll_gate = Event()
        entry.next_poll = 0
        entry.tick()
        self.assertEqual(entry.action, "poll")
        self.w.close()
        self.assertIn("COM25", self.manager.external_serial_ports)
        self.fake.poll_gate.set()
        self.wait(lambda: self.w._shutdown_complete)
        self.assertEqual(self.fake.writes[-1], "SYST:LOC")
        self.assertNotIn("OUTP OFF", self.fake.writes)
        self.assertFalse(self.manager.external_serial_ports)

    def test_poll_error_invalidates_generator_only(self):
        entry = self.connect_generator()
        self.fake.fail_poll = True
        entry.next_poll = 0
        self.wait(lambda: "COM25" in self.w.generators.errors)
        self.assertFalse(self.manager.external_serial_ports)
        self.assertNotIn("COM25", self.w._device_ports)
        self.assertFalse(self.fake.is_connected)
