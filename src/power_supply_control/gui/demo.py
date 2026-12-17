"""Isolated demonstration instruments. No hardware access in demo mode."""
from math import sin
from time import monotonic

from ..transport.base import Transport, TransportError
from ..transport.serial_transport import SerialSettings

DEMO_PORTS = [("COM35", "Simulated E3645A"), ("COM37", "Simulated E3634A")]


class DemoTransport(Transport):
    def __init__(self, settings: SerialSettings):
        if settings.port not in dict(DEMO_PORTS):
            raise TransportError("Unknown demo port")
        self.model = "E3645A" if settings.port == "COM35" else "E3634A"
        self.depth = 5 if self.model == "E3645A" else 3
        self.voltage, self.current = (12.0, 0.5) if self.depth == 5 else (5.0, 0.2)
        self.output = False
        self.range = "LOW"
        self.open = False
        self.display = ""
        self.slots = {n: (self.voltage, self.current, "LOW", False) for n in range(1, self.depth+1)}
        self.names = {1: "BENCH", 2: "TEST"} if self.depth == 5 else {}
        self.started = monotonic()

    def connect(self):
        self.open = True

    def close(self):
        self.open = False

    def _check(self):
        if not self.open:
            raise TransportError("Demo connection is closed")

    def write(self, command):
        self._check()
        if command in ("SYST:REM", "SYST:LOC", "SYST:BEEP"):
            return
        if command.startswith('DISP:TEXT "'):
            self.display = command.split('"')[1]
        elif command == "DISP:TEXT:CLE":
            self.display = ""
        elif command.startswith("APPL "):
            self.voltage, self.current = map(float, command[5:].split(","))
        elif command.startswith("VOLT:RANG "):
            self.range = command.split()[1]
        elif command.startswith("VOLT "):
            self.voltage = float(command.split()[1])
        elif command.startswith("CURR "):
            self.current = float(command.split()[1])
        elif command.startswith("OUTP "):
            self.output = command == "OUTP ON"
        elif command.startswith("*SAV "):
            self.slots[int(command.split()[1])] = (self.voltage, self.current, self.range, self.output)
        elif command.startswith("*RCL "):
            self.voltage, self.current, self.range, self.output = self.slots[int(command.split()[1])]
        else:
            raise TransportError(f"Unknown demo command: {command}")

    def query(self, command):
        self._check()
        resistance = 34 + 2*sin((monotonic()-self.started)/5)
        voltage = min(self.voltage, self.current*resistance) if self.output else 0.0
        measured_current = voltage/resistance
        condition = 0 if not self.output else (1 if self.current*resistance < self.voltage else 2)
        low, high = ("P35V", "P60V") if self.depth == 5 else ("P25V", "P50V")
        if command.startswith("MEM:STAT:NAME? ") and self.depth == 5:
            return f'"{self.names.get(int(command.split()[1]), "")}"'
        values = {
            "*IDN?": f"Agilent Technologies,{self.model},0,DEMO",
            "*OPC?": "1", "OUTP?": str(int(self.output)),
            "VOLT:RANG?": low if self.range == "LOW" else high,
            "VOLT?": str(self.voltage), "CURR?": str(self.current),
            "MEAS:VOLT?": f"{voltage:.6f}", "MEAS:CURR?": f"{measured_current:.6f}",
            "STAT:QUES:COND?": str(condition), "DISP?": "1",
            "SYST:ERR?": '+0,"No error"',
        }
        if command not in values:
            raise TransportError(f"Unknown demo query: {command}")
        return values[command]
