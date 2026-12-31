"""ARB bench protocol checks. All instruments and serial ports are fake."""
import os
os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
from dataclasses import replace
import struct
import unittest
from unittest.mock import patch

from src.power_supply_control.arbitrary import ArbKind, ArbitraryShape, MAX_POINTS
from src.power_supply_control.drivers.agilent_33250a import GeneratorControlError, GeneratorProtocolError
from src.power_supply_control.drivers.agilent_33250a_arb import (
    Agilent33250AArbDriver, ArbBenchTransport, ArbProductionTransport, BUILTINS, TEST_BASE,
    arb_name, binary_parts, catalog_names, dac_codes,
)
from src.power_supply_control.transport.base import TransportError, TransportTimeout
from src.power_supply_control.transport.serial_transport import GeneratorSerialSettings, SerialSettings, SerialTransport
from test_generator_hardware import MemoryTransport


SHAPE = ArbitraryShape(ArbKind.CUSTOM, (-1., .25, 1., 0., -.75))


class ArbFake(MemoryTransport):
    """A stateful fake with independently modeled ARB operations."""
    def __init__(self):
        super().__init__(GeneratorSerialSettings("COM9",handshake="DTR/DSR"))
        self.values["FUNC:USER?"] = "EXP_RISE"
        self.values["FORM:BORD?"] = "NORM"
        self.nv = {"PREVIOUS": (16384,.7,.1)}
        self.volatile = None
        self.upload_failure = False
        self.bad_points = False
        self.bad_select = False
        self.bad_delete = False
        self.delete_collateral = False

    def names(self):
        return {**{n:(16384,.6087 if n=="SINC" else 1.,0.) for n in BUILTINS.values()},
                **self.nv, **({"VOLATILE":self.volatile} if self.volatile is not None else {})}

    def query(self, command):
        if command == "DATA:CAT?":
            self.log("query",command)
            return ",".join(f'"{name}"' for name in self.names())
        if command == "DATA:NVOL:CAT?":
            self.log("query",command)
            return ",".join(f'"{name}"' for name in self.nv) or '""'
        if command == "DATA:NVOL:FREE?":
            self.log("query",command)
            return str(4-len(self.nv))
        if command.startswith("DATA:ATTR:"):
            self.log("query",command)
            cmd,name=command.split()
            return str(self.names()[name][{"POIN":0,"PTP":1,"AVER":2}[cmd.split(":")[-1][:-1]]])
        return super().query(command)

    def write(self, command):
        if command.startswith("DATA:DEL "):
            self.log("write",command)
            name=command.removeprefix("DATA:DEL ")
            assert name in self.nv and self.values["OUTP?"] == "0"
            assert self.values["FUNC?"] != "USER" or self.values["FUNC:USER?"] != name
            if not self.bad_delete:
                del self.nv[name]
                if self.delete_collateral:
                    self.nv.clear()
            return
        if command.startswith("DATA:COPY "):
            self.log("write",command)
            dest,src=command.removeprefix("DATA:COPY ").split(", ")
            assert src=="VOLATILE" and dest not in self.names()
            self.nv[dest]=self.volatile
            return
        if command.startswith("FUNC:USER ") and self.bad_select:
            self.log("write",command)
            return
        super().write(command)

    def write_arb(self,codes,*,binary=False,order="NORM"):
        self.log("upload",(tuple(codes),binary,order))
        if self.upload_failure:
            self.is_connected=False
            raise TransportTimeout("upload interrupted")
        n=16384 if len(codes)<=16384 else 65536
        self.volatile=(99 if self.bad_points else n, (max(codes)-min(codes))/4094,
                       sum(codes)/len(codes)/2047)


