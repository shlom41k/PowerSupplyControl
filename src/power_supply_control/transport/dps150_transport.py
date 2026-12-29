"""Dedicated USB CDC binary transport. Never passes frames to SCPI transport."""

from dataclasses import dataclass
from math import isfinite
from threading import RLock
from time import monotonic, sleep
from typing import Callable

from .base import TransportError, TransportTimeout
from .dps150_protocol import (
    USB_VID_PID, GET, Frame, FrameDecoder, Register,
    encode_session, encode_read, encode_setting,
)


@dataclass(frozen=True, slots=True)
class DPS150PortInfo:
    port: str
    description: str
    usb_serial: str | None


def discover_dps150_ports() -> tuple[DPS150PortInfo, ...]:
    """Enumerate candidates, without opening ports or transmitting anything."""
    try:
        from serial.tools import list_ports
    except ImportError as exc:
        raise TransportError("Install pyserial from requirements.txt.") from exc
    return tuple(DPS150PortInfo(p.device, p.description, p.serial_number)
                 for p in list_ports.comports() if (p.vid, p.pid) == USB_VID_PID)


@dataclass(frozen=True, slots=True)
class DPS150Settings:
    port: str
    response_timeout: float = 1.0
    write_timeout: float = 2.0
    open_settle_s: float = 0.25
    session_settle_s: float = 0.25

    @property
    def timeout(self):
        return self.response_timeout

    def __post_init__(self):
        if not isinstance(self.port, str) or not self.port.strip():
            raise ValueError("Explicit USB COM port required.")
        for x in (self.response_timeout, self.write_timeout):
            if isinstance(x, bool) or not isfinite(x) or not 0.01 <= x <= 10:
                raise ValueError("Timeout must be between 0.01 and 10 seconds.")
        for x in (self.open_settle_s, self.session_settle_s):
            if isinstance(x, bool) or not isfinite(x) or not 0 <= x <= 5:
                raise ValueError("Invalid session settling time.")


class DPS150Transport:
    """One serial owner, one outstanding register query.

    The device may asynchronously send other registers between transactions.
    A timed-out query poisons the connection: no second query can mistake a
    late response for a new response. Explicit emergency OFF and session-end
    remain possible, but the former cannot be verified on a poisoned stream.
    """

    def __init__(self, settings: DPS150Settings, *, serial_factory=None,
                 trace: Callable[[str], None] | None = None):
        self.settings = settings
        self._factory = serial_factory
        self._trace = trace
        self._lock = RLock()
        self._serial = None
        self._started = False
        self._poisoned = False
        self._decoder = FrameDecoder()
        self.query_count = self.write_count = 0
        self.usb_serial = None
        self.unsolicited: dict[int, tuple[float, Frame]] = {}

    @property
    def is_connected(self):
        with self._lock:
            return self._serial is not None and bool(self._serial.is_open)

    @property
    def poisoned(self):
        with self._lock:
            return self._poisoned

    def _log(self, text):
        if self._trace:
            self._trace(text)

    def _ensure(self, emergency=False):
        if not self.is_connected:
            raise TransportError("USB session is closed.")
        if self._poisoned and not emergency:
            raise TransportError("USB session is desynchronized. Reconnect before further transactions.")

    def _write(self, frame, emergency=False):
        self._ensure(emergency)
        try:
            self._log(f"TX {frame.hex(' ')}")
            if self._serial.write(frame) != len(frame):
                raise TransportError("Incomplete USB write.")
        except BaseException as exc:
            self._poisoned = True
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            raise TransportError(f"USB write failed: {exc}") from exc

    def _read(self, available_only=False):
        try:
            n = self._serial.in_waiting
            if available_only and not n:
                return []
            data = self._serial.read(max(1, min(4096, n)))
            if data:
                self._log(f"RX {data.hex(' ')}")
            return self._decoder.feed(data)
        except BaseException as exc:
            self._poisoned = True
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            raise TransportError(f"USB read failed: {exc}") from exc

    def _observe(self, frame):
        self.unsolicited[frame.register] = (monotonic(), frame)

    def consume_available(self):
        """Drain only already-buffered data, bounded to avoid a flood."""
        with self._lock:
            self._ensure()
            deadline = monotonic() + 0.05
            while self._serial.in_waiting:
                for f in self._read(available_only=True):
                    self._observe(f)
                if monotonic() >= deadline:
                    self._poisoned = True
                    raise TransportError("USB input backlog could not be drained.")
            # A partially buffered packet must finish before a new query.
            while self._decoder.pending:
                for f in self._read():
                    self._observe(f)
                if monotonic() >= deadline and self._decoder.pending:
                    self._poisoned = True
                    raise TransportError("Incomplete USB packet before transaction.")

    def connect(self):
        with self._lock:
            if self.is_connected:
                self._ensure()
                return
            factory = self._factory
            if factory is None:
                port = next((p for p in discover_dps150_ports()
                             if p.port.casefold() == self.settings.port.casefold()), None)
                if port is None:
                    raise TransportError("Selected port is not a known DPS-150 USB candidate (2E3C:5740).")
                self.usb_serial = port.usb_serial
                from serial import Serial
                factory = Serial
            self._poisoned = False
            self._decoder = FrameDecoder()
            self.unsolicited.clear()
            self._started = False
            try:
                self._serial = factory(port=self.settings.port, baudrate=115200, bytesize=8,
                    parity="N", stopbits=1, timeout=min(0.02, self.settings.response_timeout),
                    write_timeout=self.settings.write_timeout, rtscts=True, dsrdtr=False,
                    xonxoff=False)
                sleep(self.settings.open_settle_s)
                self._started = True
                self._write(encode_session(True))
                sleep(self.settings.session_settle_s)
                self.consume_available()
            except BaseException:
                try:
                    self.close()
                except Exception:
                    pass
                raise

    def query_register(self, reg: Register) -> Frame:
        raw = encode_read(reg)
        with self._lock:
            self._ensure()
            try:
                self.consume_available()
                self.query_count += 1
                self._write(raw)
                deadline = monotonic() + self.settings.response_timeout
                while monotonic() < deadline:
                    match = None
                    for frame in self._read():
                        if frame.command == GET and frame.register == reg:
                            if match is not None:
                                raise TransportError("Duplicate reply; ambiguous USB transaction.")
                            match = frame
                        else:
                            self._observe(frame)
                    if match is not None:
                        return match
                raise TransportTimeout(f"Timeout waiting for DPS-150 register 0x{reg:02X}.")
            except BaseException:
                self._poisoned = True
                raise

    def write_setting(self, reg: Register, value: float | bool):
        """Low-level only: the driver performs identity, limits and readback checks."""
        raw = encode_setting(reg, value)
        with self._lock:
            self._ensure()
            try:
                self.consume_available()
                self.write_count += 1
                self._write(raw)
            except BaseException:
                self._poisoned = True
                raise

    def emergency_output_off(self):
        """One best-effort OFF packet. Does not imply that OFF was verified."""
        with self._lock:
            self.write_count += 1
            self._write(encode_setting(Register.OUTPUT, False), emergency=True)

    def close(self):
        with self._lock:
            ser = self._serial
            if ser is None:
                return
            try:
                if self._started and ser.is_open:
                    self._write(encode_session(False), emergency=True)
                    # Bench traces use 200 ms after session-end.
                    sleep(self.settings.session_settle_s)
            finally:
                self._serial = None
                self._started = False
                ser.close()
