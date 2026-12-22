"""Simulated E3648A, isolated from the real serial transport."""
from math import sin
from copy import deepcopy
from time import monotonic
from ..transport.base import Transport, TransportError


DEMO_DUAL_PORT = "COM39"


class DemoE3648Transport(Transport):
    is_simulation = True
    def __init__(self, settings):
        if settings.port != DEMO_DUAL_PORT:
            raise TransportError("Not the simulated E3648A port.")
        self.is_connected = False
        self.selected = "1"
        self.channels = {
            "1": dict(range="P8V", voltage=1., current=.1, ovp=3., enabled=True),
            "2": dict(range="P20V", voltage=2., current=.1, ovp=4., enabled=True),
        }
        self.output = False
        self.memory_names = {n: "BENCH" if n == 1 else f"STATE{n}" for n in range(1, 6)}
        self.stored = {n: (deepcopy(self.channels), False) for n in self.memory_names}
        self.error = '0,"No error"'
        self.started = monotonic()

    def connect(self):
        self.is_connected = True

    def close(self):
        self.is_connected = False

    def _require(self):
        if not self.is_connected:
            raise TransportError("Demo connection closed.")

    def write(self, command):
        self._require()
        c = self.channels[self.selected]
        if command in ("SYST:REM", "SYST:LOC", "SYST:BEEP", "DISP:TEXT:CLE"):
            return
        if command.startswith('DISP:TEXT "'):
            return
        if command.startswith("INST:NSEL "):
            self.selected = command.split()[-1]
            if self.selected not in self.channels:
                raise TransportError("Invalid selected channel.")
        elif command.startswith("APPL "):
            c["voltage"], c["current"] = map(float, command[5:].split(","))
        elif command.startswith("VOLT:RANG "):
            c["range"] = {"LOW": "P8V", "HIGH": "P20V"}[command.split()[-1]]
        elif command.startswith("VOLT:PROT:STAT "):
            c["enabled"] = command.endswith("ON")
        elif command == "VOLT:PROT:CLE":
            c["trip"] = False
        elif command.startswith("*SAV "):
            self.stored[int(command.split()[-1])] = (deepcopy(self.channels), self.output)
        elif command.startswith("*RCL "):
            n = int(command.split()[-1])
            if n in self.stored:
                channels, self.output = self.stored[n]
                self.channels = deepcopy(channels)
            else:
                self.error = '-200,"Execution error"'
        elif command.startswith("VOLT:PROT "):
            c["ovp"] = float(command.split()[-1])
        elif command in ("OUTP ON", "OUTP OFF"):
            self.output = command == "OUTP ON"
        else:
            raise TransportError(f"Unknown E3648A demo command: {command}")

    def query(self, command):
        self._require()
        c = self.channels[self.selected]
        if command.startswith("MEM:STAT:NAME? "):
            return '"' + self.memory_names[int(command.split()[-1])] + '"'
        if command == "SYST:ERR?":
            error, self.error = self.error, '0,"No error"'
            return error
        resistance = 100. + int(self.selected)*20 + 3*sin(monotonic()-self.started)
        voltage = min(c["voltage"], c["current"]*resistance) if self.output else 0.
        current = voltage/resistance if self.output else 0.
        condition = 0 if not self.output else 1 if voltage < c["voltage"] else 2
        table = {
            "*IDN?": "Agilent Technologies,E3648A,DEMO-E3648A,2.4-6.1-2.1",
            "*OPC?": "1", "OUTP?": str(int(self.output)), "INST:NSEL?": "+"+self.selected,
            "OUTP:TRAC?": "0", "INST:COUP:TRIG?": "0", "VOLT:RANG?": c["range"],
            "VOLT?": f"{c['voltage']:+.8E}", "CURR?": f"{c['current']:+.8E}",
            "VOLT:PROT?": f"{c['ovp']:+.8E}", "VOLT:PROT:STAT?": str(int(c["enabled"])),
            "VOLT:PROT:TRIP?": str(int(c.get("trip", False))), "MEAS:VOLT?": f"{voltage:+.8E}",
            "MEAS:CURR?": f"{current:+.8E}",
            f"STAT:QUES:INST:ISUM{self.selected}:COND?": f"+{condition}", "DISP?": "1",
        }
        try:
            return table[command]
        except KeyError as exc:
            raise TransportError(f"Unknown E3648A demo query: {command}") from exc
