#!/usr/bin/env python3
"""PowerSupplyControl 1.5 research — Stage 2A: verify basic DPS-150 commands.

Place this beside fnirsi_dps150_readonly_probe.py in examples/.
Default: read-only latency test. --enable-test additionally authorizes a
fixed, unloaded 1 V / 0.1 A control experiment with explicit prompts.
No protection, preset, baud or firmware writes. Working setpoints remain
changed after the experiment. This is not yet a production driver.
"""
from __future__ import annotations

import argparse
from datetime import datetime
from math import isclose, isfinite
from pathlib import Path
import struct
import sys
from time import monotonic, sleep

from fnirsi_dps150_readonly_probe import (
    Decoder, Frame, Trace, checksum, decode, matches_model, request, EXPECTED_USB,
)

TEST_V = 1.0
TEST_I = 0.1
# Known-good V1.2 snapshot length from the actual hardware trace.
SNAPSHOT_LEN = 139
# These are readback matching tolerances, not instrument accuracy specs.
V_TOL = 0.002
I_TOL = 0.002


class ProbeError(RuntimeError):
    pass


def setting_packet(name: str) -> bytes:
    """The bench experiment has a deliberately tiny TX allowlist."""
    table = {
        "current_test": (0xC2, struct.pack("<f", TEST_I)),
        "voltage_test": (0xC1, struct.pack("<f", TEST_V)),
        "output_on": (0xDB, b"\x01"),
        "output_off": (0xDB, b"\x00"),
    }
    reg, payload = table[name]
    return bytes((0xF1, 0xB1, reg, len(payload))) + payload + bytes((checksum(reg, payload),))


def validate_snapshot(frame: Frame) -> dict:
    if frame.command != 0xA1 or frame.register != 0xFF or len(frame.payload) != SNAPSHOT_LEN:
        raise ProbeError("Unexpected snapshot format; no control commands authorized.")
    state = decode(frame)
    numeric = ("input_v", "set_v", "set_i", "out_v", "out_i", "out_p",
               "temperature_c", "limit_v", "limit_i", "ovp_v", "ocp_a", "opp_w",
               "otp_c", "lvp_v")
    if any(not isinstance(state.get(k), (int, float)) or not isfinite(state[k]) for k in numeric):
        raise ProbeError("Invalid numeric snapshot.")
    if type(state.get("output_enabled")) is not bool:
        raise ProbeError("Unknown output state.")
    if state.get("regulation_raw") not in ("CV", "CC"):
        raise ProbeError("Unknown regulation state.")
    if not isinstance(state.get("protection_raw"), int):
        raise ProbeError("Unknown protection status.")
    return state


def require_off_and_healthy(state):
    if state["output_enabled"] or state["protection"] != "OK":
        raise ProbeError("Output must be OFF and protection must report OK.")


def require_test_bounds(state):
    # Use conservative nominal bounds as well as live limits.
    if not (TEST_V < min(30.0, state["limit_v"], state["ovp_v"]) and
            TEST_I < min(5.0, state["limit_i"], state["ocp_a"]) and
            TEST_V * TEST_I < state["opp_w"] and
            state["input_v"] > max(state["lvp_v"], TEST_V) and
            state["temperature_c"] < state["otp_c"]):
        raise ProbeError("Test settings conflict with reported device limits or protections.")


def require_test_values(state):
    if not (isclose(state["set_v"], TEST_V, rel_tol=0, abs_tol=V_TOL) and
            isclose(state["set_i"], TEST_I, rel_tol=0, abs_tol=I_TOL)):
        raise ProbeError("Test setpoints not confirmed by snapshot.")


