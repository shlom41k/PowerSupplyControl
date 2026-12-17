import unittest

from src.power_supply_control.discovery import open_identified_device
from src.power_supply_control.drivers.base import CommandVerificationError, ControlRejected, OutputRange
from src.power_supply_control.drivers.factory import create_driver
from src.power_supply_control.registry import DeviceRegistry
from src.power_supply_control.transport.base import Transport, TransportError
from src.power_supply_control.identity import DeviceIdentity


class SimulatedInstrument(Transport):
    def __init__(self, model="E3645A", **kwargs):
        self.model = model
        self.commands = []
        self.output = kwargs.get("output", False)
        self.output_range = kwargs.get("output_range", "LOW")
        self.voltage = kwargs.get("voltage", 1.0)
        self.current = kwargs.get("current", 0.1)
        self.condition = kwargs.get("condition", 0)
        self.ignore = kwargs.get("ignore", set())
        self.invalid_opc = kwargs.get("invalid_opc", False)
        self.round_voltage = kwargs.get("round_voltage", 0)
        self.fail_after_on = kwargs.get("fail_after_on", False)
        self.change_on_range = kwargs.get("change_on_range", False)
        self.open = False

    def connect(self):
        self.open = True

    def close(self):
        self.open = False

    def write(self, command):
        if not self.open:
            raise TransportError("Closed transport")
        self.commands.append(command)
        if command in self.ignore:
            return
        if command.startswith("APPL "):
            v, i = map(float, command[5:].split(","))
            self.voltage, self.current = v + self.round_voltage, i
        elif command.startswith("VOLT:RANG "):
            self.output_range = command.split()[1]
            if self.change_on_range:
                self.current = 0.5
        elif command.startswith("VOLT "):
            self.voltage = float(command.split()[1]) + self.round_voltage
        elif command.startswith("CURR "):
            self.current = float(command.split()[1])
        elif command == "OUTP ON":
            self.output = True
        elif command == "OUTP OFF":
            self.output = False
        elif command not in ("SYST:REM", "SYST:LOC"):
            raise AssertionError(command)

    def query(self, command):
        self.commands.append(command)
        if command == "*OPC?" and self.fail_after_on and self.output:
            raise TransportError("Simulated failure after enable")
        if self.model == "E3645A":
            low, high = "P35V", "P60V"
        else:
            low, high = "P25V", "P50V"
        responses = {
            "*IDN?": f"Agilent Technologies,{self.model},0,2.4-6.1-2.1",
            "OUTP?": str(int(self.output)),
            "VOLT:RANG?": low if self.output_range == "LOW" else high,
            "VOLT?": str(self.voltage),
            "CURR?": str(self.current),
            "MEAS:VOLT?": str(self.voltage if self.output else 0),
            "MEAS:CURR?": "0",
            "STAT:QUES:COND?": str(self.condition or (2 if self.output else 0)),
            "*OPC?": "0" if self.invalid_opc else "1",
        }
        return responses[command]


