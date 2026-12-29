"""Stage 4.3: sampled binary protection, verified shutdown and software latch."""
import time
import unittest

from src.power_supply_control.drivers.base import ControlRejected, RegulationMode
from src.power_supply_control.drivers.fnirsi_dps150 import DPS150Protection
from src.power_supply_control.recording import marker_caption
from src.power_supply_control.sessions import DeviceManager, SessionStatus
from src.power_supply_control.transport.dps150_protocol import Register, SET
from src.power_supply_control.transport.dps150_simulator import DPS150SimulatedSerial
from src.power_supply_control.transport.dps150_transport import DPS150Settings, DPS150Transport


class Stage43Tests(unittest.TestCase):
    def setUp(self):
        self.fake = DPS150SimulatedSerial()
        self.manager = DeviceManager(dps150_transport_factory=lambda settings:
            DPS150Transport(settings, serial_factory=lambda **kw: self.fake), poll_interval=.1)
        self.addCleanup(self.manager.close, timeout=5)
        self.settings = DPS150Settings("COM29", response_timeout=.12, open_settle_s=0, session_settle_s=0)

    def wait(self, predicate, timeout=5):
        deadline = time.monotonic()+timeout
        while not predicate() and time.monotonic()<deadline:
            time.sleep(.005)
        self.assertTrue(predicate(), "Timed out waiting for worker")

    def connect(self):
        s = self.manager.connect(self.settings, allow_remote=True)
        self.wait(lambda: s.snapshot.status != SessionStatus.CONNECTING)
        self.assertEqual(s.snapshot.status, SessionStatus.READY, s.snapshot.error)
        self.s = s
        return s

    def on(self):
        return self.s.set_output(True, confirm_output_on=True, expected_voltage=5,
                                 expected_current=.3).result(3)

    def writes(self):
        return [f for f in self.fake.commands if f.command == SET]

    def offs(self):
        return [f for f in self.writes() if f.register == Register.OUTPUT and f.payload == b"\x00"]

    def wait_trip(self, reason):
        self.wait(lambda: self.s.snapshot.protection.trip_reason == reason
            and self.s.snapshot.protection.off_verified and self.s.snapshot.state is not None
            and not self.s.snapshot.state.output_enabled)

    def test_disabled_cc_and_zero_timeout(self):
        s = self.connect()
        self.assertTrue(s.snapshot.protection.cc_enabled)
        self.assertEqual(s.snapshot.protection.cc_timeout_ms, 50)
        s.set_software_protection(enabled=False, timeout_ms=50).result(3)
        s.start_recording()
        self.on()
        self.fake.mode = 0
        self.wait(lambda: s.snapshot.state.regulation_mode == RegulationMode.CC)
        self.assertTrue(s.snapshot.state.output_enabled)
        self.assertIsNone(s.snapshot.protection.trip_reason)
        self.assertEqual(self.offs(), [])
        s.set_software_protection(enabled=True, timeout_ms=0).result(3)
        self.wait_trip("CC TIMEOUT")
        self.assertEqual(len(self.offs()), 1)
        self.assertEqual(s.snapshot.state.timestamp_utc, s.snapshot.dps150.received_utc)
        events = s.recording.snapshot().events
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(marker_caption(event), "CC")
        self.assertTrue(event.off_verified)
        self.assertIsNotNone(event.sample)
        self.assertLessEqual(event.sample[0], event.timestamp)
        before = len(self.writes())
        for command in (self.on, lambda: s.set_setpoints(voltage=3),
                        lambda: s.set_software_protection(enabled=False, timeout_ms=0),
                        lambda: s.set_dps150_protection(DPS150Protection.from_snapshot(s.snapshot.dps150),
                            expected=DPS150Protection.from_snapshot(s.snapshot.dps150))):
            with self.assertRaises(ControlRejected):
                command()
        s.set_output(False).result(3)
        self.assertEqual(len(self.writes()), before)
        s.reset_trip().result(3)
        self.assertIsNone(s.snapshot.protection.trip_reason)
        self.assertFalse(s.snapshot.state.output_enabled)
        self.assertEqual(len(self.writes()), before)
        self.fake.mode = 1
        self.assertTrue(self.on().output_enabled)

    def test_positive_cc_timeout_and_cv_resets(self):
        s = self.connect()
        s.set_software_protection(enabled=True, timeout_ms=1200).result(3)
        self.on()
        self.fake.mode = 0
        self.wait(lambda: s.snapshot.state.regulation_mode == RegulationMode.CC)
        self.assertIsNone(s.snapshot.protection.trip_reason)
        self.fake.mode = 1
        self.wait(lambda: s.snapshot.state.regulation_mode == RegulationMode.CV)
        self.fake.mode = 0
        self.wait(lambda: s.snapshot.state.regulation_mode == RegulationMode.CC)
        started = time.monotonic()
        self.assertIsNone(s.snapshot.protection.trip_reason)
        self.wait_trip("CC TIMEOUT")
        self.assertGreaterEqual(time.monotonic()-started, 1.15)
        self.assertEqual(len(self.offs()), 1)

    def test_all_fault_codes_and_unknown_mode_when_already_off(self):
        s = self.connect()
        s.set_software_protection(enabled=False, timeout_ms=50).result(3)
        s.start_recording()
        for code, name in [(1,"OVP"),(2,"OCP"),(3,"OPP"),(4,"OTP"),(5,"LVP"),(6,"REP"),(99,"UNKNOWN_99")]:
            with self.subTest(code=code):
                self.fake.protection = code
                s.refresh().result(3)
                self.wait_trip(name)
                self.assertFalse(s.snapshot.protection.cc_enabled)
                with self.assertRaises(ControlRejected):
                    s.reset_trip().result(3)
                self.fake.protection = 0
                s.refresh().result(3)
                self.assertEqual(s.snapshot.protection.trip_reason, name)
                s.reset_trip().result(3)
                self.assertIsNone(s.snapshot.protection.trip_reason)
        self.fake.mode = 255
        s.refresh().result(3)
        self.wait_trip("UNKNOWN_REGULATION")
        with self.assertRaises(ControlRejected):
            s.reset_trip().result(3)
        self.fake.mode = 1
        s.reset_trip().result(3)
        self.assertEqual(self.writes(), [])
        events = s.recording.snapshot().events
        self.assertEqual([marker_caption(e) for e in events],
                         ["OVP","OCP","OPP","OTP","LVP","REP","FAULT","FAULT"])
        self.assertTrue(all(e.off_verified for e in events))

    def test_fault_energized_reenforcement_without_duplicate_marker(self):
        s = self.connect()
        s.start_recording()
        self.on()
        self.fake.protection = 3
        self.wait_trip("OPP")
        self.assertEqual(len(self.offs()), 1)
        self.fake.protection = 0
        self.fake.output = True
        self.wait(lambda: len(self.offs()) == 2)
        self.wait_trip("OPP")
        self.assertEqual(s.recording.event_count(), 1)
        self.assertFalse(self.fake.output)
        s.reset_trip().result(3)
        self.assertFalse(self.fake.output)

    def test_manual_off_preserves_fault_that_clears_on_off(self):
        class ClearOnOff(DPS150SimulatedSerial):
            def write(self, data):
                n = super().write(data)
                if data[:3] == bytes((0xF1, SET, Register.OUTPUT)) and not self.output:
                    self.protection = 0
                return n
        self.fake = ClearOnOff()
        s = self.connect()
        s.start_recording()
        self.on()
        self.fake.protection = 4
        s.set_output(False).result(3)
        self.wait_trip("OTP")
        self.assertEqual(s.snapshot.dps150.protection_code, 0)
        self.assertEqual(len(self.offs()), 1)

    def test_unverified_off_preserves_latch_and_reconnect(self):
        class DropOff(DPS150SimulatedSerial):
            def write(self, data):
                n = super().write(data)
                if data[:3] == bytes((0xF1, SET, Register.OUTPUT)) and not self.output:
                    self.drop_next_reply = True
                return n
        self.fake = DropOff()
        s = self.connect()
        s.start_recording()
        self.on()
        self.fake.protection = 2
        self.wait(lambda: s.snapshot.status == SessionStatus.ERROR)
        self.assertEqual(s.snapshot.protection.trip_reason, "OCP")
        self.assertFalse(s.snapshot.protection.off_verified)
        self.assertIsNone(s.snapshot.state)
        self.assertEqual(len(self.offs()), 1)
        self.assertFalse(s.recording.snapshot().events[0].off_verified)
        self.assertTrue(s.join(3))
        self.fake = DPS150SimulatedSerial()
        s = self.connect()
        self.wait_trip("OCP")
        self.assertEqual(self.writes(), [])
        s.reset_trip().result(3)
        self.assertIsNone(s.snapshot.protection.trip_reason)
        self.assertEqual(self.writes(), [])

    def test_hardware_fault_during_output_on_write(self):
        class FaultOn(DPS150SimulatedSerial):
            def write(self, data):
                n = super().write(data)
                if data[:3] == bytes((0xF1, SET, Register.OUTPUT)):
                    self.protection = 1 if self.output else 0
                return n
        self.fake = FaultOn()
        s = self.connect()
        s.start_recording()
        with self.assertRaises(Exception):
            self.on()
        self.wait(lambda: s.snapshot.status == SessionStatus.ERROR)
        self.assertEqual(s.snapshot.protection.trip_reason, "OVP")
        self.assertTrue(s.snapshot.protection.off_verified)
        self.assertEqual(len(self.offs()), 1)
        self.assertEqual(s.recording.snapshot().events[0].reason, "OVP")

    def test_initial_energized_fault(self):
        self.fake.output = True
        self.fake.protection = 5
        s = self.connect()
        self.wait_trip("LVP")
        self.assertEqual(len(self.offs()), 1)
        self.assertEqual(s.snapshot.state.regulation_mode, RegulationMode.FAULT)


if __name__ == "__main__":
    unittest.main()
