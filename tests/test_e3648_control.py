"""Instrument simulation: no hardware connection or output energization."""
import unittest

from src.power_supply_control.drivers.base import (
    CommandVerificationError, ControlRejected, OutputRange, RegulationMode,
)
from src.power_supply_control.drivers.factory import create_driver
from src.power_supply_control.drivers.keysight_e3648 import KeysightE3648Driver
from src.power_supply_control.identity import DeviceIdentity
from src.power_supply_control.registry import DeviceRegistry, UnsupportedDevice


def profile():
    return DeviceRegistry().resolve(DeviceIdentity("Agilent Technologies", "E3648A", "0", "2.4-6.1-2.1"))


class Instrument:
    def __init__(self):
        self.selected = "1"
        self.channels = {c: dict(range="P8V", voltage=0., current=5., ovp=22., enabled=True, trip=False)
                         for c in ("1", "2")}
        self.output = False
        self.tracking = False
        self.coupled = False
        self.calls = []
        self.is_connected = True
        self.cross_write = False
        self.ignore_ovp = False
        self.bad_mode = False
        self.ignore_off = False
        self.bad_select = False

    @property
    def c(self):
        return self.channels[self.selected]

    def write(self, cmd):
        self.calls.append(cmd)
        if cmd.startswith("INST:NSEL "):
            if not self.bad_select:
                self.selected = cmd[-1]
        elif cmd.startswith("APPL "):
            v, i = map(float, cmd[5:].split(","))
            self.c.update(voltage=v, current=i)
            if self.cross_write:
                self.channels["2" if self.selected == "1" else "1"]["voltage"] = v
        elif cmd.startswith("VOLT:RANG "):
            self.c["range"] = {"LOW": "P8V", "HIGH": "P20V"}[cmd.split()[-1]]
        elif cmd.startswith("VOLT:PROT:STAT "):
            self.c["enabled"] = cmd.endswith("ON")
        elif cmd.startswith("VOLT:PROT "):
            if not self.ignore_ovp:
                self.c["ovp"] = float(cmd.split()[-1])
        elif cmd == "OUTP ON":
            self.output = True
        elif cmd == "OUTP OFF":
            if not self.ignore_off:
                self.output = False
        else:
            raise AssertionError(f"Unexpected write {cmd}")

    def query(self, cmd):
        self.calls.append(cmd)
        b = lambda flag: str(int(flag))
        n = lambda value: f"{value:+.8E}"
        c = self.c
        table = {"*OPC?": "1", "OUTP?": b(self.output), "INST:NSEL?": "+"+self.selected,
                 "OUTP:TRAC?": b(self.tracking), "INST:COUP:TRIG?": b(self.coupled),
                 "VOLT:RANG?": c["range"], "VOLT?": n(c["voltage"]), "CURR?": n(c["current"]),
                 "VOLT:PROT?": n(c["ovp"]), "VOLT:PROT:STAT?": b(c["enabled"]),
                 "VOLT:PROT:TRIP?": b(c["trip"]),
                 "MEAS:VOLT?": n(c["voltage"] if self.output else -0.001),
                 "MEAS:CURR?": n(0.0003),
                 f"STAT:QUES:INST:ISUM{self.selected}:COND?":
                     "+3" if self.bad_mode and self.output else ("+2" if self.output else "+0")}
        return table[cmd]

    def close(self):
        self.is_connected = False


