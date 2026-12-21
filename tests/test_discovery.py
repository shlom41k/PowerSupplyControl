import unittest

from src.power_supply_control.discovery import identify_device
from src.power_supply_control.identity import DeviceIdentity
from src.power_supply_control.registry import DeviceRegistry, UnsupportedDevice
from src.power_supply_control.transport.base import TransportError, TransportTimeout
from src.power_supply_control.transport.serial_transport import SerialSettings, SerialTransport


class FakeSerial:
    """A deterministic serial test double; never opens physical hardware."""
    def __init__(self, reply=b"Agilent Technologies,E3645A,MY00001,1.0\r\n",
                 write_failure=False, short_write=False, open_failure=False, **kwargs):
        self.reply = reply
        self.pending = bytearray()
        self.writes = []
        self.is_open = False
        self.closed = False
        self.write_failure = write_failure
        self.short_write = short_write
        self.open_failure = open_failure
        self.kwargs = kwargs
        self.port = kwargs["port"]
        self.timeout = kwargs["timeout"]

    def open(self):
        if self.open_failure:
            raise OSError("port busy")
        self.is_open = True

    def close(self):
        self.closed = True
        self.is_open = False

    def reset_input_buffer(self):
        self.pending.clear()

    def write(self, data):
        if self.write_failure:
            raise OSError("disconnected")
        self.writes.append(data)
        if data == b"*IDN?\n":
            self.pending.extend(self.reply)
        return len(data) - int(self.short_write)

    def read(self, length):
        if not self.pending:
            return b""
        result = bytes(self.pending[:length])
        del self.pending[:length]
        return result


