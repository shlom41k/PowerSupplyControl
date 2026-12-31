"""Independent scripted replies for the Stage 3.1 driver. No physical I/O."""
from dataclasses import replace
import unittest
from src.power_supply_control.drivers.agilent_33250a import (
    Agilent33250ADriver, GeneratorControlError, GeneratorProtocolError, compile_settings,
)
from src.power_supply_control.generator import (
    GeneratorSettings, Waveform, Termination, SignalMode, BurstType, TriggerSource,
    TriggerEdge, GatePolarity, SweepSpacing, ModulationType, ModulationSource, ModulationShape,
)
from src.power_supply_control.transport.base import Transport, TransportTimeout
from src.power_supply_control.transport.serial_transport import GeneratorSerialSettings, SerialSettings, SerialTransport


def replies(**more):
    """Baseline sine 1kHz, 4Vpp, zero offset, output OFF."""
    return {"*IDN?": "Agilent Technologies,33250A,MY12345678,1.0-2.0",
            "OUTP?": "0", "FUNC?": "SIN", "FREQ?": "+1.000000000E+03",
            "VOLT:UNIT?": "VPP", "VOLT?": "4", "VOLT:OFFS?": "+0.000E+00",
            "OUTP:LOAD?": "9.9000000E+37", "OUTP:POL?": "NORM", "OUTP:SYNC?": "1",
            "BURS:STAT?": "0", "SWE:STAT?": "0", "AM:STAT?": "0", "FM:STAT?": "0", "FSK:STAT?": "0",
            "SYST:ERR?": '+0,"No error"', "*OPC?": "1", **more}


class ScriptedTransport(Transport):
    """Read replies are independent of parameter writes (not a SCPI emulator).

    Only output enable changes the OUTP? flag, unless deliberately unverified.
    Queue list responses are consumed strictly in order. Unknown queries fail.
    """
    def __init__(self, mapping=None):
        self.mapping = mapping or replies()
        self.calls = []
        self.connected = False
        self.ignore_output = False
        self.fail_write = None

    def connect(self):
        self.calls.append(("connect", ""))
        self.connected = True

    def close(self):
        self.calls.append(("close", ""))
        self.connected = False

    def write(self, command):
        assert self.connected
        self.calls.append(("write",command))
        if command == self.fail_write:
            raise TransportTimeout("scripted write failure")
        if command in ("OUTP ON", "OUTP OFF") and not self.ignore_output:
            self.mapping["OUTP?"] = "1" if command.endswith("ON") else "0"

    def query(self, command):
        assert self.connected
        self.calls.append(("query",command))
        value = self.mapping[command]
        if isinstance(value, list):
            value = value.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    @property
    def writes(self):
        return [c for kind,c in self.calls if kind=="write"]


