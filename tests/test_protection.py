"""Real worker + independent simulated serial instruments, no physical load."""
from dataclasses import replace
from datetime import datetime, timezone
from time import monotonic, sleep
import unittest
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from src.power_supply_control.drivers.base import ControlRejected, DeviceState, OutputRange, RegulationMode
from src.power_supply_control.gui.demo import DemoTransport
from src.power_supply_control.protection import CCMonitor, HardwareProtection, ProtectionStatus
from src.power_supply_control.sessions import DeviceManager, PollingMode, SessionStatus, SessionUnavailable
from src.power_supply_control.transport.serial_transport import SerialSettings, SerialTransport


def wait_for(predicate, seconds=4):
    deadline = monotonic()+seconds
    while monotonic() < deadline:
        if predicate():
            return
        sleep(.005)
    raise AssertionError("Timed out")


class Instrument(DemoTransport):
    def __init__(self, settings):
        super().__init__(settings)
        self.commands = []
        self.ignore_off = False
        self.ignore_threshold = False
        self.block_when = None
        self.blocked = Event()
        self.release = Event()

    def write(self, command):
        self.commands.append(command)
        if self.ignore_off and command == "OUTP OFF":
            return
        if self.ignore_threshold and command.startswith("VOLT:PROT "):
            return
        super().write(command)

    def query(self, command):
        self.commands.append(command)
        if self.block_when is not None and self.block_when(command):
            self.block_when = None
            self.blocked.set()
            if not self.release.wait(3):
                raise RuntimeError("Test query was not released")
        return super().query(command)


