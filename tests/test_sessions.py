import subprocess
import sys
import unittest
from pathlib import Path
from threading import Event, get_ident
from time import monotonic, sleep
from unittest.mock import patch

from src.power_supply_control.drivers.base import ControlRejected, OutputRange
from src.power_supply_control.sessions import (
    DeviceManager, SessionBusy, SessionStatus, SessionUnavailable, canonical_port,
)
from src.power_supply_control.transport.serial_transport import SerialSettings
from src.power_supply_control.transport.base import TransportError
from test_memory import MemorySimulator


def wait_until(fn, timeout=3):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if fn():
            return
        sleep(0.005)
    raise AssertionError("Timed out waiting for worker transition")


class WorkerSimulator(MemorySimulator):
    """Record thread ownership and allow tests to gate one query deterministically."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.owner = None
        self.threads = set()
        self.gate_command = None
        self.gate_entered = Event()
        self.gate_release = Event()
        self.fail_command = None
        self.fail_local = False

    def _check_owner(self):
        thread = get_ident()
        self.threads.add(thread)
        if self.owner is not None and thread != self.owner:
            raise AssertionError("Serial I/O escaped the owner thread")

    def connect(self):
        self.owner = get_ident()
        self._check_owner()
        super().connect()

    def close(self):
        self._check_owner()
        super().close()

    def write(self, command):
        self._check_owner()
        if command == "SYST:LOC" and self.fail_local:
            raise TransportError("LOCAL failed")
        super().write(command)

    def query(self, command):
        self._check_owner()
        if command == self.gate_command:
            self.gate_entered.set()
            if not self.gate_release.wait(4):
                raise TransportError("test gate deadline")
        if command == self.fail_command:
            raise TransportError("Simulated link failure")
        return super().query(command)


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.a = WorkerSimulator("E3645A")
        self.b = WorkerSimulator("E3634A", voltage=3, current=0.2)
        self.devices = {"COM35": self.a, "COM37": self.b}
        self.manager = DeviceManager(transport_factory=lambda s: self.devices[s.port],
                                     poll_interval=0.1)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        for device in self.devices.values():
            device.gate_release.set()
        self.assertEqual(self.manager.close(timeout=6), ())

    def connect(self, port, display=False):
        return self.manager.connect(SerialSettings(port), allow_remote=True, display=display)

    def ready(self, port):
        session = self.connect(port)
        wait_until(lambda: session.snapshot.status == SessionStatus.READY)
        return session

    def test_two_models_independent_identity_and_polling(self):
        a = self.connect("COM35")
        b = self.connect("COM37")
        wait_until(lambda: a.snapshot.samples >= 3 and b.snapshot.samples >= 3)
        self.assertEqual(a.snapshot.identity.model, "E3645A")
        self.assertEqual(b.snapshot.identity.model, "E3634A")
        self.assertEqual(a.snapshot.identity.serial_number, b.snapshot.identity.serial_number)
        self.assertEqual(len(a.snapshot.memory), 5)
        self.assertEqual(len(b.snapshot.memory), 3)
        self.assertEqual(a.snapshot.state.voltage_setpoint, 1)
        self.assertEqual(b.snapshot.state.voltage_setpoint, 3)
        self.assertNotEqual(self.a.owner, self.b.owner)
        self.assertNotEqual(self.a.owner, get_ident())
        for sim in (self.a, self.b):
            self.assertEqual(sim.commands.count("*IDN?"), 1)
            self.assertEqual(sim.commands.count("SYST:REM"), 1)
            self.assertFalse(any(c.startswith(("*RCL", "*SAV", "OUTP ", "APPL ", "DISP:TEXT")) for c in sim.commands))
        self.assertFalse(any(c.startswith("MEM:STAT:NAME?") for c in self.b.commands))
        self.assertEqual(self.manager.close(timeout=3), ())
        for sim in (self.a, self.b):
            self.assertFalse(sim.open)
            self.assertEqual(sim.commands[-1], "SYST:LOC")
            self.assertEqual(len(sim.threads), 1)
        self.assertIsNone(a.snapshot.state)
        self.assertEqual(a.snapshot.status, SessionStatus.DISCONNECTED)

    @patch("src.power_supply_control.state_reader.sleep")
    @patch("src.power_supply_control.memory.sleep")
    def test_initial_display_only_no_polling_animation(self, *_):
        a = self.connect("COM35", display=True)
        b = self.connect("COM37", display=True)
        wait_until(lambda: a.snapshot.samples >= 3 and b.snapshot.samples >= 3)
        self.assertEqual(self.a.commands.count('DISP:TEXT "READING"'), 1)
        self.assertEqual(self.b.commands.count('DISP:TEXT "READING"'), 1)
        self.assertIn('DISP:TEXT "LOADING....."', self.a.commands)
        self.assertFalse(any("LOADING" in c for c in self.b.commands))

    def test_slow_unit_does_not_block_other_unit_or_caller(self):
        self.a.gate_command = "*IDN?"
        a = self.connect("COM35")
        self.assertTrue(self.a.gate_entered.wait(2))
        b = self.ready("COM37")
        self.assertEqual(a.snapshot.status, SessionStatus.CONNECTING)
        wait_until(lambda: b.snapshot.samples >= 3)
        result = b.set_setpoints(voltage=4, current=0.3).result(2)
        self.assertEqual(result.voltage_setpoint, 4)
        self.assertEqual(self.a.voltage, 1)
        self.a.gate_release.set()
        wait_until(lambda: a.snapshot.status == SessionStatus.READY)

    def test_setpoints_range_and_off_are_targeted(self):
        a, b = self.ready("COM35"), self.ready("COM37")
        a.set_setpoints(voltage=2, current=0.1).result(2)
        b.set_setpoints(voltage=4, current=0.2).result(2)
        b.set_range(OutputRange.HIGH).result(2)
        b.set_output(False).result(2)
        self.assertEqual(a.snapshot.state.voltage_setpoint, 2)
        self.assertEqual(b.snapshot.state.voltage_setpoint, 4)
        self.assertEqual(a.snapshot.state.output_range, OutputRange.LOW)
        self.assertEqual(b.snapshot.state.output_range, OutputRange.HIGH)
        self.assertNotIn("OUTP OFF", self.a.commands)
        self.assertNotIn("APPL 4,0.2", self.a.commands)
        self.assertNotIn("APPL 2,0.1", self.b.commands)

    def test_commands_execute_concurrently_on_different_ports(self):
        a, b = self.ready("COM35"), self.ready("COM37")
        self.a.gate_command = "*OPC?"
        af = a.set_setpoints(voltage=2, current=0.2)
        self.assertTrue(self.a.gate_entered.wait(2))
        bf = b.set_setpoints(voltage=5, current=0.3)
        self.assertEqual(bf.result(2).voltage_setpoint, 5)
        self.assertFalse(af.done())
        self.assertFalse(a.snapshot.state_is_current)
        self.a.gate_release.set()
        self.assertEqual(af.result(2).voltage_setpoint, 2)

    def test_failed_control_clears_snapshot_and_is_not_retried(self):
        a, b = self.ready("COM35"), self.ready("COM37")
        self.a.invalid_opc = True
        with self.assertRaisesRegex(ValueError, "OPC"):
            a.set_setpoints(voltage=2, current=0.2).result(2)
        self.assertTrue(a.join(2))
        self.assertEqual(a.snapshot.status, SessionStatus.ERROR)
        self.assertIsNone(a.snapshot.state)
        self.assertEqual(self.a.commands.count("APPL 2,0.2"), 1)
        self.assertEqual(b.snapshot.status, SessionStatus.READY)

    def test_rejected_command_does_not_close_or_mutate_session(self):
        a = self.ready("COM35")
        with self.assertRaises(ControlRejected):
            a.set_setpoints(voltage=100, current=1).result(2)
        self.assertEqual(a.snapshot.status, SessionStatus.READY)
        self.assertIsNotNone(a.snapshot.error)
        self.assertFalse(any(c.startswith("APPL ") for c in self.a.commands))
        a.set_setpoints(voltage=4, current=0.2).result(2)
        self.assertIsNone(a.snapshot.error)

    def test_output_on_confirmation_and_memory_guards(self):
        a = self.ready("COM35")
        with self.assertRaises(ControlRejected):
            a.set_output(True, expected_voltage=1, expected_current=0.1)
        with self.assertRaises(ControlRejected):
            a.save_slot(1).result(2)
        with self.assertRaises(ControlRejected):
            a.recall_slots([1]).result(2)
        self.assertFalse(any(c.startswith(("OUTP ON", "*SAV", "*RCL")) for c in self.a.commands))
        self.assertEqual(a.snapshot.status, SessionStatus.READY)

    def test_explicit_memory_operations(self):
        a = self.ready("COM35")
        a.save_slot(5, confirm_overwrite=True).result(2)
        a.set_setpoints(voltage=3, current=0.2).result(2)
        result = a.recall_slots([5], confirm_unloaded=True).result(2)
        self.assertEqual(result[0].state.voltage_setpoint, 1)
        self.assertEqual(a.snapshot.state.voltage_setpoint, 1)
        self.assertFalse(self.a.output)

    def test_duplicate_com_alias_blocked_and_permission_required(self):
        a = self.ready("COM35")
        self.assertEqual(canonical_port(r"\\.\com35"), "COM35")
        for alias in ("com35", r"\\.\COM35", " COM35 ", "COM035"):
            with self.assertRaises(SessionUnavailable):
                self.connect(alias)
        with self.assertRaises(ControlRejected):
            self.manager.connect(SerialSettings("COM37"))
        self.assertIs(self.manager.get("com35"), a)

    def test_inflight_poll_and_pending_command_cancel_on_disconnect(self):
        a = self.ready("COM35")
        self.a.gate_command = "MEAS:VOLT?"
        self.assertTrue(self.a.gate_entered.wait(2))
        f = a.set_setpoints(voltage=3, current=0.2)
        with self.assertRaises(SessionBusy):
            a.set_setpoints(voltage=2, current=0.1)
        self.assertFalse(a.snapshot.state_is_current)
        self.manager.disconnect("COM35")
        self.assertTrue(f.cancelled())
        self.assertEqual(a.snapshot.status, SessionStatus.DISCONNECTING)
        self.a.gate_release.set()
        self.assertTrue(a.join(2))
        self.assertNotIn("APPL 3,0.2", self.a.commands)
        self.assertEqual(a.snapshot.status, SessionStatus.DISCONNECTED)

    def test_running_operation_finishes_before_local(self):
        a = self.ready("COM35")
        self.a.gate_command = "*OPC?"
        f = a.set_setpoints(voltage=2, current=0.2)
        self.assertTrue(self.a.gate_entered.wait(2))
        a.request_disconnect()
        self.assertFalse(f.done())
        self.assertNotIn("SYST:LOC", self.a.commands)
        self.a.gate_release.set()
        self.assertEqual(f.result(2).voltage_setpoint, 2)
        self.assertTrue(a.join(2))
        self.assertEqual(self.a.commands[-1], "SYST:LOC")

    def test_link_failure_fails_pending_future_other_unit_keeps_polling(self):
        a, b = self.ready("COM35"), self.ready("COM37")
        self.a.gate_command = "MEAS:VOLT?"
        self.assertTrue(self.a.gate_entered.wait(2))
        future = a.set_setpoints(voltage=2, current=0.2)
        self.a.fail_command = "MEAS:VOLT?"
        self.a.gate_release.set()
        with self.assertRaises(SessionUnavailable):
            future.result(2)
        self.assertTrue(a.join(2))
        self.assertEqual(a.snapshot.status, SessionStatus.ERROR)
        self.assertIsNone(a.snapshot.state)
        self.assertFalse(self.a.open)
        self.assertNotIn("APPL 2,0.2", self.a.commands)
        count = b.snapshot.samples
        wait_until(lambda: b.snapshot.samples > count)
        self.assertEqual(b.snapshot.status, SessionStatus.READY)

    def test_manual_reconnect_after_error_never_replays(self):
        self.a.fail_command = "*IDN?"
        a = self.connect("COM35")
        self.assertTrue(a.join(2))
        self.assertEqual(a.snapshot.status, SessionStatus.ERROR)
        self.assertFalse(self.a.open)
        self.a.fail_command = None
        b = self.ready("COM35")
        self.assertIsNot(a, b)
        self.assertEqual(self.a.commands.count("SYST:REM"), 2)

    def test_disconnect_preserves_output_and_other_session(self):
        self.a.output = True
        a, b = self.ready("COM35"), self.ready("COM37")
        self.manager.disconnect("COM35")
        self.assertTrue(a.join(2))
        self.assertTrue(self.a.output)
        self.assertNotIn("OUTP OFF", self.a.commands)
        self.assertEqual(b.snapshot.status, SessionStatus.READY)
        self.assertTrue(self.b.open)

    def test_local_failure_reported_without_claiming_clean_disconnect(self):
        a = self.ready("COM35")
        self.a.fail_local = True
        a.request_disconnect()
        self.assertTrue(a.join(2))
        self.assertEqual(a.snapshot.status, SessionStatus.ERROR)
        self.assertIn("LOCAL failed", a.snapshot.error)
        self.assertFalse(self.a.open)

    def test_stop_timeout_does_not_force_kill_or_reuse_port(self):
        self.a.gate_command = "*IDN?"
        a = self.connect("COM35")
        self.assertTrue(self.a.gate_entered.wait(2))
        self.assertEqual(self.manager.close(timeout=0.01), ("COM35",))
        self.assertTrue(a.alive)
        with self.assertRaises(SessionUnavailable):
            self.connect("COM35")
        self.a.gate_release.set()
        self.assertEqual(self.manager.close(timeout=2), ())

    def test_invalid_model_never_enters_ready(self):
        self.a.model = "UNKNOWN"
        a = self.connect("COM35")
        self.assertTrue(a.join(2))
        self.assertEqual(a.snapshot.status, SessionStatus.ERROR)
        self.assertIsNone(a.snapshot.identity)
        self.assertFalse(self.a.open)
        self.assertFalse(any(c.startswith("MEM:STAT:NAME?") for c in self.a.commands))


class MultiCliTests(unittest.TestCase):
    def test_monitor_cli_with_two_simulators(self):
        root = Path(__file__).resolve().parents[1]
        code = """
