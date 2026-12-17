import unittest
from unittest.mock import patch

from src.power_supply_control.discovery import open_identified_device
from src.power_supply_control.drivers.base import InstrumentResponseError
from src.power_supply_control.drivers.factory import create_driver
from src.power_supply_control.progress import ReadingProgress
from src.power_supply_control.registry import DeviceRegistry
from src.power_supply_control.state_reader import acquire_state
from test_drivers import build_state


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.registry = DeviceRegistry()

    @patch("src.power_supply_control.state_reader.sleep")
    def test_events_without_display(self, delay):
        t, created = build_state()
        events = []
        writes_at_event = []
        with open_identified_device(t, self.registry) as d:
            def callback(event):
                events.append(event)
                writes_at_event.append(created[0].writes[-1])
            acquire_state(create_driver(t, d.profile), on_progress=callback)
        self.assertEqual([e.percent for e in events], [0, 20, 40, 60, 80, 100])
        self.assertEqual([e.text for e in events], ["READING" + "." * n for n in range(6)])
        self.assertEqual(writes_at_event, [b"*IDN?\n", b"VOLT:RANG?\n", b"CURR?\n",
                                           b"MEAS:CURR?\n", b"STAT:QUES:COND?\n", b"OUTP?\n"])
        delay.assert_not_called()
        self.assertFalse(any(b"DISP" in command for command in created[0].writes))

    @patch("src.power_supply_control.state_reader.sleep")
    def test_synchronized_display_and_progress_both_models(self, delay):
        for model in ("E3645A", "E3634A"):
            with self.subTest(model=model):
                t, created = build_state(model)
                events = []
                def callback(event):
                    events.append(event)
                    self.assertEqual(created[0].writes[-1],
                                     f'DISP:TEXT "{event.text}"\n'.encode())
                with open_identified_device(t, self.registry) as d:
                    acquire_state(create_driver(t, d.profile), display=True, on_progress=callback)
                self.assertEqual([e.completed for e in events], list(range(6)))
                self.assertEqual(created[0].writes[-2:], [b"DISP:TEXT:CLE\n", b"SYST:LOC\n"])

    @patch("src.power_supply_control.state_reader.sleep")
    def test_display_off_still_reports_progress(self, delay):
        t, created = build_state(**{"DISP?": b"0\n"})
        events = []
        with open_identified_device(t, self.registry) as d:
            acquire_state(create_driver(t, d.profile), display=True, on_progress=events.append)
        self.assertEqual(events[-1].percent, 100)
        self.assertFalse(any(b"DISP:TEXT" in command for command in created[0].writes))
        delay.assert_not_called()

    @patch("src.power_supply_control.state_reader.sleep")
    def test_failed_read_does_not_report_completion(self, delay):
        t, created = build_state(**{"MEAS:CURR?": b"bad\n"})
        events = []
        with self.assertRaises(InstrumentResponseError):
            with open_identified_device(t, self.registry) as d:
                acquire_state(create_driver(t, d.profile), display=True, on_progress=events.append)
        self.assertEqual([e.percent for e in events], [0, 20, 40])
        self.assertNotIn(b'DISP:TEXT "READING....."\n', created[0].writes)
        self.assertEqual(created[0].writes[-2:], [b"DISP:TEXT:CLE\n", b"SYST:LOC\n"])

    def test_invalid_progress(self):
        for invalid in (-1, 6):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                ReadingProgress(invalid)

    def test_repeated_periods_validation(self):
        t, created = build_state()
        with open_identified_device(t, self.registry) as d:
            driver = create_driver(t, d.profile)
            driver.show_message("READING.....")
            driver.clear_message()
            with self.assertRaises(ValueError):
                driver.show_message("READING......")
        self.assertIn(b'DISP:TEXT "READING....."\n', created[0].writes)


if __name__ == "__main__":
    unittest.main()
