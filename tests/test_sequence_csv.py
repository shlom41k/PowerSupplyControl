"""Round-trip the full sequence archive, independent of Qt and instrument I/O."""
import csv
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from src.power_supply_control.recording import Recording
from src.power_supply_control.csv_recording import load_offline_csv, ImportCancelled
from src.power_supply_control.offline_analysis import CursorPoint, UserMarker
from src.power_supply_control.sequence_csv import (
    SEQUENCE_CSV_COLUMNS, CsvSequenceRecording, export_sequence_csv, load_sequence_csv,
)
from src.power_supply_control.sequencing.run_recording import SequenceRunRecording, SequenceAnnotation


class SequenceCsvTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)/"sequence.csv"
        def unit(port, channels=()):
            def channel(key):
                return SimpleNamespace(channel_id=key, channel_name=f"CH{key} · DDR",
                    recording=Recording(), snapshot=SimpleNamespace(identity=SimpleNamespace(model="E3648A")))
            return SimpleNamespace(session_id=port, settings=SimpleNamespace(port=port),
                channel_views=tuple(channel(k) for k in channels), recording=Recording(),
                snapshot=SimpleNamespace(identity=SimpleNamespace(model="E3645A")))
        a,b,c=unit("COM35"),unit("COM39",("1","2")),unit("LAN")
        # Channel 2 has no samples, but still belongs to the session.
        run=SequenceRunRecording("test-run",(a,b,c),lambda key: f"FPGA; {key}")
        t=1760000000.
        run.start(t)
        a.recording.append(t+.125,12.345,.25)
        a.recording.append(t+10.75,1.001,.5)
        a.recording.append(t+9.5,2.0,.5)
        b.channel_views[0].recording.append(t+.125,2.5,.25)
        c.recording.append(t+.25,60.,.001)
        run.mark(t+.1,"COM35","ON","Output ON confirmed")
        run.mark(t+.2,"COM39","ON","Both channels ON confirmed")
        for view in b.channel_views:
            event=view.recording.add_event(t+.5,"OVERVOLTAGE_PROTECTION",
                sample=(t+.125,2.5,.25,.625) if view.channel_id=="1" else None)
            view.recording.confirm_event(event,off_verified=False)
        run.mark(t+11,"COM39","OFF?","OFF NOT VERIFIED")
        run.mark(t+11,"COM35","OFF","Output OFF confirmed")
        run.finish(t+11,"FAILED")
        self.archive=run.archive("Тест; FPGA")
        self.annotations=tuple(SequenceAnnotation(s.key,UserMarker(
            CursorPoint.from_row(next(s.view.rows())),"voltage",label))
            for s,label in ((self.archive.series[0],'Включение SSD; "test"'),
                            (self.archive.series[1],"Включение DDR")))

    def test_roundtrip_exact_points_source_identity_events_annotations(self):
        export_sequence_csv(self.archive,self.path,user_markers=self.annotations)
        original=self.path.read_bytes()
        imported=load_offline_csv(self.path)
        self.assertIsInstance(imported,CsvSequenceRecording)
        a,b=self.archive,imported.archive
        self.assertEqual((a.run_id,a.name,a.started_at,a.finished_at,a.phase),
                         (b.run_id,b.name,b.started_at,b.finished_at,b.phase))
        self.assertEqual(a.count,b.count)
        self.assertEqual(a.bounds,b.bounds)
        self.assertEqual(len(b.series),4)
        for left,right in zip(a.series,b.series):
            self.assertEqual((left.instrument,left.channel,left.title,left.port,left.model,left.color_index,left.channel_index),
                             (right.instrument,right.channel,right.title,right.port,right.model,right.color_index,right.channel_index))
            self.assertEqual(list(left.view.rows()),list(right.view.rows()))
            self.assertEqual(left.view.events,right.view.events)
            self.assertFalse(right.view.running)
        semantic=lambda m:(m.timestamp,m.instrument,m.channel,m.caption,m.detail)
        self.assertEqual(list(map(semantic,a.markers)),list(map(semantic,b.markers)))
        self.assertEqual(imported.user_markers,self.annotations)
        self.assertEqual(self.path.read_bytes(),original)
        self.assertEqual(b.series[2].view.count,0)
        self.assertEqual(b.series[1].color_index,b.series[2].color_index)
        self.assertEqual([r[-1] for r in b.series[0].view.rows()],[1,2,3])

    def test_reexport_after_edit_and_delete(self):
        export_sequence_csv(self.archive,self.path,user_markers=self.annotations)
        original=load_sequence_csv(self.path)
        from dataclasses import replace
        changed=replace(original.user_markers[1],marker=replace(original.user_markers[1].marker,caption="DDR ready"))
        export_sequence_csv(original.archive,self.path,user_markers=[changed])
        new=load_sequence_csv(self.path)
        self.assertEqual(new.user_markers,(changed,))
        self.assertEqual(new.archive.count,original.archive.count)
        export_sequence_csv(new.archive,self.path,user_markers=[])
        self.assertFalse(load_sequence_csv(self.path).user_markers)

    def test_bad_marker_does_not_truncate_existing_file(self):
        export_sequence_csv(self.archive,self.path,user_markers=self.annotations)
        original=self.path.read_bytes()
        wrong=SequenceAnnotation(self.archive.series[0].key,
            UserMarker(CursorPoint(self.archive.started_at,99.,99.,99.),"power","Bad point"))
        with self.assertRaisesRegex(ValueError,"original recorded sample"):
            export_sequence_csv(self.archive,self.path,user_markers=[wrong])
        self.assertEqual(self.path.read_bytes(),original)
        self.assertEqual(list(self.path.parent.iterdir()),[self.path])

    def test_reject_bad_version_reference_and_unanchored_marker(self):
        export_sequence_csv(self.archive,self.path,user_markers=self.annotations)
        with self.path.open(encoding="utf-8-sig",newline="") as f:
            orig=list(csv.DictReader(f,delimiter=";"))
        for kind,field,value,error in (
                ("run","format_version","99","Unsupported"),
                ("source","color_index","-1","Invalid source"),
                ("measurement","instrument_id","missing","Unknown"),
                ("measurement","segment","0","Invalid segment"),
                ("event","instrument_id","missing","Unknown event"),
                ("user","marker_signal","wrong","Unknown signal"),
                ("user","voltage_v","999","original recorded sample")):
            with self.subTest(kind=kind,field=field):
                rows=[dict(r) for r in orig]
                next(r for r in rows if r["record_type"]==kind)[field]=value
                with self.path.open("w",encoding="utf-8-sig",newline="") as f:
                    writer=csv.DictWriter(f,fieldnames=SEQUENCE_CSV_COLUMNS,delimiter=";")
                    writer.writeheader();writer.writerows(rows)
                with self.assertRaisesRegex(ValueError,error):
                    load_offline_csv(self.path)

    def test_cancel_import(self):
        export_sequence_csv(self.archive,self.path)
        with self.assertRaises(ImportCancelled):
            load_offline_csv(self.path,cancelled=lambda:True)

    def test_many_samples_seal_blocks_and_keep_power(self):
        # File import keeps stored power rather than recomputing it.
        export_sequence_csv(self.archive,self.path)
        with self.path.open(encoding="utf-8-sig",newline="") as f:
            rows=list(csv.DictReader(f,delimiter=";"))
        sample=next(r for r in rows if r["record_type"]=="measurement")
        sample=dict(sample,power_w="123.456789")
        rows.extend(dict(sample) for _ in range(8200))
        with self.path.open("w",encoding="utf-8-sig",newline="") as f:
            w=csv.DictWriter(f,fieldnames=SEQUENCE_CSV_COLUMNS,delimiter=";")
            w.writeheader();w.writerows(rows)
        a=load_sequence_csv(self.path).archive.series[0]
        self.assertEqual(a.view.count,8203)
        self.assertEqual([b.count for b in a.view.blocks],[4096,4096,11])
        self.assertEqual(list(a.view.rows())[-1][3],123.456789)
