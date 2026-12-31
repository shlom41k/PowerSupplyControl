from dataclasses import dataclass
import re
from math import isfinite
from threading import RLock
from time import monotonic, sleep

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
    port_settle_ms: int = 0
    remote_settle_ms: int = 0
    scpi_delay_ms: int = 0

    def __post_init__(self):
        for field, maximum in (("port_settle_ms", 5000), ("remote_settle_ms", 5000),
                               ("scpi_delay_ms", 1000)):
            value = getattr(self, field)
            if type(value) is not int or not 0 <= value <= maximum:
                raise ValueError(f"{field} must be an integer from 0 to {maximum} ms.")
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


@dataclass(frozen=True, slots=True)
class GeneratorSerialSettings:
    """33250A settings; never relax the E-series SerialSettings validation."""
    port: str
    baudrate: int = 115200
    bytesize: int = 8
    parity: str = "N"
    stopbits: int = 1
    timeout: float = 3.0
    write_timeout: float = 3.0
    handshake: str = "None"
    port_settle_ms: int = 0
    remote_settle_ms: int = 0
    scpi_delay_ms: int = 0
    polling_delay_ms: int = 500

    BAUD_RATES = (300, 600, 1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200)
    HANDSHAKES = ("None", "DTR/DSR", "RTS/CTS", "XON/XOFF")

    def __post_init__(self):
        if not isinstance(self.port, str) or not self.port.strip():
            raise ValueError("Port must not be empty.")
        if type(self.baudrate) is not int or self.baudrate not in self.BAUD_RATES:
            raise ValueError("Unsupported 33250A baud rate.")
        if (self.bytesize, self.parity) not in ((8, "N"), (7, "E"), (7, "O")) or self.stopbits != 1:
            raise ValueError("Use 8N1, 7E1 or 7O1 for the generator.")
        if self.handshake not in self.HANDSHAKES:
            raise ValueError("Unsupported handshake.")
        for value in (self.timeout, self.write_timeout):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or not .1 <= value <= 30:
                raise ValueError("Timeouts must be 0.1–30 s.")
        for field, low, high in (("port_settle_ms", 0, 5000), ("remote_settle_ms", 0, 5000),
                                 ("scpi_delay_ms", 0, 1000), ("polling_delay_ms", 100, 10000)):
            value = getattr(self, field)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{field} must be an integer from {low} to {high} ms.")

    @property
    def dsrdtr(self):
        return self.handshake == "DTR/DSR"

    @property
    def rtscts(self):
        return self.handshake == "RTS/CTS"

    @property
    def xonxoff(self):
        return self.handshake == "XON/XOFF"

    @property
    def framing(self):
        return f"{self.bytesize}{self.parity}{self.stopbits}"


class SerialTransport(Transport):
    """One connection; serialize queries and invalidate it after framing errors."""

    MAX_RESPONSE_BYTES = 4096

    def __init__(self, settings: SerialSettings | GeneratorSerialSettings, *, serial_factory=None):
        self.settings = settings
        self._factory = serial_factory
        self._serial = None
        self._lock = RLock()
        self._last_completed = None
        self._remote_ready = None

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
                    xonxoff=s.xonxoff if isinstance(s, GeneratorSerialSettings) else False,
                    rtscts=s.rtscts if isinstance(s, GeneratorSerialSettings) else False,
                )
                self._serial.port = s.port
                self._serial.open()
                if s.port_settle_ms:
                    sleep(s.port_settle_ms / 1000)
                self._serial.reset_input_buffer()
                self._last_completed = None
                self._remote_ready = None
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

    def _pace(self, command: str) -> None:
        # A complete transaction is the unit of pacing. Do not add a wait
        # before an OFF write (including OFF immediately after *RCL).
        # This cannot interrupt a transaction already in progress.
        if command.strip().upper() in ("OUTP OFF", "OUTP 0", "OUTPUT OFF", "OUTPUT 0"):
            return
        now = monotonic()
        due = now
        if self._last_completed is not None and self.settings.scpi_delay_ms:
            due = max(due, self._last_completed + self.settings.scpi_delay_ms / 1000)
        if self._remote_ready is not None:
            due = max(due, self._remote_ready)
        if due > now:
            sleep(due - now)

    def write(self, command: str) -> None:
        payload = self._encode(command)
        if "?" in command:
            raise ValueError("Use query() for commands expecting a response.")
        with self._lock:
            self._pace(command)
            self._write(payload)
            self._last_completed = monotonic()
            if command.strip().upper() == "SYST:REM" and self.settings.remote_settle_ms:
                self._remote_ready = self._last_completed + self.settings.remote_settle_ms / 1000

    def _response_timeout(self, command: str) -> float:
        return self.settings.timeout

    def query(self, command: str) -> str:
        payload = self._encode(command)
        # Accept one optional numeric slot or SCPI bound (MIN/MAX and long forms).
        # E.g. MEM:STAT:NAME? 1, VOLT:PROT? MIN, CURR:PROT? MAX.
        # Keep compound SCPI lines, extra arguments and injected commands out.
        simple = re.fullmatch(r"\*?[A-Za-z][A-Za-z0-9:]*\?(?: +(?:[0-9]+|MIN(?:IMUM)?|MAX(?:IMUM)?))?",
                              command.strip(), flags=re.ASCII | re.IGNORECASE)
        # Named ARB attributes are the only additional string arguments.
        arb_attr = isinstance(self.settings, GeneratorSerialSettings) and re.fullmatch(
            r"DATA:ATTR:(?:POIN|PTP|AVER|CFAC)\? [A-Z][A-Z0-9_]{0,11}",
            command.strip(), flags=re.ASCII | re.IGNORECASE)
        if not (simple or arb_attr):
            raise ValueError("Expected a simple SCPI query with a permitted argument.")
        with self._lock:
            ser = self._require_serial()
            self._pace(command)
            self._write(payload)
            deadline = monotonic() + self._response_timeout(command)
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
                        self._last_completed = monotonic()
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