class DriverTests(unittest.TestCase):
    def setUp(self):
        self.base = GeneratorSettings(waveform=Waveform.SINE, frequency_hz=1000,
                                      amplitude_vpp=4, offset_v=0)

    def connected(self, mapping=None, allow=True):
        t = ScriptedTransport(mapping)
        d = Agilent33250ADriver(t, allow_control=allow)
        d.connect()
        return d,t

    def test_identification_readonly_and_wrong_device(self):
        d,t = self.connected(allow=False)
        self.assertEqual(d.identity.model,"33250A")
        self.assertEqual(t.calls,[("connect",""),("query","*IDN?")])
        self.assertEqual(d.get().settings,self.base)
        with self.assertRaises(GeneratorControlError):
            d.set_output(True)
        self.assertEqual(t.writes,[])
        d.close()
        self.assertEqual(t.writes,["SYST:LOC"])
        self.assertFalse(t.connected)
        for reply in ("Agilent,E3645A,0,1.0","Other,33250A,0,1","bad"):
            t = ScriptedTransport(replies(**{"*IDN?":reply}))
            d = Agilent33250ADriver(t)
            with self.assertRaises((GeneratorProtocolError,ValueError)):
                d.connect()
            self.assertFalse(t.connected)
            self.assertEqual(t.writes,[])

    def test_waveforms_commands_and_readback(self):
        cases = (
            (self.base, {}, ["FUNC SIN","FREQ 1000","VOLT 4"]),
            (replace(self.base,waveform=Waveform.SQUARE,duty_percent=30), {"FUNC?":"SQU","FUNC:SQU:DCYC?":"30"},
             ["FUNC SQU","FUNC:SQU:DCYC 30"]),
            (replace(self.base,waveform=Waveform.RAMP,symmetry_percent=65), {"FUNC?":"RAMP","FUNC:RAMP:SYMM?":"65"},
             ["FUNC RAMP","FUNC:RAMP:SYMM 65"]),
            (replace(self.base,waveform=Waveform.PULSE,pulse_width_s=.0002,edge_time_s=1e-7),
             {"FUNC?":"PULS","PULS:WIDT?":"2e-4","PULS:TRAN?":"1e-7"}, ["PULS:PER 0.001","PULS:WIDT 0.0002"]),
            (replace(self.base,waveform=Waveform.NOISE), {"FUNC?":"NOIS"},["FUNC NOIS"]),
            (replace(self.base,waveform=Waveform.DC,offset_v=2), {"FUNC?":"DC","VOLT:OFFS?":"2"},
             ["FUNC DC","VOLT:OFFS 2"]),
        )
        for s, mapping, required in cases:
            with self.subTest(wave=s.waveform):
                d,t = self.connected(replies(**mapping))
                state = d.apply(s)
                for command in required:
                    self.assertIn(command,t.writes)
                self.assertFalse(state.output_enabled)
                self.assertEqual(state.settings,s)
                self.assertFalse(any(c.startswith("APPL") or c=="OUTP ON" or c=="*RST" for c in t.writes))
                if s.waveform==Waveform.DC:
                    self.assertFalse(any(c.startswith("VOLT ") for c in t.writes))
                    self.assertNotIn(("query","VOLT?"),t.calls)

    def test_modulation_commands_and_readback(self):
        s=replace(self.base,signal_mode=SignalMode.MODULATION)
        cases=(
            (replace(s,am_shape=ModulationShape.NEGATIVE_RAMP,am_depth_percent=80),
             {"AM:STAT?":"1","AM:SOUR?":"INT","AM:INT:FUNC?":"NRAM","AM:INT:FREQ?":"100","AM:DEPT?":"80"},
             ["AM:INT:FUNC NRAM","AM:DEPT 80","AM:STAT ON"]),
            (replace(s,modulation_type=ModulationType.FM,fm_source=ModulationSource.EXTERNAL,fm_deviation_hz=400),
             {"FM:STAT?":"1","FM:SOUR?":"EXT","FM:DEV?":"400"},["FM:SOUR EXT","FM:DEV 400","FM:STAT ON"]),
            (replace(s,modulation_type=ModulationType.FSK,fsk_hop_hz=2000,fsk_rate_hz=57),
             {"FSK:STAT?":"1","FSK:SOUR?":"INT","FSK:FREQ?":"2000","FSK:INT:RATE?":"57"},
             ["FSK:FREQ 2000","FSK:INT:RATE 57","FSK:STAT ON"]),
        )
        for settings,mapping,required in cases:
            with self.subTest(kind=settings.modulation_type):
                d,t=self.connected(replies(**mapping))
                self.assertEqual(d.apply(settings).settings,settings)
                for command in required:
                    self.assertIn(command,t.writes)
                self.assertEqual(t.writes[-1],required[-1])
                self.assertNotIn("OUTP ON",t.writes)

    def test_burst_and_sweep_commands(self):
        burst=replace(self.base,signal_mode=SignalMode.BURST,burst_count=3,burst_period_s=.01,
                      burst_phase_deg=45,trigger_source=TriggerSource.INTERNAL)
        data={"BURS:STAT?":"1","BURS:MODE?":"TRIG","BURS:PHAS?":"45","UNIT:ANGL?":"DEG",
              "BURS:NCYC?":"3","BURS:INT:PER?":".01","TRIG:DEL?":"0","TRIG:SOUR?":"IMM","OUTP:TRIG?":"0"}
        d,t=self.connected(replies(**data))
        self.assertEqual(d.apply(burst).settings,burst)
        self.assertIn("BURS:INT:PER 0.01",t.writes)
        self.assertEqual(t.writes[-1],"BURS:STAT ON")
        infinite=replace(burst,burst_count=None,trigger_source=TriggerSource.BUS)
        data.update({"BURS:NCYC?":"9.9E+37","TRIG:SOUR?":"BUS"})
        d,t=self.connected(replies(**data))
        self.assertEqual(d.apply(infinite).settings,infinite)
        self.assertIn("BURS:NCYC INF",t.writes)
        gate=replace(self.base,signal_mode=SignalMode.BURST,burst_type=BurstType.GATED,gate_polarity=GatePolarity.INVERTED)
        d,t=self.connected(replies(**{"BURS:STAT?":"1","BURS:MODE?":"GAT","BURS:PHAS?":"0",
                                      "UNIT:ANGL?":"DEG","BURS:GATE:POL?":"INV"}))
        self.assertEqual(d.apply(gate).settings,gate)
        self.assertIn("BURS:GATE:POL INV",t.writes)
        self.assertNotIn(("query","TRIG:SOUR?"),t.calls)
        sweep=replace(self.base,signal_mode=SignalMode.SWEEP,sweep_spacing=SweepSpacing.LOG,
                      sweep_start_hz=50,sweep_stop_hz=2000,sweep_marker_enabled=True,
                      sweep_marker_hz=700,sync_enabled=False,trigger_source=TriggerSource.EXTERNAL,
                      trigger_edge=TriggerEdge.FALLING)
        d,t=self.connected(replies(**{"SWE:STAT?":"1","SWE:SPAC?":"LOG","FREQ:STAR?":"50","FREQ:STOP?":"2000",
                                      "SWE:TIME?":"1","MARK?":"1","MARK:FREQ?":"700","TRIG:SOUR?":"EXT",
                                      "TRIG:SLOP?":"NEG","OUTP:TRIG?":"0"}))
        self.assertEqual(d.apply(sweep).settings,sweep)
        self.assertIn("MARK ON",t.writes)
        self.assertIn("OUTP:SYNC ON",t.writes)
        self.assertEqual(t.writes[-1],"SWE:STAT ON")
        self.assertNotIn(("query","FREQ?"),t.calls)

    def test_preflight_refuses_invalid_or_active_output(self):
        d,t=self.connected(replies(**{"OUTP?":"1"}))
        with self.assertRaises(GeneratorControlError):
            d.apply(self.base)
        self.assertEqual(t.writes,[])
        with self.assertRaises(ValueError):
            d.apply(replace(self.base, frequency_hz=100e6))
        self.assertEqual(t.writes,[])
        d,t=self.connected(replies(**{"SYST:ERR?":'-222,"Data out of range"'}))
        with self.assertRaisesRegex(GeneratorControlError,"-222"):
            d.apply(self.base)
        self.assertFalse(t.writes)

    def test_partial_failure_blocks_and_reports_off(self):
        d,t=self.connected(replies(**{"VOLT?":"3"}))
        with self.assertRaisesRegex(GeneratorControlError,"amplitude_vpp.*OFF confirmed"):
            d.apply(self.base)
        self.assertTrue(d.control_blocked)
        self.assertIsNone(d.last_state)
        self.assertEqual(t.writes[-1],"OUTP OFF")
        with self.assertRaises(GeneratorControlError):
            d.set_output(True)
        self.assertTrue(d.set_output(False) is False)
        d,t=self.connected()
        t.fail_write="FUNC SIN"
        with self.assertRaisesRegex(GeneratorControlError,"OFF confirmed"):
            d.apply(self.base)
        self.assertTrue(d.control_blocked)
        d,t=self.connected(replies(**{"VOLT?":TransportTimeout("deadline")}))
        t.fail_write="OUTP OFF"
        with self.assertRaisesRegex(GeneratorControlError,"OFF NOT confirmed"):
            d.apply(self.base)
        self.assertIsNone(d.last_state)

    def test_strict_readback_and_output_changed(self):
        for changes in ({"FUNC?":"USER"},{"OUTP:LOAD?":"75"},{"VOLT:UNIT?":"VRMS"},
                        {"VOLT?":"nan"},{"AM:STAT?":"1","SWE:STAT?":"1"},
                        {"OUTP?":["0","1"]}):
            d,t=self.connected(replies(**changes))
            with self.subTest(changes=changes), self.assertRaises(GeneratorProtocolError):
                d.get()
            self.assertEqual(t.writes,[])
            self.assertIsNone(d.last_state)

    def test_output_commands_and_no_retry_off(self):
        d,t=self.connected()
        self.assertTrue(d.set_output(True))
        self.assertFalse(d.set_output(False))
        self.assertEqual(t.writes,["OUTP ON","OUTP OFF"])
        d,t=self.connected()
        t.ignore_output=True
        with self.assertRaisesRegex(GeneratorControlError,"OFF confirmed"):
            d.set_output(True)
        self.assertEqual(t.writes,["OUTP ON","OUTP OFF"])
        d,t=self.connected(replies(**{"OUTP?":"1"}))
        t.ignore_output=True
        with self.assertRaisesRegex(GeneratorControlError,"OFF NOT confirmed"):
            d.set_output(False)
        self.assertEqual(t.writes,["OUTP OFF"])

    def test_memory_and_error_queue(self):
        mapping=replies(**{"MEM:STAT:VAL? 1":"1","MEM:STAT:NAME? 1":'"Test"',
                           "MEM:STAT:VAL? 2":"0","MEM:STAT:VAL? 3":"0","MEM:STAT:VAL? 4":"0"})
        d,t=self.connected(mapping)
        self.assertEqual([(s.number,s.valid,s.name) for s in d.refresh_slots()],
                         [(1,True,"Test"),(2,False,""),(3,False,""),(4,False,"")])
        self.assertFalse(t.writes)
        d.save(1)
        self.assertEqual(t.writes,["*SAV 1"])
        with self.assertRaises(GeneratorControlError):
            d.recall(1)
        with self.assertRaises(ValueError):
            d.save(0)
        with self.assertRaises(GeneratorControlError):
            d.recall(2,confirm_disconnected=True)
        self.assertEqual(d.recall(1,confirm_disconnected=True).settings,self.base)
        self.assertEqual(t.writes,["*SAV 1","*RCL 1","OUTP OFF"])
        t.mapping["SYST:ERR?"]=['-410,"Query INTERRUPTED"','+0,"No error"']
        self.assertEqual(d.read_error().code,-410)
        self.assertEqual(d.read_error().code,0)
        self.assertNotIn("*CLS",t.writes)

    def test_bus_trigger_only(self):
        d,t=self.connected(replies(**{"OUTP?":"1","SWE:STAT?":"1","SWE:SPAC?":"LIN",
                                      "FREQ:STAR?":"100","FREQ:STOP?":"1000","SWE:TIME?":"1",
                                      "MARK?":"0","TRIG:SOUR?":"BUS","OUTP:TRIG?":"0"}))
        d.trigger()
        self.assertEqual(t.writes,["*TRG"])
        t.mapping["TRIG:SOUR?"]="IMM"
        with self.assertRaises(GeneratorControlError):
            d.trigger()
        self.assertEqual(t.writes,["*TRG"])


