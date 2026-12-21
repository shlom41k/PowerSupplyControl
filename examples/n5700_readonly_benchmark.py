"""Unloaded, output-OFF bench probe. No output/protection/setting commands.

Run with the main application disconnected:
    python examples/n5700_readonly_benchmark.py 169.254.139.58
Tests only the firmware's grouped query response and timings. Does not
automatically clear the instrument's SCPI error queue on unsupported syntax.
"""
import argparse
import math
import re
import socket
from ipaddress import ip_address
from time import perf_counter

MODELS = {f"N{n}A" for n in (*range(5741, 5753), *range(5761, 5773))}
COMMANDS = ("VOLT?", "CURR?", "OUTP?", "STAT:QUES:COND?", "STAT:OPER:COND?")
GROUPS = ("VOLT?;:CURR?", "OUTP?;:STAT:QUES:COND?;:STAT:OPER:COND?")

def measure(query, commands):
    responses = []
    started = perf_counter()
    for cmd in commands:
        responses.append(query(cmd))
    return responses, (perf_counter() - started) * 1000

def run(host, port=5025):
    host = str(ip_address(host))
    with socket.create_connection((host, port), timeout=3) as sock:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        with sock.makefile("rb") as reader:
            def query(command):
                # Explicit allowlist: this probe cannot send mutation commands.
                if command not in ("*IDN?", *COMMANDS, *GROUPS):
                    raise ValueError("Unsupported probe query")
                sock.sendall((command + "\n").encode("ascii"))
                reply = reader.readline(4097)
                if not reply.endswith(b"\n") or len(reply) > 4096:
                    raise ValueError("Incomplete response; close without further queries.")
                return reply.decode("ascii").strip()
            identity = query("*IDN?").split(",")
            if len(identity) not in (4, 5) or identity[1].strip().upper() not in MODELS:
                raise ValueError("Not an identified N5700 model.")
            print("Model:", identity[1].strip(), "Firmware:", ",".join(identity[3:]))
            sequential, seq_ms = measure(query, COMMANDS)
            print("Sequential:", sequential, f"{seq_ms:.1f} ms")
            # Refuse the grouped test if output is not confirmed OFF and
            # known fault-free. This is a diagnostic, not a safety interlock.
            if (sequential[2].upper() not in {"0", "OFF", "+0"}
                or not re.fullmatch(r"\+?0+", sequential[3])
                or not re.fullmatch(r"\+?0+", sequential[4])):
                raise ValueError("Output OFF and fault-free status required.")
            first, first_ms = measure(query, GROUPS[:1])
            print("Grouped setpoint reply:", first[0], f"{first_ms:.1f} ms")
            pair = first[0].split(";")
            if len(pair) != 2 or not all(math.isfinite(float(v)) for v in pair):
                raise ValueError("Unsupported grouped response; no further queries.")
            second, second_ms = measure(query, GROUPS[1:])
            print("Grouped status reply:", second[0], f"{second_ms:.1f} ms")
            status = second[0].split(";")
            if (len(status) != 3 or status[0].strip().upper() not in {"0", "OFF", "+0"}
                or not all(re.fullmatch(r"\+?0+", item.strip()) for item in status[1:])):
                raise ValueError("Unexpected grouped status response; stop.")
            print(f"Grouped total: {first_ms + second_ms:.1f} ms")
            print("Both groups returned the expected separate fields.")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", help="Numeric IP address of the unloaded N5700, output OFF")
    parser.add_argument("--port", type=int, default=5025)
    args = parser.parse_args()
    try:
        run(args.host, args.port)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Probe stopped: {exc}\n")