class ModelProtocolTests(unittest.TestCase):
    def test_names_catalog_and_codes(self):
        self.assertEqual(arb_name("arb_123"),"ARB_123")
        self.assertEqual(catalog_names('"SINC", "VOLATILE"'),("SINC","VOLATILE"))
        self.assertEqual(catalog_names('" "',allow_empty=True),())
        for bad in ("x;y","x\nOUTP ON","1NAME","a"*13,"a b"):
            with self.assertRaises(ValueError):arb_name(bad)
        for bad in ('"SINC","SINC"', 'SINC', '"SINC";OUTP ON'):
            with self.assertRaises(GeneratorProtocolError):catalog_names(bad)
        self.assertEqual(dac_codes(SHAPE),(-2047,512,2047,0,-1535))
        payload=(-2047,2047)
        header,data=binary_parts(payload,"NORM")
        self.assertEqual(header,b"DATA:DAC VOLATILE, #14")
        self.assertEqual(data,struct.pack(">2h",*payload))
        self.assertEqual(binary_parts(payload,"SWAP")[1],struct.pack("<2h",*payload))
        header,data=binary_parts((-2047,2047)*(MAX_POINTS//2),"NORM")
        self.assertTrue(header.endswith(b"#6131072"))
        self.assertEqual(len(data),131072)

    def test_read_only_and_reject_mutation(self):
        t=ArbFake()
        d=Agilent33250AArbDriver(t)
        d.connect()
        self.assertEqual(d.catalog().nonvolatile,("PREVIOUS",))
        self.assertEqual(d.attributes("SINC").peak_to_peak,.6087)
        self.assertIsNone(d.selected())
        for f in (lambda:d.upload(SHAPE),lambda:d.select("SINC"),lambda:d.set_output(True),lambda:d.copy_new("NEW")):
            with self.assertRaises(GeneratorControlError):f()
        self.assertEqual(t.writes,[])

    def driver(self):
        t=ArbFake()
        d=Agilent33250AArbDriver(t,allow_control=True)
        d.connect()
        return d,t

    def test_all_builtins_upload_and_copy(self):
        d,t=self.driver()
        for name in BUILTINS.values():
            state=d.select(name)
            self.assertEqual(state.name,name)
            self.assertFalse(state.output_enabled)
        attrs=d.upload(SHAPE)
        self.assertEqual(attrs.points,16384)
        self.assertIn(("upload",(dac_codes(SHAPE),False,"NORM")),t.calls)
        self.assertEqual(d.select("VOLATILE").attributes,attrs)
        self.assertEqual(d.copy_new("mine").points,attrs.points)
        self.assertEqual(d.select("MINE").name,"MINE")
        self.assertEqual(t.nv["PREVIOUS"],(16384,.7,.1))
        self.assertEqual(d.catalog().free,2)
        self.assertEqual(d.apply(TEST_BASE).settings, TEST_BASE)
        self.assertNotIn("OUTP ON",t.writes)
        self.assertFalse(any(x.startswith(("DATA:DEL","*SAV","*RCL","*RST")) for x in t.writes))

    def test_existing_memory_requires_permission_and_no_overwrite(self):
        d,t=self.driver()
        t.volatile=(16384,1.,0.)
        for f in (lambda:d.upload(SHAPE),lambda:d.copy_new("previous"),
                  lambda:d.copy_new("SINC"),lambda:d.select("ABSENT")):
            with self.assertRaises(GeneratorControlError):f()
        self.assertEqual(t.writes,[])
        t.values["FORM:BORD?"]="SWAP"
        d.upload(SHAPE,binary=True,replace_volatile=True)
        self.assertIn(("upload",(dac_codes(SHAPE),True,"SWAP")),t.calls)
        d,t=self.driver()
        t.values["OUTP?"]="1"
        with self.assertRaises(GeneratorControlError):d.upload(SHAPE,replace_volatile=True)
        self.assertEqual(t.writes,[])

    def test_transfer_error_and_metadata_mismatch(self):
        for fail in ("upload_failure","bad_points"):
            d,t=self.driver()
            setattr(t,fail,True)
            with self.assertRaises(GeneratorControlError):
                d.upload(SHAPE)
            self.assertTrue(d.control_blocked)
            self.assertNotIn("OUTP ON",t.writes)
            self.assertNotIn("FUNC USER",t.writes)
            if fail=="upload_failure":
                self.assertFalse(t.is_connected)
                self.assertNotIn("OUTP OFF",t.writes)
            else:
                self.assertIn("OUTP OFF",t.writes)
        d,t=self.driver()
        t.bad_select=True
        with self.assertRaises(GeneratorControlError):d.select("SINC")
        self.assertTrue(d.control_blocked)


class SerialFake:
    def __init__(self,**kwargs):
        self.is_open=False
        self.port=None
        self.out_waiting=0
        self.writes=[]
        self.reply=bytearray(b"123\r\n")
        self.fail_at=None

    def open(self):self.is_open=True
    def close(self):self.is_open=False
    def reset_input_buffer(self):pass
    def write(self,b):
        self.writes.append(b)
        return len(b)-1 if len(self.writes)==self.fail_at else len(b)
    def read(self,n):
        payload=bytes(self.reply[:n])
        del self.reply[:n]
        return payload


class TransportTests(unittest.TestCase):
    def transport(self, settings=None):
        t=ArbBenchTransport(settings or GeneratorSerialSettings("COM9", handshake="DTR/DSR"),serial_factory=SerialFake)
        t.connect()
        self.addCleanup(t.close)
        return t,t._serial

    def test_binary_and_ascii_exact_framing(self):
        t,ser=self.transport()
        with patch("src.power_supply_control.drivers.agilent_33250a_arb.sleep") as wait:
            t.write_arb((-2047,0,2047),binary=True,order="SWAP")
        self.assertEqual(ser.writes,[b"DATA:DAC VOLATILE, #16",struct.pack("<3h",-2047,0,2047),b"\n"])
        wait.assert_called_once_with(.010)
        ser.writes.clear()
        t.write_arb((-2047,0,2047))
        self.assertEqual(b"".join(ser.writes),b"DATA:DAC VOLATILE, -2047,0,2047\n")
        self.assertEqual(t.query("DATA:ATTR:POIN? VOLATILE"),"123")
        self.assertEqual(t._response_timeout("*OPC?"),60)
        self.assertEqual(t._response_timeout("FUNC?"),3)

    def test_delete_uses_bounded_long_opc_only(self):
        t=ArbProductionTransport(GeneratorSerialSettings("COM9"),serial_factory=SerialFake)
        t.connect()
        self.addCleanup(t.close)
        self.assertEqual(t._response_timeout("*OPC?"),3)
        t.write("DATA:DEL OTHER2")
        self.assertEqual(t._serial.writes,[b"DATA:DEL OTHER2\n"])
        self.assertEqual(t._response_timeout("*OPC?"),60)
        self.assertEqual(t._response_timeout("FUNC?"),3)
        t._serial.reply=bytearray(b"1\r\n")
        self.assertEqual(t.query("*OPC?"),"1")
        self.assertEqual(t._response_timeout("*OPC?"),3)

    def test_refused_protocol_and_partial_write(self):
        t,ser=self.transport(GeneratorSerialSettings("COM9",handshake="XON/XOFF"))
        with self.assertRaises(ValueError):t.write_arb((-2047,2047),binary=True)
        self.assertEqual(ser.writes,[])
        t,ser=self.transport()
        for cmd in ("DATA:ATTR:POIN? X;OUTP ON","DATA:ATTR:POIN? X Y","VOLT? VOLATILE"):
            with self.assertRaises(ValueError):t.query(cmd)
        self.assertEqual(ser.writes,[])
        psu=SerialTransport(SerialSettings("COM8"),serial_factory=SerialFake)
        psu.connect()
        self.addCleanup(psu.close)
        with self.assertRaises(ValueError):psu.query("DATA:ATTR:POIN? VOLATILE")
        ser.fail_at=2
        with self.assertRaises(TransportError):t.write_arb((-2047,2047),binary=True)
        self.assertFalse(t.is_connected)
        self.assertEqual(len(ser.writes),2)


class CompactLayoutTests(unittest.TestCase):
    def test_arb_actions_inline_and_other_layouts_preserved(self):
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import QPoint
        from src.power_supply_control.gui.generator_demo import GeneratorDemoWindow
        from src.power_supply_control.gui.theme import apply_theme
        from src.power_supply_control.generator import Waveform
        app=QApplication.instance() or QApplication([])
        apply_theme(app,"light")
        w=GeneratorDemoWindow()
        self.addCleanup(w.deleteLater)
        self.addCleanup(w.close)
        w.show()
        p=w.panel
        for width in (840,980,1050):
            w.resize(width,700)
            p.shape.setCurrentIndex(p.shape.findData(Waveform.ARBITRARY.value))
            p.arb_kind.setCurrentIndex(p.arb_kind.findData(ArbKind.CUSTOM.value))
            app.processEvents()
            self.assertEqual(p.arb_box.layout().indexOf(p.actions),2)
            self.assertTrue(p.actions.isVisible())
            self.assertTrue(p.arb_edit.isVisible())
            # Buttons and dropdown centers share a single horizontal row.
            center=lambda item: item.mapTo(p,QPoint(0,item.height()//2)).y()
            self.assertLessEqual(abs(center(p.arb_kind)-center(p.set_button)),2)
            self.assertEqual(w.scroll.horizontalScrollBar().maximum(),0)
            p.shape.setCurrentIndex(p.shape.findData(Waveform.PULSE.value))
            app.processEvents()
            self.assertEqual(p.field_grid.getItemPosition(p.field_grid.indexOf(p.actions)),(3,0,1,3))


class BenchScriptTests(unittest.TestCase):
    def test_cli_readonly_and_test_guards(self):
        # Import exactly the module the standalone Windows command launches.
        from examples import agilent_33250a_arb_check as script
        from types import SimpleNamespace
        from unittest.mock import Mock
        args = SimpleNamespace(port="COM25",baud=115200,framing="8N1",
                handshake="DTR/DSR",timeout=3.,settle_ms=800,scpi_delay_ms=100,
                test=False,builtin_test=False,select=None,binary=False,csv=None,copy_name=None)
        t=ArbFake()
        self.assertTrue(script.run(args,confirm=Mock(return_value="YES"),transport_factory=lambda _:t))
        self.assertEqual(t.writes,["SYST:LOC"])
        self.assertNotIn(("query","SYST:ERR?"),t.calls)
        args.test=True
        t=ArbFake()
        t.volatile=(16384,1.,0.)
        self.assertFalse(script.run(args,confirm=Mock(side_effect=["YES","WRITE"]),transport_factory=lambda _:t))
        self.assertEqual(t.writes,["SYST:LOC"])
        t=ArbFake()
        self.assertTrue(script.run(args,confirm=Mock(side_effect=["YES","WRITE"]),transport_factory=lambda _:t))
        self.assertEqual(set(t.nv),{"PREVIOUS"})
        self.assertIsNotNone(t.volatile)
        self.assertEqual(t.values["OUTP?"],"0")
        self.assertEqual(t.values["FUNC?"],"SIN")
        self.assertNotIn("OUTP ON",t.writes)
