"""Focused unit tests for the missing-VCS-SHA explanation in ``_meta.py``."""

from __future__ import annotations

from apx_agent._meta import _explain_missing_vcs


def test_editable_install_with_string_url() -> None:
    payload = {"dir_info": {"editable": True}, "url": "file:///repo/pkg"}
    assert _explain_missing_vcs(payload) == (
        "apx-agent is installed in editable mode from 'file:///repo/pkg'; "
        "no commit SHA is available."
    )


def test_local_path_install_with_string_url() -> None:
    payload = {"dir_info": {}, "url": "/local/path"}
    assert _explain_missing_vcs(payload) == (
        "apx-agent was installed from a local path from '/local/path'; "
        "no commit SHA is available."
    )


def test_editable_install_without_url_has_empty_suffix() -> None:
    payload = {"dir_info": {"editable": True}}
    assert _explain_missing_vcs(payload) == (
        "apx-agent is installed in editable mode; no commit SHA is available."
    )


def test_non_string_url_has_empty_suffix() -> None:
    payload = {"dir_info": {}, "url": 42}
    assert _explain_missing_vcs(payload) == (
        "apx-agent was installed from a local path; no commit SHA is available."
    )


def test_fallback_message_unchanged() -> None:
    assert _explain_missing_vcs({}) == (
        "direct_url.json has no vcs_info.commit_id — the install source "
        "is not a recognised VCS URL."
    )
