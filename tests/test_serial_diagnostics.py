"""Serial pacing and instrument error queue regressions (no hardware)."""
from threading import get_ident
from unittest.mock import patch
import unittest

from src.power_supply_control.discovery import identify_device
from src.power_supply_control.drivers.base import ScpiError, InstrumentResponseError
from src.power_supply_control.registry import DeviceRegistry
from src.power_supply_control.sessions import DeviceManager, SessionStatus, SessionBusy
from src.power_supply_control.transport.serial_transport import SerialSettings, SerialTransport
from src.power_supply_control.transport.ethernet_transport import EthernetSettings
from src.power_supply_control.gui.demo_e3648 import DemoE3648Transport
from src.power_supply_control.gui.demo_n5700 import DemoN5700Transport
from test_discovery import FakeSerial
from test_sessions import wait_until
from test_protection import Instrument


class FakeClock:
    def __init__(self):
        self.now = 0.
        self.delays = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.delays.append(seconds)
        self.now += seconds


class SerialPacingTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.events = []
        outer = self
        class TimedSerial(FakeSerial):
            def open(self):
                outer.events.append(("open", outer.clock.now))
                super().open()
            def reset_input_buffer(self):
                outer.events.append(("reset", outer.clock.now))
                super().reset_input_buffer()
            def write(self, data):
                outer.events.append((data, outer.clock.now))
                result = super().write(data)
                if data == b"OUTP?\n":
                    # A query consumes real receive time before the next gap.
                    self.pending.extend(b"0\n")
                    outer.clock.now += .015
                return result
        self.factory = TimedSerial
        module = "src.power_supply_control.transport.serial_transport"
        for name in ("monotonic", "sleep"):
            patcher = patch(f"{module}.{name}", getattr(self.clock, name))
            patcher.start()
            self.addCleanup(patcher.stop)

    def transport(self, **kwargs):
        t = SerialTransport(SerialSettings("COM8", **kwargs), serial_factory=self.factory)
        self.addCleanup(t.close)
        return t

    def test_zero_default_does_not_sleep(self):
        t = self.transport()
        identify_device(t, DeviceRegistry())
        self.assertEqual(self.clock.delays, [])
        self.assertEqual([e[0] for e in self.events], ["open", "reset",
                         b"SYST:REM\n", b"*IDN?\n", b"SYST:LOC\n"])

    def test_startup_and_gap(self):
        t = self.transport(port_settle_ms=300, remote_settle_ms=200, scpi_delay_ms=50)
        identify_device(t, DeviceRegistry())
        self.assertEqual([e[0] for e in self.events],
                         ["open", "reset", b"SYST:REM\n", b"*IDN?\n", b"SYST:LOC\n"])
        for (_, at), expected in zip(self.events, (0, .3, .3, .5, .55)):
            self.assertAlmostEqual(at, expected)

    def test_off_bypasses_delay_but_verification_is_paced(self):
        t = self.transport(scpi_delay_ms=100)
        t.connect()
        t.write("*RCL 1")
        t.write("OUTP OFF")
        self.assertEqual(self.events[-2][1], self.events[-1][1])
        self.assertEqual(t.query("OUTP?"), "0")
        self.assertAlmostEqual(self.events[-1][1], .1)
        t.write("SYST:LOC")
        self.assertAlmostEqual(self.events[-1][1], .215)
        self.assertEqual(len(self.clock.delays), 2)

    def test_gap_not_added_after_long_idle_and_resets_on_reopen(self):
        t = self.transport(scpi_delay_ms=200)
        t.connect()
        t.write("SYST:REM")
        self.clock.now += 1
        t.write("SYST:LOC")
        t.close()
        t.connect()
        t.write("SYST:REM")
        self.assertEqual(self.clock.delays, [])

    def test_delay_bounds(self):
        for field, maximum in (("port_settle_ms", 5000), ("remote_settle_ms", 5000),
                               ("scpi_delay_ms", 1000)):
            for bad in (-1, maximum+1, True, 1.5, "100"):
                with self.subTest(field=field, bad=bad), self.assertRaises(ValueError):
                    SerialSettings("COM8", **{field: bad})


