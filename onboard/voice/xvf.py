"""Talking to the reSpeaker XVF3800 itself, beyond plain audio.

Seeed ships a host-control script, xvf_host.py (python_control folder of
their repository; needs `pip install pyusb` and libusb). We call it as a
program rather than copying its USB protocol here, so a firmware update on
their side does not silently break us:

    python3 xvf_host.py DOA_VALUE              -> DOA_VALUE: [135, 1]
    python3 xvf_host.py LED_COLOR --values 0x0080FF
    python3 xvf_host.py LED_BRIGHTNESS --values 60

XVF_HOST=/path/to/xvf_host.py turns this on. Without it there is no
direction (a spoken yes then cannot confirm a trip: the panel can) and no
ring light. If the script needs sudo to reach the USB device, add the udev
rule from the README instead of running the client as root.
"""
from __future__ import annotations

import re
import subprocess
import sys
import threading

_NUMBERS = re.compile(r"\[([^\]]*)\]")

# The ring is only about listening. The robot's own light bar keeps meaning
# what the gate decided; nothing here touches it.
RING = {
    "listening": (0x0080FF, 60),   # blue: say your sentence now
    "thinking": (0xFFFFFF, 15),    # dim white: waiting for the notebook
    "idle": (0x000000, 0),         # off
}


def parse_numbers(output: str, command: str | None = None) -> list[float]:
    """The numbers in the script's answer to `command`.

    The script prints a debug line with the raw USB bytes before the answer:

        ReadCMD: cmdid: 146, resid: 20, payload: [0, 101, 0, 0, 0]
        DOA_VALUE: [101, 0]

    The first bracket is the payload, starting with a status byte, so taking
    it would read every direction as 0 degrees and let a "yes" from anywhere
    in the room through. With `command`, only the line that starts with
    "<command>:" counts."""
    text = output
    if command is not None:
        lines = [ln for ln in output.splitlines() if ln.strip().startswith(f"{command}:")]
        if not lines:
            return []
        text = lines[-1]
    match = _NUMBERS.search(text)
    if not match:
        return []
    out = []
    for part in re.split(r"[,\s]+", match.group(1).strip()):
        try:
            out.append(float(part))
        except ValueError:
            pass
    return out


class Xvf:
    def __init__(self, script: str, python: str = sys.executable, timeout: float = 2.0) -> None:
        self.script = script
        self.python = python
        self.timeout = timeout
        self._lock = threading.Lock()   # one USB conversation at a time

    def _run(self, *args: str) -> str | None:
        with self._lock:
            try:
                done = subprocess.run([self.python, self.script, *args], capture_output=True,
                                      text=True, timeout=self.timeout)
            except (OSError, subprocess.TimeoutExpired):
                return None
        return done.stdout if done.returncode == 0 else None

    def doa(self) -> float | None:
        """Direction the voice is coming from, degrees 0..359, or None."""
        out = self._run("DOA_VALUE")
        values = parse_numbers(out, "DOA_VALUE") if out else []
        return values[0] % 360.0 if values else None

    def version(self) -> str | None:
        out = self._run("VERSION")
        values = parse_numbers(out, "VERSION") if out else []
        return ".".join(str(int(v)) for v in values) if values else None

    def ring(self, state: str) -> None:
        color, brightness = RING.get(state, RING["idle"])
        self._run("LED_BRIGHTNESS", "--values", str(brightness))
        if brightness:
            self._run("LED_COLOR", "--values", f"0x{color:06X}")
