"""Stage 4.2: verified binary protection controls, no physical hardware access."""
from dataclasses import replace
import math
import time
import unittest

from src.power_supply_control.drivers.base import ControlRejected, CommandVerificationError
from src.power_supply_control.drivers.fnirsi_dps150 import FnirsiDPS150Driver
from src.power_supply_control.sessions import DeviceManager, SessionStatus
from src.power_supply_control.transport.dps150_protocol import (
    DPS150Protection, PROTECTION_FIELDS, PROTECTION_REGISTERS, Register, SET,
    ProtocolError, encode_setting,
)
from src.power_supply_control.transport.dps150_transport import DPS150Settings, DPS150Transport
from src.power_supply_control.transport.dps150_simulator import DPS150SimulatedSerial


TEST_VALUES = DPS150Protection(29.5, 5., 145., 79., 5.5)


class ProtectionCodecTests(unittest.TestCase):
    def test_frames_from_bench_trace(self):
        frames = (
            "f1 b1 d1 04 00 00 ec 41 02",
            "f1 b1 d2 04 00 00 a0 40 b6",
            "f1 b1 d3 04 00 00 11 43 2b",
            "f1 b1 d4 04 00 00 9e 42 b8",
            "f1 b1 d5 04 00 00 b0 40 c9",
        )
        for field, frame in zip(PROTECTION_FIELDS, frames):
            self.assertEqual(encode_setting(field.register, getattr(TEST_VALUES, field.name)),
                             bytes.fromhex(frame))

    def test_invalid_values_not_encoded(self):
        for field in PROTECTION_FIELDS:
            for value in (0, -1, True, math.nan, math.inf, 1e-100, field.maximum + 1):
                with self.subTest(field=field.label, value=value), self.assertRaises(ProtocolError):
                    encode_setting(field.register, value)
        with self.assertRaises(ProtocolError):
            encode_setting(0xD6, 1)


