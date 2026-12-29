"""Portable sequence file and explicit role binding, with no equipment or Qt."""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from src.power_supply_control.protection import HardwareProtection
from src.power_supply_control.sequencing import Action, Step, Target
from src.power_supply_control.sequencing.editor import ChannelSpec, DraftRow, InstrumentSpec, compile_draft
from src.power_supply_control.sequencing.scenario_file import (
    FORMAT, MAX_FILE_BYTES, ScenarioDocument, SourceRole, default_role_names,
    decode_scenario, document_from_plan, encode_scenario, read_scenario, write_scenario,
)


def single(key,title,v=20.,i=5.,protection=None):
    return InstrumentSpec(key,title,(ChannelSpec(None,"LOW",v,i,protection),))


def dual(key,title):
    return InstrumentSpec(key,title,(ChannelSpec("1","LOW",8,5),ChannelSpec("2","HIGH",20,2)))


class ScenarioTests(unittest.TestCase):
    def setUp(self):
        self.a=single("runtime-secret-a","Agilent E3645A COM35")
        self.d=dual("runtime-secret-dual","192.0.2.1 serial 123456")
        self.specs=(self.a,self.d)
        a,d=Target(self.a.identifier),Target(self.d.identifier)
        self.rows=(
            DraftRow(Action.SET_VI,a,voltage_v=1.2,current_limit_a=.1,delay_s=0),
            DraftRow(Action.SET_VI,Target(d.instrument,"1"),voltage_v=2,current_limit_a=.2,delay_s=0),
            DraftRow(Action.SET_VI,Target(d.instrument,"2"),voltage_v=3,current_limit_a=.3,delay_s=0),
            DraftRow(Action.OUTPUT_ON,a,delay_s=.1),
            DraftRow(Action.OUTPUT_ON,d,delay_s=.2),
            DraftRow(Action.WAIT_CV,Target(d.instrument,"2"),delay_s=0,timeout_s=4),
            DraftRow(Action.WAIT_USER,delay_s=0),
            DraftRow(Action.WAIT,delay_s=.125),
            DraftRow(Action.OUTPUT_OFF,d,delay_s=.2),
            DraftRow(Action.OUTPUT_OFF,a,delay_s=.1),
        )
        self.plan=compile_draft(self.rows,self.specs,None)
        self.names={a.instrument:"FPGA Core",d.instrument:"Питание платы"}
        self.document=document_from_plan(self.plan,self.specs,3,True,self.names)

    def test_portable_round_trip_does_not_include_runtime_details(self):
        encoded=encode_scenario(self.document)
        text=encoded.decode()
        for secret in ("runtime-secret", "COM35", "192.0.2.1", "E3645A", "123456",
                       "protection", "confirm", "serial"):
            self.assertNotIn(secret,text)
        self.assertIn("FPGA Core",text)
        self.assertIn("Питание платы",text)
        self.assertEqual(decode_scenario(encoded),self.document)
        self.assertEqual(self.document.roles,(SourceRole("S1","FPGA Core",(None,)),
                                             SourceRole("S2","Питание платы",("1","2"))))
        self.assertEqual((self.document.cycles,self.document.continuous),(3,True))
        self.assertIsNone(self.document.steps[6].target)
        self.assertEqual(self.document.steps[6].action,Action.WAIT_USER)

    def test_record_graphs_setting_and_legacy_scenarios(self):
        disabled=replace(self.document,record_graphs=False)
        self.assertEqual(decode_scenario(encode_scenario(disabled)),disabled)
        payload=json.loads(encode_scenario(disabled))
        payload["version"]=1
        payload.pop("record_graphs")
        self.assertTrue(decode_scenario(json.dumps(payload).encode()).record_graphs)

    def test_rebind_to_other_models_addresses_and_sessions(self):
        a=single("fresh-LAN","N5767A Ethernet 169.254.12.14")
        d=dual("fresh-rs","E3648A COM88")
        rows=self.document.bind({"S1":a.identifier,"S2":d.identifier},(d,a))
        p=compile_draft(rows,(a,d),None)
        self.assertEqual(p.instruments,(a.identifier,d.identifier))
        self.assertEqual(p.steps[1].target,Target(d.identifier,"1"))
        self.assertEqual(p.steps[2].target,Target(d.identifier,"2"))
        self.assertEqual(p.steps[5].timeout_s,4)
        self.assertEqual(p.steps[5].target,Target(d.identifier,"2"))
        self.assertIsNone(p.steps[6].target)
        self.assertEqual(p.steps[-2].target,Target(d.identifier))
        self.assertEqual(document_from_plan(p,(a,d),3,True,
                         {a.identifier:"FPGA Core",d.identifier:"Питание платы"}),self.document)

    def test_missing_duplicate_and_wrong_topology_assignments(self):
        a,d=self.a,self.d
        for mapping in ({},{"S1":a.identifier},
                        {"S1":a.identifier,"S2":a.identifier},
                        {"S1":d.identifier,"S2":a.identifier},
                        {"S1":"new-session","S2":d.identifier},
                        {"S1":None,"S2":d.identifier},
                        {"S1":a.identifier,"S2":d.identifier,"S3":"extra"}):
            with self.subTest(mapping=mapping),self.assertRaises(ValueError):
                self.document.bind(mapping,self.specs)
        self.assertIn("Requires",self.document.incompatibility(self.document.roles[1],a))
        self.assertIn("Requires",self.document.incompatibility(self.document.roles[0],replace(a,output_scope_supported=False)))

    def test_range_and_hardware_protection_rechecked_on_binding(self):
        role=self.document.roles[0]
        for new in (single("new","too low voltage",v=1),
                    single("new","too low current",i=.05),
                    single("new","OVP limited",protection=HardwareProtection(True,1.1,False,0)),
                    single("new","OCP limited",protection=HardwareProtection(False,20,True,.05))):
            with self.subTest(new=new):
                self.assertTrue(self.document.incompatibility(role,new))
                with self.assertRaisesRegex(ValueError,"FPGA Core"):
                    self.document.bind({"S1":"new","S2":self.d.identifier},(new,self.d))

    def test_role_names_are_address_free_and_unique(self):
        values=default_role_names((self.a.identifier,self.d.identifier))
        self.assertEqual(tuple(values.values()),("Source 1","Source 2"))
        values=default_role_names(("new",self.a.identifier,"other"),{self.a.identifier:"Source 1"})
        self.assertEqual(values,{"new":"Source 2",self.a.identifier:"Source 1","other":"Source 3"})
        with self.assertRaises(ValueError):
            document_from_plan(self.plan,self.specs,3,True,
                               {self.a.identifier:"Core",self.d.identifier:"core"})
        for name in ("", " space ", "newline\n", "x"*81):
            with self.subTest(name=name),self.assertRaises(ValueError):
                SourceRole("S1",name,(None,))

    def test_strict_json_rejects_invalid_fields_version_and_numbers(self):
        good=json.loads(encode_scenario(self.document))
        def reject(edit):
            payload=json.loads(json.dumps(good))
            edit(payload)
            with self.assertRaises(ValueError):
                decode_scenario(json.dumps(payload).encode())
        for edit in (
            lambda p:p.update(version=True),
            lambda p:p.update(version=3),
            lambda p:p.update(record_graphs=1),
            lambda p:p.pop("record_graphs"),
            lambda p:p.update(cycles=True),
            lambda p:p.update(continuous=1),
            lambda p:p.update(format="PowerSupplyControl.output-profile"),
            lambda p:p.update(runtime_address="COM35"),
            lambda p:p["sources"][0].update(id="COM35"),
            lambda p:p["sources"][0].update(channels=["2"]),
            lambda p:p["sources"][1].update(id="S1"),
            lambda p:p["sources"][1].update(name="fpga core"),
            lambda p:p["steps"][0]["target"].update(source="S99"),
            lambda p:p["steps"][0].update(voltage_v=1.1234567),
            lambda p:p["steps"][0].update(current_limit_a=1000001),
            lambda p:p["steps"][0].update(delay_s=.0001),
            lambda p:p["steps"][5].update(timeout_s=1.2345),
            lambda p:p["steps"][6].update(delay_s=1),
            lambda p:p["steps"][6].update(target={"source":"S1","channel":None}),
            lambda p:p["steps"][3].update(voltage_v=1),
            lambda p:p["steps"][0].update(action=[]),
        ):
            reject(edit)
        with self.assertRaises(ValueError):
            decode_scenario(b'{"format":"bad","format":"duplicate"}')
        with self.assertRaises(ValueError):
            decode_scenario(b'{"number":NaN}')
        with self.assertRaises(ValueError):
            decode_scenario(b'x'*(MAX_FILE_BYTES+1))

    def test_file_validates_order_and_shared_channels_before_binding(self):
        # Missing CH2 configuration, wrong physical target or WAIT CV before ON.
        p=self.document
        with self.assertRaisesRegex(ValueError,"every channel"):
            replace(p,steps=p.steps[:2]+p.steps[3:])
        with self.assertRaises(ValueError):
            replace(p,steps=p.steps[:4]+(replace(p.steps[4],target=Target("S2","1")),)+p.steps[5:])
        with self.assertRaisesRegex(ValueError,"WAIT CV requires OUTPUT ON"):
            replace(p,steps=p.steps[:4]+(p.steps[5],p.steps[4])+p.steps[6:])
        self.assertEqual(p.requirements(p.roles[1]),(("1",2,.2),("2",3,.3)))

    def test_atomic_save_preserves_previous_file_on_error(self):
        with TemporaryDirectory() as folder:
            path=Path(folder)/"scenario.json"
            write_scenario(path,self.document)
            before=path.read_bytes()
            self.assertEqual(read_scenario(path),self.document)
            with patch("src.power_supply_control.sequencing.scenario_file.os.replace",
                       side_effect=OSError("injected failure")):
                with self.assertRaises(OSError):
                    write_scenario(path,replace(self.document,cycles=5))
            self.assertEqual(path.read_bytes(),before)
            self.assertEqual(list(Path(folder).iterdir()),[path])


