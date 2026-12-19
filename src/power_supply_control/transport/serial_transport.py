from dataclasses import dataclass
import re
from math import isfinite
from threading import RLock
from time import monotonic

from .base import Transport, TransportError, TransportTimeout


@dataclass(frozen=True, slots=True)
class SerialSettings:
    port: str
    baudrate: int = 9600
    bytesize: int = 8
    parity: str = "N"
    stopbits: int = 2
    timeout: float = 3.0
    write_timeout: float = 3.0
    dsrdtr: bool = False

    def __post_init__(self):
        if not self.port.strip():
            raise ValueError("Port must not be empty.")
        if self.baudrate not in (300, 600, 1200, 2400, 4800, 9600):
            raise ValueError("Unsupported RS-232 baud rate.")
        if (self.bytesize, self.parity) not in ((8, "N"), (7, "E"), (7, "O")):
            raise ValueError("Use 8N, 7E or 7O framing.")
        if self.stopbits != 2:
            raise ValueError("These instruments require two stop bits.")
        for value in (self.timeout, self.write_timeout):
            if not isfinite(value) or value <= 0:
                raise ValueError("Timeouts must be finite and positive.")


class SerialTransport(Transport):
    """One connection; serialize queries and invalidate it after framing errors."""

    MAX_RESPONSE_BYTES = 4096

    def __init__(self, settings: SerialSettings, *, serial_factory=None):
        self.settings = settings
        self._factory = serial_factory
        self._serial = None
        self._lock = RLock()

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return self._serial is not None and self._serial.is_open

    def connect(self) -> None:
        with self._lock:
            if self.is_connected:
                return
            factory = self._factory
            if factory is None:
                try:
                    from serial import Serial
                except ImportError as exc:
                    raise TransportError("Install pyserial from requirements.txt.") from exc
                factory = Serial
            s = self.settings
            try:
                self._serial = factory(
                    port=None, baudrate=s.baudrate, bytesize=s.bytesize,
                    parity=s.parity, stopbits=s.stopbits, timeout=min(0.05, s.timeout),
                    write_timeout=s.write_timeout, dsrdtr=s.dsrdtr,
                    xonxoff=False, rtscts=False,
                )
                self._serial.port = s.port
                self._serial.open()
                self._serial.reset_input_buffer()
            except Exception as exc:
                self._invalidate()
                raise TransportError(f"Cannot open {s.port}: {exc}") from exc

    def close(self) -> None:
        with self._lock:
            if self._serial is not None:
                ser, self._serial = self._serial, None
                try:
                    ser.close()
                except Exception as exc:
                    raise TransportError(f"Cannot close port: {exc}") from exc

    def _invalidate(self) -> None:
        try:
            self.close()
        except TransportError:
            pass

    def _require_serial(self):
        if not self.is_connected:
            raise TransportError("Serial port is not connected.")
        return self._serial

    @staticmethod
    def _encode(command: str) -> bytes:
        if not command.strip() or "\r" in command or "\n" in command:
            raise ValueError("A single non-empty SCPI line is required.")
        return (command + "\n").encode("ascii")

    def _write(self, payload: bytes) -> None:
        ser = self._require_serial()
        try:
            count = ser.write(payload)
            if count != len(payload):
                raise TransportError("Incomplete serial write.")
        except Exception as exc:
            self._invalidate()
            raise TransportError(f"Write failed: {exc}") from exc

    def write(self, command: str) -> None:
        payload = self._encode(command)
        if "?" in command:
            raise ValueError("Use query() for commands expecting a response.")
        with self._lock:
            self._write(payload)

    def query(self, command: str) -> str:
        payload = self._encode(command)
        # Accept one optional numeric slot or SCPI bound (MIN/MAX and long forms).
        # E.g. MEM:STAT:NAME? 1, VOLT:PROT? MIN, CURR:PROT? MAX.
        # Keep compound SCPI lines, extra arguments and injected commands out.
        if not re.fullmatch(r"\*?[A-Za-z][A-Za-z0-9:]*\?(?: +(?:[0-9]+|MIN(?:IMUM)?|MAX(?:IMUM)?))?",
                            command.strip(), flags=re.ASCII | re.IGNORECASE):
            raise ValueError("Expected a simple SCPI query with at most one numeric, MIN or MAX argument.")
        with self._lock:
            ser = self._require_serial()
            self._write(payload)
            deadline = monotonic() + self.settings.timeout
            received = bytearray()
            try:
                while len(received) < self.MAX_RESPONSE_BYTES:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise TransportTimeout("Response deadline exceeded.")
                    chunk = ser.read(1)
                    if not chunk:
                        continue
                    received.extend(chunk)
                    if chunk == b"\n":
                        result = received.decode("ascii").rstrip("\r\n")
                        if not result.strip():
                            raise TransportError("Empty response.")
                        return result
                raise TransportError("Response exceeds maximum length.")
            except TransportError:
                self._invalidate()
                raise
            except Exception as exc:
                self._invalidate()
                raise TransportError(f"Read failed: {exc}") from exc


def list_ports() -> list[tuple[str, str]]:
    try:
        from serial.tools.list_ports import comports
    except ImportError as exc:
        raise TransportError("Install pyserial from requirements.txt.") from exc
    return [(p.device, p.description) for p in sorted(comports())]