class DiagnosticSession:
    """Sequential binary transactions independent of SCPI and GUI.

    Not thread-safe by design: a single test thread owns the COM port.
    A failed read disables further mutating operations except emergency OFF.
    """
    def __init__(self, ser, log, timeout=2.0, settle=0.1):
        self.ser, self.log = ser, log
        self.timeout, self.settle = timeout, settle
        self.decoder = Decoder()
        self.latest = {}
        self.started = False
        self.identified = False
        self.writes_authorized = False
        self.failed = False
        self.on_attempted = False
        self.last_off_verified = False
        self.closed = False

    def _send(self, label, raw):
        self.log(f"TX {label}: {raw.hex(' ')}")
        if self.ser.write(raw) != len(raw):
            self.failed = True
            raise ProbeError("Short serial write.")

    def _read(self):
        chunk = self.ser.read(max(1, min(4096, self.ser.in_waiting)))
        if not chunk:
            return []
        self.log(f"RX {len(chunk)} bytes: {chunk.hex(' ')}")
        frames = self.decoder.feed(chunk)
        for frame in frames:
            vals = decode(frame)
            self.latest.update(vals)
            self.log(f"FRAME cmd={frame.command:02X} reg={frame.register:02X} "
                     f"len={len(frame.payload)} checksum=OK")
            if frame.register in (0xDE, 0xDF, 0xE0, 0xC1, 0xC2, 0xDB, 0xDC, 0xDD):
                self.log(f"  {vals}")
        return frames

    def drain(self, seconds=0.05):
        until = monotonic() + seconds
        while monotonic() < until:
            self._read()

    def query(self, label, reg):
        if self.closed:
            raise ProbeError("Session closed.")
        start = monotonic()
        self._send(label, request(label))
        deadline = start + self.timeout
        try:
            while monotonic() < deadline:
                frames = self._read()
                for f in frames:
                    if f.command == 0xA1 and f.register == reg:
                        elapsed = (monotonic()-start)*1000
                        self.log(f"REPLY {label}: {elapsed:.1f} ms")
                        return f
            raise ProbeError(f"Timeout waiting for {label}; no automatic retry.")
        except BaseException:
            self.failed = True
            raise

    def connect(self):
        self.started = True
        self._send("session_start", request("session_start"))
        self.drain(0.25)
        model = decode(self.query("model", 0xDE)).get("model", "")
        if not matches_model(model):
            raise ProbeError(f"Unexpected instrument {model!r}.")
        fw = decode(self.query("firmware", 0xE0)).get("firmware", "")
        ver = decode(self.query("version_df", 0xDF)).get("version_df", "")
        self.log(f"IDENTIFIED: {model}; firmware={fw}; version_DF={ver}")
        # Only the firmware/layout evidenced by the real trace may be written
        # by this particular control experiment.
        self.identified = model == "DPS-150" and fw == "V1.2"
        return self.snapshot("INITIAL")

    def snapshot(self, label):
        try:
            self.drain()
            f = self.query("snapshot", 0xFF)
            state = validate_snapshot(f)
        except BaseException:
            self.failed = True
            raise
        self.log(f"{label}: OUTPUT={'ON' if state['output_enabled'] else 'OFF'}; "
                 f"set={state['set_v']:.6f} V / {state['set_i']:.6f} A; "
                 f"meas={state['out_v']:.6f} V / {state['out_i']:.6f} A / "
                 f"{state['out_p']:.6f} W; raw mode={state['regulation_raw']}; "
                 f"protection={state['protection']}; "
                 f"limits={state['limit_v']:.4f} V / {state['limit_i']:.4f} A")
        self.last_off_verified = not state["output_enabled"]
        return state

    def authorize(self, state):
        if not self.identified or self.failed:
            raise ProbeError("This experiment requires verified DPS-150 firmware V1.2.")
        require_off_and_healthy(state)
        require_test_bounds(state)
        self.writes_authorized = True

    def set_and_verify(self, label, before):
        if label not in ("current_test", "voltage_test"):
            raise ProbeError("Expected an authorized test setpoint command.")
        if not self.writes_authorized or self.failed:
            raise ProbeError("Writes not authorized or prior transaction failed.")
        require_off_and_healthy(before)
        require_test_bounds(before)
        start = monotonic()
        self.last_off_verified = False
        self._send(label, setting_packet(label))
        self.drain(self.settle)
        state = self.snapshot(label.upper())
        self.log(f"WRITE + READBACK {label}: {(monotonic()-start)*1000:.1f} ms")
        try:
            require_off_and_healthy(state)
            if label == "current_test":
                if not (isclose(state["set_i"], TEST_I, abs_tol=I_TOL, rel_tol=0) and
                        isclose(state["set_v"], before["set_v"], abs_tol=V_TOL, rel_tol=0)):
                    raise ProbeError("Current limit or unchanged voltage not confirmed.")
            elif label == "voltage_test":
                require_test_values(state)
            else:
                raise ProbeError("Unexpected setting label.")
        except BaseException:
            self.failed = True
            raise
        return state

    def enable(self):
        if not self.writes_authorized or self.failed:
            raise ProbeError("Enable not authorized.")
        state = self.snapshot("PRE-ENABLE")
        require_off_and_healthy(state)
        require_test_bounds(state)
        require_test_values(state)
        start = monotonic()
        # Mark before sending, since even a failed write could reach hardware.
        self.on_attempted = True
        self.last_off_verified = False
        self._send("output_on", setting_packet("output_on"))
        self.drain(self.settle)
        state = self.snapshot("OUTPUT ON")
        self.log(f"WRITE + READBACK output_on: {(monotonic()-start)*1000:.1f} ms")
        if not state["output_enabled"] or state["protection"] != "OK":
            raise ProbeError("ON state not confirmed or protection active.")
        require_test_values(state)
        # A second fresh snapshot after two nominal telemetry periods.
        self.drain(1.1)
        state = self.snapshot("OUTPUT ON SETTLED")
        if not state["output_enabled"] or state["protection"] != "OK":
            raise ProbeError("ON state changed or protection active.")
        require_test_values(state)
        return state

    def off(self, *, verify=True):
        if not self.identified or not self.writes_authorized:
            raise ProbeError("OFF command requires explicit unloaded-control authorization.")
        self.last_off_verified = False
        start = monotonic()
        self._send("output_off", setting_packet("output_off"))
        # A lost reply leaves the stream ambiguous; do not label a later
        # snapshot as a verified response to the OFF command.
        if not verify:
            self.log("Best-effort OFF sent. State UNKNOWN. Check front panel immediately.")
            return None
        self.drain(self.settle)
        state = self.snapshot("OUTPUT OFF")
        if state["output_enabled"]:
            self.last_off_verified = False
            raise ProbeError("OUTPUT OFF not confirmed.")
        self.log(f"WRITE + READBACK output_off: {(monotonic()-start)*1000:.1f} ms")
        return state

    def close(self):
        if self.closed:
            return
        try:
            if self.writes_authorized and (self.on_attempted or not self.last_off_verified):
                if not self.last_off_verified:
                    self.log("Cleanup: trying best-effort OFF, even after an interrupted transaction.")
                    try:
                        self.off(verify=not self.failed)
                    except BaseException as exc:
                        self.log(f"OFF cleanup unverified: {exc}")
            if self.started:
                self._send("session_end", request("session_end"))
                sleep(0.2)
                self.log("Session end sent; local mode not independently verified.")
        finally:
            self.closed = True


