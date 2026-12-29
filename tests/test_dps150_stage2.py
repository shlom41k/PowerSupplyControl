"""Stage 2B: genuine V1.2 capture + byte-level simulated COM port."""
import math
import struct
import unittest

from src.power_supply_control.drivers.base import ControlRejected, CommandVerificationError, OutputRange, RegulationMode, InstrumentResponseError
from src.power_supply_control.drivers.fnirsi_dps150 import FnirsiDPS150Driver
from src.power_supply_control.transport.base import TransportError, TransportTimeout
from src.power_supply_control.transport.dps150_protocol import (
    FrameDecoder, Register, ProtocolError, encode_frame, encode_read, encode_session,
    encode_setting, decode_snapshot, GET, SET, RX_HEADER,
)
from src.power_supply_control.transport.dps150_transport import DPS150Settings, DPS150Transport
from src.power_supply_control.transport.dps150_simulator import DPS150SimulatedSerial


class CodecTests(unittest.TestCase):
    def test_confirmed_frames(self):
        self.assertEqual(encode_session(True), bytes.fromhex("f1 c1 00 01 01 02"))
        self.assertEqual(encode_session(False), bytes.fromhex("f1 c1 00 01 00 01"))
        self.assertEqual(encode_read(Register.SNAPSHOT), bytes.fromhex("f1 a1 ff 00 ff"))
        self.assertEqual(encode_setting(Register.CURRENT, .1), bytes.fromhex("f1 b1 c2 04 cd cc cc 3d 68"))
        self.assertEqual(encode_setting(Register.VOLTAGE, 1.), bytes.fromhex("f1 b1 c1 04 00 00 80 3f 84"))
        self.assertEqual(encode_setting(Register.OUTPUT, True), bytes.fromhex("f1 b1 db 01 01 dd"))
        self.assertEqual(encode_setting(Register.OUTPUT, False), bytes.fromhex("f1 b1 db 01 00 dc"))

    def test_fragmentation_and_checksum(self):
        raw = encode_frame(RX_HEADER, GET, Register.MODEL, b"DPS-150")
        broken = raw[:-1] + bytes((raw[-1] ^ 1,))
        parser = FrameDecoder()
        self.assertEqual(parser.feed(b"\x99" + raw[:3]), [])
        self.assertEqual(parser.feed(raw[3:] + broken + raw)[0].payload, b"DPS-150")
        self.assertEqual(parser.bad_checksums, 1)
        self.assertEqual(len(parser.pending), 0)

    def test_real_off_residual_capture(self):
        # Last 0xFF reply in the actual successful 28 Dec 2026 control trace.
        raw = bytes.fromhex(
            "f0 a1 ff 8b 17 36 c3 41 00 00 80 3f cd cc cc 3d 86 5b 2b 3f 00 00 00 00 "
            "00 00 00 00 fe 0a d7 41 00 00 a0 40 00 00 80 3f 00 00 40 41 00 00 00 40 "
            "32 33 53 40 0b d7 a3 3b 00 00 a0 40 00 00 80 3f 00 00 98 41 00 00 40 40 "
            "00 00 a0 40 00 00 80 3f 00 00 f0 41 33 33 a3 40 00 00 16 43 00 00 a0 42 "
            "00 00 a0 40 0a 02 01 00 00 00 00 00 00 00 00 00 00 01 01 7d 9c c1 41 33 "
            "33 a3 40 00 00 f0 41 33 33 a3 40 00 00 16 43 00 00 c6 42 00 00 f0 41 6a "
        )
        frame = FrameDecoder().feed(raw)[0]
        s = decode_snapshot(frame)
        self.assertFalse(s.output_enabled)
        self.assertAlmostEqual(s.measured_v, .669365, places=5)
        self.assertEqual(s.regulation_raw, "CV")
        self.assertEqual(len(s.presets), 6)
        self.assertAlmostEqual(s.presets[2].current, .005, places=6)
        self.assertEqual(len(s.reserved_tail), 20)
        self.assertEqual(FnirsiDPS150Driver.device_state(s).regulation_mode, RegulationMode.OFF)

    def test_unverified_commands_blocked(self):
        for reg, value in ((0xD6, 1), (0xD7, 1), (Register.OUTPUT, 1),
                           (Register.CURRENT, 5.1), (Register.VOLTAGE, math.nan),
                           (Register.VOLTAGE, True)):
            with self.subTest(reg=reg, value=value), self.assertRaises(ProtocolError):
                encode_setting(reg, value)


