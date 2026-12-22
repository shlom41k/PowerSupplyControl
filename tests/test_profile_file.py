"""Portable profile format tests: no Qt or actual transport required."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from src.power_supply_control.sequencing.custom import ProfileRow
from src.power_supply_control.sequencing.profile_file import (
    ProfileDocument, POWER_CYCLING, CUSTOM_PROFILE, FORMAT, VERSION, MAX_FILE_BYTES,
    encode_profile, decode_profile, read_profile, write_profile,
)


def on(v=1.234567, a=.123456, seconds=.123):
    return ProfileRow(True, seconds, ((None, v, a),))


def dual(v1=1., v2=2., seconds=.1):
    return ProfileRow(True, seconds, (("1", v1, .1), ("2", v2, .2)))


OFF = ProfileRow(False, .1)


def cycle():
    return ProfileDocument(POWER_CYCLING, (None,), 123, False, True, (on(), OFF))


class ProfileFileTests(unittest.TestCase):
    def change(self, function, expected=None):
        data = json.loads(encode_profile(cycle()))
        function(data)
        encoded = json.dumps(data).encode()
        if expected is None:
            with self.assertRaises(ValueError):
                decode_profile(encoded)
        else:
            with self.assertRaisesRegex(ValueError, expected):
                decode_profile(encoded)

    def test_round_trip_all_modes_and_channel_layouts(self):
        documents = [
            cycle(),
            ProfileDocument(POWER_CYCLING, ("1", "2"), 10, True, False, (dual(), OFF)),
            ProfileDocument(CUSTOM_PROFILE, (None,), 3, False, False, (OFF, on(), on(2), OFF)),
            ProfileDocument(CUSTOM_PROFILE, ("1", "2"), 9999, True, True,
                            (dual(1, 2), OFF, dual(2, 3), OFF)),
        ]
        for doc in documents:
            with self.subTest(doc=doc):
                encoded = encode_profile(doc)
                self.assertEqual(doc, decode_profile(encoded))
                self.assertEqual(doc, decode_profile(b"\xef\xbb\xbf" + encoded))
                payload = json.loads(encoded)
                self.assertEqual(payload["format"], FORMAT)
                self.assertEqual(payload["version"], VERSION)
                self.assertNotIn("session_id", payload)
                self.assertNotIn("port", payload)
                self.assertNotIn("protection", payload)

    def test_channel_ids_not_array_order(self):
        row = ProfileRow(True, 1, (("2", 2, .2), ("1", 1, .1)))
        doc = ProfileDocument(POWER_CYCLING, ("1", "2"), 1, False, True, (row, OFF))
        self.assertEqual(doc.rows[0].values, (("1", 1., .1), ("2", 2., .2)))
        self.assertEqual(doc, decode_profile(encode_profile(doc)))

    def test_atomic_save_and_unicode_filename(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "Тест питания.json"
            self.assertEqual(write_profile(path, cycle()), path)
            self.assertEqual(read_profile(path), cycle())
            new = ProfileDocument(CUSTOM_PROFILE, (None,), 1, True, False, (on(2), OFF))
            write_profile(path, new)
            self.assertEqual(read_profile(path), new)
            self.assertEqual(list(Path(root).iterdir()), [path])

    def test_failed_atomic_replacement_preserves_old_file(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "profile.json"
            write_profile(path, cycle())
            old = path.read_bytes()
            with patch("src.power_supply_control.sequencing.profile_file.os.replace",
                       side_effect=OSError("injected error")):
                with self.assertRaises(OSError):
                    write_profile(path, ProfileDocument(CUSTOM_PROFILE, (None,), 1, False, False, (on(2),)))
            self.assertEqual(path.read_bytes(), old)
            self.assertEqual(list(Path(root).iterdir()), [path])

    def test_bad_version_and_format(self):
        for version in (0, 2, True, "1", 1.0):
            with self.subTest(version=version):
                self.change(lambda d: d.update(version=version), "version")
        self.change(lambda d: d.update(format="other"), "Not a PowerSupplyControl")
        self.change(lambda d: d.pop("format"), "Not a PowerSupplyControl")

    def test_missing_unknown_fields_and_duplicate_keys(self):
        self.change(lambda d: d.pop("record_graphs"))
        self.change(lambda d: d.update(session_id="unknown"))
        self.change(lambda d: d["steps"][0].update(command="OUTP ON"))
        self.change(lambda d: d["steps"][0]["settings"][0].update(protection=False))
        original = encode_profile(cycle())
        with self.assertRaisesRegex(ValueError, "Duplicate JSON field"):
            decode_profile(original.replace(b'"version": 1', b'"version": 1, "version": 2'))

    def test_invalid_json_and_size(self):
        for invalid in (b"", b"not json", b"{}", b"[]", b"\xff", b'{"version":',
                        b" " * (MAX_FILE_BYTES+1), b"["*2000 + b"]"*2000):
            with self.subTest(data=invalid[:20]), self.assertRaises(ValueError):
                decode_profile(invalid)

    def test_wrong_cycles_and_boolean_values(self):
        for count in (0, -1, 1_000_001, True, 1.0, "5"):
            with self.subTest(count=count):
                self.change(lambda d: d.update(cycles=count), "Cycles")
        self.change(lambda d: d.update(continuous=1), "Boolean")
        self.change(lambda d: d.update(record_graphs="true"), "Boolean")
        self.change(lambda d: d["steps"][0].update(output_enabled=1), "ON or OFF")

    def test_invalid_step_lengths_and_mode(self):
        for seconds in (0, -.1, .0001, 86401, True, "1"):
            with self.subTest(seconds=seconds):
                self.change(lambda d: d["steps"][0].update(duration_s=seconds))
        self.change(lambda d: d["steps"][0].update(duration_s=.1234), "3 decimal")
        self.change(lambda d: d.update(steps=[]))
        self.change(lambda d: d.update(steps=d["steps"]*51))
        self.change(lambda d: d.update(profile_type="something"))
        self.change(lambda d: d.update(steps=[d["steps"][1], d["steps"][0]]), "Power Cycling")

    def test_reject_invalid_settings_and_non_finite(self):
        for voltage in (-1, True, "1", float("nan"), float("inf"), 1.0000001):
            with self.subTest(voltage=voltage):
                self.change(lambda d: d["steps"][0]["settings"][0].update(voltage_v=voltage))
        self.change(lambda d: d["steps"][0]["settings"][0].update(current_limit_a=-1))
        self.change(lambda d: d["steps"][0]["settings"][0].update(current_limit_a=.0000001), "6 decimal")
        self.change(lambda d: d["steps"][1].update(settings=d["steps"][0]["settings"]))
        self.change(lambda d: d["steps"][0].update(settings=[]))
        self.change(lambda d: d["steps"][0]["settings"][0].update(channel="2"))
        self.change(lambda d: d.update(channels=["1", "2"]))
        self.change(lambda d: d.update(channels=["7"]))

    def test_reject_illegal_dual_transitions_and_repeat_boundary(self):
        for rows in ((dual(1, 2), dual(2, 3), OFF), (dual(1, 2), OFF, dual(2, 3))):
            with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, "OFF step"):
                ProfileDocument(CUSTOM_PROFILE, ("1", "2"), 2, False, True, rows)
        good = ProfileDocument(CUSTOM_PROFILE, ("1", "2"), 1, False, True,
                               (dual(1, 2), OFF, dual(2, 3)))
        data = json.loads(encode_profile(good))
        data["continuous"] = True
        with self.assertRaisesRegex(ValueError, "OFF step"):
            decode_profile(json.dumps(data).encode())

    def test_compatibility_checks_every_row_and_channel_without_clamp(self):
        document = ProfileDocument(CUSTOM_PROFILE, ("1", "2"), 3, True, False,
                                   (dual(1, 2), OFF, dual(3, 4), OFF))
        document.check_limits({"1": (3, .1), "2": (4, .2)})
        with self.assertRaisesRegex(ValueError, "channel layout"):
            document.check_limits({None: (100, 100)})
        with self.assertRaisesRegex(ValueError, "Step 3, CH2"):
            document.check_limits({"1": (3, .1), "2": (3.99, .2)})
        with self.assertRaisesRegex(ValueError, "Step 1, CH1"):
            document.check_limits({"1": (3, .09), "2": (4, .2)})

    def test_maximum_profile_is_bounded_and_lossless(self):
        document = ProfileDocument(CUSTOM_PROFILE, ("1", "2"), 1_000_000, False, True,
                                   (dual(60, 60, 86400), OFF)*50)
        data = encode_profile(document)
        self.assertLess(len(data), MAX_FILE_BYTES)
        self.assertEqual(decode_profile(data), document)


if __name__ == "__main__":
    unittest.main()