def run_hardware(port, enable_test):
    try:
        import serial
        from serial.tools import list_ports
    except ImportError:
        print("Use the project virtual environment (pyserial required).")
        return 2
    info = next((p for p in list_ports.comports() if p.device.casefold() == port.casefold()), None)
    if info is None or (info.vid, info.pid) != EXPECTED_USB:
        print("Refused: port is not the known VID:PID 2E3C:5740.")
        return 2
    print(f"{info.device}: {info.description} | {info.hwid}")
    print("Close PowerSupplyControl and FNIRSI PC software.")
    print("Disconnect all loads and output-side external sources/wiring; physically verify OUTPUT OFF.")
    print("Keep the normal input supply and USB data connection.")
    if enable_test:
        print("Experiment may energize the unloaded output at 1 V / 0.1 A.")
        print("Afterward output is commanded OFF; working settings remain 1 V / 0.1 A.")
        print("No preset, protection or other persistent configuration command is sent.")
    try:
        if input("Confirm identified port and OUTPUT OFF. Type YES: ").strip() != "YES":
            return 1
    except (EOFError, KeyboardInterrupt):
        return 1
    path = Path.cwd() / f"fnirsi_dps150_control_{datetime.now():%Y%m%d_%H%M%S_%f}.log"
    success = False
    with path.open("x", encoding="utf-8") as file:
        log = Trace(file)
        log(f"Stage 2A; {port}; 115200 8N1 RTS/CTS=True; write test={enable_test}")
        try:
            with serial.Serial(port, 115200, bytesize=8, parity="N", stopbits=1,
                               timeout=0.05, write_timeout=2.0, rtscts=True,
                               dsrdtr=False, xonxoff=False) as ser:
                session = DiagnosticSession(ser, log)
                try:
                    sleep(0.25)
                    state = session.connect()
                    require_off_and_healthy(state)
                    for i in range(3):
                        state = session.snapshot(f"LATENCY {i+1}")
                        require_off_and_healthy(state)
                    if enable_test:
                        if input("Both loads and output-side wiring disconnected? Type WRITE: ").strip() != "WRITE":
                            raise ProbeError("Write test cancelled.")
                        state = session.snapshot("PRE-WRITE")
                        session.authorize(state)
                        # If a write is attempted, assume output status is
                        # unknown until a fresh snapshot confirms it.
                        state = session.set_and_verify("current_test", state)
                        state = session.set_and_verify("voltage_test", state)
                        if input("Confirm physically unloaded output. Type ENABLE: ").strip() != "ENABLE":
                            raise ProbeError("Enable cancelled. Working settings may have changed.")
                        state = session.enable()
                        if state["regulation_raw"] != "CV" or not isclose(state["out_v"], TEST_V, abs_tol=0.15):
                            raise ProbeError("Settled voltage/mode differs from expected unloaded CV.")
                        state = session.off()
                        require_off_and_healthy(state)
                        require_test_values(state)
                    success = True
                except BaseException as exc:
                    session.failed = True
                    log(f"TEST STOPPED: {type(exc).__name__}: {exc}")
                finally:
                    session.close()
                    if session.writes_authorized and not session.last_off_verified:
                        success = False
                        log("WARNING: OUTPUT OFF not verified. Check front panel immediately.")
        except BaseException as exc:
            success = False
            log(f"ERROR: {type(exc).__name__}: {exc}")
        log("RESULT: " + ("PASS" if success else "INCOMPLETE"))
        log("Physically verify OUTPUT OFF and normal front-panel control before reconnecting anything.")
    print(f"Trace saved to: {path}")
    return 0 if success else 1


