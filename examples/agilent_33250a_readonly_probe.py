"""Stage 1: read initial settings of an Agilent 33250A over RS-232.

Requires pyserial. No waveform, output, calibration or stored-state writes.
SYST:LOC is sent only after a complete, identified, synchronized exchange.
Optional --read-error consumes one error queue entry.
"""
import argparse
from datetime import datetime
from pathlib import Path
from time import monotonic, sleep


BAUD_RATES = (300, 600, 1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200)
BASE_QUERIES = (
    "FUNC?", "FREQ?", "VOLT:UNIT?", "VOLT?", "VOLT:OFFS?",
    "VOLT:HIGH?", "VOLT:LOW?", "OUTP:LOAD?", "OUTP:SYNC?",
    "OUTP:POL?", "VOLT:RANG:AUTO?",
)
MODE_QUERIES = (
    "BURS:STAT?", "SWE:STAT?", "AM:STAT?", "FM:STAT?", "FSK:STAT?",
)


class ProbeError(Exception):
    pass


def arguments():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("port", help="Windows COM port, for example COM35")
    p.add_argument("--baud", type=int, choices=BAUD_RATES, default=57600)
    p.add_argument("--handshake", choices=("dsrdtr", "none", "rtscts", "xonxoff"),
                   default="dsrdtr")
    p.add_argument("--parity", choices=("N", "E", "O"), default="N",
                   help="N uses 8 data bits; E/O use 7. Stop bits fixed at 1.")
    p.add_argument("--timeout", type=float, default=3.0)
    p.add_argument("--settle-ms", type=int, default=800)
    p.add_argument("--delay-ms", type=int, default=100)
    p.add_argument("--eol", choices=("lf", "crlf"), default="lf")
    p.add_argument("--read-error", action="store_true",
                   help="Consume exactly one entry from the instrument error queue.")
    args = p.parse_args()
    if args.timeout <= 0 or args.settle_ms < 0 or args.delay_ms < 0:
        p.error("Timeout must be positive; delays cannot be negative.")
    return args


class Trace:
    def __init__(self, stream, delay_ms, eol, emit):
        self.stream = stream
        self.delay = delay_ms / 1000
        self.eol = b"\n" if eol == "lf" else b"\r\n"
        self.emit = emit
        self.count = 0

    def command(self, command):
        if command != "SYST:LOC" and not command.endswith("?"):
            raise ProbeError(f"Write prohibited: {command}")
        sleep(self.delay)
        payload = command.encode("ascii") + self.eol
        start = monotonic()
        self.emit(f"> {command}")
        if self.stream.write(payload) != len(payload):
            raise ProbeError("Incomplete serial write.")
        if not command.endswith("?"):
            self.emit("  LOCAL requested; verify at the front panel.")
            return None
        raw = self.stream.read_until(b"\n", size=4096)
        elapsed = (monotonic() - start) * 1000
        self.count += 1
        self.emit(f"  {raw!r} ({elapsed:.1f} ms)")
        if not raw.endswith(b"\n"):
            raise ProbeError(f"Missing complete response to {command}; no retries.")
        result = raw.decode("ascii", errors="strict").strip()
        if not result:
            raise ProbeError(f"Empty response to {command}.")
        return result


def query_output_off(trace):
    state = trace.command("OUTP?")
    if state not in ("0", "OFF"):
        raise ProbeError(f"Output not verified OFF ({state!r}); stop test.")


def run_probe(trace, read_error=False):
    identity = trace.command("*IDN?")
    fields = [field.strip() for field in identity.split(",")]
    if len(fields) < 4 or fields[1].upper() != "33250A":
        raise ProbeError(f"Unexpected instrument identity: {identity!r}")
    trace.emit(f"Model: {fields[1]}; manufacturer: {fields[0]}; firmware: {','.join(fields[3:])}")
    # Keep unsolicited/scpi messages distinct; never send another query after a failure.
    query_output_off(trace)
    trace.emit("--- Output settings ---")
    answers = {cmd: trace.command(cmd) for cmd in BASE_QUERIES}
    shape = answers["FUNC?"].upper()
    extra = {
        "SQU": ("FUNC:SQU:DCYC?",),
        "SQUARE": ("FUNC:SQU:DCYC?",),
        "RAMP": ("FUNC:RAMP:SYMM?",),
        "PULS": ("PULS:PER?", "PULS:WIDT?", "PULS:TRAN?"),
        "PULSE": ("PULS:PER?", "PULS:WIDT?", "PULS:TRAN?"),
    }
    if shape in extra:
        trace.emit("--- Waveform-specific settings ---")
        for cmd in extra[shape]:
            trace.command(cmd)
    trace.emit("--- Advanced mode flags ---")
    for cmd in MODE_QUERIES:
        trace.command(cmd)
    if read_error:
        trace.emit("--- Error queue: one entry will be consumed ---")
        trace.command("SYST:ERR?")
    query_output_off(trace)
    trace.command("SYST:LOC")
    trace.emit(f"Completed: {trace.count} successful queries. Main output verified OFF twice.")


def main():
    args = arguments()
    data_bits = 8 if args.parity == "N" else 7
    print("Close PowerSupplyControl and any other program using this COM port.")
    print("Disconnect all output, SYNC, trigger and external modulation connections.")
    print("Physically verify generator OUTPUT OFF.")
    if args.read_error:
        print("NOTE: one device error queue entry will be consumed.")
    if input(f"Confirm {args.port} is connected to Agilent 33250A. Type YES: ").strip().upper() != "YES":
        print("Cancelled.")
        return 1
    try:
        import serial
    except ImportError:
        print("PySerial is required: python -m pip install pyserial")
        return 1

    name = f"agilent_33250a_probe_{datetime.now():%Y%m%d_%H%M%S_%f}.log"
    logfile = Path.cwd() / name
    with logfile.open("w", encoding="utf-8") as log:
        def emit(line):
            print(line, flush=True)
            print(line, file=log, flush=True)
        emit(f"SETTINGS: {args.port}, {args.baud} {data_bits}{args.parity}1, "
             f"handshake={args.handshake}, timeout={args.timeout}s, "
             f"settle={args.settle_ms}ms, inter-command delay={args.delay_ms}ms, "
             f"EOL={args.eol}")
        if args.handshake == "none" and args.baud >= 9600:
            emit("NOTE: manual recommends less than 9600 baud without handshake.")
        try:
            with serial.Serial(port=args.port, baudrate=args.baud,
                               bytesize=data_bits, parity=args.parity, stopbits=1,
                               timeout=args.timeout, write_timeout=args.timeout,
                               dsrdtr=args.handshake == "dsrdtr",
                               rtscts=args.handshake == "rtscts",
                               xonxoff=args.handshake == "xonxoff") as stream:
                sleep(args.settle_ms / 1000)
                stream.reset_input_buffer()
                emit("OPEN OK")
                try:
                    emit(f"DSR={int(stream.dsr)} CTS={int(stream.cts)} "
                         f"CD={int(stream.cd)} RI={int(stream.ri)}")
                except (serial.SerialException, OSError):
                    emit("Modem line status unavailable.")
                trace = Trace(stream, args.delay_ms, args.eol, emit)
                run_probe(trace, args.read_error)
        except (ProbeError, serial.SerialException, OSError, UnicodeError, KeyboardInterrupt) as exc:
            emit(f"FAILED: {type(exc).__name__}: {exc}")
            emit("No automatic retry. Verify OUTPUT OFF and return to LOCAL at the front panel.")
            emit(f"Trace saved to: {logfile}")
            return 1
        emit(f"Trace saved to: {logfile}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
