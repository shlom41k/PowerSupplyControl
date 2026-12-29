#!/usr/bin/env python3
"""PowerSupplyControl 1.5 research, Stage 1: FNIRSI DPS-150 read-only probe.

Requires pyserial for hardware access. No PowerSupplyControl imports.
The only transmitted frames are session start/end and four empty GET
requests. No voltage, current, output, protection, memory, baud or firmware
commands. Session start/end may temporarily change front-panel control mode.

Protocol references (unofficial, hardware verification still required):
https://habr.com/ru/articles/854460/
https://github.com/KochC/DPS-150-python-library
https://github.com/cajunpanda/dps150
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
import math
from pathlib import Path
import statistics
import struct
import sys
import time

# Explicit allowlist. No generic write or user-supplied command option.
REQUESTS = {
    "session_start": (0xC1, 0x00, b"\x01"),
    "model": (0xA1, 0xDE, b""),
    "firmware": (0xA1, 0xE0, b""),
    "version_df": (0xA1, 0xDF, b""),
    "snapshot": (0xA1, 0xFF, b""),
    "session_end": (0xC1, 0x00, b"\x00"),
}
EXPECTED_USB = (0x2E3C, 0x5740)
FLOAT_REGS = {
    0xC0: "input_v", 0xC1: "set_v", 0xC2: "set_i",
    0xC4: "temperature_c", 0xD1: "ovp_v", 0xD2: "ocp_a",
    0xD3: "opp_w", 0xD4: "otp_c", 0xD5: "lvp_v",
    0xD9: "capacity_ah", 0xDA: "energy_wh",
    0xE2: "limit_v", 0xE3: "limit_i",
}
STRING_REGS = {0xDE: "model", 0xDF: "version_df", 0xE0: "firmware"}
PROTECTION = ("OK", "OVP", "OCP", "OPP", "OTP", "LVP", "REP")


def checksum(reg: int, payload: bytes) -> int:
    return (reg + len(payload) + sum(payload)) & 0xFF


def request(name: str) -> bytes:
    cmd, reg, payload = REQUESTS[name]
    return bytes((0xF1, cmd, reg, len(payload))) + payload + bytes((checksum(reg, payload),))


@dataclass(frozen=True)
class Frame:
    command: int
    register: int
    payload: bytes
    raw: bytes


class Decoder:
    def __init__(self):
        self.pending = bytearray()
        self.noise = 0
        self.bad_checksum = 0

    def feed(self, chunk: bytes) -> list[Frame]:
        self.pending.extend(chunk)
        result = []
        while self.pending:
            if self.pending[0] != 0xF0:
                self.noise += 1
                del self.pending[0]
                continue
            if len(self.pending) < 4:
                break
            length = self.pending[3]
            size = length + 5
            if len(self.pending) < size:
                break
            raw = bytes(self.pending[:size])
            payload = raw[4:-1]
            if raw[-1] != checksum(raw[2], payload):
                self.bad_checksum += 1
                del self.pending[0]
                continue
            result.append(Frame(raw[1], raw[2], payload, raw))
            del self.pending[:size]
        return result


def number(data: bytes, offset: int = 0):
    value = struct.unpack_from("<f", data, offset)[0]
    return value if math.isfinite(value) else None


def flag(value: int):
    return {0: False, 1: True}.get(value, f"UNKNOWN({value})")


def mode(value: int) -> str:
    return {0: "CC", 1: "CV"}.get(value, f"UNKNOWN({value})")


def protection(value: int) -> str:
    return PROTECTION[value] if value < len(PROTECTION) else f"UNKNOWN({value})"


def decode(frame: Frame) -> dict:
    reg, data = frame.register, frame.payload
    # A session message is not a parameter response.
    if frame.command not in (0xA1, 0xB1):
        return {}
    if reg in STRING_REGS and data:
        try:
            value = data.split(b"\x00", 1)[0].decode("ascii").strip()
        except UnicodeDecodeError:
            return {}
        return {STRING_REGS[reg]: value} if value and value.isprintable() else {}
    if reg in FLOAT_REGS and len(data) == 4:
        return {FLOAT_REGS[reg]: number(data)}
    if reg == 0xC3 and len(data) == 12:
        return {key: number(data, i * 4)
                for i, key in enumerate(("out_v", "out_i", "out_p"))}
    if len(data) == 1:
        value = data[0]
        if reg == 0xDB:
            return {"output_enabled": flag(value)}
        if reg == 0xDC:
            return {"protection": protection(value), "protection_raw": value}
        if reg == 0xDD:
            return {"regulation_raw": mode(value)}
        if reg == 0xE1:
            return {"device_index_raw": value}
        if reg == 0xD8:
            return {"metering_enabled": flag(value)}
    if reg == 0xFF and len(data) >= 119:
        # Provisional layout from independent protocol research.
        offsets = {
            "input_v": 0, "set_v": 4, "set_i": 8, "out_v": 12,
            "out_i": 16, "out_p": 20, "temperature_c": 24,
            "ovp_v": 76, "ocp_a": 80, "opp_w": 84, "otp_c": 88,
            "lvp_v": 92, "capacity_ah": 99, "energy_wh": 103,
            "limit_v": 111, "limit_i": 115,
        }
        result = {key: number(data, offset) for key, offset in offsets.items()}
        for i in range(6):
            result[f"preset_{i+1}_v"] = number(data, 28 + i * 8)
            result[f"preset_{i+1}_a"] = number(data, 32 + i * 8)
        result.update(
            brightness_raw=data[96], volume_raw=data[97],
            metering_enabled=flag(data[98]), output_enabled=flag(data[107]),
            protection=protection(data[108]), protection_raw=data[108],
            regulation_raw=mode(data[109]), device_index_raw=data[110],
            snapshot_len=len(data),
        )
        return result
    return {}


def matches_model(model: str) -> bool:
    normalized = "".join(c for c in model.lower() if c.isascii() and c.isalnum())
    return normalized in {"dps150", "fnirsidps150"}


class Trace:
    def __init__(self, file):
        self.file = file
        self.start = time.monotonic()

    def __call__(self, message):
        line = f"{time.monotonic() - self.start:9.3f} s | {message}"
        print(line, flush=True)
        self.file.write(line + "\n")
        self.file.flush()


class Probe:
    def __init__(self, ser, log):
        self.ser, self.log = ser, log
        self.decoder = Decoder()
        self.state = {}
        self.sources = {}
        self.counts = Counter()
        self.passive_samples = []
        self.rx_bytes = 0
        self.bad_model = None

    def send(self, name):
        raw = request(name)
        self.log(f"TX {name}: {raw.hex(' ')}")
        written = self.ser.write(raw)
        if written != len(raw):
            raise IOError(f"Short serial write: {written}/{len(raw)}")
        # Allow the firmware to process the request without changing baud.

    def receive(self, seconds, passive=False):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            chunk = self.ser.read(max(1, min(4096, self.ser.in_waiting)))
            if not chunk:
                continue
            now = time.monotonic()
            self.rx_bytes += len(chunk)
            self.log(f"RX chunk {len(chunk)} bytes: {chunk.hex(' ')}")
            for frame in self.decoder.feed(chunk):
                reg = frame.register
                self.counts[(frame.command, reg)] += 1
                values = decode(frame)
                self.log(f"FRAME cmd=0x{frame.command:02X} reg=0x{reg:02X} "
                         f"len={len(frame.payload)} checksum=OK"
                         + (" (provisional snapshot layout)" if reg == 0xFF else ""))
                if values:
                    self.log("  " + ", ".join(f"{key}={value!r}" for key, value in values.items()))
                    for key, value in values.items():
                        self.state[key] = value
                        self.sources[key] = f"0x{reg:02X}"
                if "model" in values and not matches_model(values["model"]):
                    self.bad_model = values["model"]
                if passive and reg == 0xC3 and "out_v" in values:
                    self.passive_samples.append(now)
            if self.bad_model:
                raise RuntimeError(f"Unexpected model {self.bad_model!r}; stopping requests.")

    def describe(self):
        self.log("=== SUMMARY (last received values, not verified hardware state) ===")
        for key in sorted(self.state):
            self.log(f"  {key:22s}: {self.state[key]!r} [reg {self.sources[key]}]")
        required = ("model", "firmware", "set_v", "set_i", "out_v", "out_i",
                    "out_p", "output_enabled", "regulation_raw", "protection")
        missing = [key for key in required if self.state.get(key) is None]
        unknown = [key for key in required
                   if isinstance(self.state.get(key), str)
                   and self.state[key].startswith("UNKNOWN(")]
        self.log("Missing fields: " + (", ".join(missing) if missing else "none"))
        self.log("Unknown fields: " + (", ".join(unknown) if unknown else "none"))
        self.log(f"RX bytes={self.rx_bytes}; decoded frames={sum(self.counts.values())}; "
                 f"discarded bytes={self.decoder.noise}; "
                 f"bad checksums={self.decoder.bad_checksum}; "
                 f"unfinished bytes={len(self.decoder.pending)}")
        if self.decoder.pending:
            self.log(f"Pending raw bytes: {bytes(self.decoder.pending).hex(' ')}")
        for (cmd, reg), count in sorted(self.counts.items()):
            self.log(f"  cmd=0x{cmd:02X} reg=0x{reg:02X} count={count}")
        times = self.passive_samples
        self.log(f"Passive C3 measurement frames: {len(times)}")
        if len(times) > 1 and times[-1] > times[0]:
            intervals = [(b-a)*1000 for a, b in zip(times, times[1:])]
            self.log(f"USB arrival rate: {(len(times)-1)/(times[-1]-times[0]):.2f} frames/s; "
                     f"median interarrival: {statistics.median(intervals):.1f} ms")
            self.log("USB arrival times may be batched; not a hardware sample-rate guarantee.")
        if self.state.get("output_enabled") is True:
            self.log("WARNING: device reported OUTPUT ON; physically verify the output.")
        return not missing and not unknown and self.bad_model is None


def self_test():
    def rx(reg, payload, cmd=0xA1):
        return bytes((0xF0, cmd, reg, len(payload))) + payload + bytes((checksum(reg, payload),))

    assert request("session_start") == bytes.fromhex("f1 c1 00 01 01 02")
    assert request("session_end") == bytes.fromhex("f1 c1 00 01 00 01")
    assert request("model") == bytes.fromhex("f1 a1 de 00 de")
    assert request("firmware") == bytes.fromhex("f1 a1 e0 00 e0")
    assert request("version_df") == bytes.fromhex("f1 a1 df 00 df")
    assert request("snapshot") == bytes.fromhex("f1 a1 ff 00 ff")
    assert {request(n)[1] for n in REQUESTS} == {0xA1, 0xC1}
    try:
        request("output_on")
    except KeyError:
        pass
    else:
        raise AssertionError("Unexpected command accepted")
    a, b = rx(0xDE, b"DPS-150\x00"), rx(0xC3, struct.pack("<fff", 3.0, 0.5, 1.5))
    parser = Decoder()
    assert parser.feed(b"\x11\x22" + a[:3]) == []
    frames = parser.feed(a[3:] + b)
    assert len(frames) == 2 and parser.noise == 2
    assert decode(frames[0]) == {"model": "DPS-150"}
    assert decode(frames[1]) == {"out_v": 3.0, "out_i": 0.5, "out_p": 1.5}
    broken = bytearray(a)
    broken[-1] ^= 1
    frames = parser.feed(broken + b)
    assert len(frames) == 1 and parser.bad_checksum == 1
    bulk = bytearray(139)
    struct.pack_into("<fff", bulk, 0, 24, 5, 0.5)
    struct.pack_into("<fff", bulk, 12, 4.99, 0.25, 1.2475)
    struct.pack_into("<ff", bulk, 111, 23, 5)
    bulk[107:110] = bytes((0, 0, 1))
    decoded = decode(Decoder().feed(rx(0xFF, bulk))[0])
    assert decoded["set_v"] == 5 and decoded["output_enabled"] is False
    assert decoded["limit_v"] == 23 and decoded["snapshot_len"] == 139
    assert decode(Decoder().feed(rx(0xFF, b"\x00"*118))[0]) == {}
    assert decode(Decoder().feed(rx(0xDB, b"\x02"))[0]) == {"output_enabled": "UNKNOWN(2)"}
    assert decode(Decoder().feed(rx(0xC3, b"\x00"))[0]) == {}
    assert decode(Decoder().feed(rx(0xC0, struct.pack("<f", math.nan)))[0]) == {"input_v": None}
    assert matches_model("FNIRSI DPS-150") and not matches_model("DPS-151")
    print("SELF-TEST PASS: safe TX allowlist, frame splitting, framing/checksum, "
          "scalar and bulk decoding, malformed data, model matching.")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("port", nargs="?", help="Explicit DPS-150 COM port, e.g. COM9")
    parser.add_argument("--list", action="store_true", help="List ports without opening them")
    parser.add_argument("--self-test", action="store_true", help="Offline codec tests, no serial access")
    parser.add_argument("--no-rtscts", action="store_true", help="Disable host RTS/CTS flow control")
    parser.add_argument("--baud", type=int, choices=(9600,19200,38400,57600,115200), default=115200,
                        help="Host serial setting only; no baud command is sent to device")
    parser.add_argument("--observe", type=float, default=4.0, help="Passive telemetry seconds (1-30)")
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    if not args.list and not args.port:
        parser.error("Specify a COM port or --list.")
    if not 1 <= args.observe <= 30:
        parser.error("--observe must be between 1 and 30 seconds.")
    try:
        import serial
        from serial.tools import list_ports
    except ImportError:
        print("pyserial is required. Use the PowerSupplyControl virtual environment.")
        return 2
    ports = list(list_ports.comports())
    if args.list:
        for info in sorted(ports, key=lambda p: p.device):
            mark = " [candidate DPS-150 USB identity]" if (info.vid, info.pid) == EXPECTED_USB else ""
            print(f"{info.device}: {info.description} | {info.hwid}{mark}")
        return 0
    selected = next((p for p in ports if p.device.casefold() == args.port.casefold()), None)
    if selected:
        print(f"Selected: {selected.device} | {selected.description} | {selected.hwid}")
        if (selected.vid, selected.pid) != EXPECTED_USB:
            print("USB identity differs from the known DPS-150 candidate; verify model/port manually.")
    else:
        print("Selected port not found in enumeration; verify port manually.")
    print("Close official FNIRSI software and PowerSupplyControl.")
    print("Disconnect load and external output-side power/control wiring; physically verify OUTPUT OFF.")
    print("Keep only the normal input supply and USB data connection for this test.")
    print("Session start/end can temporarily change front-panel control mode.")
    print("No output, setpoint, protection, memory, baud or firmware writes will be sent.")
    try:
        if input("Confirm this port is connected ONLY to DPS-150. Type YES: ").strip() != "YES":
            print("Cancelled; no serial port opened.")
            return 1
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled; no serial port opened.")
        return 1
    path = Path.cwd() / f"fnirsi_dps150_probe_{datetime.now():%Y%m%d_%H%M%S_%f}.log"
    status = 1
    with path.open("x", encoding="utf-8") as file:
        log = Trace(file)
        log(f"Stage 1; port={args.port}; baud={args.baud}; 8N1; RTS/CTS={not args.no_rtscts}")
        if selected:
            log(f"USB description={selected.description!r}; hardware ID={selected.hwid!r}")
        try:
            with serial.Serial(args.port, args.baud, bytesize=8, parity="N", stopbits=1,
                               timeout=0.05, write_timeout=2, rtscts=not args.no_rtscts,
                               dsrdtr=False, xonxoff=False) as ser:
                probe = Probe(ser, log)
                attempted_start = False
                cleanup_ok = True
                test_ok = False
                try:
                    log("=== OPEN / SESSION START ===")
                    time.sleep(0.25)
                    attempted_start = True
                    probe.send("session_start")
                    probe.receive(0.5)
                    log("=== READ-ONLY REQUESTS ===")
                    for name in ("model", "firmware", "version_df", "snapshot"):
                        probe.send(name)
                        probe.receive(1.2)
                    log("=== PASSIVE TELEMETRY (no commands) ===")
                    probe.receive(args.observe, passive=True)
                    test_ok = probe.describe()
                except (Exception, KeyboardInterrupt) as exc:
                    log(f"TEST INTERRUPTED: {type(exc).__name__}: {exc}")
                    if probe.bad_model is None:
                        probe.describe()
                finally:
                    if attempted_start:
                        try:
                            log("=== SESSION END ===")
                            probe.send("session_end")
                            # Give the outbound packet time to reach the device.
                            time.sleep(0.2)
                            log("Session end sent; local front-panel mode not independently verified.")
                        except (Exception, KeyboardInterrupt) as exc:
                            cleanup_ok = False
                            log(f"Session end failed: {type(exc).__name__}: {exc}")
                status = 0 if test_ok and cleanup_ok else 1
                log(f"RESULT: {'READOUT COMPLETE' if status == 0 else 'INCOMPLETE / REVIEW LOG'}")
        except (Exception, KeyboardInterrupt) as exc:
            status = 1
            log(f"ERROR: {type(exc).__name__}: {exc}")
        log("Port closed. Verify OUTPUT OFF and normal front-panel control physically.")
        log("Do not reconnect loads until the instrument state has been checked.")
    print(f"Trace saved to: {path}")
    return status


if __name__ == "__main__":
    sys.exit(main())
