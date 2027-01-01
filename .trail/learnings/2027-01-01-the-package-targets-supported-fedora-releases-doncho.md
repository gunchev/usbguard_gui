---
title: "The package targets supported Fedora releases, so drop a Python version when it reaches end of life"
author: Doncho
date: 2027-01-01
branch: chore/drop-python-3.10
cost: { minutes: 21, tokens: 75705 }
id: l-cfa4ad8a
scope: repo
status: active
src: agent
touches:
  - pyproject.toml
  - tox.ini
  - rpm/usbguard_gui.spec.in
---

## Decided

- Python 3.10 was dropped once it reached end of life. The package is only meant for Fedora, and every supported Fedora ships 3.14 or newer, so keeping an old Python helps nobody.
- The minimum dbus-fast is 4.0, because it is the oldest release tried that passes the whole suite.

## Tried and ruled out

- Keeping 3.10 for pip users on other distributions. It held several development tools on old releases, one with known vulnerabilities.

## Watch out

- A declared minimum is not tested by CI, which always installs near-latest versions. The old minimum of 1.0 did not even import on Python 3.15. Test the lowest versions by hand when changing a minimum.

In the code:
- `uv pip install --resolution lowest-direct -e .`, then run pytest.
- The dbus-fast minimum is stated in pyproject.toml, rpm/usbguard_gui.spec.in and docs/DESIGN.md; change all three.
