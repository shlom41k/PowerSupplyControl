"""Qt offscreen integration tests; executed by the existing Windows CI."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication
    from PySide6.QtTest import QTest
except ImportError:
    QApplication = None


@unittest.skipIf(QApplication is None, "Qt not installed")
class OutputProfilesGuiTests(unittest.TestCase):
    def setUp(self):
        from src.power_supply_control.gui.window import MainWindow
        from src.power_supply_control.gui.demo import DemoTransport, DEMO_PORTS
        from src.power_supply_control.multichannel_demo_session import DemoMultiDeviceManager
        from src.power_supply_control.transport.serial_transport import SerialSettings
        from src.power_supply_control.sessions import SessionStatus
        from src.power_supply_control.gui.theme import apply_theme
        self.app = QApplication.instance() or QApplication([])
        self.app.setQuitOnLastWindowClosed(False)
        apply_theme(self.app, "light")
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.manager = DemoMultiDeviceManager(transport_factory=DemoTransport,poll_interval=.1)
        self.settings = QSettings(str(Path(self.directory.name)/"settings.ini"), QSettings.Format.IniFormat)
        self.settings.setValue("log_to_file", False)
        self.window = MainWindow(self.manager, lambda: [*DEMO_PORTS, ("COM39","Dual demo")],
                                 demo=True, theme_settings=self.settings, log_directory=self.directory.name)
        self.window.show()
        self.addCleanup(self.cleanup)
        self.session = self.manager.connect(SerialSettings("COM35"), protect=True, allow_remote=True, display=False)
        self.wait(lambda: self.session.snapshot.status == SessionStatus.READY)
        self.window.tick()
        self.window.devices.setCurrentRow(0)
        self.window.open_profiles()
        self.dialog = self.window._profile_dialog
        self.dialog.show_for(self.session)
        QTest.qWait(30)
        self.assertIs(self.dialog._session, self.session)

    def wait(self, predicate, timeout=6):
        deadline = monotonic()+timeout
        while monotonic()<deadline:
            if predicate():
                return
            QTest.qWait(20)
        self.fail("Timed out waiting for profile GUI")

    def cleanup(self):
        dialog = self.window._profile_dialog
        if dialog is not None and dialog.active:
            dialog.request_stop()
            self.wait(lambda: not dialog.active)
        self.window.close()
        self.wait(lambda: not any(self.manager.get(s.port).alive for s in self.manager.snapshots()))
        self.assertEqual(self.manager.close(timeout=3), ())
        QTest.qWait(100)
        self.window.deleteLater()
        QTest.qWait(20)

    def configure(self, *, duration=.1, continuous=False):
        self.dialog._fields[None][0].setValue(1)
        self.dialog._fields[None][1].setValue(.1)
        self.dialog.on_time.setValue(duration)
        self.dialog.off_time.setValue(.05)
        self.dialog.cycles.setValue(2)
        self.dialog.continuous.setChecked(continuous)
        self.dialog.confirm.setChecked(True)
        self.assertTrue(self.dialog.run.isEnabled())

    def test_dps150_usb_profiles_and_saved_polling_settings(self):
        from src.power_supply_control.transport.dps150_transport import DPS150Settings, DPS150Transport
        from src.power_supply_control.transport.dps150_simulator import DPS150SimulatedSerial
        from src.power_supply_control.sessions import SessionStatus
        from src.power_supply_control.sequencing import Phase

        w = self.window
        w._save_dps150_settings("COM29", DPS150Settings("COM29", response_timeout=1.5), .2)
        w._dps150_settings_by_port.clear()
        settings, delay = w._dps150_settings_for("COM29")
        self.assertEqual((settings.response_timeout, delay), (1.5, .2))
        self.assertEqual(w._dps150_settings_for("COM30")[1], .5)
        usb = self.manager.connect(settings, poll_interval=delay, allow_remote=True,
            dps150_transport_factory=lambda config: DPS150Transport(config, serial_factory=DPS150SimulatedSerial))
        self.wait(lambda: usb.snapshot.status == SessionStatus.READY)
        self.dialog.show_for(usb)
        self.assertEqual(set(self.dialog._fields), {None})
        self.assertEqual(self.dialog.custom.specs[0][1], "FIXED")
        self.configure(duration=.1)
        self.dialog.run.click()
        self.wait(lambda: self.dialog.last_result is not None, timeout=10)
        self.assertEqual(self.dialog.last_result.phase, Phase.COMPLETED, self.dialog.detail.text())
        self.assertTrue(self.dialog.last_result.off_verified)
        self.assertFalse(usb.snapshot.state.output_enabled)

    def test_run_completed_and_progress(self):
        from src.power_supply_control.sequencing import Phase
        self.configure()
        self.dialog.run.click()
        self.wait(lambda: self.dialog.last_result is not None)
        self.assertEqual(self.dialog.last_result.phase, Phase.COMPLETED, self.dialog.detail.text())
        self.assertEqual(self.dialog.progress.value(), 2)
        self.assertTrue(self.dialog.last_result.off_verified)

    def test_stop_via_main_power_button(self):
        from src.power_supply_control.sequencing import Phase
        self.configure(duration=20, continuous=True)
        self.dialog.run.click()
        self.wait(lambda: self.session.snapshot.state.output_enabled)
        self.window.tick()
        self.assertFalse(self.window.apply.isEnabled())
        self.assertFalse(self.window.disconnect_button.isEnabled())
        self.assertEqual(self.window.power_button.text(), "STOP PROFILE")
        self.window.toggle_output()
        self.wait(lambda: self.dialog.last_result is not None)
        self.assertEqual(self.dialog.last_result.phase, Phase.STOPPED)
        self.assertTrue(self.dialog.last_result.off_verified)
        self.assertFalse(self.session.snapshot.state.output_enabled)

    def test_dual_fields_and_both_outputs(self):
        from src.power_supply_control.sessions import SessionStatus
        from src.power_supply_control.transport.serial_transport import SerialSettings
        from src.power_supply_control.sequencing import Phase
        dual = self.manager.connect(SerialSettings("COM39"), protect=True, allow_remote=True, display=False)
        self.wait(lambda: dual.snapshot.status == SessionStatus.READY)
        self.dialog.show_for(dual)
        self.assertEqual(set(self.dialog._fields), {"1","2"})
        self.dialog._fields["1"][0].setValue(.5)
        self.dialog._fields["2"][0].setValue(1.5)
        self.dialog.on_time.setValue(.05)
        self.dialog.off_time.setValue(.05)
        self.dialog.cycles.setValue(2)
        self.dialog.confirm.setChecked(True)
        self.assertTrue(self.dialog.run.isEnabled())
        self.dialog.run.click()
        self.wait(lambda: self.dialog.last_result is not None)
        self.assertEqual(self.dialog.last_result.phase, Phase.COMPLETED, self.dialog.detail.text())
        self.assertTrue(self.dialog.last_result.off_verified)

    def test_main_window_close_waits_for_off(self):
        self.configure(duration=20, continuous=True)
        self.dialog.run.click()
        self.wait(lambda: self.session.snapshot.state.output_enabled)
        self.window.close()
        self.wait(lambda: self.dialog.last_result is not None)
        self.assertTrue(self.dialog.last_result.off_verified)
        self.wait(lambda: not self.session.alive, timeout=8)

    def test_custom_editor_add_remove_move_and_mode_switch(self):
        from src.power_supply_control.sequencing.custom import ProfileRow
        d = self.dialog
        d._fields[None][0].setValue(1.5)
        d.mode.setCurrentIndex(1)
        self.assertTrue(d.custom.isVisible())
        self.assertFalse(d.preview.isVisible())
        editor = d.custom
        editor._replace((ProfileRow(True, 1, ((None, 1, .1),)),
                         ProfileRow(False, 2)), 0)
        editor.add.click()
        self.assertEqual(len(editor.rows()), 3)
        editor.down.click()
        self.assertFalse(editor.rows()[1].enabled)
        editor.delete.click()
        self.assertEqual(len(editor.rows()), 2)
        d.mode.setCurrentIndex(0)
        self.assertEqual(d._fields[None][0].value(), 1.5)
        d.mode.setCurrentIndex(1)
        self.assertEqual(len(editor.rows()), 2)

    def test_custom_gui_run_and_controls(self):
        from src.power_supply_control.sequencing import Phase
        from src.power_supply_control.sequencing.custom import ProfileRow
        d = self.dialog
        d.mode.setCurrentIndex(1)
        d.custom._replace((ProfileRow(True, .08, ((None, 1, .1),)),
                           ProfileRow(True, .08, ((None, 2, .1),)),
                           ProfileRow(False, .05)), 0)
        d.cycles.setValue(2)
        d.confirm.setChecked(True)
        self.assertTrue(d.run.isEnabled())
        d.run.click()
        self.assertFalse(d.mode.isEnabled())
        self.assertFalse(d.custom.isEnabled())
        self.wait(lambda: d.last_result is not None)
        self.assertEqual(d.last_result.phase, Phase.COMPLETED, d.detail.text())
        self.assertEqual(d.progress.value(), 2)
        self.assertTrue(d.last_result.off_verified)
        self.assertTrue(d.custom.isEnabled())
        self.assertFalse(d.confirm.isChecked())

    def test_custom_compact_status_and_table_rows(self):
        from PySide6.QtCore import Qt
        d = self.dialog
        grid = d._status_layout
        def position(widget):
            return grid.getItemPosition(grid.indexOf(widget))

        # Power Cycling retains its original five-row layout.
        self.assertEqual(position(d.stats), (2, 0, 1, 2))
        self.assertEqual(position(d.confirm), (4, 0, 1, 2))
        d.mode.setCurrentIndex(1)
        QTest.qWait(30)
        self.assertEqual(position(d.state), (0, 0, 1, 1))
        self.assertEqual(position(d.stats), (0, 1, 1, 1))
        self.assertEqual(position(d.progress), (1, 0, 1, 2))
        self.assertEqual(position(d.confirm), (2, 0, 1, 1))
        self.assertEqual(position(d.detail), (2, 1, 1, 1))
        self.assertTrue(d.stats.alignment() & Qt.AlignmentFlag.AlignRight)
        self.assertTrue(d.detail.alignment() & Qt.AlignmentFlag.AlignRight)
        self.assertTrue(d.detail.wordWrap())
        table = d.custom.table
        self.assertEqual(table.verticalHeader().defaultSectionSize(), 26)
        for row in range(table.rowCount()):
            self.assertEqual(table.rowHeight(row), 26)
            for col in range(table.columnCount()):
                self.assertLessEqual(table.cellWidget(row, col).height(), 26)
        d.custom.add.click()
        self.assertEqual(table.rowHeight(table.rowCount()-1), 26)
        d.mode.setCurrentIndex(0)
        self.assertEqual(position(d.stats), (2, 0, 1, 2))
        self.assertEqual(position(d.confirm), (4, 0, 1, 2))
        self.assertTrue(d.detail.alignment() & Qt.AlignmentFlag.AlignLeft)

    def test_custom_output_dropdown_shows_both_options(self):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QStyle, QStyleOptionComboBox
        from src.power_supply_control.gui.theme import apply_theme
        d = self.dialog
        d.mode.setCurrentIndex(1)
        table = d.custom.table
        for theme in ("light", "dark"):
            with self.subTest(theme=theme):
                apply_theme(self.app, theme)
                QTest.qWait(30)
                self.assertEqual(table.rowHeight(0), 26)
                combo = table.cellWidget(0, 0)
                option = QStyleOptionComboBox()
                combo.initStyleOption(option)
                self.assertFalse(combo.style().styleHint(
                    QStyle.StyleHint.SH_ComboBox_Popup, option, combo))
                for current in (0, 1):
                    combo.setCurrentIndex(current)
                    combo.showPopup()
                    try:
                        QTest.qWait(30)
                        view = combo.view()
                        self.assertTrue(view.isVisible())
                        rects = [view.visualRect(combo.model().index(i, 0))
                                 for i in (0, 1)]
                        for rect in rects:
                            self.assertGreaterEqual(rect.height(), 26)
                            self.assertTrue(view.viewport().rect().contains(rect))
                        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton,
                                         pos=rects[1-current].center())
                        QTest.qWait(20)
                        self.assertEqual(combo.currentIndex(), 1-current)
                        self.assertEqual(d.custom.rows()[0].enabled, current == 1)
                        self.assertEqual(table.cellWidget(0, 2).isEnabled(), current == 1)
                    finally:
                        combo.hidePopup()
        apply_theme(self.app, "light")

    def test_custom_selection_highlights_row_and_active_editor(self):
        from PySide6.QtCore import Qt
        from src.power_supply_control.gui.theme import apply_theme
        d = self.dialog
        d.mode.setCurrentIndex(1)
        table = d.custom.table

        def assert_selection(row, column):
            self.assertEqual((table.currentRow(), table.currentColumn()), (row, column))
            for r in range(table.rowCount()):
                for c in range(table.columnCount()):
                    widget = table.cellWidget(r, c)
                    expected = ("active" if c == column else "row") if r == row else "none"
                    self.assertEqual(widget.property("profileSelection") or "none", expected)
                    if c != 0:
                        self.assertEqual(widget.lineEdit().property("profileSelection") or "none",
                                         expected)

        for theme in ("light", "dark"):
            with self.subTest(theme=theme):
                apply_theme(self.app, theme)
                table.setCurrentCell(0, 0)
                voltage = table.cellWidget(0, 2)
                QTest.mouseClick(voltage.lineEdit(), Qt.MouseButton.LeftButton)
                assert_selection(0, 2)
                # A second editor in the same row must receive the accent.
                current = table.cellWidget(0, 3)
                QTest.mouseClick(current.lineEdit(), Qt.MouseButton.LeftButton)
                assert_selection(0, 3)
                # OFF row retains visibly disabled V/I cells.
                duration = table.cellWidget(1, 1)
                QTest.mouseClick(duration.lineEdit(), Qt.MouseButton.LeftButton)
                assert_selection(1, 1)
                self.assertFalse(table.cellWidget(1, 2).isEnabled())
                self.assertEqual(table.rowHeight(1), 26)
        d.custom.add.click()
        assert_selection(2, 0)
        d.custom.up.click()
        assert_selection(1, 0)
        d.custom.delete.click()
        assert_selection(1, 0)
        apply_theme(self.app, "light")

    def test_custom_gui_rejects_dual_live_change(self):
        from src.power_supply_control.sessions import SessionStatus
        from src.power_supply_control.transport.serial_transport import SerialSettings
        from src.power_supply_control.sequencing.custom import ProfileRow
        dual = self.manager.connect(SerialSettings("COM39"), protect=True, allow_remote=True, display=False)
        self.wait(lambda: dual.snapshot.status == SessionStatus.READY)
        d = self.dialog
        d.show_for(dual)
        d.mode.setCurrentIndex(1)
        first = ProfileRow(True, .05, (("1", .5, .1), ("2", 1.5, .1)))
        second = ProfileRow(True, .05, (("1", 1., .1), ("2", 1.5, .1)))
        off = ProfileRow(False, .05)
        d.custom._replace((first, second, off), 0)
        d.confirm.setChecked(True)
        self.assertFalse(d.run.isEnabled())
        self.assertIn("OFF step", d.detail.text())
        d.custom._replace((first, off, second, off), 0)
        d.cycles.setValue(1)
        d.confirm.setChecked(True)
        self.assertTrue(d.run.isEnabled())
        d.run.click()
        self.wait(lambda: d.last_result is not None)
        self.assertTrue(d.last_result.off_verified, d.detail.text())
        self.assertEqual(d.last_result.completed_cycles, 1)

    def test_custom_gui_off_row_controls_and_validation(self):
        d = self.dialog
        d.mode.setCurrentIndex(1)
        table = d.custom.table
        self.assertFalse(table.cellWidget(1, 2).isEnabled())
        table.cellWidget(0, 0).setCurrentIndex(1)
        d.confirm.setChecked(True)
        self.assertFalse(d.run.isEnabled())
        self.assertIn("at least one ON", d.detail.text())
        table.cellWidget(0, 0).setCurrentIndex(0)
        self.assertTrue(table.cellWidget(0, 2).isEnabled())
        self.assertFalse(d.confirm.isChecked())
        d.confirm.setChecked(True)
        self.assertTrue(d.run.isEnabled())


    def test_custom_preview_highlight_follows_step_and_repeat(self):
        from src.power_supply_control.sequencing.custom import ProfileRow
        from src.power_supply_control.sequencing import Phase
        d = self.dialog
        d.mode.setCurrentIndex(1)
        d.custom._replace((ProfileRow(True, .6, ((None, 1, .1),)),
                           ProfileRow(False, .9)), 1)
        preview = d.custom.preview
        self.assertIsNone(preview.active_interval())  # selected != running
        d.cycles.setValue(2)
        d.confirm.setChecked(True)
        d.run.click()
        self.wait(lambda: preview.active_row == 0)
        self.assertEqual(preview.active_interval(), (0, .6))
        self.wait(lambda: preview.active_row == 1)
        self.assertEqual(preview.active_interval(), (.6, 1.5))
        self.wait(lambda: d._engine.snapshot.completed_cycles == 1 and preview.active_row == 0)
        self.wait(lambda: d.last_result is not None)
        self.assertEqual(d.last_result.phase, Phase.COMPLETED)
        self.assertIsNone(preview.active_row)

    def test_custom_preview_highlight_cleared_on_stop(self):
        from src.power_supply_control.sequencing.custom import ProfileRow
        d = self.dialog
        d.mode.setCurrentIndex(1)
        d.custom._replace((ProfileRow(True, 20, ((None, 1, .1),)),
                           ProfileRow(False, 1)), 0)
        d.continuous.setChecked(True)
        d.confirm.setChecked(True)
        d.run.click()
        self.wait(lambda: d.custom.preview.active_row == 0)
        d.request_stop()
        self.assertIsNone(d.custom.preview.active_row)
        self.wait(lambda: d.last_result is not None)
        self.assertIsNone(d.custom.preview.active_row)


    def test_power_cycle_file_round_trip_and_dirty_title(self):
        from src.power_supply_control.sequencing.profile_file import read_profile
        d = self.dialog
        self.configure(duration=1.234, continuous=True)
        d.record.setChecked(False)
        path = Path(self.directory.name) / "cycle.json"
        original = d.save_profile(path)
        self.assertEqual(read_profile(path), original)
        self.assertIn("cycle.json", d.windowTitle())
        self.assertFalse(d.windowTitle().endswith("*"))
        d.on_time.setValue(99)
        self.assertTrue(d.windowTitle().endswith("*"))
        d.mode.setCurrentIndex(1)
        d.cycles.setValue(999)
        d.confirm.setChecked(True)
        before = self.session.snapshot.state
        self.assertEqual(d.load_profile(path), original)
        self.assertEqual(d.mode.currentIndex(), 0)
        self.assertEqual(d._document(), original)
        self.assertFalse(d.confirm.isChecked())
        self.assertFalse(d.run.isEnabled())
        self.assertFalse(d.windowTitle().endswith("*"))
        after = self.session.snapshot.state
        self.assertEqual((before.voltage_setpoint, before.current_limit, before.output_enabled),
                         (after.voltage_setpoint, after.current_limit, after.output_enabled))

    def test_custom_file_load_switch_mode_and_run(self):
        from src.power_supply_control.sequencing.profile_file import ProfileDocument, CUSTOM_PROFILE, write_profile
        from src.power_supply_control.sequencing.custom import ProfileRow
        from src.power_supply_control.sequencing import Phase
        d = self.dialog
        path = Path(self.directory.name) / "stairs.json"
        original = ProfileDocument(CUSTOM_PROFILE, (None,), 2, False, True,
                                   (ProfileRow(True, .08, ((None, 1, .1),)),
                                    ProfileRow(True, .08, ((None, 2, .2),)),
                                    ProfileRow(False, .05)))
        write_profile(path, original)
        d.confirm.setChecked(True)
        d.load_profile(path)
        self.assertTrue(d.is_custom)
        self.assertEqual(d.custom.rows(), original.rows)
        self.assertEqual(d.custom.preview.rows, original.rows)
        self.assertEqual(d._document(), original)
        self.assertFalse(self.session.snapshot.state.output_enabled)
        self.assertFalse(d.confirm.isChecked())
        d.confirm.setChecked(True)
        d.run.click()
        self.wait(lambda: d.last_result is not None)
        self.assertEqual(d.last_result.phase, Phase.COMPLETED, d.detail.text())
        self.assertEqual(d.last_result.completed_cycles, 2)
        self.assertTrue(d.last_result.off_verified)

    def test_incompatible_file_leaves_editor_unchanged(self):
        from src.power_supply_control.sequencing.profile_file import ProfileDocument, CUSTOM_PROFILE, write_profile
        from src.power_supply_control.sequencing.custom import ProfileRow
        d = self.dialog
        self.configure()
        current = d._document()
        path = Path(self.directory.name) / "invalid.json"
        for channels, settings in ((("1", "2"), (("1", 1, .1), ("2", 2, .2))),
                                   ((None,), ((None, 1000, .1),))):
            with self.subTest(channels=channels):
                write_profile(path, ProfileDocument(CUSTOM_PROFILE, channels, 1, False, True,
                                                    (ProfileRow(True, 1, settings),)))
                with self.assertRaises(ValueError):
                    d.load_profile(path)
                self.assertEqual(d._document(), current)
                self.assertFalse(d.is_custom)
                self.assertIs(d._session, self.session)
        path.write_text("{invalid", encoding="utf-8")
        with self.assertRaises(ValueError):
            d.load_profile(path)
        self.assertEqual(d._document(), current)

    def test_file_buttons_locked_during_run_and_unlocked_after_stop(self):
        d = self.dialog
        self.configure(duration=20, continuous=True)
        path = Path(self.directory.name) / "active.json"
        d.save_profile(path)
        self.assertTrue(d.load_button.isEnabled())
        self.assertTrue(d.save_button.isEnabled())
        d.run.click()
        self.wait(lambda: d.active)
        self.assertFalse(d.load_button.isEnabled())
        self.assertFalse(d.save_button.isEnabled())
        with self.assertRaisesRegex(ValueError, "Stop"):
            d.load_profile(path)
        with self.assertRaisesRegex(ValueError, "Stop"):
            d.save_profile(path)
        d.request_stop()
        self.wait(lambda: d.last_result is not None)
        self.assertTrue(d.load_button.isEnabled())
        self.assertTrue(d.save_button.isEnabled())

    def test_file_chooser_save_and_load_actions(self):
        from unittest.mock import patch
        from src.power_supply_control.sequencing.profile_file import read_profile
        d = self.dialog
        self.configure()
        expected = d._document()
        path = Path(self.directory.name) / "chosen.json"
        with patch.object(d, "_file_dialog", return_value=path):
            d.save_button.click()
        self.assertEqual(read_profile(path), expected)
        d.on_time.setValue(99)
        with patch.object(d, "_file_dialog", return_value=path):
            d.load_button.click()
        self.assertEqual(d._document(), expected)
        self.assertFalse(d.confirm.isChecked())
        with patch.object(d, "_file_dialog", return_value=None):
            d.load_button.click()
        self.assertEqual(d._document(), expected)

    def test_dual_profile_round_trip_and_rebind_rejection(self):
        from src.power_supply_control.sequencing.profile_file import ProfileDocument, POWER_CYCLING, write_profile
        from src.power_supply_control.sequencing.custom import ProfileRow
        from src.power_supply_control.transport.serial_transport import SerialSettings
        from src.power_supply_control.sessions import SessionStatus
        d = self.dialog
        dual = self.manager.connect(SerialSettings("COM39"), protect=True, allow_remote=True, display=False)
        self.wait(lambda: dual.snapshot.status == SessionStatus.READY)
        d.show_for(dual)
        path = Path(self.directory.name) / "dual.json"
        document = ProfileDocument(POWER_CYCLING, ("1", "2"), 4, False, True,
                                   (ProfileRow(True, 1, (("1", .5, .1), ("2", 1.5, .2))),
                                    ProfileRow(False, .4)))
        write_profile(path, document)
        d.load_profile(path)
        self.assertEqual(d._document(), document)
        self.assertIn("dual.json", d.windowTitle())
        d.show_for(self.session)
        self.assertNotIn("dual.json", d.windowTitle())
        prior = d._document()
        with self.assertRaisesRegex(ValueError, "channel layout"):
            d.load_profile(path)
        self.assertEqual(d._document(), prior)
