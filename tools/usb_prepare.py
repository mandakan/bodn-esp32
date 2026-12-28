#!/usr/bin/env python3
"""Reset the device over USB and stop at an idle REPL prompt.

A running Bodn does not react to Ctrl-C, and mpremote's own soft reset runs the
whole boot (WiFi, NTP, displays), which takes longer than mpremote waits. This
script resets the board, sends Ctrl-C in boot.py's safe-boot window and waits
for the prompt. After that, `mpremote connect PORT resume ...` works.

Prints the port on stdout. Messages go to stderr.

Usage: uv run python tools/usb_prepare.py [PORT]
"""

import glob
import sys
import time

import serial

PORT_PATTERNS = (
    "/dev/cu.usbserial-*",
    "/dev/cu.usbmodem*",
    "/dev/ttyUSB*",
    "/dev/ttyACM*",
)
TIMEOUT_S = 45
PROMPT = b">>> "


def find_port():
    for pattern in PORT_PATTERNS:
        ports = sorted(glob.glob(pattern))
        if ports:
            return ports[0]
    return None


def stop_at_prompt(port):
    """Return (reached_prompt, serial_output)."""
    out = b""
    with serial.Serial(port, 115200, timeout=0.2) as dev:
        # Pulse EN through RTS, with DTR released so the chip boots normally.
        dev.dtr = False
        dev.rts = True
        time.sleep(0.2)
        dev.reset_input_buffer()
        dev.rts = False

        interrupted = False
        deadline = time.time() + TIMEOUT_S
        while time.time() < deadline:
            out += dev.read(4096)
            if not interrupted and b"safe-boot window" in out:
                dev.write(b"\x03")
                interrupted = True
            if out.endswith(PROMPT):
                return True, out
    return False, out


def main():
    port = sys.argv[1] if len(sys.argv) > 1 else find_port()
    if port is None:
        sys.exit("usb_prepare: no USB serial device found")
    print(f"Stopping Bodn on {port}...", file=sys.stderr)
    ok, out = stop_at_prompt(port)
    if not ok:
        print(out.decode(errors="replace")[-1500:], file=sys.stderr)
        sys.exit(
            "usb_prepare: no REPL prompt. Is another program using the port? "
            "Otherwise press RST on the board and try again."
        )
    print(port)


if __name__ == "__main__":
    main()
