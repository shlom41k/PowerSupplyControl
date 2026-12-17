import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from src.power_supply_control.discovery import open_identified_device
from src.power_supply_control.drivers.base import ControlRejected, MemoryOperationError, InstrumentResponseError
from src.power_supply_control.drivers.factory import create_driver
from src.power_supply_control.identity import DeviceIdentity
from src.power_supply_control.memory import list_memory, recall_slots
from src.power_supply_control.registry import DeviceRegistry
from src.power_supply_control.transport.serial_transport import SerialSettings, SerialTransport
from src.power_supply_control.transport.base import TransportError
from test_control import SimulatedInstrument
from test_discovery import FakeSerial


class MemorySimulator(SimulatedInstrument):
    def __init__(self, model="E3645A", **kwargs):
        super().__init__(model, **kwargs)
        self.names = {1: "TEST", 2: "", 3: "OTHER", 4: "", 5: "LAST"}
        self.slots = {
            1: ("LOW", 2.0, 0.2, False),
            2: ("HIGH", 3.0, 0.3, True),
        }
        self.error_queue = list(kwargs.get("errors", []))
        self.display = True
        self.fail_on_recall = kwargs.get("fail_on_recall", False)
        self.saved = []

    def write(self, command):
        if command.startswith("*SAV "):
            self.commands.append(command)
            slot = int(command.split()[1])
            self.slots[slot] = (self.output_range, self.voltage, self.current, self.output)
            self.saved.append(slot)
        elif command.startswith("*RCL "):
            self.commands.append(command)
            slot = int(command.split()[1])
            if slot in self.slots:
                self.output_range, self.voltage, self.current, self.output = self.slots[slot]
                if self.fail_on_recall:
                    raise TransportError("Lost link during recall")
            else:
                self.error_queue.append('-224,"Invalid saved state"')
        elif command.startswith("DISP:TEXT"):
            self.commands.append(command)
        else:
            super().write(command)

    def query(self, command):
        if command == "SYST:ERR?":
            self.commands.append(command)
            return self.error_queue.pop(0) if self.error_queue else '+0,"No error"'
        if command == "DISP?":
            self.commands.append(command)
            return str(int(self.display))
        if command.startswith("MEM:STAT:NAME? "):
            self.commands.append(command)
            if self.model != "E3645A":
                raise AssertionError("Unsupported name query on E363xA")
            return f'"{self.names[int(command.split()[1])]}"'
        return super().query(command)


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.registry = DeviceRegistry()

    def driver(self, sim):
        sim.connect()
        profile = self.registry.resolve(DeviceIdentity("Agilent Technologies", sim.model, "0", "1"))
        return create_driver(sim, profile)

    def memory_mutations(self, sim):
        return [c for c in sim.commands if c.startswith(("*SAV ", "*RCL ", "OUTP "))]

    @patch("src.power_supply_control.memory.sleep")
    def test_list_e3645a_only_queries_names(self, delay):
        sim = MemorySimulator()
        events = []
        locations = list_memory(self.driver(sim), display=True, on_progress=events.append)
        self.assertEqual([loc.name for loc in locations], ["TEST", "", "OTHER", "", "LAST"])
        self.assertEqual([loc.number for loc in locations], [1, 2, 3, 4, 5])
        self.assertTrue(all(loc.name_supported for loc in locations))
        self.assertEqual(self.memory_mutations(sim), [])
        self.assertEqual([e.percent for e in events], [0,20,40,60,80,100])
        self.assertIn('DISP:TEXT "LOADING....."', sim.commands)
        self.assertEqual(sim.commands[-1], "DISP:TEXT:CLE")

    def test_list_e3634a_no_queries_or_fake_progress(self):
        sim = MemorySimulator("E3634A")
        events = []
        locations = list_memory(self.driver(sim), display=True, on_progress=events.append)
        self.assertEqual([loc.number for loc in locations], [1, 2, 3])
        self.assertTrue(all(not loc.name_supported and loc.name is None for loc in locations))
        self.assertEqual(sim.commands, [])
        self.assertEqual(events, [])

    def test_name_query_numeric_argument_via_serial_transport(self):
        class NameSerial(FakeSerial):
            def write(self, data):
                if data == b"MEM:STAT:NAME? 1\n":
                    self.pending.extend(b'"TEST"\r\n')
                    return len(data)
                return super().write(data)
        transport = SerialTransport(SerialSettings("COM35"), serial_factory=NameSerial)
        transport.connect()
        try:
            self.assertEqual(transport.query("MEM:STAT:NAME? 1"), '"TEST"')
            with self.assertRaises(ValueError):
                transport.query("MEM:STAT:NAME? 1;OUTP ON")
        finally:
            transport.close()

    def test_save_requires_overwrite_confirmation_and_output_off(self):
        for kwargs, confirmed in (({}, False), ({"output": True}, True)):
            sim = MemorySimulator(**kwargs)
            with self.assertRaises(ControlRejected):
                self.driver(sim).save_memory_slot(1, confirm_overwrite=confirmed)
            self.assertEqual(self.memory_mutations(sim), [])

    def test_save_both_models(self):
        for model, slot in (("E3645A", 5), ("E3634A", 3)):
            sim = MemorySimulator(model)
            with open_identified_device(sim, self.registry) as d:
                state = create_driver(sim, d.profile).save_memory_slot(slot, confirm_overwrite=True)
            self.assertEqual(sim.saved, [slot])
            self.assertEqual(sim.slots[slot], ("LOW", 1, 0.1, False))
            self.assertFalse(state.output_enabled)
            self.assertFalse(sim.open)
            idx = sim.commands.index(f"*SAV {slot}")
            self.assertEqual(sim.commands[idx-1:idx+3],
                             ["SYST:ERR?", f"*SAV {slot}", "*OPC?", "SYST:ERR?"])

    def test_invalid_slots_and_unconfirmed_recall(self):
        for slots in ([], [1, 1], [0], [6], [True], [1, 4]):
            sim = MemorySimulator("E3634A")
            with self.assertRaises(ControlRejected):
                recall_slots(self.driver(sim), slots, confirm_unloaded=True)
            self.assertEqual(sim.commands, [])
        sim = MemorySimulator()
        with self.assertRaises(ControlRejected):
            self.driver(sim).recall_memory_slot(1)
        self.assertEqual(sim.commands, [])

    def test_recall_requires_initial_output_off(self):
        sim = MemorySimulator(output=True)
        with self.assertRaises(ControlRejected):
            self.driver(sim).recall_memory_slot(1, confirm_unloaded=True)
        self.assertEqual(self.memory_mutations(sim), [])

    def test_recall_on_state_immediately_sends_off(self):
        sim = MemorySimulator()
        observed = self.driver(sim).recall_memory_slot(2, confirm_unloaded=True)
        idx = sim.commands.index("*RCL 2")
        self.assertEqual(sim.commands[idx:idx+5], ["*RCL 2", "OUTP OFF", "*OPC?", "OUTP?", "SYST:ERR?"])
        self.assertFalse(observed.output_enabled)
        self.assertEqual(observed.voltage_setpoint, 3)
        self.assertEqual(observed.current_limit, 0.3)

    @patch("src.power_supply_control.memory.sleep")
    def test_selected_multi_recall_progress(self, delay):
        sim = MemorySimulator("E3634A")
        events = []
        result = recall_slots(self.driver(sim), [1, 2], confirm_unloaded=True,
                              display=True, on_progress=events.append)
        self.assertEqual([entry.number for entry in result], [1, 2])
        self.assertEqual([e.percent for e in events], [0,50,100])
        self.assertEqual(self.memory_mutations(sim), ["*RCL 1", "OUTP OFF", "*RCL 2", "OUTP OFF"])
        self.assertIn('DISP:TEXT "LOADING.."', sim.commands)
        self.assertEqual(sim.commands[-1], "DISP:TEXT:CLE")
        self.assertFalse(sim.output)
        self.assertEqual(sim.voltage, 3)

    def test_preexisting_error_reported_and_no_write(self):
        for op in ("save", "recall"):
            sim = MemorySimulator(errors=['-113,"Undefined header"'])
            d = self.driver(sim)
            with self.assertRaisesRegex(MemoryOperationError, "-113"):
                if op == "save":
                    d.save_memory_slot(1, confirm_overwrite=True)
                else:
                    d.recall_memory_slot(1, confirm_unloaded=True)
            self.assertEqual(self.memory_mutations(sim), [])

    def test_empty_recall_not_reported_as_success(self):
        sim = MemorySimulator()
        events = []
        with self.assertRaisesRegex(MemoryOperationError, "Invalid saved state"):
            recall_slots(self.driver(sim), [1, 3, 2], confirm_unloaded=True, on_progress=events.append)
        self.assertFalse(sim.output)
        self.assertNotIn("*RCL 2", sim.commands)
        self.assertEqual([e.completed for e in events], [0,1])

    def test_failure_after_recall_attempts_off(self):
        sim = MemorySimulator(fail_on_recall=True)
        with self.assertRaises(TransportError):
            self.driver(sim).recall_memory_slot(2, confirm_unloaded=True)
        self.assertFalse(sim.output)
        self.assertIn("OUTP OFF", sim.commands)

    def test_wrong_name_format_raises(self):
        sim = MemorySimulator()
        class BadName(MemorySimulator):
            def query(self, command):
                if command.startswith("MEM:STAT:NAME?"):
                    return "not quoted"
                return super().query(command)
        with self.assertRaises(InstrumentResponseError):
            self.driver(BadName()).read_memory_slot(1)

    def test_cli_requires_memory_confirmations(self):
        entry = Path(__file__).resolve().parents[1] / "src/main.py"
        for flags, expected in [
            (["--save-slot","5"], "--confirm-overwrite"),
            (["--recall-slot","1","2"], "--confirm-unloaded"),
            (["--memory","--recall-slot","1","--confirm-unloaded"], "Choose one action"),
        ]:
            proc = subprocess.run([sys.executable, str(entry), "--port", "COM35", "--remote", *flags],
                                  capture_output=True, text=True, timeout=5)
            self.assertEqual(proc.returncode, 2)
            self.assertIn(expected, proc.stderr)
            self.assertNotIn("Connecting to", proc.stdout)


if __name__ == "__main__":
    unittest.main()
