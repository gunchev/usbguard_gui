# Development

```bash
make                  # Show all make targets
make run              # Run the application from the source tree
make check            # lint + typecheck + tests (the gate)
make release V=1.0.0  # Create a new release
```

Ad-hoc test runs go through uv:

```bash
uv run pytest tests/test_decision_engine.py   # one file
uv run pytest -k test_name                    # one test
uv run tox                                    # every supported Python
```

Architecture and module layout are described in [DESIGN.md](DESIGN.md). Repository
instructions for agents (layout, style, test conventions, release ritual) are in
[../AGENTS.md](../AGENTS.md).

Contributions are welcome.
