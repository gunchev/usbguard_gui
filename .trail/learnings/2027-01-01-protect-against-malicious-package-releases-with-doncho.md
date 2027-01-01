---
title: "Protect against malicious package releases with a 7-day cooldown, not a committed lockfile"
author: Doncho
date: 2027-01-01
branch: ci/dependency-cooldown
cost: { minutes: 2, tokens: 9992 }
id: l-6923225a
scope: repo
status: active
src: agent
touches:
  - pyproject.toml
---

## Decided

- New package releases are ignored until they are 7 days old. Malicious releases are often found and pulled within days, so the delay removes most of the risk while the tests still run against near-latest versions.
- This settles the last open request of issue #3 (commit the lockfile). The other three, SHA-pinned actions, a tagged Fedora image and Dependabot, were already done.

## Tried and ruled out

- Committing the lockfile. The maintainer wants to test against the latest versions and does not want a large generated file in the diffs. It would also protect little: the tox environments that CI runs name their own unpinned packages and never read it, and neither the RPM nor a PyPI install uses it.

## Watch out

- The cooldown delays urgent fixes by the same 7 days. Exempt the one package for as long as needed instead of removing the cooldown.
- An existing local lockfile keeps its old versions even after the cooldown is added, so a local check can pass on months-old tools while CI uses newer ones. Delete the local lockfile to test what CI tests.
- The cooldown covers only what uv installs. RPM and COPR builds take their packages from Fedora.

In the code:
- Setting: `[tool.uv] exclude-newer = "7 days"` in pyproject.toml; exemption: `exclude-newer-package = { name = false }`. Relative durations need uv 0.9.17 or newer.
- It reaches tox because tox-uv installs with `uv pip` from the project root, which reads the same table.
- `make distclean` removes uv.lock and .venv.
