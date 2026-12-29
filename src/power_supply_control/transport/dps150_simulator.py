"""Byte-level simulator for the new driver, not a Qt or SCPI mock.

Models verified V1.2 registers only. The analog dynamics and fault injection
are synthetic and must not be taken as specifications of real hardware.
"""
from time import monotonic, sleep
import struct

from .dps150_protocol import (
    FrameDecoder, TX_HEADER, RX_HEADER, GET, SET, SESSION, Register,
    encode_frame, SNAPSHOT_SIZE, PROTECTION_REGISTERS, PRESET_REGISTERS,
)


class DPS150SimulatedSerial:
    """pyserial-compatible subset; injectable into DPS150Transport."""
    def __init__(self, *, fragment=19, **kwargs):
        self.is_open = True
        self.timeout = kwargs.get("timeout", 0.01)
        self.fragment = fragment
        self.decoder = FrameDecoder(TX_HEADER)
        self.pending = bytearray()
        self.commands = []
        self.remote = False
        self.model = b"DPS-150"
        self.firmware = b"V1.2"
        self.other_version = b"V1.0"
        self.input_v = 24.4
        self.limit_v = 24.2
        self.limit_i = 5.1
        self.voltage = 5.0
        self.current = 0.3
        self.output = False
        self.measured_v = 0.0
        self.measured_i = 0.0
        self.temperature = 27.0
        self.ovp = 30.0
        self.ocp = 5.1
        self.opp = 150.0
        self.otp = 80.0
        self.lvp = 5.0
        self.protection = 0
        self.mode = 1
        self.presets = [(5.0, 1.0), (12.0, 2.0), (3.3, .005), (5.0, 1.0), (19.0, 3.0), (5.0, 1.0)]
        self.ignore_writes = False
        self.drop_next_reply = False
        self.drop_after_on = False
        self.corrupt_next_reply = False
        self.bad_output_flag = None
        self.snapshot_length = SNAPSHOT_SIZE
        self.analog_lag = True
        self._transition_until = 0.0
        self._last_stream = 0.0

    def _update_analog(self):
        if monotonic() >= self._transition_until:
            self.measured_v = self.voltage if self.output else 0.0

    def _snapshot(self):
        self._update_analog()
        buf = bytearray(SNAPSHOT_SIZE)
        struct.pack_into("<7f", buf, 0, self.input_v, self.voltage, self.current,
                         self.measured_v, self.measured_i, self.measured_v*self.measured_i, self.temperature)
        for n, (v, i) in enumerate(self.presets):
            struct.pack_into("<2f", buf, 28+8*n, v, i)
        struct.pack_into("<5f", buf, 76, self.ovp, self.ocp, self.opp, self.otp, self.lvp)
        buf[96:99] = bytes((10, 2, 1))
        struct.pack_into("<2f", buf, 99, 0.0, 0.0)
        buf[107:111] = bytes((int(self.output) if self.bad_output_flag is None else self.bad_output_flag,
                              self.protection, self.mode, 1))
        struct.pack_into("<2f", buf, 111, self.limit_v, self.limit_i)
        return bytes(buf[:self.snapshot_length])

    def _emit(self, reg, data, *, solicited=False):
        if solicited and self.drop_next_reply:
            self.drop_next_reply = False
            return
        frame = encode_frame(RX_HEADER, GET, reg, data)
        if solicited and self.corrupt_next_reply:
            self.corrupt_next_reply = False
            frame = frame[:-1] + bytes((frame[-1] ^ 1,))
        self.pending.extend(frame)

    def _stream(self):
        if self.remote and monotonic() - self._last_stream >= 0.525:
            self._last_stream = monotonic()
            self._update_analog()
            self._emit(Register.MEASUREMENTS, struct.pack("<3f", self.measured_v, self.measured_i,
                                                          self.measured_v*self.measured_i))
            for reg, value in ((Register.INPUT_V, self.input_v), (Register.LIMIT_V, self.limit_v),
                               (Register.LIMIT_I, self.limit_i), (Register.TEMPERATURE, self.temperature)):
                self._emit(reg, struct.pack("<f", value))

    @property
    def in_waiting(self):
        self._stream()
        return len(self.pending)

    def read(self, count):
        if not self.is_open:
            raise OSError("Simulated serial port closed.")
        self._stream()
        if not self.pending:
            sleep(min(self.timeout, 0.003))
            return b""
        n = min(count, self.fragment, len(self.pending))
        data = bytes(self.pending[:n])
        del self.pending[:n]
        return data

    def write(self, data):
        if not self.is_open:
            raise OSError("Simulated serial port closed.")
        for frame in self.decoder.feed(data):
            self.commands.append(frame)
            cmd, reg, payload = frame.command, frame.register, frame.payload
            if cmd == SESSION and reg == 0 and payload in (b"\x00", b"\x01"):
                self.remote = payload == b"\x01"
                self._stream()
            elif cmd == GET and self.remote and not payload:
                # Interleave unsolicited V/I/P before reply to exercise the codec.
                self._update_analog()
                self._emit(Register.MEASUREMENTS, struct.pack("<3f", self.measured_v,
                    self.measured_i, self.measured_v*self.measured_i))
                response = {Register.MODEL: self.model, Register.FIRMWARE: self.firmware,
                            Register.VERSION_DF: self.other_version}
                if reg == Register.SNAPSHOT:
                    self._emit(reg, self._snapshot(), solicited=True)
                elif reg in response:
                    self._emit(reg, response[reg], solicited=True)
            elif cmd == SET and self.remote and not self.ignore_writes:
                if reg == Register.VOLTAGE and len(payload) == 4:
                    self.voltage = struct.unpack("<f", payload)[0]
                elif reg == Register.CURRENT and len(payload) == 4:
                    self.current = struct.unpack("<f", payload)[0]
                elif reg in PRESET_REGISTERS and len(payload) == 4:
                    slot, field = PRESET_REGISTERS[reg]
                    pair = list(self.presets[slot-1])
                    pair[field] = struct.unpack("<f", payload)[0]
                    self.presets[slot-1] = tuple(pair)
                elif reg in PROTECTION_REGISTERS and len(payload) == 4:
                    # Thresholds are independent settings. Trip behavior remains
                    # synthetic/not modeled by this write path.
                    setattr(self, PROTECTION_REGISTERS[reg].label.lower(),
                            struct.unpack("<f", payload)[0])
                elif reg == Register.OUTPUT and payload in (b"\x00", b"\x01"):
                    self.output = payload == b"\x01"
                    if self.analog_lag:
                        self.measured_v = self.voltage * (0.15 if self.output else 0.67)
                        self._transition_until = monotonic() + 0.25
                    if self.output and self.drop_after_on:
                        self.drop_next_reply = True
        return len(data)

    def close(self):
        self.is_open = False
