"""Power Sequencing editor and isolated DEMO execution tests for Windows CI."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
import unittest

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
try:
    from PySide6.QtCore import QSettings, QPoint
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
except ImportError:
    QApplication=None


@unittest.skipIf(QApplication is None,"Qt not installed")
class SequenceEditorGuiTests(unittest.TestCase):
    def setUp(self):
        from src.power_supply_control.gui.window import MainWindow
        from src.power_supply_control.gui.demo import DemoTransport,DEMO_PORTS
        from src.power_supply_control.multichannel_demo_session import DemoMultiDeviceManager
        from src.power_supply_control.gui.theme import apply_theme
        self.app=QApplication.instance() or QApplication([])
        self.app.setQuitOnLastWindowClosed(False)
        apply_theme(self.app,"light")
        self.directory=TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.settings=QSettings(str(Path(self.directory.name)/"settings.ini"),QSettings.Format.IniFormat)
        self.settings.setValue("log_to_file",False)
        self.manager=DemoMultiDeviceManager(transport_factory=DemoTransport,poll_interval=.1)
        self.window=MainWindow(self.manager,lambda:[*DEMO_PORTS,("COM39","Dual demo")],
                               demo=True,theme_settings=self.settings,log_directory=self.directory.name)
        self.window.show()
        self.addCleanup(self.cleanup)
        self.window.open_sequencing()
        self.dialog=self.window._sequence_dialog
        QTest.qWait(30)

    def wait(self,predicate,timeout=5):
        deadline=monotonic()+timeout
        while monotonic()<deadline:
            if predicate():
                return
            QTest.qWait(20)
        self.fail("Timed out waiting for demo editor")

    def cleanup(self):
        self.dialog.close()
        self.window.close()
        self.wait(lambda:not any(self.manager.get(s.port).alive for s in self.manager.snapshots()),timeout=20)
        self.assertEqual(self.manager.close(5),())
        QTest.qWait(100)
        self.window.deleteLater()
        QTest.qWait(20)

    def connect(self,port):
        from src.power_supply_control.transport.serial_transport import SerialSettings
        from src.power_supply_control.transport.ethernet_transport import EthernetSettings
        from src.power_supply_control.gui.demo_n5700 import DemoN5700Transport
        from src.power_supply_control.sessions import SessionStatus
        if port=="LAN":
            s=self.manager.connect(EthernetSettings("192.0.2.1"),allow_remote=True,protect=True,display=False,
                                   ethernet_transport_factory=DemoN5700Transport)
        else:
            s=self.manager.connect(SerialSettings(port),allow_remote=True,protect=True,display=False)
        self.wait(lambda:s.snapshot.status==SessionStatus.READY and not s.snapshot.verification_pending)
        self.dialog.refresh_devices()
        return s

    def test_empty_and_demo_example_across_four_virtual_devices(self):
        self.assertFalse(self.dialog.example.isEnabled())
        self.assertFalse(self.dialog.run.isEnabled())
        sessions=[self.connect(port) for port in ("COM35","COM37","COM39","LAN")]
        self.assertTrue(self.dialog.example.isEnabled())
        self.dialog.example.click()
        self.assertIsNotNone(self.dialog.plan,self.dialog.validation.text())
        self.assertEqual(len(self.dialog.plan.instruments),4)
        self.assertEqual(len(self.dialog.preview.timeline.rails),5)
        self.assertEqual(self.dialog.table.rowCount(),18)
        self.assertFalse(self.dialog.run.isEnabled())
        self.assertFalse(any(s.snapshot.state.output_enabled or s.profile_reserved for s in sessions))

    def test_row_edit_and_popup_target_scope(self):
        from src.power_supply_control.sequencing import Action,Target
        from src.power_supply_control.sequencing.editor import DraftRow
        s=self.connect("COM39")
        self.dialog.set_rows((DraftRow(Action.SET_VI,Target(s.session_id,"1")),DraftRow(delay_s=.3)))
        widgets=self.dialog._editor_rows[0]
        self.assertTrue(widgets[2].isEnabled())
        idx=widgets[1].findData(Action.OUTPUT_ON.value)
        self.assertGreaterEqual(idx,0)
        widgets[1].setCurrentIndex(idx)
        self.assertFalse(widgets[2].isEnabled())
        self.assertIn(Target(s.session_id),widgets[0]._targets)
        self.assertNotIn(Target(s.session_id,"1"),widgets[0]._targets)
        self.assertIsNone(self.dialog.rows()[0].target)
        widgets[0].setCurrentIndex(widgets[0]._targets.index(Target(s.session_id)))
        self.assertIsNone(self.dialog.plan)  # enabling without explicit V/I rejected
        self.dialog.table.setCurrentCell(1,0)
        self.dialog.up.click()
        self.assertEqual(self.dialog.rows()[0].action,Action.WAIT)
        self.dialog.remove.click()
        self.assertEqual(self.dialog.table.rowCount(),1)
        self.dialog.add.click()
        self.assertEqual(self.dialog.table.rowCount(),2)

    def test_disconnect_reconnect_preserves_old_binding(self):
        from src.power_supply_control.sequencing import Target
        s=self.connect("COM35")
        self.dialog.example.click()
        old=self.dialog.rows()
        self.assertEqual(old[0].target,Target(s.session_id))
        self.manager.disconnect("COM35")
        self.wait(lambda:not s.alive)
        new=self.connect("COM35")
        self.assertNotEqual(new.session_id,s.session_id)
        self.dialog.refresh_devices()
        self.assertEqual(self.dialog.rows(),old)
        self.assertIn("Unavailable",self.dialog._editor_rows[0][0].currentText())
        self.assertIsNone(self.dialog.plan)

    def test_themes_preview_and_adaptive_main_toolbar(self):
        from src.power_supply_control.gui.theme import apply_theme
        self.connect("COM35")
        self.dialog.example.click()
        for theme in ("light","dark"):
            apply_theme(self.app,theme)
            self.dialog.apply_theme()
            self.window.resize(850,720)
            self.dialog.resize(740,560)
            QTest.qWait(60)
            self.assertEqual(self.window.width(),850)
            for button in (self.window.archives_button,self.window.profiles_button,self.window.sequencing_button):
                self.assertTrue(button.isVisible())
                self.assertLessEqual(button.mapTo(self.window,button.rect().topRight()).x(),self.window.width())
            self.assertFalse(self.dialog.preview.grab().isNull())
            self.assertFalse(self.dialog.run.isEnabled())
        self.dialog.continuous.setChecked(True)
        self.assertFalse(self.dialog.cycles.isEnabled())
        self.assertIsNone(self.dialog.plan.repeats)


    def _configure_run(self, session, *, continuous=False, dwell=.1):
        from src.power_supply_control.sequencing import Action, Target
        from src.power_supply_control.sequencing.editor import DraftRow
        t=Target(session.session_id)
        self.dialog.set_rows((DraftRow(Action.SET_VI,t,voltage_v=1,current_limit_a=.1,delay_s=0),
                              DraftRow(Action.OUTPUT_ON,t,delay_s=dwell),
                              DraftRow(Action.OUTPUT_OFF,t,delay_s=.05)))
        self.dialog.cycles.setValue(2)
        self.dialog.continuous.setChecked(continuous)
        self.dialog.confirm.setChecked(True)
        self.assertTrue(self.dialog.run.isEnabled(),self.dialog.validation.text())

    def test_demo_run_four_devices_and_verified_final_off(self):
        from src.power_supply_control.sequencing import Phase
        sessions=[self.connect(port) for port in ("COM35","COM37","COM39","LAN")]
        self.dialog.example.click()
        self.dialog.confirm.setChecked(True)
        self.assertTrue(self.dialog.run.isEnabled(),self.dialog.validation.text())
        self.dialog.run.click()
        self.assertTrue(self.dialog.active)
        self.assertFalse(self.dialog.table.isEnabled())
        self.assertFalse(self.dialog.run.isEnabled())
        self.assertTrue(all(self.dialog.owns(s) for s in sessions))
        self.wait(lambda:self.dialog.last_result is not None,timeout=40)
        p=self.dialog.last_result
        self.assertEqual(p.phase,Phase.COMPLETED,self.dialog.result.text())
        self.assertEqual(p.completed_cycles,1)
        self.assertEqual(len(p.off_results),4)
        self.assertTrue(p.off_verified)
        self.assertTrue(self.dialog.table.isEnabled())
        self.assertTrue(all(not s.profile_reserved and not s.snapshot.state.output_enabled for s in sessions))
        # No new widgets or tabs were added to the sequence editor. Only a
        # completed capture appears in Offline recordings.
        self.assertEqual(len(self.window._sequence_archives),1)
        recording=self.window._sequence_archives[0]
        self.assertEqual(len(recording.series),5)
        self.assertGreater(recording.count,0)
        self.window.open_archives()
        archive=self.window._archive_dialog
        self.assertEqual(archive._selected_entries[archive.selector.currentIndex()][0],"sequence")
        panel=archive.sequence_panel
        self.assertIs(panel.recording,recording)
        self.assertEqual(panel.sources.count(),5)
        self.assertTrue(all(plot.isVisible() for plot in panel.plots.values()))
        from PySide6.QtCore import Qt
        first=recording.series[0]
        panel.sources.item(0).setCheckState(Qt.CheckState.Unchecked)
        self.assertFalse(panel._curves[False,first.key,"voltage"][1].isVisible())
        panel.sources.item(0).setCheckState(Qt.CheckState.Checked)
        archive.display_mode.setCurrentIndex(1)
        self.assertTrue(panel.combined_plot.isVisible())
        archive.display_mode.setCurrentIndex(0)
        self.assertTrue(panel.plots["voltage"].isVisible())
        # Switch back to the ordinary single-device graph and return.
        i=next(i for i,(kind,_) in enumerate(archive._selected_entries) if kind=="session")
        archive.selector.setCurrentIndex(i)
        self.assertTrue(archive.panel.isVisible())
        archive.selector.setCurrentIndex(0)
        self.assertIs(panel.recording, recording)
        archive.close()


    def test_stop_from_main_button_and_unrelated_controls(self):
        from src.power_supply_control.sequencing import Phase
        s=self.connect("COM35")
        other=self.connect("COM37")
        self._configure_run(s,continuous=True,dwell=20)
        self.window.tick()
        self.window.devices.setCurrentRow(0)
        self.dialog.run.click()
        self.wait(lambda:s.snapshot.state.output_enabled)
        self.window.tick()
        self.assertIs(self.window._session(),s)
        self.assertFalse(self.window.apply.isEnabled())
        self.assertFalse(self.window.disconnect_button.isEnabled())
        self.assertEqual(self.window.power_button.text(),"STOP SEQUENCE")
        self.assertFalse(self.dialog.owns(other))
        self.assertFalse(self.window._profile_owns(other))
        self.wait(lambda:self.dialog.preview.selected==1)
        self.window.toggle_output()
        self.wait(lambda:self.dialog.last_result is not None)
        self.assertEqual(self.dialog.last_result.phase,Phase.STOPPED)
        self.assertTrue(self.dialog.last_result.off_verified)
        self.assertFalse(s.snapshot.state.output_enabled)
        self.assertFalse(s.profile_reserved)

    def test_completed_cycles_and_confirmation_invalidated(self):
        from src.power_supply_control.sequencing import Phase
        s=self.connect("COM35")
        self._configure_run(s)
        self.dialog.cycles.setValue(3)
        self.assertFalse(self.dialog.confirm.isChecked())
        self.assertFalse(self.dialog.run.isEnabled())
        self.dialog.confirm.setChecked(True)
        self.dialog.run.click()
        self.wait(lambda:self.dialog.last_result is not None,timeout=15)
        self.assertEqual(self.dialog.last_result.phase,Phase.COMPLETED,self.dialog.result.text())
        self.assertEqual(self.dialog.last_result.completed_cycles,3)
        self.assertEqual(self.dialog.progress.value(),3)
        self.assertTrue(self.dialog.last_result.off_verified)

    def test_close_main_window_stops_sequence_before_disconnect(self):
        from src.power_supply_control.sequencing import Phase
        s=self.connect("COM35")
        self._configure_run(s,continuous=True,dwell=20)
        self.dialog.run.click()
        self.wait(lambda:s.snapshot.state.output_enabled)
        self.window.close()
        self.wait(lambda:self.dialog.last_result is not None,timeout=15)
        self.assertEqual(self.dialog.last_result.phase,Phase.STOPPED)
        self.assertTrue(self.dialog.last_result.off_verified)
        self.wait(lambda:not s.alive,timeout=15)

    def test_mismatched_demo_manager_cannot_start_in_real_mode(self):
        from src.power_supply_control.gui.power_sequencing import PowerSequencingDialog
        s=self.connect("COM35")
        self.dialog.example.click()
        real=PowerSequencingDialog(self.window,self.manager,demo=False)
        try:
            real.set_rows(self.dialog.rows())
            real.confirm.setChecked(True)
            self.assertFalse(real.run.isEnabled())
            real.start()
            self.assertFalse(real.active)
            self.assertFalse(s.profile_reserved)
            self.assertFalse(s.snapshot.state.output_enabled)
        finally:
            real.close()
            real.deleteLater()


    def test_normal_mode_requires_confirmation_and_runs_mixed_sessions(self):
        # Use the exact manager class selected in the normal application,
        # but substitute all transports so Windows CI never touches hardware.
        from src.power_supply_control.sessions import DeviceManager, SessionStatus
        from src.power_supply_control.gui.demo import DemoTransport
        from src.power_supply_control.gui.demo_n5700 import DemoN5700Transport
        from src.power_supply_control.transport.serial_transport import SerialSettings
        from src.power_supply_control.transport.ethernet_transport import EthernetSettings
        from src.power_supply_control.transport.dps150_transport import DPS150Settings, DPS150Transport
        from src.power_supply_control.transport.dps150_simulator import DPS150SimulatedSerial
        from src.power_supply_control.gui.power_sequencing import PowerSequencingDialog
        from src.power_supply_control.sequencing import Action, Phase, Target
        from src.power_supply_control.sequencing.editor import DraftRow
        manager=DeviceManager(transport_factory=DemoTransport,
                              ethernet_transport_factory=DemoN5700Transport,
                              dps150_transport_factory=lambda settings: DPS150Transport(
                                  settings, serial_factory=DPS150SimulatedSerial), poll_interval=.1)
        real=PowerSequencingDialog(self.window,manager,demo=False)
        wrong=PowerSequencingDialog(self.window,manager,demo=True)
        try:
            a=manager.connect(SerialSettings("COM35"),allow_remote=True,display=False,protect=True)
            b=manager.connect(EthernetSettings("192.0.2.1"),allow_remote=True,protect=True)
            u=manager.connect(DPS150Settings("COM29",response_timeout=.2,
                    open_settle_s=0,session_settle_s=0),allow_remote=True,poll_interval=.1)
            sessions=(a,b,u)
            self.wait(lambda:all(s.snapshot.status==SessionStatus.READY
                                 and not s.snapshot.verification_pending for s in sessions))
            real.show_for()
            self.assertTrue(real.confirm.isVisible())
            self.assertFalse(real.example.isVisible())
            ta,tb,tu=Target(a.session_id),Target(b.session_id),Target(u.session_id)
            rows=(DraftRow(Action.SET_VI,ta,voltage_v=1,current_limit_a=.1,delay_s=0),
                  DraftRow(Action.SET_VI,tb,voltage_v=2,current_limit_a=.1,delay_s=0),
                  DraftRow(Action.SET_VI,tu,voltage_v=1,current_limit_a=.1,delay_s=0),
                  DraftRow(Action.OUTPUT_ON,ta,delay_s=.1),
                  DraftRow(Action.OUTPUT_ON,tb,delay_s=.1),
                  DraftRow(Action.OUTPUT_ON,tu,delay_s=.1),
                  DraftRow(Action.WAIT_USER),
                  DraftRow(Action.OUTPUT_OFF,tu,delay_s=.05),
                  DraftRow(Action.OUTPUT_OFF,tb,delay_s=.05),
                  DraftRow(Action.OUTPUT_OFF,ta,delay_s=.05))
            real.set_rows(rows)
            wrong.refresh_devices()
            wrong.set_rows(rows)
            wrong.confirm.setChecked(True)
            self.assertFalse(wrong.run.isEnabled())
            wrong.start()
            self.assertFalse(wrong.active)
            self.assertFalse(real.run.isEnabled())
            real.start()
            self.assertFalse(real.active)
            self.assertTrue(all(not s.profile_reserved and not s.snapshot.state.output_enabled
                                for s in sessions))
            real.confirm.setChecked(True)
            real.cycles.setValue(2)
            self.assertFalse(real.confirm.isChecked())
            real.cycles.setValue(1)
            real.confirm.setChecked(True)
            self.assertTrue(real.run.isEnabled(),real.validation.text())
            real.run.click()
            self.wait(lambda:real.next_step.isEnabled(),timeout=15)
            self.assertTrue(all(s.snapshot.state.output_enabled for s in sessions))
            real.next_step.click()
            self.wait(lambda:real.last_result is not None,timeout=15)
            self.assertEqual(real.last_result.phase,Phase.COMPLETED,real.result.text())
            self.assertTrue(real.last_result.off_verified)
            self.assertFalse(real.confirm.isChecked())
            self.assertTrue(all(not s.profile_reserved and not s.snapshot.state.output_enabled
                                for s in sessions))
            real.confirm.setChecked(True)
            real.run.click()
            self.wait(lambda:real.next_step.isEnabled(),timeout=15)
            real.request_stop()
            self.wait(lambda:not real.active,timeout=15)
            self.assertEqual(real.last_result.phase,Phase.STOPPED,real.result.text())
            self.assertTrue(real.last_result.off_verified)
            self.assertTrue(all(not s.profile_reserved and not s.snapshot.state.output_enabled
                                for s in sessions))
        finally:
            real.stop_and_wait()
            if real.active:
                real.tick()
            real.close()
            wrong.close()
            manager.close(20)
            real.deleteLater()
            wrong.deleteLater()
            QTest.qWait(30)


    def test_reentrant_focus_during_row_selection_is_ignored(self):
        from PySide6.QtCore import QCoreApplication, QEvent
        from PySide6.QtGui import QFocusEvent
        from src.power_supply_control.sequencing import Action, Target
        from src.power_supply_control.sequencing.editor import DraftRow
        a=self.connect("COM35")
        self.dialog.set_rows(tuple(DraftRow(Action.SET_VI,Target(a.session_id),
                                           voltage_v=n+1,current_limit_a=.1,delay_s=0)
                                   for n in range(3)))
        table=self.dialog.table
        before=self.dialog.rows()
        calls=[]
        # Qt on Windows may deliver FocusIn during a synchronous current-cell
        # change. Inject exactly that event from another embedded editor.
        def nested_focus(*args):
            calls.append(args)
            if len(calls) == 1:
                QCoreApplication.sendEvent(self.dialog._editor_rows[0][2].lineEdit(),
                                           QFocusEvent(QEvent.Type.FocusIn))
        table.currentCellChanged.connect(nested_focus)
        try:
            self.dialog._select(1,2)
            self.assertEqual(table.currentRow(),1)
            self.assertEqual(len(calls),1)
            self.assertEqual(table.selectionModel().selectedRows()[0].row(),1)
            self.dialog._select(1,3)  # same row, no unnecessary focus churn
            self.assertEqual(len(calls),1)
            QCoreApplication.sendEvent(self.dialog._editor_rows[2][2].lineEdit(),
                                       QFocusEvent(QEvent.Type.FocusIn))
            self.assertEqual(table.currentRow(),2)
            self.assertEqual(len(calls),2)
            self.assertEqual(self.dialog.rows(),before)
        finally:
            table.currentCellChanged.disconnect(nested_focus)

    def test_table_wheel_scrolls_not_changes_device_action_or_number(self):
        from PySide6.QtCore import QCoreApplication, QPointF, Qt
        from PySide6.QtGui import QWheelEvent
        from src.power_supply_control.sequencing import Action, Target
        from src.power_supply_control.sequencing.editor import DraftRow
        a,b=self.connect("COM35"),self.connect("COM37")
        # More rows than the viewport; both devices are valid choices.
        self.dialog.set_rows(tuple(DraftRow(Action.SET_VI,Target(a.session_id),
                                           voltage_v=1,current_limit_a=.1,delay_s=0) for _ in range(40)))
        table=self.dialog.table
        bar=table.verticalScrollBar()
        self.dialog.resize(850,600)
        QTest.qWait(60)
        self.assertGreater(bar.maximum(),0)
        target,action,voltage,*_=self.dialog._editor_rows[0]
        for widget in (target,action,voltage,voltage.lineEdit()):
            table.scrollToTop()
            QTest.qWait(20)
            before=self.dialog.rows()
            point=widget.rect().center()
            event=QWheelEvent(QPointF(point),QPointF(widget.mapToGlobal(point)),QPoint(),QPoint(0,-120),
                              Qt.MouseButton.NoButton,Qt.KeyboardModifier.NoModifier,
                              Qt.ScrollPhase.NoScrollPhase,False)
            QCoreApplication.sendEvent(widget,event)
            QTest.qWait(30)
            self.assertGreater(bar.value(),0)
            self.assertEqual(self.dialog.rows(),before)
        self.assertIn(Target(b.session_id),target._targets)

    def test_wait_user_row_and_next_step(self):
        from src.power_supply_control.sequencing import Action, Phase, Target
        from src.power_supply_control.sequencing.editor import DraftRow
        s=self.connect("COM35")
        t=Target(s.session_id)
        self.dialog.set_rows((DraftRow(Action.SET_VI,t,voltage_v=1,current_limit_a=.1,delay_s=0),
                              DraftRow(Action.OUTPUT_ON,t,delay_s=0),
                              DraftRow(Action.WAIT_USER),
                              DraftRow(Action.OUTPUT_OFF,t,delay_s=0)))
        self.assertFalse(self.dialog._editor_rows[2][0].isEnabled())
        self.assertFalse(self.dialog._editor_rows[2][4].isEnabled())
        self.assertEqual(self.dialog.rows()[2].delay_s,0)
        self.assertTrue(self.dialog.preview.timeline.by_step)
        self.assertFalse(self.dialog.next_step.isEnabled())
        self.dialog.confirm.setChecked(True)
        self.assertTrue(self.dialog.run.isEnabled(),self.dialog.validation.text())
        self.dialog.run.click()
        self.wait(lambda:self.dialog.next_step.isEnabled())
        self.assertEqual(self.dialog.state.text(),Phase.WAITING_USER.value)
        self.assertEqual(self.dialog.preview.selected,2)
        QTest.qWait(300)
        self.assertTrue(s.snapshot.state.output_enabled)
        self.assertTrue(s.profile_reserved)
        self.assertEqual(self.window._sequence_archives, [])
        self.assertTrue(self.dialog.stop.isEnabled())
        self.dialog.next_step.click()
        self.assertFalse(self.dialog.next_step.isEnabled())
        self.wait(lambda:self.dialog.last_result is not None)
        self.assertEqual(self.dialog.last_result.phase,Phase.COMPLETED,self.dialog.result.text())
        self.assertTrue(self.dialog.last_result.off_verified)
        self.assertFalse(s.snapshot.state.output_enabled)
        self.assertFalse(self.dialog.next_step.isEnabled())

    def test_stop_while_waiting_for_user(self):
        from src.power_supply_control.sequencing import Action, Phase, Target
        from src.power_supply_control.sequencing.editor import DraftRow
        s=self.connect("COM35")
        t=Target(s.session_id)
        self.dialog.set_rows((DraftRow(Action.SET_VI,t,voltage_v=1,current_limit_a=.1,delay_s=0),
                              DraftRow(Action.OUTPUT_ON,t,delay_s=0),
                              DraftRow(Action.WAIT_USER),
                              DraftRow(Action.OUTPUT_OFF,t,delay_s=0)))
        self.dialog.confirm.setChecked(True)
        self.dialog.run.click()
        self.wait(lambda:self.dialog.next_step.isEnabled())
        self.dialog.stop.click()
        self.wait(lambda:self.dialog.last_result is not None)
        self.assertEqual(self.dialog.last_result.phase,Phase.STOPPED)
        self.assertTrue(self.dialog.last_result.off_verified)
        self.assertFalse(s.snapshot.state.output_enabled)
        self.assertFalse(self.dialog.next_step.isEnabled())


    def test_portable_save_load_and_explicit_reassignment(self):
        from src.power_supply_control.sequencing import Action,Target
        from src.power_supply_control.sequencing.editor import DraftRow
        a,b=self.connect("COM35"),self.connect("COM37")
        ta,tb=Target(a.session_id),Target(b.session_id)
        self.dialog.set_rows((DraftRow(Action.SET_VI,ta,voltage_v=1,current_limit_a=.1,delay_s=0),
                              DraftRow(Action.SET_VI,tb,voltage_v=2,current_limit_a=.2,delay_s=0),
                              DraftRow(Action.OUTPUT_ON,ta,delay_s=.1),
                              DraftRow(Action.OUTPUT_ON,tb,delay_s=.1),
                              DraftRow(Action.WAIT_USER,delay_s=0),
                              DraftRow(Action.OUTPUT_OFF,tb,delay_s=.1),
                              DraftRow(Action.OUTPUT_OFF,ta,delay_s=.1)))
        self.dialog.cycles.setValue(3)
        self.dialog.continuous.setChecked(True)
        self.dialog.record.setChecked(False)
        self.assertTrue(self.dialog.save_button.isEnabled())
        path=Path(self.directory.name)/"scenario.json"
        original=self.dialog.rows()
        names={a.session_id:"Core",b.session_id:"Aux"}
        document=self.dialog.save_scenario(path,role_names=names)
        self.assertNotIn(a.session_id,path.read_text(encoding="utf-8"))
        self.assertNotIn("COM35",path.read_text(encoding="utf-8"))
        self.assertIn("Core",self.dialog._editor_rows[0][0].currentText())
        self.assertIn("scenario.json",self.dialog.windowTitle())
        self.dialog.confirm.setChecked(True)
        self.assertTrue(self.dialog.run.isEnabled())
        with self.assertRaises(ValueError):
            self.dialog.load_scenario(path,{"S1":a.session_id,"S2":a.session_id})
        self.assertEqual(self.dialog.rows(),original)
        self.assertTrue(self.dialog.confirm.isChecked())
        self.dialog.record.setChecked(True)
        loaded=self.dialog.load_scenario(path,{"S1":b.session_id,"S2":a.session_id})
        self.assertFalse(self.dialog.record.isChecked())
        self.assertEqual(loaded,document)
        self.assertEqual(self.dialog.rows()[0].target,tb)
        self.assertEqual(self.dialog.rows()[1].target,ta)
        self.assertEqual(self.dialog.rows()[4].action,Action.WAIT_USER)
        self.assertTrue(self.dialog.continuous.isChecked())
        self.assertEqual(self.dialog.cycles.value(),3)
        self.assertFalse(self.dialog.confirm.isChecked())
        self.assertFalse(self.dialog.run.isEnabled())
        self.assertIn("Core",self.dialog._editor_rows[0][0].currentText())
        self.assertIn("COM37",self.dialog._editor_rows[0][0].currentText())
        self.assertFalse(a.snapshot.state.output_enabled or b.snapshot.state.output_enabled)
        self.assertFalse(a.profile_reserved or b.profile_reserved)
        self.assertEqual(self.dialog.save_scenario(path),document)
        self.dialog.cycles.setValue(5)
        self.assertIn("*",self.dialog.windowTitle())

    def test_mapping_dialog_requires_unique_explicit_compatible_assignments(self):
        from PySide6.QtWidgets import QDialogButtonBox
        from src.power_supply_control.gui.power_sequencing import ScenarioMappingDialog
        from src.power_supply_control.sequencing.editor import demo_draft,snapshot_specs,compile_draft
        from src.power_supply_control.sequencing.scenario_file import document_from_plan
        a,b,d=(self.connect(port) for port in ("COM35","COM37","COM39"))
        specs=snapshot_specs(self.manager)
        originals=tuple(s for s in specs if s.identifier in (a.session_id,b.session_id))
        document=document_from_plan(compile_draft(demo_draft(originals),originals),originals,1,False)
        dialog=ScenarioMappingDialog(self.dialog,document,specs)
        try:
            ok=dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)
            self.assertFalse(ok.isEnabled())
            choices=list(dialog.selectors.values())
            self.assertTrue(all(c.currentData() is None for c in choices))
            for combo in choices:
                index=combo.findData(d.session_id)
                self.assertGreater(index,0)
                self.assertFalse(combo.model().item(index).isEnabled())
                combo.setCurrentIndex(combo.findData(a.session_id))
            self.assertFalse(ok.isEnabled())
            choices[1].setCurrentIndex(choices[1].findData(b.session_id))
            self.assertTrue(ok.isEnabled(),dialog.issue.text())
            self.assertEqual(dialog.mapping(),{"S1":a.session_id,"S2":b.session_id})
        finally:
            dialog.close()
            dialog.deleteLater()

    def test_stale_runtime_binding_rejected_without_replacing_editor(self):
        from src.power_supply_control.sequencing.editor import demo_draft,snapshot_specs
        a=self.connect("COM35")
        self.dialog.set_rows(demo_draft(snapshot_specs(self.manager)))
        path=Path(self.directory.name)/"scenario.json"
        self.dialog.save_scenario(path)
        self.manager.disconnect("COM35")
        self.wait(lambda:not a.alive)
        b=self.connect("COM35")
        old=self.dialog.rows()
        with self.assertRaisesRegex(ValueError,"no longer connected"):
            self.dialog.load_scenario(path,{"S1":a.session_id})
        self.assertEqual(self.dialog.rows(),old)
        self.dialog.load_scenario(path,{"S1":b.session_id})
        self.assertTrue(all(row.target is None or row.target.instrument==b.session_id for row in self.dialog.rows()))
        self.assertFalse(self.dialog.confirm.isChecked())
