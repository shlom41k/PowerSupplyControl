from ..registry import DeviceProfile, UnsupportedDevice
from ..transport.base import Transport
from .base import PowerSupplyDriver
from .keysight_e363x import KeysightE363xDriver
from .keysight_e364x import KeysightE364xDriver
from .keysight_n5700 import KeysightN5700Driver


def create_driver(transport: Transport, profile: DeviceProfile) -> PowerSupplyDriver:
    if profile.family == "N5700":
        cap = profile.capabilities
        if (profile.model not in KeysightN5700Driver.supported_models or profile.channel_count != 1
                or tuple(r.name for r in profile.primary_channel.ranges) != ("FIXED",)
                or cap.has_memory or cap.memory_names or cap.display_text or cap.beep
                or not (cap.ovp and cap.ocp and cap.cc_timeout)):
            raise UnsupportedDevice(f"Profile {profile.model} is incompatible with the N5700 driver")
        return KeysightN5700Driver(transport, profile)
    drivers = {
        "E363xA": KeysightE363xDriver,
        "E364xA": KeysightE364xDriver,
    }
    try:
        driver_type = drivers[profile.family]
    except KeyError as exc:
        raise UnsupportedDevice(f"No driver for {profile.family}") from exc
    # The two existing drivers implement only the established single-output
    # protocols. A registry entry alone must never enable new hardware.
    cap = profile.capabilities
    names = {item.name for item in profile.primary_channel.ranges}
    if (profile.model not in driver_type.supported_models or profile.channel_count != 1
            or names != {"LOW", "HIGH"}
            or not (cap.has_memory and cap.display_text and cap.beep and cap.ovp and cap.cc_timeout)
            or cap.ocp != (profile.family == "E363xA")
            or cap.memory_names != (profile.family == "E364xA")):
        raise UnsupportedDevice(f"Profile {profile.model} is incompatible with the {profile.family} driver")
    return driver_type(transport, profile)
