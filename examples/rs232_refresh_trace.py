"""Trace the existing PowerSupplyControl connection and Refresh workflow.

Place in PowerSupplyControl/examples. Uses the installed project's own
transport, driver and protection logic; changes no application source files.
Physical safety: Refresh RECALLS instrument memory and can briefly energize
the output. Disconnect all loads and external control wiring first.
"""

import argparse
from datetime import datetime
from pathlib import Path
from queue import SimpleQueue
import sys
from threading import Thread
from time import monotonic, sleep

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from power_supply_control.sessions import DeviceManager, PollingMode, SessionStatus
from power_supply_control.transport.serial_transport import SerialSettings, SerialTransport


class Trace:
    """Do not do console/disk I/O on the instrument's worker thread."""

    def __init__(self, path):
        self.path = path
        self.started = monotonic()
        self.queue = SimpleQueue()
        self.stream = path.open("x", encoding="utf-8")
        self.thread = Thread(target=self._consume, name="SCPI trace writer")
        self.thread.start()

    def log(self, message):
        self.queue.put(f"{monotonic() - self.started:10.3f} s | {message}")

    def _consume(self):
        while True:
            line = self.queue.get()
            if line is None:
                break
            print(line, flush=True)
            self.stream.write(line + "\n")
            self.stream.flush()

    def close(self):
        self.queue.put(None)
        self.thread.join()
        self.stream.close()


class SerialReadTap:
    """Collect exact bytes returned by pyserial, without extra reads."""

    def __init__(self, serial, trace_transport):
        object.__setattr__(self, "_inner", serial)
        object.__setattr__(self, "_transport", trace_transport)

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def __setattr__(self, name, value):
        setattr(self._inner, name, value)

    def read(self, size):
        data = self._inner.read(size)
        if data:
            if self._transport.first_rx is None:
                self._transport.first_rx = monotonic()
            self._transport.raw_rx.extend(data)
        return data


class TracingSerialTransport(SerialTransport):
    def __init__(self, settings, trace, serial_factory=None):
        self.trace = trace
        self.raw_rx = bytearray()
        self.first_rx = None
        self.tx_at = None
        self.number = 0

        def tapped_factory(**kwargs):
            factory = serial_factory
            if factory is None:
                from serial import Serial
                factory = Serial
            return SerialReadTap(factory(**kwargs), self)

        super().__init__(settings, serial_factory=tapped_factory)

    def connect(self):
        self.trace.log(f"OPEN {self.settings!r}")
        super().connect()
        self.trace.log("OPEN OK")

    def close(self):
        was_open = self._serial is not None
        try:
            super().close()
        finally:
            if was_open:
                self.trace.log("PORT CLOSED")

    def _write(self, payload):
        # Called by the original transport AFTER its normal pacing delay.
        self.tx_at = monotonic()
        self.trace.log(f"#{self.number:04d} TX {payload!r}")
        super()._write(payload)

    def _begin(self, kind, command):
        self.number += 1
        self.raw_rx.clear()
        self.first_rx = None
        self.tx_at = None
        self.trace.log(f"#{self.number:04d} {kind} {command}")

    def _end(self, result=None, error=None):
        elapsed = (monotonic() - self.tx_at) * 1000 if self.tx_at is not None else None
        elapsed_str = f"{elapsed:.1f} ms" if elapsed is not None else "no TX"
        first = (f"{(self.first_rx - self.tx_at) * 1000:.1f} ms"
                 if self.first_rx is not None and self.tx_at is not None else "none")
        if error is not None:
            self.trace.log(
                f"#{self.number:04d} FAIL {type(error).__name__}: {error}; "
                f"{elapsed_str}; RX {len(self.raw_rx)} bytes "
                f"{bytes(self.raw_rx)!r}; first byte {first}"
            )
        elif result is not None:
            self.trace.log(
                f"#{self.number:04d} RX {len(self.raw_rx)} bytes "
                f"{bytes(self.raw_rx)!r}; first byte {first}; total {elapsed_str}"
            )
        else:
            self.trace.log(f"#{self.number:04d} WRITE OK; {elapsed_str}")

    def write(self, command):
        self._begin("WRITE", command)
        try:
            super().write(command)
        except Exception as exc:
            self._end(error=exc)
            raise
        self._end()

    def query(self, command):
        self._begin("QUERY", command)
        try:
            response = super().query(command)
        except Exception as exc:
            self._end(error=exc)
            raise
        self._end(result=response)
        return response


