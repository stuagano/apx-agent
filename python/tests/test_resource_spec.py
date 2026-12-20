"""Edge cases for the shared static ``ResourceSpec`` identifier reader."""

from __future__ import annotations

from pathlib import Path

from apx_agent._resource_spec import _resource_spec_identifiers

AGENT_PY = '''
from apx_agent import ResourceSpec

class Resources:
    uc = ResourceSpec("uc_table", "main.default.positional_table")
    lb = ResourceSpec("lakebase_instance", "positional_project")

DYNAMIC = ResourceSpec("uc_table", dynamic_table)  # not a literal

def build():
    return ResourceSpec(
        kind="uc_table",
        identifier="main.default.keyword_table",
    )

REPEATED = ResourceSpec("uc_table", "main.default.positional_table")
WRONG_KIND = ResourceSpec("lakebase_instance", "another_project")
NOT_A_STRING = ResourceSpec("uc_table", 123)
MIXED = ResourceSpec("main.default.kw_wins", identifier="uc_table")
'''


def _write(tmp_path: Path, text: str) -> Path:
    agent_py = tmp_path / "agent.py"
    agent_py.write_text(text)
    return agent_py


def test_missing_file_gives_empty_list(tmp_path: Path) -> None:
    assert _resource_spec_identifiers(tmp_path / "agent.py", "uc_table") == []
    assert _resource_spec_identifiers(tmp_path / "agent.py", "lakebase_instance") == []


def test_unparseable_file_gives_empty_list(tmp_path: Path) -> None:
    agent_py = _write(tmp_path, "def broken(:\n")
    assert _resource_spec_identifiers(agent_py, "uc_table") == []


def test_positional_and_keyword_literals_both_kinds(tmp_path: Path) -> None:
    agent_py = _write(tmp_path, AGENT_PY)
    # Order follows ast.walk (breadth-first), so only compare the sets here;
    # first-seen order is asserted against a flat module below.
    assert sorted(_resource_spec_identifiers(agent_py, "uc_table")) == sorted(
        [
            "main.default.positional_table",
            "main.default.keyword_table",
        ]
    )
    assert sorted(_resource_spec_identifiers(agent_py, "lakebase_instance")) == sorted(
        ["positional_project", "another_project"]
    )


FLAT_AGENT_PY = '''
from apx_agent import ResourceSpec

FIRST = ResourceSpec("uc_table", "main.default.first")
SECOND = ResourceSpec("lakebase_instance", "flat_project")
REPEATED = ResourceSpec("uc_table", "main.default.first")
LAST = ResourceSpec("uc_table", "main.default.last")
'''


def test_duplicates_dedupe_in_first_seen_order(tmp_path: Path) -> None:
    agent_py = _write(tmp_path, FLAT_AGENT_PY)
    assert _resource_spec_identifiers(agent_py, "uc_table") == [
        "main.default.first",
        "main.default.last",
    ]
    assert _resource_spec_identifiers(agent_py, "lakebase_instance") == ["flat_project"]


def test_non_literals_and_other_kinds_are_skipped(tmp_path: Path) -> None:
    agent_py = _write(tmp_path, AGENT_PY)
    # DYNAMIC (name, not a literal), NOT_A_STRING (int identifier) and MIXED
    # (a kind that is not the requested one) never surface.
    identifiers = _resource_spec_identifiers(agent_py, "uc_table")
    assert "dynamic_table" not in identifiers
    assert 123 not in identifiers
    assert "main.default.kw_wins" not in identifiers


def test_call_via_attribute_is_read(tmp_path: Path) -> None:
    agent_py = _write(tmp_path, "import resources\nT = resources.ResourceSpec('uc_table', 'main.default.attr_table')\n")
    assert _resource_spec_identifiers(agent_py, "uc_table") == ["main.default.attr_table"]


def test_both_providers_use_the_one_definition(tmp_path: Path) -> None:
    # The two preview providers keep their old private names resolvable, and
    # both route to the single shared reader.
    from apx_agent._preview_lakebase import _lakebase_instance_identifiers
    from apx_agent._preview_uc import _uc_table_identifiers

    agent_py = _write(tmp_path, AGENT_PY)
    assert _uc_table_identifiers(agent_py) == _resource_spec_identifiers(agent_py, "uc_table")
    assert _lakebase_instance_identifiers(agent_py) == _resource_spec_identifiers(
        agent_py, "lakebase_instance"
    )
