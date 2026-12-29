"""Stage 4.4B: verified, independent read/write of DPS-150 groups."""
import unittest
from src.power_supply_control.drivers.base import ControlRejected, CommandVerificationError
from src.power_supply_control.drivers.fnirsi_dps150 import FnirsiDPS150Driver
from src.power_supply_control.device_names import PresetNames
from src.power_supply_control.identity import DeviceIdentity
from src.power_supply_control.transport.dps150_protocol import (
    Register, PRESET_REGISTERS, SET, GET, ProtocolError, encode_setting,
)
from src.power_supply_control.transport.dps150_simulator import DPS150SimulatedSerial
from src.power_supply_control.transport.dps150_transport import DPS150Settings, DPS150Transport
from test_dps150_stage3 import USBSessionTests


class PresetTests(unittest.TestCase):
    def make(self, fake=None, allow=True):
        f = fake or DPS150SimulatedSerial()
        t = DPS150Transport(DPS150Settings("SIM", response_timeout=.04,
            open_settle_s=0, session_settle_s=0), serial_factory=lambda **kw: f)
        d = FnirsiDPS150Driver(t, allow_control=allow, write_settle_s=0,
            protection_settle_s=0, verify_window_s=.04)
        self.addCleanup(d.close)
        d.connect()
        f.commands.clear()
        return d, f

    def writes(self, f):
        return [x for x in f.commands if x.command == SET]

    def test_confirmed_registers(self):
        self.assertEqual([int(r) for r in PRESET_REGISTERS], list(range(0xC5, 0xD1)))
        for r, (slot, field) in PRESET_REGISTERS.items():
            self.assertEqual(encode_setting(r, 1.0)[2], r)
            with self.assertRaises(ProtocolError):
                encode_setting(r, 5.1 if field else 30.1)

    def test_read_once_no_set(self):
        d, f = self.make()
        self.assertEqual(len(d.read_presets()), 6)
        self.assertEqual([(x.command, x.register) for x in f.commands], [(GET, Register.SNAPSHOT)])

    def test_all_six_save_recall_no_other_mutation(self):
        d, f = self.make()
        for n in range(1, 7):
            with self.subTest(slot=n):
                before = d.read_snapshot()
                # Both fields differ, so verify each separately.
                f.voltage, f.current = 2.0 + n/8, .125
                expected = d.read_snapshot()
                f.commands.clear()
                d.save_memory_slot(n, confirm_overwrite=True,
                    expected=expected.presets[n-1], expected_working=(expected.set_v, expected.set_i))
                after = d.last_snapshot
                self.assertEqual((after.set_v, after.set_i), (expected.set_v, expected.set_i))
                self.assertEqual((after.presets[n-1].voltage, after.presets[n-1].current),
                                 (expected.set_v, expected.set_i))
                self.assertEqual(after.presets[:n-1]+after.presets[n:], before.presets[:n-1]+before.presets[n:])
                self.assertFalse(after.output_enabled)
                self.assertEqual({x.register for x in self.writes(f)},
                                 {Register(0xC5+2*(n-1)), Register(0xC6+2*(n-1))})
                # Every SET is followed by a snapshot before another SET.
                for idx, cmd in enumerate(f.commands):
                    if cmd.command == SET:
                        self.assertEqual((f.commands[idx+1].command, f.commands[idx+1].register),
                                         (GET, Register.SNAPSHOT))
                f.voltage, f.current = 1., .25
                f.commands.clear()
                d.recall_memory_slot(n, confirm_unloaded=True, expected=after.presets[n-1])
                recalled = d.last_snapshot
                self.assertEqual(recalled.presets, after.presets)
                self.assertEqual((recalled.set_v, recalled.set_i), (expected.set_v, expected.set_i))
                self.assertEqual({x.register for x in self.writes(f)}, {Register.VOLTAGE, Register.CURRENT})
                self.assertFalse(recalled.output_enabled)
                self.assertEqual((recalled.ovp_v, recalled.ocp_a, recalled.opp_w, recalled.otp_c, recalled.lvp_v),
                                 (before.ovp_v, before.ocp_a, before.opp_w, before.otp_c, before.lvp_v))

    def test_skip_unchanged(self):
        d, f = self.make()
        f.voltage, f.current = 5., 1.
        d.save_memory_slot(1, confirm_overwrite=True)
        self.assertEqual(self.writes(f), [])
        f.current = .25
        d.save_memory_slot(1, confirm_overwrite=True)
        self.assertEqual([x.register for x in self.writes(f)], [Register.M1_I])
        f.commands.clear()
        d.recall_memory_slot(1, confirm_unloaded=True)
        self.assertEqual(self.writes(f), [])

    def test_rejections_before_any_write(self):
        d, f = self.make()
        old = d.read_snapshot()
        for action in (lambda: d.save_memory_slot(1), lambda: d.recall_memory_slot(1),
                       lambda: d.save_memory_slot(0, confirm_overwrite=True),
                       lambda: d.recall_memory_slot(7, confirm_unloaded=True),
                       lambda: d.save_memory_slot(1, confirm_overwrite=True, expected_working=(2., .1)),
                       lambda: d.recall_memory_slot(2, confirm_unloaded=True, expected=old.presets[0])):
            with self.assertRaises(ControlRejected):
                action()
        f.output = True
        with self.assertRaises(ControlRejected):
            d.save_memory_slot(1, confirm_overwrite=True)
        with self.assertRaises(ControlRejected):
            d.recall_memory_slot(1, confirm_unloaded=True)
        f.output = False
        f.protection = 1
        with self.assertRaises(ControlRejected):
            d.recall_memory_slot(1, confirm_unloaded=True)
        f.protection = 0
        f.limit_v = 9
        with self.assertRaises(ControlRejected):
            d.recall_memory_slot(2, confirm_unloaded=True)
        self.assertEqual(self.writes(f), [])

    def test_other_df_only_read(self):
        f = DPS150SimulatedSerial()
        f.other_version = b"V1.2"
        d, f = self.make(f)
        self.assertFalse(d.profile.capabilities.binary_presets)
        self.assertEqual(len(d.read_presets()), 6)
        with self.assertRaises(ControlRejected):
            d.save_memory_slot(1, confirm_overwrite=True)
        with self.assertRaises(ControlRejected):
            d.recall_memory_slot(1, confirm_unloaded=True)
        self.assertEqual(self.writes(f), [])

    def test_unexpected_side_effect_stops_next_write(self):
        class SideEffect(DPS150SimulatedSerial):
            def write(self, data):
                n = super().write(data)
                if self.commands[-1].command == SET and self.commands[-1].register in PRESET_REGISTERS:
                    self.presets[5] = (2., 3.)
                return n
        d, f = self.make(SideEffect())
        f.voltage = 2.
        with self.assertRaises(CommandVerificationError):
            d.save_memory_slot(1, confirm_overwrite=True)
        self.assertEqual(len(self.writes(f)), 2)
        self.assertEqual(self.writes(f)[-1].register, Register.OUTPUT)
        self.assertEqual(self.writes(f)[-1].payload, b"\x00")
        self.assertFalse(f.output)

    def test_no_reply_stops_without_retry(self):
        class Drop(DPS150SimulatedSerial):
            def write(self, data):
                n = super().write(data)
                if self.commands[-1].command == SET and self.commands[-1].register in PRESET_REGISTERS:
                    self.drop_next_reply = True
                return n
        d, f = self.make(Drop())
        f.voltage = 2.
        with self.assertRaises(CommandVerificationError):
            d.save_memory_slot(1, confirm_overwrite=True)
        self.assertEqual(len([x for x in self.writes(f) if x.register in PRESET_REGISTERS]), 1)
        self.assertFalse(f.output)

    def test_names_are_local_per_slot_per_endpoint(self):
        identity = DeviceIdentity("FNIRSI", "DPS-150", "0", "V1.2")
        names = PresetNames()
        names.set(identity, "COM29", 1, " FPGA Core ")
        names.set(identity, "COM29", 2, "DDR")
        restored = PresetNames(names.serialize())
        self.assertEqual(restored.get(identity, "COM29", 1), "FPGA Core")
        self.assertEqual(restored.get(identity, "COM29", 2), "DDR")
        self.assertIsNone(restored.get(identity, "COM30", 1))
        restored.set(identity, "COM29", 1, "")
        self.assertIsNone(restored.get(identity, "COM29", 1))


