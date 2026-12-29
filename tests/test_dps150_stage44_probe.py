"""Byte-level regressions for the isolated candidate memory probe."""
from dataclasses import replace
import struct
import unittest

from examples.dps150_presets_probe import (
    PresetProbeTransport, PresetDemoSerial, ProbeError, DPS150Settings,
    FnirsiDPS150Driver, SET, field_register, setting_frame, make_plan,
    run_test, verify_write, pair, check_unchanged, write_pair,
)
from power_supply_control.transport.base import TransportTimeout


class PresetProbeTests(unittest.TestCase):
    def connect(self, cls=PresetDemoSerial):
        self.fake = cls()
        self.transport = PresetProbeTransport(DPS150Settings("DEMO", response_timeout=.05,
            open_settle_s=0, session_settle_s=0), serial_factory=lambda **kw: self.fake)
        self.driver = FnirsiDPS150Driver(self.transport, allow_control=False)
        self.addCleanup(self.driver.close)
        self.driver.connect()
        return self.driver.read_snapshot()

    def writes(self):
        return [f for f in self.fake.commands if f.command == SET]

    def run_plan(self, s, slots):
        plan = make_plan(s, slots)
        self.transport.armed = True
        return run_test(self.driver, self.transport, s, plan, lambda _: None,
                        settle=0, window=.01, sleep_fn=lambda _: None)

    def test_read_all_six_and_no_settings_written(self):
        s = self.connect()
        self.assertEqual(len(s.presets), 6)
        self.assertEqual([p.number for p in s.presets], list(range(1,7)))
        before = self.transport.query_count
        self.driver.read_presets()
        self.assertEqual(self.transport.query_count-before, 1)
        self.assertEqual(self.writes(), [])

    def test_frames(self):
        self.assertEqual([field_register(n,f) for n in range(1,7) for f in ("voltage","current")],
                         list(range(0xc5,0xd1)))
        self.assertEqual(setting_frame(1,"voltage",1.), b"\xf1\xb1\xc5\x04"+struct.pack("<f",1.)+b"\x88")
        self.assertEqual(setting_frame(6,"current",.05)[2], 0xd0)
        self.assertEqual(setting_frame(0,"voltage",2.)[2], 0xc1)
        for args in ((7,"voltage",1),(-1,"voltage",1),(True,"voltage",1),(1,"output",1),
                     (1,"current",5.1),(1,"voltage",31),(1,"current",float("nan")),
                     (1,"current",True),(1,"voltage",-1)):
            with self.subTest(args=args), self.assertRaises(ProbeError):
                setting_frame(*args)

    def test_unarmed_and_production_write_denied(self):
        self.connect()
        with self.assertRaises(ProbeError):
            self.transport.write_probe_value(6,"voltage",2)
        with self.assertRaises(ProbeError):
            self.transport.write_setting(0xdb,True)
        self.assertEqual(self.writes(), [])

    def test_all_six_save_recall_restore(self):
        s = self.connect()
        final = self.run_plan(s, range(1,7))
        check_unchanged(s, final)
        self.assertEqual(final.presets,s.presets)
        self.assertEqual(pair(final,0), pair(s,0))
        regs = [f.register for f in self.writes()]
        for reg in range(0xc5,0xd1):
            self.assertEqual(regs.count(reg),2)
        self.assertEqual(regs.count(0xc1),12)
        self.assertEqual(regs.count(0xc2),12)
        self.assertEqual(len(regs),48)
        self.assertFalse(self.fake.output)

    def test_only_selected_slot_written(self):
        s = self.connect()
        final = self.run_plan(s, [6])
        self.assertEqual(final.presets,s.presets)
        self.assertEqual(len(self.writes()),8)
        self.assertEqual({f.register for f in self.writes()},{0xc1,0xc2,0xcf,0xd0})

    def test_preflight_rejects_faults_and_unsafe_restore(self):
        s = self.connect()
        for bad in (replace(s,output_enabled=True),replace(s,protection_code=2),
                    replace(s,measured_v=.5), replace(s,mode_raw=9),
                    replace(s,limit_v=10), replace(s,otp_c=20)):
            with self.assertRaises(ProbeError):
                make_plan(bad,range(1,7))
        for slots in ([],[0],[7],[1,1]):
            with self.assertRaises(ProbeError):
                make_plan(s,slots)
        self.assertEqual(self.writes(),[])

    def test_ignored_write_not_repeated(self):
        s = self.connect()
        self.fake.ignore_writes=True
        self.transport.armed=True
        with self.assertRaisesRegex(ProbeError,"not confirmed"):
            verify_write(self.driver,self.transport,s,6,"voltage",1.,lambda _:None,
                         settle=0,window=.01,sleep_fn=lambda _:None)
        self.assertEqual(len(self.writes()),1)
        self.assertEqual(self.driver.last_snapshot.presets,s.presets)

    def test_unrelated_preset_change_aborts(self):
        class SideEffect(PresetDemoSerial):
            def write(self,data):
                n=super().write(data)
                if data[:2]==b"\xf1\xb1" and data[2] in (0xcf,0xd0):
                    self.presets[0]=(4.,.3)
                return n
        s=self.connect(SideEffect)
        with self.assertRaisesRegex(ProbeError,"M1"):
            self.run_plan(s,[6])
        self.assertEqual(len(self.writes()),1)

    def test_save_changes_working_aborts(self):
        class SideEffect(PresetDemoSerial):
            def write(self,data):
                n=super().write(data)
                if data[:2]==b"\xf1\xb1" and data[2] in (0xcf,0xd0):
                    self.voltage=4.
                return n
        s=self.connect(SideEffect)
        with self.assertRaisesRegex(ProbeError,"working"):
            self.run_plan(s,[6])
        self.assertEqual(len(self.writes()),1)

    def test_recall_changes_memory_aborts(self):
        class SideEffect(PresetDemoSerial):
            def write(self,data):
                n=super().write(data)
                if data[:2]==b"\xf1\xb1" and data[2] in (0xc1,0xc2):
                    self.presets[0]=(4.,.3)
                return n
        s=self.connect(SideEffect)
        with self.assertRaisesRegex(ProbeError,"M1"):
            self.run_plan(s,[6])
        self.assertEqual(len(self.writes()),3)

    def test_lost_reply_no_retry_or_restore(self):
        class LostReply(PresetDemoSerial):
            def write(self,data):
                n=super().write(data)
                if data[:2]==b"\xf1\xb1" and data[2] in (0xcf,0xd0):
                    self.drop_next_reply=True
                return n
        s=self.connect(LostReply)
        with self.assertRaises(TransportTimeout):
            self.run_plan(s,[6])
        self.assertEqual(len(self.writes()),1)
        self.assertTrue(self.transport.poisoned)

    def test_stale_preflight_no_write(self):
        s=self.connect()
        self.fake.presets[5]=(8.,.2)
        self.transport.armed=True
        with self.assertRaisesRegex(ProbeError,"M6"):
            verify_write(self.driver,self.transport,s,6,"voltage",1.,lambda _:None)
        self.assertEqual(self.writes(),[])

    def test_unexpected_on_after_write_stops(self):
        class OnAfter(PresetDemoSerial):
            def write(self,data):
                n=super().write(data)
                if data[:2]==b"\xf1\xb1" and data[2] in (0xcf,0xd0):
                    self.output=True
                return n
        s=self.connect(OnAfter)
        with self.assertRaisesRegex(ProbeError,"OUTPUT OFF"):
            self.run_plan(s,[6])
        self.assertEqual(len(self.writes()),1)


if __name__=="__main__":
    unittest.main()