class ControlTests(unittest.TestCase):
    def setUp(self):
        self.registry = DeviceRegistry()

    def driver(self, sim):
        sim.connect()
        profile = self.registry.resolve(DeviceIdentity("Agilent Technologies", sim.model, "0", "1"))
        return create_driver(sim, profile)

    def mutation_commands(self, sim):
        return [x for x in sim.commands if x.startswith(("APPL ", "VOLT ", "CURR ", "VOLT:RANG ", "OUTP "))]

    def test_apply_both_models(self):
        for model in ("E3645A", "E3634A"):
            with self.subTest(model=model):
                sim = SimulatedInstrument(model)
                with open_identified_device(sim, self.registry) as device:
                    result = create_driver(sim, device.profile).set_setpoints(voltage=5, current=0.2)
                self.assertEqual(self.mutation_commands(sim), ["APPL 5,0.2"])
                idx = sim.commands.index("APPL 5,0.2")
                self.assertEqual(sim.commands[idx + 1], "*OPC?")
                self.assertEqual(result.voltage_setpoint, 5)
                self.assertEqual(result.current_limit, 0.2)
                self.assertFalse(result.output_enabled)
                self.assertFalse(sim.open)

    def test_individual_setpoints(self):
        sim = SimulatedInstrument()
        d = self.driver(sim)
        self.assertEqual(d.set_setpoints(voltage=2).current_limit, 0.1)
        self.assertEqual(d.set_setpoints(current=0.2).voltage_setpoint, 2)
        self.assertEqual(self.mutation_commands(sim), ["VOLT 2", "CURR 0.2"])

    def test_reject_nonfinite_negative_above_nominal(self):
        for kwargs in ({"voltage": float("nan")}, {"current": float("inf")},
                       {"voltage": -1}, {"voltage": 35.1}, {"current": 2.21},
                       {"voltage": True}, {}):
            with self.subTest(kwargs=kwargs):
                sim = SimulatedInstrument()
                with self.assertRaises(ControlRejected):
                    self.driver(sim).set_setpoints(**kwargs)
                self.assertEqual(self.mutation_commands(sim), [])

    def test_high_range_limits(self):
        for model, vmax, imax in (("E3645A", 60, 1.3), ("E3634A", 50, 4)):
            sim = SimulatedInstrument(model, output_range="HIGH")
            d = self.driver(sim)
            d.set_setpoints(voltage=vmax, current=imax)
            with self.assertRaises(ControlRejected):
                d.set_setpoints(current=imax+0.01)
            self.assertEqual(len(self.mutation_commands(sim)), 1)

    def test_setpoints_and_range_blocked_output_on(self):
        sim = SimulatedInstrument(output=True)
        d = self.driver(sim)
        with self.assertRaises(ControlRejected):
            d.set_setpoints(voltage=2)
        with self.assertRaises(ControlRejected):
            d.set_range(OutputRange.HIGH)
        self.assertEqual(self.mutation_commands(sim), [])

    def test_explicit_live_setpoints_preserve_output_and_range(self):
        for model in ("E3645A", "E3634A"):
            sim = SimulatedInstrument(model, output=True)
            d = self.driver(sim)
            result = d.set_setpoints(voltage=3, current=.2, allow_live=True,
                                     expected_output=True, expected_range=OutputRange.LOW)
            self.assertTrue(result.output_enabled)
            self.assertEqual((result.voltage_setpoint, result.current_limit), (3, .2))
            self.assertEqual(self.mutation_commands(sim), ["APPL 3,0.2"])

    def test_live_setpoint_stale_output_or_range_refused(self):
        sim = SimulatedInstrument(output=True)
        d = self.driver(sim)
        with self.assertRaises(ControlRejected):
            d.set_setpoints(voltage=2, allow_live=True, expected_output=False)
        with self.assertRaises(ControlRejected):
            d.set_setpoints(voltage=2, allow_live=True, expected_range=OutputRange.HIGH)
        self.assertEqual(self.mutation_commands(sim), [])

    def test_unverified_live_setpoint_best_effort_off(self):
        sim = SimulatedInstrument(output=True, ignore={"VOLT 3"})
        with self.assertRaises(CommandVerificationError):
            self.driver(sim).set_setpoints(voltage=3, allow_live=True)
        self.assertFalse(sim.output)
        self.assertEqual(self.mutation_commands(sim), ["VOLT 3", "OUTP OFF"])

    def test_output_state_enable_checks_range_and_returns_snapshot(self):
        sim = SimulatedInstrument()
        d = self.driver(sim)
        with self.assertRaises(ControlRejected):
            d.set_output_state(True, expected_voltage=1, expected_current=.1,
                               expected_range=OutputRange.HIGH)
        self.assertEqual(self.mutation_commands(sim), [])
        sim.commands.clear()
        state = d.set_output_state(True, expected_voltage=1, expected_current=.1,
                                   expected_range=OutputRange.LOW)
        self.assertTrue(state.output_enabled)
        self.assertEqual(sim.commands.count("MEAS:VOLT?"), 2)
        self.assertEqual(self.mutation_commands(sim), ["OUTP ON"])

    def test_range_change_both_directions(self):
        sim = SimulatedInstrument()
        d = self.driver(sim)
        self.assertEqual(d.set_range(OutputRange.HIGH).output_range, OutputRange.HIGH)
        self.assertEqual(d.set_range(OutputRange.LOW).output_range, OutputRange.LOW)
        self.assertEqual(self.mutation_commands(sim), ["VOLT:RANG HIGH", "VOLT:RANG LOW"])

    def test_range_change_rejects_incompatible_current_and_voltage(self):
        for kwargs, target in (({"current": 2.2}, OutputRange.HIGH),
                               ({"voltage": 50, "output_range": "HIGH"}, OutputRange.LOW)):
            sim = SimulatedInstrument(**kwargs)
            with self.assertRaises(ControlRejected):
                self.driver(sim).set_range(target)
            self.assertEqual(self.mutation_commands(sim), [])

    def test_invalid_range_and_noop(self):
        sim = SimulatedInstrument()
        d = self.driver(sim)
        with self.assertRaises(ControlRejected):
            d.set_range("WRONG")
        d.set_range(OutputRange.LOW)
        self.assertEqual(self.mutation_commands(sim), [])

    def test_unexpected_range_change_setpoints(self):
        sim = SimulatedInstrument(change_on_range=True)
        with self.assertRaises(CommandVerificationError):
            self.driver(sim).set_range(OutputRange.HIGH)
        self.assertEqual(self.mutation_commands(sim), ["VOLT:RANG HIGH"])

    def test_ignored_setpoint_or_range_command(self):
        sim = SimulatedInstrument(ignore={"VOLT 2", "VOLT:RANG HIGH"})
        d = self.driver(sim)
        with self.assertRaises(CommandVerificationError):
            d.set_setpoints(voltage=2)
        with self.assertRaises(CommandVerificationError):
            d.set_range(OutputRange.HIGH)
        self.assertEqual(self.mutation_commands(sim), ["VOLT 2", "VOLT:RANG HIGH"])

    def test_resolution_tolerance(self):
        sim = SimulatedInstrument(round_voltage=0.004)
        self.driver(sim).set_setpoints(voltage=2)
        sim = SimulatedInstrument("E3634A", round_voltage=0.004)
        with self.assertRaises(CommandVerificationError):
            self.driver(sim).set_setpoints(voltage=2)

    def test_bad_opc(self):
        sim = SimulatedInstrument(invalid_opc=True)
        with self.assertRaises(CommandVerificationError):
            self.driver(sim).set_setpoints(voltage=2)
        self.assertEqual(self.mutation_commands(sim), ["VOLT 2"])

    def test_output_on_and_off(self):
        sim = SimulatedInstrument()
        d = self.driver(sim)
        self.assertTrue(d.set_output(True, expected_voltage=1, expected_current=0.1))
        self.assertTrue(sim.output)
        self.assertFalse(d.set_output(False))
        self.assertFalse(sim.output)
        self.assertEqual(self.mutation_commands(sim), ["OUTP ON", "OUTP OFF"])

    def test_output_off_without_snapshot(self):
        sim = SimulatedInstrument(output=True, voltage=1000)
        self.assertFalse(self.driver(sim).set_output(False))
        self.assertEqual(sim.commands, ["OUTP OFF", "*OPC?", "OUTP?"])

    def test_enable_requires_matching_expected_values(self):
        for kwargs in ({}, {"expected_voltage": 1}, {"expected_voltage": 2, "expected_current": 0.1},
                       {"expected_voltage": 1, "expected_current": 0.2}):
            sim = SimulatedInstrument()
            with self.assertRaises(ControlRejected):
                self.driver(sim).set_output(True, **kwargs)
            self.assertEqual(self.mutation_commands(sim), [])

    def test_enable_rejects_faults_and_unknown_condition(self):
        for value in (512, 3, 4):
            sim = SimulatedInstrument(condition=value)
            with self.assertRaises(ControlRejected):
                self.driver(sim).set_output(True, expected_voltage=1, expected_current=0.1)
            self.assertEqual(self.mutation_commands(sim), [])

    def test_failed_enable_attempts_off(self):
        sim = SimulatedInstrument(fail_after_on=True)
        with self.assertRaises(TransportError):
            self.driver(sim).set_output(True, expected_voltage=1, expected_current=0.1)
        self.assertEqual(self.mutation_commands(sim), ["OUTP ON", "OUTP OFF"])
        self.assertFalse(sim.output)

    def test_unconfirmed_on_attempts_off(self):
        sim = SimulatedInstrument(ignore={"OUTP ON"})
        with self.assertRaises(CommandVerificationError):
            self.driver(sim).set_output(True, expected_voltage=1, expected_current=0.1)
        self.assertEqual(self.mutation_commands(sim), ["OUTP ON", "OUTP OFF"])

    def test_unconfirmed_off(self):
        sim = SimulatedInstrument(output=True, ignore={"OUTP OFF"})
        with self.assertRaises(CommandVerificationError):
            self.driver(sim).set_output(False)
        self.assertEqual(self.mutation_commands(sim), ["OUTP OFF"])


if __name__ == "__main__":
    unittest.main()
