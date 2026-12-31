"""Stage 4.5: named ARB memory management; no physical instrument access."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from dataclasses import replace
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication, QMessageBox
from src.power_supply_control.arbitrary import ArbKind, ArbitraryShape
from src.power_supply_control.generator import Waveform
from src.power_supply_control.generator_session import GeneratorSession
from src.power_supply_control.gui.generator_hardware import HardwareGeneratorPanel, HardwareView
from test_generator_arb_bench import ArbFake, SHAPE


class MemoryActionsTests(unittest.TestCase):
    def setUp(self):
        self.t = ArbFake()
        self.t.nv.update({"OTHER1": (19,1.,0.), "OTHER2": (21,1.,0.), "OTHER3": (65536,1.,0.)})
        self.t.volatile = (16384,1.,0.)
        self.session = GeneratorSession(self.t.settings, transport_factory=lambda _: self.t)
        self.addCleanup(self.session.close)
        self.snap = self.ok("connect")

    def run_action(self, *args):
        return self.session.submit(*args).result(6)

    def ok(self, *args):
        snap = self.run_action(*args)
        self.assertFalse(snap.error, snap.message)
        self.assertIsNotNone(snap.state)
        return snap

    def ref(self, name):
        return self.snap.arb_inventory.attribute(name)

    def set_arb(self, name):
        shape = ArbitraryShape(ArbKind.STORED, reference=self.ref(name))
        return self.ok("apply", replace(self.snap.state.settings, waveform=Waveform.ARBITRARY, arbitrary=shape))

    def test_delete_exactly_one_and_fill_slot(self):
        old_nv, old_vol, old_mem = self.t.nv.copy(), self.t.volatile, self.t.mem.copy()
        snap = self.set_arb("VOLATILE")
        n = len(self.t.calls)
        after = self.ok("arb_delete", "OTHER2", self.ref("OTHER2"))
        self.assertEqual(after.state, snap.state)
        self.assertEqual(after.slots, snap.slots)
        self.assertEqual(after.arb_inventory.catalog.free, 1)
        self.assertEqual({k:v for k,v in old_nv.items() if k!="OTHER2"}, self.t.nv)
        self.assertEqual(self.t.volatile, old_vol)
        self.assertEqual(self.t.mem, old_mem)
        self.assertEqual([c for op,c in self.t.calls[n:] if op=="write"], ["DATA:DEL OTHER2"])
        self.assertIsNone(after.arb_inventory.attribute("OTHER2"))
        copied = self.ok("arb_copy", "NEW_ARB")
        self.assertEqual(copied.arb_inventory.catalog.free, 0)
        self.assertEqual(self.t.nv["NEW_ARB"], old_vol)

    def test_refresh_is_read_only_and_preserves_slots(self):
        self.t.nv.pop("OTHER1")
        self.t.nv["REPLACEMENT"] = (31,.8,-.1)
        before = len(self.t.calls)
        after = self.ok("arb_refresh")
        self.assertEqual(after.state, self.snap.state)
        self.assertEqual(after.slots, self.snap.slots)
        self.assertIn("REPLACEMENT",after.arb_inventory.catalog.nonvolatile)
        self.assertIsNone(after.arb_inventory.attribute("OTHER1"))
        self.assertFalse(any(op=="write" or str(c).startswith("MEM:STAT:") for op,c in self.t.calls[before:]))

    def test_reject_reserved_invalid_missing_stale_without_writes(self):
        for name, attr in (("SINC",self.ref("SINC")),("VOLATILE",self.ref("VOLATILE")),
                           ("OTHER2;OUTP ON",self.ref("OTHER2")),("OTHER2",None),
                           ("OTHER2",self.ref("OTHER1"))):
            with self.subTest(name=name):
                bad = self.run_action("arb_delete",name,attr)
                self.assertTrue(bad.error)
                self.assertIsNotNone(bad.state)
        self.t.nv["OTHER2"] = (999,1.,0.)
        bad = self.run_action("arb_delete","OTHER2",self.ref("OTHER2"))
        self.assertTrue(bad.error)
        self.assertIsNotNone(bad.state)
        self.assertEqual(bad.arb_inventory.attribute("OTHER2").points,999)
        self.t.nv.pop("OTHER1")
        bad = self.run_action("arb_delete","OTHER1",self.ref("OTHER1"))
        self.assertTrue(bad.error)
        self.assertIsNotNone(bad.state)
        self.assertEqual(self.t.writes,[])

    def test_reject_active_and_out_of_band_output_on(self):
        self.set_arb("PREVIOUS")
        n = len(self.t.writes)
        bad = self.run_action("arb_delete","PREVIOUS",self.ref("PREVIOUS"))
        self.assertTrue(bad.error)
        self.assertIsNotNone(bad.state)
        self.t.values["OUTP?"] = "1"
        bad = self.run_action("arb_delete","OTHER2",self.ref("OTHER2"))
        self.assertTrue(bad.error)
        self.assertTrue(bad.state.output_enabled)
        self.assertEqual(self.t.writes[n:],[])

    def test_failed_delete_does_not_retry(self):
        self.t.bad_delete = True
        bad = self.run_action("arb_delete","OTHER2",self.ref("OTHER2"))
        self.assertTrue(bad.error)
        self.assertIsNone(bad.state)
        self.assertIn("OTHER2",self.t.nv)
        self.assertEqual(self.t.writes.count("DATA:DEL OTHER2"),1)
        self.assertNotIn("OUTP ON",self.t.writes)

    def test_catalog_collateral_change_detected(self):
        self.t.delete_collateral = True
        bad = self.run_action("arb_delete","OTHER2",self.ref("OTHER2"))
        self.assertTrue(bad.error)
        self.assertIsNone(bad.state)
        self.assertIn("Unexpected ARB catalog",bad.message)
        self.assertEqual(self.t.writes.count("DATA:DEL OTHER2"),1)

    def test_panel_independent_selection_confirmation_and_deleted_draft(self):
        app = QApplication.instance() or QApplication([])
        snap = self.set_arb("VOLATILE")
        view = HardwareView()
        view.update(snap)
        calls = []
        panel = HardwareGeneratorPanel(view, lambda *args: calls.append(args))
        self.addCleanup(panel.deleteLater)
        self.addCleanup(panel.close)
        panel.render_arb_catalog()
        panel.load_settings(view.settings)
        panel.set_busy(False)
        panel.show()
        app.processEvents()
        self.assertEqual(panel.arb_free.text(),"0 / 4 free")
        self.assertIsNone(panel.arb_slot.currentData())
        self.assertFalse(panel.arb_delete.isEnabled())
        self.assertFalse(panel.arb_copy.isEnabled())
        self.assertEqual([panel.arb_slot.itemData(i) for i in range(1,panel.arb_slot.count())],
                         list(snap.arb_inventory.catalog.nonvolatile))
        panel.arb_slot.setCurrentIndex(panel.arb_slot.findData("OTHER2"))
        self.assertEqual(panel.arb_kind.currentData(),"stored:VOLATILE")
        self.assertTrue(panel.arb_delete.isEnabled())
        with patch.object(QMessageBox,"question",return_value=QMessageBox.StandardButton.No) as confirm:
            panel.arb_delete.click()
            self.assertEqual(confirm.call_args.args[-1],QMessageBox.StandardButton.No)
            self.assertIn("OTHER2",confirm.call_args.args[2])
        self.assertEqual(calls,[])
        panel.arb_kind.setCurrentIndex(panel.arb_kind.findData("stored:OTHER2"))
        with patch.object(QMessageBox,"question",return_value=QMessageBox.StandardButton.Yes):
            panel.arb_delete.click()
        self.assertEqual(calls[-1],("arb_delete","OTHER2",self.ref("OTHER2")))
        after=self.ok(*calls[-1])
        view.update(after)
        panel.render_arb_catalog()
        panel.set_busy(False)
        self.assertIsNone(panel.arb_slot.currentData())
        self.assertEqual(panel.arb_free.text(),"1 / 4 free")
        self.assertEqual(panel.arb_kind.currentData(),"stored:OTHER2")
        self.assertIn("unavailable",panel.arb_kind.currentText())
        self.assertFalse(panel.set_button.isEnabled())
        panel.load_settings(view.settings)
        self.assertTrue(panel.arb_copy.isEnabled())
        panel.arb_refresh.click()
        self.assertEqual(calls[-1],("arb_refresh",))
        panel.arb_slot.setCurrentIndex(panel.arb_slot.findData("PREVIOUS"))
        view.update(self.set_arb("PREVIOUS"))
        panel.render_arb_catalog()
        panel.load_settings(view.settings)
        self.assertFalse(panel.arb_delete.isEnabled())
        # Refresh remains available with output ON, deletion does not.
        view.update(self.ok("output",True,view.settings))
        panel.arb_slot.setCurrentIndex(panel.arb_slot.findData("OTHER1"))
        panel.update_state()
        self.assertFalse(panel.arb_delete.isEnabled())
        self.assertTrue(panel.arb_refresh.isEnabled())


if __name__ == "__main__":
    unittest.main()
