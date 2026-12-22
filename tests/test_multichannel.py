from dataclasses import replace
import unittest

from src.power_supply_control.drivers.base import (
    ControlRejected, InstrumentResponseError, OutputRange, RegulationMode,
)
from src.power_supply_control.drivers.factory import create_driver
from src.power_supply_control.drivers.keysight_e3648_readonly import E3648ReadOnlyReader
from src.power_supply_control.identity import DeviceIdentity
from src.power_supply_control.registry import DeviceRegistry, OutputControlScope, UnsupportedDevice


def profile(model="E3648A"):
    return DeviceRegistry().resolve(DeviceIdentity("Agilent Technologies", model, "0", "2.4-6.1-2.1"))


class BenchTransport:
    """Actual response syntax from the COM35 probe, asymmetric settings for isolation."""
    def __init__(self):
        self.selected = "2"
        self.calls = []
        self.output = "0"
        self.is_connected = True
        self.bad_select = False
        self.fail_query = None
        self.trip = "0"
        self.condition = "+0"

    def write(self, command):
        self.calls.append(command)
        assert command in {"INST:NSEL 1", "INST:NSEL 2"}
        if not self.bad_select:
            self.selected = command[-1]

    def query(self, command):
        self.calls.append(command)
        if command == self.fail_query:
            raise InstrumentResponseError("bad reply")
        ch1 = self.selected == "1"
        table = {"OUTP?": self.output, "INST:NSEL?": "+" + self.selected,
                 "OUTP:TRAC?": "0", "INST:COUP:TRIG?": "0",
                 "VOLT:RANG?": "P8V" if ch1 else "P20V",
                 "VOLT?": "+2.50000000E+00" if ch1 else "+1.20000000E+01",
                 "CURR?": "+5.00000000E+00" if ch1 else "+1.00000000E+00",
                 "VOLT:PROT:STAT?": "1" if ch1 else "0", "VOLT:PROT?": "+2.20000000E+01",
                 "VOLT:PROT:TRIP?": self.trip,
                 "MEAS:VOLT?": "-1.38786600E-03" if ch1 else "-8.70889800E-04",
                 "MEAS:CURR?": "+3.20254500E-04" if ch1 else "-5.65854400E-04",
                 f"STAT:QUES:INST:ISUM{self.selected}:COND?": self.condition}
        return table[command]

    def close(self):
        self.is_connected = False


class MultiChannelTests(unittest.TestCase):
    def setUp(self):
        self.transport = BenchTransport()
        self.reader = E3648ReadOnlyReader(self.transport, profile())

    def test_profile_and_legacy_gate(self):
        p = profile()
        self.assertEqual(p.channel_count, 2)
        self.assertEqual(p.output_scope, OutputControlScope.INSTRUMENT)
        self.assertEqual(p.channel("2").limits("HIGH"), (20, 2.5))
        self.assertEqual(profile("E3645A").channel_count, 1)
        with self.assertRaises(UnsupportedDevice):
            create_driver(self.transport, p)
        with self.assertRaises(UnsupportedDevice):
            E3648ReadOnlyReader(self.transport, profile("E3645A"))
        self.assertEqual(self.transport.calls, [])

    def test_read_both_channels_and_restore_selection(self):
        snapshot = self.reader.read_snapshot()
        a, b = snapshot.channels
        self.assertFalse(snapshot.common_output_enabled)
        self.assertEqual(a.state.output_range, OutputRange.LOW)
        self.assertEqual(b.state.output_range, OutputRange.HIGH)
        self.assertEqual(a.state.voltage_setpoint, 2.5)
        self.assertEqual(b.state.voltage_setpoint, 12)
        self.assertTrue(a.protection.ovp_enabled)
        self.assertFalse(b.protection.ovp_enabled)
        self.assertLess(b.state.measured_current, 0)
        self.assertEqual(a.state.regulation_mode, RegulationMode.OFF)
        self.assertEqual(self.transport.selected, "2")
        self.assertEqual(self.transport.calls[-2:], ["INST:NSEL 2", "INST:NSEL?"])
        with self.assertRaises(ValueError):
            snapshot.channel("3")
        with self.assertRaises(ValueError):
            replace(snapshot, channels=(b, a))
        with self.assertRaises(ValueError):
            replace(snapshot, channels=(a, replace(b, state=replace(b.state, output_enabled=True))))

    def test_fast_refresh_preserves_per_channel_settings_and_timestamps(self):
        old = self.reader.read_snapshot()
        self.transport.calls.clear()
        new = self.reader.read_fast_snapshot()
        for before, after in zip(old.channels, new.channels):
            self.assertEqual(before.state.voltage_setpoint, after.state.voltage_setpoint)
            self.assertEqual(before.settings_timestamp_utc, after.settings_timestamp_utc)
            self.assertGreaterEqual(after.state.timestamp_utc, before.state.timestamp_utc)
        self.assertNotIn("VOLT?", self.transport.calls)
        self.assertNotIn("CURR?", self.transport.calls)
        self.assertNotIn("OUTP:TRAC?", self.transport.calls)
        self.assertEqual(self.transport.calls.count("MEAS:VOLT?"), 2)

    def test_output_on_refused_before_channel_selection(self):
        self.transport.output = "1"
        with self.assertRaises(ControlRejected):
            self.reader.read_snapshot()
        self.assertEqual(self.transport.calls, ["OUTP?"])

    def test_unverified_selection_reads_no_setpoints(self):
        self.transport.bad_select = True
        with self.assertRaises(InstrumentResponseError):
            self.reader.read_snapshot()
        self.assertNotIn("VOLT?", self.transport.calls)

    def test_ovp_flag_and_condition_failure_never_hidden_by_off(self):
        self.transport.trip = "1"
        self.transport.condition = "+3"
        for channel in self.reader.read_snapshot().channels:
            self.assertEqual(channel.state.regulation_mode, RegulationMode.FAULT)
            self.assertIn("OVERVOLTAGE_PROTECTION", channel.state.faults)
            self.assertIn("REGULATION_FAILURE", channel.state.faults)

    def test_failed_fast_read_invalidates_previous_snapshot_and_restores(self):
        self.reader.read_snapshot()
        self.transport.fail_query = "MEAS:VOLT?"
        with self.assertRaises(InstrumentResponseError):
            self.reader.read_fast_snapshot()
        self.assertEqual(self.transport.selected, "2")
        self.transport.fail_query = None
        with self.assertRaises(ControlRejected):
            self.reader.read_fast_snapshot()

    def test_fast_requires_full(self):
        with self.assertRaises(ControlRejected):
            self.reader.read_fast_snapshot()
        self.assertEqual(self.transport.calls, [])


if __name__ == "__main__":
    unittest.main()
