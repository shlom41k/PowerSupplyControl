"""Tests for bench-only candidate protection writes (no hardware access)."""
from dataclasses import replace
import struct
import unittest

from examples.dps150_protection_probe import (
    ProtectionProbeTransport, ProtectionDemoSerial, THRESHOLDS, ProbeError,
    DPS150Settings, FnirsiDPS150Driver, Register, SET,
    make_plan, protection_frame, run_test, verify_write,
    check_unchanged, threshold_values,
)
from power_supply_control.transport.base import TransportTimeout


class ProbeTests(unittest.TestCase):
    def connect(self, cls=ProtectionDemoSerial):
        def factory(**kwargs):
            self.serial = cls(**kwargs)
            return self.serial
        self.transport = ProtectionProbeTransport(
            DPS150Settings("DEMO", response_timeout=.05, open_settle_s=0, session_settle_s=0),
            serial_factory=factory)
        self.driver = FnirsiDPS150Driver(self.transport, allow_control=False)
        self.addCleanup(self.driver.close)
        self.driver.connect()
        return self.driver.read_snapshot()

    def writes(self):
        return [f for f in self.serial.commands if f.command == SET]

    def test_candidate_frame_encoding(self):
        for p, code in zip(THRESHOLDS, range(0xD1, 0xD6)):
            self.assertEqual(p.reg, code)
            f = protection_frame(p, 1.0)
            self.assertEqual(f, bytes([0xF1, 0xB1, code, 4]) +
                struct.pack("<f", 1.0) + bytes([(code + 4 + 0x80 + 0x3F) & 255]))
        for v in (True, float("nan"), float("inf"), 0, -1, 31):
            with self.assertRaises(ProbeError):
                protection_frame(THRESHOLDS[0], v)

    def test_no_writes_without_arming(self):
        self.connect()
        with self.assertRaises(ProbeError):
            self.transport.write_threshold(THRESHOLDS[0], 29.5)
        self.assertEqual(self.writes(), [])

    def test_all_five_restored_and_only_ten_writes(self):
        s = self.connect()
        plan = make_plan(s)
        self.transport.armed = True
        final = run_test(self.driver, self.transport, s, plan, lambda msg: None, sleep_fn=lambda _: None)
        self.assertEqual(threshold_values(s), threshold_values(final))
        self.assertEqual(len(self.writes()), 10)
        self.assertEqual([x.register for x in self.writes()], [p.reg for p in THRESHOLDS for _ in range(2)])
        self.assertFalse(final.output_enabled)
        self.assertEqual(final.presets, s.presets)
        self.assertEqual((final.set_v, final.set_i), (s.set_v, s.set_i))

    def test_plan_requires_output_off_and_sufficient_margins(self):
        s = self.connect()
        for bad in (replace(s, output_enabled=True), replace(s, protection_code=2),
                    replace(s, measured_v=.5), replace(s, ovp_v=5.2),
                    replace(s, temperature_c=74.5), replace(s, lvp_v=23.2)):
            with self.assertRaises(ProbeError):
                make_plan(bad)
        self.assertEqual(self.writes(), [])

    def test_ignored_write_stops_without_retransmission(self):
        s = self.connect()
        self.serial.ignore_writes = True
        self.transport.armed = True
        p, _, target = make_plan(s)[0]
        with self.assertRaisesRegex(ProbeError, "not confirmed"):
            verify_write(self.driver, self.transport, p, target, s,
                         lambda msg: None, settle=0, window=.01, sleep_fn=lambda _: None)
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(threshold_values(self.driver.last_snapshot), threshold_values(s))

    def test_unrelated_change_stops_before_restore(self):
        class SideEffect(ProtectionDemoSerial):
            def write(self, data):
                n = super().write(data)
                if data[:3] == b"\xf1\xb1\xd1":
                    self.ocp = 4.0
                return n
        s = self.connect(SideEffect)
        self.transport.armed = True
        with self.assertRaisesRegex(ProbeError, "Unexpected change of OCP"):
            run_test(self.driver, self.transport, s, make_plan(s), lambda msg: None, sleep_fn=lambda _: None)
        self.assertEqual(len(self.writes()), 1)

    def test_lost_reply_stops_without_restore(self):
        class LostReply(ProtectionDemoSerial):
            def write(self, data):
                n = super().write(data)
                if data[:3] == b"\xf1\xb1\xd1":
                    self.drop_next_reply = True
                return n
        s = self.connect(LostReply)
        self.transport.armed = True
        with self.assertRaises(TransportTimeout):
            run_test(self.driver, self.transport, s, make_plan(s), lambda msg: None, sleep_fn=lambda _: None)
        self.assertEqual(len(self.writes()), 1)
        self.assertTrue(self.transport.poisoned)

    def test_preflight_detects_changed_preset(self):
        s = self.connect()
        self.serial.presets[0] = (7.0, .2)
        actual = self.driver.read_snapshot()
        with self.assertRaisesRegex(ProbeError, "unrelated"):
            check_unchanged(s, actual)
        self.assertEqual(self.writes(), [])


if __name__ == "__main__":
    unittest.main()
