"""Raw TCP/IP SCPI data socket. No instrument-specific commands or state changes."""
from dataclasses import dataclass
from ipaddress import ip_address
from math import isfinite
import re
import socket
from threading import RLock
from time import monotonic

from .base import Transport, TransportError, TransportTimeout

SCPI_SOCKET_PORT = 5025
_QUERY = re.compile(
    r":?\*?[A-Za-z][A-Za-z0-9:]*\?(?: +(?:[0-9]+|MIN(?:IMUM)?|MAX(?:IMUM)?))?",
    flags=re.ASCII | re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class EthernetSettings:
    """Explicit numeric IP, avoiding DNS and discovery during a bench session."""
    host: str
    port: int = SCPI_SOCKET_PORT
    timeout: float = 3.0
    write_timeout: float = 3.0
    connect_timeout: float = 3.0

    def __post_init__(self):
        if not isinstance(self.host, str):
            raise ValueError("Enter a numeric IP address.")
        try:
            address = ip_address(self.host.strip())
        except ValueError as exc:
            raise ValueError("Enter a numeric IPv4 or IPv6 address.") from exc
        if (address.is_unspecified or address.is_multicast or
                str(address) == "255.255.255.255" or "%" in str(address)):
            raise ValueError("Enter an individual, unscoped IP address.")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("TCP port must be between 1 and 65535.")
        for value in (self.timeout, self.write_timeout, self.connect_timeout):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or value <= 0:
                raise ValueError("Timeouts must be finite and positive.")
        object.__setattr__(self, "host", str(address))

    @property
    def endpoint(self) -> str:
        return f"[{self.host}]:{self.port}" if ":" in self.host else f"{self.host}:{self.port}"


class EthernetTransport(Transport):
    """One TCP connection, synchronous ASCII SCPI lines.

    A request and its response hold the same lock. The connection is invalidated
    after a timeout, malformed framing, incomplete write, or peer closure;
    stale responses can never be associated with a subsequent request.
    """

    MAX_RESPONSE_BYTES = 4096

    def __init__(self, settings: EthernetSettings):
        self.settings = settings
        self._socket: socket.socket | None = None
        self._lock = RLock()

    @property
    def is_connected(self) -> bool:
        # Indicates local socket ownership, not a round-trip health check.
        with self._lock:
            return self._socket is not None

    def connect(self) -> None:
        with self._lock:
            if self._socket is not None:
                return
            s = self.settings
            family = socket.AF_INET6 if ":" in s.host else socket.AF_INET
            try:
                self._socket = socket.socket(family, socket.SOCK_STREAM)
                self._socket.settimeout(s.connect_timeout)
                self._socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self._socket.connect((s.host, s.port))
            except (TimeoutError, OSError) as exc:
                self._invalidate()
                error = TransportTimeout if isinstance(exc, TimeoutError) else TransportError
                raise error(f"Cannot connect to {s.endpoint}: {exc}") from exc

    def close(self) -> None:
        with self._lock:
            sock, self._socket = self._socket, None
            if sock is not None:
                try:
                    sock.close()
                except OSError as exc:
                    raise TransportError(f"Cannot close TCP socket: {exc}") from exc

    def _invalidate(self) -> None:
        try:
            self.close()
        except TransportError:
            pass

    def _require_socket(self) -> socket.socket:
        if self._socket is None:
            raise TransportError("Ethernet socket is not connected.")
        return self._socket

    @staticmethod
    def _encode(command: str) -> bytes:
        if (not isinstance(command, str) or not command.strip() or
                any(not 32 <= ord(char) <= 126 for char in command) or ";" in command):
            raise ValueError("A single non-empty printable ASCII SCPI command is required.")
        return (command + "\n").encode("ascii")

    def _write(self, payload: bytes) -> None:
        sock = self._require_socket()
        try:
            sock.settimeout(self.settings.write_timeout)
            sock.sendall(payload)
        except OSError as exc:
            self._invalidate()
            error = TransportTimeout if isinstance(exc, TimeoutError) else TransportError
            raise error(f"TCP write failed: {exc}") from exc

    def write(self, command: str) -> None:
        payload = self._encode(command)
        if "?" in command:
            raise ValueError("Use query() for commands expecting a response.")
        with self._lock:
            self._write(payload)

    def query(self, command: str) -> str:
        payload = self._encode(command)
        if not _QUERY.fullmatch(command.strip()):
            raise ValueError("Expected a simple SCPI query with at most one numeric, MIN or MAX argument.")
        with self._lock:
            sock = self._require_socket()
            self._write(payload)
            deadline = monotonic() + self.settings.timeout
            received = bytearray()
            try:
                while len(received) < self.MAX_RESPONSE_BYTES:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise TransportTimeout("TCP response deadline exceeded.")
                    sock.settimeout(remaining)
                    chunk = sock.recv(min(1024, self.MAX_RESPONSE_BYTES - len(received)))
                    if not chunk:
                        raise TransportError("Peer closed the socket before a complete response.")
                    received.extend(chunk)
                    if b"\n" in chunk:
                        line, trailing = received.split(b"\n", 1)
                        if trailing:
                            raise TransportError("Unexpected bytes after SCPI response.")
                        if line.endswith(b"\r"):
                            line = line[:-1]
                        if not line.strip() or any(not 32 <= byte <= 126 for byte in line):
                            raise TransportError("Empty or non-printable SCPI response.")
                        return line.decode("ascii")
                raise TransportError("SCPI response exceeds maximum length.")
            except TransportError:
                self._invalidate()
                raise
            except OSError as exc:
                self._invalidate()
                error = TransportTimeout if isinstance(exc, TimeoutError) else TransportError
                raise error(f"TCP read failed: {exc}") from exc
