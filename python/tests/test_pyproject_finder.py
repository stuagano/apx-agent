"""Edge cases for the shared nearest-pyproject.toml lookup."""

from __future__ import annotations

from pathlib import Path

from apx_agent._pyproject_finder import _find_pyproject_upward


def test_pyproject_in_start_directory(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("")
    assert _find_pyproject_upward(tmp_path) == tmp_path / "pyproject.toml"


def test_pyproject_in_parent_directory(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("")
    child = tmp_path / "sub" / "dir"
    child.mkdir(parents=True)
    assert _find_pyproject_upward(child) == tmp_path / "pyproject.toml"


def test_nearest_of_two_pyprojects_wins(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("")
    child = tmp_path / "sub"
    child.mkdir()
    (child / "pyproject.toml").write_text("")
    assert _find_pyproject_upward(child) == child / "pyproject.toml"


def test_no_pyproject_up_to_root_returns_none(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    assert _find_pyproject_upward(empty) is None


def test_tool_config_and_inspection_share_one_definition() -> None:
    from apx_agent._inspection import _find_pyproject_upward as inspection_walk
    from apx_agent._tool_config import _find_pyproject_upward as tool_config_walk

    assert tool_config_walk is _find_pyproject_upward
    assert inspection_walk is _find_pyproject_upward
