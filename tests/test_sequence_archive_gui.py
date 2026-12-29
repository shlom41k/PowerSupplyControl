"""Qt regression for multi-source offline graphs; no physical instruments."""
import os
from types import SimpleNamespace
import unittest
from tempfile import TemporaryDirectory
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from PySide6.QtTest import QTest
    from src.power_supply_control.gui.plot import ArchiveDialog
    from src.power_supply_control.gui.theme import apply_theme
    from src.power_supply_control.recording import Recording
    from src.power_supply_control.sequencing.run_recording import SequenceRunRecording, SequenceAnnotation
    from src.power_supply_control.offline_analysis import UserMarker
except ImportError:
    QApplication=None


@unittest.skipIf(QApplication is None,"Install Qt and PyQtGraph")
class SequenceArchiveGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app=QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def build(self, run_id, offset=0):
        a,b=(SimpleNamespace(session_id=k, settings=SimpleNamespace(port=k),
                            channel_views=(), recording=Recording(),
                            snapshot=SimpleNamespace(identity=SimpleNamespace(model="Demo")))
             for k in ("COM35","COM37"))
        start=1760000000+offset
        run=SequenceRunRecording(run_id,(a,b),str)
        run.start(start)
        for i in range(10):
            a.recording.append(start+i*.5, i, .25)
            b.recording.append(start+i*.5+.1, 2*i, .5)
        run.mark(start+.2,"COM35","ON","First output")
        run.mark(start+.3,"COM37","ON","Second output")
        run.mark(start+4.5,"COM35","OFF","First output")
        run.mark(start+4.5,"COM37","OFF","Second output")
        run.finish(start+5,"COMPLETED")
        return run.archive("Power Sequencing")

    def test_group_overlay_cursors_markers_and_switching(self):
        apply_theme(self.app,"dark")
        a,b=self.build("one"),self.build("two",10)
        dialog=ArchiveDialog()
        try:
            dialog.resize(1100,750)
            dialog.set_entries([], [a,b])
            dialog.show()
            QTest.qWait(50)
            self.assertIs(dialog.sequence_panel.recording,b)
            dialog.selector.setCurrentIndex(1)
            panel=dialog.sequence_panel
            self.assertIs(panel.recording,a)
            panel.reset_view()
            self.assertEqual(panel.sources.count(),2)
            self.assertEqual(len(panel._curves),12)
            first,second=a.series
            panel.analysis_source.setCurrentIndex(0)
            panel.cursor_check.setChecked(True)
            panel.cursor_b_check.setChecked(True)
            panel._line_moved("voltage","A",a.started_at+.51)
            panel._line_moved("current","B",a.started_at+3.49)
            self.assertAlmostEqual(panel._cursor_points["A"].voltage,1)
            self.assertAlmostEqual(panel._cursor_points["B"].voltage,7)
            self.assertIn("ΔU +6 V",panel.cursor_readout.text())
            marker=SequenceAnnotation(first.key,UserMarker(panel._cursor_points["A"],"voltage","SSD ON"))
            panel.user_markers.append(marker)
            panel._draw_user_markers()
            self.assertEqual(len(panel._user_items),2)
            panel.sources.item(0).setCheckState(Qt.CheckState.Unchecked)
            self.assertFalse(panel._curves[False,first.key,"voltage"][1].isVisible())
            self.assertTrue(panel._curves[False,second.key,"voltage"][1].isVisible())
            self.assertEqual(panel._user_items,[])
            panel.sources.item(0).setCheckState(Qt.CheckState.Checked)
            self.assertEqual(len(panel._user_items),2)
            dialog.display_mode.setCurrentIndex(1)
            self.assertTrue(panel.combined_plot.isVisible())
            self.assertFalse(panel.plots["voltage"].isVisible())
            self.assertTrue(panel._curves[True,first.key,"voltage"][1].isVisible())
            apply_theme(self.app,"light")
            dialog.apply_theme()
            with TemporaryDirectory() as directory:
                path=Path(directory)/"common.png"
                panel.save_png(path)
                self.assertGreater(path.stat().st_size,0)
            dialog.selector.setCurrentIndex(0)
            self.assertIs(panel.recording,b)
            self.assertEqual(panel.user_markers,[])
            dialog.selector.setCurrentIndex(1)
            self.assertEqual(panel.user_markers,[marker])
            self.assertTrue(panel.save_csv_button.isEnabled())
        finally:
            dialog.dispose()
            dialog.close()
            dialog.deleteLater()
            QTest.qWait(30)

    def test_group_csv_roundtrip_and_independent_annotations(self):
        from src.power_supply_control.sequence_csv import load_sequence_csv
        from dataclasses import replace
        a = self.build("csv-run")
        dialog = ArchiveDialog()
        try:
            dialog.set_entries([], [a])
            dialog.show()
            panel = dialog.sequence_panel
            first = a.series[0]
            panel.analysis_source.setCurrentIndex(0)
            panel.cursor_check.setChecked(True)
            panel._line_moved("voltage", "A", a.started_at + .51)
            marker = SequenceAnnotation(first.key, UserMarker(
                panel._cursor_points["A"], "voltage", "Включение SSD"))
            panel.user_markers.append(marker)
            panel.sources.item(1).setCheckState(Qt.CheckState.Unchecked)
            with TemporaryDirectory() as directory:
                path = Path(directory) / "sequence.csv"
                panel.save_csv(path)
                original = path.read_bytes()
                dialog.open_file(path)
                for _ in range(100):
                    if panel.file_recording is not None:
                        break
                    QTest.qWait(20)
                self.assertIsNotNone(panel.file_recording)
                self.assertEqual(panel.recording.count, a.count)
                self.assertEqual(len(panel.user_markers), 1)
                self.assertEqual(panel.user_markers[0].marker.caption, "Включение SSD")
                imported = panel.user_markers[0]
                panel.user_markers[0] = replace(imported, marker=replace(
                    imported.marker, caption="Включение DDR"))
                copy = Path(directory) / "edited.csv"
                panel.save_csv(copy)
                self.assertEqual(load_sequence_csv(copy).user_markers[0].marker.caption,
                                 "Включение DDR")
                self.assertEqual(path.read_bytes(), original)
                idx = next(i for i, (kind, src) in enumerate(dialog._selected_entries)
                           if kind == "sequence" and src is a)
                dialog.selector.setCurrentIndex(idx)
                self.assertEqual(panel.user_markers, [marker])
        finally:
            dialog.dispose()
            dialog.close()
            dialog.deleteLater()
            QTest.qWait(30)
