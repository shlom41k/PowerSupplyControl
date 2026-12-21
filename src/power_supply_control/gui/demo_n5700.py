"""Isolated N5767A model with the N5700 command dialect; never opens sockets."""
from ..transport.base import Transport, TransportError
from ..transport.ethernet_transport import EthernetSettings


class DemoN5700Transport(Transport):
    def __init__(self, settings: EthernetSettings):
        self.settings = settings
        self.open = False
        self.remote = "LOC"
        self.voltage = 12.
        self.current = 1.
        self.output = False
        self.ovp = 15.
        self.uvl = 0.
        self.ocp_enabled = False
        self.fault = 0
        self.resistance_override = None
        self.commands = []
        self.error = '0,"No error"'

    def connect(self):
        self.open = True

    def close(self):
        self.open = False

    def _check(self, command):
        if not self.open:
            raise TransportError("Demo N5700 is closed")
        self.commands.append(command)

    def _measure(self):
        load = 100. if self.resistance_override is None else max(.001, self.resistance_override)
        if not self.output:
            return 0., 0., 0
        amps = min(self.voltage / load, self.current)
        volts = min(self.voltage, amps * load)
        mode = 1024 if self.voltage / load > self.current else 256
        if self.ocp_enabled and mode == 1024:
            self.fault |= 2
            self.output = False
            return 0., 0., 0
        if volts > self.ovp:
            self.fault |= 1
            self.output = False
            return 0., 0., 0
        return volts, amps, mode

    def write(self, command):
        self._check(command)
        if command in ("SYST:COMM:RLST REM", "SYST:COMM:RLST LOC"):
            self.remote = command.split()[-1]
        elif command == "OUTP OFF":
            self.output = False
        elif command == "OUTP ON":
            if not self.fault:
                self.output = True
            else:
                self.error = '-221,"Settings conflict"'
        elif command.startswith("VOLT:PROT:LEV "):
            level = float(command.split()[-1])
            if max(5., self.voltage*1.05) <= level <= 66.:
                self.ovp = level
            else:
                self.error = '-222,"Data out of range"'
        elif command.startswith("CURR:PROT:STAT "):
            self.ocp_enabled = command.endswith(" ON")
        elif command.startswith("VOLT "):
            value = float(command.split()[-1])
            if self.uvl/.95 <= value <= min(60., self.ovp/1.05):
                self.voltage = value
            else:
                self.error = '-222,"Data out of range"'
        elif command.startswith("CURR "):
            value = float(command.split()[-1])
            if 0 <= value <= 25.:
                self.current = value
            else:
                self.error = '-222,"Data out of range"'
        else:
            raise TransportError(f"Unsupported N5700 demo write: {command}")
        self._measure()

    def query(self, command):
        self._check(command)
        v, i, mode = self._measure()
        response = {
            "*IDN?": f"Keysight Technologies,N5767A,DEMO-LAN-{self.settings.endpoint},DEMO",
            "SYST:COMM:RLST?": self.remote,
            "*OPC?": "1", "OUTP?": str(int(self.output)),
            "VOLT?": str(self.voltage), "CURR?": str(self.current),
            "MEAS:VOLT?": str(v), "MEAS:CURR?": str(i),
            "STAT:OPER:COND?": str(mode), "STAT:QUES:COND?": str(self.fault),
            "VOLT:PROT:LEV?": str(self.ovp), "CURR:PROT:STAT?": str(int(self.ocp_enabled)),
            "VOLT:LIM:LOW?": str(self.uvl),
        }
        if command == "SYST:ERR?":
            result, self.error = self.error, '0,"No error"'
            return result
        if command not in response:
            raise TransportError(f"Unsupported N5700 demo query: {command}")
        return response[command]
