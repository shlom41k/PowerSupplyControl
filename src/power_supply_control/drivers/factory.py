from ..registry import DeviceProfile, UnsupportedDevice
from ..transport.base import Transport
from .base import PowerSupplyDriver
from .keysight_e363x import KeysightE363xDriver
from .keysight_e364x import KeysightE364xDriver


def create_driver(transport: Transport, profile: DeviceProfile) -> PowerSupplyDriver:
    drivers = {
        "E363xA": KeysightE363xDriver,
        "E364xA": KeysightE364xDriver,
    }
    try:
        driver_type = drivers[profile.family]
    except KeyError as exc:
        raise UnsupportedDevice(f"No driver for {profile.family}") from exc
    return driver_type(transport, profile)
