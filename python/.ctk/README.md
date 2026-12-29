# .ctk — pointer only

The claude-test-kit lives in one place now: the root [`ctk/`](../../ctk/)
package — the same source `caps init` vendors into other projects. Python
tests resolve it via `pythonpath = [".."]` in `python/pyproject.toml`; the
opt-in fixtures/guard plugin is `ctk/pytest_plugin.py` (`ctk.pytest_plugin`).

This directory remains only as this pointer (and for the caps-ledger
convention `.ctk/ledger.json` used by caps-managed projects).
