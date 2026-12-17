from .keysight_scpi import KeysightScpiDriver


class KeysightE364xDriver(KeysightScpiDriver):
    """E3640A–E3645A single-output instruments."""

    display_max_chars = 11
    fault_bits = {
        16: "OVERTEMPERATURE",
        512: "OVERVOLTAGE_PROTECTION",
    }
