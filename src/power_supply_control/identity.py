from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class DeviceIdentity:
    manufacturer: str
    model: str
    serial_number: str
    firmware_version: str

    @classmethod
    def parse(cls, response: str) -> "DeviceIdentity":
        fields = [part.strip() for part in response.strip().split(",")]
        if len(fields) != 4 or not all(fields):
            raise ValueError("Invalid *IDN? response: expected four non-empty fields.")
        manufacturer, model, serial, firmware = fields
        return cls(manufacturer, model.upper(), serial, firmware)
