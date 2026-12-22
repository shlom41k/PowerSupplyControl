"""Production manager, injected serial emulator on an arbitrary COM port.

No physical instrument is touched. Only the transport is simulated.
"""
import threading
import time
import unittest
from dataclasses import replace
from src.power_supply_control.sessions import DeviceManager, SessionStatus, SessionBusy, SessionUnavailable
from src.power_supply_control.gui.demo_e3648 import DemoE3648Transport
from src.power_supply_control.gui.demo import DemoTransport
from src.power_supply_control.transport.serial_transport import SerialSettings
from src.power_supply_control.transport.base import TransportError
from src.power_supply_control.drivers.base import OutputRange, ControlRejected
from src.power_supply_control.protection import HardwareProtection


class Wire(DemoE3648Transport):
    is_simulation = False
    def __init__(self, settings):
        super().__init__(replace(settings, port="COM39"))
        self.calls = []
        self.thread_ids = set()
        self.fault_channel = None
        self.fail_read = False
        self.fail_off = False
        self.track = False
        self.cross_write = False
        self.change_on_enable = False
        self.pause = False
        self.entered = threading.Event()
        self.release = threading.Event()

    def record(self, text):
        self.thread_ids.add(threading.get_ident())
        self.calls.append(text)

    def connect(self):
        self.record("CONNECT")
        super().connect()

    def close(self):
        self.record("CLOSE")
        super().close()

    def write(self, command):
        self.record(command)
        if command == "OUTP OFF" and self.fail_off:
            raise TransportError("OFF write failed")
        super().write(command)
        if command == "VOLT:PROT:CLE" and self.selected == self.fault_channel:
            self.fault_channel = None
        if self.cross_write and command.startswith("APPL "):
            other = "2" if self.selected == "1" else "1"
            self.channels[other]["voltage"] = 1.75
        if self.change_on_enable and command == "OUTP ON":
            self.channels["2"]["voltage"] = 2.75

    def query(self, command):
        self.record(command)
        if self.pause and command == "MEAS:VOLT?":
            self.entered.set()
            self.release.wait(3)
            self.pause = False
        if self.fail_read and command == "MEAS:VOLT?":
            raise TransportError("Read failure")
        if command == "VOLT:PROT:TRIP?" and self.selected == self.fault_channel:
            return "1"
        if command == "OUTP:TRAC?" and self.track:
            return "1"
        return super().query(command)


