"""Read-only parser for the seven-column PowerSupplyControl graph CSV."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
import csv

from src.power_supply_control.recording import (CSV_COLUMNS, EVENT_CSV_COLUMNS, PROTECTION_CSV_COLUMNS, ANNOTATED_CSV_COLUMNS,
    Recording, RecordingEvent, export_csv, graph_events, marker_caption, marker_label_ids)
from src.power_supply_control.csv_recording import load_csv, load_offline_csv, ImportCancelled
from src.power_supply_control.offline_analysis import CursorPoint, UserMarker


class CsvRecordingTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "recording.csv"

    def write(self, rows, header=CSV_COLUMNS):
        with self.path.open("w", encoding="utf-8-sig", newline="") as file:
            writer = csv.writer(file, delimiter=";")
            writer.writerow(header)
            writer.writerows(rows)

    def row(self, **overrides):
        fields = dict(zip(CSV_COLUMNS, ("COM35", "E3645A", "1",
                       "2026-12-18T14:00:00.012345+03:00", "12.003456", ".1278", "1.234567")))
        fields.update(overrides)
        return [fields[k] for k in CSV_COLUMNS]

    def test_export_import_preserves_source_samples_and_segments(self):
        rec = Recording()
        rec.start()
        rec.append(1760000000.125, 12.000023, .456789)
        rec.stop()
        rec.start()
        rec.append(1760000010.75, 5.12345, .98765)
        rec.append(1760000009.25, 2.34567, .76543)
        rec.stop()
        snapshot = rec.snapshot()
        export_csv(snapshot, self.path, model="E3645A", port="COM35")
        original = self.path.read_bytes()
        loaded = load_csv(self.path)
        self.assertEqual((loaded.model, loaded.port), ("E3645A", "COM35"))
        self.assertEqual(list(loaded.snapshot.rows()), list(snapshot.rows()))
        self.assertFalse(loaded.snapshot.running)
        self.assertEqual(self.path.read_bytes(), original)

    def test_sequence_markers_round_trip_without_fabricated_measurements(self):
        rec=Recording()
        generation,owned=rec.begin_sequence_capture(auto_start=True)
        self.assertTrue(owned)
        rec.sequence_marker(generation,1760000000.125,"SEQ abc · C1 S1 · FPGA Core · OUTPUT ON confirmed")
        rec.append(1760000000.25,1,.1)
        rec.sequence_marker(generation,1760000000.75,"SEQ abc · C1 S2 · Выход DDR; CH1 · OUTPUT OFF confirmed")
        rec.stop_sequence_capture(generation)
        snapshot=rec.snapshot()
        export_csv(snapshot,self.path,model="E3645A",port="COM35")
        loaded=load_csv(self.path).snapshot
        self.assertEqual(list(loaded.rows()),list(snapshot.rows()))
        self.assertEqual(loaded.events,snapshot.events)
        self.assertTrue(all(e.sample is None and e.off_verified is None for e in loaded.events))

    def test_marker_only_export_preserves_terminal_state_without_samples(self):
        rec=Recording()
        generation,_=rec.begin_sequence_capture(auto_start=True)
        rec.stop()
        rec.sequence_marker(generation,1760000000.125,"SEQ abc · FAILED",terminal=True)
        export_csv(rec.snapshot(),self.path,model="E3645A",port="COM35")
        snapshot=load_csv(self.path).snapshot
        self.assertEqual(snapshot.count,0)
        self.assertEqual(snapshot.events,rec.snapshot().events)

    def test_protection_and_sequence_markers_round_trip(self):
        rec=Recording()
        generation,_=rec.begin_sequence_capture(auto_start=True)
        rec.append(1760000000.25,12,.1)
        rec.sequence_marker(generation,1760000000.125,"SEQ abc · C1 S1 · OUTPUT ON confirmed")
        trip=rec.add_event(1760000000.5,"OVERVOLTAGE_PROTECTION",
                           sample=(1760000000.25,12.,.1,1.2))
        rec.confirm_event(trip,off_verified=True)
        trip2=rec.add_event(1760000000.75,"COMMUNICATION / VERIFICATION FAILURE")
        rec.confirm_event(trip2,off_verified=False)
        rec.add_event(1760000000.875,"CC TIMEOUT")
        rec.stop()
        original=rec.snapshot()
        export_csv(original,self.path,model="E3645A",port="COM35")
        loaded=load_csv(self.path).snapshot
        self.assertEqual(list(original.rows()),list(loaded.rows()))
        self.assertEqual(original.events,loaded.events)
        self.assertEqual([marker_caption(e) for e in loaded.events],["ON","OVP","COMM","CC"])
        with self.path.open(encoding="utf-8-sig") as file:
            self.assertEqual(tuple(next(csv.reader(file,delimiter=";"))),PROTECTION_CSV_COLUMNS)

    def test_legacy_stage6_csv_hides_nonessential_markers_without_changing_file(self):
        ts="2026-12-18T14:00:00.012345+03:00"
        reasons=("Sequence started","C1 S1 · SET V/I confirmed","C1 S2 · OUTPUT ON confirmed",
                 "C1 S3 · WAIT USER","Next step","C1 S4 · OUTPUT OFF confirmed","COMPLETED · all OFF confirmed")
        rows=[self.row()+["",""]]
        rows.extend(["COM35","E3645A","",ts,"","","","sequence","SEQ abc · "+reason]
                    for reason in reasons)
        self.write(rows,EVENT_CSV_COLUMNS)
        original=self.path.read_bytes()
        snap=load_csv(self.path).snapshot
        self.assertEqual(len(snap.events),7)
        self.assertEqual([marker_caption(e) for e in graph_events(snap.events)],["ON","OFF"])
        self.assertEqual(self.path.read_bytes(),original)
        export_csv(snap,self.path,model="E3645A",port="COM35")
        self.assertEqual(len(load_csv(self.path).snapshot.events),2)

    def test_marker_spacing_fault_priority_and_zoom(self):
        events=(RecordingEvent(1,10.0,"SEQ abc · OUTPUT ON confirmed",kind="sequence"),
                RecordingEvent(2,10.01,"SEQ abc · OUTPUT OFF confirmed",kind="sequence"),
                RecordingEvent(3,10.02,"CC TIMEOUT"),
                RecordingEvent(4,11.0,"SEQ abc · OUTPUT OFF confirmed",kind="sequence"))
        self.assertEqual(marker_label_ids(events,10,12,800),{3,4})
        self.assertEqual(marker_label_ids(events,10,10.03,800),{1,2,3})

    def test_protection_only_marker_file_and_invalid_metadata(self):
        rec=Recording()
        rec.start()
        trip=rec.add_event(1760000000,"OVERCURRENT_PROTECTION")
        rec.confirm_event(trip,off_verified=True)
        rec.stop()
        export_csv(rec.snapshot(),self.path,model="E3645A",port="COM35")
        self.assertEqual(load_csv(self.path).snapshot.events,rec.snapshot().events)
        row=["COM35","E3645A","","2026-12-18T14:00:00+03:00",
             "","","","protection","OCP","","maybe"]
        self.write([row],PROTECTION_CSV_COLUMNS)
        with self.assertRaisesRegex(ValueError,"Invalid OFF verification state"):
            load_csv(self.path)

    def test_offset_time_and_power_field_are_preserved(self):
        self.write([self.row(), self.row(segment="2", timestamp_local="2026-12-18T11:00:00.012345+00:00")])
        rows = list(load_csv(self.path).snapshot.rows())
        self.assertEqual(rows[0][0], rows[1][0])
        self.assertEqual(rows[0][1:4], (12.003456, .1278, 1.234567))
        self.assertEqual([r[4] for r in rows], [1., 2.])

    def test_reject_invalid_or_empty_files(self):
        for rows, error in (
            ([], "no measurement"),
            ([self.row()[:-1]], "Wrong number"),
            ([self.row(voltage_v="nan")], "Non-finite"),
            ([self.row(segment="0")], "Invalid segment"),
            ([self.row(timestamp_local="not-a-date")], "CSV line"),
            ([self.row(timestamp_local="2026-12-18T12:34:56")], "UTC offset"),
            ([self.row(), self.row(port="COM37")], "more than one instrument"),
            ([self.row(current_a="1e50")], "supported graph range"),
        ):
            with self.subTest(error=error):
                self.write(rows)
                with self.assertRaisesRegex(ValueError, error):
                    load_csv(self.path)
        self.write([], header=("a", "b"))
        with self.assertRaisesRegex(ValueError, "Invalid CSV header"):
            load_csv(self.path)

    def test_user_markers_round_trip_with_events_and_copy(self):
        rec=Recording()
        generation,_=rec.begin_sequence_capture(auto_start=True)
        rec.append(1760000000.25,12,.1)
        rec.append(1760000000.75,3,.2)
        rec.sequence_marker(generation,1760000000.125,"SEQ abc · OUTPUT ON confirmed")
        trip=rec.add_event(1760000000.5,"OVERVOLTAGE_PROTECTION")
        rec.confirm_event(trip,off_verified=True)
        rec.stop()
        snapshot=rec.snapshot()
        rows=list(snapshot.rows())
        markers=(UserMarker(CursorPoint.from_row(rows[0]),"current",'Включение SSD; "A"'),
                 UserMarker(CursorPoint.from_row(rows[1]),"power","DDR ready"))
        export_csv(snapshot,self.path,model="E3645A",port="COM35",user_markers=markers)
        original=self.path.read_bytes()
        loaded=load_offline_csv(self.path)
        self.assertEqual(loaded.user_markers,markers)
        self.assertEqual(list(loaded.snapshot.rows()),rows)
        self.assertEqual(loaded.snapshot.events,snapshot.events)
        self.assertEqual(self.path.read_bytes(),original)
        with self.path.open(encoding="utf-8-sig") as f:
            self.assertEqual(tuple(next(csv.reader(f,delimiter=";"))),ANNOTATED_CSV_COLUMNS)
        # Removing every annotation restores the smallest compatible header.
        export_csv(loaded.snapshot,self.path,model=loaded.model,port=loaded.port)
        self.assertFalse(load_csv(self.path).user_markers)
        with self.path.open(encoding="utf-8-sig") as f:
            self.assertEqual(tuple(next(csv.reader(f,delimiter=";"))),PROTECTION_CSV_COLUMNS)

    def test_invalid_annotation_preserves_existing_output(self):
        self.write([self.row()])
        original=self.path.read_bytes()
        loaded=load_csv(self.path)
        bad=UserMarker(CursorPoint(1760000000,99.,99.,99.),"voltage","Not a sample")
        with self.assertRaisesRegex(ValueError,"original recorded sample"):
            export_csv(loaded.snapshot,self.path,model=loaded.model,port=loaded.port,user_markers=[bad])
        self.assertEqual(self.path.read_bytes(),original)
        self.assertEqual(list(self.path.parent.iterdir()),[self.path])

    def test_import_rejects_non_sample_annotation(self):
        t="2026-12-18T14:00:00.012345+03:00"
        rows=[self.row()+[""]*5,
              ["COM35","E3645A","",t,"999",".1278","1.234567","user","bad","","","current"]]
        self.write(rows,ANNOTATED_CSV_COLUMNS)
        with self.assertRaisesRegex(ValueError,"original recorded sample"):
            load_offline_csv(self.path)

    def test_cancel_import(self):
        self.write([self.row()])
        with self.assertRaises(ImportCancelled):
            load_csv(self.path, cancelled=lambda: True)