def argument_parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("port", help="e.g. COM9")
    p.add_argument("--baud", type=int, default=9600)
    p.add_argument("--timeout", type=float, default=3.0, help="seconds")
    p.add_argument("--settle-ms", type=int, default=800)
    p.add_argument("--remote-delay-ms", type=int, default=500)
    p.add_argument("--scpi-delay-ms", type=int, default=200)
    p.add_argument("--dsrdtr", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--display", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--poll-ms", type=int, default=1000)
    p.add_argument("--log", type=Path, help="new log path (must not exist)")
    return p


def run(args, trace, serial_factory=None):
    settings = SerialSettings(
        port=args.port, baudrate=args.baud, bytesize=8, parity="N", stopbits=2,
        timeout=args.timeout, write_timeout=args.timeout, dsrdtr=args.dsrdtr,
        port_settle_ms=args.settle_ms, remote_settle_ms=args.remote_delay_ms,
        scpi_delay_ms=args.scpi_delay_ms,
    )
    trace.log(f"SETTINGS {settings!r}")
    trace.log(f"Display={args.display}; SLOW polling={args.poll_ms} ms; "
              "auto-refresh=False; protection=True")
    manager = DeviceManager(
        transport_factory=lambda s: TracingSerialTransport(s, trace, serial_factory),
        poll_interval=args.poll_ms / 1000, poll_mode=PollingMode.SLOW,
    )
    session = None
    try:
        trace.log("=== CONNECT (without auto-refresh) ===")
        session = manager.connect(settings, allow_remote=True, display=args.display,
                                  refresh_on_connect=False, protect=True)
        while session.alive and session.snapshot.status == SessionStatus.CONNECTING:
            sleep(0.05)
        snap = session.snapshot
        if snap.status != SessionStatus.READY:
            raise RuntimeError(f"Connect did not reach READY: {snap.status}; {snap.error}")
        trace.log(f"CONNECTED: {snap.identity!r}; state={snap.state!r}")
        if snap.identity is None or snap.identity.model.upper() != "E3634A":
            raise RuntimeError("Unexpected model; Refresh not started.")
        if (snap.state is None or snap.state.output_enabled or snap.state.faults
                or snap.protection is None or snap.protection.trip_reason):
            raise RuntimeError("Output not confirmed OFF or protection fault; Refresh not started.")

        trace.log("=== REFRESH CONFIGURATIONS ===")
        recalled = session.refresh_configurations(confirm_unloaded=True, display=args.display).result()
        trace.log(f"REFRESH OK; slots={len(recalled)}")
        for slot in recalled:
            trace.log(f"Slot {slot.number}: {slot.state!r}")
        trace.log(f"FINAL STATE: {session.snapshot.state!r}")
        return 0
    except KeyboardInterrupt:
        trace.log("Interrupted by user")
        return 130
    except Exception as exc:
        trace.log(f"TEST FAILED: {type(exc).__name__}: {exc}")
        return 1
    finally:
        trace.log("=== SESSION SHUTDOWN ===")
        manager.close()
        if session is not None:
            trace.log(f"Session end: {session.snapshot.status}; {session.snapshot.error}")
        trace.log("Physically verify OUTPUT OFF and LOCAL. No automatic retry.")


def main():
    args = argument_parser().parse_args()
    print("Close PowerSupplyControl and confirm this port is connected to E3634A.")
    print("Disconnect loads, external power sources and all external control wiring.")
    print("Physically verify OUTPUT OFF before continuing.")
    print("Refresh recalls all stored slots, may briefly energize the output,")
    print("and sets working settings to 0 V / 0.1 A upon success.")
    if input("Type REFRESH to authorize connection and one Refresh test: ").strip().upper() != "REFRESH":
        print("Cancelled; no instrument communication.")
        return 0
    path = args.log or Path(f"rs232_refresh_trace_{datetime.now():%Y%m%d_%H%M%S_%f}.log")
    trace = Trace(path.resolve())
    try:
        return run(args, trace)
    finally:
        trace.close()
        print(f"Trace saved to: {trace.path}")


if __name__ == "__main__":
    raise SystemExit(main())