class QueueTests(unittest.TestCase):
    def connect(self, transport, settings, *, ethernet=False):
        manager = DeviceManager(
            transport_factory=lambda _: transport,
            ethernet_transport_factory=lambda _: transport,
            poll_interval=1)
        self.addCleanup(manager.close)
        session = manager.connect(settings, allow_remote=True, protect=True, display=False,
                                  refresh_on_connect=False, **({"allow_experimental": True} if ethernet else {}))
        wait_until(lambda: session.snapshot.status != SessionStatus.CONNECTING)
        self.assertEqual(session.snapshot.status, SessionStatus.READY, session.snapshot.error)
        return session

    def test_parser(self):
        self.assertEqual(ScpiError.parse(' +0 , "No error" '), ScpiError(0, "No error"))
        self.assertEqual(ScpiError.parse('-410,"Query INTERRUPTED"'), ScpiError(-410, "Query INTERRUPTED"))
        self.assertEqual(ScpiError.parse('-100,"Bad ""value"", retry"'), ScpiError(-100, 'Bad "value", retry'))
        self.assertEqual(ScpiError.parse('-200,Execution error'), ScpiError(-200, "Execution error"))
        for bad in ("", "0", "abc,No error", '0,""', '0,"unterminated', '0,'):
            with self.subTest(bad=bad), self.assertRaises(InstrumentResponseError):
                ScpiError.parse(bad)

    def test_single_channel_queue_is_read_one_at_a_time_on_worker(self):
        class QueueInstrument(Instrument):
            def __init__(self, settings):
                super().__init__(settings)
                self.error_queue = []
                self.threads = set()

            def query(self, command):
                self.threads.add(get_ident())
                if command == "SYST:ERR?":
                    self.commands.append(command)
                    return self.error_queue.pop(0) if self.error_queue else '+0,"No error"'
                return super().query(command)

        for model, port in (("E3634A", "COM37"), ("E3645A", "COM35")):
            with self.subTest(model=model):
                settings = SerialSettings(port)
                t = QueueInstrument(settings)
                s = self.connect(t, settings)
                t.error_queue = ['-410,"Query INTERRUPTED"', '-222,"Data out of range"']
                commands_before = t.commands.count("SYST:ERR?")
                for code in (-410, -222, 0):
                    result = s.read_error().result(3)
                    self.assertEqual(result.code, code)
                    self.assertEqual(s.snapshot.status, SessionStatus.READY)
                self.assertEqual(t.commands.count("SYST:ERR?")-commands_before, 3)
                self.assertNotIn("*CLS", t.commands)
                self.assertEqual(len(t.threads), 1)
                token = s.reserve_profile()
                try:
                    with self.assertRaises(SessionBusy):
                        s.read_error()
                finally:
                    s.release_profile(token)
                # Reading an error never resets a latched protection trip.
                t.ovp_tripped = True
                wait_until(lambda: bool(s.snapshot.protection.trip_reason))
                self.assertEqual(s.read_error().result(3).code, 0)
                self.assertIsNotNone(s.snapshot.protection.trip_reason)

    def test_dual_channel_shares_queue(self):
        class Dual(DemoE3648Transport):
            def __init__(self, settings):
                super().__init__(settings)
                self.errors = ['-410,"Query INTERRUPTED"', '-222,"Data out of range"']
                self.reads = 0

            def query(self, command):
                if command == "SYST:ERR?":
                    self.reads += 1
                    return self.errors.pop(0) if self.errors else '+0,"No error"'
                return super().query(command)

        settings = SerialSettings("COM39")
        t = Dual(settings)
        s = self.connect(t, settings)
        a, b = s.channel_views
        self.assertEqual(a.read_error().result(3).code, -410)
        self.assertEqual(b.read_error().result(3).code, -222)
        self.assertEqual(a.read_error().result(3).code, 0)
        self.assertEqual(t.reads, 3)
        self.assertEqual(s.snapshot.status, SessionStatus.READY)
        token = s.reserve_profile()
        try:
            with self.assertRaises(SessionBusy):
                b.read_error()
        finally:
            s.release_profile(token)

    def test_ethernet_queue(self):
        settings = EthernetSettings("192.0.2.2")
        t = DemoN5700Transport(settings)
        s = self.connect(t, settings, ethernet=True)
        t.error = '-221,"Settings conflict"'
        count = t.commands.count("SYST:ERR?")
        self.assertEqual(s.read_error().result(3), ScpiError(-221, "Settings conflict"))
        self.assertEqual(s.read_error().result(3).code, 0)
        self.assertEqual(t.commands.count("SYST:ERR?")-count, 2)
        self.assertEqual(s.snapshot.status, SessionStatus.READY)


if __name__ == "__main__":
    unittest.main()
