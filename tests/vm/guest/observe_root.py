"""Log which USB devices are authorized and every key that a keyboard sends to the kernel.  Runs as root."""

from __future__ import annotations

import glob
import os
import selectors
import struct
import time

EVENT = struct.calcsize("llHHi")
EV_KEY, PRESSED = 1, 1


def log(*words: object) -> None:
    with open("/var/log/vmtest-root.log", "a") as out:
        print(f"{time.time():.3f} root", *words, file=out)


def authorized() -> dict[str, str]:
    """The state of each USB device, without the USB controllers' own entries."""
    states = {}
    for path in glob.glob("/sys/bus/usb/devices/*-*/authorized"):
        device = os.path.dirname(path)
        try:
            if os.path.exists(f"{device}/idVendor"):
                with open(path) as state:
                    states[os.path.basename(device)] = state.read().strip()
        except OSError:
            pass  # unplugged meanwhile
    return states


def main() -> None:
    selector = selectors.DefaultSelector()
    usb: dict[str, str] = {}
    nodes: dict[str, int] = {}
    log("start")
    while True:
        now = authorized()
        for device in sorted(now.keys() | usb.keys()):
            if now.get(device) != usb.get(device):
                log("usb", device, "authorized", usb.get(device), "->", now.get(device))
        usb = now
        events = set(glob.glob("/dev/input/event*"))
        for event in events - nodes.keys():
            try:
                with open(f"/sys/class/input/{os.path.basename(event)}/device/name") as file:
                    name = file.read().strip()
                nodes[event] = os.open(event, os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                continue
            selector.register(nodes[event], selectors.EVENT_READ, name)
            log("input node", name)
        for event in nodes.keys() - events:
            selector.unregister(nodes[event])
            os.close(nodes.pop(event))
        for key, _ in selector.select(0.02):
            try:
                data = os.read(key.fd, EVENT * 64)
            except OSError:
                continue
            for start in range(0, len(data), EVENT):
                *_, kind, code, value = struct.unpack("llHHi", data[start:start + EVENT])
                if (kind, value) == (EV_KEY, PRESSED):
                    log("key", code, key.data)


main()
