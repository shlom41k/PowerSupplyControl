"""N5700 development tests: documented commands and actual loopback TCP."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from time import monotonic, sleep
from unittest.mock import patch

from src.power_supply_control.drivers.base import CommandVerificationError, ControlRejected, OutputRange, RegulationMode
from src.power_supply_control.drivers.factory import create_driver
from src.power_supply_control.gui.demo_n5700 import DemoN5700Transport
from src.power_supply_control.identity import DeviceIdentity
from src.power_supply_control.protection import HardwareProtection, UNRPolicy, UNRPolicies
from src.power_supply_control.registry import DeviceRegistry
from src.power_supply_control.sessions import DeviceManager, PollingMode, SessionStatus
from src.power_supply_control.transport.ethernet_transport import EthernetSettings
from src.power_supply_control.transport.base import ConnectionInterface

from test_ethernet_transport import server, read_line


class N5700Tests(unittest.TestCase):
    def setUp(self):
        self.settings = EthernetSettings("192.0.2.1")
        self.transport = DemoN5700Transport(self.settings)
        self.transport.connect()
        self.registry = DeviceRegistry()
        self.profile = self.registry.resolve(DeviceIdentity("Keysight Technologies", "N5767A", "123", "1"))
        self.driver = create_driver(self.transport, self.profile)

    def test_profiles_and_fixed_range(self):
        for n in (*range(5741,5753), *range(5761,5773)):
            with self.subTest(model=n):
                p = self.registry.resolve(DeviceIdentity("Agilent Technologies", f"N{n}A", "123", "1"))
                self.assertEqual(p.family, "N5700")
                self.assertEqual(p.primary_channel.ranges[0].name, "FIXED")
                self.assertFalse(p.capabilities.has_memory)
                self.assertFalse(p.capabilities.beep)
                self.assertTrue(p.capabilities.ocp)
        self.assertEqual(self.profile.primary_channel.limits("FIXED"), (60,25))
        self.assertEqual(self.driver.read_state().output_range, OutputRange.FIXED)
        with self.assertRaises(ControlRejected):
            self.driver.set_range(OutputRange.HIGH)
        with self.assertRaises(ControlRejected):
            self.driver.recall_memory_slot(1, confirm_unloaded=True)
        self.assertFalse(any("RANG" in cmd or "*RCL" in cmd for cmd in self.transport.commands))

    def test_setpoint_commands_and_dynamic_guard(self):
        d, t = self.driver, self.transport
        with self.assertRaises(ControlRejected):
            d.set_setpoints(voltage=16, current=.1)
        with self.assertRaises(ControlRejected):
            d.set_setpoints(voltage=10, current=26)
        self.assertFalse(any(c.startswith(("VOLT ","CURR ","APPL ")) for c in t.commands))
        state = d.set_setpoints(voltage=10, current=.5)
        self.assertEqual((state.voltage_setpoint,state.current_limit),(10,.5))
        self.assertIn("VOLT 10",t.commands)
        self.assertIn("CURR 0.5",t.commands)
        t.uvl = 5.
        with self.assertRaises(ControlRejected):
            d.set_setpoints(voltage=2)

    def test_protection_dialect_and_unsafe_clear_blocked(self):
        d, t = self.driver, self.transport
        hw = d.read_protection()
        self.assertEqual(hw, HardwareProtection(True,15.,False,None))
        for invalid in (HardwareProtection(False,15.,False,None),
                        HardwareProtection(True,12.,False,None),
                        HardwareProtection(True,15.,True,1.)):
            with self.assertRaises(ControlRejected):
                d.set_protection(invalid,voltage=12,current=1)
        actual = d.set_protection(HardwareProtection(True,16.,True,None),voltage=12,current=1)
        self.assertTrue(actual.ocp_enabled)
        self.assertEqual(actual.ovp_voltage,16)
        self.assertIn("VOLT:PROT:LEV 16",t.commands)
        self.assertIn("CURR:PROT:STAT ON",t.commands)
        t.fault = 2
        with self.assertRaises(ControlRejected):
            d.clear_protection_trip()
        self.assertNotIn("OUTP:PROT:CLE",t.commands)
        self.assertFalse(t.output)

    def test_decode_distinct_registers(self):
        d = self.driver
        self.assertEqual(d.decode_condition(True,256<<16),(RegulationMode.CV,()))
        self.assertEqual(d.decode_condition(True,1024<<16),(RegulationMode.CC,()))
        self.assertEqual(d.decode_condition(False,2)[1],("OVERCURRENT_PROTECTION",))
        self.assertEqual(d.decode_condition(False,1)[1],("OVERVOLTAGE_PROTECTION",))
        self.assertTrue(d.decode_condition(True,1<<14)[1])
        self.assertTrue(d.decode_condition(True,(256|1024)<<16)[1])

    def test_configurable_unr_disabled_remains_status_not_fault(self):
        d, t = self.driver, self.transport
        d.apply_unr_policy(UNRPolicy(False, 120, 15))
        self.assertEqual(d.decode_condition(True, 1024), (RegulationMode.UNREGULATED, ()))
        self.assertEqual(d.decode_condition(True, 1024 | (1024 << 16)), (RegulationMode.CC, ()))
        self.assertEqual(d.decode_condition(True, 1024 | (256 << 16)), (RegulationMode.UNREGULATED, ()))
        self.assertEqual(d.decode_condition(True, 1025)[1], ("OVERVOLTAGE_PROTECTION",))
        self.assertEqual(d.decode_condition(True, 1026)[1], ("OVERCURRENT_PROTECTION",))
        self.assertTrue(d.decode_condition(True, 1024 | 32768)[1])
        self.assertTrue(d.decode_condition(True, 1024 | ((256 | 1024) << 16))[1])
        self.assertTrue(d.decode_condition(True, 0)[1])
        before = d.read_state()
        original = t.query
        def query(command):
            if t.output and command == "STAT:QUES:COND?":
                return "1024"
            if t.output and command == "STAT:OPER:COND?":
                return "0"
            return original(command)
        with patch.object(t, "query", side_effect=query):
            after = d.switch_output_quick(True, before)
        self.assertEqual(after.regulation_mode, RegulationMode.UNREGULATED)
        self.assertTrue(after.output_enabled)
        self.assertEqual(len(d.last_enable_trace), 1)
        d.switch_output_quick(False, after)

    def test_unr_configuration_validation_and_identity_persistence(self):
        d = self.driver
        p = UNRPolicy(False, 1600, 50)
        d.apply_unr_policy(p)
        self.assertEqual(d.startup_settle_seconds, 1.6)
        self.assertEqual(d.startup_poll_seconds, .05)
        self.assertEqual(d.startup_max_retries, 32)
        for args in ((1, 500, 20), (True, 5001, 20), (True, 0, 0)):
            with self.assertRaises(ControlRejected):
                UNRPolicy(*args)
        identity = DeviceIdentity("Agilent Technologies", "N5767A", "US123", "1")
        other = DeviceIdentity("Agilent Technologies", "N5767A", "US456", "1")
        unknown = DeviceIdentity("Agilent Technologies", "N5767A", "0", "1")
        policies = UNRPolicies()
        policies.set(identity, "TCP://192.0.2.1:5025", p)
        policies.set(unknown, "TCP://192.0.2.1:5025", p)
        restored = UNRPolicies(policies.serialize())
        self.assertEqual(restored.get(identity, "TCP://192.0.2.3:5025"), p)
        self.assertEqual(restored.get(other, "TCP://192.0.2.1:5025"), UNRPolicy())
        self.assertEqual(restored.get(unknown, "TCP://192.0.2.1:5025"), UNRPolicy())
        self.assertEqual(UNRPolicies("bad").get(identity, ""), UNRPolicy())

    def test_compact_enable_retains_fresh_safety_checks_and_sample_timestamp(self):
        d, t = self.driver, self.transport
        before = d.read_state()
        start = len(t.commands)
        after = d.switch_output_quick(True, before)
        commands = t.commands[start:]
        self.assertEqual(commands, [
            "OUTP?", "VOLT?", "CURR?", "VOLT:PROT:LEV?", "CURR:PROT:STAT?",
            "VOLT:LIM:LOW?", "STAT:QUES:COND?", "STAT:OPER:COND?", "OUTP?",
            "OUTP ON", "*OPC?", "SYST:ERR?", "OUTP?",
            "STAT:QUES:COND?", "STAT:OPER:COND?",
        ])
        self.assertEqual(after.timestamp_utc, before.timestamp_utc)
        self.assertEqual(after.measured_voltage, before.measured_voltage)
        self.assertEqual(after.measured_current, before.measured_current)
        self.assertIsNotNone(d.last_enable_preflight_ms)
        self.assertTrue(after.output_enabled)
        d.switch_output_quick(False, after)

    def test_compact_enable_rejects_changed_protection_or_fault(self):
        d, t = self.driver, self.transport
        before = d.read_state()
        t.ovp = 12.2  # Below 105% of the 12 V setpoint.
        with self.assertRaises(ControlRejected):
            d.switch_output_quick(True, before)
        t.ovp = 15.
        t.fault = 2
        with self.assertRaises(ControlRejected):
            d.switch_output_quick(True, before)
        self.assertNotIn("OUTP ON", t.commands)
        self.assertFalse(t.output)

    def test_compact_enable_rechecks_output_at_end_of_preflight(self):
        d, t = self.driver, self.transport
        before = d.read_state()
        original = t.query
        def query(command):
            response = original(command)
            if command == "VOLT:LIM:LOW?":
                t.output = True  # External change during preflight.
            return response
        with patch.object(t, "query", side_effect=query):
            with self.assertRaisesRegex(ControlRejected, "fault-free OFF"):
                d.switch_output_quick(True, before)
        self.assertNotIn("OUTP ON", t.commands)
        t.output = False

    def test_enable_retries_isolated_unr_until_cv(self):
        d, t = self.driver, self.transport
        before = d.read_state()
        counts = 0
        original = t.query
        def query(command):
            nonlocal counts
            response = original(command)
            if t.output and command == "STAT:QUES:COND?":
                counts += 1
                if counts <= 2:
                    return "1024"
            return response
        with patch.object(t, "query", side_effect=query):
            after = d.switch_output_quick(True, before)
        self.assertEqual(after.regulation_mode, RegulationMode.CV)
        self.assertTrue(after.output_enabled)
        self.assertEqual(counts, 3)
        self.assertEqual(t.commands.count("OUTP ON"), 1)
        self.assertNotIn("OUTP OFF", t.commands)

    def test_slow_initial_queries_do_not_consume_retry_budget(self):
        d, t = self.driver, self.transport
        before = d.read_state()
        original = t.query
        counts = 0
        d.startup_settle_seconds = .04
        d.startup_poll_seconds = .005
        def query(command):
            nonlocal counts
            response = original(command)
            if t.output and command == "*OPC?":
                sleep(.06)  # Longer than the entire retry budget.
            if t.output and command == "STAT:QUES:COND?":
                counts += 1
                if counts == 1:
                    return "1024"
            return response
        with patch.object(t, "query", side_effect=query):
            after = d.switch_output_quick(True, before)
        self.assertEqual(after.regulation_mode, RegulationMode.CV)
        self.assertEqual(counts, 2)
        self.assertEqual(t.commands.count("OUTP ON"), 1)
        self.assertEqual([sample["questionable_register"]
                          for sample in d.last_enable_trace], [1024, 0])
        self.assertGreaterEqual(d.last_enable_trace[0]["elapsed_ms"], 60)
        d.switch_output_quick(False, after)

    def test_persistent_unr_is_not_success_and_off_is_sent_without_monitor(self):
        d, t = self.driver, self.transport
        before = d.read_state()
        original = t.query
        def query(command):
            response = original(command)
            if t.output and command == "STAT:QUES:COND?":
                return "1024"
            return response
        d.startup_settle_seconds = .04
        d.startup_poll_seconds = .005
        with patch.object(t, "query", side_effect=query):
            with self.assertRaisesRegex(CommandVerificationError, "UNREGULATED"):
                d.switch_output_quick(True, before)
        self.assertFalse(t.output)
        self.assertEqual(t.commands.count("OUTP ON"), 1)
        self.assertIn("OUTP OFF", t.commands)

    def test_other_faults_during_enable_are_not_retried(self):
        for questionable, oper, expected in (
            (1025, 0, "OVERVOLTAGE_PROTECTION"),
            (1026, 0, "OVERCURRENT_PROTECTION"),
            (1024 | 16, 0, "OVERTEMPERATURE"),
            (1024, 1024, "UNREGULATED"),
            (1024 | 32768, 0, "UNKNOWN_STATUS_BITS"),
            (0, 0, "UNKNOWN_REGULATION"),
        ):
            with self.subTest(ques=questionable, oper=oper):
                d, t = self.driver, self.transport
                t.output = False
                before = d.read_state()
                original = t.query
                counts = 0
                def query(command):
                    nonlocal counts
                    response = original(command)
                    if t.output and command == "STAT:QUES:COND?":
                        counts += 1
                        return str(questionable)
                    if t.output and command == "STAT:OPER:COND?":
                        return str(oper)
                    return response
                with patch.object(t, "query", side_effect=query):
                    with self.assertRaisesRegex(CommandVerificationError, expected):
                        d.switch_output_quick(True, before)
                self.assertEqual(counts, 1)
                self.assertFalse(t.output)

    def test_unr_during_ordinary_monitoring_remains_a_fault(self):
        d, t = self.driver, self.transport
        state = d.switch_output_quick(True, d.read_state())
        t.fault = 1024
        count = t.commands.count("STAT:QUES:COND?")
        after = d.read_control_state(state)
        self.assertEqual(after.faults, ("UNREGULATED",))
        self.assertEqual(t.commands.count("STAT:QUES:COND?"), count + 1)

    def test_stale_enable_rejected_and_off_first(self):
        d,t = self.driver,self.transport
        state=d.read_state()
        t.voltage=11
        with self.assertRaises(ValueError):
            d.switch_output_quick(True,state)
        self.assertNotIn("OUTP ON",t.commands)
        state=d.read_state()
        d.switch_output_quick(True,state)
        self.assertTrue(t.output)
        before=len(t.commands)
        d.switch_output_quick(False,state)
        self.assertEqual(t.commands[before],"OUTP OFF")
        self.assertFalse(t.output)


class N5700SessionTests(unittest.TestCase):
    def wait(self, predicate, timeout=3):
        end=monotonic()+timeout
        while monotonic()<end:
            if predicate(): return
            sleep(.01)
        self.fail("Timed out waiting for N5700 session")

    def test_explicit_authorization_and_loopback_managed_session(self):
        # The real EthernetTransport talking the complete driver dialect to a
        # local instrument emulator. Capture every wire command.
        instrument=DemoN5700Transport(EthernetSettings("127.0.0.1"))
        instrument.connect()
        def handle(conn):
            while True:
                try:
                    cmd=read_line(conn).decode().strip()
                except EOFError:
                    return
                if "?" in cmd:
                    response = instrument.query(cmd)
                    if cmd == "*IDN?":
                        response = "Agilent Technologies,N5767A,SN123,A.03.03,REV:E"
                    conn.sendall((response+"\n").encode())
                else:
                    instrument.write(cmd)
        with server(handle) as port:
            manager=DeviceManager(poll_interval=.1,poll_mode=PollingMode.FAST)
            self.addCleanup(manager.close,4)
            settings=EthernetSettings("127.0.0.1",port)
            with self.assertRaises(ControlRejected):
                manager.connect(settings,allow_remote=True,protect=False)
            session=manager.connect(settings,allow_remote=True,protect=True,
                                    refresh_on_connect=True)
            try:
                self.wait(lambda: session.snapshot.status != SessionStatus.CONNECTING)
                self.assertEqual(session.snapshot.status,SessionStatus.READY,session.snapshot.error)
                self.assertEqual(session.snapshot.interface,ConnectionInterface.ETHERNET)
                self.assertEqual(session.snapshot.identity.firmware_version,"A.03.03,REV:E")
                self.assertIs(manager.get("TCP://"+settings.endpoint),session)
                self.assertFalse(session.snapshot.memory)
                session.set_setpoints(voltage=10,current=.5,expected_output=False).result(3)
                self.wait(lambda: not session.snapshot.verification_pending)
                session.set_output(True,confirm_output_on=True,expected_voltage=10,
                                   expected_current=.5,auto_record=True).result(3)
                self.wait(lambda: not session.snapshot.verification_pending and session.recording.status()[1]>1)
                self.assertEqual(session.snapshot.state.regulation_mode,RegulationMode.CV)
                session.set_output(False).result(3)
                self.wait(lambda: not session.snapshot.verification_pending)
                self.assertFalse(session.snapshot.state.output_enabled)
            finally:
                self.assertEqual(manager.close(3),())
        self.assertEqual(instrument.commands[0],"*IDN?")
        self.assertIn("SYST:COMM:RLST LOC",instrument.commands)
        self.assertFalse(any(cmd.startswith(("SYST:REM","SYST:LOC","VOLT:RANG","APPL","*RCL","VOLT:PROT:STAT","SYST:BEEP")) for cmd in instrument.commands))

    def test_all_registered_n5700_models_connect_without_opt_in(self):
        from src.power_supply_control.discovery import open_ethernet_identified_device
        from src.power_supply_control.drivers.keysight_n5700 import KeysightN5700Driver
        registry = DeviceRegistry()
        expected = {f"N{n}A" for n in (*range(5741, 5753), *range(5761, 5773))}
        self.assertEqual(KeysightN5700Driver.supported_models, expected)
        class ModelTransport(DemoN5700Transport):
            def query(self, command):
                reply = super().query(command)
                return reply.replace("N5767A", self.model) if command == "*IDN?" else reply
        for model in sorted(expected):
            with self.subTest(model=model):
                transport = ModelTransport(EthernetSettings("192.0.2.1"))
                transport.model = model
                with open_ethernet_identified_device(transport, registry) as device:
                    self.assertEqual(device.profile.model, model)
                    self.assertEqual(transport.remote, "REM")
                    driver = create_driver(transport, device.profile)
                    vmax, imax = device.profile.primary_channel.limits("FIXED")
                    with self.assertRaises(ControlRejected):
                        driver._validate_setpoints(vmax + 1, 0, OutputRange.FIXED)
                    with self.assertRaises(ControlRejected):
                        driver._validate_setpoints(0, imax + 1, OutputRange.FIXED)
                    driver._validate_setpoints(vmax, imax, OutputRange.FIXED)
                self.assertEqual(transport.remote, "LOC")
                self.assertNotIn("OUTP ON", transport.commands)

    def test_unregistered_model_rejected_before_remote_commands(self):
        def handle(conn):
            self.assertEqual(read_line(conn), b"*IDN?\n")
            conn.sendall(b"Agilent Technologies,N5773A,US123,1.0\n")
            self.assertEqual(conn.recv(1), b"")
        with server(handle) as port:
            manager = DeviceManager(poll_interval=.1)
            try:
                session = manager.connect(EthernetSettings("127.0.0.1", port),
                                          allow_remote=True, protect=True)
                self.wait(lambda: session.snapshot.status == SessionStatus.ERROR)
                self.assertIn("Unknown model", session.snapshot.error)
            finally:
                manager.close(3)

    def test_ethernet_rejects_legacy_instrument_without_mutation(self):
        def handle(conn):
            self.assertEqual(read_line(conn), b"*IDN?\n")
            conn.sendall(b"Agilent Technologies,E3645A,0,1.0\n")
            self.assertEqual(conn.recv(1),b"")
        with server(handle) as port:
            manager=DeviceManager(poll_interval=.1)
            try:
                session=manager.connect(EthernetSettings("127.0.0.1",port),allow_remote=True,
                                        allow_experimental=True,protect=True)
                self.wait(lambda: session.snapshot.status==SessionStatus.ERROR)
                self.assertIn("no Ethernet control driver",session.snapshot.error)
            finally:
                manager.close(3)

    def test_startup_trace_written_in_events_only_log(self):
        with TemporaryDirectory() as folder:
            class StartupTransport(DemoN5700Transport):
                reads = 0
                def query(self, command):
                    response = super().query(command)
                    if self.output and command == "STAT:QUES:COND?":
                        self.reads += 1
                        if self.reads == 1:
                            return "1024"
                    return response
            manager = DeviceManager(ethernet_transport_factory=StartupTransport,
                                    poll_interval=.02, poll_mode=PollingMode.FAST)
            try:
                manager.start_daily_log(Path(folder))
                session = manager.connect(EthernetSettings("192.0.2.2"), allow_remote=True,
                                          protect=True, allow_experimental=True)
                self.wait(lambda: session.snapshot.status == SessionStatus.READY)
                session.set_output(True, confirm_output_on=True,
                                   expected_voltage=12, expected_current=1).result(3)
                self.wait(lambda: not session.snapshot.verification_pending)
                session.set_output(False).result(3)
            finally:
                manager.close(4)
            rows = [json.loads(line) for line in Path(manager.activity_log.status.path).read_text().splitlines()]
            trace = [row for row in rows if row["event"] == "output_enable_trace"]
            self.assertEqual(len(trace), 1)
            samples = trace[0]["samples"]
            self.assertEqual([s["questionable_register"] for s in samples], [1024, 0])
            self.assertEqual(samples[-1]["operation_register"], 256)
            self.assertEqual(trace[0]["retry_budget_ms"], 500)
            self.assertIsInstance(trace[0]["preflight_ms"], (int, float))
            self.assertFalse(any(row["event"] == "measurement" for row in rows))

    def test_managed_unr_policy_does_not_disable_hardware_protection(self):
        class PersistentUNR(DemoN5700Transport):
            def query(self, command):
                response = super().query(command)
                if self.output and command == "STAT:QUES:COND?":
                    return str(1024 | self.fault)
                if self.output and command == "STAT:OPER:COND?":
                    return "0"
                return response

        created = []
        def factory(settings):
            transport = PersistentUNR(settings)
            created.append(transport)
            return transport
        manager = DeviceManager(ethernet_transport_factory=factory,
                                poll_interval=.02, poll_mode=PollingMode.FAST)
        try:
            session = manager.connect(EthernetSettings("192.0.2.2"), allow_remote=True,
                                      protect=True, allow_experimental=True)
            self.wait(lambda: session.snapshot.status == SessionStatus.READY)
            policy = UNRPolicy(False, 120, 15)
            session.set_software_protection(enabled=True, timeout_ms=10, unr_policy=policy).result(3)
            self.wait(lambda: session.snapshot.operation is None)
            self.assertEqual(session.snapshot.protection.unr_policy, policy)
            session.set_output(True, confirm_output_on=True,
                               expected_voltage=12, expected_current=1).result(3)
            self.wait(lambda: not session.snapshot.verification_pending)
            self.assertEqual(session.snapshot.state.regulation_mode, RegulationMode.UNREGULATED)
            self.assertIsNone(session.snapshot.protection.trip_reason)
            with self.assertRaises(ControlRejected):
                session.set_software_protection(enabled=True, timeout_ms=10,
                                               unr_policy=UNRPolicy()).result(3)
            created[0].fault = 2
            self.wait(lambda: session.snapshot.protection.off_verified)
            self.assertIn("OVERCURRENT_PROTECTION", session.snapshot.protection.trip_reason)
            self.assertFalse(created[0].output)
        finally:
            manager.close(4)

    def test_transient_or_persistent_startup_unr_in_managed_session(self):
        for scenario in ("transient", "persistent", "ocp_after_unr"):
            with self.subTest(scenario=scenario):
                created = []
                class StartupTransport(DemoN5700Transport):
                    reads = 0
                    def query(self, command):
                        response = super().query(command)
                        if self.output and command == "STAT:QUES:COND?":
                            self.reads += 1
                            if self.reads <= 2 or scenario == "persistent":
                                return "1024"
                            if scenario == "ocp_after_unr":
                                self.fault = 2
                                self.output = False
                                return "2"
                        return response
                def factory(settings):
                    t = StartupTransport(settings)
                    created.append(t)
                    return t
                manager = DeviceManager(ethernet_transport_factory=factory,
                                        poll_interval=.02, poll_mode=PollingMode.FAST)
                try:
                    session = manager.connect(EthernetSettings("192.0.2.2"), allow_remote=True,
                                              protect=True, allow_experimental=True)
                    self.wait(lambda: session.snapshot.status == SessionStatus.READY)
                    t = created[0]
                    future = session.set_output(True, confirm_output_on=True,
                                                expected_voltage=12, expected_current=1)
                    if scenario != "transient":
                        reason = ("UNREGULATED" if scenario == "persistent"
                                  else "OVERCURRENT_PROTECTION")
                        with self.assertRaisesRegex(ControlRejected, reason):
                            future.result(3)
                        self.assertEqual(session.snapshot.protection.trip_reason, reason)
                        self.assertTrue(session.snapshot.protection.off_verified)
                        self.assertFalse(t.output)
                    else:
                        future.result(3)
                        self.wait(lambda: not session.snapshot.verification_pending)
                        self.assertIsNone(session.snapshot.protection.trip_reason)
                        self.assertEqual(session.snapshot.state.regulation_mode, RegulationMode.CV)
                        session.set_output(False).result(3)
                    self.assertEqual(t.commands.count("OUTP ON"), 1)
                    self.assertNotIn("OUTP:PROT:CLE", t.commands)
                finally:
                    manager.close(3)

    def test_cc_and_ocp_trip_no_beep_or_hardware_clear(self):
        created=[]
        def factory(settings):
            t=DemoN5700Transport(settings);created.append(t);return t
        manager=DeviceManager(ethernet_transport_factory=factory,poll_interval=.02,poll_mode=PollingMode.FAST)
        try:
            session=manager.connect(EthernetSettings("192.0.2.2"),allow_remote=True,protect=True,allow_experimental=True)
            self.wait(lambda: session.snapshot.status==SessionStatus.READY)
            t=created[0]
            session.set_output(True,confirm_output_on=True,expected_voltage=12,expected_current=1).result(3)
            self.wait(lambda: not session.snapshot.verification_pending)
            t.resistance_override=.1
            self.wait(lambda: session.snapshot.protection.trip_reason=="CC TIMEOUT" and session.snapshot.protection.off_verified)
            self.wait(lambda: not session.snapshot.verification_pending)
            self.assertFalse(t.output)
            t.resistance_override=None
            session.reset_trip().result(3)
            self.assertIsNone(session.snapshot.protection.trip_reason)
            session.set_hardware_protection(HardwareProtection(True,15,True,None),auto_thresholds=False).result(3)
            self.wait(lambda: session.snapshot.operation is None and not session.snapshot.verification_pending)
            session.set_output(True,confirm_output_on=True,expected_voltage=12,expected_current=1).result(3)
            self.wait(lambda: not session.snapshot.verification_pending)
            t.resistance_override=.1
            self.wait(lambda: session.snapshot.protection.trip_reason=="OVERCURRENT_PROTECTION" and session.snapshot.protection.off_verified)
            self.wait(lambda: not session.snapshot.verification_pending)
            with self.assertRaises(ControlRejected):
                session.reset_trip().result(3)
            self.assertFalse(t.output)
            self.assertNotIn("OUTP:PROT:CLE",t.commands)
            self.assertFalse(any("BEEP" in c for c in t.commands))
        finally:
            manager.close(3)


if __name__=="__main__":
    unittest.main()
