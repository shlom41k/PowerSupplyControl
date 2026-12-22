"""Demo routing only: use the same identification and session path as real devices."""
from .gui.demo_e3648 import DEMO_DUAL_PORT, DemoE3648Transport
from .sessions import DeviceManager

class DemoMultiDeviceManager(DeviceManager):
    def __init__(self, *, transport_factory, **kwargs):
        def factory(settings):
            if settings.port == DEMO_DUAL_PORT:
                return DemoE3648Transport(settings)
            return transport_factory(settings)
        super().__init__(transport_factory=factory, **kwargs)