class ProtectionTests(unittest.TestCase):
    def setUp(self):
        self.devices = {}
        def factory(settings):
            d = Instrument(settings)
            self.devices[settings.port] = d
            return d
        self.manager = DeviceManager(transport_factory=factory, poll_interval=.02, poll_mode=PollingMode.FAST)
        self.addCleanup(self.manager.close, 4)

    def connect(self, port="COM35"):
        s = self.manager.connect(SerialSettings(port), allow_remote=True, display=False, protect=True)
        wait_for(lambda: s.snapshot.status == SessionStatus.READY)
        return s, self.devices[port]

    def enable(self, s):
        state = s.snapshot.state
        return s.set_output(True, confirm_output_on=True, expected_voltage=state.voltage_setpoint,
                            expected_current=state.current_limit, expected_range=state.output_range,
                            auto_record=True).result(2)

    def test_default_and_get_readonly(self):
        s,d = self.connect()
        p = s.snapshot.protection
        self.assertTrue(p.cc_enabled)
        self.assertEqual(p.cc_timeout_ms, 10)
        self.assertTrue(p.auto_thresholds)
        self.assertFalse(p.hardware.ovp_enabled)
        self.assertIsNone(p.hardware.ocp_current)
        count = len(d.commands)
        s.refresh().result(2)
        self.assertFalse(any(x.startswith("VOLT:PROT") for x in d.commands[count:]))
        self.assertFalse(any(x.startswith(("VOLT ", "CURR ", "APPL ", "OUTP ", "VOLT:PROT ")) for x in d.commands[count:]))
        self.assertFalse(any(x.startswith("CURR:PROT") for x in d.commands))

    def test_setpoints_independent_of_protection_and_live_guard(self):
        s,d = self.connect("COM37")
        s.set_hardware_protection(HardwareProtection(True, 7, True, .4), auto_thresholds=True).result(2)
        before = len(d.commands)
        s.set_setpoints(voltage=6, current=.3).result(2)
        self.assertEqual((d.ovp, d.ocp), (7, .4))
        self.assertFalse(any(x.startswith(("VOLT:PROT", "CURR:PROT")) for x in d.commands[before:]))
        self.assertTrue(d.ovp_enabled and d.ocp_enabled)
        self.enable(s)
        n = len(d.commands)
        with self.assertRaises(ControlRejected):
            s.set_setpoints(voltage=7, current=.3, allow_live=True).result(2)
        self.assertFalse(any(x.startswith(("APPL ", "VOLT:PROT", "CURR:PROT")) for x in d.commands[n:]))
        s.set_setpoints(voltage=5, current=.25, allow_live=True).result(2)
        self.assertEqual((d.ovp, d.ocp), (7, .4))
        self.assertTrue(d.output)
        s.set_output(False).result(2)
        s.set_hardware_protection(HardwareProtection(True, 8, True, .4), auto_thresholds=False).result(2)
        s.set_setpoints(voltage=7, current=.3).result(2)
        self.assertEqual((d.ovp, d.ocp), (8, .4))

    def test_cc_trip_independent_capture_and_reset(self):
        a,d = self.connect()
        b,other = self.connect("COM37")
        self.enable(a)
        self.enable(b)
        d.resistance_override = 2
        wait_for(lambda: a.snapshot.protection.trip_reason == "CC TIMEOUT" and
                 a.snapshot.protection.off_verified and not a.snapshot.state.output_enabled)
        self.assertFalse(d.output)
        self.assertTrue(other.output)
        self.assertTrue(a.recording.status()[0])
        self.assertIn("SYST:BEEP", d.commands)
        with self.assertRaises(SessionUnavailable):
            self.enable(a)
        self.assertTrue(b.snapshot.state.output_enabled)
        a.reset_trip().result(2)
        self.assertIsNone(a.snapshot.protection.trip_reason)
        self.assertFalse(d.output)

    def test_hardware_trip_blocks_on_even_without_cc(self):
        s,d = self.connect("COM37")
        s.set_software_protection(enabled=False, timeout_ms=50).result(2)
        self.enable(s)
        d.ocp_tripped = True
        wait_for(lambda: s.snapshot.protection.trip_reason and s.snapshot.protection.off_verified
                 and not s.snapshot.state.output_enabled)
        self.assertIn("OVERCURRENT", s.snapshot.protection.trip_reason)
        self.assertFalse(d.output)
        # Lower current below trip threshold before clearing.
        s.set_setpoints(voltage=4,current=.1).result(2)
        s.reset_trip().result(2)
        self.assertFalse(d.ocp_tripped)
        self.assertFalse(d.output)

    def test_unverified_off_keeps_latch(self):
        s,d = self.connect()
        self.enable(s)
        d.ignore_off = True
        d.ovp_tripped = True
        wait_for(lambda: s.snapshot.status == SessionStatus.ERROR)
        self.assertIsNotNone(s.snapshot.protection.trip_reason)
        self.assertFalse(s.snapshot.protection.off_verified)
        self.assertIn("OFF NOT confirmed", s.snapshot.error)
        self.assertTrue(d.output)

    def test_ignored_protection_write_not_reported_as_success(self):
        s,d = self.connect()
        d.ignore_threshold = True
        with self.assertRaises(Exception):
            s.set_hardware_protection(HardwareProtection(True, 18), auto_thresholds=False).result(2)
        wait_for(lambda: s.snapshot.status == SessionStatus.ERROR)
        self.assertFalse(d.output)

    def test_scan_and_recall_only_read_final_protection(self):
        s,d = self.connect("COM37")
        s.set_hardware_protection(HardwareProtection(True, 10, True, .5), auto_thresholds=False).result(2)
        d.slot_protection[1] = (12, .2, False, False)
        d.slot_protection[2] = (9, .3, True, True)
        d.slot_protection[3] = (20, .7, False, False)
        n = len(d.commands)
        s.refresh_configurations(confirm_unloaded=True, display=False).result(2)
        self.assertEqual((d.ovp, d.ocp, d.ovp_enabled, d.ocp_enabled), (20, .7, False, False))
        commands = d.commands[n:]
        prot = [c for c in commands if c.startswith(("VOLT:PROT", "CURR:PROT"))]
        self.assertEqual(prot, ["VOLT:PROT:STAT?", "VOLT:PROT?", "CURR:PROT:STAT?", "CURR:PROT?"])
        self.assertGreater(commands.index("VOLT:PROT?"), commands.index("*RCL 3"))
        self.assertEqual(s.snapshot.protection.hardware, HardwareProtection(False, 20, False, .7))
        self.assertEqual(d.voltage, 0)
        self.assertFalse(d.output)
        n = len(d.commands)
        s.recall_slots((2,), confirm_unloaded=True, display=False).result(2)
        self.assertEqual([c for c in d.commands[n:] if c.startswith(("VOLT:PROT", "CURR:PROT"))],
                         ["VOLT:PROT:STAT?", "VOLT:PROT?", "CURR:PROT:STAT?", "CURR:PROT?"])
        self.assertEqual(s.snapshot.protection.hardware, HardwareProtection(True, 9, True, .3))

    def test_trip_retained_during_reconnect_in_same_application(self):
        s,d = self.connect()
        self.enable(s)
        d.ovp_tripped = True
        wait_for(lambda: s.snapshot.protection.trip_reason and s.snapshot.protection.off_verified and
                 not s.snapshot.state.output_enabled)
        self.manager.disconnect("COM35")
        self.assertTrue(s.join(2))
        again, new = self.connect()
        self.assertEqual(again.snapshot.protection.trip_reason, "OVERVOLTAGE_PROTECTION")
        with self.assertRaises(SessionUnavailable):
            self.enable(again)
        self.assertFalse(new.output)
        again.reset_trip().result(2)
        self.assertIsNone(again.snapshot.protection.trip_reason)

    def test_cc_monitor_uses_elapsed_monotonic_and_resets_cv(self):
        cc = DeviceState(True, OutputRange.LOW, 12, .5, 1, .5, RegulationMode.CC, 1, (), datetime.now(timezone.utc))
        monitor = CCMonitor()
        p = ProtectionStatus(cc_timeout_ms=50)
        self.assertIsNone(monitor.observe(cc, p, 5))
        self.assertIsNone(monitor.observe(cc, p, 5.049))
        self.assertIsNone(monitor.observe(replace(cc, regulation_mode=RegulationMode.CV), p, 5.05))
        self.assertIsNone(monitor.observe(cc, p, 6))
        self.assertEqual(monitor.observe(cc, p, 6.05), "CC TIMEOUT")
        monitor.reset()
        self.assertEqual(monitor.observe(cc, replace(p, cc_timeout_ms=0), 7), "CC TIMEOUT")

    def test_auto_scan_with_active_protection_reads_initial_and_final_only(self):
        def factory(settings):
            d = Instrument(settings)
            d.ovp_enabled = True
            d.ovp = 14
            self.devices[settings.port] = d
            return d
        self.manager._transport_factory = factory
        s = self.manager.connect(SerialSettings("COM35"), allow_remote=True, display=False,
                                 refresh_on_connect=True, protect=True)
        wait_for(lambda: s.snapshot.status == SessionStatus.READY)
        d = self.devices["COM35"]
        self.assertFalse(s.snapshot.protection.hardware.ovp_enabled)
        self.assertEqual(s.snapshot.protection.hardware.ovp_voltage, 12.5)
        self.assertEqual(len([x for x in d.commands if x.startswith("*RCL ")]), 5)
        self.assertEqual([x for x in d.commands if x.startswith("VOLT:PROT")],
                         ["VOLT:PROT:STAT?", "VOLT:PROT?"] * 2)
        self.assertFalse(d.output)
        self.assertEqual(d.voltage, 0)

    def test_manual_get_and_monitoring_no_threshold_reads(self):
        s,d = self.connect("COM37")
        self.assertEqual([c for c in d.commands if c.startswith(("VOLT:PROT", "CURR:PROT"))],
                         ["VOLT:PROT:STAT?", "VOLT:PROT?", "CURR:PROT:STAT?", "CURR:PROT?"])
        n = len(d.commands)
        d.ovp, d.ocp, d.ovp_enabled = 22, 1.2, True
        # Full and fast polling continue, but do not reread hardware thresholds.
        sleep(2.15)
        self.assertFalse(any(c.startswith(("VOLT:PROT", "CURR:PROT")) for c in d.commands[n:]))
        self.assertIn("STAT:QUES:COND?", d.commands[n:])
        self.assertNotEqual(s.snapshot.protection.hardware.ovp_voltage, 22)
        n = len(d.commands)
        hw = s.get_hardware_protection().result(2)
        self.assertEqual(hw, HardwareProtection(True, 22, False, 1.2))
        self.assertEqual(s.snapshot.protection.hardware, hw)
        self.assertEqual([c for c in d.commands[n:] if c.startswith(("VOLT:PROT", "CURR:PROT"))],
                         ["VOLT:PROT:STAT?", "VOLT:PROT?", "CURR:PROT:STAT?", "CURR:PROT?"])

    def test_output_enable_stale_threshold_guard(self):
        s,d = self.connect()
        d.ovp_enabled, d.ovp = True, 5
        d.voltage = 11
        s.get_setpoints().result(2)  # observed external change invalidates cached protection
        with self.assertRaises(ControlRejected):
            self.enable(s)
        self.assertFalse(d.output)
        self.assertEqual(s.snapshot.protection.hardware, HardwareProtection(True, 5))

    def test_quick_command_query_counts_on_both_models(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)/"commands.jsonl"
            self.manager.activity_log.start(path, demo=True)
            for port in ("COM35", "COM37"):
                s,d = self.connect(port)
                s.get_setpoints().result(2)
                s.set_setpoints(voltage=3, current=.1).result(2)
                s.set_range(OutputRange.HIGH).result(2)
                self.enable(s)
                s.set_output(False).result(2)
                s.set_software_protection(enabled=True, timeout_ms=10).result(2)
                hw = HardwareProtection(True, 8, True, .4) if port == "COM37" else HardwareProtection(True, 8)
                s.set_hardware_protection(hw, auto_thresholds=True).result(2)
                wait_for(lambda: not s.snapshot.verification_pending)
            self.manager.activity_log.stop()
            self.assertTrue(self.manager.activity_log.join(4))
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            expected = {"Get setpoints": 2, "Setpoints": 9, "Range": 7,
                        "Output ON": 3, "Output OFF": 2, "Set CC protection": 0}
            for port in ("COM35", "COM37"):
                actual = {r["command"]: r["scpi_queries"] for r in rows
                          if r.get("event") == "command_result" and r.get("port") == port
                          and r.get("outcome") == "completed"}
                for command, count in expected.items():
                    self.assertEqual(actual.get(command), count, (port, command, actual))
                self.assertEqual(actual.get("Set hardware protection"), 22 if port == "COM37" else 13)
                for row in rows:
                    if row.get("event") == "command_result" and row.get("outcome") == "completed":
                        self.assertGreaterEqual(row["duration_ms"], 0)
                        self.assertGreaterEqual(row["queue_ms"], 0)

    def test_off_preempts_background_read_at_next_transaction(self):
        s,d = self.connect()
        # Hold the first full verification after ON; UI's Future must already
        # have completed and old measurement must not become a new sample.
        d.block_when = lambda cmd: d.output and cmd == "VOLT:RANG?"
        self.addCleanup(d.release.set)
        before = s.snapshot.samples
        self.enable(s)
        self.assertTrue(d.blocked.wait(2))
        self.assertTrue(s.snapshot.state.output_enabled)
        self.assertTrue(s.snapshot.verification_pending)
        self.assertEqual(s.snapshot.samples, before)
        self.assertEqual(s.recording.status()[1], 1)  # real cached OFF sample
        n = len(d.commands)
        future = s.set_output(False)
        d.release.set()
        future.result(2)
        self.assertEqual(d.commands[n], "OUTP OFF")
        self.assertFalse(d.output)
        wait_for(lambda: not s.snapshot.verification_pending)
        self.assertFalse(s.snapshot.state.output_enabled)
        self.assertTrue(all(row[1] == 0 for row in s.recording.snapshot().rows()))

    def test_off_interrupts_regular_poll(self):
        s,d = self.connect()
        self.enable(s)
        wait_for(lambda: not s.snapshot.verification_pending)
        d.block_when = lambda cmd: cmd == "MEAS:VOLT?"
        self.addCleanup(d.release.set)
        self.assertTrue(d.blocked.wait(2))
        n = len(d.commands)
        future = s.set_output(False)
        d.release.set()
        future.result(2)
        self.assertEqual(d.commands[n], "OUTP OFF")
        self.assertFalse(d.output)