class ScenarioDemoIntegrationTests(unittest.TestCase):
    def test_loaded_plan_runs_on_explicitly_assigned_demo_sources(self):
        from threading import Event
        from time import monotonic,sleep
        from src.power_supply_control.gui.demo import DemoTransport
        from src.power_supply_control.sessions import DeviceManager,SessionStatus
        from src.power_supply_control.sequencing import Phase,SequenceEngine
        from src.power_supply_control.sequencing.editor import snapshot_specs
        from src.power_supply_control.sequencing.multi_backend import MultiSessionBackend
        from src.power_supply_control.transport.serial_transport import SerialSettings
        writes={}
        class Trace(DemoTransport):
            def write(self,command):
                writes.setdefault(self.model,[]).append(command)
                return super().write(command)
        manager=DeviceManager(transport_factory=Trace,poll_interval=.1)
        engine=future=None
        try:
            a,b=(manager.connect(SerialSettings(port),allow_remote=True,protect=True,display=False)
                 for port in ("COM35","COM37"))
            deadline=monotonic()+5
            while monotonic()<deadline:
                if all(s.snapshot.status==SessionStatus.READY and not s.snapshot.verification_pending
                       and s.snapshot.operation is None for s in (a,b)):
                    break
                sleep(.01)
            specs=snapshot_specs(manager)
            self.assertEqual(len(specs),2)
            # The original logical roles refer to invented prior sessions.
            prior=(single("old1","Original COM1"),single("old2","Original COM2"))
            roles=(Target("old1"),Target("old2"))
            rows=(DraftRow(Action.SET_VI,roles[0],voltage_v=1,current_limit_a=.1,delay_s=0),
                  DraftRow(Action.SET_VI,roles[1],voltage_v=2,current_limit_a=.1,delay_s=0),
                  DraftRow(Action.OUTPUT_ON,roles[0],delay_s=0),
                  DraftRow(Action.OUTPUT_ON,roles[1],delay_s=0),
                  DraftRow(Action.WAIT_USER,delay_s=0),
                  DraftRow(Action.OUTPUT_OFF,roles[1],delay_s=0),
                  DraftRow(Action.OUTPUT_OFF,roles[0],delay_s=0))
            document=decode_scenario(encode_scenario(document_from_plan(compile_draft(rows,prior),prior,1,False)))
            before={k:tuple(v) for k,v in writes.items()}
            mapped=document.bind({"S1":b.session_id,"S2":a.session_id},specs)
            plan=compile_draft(mapped,specs,document.repeats)
            self.assertEqual(before,{k:tuple(v) for k,v in writes.items()})
            self.assertFalse(a.profile_reserved or b.profile_reserved)
            self.assertFalse(a.snapshot.state.output_enabled or b.snapshot.state.output_enabled)
            waiting=Event()
            order=[]
            def sink(event):
                if event.name=="waiting_for_user":
                    waiting.set()
                if event.name=="step_confirmed" and event.progress.step.action in (Action.OUTPUT_ON,Action.OUTPUT_OFF):
                    order.append((event.progress.step.target.instrument,event.progress.step.action))
            engine=SequenceEngine(MultiSessionBackend((a,b),record=False),event_sink=sink)
            future=engine.start(plan)
            self.assertTrue(waiting.wait(5))
            self.assertTrue(a.snapshot.state.output_enabled and b.snapshot.state.output_enabled)
            self.assertTrue(engine.request_next_step(0,5))
            result=future.result(8)
            self.assertEqual(result.phase,Phase.COMPLETED,result.error)
            self.assertTrue(result.off_verified)
            self.assertEqual(order,[(b.session_id,Action.OUTPUT_ON),(a.session_id,Action.OUTPUT_ON),
                                    (a.session_id,Action.OUTPUT_OFF),(b.session_id,Action.OUTPUT_OFF)])
        finally:
            if engine is not None:
                engine.request_stop()
            if future is not None:
                future.result(10)
            self.assertEqual(manager.close(10),())
