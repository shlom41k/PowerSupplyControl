import time
import unittest
from src.power_supply_control.multichannel_demo_session import DemoMultiDeviceManager
from src.power_supply_control.gui.demo import DemoTransport
from src.power_supply_control.transport.serial_transport import SerialSettings
from src.power_supply_control.sessions import SessionStatus, SessionUnavailable
from src.power_supply_control.drivers.base import OutputRange, ControlRejected
from src.power_supply_control.protection import HardwareProtection


class Stage4DemoTests(unittest.TestCase):
    def setUp(self):
        self.manager = DemoMultiDeviceManager(transport_factory=DemoTransport, poll_interval=.1)
        self.owner = self.manager.connect(SerialSettings("COM39"), allow_remote=True)
        deadline = time.monotonic()+3
        while self.owner.snapshot.status == SessionStatus.CONNECTING and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(self.owner.snapshot.status, SessionStatus.READY, self.owner.snapshot.error)
        self.a, self.b = self.owner.channel_views
        self.addCleanup(self.manager.close)

    def test_one_physical_session_separate_channels(self):
        self.assertEqual(len(self.manager.snapshots()), 1)
        self.assertIs(self.a.physical_session, self.b.physical_session)
        self.assertEqual(self.a.snapshot.state.output_range, OutputRange.LOW)
        self.assertEqual(self.b.snapshot.state.output_range, OutputRange.HIGH)
        self.assertEqual(self.a.snapshot.state.voltage_setpoint, 1)
        self.assertEqual(self.b.snapshot.state.voltage_setpoint, 2)
        with self.assertRaises(SessionUnavailable):
            self.manager.connect(SerialSettings("COM39"), allow_remote=True)

    def test_separate_setpoints_and_ovp(self):
        self.b.set_setpoints(voltage=2.5, current=.15).result(3)
        self.b.set_hardware_protection(HardwareProtection(True, 5), auto_thresholds=True).result(3)
        self.assertEqual(self.a.snapshot.state.voltage_setpoint, 1)
        self.assertEqual(self.a.snapshot.protection.hardware.ovp_voltage, 3)
        self.assertEqual(self.b.snapshot.state.voltage_setpoint, 2.5)
        self.assertEqual(self.b.snapshot.protection.hardware.ovp_voltage, 5)

    def test_common_output_and_separate_recordings(self):
        self.a.set_output(True, confirm_output_on=True, expected_voltage=1,
                          expected_current=.1, expected_range=OutputRange.LOW,
                          auto_record=True).result(3)
        self.assertTrue(self.a.snapshot.state.output_enabled)
        self.assertTrue(self.b.snapshot.state.output_enabled)
        self.assertTrue(self.a.recording.status()[0])
        self.assertFalse(self.b.recording.status()[0])
        self.b.start_recording()
        time.sleep(.25)
        self.assertGreater(self.a.recording.status()[1], 0)
        self.assertGreater(self.b.recording.status()[1], 0)
        self.a.stop_recording()
        self.b.set_output(False).result(3)
        self.assertFalse(self.a.snapshot.state.output_enabled)
        self.assertFalse(self.b.snapshot.state.output_enabled)
        self.assertTrue(self.b.recording.status()[0])
        self.a.clear_recording()
        self.assertGreater(self.b.recording.status()[1], 0)

    def test_enable_guard_requires_both_protections(self):
        self.b.set_hardware_protection(HardwareProtection(False, 4), auto_thresholds=True).result(3)
        with self.assertRaises(ControlRejected):
            self.a.set_output(True, confirm_output_on=True, expected_voltage=1,
                              expected_current=.1, expected_range=OutputRange.LOW).result(3)
        self.assertFalse(self.a.snapshot.state.output_enabled)

    def test_disconnect_both_views(self):
        self.manager.disconnect("COM39")
        self.assertTrue(self.owner.join(3))
        self.assertEqual(self.a.snapshot.status, SessionStatus.DISCONNECTED)
        self.assertEqual(self.b.snapshot.status, SessionStatus.DISCONNECTED)

    def test_regular_demo_remains_supported(self):
        s=self.manager.connect(SerialSettings("COM35"), allow_remote=True, display=False)
        deadline=time.monotonic()+3
        while s.snapshot.status==SessionStatus.CONNECTING and time.monotonic()<deadline:
            time.sleep(.01)
        self.assertEqual(s.snapshot.status, SessionStatus.READY,s.snapshot.error)
        self.assertEqual(s.snapshot.identity.model,"E3645A")
        self.assertEqual(len(self.manager.snapshots()), 2)


if __name__ == "__main__":
    unittest.main()
