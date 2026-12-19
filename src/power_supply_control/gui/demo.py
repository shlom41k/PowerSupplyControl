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
        self.ovp, self.ocp = self.voltage + .5, self.current
        self.ovp_enabled = self.ocp_enabled = False
        self.ovp_tripped = self.ocp_tripped = False
        self.slot_protection = {n: (self.ovp, self.ocp, False, False) for n in self.slots}
        self.resistance_override = None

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
        elif command.startswith(("VOLT:PROT ", "CURR:PROT ")):
            value = float(command.split()[1])
            if command.startswith("VOLT"):
                self.ovp = value
            else:
                self.ocp = value
        elif command.startswith(("VOLT:PROT:STAT ", "CURR:PROT:STAT ")):
            enabled = command.endswith(" ON")
            if command.startswith("VOLT"):
                self.ovp_enabled = enabled
            else:
                self.ocp_enabled = enabled
        elif command == "VOLT:PROT:CLE":
            self.ovp_tripped = False
        elif command == "CURR:PROT:CLE":
            self.ocp_tripped = False
        elif command.startswith("*SAV "):
            slot = int(command.split()[1])
            self.slots[slot] = (self.voltage, self.current, self.range, self.output)
            self.slot_protection[slot] = (self.ovp, self.ocp, self.ovp_enabled, self.ocp_enabled)
        elif command.startswith("*RCL "):
            slot = int(command.split()[1])
            self.voltage, self.current, self.range, self.output = self.slots[slot]
            if slot in self.slot_protection:
                self.ovp, self.ocp, self.ovp_enabled, self.ocp_enabled = self.slot_protection[slot]
        else:
            raise TransportError(f"Unknown demo command: {command}")

    def query(self, command):
        self._check()
        resistance = self.resistance_override or (34 + 2*sin((monotonic()-self.started)/5))
        voltage = min(self.voltage, self.current*resistance) if self.output else 0.0
        measured_current = voltage/resistance
        condition = 0 if not self.output else (1 if self.current*resistance < self.voltage else 2)
        if self.output and self.ovp_enabled and voltage > self.ovp:
            self.ovp_tripped = True
        if self.output and self.ocp_enabled and measured_current > self.ocp:
            self.ocp_tripped = True
        if self.ovp_tripped or self.ocp_tripped:
            condition = (512 if self.ovp_tripped else 0) | (1024 if self.ocp_tripped else 0)
            voltage = measured_current = 0.0
        low, high = ("P35V", "P60V") if self.depth == 5 else ("P25V", "P50V")
        if command.startswith("MEM:STAT:NAME? ") and self.depth == 5:
            return f'"{self.names.get(int(command.split()[1]), "")}"'
        values = {
            "VOLT:PROT?": str(self.ovp), "VOLT:PROT:STAT?": str(int(self.ovp_enabled)),
            "VOLT:PROT? MIN": "1", "VOLT:PROT? MAX": "66" if self.depth == 5 else "55",
            "VOLT:PROT:TRIP?": str(int(self.ovp_tripped)),
            "CURR:PROT?": str(self.ocp), "CURR:PROT:STAT?": str(int(self.ocp_enabled)),
            "CURR:PROT? MIN": "0", "CURR:PROT? MAX": "7.5",
            "CURR:PROT:TRIP?": str(int(self.ocp_tripped)),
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
