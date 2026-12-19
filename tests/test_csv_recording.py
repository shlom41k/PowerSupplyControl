"""Read-only parser for the seven-column PowerSupplyControl graph CSV."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
import csv

from src.power_supply_control.recording import CSV_COLUMNS, Recording, export_csv
from src.power_supply_control.csv_recording import load_csv, ImportCancelled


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

    def test_cancel_import(self):
        self.write([self.row()])
        with self.assertRaises(ImportCancelled):
            load_csv(self.path, cancelled=lambda: True)
