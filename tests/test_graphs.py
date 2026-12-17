"""Graph UI regression checks, real PyQtGraph widgets on the Qt offscreen platform."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from pathlib import Path
from tempfile import TemporaryDirectory
import csv
import unittest

try:
    import numpy as np
    import pyqtgraph  # noqa: F401
    from PySide6.QtCore import QDateTime
    from PySide6.QtGui import QImage
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from src.power_supply_control.gui.plot import GraphPanel, connectivity, envelope_indices
    from src.power_supply_control.gui.theme import apply_theme
    from src.power_supply_control.recording import Recording
except ImportError:
    QApplication = None


@unittest.skipIf(QApplication is None, "Install PySide6 and PyQtGraph from requirements.txt")
class GraphTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)
        apply_theme(cls.app)

    def setUp(self):
        class Session:
            def __init__(self):
                self.recording = Recording()
            def start_recording(self):
                self.recording.start()
            def stop_recording(self):
                self.recording.stop()
            def clear_recording(self):
                self.recording.clear()

        self.session = Session()
        self.messages = []
        self.panel = GraphPanel(notify=lambda *m: self.messages.append(m))
        self.panel.resize(900, 550)
        self.panel.show()
        self.panel.bind(self.session, model="E3645A", port="COM35")
        QTest.qWait(30)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.panel.dispose()
        self.panel.close()
        self.panel.deleteLater()
        QTest.qWait(20)

    def populate(self):
        self.panel.start()
        for i in range(61):
            self.session.recording.append(1760000000+i, float(i), .5)
        self.panel.refresh()
        self.panel.stop()
        QTest.qWait(30)

    def assert_shared_x(self):
        expected = self.panel.plots["voltage"].getViewBox().viewRange()[0]
        for plot in self.panel.plots.values():
            np.testing.assert_allclose(plot.getViewBox().viewRange()[0], expected, rtol=0, atol=1e-5)

    def test_three_visible_graphs_last_graph_cannot_be_hidden_and_sync(self):
        p = self.panel
        self.populate()
        self.assertEqual(len(p.plots), 3)
        self.assertTrue(all(x.isVisible() for x in p.plots.values()))
        self.assert_shared_x()
        p.plots["current"].getViewBox().setXRange(1760000010, 1760000030, padding=0)
        QTest.qWait(60)
        self.assert_shared_x()
        self.assertEqual(tuple(p._view), (1760000010,1760000030))
        p.visibility["current"].setChecked(False)
        p.visibility["power"].setChecked(False)
        p.visibility["voltage"].setChecked(False)
        self.assertTrue(p.visibility["voltage"].isChecked())
        self.assertFalse(p.plots["current"].isVisible())
        self.assertFalse(p.plots["power"].isVisible())
        p.visibility["power"].setChecked(True)
        self.assert_shared_x()

    def test_filters_cursor_zoom_and_run_stop(self):
        p = self.panel
        self.populate()
        self.assertEqual(len(p.filtered), 61)
        p.mode.setCurrentIndex(p.mode.findData("last"))
        p.interval.setCurrentIndex(p.interval.findData(10))
        self.assertEqual(len(p.filtered), 11)
        self.assertEqual(p._view, (1760000050.,1760000060.))
        p.mode.setCurrentIndex(p.mode.findData("range"))
        p.time_from.setDateTime(QDateTime.fromSecsSinceEpoch(1760000020))
        p.time_to.setDateTime(QDateTime.fromSecsSinceEpoch(1760000025))
        p._apply_time_range()
        self.assertEqual(len(p.filtered), 6)
        self.assertEqual(p._view, (1760000020.,1760000025.))
        p.cursor_check.setChecked(True)
        p.cursors["current"].setValue(1760000023.4)
        self.assertTrue(p.cursor_info.isVisible())
        for line in p.cursors.values():
            self.assertAlmostEqual(line.value(), 1760000023.0, places=5)
        self.assertIn("23.000 V",p.cursor_info.text())
        self.assertIn("11.500 W",p.cursor_info.text())
        p.start()
        self.assertFalse(p.cursor_check.isChecked())
        self.assertFalse(p.cursor_check.isEnabled())
        self.assertFalse(p.save_png_button.isEnabled())
        self.assertFalse(p.save_csv_button.isEnabled())
        self.assertEqual(p.plots["voltage"].getViewBox().state["mouseEnabled"], [False, False])
        self.session.recording.append(1760000080, 10, 2)
        p.refresh()
        p.stop()
        self.assertEqual(len(p.rows), 62)
        self.assertTrue(p.cursor_check.isEnabled())
        self.assertTrue(p.save_png_button.isEnabled())
        self.assertTrue(p.save_csv_button.isEnabled())
        self.assertEqual(p.rows[-1, 4], 2)
        p.clear()
        self.assertEqual(len(p.rows), 0)
        self.assertFalse(p.save_png_button.isEnabled())

    def test_invalid_and_empty_time_range(self):
        p = self.panel
        self.populate()
        p.mode.setCurrentIndex(p.mode.findData("range"))
        good = p._custom_bounds
        p.time_from.setDateTime(QDateTime.fromSecsSinceEpoch(1760000030))
        p.time_to.setDateTime(QDateTime.fromSecsSinceEpoch(1760000020))
        p._apply_time_range()
        self.assertEqual(p._custom_bounds, good)
        self.assertTrue(self.messages[-1][1])
        p.time_from.setDateTime(QDateTime.fromSecsSinceEpoch(1760000100))
        p.time_to.setDateTime(QDateTime.fromSecsSinceEpoch(1760000120))
        p._apply_time_range()
        self.assertEqual(len(p.filtered), 0)
        self.assertFalse(p.cursor_check.isEnabled())
        self.assertFalse(p.save_png_button.isEnabled())
        self.assertTrue(p.save_csv_button.isEnabled())

    def test_png_and_csv_export_full_data_despite_filter_and_visibility(self):
        p = self.panel
        self.populate()
        p.mode.setCurrentIndex(p.mode.findData("last"))
        p.interval.setCurrentIndex(p.interval.findData(10))
        p.visibility["current"].setChecked(False)
        p.visibility["power"].setChecked(False)
        QTest.qWait(40)
        with TemporaryDirectory() as tmp:
            png = Path(tmp)/"graph.png"
            csv_path = Path(tmp)/"measurements.csv"
            p.save_png(png)
            img = QImage(str(png))
            self.assertFalse(img.isNull())
            self.assertGreater(img.width(), 300)
            p.save_csv(csv_path)
            with csv_path.open(encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f, delimiter=";"))
            self.assertEqual(len(rows), 61)
            self.assertEqual(float(rows[-1]["power_w"]), 30.)

    def test_envelope_preserves_peaks_real_timestamps_and_segment_breaks(self):
        rows = np.zeros((30000, 5))
        rows[:,0] = np.arange(len(rows))
        rows[:,4] = 1
        rows[15000:,4] = 2
        rows[12345,1] = 99.
        rows[23456,1] = -88.
        chosen = envelope_indices(rows, 1, 1000)
        self.assertIn(12345, chosen)
        self.assertIn(23456, chosen)
        self.assertIn(14999, chosen)
        self.assertIn(15000, chosen)
        self.assertLess(len(chosen), 1100)
        selected = rows[chosen]
        joins = connectivity(selected)
        self.assertFalse(joins[np.where(chosen == 14999)[0][0]])