class SettingsTests(unittest.TestCase):
    def test_generator_and_psu_settings_are_separate(self):
        g=GeneratorSerialSettings("COM19")
        self.assertEqual((g.baudrate,g.framing,g.handshake,g.polling_delay_ms),(115200,"8N1","None",500))
        for changes in (dict(baudrate=100000),dict(stopbits=2),dict(handshake="Modem"),
                        dict(parity="E",bytesize=8),dict(polling_delay_ms=0)):
            with self.assertRaises(ValueError):
                replace(g,**changes)
        with self.assertRaises(ValueError):
            SerialSettings("COM19",baudrate=115200)
        with self.assertRaises(ValueError):
            SerialSettings("COM19",stopbits=1)

    def test_flow_control_serial_factory(self):
        class FakeSerial:
            def __init__(self,**kwargs):
                self.kwargs=kwargs
                self.is_open=False
            def open(self):
                self.is_open=True
            def close(self):
                self.is_open=False
            def reset_input_buffer(self):
                pass
        for handshake in GeneratorSerialSettings.HANDSHAKES:
            t=SerialTransport(GeneratorSerialSettings("COM19",handshake=handshake),serial_factory=FakeSerial)
            t.connect()
            args=t._serial.kwargs
            self.assertEqual((args["baudrate"],args["stopbits"]),(115200,1))
            self.assertEqual((args["dsrdtr"],args["rtscts"],args["xonxoff"]),
                             (handshake=="DTR/DSR",handshake=="RTS/CTS",handshake=="XON/XOFF"))
            t.close()


if __name__=="__main__":
    unittest.main()
