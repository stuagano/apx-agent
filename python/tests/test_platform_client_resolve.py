"""The shared unknown-platform-operation error in ``_resolve`` (#1618).

Each way an operation fails to resolve raises the one shared error: the same
message, with the cause suppressed on the two ``AttributeError`` cases and no
cause on the others. A valid operation still resolves.
"""

from __future__ import annotations

from typing import Any

import pytest

from apx_agent import PlatformOperation
from apx_agent import _platform_client as platform_client


class _ThingsApi:
    def list(self) -> None: ...
    notafunc = 42


class _MissingService:
    """No attributes at all: the service lookup fails."""


class _NotAProperty:
    plain = "not a property"


class _NoGetter:
    empty = property()


class _NotAType:
    @property
    def aliased(self) -> "list[_ThingsApi]": ...


class _FakeWorkspace:
    @property
    def things(self) -> _ThingsApi: ...


_CASES: list[tuple[str, PlatformOperation, type[Any], bool]] = [
    ("unknown-service", PlatformOperation("missing", "nope.list"), _MissingService, True),
    ("not-a-property", PlatformOperation("plain", "plain.list"), _NotAProperty, False),
    ("no-getter", PlatformOperation("empty", "empty.list"), _NoGetter, False),
    ("annotation-not-a-type", PlatformOperation("aliased", "aliased.list"), _NotAType, False),
    ("unknown-method", PlatformOperation("gone", "things.gone"), _FakeWorkspace, True),
    ("not-a-function", PlatformOperation("notafunc", "things.notafunc"), _FakeWorkspace, False),
]


@pytest.mark.parametrize(("label", "operation", "workspace", "suppressed"), _CASES, ids=[case[0] for case in _CASES])
def test_unknown_operation_error(
    monkeypatch: pytest.MonkeyPatch, label: str, operation: PlatformOperation, workspace: type[Any], suppressed: bool
) -> None:
    monkeypatch.setattr(platform_client, "_workspace_client", lambda: workspace)
    with pytest.raises(ValueError) as excinfo:
        platform_client._resolve(operation)
    assert str(excinfo.value) == f"{operation.operation} is not a WorkspaceClient operation"
    assert excinfo.value.__suppress_context__ is suppressed
    assert excinfo.value.__cause__ is None


def test_valid_operation_still_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform_client, "_workspace_client", lambda: _FakeWorkspace)
    resolved = platform_client._resolve(PlatformOperation("list_things", "things.list"))
    assert (resolved.service, resolved.method) == ("things", "list")
    assert resolved.params == {}
