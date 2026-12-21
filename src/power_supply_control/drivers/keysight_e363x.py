from .keysight_scpi import KeysightScpiDriver


class KeysightE363xDriver(KeysightScpiDriver):
    """E3632A, E3633A and E3634A single-output instruments."""

    supported_models = frozenset(('E3632A', 'E3633A', 'E3634A'))
    display_max_chars = 12
    fault_bits = {
        16: "OVERTEMPERATURE",
        512: "OVERVOLTAGE_PROTECTION",
        1024: "OVERCURRENT_PROTECTION",
    }