class DriverTests(unittest.TestCase):
    def setUp(self):
        self.t = Instrument()
        self.d = KeysightE3648Driver(self.t, profile())

    def configure(self):
        self.d.set_channel_setpoints("1", voltage=1, current=0.1)
        self.d.set_channel_setpoints("2", voltage=2, current=0.1)
        self.d.set_channel_range("2", OutputRange.HIGH)
        self.d.set_channel_ovp("1", enabled=True, voltage=3)
        return self.d.set_channel_ovp("2", enabled=True, voltage=4)

    def test_verified_channel_controls_and_common_output(self):
        s = self.configure()
        self.assertEqual(s.channel("1").state.output_range, OutputRange.LOW)
        self.assertEqual(s.channel("2").state.output_range, OutputRange.HIGH)
        self.assertEqual(s.channel("1").protection.ovp_voltage, 3)
        self.assertEqual(s.channel("2").protection.ovp_voltage, 4)
        self.assertEqual(s.channel("1").state.voltage_setpoint, 1)
        self.assertEqual(s.channel("2").state.voltage_setpoint, 2)
        self.assertEqual(self.t.selected, "1")
        active = self.d.set_output(True, expected=s)
        self.assertTrue(active.common_output_enabled)
        self.assertTrue(all(ch.state.regulation_mode == RegulationMode.CV for ch in active.channels))
        f = self.d.read_fast_snapshot()
        self.assertTrue(f.common_output_enabled)
        self.t.calls.clear()
        self.assertFalse(self.d.set_output(False))
        self.assertEqual(self.t.calls, ["OUTP OFF", "*OPC?", "OUTP?"])
        self.assertFalse(self.t.output)

    def test_legacy_gui_factory_rejects_dual(self):
        with self.assertRaises(UnsupportedDevice):
            create_driver(self.t, profile())

    def test_requires_explicit_both_channel_expectation(self):
        with self.assertRaises(ControlRejected):
            self.d.set_output(True)
        self.assertNotIn("OUTP ON", self.t.calls)

    def test_changed_other_channel_blocks_enable(self):
        s = self.configure()
        self.t.channels["2"]["voltage"] = 2.5
        with self.assertRaises(CommandVerificationError):
            self.d.set_output(True, expected=s)
        self.assertNotIn("OUTP ON", self.t.calls)

    def test_limits_and_range_no_silent_clamp(self):
        for voltage, current in [(8.24, .1), (1, 5.15), (float("nan"), .1), (True, .1)]:
            with self.assertRaises(ControlRejected):
                self.d.set_channel_setpoints("1", voltage=voltage, current=current)
        with self.assertRaises(ControlRejected):
            self.d.set_channel_range("2", OutputRange.HIGH)
        self.assertFalse(any(c.startswith(("APPL ", "VOLT:RANG ")) for c in self.t.calls))

    def test_live_mutation_rejected_and_off_direct(self):
        self.t.output = True
        for op in (
            lambda: self.d.set_channel_setpoints("1", voltage=1, current=.1),
            lambda: self.d.set_channel_range("1", OutputRange.HIGH),
            lambda: self.d.set_channel_ovp("1", enabled=True, voltage=3),
        ):
            self.t.calls.clear()
            with self.assertRaises(ControlRejected):
                op()
            self.assertEqual(self.t.calls, ["OUTP?"])
        self.d.set_output(False)

    def test_tracking_and_coupling_refused(self):
        for flag in ("tracking", "coupled"):
            setattr(self.t, flag, True)
            with self.assertRaises(ControlRejected):
                self.d.set_channel_setpoints("1", voltage=1, current=.1)
            setattr(self.t, flag, False)
        self.assertFalse(any(c.startswith("APPL ") for c in self.t.calls))

    def test_wrong_channel_and_cross_mutation(self):
        self.t.bad_select = True
        with self.assertRaises(Exception):
            self.d.set_channel_setpoints("1", voltage=1, current=.1)
        self.assertFalse(any(c.startswith("APPL ") for c in self.t.calls))
        self.t.bad_select = False
        self.t.cross_write = True
        with self.assertRaises(CommandVerificationError):
            self.d.set_channel_setpoints("1", voltage=1, current=.1)
        self.assertIn("OUTP OFF", self.t.calls)
        self.assertFalse(self.t.output)

    def test_ovp_independent_and_unverified_threshold(self):
        self.d.set_channel_setpoints("1", voltage=2, current=.1)
        with self.assertRaises(ControlRejected):
            self.d.set_channel_ovp("1", enabled=True, voltage=2)
        self.t.ignore_ovp = True
        with self.assertRaises(CommandVerificationError):
            self.d.set_channel_ovp("1", enabled=True, voltage=3)
        self.assertNotIn("VOLT:PROT:STAT ON", self.t.calls)
        self.assertIn("OUTP OFF", self.t.calls)

    def test_disabled_ovp_blocks_bench_enable(self):
        self.configure()
        s = self.d.set_channel_ovp("2", enabled=False, voltage=4)
        self.assertFalse(s.channel("2").protection.ovp_enabled)
        with self.assertRaises(ControlRejected):
            self.d.set_output(True, expected=s)
        self.assertNotIn("OUTP ON", self.t.calls)

    def test_bad_mode_after_on_triggers_common_off(self):
        s = self.configure()
        self.t.bad_mode = True
        with self.assertRaises(ControlRejected):
            self.d.set_output(True, expected=s)
        self.assertFalse(self.t.output)
        self.assertIn("OUTP OFF", self.t.calls)

    def test_off_readback_failure_is_not_reported_as_off(self):
        self.t.output = True
        self.t.ignore_off = True
        with self.assertRaises(CommandVerificationError):
            self.d.set_output(False)
        self.assertTrue(self.t.output)

    def test_ovp_fault_stays_visible_when_off(self):
        self.t.channels["2"]["trip"] = True
        snapshot = self.d.read_snapshot()
        self.assertEqual(snapshot.channel("2").state.regulation_mode, RegulationMode.FAULT)
        self.assertEqual(snapshot.channel("1").state.regulation_mode, RegulationMode.OFF)
        with self.assertRaises(ControlRejected):
            self.d.set_channel_setpoints("1", voltage=1, current=.1)

    def test_fast_refuses_stale_output_cache(self):
        self.d.read_snapshot()
        self.t.output = True
        self.t.calls.clear()
        snapshot = self.d.read_fast_snapshot()
        self.assertTrue(snapshot.common_output_enabled)
        self.assertIn("VOLT?", self.t.calls)
        self.d.set_output(False)
        with self.assertRaises(ControlRejected):
            self.d.read_fast_snapshot()

    def test_quick_ovp_readback_and_no_redundant_enable(self):
        old = self.configure()
        self.t.calls.clear()
        result = self.d.set_channel_ovp_quick(old, "1", enabled=True, voltage=3.5)
        self.assertFalse(result.measurements_fresh)
        self.assertTrue(result.settings_verification_pending)
        self.assertEqual(result.channel("1").protection.ovp_voltage, 3.5)
        self.assertEqual(result.channel("2").protection.ovp_voltage, 4)
        self.assertNotIn("VOLT:PROT:STAT ON", self.t.calls)
        self.assertNotIn("MEAS:VOLT?", self.t.calls)
        self.assertLessEqual(sum("?" in c for c in self.t.calls), 28)
        self.d.verify_deferred(result, self.d.read_snapshot())
        self.t.calls.clear()
        no_change = self.d.set_channel_ovp_quick(result, "1", enabled=True, voltage=3.5)
        self.assertFalse(no_change.settings_verification_pending)
        self.assertFalse(any(c.startswith("VOLT:PROT ") or c.startswith("VOLT:PROT:STAT ")
                             for c in self.t.calls))

    def test_quick_ovp_bad_readback_never_enables(self):
        old = self.configure()
        old = self.d.set_channel_ovp("2", enabled=False, voltage=4)
        self.t.ignore_ovp = True
        self.t.calls.clear()
        with self.assertRaises(CommandVerificationError):
            self.d.set_channel_ovp_quick(old, "2", enabled=True, voltage=4.5)
        self.assertNotIn("VOLT:PROT:STAT ON", self.t.calls)
        self.assertIn("OUTP OFF", self.t.calls)

    def test_split_gets_read_only_requested_settings_and_keep_full_age(self):
        old = self.configure()
        self.t.calls.clear()
        settings = self.d.read_controls_quick(old, controls="setpoints")
        self.assertEqual(sum("?" in c for c in self.t.calls), 17)
        self.assertNotIn("VOLT:PROT?", self.t.calls)
        self.assertNotIn("MEAS:VOLT?", self.t.calls)
        self.assertEqual(settings.channel("1").settings_timestamp_utc, old.channel("1").settings_timestamp_utc)
        self.t.calls.clear()
        protection = self.d.read_controls_quick(settings, controls="protection")
        self.assertEqual(sum("?" in c for c in self.t.calls), 15)
        self.assertNotIn("VOLT?", self.t.calls)
        self.assertNotIn("CURR?", self.t.calls)
        self.assertNotIn("MEAS:VOLT?", self.t.calls)
        self.t.calls.clear()
        self.d.read_fast_snapshot()
        self.assertEqual(sum("?" in c for c in self.t.calls), 15)
        self.assertNotIn("VOLT?", self.t.calls)

    def test_quick_output_command_counts_and_real_confirmation(self):
        before = self.configure()
        self.t.calls.clear()
        on = self.d.set_output_quick(True, before, expected=before)
        self.assertTrue(on.common_output_enabled)
        self.assertTrue(on.settings_verification_pending)
        self.assertFalse(on.measurements_fresh)
        self.assertEqual(sum("?" in c for c in self.t.calls), 33)
        self.assertNotIn("MEAS:VOLT?", self.t.calls)
        actual = self.d.read_snapshot()
        self.d.verify_deferred(on, actual)
        self.t.calls.clear()
        off = self.d.set_output_quick(False, actual)
        self.assertFalse(off.common_output_enabled)
        self.assertFalse(off.measurements_fresh)
        self.assertEqual(self.t.calls, ["OUTP OFF", "*OPC?", "OUTP?"])
        self.assertFalse(self.t.output)
        self.t.ignore_off = True
        self.t.output = True
        with self.assertRaises(CommandVerificationError):
            self.d.set_output_quick(False, actual)

    def test_quick_output_fresh_sibling_settings_and_regulation(self):
        old = self.configure()
        self.t.channels["2"]["voltage"] = 2.5
        self.t.calls.clear()
        with self.assertRaises(CommandVerificationError):
            self.d.set_output_quick(True, old, expected=old)
        self.assertNotIn("OUTP ON", self.t.calls)
        self.t.channels["2"]["voltage"] = 2
        self.t.bad_mode = True
        with self.assertRaises(ControlRejected):
            self.d.set_output_quick(True, old, expected=old)
        self.assertFalse(self.t.output)

    def test_deferred_cross_channel_verification(self):
        old = self.configure()
        self.t.cross_write = True
        quick = self.d.set_channel_setpoints_quick(old, "1", voltage=1.5, current=.1)
        self.assertEqual(quick.channel("1").state.voltage_setpoint, 1.5)
        self.assertTrue(quick.settings_verification_pending)
        with self.assertRaises(CommandVerificationError):
            self.d.verify_deferred(quick, self.d.read_snapshot())
        self.assertFalse(self.t.output)


if __name__ == "__main__":
    unittest.main()
