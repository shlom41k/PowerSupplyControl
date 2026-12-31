"""Graph UI regression checks, real PyQtGraph widgets on the Qt offscreen platform."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from pathlib import Path
from tempfile import TemporaryDirectory
import csv
import unittest
from unittest.mock import patch

try:
    import numpy as np
    import pyqtgraph  # noqa: F401
    from PySide6.QtCore import QDateTime, Qt, QPointF, QPoint
    from PySide6.QtGui import QImage, QWheelEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QFileDialog
    from src.power_supply_control.gui.plot import ArchiveDialog, GraphPanel, connectivity, envelope_indices
    from src.power_supply_control.gui.theme import apply_theme
    from src.power_supply_control.recording import Recording, export_csv
    from src.power_supply_control.offline_analysis import UserMarker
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
        self.assertEqual(self.panel.mode.currentData(), "last")
        self.assertEqual(self.panel.interval.currentData(), 60)
        self.assertEqual([k for k, cb in self.panel.visibility.items() if cb.isChecked()], ["power"])
        self.assertFalse(self.panel.cursor_check.isChecked())
        self.panel.mode.setCurrentIndex(self.panel.mode.findData("all"))
        for check in self.panel.visibility.values():
            check.setChecked(True)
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

    def assert_controls_fit(self, panel, controls):
        for widget in controls:
            self.assertTrue(widget.isVisible(), str(widget))
            left = widget.mapTo(panel, widget.rect().topLeft()).x()
            right = widget.mapTo(panel, widget.rect().topRight()).x()
            self.assertGreaterEqual(left, 0)
            self.assertLess(right, panel.width())

    def assert_same_row(self, panel, controls):
        self.assert_controls_fit(panel, controls)
        centers = [w.mapTo(panel, w.rect().center()).y() for w in controls]
        self.assertLessEqual(max(centers)-min(centers), 1)

    def filter_controls(self, panel):
        return [panel.mode, panel.interval, panel.reset_view_button,
                panel.save_png_button, panel.save_csv_button]

    def test_main_graph_two_row_toolbar_and_narrow_reflow(self):
        p = self.panel
        self.populate()
        p.mode.setCurrentIndex(p.mode.findData("last"))
        head = [p.graph_toggle, p.run_button, p.stop_button, p.clear_button,
                p.save_csv_button, p.save_png_button, p.capture_status]
        options = [*p.visibility.values(), p.cursor_check, p.events_check,
                   p.mode, p.interval, p.reset_view_button]
        def verify_two_rows():
            self.assert_same_row(p, head)
            self.assert_same_row(p, options)
            self.assertTrue(all(a.mapTo(p, a.rect().center()).x() < b.mapTo(p, b.rect().center()).x()
                                for a,b in zip(head, head[1:])))
            self.assertLess(head[-1].mapTo(p, head[-1].rect().center()).y(),
                            options[0].mapTo(p, options[0].rect().center()).y())
        p.resize(1000, 550)
        QTest.qWait(40)
        verify_two_rows()
        p.resize(720, 550)
        QTest.qWait(40)
        verify_two_rows()
        # Very narrow windows can wrap complete groups, but no button is clipped.
        p.resize(550, 550)
        QTest.qWait(40)
        self.assert_controls_fit(p, head+options)
        p.resize(350, 650)
        QTest.qWait(40)
        self.assert_controls_fit(p, head+options)
        self.assert_same_row(p, [p.save_csv_button, p.save_png_button])
        self.assert_same_row(p, [p.mode, p.interval, p.reset_view_button])
        self.assertEqual(p.mode.currentData(), "last")
        p.resize(720, 550)
        QTest.qWait(40)
        verify_two_rows()
        p.set_collapsed(True)
        self.assertTrue(p.run_button.isVisible())
        self.assertFalse(p.save_csv_button.isVisible())
        self.assertFalse(p.save_png_button.isVisible())
        p.set_collapsed(False)
        QTest.qWait(40)
        verify_two_rows()

    def test_collapsed_capture_preserves_all_samples_and_controls(self):
        p = self.panel
        p.start()
        self.session.recording.append(1760000000, 1., .2)
        p.refresh()
        p.set_collapsed(True)
        self.assertFalse(p.plot_area.isVisible())
        self.assertTrue(p.run_button.isVisible())
        self.assertTrue(p.stop_button.isEnabled())
        self.assertTrue(p.clear_button.isVisible())
        self.session.recording.append(1760000001, 2., .3)
        original = self.session.recording.snapshot
        self.session.recording.snapshot = lambda **kw: self.fail("Hidden graphs copied recording")
        try:
            p.refresh()
            self.assertIn("2 points", p.capture_status.text())
            self.assertEqual(len(p.rows), 1)
            p.stop()
            self.assertTrue(p.run_button.isEnabled())
        finally:
            self.session.recording.snapshot = original
        p.set_collapsed(False)
        self.assertEqual(len(p.rows), 2)
        self.assertTrue(p.plot_area.isVisible())
        self.assertTrue(p.save_csv_button.isEnabled())
        p.set_collapsed(True)
        p.clear()
        self.assertIn("0 points", p.capture_status.text())
        p.set_collapsed(False)
        self.assertEqual(len(p.rows), 0)

    def test_archive_single_row_and_maximizable_window(self):
        self.populate()
        d = ArchiveDialog()
        try:
            self.assertTrue(d.windowFlags() & Qt.WindowType.WindowMaximizeButtonHint)
            self.assertTrue(d.isSizeGripEnabled())
            self.assertFalse(d.isModal())
            d.set_entries([(self.session, "E3645A", "COM35")])
            d.resize(1200, 650)
            d.show()
            p = d.panel
            p.mode.setCurrentIndex(p.mode.findData("last"))
            QTest.qWait(50)
            controls = [p.clear_button, *p.visibility.values(), *self.filter_controls(p)]
            analysis = [p.cursor_check, p.cursor_b_check, p.add_marker_button, p.manage_markers_button]
            self.assert_same_row(p, controls)
            self.assert_same_row(p, analysis)
            old_height = p.plot_area.height()
            d.resize(1400, 850)
            QTest.qWait(50)
            self.assertGreater(p.plot_area.height(), old_height)
            self.assert_same_row(p, controls)
            d.resize(640, 600)
            QTest.qWait(50)
            self.assert_controls_fit(p, controls)
            self.assert_same_row(p, analysis)
            self.assert_same_row(p, self.filter_controls(p))
            self.assertLess(p.clear_button.mapTo(p, p.clear_button.rect().center()).y(),
                            p.mode.mapTo(p, p.mode.rect().center()).y())
            d.showMaximized()
            QTest.qWait(40)
            self.assertTrue(d.isMaximized())
            d.showNormal()
            d.resize(1200, 650)
            QTest.qWait(50)
            self.assert_same_row(p, controls)
            self.assertEqual(p.session, self.session)
            self.assertTrue(p.save_csv_button.isEnabled())
            self.assertFalse(p.run_button.isEnabled())
        finally:
            d.panel.dispose()
            d.close()
            d.deleteLater()
            QTest.qWait(20)

    def test_offline_dual_cursors_and_independent_marker_lifecycle(self):
        self.populate()
        d = ArchiveDialog()
        self.assertFalse(hasattr(self.panel, "cursor_b_check"))
        self.assertFalse(hasattr(self.panel, "add_marker_button"))
        try:
            d.set_entries([(self.session, "E3645A", "COM35")])
            d.resize(1100, 750)
            d.show()
            QTest.qWait(50)
            p = d.panel
            p.cursor_check.setChecked(True)
            p.cursor_b_check.setChecked(True)
            p._set_cursor(1760000020.1)
            p.cursors_b["current"].setValue(1760000028.4)
            for line in p.cursors.values():
                self.assertAlmostEqual(line.value(), 1760000020)
            for line in p.cursors_b.values():
                self.assertAlmostEqual(line.value(), 1760000028)
            self.assertIn("Δt +8.000 s", p.cursor_info.text())
            self.assertIn("ΔU +8 V", p.cursor_info.text())
            self.assertIn("ΔI +0 A", p.cursor_info.text())
            self.assertIn("ΔP +4 W", p.cursor_info.text())
            self.assertAlmostEqual(p.crosshairs_b["power"][0].value(), 14.)

            # Place a labelled CURRENT marker using the real click path.
            saved = self.session.recording.snapshot().data
            vb = p.plots["current"].getViewBox()
            plot = p.plots["current"]
            pos = plot.mapFromScene(vb.mapViewToScene(QPointF(1760000023.1, .5)))
            def label(point, suggested, keys):
                self.assertEqual(suggested, "current")
                self.assertEqual(keys, ["current"])
                self.assertAlmostEqual(point.timestamp, 1760000023)
                return UserMarker(point, suggested, "Включение SSD")
            with patch.object(p, "_ask_new_marker", side_effect=label) as ask:
                p.add_marker_button.click()
                self.assertTrue(p.add_marker_button.isChecked())
                QTest.mouseClick(plot.viewport(), Qt.MouseButton.LeftButton, pos=pos)
                QTest.qWait(30)
                ask.assert_called_once()
            self.assertFalse(p.add_marker_button.isChecked())
            self.assertEqual(len(p.user_markers), 1)
            self.assertEqual(len(p._user_marker_items), 2)
            self.assertEqual(p.user_markers[0].caption, "Включение SSD")
            self.assertEqual(p.user_markers[0].value, .5)
            self.assertIn("1 marker", p.marker_status.text())
            # Marker placement must not move the measuring cursors.
            self.assertEqual(p._offline_points["A"].timestamp, 1760000020)
            self.assertEqual(p._offline_points["B"].timestamp, 1760000028)

            d.display_mode.setCurrentIndex(1)
            QTest.qWait(40)
            self.assertAlmostEqual(p.combined_plot.cursor.value(), 1760000020)
            self.assertAlmostEqual(p.combined_plot.cursor_b.value(), 1760000028)
            self.assertAlmostEqual(p.combined_plot.crosshairs_b["power"][0].value(), 14.)
            self.assertTrue(all(view is p.combined_plot.views["current"] for view, _ in p._user_marker_items))
            # A combined marker chooses by closest scene-Y, with other
            # visible channels available for a manual choice.
            cview = p.combined_plot.views["voltage"]
            y = p.combined_plot.views["power"].mapViewToScene(QPointF(1760000025, 12.5)).y()
            xpos = cview.mapViewToScene(QPointF(1760000025, 25)).x()
            with patch.object(p, "_ask_new_marker", return_value=None) as ask:
                p.add_marker_button.click()
                p._place_marker("combined", 1760000025, QPointF(xpos, y))
                ask.assert_called_once()
                self.assertEqual(set(ask.call_args.args[2]), {"voltage", "current", "power"})
            self.assertEqual(len(p.user_markers), 1)

            # A user marker is independent of the protection-events toggle.
            p.visibility["current"].setChecked(False)
            self.assertEqual(len(p._user_marker_items), 0)
            p.visibility["current"].setChecked(True)
            self.assertEqual(len(p._user_marker_items), 2)
            p.events_check.setChecked(False)
            self.assertEqual(len(p._user_marker_items), 2)
            p.mode.setCurrentIndex(p.mode.findData("last"))
            p.interval.setCurrentIndex(p.interval.findData(10))
            self.assertIn("outside view", p.cursor_info.text())
            self.assertEqual(len(p._user_marker_items), 0)
            self.assertEqual(p._offline_points["A"].timestamp, 1760000020)
            self.assertEqual(p._offline_points["B"].timestamp, 1760000028)
            p.mode.setCurrentIndex(p.mode.findData("all"))
            self.assertEqual(len(p._user_marker_items), 2)
            self.assertIn("Δt +8.000 s", p.cursor_info.text())

            p._rename_user_marker(0, "Включение DDR")
            self.assertEqual(p.user_markers[0].caption, "Включение DDR")
            p.cursor_check.setChecked(False)
            self.assertFalse(p.combined_plot.cursor.isVisible())
            self.assertTrue(p.combined_plot.cursor_b.isVisible())
            self.assertNotIn("Δt", p.cursor_info.text())
            p.cursor_check.setChecked(True)
            with TemporaryDirectory() as directory:
                png = Path(directory) / "annotated.png"
                p.save_png(png)
                self.assertFalse(QImage(str(png)).isNull())
            self.assertEqual(self.session.recording.snapshot().data, saved)
            p._delete_user_marker(0)
            self.assertEqual(p.user_markers, [])
            self.assertFalse(p.manage_markers_button.isEnabled())
            self.assertEqual(len(p._user_marker_items), 0)
            p.bind(None)
            self.assertFalse(p.cursor_check.isChecked())
            self.assertFalse(p.cursor_b_check.isChecked())
            self.assertEqual(p._offline_points, {"A": None, "B": None})
            self.assertFalse(p.add_marker_button.isEnabled())
        finally:
            d.dispose()
            d.close()
            d.deleteLater()
            QTest.qWait(20)

    def test_csv_import_user_marker_roundtrip(self):
        from src.power_supply_control.csv_recording import load_csv
        from src.power_supply_control.offline_analysis import CursorPoint
        self.populate()
        with TemporaryDirectory() as folder:
            original = Path(folder) / "original.csv"
            annotated = Path(folder) / "annotated.csv"
            edited = Path(folder) / "edited.csv"
            export_csv(self.session.recording.snapshot(), original, model="E3645A", port="COM35")
            original_bytes = original.read_bytes()
            d = ArchiveDialog()
            try:
                d.show()
                d.open_file(original)
                for _ in range(100):
                    if d.panel.file_recording is not None:
                        break
                    QTest.qWait(20)
                p = d.panel
                self.assertIsNotNone(p.file_recording)
                marker = UserMarker(CursorPoint.from_row(p.rows[12]), "voltage", "Включение DDR")
                p._add_user_marker(marker)
                p.mode.setCurrentIndex(p.mode.findData("last"))
                p.interval.setCurrentIndex(p.interval.findData(10))
                p.visibility["current"].setChecked(False)
                p.save_csv(annotated)
                self.assertEqual(load_csv(annotated).snapshot.count, 61)
                self.assertEqual(load_csv(annotated).user_markers, (marker,))
                # The CSV importer stores a resolved path; Windows TEMP may
                # use an 8.3 alias (e.g. RUNNER~1 instead of runneradmin).
                expected_path = annotated.resolve(strict=True)
                d.open_file(annotated)
                for _ in range(100):
                    if p.file_recording is not None and p.file_recording.path == expected_path:
                        break
                    QTest.qWait(20)
                self.assertEqual(p.file_recording.path, expected_path)
                self.assertEqual(p.user_markers, [marker])
                p._rename_user_marker(0, "SSD")
                p.save_csv(edited)
                self.assertEqual(load_csv(edited).user_markers[0].caption, "SSD")
                p._delete_user_marker(0)
                p.save_csv(edited)
                self.assertEqual(load_csv(edited).user_markers, ())
                self.assertEqual(original.read_bytes(), original_bytes)
            finally:
                d.dispose()
                d.close()
                d.deleteLater()
                QTest.qWait(20)

    def test_csv_import_combined_independent_y_and_png(self):
        self.populate()
        with TemporaryDirectory() as folder:
            path = Path(folder) / "sample.csv"
            png = Path(folder) / "combined.png"
            export_csv(self.session.recording.snapshot(), path, model="E3645A", port="COM35")
            original = path.read_bytes()
            d = ArchiveDialog()
            try:
                d.resize(1050, 700)
                d.show()
                with patch.object(QFileDialog, "getOpenFileName", return_value=(str(path), "")):
                    QTest.mouseClick(d.open_csv_button, Qt.MouseButton.LeftButton)
                for _ in range(100):
                    if d.panel.file_recording is not None:
                        break
                    QTest.qWait(20)
                p = d.panel
                self.assertIsNotNone(p.file_recording, d.notice.text())
                self.assertIsNone(p.session)
                self.assertEqual(len(p.rows), 61)
                self.assertFalse(p.clear_button.isEnabled())
                self.assertTrue(p.save_csv_button.isEnabled())
                self.assertTrue(p.save_png_button.isEnabled())
                d.display_mode.setCurrentIndex(1)
                QTest.qWait(80)
                self.assertTrue(p.combined_mode)
                self.assertTrue(p.combined_plot.isVisible())
                self.assertTrue(all(not plot.isVisible() for plot in p.plots.values()))
                plot = p.combined_plot
                for key, curve in plot.curves.items():
                    self.assertTrue(curve.isVisible())
                    self.assertEqual(len(curve.getData()[0]), 61)
                old = {k: v.viewRange()[1][:] for k, v in plot.views.items()}
                p.scale_buttons["current"].click()
                p.y_min.setText("-1")
                p.y_max.setText("4")
                QTest.mouseClick(p.apply_y, Qt.MouseButton.LeftButton)
                np.testing.assert_allclose(plot.views["current"].viewRange()[1], [-1., 4.])
                for key in ("voltage", "power"):
                    np.testing.assert_allclose(plot.views[key].viewRange()[1], old[key])
                # Reset only the selected Y range, preserving the others.
                p.auto_y.click()
                np.testing.assert_allclose(plot.views["current"].viewRange()[1], old["current"])
                p.y_min.setText("-1")
                p.y_max.setText("4")
                p.apply_y.click()
                plot.views["voltage"].setXRange(1760000010, 1760000030, padding=0)
                QTest.qWait(60)
                for v in plot.views.values():
                    np.testing.assert_allclose(v.viewRange()[0], [1760000010,1760000030], atol=1e-5,rtol=0)
                p.cursor_check.setChecked(True)
                p._set_cursor(1760000022.1)
                self.assertAlmostEqual(plot.cursor.value(), 1760000022)
                self.assertIn("22.000 V", p.cursor_info.text())
                for key, expected in {"voltage": 22., "current": .5, "power": 11.}.items():
                    line, marker = plot.crosshairs[key]
                    self.assertTrue(line.isVisible())
                    self.assertAlmostEqual(line.value(), expected)
                    self.assertAlmostEqual(float(marker.getData()[1][0]), expected)
                p.set_layout_mode(False)
                for key, expected in {"voltage": 22., "current": .5, "power": 11.}.items():
                    self.assertAlmostEqual(p.crosshairs[key][0].value(), expected)
                    self.assertTrue(p.crosshairs[key][0].isVisible())
                p.set_layout_mode(True)
                p.cursor_check.setChecked(False)
                self.assertTrue(all(not pair[0].isVisible() for pair in plot.crosshairs.values()))
                p.cursor_check.setChecked(True)
                p._set_cursor(1760000022.1)
                # A real mouse click / wheel event reaches the shared plot, not
                # the passive overlaid ViewBoxes.
                primary = plot.views["voltage"]
                mid_y = sum(primary.viewRange()[1])/2
                pos = plot.mapFromScene(primary.mapViewToScene(QPointF(1760000025, mid_y)))
                QTest.mouseClick(plot.viewport(), Qt.MouseButton.LeftButton, pos=pos)
                QTest.qWait(40)
                self.assertAlmostEqual(plot.cursor.value(), 1760000025)
                p._set_cursor(1760000022.1)
                previous_width = primary.viewRange()[0][1] - primary.viewRange()[0][0]
                event = QWheelEvent(QPointF(pos), QPointF(plot.viewport().mapToGlobal(pos)),
                                    QPoint(), QPoint(0, 120), Qt.MouseButton.NoButton,
                                    Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
                QApplication.sendEvent(plot.viewport(), event)
                QTest.qWait(80)
                self.assertLess(primary.viewRange()[0][1] - primary.viewRange()[0][0], previous_width)
                for v in plot.views.values():
                    np.testing.assert_allclose(v.viewRange()[0], primary.viewRange()[0], rtol=0, atol=1e-5)
                np.testing.assert_allclose(plot.views["current"].viewRange()[1], [-1., 4.])
                # Restore deterministic X range before checking cursor layout transition.
                primary.setXRange(1760000010, 1760000030, padding=0)
                p._set_cursor(1760000022.1)
                p.visibility["voltage"].setChecked(False)
                self.assertFalse(plot.curves["voltage"].isVisible())
                self.assertFalse(plot.axes["voltage"].isVisible())
                p.visibility["voltage"].setChecked(True)
                QTest.qWait(50)
                p.save_png(png)
                self.assertFalse(QImage(str(png)).isNull())
                with self.assertRaisesRegex(ValueError, "Cannot overwrite"):
                    p.save_png(path)
                self.assertEqual(path.read_bytes(), original)
                d.display_mode.setCurrentIndex(0)
                QTest.qWait(50)
                self.assertFalse(p.combined_mode)
                np.testing.assert_allclose(p.plots["current"].getViewBox().viewRange()[1], [-1.,4.])
                self.assertTrue(p.plots["voltage"].isVisible())
                self.assertAlmostEqual(p.cursors["voltage"].value(), 1760000022)
                # Error leaves the already loaded recording in place.
                invalid = Path(folder) / "bad.csv"
                invalid.write_text("unrelated;header")
                d.open_file(invalid)
                for _ in range(100):
                    if d._future is None:
                        break
                    QTest.qWait(20)
                self.assertIn("Cannot open CSV", d.notice.text())
                self.assertEqual(p.file_recording.path, path.resolve())
                # A theme switch also updates the three-axis plot.
                apply_theme(self.app, "light")
                p.apply_theme()
                self.assertEqual(plot.backgroundBrush().color().name(), "#ffffff")
            finally:
                apply_theme(self.app, "dark")
                d.dispose()
                d.close()
                d.deleteLater()
                QTest.qWait(30)

    def test_y_radio_sliders_independent_sync_and_clamping(self):
        self.populate()
        d = ArchiveDialog()
        try:
            d.set_entries([(self.session, "E3645A", "COM35")])
            d.resize(640, 600)
            d.show()
            d.display_mode.setCurrentIndex(1)
            QTest.qWait(60)
            p = d.panel
            views = p.combined_plot.views
            original_rows = p.rows.copy()
            original_x = [*views["voltage"].viewRange()[0]]
            self.assertTrue(p.scale_buttons["voltage"].isChecked())
            self.assertTrue(p.scale_group.exclusive())
            self.assert_controls_fit(p, [*p.scale_buttons.values(), p.y_min, p.y_min_slider,
                                         p.y_max, p.y_max_slider, p.apply_y, p.auto_y])
            self.assertLess(p.apply_y.geometry().right(), p.auto_y.geometry().left())
            self.assertLess(p.auto_y.geometry().right(), p.scale_buttons["voltage"].geometry().left())
            initial = {key: v.viewRange()[1][:] for key, v in views.items()}
            p.scale_buttons["current"].click()
            self.assertEqual([k for k,b in p.scale_buttons.items() if b.isChecked()], ["current"])
            domain = p._slider_domain
            prev_min = p.y_min_slider.value()
            p.y_min_slider.setValue(prev_min-1)
            lo, hi = views["current"].viewRange()[1]
            self.assertLess(lo, initial["current"][0])
            self.assertAlmostEqual(hi, initial["current"][1])
            self.assertEqual(lo, round(lo, 1))
            self.assertEqual(p.y_min.text(), f"{lo:.1f}")
            self.assertEqual(p._slider_domain, domain)
            prev_max = p.y_max_slider.value()
            p.y_max_slider.setValue(prev_max+1)
            next_lo, next_hi = views["current"].viewRange()[1]
            self.assertAlmostEqual(next_lo, lo)
            self.assertGreater(next_hi, hi)
            self.assertEqual(next_hi, round(next_hi, 1))
            self.assertEqual(p.y_max.text(), f"{next_hi:.1f}")
            for key in ("voltage", "power"):
                np.testing.assert_allclose(views[key].viewRange()[1], initial[key])
            np.testing.assert_allclose(views["current"].viewRange()[0], original_x, rtol=0, atol=1e-5)
            # Crossing attempts must leave a nonzero range without moving the
            # opposite slider/endpoint.
            p.y_min_slider.setValue(p.y_min_slider.maximum())
            lo, hi = views["current"].viewRange()[1]
            self.assertLess(lo, hi)
            self.assertAlmostEqual(hi, next_hi)
            self.assertLess(p.y_min_slider.value(), p.y_max_slider.value())
            p.y_max_slider.setValue(p.y_max_slider.minimum())
            lo2, hi2 = views["current"].viewRange()[1]
            self.assertLess(lo2, hi2)
            self.assertAlmostEqual(lo2, lo)
            self.assertLess(p.y_min_slider.value(), p.y_max_slider.value())
            # Numeric Set rebuilds slider limits around the exact entered range.
            p.y_min.setText("-1")
            p.y_max.setText("4")
            p.apply_y.click()
            np.testing.assert_allclose(views["current"].viewRange()[1], [-1., 4.])
            self.assertEqual(p._slider_domain, (-6., 9.))
            self.assertEqual(p.y_min_slider.value(), 50)
            self.assertEqual(p.y_max_slider.value(), 100)
            # Keyboard navigation acts just like a drag; changing radios does
            # not reset a previously adjusted channel.
            p.y_max_slider.setFocus()
            QTest.keyClick(p.y_max_slider, Qt.Key.Key_Right)
            edited = views["current"].viewRange()[1][:]
            self.assertEqual(edited[1], 4.1)
            p.scale_buttons["power"].click()
            self.assertEqual([k for k,b in p.scale_buttons.items() if b.isChecked()], ["power"])
            p.y_max_slider.setValue(p.y_max_slider.value()+1)
            self.assertGreater(views["power"].viewRange()[1][1], initial["power"][1])
            np.testing.assert_allclose(views["current"].viewRange()[1], edited)
            p.scale_buttons["current"].click()
            np.testing.assert_allclose(views["current"].viewRange()[1], edited)
            self.assertAlmostEqual(float(p.y_max.text()), edited[1], places=7)
            p.auto_y.click()
            np.testing.assert_allclose(views["current"].viewRange()[1], initial["current"])
            self.assertGreater(views["power"].viewRange()[1][1], initial["power"][1])
            p.reset_view_button.click()
            for key in views:
                np.testing.assert_allclose(views[key].viewRange()[1], initial[key])
            np.testing.assert_array_equal(p.rows, original_rows)
            apply_theme(self.app, "light")
            p.apply_theme()
            self.assertIn("#087a55", p.y_max_slider.styleSheet())
            self.assertTrue(all(not widget.toolTip() for widget in
                                [*p.scale_buttons.values(), p.y_min_slider, p.y_max_slider]))
        finally:
            apply_theme(self.app, "dark")
            d.dispose()
            d.close()
            d.deleteLater()
            QTest.qWait(30)

    def test_y_limit_enter_and_tenth_steps_preserve_precise_other_endpoint(self):
        self.populate()
        d = ArchiveDialog()
        try:
            d.set_entries([(self.session, "E3645A", "COM35")])
            d.show()
            d.display_mode.setCurrentIndex(1)
            QTest.qWait(60)
            p = d.panel
            p.scale_buttons["current"].click()
            views = p.combined_plot.views
            other_axes = {key: views[key].viewRange()[1][:] for key in ("voltage", "power")}
            original_x = views["voltage"].viewRange()[0][:]
            original_rows = p.rows.copy()
            with patch.object(QFileDialog, "getOpenFileName", return_value=("", "")) as open_file:
                # Even an explicit dialog default must not intercept Return.
                d.open_csv_button.setDefault(True)
                p.y_min.setFocus()
                p.y_min.setText("0.01234")
                p.y_max.setText("0.02345")
                with patch.object(p, "_set_y", wraps=p._set_y) as set_y:
                    QTest.keyClick(p.y_min, Qt.Key.Key_Return)
                    self.assertEqual(set_y.call_count, 1)
                np.testing.assert_allclose(views["current"].viewRange()[1], [0.01234, 0.02345], rtol=0, atol=1e-12)
                p.y_max.setFocus()
                p.y_max.setText("0.03456")
                with patch.object(p, "_set_y", wraps=p._set_y) as set_y:
                    QTest.keyClick(p.y_max, Qt.Key.Key_Enter)
                    self.assertEqual(set_y.call_count, 1)
                np.testing.assert_allclose(views["current"].viewRange()[1], [0.01234, 0.03456], rtol=0, atol=1e-12)
                open_file.assert_not_called()
            self.assertTrue(d.isVisible())
            # Both handles may be at the same tenth when exact text defines
            # a sub-tenth range. An outward step still adjusts only one bound.
            p.y_min_slider.setFocus()
            QTest.keyClick(p.y_min_slider, Qt.Key.Key_Left)
            self.assertEqual(p.y_min.text(), "-0.1")
            np.testing.assert_allclose(views["current"].viewRange()[1], [-0.1, 0.03456], rtol=0, atol=1e-12)
            self.assertEqual(float(p.y_max.text()), 0.03456)
            # Restore the precise lower bound, and adjust only the upper end.
            p.y_min.setText("0.01234")
            p.y_max.setText("0.03456")
            p.apply_y.click()
            p.y_max_slider.setFocus()
            QTest.keyClick(p.y_max_slider, Qt.Key.Key_Right)
            self.assertEqual(p.y_max.text(), "0.1")
            self.assertEqual(float(p.y_min.text()), 0.01234)
            np.testing.assert_allclose(views["current"].viewRange()[1], [0.01234, 0.1], rtol=0, atol=1e-12)
            for key, limits in other_axes.items():
                np.testing.assert_allclose(views[key].viewRange()[1], limits)
            np.testing.assert_allclose(views["current"].viewRange()[0], original_x, rtol=0, atol=1e-5)
            np.testing.assert_array_equal(p.rows, original_rows)
        finally:
            d.dispose()
            d.close()
            d.deleteLater()
            QTest.qWait(30)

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