class ProductionDualTests(unittest.TestCase):
    def setUp(self):
        self.wires = []
        def factory(settings):
            if settings.port == "COM35":
                return DemoTransport(settings)
            w = Wire(settings)
            self.wires.append(w)
            return w
        self.manager = DeviceManager(transport_factory=factory, poll_interval=.1)
        self.addCleanup(self.manager.close)
        self.owner = self.manager.connect(SerialSettings("COM57"), allow_remote=True,
                                          protect=True, refresh_on_connect=False)
        self.wait(lambda: self.owner.snapshot.status != SessionStatus.CONNECTING)
        self.assertEqual(self.owner.snapshot.status, SessionStatus.READY, self.owner.snapshot.error)
        self.a, self.b = self.owner.channel_views
        self.w = self.wires[0]
        self.addCleanup(self.w.release.set)

    def wait(self, pred):
        deadline = time.monotonic()+4
        while not pred() and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertTrue(pred())

    def enable(self, expected=None):
        return self.a.set_output(True, confirm_output_on=True, expected_voltage=1,
                                 expected_current=.1, expected_range=OutputRange.LOW,
                                 expected_instrument=expected or self.owner.instrument_observation).result(4)

    def test_production_discovery_single_open_and_no_memory_scan(self):
        self.assertEqual(self.owner.snapshot.identity.model, "E3648A")
        self.assertEqual(len(self.manager.snapshots()), 1)
        self.assertEqual(self.w.calls.count("CONNECT"), 1)
        self.assertEqual(self.w.calls.count("*IDN?"), 1)
        self.assertFalse(any(c.startswith(("*RCL", "*SAV", "APPL ", "OUTP ON", "OUTP OFF"))
                             for c in self.w.calls))
        self.assertEqual(self.owner.snapshot.memory[0].name, "BENCH")
        self.assertEqual(sum(c.startswith("MEM:STAT:NAME?") for c in self.w.calls), 5)
        self.assertTrue(self.a.snapshot.protection.cc_enabled)
        self.assertEqual(len(self.w.thread_ids), 1)
        self.assertNotIn(threading.get_ident(), self.w.thread_ids)
        with self.assertRaises(SessionUnavailable):
            self.manager.connect(SerialSettings("com57"), allow_remote=True)

    def connect_auto(self, wire, *, wait=True):
        manager = DeviceManager(transport_factory=lambda settings: wire, poll_interval=.1)
        self.addCleanup(manager.close)
        self.addCleanup(wire.release.set)
        owner = manager.connect(SerialSettings("COM58"), allow_remote=True,
                                protect=True, refresh_on_connect=True)
        if wait:
            self.wait(lambda: owner.snapshot.status != SessionStatus.CONNECTING)
        return owner, manager

    def test_auto_refresh_scans_shared_slots_before_ready(self):
        wire = Wire(SerialSettings("COM58"))
        for n, (channels, _) in wire.stored.items():
            channels["1"]["voltage"] = n / 2
            channels["2"]["voltage"] = n / 2 + 1
            channels["1"]["current"] = n / 10
            channels["2"]["current"] = (n+1) / 10
            wire.stored[n] = (channels, n == 2)
        owner, _ = self.connect_auto(wire)
        self.assertEqual(owner.snapshot.status, SessionStatus.READY, owner.snapshot.error)
        a, b = owner.channel_views
        self.assertEqual([c.voltage for c in a.snapshot.configurations], [.5, 1, 1.5, 2, 2.5])
        self.assertEqual([c.voltage for c in b.snapshot.configurations], [1.5, 2, 2.5, 3, 3.5])
        self.assertEqual([m.name for m in a.snapshot.memory], ["BENCH", "STATE2", "STATE3", "STATE4", "STATE5"])
        self.assertEqual(a.snapshot.memory, b.snapshot.memory)
        self.assertEqual([c for c in wire.calls if c.startswith("*RCL ")], [f"*RCL {n}" for n in range(1, 6)])
        for n in range(1, 6):
            i = wire.calls.index(f"*RCL {n}")
            self.assertEqual(wire.calls[i+1:i+4], ["OUTP OFF", "*OPC?", "OUTP?"])
        self.assertEqual(a.snapshot.state.voltage_setpoint, 0)
        self.assertEqual(b.snapshot.state.voltage_setpoint, 0)
        self.assertEqual(a.snapshot.state.current_limit, .1)
        self.assertEqual(b.snapshot.state.current_limit, .1)
        self.assertEqual(a.snapshot.configurations[-1].current, .5)
        self.assertEqual(b.snapshot.configurations[-1].current, .6)
        self.assertEqual(wire.stored[5][0]["1"]["current"], .5)
        self.assertEqual(wire.stored[5][0]["2"]["current"], .6)
        self.assertFalse(wire.output)
        self.assertFalse(a.snapshot.verification_pending)
        self.assertFalse(b.snapshot.verification_pending)
        self.assertIsNone(a.snapshot.operation)
        self.assertIsNone(a.snapshot.progress)
        self.assertEqual(wire.stored[2][0]["2"]["voltage"], 2)
        self.assertTrue(wire.stored[2][1])
        self.assertFalse(any(c.startswith("*SAV ") for c in wire.calls))

    def test_auto_refresh_skips_live_output_and_retains_warning(self):
        wire = Wire(SerialSettings("COM58"))
        wire.output = True
        owner, _ = self.connect_auto(wire)
        self.assertEqual(owner.snapshot.status, SessionStatus.READY)
        self.wait(lambda: owner.snapshot.samples >= 2)
        self.assertIn("output already ON", owner.snapshot.error)
        self.assertTrue(wire.output)
        self.assertEqual(owner.snapshot.configurations, ())
        self.assertFalse(any(c.startswith(("*RCL ", "APPL ", "OUTP ")) for c in wire.calls))

    def test_auto_refresh_skips_initial_hardware_trip(self):
        wire = Wire(SerialSettings("COM58"))
        wire.fault_channel = "2"
        owner, _ = self.connect_auto(wire)
        self.assertEqual(owner.snapshot.status, SessionStatus.READY)
        self.assertIn("protection tripped", owner.snapshot.error)
        self.assertIn("CH2", owner.snapshot.protection.trip_reason)
        self.assertTrue(owner.snapshot.protection.off_verified)
        self.assertFalse(any(c.startswith(("*RCL ", "APPL ")) for c in wire.calls))

    def test_auto_refresh_skips_tracking(self):
        wire = Wire(SerialSettings("COM58"))
        wire.track = True
        owner, _ = self.connect_auto(wire)
        self.assertEqual(owner.snapshot.status, SessionStatus.READY)
        self.assertIn("coupling", owner.snapshot.error)
        self.assertFalse(any(c.startswith(("*RCL ", "APPL ", "OUTP ")) for c in wire.calls))

    def test_auto_refresh_does_not_clear_latched_trip_on_reconnect(self):
        self.enable()
        self.w.fault_channel = "2"
        self.wait(lambda: bool(self.a.snapshot.protection.trip_reason))
        reason = self.a.snapshot.protection.trip_reason
        self.manager.disconnect("COM57")
        self.assertTrue(self.owner.join(4))
        again = self.manager.connect(SerialSettings("COM57"), allow_remote=True,
                                     protect=True, refresh_on_connect=True)
        self.wait(lambda: again.snapshot.status != SessionStatus.CONNECTING)
        self.assertEqual(again.snapshot.status, SessionStatus.READY)
        self.assertEqual(again.channel_view("1").snapshot.protection.trip_reason, reason)
        self.assertEqual(again.channel_view("2").snapshot.protection.trip_reason, reason)
        self.assertTrue(again.snapshot.protection.off_verified)
        self.assertIn("protection tripped", again.snapshot.error)
        self.assertFalse(any(c.startswith("*RCL ") for c in self.wires[-1].calls))

    def test_auto_refresh_cancellation_finishes_current_recall_and_never_ready(self):
        class BlockingWire(Wire):
            def write(self, command):
                if command == "*RCL 1":
                    self.entered.set()
                    self.release.wait(3)
                super().write(command)

        wire = BlockingWire(SerialSettings("COM58"))
        owner, manager = self.connect_auto(wire, wait=False)
        self.assertTrue(wire.entered.wait(3))
        self.assertEqual(owner.snapshot.status, SessionStatus.CONNECTING)
        self.assertEqual(owner.snapshot.progress.completed, 0)
        with self.assertRaises(SessionUnavailable):
            owner.channel_view("1").get_setpoints()
        manager.disconnect("COM58")
        wire.release.set()
        self.assertTrue(owner.join(4))
        self.assertEqual(owner.snapshot.status, SessionStatus.DISCONNECTED)
        self.assertEqual([c for c in wire.calls if c.startswith("*RCL ")], ["*RCL 1"])
        i = wire.calls.index("*RCL 1")
        self.assertEqual(wire.calls[i+1:i+4], ["OUTP OFF", "*OPC?", "OUTP?"])
        self.assertFalse(wire.output)

    def test_auto_refresh_failure_does_not_report_ready(self):
        wire = Wire(SerialSettings("COM58"))
        del wire.stored[3]
        owner, _ = self.connect_auto(wire)
        self.wait(lambda: owner.snapshot.status == SessionStatus.ERROR)
        self.assertFalse(wire.output)
        self.assertEqual([c.number for c in owner.snapshot.configurations], [1, 2])
        self.assertNotIn("*RCL 4", wire.calls)

    def test_channel_commands_and_other_session(self):
        s = self.manager.connect(SerialSettings("COM35"), allow_remote=True, display=False)
        self.wait(lambda:s.snapshot.status == SessionStatus.READY)
        self.b.set_setpoints(voltage=2.5, current=.15).result(4)
        self.b.set_hardware_protection(HardwareProtection(True, 5), auto_thresholds=True).result(4)
        self.assertEqual(self.a.snapshot.state.voltage_setpoint, 1)
        self.assertEqual(self.b.snapshot.state.voltage_setpoint, 2.5)
        self.assertEqual(self.b.snapshot.protection.hardware.ovp_voltage, 5)
        self.enable()
        self.assertTrue(self.a.snapshot.state.output_enabled)
        self.assertTrue(self.b.snapshot.state.output_enabled)
        with self.assertRaises(ControlRejected):
            self.b.set_setpoints(voltage=2.6, current=.15).result(4)
        self.b.set_output(False).result(4)
        self.assertFalse(self.a.snapshot.state.output_enabled)
        self.assertEqual(s.snapshot.status, SessionStatus.READY)
        self.assertTrue(self.owner.alive)

    def test_shared_queue_preserves_pending_while_poll_finishes(self):
        self.w.pause = True
        self.assertTrue(self.w.entered.wait(3))
        pending = self.a.get_setpoints()
        with self.assertRaises(SessionBusy):
            self.b.get_setpoints()
        self.w.release.set()
        pending.result(4)
        self.assertEqual(self.owner.snapshot.status, SessionStatus.READY)

    def test_both_outputs_confirmed_and_ovp_fault_latches_both(self):
        self.enable()
        self.a.start_recording()
        self.b.start_recording()
        self.w.fault_channel = "2"
        self.wait(lambda: bool(self.b.snapshot.protection.trip_reason and
                               self.a.snapshot.protection.off_verified and
                               self.a.snapshot.state and not self.a.snapshot.state.output_enabled))
        self.assertIn("CH2", self.a.snapshot.protection.trip_reason)
        self.assertFalse(self.b.snapshot.state.output_enabled)
        self.assertGreater(self.a.recording.event_count(), 0)
        self.assertGreater(self.b.recording.event_count(), 0)
        with self.assertRaises(ControlRejected):
            self.enable()
        self.assertFalse(self.w.output)

    def test_communication_failure_never_claims_off_if_not_confirmed(self):
        self.enable()
        self.w.fail_off = True
        self.w.fail_read = True
        self.wait(lambda: self.owner.snapshot.status == SessionStatus.ERROR)
        self.assertTrue(self.w.output)
        self.assertIsNone(self.a.snapshot.state)
        self.assertFalse(self.b.snapshot.protection.off_verified)
        self.assertIn("OFF NOT VERIFIED", self.owner.snapshot.error)

    def test_disconnect_keeps_output_state_and_restores_local(self):
        self.enable()
        self.manager.disconnect("COM57")
        self.assertTrue(self.owner.join(4))
        self.assertEqual(self.a.snapshot.status, SessionStatus.DISCONNECTED)
        self.assertEqual(self.b.snapshot.status, SessionStatus.DISCONNECTED)
        self.assertTrue(self.w.output)
        self.assertEqual(self.w.calls[-2:], ["SYST:LOC", "CLOSE"])

    def test_changed_sibling_setpoint_prevents_enable(self):
        expected = self.owner.instrument_observation
        self.b.set_setpoints(voltage=2.6, current=.1).result(4)
        with self.assertRaises(Exception):
            self.enable(expected)
        self.wait(lambda: self.owner.snapshot.status == SessionStatus.ERROR)
        self.assertNotIn("OUTP ON", self.w.calls)

    def test_tracking_refused_without_mutation(self):
        self.w.track = True
        with self.assertRaises(ControlRejected):
            self.b.set_setpoints(voltage=2.5, current=.15).result(4)
        self.assertNotIn("APPL 2.5,0.15", self.w.calls)
        self.assertFalse(self.w.output)
        self.assertEqual(self.owner.snapshot.status, SessionStatus.READY)

    def test_off_interrupts_background_poll_and_does_not_wait_for_measurements(self):
        self.enable()
        self.wait(lambda: not self.a.snapshot.verification_pending)
        self.w.pause = True
        self.assertTrue(self.w.entered.wait(3))
        index = len(self.w.calls)
        pending = self.b.set_output(False)
        self.w.release.set()
        result = pending.result(4)
        self.assertFalse(result.output_enabled)
        calls = self.w.calls[index:]
        stop = calls.index("OUTP OFF")
        # At most the verified restoration of selected channel may precede OFF.
        self.assertTrue(all(c.startswith("INST:NSEL") for c in calls[:stop]), calls)
        self.assertEqual(calls[stop:stop+3], ["OUTP OFF", "*OPC?", "OUTP?"])

    def test_partial_command_never_records_old_measurements(self):
        self.a.start_recording()
        samples = self.a.snapshot.samples
        timestamp = self.a.snapshot.state.timestamp_utc
        self.w.pause = True
        self.a.set_hardware_protection(HardwareProtection(True, 3.5), auto_thresholds=True).result(4)
        self.assertTrue(self.w.entered.wait(3))
        snap = self.a.snapshot
        self.assertTrue(snap.verification_pending)
        self.assertEqual(snap.samples, samples)
        self.assertEqual(snap.state.timestamp_utc, timestamp)
        self.assertEqual(snap.protection.hardware.ovp_voltage, 3.5)
        self.assertEqual(self.a.recording.status()[1], 0)
        self.w.release.set()
        self.wait(lambda: not self.a.snapshot.verification_pending)
        self.assertGreater(self.a.snapshot.samples, samples)

    def test_background_cross_write_failure_blocks_later_enable(self):
        self.w.cross_write = True
        self.a.set_setpoints(voltage=1.5, current=.1).result(4)
        self.wait(lambda: self.owner.snapshot.status == SessionStatus.ERROR)
        self.assertFalse(self.w.output)
        self.assertIn("setpoint mismatch", self.owner.snapshot.error)

    def test_background_output_settings_mismatch_turns_both_off(self):
        self.w.change_on_enable = True
        self.enable()
        self.wait(lambda: self.owner.snapshot.status == SessionStatus.ERROR)
        self.assertFalse(self.w.output)
        self.assertIn("setpoint mismatch", self.owner.snapshot.error)

    def test_shared_save_recall_and_cache(self):
        self.b.set_setpoints(voltage=2.5, current=.15).result(4)
        self.a.save_slot(3, confirm_overwrite=True).result(4)
        self.assertEqual(self.a.snapshot.configurations[0].voltage, 1)
        self.assertEqual(self.b.snapshot.configurations[0].voltage, 2.5)
        self.b.set_setpoints(voltage=2.75, current=.2).result(4)
        # Emulate a previously saved ON configuration; OFF must immediately follow RCL.
        channels, _ = self.w.stored[3]
        self.w.stored[3] = (channels, True)
        with self.assertRaises(ControlRejected):
            self.a.recall_slots((3,))
        self.b.recall_slots((3,), confirm_unloaded=True).result(4)
        self.assertFalse(self.w.output)
        self.assertEqual(self.b.snapshot.state.voltage_setpoint, 2.5)
        self.assertEqual(self.a.snapshot.state.voltage_setpoint, 1)
        self.assertEqual(self.w.calls.count("*SAV 3"), 1)
        idx = self.w.calls.index("*RCL 3")
        self.assertEqual(self.w.calls[idx:idx+4], ["*RCL 3", "OUTP OFF", "*OPC?", "OUTP?"])

    def test_refresh_both_channels_and_preserve_saved_slots(self):
        # Even if the last slot already has zero voltage, a higher current
        # limit must still be replaced; saved values themselves must stay intact.
        self.w.stored[5][0]["1"].update(voltage=0, current=1.5)
        self.w.stored[5][0]["2"].update(voltage=0, current=2.)
        self.b.refresh_configurations(confirm_unloaded=True).result(4)
        self.assertEqual(len(self.a.snapshot.configurations), 5)
        self.assertEqual(len(self.b.snapshot.configurations), 5)
        self.assertEqual(self.a.snapshot.state.voltage_setpoint, 0)
        self.assertEqual(self.b.snapshot.state.voltage_setpoint, 0)
        self.assertEqual(self.a.snapshot.state.current_limit, .1)
        self.assertEqual(self.b.snapshot.state.current_limit, .1)
        self.assertEqual(self.a.snapshot.configurations[-1].current, 1.5)
        self.assertEqual(self.b.snapshot.configurations[-1].current, 2.)
        self.assertEqual(self.w.stored[5][0]["1"]["current"], 1.5)
        self.assertEqual(self.w.stored[5][0]["2"]["current"], 2.)
        self.assertEqual(self.w.calls.count("APPL 0,0.1"), 2)
        self.assertEqual(self.w.stored[1][0]["1"]["voltage"], 1)
        self.assertEqual(self.w.stored[1][0]["2"]["voltage"], 2)
        self.assertEqual(sum(c.startswith("*RCL ") for c in self.w.calls), 5)
        self.assertFalse(self.w.output)

    def test_refresh_current_readback_mismatch_is_not_success(self):
        class IgnoreCurrentWire(Wire):
            def write(self, command):
                current = self.channels[self.selected]["current"]
                super().write(command)
                if command == "APPL 0,0.1":
                    self.channels[self.selected]["current"] = current

        wire = IgnoreCurrentWire(SerialSettings("COM58"))
        wire.stored[5][0]["2"]["current"] = .8
        owner, _ = self.connect_auto(wire)
        self.wait(lambda: owner.snapshot.status == SessionStatus.ERROR)
        self.assertIn("setpoint mismatch", owner.snapshot.error)
        self.assertFalse(wire.output)

    def test_memory_error_does_not_claim_success(self):
        del self.w.stored[5]
        with self.assertRaises(Exception):
            self.a.refresh_configurations(confirm_unloaded=True).result(4)
        self.wait(lambda: self.owner.snapshot.status == SessionStatus.ERROR)
        self.assertFalse(self.w.output)
        self.assertNotIn(5, [c.number for c in self.b.snapshot.configurations])

    def test_independent_cc_policies_shared_trip_reset(self):
        self.a.set_software_protection(enabled=False, timeout_ms=100).result(4)
        self.b.set_software_protection(enabled=True, timeout_ms=10).result(4)
        self.assertFalse(self.a.snapshot.protection.cc_enabled)
        self.assertTrue(self.b.snapshot.protection.cc_enabled)
        self.a.set_setpoints(voltage=1, current=.001).result(4)
        self.b.set_setpoints(voltage=2, current=.001).result(4)
        self.a.start_recording()
        self.b.start_recording()
        expected = self.owner.instrument_observation
        self.a.set_output(True, confirm_output_on=True, expected_voltage=1, expected_current=.001,
                          expected_range=OutputRange.LOW, expected_instrument=expected).result(4)
        self.wait(lambda: self.a.snapshot.protection.off_verified and not self.a.snapshot.state.output_enabled)
        self.assertEqual(self.a.snapshot.protection.trip_reason, "CH2: CC TIMEOUT")
        self.assertEqual(self.b.snapshot.protection.trip_reason, "CH2: CC TIMEOUT")
        self.assertEqual(self.a.recording.event_count(), 1)
        self.assertEqual(self.b.recording.event_count(), 1)
        self.b.reset_trip().result(4)
        self.assertIsNone(self.a.snapshot.protection.trip_reason)
        self.assertIsNone(self.b.snapshot.protection.trip_reason)
        self.assertFalse(self.w.output)
        self.assertFalse(self.a.snapshot.protection.cc_enabled)
        self.assertEqual(self.b.snapshot.protection.cc_timeout_ms, 10)

    def test_hardware_trip_early_off_and_reset(self):
        self.enable()
        self.wait(lambda: not self.a.snapshot.verification_pending)
        self.w.fault_channel = "1"
        self.wait(lambda: self.b.snapshot.protection.off_verified and not self.b.snapshot.state.output_enabled)
        idx = self.w.calls.index("OUTP OFF")
        self.assertEqual(self.w.calls[idx-1], "VOLT:PROT:TRIP?")
        self.b.reset_trip().result(4)
        self.assertIsNone(self.a.snapshot.protection.trip_reason)
        self.assertFalse(self.w.output)
        idx = self.w.calls.index("VOLT:PROT:CLE")
        self.assertEqual(self.w.calls[idx:idx+4], ["VOLT:PROT:CLE", "OUTP OFF", "*OPC?", "OUTP?"])

    def test_fast_poll_refreshes_measurements_without_repeating_controls(self):
        from src.power_supply_control.sessions import PollingMode
        owner = self.manager.connect(SerialSettings("COM58"), allow_remote=True,
                                     poll_mode=PollingMode.FAST, poll_interval=.1)
        self.wait(lambda: owner.snapshot.status == SessionStatus.READY)
        wire = self.wires[-1]
        stamp = owner.snapshot.full_state_timestamp
        initial_samples = owner.snapshot.samples
        index = len(wire.calls)
        self.wait(lambda: owner.snapshot.samples >= initial_samples + 2)
        self.assertEqual(owner.snapshot.full_state_timestamp, stamp)
        calls = wire.calls[index:]
        self.assertIn("MEAS:VOLT?", calls)
        self.assertIn("VOLT:PROT:TRIP?", calls)
        self.assertNotIn("VOLT?", calls)


if __name__ == "__main__":
    unittest.main()
