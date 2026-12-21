"""Loopback integration tests: real TCP, packet fragmentation and closed sockets."""
from contextlib import contextmanager
import socket
import threading
from time import sleep
import unittest

from src.power_supply_control.ethernet_probe import identify_ethernet, identify_demo_ethernet
from src.power_supply_control.transport.base import TransportError, TransportTimeout
from src.power_supply_control.transport.ethernet_transport import EthernetSettings, EthernetTransport


@contextmanager
def server(handler):
    """Serve exactly one explicit loopback connection on an OS-assigned port."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(3)
    port = listener.getsockname()[1]
    errors = []

    def serve():
        try:
            with listener:
                conn, _ = listener.accept()
                with conn:
                    conn.settimeout(3)
                    handler(conn)
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        thread.join(4)
        if thread.is_alive():
            listener.close()
            raise AssertionError("Loopback server did not finish")
        if errors:
            raise errors[0]


def read_line(sock):
    line = bytearray()
    while not line.endswith(b"\n"):
        chunk = sock.recv(1)
        if not chunk:
            raise EOFError("Expected an SCPI command")
        line.extend(chunk)
    return bytes(line)


class EthernetTests(unittest.TestCase):
    def settings(self, port, **kwargs):
        return EthernetSettings("127.0.0.1", port, **kwargs)

    def test_validate_endpoint(self):
        self.assertEqual(EthernetSettings(" 192.168.1.2 ").endpoint, "192.168.1.2:5025")
        self.assertEqual(EthernetSettings("2001:db8::1").endpoint, "[2001:db8::1]:5025")
        for host in ("", "example.com", "0.0.0.0", "224.1.2.3", "255.255.255.255",
                     "fe80::1%3", "192.168.1.999", "127.0.0.1\n*IDN?"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                EthernetSettings(host)
        for port in (0, 65536, 5025.0, True):
            with self.assertRaises(ValueError):
                EthernetSettings("127.0.0.1", port)
        for timeout in (0, -1, float("nan"), float("inf"), True):
            with self.assertRaises(ValueError):
                EthernetSettings("127.0.0.1", timeout=timeout)

    def test_identification_only_fragmented_crlf(self):
        commands = []
        def handle(conn):
            commands.append(read_line(conn))
            for fragment in (b"Keysight Tech", b"nologies,N5767A,", b"SN123", b",1.2\r", b"\n"):
                conn.sendall(fragment)
                sleep(.005)
            self.assertEqual(conn.recv(1), b"")
        with server(handle) as port:
            result = identify_ethernet(self.settings(port))
        self.assertEqual(result.model, "N5767A")
        self.assertEqual(result.serial_number, "SN123")
        self.assertEqual(commands, [b"*IDN?\n"])

    def test_n5700_identification_two_documented_revision_fields(self):
        def handle(conn):
            self.assertEqual(read_line(conn), b"*IDN?\n")
            for fragment in (b"Agilent Technologies,N5767A,SN123,A.03.", b"03,REV:E\r", b"\n"):
                conn.sendall(fragment)
                sleep(.005)
            self.assertEqual(conn.recv(1), b"")
        with server(handle) as port:
            result = identify_ethernet(self.settings(port))
        self.assertEqual(result.model, "N5767A")
        self.assertEqual(result.serial_number, "SN123")
        self.assertEqual(result.firmware_version, "A.03.03,REV:E")

    def test_invalid_identity_reveals_original_reply_and_closes_socket(self):
        def handle(conn):
            self.assertEqual(read_line(conn), b"*IDN?\n")
            conn.sendall(b"unexpected,identity\n")
            self.assertEqual(conn.recv(1), b"")
        with server(handle) as port:
            with self.assertRaisesRegex(ValueError, "unexpected,identity"):
                identify_ethernet(self.settings(port))

    def test_unregistered_model_identifies_without_legacy_commands(self):
        def handle(conn):
            self.assertEqual(read_line(conn), b"*IDN?\n")
            conn.sendall(b"OtherLab,MODEL-X,ABC,1\n")
            self.assertEqual(conn.recv(1), b"")
        with server(handle) as port:
            self.assertEqual(identify_ethernet(self.settings(port)).model, "MODEL-X")

    def test_write_and_query_and_validation(self):
        def handle(conn):
            self.assertEqual(read_line(conn), b"VOLT 2\n")
            self.assertEqual(read_line(conn), b"VOLT? MAX\n")
            conn.sendall(b"60.0\n")
            self.assertEqual(conn.recv(1), b"")
        with server(handle) as port:
            transport = EthernetTransport(self.settings(port))
            self.assertFalse(transport.is_connected)
            with self.assertRaises(TransportError):
                transport.query("*IDN?")
            transport.connect()
            transport.connect()
            try:
                for bad in ("", "VOLT?;OUTP ON", "VOLT?\nOUTP ON", "VOLT?\r",
                            "VOLT? \x00", "VOLT? ä", "VOLT? 1 2"):
                    with self.assertRaises(ValueError):
                        transport.query(bad)
                for bad in ("VOLT?", "VOLT 1;OUTP ON", "VOLT 1\nOUTP ON"):
                    with self.assertRaises(ValueError):
                        transport.write(bad)
                transport.write("VOLT 2")
                self.assertEqual(transport.query("VOLT? MAX"), "60.0")
                self.assertTrue(transport.is_connected)
            finally:
                transport.close()
                transport.close()
            self.assertFalse(transport.is_connected)

    def test_timeout_invalidates_connection(self):
        def handle(conn):
            self.assertEqual(read_line(conn), b"*IDN?\n")
            conn.sendall(b"partial")
            sleep(.12)
            self.assertEqual(conn.recv(1), b"")
        with server(handle) as port:
            transport = EthernetTransport(self.settings(port, timeout=.04))
            transport.connect()
            with self.assertRaises(TransportTimeout):
                transport.query("*IDN?")
            self.assertFalse(transport.is_connected)
            with self.assertRaises(TransportError):
                transport.query("*IDN?")

    def test_bad_frames_invalidate(self):
        for reply in (b"\n", b"\xff\n", b"abc\x00\n", b"abc\nextra\n", b"x"*4096, b"partial"):
            with self.subTest(reply=reply[:20]):
                def handle(conn):
                    self.assertEqual(read_line(conn), b"*IDN?\n")
                    conn.sendall(reply)
                with server(handle) as port:
                    transport = EthernetTransport(self.settings(port))
                    transport.connect()
                    with self.assertRaises(TransportError):
                        transport.query("*IDN?")
                    self.assertFalse(transport.is_connected)

    def test_invalid_identity_closes_socket(self):
        def handle(conn):
            self.assertEqual(read_line(conn), b"*IDN?\n")
            conn.sendall(b"not a valid IDN\n")
            self.assertEqual(conn.recv(1), b"")
        with server(handle) as port:
            with self.assertRaises(ValueError):
                identify_ethernet(self.settings(port))

    def test_queries_serialized_across_threads(self):
        def handle(conn):
            for _ in range(2):
                command = read_line(conn)
                conn.sendall(command.replace(b"?", b""))
                sleep(.01)
            self.assertEqual(conn.recv(1), b"")
        with server(handle) as port:
            transport = EthernetTransport(self.settings(port))
            transport.connect()
            results = {}
            workers = [threading.Thread(target=lambda cmd=cmd: results.update({cmd: transport.query(cmd)}))
                       for cmd in ("VOLT?", "CURR?")]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(2)
            transport.close()
            self.assertEqual(results, {"VOLT?": "VOLT", "CURR?": "CURR"})

    def test_connection_refused(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            transport = EthernetTransport(self.settings(listener.getsockname()[1], connect_timeout=.2))
            with self.assertRaises(TransportError):
                transport.connect()
            self.assertFalse(transport.is_connected)

    def test_demo_probe_isolated(self):
        self.assertEqual(identify_demo_ethernet(EthernetSettings("192.0.2.1")).serial_number,
                         "DEMO-LAN-192.0.2.1:5025")


if __name__ == "__main__":
    unittest.main()
