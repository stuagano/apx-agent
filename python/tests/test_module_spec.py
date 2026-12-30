"""_module_spec — the shared cwd-aware MODULE:ATTR parse + import (#1788).

Covers the helper's own contract: malformed specs, import failures and
missing attributes raise the plain errors the four loaders map to their own
exception types and messages (pinned in test_cli.py, test_wiring.py and
test_eval_monitor.py).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from apx_agent._module_spec import (
    ModuleSpecError,
    import_module_attr,
    parse_module_spec,
)

# ---------------------------------------------------------------------------
# parse_module_spec
# ---------------------------------------------------------------------------


def test_parse_module_spec_ok() -> None:
    parsed = parse_module_spec("pkg.mod:my_agent")
    assert parsed.module_path == "pkg.mod"
    assert parsed.variable == "my_agent"


def test_parse_module_spec_missing_colon() -> None:
    with pytest.raises(ModuleSpecError, match="module:variable") as exc:
        parse_module_spec("agent")
    assert exc.value.missing_colon is True


def test_parse_module_spec_empty_sides() -> None:
    for spec in (":agent", "agent:", ":"):
        with pytest.raises(ModuleSpecError, match="non-empty") as exc:
            parse_module_spec(spec)
        assert exc.value.missing_colon is False


# ---------------------------------------------------------------------------
# import_module_attr
# ---------------------------------------------------------------------------


def test_import_module_attr_loads_from_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "apx_spec_fixture_mod.py").write_text("THING = 42\n")
    monkeypatch.chdir(tmp_path)
    # The helper prepends cwd to sys.path itself.
    assert import_module_attr("apx_spec_fixture_mod", "THING") == 42
    sys.modules.pop("apx_spec_fixture_mod", None)


def test_import_module_attr_import_failure() -> None:
    with pytest.raises(ImportError):
        import_module_attr("apx_spec_no_such_module_1788", "agent")


def test_import_module_attr_missing_attribute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "apx_spec_fixture_mod2.py").write_text("x = 1\n")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(AttributeError):
        import_module_attr("apx_spec_fixture_mod2", "no_such_attr")
    sys.modules.pop("apx_spec_fixture_mod2", None)
