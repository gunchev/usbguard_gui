"""Checks how the app connects its Qt signals."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import usbguard_gui

# Emitters that are destroyed together with what their slots refer to.
SHORT_LIVED = {
    "dialog",  # app.py: a dialog's own signals
    "self._btn_keep_once", "self._btn_keep_always", "self._btn_block_always",  # QuarantineDialog
}


def _leaking_connections(source: str) -> list[str]:
    """Every `emitter.signal.connect(slot)` whose slot is not a method or a signal."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "connect"
                and node.args and not isinstance(node.args[0], ast.Attribute)):
            continue
        signal = node.func.value
        emitter = ast.unparse(signal.value) if isinstance(signal, ast.Attribute) else ast.unparse(signal)
        if emitter not in SHORT_LIVED:
            found.append(f"line {node.lineno}: {ast.unparse(node)}")
    return found


@pytest.mark.parametrize("path", sorted(Path(usbguard_gui.__file__).parent.rglob("*.py")), ids=lambda p: p.name)
def test_long_lived_signals_are_connected_to_methods(path: Path) -> None:
    """A lambda on a signal that lives as long as the app is a memory leak.

    Why: PyQt drops a connection to a bound method when the receiver is
    destroyed.  A lambda, a nested function or a `partial` has no receiver, so
    the connection stays as long as the signal exists.  It keeps `self` and
    everything else it refers to alive, and `disconnect()` needs a reference to
    that same lambda, which usually nobody kept.

    It happened twice: the device list added two connections at every refresh
    (fixed in cd2c7d5), and every device dialog stayed in memory until the app
    quit (fixed in 84efcd5).

    To fix a failure, connect a bound method.  If the emitter is destroyed
    together with the receiver, nothing leaks: add it to SHORT_LIVED.
    """
    assert _leaking_connections(path.read_text(encoding="utf-8")) == [], (
        "a lambda or nested function on a long-lived signal leaks: connect a bound method (see this test's note)"
    )


@pytest.mark.parametrize("connection", [
    "self._client.list_devices_result.connect(lambda d: self._on_list_devices_result(d, refresh_id))",
    "self._screensaver.connection_changed.connect(lambda _available: self._update_actions_enabled())",
    "self._client.list_rules_result.connect(partial(self._on_list_rules_result, refresh_id))",
    "self._client.list_rules_result.connect(on_result)",
])
def test_the_check_finds_a_leak(connection: str) -> None:
    assert len(_leaking_connections(connection)) == 1


def test_the_check_accepts_a_method() -> None:
    assert _leaking_connections("self._client.list_rules_result.connect(self._on_list_rules_result)") == []
