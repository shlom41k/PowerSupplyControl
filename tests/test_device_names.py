"""Persistent, transport-independent display labels."""
import json
import unittest

from src.power_supply_control.device_names import (
    DeviceNames, instrument_key, normalize_name, usable_serial, MAX_NAME_LENGTH,
)
from src.power_supply_control.identity import DeviceIdentity
from src.power_supply_control.transport.base import ConnectionInterface


def identity(serial="0", model="E3645A", manufacturer="Agilent Technologies"):
    return DeviceIdentity(manufacturer, model, serial, "2.4")


class DeviceNameTests(unittest.TestCase):
    def test_serial_follows_instrument_not_com_port(self):
        names = DeviceNames()
        names.set(identity("MY1234"), "COM35", "FPGA Core")
        self.assertEqual(names.get(identity("my1234", manufacturer="Keysight Technologies"),
                                   "COM37"), "FPGA Core")
        self.assertIsNone(names.get(identity("MY1235"), "COM35"))
        self.assertIsNone(names.get(identity("MY1234", model="E3634A"), "COM35"))

    def test_placeholders_use_port_and_model(self):
        for serial in ("0", "000", "N/A", "UNKNOWN", "NONE", "---", "N.A."):
            self.assertFalse(usable_serial(identity(serial)), serial)
        names = DeviceNames()
        names.set(identity(), "COM35", "FPGA AUX")
        self.assertIsNone(names.get(identity(), "COM37"))
        self.assertIsNone(names.get(identity(model="E3634A"), "COM35"))
        self.assertEqual(names.get(identity(), "COM35"), "FPGA AUX")
        self.assertEqual(names.get(identity("N/A"), "COM35"), "FPGA AUX")
        self.assertNotEqual(instrument_key(identity(), "COM35"),
                            instrument_key(identity(), "COM35", ConnectionInterface.ETHERNET))

    def test_unicode_validation_reset_and_roundtrip(self):
        self.assertIsNone(normalize_name("  "))
        self.assertEqual(normalize_name("  Питание FPGA  "), "Питание FPGA")
        for value in ("a"* (MAX_NAME_LENGTH+1), "a\nb", "a\x00b", "a\u202eb", 123):
            with self.assertRaises(ValueError):
                normalize_name(value)
        names = DeviceNames()
        names.set(identity(), "COM35", "Питание FPGA")
        names.set(identity(), "COM37", "Питание FPGA")
        restored = DeviceNames(names.serialize())
        self.assertEqual(restored.get(identity(), "COM35"), "Питание FPGA")
        self.assertEqual(restored.get(identity(), "COM37"), "Питание FPGA")
        restored.set(identity(), "COM35", "")
        self.assertIsNone(DeviceNames(restored.serialize()).get(identity(), "COM35"))
        self.assertEqual(restored.get(identity(), "COM37"), "Питание FPGA")

    def test_corrupt_entries_do_not_remove_valid_names(self):
        key = instrument_key(identity(), "COM35")
        names = DeviceNames(json.dumps({key: "Main Board", "invalid": "bad", "[]": 2}))
        self.assertTrue(names.load_error)
        self.assertEqual(names.get(identity(), "COM35"), "Main Board")
        self.assertTrue(DeviceNames("{").load_error)
