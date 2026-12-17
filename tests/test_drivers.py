import unittest
from unittest.mock import patch

from src.power_supply_control.discovery import open_identified_device
from src.power_supply_control.drivers.base import InstrumentResponseError, OutputRange, RegulationMode
from src.power_supply_control.drivers.factory import create_driver
from src.power_supply_control.drivers.keysight_e363x import KeysightE363xDriver
from src.power_supply_control.drivers.keysight_e364x import KeysightE364xDriver
from src.power_supply_control.identity import DeviceIdentity
from src.power_supply_control.registry import DeviceRegistry
from src.power_supply_control.state_reader import acquire_state
from src.power_supply_control.transport.base import TransportError
from src.power_supply_control.transport.serial_transport import SerialSettings, SerialTransport
from test_discovery import FakeSerial


class StateSerial(FakeSerial):
    def __init__(self, replies, fail_write=None, **kwargs):
        super().__init__(**kwargs)
        self.replies = {cmd: list(value) if isinstance(value, list) else value
                        for cmd, value in replies.items()}
        self.fail_write = fail_write

    def write(self, data):
        self.writes.append(data)
        if data == self.fail_write:
            raise OSError("simulated write failure")
        if data.endswith(b"?\n"):
            cmd = data.decode().strip()
            answer = self.replies[cmd]
            if isinstance(answer, list):
                answer = answer.pop(0)
            self.pending.extend(answer)
        return len(data)


def build_state(model="E3645A", **changes):
    manufacturer = "Agilent Technologies" if model == "E3645A" else "HEWLETT-PACKARD"
    responses = {
        "*IDN?": f"{manufacturer},{model},0,2.4-6.1-2.1\n".encode(),
        "OUTP?": b"1\n",
        "VOLT:RANG?": b"P35V\n" if model == "E3645A" else b"P25V\n",
        "VOLT?": b"+1.200000E+01\n",
        "CURR?": b"+5.000000E-01\n",
        "MEAS:VOLT?": b"+1.200200E+01\n",
        "MEAS:CURR?": b"+3.540000E-01\n",
        "STAT:QUES:COND?": b"2\n",
        "DISP?": b"1\n",
    }
    fail_write = changes.pop("fail_write", None)
    responses.update(changes)
    created = []

    def factory(**kwargs):
        fake = StateSerial(responses, fail_write=fail_write, **kwargs)
        created.append(fake)
        return fake

    t = SerialTransport(SerialSettings("COM35" if model == "E3645A" else "COM37",
                                      timeout=0.025), serial_factory=factory)
    return t, created


