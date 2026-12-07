"""Tests for the unprivileged sysfs input inventory."""

from __future__ import annotations

from pathlib import Path

from usbguard_gui.input_inventory import read_input_inventory


def _node(root: Path, number: int, *, name: str, bus: int = 0x0003, keys: str = "",
          abs_bits: str = "", props: str = "", usb_path: str | None = None,
          tmp: Path | None = None) -> Path:
    """Create one fake /sys/class/input/inputN entry."""
    node = root / f"input{number}"
    (node / "id").mkdir(parents=True)
    (node / "capabilities").mkdir()
    (node / "name").write_text(name + "\n")
    (node / "id" / "bustype").write_text(f"{bus:04x}\n")
    (node / "capabilities" / "key").write_text(keys + "\n")
    (node / "capabilities" / "abs").write_text(abs_bits + "\n")
    (node / "capabilities" / "prop").write_text(props + "\n")
    if usb_path is not None:
        assert tmp is not None
        target = (tmp / "devices" / "pci0000:00" / "usb1" / usb_path / f"{usb_path}:1.0"
                  / "0003:0001" / "input" / f"input{number}")
        target.mkdir(parents=True)
        (node / "device").symlink_to(target)
    return node


# Bitmaps are printed high word first.  These helpers spell the bits the
# classification reads: KEY_A (30), BTN_LEFT (272), ABS_MT_POSITION_X (53).
KEY_A = "40000000"
BTN_LEFT = "10000 0 0 0 0"
ABS_MT_X = "20000000000000"


class TestReadInputInventory:
    def test_a_usb_keyboard_is_attributed_to_its_port(self, tmp_path: Path) -> None:
        root = tmp_path / "input"
        _node(root, 5, name="USB Keyboard", keys=KEY_A, usb_path="1-1.2", tmp=tmp_path)

        nodes = read_input_inventory(root)

        assert nodes is not None
        assert len(nodes) == 1
        assert nodes[0].is_keyboard
        assert nodes[0].usb_port == "1-1.2", "the device port, not the interface suffix"

    def test_an_internal_keyboard_counts_with_no_usb_port(self, tmp_path: Path) -> None:
        root = tmp_path / "input"
        _node(root, 0, name="AT Translated Set 2 keyboard", bus=0x0011, keys=KEY_A)

        nodes = read_input_inventory(root)

        assert nodes is not None
        assert nodes[0].is_keyboard
        assert nodes[0].usb_port is None

    def test_a_touchpad_is_a_pointer_but_not_a_touchscreen(self, tmp_path: Path) -> None:
        root = tmp_path / "input"
        _node(root, 7, name="Touchpad", keys=BTN_LEFT, abs_bits="3", props="1")

        nodes = read_input_inventory(root)

        assert nodes is not None
        assert nodes[0].is_pointer
        assert nodes[0].can_click
        assert not nodes[0].is_touchscreen, "a touchpad must not un-exempt like a touchscreen"

    def test_a_touchscreen_is_direct_and_multitouch(self, tmp_path: Path) -> None:
        root = tmp_path / "input"
        _node(root, 8, name="Touchscreen", abs_bits=ABS_MT_X, props="2")

        nodes = read_input_inventory(root)

        assert nodes is not None
        assert nodes[0].is_touchscreen
        assert nodes[0].can_click

    def test_a_power_button_is_not_input(self, tmp_path: Path) -> None:
        root = tmp_path / "input"
        # KEY_POWER (116): word 1, bit 52 -> words[0] = 1 << 52.
        _node(root, 1, name="Power Button", bus=0x0019, keys="10000000000000 0")

        nodes = read_input_inventory(root)

        assert nodes is not None
        assert not nodes[0].is_keyboard
        assert not nodes[0].can_click

    def test_a_missing_class_directory_is_an_enumeration_failure(self, tmp_path: Path) -> None:
        assert read_input_inventory(tmp_path / "nope") is None

    def test_an_empty_class_directory_is_a_real_answer(self, tmp_path: Path) -> None:
        root = tmp_path / "input"
        root.mkdir()

        assert read_input_inventory(root) == []

    def test_a_malformed_bitmap_is_ignored_not_fatal(self, tmp_path: Path) -> None:
        root = tmp_path / "input"
        _node(root, 3, name="Odd Device", keys="not-hex")

        nodes = read_input_inventory(root)

        assert nodes is not None
        assert not nodes[0].is_keyboard
        assert not nodes[0].is_pointer
