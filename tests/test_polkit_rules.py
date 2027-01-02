"""Tests for the polkit rules that the RPM subpackages install."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from PyQt6.QtCore import QCoreApplication
from PyQt6.QtQml import QJSEngine

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

RULES = Path(__file__).parent.parent / "rpm"
OPEN = RULES / "70-usbguard_gui-open.rules"
STRICT = RULES / "70-usbguard_gui-strict.rules"

ACTION = "org.usbguard.Devices1.applyDevicePolicy"


def _ask(qapp: QCoreApplication, files: list[Path], action: str, *, active: bool = True, local: bool = True,
         groups: str = "") -> str | None:
    """Ask the rules in order, like polkitd: the first one that answers decides."""
    engine = QJSEngine(qapp)
    engine.evaluate("var rules = []; var polkit = {Result: {YES: 'yes'}, addRule: function(f) { rules.push(f); }};")
    for file in files:
        error = engine.evaluate(file.read_text(encoding="utf-8"), file.name)
        assert not error.isError(), error.toString()
    answer = engine.evaluate(f"""(function() {{
        var subject = {{active: {str(active).lower()}, local: {str(local).lower()},
                        isInGroup: function(g) {{ return "{groups}".split(",").indexOf(g) !== -1; }}}};
        for (var i = 0; i < rules.length; i++) {{
            var result = rules[i]({{id: "{action}"}}, subject);
            if (result) return result;
        }}
    }})()""")
    assert not answer.isError(), answer.toString()
    return None if answer.isUndefined() else answer.toString()


@pytest.mark.parametrize(("groups", "open_answer", "strict_answer"), [
    ("wheel", "yes", "yes"),
    ("users", "yes", None),
    ("", "yes", None),
])
def test_who_needs_no_password(qapp, groups, open_answer, strict_answer) -> None:
    assert _ask(qapp, [OPEN], ACTION, groups=groups) == open_answer
    assert _ask(qapp, [STRICT], ACTION, groups=groups) == strict_answer


@pytest.mark.parametrize("rules", [OPEN, STRICT], ids=lambda f: f.stem)
def test_only_usbguard_and_only_at_the_machine(qapp, rules) -> None:
    assert _ask(qapp, [rules], "org.freedesktop.login1.reboot", groups="wheel") is None
    assert _ask(qapp, [rules], ACTION, groups="wheel", active=False) is None
    assert _ask(qapp, [rules], ACTION, groups="wheel", local=False) is None


@pytest.mark.parametrize("action", ["Devices1.applyDevicePolicy", "Devices1.listDevices", "Policy1.listRules",
                                    "Policy1.appendRule", "Policy1.removeRule"])
def test_both_cover_every_action_of_the_app(qapp, action) -> None:
    for rules in (OPEN, STRICT):
        assert _ask(qapp, [rules], f"org.usbguard.{action}", groups="wheel") == "yes"


def test_the_strict_rule_does_not_restrict_the_open_one(qapp) -> None:
    """Why the two packages conflict, and why a tightened copy in /etc is not enough."""
    assert _ask(qapp, [STRICT, OPEN], ACTION, groups="users") == "yes"