class DriverProtectionTests(unittest.TestCase):
    def make(self, fake=None, *, allow=True):
        self.fake = fake if fake is not None else DPS150SimulatedSerial(fragment=7)
        self.transport = DPS150Transport(DPS150Settings("SIM", response_timeout=.05,
                                      open_settle_s=0, session_settle_s=0),
                                      serial_factory=lambda **kw: self.fake)
        self.driver = FnirsiDPS150Driver(self.transport, allow_control=allow,
                                        protection_settle_s=0, write_settle_s=0, verify_window_s=.04)
        self.addCleanup(self.driver.close)
        self.driver.connect()
        self.before = self.driver.read_snapshot()
        self.baseline = DPS150Protection.from_snapshot(self.before)
        return self.driver

    def writes(self):
        return [f for f in self.fake.commands if f.command == SET]

    def threshold_writes(self):
        return [f for f in self.writes() if f.register in PROTECTION_REGISTERS]

    def test_get_and_noop_one_snapshot_each(self):
        self.make()
        q = self.transport.query_count
        self.assertTrue(DPS150Protection.from_snapshot(self.driver.read_thresholds()).values_match(self.baseline))
        self.assertEqual(self.transport.query_count-q, 1)
        q = self.transport.query_count
        self.driver.set_thresholds(self.baseline, expected=self.baseline)
        self.assertEqual(self.transport.query_count-q, 1)
        self.assertEqual(self.writes(), [])

    def test_all_five_apply_and_restore(self):
        self.make()
        q = self.transport.query_count
        raw = self.driver.set_thresholds(TEST_VALUES, expected=self.baseline)
        self.assertTrue(DPS150Protection.from_snapshot(raw).values_match(TEST_VALUES))
        self.assertEqual(self.transport.query_count-q, 6)
        self.assertEqual([x.register for x in self.writes()], [p.register for p in PROTECTION_FIELDS])
        self.assertFalse(raw.output_enabled)
        self.assertEqual(raw.presets, self.before.presets)
        self.assertEqual((raw.set_v, raw.set_i), (self.before.set_v, self.before.set_i))
        restored = self.driver.set_thresholds(self.baseline, expected=TEST_VALUES)
        self.assertTrue(DPS150Protection.from_snapshot(restored).values_match(self.baseline))
        self.assertEqual(len(self.writes()), 10)

    def test_only_changed_field_written(self):
        self.make()
        q = self.transport.query_count
        request = replace(self.baseline, opp_w=145.)
        raw = self.driver.set_thresholds(request, expected=self.baseline)
        self.assertEqual([x.register for x in self.writes()], [Register.OPP])
        self.assertEqual(self.transport.query_count-q, 2)
        self.assertTrue(DPS150Protection.from_snapshot(raw).values_match(request))

    def test_output_on_fault_and_stale_draft_rejected(self):
        self.make()
        for condition in ("output", "protection", "stale"):
            self.fake.output = condition == "output"
            self.fake.protection = 2 if condition == "protection" else 0
            self.fake.ovp = 28.0 if condition == "stale" else 30.0
            with self.subTest(condition=condition), self.assertRaises(ControlRejected):
                self.driver.set_thresholds(TEST_VALUES, expected=self.baseline)
        self.assertEqual(self.writes(), [])

    def test_conflicts_and_invalid_final_values_preflight(self):
        self.make()
        for bad in (replace(TEST_VALUES, ovp_v=4), replace(TEST_VALUES, ocp_a=.1),
                    replace(TEST_VALUES, opp_w=1), replace(TEST_VALUES, otp_c=20),
                    replace(TEST_VALUES, lvp_v=25), replace(TEST_VALUES, lvp_v=0),
                    replace(TEST_VALUES, otp_c=100), replace(TEST_VALUES, ovp_v=math.nan)):
            with self.subTest(bad=bad), self.assertRaises(ControlRejected):
                self.driver.set_thresholds(bad, expected=self.baseline)
        self.assertEqual(self.writes(), [])

    def test_ocp_equal_current_uses_float32_wire_value(self):
        self.make()
        # The hardware returns 0.3000000119 for the current limit 0.3.
        # An equal OCP threshold is legal under the existing current guard.
        self.assertGreater(self.before.set_i, .3)
        desired = replace(self.baseline, ocp_a=.3)
        raw = self.driver.set_thresholds(desired, expected=self.baseline)
        self.assertEqual(raw.ocp_a, raw.set_i)
        self.assertEqual([x.register for x in self.writes()], [Register.OCP])

    def test_readonly_authorization(self):
        self.make(allow=False)
        with self.assertRaises(ControlRejected):
            self.driver.set_thresholds(TEST_VALUES, expected=self.baseline)
        self.assertEqual(self.writes(), [])

    def test_unvalidated_df_remains_read_only(self):
        f = DPS150SimulatedSerial()
        f.other_version = b"V1.1"
        self.make(f)
        self.assertFalse(self.driver.profile.capabilities.binary_thresholds)
        self.driver.read_thresholds()
        with self.assertRaises(ControlRejected):
            self.driver.set_thresholds(TEST_VALUES, expected=self.baseline)
        self.assertEqual(self.writes(), [])

    def test_ignored_write_no_repeat_or_blind_rollback(self):
        self.make()
        self.fake.ignore_writes = True
        with self.assertRaises(CommandVerificationError):
            self.driver.set_thresholds(TEST_VALUES, expected=self.baseline)
        self.assertEqual([x.register for x in self.threshold_writes()], [Register.OVP])
        self.assertEqual([x.payload for x in self.writes() if x.register == Register.OUTPUT], [b"\x00"])
        with self.assertRaises(ControlRejected):
            self.driver.set_thresholds(TEST_VALUES, expected=self.baseline)

    def test_unexpected_other_threshold_stops_transaction(self):
        class ChangedOther(DPS150SimulatedSerial):
            def write(self, data):
                n = super().write(data)
                if data[:3] == bytes((0xf1, SET, Register.OVP)):
                    self.opp = 140.
                return n
        self.make(ChangedOther())
        with self.assertRaisesRegex(CommandVerificationError, "Unexpected change of OPP"):
            self.driver.set_thresholds(TEST_VALUES, expected=self.baseline)
        self.assertEqual([x.register for x in self.threshold_writes()], [Register.OVP])
        self.assertEqual(self.fake.opp, 140.)

    def test_partial_write_timeout_does_not_restore(self):
        class DropSecond(DPS150SimulatedSerial):
            def write(self, data):
                n = super().write(data)
                if data[:3] == bytes((0xf1, SET, Register.OCP)):
                    self.drop_next_reply = True
                return n
        self.make(DropSecond())
        with self.assertRaisesRegex(CommandVerificationError, "confirmed: OVP"):
            self.driver.set_thresholds(TEST_VALUES, expected=self.baseline)
        self.assertEqual([x.register for x in self.threshold_writes()], [Register.OVP, Register.OCP])
        self.assertEqual(self.fake.ovp, 29.5)
        self.assertTrue(self.transport.poisoned)
        self.assertFalse(self.driver.last_off_verified)

    def test_updated_thresholds_guard_following_output_and_setpoints(self):
        self.make()
        updated = replace(self.baseline, ovp_v=6., ocp_a=.4, opp_w=4.)
        self.driver.set_thresholds(updated, expected=self.baseline)
        with self.assertRaises(ControlRejected):
            self.driver.set_setpoints(voltage=6.)
        with self.assertRaises(ControlRejected):
            self.driver.set_setpoints(current=.5)
        self.assertFalse(self.fake.output)
        self.assertTrue(self.driver.set_output(True))
        self.assertFalse(self.driver.set_output(False))