class PresetSessionTests(unittest.TestCase):
    # Reuse just the fixture methods without inheriting Stage 3's test cases.
    setUp = USBSessionTests.setUp
    connect = USBSessionTests.connect
    wait = USBSessionTests.wait

    def test_refresh_is_nondestructive_even_on(self):
        s = self.connect()
        original = s.snapshot.dps150
        self.assertEqual(len(s.snapshot.configurations), 6)
        self.serial.commands.clear()
        result = s.refresh_configurations().result(3)
        self.assertEqual(len(result), 6)
        self.assertEqual([(x.command, x.register) for x in self.serial.commands], [(GET, Register.SNAPSHOT)])
        s.set_output(True, confirm_output_on=True, expected_voltage=5, expected_current=.3).result(3)
        self.serial.commands.clear()
        result = s.refresh_configurations().result(3)
        self.assertEqual(len(result), 6)
        self.assertTrue(s.snapshot.state.output_enabled)
        self.assertAlmostEqual(s.snapshot.state.voltage_setpoint, original.set_v)
        self.assertTrue(all(x.command != SET for x in self.serial.commands))
        with self.assertRaises(ControlRejected):
            s.save_slot(1, confirm_overwrite=True).result(3)
        s.set_output(False).result(3)

    def test_session_save_recall_observations(self):
        s = self.connect()
        s.set_setpoints(voltage=2., current=.125).result(3)
        s.save_slot(3, confirm_overwrite=True).result(3)
        self.assertEqual(s.snapshot.configurations[2].voltage, 2.)
        self.assertEqual(s.snapshot.configurations[2].current, .125)
        s.set_setpoints(voltage=1., current=.25).result(3)
        s.recall_slots((3,), confirm_unloaded=True).result(3)
        self.assertEqual(s.snapshot.state.voltage_setpoint, 2.)
        self.assertFalse(s.snapshot.state.output_enabled)
        self.assertEqual(s.snapshot.configurations[2].current, .125)


# Avoid unittest discovering imported fixture test cases in this module.
del USBSessionTests

if __name__ == "__main__":
    unittest.main()