class FakeSerial:
    """Minimal deterministic protocol emulator; never opens a COM port."""
    def __init__(self, snapshot):
        self.snapshot = bytearray(snapshot)
        self.pending = bytearray()
        self.writes = []
        self.drop_next_snapshot = False
        self.ignore_set = False
        self.drop_on_readback = False
        self.remote = False

    @property
    def in_waiting(self):
        return len(self.pending)

    def emit(self, reg, payload):
        self.pending.extend(bytes((0xF0, 0xA1, reg, len(payload))) + payload +
                            bytes((checksum(reg, payload),)))

    def read(self, size):
        if not self.pending:
            sleep(0.001)
            return b""
        data = bytes(self.pending[:min(size, 7)])
        del self.pending[:len(data)]
        return data

    def write(self, raw):
        assert raw[0] == 0xF1 and raw[3] == len(raw)-5 and raw[-1] == checksum(raw[2], raw[4:-1])
        self.writes.append(raw)
        cmd, reg, payload = raw[1], raw[2], raw[4:-1]
        if cmd == 0xC1:
            self.remote = payload == b"\x01"
        elif cmd == 0xA1:
            if reg == 0xDE:
                self.emit(reg, b"DPS-150")
            elif reg == 0xE0:
                self.emit(reg, b"V1.2")
            elif reg == 0xDF:
                self.emit(reg, b"V1.0")
            elif reg == 0xFF:
                # Inject an unsolicited sample before each solicited snapshot.
                self.emit(0xC3, bytes(self.snapshot[12:24]))
                if not self.drop_next_snapshot:
                    self.emit(reg, bytes(self.snapshot))
                self.drop_next_snapshot = False
        elif cmd == 0xB1 and not self.ignore_set:
            if reg == 0xC1:
                self.snapshot[4:8] = payload
            elif reg == 0xC2:
                self.snapshot[8:12] = payload
            elif reg == 0xDB:
                self.snapshot[107] = payload[0]
                self.snapshot[12:16] = self.snapshot[4:8] if payload[0] else bytes(4)
                if payload[0] and self.drop_on_readback:
                    self.drop_next_snapshot = True
            else:
                raise AssertionError("Unknown mutation")
        return len(raw)