class DriverTests(unittest.TestCase):
    def make(self, *, allow=True, fake=None):
        fake = fake or DPS150SimulatedSerial(fragment=7)
        settings = DPS150Settings("SIM", response_timeout=.04, open_settle_s=0, session_settle_s=0)
        transport = DPS150Transport(settings, serial_factory=lambda **k: fake)
        driver = FnirsiDPS150Driver(transport, allow_control=allow, write_settle_s=0,
                                   verify_window_s=.06)
        self.addCleanup(driver.close)
        driver.connect()
        return driver, transport, fake

    @staticmethod
    def mutations(fake):
        return [f for f in fake.commands if f.command == SET]

    def test_readonly_connect_and_close(self):
        d, t, f = self.make(allow=False)
        s = d.read_state()
        self.assertEqual(s.regulation_mode, RegulationMode.OFF)
        self.assertEqual(s.output_range, OutputRange.FIXED)
        self.assertEqual(len(d.read_presets()), 6)
        with self.assertRaises(ControlRejected):
            d.set_setpoints(voltage=1.)
        with self.assertRaises(ControlRejected):
            d.set_output(True)
        d.close()
        self.assertEqual(self.mutations(f), [])
        self.assertFalse(f.remote)

    def test_setpoints_order_and_intermediate_verification(self):
        d, t, f = self.make()
        s = d.set_setpoints(voltage=6., current=.1, expected_output=False)
        self.assertAlmostEqual(s.voltage_setpoint, 6.)
        self.assertAlmostEqual(s.current_limit, .1)
        mutations = self.mutations(f)
        self.assertEqual([x.register for x in mutations], [Register.CURRENT, Register.VOLTAGE])
        self.assertTrue(all(x.command == SET for x in mutations))

    def test_dynamic_limits_and_invalid_setpoints(self):
        d, t, f = self.make()
        for voltage, current in ((25., .1), (5., 5.1), (-1., .1), (math.nan,.1), (5., True)):
            with self.subTest(voltage=voltage, current=current), self.assertRaises(ControlRejected):
                d.set_setpoints(voltage=voltage, current=current)
        f.ovp = 4.
        with self.assertRaises(ControlRejected):
            d.set_setpoints(voltage=4., current=.1)
        self.assertEqual(self.mutations(f), [])

    def test_power_limit_guard(self):
        d, t, f = self.make()
        f.opp = 1.
        with self.assertRaises(ControlRejected):
            d.set_setpoints(voltage=5., current=.3)
        self.assertEqual(self.mutations(f), [])

    def test_output_flag_not_analog_voltage(self):
        d, t, f = self.make()
        d.set_setpoints(voltage=1., current=.1)
        s = d.set_output_state(True, expected_voltage=1., expected_current=.1)
        self.assertTrue(s.output_enabled)
        self.assertAlmostEqual(s.measured_voltage, .15, places=5)
        s = d.set_output_state(False)
        self.assertFalse(s.output_enabled)
        self.assertAlmostEqual(s.measured_voltage, .67, places=5)
        self.assertEqual(s.regulation_mode, RegulationMode.OFF)

    def test_live_requires_explicit_authorization(self):
        d, t, f = self.make()
        d.set_output(True)
        with self.assertRaises(ControlRejected):
            d.set_setpoints(voltage=1.)
        with self.assertRaises(ControlRejected):
            d.set_setpoints(voltage=1., allow_live="yes")
        s = d.set_setpoints(voltage=1., allow_live=True, expected_output=True)
        self.assertTrue(s.output_enabled)
        d.set_output(False)

    def test_expected_values_preflight(self):
        d, t, f = self.make()
        with self.assertRaises(ControlRejected):
            d.set_output(True, expected_voltage=1.)
        with self.assertRaises(ControlRejected):
            d.set_setpoints(voltage=1., expected_output=True)
        with self.assertRaises(ControlRejected):
            d.set_range(OutputRange.HIGH)
        self.assertEqual(self.mutations(f), [])

    def test_fault_and_off(self):
        f = DPS150SimulatedSerial()
        f.output = True
        f.protection = 1
        d, t, f = self.make(fake=f)
        self.assertEqual(d.read_state().faults, ("OVP",))
        with self.assertRaises(ControlRejected):
            d.set_output(True)
        self.assertFalse(d.set_output(False))
        self.assertFalse(f.output)

    def test_snapshot_bad_output_flag(self):
        d, t, f = self.make()
        f.bad_output_flag = 2
        with self.assertRaises(InstrumentResponseError):
            d.read_state()
        self.assertFalse(d.last_off_verified)

    def test_snapshot_bad_layout(self):
        d, t, f = self.make()
        f.snapshot_length = 118
        with self.assertRaises(InstrumentResponseError):
            d.read_state()
        self.assertIsNone(d.last_snapshot)

    def test_unknown_fault_not_ignored(self):
        d, t, f = self.make()
        f.protection = 99
        self.assertEqual(d.read_state().faults, ("UNKNOWN_99",))
        with self.assertRaises(ControlRejected):
            d.set_output(True)

    def test_fast_state_reads_complete_fresh_snapshot(self):
        d, t, f = self.make()
        before = d.read_state()
        f.output = True
        f.protection = 2
        n = len(f.commands)
        after = d.read_fast_state(before)
        self.assertEqual(len(f.commands)-n, 1)
        self.assertEqual(f.commands[-1].register, Register.SNAPSHOT)
        self.assertTrue(after.output_enabled)
        self.assertEqual(after.faults, ("OCP",))

    def test_ignored_write_no_retry_and_blocks(self):
        d, t, f = self.make()
        f.ignore_writes = True
        with self.assertRaises(CommandVerificationError):
            d.set_setpoints(voltage=1.)
        self.assertEqual(sum(x.register == Register.VOLTAGE for x in self.mutations(f)), 1)
        with self.assertRaises(ControlRejected):
            d.set_setpoints(voltage=2.)

    def test_on_timeout_best_effort_off_and_no_false_confirmation(self):
        d, t, f = self.make()
        f.drop_after_on = True
        with self.assertRaises(CommandVerificationError):
            d.set_output(True)
        self.assertTrue(t.poisoned)
        self.assertFalse(f.output)
        self.assertFalse(d.last_off_verified)
        self.assertEqual([x.payload for x in self.mutations(f) if x.register == Register.OUTPUT],
                         [b"\x01", b"\x00"])
        with self.assertRaises(TransportError):
            d.read_snapshot()

    def test_timeout_reconnect_required(self):
        d, t, f = self.make()
        f.drop_next_reply = True
        with self.assertRaises(TransportTimeout):
            d.read_state()
        self.assertTrue(t.poisoned)
        with self.assertRaises(TransportError):
            d.read_state()

    def test_disconnect_does_not_change_output(self):
        d, t, f = self.make()
        d.set_output(True)
        n = len(self.mutations(f))
        d.close()
        self.assertTrue(f.output)
        self.assertFalse(f.remote)
        self.assertEqual(len(self.mutations(f)), n)

    def test_invalid_identification_no_mutation(self):
        for attribute, value in (("firmware", b"V9.9"), ("model", b"OTHER")):
            f = DPS150SimulatedSerial()
            setattr(f, attribute, value)
            with self.assertRaises(ControlRejected):
                self.make(fake=f)
            self.assertEqual(self.mutations(f), [])
            self.assertFalse(f.remote)

    def test_unconfirmed_memory_and_unsupported_display(self):
        d, t, f = self.make()
        with self.assertRaises(ControlRejected):
            d.save_memory_slot(1)
        with self.assertRaises(ControlRejected):
            d.recall_memory_slot(1)
        self.assertFalse(d.show_message("HELLO"))
        self.assertEqual(self.mutations(f), [])


if __name__ == "__main__":
    unittest.main()