import sys
sys.path[:0] = ["src", "tests"]
import multi
from test_sessions import WorkerSimulator
from power_supply_control.sessions import DeviceManager
a = WorkerSimulator("E3645A")
b = WorkerSimulator("E3634A", voltage=2)
devices = {"COM35": a, "COM37": b}
multi.DeviceManager = lambda **kwargs: DeviceManager(
    transport_factory=lambda settings: devices[settings.port], **kwargs
)
rc = multi.main(["--ports", "COM35", "COM37", "--remote",
                 "--duration", "0.75", "--interval", "0.1"])
assert a.commands[-1] == b.commands[-1] == "SYST:LOC"
assert not a.open and not b.open
raise SystemExit(rc)
"""
        proc = subprocess.run([sys.executable, "-c", code], cwd=root,
                              text=True, capture_output=True, timeout=8)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertRegex(proc.stdout, r"COM35\s+E3645A\s+READY")
        self.assertRegex(proc.stdout, r"COM37\s+E3634A\s+READY")
        self.assertRegex(proc.stdout, r"COM35\s+E3645A\s+DISCONNECTED")
        self.assertRegex(proc.stdout, r"COM37\s+E3634A\s+DISCONNECTED")

    def test_invalid_options_before_connect(self):
        script = Path(__file__).resolve().parents[1] / "src" / "multi.py"
        cases = [
            ["--ports", "COM35", "COM37"],
            ["--ports", "COM35", "com35", "--remote"],
            ["--ports", "COM35", "--remote", "--interval", "0"],
            ["--ports", "COM35", "--remote", "--duration", "nan"],
        ]
        for args in cases:
            with self.subTest(args=args):
                proc = subprocess.run([sys.executable, str(script), *args],
                                      text=True, capture_output=True, timeout=5)
                self.assertEqual(proc.returncode, 2)
                self.assertNotIn("Persistent sessions.", proc.stdout)


if __name__ == "__main__":
    unittest.main()