def self_test():
    # Genuine V1.2 0xFF frame from Stage 1 (no USB identity/serial number).
    raw = bytes.fromhex(
        "f0 a1 ff 8b 9c 2a c3 41 00 00 a0 40 97 99 99 3e 00 00 00 00 00 00 00 00 00 "
        "00 00 00 1e 80 d8 41 00 00 a0 40 00 00 80 3f 00 00 40 41 00 00 00 40 32 33 "
        "53 40 0b d7 a3 3b 00 00 a0 40 00 00 80 3f 00 00 98 41 00 00 40 40 00 00 a0 "
        "40 00 00 80 3f 00 00 f0 41 33 33 a3 40 00 00 16 43 00 00 a0 42 00 00 a0 40 "
        "0a 02 01 00 00 00 00 00 00 00 00 00 00 01 01 02 91 c1 41 33 33 a3 40 00 00 "
        "f0 41 33 33 a3 40 00 00 16 43 00 00 c6 42 00 00 f0 41 2f "
    )
    frame = Decoder().feed(raw)[0]
    state = validate_snapshot(frame)
    assert state["set_v"] == 5 and not state["output_enabled"]
    assert isclose(state["set_i"], .3, abs_tol=1e-5)
    fake = FakeSerial(frame.payload)
    session = DiagnosticSession(fake, lambda msg: None, timeout=0.1, settle=0.001)
    initial = session.connect()
    try:
        session.enable()
        raise AssertionError("Enable accepted without authorization.")
    except ProbeError:
        pass
    session.authorize(initial)
    current = session.set_and_verify("current_test", initial)
    voltage = session.set_and_verify("voltage_test", current)
    require_test_values(voltage)
    assert session.enable()["output_enabled"]
    assert not session.off()["output_enabled"]
    session.close()
    assert not fake.remote
    assert {f[2] for f in fake.writes if f[1] == 0xB1} == {0xC1, 0xC2, 0xDB}

    fake = FakeSerial(frame.payload)
    session = DiagnosticSession(fake, lambda msg: None, timeout=0.04, settle=0.001)
    state = session.connect()
    session.authorize(state)
    fake.ignore_set = True
    try:
        session.set_and_verify("current_test", state)
        raise AssertionError("Ignored write was not detected.")
    except ProbeError:
        assert session.failed
    session.close()

    fake = FakeSerial(frame.payload)
    session = DiagnosticSession(fake, lambda msg: None, timeout=0.04, settle=0.001)
    state = session.connect()
    session.authorize(state)
    fake.drop_next_snapshot = True
    try:
        session.set_and_verify("current_test", state)
        raise AssertionError("Missing snapshot was not detected.")
    except ProbeError:
        assert session.failed
    session.close()
    fake = FakeSerial(frame.payload)
    session = DiagnosticSession(fake, lambda msg: None, timeout=0.04, settle=0.001)
    state = session.connect()
    session.authorize(state)
    state = session.set_and_verify("current_test", state)
    state = session.set_and_verify("voltage_test", state)
    fake.drop_on_readback = True
    try:
        session.enable()
        raise AssertionError("Missing ON readback was not detected.")
    except ProbeError:
        assert session.failed and session.on_attempted and fake.snapshot[107] == 1
    session.close()
    assert fake.snapshot[107] == 0 and not session.last_off_verified and not fake.remote

    print("SELF-TEST PASS: real captured snapshot + fragmented/interleaved emulation, "
          "authorization, setpoints, ON/OFF, ignored write, timeout, best-effort OFF.")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("port", nargs="?", help="DPS-150 COM port")
    parser.add_argument("--enable-test", action="store_true",
                        help="Explicitly request unloaded, low-level ON/OFF test")
    parser.add_argument("--self-test", action="store_true", help="Run emulation without hardware")
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    if not args.port:
        parser.error("Specify a COM port or --self-test.")
    return run_hardware(args.port, args.enable_test)


if __name__ == "__main__":
    sys.exit(main())
