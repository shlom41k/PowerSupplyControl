from dataclasses import dataclass
import re


# Series N5700 User's Guide: the final logical IDN field contains two
# comma-separated revisions (firmware and power-supply revision).
_N5700_MODEL = re.compile(r"N57(?:4[1-9]|5[0-2]|6[1-9]|7[0-2])A")


@dataclass(frozen=True, slots=True)
class DeviceIdentity:
    manufacturer: str
    model: str
    serial_number: str
    firmware_version: str

    @classmethod
    def parse(cls, response: str) -> "DeviceIdentity":
        fields = [part.strip() for part in response.strip().split(",")]
        if len(fields) == 5 and _N5700_MODEL.fullmatch(fields[1].upper()) and all(fields):
            manufacturer, model, serial, firmware, supply_revision = fields
            return cls(manufacturer, model.upper(), serial, f"{firmware},{supply_revision}")
        if len(fields) != 4 or not all(fields):
            # Include a bounded, escaped original reply so GUI and CLI
            # diagnostics reveal unexpected formats instead of hiding them.
            preview = repr(response[:512]) + ("…" if len(response) > 512 else "")
            raise ValueError(
                "Invalid *IDN? response: expected four non-empty fields "
                "(or five for N5700 with two revisions). "
                f"Received {len(fields)} fields. Reply: {preview}"
            )
        manufacturer, model, serial, firmware = fields
        return cls(manufacturer, model.upper(), serial, firmware)