class SessionProtectionTests(unittest.TestCase):
    def setUp(self):
        self.fake = DPS150SimulatedSerial(fragment=11)
        self.manager = DeviceManager(dps150_transport_factory=lambda settings:
            DPS150Transport(settings, serial_factory=lambda **kw: self.fake), poll_interval=10.)
        self.addCleanup(self.manager.close, timeout=5)
        self.session = self.manager.connect(DPS150Settings("COM29", response_timeout=.1,
                open_settle_s=0, session_settle_s=0), allow_remote=True)
        deadline = time.monotonic()+4
        while self.session.snapshot.status == SessionStatus.CONNECTING and time.monotonic()<deadline:
            time.sleep(.01)
        self.assertEqual(self.session.snapshot.status, SessionStatus.READY, self.session.snapshot.error)

    def test_session_state_and_values_synchronized(self):
        s = self.session
        self.assertTrue(s.snapshot.profile.capabilities.binary_thresholds)
        self.assertTrue(s.snapshot.protection.cc_enabled)
        self.assertEqual(s.snapshot.protection.cc_timeout_ms, 50)
        self.assertIsNone(s.snapshot.protection.hardware)  # binary thresholds are separate
        self.assertFalse(any(f.command == SET for f in self.fake.commands))
        baseline = s.get_dps150_protection().result(2)
        self.assertTrue(baseline.values_match(DPS150Protection.from_snapshot(s.snapshot.dps150)))
        changed = s.set_dps150_protection(TEST_VALUES, expected=baseline).result(3)
        self.assertTrue(changed.values_match(TEST_VALUES))
        snapshot = s.snapshot
        self.assertEqual(snapshot.state.timestamp_utc, snapshot.dps150.received_utc)
        self.assertFalse(snapshot.state.output_enabled)
        self.assertTrue(DPS150Protection.from_snapshot(snapshot.dps150).values_match(TEST_VALUES))
        s.set_output(True, confirm_output_on=True, expected_voltage=5, expected_current=.3).result(2)
        with self.assertRaises(ControlRejected):
            s.set_dps150_protection(baseline, expected=changed).result(2)
        self.assertEqual(s.snapshot.status, SessionStatus.READY)
        self.assertTrue(s.snapshot.state.output_enabled)
        self.assertTrue(s.get_dps150_protection().result(2).values_match(TEST_VALUES))
        s.set_output(False).result(2)


if __name__ == "__main__":
    unittest.main()