def build(reply=b"Agilent Technologies,E3645A,MY00001,1.0\n", **options):
    created = []
    def factory(**kwargs):
        fake = FakeSerial(reply, **options, **kwargs)
        created.append(fake)
        return fake
    return SerialTransport(SerialSettings("COM4", timeout=0.025),
                           serial_factory=factory), created


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.registry = DeviceRegistry()

    def test_e3645a(self):
        t, created = build()
        d = identify_device(t, self.registry)
        self.assertEqual(d.profile.family, "E364xA")
        self.assertEqual(d.profile.memory_locations, 5)
        self.assertEqual(d.profile.high_voltage, 60)
        self.assertEqual(created[0].writes, [b"SYST:REM\n", b"*IDN?\n", b"SYST:LOC\n"])
        self.assertTrue(created[0].closed)

    def test_e3634a_legacy_vendor_crlf(self):
        t, created = build(b" HEWLETT-PACKARD , e3634a , 0 , 1.0-2.0\r\n")
        d = identify_device(t, self.registry)
        self.assertEqual(d.profile.family, "E363xA")
        self.assertEqual(d.profile.low_current, 7)
        self.assertEqual(d.profile.memory_locations, 3)
        self.assertTrue(created[0].closed)

    def test_n5700_identity_with_two_revisions(self):
        for model in ("N5741A", "N5752A", "N5767A", "N5772A"):
            with self.subTest(model=model):
                identity = DeviceIdentity.parse(f" Agilent Technologies , {model.lower()}, 0 , A.01.05 , A.02.03 ")
                self.assertEqual(identity.model, model)
                self.assertEqual(identity.serial_number, "0")
                self.assertEqual(identity.firmware_version, "A.01.05,A.02.03")
                self.assertEqual(self.registry.resolve(identity).family, "N5700")
        self.assertEqual(DeviceIdentity.parse("Keysight,N5767A,MY001,1.0").firmware_version, "1.0")

    def test_bad_revisions_or_extra_fields_rejected_with_reply(self):
        for reply in (
            "Agilent Technologies,E3645A,0,A.01.05,A.02.03",
            "Agilent Technologies,N5767A,0,A.01.05,",
            "Agilent Technologies,N5767A,0,,A.02.03",
            "Agilent Technologies,N5767A,,A.01.05,A.02.03",
            "Agilent Technologies,N5767A,0,A.01.05,A.02.03,EXTRA",
            "Agilent Technologies,N5767A,0",
        ):
            with self.subTest(reply=reply), self.assertRaises(ValueError) as error:
                DeviceIdentity.parse(reply)
            self.assertIn(repr(reply), str(error.exception))

    def test_unknown_model(self):
        t, created = build(b"Keysight Technologies,N5767A,MY001,1.0\n")
        with self.assertRaises(UnsupportedDevice):
            identify_device(t, self.registry)
        self.assertEqual(created[0].writes, [b"SYST:REM\n", b"*IDN?\n"])
        self.assertTrue(created[0].closed)

    def test_unknown_manufacturer(self):
        t, created = build(b"Other vendor,E3645A,SN,1.0\n")
        with self.assertRaises(UnsupportedDevice):
            identify_device(t, self.registry)
        self.assertTrue(created[0].closed)

    def test_bad_identity(self):
        t, created = build(b"malformed,reply\n")
        with self.assertRaises(ValueError):
            identify_device(t, self.registry)
        self.assertTrue(created[0].closed)

    def test_no_response_and_partial_response(self):
        for reply in (b"", b"Keysight,E3645A,SN,1.0"):
            with self.subTest(reply=reply):
                t, created = build(reply)
                with self.assertRaises(TransportTimeout):
                    identify_device(t, self.registry)
                self.assertFalse(t.is_connected)
                self.assertTrue(created[0].closed)

    def test_encoding_error(self):
        t, created = build(b"\xff\n")
        with self.assertRaises(TransportError):
            identify_device(t, self.registry)
        self.assertTrue(created[0].closed)

    def test_open_failure(self):
        t, created = build(open_failure=True)
        with self.assertRaises(TransportError):
            identify_device(t, self.registry)
        self.assertTrue(created[0].closed)

    def test_failed_write_and_short_write(self):
        for option in ("write_failure", "short_write"):
            with self.subTest(option=option):
                t, created = build(**{option: True})
                with self.assertRaises(TransportError):
                    identify_device(t, self.registry)
                self.assertTrue(created[0].closed)

    def test_empty_response(self):
        t, created = build(b"\r\n")
        with self.assertRaises(TransportError):
            identify_device(t, self.registry)
        self.assertTrue(created[0].closed)

    def test_model_is_not_substring_match(self):
        with self.assertRaises(UnsupportedDevice):
            self.registry.resolve(DeviceIdentity.parse("Keysight,E3645AX,SN,1.0"))

    def test_settings_validation(self):
        for kwargs in ({"timeout": 0}, {"timeout": float("nan")}, {"bytesize":7},
                       {"stopbits":1}, {"baudrate":1234}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                SerialSettings("COM1", **kwargs)

    def test_scpi_bound_arguments_are_forwarded(self):
        class BoundsSerial(FakeSerial):
            def write(self, data):
                count = super().write(data)
                if data.upper().rstrip().endswith((b" MIN", b" MINIMUM")):
                    self.pending.extend(b"1.000\r\n")
                elif data.upper().rstrip().endswith((b" MAX", b" MAXIMUM")):
                    self.pending.extend(b"66.000\r\n")
                return count

        created = []
        def factory(**kwargs):
            fake = BoundsSerial(**kwargs)
            created.append(fake)
            return fake

        t = SerialTransport(SerialSettings("COM4"), serial_factory=factory)
        t.connect()
        try:
            for command, response in (
                ("VOLT:PROT? MIN", "1.000"), ("VOLT:PROT? MAX", "66.000"),
                ("VOLT:PROT? minimum", "1.000"), ("VOLT:PROT? MAXIMUM", "66.000"),
                ("CURR:PROT? MIN", "1.000"), ("CURR:PROT? MAX", "66.000"),
            ):
                self.assertEqual(t.query(command), response)
                self.assertEqual(created[0].writes[-1], command.encode("ascii") + b"\n")
        finally:
            t.close()

    def test_invalid_query_does_not_send(self):
        t, created = build()
        t.connect()
        try:
            for command in ("OUTP ON\n*IDN?", "VOLT 12", "",
                            "VOLT:PROT? MIN;OUTP ON", "CURR:PROT? MAX\rOUTP ON",
                            "VOLT:PROT? MIN MAX", "VOLT:PROT? ON",
                            "VOLT:PROT? 1 MIN", "MEM:STAT:NAME? 1;OUTP ON"):
                with self.subTest(command=command), self.assertRaises(ValueError):
                    t.query(command)
            self.assertEqual(created[0].writes, [])
        finally:
            t.close()


if __name__ == "__main__":
    unittest.main()
