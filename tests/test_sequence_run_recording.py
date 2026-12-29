"""Headless shared measurement recording and event attribution."""
from types import SimpleNamespace
import unittest

from src.power_supply_control.recording import Recording
from src.power_supply_control.sequencing.run_recording import (
    SequenceRunRecording, combined_markers, visible_markers, label_keys, nearest_sample,
)


def owner(key, channels=()):
    def view(channel):
        return SimpleNamespace(channel_id=channel, channel_name=f"CH{channel}",
                               recording=Recording(), snapshot=SimpleNamespace(
                                   identity=SimpleNamespace(model="Demo")))
    return SimpleNamespace(session_id=key, settings=SimpleNamespace(port=key),
                           channel_views=tuple(view(ch) for ch in channels),
                           recording=Recording(), snapshot=SimpleNamespace(
                               identity=SimpleNamespace(model="Demo")))


class SequenceRunRecordingTests(unittest.TestCase):
    def test_independent_trace_through_manual_stop_and_clear(self):
        source = Recording()
        source.start()
        source.append(1, 9, 9)
        trace = source.attach_run_trace(100)
        source.append(99, 8, 8)
        source.append(100, 1, 2)
        source.stop()
        source.clear()
        source.append(101, 3, 4)
        event = source.add_event(101.5, "CC TIMEOUT", sample=(101, 3, 4, 12))
        source.confirm_event(event, off_verified=True)
        source.detach_run_trace(trace)
        source.append(102, 4, 5)
        self.assertEqual([tuple(row[:4]) for row in trace.view().rows()],
                         [(100, 1, 2, 2), (101, 3, 4, 12)])
        self.assertEqual(trace.view().events[0].off_verified, True)
        self.assertEqual(source.view().count, 0)
        self.assertFalse(trace.status()[0])
        second = source.attach_run_trace(103)
        source.append(104, 5, 6)
        source.detach_run_trace(second)
        self.assertEqual(trace.view().count, 2)
        self.assertEqual(second.view().count, 1)

    def test_multi_channel_colors_shared_fault_and_visibility(self):
        a, b = owner("a"), owner("b", ("1", "2"))
        run = SequenceRunRecording("test", (a,b), str)
        run.start(100)
        a.recording.append(101, 3, .1)
        for v in b.channel_views:
            v.recording.append(101, 2, .2)
            eid = v.recording.add_event(104, "OVERVOLTAGE_PROTECTION")
            v.recording.confirm_event(eid, off_verified=False)
        run.mark(102, "a", "ON", "a confirmed")
        run.mark(103, "b", "ON", "b common output confirmed")
        run.mark(105, "a", "OFF", "a confirmed")
        run.finish(106, "FAILED")
        state = run.state()
        self.assertEqual([s.color_index for s in state.series], [0,1,1])
        self.assertEqual([s.channel_index for s in state.series], [0,0,1])
        views = {s.key:s.recording.view() for s in state.series}
        markers = combined_markers(state, views)
        self.assertEqual([m.caption for m in markers], ["ON","ON","OVP","OFF"])
        fault = markers[2]
        self.assertEqual((fault.instrument,fault.channel), ("b",None))
        self.assertIn("OFF NOT VERIFIED", fault.detail)
        visible = visible_markers(markers, {("b","2")}, 100,106)
        self.assertEqual([m.caption for m in visible], ["ON","OVP"])
        labels = label_keys(markers,100,106,60)
        self.assertEqual(labels, {fault.key})
        self.assertTrue(all(not v.running and v.count==1 for v in views.values()))

    def test_archive_only_after_finish_and_exact_cursor_samples(self):
        first, second = owner("a"), owner("b")
        first.recording.start()
        first.recording.append(90, 99, 99)
        run = SequenceRunRecording("first", (first,second), str)
        self.assertIsNone(run.archive("Power Sequencing"))
        run.start(100)
        first.recording.append(100.2, 1.23456789, .125)
        second.recording.append(100.6, 3, .2)
        first.recording.append(101.2, 1.2345, .25)
        self.assertIsNone(run.archive("Power Sequencing"))
        run.mark(100.25,"a","ON","Confirmed")
        run.finish(102,"COMPLETED")
        archived = run.archive("Power Sequencing")
        self.assertEqual((archived.count, archived.bounds), (3, (100,102)))
        a, b = archived.series
        self.assertEqual(nearest_sample(a.view,100.3,100,102).voltage, 1.23456789)
        self.assertEqual(nearest_sample(b.view,100.3,100,102).timestamp, 100.6)
        self.assertIsNone(nearest_sample(a.view,100.3,100.4,100.9))
        first.recording.clear()
        first.recording.append(200,5,5)
        self.assertEqual(archived.count,3)
        self.assertEqual(nearest_sample(a.view,100.3,100,102).timestamp,100.2)
        next_run=SequenceRunRecording("second",(first,),str)
        next_run.start(201)
        first.recording.append(202,3,4)
        next_run.finish(203,"STOPPED")
        self.assertEqual(next_run.archive("Next").count,1)
        self.assertEqual(archived.count,3)

    def test_partial_attachment_rollback(self):
        a, b = owner("a"), owner("b")
        other = b.recording.attach_run_trace(0)
        run = SequenceRunRecording("test", (a,b), str)
        with self.assertRaises(RuntimeError):
            run.start(10)
        self.assertIsNone(run.state().started_at)
        # First owner has been released; existing attachment was not touched.
        attached = a.recording.attach_run_trace(11)
        self.assertTrue(other.status()[0])
        a.recording.detach_run_trace(attached)
        b.recording.detach_run_trace(other)

    def test_rejected_before_start(self):
        run = SequenceRunRecording("test", (owner("a"),), str)
        run.finish(100,"REJECTED")
        self.assertIsNone(run.state().started_at)
        self.assertEqual(run.state().series, ())
        self.assertEqual(run.state().phase, "REJECTED")
        self.assertIsNone(run.archive("Rejected"))
