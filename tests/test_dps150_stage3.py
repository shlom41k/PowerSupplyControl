"""Stage 3: shared worker, recording and device reservation over binary USB."""
import time
import unittest

from src.power_supply_control.drivers.base import ControlRejected, OutputRange, RegulationMode
from src.power_supply_control.gui.demo import DemoTransport
from src.power_supply_control.sessions import DeviceManager, PollingMode, SessionStatus, SessionUnavailable
from src.power_supply_control.sequencing.editor import snapshot_specs
from src.power_supply_control.transport.base import ConnectionInterface
from src.power_supply_control.transport.dps150_protocol import Register, SET
from src.power_supply_control.transport.dps150_simulator import DPS150SimulatedSerial
from src.power_supply_control.transport.dps150_transport import DPS150Settings, DPS150Transport
from src.power_supply_control.transport.serial_transport import SerialSettings


class USBSessionTests(unittest.TestCase):
    def setUp(self):
        self.serial = None
        def factory(settings):
            def serial_factory(**kwargs):
                self.serial = DPS150SimulatedSerial(**kwargs)
                return self.serial
            return DPS150Transport(settings, serial_factory=serial_factory)
        self.manager = DeviceManager(
            transport_factory=DemoTransport, dps150_transport_factory=factory, poll_interval=.1)
        self.addCleanup(self.manager.close, timeout=5)
        self.settings = DPS150Settings("com29", response_timeout=.15, open_settle_s=0, session_settle_s=0)

    def wait(self, predicate, timeout=4):
        end = time.monotonic() + timeout
        while not predicate() and time.monotonic() < end:
            time.sleep(.01)
        self.assertTrue(predicate())

    def connect(self, **kwargs):
        s = self.manager.connect(self.settings, allow_remote=True, **kwargs)
        self.wait(lambda: s.snapshot.status != SessionStatus.CONNECTING)
        self.assertEqual(s.snapshot.status, SessionStatus.READY, s.snapshot.error)
        return s

    def test_manual_control_and_recording(self):
        s = self.connect(protect=True, refresh_on_connect=True, display=True, poll_mode=PollingMode.FAST)
        self.assertEqual(s.snapshot.interface, ConnectionInterface.USB)
        self.assertEqual(s.snapshot.identity.model, "DPS-150")
        self.assertEqual(s.poll_mode, PollingMode.SLOW)
        self.assertEqual(s.poll_interval, .5)
        self.assertTrue(s.snapshot.protection.cc_enabled)
        self.assertEqual(s.snapshot.protection.cc_timeout_ms, 50)
        self.assertIsNone(s.snapshot.protection.hardware)
        self.assertEqual([m.number for m in s.snapshot.memory], list(range(1, 7)))
        self.assertEqual(len(s.snapshot.configurations), 6)
        self.assertEqual(s.snapshot.configurations[0].voltage, 5)
        self.assertFalse(any(f.command == SET for f in self.serial.commands))
        raw = s.snapshot.dps150
        self.assertAlmostEqual(raw.input_v, 24.4, places=3)
        self.assertEqual(raw.received_utc, s.snapshot.state.timestamp_utc)
        self.assertAlmostEqual(s.get_setpoints().result(3).voltage_setpoint, 5)
        value = s.set_setpoints(voltage=3.3, current=.1, expected_range=OutputRange.FIXED).result(3)
        self.assertAlmostEqual(value.voltage_setpoint, 3.3, places=4)
        with self.assertRaises(ControlRejected):
            s.set_output(True)
        on = s.set_output(True, confirm_output_on=True, expected_voltage=3.3,
                          expected_current=.1, expected_range=OutputRange.FIXED, auto_record=True).result(3)
        self.assertTrue(on.output_enabled)
        count = s.snapshot.samples
        self.wait(lambda: s.snapshot.samples > count)
        self.assertEqual(s.snapshot.state.regulation_mode, RegulationMode.CV)
        self.assertTrue(s.recording.status()[0])
        self.assertGreaterEqual(s.recording.status()[1], 2)
        self.assertFalse(s.set_output(False).result(3).output_enabled)
        self.assertEqual(s.snapshot.state.timestamp_utc, s.snapshot.dps150.received_utc)

    def test_coexists_and_reserves_physical_port(self):
        serial = self.manager.connect(SerialSettings("COM35"), allow_remote=True,
                                      display=False, protect=True)
        self.wait(lambda: serial.snapshot.status != SessionStatus.CONNECTING)
        self.assertEqual(serial.snapshot.status, SessionStatus.READY)
        usb = self.connect()
        self.assertEqual({s.interface for s in self.manager.snapshots()},
                         {ConnectionInterface.USB, ConnectionInterface.RS232})
        with self.assertRaises(SessionUnavailable):
            self.manager.connect(SerialSettings("COM29"), allow_remote=True)
        self.assertEqual({spec.identifier for spec in snapshot_specs(self.manager)}, {serial.session_id, usb.session_id})
        with self.assertRaises(SessionUnavailable):
            usb.reserve_profile()
        self.manager.disconnect("COM29")
        self.assertTrue(usb.join(3))
        self.assertEqual(usb.snapshot.status, SessionStatus.DISCONNECTED)
        self.assertIsNone(usb.snapshot.dps150)
        self.assertTrue(serial.alive)

    def test_no_off_on_normal_disconnect(self):
        s = self.connect()
        s.set_output(True, confirm_output_on=True, expected_voltage=5, expected_current=.3).result(3)
        self.manager.disconnect(s.settings.port)
        self.assertTrue(s.join(3))
        self.assertTrue(self.serial.output)
        self.assertFalse(self.serial.remote)
        self.assertFalse(self.serial.is_open)

    def test_health_fault_and_rejected_controls(self):
        s = self.connect()
        s.start_recording()
        self.serial.protection = 2
        self.wait(lambda: s.snapshot.state and s.snapshot.state.faults == ("OCP",))
        self.assertEqual(s.snapshot.state.regulation_mode, RegulationMode.FAULT)
        self.assertEqual(s.recording.event_count(), 1)
        with self.assertRaises(ControlRejected):
            s.set_output(True, confirm_output_on=True, expected_voltage=5, expected_current=.3).result(3)
        self.assertFalse(any(f.command == SET for f in self.serial.commands))
        with self.assertRaises(ControlRejected):
            s.read_error().result(3)
        self.assertEqual(s.snapshot.status, SessionStatus.READY)

    def test_poll_timeout_attempts_one_off_and_clears_data(self):
        s = self.connect()
        s.set_output(True, confirm_output_on=True, expected_voltage=5, expected_current=.3).result(3)
        self.serial.drop_next_reply = True
        self.wait(lambda: s.snapshot.status == SessionStatus.ERROR)
        self.assertIsNone(s.snapshot.state)
        self.assertIsNone(s.snapshot.dps150)
        self.assertIn("not verified", s.snapshot.error)
        off = [f for f in self.serial.commands if f.command == SET and
               f.register == Register.OUTPUT and f.payload == b"\x00"]
        self.assertEqual(len(off), 1)
        self.assertFalse(self.serial.is_open)

    def test_failed_mutation_does_not_repeat_off(self):
        s = self.connect()
        self.serial.drop_after_on = True
        with self.assertRaises(Exception):
            s.set_output(True, confirm_output_on=True, expected_voltage=5, expected_current=.3).result(3)
        self.wait(lambda: s.snapshot.status == SessionStatus.ERROR)
        off = [f for f in self.serial.commands if f.command == SET and
               f.register == Register.OUTPUT and f.payload == b"\x00"]
        self.assertEqual(len(off), 1)


if __name__ == "__main__":
    unittest.main()