class DriverTests(unittest.TestCase):
    def setUp(self):
        self.registry = DeviceRegistry()

    def read(self, t, display=False, on_progress=None):
        with open_identified_device(t, self.registry) as device:
            driver = create_driver(t, device.profile)
            return driver, acquire_state(driver, display=display, on_progress=on_progress)

    def test_e3645a_driver_and_state(self):
        t, created = build_state()
        driver, state = self.read(t)
        self.assertIsInstance(driver, KeysightE364xDriver)
        self.assertEqual(state.output_range, OutputRange.LOW)
        self.assertTrue(state.output_enabled)
        self.assertEqual(state.regulation_mode, RegulationMode.CV)
        self.assertEqual(state.voltage_setpoint, 12.0)
        self.assertEqual(state.current_limit, 0.5)
        self.assertAlmostEqual(state.measured_power, 4.248708)
        self.assertEqual(created[0].writes, [b"SYST:REM\n", b"*IDN?\n", b"OUTP?\n",
            b"VOLT:RANG?\n", b"VOLT?\n", b"CURR?\n", b"MEAS:VOLT?\n", b"MEAS:CURR?\n",
            b"STAT:QUES:COND?\n", b"VOLT:RANG?\n", b"OUTP?\n", b"SYST:LOC\n"])
        self.assertTrue(created[0].closed)

    def test_e3634a_driver_high_cc(self):
        t, _ = build_state("E3634A", **{"VOLT:RANG?": b"P50V\n", "STAT:QUES:COND?": b"1\n"})
        driver, state = self.read(t)
        self.assertIsInstance(driver, KeysightE363xDriver)
        self.assertEqual(state.output_range, OutputRange.HIGH)
        self.assertEqual(state.regulation_mode, RegulationMode.CC)

    def test_output_off_not_inferred_from_measurements(self):
        t, _ = build_state(**{"OUTP?": b"0\n", "STAT:QUES:COND?": b"0\n"})
        _, state = self.read(t)
        self.assertFalse(state.output_enabled)
        self.assertEqual(state.regulation_mode, RegulationMode.OFF)
        self.assertAlmostEqual(state.measured_voltage, 12.002)

    def test_unregulated(self):
        t, _ = build_state(**{"STAT:QUES:COND?": b"0\n"})
        _, state = self.read(t)
        self.assertEqual(state.regulation_mode, RegulationMode.UNREGULATED)

    def test_faults_have_priority_over_cv(self):
        t, _ = build_state("E3634A", **{"STAT:QUES:COND?": b"1538\n"})
        _, state = self.read(t)
        self.assertEqual(state.regulation_mode, RegulationMode.FAULT)
        self.assertEqual(state.faults, ("OVERVOLTAGE_PROTECTION", "OVERCURRENT_PROTECTION"))

    def test_regulation_failure(self):
        t, _ = build_state(**{"STAT:QUES:COND?": b"3\n"})
        _, state = self.read(t)
        self.assertEqual(state.regulation_mode, RegulationMode.FAULT)
        self.assertIn("REGULATION_FAILURE", state.faults)

    def test_unknown_condition_bits(self):
        t, _ = build_state(**{"STAT:QUES:COND?": b"1026\n"})
        _, state = self.read(t)
        self.assertEqual(state.regulation_mode, RegulationMode.UNKNOWN)

    def test_invalid_replies(self):
        for command, reply in [
            ("OUTP?", b"maybe\n"), ("VOLT:RANG?", b"P50V\n"),
            ("VOLT?", b"NAN\n"), ("CURR?", b"Inf\n"),
            ("MEAS:VOLT?", b"abc\n"), ("STAT:QUES:COND?", b"65536\n")
        ]:
            with self.subTest(command=command):
                t, created = build_state(**{command: reply})
                with self.assertRaises(InstrumentResponseError):
                    self.read(t)
                self.assertEqual(created[0].writes[-1], b"SYST:LOC\n")
                self.assertTrue(created[0].closed)

    def test_state_change_detected(self):
        for command, replies in (("OUTP?", [b"0\n", b"1\n"]),
                                 ("VOLT:RANG?", [b"P35V\n", b"P60V\n"])):
            with self.subTest(command=command):
                t, created = build_state(**{command: replies})
                with self.assertRaisesRegex(InstrumentResponseError, "changed"):
                    self.read(t)
                self.assertTrue(created[0].closed)

    @patch("src.power_supply_control.state_reader.sleep")
    def test_display_sequence_and_cleanup(self, delay):
        t, created = build_state()
        self.read(t, display=True)
        w = created[0].writes
        self.assertEqual(w[:4], [b"SYST:REM\n", b"*IDN?\n", b"DISP?\n", b'DISP:TEXT "READING"\n'])
        self.assertEqual(w[-2:], [b"DISP:TEXT:CLE\n", b"SYST:LOC\n"])
        messages = [command for command in w if command.startswith(b'DISP:TEXT "')]
        self.assertEqual(messages, [
            f'DISP:TEXT "READING{"." * n}"\n'.encode() for n in range(6)
        ])
        self.assertEqual(w.count(b"DISP?\n"), 1)
        self.assertEqual(delay.call_count, 6)

    def test_display_off_is_not_forced_on(self):
        t, created = build_state(**{"DISP?": b"0\n"})
        self.read(t, display=True)
        self.assertFalse(any(b"DISP:TEXT" in x for x in created[0].writes))

    def test_display_cleanup_on_parse_error(self):
        t, created = build_state(**{"VOLT?": b"bad\n"})
        with self.assertRaises(InstrumentResponseError):
            self.read(t, display=True)
        self.assertEqual(created[0].writes[-2:], [b"DISP:TEXT:CLE\n", b"SYST:LOC\n"])
        self.assertTrue(created[0].closed)

    def test_timeout_preserves_original_error(self):
        t, created = build_state(**{"MEAS:CURR?": b""})
        with self.assertRaisesRegex(TransportError, "deadline"):
            self.read(t, display=True)
        self.assertTrue(created[0].closed)

    def test_local_failure_reported(self):
        t, created = build_state(fail_write=b"SYST:LOC\n")
        with self.assertRaisesRegex(TransportError, "write failure"):
            self.read(t)
        self.assertTrue(created[0].closed)

    def test_display_input_limits(self):
        t, _ = build_state()
        with open_identified_device(t, self.registry) as device:
            driver = create_driver(t, device.profile)
            for text in ('a', 'A"\nOUTP ON', 'A'*12):
                with self.subTest(text=text), self.assertRaises(ValueError):
                    driver.show_message(text)

    def test_two_devices_with_same_serial(self):
        t1, _ = build_state()
        t2, _ = build_state("E3634A")
        with open_identified_device(t1, self.registry) as d1:
            with open_identified_device(t2, self.registry) as d2:
                self.assertEqual(d1.identity.serial_number, d2.identity.serial_number)
                self.assertNotEqual(t1.settings.port, t2.settings.port)
                self.assertEqual(create_driver(t1, d1.profile).read_state().output_range, OutputRange.LOW)
                self.assertEqual(create_driver(t2, d2.profile).read_state().output_range, OutputRange.LOW)


if __name__ == "__main__":
    unittest.main()
