"""The caller-token lookup lives in one place (#1576).

``resolve_caller_token`` is the OBO token extraction shared by the sync
delegation path (``_agent_tool._send``) and the spawn-time identity snapshot
(``_sub_agent_tasks.capture_caller_identity``): the forwarded ``token``
header wins, the durable host's ``auth_headers()`` runs only when that is
absent, and its errors propagate — fail closed.
"""

from __future__ import annotations

from typing import Callable

import pytest
from pydantic import SecretStr

from apx_agent._defaults import DatabricksAppsHeaders
from apx_agent._obo import resolve_caller_token


def _headers(token: str | None = None, auth_headers: Callable[[], dict[str, str]] | None = None) -> DatabricksAppsHeaders:
    return DatabricksAppsHeaders(
        host="h",
        user_name=None,
        user_id=None,
        user_email=None,
        request_id=None,
        token=SecretStr(token) if token is not None else None,
        auth_headers=auth_headers,
    )


def _durable_auth_headers(calls: list[str]) -> Callable[[], dict[str, str]]:
    def _auth_headers() -> dict[str, str]:
        calls.append("called")
        return {"Authorization": "Bearer durable-token"}

    return _auth_headers


def test_forwarded_token_wins_without_calling_auth_headers() -> None:
    calls: list[str] = []

    assert resolve_caller_token(_headers("user-token", _durable_auth_headers(calls))) == "user-token"
    assert calls == []


def test_durable_host_token_resolved_from_auth_headers() -> None:
    calls: list[str] = []

    assert resolve_caller_token(_headers(None, _durable_auth_headers(calls))) == "durable-token"
    assert calls == ["called"]


def test_no_token_returns_none() -> None:
    assert resolve_caller_token(_headers()) is None


def test_auth_headers_error_propagates() -> None:
    def _closed() -> dict[str, str]:
        raise RuntimeError("request context closed")

    with pytest.raises(RuntimeError, match="request context closed"):
        resolve_caller_token(_headers(None, _closed))
