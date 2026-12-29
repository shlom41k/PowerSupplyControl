"""FNIRSI DPS-150 binary codec, validated on firmware V1.2 (28 Dec 2026).

This is not SCPI. Stage 4.2 adds the five threshold writes confirmed on
V1.2 / DF V1.0 in the Stage 4.1 bench trace; Stage 4.4A confirms memory writes.
Register names for fault types are provisional until hardware fault tests.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import IntEnum
from math import isfinite
import struct

TX_HEADER, RX_HEADER = 0xF1, 0xF0
GET, SET, SESSION = 0xA1, 0xB1, 0xC1
USB_VID_PID = (0x2E3C, 0x5740)
SNAPSHOT_SIZE = 139
PROTECTION_CODES = ("OK", "OVP", "OCP", "OPP", "OTP", "LVP", "REP")


class ProtocolError(ValueError):
    pass


class Register(IntEnum):
    MODEL = 0xDE
    VERSION_DF = 0xDF
    FIRMWARE = 0xE0
    SNAPSHOT = 0xFF
    VOLTAGE = 0xC1
    CURRENT = 0xC2
    M1_V = 0xC5
    M1_I = 0xC6
    M2_V = 0xC7
    M2_I = 0xC8
    M3_V = 0xC9
    M3_I = 0xCA
    M4_V = 0xCB
    M4_I = 0xCC
    M5_V = 0xCD
    M5_I = 0xCE
    M6_V = 0xCF
    M6_I = 0xD0
    OVP = 0xD1
    OCP = 0xD2
    OPP = 0xD3
    OTP = 0xD4
    LVP = 0xD5
    OUTPUT = 0xDB
    MEASUREMENTS = 0xC3
    INPUT_V = 0xC0
    TEMPERATURE = 0xC4
    LIMIT_V = 0xE2
    LIMIT_I = 0xE3


READ_REGISTERS = frozenset((Register.MODEL, Register.VERSION_DF, Register.FIRMWARE, Register.SNAPSHOT))


@dataclass(frozen=True, slots=True)
class ProtectionField:
    register: Register
    name: str
    label: str
    unit: str
    maximum: float


# Positive thresholds only; zero/disable semantics not tested on the instrument.
PROTECTION_FIELDS = (
    ProtectionField(Register.OVP, "ovp_v", "OVP", "V", 30.0),
    ProtectionField(Register.OCP, "ocp_a", "OCP", "A", 5.1),
    ProtectionField(Register.OPP, "opp_w", "OPP", "W", 150.0),
    ProtectionField(Register.OTP, "otp_c", "OTP", "°C", 99.0),
    ProtectionField(Register.LVP, "lvp_v", "LVP", "V", 30.0),
)
PROTECTION_REGISTERS = {p.register: p for p in PROTECTION_FIELDS}
PRESET_REGISTERS = {Register(0xC5 + 2*(n-1) + j): (n, j)
                    for n in range(1, 7) for j in (0, 1)}
WRITE_REGISTERS = frozenset((Register.VOLTAGE, Register.CURRENT, Register.OUTPUT,
                             *PRESET_REGISTERS, *PROTECTION_REGISTERS))
PROTECTION_TOLERANCE = 0.0005


def protection_values_match(a, b):
    # Never mistake zero (unverified disable semantics) for a small positive
    # threshold, even if the numerical difference is within tolerance.
    return a == b or (a > 0 and b > 0 and abs(a - b) <= PROTECTION_TOLERANCE)


@dataclass(frozen=True, slots=True)
class DPS150Protection:
    """A Settings-only value object, not an assertion of active protection."""
    ovp_v: float
    ocp_a: float
    opp_w: float
    otp_c: float
    lvp_v: float

    @classmethod
    def from_snapshot(cls, snapshot):
        return cls(*(getattr(snapshot, p.name) for p in PROTECTION_FIELDS))

    def values_match(self, other):
        return all(protection_values_match(getattr(self, p.name), getattr(other, p.name))
                   for p in PROTECTION_FIELDS)

    def validate(self):
        for p in PROTECTION_FIELDS:
            validate_protection_value(p, getattr(self, p.name))

    def wire_values(self):
        """Use exactly the float32 values sent on the wire for preflight."""
        self.validate()
        return DPS150Protection(*(struct.unpack("<f", struct.pack("<f", getattr(self, p.name)))[0]
                                  for p in PROTECTION_FIELDS))


def validate_protection_value(field, value):
    if (isinstance(value, bool) or not isinstance(value, (float, int))
            or not 0 < value <= field.maximum or not isfinite(value)):
        raise ProtocolError(f"{field.label}: value must be positive and at most {field.maximum:g} {field.unit}.")
    if struct.unpack("<f", struct.pack("<f", value))[0] <= 0:
        raise ProtocolError(f"{field.label}: value rounds to zero in the binary protocol.")


def checksum(reg: int, data: bytes) -> int:
    return (reg + len(data) + sum(data)) & 0xFF


def encode_frame(header: int, command: int, reg: int, payload: bytes = b"") -> bytes:
    payload = bytes(payload)
    if len(payload) > 255:
        raise ProtocolError("Payload exceeds one-byte length.")
    return bytes((header, command, reg, len(payload))) + payload + bytes((checksum(reg, payload),))


def encode_read(reg: Register) -> bytes:
    if reg not in READ_REGISTERS:
        raise ProtocolError("Register not supported for Stage 2 read.")
    return encode_frame(TX_HEADER, GET, reg)


def encode_session(start: bool) -> bytes:
    if type(start) is not bool:
        raise ProtocolError("Session flag must be Boolean.")
    return encode_frame(TX_HEADER, SESSION, 0, bytes((int(start),)))


def encode_setting(reg: Register, value: float | bool) -> bytes:
    if reg not in WRITE_REGISTERS:
        raise ProtocolError("Register not supported for write.")
    if reg == Register.OUTPUT:
        if type(value) is not bool:
            raise ProtocolError("Output must be Boolean.")
        payload = bytes((int(value),))
    elif reg in PROTECTION_REGISTERS:
        validate_protection_value(PROTECTION_REGISTERS[reg], value)
        payload = struct.pack("<f", value)
    else:
        maximum = 30 if reg == Register.VOLTAGE or PRESET_REGISTERS.get(reg, (0, 1))[1] == 0 else 5
        if (isinstance(value, bool) or not isinstance(value, (float, int))
                or not isfinite(value) or not 0 <= value <= maximum):
            raise ProtocolError("Setpoint outside nominal bounds.")
        payload = struct.pack("<f", value)
    return encode_frame(TX_HEADER, SET, reg, payload)


@dataclass(frozen=True, slots=True)
class Frame:
    command: int
    register: int
    payload: bytes
    raw: bytes


class FrameDecoder:
    """Incremental framing; never assumes that one USB read equals a packet."""
    def __init__(self, header=RX_HEADER):
        self.header = header
        self.pending = bytearray()
        self.discarded = 0
        self.bad_checksums = 0

    def feed(self, chunk: bytes) -> list[Frame]:
        self.pending.extend(chunk)
        result = []
        while self.pending:
            if self.pending[0] != self.header:
                self.discarded += 1
                del self.pending[0]
                continue
            if len(self.pending) < 4:
                break
            size = self.pending[3] + 5
            if len(self.pending) < size:
                break
            raw = bytes(self.pending[:size])
            data = raw[4:-1]
            if raw[-1] != checksum(raw[2], data):
                self.bad_checksums += 1
                del self.pending[0]
                continue
            result.append(Frame(raw[1], raw[2], data, raw))
            del self.pending[:size]
        return result


def text_reply(frame: Frame, reg: Register) -> str:
    if frame.command != GET or frame.register != reg:
        raise ProtocolError("Unexpected identity reply.")
    try:
        value = frame.payload.split(b"\x00", 1)[0].decode("ascii").strip()
    except UnicodeDecodeError as exc:
        raise ProtocolError("Non-ASCII identity.") from exc
    if not value or not value.isprintable():
        raise ProtocolError("Empty or invalid identity.")
    return value


@dataclass(frozen=True, slots=True)
class Preset:
    number: int
    voltage: float
    current: float


@dataclass(frozen=True, slots=True)
class DPS150Snapshot:
    input_v: float
    set_v: float
    set_i: float
    measured_v: float
    measured_i: float
    measured_p: float
    temperature_c: float
    presets: tuple[Preset, ...]
    ovp_v: float
    ocp_a: float
    opp_w: float
    otp_c: float
    lvp_v: float
    brightness_raw: int
    volume_raw: int
    metering_raw: int
    capacity_ah: float
    energy_wh: float
    output_enabled: bool
    protection_code: int
    mode_raw: int
    device_index_raw: int
    limit_v: float
    limit_i: float
    reserved_tail: bytes
    received_utc: datetime

    @property
    def protection(self) -> str:
        code = self.protection_code
        return PROTECTION_CODES[code] if code < len(PROTECTION_CODES) else f"UNKNOWN_{code}"

    @property
    def regulation_raw(self) -> str:
        return {0: "CC", 1: "CV"}.get(self.mode_raw, "UNKNOWN")


def decode_snapshot(frame: Frame, received_utc: datetime | None = None) -> DPS150Snapshot:
    if frame.command != GET or frame.register != Register.SNAPSHOT or len(frame.payload) != SNAPSHOT_SIZE:
        raise ProtocolError("Expected the verified V1.2 139-byte snapshot.")
    data = frame.payload

    def f32(offset):
        v = struct.unpack_from("<f", data, offset)[0]
        if not isfinite(v):
            raise ProtocolError(f"Nonfinite snapshot value at offset {offset}.")
        return v

    if data[107] not in (0, 1):
        raise ProtocolError("Unknown output flag; refusing to infer OFF.")
    presets = tuple(Preset(i + 1, f32(28 + 8*i), f32(32 + 8*i)) for i in range(6))
    return DPS150Snapshot(
        *(f32(i) for i in range(0, 28, 4)), presets,
        *(f32(i) for i in range(76, 96, 4)),
        data[96], data[97], data[98], f32(99), f32(103), bool(data[107]),
        data[108], data[109], data[110], f32(111), f32(115), data[119:],
        received_utc or datetime.now(timezone.utc),
    )
