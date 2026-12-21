"""Capability registry and driver compatibility regressions (no real hardware)."""
import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from src.power_supply_control.drivers.factory import create_driver
from src.power_supply_control.identity import DeviceIdentity
from src.power_supply_control.registry import DeviceRegistry, UnsupportedDevice


def identity(model):
    return DeviceIdentity("Agilent Technologies", model, "0", "1.0")


def fixture():
    return {
        "manufacturers": ["Agilent Technologies"],
        "family_capabilities": {
            "DEMO_FUTURE": {
                "memory_names": False, "display_text": False, "beep": False,
                "ovp": False, "ocp": False, "cc_timeout": True,
            },
        },
        "devices": {
            "FUTURE_TWO_CHANNEL": {
                "family": "DEMO_FUTURE", "storage_depth": 0,
                "channels": [
                    {"id": "CH1", "ranges": {"FIXED": {"voltage_max": 12, "current_max": 3}}},
                    {"id": "CH2", "ranges": {"FIXED": {"voltage_max": 24, "current_max": 1}}},
                ],
            },
        },
    }


class CapabilityTests(unittest.TestCase):
    def registry_from(self, payload):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name)/"devices.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return DeviceRegistry(path)

    def test_current_models_keep_original_limits_and_features(self):
        expected = {
            "E3640A": (8, 3, 20, 1.5),
            "E3641A": (35, .8, 60, .5),
            "E3642A": (8, 5, 20, 2.5),
            "E3643A": (35, 1.4, 60, .8),
            "E3644A": (8, 8, 20, 4),
            "E3645A": (35, 2.2, 60, 1.3),
            "E3632A": (15, 7, 30, 4),
            "E3633A": (8, 20, 20, 10),
            "E3634A": (25, 7, 50, 4),
        }
        registry = DeviceRegistry()
        for model, limits in expected.items():
            with self.subTest(model=model):
                profile = registry.resolve(identity(model))
                cap = profile.capabilities
                self.assertEqual(profile.channel_count, 1)
                self.assertEqual(profile.primary_channel.identifier, "1")
                self.assertEqual(profile.primary_channel.limits("LOW") + profile.primary_channel.limits("HIGH"), limits)
                self.assertEqual((profile.low_voltage, profile.low_current, profile.high_voltage, profile.high_current), limits)
                self.assertTrue(profile.primary_channel.switchable_range)
                self.assertTrue(cap.display_text and cap.beep and cap.ovp and cap.cc_timeout)
                self.assertEqual(cap.ocp, model.startswith("E363"))
                self.assertEqual(cap.memory_names, model.startswith("E364"))
                self.assertEqual(cap.memory_slots, 5 if model.startswith("E364") else 3)
                transport = Mock()
                driver = create_driver(transport, profile)
                self.assertEqual(driver.supports_ocp, cap.ocp)
                self.assertEqual(driver.supports_memory_names, cap.memory_names)
                self.assertEqual(transport.mock_calls, [])

    def test_fixed_range_and_multiple_channel_limits_without_driver(self):
        profile = self.registry_from(fixture()).resolve(identity("FUTURE_TWO_CHANNEL"))
        self.assertEqual(profile.channel_count, 2)
        self.assertFalse(profile.capabilities.has_memory)
        self.assertFalse(profile.capabilities.display_text)
        self.assertFalse(profile.capabilities.hardware_protection)
        self.assertFalse(profile.channel("CH1").switchable_range)
        self.assertEqual(profile.channel("CH1").limits("FIXED"), (12, 3))
        self.assertEqual(profile.channel("CH2").limits("FIXED"), (24, 1))
        with self.assertRaises(ValueError):
            profile.channel("CH3")
        with self.assertRaises(ValueError):
            profile.channel("CH1").limits("HIGH")
        transport = Mock()
        with self.assertRaises(UnsupportedDevice):
            create_driver(transport, profile)
        self.assertEqual(transport.mock_calls, [])

    def test_current_driver_refuses_incompatible_capabilities_and_channels(self):
        profile = DeviceRegistry().resolve(identity("E3645A"))
        cap = profile.capabilities
        for incompatible in (
            replace(profile, channels=(profile.primary_channel, replace(profile.primary_channel, identifier="2"))),
            replace(profile, capabilities=replace(cap, ovp=False)),
            replace(profile, capabilities=replace(cap, ocp=True)),
            replace(profile, capabilities=replace(cap, memory_slots=0)),
            replace(profile, model="UNSUPPORTED"),
        ):
            transport = Mock()
            with self.assertRaises(UnsupportedDevice):
                create_driver(transport, incompatible)
            self.assertEqual(transport.mock_calls, [])

    def test_invalid_registry_values_fail_closed(self):
        for change in ("duplicate", "negative", "nan", "non_boolean", "missing_range", "bad_memory"):
            data = fixture()
            device = data["devices"]["FUTURE_TWO_CHANNEL"]
            if change == "duplicate":
                device["channels"][1]["id"] = "CH1"
            elif change == "negative":
                device["channels"][0]["ranges"]["FIXED"]["voltage_max"] = -1
            elif change == "nan":
                device["channels"][0]["ranges"]["FIXED"]["current_max"] = float("nan")
            elif change == "non_boolean":
                data["family_capabilities"]["DEMO_FUTURE"]["beep"] = "false"
            elif change == "missing_range":
                device["channels"][0]["ranges"] = {}
            else:
                device["storage_depth"] = -1
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.registry_from(data)

    def test_per_model_capability_overrides(self):
        data = fixture()
        data["devices"]["FUTURE_TWO_CHANNEL"]["capabilities"] = {"beep": True}
        profile = self.registry_from(data).resolve(identity("FUTURE_TWO_CHANNEL"))
        self.assertTrue(profile.capabilities.beep)
        self.assertFalse(profile.capabilities.display_text)
