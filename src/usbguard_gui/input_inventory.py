"""Unprivileged kernel input inventory for the HID unlock quarantine.

``/sys/class/input`` is world-readable and is the ground truth for what can
actually generate input: a USB device that USBGuard keeps blocked never binds
``usbhid``, so it has no input node.  The inventory therefore counts only live
inputs, on every bus, including the internal keyboard and touchpad that
USBGuard itself cannot see.

The HID quarantine design (``docs/HID-QUARANTINE.md`` §3.4) uses this for two
things: deciding whether a newly attached HID device might be the machine's
only keyboard, and deciding at unlock whether the armed device carried the
password.  Enumeration failure is reported as ``None`` and must be handled
asymmetrically by the caller: arm anyway (anti-lockout), never exempt an
unverified cycle.
"""

from __future__ import annotations

import logging
import struct
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

INPUT_CLASS_PATH = Path("/sys/class/input")

# One sysfs hex word is one C unsigned long, printed most-significant first.
_WORD_BITS = struct.calcsize("L") * 8

# linux/input-event-codes.h -- the subset that answers "can this type a
# password" and "can this click a prompt".  A full keymap is not needed and
# would make the classification harder to reason about.
_LETTER_KEYS = frozenset({
    16, 17, 18, 19, 20, 21, 22, 23, 24, 25,  # Q W E R T Y U I O P
    30, 31, 32, 33, 34, 35, 36, 37, 38,     # A S D F G H J K L
    44, 45, 46, 47, 48, 49, 50,             # Z X C V B N M
})
_DIGIT_KEYS = frozenset(range(2, 12))  # 1..9, 0
_KEY_ENTER = 28
_KEY_SPACE = 57
_BTN_LEFT = 0x110
_BTN_TOUCH = 0x14A
_ABS_X = 0x00
_ABS_Y = 0x01
_ABS_MT_POSITION_X = 0x35
_INPUT_PROP_POINTER = 0x00
_INPUT_PROP_DIRECT = 0x01


@dataclass(frozen=True)
class InputNode:
    """One ``/sys/class/input/inputN`` node and what it can do."""

    node: str
    name: str
    bus: int
    usb_port: str | None
    is_keyboard: bool
    is_pointer: bool
    is_touchscreen: bool

    @property
    def can_click(self) -> bool:
        """Whether this node can operate a dialog's buttons."""
        return self.is_pointer or self.is_touchscreen


def _bitmap_has(bitmap: str, bit: int) -> bool:
    """Test one bit in a sysfs hex bitmap (words are printed high first)."""
    words = bitmap.split()
    index = len(words) - 1 - bit // _WORD_BITS
    if index < 0:
        return False
    try:
        return bool(int(words[index], 16) & (1 << (bit % _WORD_BITS)))
    except ValueError:
        return False


def _read(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def _usb_port(device_link: Path) -> str | None:
    """The USB port path owning this input node, e.g. ``1-1.2``.

    ``device`` resolves into the USB device/interface hierarchy.  The port
    path is the last component shaped ``N-N[.N]`` without an interface suffix;
    internal (i8042/I2C) and Bluetooth nodes have none.
    """
    try:
        parts = device_link.resolve(strict=False).parts
    except OSError:
        return None
    for part in reversed(parts):
        if part[:1].isdigit() and "-" in part and ":" not in part:
            return part
    return None


def read_input_inventory(root: Path = INPUT_CLASS_PATH) -> list[InputNode] | None:
    """Read every input node under ``root``.

    Returns ``None`` when the class directory cannot be listed (the
    enumeration failure the caller must treat fail-open for arming and
    fail-closed for the exemption).  An unreadable individual node is
    skipped; an empty list is a real answer.
    """
    try:
        entries = sorted(p for p in root.iterdir() if p.name.startswith("input") and p.name[5:].isdigit())
    except OSError as e:
        log.debug("Cannot list input class %s: %s", root, e)
        return None

    nodes: list[InputNode] = []
    for entry in entries:
        name = _read(entry / "name")
        bus_text = _read(entry / "id" / "bustype")
        if name is None or bus_text is None:
            continue
        try:
            bus = int(bus_text, 16)
        except ValueError:
            bus = 0

        keys = _read(entry / "capabilities" / "key") or ""
        abs_bits = _read(entry / "capabilities" / "abs") or ""
        props = _read(entry / "capabilities" / "prop") or ""

        is_keyboard = any(_bitmap_has(keys, code)
                          for code in (*_LETTER_KEYS, *_DIGIT_KEYS, _KEY_ENTER, _KEY_SPACE))
        is_pointer = (any(_bitmap_has(keys, code) for code in (_BTN_LEFT, _BTN_TOUCH))
                      or any(_bitmap_has(abs_bits, code) for code in (_ABS_X, _ABS_Y)))
        # A panel is touchscreen-like when it has an absolute position axis and
        # either declares itself direct (multitouch) or reports touches without
        # declaring itself a pointer (older single-touch panels).  A touchpad
        # sets INPUT_PROP_POINTER, so it is never mistaken for one; over-
        # classifying here only denies an exemption, which is the safe side.
        has_position = any(_bitmap_has(abs_bits, code)
                           for code in (_ABS_MT_POSITION_X, _ABS_X, _ABS_Y))
        is_touchscreen = has_position and (
            _bitmap_has(props, _INPUT_PROP_DIRECT)
            or (_bitmap_has(keys, _BTN_TOUCH) and not _bitmap_has(props, _INPUT_PROP_POINTER))
        )

        nodes.append(InputNode(
            node=entry.name,
            name=name,
            bus=bus,
            usb_port=_usb_port(entry / "device"),
            is_keyboard=is_keyboard,
            is_pointer=is_pointer,
            is_touchscreen=is_touchscreen,
        ))
    return nodes
