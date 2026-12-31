"""Stateful transport integration; never opens a physical port."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from copy import deepcopy
from dataclasses import replace
from time import monotonic, sleep
from threading import get_ident, Event
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication, QMessageBox
from src.power_supply_control.generator_session import GeneratorSession
from src.power_supply_control.generator import Waveform, SignalMode, TriggerSource, ModulationSource, ModulationType
from src.power_supply_control.transport.serial_transport import GeneratorSerialSettings
from src.power_supply_control.transport.base import TransportTimeout
from src.power_supply_control.gui.generator_hardware import GeneratorHardwareWindow
from test_generator_scpi import replies


class MemoryTransport:
    """Stateful SCPI fake independent of the driver's command compiler."""
    def __init__(self, settings=None):
        self.settings = settings
        self.values = replies(**{"VOLT?":"0.5","OUTP:SYNC?":"0"})
        self.mem = {1: ("STATE_1", deepcopy(self.values))}
        self.is_connected = False
        self.calls = []
        self.threads = set()
        self.fail_poll = False
        self.poll_gate = None

    def log(self, op, command=""):
        self.threads.add(get_ident())
        self.calls.append((op,command))

    def connect(self):
        self.log("connect")
        self.is_connected = True

    def close(self):
        self.log("close")
        self.is_connected = False

    def query(self, command):
        assert self.is_connected
        self.log("query", command)
        if command == "OUTP?" and self.poll_gate is not None:
            if not self.poll_gate.wait(2):
                raise TransportTimeout("test gate")
        if self.fail_poll and command == "OUTP?":
            self.is_connected = False
            raise TransportTimeout("test timeout")
        if command.startswith("MEM:STAT:VAL? "):
            return str(int(int(command.split()[-1]) in self.mem))
        if command.startswith("MEM:STAT:NAME? "):
            return '"'+self.mem[int(command.split()[-1])][0]+'"'
        if command == "DATA:CAT?":
            return '"EXP_RISE","EXP_FALL","NEG_RAMP","SINC","CARDIAC"'
        if command == "DATA:NVOL:CAT?":
            return '""'
        if command == "DATA:NVOL:FREE?":
            return "4"
        if command.startswith("DATA:ATTR:"):
            prefix, name = command.split()
            return {"DATA:ATTR:POIN?":"16384", "DATA:ATTR:PTP?":"0.6087" if name == "SINC" else "1",
                    "DATA:ATTR:AVER?":"0"}[prefix]
        return self.values[command]

    def write(self,command):
        assert self.is_connected
        self.log("write",command)
        if command in ("SYST:LOC","*TRG","SYST:BEEP"):
            return
        if command.startswith("*SAV "):
            n=int(command.split()[-1])
            self.mem[n]=(f"STATE_{n}",deepcopy(self.values))
            return
        if command.startswith("*RCL "):
            n=int(command.split()[-1])
            self.values=deepcopy(self.mem[n][1])
            # Explicitly exercise recall which energizes an output.
            self.values["OUTP?"]="1"
            return
        key,value=command.split(" ",1)
        value={"ON":"1","OFF":"0","INF":"9.9E37"}.get(value,value)
        self.values[key+"?"]=value

    @property
    def writes(self):
        return [c for op,c in self.calls if op=="write"]


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.transport=MemoryTransport()
        self.session=GeneratorSession(GeneratorSerialSettings("COM25"),
                                      transport_factory=lambda _:self.transport)
    def tearDown(self):
        self.session.close()

    def run_action(self, *args):
        return self.session.submit(*args).result(5)

    def test_real_driver_end_to_end(self):
        t=self.transport
        initial=self.run_action("connect")
        self.assertIsNotNone(initial.state)
        self.assertEqual(t.writes,[])
        self.assertEqual([s.valid for s in initial.slots],[True,False,False,False])
        before=len(t.calls)
        self.assertEqual(self.run_action("poll").state,initial.state)
        self.assertEqual(t.calls[before:],[("query","OUTP?")])
        settings=replace(initial.state.settings, waveform=Waveform.SQUARE,duty_percent=40)
        self.assertEqual(self.run_action("apply",settings).state.settings,settings)
        self.assertTrue(self.run_action("save",2,settings).slots[1].valid)
        self.assertEqual(self.run_action("apply",initial.state.settings).state.settings,initial.state.settings)
        self.assertEqual(self.run_action("recall",2,True).state.settings,settings)
        self.assertEqual(t.values["OUTP?"],"0")
        i=t.writes.index("*RCL 2")
        self.assertEqual(t.writes[i+1],"OUTP OFF")
        self.assertTrue(self.run_action("output",True,settings).state.output_enabled)
        self.assertFalse(self.run_action("output",False,None).state.output_enabled)
        self.assertFalse(self.run_action("read_error").error)
        self.assertIsNone(self.run_action("disconnect").state)
        self.assertEqual(t.writes[-1],"SYST:LOC")
        self.assertEqual(len(t.threads),1)
        self.assertNotIn(get_ident(),t.threads)

    def test_beep_preserves_output_and_does_not_consume_errors(self):
        initial = self.run_action("connect")
        self.run_action("output", True, initial.state.settings)
        before = len(self.transport.calls)
        result = self.run_action("beep")
        self.assertTrue(result.state.output_enabled)
        self.assertEqual(result.state.settings, initial.state.settings)
        self.assertEqual(self.transport.calls[before:], [("write", "SYST:BEEP")])

    def test_output_enable_refuses_stale_settings(self):
        initial=self.run_action("connect")
        self.transport.values["VOLT?"]="3"
        result=self.run_action("output",True,initial.state.settings)
        self.assertTrue(result.error)
        self.assertIsNone(result.state)
        self.assertNotIn("OUTP ON",self.transport.writes)

    def test_poll_failure_marks_unknown(self):
        self.run_action("connect")
        self.transport.fail_poll=True
        result=self.run_action("poll")
        self.assertTrue(result.error)
        self.assertIsNone(result.state)
        self.assertIn("Check physical output",result.message)
        self.assertFalse(self.transport.is_connected)

    def test_wrong_instrument_no_writes(self):
        self.transport.values["*IDN?"]="Agilent Technologies,E3645A,0,2.4"
        self.assertTrue(self.run_action("connect").error)
        self.assertFalse(self.transport.is_connected)
        self.assertEqual(self.transport.writes,[])

    def test_busy_request_rejected(self):
        self.run_action("connect")
        self.transport.poll_gate=Event()
        future=self.session.submit("poll")
        try:
            with self.assertRaises(RuntimeError):
                self.session.submit("apply",None)
        finally:
            self.transport.poll_gate.set()
            future.result(5)


class HardwareGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app=QApplication.instance() or QApplication([])

    def setUp(self):
        self.t=MemoryTransport()
        self.w=GeneratorHardwareWindow(port_provider=lambda:[("COM25","Test serial")],
            session_factory=lambda s:GeneratorSession(s,transport_factory=lambda _:self.t))
        self.w.show()
        self.app.processEvents()

    def tearDown(self):
        if self.w.session:
            self.w.finish()
        self.w.close()
        self.w.deleteLater()
        self.app.processEvents()

    def wait(self):
        deadline=monotonic()+5
        while self.w.future is not None and monotonic()<deadline:
            self.app.processEvents()
            self.w.tick()
            sleep(.002)
        self.assertIsNone(self.w.future)

    def test_flow_and_no_synthetic_controls(self):
        w=self.w
        p=w.panel
        self.assertFalse(p.isEnabled())
        w.connect_button.click()
        self.wait()
        self.assertTrue(w.view.connected)
        self.assertFalse(p._dirty)
        self.assertEqual(p.slot.itemText(0),"Slot 1 · STATE_1")
        p.voltage_a.setText("0.7")
        self.assertTrue(p._dirty)
        self.assertFalse(p.power.isEnabled())
        p.set_button.click()
        self.wait()
        self.assertEqual(w.view.settings.amplitude_vpp,.7)
        self.assertFalse(p._dirty)
        p.power.click()
        self.wait()
        self.assertTrue(w.view.output_enabled)
        self.assertFalse(p.set_button.isEnabled())
        p.power.click()
        self.wait()
        self.assertFalse(w.view.output_enabled)
        p.slot.setCurrentIndex(1)
        p.save_button.click()
        self.wait()
        self.assertTrue(w.view.slots[2].valid)
        p.voltage_a.setText("0.9")
        p.set_button.click()
        self.wait()
        with patch.object(QMessageBox,"question",return_value=QMessageBox.StandardButton.Yes):
            p.recall_button.click()
            self.wait()
        self.assertEqual(w.view.settings.amplitude_vpp,.7)
        p.modulation_button.click()
        p.am_source.setCurrentIndex(p.am_source.findData(ModulationSource.EXTERNAL.value))
        self.assertTrue(p.mod_input_box.isHidden())
        self.assertTrue(p.gate_button.isHidden())
        w.disconnect_button.click()
        self.wait()
        self.assertFalse(w.view.connected)
        self.assertTrue(w.connect_button.isEnabled())

    def test_advanced_modes_using_real_panel_and_driver(self):
        w=self.w
        p=w.panel
        w.connect_button.click()
        self.wait()
        base=w.view.settings
        modes=(
            replace(base,signal_mode=SignalMode.BURST,burst_count=3,burst_period_s=.02,
                    trigger_source=TriggerSource.BUS,trigger_delay_s=.0001),
            replace(base,signal_mode=SignalMode.SWEEP,sweep_start_hz=100,
                    sweep_stop_hz=2000,sweep_time_s=.25),
            replace(base,signal_mode=SignalMode.MODULATION,modulation_type=ModulationType.AM,
                    am_frequency_hz=100,am_depth_percent=80),
        )
        for settings in modes:
            p.load_settings(settings)
            self.assertIsNotNone(p._valid_draft)
            p.set_button.click()
            self.wait()
            self.assertEqual(w.view.settings.signal_mode,settings.signal_mode)
            self.assertFalse(p._dirty)
            p.power.click()
            self.wait()
            self.assertTrue(w.view.output_enabled)
            if settings.signal_mode==SignalMode.BURST:
                self.assertTrue(p.trigger_button.isEnabled())
                p.trigger_button.click()
                self.wait()
                self.assertIn("*TRG",self.t.writes)
            p.power.click()
            self.wait()
            self.assertFalse(w.view.output_enabled)
        w.disconnect_button.click()
        self.wait()

    def test_poll_and_close_during_work(self):
        w=self.w
        w.connect_button.click()
        self.wait()
        self.t.poll_gate=Event()
        w.next_poll=0
        w.tick()
        self.assertEqual(w.action,"poll")
        w.panel.get_button.click()
        self.assertEqual(w.queued[0],"get")
        w.close()
        self.assertTrue(w.closing)
        self.assertIsNone(w.queued)
        self.t.poll_gate.set()
        self.wait()
        self.assertIsNone(w.session)
        self.assertFalse(self.t.is_connected)


if __name__=="__main__":
    unittest.main()
