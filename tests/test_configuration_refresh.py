"""Regression coverage for explicit, readback-verified memory refresh and identification."""
import unittest
from time import monotonic, sleep
from unittest.mock import patch

from src.power_supply_control.drivers.base import ControlRejected, OutputRange, CommandVerificationError
from src.power_supply_control.gui.demo import DemoTransport
from src.power_supply_control.sessions import DeviceManager, SessionStatus
from src.power_supply_control.transport.serial_transport import SerialSettings


class RecordingDemo(DemoTransport):
    def __init__(self, settings):
        super().__init__(settings)
        self.commands = []
        self.recalled = None
        self.fail_off_at = None
        self.display_enabled = True

    def write(self, cmd):
        self.commands.append(cmd)
        if cmd.startswith("*RCL "):
            self.recalled = int(cmd.split()[1])
        if cmd == "OUTP OFF" and self.fail_off_at is not None and self.recalled == self.fail_off_at:
            return
        super().write(cmd)

    def query(self, cmd):
        self.commands.append(cmd)
        if cmd == "DISP?":
            return str(int(self.display_enabled))
        return super().query(cmd)


class RefreshTests(unittest.TestCase):
    def setUp(self):
        self.instruments = {}
        self.initial_output = False
        def factory(settings):
            instrument = RecordingDemo(settings)
            instrument.output = self.initial_output
            self.instruments[settings.port] = instrument
            return instrument
        self.manager = DeviceManager(transport_factory=factory, poll_interval=30)
        self.addCleanup(self.manager.close, timeout=4)

    def connect(self, port, *, auto=False):
        session = self.manager.connect(SerialSettings(port), allow_remote=True, display=False, refresh_on_connect=auto)
        deadline = monotonic() + 3
        while session.snapshot.status == SessionStatus.CONNECTING and monotonic() < deadline:
            sleep(0.005)
        self.assertEqual(session.snapshot.status, SessionStatus.READY)
        return session, self.instruments[port]

    def test_both_models_scan_exact_slots_and_verify_output(self):
        for port, count in (("COM35", 5), ("COM37", 3)):
            with self.subTest(port=port):
                session, instrument = self.connect(port)
                self.assertEqual(session.snapshot.configurations, ())
                self.assertFalse(any(c.startswith("*RCL ") for c in instrument.commands))
                for n in range(1, count+1):
                    instrument.slots[n] = (float(n), n/10, "HIGH" if n%2 == 0 else "LOW", n == 2)
                result = session.refresh_configurations(confirm_unloaded=True, display=False).result(timeout=3)
                self.assertEqual([n.number for n in result], list(range(1, count+1)))
                self.assertTrue(all(not r.state.output_enabled for r in result))
                records = session.snapshot.configurations
                self.assertEqual([r.voltage for r in records], list(range(1, count+1)))
                self.assertEqual(records[1].output_range, OutputRange.HIGH)
                self.assertEqual(records[1].current, 0.2)
                self.assertEqual(instrument.voltage, 0)
                self.assertEqual(instrument.current, .1)
                self.assertEqual(instrument.slots[count][1], count/10)
                self.assertEqual(session.snapshot.state.voltage_setpoint, 0)
                self.assertEqual(session.snapshot.state.current_limit, .1)
                self.assertFalse(instrument.output)
                for i in range(1, count+1):
                    pos = instrument.commands.index(f"*RCL {i}")
                    self.assertEqual(instrument.commands[pos+1], "OUTP OFF")
                    end = (instrument.commands.index(f"*RCL {i+1}")
                           if i < count else len(instrument.commands))
                    self.assertIn("OUTP?", instrument.commands[pos+2:end])

    def test_auto_refresh_scans_before_ready_for_both_models(self):
        for port, count in (("COM35", 5), ("COM37", 3)):
            session, instrument = self.connect(port, auto=True)
            self.assertEqual(len(session.snapshot.configurations), count)
            self.assertEqual(instrument.voltage, 0)
            self.assertEqual(instrument.current, .1)
            self.assertFalse(instrument.output)
            self.assertEqual(session.snapshot.state.voltage_setpoint, 0)
            self.assertEqual(session.snapshot.state.current_limit, .1)
            self.assertEqual([c for c in instrument.commands if c.startswith("*RCL ")],
                             [f"*RCL {i}" for i in range(1, count+1)])

    def test_auto_refresh_skips_an_already_enabled_instrument(self):
        self.initial_output = True
        session, instrument = self.connect("COM37", auto=True)
        self.assertIn("skipped", session.snapshot.error)
        self.assertEqual(session.snapshot.configurations, ())
        self.assertTrue(instrument.output)
        self.assertFalse(any(c.startswith(("*RCL ", "OUTP ", "VOLT ")) for c in instrument.commands))

    def test_refresh_rejected_without_confirmation_or_when_output_on(self):
        session, instrument = self.connect("COM35")
        with self.assertRaises(ControlRejected):
            session.refresh_configurations(confirm_unloaded=False, display=False)
        instrument.output = True
        with self.assertRaises(ControlRejected):
            session.refresh_configurations(confirm_unloaded=True, display=False).result(timeout=3)
        self.assertFalse(any(c.startswith("*RCL ") for c in instrument.commands))
        self.assertTrue(instrument.output)

    def test_failed_off_verification_stops_scan(self):
        session, instrument = self.connect("COM35")
        instrument.slots[2] = (2, 0.2, "LOW", True)
        instrument.fail_off_at = 2
        with self.assertRaises(CommandVerificationError):
            session.refresh_configurations(confirm_unloaded=True, display=False).result(timeout=3)
        self.assertTrue(session.join(3))
        self.assertEqual(session.snapshot.status, SessionStatus.ERROR)
        self.assertEqual([c for c in instrument.commands if c.startswith("*RCL ")], ["*RCL 1", "*RCL 2"])
        self.assertEqual([r.number for r in session.snapshot.configurations], [1])
        self.assertTrue(instrument.output)  # OFF cannot be guaranteed when the instrument ignores it.

    def test_observations_saved_recalled_and_not_persisted_across_sessions(self):
        session, instrument = self.connect("COM37")
        session.save_slot(1, confirm_overwrite=True).result(timeout=3)
        self.assertEqual(session.snapshot.configurations[0].source, "save")
        instrument.slots[1] = (4, .3, "HIGH", False)
        session.recall_slots([1], confirm_unloaded=True, display=False).result(timeout=3)
        record = session.snapshot.configurations[0]
        self.assertEqual((record.voltage, record.current, record.source), (4, .3, "recall"))
        self.manager.disconnect("COM37")
        self.assertTrue(session.join(3))
        session, _ = self.connect("COM37")
        self.assertEqual(session.snapshot.configurations, ())

    def test_say_hello_and_beep_do_not_change_output(self):
        session, instrument = self.connect("COM37")
        with patch("src.power_supply_control.sessions.sleep") as dwell:
            session.say_hello().result(timeout=3)
            dwell.assert_called_once_with(1.0)
        self.assertIn('DISP:TEXT "HELLO WORLD"', instrument.commands)
        self.assertEqual(instrument.display, "")
        with patch("src.power_supply_control.sessions.sleep") as dwell:
            session.say_beep().result(timeout=3)
            dwell.assert_called_once_with(1.0)
        self.assertIn("SYST:BEEP", instrument.commands)
        self.assertIn('DISP:TEXT "BEEP"', instrument.commands)
        self.assertEqual(instrument.display, "")
        instrument.display_enabled = False
        count = instrument.commands.count('DISP:TEXT "HELLO WORLD"')
        with self.assertRaises(ControlRejected):
            session.say_hello().result(timeout=3)
        self.assertEqual(instrument.commands.count('DISP:TEXT "HELLO WORLD"'), count)
        self.assertFalse(any(c.startswith("OUTP ") for c in instrument.commands))


if __name__ == "__main__":
    unittest.main()