class VirtualInstrumentSerial:
    """Pyserial-compatible byte adapter; the actual SerialTransport is NOT bypassed."""
    def __init__(self, **kwargs):
        self.port = kwargs["port"]
        self.is_open = False
        self.pending = bytearray()
        self.writes = []

    def open(self):
        self.instrument = Instrument(SerialSettings(self.port))
        self.instrument.connect()
        self.is_open = True

    def close(self):
        self.instrument.close()
        self.is_open = False

    def reset_input_buffer(self):
        self.pending.clear()

    def write(self, data):
        self.writes.append(bytes(data))
        command = data.decode("ascii").rstrip("\r\n")
        if "?" in command:
            self.pending.extend((self.instrument.query(command) + "\r\n").encode("ascii"))
        else:
            self.instrument.write(command)
        return len(data)

    def read(self, length):
        result = bytes(self.pending[:length])
        del self.pending[:length]
        return result


class ProtectionSerialTransportTests(unittest.TestCase):
    """Exercise the complete production worker/driver/serial path with byte I/O."""
    def setUp(self):
        self.serials = {}
        def transport_factory(settings):
            def serial_factory(**kwargs):
                serial = VirtualInstrumentSerial(**kwargs)
                self.serials[settings.port] = serial
                return serial
            return SerialTransport(settings, serial_factory=serial_factory)
        self.manager = DeviceManager(transport_factory=transport_factory,
                                     poll_interval=.05, poll_mode=PollingMode.FAST)
        self.addCleanup(self.manager.close, 4)

    def connect(self, port):
        session = self.manager.connect(SerialSettings(port), allow_remote=True,
                                       display=False, protect=True)
        wait_for(lambda: session.snapshot.status == SessionStatus.READY)
        return session, self.serials[port]

    def test_quick_output_transactions_on_real_serial_transport_adapter(self):
        for port in ("COM35", "COM37"):
            s, serial = self.connect(port)
            state = s.snapshot.state
            s.set_output(True, confirm_output_on=True, expected_voltage=state.voltage_setpoint,
                         expected_current=state.current_limit, expected_range=state.output_range).result(2)
            wait_for(lambda: not s.snapshot.verification_pending)
            on = serial.writes.index(b"OUTP ON\n")
            self.assertEqual(serial.writes[on:on+4], [
                b"OUTP ON\n", b"*OPC?\n", b"OUTP?\n", b"STAT:QUES:COND?\n"])
            s.set_output(False).result(2)
            off = serial.writes.index(b"OUTP OFF\n", on)
            self.assertEqual(serial.writes[off:off+3], [b"OUTP OFF\n", b"*OPC?\n", b"OUTP?\n"])
            self.assertFalse(serial.instrument.output)

    def test_e3645a_ovp_66_volts_through_production_transport(self):
        s, serial = self.connect("COM35")
        s.set_hardware_protection(HardwareProtection(True, 66), auto_thresholds=False).result(2)
        self.assertEqual(s.snapshot.protection.hardware, HardwareProtection(True, 66))
        self.assertEqual(s.snapshot.status, SessionStatus.READY)
        self.assertFalse(serial.instrument.output)
        for expected in (b"VOLT:PROT? MIN\n", b"VOLT:PROT? MAX\n",
                         b"VOLT:PROT 66\n", b"VOLT:PROT:STAT ON\n"):
            self.assertIn(expected, serial.writes)
        self.assertFalse(any(x.startswith(b"CURR:PROT") for x in serial.writes))
        with self.assertRaises(ControlRejected):
            s.set_hardware_protection(HardwareProtection(True, 66.1), auto_thresholds=False).result(2)
        self.assertEqual(s.snapshot.status, SessionStatus.READY)
        self.assertTrue(serial.is_open)
        self.assertEqual(serial.instrument.ovp, 66)

    def test_e3634a_ovp_ocp_and_auto_thresholds_through_production_transport(self):
        s, serial = self.connect("COM37")
        s.set_hardware_protection(HardwareProtection(True, 55, True, 7.5),
                                  auto_thresholds=True).result(2)
        self.assertEqual(s.snapshot.protection.hardware, HardwareProtection(True, 55, True, 7.5))
        for expected in (b"VOLT:PROT? MIN\n", b"VOLT:PROT? MAX\n",
                         b"CURR:PROT? MIN\n", b"CURR:PROT? MAX\n",
                         b"VOLT:PROT 55\n", b"CURR:PROT 7.5\n"):
            self.assertIn(expected, serial.writes)
        start = len(serial.writes)
        s.set_setpoints(voltage=12, current=.5).result(2)
        self.assertEqual(s.snapshot.protection.hardware, HardwareProtection(True, 55, True, 7.5))
        self.assertFalse(any(x.startswith((b"VOLT:PROT", b"CURR:PROT")) for x in serial.writes[start:]))
        s.set_hardware_protection(HardwareProtection(True, 12.5, True, .5),
                                  auto_thresholds=True).result(2)
        self.assertEqual(s.snapshot.protection.hardware, HardwareProtection(True, 12.5, True, .5))
        self.assertFalse(serial.instrument.output)
        self.assertTrue(serial.is_open)
