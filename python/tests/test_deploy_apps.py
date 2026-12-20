"""Tests for ``apx-agent deploy --target apps`` — the Databricks Asset Bundle path.

The Apps deploy flow shells out to the ``databricks`` CLI. Every subprocess
call routes through ``apx_agent.cli._run_databricks_cmd``, which gives a
single seam to mock. We never spawn a real subprocess from these tests.

Each test builds a minimal scaffold under ``tmp_path``:

    databricks.yml          — bundle doc with a single app entry
    pyproject.toml          — present so pre-flight passes
    agent.py                — top-level (ADK-style) defines stub `agent`
    agent_server/__init__.py — framework boilerplate dir (empty here)

Then ``CliRunner.invoke(main, ["agents", "deploy", "--target", "apps", ...])`` runs
against that cwd. Subprocess outputs are stubbed by patching
``apx_agent.cli._run_databricks_cmd``.
"""

from __future__ import annotations

import json
import importlib
import os
import shutil
import subprocess
import sys
import textwrap
import zipfile
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import click
import pytest
import yaml
from click.testing import CliRunner

from apx_agent import ResourceSpec
from apx_agent._apps_authorization import (
    AppDependency,
    AppFamilyPermissions,
    AuthorizationPlan,
    OperationAuthorization,
    ResolvedAppDependency,
)
from apx_agent._project_gen import _START_SERVER_CONTENT
from apx_agent.cli import main


# ---------------------------------------------------------------------------
# Scaffold fixture
# ---------------------------------------------------------------------------


_DATABRICKS_YML = """\
bundle:
  name: test-app

resources:
  apps:
    my-app:
      name: my-app
      description: test
      source_code_path: ./.build

targets:
  dev:
    default: true
    mode: development
"""


_AGENT_PY = """\
class _StubAgent:
    \"\"\"Minimal agent stub for tests — never invoked.\"\"\"

    def __init__(self) -> None:
        self._tool_fns = []
        self._sub_agent_urls = []


agent = _StubAgent()
"""


def _write_scaffold(tmp_path: Path, *, with_yml: bool = True) -> Path:
    """Write a minimal Apps-shaped project under ``tmp_path``.

    Mirrors the ADK-style scaffold: stub agent at top-level ``agent.py``,
    framework boilerplate dir ``agent_server/`` carries the DurableAgentServer
    launcher the Apps pre-flight requires.

    Returns ``tmp_path`` for convenience.
    """
    if with_yml:
        (tmp_path / "databricks.yml").write_text(_DATABRICKS_YML)
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "test-app"\n')
    (tmp_path / "agent.py").write_text(_AGENT_PY)
    server = tmp_path / "agent_server"
    server.mkdir()
    (server / "__init__.py").write_text("")
    (server / "start_server.py").write_text(_START_SERVER_CONTENT)
    return tmp_path


@pytest.fixture
def scaffold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Write a scaffold under tmp_path, chdir into it, expose it on sys.path."""
    _write_scaffold(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    # Drop any cached agent / agent_server modules from a previous test
    sys.modules.pop("agent", None)
    sys.modules.pop("agent_server", None)
    sys.modules.pop("agent_server.agent", None)
    return tmp_path


# ---------------------------------------------------------------------------
# Subprocess mock plumbing
# ---------------------------------------------------------------------------


class _FakeProc:
    """Stand-in for ``subprocess.CompletedProcess``."""

    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _authorization_plan(
    *,
    user_api_scopes: tuple[str, ...] = ("catalog.tables:read", "sql"),
    app_dependencies: tuple[AppDependency, ...] = (
        AppDependency("https://peer.cloud.databricksapps.com"),
    ),
) -> AuthorizationPlan:
    user_resource = ResourceSpec("uc_table", "main.private.orders")
    return AuthorizationPlan(
        operations=(
            OperationAuthorization(
                name="inspect_orders",
                execution_identity="user",
                requires_request_context=True,
                resources=(user_resource,),
                user_api_scopes=("catalog.tables:read",),
            ),
            OperationAuthorization(
                name="run_job",
                execution_identity="service",
                requires_request_context=False,
                resources=(ResourceSpec("job", "job-123"),),
                user_api_scopes=(),
            ),
        ),
        user_resources=(user_resource,),
        service_resources=(
            ResourceSpec("job", "job-123"),
            ResourceSpec("serving_endpoint", "model-endpoint"),
            ResourceSpec("uc_table", "main.sales.orders"),
        ),
        user_api_scopes=user_api_scopes,
        app_dependencies=app_dependencies,
    )


def test_reconcile_apps_authorization_is_complete_additive_and_idempotent(
    tmp_path: Path,
) -> None:
    from apx_agent.cli import _reconcile_apps_authorization

    yml_path = tmp_path / "databricks.yml"
    yml_path.write_text(textwrap.dedent("""\
        # preserved comment
        resources:
          apps:
            my-app:
              name: my-app
              user_api_scopes:
                - sql
                - operator.custom-scope
              resources:
                - job:
                    name: custom-job-handle
                    id: job-123
                    permission: CAN_MANAGE_RUN
                - uc_securable:
                    name: archived-orders
                    securable_full_name: archive.sales.orders
                    securable_type: TABLE
                    permission: SELECT
                - serving_endpoint:
                    name: operator-endpoint
                    endpoint_name: operator-endpoint
                    permission: CAN_QUERY
              permissions:
                - user_name: owner@example.com
                  level: CAN_MANAGE
                - service_principal_name: external-client-id
                  level: CAN_USE
                - group_name: existing-audience
                  level: CAN_USE
        """))
    plan = _authorization_plan()
    resolved = [
        ResolvedAppDependency(
            id="app-id-123",
            name="peer-app",
            url="https://peer.cloud.databricksapps.com",
        ),
    ]
    policy = AppFamilyPermissions(
        can_use_groups=("existing-audience", "new-audience"),
        can_manage_groups=("app-admins",),
    )
    logs: list[str] = []

    assert _reconcile_apps_authorization(
        tmp_path,
        plan=plan,
        resolved_dependencies=resolved,
        family_permissions=policy,
        bundle_key="my-app",
        log=logs.append,
    ) is True

    first_text = yml_path.read_text()
    doc = yaml.safe_load(first_text)
    app = doc["resources"]["apps"]["my-app"]
    assert app["user_api_scopes"] == [
        "catalog.tables:read",
        "operator.custom-scope",
        "sql",
    ]
    resources = app["resources"]
    assert any(
        entry.get("job", {}).get("name") == "custom-job-handle"
        for entry in resources
    )
    assert sum(
        entry.get("job", {}).get("id") == "job-123"
        for entry in resources
    ) == 1
    assert {
        entry.get("uc_securable", {}).get("securable_full_name")
        for entry in resources
    } >= {"archive.sales.orders", "main.sales.orders"}
    assert not any(
        entry.get("uc_securable", {}).get("securable_full_name")
        == "main.private.orders"
        for entry in resources
    )
    assert any(
        entry.get("serving_endpoint", {}).get("name")
        == "model-endpoint"
        and entry["serving_endpoint"]["permission"] == "CAN_QUERY"
        for entry in resources
    )
    assert {entry.get("app", {}).get("name") for entry in resources} >= {"peer-app"}
    assert any(
        entry.get("app") == {"name": "peer-app", "permission": "CAN_USE"}
        for entry in resources
    )
    assert {tuple(sorted(entry.items())) for entry in app["permissions"]} >= {
        (("level", "CAN_MANAGE"), ("user_name", "owner@example.com")),
        (("level", "CAN_USE"), ("service_principal_name", "external-client-id")),
        (("group_name", "existing-audience"), ("level", "CAN_USE")),
        (("group_name", "new-audience"), ("level", "CAN_USE")),
        (("group_name", "app-admins"), ("level", "CAN_MANAGE")),
    }
    assert "# preserved comment" in first_text
    assert any("reconciled Apps authorization" in message for message in logs)

    assert _reconcile_apps_authorization(
        tmp_path,
        plan=plan,
        resolved_dependencies=resolved,
        family_permissions=policy,
        bundle_key="my-app",
        log=logs.append,
    ) is False
    assert yml_path.read_text() == first_text


def test_explicit_apps_resource_summary_validates_and_redacts_secrets(
    tmp_path: Path,
) -> None:
    from apx_agent.cli import _explicit_apps_resource_summary_lines

    (tmp_path / "databricks.yml").write_text(textwrap.dedent("""\
        resources:
          apps:
            my-app:
              name: my-app
              resources:
                - name: secret-api-key
                  secret:
                    scope: production
                    key: api-key
                    permission: READ
                - database:
                    name: sessions
                    instance_name: app-lakebase
                    database_name: sessions
        """))

    assert _explicit_apps_resource_summary_lines(tmp_path, "my-app") == [
        "database sessions: plugin-managed",
        "secret secret-api-key: READ",
    ]


def test_explicit_apps_resource_summary_rejects_missing_typed_fields(
    tmp_path: Path,
) -> None:
    from apx_agent.cli import _explicit_apps_resource_summary_lines

    (tmp_path / "databricks.yml").write_text(textwrap.dedent("""\
        resources:
          apps:
            my-app:
              resources:
                - name: secret-api-key
                  secret:
                    scope: production
        """))

    with pytest.raises(click.ClickException, match="missing required fields: key"):
        _explicit_apps_resource_summary_lines(tmp_path, "my-app")


def test_explicit_apps_resource_summary_accepts_legacy_serving_endpoint_name(
    tmp_path: Path,
) -> None:
    """Hand-written bundles put the endpoint id in ``name`` (no ``endpoint_name``).

    The Apps API accepts both shapes — the validator must not require the
    apx-generated dual-field shape.
    """
    from apx_agent.cli import _explicit_apps_resource_summary_lines

    (tmp_path / "databricks.yml").write_text(textwrap.dedent("""\
        resources:
          apps:
            my-app:
              resources:
                - name: llm-endpoint
                  description: Foundation model endpoint used by the agent.
                  serving_endpoint:
                    name: databricks-claude-sonnet-4-6
                    permission: CAN_QUERY
        """))

    assert _explicit_apps_resource_summary_lines(tmp_path, "my-app") == [
        "serving_endpoint llm-endpoint: CAN_QUERY",
    ]


def test_explicit_apps_resource_summary_rejects_serving_endpoint_without_id(
    tmp_path: Path,
) -> None:
    from apx_agent.cli import _explicit_apps_resource_summary_lines

    (tmp_path / "databricks.yml").write_text(textwrap.dedent("""\
        resources:
          apps:
            my-app:
              resources:
                - serving_endpoint:
                    permission: CAN_QUERY
        """))

    with pytest.raises(click.ClickException, match="missing required fields"):
        _explicit_apps_resource_summary_lines(tmp_path, "my-app")


@pytest.mark.parametrize(
    ("plan", "resolved", "match"),
    [
        (
            _authorization_plan(
                user_api_scopes=("unknown.generated-scope",),
                app_dependencies=(),
            ),
            [],
            "unknown generated user API scope",
        ),
        (
            _authorization_plan(),
            [],
            "resolved App dependencies do not match",
        ),
    ],
)
def test_reconcile_apps_authorization_fails_closed_before_write(
    tmp_path: Path,
    plan: AuthorizationPlan,
    resolved: list[ResolvedAppDependency],
    match: str,
) -> None:
    from apx_agent.cli import _reconcile_apps_authorization

    yml_path = tmp_path / "databricks.yml"
    original = "resources:\n  apps:\n    my-app:\n      name: my-app\n"
    yml_path.write_text(original)

    with pytest.raises(click.ClickException, match=match):
        _reconcile_apps_authorization(
            tmp_path,
            plan=plan,
            resolved_dependencies=resolved,
            family_permissions=AppFamilyPermissions(),
            bundle_key="my-app",
            log=lambda _message: None,
        )

    assert yml_path.read_text() == original


@pytest.mark.parametrize(
    ("resource_block", "family_permissions", "match"),
    [
        (
            """\
              resources:
                - job:
                    name: existing-job
                    id: job-123
                    permission: CAN_VIEW
            """,
            AppFamilyPermissions(),
            "effective authorization mismatch",
        ),
        (
            """\
              permissions:
                - group_name: operators
                  level: CAN_MANAGE
            """,
            AppFamilyPermissions(can_use_groups=("operators",)),
            "conflicts with existing level",
        ),
    ],
)
def test_reconcile_apps_authorization_rejects_explicit_conflicts(
    tmp_path: Path,
    resource_block: str,
    family_permissions: AppFamilyPermissions,
    match: str,
) -> None:
    from apx_agent.cli import _reconcile_apps_authorization

    yml_path = tmp_path / "databricks.yml"
    original = (
        "resources:\n"
        "  apps:\n"
        "    my-app:\n"
        "      name: my-app\n"
        + textwrap.indent(textwrap.dedent(resource_block), "      ")
    )
    yml_path.write_text(original)
    plan = _authorization_plan(app_dependencies=())

    with pytest.raises(click.ClickException, match=match):
        _reconcile_apps_authorization(
            tmp_path,
            plan=plan,
            resolved_dependencies=[],
            family_permissions=family_permissions,
            bundle_key="my-app",
            log=lambda _message: None,
        )

    assert yml_path.read_text() == original


@pytest.mark.parametrize("failure_stage", ["dump", "replace"])
def test_reconcile_apps_authorization_write_failure_is_atomic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str,
) -> None:
    from apx_agent import cli as cli_mod

    yml_path = tmp_path / "databricks.yml"
    original = b"# original bytes\nresources:\n  apps:\n    my-app:\n      name: my-app\n"
    yml_path.write_bytes(original)

    if failure_stage == "dump":
        _yml, doc = cli_mod._load_databricks_yml_roundtrip(tmp_path)

        class FailingYaml:
            def dump(self, _doc: Any, stream: Any) -> None:
                stream.write("# partial temporary output\n")
                stream.flush()
                raise OSError("dump failed")

        monkeypatch.setattr(
            cli_mod,
            "_load_databricks_yml_roundtrip",
            lambda _cwd: (FailingYaml(), doc),
        )
    else:
        monkeypatch.setattr(
            cli_mod.os,
            "replace",
            lambda _source, _target: (_ for _ in ()).throw(OSError("replace failed")),
        )

    with pytest.raises(click.ClickException, match="atomically write databricks.yml"):
        cli_mod._reconcile_apps_authorization(
            tmp_path,
            plan=_authorization_plan(
                app_dependencies=(),
            ),
            resolved_dependencies=[],
            family_permissions=AppFamilyPermissions(),
            bundle_key="my-app",
            log=lambda _message: None,
        )

    assert yml_path.read_bytes() == original
    assert list(tmp_path.glob(".databricks.yml.*.tmp")) == []


def test_reconcile_apps_authorization_refuses_symlink_target(tmp_path: Path) -> None:
    from apx_agent.cli import _reconcile_apps_authorization

    actual_path = tmp_path / "operator-owned.yml"
    original = "resources:\n  apps:\n    my-app:\n      name: my-app\n"
    actual_path.write_text(original)
    (tmp_path / "databricks.yml").symlink_to(actual_path)

    with pytest.raises(click.ClickException, match="symlinked databricks.yml"):
        _reconcile_apps_authorization(
            tmp_path,
            plan=_authorization_plan(
                app_dependencies=(),
            ),
            resolved_dependencies=[],
            family_permissions=AppFamilyPermissions(),
            bundle_key="my-app",
            log=lambda _message: None,
        )

    assert actual_path.read_text() == original


@pytest.mark.parametrize(
    ("resolved", "match"),
    [
        (
            [
                ResolvedAppDependency(
                    id="shared-id",
                    name="peer-one",
                    url="https://peer-one.cloud.databricksapps.com",
                ),
                ResolvedAppDependency(
                    id="shared-id",
                    name="peer-two",
                    url="https://peer-two.cloud.databricksapps.com",
                ),
            ],
            "duplicate immutable App id",
        ),
        (
            [
                ResolvedAppDependency(
                    id="app-id-one",
                    name="shared-name",
                    url="https://peer-one.cloud.databricksapps.com",
                ),
                ResolvedAppDependency(
                    id="app-id-two",
                    name="shared-name",
                    url="https://peer-two.cloud.databricksapps.com",
                ),
            ],
            "duplicate workspace App name",
        ),
    ],
)
def test_reconcile_apps_authorization_rejects_non_bijective_app_resolution(
    tmp_path: Path,
    resolved: list[ResolvedAppDependency],
    match: str,
) -> None:
    from apx_agent.cli import _reconcile_apps_authorization

    yml_path = tmp_path / "databricks.yml"
    original = "resources:\n  apps:\n    my-app:\n      name: my-app\n"
    yml_path.write_text(original)
    plan = _authorization_plan(
        app_dependencies=(
            AppDependency("https://peer-one.cloud.databricksapps.com"),
            AppDependency("https://peer-two.cloud.databricksapps.com"),
        ),
    )

    with pytest.raises(click.ClickException, match=match):
        _reconcile_apps_authorization(
            tmp_path,
            plan=plan,
            resolved_dependencies=resolved,
            family_permissions=AppFamilyPermissions(),
            bundle_key="my-app",
            log=lambda _message: None,
        )

    assert yml_path.read_text() == original


def test_resolve_app_dependencies_matches_exact_url_with_explicit_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apx_agent import cli as cli_mod

    apps = [
        SimpleNamespace(
            id="app-id",
            name="peer-app",
            url="https://peer.cloud.databricksapps.com",
            client_secret="must-not-appear",
        ),
        SimpleNamespace(
            id="guessed-id",
            name="peer",
            url="https://peer.databricksapps.com",
        ),
    ]
    constructed: list[dict[str, Any]] = []
    list_calls = 0

    def list_apps() -> Any:
        nonlocal list_calls
        list_calls += 1
        return iter(apps)

    class FakeWorkspaceClient:
        def __init__(self, **kwargs: Any) -> None:
            constructed.append(kwargs)
            self.apps = SimpleNamespace(list=list_apps)

    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "ambient-must-not-win")
    monkeypatch.setattr("databricks.sdk.WorkspaceClient", FakeWorkspaceClient)

    resolved = cli_mod._resolve_app_dependencies(
        (AppDependency("https://peer.cloud.databricksapps.com/"),),
        profile="explicit-profile",
    )

    assert resolved == [
        ResolvedAppDependency(
            id="app-id",
            name="peer-app",
            url="https://peer.cloud.databricksapps.com",
        ),
    ]
    assert constructed == [{"profile": "explicit-profile"}]
    assert list_calls == 1
    assert "must-not-appear" not in repr(resolved)


@pytest.mark.parametrize(
    "apps, expected_match",
    [
        ([], "no exact workspace App"),
        (
            [
                SimpleNamespace(
                    id="first-id",
                    name="first",
                    url="https://peer.cloud.databricksapps.com",
                ),
                SimpleNamespace(
                    id="second-id",
                    name="second",
                    url="https://peer.cloud.databricksapps.com/",
                ),
            ],
            "multiple exact workspace Apps",
        ),
    ],
)
def test_resolve_app_dependencies_fails_closed_for_non_unique_match(
    monkeypatch: pytest.MonkeyPatch,
    apps: list[Any],
    expected_match: str,
) -> None:
    from apx_agent import cli as cli_mod

    fake_ws = SimpleNamespace(apps=SimpleNamespace(list=lambda: iter(apps)))
    constructed: list[dict[str, Any]] = []

    def workspace_client(**kwargs: Any) -> Any:
        constructed.append(kwargs)
        return fake_ws

    monkeypatch.setattr("databricks.sdk.WorkspaceClient", workspace_client)

    with pytest.raises(click.ClickException, match=expected_match) as exc_info:
        cli_mod._resolve_app_dependencies(
            (AppDependency("https://peer.cloud.databricksapps.com"),),
            profile="explicit-profile",
        )

    error = str(exc_info.value)
    assert constructed == [{"profile": "explicit-profile"}]
    assert "first-id" not in error
    assert "second-id" not in error


def test_resolve_app_dependencies_does_not_guess_app_from_hostname(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apx_agent import cli as cli_mod

    guessed = SimpleNamespace(
        id="guessed-id",
        name="peer",
        url="https://different.cloud.databricksapps.com",
    )
    fake_ws = SimpleNamespace(apps=SimpleNamespace(list=lambda: iter([guessed])))
    constructed: list[dict[str, Any]] = []

    def workspace_client(**kwargs: Any) -> Any:
        constructed.append(kwargs)
        return fake_ws

    monkeypatch.setattr("databricks.sdk.WorkspaceClient", workspace_client)

    with pytest.raises(click.ClickException, match="no exact workspace App"):
        cli_mod._resolve_app_dependencies(
            (AppDependency("https://peer.cloud.databricksapps.com"),),
            profile="explicit-profile",
        )
    assert constructed == [{"profile": "explicit-profile"}]


def test_resolve_app_dependencies_empty_set_needs_no_profile_or_sdk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apx_agent import cli as cli_mod

    def unexpected_client(**_kwargs: Any) -> Any:
        raise AssertionError("WorkspaceClient must not be constructed")

    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "ambient-must-not-win")
    monkeypatch.setattr("databricks.sdk.WorkspaceClient", unexpected_client)

    assert cli_mod._resolve_app_dependencies((), profile=None) == []


@pytest.mark.parametrize("profile", [None, ""])
def test_resolve_app_dependencies_requires_explicit_profile(
    monkeypatch: pytest.MonkeyPatch,
    profile: str | None,
) -> None:
    from apx_agent import cli as cli_mod

    def unexpected_client(**_kwargs: Any) -> Any:
        raise AssertionError("WorkspaceClient must not be constructed")

    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "ambient-must-not-win")
    monkeypatch.setattr("databricks.sdk.WorkspaceClient", unexpected_client)

    with pytest.raises(click.ClickException, match="explicit --profile"):
        cli_mod._resolve_app_dependencies(
            (AppDependency("https://peer.cloud.databricksapps.com"),),
            profile=profile,
        )


@pytest.mark.parametrize("failure", ["constructor", "list", "iterator"])
def test_resolve_app_dependencies_sanitizes_sdk_errors(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    from apx_agent import cli as cli_mod

    constructed: list[dict[str, Any]] = []
    marker = f"{failure}-credential-text-must-not-leak"

    def failing_iterator() -> Any:
        yield SimpleNamespace(
            id="app-id",
            name="peer-app",
            url="https://peer.cloud.databricksapps.com",
        )
        raise RuntimeError(marker)

    def failing_list() -> Any:
        if failure == "list":
            raise RuntimeError(marker)
        return failing_iterator()

    def workspace_client(**kwargs: Any) -> Any:
        constructed.append(kwargs)
        if failure == "constructor":
            raise RuntimeError(marker)
        return SimpleNamespace(apps=SimpleNamespace(list=failing_list))

    monkeypatch.setattr("databricks.sdk.WorkspaceClient", workspace_client)

    with pytest.raises(click.ClickException) as exc_info:
        cli_mod._resolve_app_dependencies(
            (AppDependency("https://peer.cloud.databricksapps.com"),),
            profile="explicit-profile",
        )

    error = str(exc_info.value)
    assert constructed == [{"profile": "explicit-profile"}]
    assert len(error) < 240
    assert marker not in error


@pytest.mark.parametrize("field", ["id", "name", "url"])
@pytest.mark.parametrize(
    "bad_value",
    [None, "", 17],
    ids=["missing", "empty", "wrong-type"],
)
def test_resolve_app_dependencies_rejects_incomplete_app_identity(
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    bad_value: Any,
) -> None:
    from apx_agent import cli as cli_mod

    app = SimpleNamespace(
        id="app-id",
        name="peer-app",
        url="https://peer.cloud.databricksapps.com",
    )
    setattr(app, field, bad_value)
    fake_ws = SimpleNamespace(apps=SimpleNamespace(list=lambda: iter([app])))
    constructed: list[dict[str, Any]] = []

    def workspace_client(**kwargs: Any) -> Any:
        constructed.append(kwargs)
        return fake_ws

    monkeypatch.setattr("databricks.sdk.WorkspaceClient", workspace_client)

    with pytest.raises(click.ClickException) as exc_info:
        cli_mod._resolve_app_dependencies(
            (AppDependency("https://peer.cloud.databricksapps.com"),),
            profile="explicit-profile",
        )

    error = str(exc_info.value)
    assert constructed == [{"profile": "explicit-profile"}]
    assert len(error) < 240
    assert "app-id" not in error
    assert "peer-app" not in error


def _ready_payload(url: str = "https://my-app.example.databricksapps.com") -> str:
    return json.dumps({
        "name": "my-app",
        "url": url,
        "compute_status": {"state": "ACTIVE"},
        "app_status": {"state": "RUNNING"},
    })


def _stage_agent_source(cwd: Path) -> None:
    """The artifacts step stages agent.py into .build/, where registration reads its declared settings."""
    build = Path(cwd) / ".build"
    build.mkdir(exist_ok=True)
    (build / "agent.py").write_text((Path(cwd) / "agent.py").read_text())


def _install_subprocess_mock(
    monkeypatch: pytest.MonkeyPatch,
    *,
    validate_rc: int = 0,
    deploy_rc: int = 0,
    run_rc: int = 0,
    get_payload: str | None = None,
    get_states: list[tuple[str, str]] | None = None,
) -> list[list[str]]:
    """Patch ``_run_databricks_cmd`` and return the captured args log."""
    calls: list[list[str]] = []
    payload = get_payload if get_payload is not None else _ready_payload()

    # Build a per-state iterator for apps get if a sequence was requested.
    state_iter: Any = None
    if get_states is not None:
        def _build() -> Any:
            for compute, app in get_states:
                yield json.dumps({
                    "url": "https://my-app.example.databricksapps.com",
                    "compute_status": {"state": compute},
                    "app_status": {"state": app},
                })
        state_iter = iter(_build())

    def fake(args: list[str], profile: str | None = None) -> _FakeProc:
        calls.append(list(args))
        if args[:2] == ["bundle", "validate"]:
            return _FakeProc(validate_rc, stdout="ok\n", stderr="validate err\n")
        if args[:2] == ["bundle", "deploy"]:
            return _FakeProc(deploy_rc, stdout="deploy ok\n", stderr="deploy err\n")
        if args[:2] == ["bundle", "run"]:
            return _FakeProc(run_rc, stdout="run ok\n", stderr="run err\n")
        if args[:2] == ["apps", "get"]:
            if state_iter is not None:
                try:
                    return _FakeProc(0, stdout=next(state_iter), stderr="")
                except StopIteration:
                    return _FakeProc(0, stdout=payload, stderr="")
            return _FakeProc(0, stdout=payload, stderr="")
        return _FakeProc(0, stdout="", stderr="")

    monkeypatch.setattr("apx_agent.cli._run_databricks_cmd", fake)
    # The readyz deploy gate (default ON) issues an authenticated GET against
    # the live app's /readyz after it reaches RUNNING. It has dedicated unit
    # coverage in test_cli.py; here we stub it to "ready" so these pipeline
    # tests stay focused on the bundle validate → deploy → run → poll flow and
    # don't try to mint a token / hit the network.
    monkeypatch.setattr(
        "apx_agent.cli._check_readyz",
        lambda app_url, *, profile, **_kw: (True, {}),
    )
    monkeypatch.setattr(
        "apx_agent.cli._ensure_uc_registered_model_parent",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        "apx_agent.cli._maybe_write_deploy_state",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        "apx_agent.cli._run_bundle_artifacts",
        _stage_agent_source,
    )
    # The Databricks-CLI presence preflight (`shutil.which("databricks")`) is
    # exercised separately in test_deploy_blocks_when_cli_missing; here we
    # simulate the CLI being installed so these tests are deterministic in CI,
    # which has no `databricks` binary on PATH.
    monkeypatch.setattr("apx_agent.cli._preflight_databricks_cli", lambda: None)
    # Make sleeps a no-op so the polling tests run fast.
    monkeypatch.setattr("apx_agent.cli.time.sleep", lambda *_a, **_k: None) \
        if False else None  # noqa: SIM114 — sleep is imported inside _poll_app_ready

    import apx_agent.cli as cli_mod
    if hasattr(cli_mod, "time"):
        monkeypatch.setattr(cli_mod.time, "sleep", lambda *_a, **_k: None,
                            raising=False)
    return calls


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable real sleeping inside the polling loop in every test."""
    import time as _time
    monkeypatch.setattr(_time, "sleep", lambda *_a, **_k: None)


@pytest.fixture(autouse=True)
def _stub_compile_responses(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend ``apx_agent._responses_agent`` exists so validation passes.

    Individual tests that want to exercise the "missing extra" failure path
    override this by un-doing the stub.
    """
    import types

    stub = types.ModuleType("apx_agent._responses_agent")
    stub.compile_to_responses_agent = lambda *_a, **_k: None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "apx_agent._responses_agent", stub)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("target", ["responses_agent", "durable_agent_server"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_provider_chat_model_fails_before_deploy_side_effects(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch, target: str, dry_run: bool,
) -> None:
    from apx_agent import cli as cli_mod

    (scaffold / "pyproject.toml").write_text(
        '[project]\nname = "test-app"\ndependencies = ["apx-agent[agentbricks]"]\n'
        '[tool.apx.deploy]\nname = "test"\n'
    )
    (scaffold / "agent.py").write_text(
        "from apx_agent import LlmAgent\n"
        f"agent = LlmAgent(name='test', model='bedrock:anthropic.claude', target='{target}')\n"
    )
    if target == "durable_agent_server":
        (scaffold / "databricks.yml").unlink()
    workspace = MagicMock(side_effect=AssertionError("must fail before workspace access"))
    command = MagicMock(side_effect=AssertionError("must fail before CLI execution"))
    monkeypatch.setattr(cli_mod, "_make_scaffold_workspace_client", workspace)
    monkeypatch.setattr(cli_mod, "_make_ws_for_scaffold", workspace)
    monkeypatch.setattr(cli_mod, "_run_databricks_cmd", command)
    args = ["agents", "deploy", "--target", "apps", "--profile", "chosen"]
    if dry_run:
        args.append("--dry-run")
    result = CliRunner().invoke(main, args)
    assert result.exit_code != 0
    assert "Set model to an existing AI Gateway model service" in result.output  # a clean Error: line
    workspace.assert_not_called()
    command.assert_not_called()
    assert not (scaffold / ".build").exists()



def _project_agent(root: Path):
    """The project's real agent.py agent (generated projects declare their settings there)."""
    import runpy

    sys.path.insert(0, str(root))
    try:
        return runpy.run_path(str(root / "agent.py"))["agent"]
    finally:
        sys.path.remove(str(root))

@pytest.mark.parametrize("failure,hosting", [
    (None, {}),
    (None, {"space": "platform-selected", "compute_size": "LIQUID"}),
    (None, {"compute_size": "MEDIUM"}),
    ("identity", {}), ("grant", {}), ("readyz", {}), ("execution", {}),
])
@pytest.mark.parametrize("legacy_bundle", [False, True])
def test_native_deploy_hands_rollout_to_agentbricks(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch, failure: str | None, hosting: dict[str, str],
    legacy_bundle: bool,
) -> None:
    from apx_agent import AgentConfig, LlmAgent
    from apx_agent import cli as cli_mod
    from apx_agent._project_gen import generate_project, _build_databricks_yml
    from databricks_agentbricks.projects.agent_project import AgentProject

    reconcile = MagicMock(side_effect=AssertionError("Chat must not provision serving endpoints"))
    monkeypatch.setattr("apx_agent._external_model.reconcile_external_model_endpoint", reconcile)
    config = AgentConfig(name="my-app", target="durable_agent_server", model="declared-model",
                         memory={"type": "managed"}, session={"type": "managed"})
    (scaffold / "databricks.yml").unlink()
    if legacy_bundle:
        generate_project(config.model_copy(update={"target": "responses_agent"}), scaffold)
    else:
        shutil.rmtree(scaffold / "agent_server")
    generate_project(config, scaffold)
    if legacy_bundle:
        (scaffold / "databricks.yml").write_text(_build_databricks_yml(config))
    else:
        assert not (scaffold / "databricks.yml").exists()
        assert not (scaffold / "agent_server").exists()
        monkeypatch.setattr(cli_mod, "_run_bundle_artifacts", lambda *_: pytest.fail("Native builds must not use Bundle artifacts"))
        monkeypatch.setattr(cli_mod, "_validate_responses_agent_compiler", lambda: pytest.fail("Native deployment must not require the MLflow server"))
    payload = json.loads(_ready_payload())
    payload.update(hosting)
    calls = _install_subprocess_mock(monkeypatch, get_payload=json.dumps(payload))
    prior_run = cli_mod._run_databricks_cmd

    def databricks(args, profile=None):
        assert profile == "chosen"
        if args[:2] == ["bundle", "validate"]:
            assert legacy_bundle, "Native projects must not invoke Bundle validation"
            calls.append(args)
            assert args[-2:] == ["--output", "json"]
            doc = yaml.safe_load((scaffold / "databricks.yml").read_text())
            env = doc["resources"]["apps"]["my-app"]["config"]["env"]
            next(entry for entry in env if entry["name"] == "APX_MODEL")["value"] = "resolved-model"
            return _FakeProc(stdout=json.dumps(doc))
        return prior_run(args, profile=profile)

    monkeypatch.setattr(cli_mod, "_run_databricks_cmd", databricks)
    monkeypatch.setattr(cli_mod, "_ensure_apx_wheel", lambda cwd: None)
    # 3b-3b: settings live in the generated agent.py; deploy loads that agent, not a bare stub.
    monkeypatch.setattr(cli_mod, "_load_finalized_agent", lambda _: _project_agent(scaffold))
    ws = MagicMock()
    ws.apps.get_space.side_effect = AssertionError("Placement belongs to Agent Bricks")
    from databricks.sdk.errors import NotFound
    ws.api_client.do.side_effect = NotFound("Declared store does not exist yet")
    ws.current_user.me.return_value.user_name = "owner@example.com"
    monkeypatch.setattr(cli_mod, "_make_scaffold_workspace_client", lambda profile: ws)
    ready = MagicMock(return_value=(True, {"durable": failure != "readyz", "agent_execution": "not_probed"}))
    monkeypatch.setattr(cli_mod, "_check_readyz", ready)
    smoke = MagicMock(return_value=cli_mod._NativeExecutionSmoke(
        completed=failure != "execution",
        detail="assistant message returned and session read back" if failure != "execution" else "model did not answer",
        readback=failure != "execution",
    ))
    monkeypatch.setattr(cli_mod, "_check_native_execution", smoke)
    monkeypatch.setattr(cli_mod, "_fetch_app_log_tail", lambda *a, **kw: "test failure")
    monkeypatch.setattr(cli_mod, "_apps_readyz_recovery_hint", lambda *a, **kw: "retry")
    commands = []
    original_run = subprocess.run

    def run(command, **kwargs):
        if "databricks_agentbricks.cli.app" not in command:
            return original_run(command, **kwargs)
        commands.append(command)
        assert command[3:7] == ["--profile", "chosen", "--output", "json"]
        assert command[7:9] == ["deploy", "agent-bricks-my-app"]
        assert "--instances" not in command and "--space" not in command
        source = scaffold / ".build"
        project = AgentProject.load(source)
        assert project.memory_store == "apx-my-app-memory"
        assert project.session_store == "apx-my-app-sessions"
        assert project.trace_experiment_name == "/Users/owner@example.com/agent-bricks-my-app-dev"
        runtime = yaml.safe_load((source / "app.yaml").read_text())
        # AgentBricks' upload omits uv.lock and Apps installs nothing from a bare
        # pyproject.toml, so the native command must install deps itself (uv run).
        assert runtime["command"] == (["python", "-m", "agent_server.start_host"] if legacy_bundle
                                      else ["uv", "run", "python", "server.py"])
        values = {entry["name"]: entry["value"] for entry in runtime["env"]}
        assert values["APX_MODEL"] == ("resolved-model" if legacy_bundle else "declared-model")
        if not legacy_bundle:
            from ctk import Artifact, verify
            verify(Artifact(str(source / "agent.py"), must_contain="LlmAgent"))
            verify(Artifact(str(source / "server.py"), must_contain="DurableAgentServer("))
            assert values["EPHEMERAL"] == "synthetic-secret"
            assert (source / "pyproject.toml").is_file()
            assert "APX_APPS_HOST" not in values
            assert not (source / "agent_server").exists()
        return subprocess.CompletedProcess(command, 0, "rollout progress\n" + json.dumps({
            "deployment": "wrong-app" if failure == "identity" else "agent-bricks-my-app",
            "trace_experiment_id": "trace-id", "trace_grant": "granted",
            "store_grant": "granted",
            "store_grant_error": "synthetic-secret" if failure == "grant" else None,
        }), "")

    monkeypatch.setattr(subprocess, "run", run)
    args = ["agents", "deploy", "--target", "apps", "--profile", "chosen", "--no-register-uc", "--json-output"]
    if not legacy_bundle:
        args.extend(["--env", "EPHEMERAL=synthetic-secret"])
    result = CliRunner().invoke(main, args)
    assert len(commands) == 1, result.output
    reconcile.assert_not_called()
    assert {call.args[1] for call in ws.api_client.do.call_args_list} == {
        "/api/2.0/agents/memory-stores",  # #1289 workspace capacity count
        "/api/2.0/agents/session-stores",  # #1293 informational session-store count
        "/api/2.0/agents/memory-stores/apx-my-app-memory", "/api/2.0/agents/session-stores/apx-my-app-sessions",
    }
    assert not any(call[:2] in (["bundle", "deploy"], ["bundle", "run"]) for call in calls)
    assert "synthetic-secret" not in result.output
    if not legacy_bundle:
        assert "synthetic-secret" not in (scaffold / ".build" / "app.yaml").read_text()
        assert not (scaffold / "databricks.yml").exists()
    if failure == "readyz":
        smoke.assert_not_called()
    elif failure not in {"identity", "grant"}:
        smoke.assert_called_once()
        assert smoke.call_args.args[0] == payload["url"]
        assert smoke.call_args.kwargs["session_store"] == "apx-my-app-sessions"
        # The SDK namespaces session ids by caller, so the smoke takes no key inputs (#985).
        assert set(smoke.call_args.kwargs) == {"profile", "session_store", "smoke_input", "smoke_agent"}
        assert smoke.call_args.kwargs["smoke_input"] is None
        assert isinstance(smoke.call_args.kwargs["smoke_agent"], LlmAgent)
    if failure:
        assert result.exit_code != 0, result.output
        if failure == "execution":
            assert "model did not answer" in result.output
            assert "STILL LIVE" in result.output
    else:
        assert result.exit_code == 0, result.output
        ready.assert_called_once()
        summary = json.loads(result.stdout)
        assert summary["deployment_backend"] == "agentbricks"
        assert summary["hosting"] == {
            "space": hosting.get("space"),
            "compute_size": hosting.get("compute_size"),
            "idle_scale_down_observed": None,
            "wake_observed": None,
        }
        ws.apps.get_space.assert_not_called()
        assert any(call[:3] == ["apps", "get", "agent-bricks-my-app"] for call in calls)


def test_deploy_table_prerequisites_block_before_import(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[tool.apx.deploy] is read with the config, still before agent.py is imported (3a)."""
    from apx_agent import AgentConfig, LlmAgent
    from apx_agent._project_gen import generate_project
    from databricks.sdk.errors import DatabricksError

    (scaffold / "databricks.yml").unlink()
    generate_project(AgentConfig(name="my-app", target="durable_agent_server",
                                 memory={"type": "managed", "store_name": "agent-memory"}), scaffold)
    with open(scaffold / "pyproject.toml", "a") as f:
        f.write('\n[tool.apx.deploy]\nhost = "apps"\n')
    calls = _install_subprocess_mock(monkeypatch)
    ws = MagicMock()
    ws.api_client.do.side_effect = DatabricksError("hidden backend detail", error_code="FEATURE_DISABLED")
    monkeypatch.setattr("apx_agent.cli._make_scaffold_workspace_client", lambda profile: ws)
    loaded = MagicMock(return_value=LlmAgent(name="my-app"))
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", loaded)
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps", "--profile", "chosen"])
    assert result.exit_code != 0
    loaded.assert_not_called()
    assert not any(call[:2] in (["bundle", "deploy"], ["bundle", "run"]) for call in calls)


@pytest.mark.parametrize("failure", ["feature", "image"])
def test_agent_prerequisites_block_deployment_before_upload(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    from apx_agent import AgentConfig, LlmAgent
    from apx_agent._project_gen import generate_project
    from databricks.sdk.errors import DatabricksError

    config = AgentConfig(name="my-app", target="durable_agent_server",
                         memory={"type": "managed", "store_name": "agent-memory"} if failure == "feature" else None)
    (scaffold / "databricks.yml").unlink()
    generate_project(config, scaffold)
    calls = _install_subprocess_mock(monkeypatch)
    ws = MagicMock()
    ws.api_client.do.side_effect = DatabricksError("hidden backend detail", error_code="FEATURE_DISABLED")
    if failure == "image":
        # The automatic session probe is healthy here; only the image must fail.
        ws.api_client.do.return_value = {"name": "session-stores/apx-my-app-sessions"}
        ws.api_client.do.side_effect = None
    selected = []

    def workspace(profile):
        selected.append(profile)
        return ws

    monkeypatch.setattr("apx_agent.cli._make_scaffold_workspace_client", workspace)
    loaded = MagicMock(return_value=LlmAgent(name="my-app"))
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", loaded)
    build = MagicMock()
    monkeypatch.setattr("apx_agent.cli._ensure_apx_wheel", build)
    args = ["agents", "deploy", "--target", "apps", "--profile", "chosen"]
    if failure == "image":
        (scaffold / ".build").mkdir(exist_ok=True)
        (scaffold / ".build" / "pyproject.toml").write_text('[project]\ndependencies = ["apx-agent"]\n')
        args.append("--no-auto-build-wheel")
    result = CliRunner().invoke(main, args)
    assert result.exit_code != 0
    assert selected == ["chosen"]
    build.assert_not_called()
    assert not any(call[:2] in (["bundle", "deploy"], ["bundle", "run"]) for call in calls)
    if failure == "feature":
        loaded.assert_not_called()
        assert "disabled or unavailable" in result.output
        assert "hidden backend detail" not in result.output
    else:
        assert "Image dependencies" in result.output


@pytest.mark.parametrize("composite", [True, False])
def test_managed_session_prerequisite_only_for_agents_that_bind_it(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch, composite: bool,
) -> None:
    """#905: a composite durable agent never binds the auto-attached managed
    session, so a missing session store must not block its deploy; an LlmAgent
    still requires it."""
    from apx_agent import AgentConfig, KeywordRouter, LlmAgent
    from apx_agent._project_gen import generate_project
    from databricks.sdk.errors import NotFound

    config = AgentConfig(name="my-app", target="durable_agent_server")
    (scaffold / "databricks.yml").unlink()
    generate_project(config, scaffold)
    _install_subprocess_mock(monkeypatch)
    ws = MagicMock()
    ws.api_client.do.side_effect = NotFound("no such session store")
    monkeypatch.setattr("apx_agent.cli._make_scaffold_workspace_client", lambda profile: ws)
    leaf = LlmAgent(name="my-app")
    agent = KeywordRouter(branches=[("x", leaf, ["x"])], default=leaf) if composite else leaf
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", MagicMock(return_value=agent))
    monkeypatch.setattr("apx_agent.cli._ensure_apx_wheel", MagicMock())
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps", "--profile", "chosen"])
    # Native CLI path: a missing store is deferred to the provisioner (WARN), so
    # the LlmAgent is still checked (logged) while the composite is not.
    assert ("Managed sessions" in result.output) is (not composite)


@pytest.mark.parametrize("environment", ["dev", "prod", "custom"])
def test_native_project_dry_run_and_identity(scaffold: Path, monkeypatch: pytest.MonkeyPatch, environment: str) -> None:
    from apx_agent import AgentConfig
    from apx_agent import cli as cli_mod
    from apx_agent._project_gen import generate_project

    (scaffold / "databricks.yml").unlink()
    generate_project(AgentConfig(name="direct", target="durable_agent_server"), scaffold)
    monkeypatch.setattr(cli_mod, "_run_databricks_cmd", lambda *a, **kw: pytest.fail("Dry run must stay local"))
    args = ["agents", "deploy", "--target", "apps", "--dry-run", "--bundle-target", environment]
    result = CliRunner().invoke(main, [*args, "--json-output"])
    if environment == "custom":
        assert result.exit_code != 0
        assert "Native projects support dev/prod deployment labels" in result.output
        assert not (scaffold / ".build").exists()
        return
    assert result.exit_code == 0, result.output
    plan = json.loads(result.stdout)
    assert plan["app_name"] == "agent-bricks-direct"
    assert plan["target"] == "apps"
    assert plan["runtime"] == "durable_agent_server"
    assert plan["environment"] == environment
    assert plan["deployment_backend"] == "agentbricks"
    assert "agentbricks deploy" in plan["steps"]["deploy"]
    assert plan["bundle_vars"] == []
    assert cli_mod._resolve_project_app_name(scaffold) == "agent-bricks-direct"
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 0, result.output
    assert "destination: apps" in result.stdout
    assert "runtime: durable_agent_server" in result.stdout
    assert "deployment: Agent Bricks" in result.stdout
    assert f"environment: {environment}" in result.stdout
    assert "bundle" not in result.stdout.lower()
    assert not (scaffold / ".build").exists()


def test_native_environment_alias_matches_bundle_target(scaffold: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent import AgentConfig
    from apx_agent import cli as cli_mod
    from apx_agent._project_gen import generate_project

    (scaffold / "databricks.yml").unlink()
    generate_project(AgentConfig(name="direct", target="durable_agent_server"), scaffold)
    monkeypatch.setattr(cli_mod, "_run_databricks_cmd", lambda *a, **kw: pytest.fail("Dry run must stay local"))
    result = CliRunner().invoke(
        main, ["agents", "deploy", "--target", "apps", "--dry-run", "--json-output", "--environment", "prod"],
    )
    assert result.exit_code == 0, result.output
    plan = json.loads(result.stdout)
    assert plan["environment"] == "prod"
    assert plan["bundle_target"] == "prod"


@pytest.mark.parametrize("args", [
    ["--var", "llm_endpoint_name=override"], ["--secret-env", "KEY=scope/key"],
    ["--env", "AGENT_SESSION_STORE=override"], ["--env", "APX_MODEL=override"],
    ["--env", "APX_APPS_HOST=python"],
    ["--no-run"], ["--bundle-target", "custom"],
])
def test_native_options_fail_before_workspace_access(scaffold: Path, monkeypatch: pytest.MonkeyPatch, args: list[str]) -> None:
    from apx_agent import AgentConfig
    from apx_agent import cli as cli_mod
    from apx_agent._project_gen import generate_project

    (scaffold / "databricks.yml").unlink()
    generate_project(AgentConfig(name="direct", target="durable_agent_server"), scaffold)
    _install_subprocess_mock(monkeypatch)
    workspace = MagicMock(side_effect=AssertionError("must fail before workspace access"))
    monkeypatch.setattr(cli_mod, "_make_scaffold_workspace_client", workspace)
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps", "--profile", "chosen", *args])
    assert result.exit_code != 0
    workspace.assert_not_called()
    assert not (scaffold / ".build").exists()


@pytest.mark.parametrize("wrong_owner", [False, True])
@pytest.mark.parametrize("generated,memory,composite", [
    (False, False, False), (True, False, False), (True, True, False), (True, False, True),
])
def test_app_space_deploy_binds_sdk_owned_store(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch, wrong_owner: bool, generated: bool, memory: bool,
    composite: bool,
) -> None:
    from apx_agent import LlmAgent
    from databricks.sdk.service.apps import App, Space

    doc = yaml.safe_load((scaffold / "databricks.yml").read_text())
    app = doc["resources"]["apps"]["my-app"]
    app.update(space="app-space", config={"env": [{"name": "APX_APPS_HOST", "value": "agentbricks"}]})
    (scaffold / "databricks.yml").write_text(yaml.safe_dump(doc))
    if generated:
        from apx_agent import AgentConfig
        from apx_agent._project_gen import generate_project

        generate_project(AgentConfig(name="my-app", target="durable_agent_server",
                                    deploy={"space": "app-space"},
                                    memory={"type": "managed", "store_name": "agent-memory"} if memory else None,
                                    **({} if composite else {"session": {"type": "managed", "store_name": "remote-sessions"}})),
                         scaffold)
    if composite:
        # #1047: a keyed composite binds agent.toml's store, not the auto-derived apx-my-app-sessions.
        (scaffold / "agent.py").write_text(
            "from apx_agent import Agent, SequentialAgent\n"
            "agent = SequentialAgent([Agent(name='a', tools=[])], name='my-app', session_keys=('intake',))\n")
        (scaffold / "agent.toml").write_text(
            'schema_version = 1\n\n[agent]\nframework = "langgraph"\nserver = "agentbricks"\n'
            '\n[auth.user]\nrequired = true\nadditional_api_scopes = ["ai-gateway"]\n'
            '\n[session_store]\nname = "team-sessions"\n')
    original_bundle = (scaffold / "databricks.yml").read_text()
    calls = _install_subprocess_mock(monkeypatch)
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent",
                        lambda _: _project_agent(scaffold) if generated else LlmAgent(name="native"))
    monkeypatch.setattr("apx_agent.cli._check_readyz", lambda *a, **k: (True, {"durable": True, "runtime_store": "ok"}))
    smoke = MagicMock(side_effect=AssertionError("App Space deploys must not use the native CLI execution smoke"))
    monkeypatch.setattr("apx_agent.cli._check_native_execution", smoke)
    grant = MagicMock()
    monkeypatch.setattr("apx_agent.cli._grant_experiment_to_sp", grant)
    sdk = MagicMock()
    sdk.workspace_client.apps.get_space.return_value = Space(name="app-space", effective_user_api_scopes=["ai-gateway"])
    sdk.workspace_client.apps.get.return_value = App(
        name="my-app", space="app-space",
        service_principal_client_id="app-sp",
    )
    sdk.workspace_client.api_client.do.return_value = {
        "space": "app-space", "compute_size": "LIQUID", "service_principal_client_id": "app-sp",
    }

    def create_store(*args: Any, **kwargs: Any) -> dict[str, Any]:
        assert [c[:2] for c in calls].count(["bundle", "deploy"]) == 1
        assert ["bundle", "run"] not in [c[:2] for c in calls]
        return {
            "name": "runtime-stores/my-app",
            "owner": {"app": {"name": "my-app", "service_principal_id": "other-sp" if wrong_owner else "app-sp"}},
            "storage_backend": {"lakebase": {"branch": "projects/p/branches/b", "database_id": "runtime"}},
        }

    sdk.create_runtime_store.side_effect = create_store
    from databricks.sdk.errors import NotFound
    from databricks_agentkit._api_client import _AgentBricksApiClient

    # #910: a fresh space has no session store yet; deploy creates and grants it.
    sdk.get_session_store.side_effect = NotFound("no session store")
    probe_ws = MagicMock()
    probe_ws.apps.get_space.return_value = Space(name="app-space")

    def probe(method: str, path: str, **kw: Any) -> dict[str, Any]:
        if "session-stores" in path:
            raise NotFound("no session store")
        return {"name": path.removeprefix("/api/2.0/agents/"), "display_name": path.rsplit("/", 1)[-1]}

    probe_ws.api_client.do.side_effect = probe
    monkeypatch.setattr("apx_agent.cli._make_scaffold_workspace_client", lambda profile: probe_ws)
    constructor = MagicMock(side_effect=lambda profile=None, **kw: _AgentBricksApiClient(**kw) if kw else sdk)
    monkeypatch.setattr("databricks_agentkit._api_client._AgentBricksApiClient", constructor)
    args = ["agents", "deploy", "--target", "apps", "--profile", "selected"]
    if not generated:
        args.extend(["--var", "mlflow_experiment_id=existing"])
    result = CliRunner().invoke(main, args)
    if generated:
        from ctk import Artifact, verify
        from databricks_agentbricks.projects.agent_project import AgentProject

        verify(Artifact(str(scaffold / ".build" / "agent.toml"), must_contain="[auth.user]"))
        native = AgentProject.load(scaffold / ".build")
        if composite:
            # The staged manifest, not only the provisioned store, carries agent.toml's store.
            assert native.session_store == "team-sessions"
        assert native.user_auth.required == (memory or composite)  # the composite's agent.toml declares it
        assert native.user_auth.additional_api_scopes == (("ai-gateway",) if memory or composite else ())
    assert sum(call.args == ("selected",) for call in constructor.call_args_list) == 1
    grant.assert_not_called()
    saved = yaml.safe_load((scaffold / "databricks.yml").read_text())["resources"]["apps"]["my-app"]
    seq = [c[:2] for c in calls]
    if wrong_owner:
        assert result.exit_code != 0
        assert "does not belong" in result.output
        assert ["bundle", "run"] not in seq
        assert (scaffold / "databricks.yml").read_text() == original_bundle
    else:
        assert result.exit_code == 0, result.output
        assert seq.count(["bundle", "deploy"]) == 2
        assert seq.index(["bundle", "run"]) > max(i for i, c in enumerate(seq) if c == ["bundle", "deploy"])
        env = {e["name"]: e["value"] for e in saved["config"]["env"]}
        if generated:
            assert (scaffold / "databricks.yml").read_text() == original_bundle
            assert env["DATABRICKS_AGENTBRICKS_RUNTIME_STORE_USERNAME"] == "${var.apx_runtime_store_username}"
            run_args = next(c for c in calls if c[:2] == ["bundle", "run"])
            assert "apx_runtime_store_username=app-sp" in run_args
            assert "apx_runtime_store_lakebase_branch=projects/p/branches/b" in run_args
        else:
            assert env["DATABRICKS_AGENTBRICKS_RUNTIME_STORE_USERNAME"] == "app-sp"
            assert env["DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LAKEBASE_BRANCH"] == "projects/p/branches/b"
        assert "resources" not in saved and "user_api_scopes" not in saved
        sdk.create_runtime_store.assert_called_once_with("my-app", "app-sp", app_name="my-app", retry_transient=True)
        if generated:
            store = "team-sessions" if composite else "remote-sessions"
            sdk.create_session_store.assert_called_once_with(
                store, description="apx-agent managed sessions", retry_transient=True)
            sdk.grant_session_store_permission.assert_called_once_with(
                store, "app-sp", permission="WRITE", principal_type="SERVICE_PRINCIPAL")


def test_session_store_grant_passes_write_and_principal_type() -> None:
    """#1334: the Apps API path grants the app's service principal WRITE on the session store."""
    from apx_agent._app_space import _ensure_session_store

    class FakeClient:
        """Mirrors _AgentBricksApiClient: (name, principal_client_id, permission, *, principal_type)."""

        def __init__(self) -> None:
            self.grants: list[tuple[str, str, str, str]] = []

        def get_session_store(self, name: str) -> dict[str, str]:
            return {"name": name}

        def grant_session_store_permission(
            self, name: str, principal_client_id: str, permission: str, *, principal_type: str
        ) -> dict[str, str]:
            self.grants.append((name, principal_client_id, permission, principal_type))
            return {}

    client = FakeClient()
    _ensure_session_store(client, "proof-sessions", "app-sp")
    assert client.grants == [("proof-sessions", "app-sp", "WRITE", "SERVICE_PRINCIPAL")]


@pytest.mark.parametrize("principal", [None, ""])
def test_store_grant_helpers_refuse_missing_principal(principal: str | None) -> None:
    """#1625: the shared missing-principal check raises before any store call."""
    from apx_agent._app_space import _ensure_session_store, _grant_memory_store

    class RecordingClient:
        """Records every attribute call so the test can assert none happened."""

        def __init__(self) -> None:
            self.calls: list[str] = []

        def __getattr__(self, attr: str) -> Callable[..., None]:
            def record(*args: str, **kwargs: str) -> None:
                self.calls.append(attr)

            return record

    client = RecordingClient()
    with pytest.raises(
        click.ClickException,
        match="Cannot grant session store 'proof-sessions': the app has no service principal.",
    ):
        _ensure_session_store(client, "proof-sessions", principal)
    assert client.calls == []

    workspace_client = RecordingClient()
    with pytest.raises(
        click.ClickException,
        match="Cannot grant memory store 'proof-memories': the app has no service principal.",
    ):
        _grant_memory_store(workspace_client, "proof-memories", principal)
    assert workspace_client.calls == []


def test_app_space_source_rejects_local_store_override(tmp_path: Path) -> None:
    from apx_agent._app_space import validate_space_source

    (tmp_path / "app.yaml").write_text("env:\n  - name: DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL\n    value: 'true'\n")
    with pytest.raises(click.ClickException, match="local/legacy"):
        validate_space_source(tmp_path, {"source_code_path": "."})


@pytest.mark.parametrize("problem", ["profile", "scopes", "migration", "scaling", "overrides"])
def test_app_space_rejects_unsafe_configuration(monkeypatch: pytest.MonkeyPatch, problem: str) -> None:
    from apx_agent._app_space import validate_space_deployment
    from databricks.sdk.service.apps import App, Space

    app: dict[str, Any] = {"space": "shared", "config": {"env": [{"name": "APX_APPS_HOST", "value": "agentbricks"}]}}
    doc: dict[str, Any] = {"resources": {"apps": {"agent": app}}}
    sdk = MagicMock()
    sdk.workspace_client.apps.get_space.return_value = Space(name="shared", effective_user_api_scopes=[] if problem == "scopes" else ["ai-gateway"])
    sdk.workspace_client.apps.get.return_value = App(name="agent", space="other" if problem == "migration" else "shared")
    monkeypatch.setattr("databricks_agentkit._api_client._AgentBricksApiClient", lambda _: sdk)
    if problem == "scaling":
        app["compute_min_instances"] = 1
    if problem == "overrides":
        doc["targets"] = {"dev": {"resources": {"apps": {"agent": {"config": {"env": []}}}}}}
    with pytest.raises(click.ClickException):
        validate_space_deployment(
            doc, bundle_key="agent", app_name="agent", profile=None if problem == "profile" else "selected",
            plan=AuthorizationPlan((), (), (), ("ai-gateway",), ()), family_permissions=AppFamilyPermissions(),
        )
    sdk.create_runtime_store.assert_not_called()
    sdk.workspace_client.apps.update.assert_not_called()


def test_target_apps_triggers_bundle_deploy(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Happy path: --target apps runs validate → deploy → run → apps get."""
    reconcile = MagicMock(side_effect=AssertionError("Chat must not provision serving endpoints"))
    monkeypatch.setattr("apx_agent._external_model.reconcile_external_model_endpoint", reconcile)
    calls = _install_subprocess_mock(monkeypatch)
    runner = CliRunner()
    result = runner.invoke(main, [
        "agents", "deploy", "--target", "apps", "--bundle-target", "dev",
    ])
    assert result.exit_code == 0, result.output
    seq = [c[:2] for c in calls]
    assert ["bundle", "validate"] in seq
    assert ["bundle", "deploy"] in seq
    assert ["bundle", "run"] in seq
    assert ["apps", "get"] in seq
    # default (non-JSON) mode prints the URL on stdout
    assert "databricksapps.com" in result.output
    reconcile.assert_not_called()


def test_preflight_fails_without_databricks_yml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No databricks.yml in cwd → friendly error + exit 1."""
    # Only write pyproject + agent_server; omit databricks.yml.
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "test-app"\n')
    server = tmp_path / "agent_server"
    server.mkdir()
    (server / "__init__.py").write_text("")
    (server / "agent.py").write_text(_AGENT_PY)
    monkeypatch.chdir(tmp_path)

    _install_subprocess_mock(monkeypatch)
    runner = CliRunner()
    result = runner.invoke(main, ["agents", "deploy", "--target", "apps"])
    assert result.exit_code != 0
    assert "databricks.yml" in result.output


def test_validate_failure_surfaces_friendly_error(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-zero `bundle validate` exit raises ClickException + tail."""
    _install_subprocess_mock(monkeypatch, validate_rc=2)
    runner = CliRunner()
    result = runner.invoke(main, ["agents", "deploy", "--target", "apps"])
    assert result.exit_code != 0
    assert "bundle validate" in result.output


def test_no_run_skips_bundle_run(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--no-run elides the `databricks bundle run` subprocess AND the
    readiness poll — the app was never started, so `apps get` would just
    burn the 300s timeout (issue #413)."""
    calls = _install_subprocess_mock(monkeypatch)
    runner = CliRunner()
    result = runner.invoke(main, ["agents", "deploy", "--target", "apps", "--no-run"])
    assert result.exit_code == 0, result.output
    seq = [c[:2] for c in calls]
    assert ["bundle", "run"] not in seq
    assert ["apps", "get"] not in seq
    # validate and deploy still happened
    assert ["bundle", "validate"] in seq
    assert ["bundle", "deploy"] in seq
    # ...and the deploy says how to start the app.
    assert "app not started (--no-run)" in result.output
    assert "databricks bundle run" in result.output


@pytest.mark.parametrize("legacy_flag", [False, True])
def test_apps_deploy_reconciles_resources_without_legacy_flag(
    scaffold: Path,
    monkeypatch: pytest.MonkeyPatch,
    legacy_flag: bool,
) -> None:
    """Every Apps deploy reconciles the plan; the legacy flag is a no-op."""
    (scaffold / "agent.py").write_text(textwrap.dedent("""\
        from apx_agent import Dependencies, ResourceSpec

        class _StubAgent:
            def __init__(self):
                self._tool_fns = [_make_tool()]
                self._sub_agent_urls = []

        def _make_tool():
            def t(ws: Dependencies.Client): return "ok"
            t._apx_resources = [
                ResourceSpec("serving_endpoint", "claude-3-5"),
                ResourceSpec("sql_warehouse", "abc123"),
            ]
            return t

        agent = _StubAgent()
        """))
    sys.modules.pop("agent", None)
    # Make the agent look like an LlmAgent so the resource walker finds tools.
    monkeypatch.setattr(
        "apx_agent._resources._iter_tool_fns",
        lambda agent: iter(agent._tool_fns),
    )
    monkeypatch.setattr(
        "apx_agent._resources._iter_sub_agents",
        lambda agent: iter([]),
    )
    _install_subprocess_mock(monkeypatch)
    runner = CliRunner()
    args = ["agents", "deploy", "--target", "apps"]
    if legacy_flag:
        args.append("--auto-update-yml")
    result = runner.invoke(main, args)
    assert result.exit_code == 0, result.output
    doc = yaml.safe_load((scaffold / "databricks.yml").read_text())
    resources = doc["resources"]["apps"]["my-app"]["resources"]
    # Each entry is a resource-level ``name`` handle plus one typed block.
    names = [r["name"] for r in resources]
    assert any("claude-3-5" in n for n in names)
    assert any("abc123" in n for n in names)
    # Identifiers should match what we asked for.
    endpoint_block = next(r for r in resources if "serving_endpoint" in r)
    assert endpoint_block["serving_endpoint"]["name"] == "claude-3-5"
    warehouse_block = next(r for r in resources if "sql_warehouse" in r)
    assert warehouse_block["sql_warehouse"]["id"] == "abc123"
    assert "# Apps authorization summary" in result.output
    if legacy_flag:
        assert "already automatic" in result.output


def test_apps_deploy_preserves_matching_custom_resource_handle(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exact existing identity is preserved without adding a duplicate."""
    doc = yaml.safe_load((scaffold / "databricks.yml").read_text())
    doc["resources"]["apps"]["my-app"]["resources"] = [
        {
            "serving_endpoint": {
                "name": "custom-claude-handle",
                "endpoint_name": "claude-3-5",
                "permission": "CAN_QUERY",
            },
        },
    ]
    (scaffold / "databricks.yml").write_text(
        yaml.safe_dump(doc, default_flow_style=False, sort_keys=False),
    )

    (scaffold / "agent.py").write_text(textwrap.dedent("""\
        from apx_agent import Dependencies, ResourceSpec

        class _StubAgent:
            def __init__(self):
                self._tool_fns = [_make_tool()]
                self._sub_agent_urls = []

        def _make_tool():
            def t(ws: Dependencies.Client): return "ok"
            t._apx_resources = [
                ResourceSpec("serving_endpoint", "claude-3-5"),
            ]
            return t

        agent = _StubAgent()
        """))
    sys.modules.pop("agent", None)
    monkeypatch.setattr(
        "apx_agent._resources._iter_tool_fns",
        lambda agent: iter(agent._tool_fns),
    )
    monkeypatch.setattr(
        "apx_agent._resources._iter_sub_agents",
        lambda agent: iter([]),
    )
    _install_subprocess_mock(monkeypatch)
    runner = CliRunner()
    result = runner.invoke(main, ["agents", "deploy", "--target", "apps"])
    assert result.exit_code == 0, result.output

    updated = yaml.safe_load((scaffold / "databricks.yml").read_text())
    resources = updated["resources"]["apps"]["my-app"]["resources"]
    matching = [
        resource
        for resource in resources
        if resource.get("serving_endpoint", {}).get("endpoint_name")
        == "claude-3-5"
    ]
    assert len(matching) == 1
    assert matching[0]["serving_endpoint"]["name"] == "custom-claude-handle"


def test_apps_deploy_unknown_generated_scope_fails_before_bundle_deploy(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local scope validation runs before any workspace Apps listing."""
    (scaffold / "agent.py").write_text(textwrap.dedent("""\
        from apx_agent import Agent

        def invalid_scope(): return "ok"
        invalid_scope._apx_user_api_scopes = ["unknown.generated-scope"]

        agent = Agent(
            tools=[invalid_scope],
            sub_agents=["https://peer.cloud.databricksapps.com"],
        )
        """))
    sys.modules.pop("agent", None)
    workspace_clients: list[str] = []

    class UnexpectedWorkspaceClient:
        def __init__(self, *, profile: str) -> None:
            workspace_clients.append(profile)
            raise AssertionError("workspace Apps listing must not start")

    monkeypatch.setattr("databricks.sdk.WorkspaceClient", UnexpectedWorkspaceClient)
    calls = _install_subprocess_mock(monkeypatch)

    result = CliRunner().invoke(
        main,
        ["agents", "deploy", "--target", "apps", "--profile", "test"],
    )

    assert result.exit_code != 0
    assert "unknown generated user API scope" in result.output
    assert workspace_clients == []
    assert not any(call[:2] == ["bundle", "deploy"] for call in calls)


def test_apps_deploy_unresolved_a2a_fails_before_bundle_deploy(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A peer App cannot be resolved from an ambient workspace profile."""
    (scaffold / "agent.py").write_text(textwrap.dedent("""\
        from apx_agent import Agent

        agent = Agent(
            tools=[],
            sub_agents=["https://peer.cloud.databricksapps.com"],
        )
        """))
    sys.modules.pop("agent", None)
    calls = _install_subprocess_mock(monkeypatch)

    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps"])

    assert result.exit_code != 0
    assert "requires an explicit --profile" in result.output
    assert not any(call[:2] == ["bundle", "deploy"] for call in calls)


def test_apps_deploy_reconciles_named_binding_as_can_use_app_resource(
    scaffold: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A finalized full-card binding reaches the native App resource plan."""
    peer_url = "https://pricing.cloud.databricksapps.com"
    monkeypatch.setenv(
        "PRICING_APP_URL",
        f"{peer_url}/.well-known/agent.json",
    )
    (scaffold / "agent.py").write_text(
        textwrap.dedent("""\
            from apx_agent import Agent, SequentialAgent

            agent = SequentialAgent(
                [
                    Agent(name="review"),
                    Agent(
                        name="pricing",
                        sub_agents=["https://pricing.cloud.databricksapps.com/"],
                    ),
                ],
                name="root",
                model="model",
                target="responses_agent",
                bindings={"pricing": "$PRICING_APP_URL"},
            )
            """)
    )
    (scaffold / "pyproject.toml").write_text(
        textwrap.dedent("""\
            [project]
            name = "test-app"

            [tool.apx.deploy]
            name = "root"
            """)
    )
    sys.modules.pop("agent", None)
    workspace_profiles: list[str] = []

    class FakeWorkspaceClient:
        def __init__(self, *, profile: str) -> None:
            workspace_profiles.append(profile)
            self.apps = SimpleNamespace(
                list=lambda: iter(
                    [
                        SimpleNamespace(
                            id="pricing-app-id",
                            name="pricing-service",
                            url=peer_url,
                        ),
                    ]
                )
            )

    monkeypatch.setattr("databricks.sdk.WorkspaceClient", FakeWorkspaceClient)
    monkeypatch.setattr(
        "apx_agent.cli._bake_deploy_function_signatures",
        lambda *_args, **_kwargs: False,
    )
    calls = _install_subprocess_mock(monkeypatch)

    result = CliRunner().invoke(
        main,
        [
            "agents",
            "deploy",
            "--target",
            "apps",
            "--profile",
            "test",
            "--no-run",
            "--no-auto-build-wheel",
            "--no-auto-experiment",
            "--no-register-uc",
        ],
    )

    assert result.exit_code == 0, result.output
    updated = yaml.safe_load((scaffold / "databricks.yml").read_text())
    resources = updated["resources"]["apps"]["my-app"]["resources"]
    assert [entry["app"] for entry in resources if "app" in entry] == [
        {"name": "pricing-service", "permission": "CAN_USE"},
    ]
    assert workspace_profiles == ["test"]
    assert any(call[:2] == ["bundle", "deploy"] for call in calls)


def test_apps_deploy_group_conflict_fails_before_bundle_deploy(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Generated family policy never replaces an explicit group permission."""
    (scaffold / "pyproject.toml").write_text(textwrap.dedent("""\
        [project]
        name = "test-app"

        [tool.apx.apps.permissions]
        can_use_groups = ["operators"]
        """))
    doc = yaml.safe_load((scaffold / "databricks.yml").read_text())
    doc["resources"]["apps"]["my-app"]["permissions"] = [
        {"group_name": "operators", "level": "CAN_MANAGE"},
    ]
    original = yaml.safe_dump(doc, default_flow_style=False, sort_keys=False)
    (scaffold / "databricks.yml").write_text(original)
    bake_calls: list[Path] = []
    monkeypatch.setattr(
        "apx_agent.cli._bake_deploy_function_signatures",
        lambda cwd, **_kwargs: bake_calls.append(cwd) or False,
    )
    calls = _install_subprocess_mock(monkeypatch)

    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps"])

    assert result.exit_code != 0
    assert "conflicts with existing level" in result.output
    assert bake_calls == []
    assert not any(call[:2] == ["bundle", "deploy"] for call in calls)
    assert (scaffold / "databricks.yml").read_text() == original


@pytest.mark.parametrize(
    ("conflict", "match"),
    [
        ("permission", "effective authorization mismatch"),
        ("handle", "already identifies a different resource"),
    ],
)
def test_apps_deploy_resource_conflict_fails_before_bundle_deploy(
    scaffold: Path,
    monkeypatch: pytest.MonkeyPatch,
    conflict: str,
    match: str,
) -> None:
    """Normal deploy validates existing bundle conflicts before baking.

    The chat model is not a serving resource. Conflict detection still applies
    to a tool or sub-agent serving endpoint the plan actually grants.
    """
    from apx_agent._resources import resources_to_databricks_yml

    (scaffold / "agent.py").write_text(textwrap.dedent("""\
        from apx_agent import Dependencies, ResourceSpec

        class _StubAgent:
            def __init__(self):
                self._tool_fns = [_make_tool()]
                self._sub_agent_urls = []

        def _make_tool():
            def t(ws: Dependencies.Client): return "ok"
            t._apx_resources = [
                ResourceSpec("serving_endpoint", "tool-endpoint"),
            ]
            return t

        agent = _StubAgent()
        """))
    sys.modules.pop("agent", None)
    monkeypatch.setattr(
        "apx_agent._resources._iter_tool_fns",
        lambda agent: iter(agent._tool_fns),
    )
    monkeypatch.setattr(
        "apx_agent._resources._iter_sub_agents",
        lambda agent: iter([]),
    )

    [generated] = resources_to_databricks_yml([
        ResourceSpec("serving_endpoint", "tool-endpoint"),
    ])
    body = generated["serving_endpoint"]
    if conflict == "permission":
        body["permission"] = "CAN_MANAGE"
    else:
        body["name"] = "operator-owned-endpoint"

    doc = yaml.safe_load((scaffold / "databricks.yml").read_text())
    doc["resources"]["apps"]["my-app"]["resources"] = [generated]
    original = yaml.safe_dump(doc, default_flow_style=False, sort_keys=False)
    (scaffold / "databricks.yml").write_text(original)
    bake_calls: list[Path] = []
    monkeypatch.setattr(
        "apx_agent.cli._bake_deploy_function_signatures",
        lambda cwd, **_kwargs: bake_calls.append(cwd) or False,
    )
    calls = _install_subprocess_mock(monkeypatch)

    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps"])

    assert result.exit_code != 0
    assert match in result.output
    assert bake_calls == []
    assert not any(call[:2] == ["bundle", "deploy"] for call in calls)
    assert (scaffold / "databricks.yml").read_text() == original


@pytest.mark.parametrize(
    ("duplicate", "match"),
    [
        ("id", "duplicate immutable App id"),
        ("name", "duplicate workspace App name"),
    ],
)
def test_apps_deploy_non_bijective_a2a_fails_before_bundle_deploy(
    scaffold: Path,
    monkeypatch: pytest.MonkeyPatch,
    duplicate: str,
    match: str,
) -> None:
    """Distinct declared URLs must resolve to distinct immutable Apps."""
    (scaffold / "agent.py").write_text(textwrap.dedent("""\
        from apx_agent import Agent

        agent = Agent(
            tools=[],
            sub_agents=[
                "https://peer-one.cloud.databricksapps.com",
                "https://peer-two.cloud.databricksapps.com",
            ],
        )
        """))
    sys.modules.pop("agent", None)
    apps = [
        SimpleNamespace(
            id="shared-id" if duplicate == "id" else "app-id-one",
            name="shared-name" if duplicate == "name" else "peer-one",
            url="https://peer-one.cloud.databricksapps.com",
        ),
        SimpleNamespace(
            id="shared-id" if duplicate == "id" else "app-id-two",
            name="shared-name" if duplicate == "name" else "peer-two",
            url="https://peer-two.cloud.databricksapps.com",
        ),
    ]

    class FakeWorkspaceClient:
        def __init__(self, *, profile: str) -> None:
            assert profile == "test"
            self.apps = SimpleNamespace(list=lambda: iter(apps))

    monkeypatch.setattr("databricks.sdk.WorkspaceClient", FakeWorkspaceClient)
    bake_calls: list[Path] = []
    monkeypatch.setattr(
        "apx_agent.cli._bake_deploy_function_signatures",
        lambda cwd, **_kwargs: bake_calls.append(cwd) or False,
    )
    calls = _install_subprocess_mock(monkeypatch)
    bundle_path = scaffold / "databricks.yml"
    original_bundle = bundle_path.read_bytes()

    result = CliRunner().invoke(
        main,
        ["agents", "deploy", "--target", "apps", "--profile", "test"],
    )

    assert result.exit_code != 0
    assert match in result.output
    assert bake_calls == []
    assert not any(call[:2] == ["bundle", "deploy"] for call in calls)
    assert bundle_path.read_bytes() == original_bundle


def test_apps_deploy_invalid_authorization_precedes_signature_bake(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A UC bake candidate remains byte-identical when auth is invalid."""
    (scaffold / "agent.py").write_text(textwrap.dedent("""\
        from apx_agent import Agent, uc_function_tool

        def invalid_scope(): return "ok"
        invalid_scope._apx_user_api_scopes = ["unknown.generated-scope"]

        agent = Agent(
            tools=[uc_function_tool("main.sales.score"), invalid_scope],
        )
        """))
    sys.modules.pop("agent", None)
    apx_dir = scaffold / ".apx"
    apx_dir.mkdir()
    schema_path = apx_dir / "schema.json"
    original_schema = json.dumps({
        "catalog": "main",
        "schema": "sales",
        "tables": {"orders": ["id(int)"]},
        "functions": {},
    }).encode()
    schema_path.write_bytes(original_schema)
    workspace_calls: list[str | None] = []

    def unexpected_workspace(profile: str | None) -> Any:
        workspace_calls.append(profile)
        raise AssertionError("signature bake must not create a workspace client")

    monkeypatch.setattr(
        "apx_agent.cli._make_ws_for_scaffold",
        unexpected_workspace,
    )
    bake_calls: list[Path] = []
    monkeypatch.setattr(
        "apx_agent.cli._bake_deploy_function_signatures",
        lambda cwd, **_kwargs: bake_calls.append(cwd) or False,
    )
    calls = _install_subprocess_mock(monkeypatch)
    bundle_path = scaffold / "databricks.yml"
    original_bundle = bundle_path.read_bytes()

    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps"])

    assert result.exit_code != 0
    assert "unknown generated user API scope" in result.output
    assert bake_calls == []
    assert workspace_calls == []
    assert schema_path.read_bytes() == original_schema
    assert bundle_path.read_bytes() == original_bundle
    assert not any(call[:2] == ["bundle", "deploy"] for call in calls)


def test_polling_stops_on_active_running(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Polling exits as soon as compute=ACTIVE AND app=RUNNING."""
    calls = _install_subprocess_mock(
        monkeypatch,
        get_states=[
            ("STARTING", "DEPLOYING"),
            ("STARTING", "DEPLOYING"),
            ("ACTIVE", "RUNNING"),
        ],
    )
    runner = CliRunner()
    # No --no-run: it now skips the poll entirely (issue #413); bundle run is
    # mocked to rc 0 so the poll is still what this test exercises.
    result = runner.invoke(main, ["agents", "deploy", "--target", "apps"])
    assert result.exit_code == 0, result.output
    # Three apps get calls, then stop.
    get_calls = [c for c in calls if c[:2] == ["apps", "get"]]
    assert len(get_calls) == 3


def test_polling_times_out(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the app never reaches ACTIVE/RUNNING, polling raises after 300s."""
    # Always-pending state — never resolves to ACTIVE/RUNNING.
    _install_subprocess_mock(
        monkeypatch,
        get_payload=json.dumps({
            "url": "https://my-app.example.databricksapps.com",
            "compute_status": {"state": "STARTING"},
            "app_status": {"state": "DEPLOYING"},
        }),
    )
    # Compress the timeout by patching the deadline math: replace time.time
    # so that the second call is already past the deadline.
    import itertools
    counter = itertools.count(start=0, step=1000)
    monkeypatch.setattr("apx_agent.cli.time.time", lambda: next(counter))

    runner = CliRunner()
    # No --no-run: it now skips the poll entirely (issue #413).
    result = runner.invoke(main, ["agents", "deploy", "--target", "apps"])
    assert result.exit_code != 0
    assert "Timed out" in result.output


def test_json_output_shape(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--json-output emits a single JSON blob on stdout with expected keys."""
    _install_subprocess_mock(monkeypatch)
    runner = CliRunner()
    result = runner.invoke(main, [
        "agents", "deploy", "--target", "apps", "--bundle-target", "prod",
        "--json-output",
    ])
    assert result.exit_code == 0, result.output
    # The stdout will only contain the JSON line — progress went to stderr.
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["app_name"] == "my-app"
    assert payload["bundle_target"] == "prod"
    assert "deploy_seconds" in payload
    assert "run_seconds" in payload
    assert "app_url" in payload


def test_json_output_enriched_with_uc_version_provenance_readyz(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The success JSON records what shipped (issue #417): uc_name, registered
    version, git/lock provenance threaded from the manifest tags, and the
    readyz checks — and stdout is EXACTLY one JSON object."""
    import hashlib

    (scaffold / "pyproject.toml").write_text(_PYPROJECT_WITH_AGENT)

    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)
    (scaffold / "uv.lock").write_text("version = 1\n")

    def _fake_registrar(agent, *, uc_name, model, app_name, bundle_target,
                        agent_name=None, extra_version_tags=None, experiment_id=None, profile=None):
        from apx_agent._apps_registry import AppsManifestResult
        return AppsManifestResult(uc_name=uc_name, version="3", app_name=app_name)

    monkeypatch.setattr("apx_agent._apps_registry.register_apps_manifest", _fake_registrar)
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", _declared_agent)
    monkeypatch.setattr("apx_agent.cli._git_head_sha", lambda cwd: "a" * 40)
    monkeypatch.setattr("apx_agent.cli._git_is_dirty", lambda cwd: False)
    _install_subprocess_mock(monkeypatch)

    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps",
        "--uc-name", "main.agents.my_app", "--json-output",
    ])
    assert result.exit_code == 0, result.output
    # stdout carries exactly one JSON object — progress went to stderr.
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["uc_name"] == "main.agents.my_app"
    assert payload["version"] == "3"
    assert payload["git_sha"] == "a" * 40
    assert payload["git_dirty"] is False
    assert payload["lock_sha256"] == hashlib.sha256(
        (scaffold / "uv.lock").read_bytes()
    ).hexdigest()
    assert payload["readyz"] == {}  # the stubbed gate returned (True, {})


def test_json_output_no_run_has_null_readyz(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--no-run never probes /readyz, so the JSON reports readyz: null (not a
    fake pass), and registration was skipped so version is null too."""
    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps", "--no-run", "--json-output",
    ])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["readyz"] is None
    assert payload["version"] is None  # no UC name configured → not registered


def test_readyz_gate_fails_deploy_when_degraded(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A degraded /readyz fails the deploy loudly (gate ON by default)."""
    _install_subprocess_mock(monkeypatch)
    # Override the default "ready" stub with a degraded result.
    monkeypatch.setattr(
        "apx_agent.cli._check_readyz",
        lambda app_url, *, profile, **_kw: (False, {"llm": "fail"}),
    )
    runner = CliRunner()
    result = runner.invoke(main, ["agents", "deploy", "--target", "apps"])
    assert result.exit_code != 0
    assert "readyz gate failed" in result.output
    assert "--no-readyz-gate" in result.output


def test_no_readyz_gate_skips_check(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--no-readyz-gate skips the /readyz call entirely."""
    _install_subprocess_mock(monkeypatch)
    called = {"n": 0}

    def _boom(app_url, *, profile, **_kw):
        called["n"] += 1
        return (False, {"llm": "fail"})

    monkeypatch.setattr("apx_agent.cli._check_readyz", _boom)
    runner = CliRunner()
    result = runner.invoke(
        main, ["agents", "deploy", "--target", "apps", "--no-readyz-gate"]
    )
    assert result.exit_code == 0, result.output
    assert called["n"] == 0


def test_missing_responses_agent_module_surfaces_friendly_error(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If mlflow.genai isn't installed, --target apps fails with a clear msg.

    Simulates the ImportError by intercepting the import of
    ``mlflow.genai.agent_server``, which is the actual runtime dep that
    ``_validate_responses_agent_compiler`` probes.
    """
    import builtins

    real_import = builtins.__import__

    def fake_import(name: str, globals=None, locals=None, fromlist=(), level=0):  # type: ignore[no-untyped-def]
        if name == "mlflow.genai.agent_server" or (
            name == "mlflow.genai" and "agent_server" in (fromlist or ())
        ):
            raise ImportError("No module named 'mlflow.genai.agent_server'")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    monkeypatch.delitem(sys.modules, "mlflow.genai.agent_server", raising=False)

    _install_subprocess_mock(monkeypatch)
    runner = CliRunner()
    result = runner.invoke(main, ["agents", "deploy", "--target", "apps"])
    assert result.exit_code != 0
    assert "apx-agent[eval]" in result.output


def test_terminal_error_state_fails_fast(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """compute=ERROR or app=CRASHED short-circuits the poll loop."""
    _install_subprocess_mock(
        monkeypatch,
        get_states=[
            ("STARTING", "DEPLOYING"),
            ("ERROR", "UNAVAILABLE"),
        ],
    )
    runner = CliRunner()
    # No --no-run: it now skips the poll entirely (issue #413).
    result = runner.invoke(main, ["agents", "deploy", "--target", "apps"])
    assert result.exit_code != 0
    assert "terminal failure" in result.output.lower() or "ERROR" in result.output


def test_app_name_resolved_from_databricks_yml(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When bundle key == app name, both subprocess calls use that string."""
    # Rewrite the yml with a different app name (and matching inner name).
    doc = yaml.safe_load((scaffold / "databricks.yml").read_text())
    apps_block = doc["resources"]["apps"]
    apps_block["renamed-app"] = apps_block.pop("my-app")
    apps_block["renamed-app"]["name"] = "renamed-app"
    (scaffold / "databricks.yml").write_text(
        yaml.safe_dump(doc, default_flow_style=False, sort_keys=False),
    )

    calls = _install_subprocess_mock(monkeypatch)
    runner = CliRunner()
    result = runner.invoke(main, ["agents", "deploy", "--target", "apps"])
    assert result.exit_code == 0, result.output
    run_calls = [c for c in calls if c[:2] == ["bundle", "run"]]
    assert run_calls, "expected at least one bundle run call"
    assert "renamed-app" in run_calls[0]
    get_calls = [c for c in calls if c[:2] == ["apps", "get"]]
    assert "renamed-app" in get_calls[0]


def test_bundle_key_and_app_name_can_differ(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the DAB key ≠ inner ``name:``, route each to the right subprocess.

    ``bundle run`` consumes the bundle key. ``apps get`` consumes the
    workspace app name. Mishandling this breaks deploys for the standard
    DAB convention (e.g. ``foo-app:`` keyed, ``name: foo``).
    """
    doc = yaml.safe_load((scaffold / "databricks.yml").read_text())
    apps_block = doc["resources"]["apps"]
    block = apps_block.pop("my-app")
    block["name"] = "entity-resolution-agent"
    apps_block["entity-resolution-agent-app"] = block
    (scaffold / "databricks.yml").write_text(
        yaml.safe_dump(doc, default_flow_style=False, sort_keys=False),
    )

    experiment_bundle_names = []
    monkeypatch.setattr(
        "apx_agent.cli._ensure_experiment_id",
        lambda *, profile, bundle_name, bundle_target, env_value, **_kw: (
            experiment_bundle_names.append(bundle_name) or "123"
        ),
    )
    calls = _install_subprocess_mock(monkeypatch)
    runner = CliRunner()
    result = runner.invoke(main, ["agents", "deploy", "--target", "apps"])
    assert result.exit_code == 0, result.output
    assert experiment_bundle_names == ["test-app"]

    run_calls = [c for c in calls if c[:2] == ["bundle", "run"]]
    assert run_calls
    # bundle run consumes the bundle KEY
    assert "entity-resolution-agent-app" in run_calls[0]
    assert "entity-resolution-agent" not in run_calls[0] or \
        run_calls[0].index("entity-resolution-agent-app") < \
        (run_calls[0].index("entity-resolution-agent")
         if "entity-resolution-agent" in run_calls[0] else 999)

    get_calls = [c for c in calls if c[:2] == ["apps", "get"]]
    assert get_calls
    # apps get consumes the workspace app NAME — NOT the bundle key
    assert "entity-resolution-agent" in get_calls[0]
    assert "entity-resolution-agent-app" not in get_calls[0]


def test_grant_trace_uc_tables_to_app_sp(monkeypatch: pytest.MonkeyPatch) -> None:
    import apx_agent.cli as cli

    calls: list[list[str]] = []

    def fake(args: list[str], profile: str | None = None) -> _FakeProc:
        calls.append(args)
        if args[:2] == ["experiments", "get-experiment"]:
            return _FakeProc(
                stdout=json.dumps({
                    "experiment": {
                        "tags": [
                            {
                                "key": "mlflow.experiment.databricksTraceDestinationPath",
                                "value": "main.obs.apx_demo",
                            }
                        ]
                    }
                })
            )
        return _FakeProc(stdout="[]")

    monkeypatch.setenv("MLFLOW_TRACING_SQL_WAREHOUSE_ID", "wh123")
    monkeypatch.setattr(cli, "_run_databricks_cmd", fake)

    assert cli._grant_trace_uc_tables_to_sp("exp1", "sp-123", profile="fevm")
    sql = "\n".join(c[-1] for c in calls if c[:3] == ["experimental", "aitools", "tools"])
    assert "GRANT USE CATALOG ON CATALOG `main` TO `sp-123`" in sql
    assert "GRANT USE SCHEMA ON SCHEMA `main`.`obs` TO `sp-123`" in sql
    assert "GRANT SELECT, MODIFY ON TABLE `main`.`obs`.`apx_demo_otel_spans` TO `sp-123`" in sql
    assert "GRANT SELECT ON TABLE `main`.`obs`.`apx_demo_trace_metadata` TO `sp-123`" in sql
    assert "GRANT SELECT ON TABLE `main`.`obs`.`apx_demo_trace_unified` TO `sp-123`" in sql
    assert "GRANT SELECT ON TABLE `main`.`obs`.`apx_agent_timeline` TO `sp-123`" in sql
    assert "GRANT SELECT, MODIFY ON TABLE `main`.`obs`.`apx_agent_events` TO `sp-123`" in sql


def test_ensure_experiment_id_binds_uc_trace_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import apx_agent.bootstrap as bootstrap
    import apx_agent.cli as cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "stale-profile")
    seen: dict[str, Any] = {}

    def _fake_run(args: list[str], **_kw: Any) -> _FakeProc:
        if args[:2] == ["databricks", "current-user"]:
            return _FakeProc(
                stdout=json.dumps({
                    "emails": [{"primary": True, "value": "user@databricks.com"}],
                }),
            )
        raise AssertionError(f"unexpected subprocess call: {args}")

    def _fake_ensure_experiment(
        experiment_path: str,
        tracking_uri: str,
        *,
        catalog_name: str | None = None,
        schema_name: str | None = None,
        table_prefix: str | None = None,
    ) -> str:
        seen.update(
            env_profile=os.environ.get("DATABRICKS_CONFIG_PROFILE"),
            experiment_path=experiment_path,
            tracking_uri=tracking_uri,
            catalog_name=catalog_name,
            schema_name=schema_name,
            table_prefix=table_prefix,
        )
        return "exp-uc"

    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr(bootstrap, "_ensure_experiment", _fake_ensure_experiment)

    assert cli._ensure_experiment_id(
        profile="fevm",
        bundle_name="test-app",
        bundle_target="prod",
        env_value=None,
        catalog_name="main",
        schema_name="obs",
        table_prefix="apx_test_app",
    ) == "exp-uc"
    assert seen == {
        "env_profile": "fevm",
        "experiment_path": "/Users/user@databricks.com/test-app-prod",
        "tracking_uri": "databricks",
        "catalog_name": "main",
        "schema_name": "obs",
        "table_prefix": "apx_test_app",
    }
    assert os.environ["DATABRICKS_CONFIG_PROFILE"] == "stale-profile"


def test_json_output_on_error_path(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--json-output emits {ok: false, error: ...} on failure too."""
    _install_subprocess_mock(monkeypatch, validate_rc=2)
    runner = CliRunner()
    result = runner.invoke(main, [
        "agents", "deploy", "--target", "apps", "--json-output",
    ])
    assert result.exit_code != 0
    # The last line of stdout should be the JSON envelope.
    last = result.output.strip().splitlines()[-1]
    payload = json.loads(last)
    assert payload["ok"] is False
    assert "error" in payload


def test_json_output_on_validate_failure_includes_app_name(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Issue #526: reusing _json_cli_errors (extended with an `extra` param)
    # must not drop the app_name context the hand-rolled version carried.
    _install_subprocess_mock(monkeypatch, validate_rc=2)
    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps", "--json-output",
    ])
    assert result.exit_code != 0
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["app_name"] == "my-app"


def test_json_output_on_deploy_failure_includes_app_name(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_subprocess_mock(monkeypatch, deploy_rc=3)
    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps", "--json-output",
    ])
    assert result.exit_code != 0
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["app_name"] == "my-app"


def test_profile_is_passed_through(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--profile X reaches _run_databricks_cmd on every subprocess call."""
    seen_profiles: list[str | None] = []

    def fake(args: list[str], profile: str | None = None) -> _FakeProc:
        seen_profiles.append(profile)
        if args[:2] == ["apps", "get"]:
            return _FakeProc(0, stdout=_ready_payload(), stderr="")
        return _FakeProc(0, stdout="ok\n", stderr="")

    monkeypatch.setattr("apx_agent.cli._run_databricks_cmd", fake)
    # Simulate the Databricks CLI being installed (CI has no `databricks`
    # binary); the presence preflight is covered by test_deploy_blocks_when_cli_missing.
    monkeypatch.setattr("apx_agent.cli._preflight_databricks_cli", lambda: None)
    monkeypatch.setattr(
        "apx_agent.cli._run_bundle_artifacts",
        lambda cwd: (Path(cwd) / ".build").mkdir(exist_ok=True),
    )
    # Stub the readyz gate (default ON) so this test stays focused on profile
    # threading through the bundle/apps subprocess calls.
    monkeypatch.setattr(
        "apx_agent.cli._check_readyz",
        lambda app_url, *, profile, **_kw: (True, {}),
    )
    runner = CliRunner()
    result = runner.invoke(main, [
        "agents", "deploy", "--target", "apps", "--profile", "demo-profile",
    ])
    assert result.exit_code == 0, result.output
    assert all(p == "demo-profile" for p in seen_profiles), seen_profiles


# ---------------------------------------------------------------------------
# Databricks CLI preflight (Task 9)
# ---------------------------------------------------------------------------


def test_deploy_blocks_when_cli_missing(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from apx_agent._doctor import Check, Status
    from apx_agent.cli import main

    # apps-looking project
    (tmp_path / "databricks.yml").write_text("bundle:\n  name: x\n")
    (tmp_path / "pyproject.toml").write_text("[tool.apx.deploy]\nname='x'\n")
    (tmp_path / "agent_server").mkdir()
    monkeypatch.chdir(tmp_path)

    warn = Check("Databricks CLI", Status.WARN, "not found", "install it")
    with patch("apx_agent._doctor.check_databricks_cli", return_value=warn), patch(
        "apx_agent.cli._preflight_databricks_auth"
    ):
        result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps"])
    assert result.exit_code != 0
    assert "Databricks CLI" in result.output
    assert "install it" in result.output


# ---------------------------------------------------------------------------
# UC version-manifest registration (apps → UC registry shim, P1)
# ---------------------------------------------------------------------------


_AGENT_WITH_MODEL_PY = (
    "from apx_agent import LlmAgent\n"
    "agent = LlmAgent(name='my-app', model='databricks-claude-sonnet-4-6', target='responses_agent')\n"
)

def _declared_agent(_module: str) -> Any:
    """What finalizing agent.py yields: an agent that declares its own model and target."""
    from apx_agent import LlmAgent

    return LlmAgent(name="my-app", model="databricks-claude-sonnet-4-6", target="responses_agent")


_PYPROJECT_WITH_AGENT = (
    '[project]\nname = "test-app"\n\n'
    '[tool.apx.deploy]\n'
    'name = "My App"\n'
)


def test_register_uc_skips_with_notice_when_unconfigured(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bare apps deploy (no UC name / model in config) still succeeds, and the
    skip is announced with an actionable notice — not silent."""
    called: list[Any] = []
    monkeypatch.setattr(
        "apx_agent._apps_registry.register_apps_manifest",
        lambda *a, **k: called.append((a, k)),
    )
    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps"])
    assert result.exit_code == 0, result.output
    assert not called, "registrar must not run when no UC name resolves"
    assert "UC registration skipped" in result.output
    assert "--uc-name" in result.output  # the notice names the fix


def test_register_uc_runs_once_when_configured(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a model in config + an explicit --uc-name, the registrar runs once,
    with the resolved name + model, and serving is never promoted."""
    (scaffold / "pyproject.toml").write_text(_PYPROJECT_WITH_AGENT)
    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)
    calls: list[dict[str, Any]] = []

    def _fake_registrar(agent, *, uc_name, model, app_name, bundle_target,
                        agent_name=None, extra_version_tags=None, experiment_id=None, profile=None):
        calls.append({
            "uc_name": uc_name, "model": model,
            "app_name": app_name, "bundle_target": bundle_target,
        })
        from apx_agent._apps_registry import AppsManifestResult
        return AppsManifestResult(uc_name=uc_name, version="3", app_name=app_name)

    monkeypatch.setattr("apx_agent._apps_registry.register_apps_manifest", _fake_registrar)
    # Avoid importing/finalizing the stub agent — out of scope for this test.
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", _declared_agent)

    calls_log = _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps",
        "--uc-name", "main.agents.my_app",
    ])
    assert result.exit_code == 0, result.output
    assert len(calls) == 1, f"expected exactly one registration, got {calls}"
    assert calls[0]["uc_name"] == "main.agents.my_app"
    assert calls[0]["model"] == "databricks-claude-sonnet-4-6"
    assert calls[0]["app_name"] == "my-app"
    assert "registered main.agents.my_app version 3" in result.output
    # The apps path must never promote to a serving endpoint.
    assert not any(c[:2] == ["serving-endpoints", "create"] for c in calls_log)


def test_successful_apps_deploy_records_local_history(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful --target apps deploy records a deploy-history entry
    keyed by the resolved UC name, pointing at the local scaffold dir."""
    (scaffold / "pyproject.toml").write_text(_PYPROJECT_WITH_AGENT)
    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", _declared_agent)

    from apx_agent._apps_registry import AppsManifestResult
    monkeypatch.setattr(
        "apx_agent._apps_registry.register_apps_manifest",
        lambda agent, *, uc_name, model, app_name, bundle_target,
               agent_name=None, extra_version_tags=None, experiment_id=None, profile=None:
            AppsManifestResult(uc_name=uc_name, version="1", app_name=app_name),
    )

    history_path = scaffold / "deploy-history.json"
    monkeypatch.setattr("apx_agent.cli._deploy_history_path", lambda: history_path)

    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps",
        "--uc-name", "main.agents.my_app",
    ])
    assert result.exit_code == 0, result.output

    entry = json.loads(history_path.read_text())["main.agents.my_app"]
    assert entry["path"] == str(scaffold)
    assert entry["target"] == "apps"


def test_apps_deploy_with_no_resolvable_uc_name_records_no_history(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No catalog/schema, no pyproject model, no --uc-name → nothing to key
    a history entry by, so none is written (and nothing raises)."""
    history_path = scaffold / "deploy-history.json"
    monkeypatch.setattr("apx_agent.cli._deploy_history_path", lambda: history_path)

    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps"])
    assert result.exit_code == 0, result.output
    assert not history_path.exists()


def test_apps_deploy_with_no_register_uc_still_records_history(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--no-register-uc skips the UC version-manifest WRITE, but an explicit
    --uc-name still resolves an identity — history is about "where does
    this source live", independent of whether the UC write itself ran."""
    history_path = scaffold / "deploy-history.json"
    monkeypatch.setattr("apx_agent.cli._deploy_history_path", lambda: history_path)

    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps",
        "--uc-name", "main.agents.my_app", "--no-register-uc",
    ])
    assert result.exit_code == 0, result.output

    entry = json.loads(history_path.read_text())["main.agents.my_app"]
    assert entry["path"] == str(scaffold)


def test_register_uc_failure_is_fatal_when_configured(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a resolved UC name, registrar failure makes deploy incomplete."""
    (scaffold / "pyproject.toml").write_text(_PYPROJECT_WITH_AGENT)
    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)

    def _boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("UC write denied")

    monkeypatch.setattr("apx_agent._apps_registry.register_apps_manifest", _boom)
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", _declared_agent)

    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps",
        "--uc-name", "main.agents.my_app",
    ])
    assert result.exit_code != 0, result.output
    assert "UC registration failed" in result.output
    assert "App is live, but deploy is incomplete" in result.output
    assert "UC write denied" in result.output


def test_register_uc_failure_is_fatal_when_inferred_from_catalog_schema(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Data-backed Apps default to a required inferred UC ledger."""
    (scaffold / "pyproject.toml").write_text(
        '[project]\nname = "test-app"\n\n'
        '[tool.apx.deploy]\n'
        'name = "my-app"\n'
        'catalog = "main"\n'
        'schema = "agents"\n'
    )
    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)

    def _boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("UC write denied")

    monkeypatch.setattr("apx_agent._apps_registry.register_apps_manifest", _boom)
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", _declared_agent)

    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps"])
    assert result.exit_code != 0, result.output
    assert "main.agents.my_app" in result.output
    assert "App is live, but deploy is incomplete" in result.output


def test_no_register_uc_skips_the_step(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--no-register-uc elides registration entirely, even when configured."""
    (scaffold / "pyproject.toml").write_text(_PYPROJECT_WITH_AGENT)
    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)
    called: list[Any] = []
    monkeypatch.setattr(
        "apx_agent._apps_registry.register_apps_manifest",
        lambda *a, **k: called.append((a, k)),
    )
    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps",
        "--uc-name", "main.agents.my_app", "--no-register-uc",
    ])
    assert result.exit_code == 0, result.output
    assert not called
    assert "skipping the UC version-manifest registration" in result.output


def test_app_name_override_polls_override_name(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When app_name_override is set, `apps get` targets the override name."""
    from apx_agent import cli as cli_mod

    calls = _install_subprocess_mock(monkeypatch)
    logs: list[str] = []
    cli_mod._deploy_apps_impl(
        cwd=scaffold, module="agent:agent", profile=None,
        bundle_target="canary-v42", no_run=False, auto_update_yml=False,
        auto_build_wheel=False, auto_experiment=False, vars=(),
        json_output=False, readyz_gate=False, register_uc=False,
        uc_name=None, app_name_override="my-app-canary-v42",
        log=logs.append,
    )
    get_calls = [c for c in calls if c[:2] == ["apps", "get"]]
    assert get_calls, "expected an apps get call"
    assert all("my-app-canary-v42" in c for c in get_calls)


def test_register_uc_forwards_extra_version_tags(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """extra_version_tags passed to _deploy_apps_impl reach register_apps_manifest."""
    (scaffold / "pyproject.toml").write_text(_PYPROJECT_WITH_AGENT)
    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)
    seen: dict[str, Any] = {}

    def _fake_registrar(agent, *, uc_name, model, app_name, bundle_target,
                        agent_name=None, extra_version_tags=None, experiment_id=None, profile=None):
        seen["tags"] = extra_version_tags
        from apx_agent._apps_registry import AppsManifestResult
        return AppsManifestResult(uc_name=uc_name, version="1", app_name=app_name)

    monkeypatch.setattr("apx_agent._apps_registry.register_apps_manifest", _fake_registrar)
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", _declared_agent)
    _install_subprocess_mock(monkeypatch)

    from apx_agent import cli as cli_mod
    cli_mod._deploy_apps_impl(
        cwd=scaffold, module="agent:agent", profile=None, bundle_target="canary-v42",
        no_run=False, auto_update_yml=False, auto_build_wheel=False,
        auto_experiment=False, vars=(), json_output=False, readyz_gate=False,
        register_uc=True, uc_name="main.agents.my_app",
        app_name_override="my-app-canary-v42",
        extra_version_tags={"apx.apps.role": "canary"},
        log=lambda *_a: None,
    )
    assert seen["tags"] == {"apx.apps.role": "canary"}


def test_register_uc_failure_notice_names_register_repair(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When deploy-time registration fails, the error names the
    exact single-agent repair command — `apx-agent agents register` with the
    deploy's --uc-name/--profile — not just 'register manually' (issue #418)."""
    (scaffold / "pyproject.toml").write_text(_PYPROJECT_WITH_AGENT)
    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)

    def _boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("UC write denied")

    monkeypatch.setattr("apx_agent._apps_registry.register_apps_manifest", _boom)
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", _declared_agent)

    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps",
        "--uc-name", "main.agents.my_app", "--profile", "my-prof",
    ])
    assert result.exit_code != 0, result.output
    assert (
        "apx-agent agents register --uc-name main.agents.my_app --profile my-prof"
        in result.output
    )


def test_register_uc_ensures_uc_parent_before_logging(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Apps manifest registration creates the UC catalog/schema parent first."""
    (scaffold / "pyproject.toml").write_text(_PYPROJECT_WITH_AGENT)
    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)
    calls: list[str] = []

    class _Catalogs:
        def get(self, name: str) -> Any:
            calls.append(f"catalogs.get:{name}")
            raise RuntimeError("missing catalog")

        def create(self, *, name: str) -> None:
            calls.append(f"catalogs.create:{name}")

    class _Schemas:
        def get(self, full_name: str) -> Any:
            calls.append(f"schemas.get:{full_name}")
            raise RuntimeError("missing schema")

        def create(self, *, name: str, catalog_name: str) -> None:
            calls.append(f"schemas.create:{catalog_name}.{name}")

    class _WS:
        catalogs = _Catalogs()
        schemas = _Schemas()

    monkeypatch.setattr(
        "apx_agent.cli._connect_workspace", lambda profile: (_WS(), None),
    )
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", _declared_agent)

    def _fake_registrar(agent: Any, **kwargs: Any) -> Any:
        from apx_agent._apps_registry import AppsManifestResult

        return AppsManifestResult(
            uc_name=kwargs["uc_name"], version="1", app_name=kwargs["app_name"],
        )

    monkeypatch.setattr(
        "apx_agent._apps_registry.register_apps_manifest", _fake_registrar,
    )

    from apx_agent import cli as cli_mod
    cli_mod._register_apps_manifest_step(
        module="agent:agent",
        config={"name": "a", "model": "m"},
        app_name="my-app",
        bundle_target="dev",
        uc_name_override="main.agents.my_app",
        extra_version_tags=None,
        profile="my-prof",
        log=calls.append,
    )

    sdk_calls = [c for c in calls if "." in c and not c.startswith("#")]
    assert sdk_calls[:4] == [
        "catalogs.get:main",
        "catalogs.create:main",
        "schemas.get:main.agents",
        "schemas.create:main.agents",
    ]


def test_registration_import_context_adds_local_uv_wheels(tmp_path: Path) -> None:
    """Deploy registration can import app-local wheel dependencies."""
    wheel = tmp_path / "local_dep-0.0.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as zf:
        zf.writestr("local_dep.py", "VALUE = 42\n")
    (tmp_path / "pyproject.toml").write_text(
        "[tool.uv.sources]\n"
        'local-dep = { path = "./local_dep-0.0.0-py3-none-any.whl" }\n',
    )

    sys.modules.pop("local_dep", None)
    from apx_agent import cli as cli_mod

    with cli_mod._registration_import_context(tmp_path):
        assert importlib.import_module("local_dep").VALUE == 42

    assert str(wheel.resolve()) not in sys.path
    sys.modules.pop("local_dep", None)


# ---------------------------------------------------------------------------
# agents register — single-agent UC manifest backfill (issue #418)
# ---------------------------------------------------------------------------


def _install_workspace_mock(
    monkeypatch: pytest.MonkeyPatch, *, app_exists: bool = True,
) -> list[str]:
    """Patch ``_connect_workspace`` with a fake ws; return the apps.get log."""
    got: list[str] = []

    class _Apps:
        def get(self, name: str) -> Any:
            got.append(name)
            if not app_exists:
                raise RuntimeError(f"no app named {name}")
            return object()

    class _Catalogs:
        def get(self, name: str) -> Any:
            return object()

    class _Schemas:
        def get(self, full_name: str) -> Any:
            return object()

    class _WS:
        apps = _Apps()
        catalogs = _Catalogs()
        schemas = _Schemas()

    monkeypatch.setattr(
        "apx_agent.cli._connect_workspace", lambda profile: (_WS(), None),
    )
    return got


def test_agents_register_backfills_manifest(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Happy path: verifies the app exists, registers via the same registrar
    the deploy uses (with fresh provenance tags), and echoes the version."""
    (scaffold / "pyproject.toml").write_text(_PYPROJECT_WITH_AGENT)
    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)
    calls: list[dict[str, Any]] = []

    def _fake_registrar(agent, *, uc_name, model, app_name, bundle_target,
                        agent_name=None, extra_version_tags=None, experiment_id=None, profile=None):
        calls.append({
            "uc_name": uc_name, "model": model, "app_name": app_name,
            "bundle_target": bundle_target, "agent_name": agent_name,
            "extra_version_tags": extra_version_tags,
        })
        from apx_agent._apps_registry import AppsManifestResult
        return AppsManifestResult(uc_name=uc_name, version="5", app_name=app_name)

    monkeypatch.setattr("apx_agent._apps_registry.register_apps_manifest", _fake_registrar)
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", _declared_agent)
    monkeypatch.setattr(
        "apx_agent.cli._provenance_version_tags",
        lambda cwd: {"apx.apps.git_sha": "abc123"},
    )
    apps_got = _install_workspace_mock(monkeypatch)

    result = CliRunner().invoke(main, [
        "agents", "register", "--uc-name", "main.agents.my_app", "-y",
    ])
    assert result.exit_code == 0, result.output
    assert apps_got == ["my-app"], "must verify the app exists before ledgering"
    assert len(calls) == 1, f"expected exactly one registration, got {calls}"
    assert calls[0]["uc_name"] == "main.agents.my_app"
    assert calls[0]["model"] == "databricks-claude-sonnet-4-6"
    assert calls[0]["app_name"] == "my-app"
    assert calls[0]["bundle_target"] == "dev"
    assert calls[0]["extra_version_tags"] == {"apx.apps.git_sha": "abc123"}
    assert "registered main.agents.my_app version 5" in result.output


def test_agents_register_json_output(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--json emits a single result object on stdout, per the mutation-command
    convention (issue #417); --bundle-target lands on the record."""
    (scaffold / "pyproject.toml").write_text(_PYPROJECT_WITH_AGENT)
    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)

    def _fake_registrar(agent, *, uc_name, model, app_name, bundle_target,
                        agent_name=None, extra_version_tags=None, experiment_id=None, profile=None):
        from apx_agent._apps_registry import AppsManifestResult
        return AppsManifestResult(uc_name=uc_name, version="9", app_name=app_name)

    monkeypatch.setattr("apx_agent._apps_registry.register_apps_manifest", _fake_registrar)
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", _declared_agent)
    _install_workspace_mock(monkeypatch)

    result = CliRunner().invoke(main, [
        "agents", "register", "--uc-name", "main.agents.my_app",
        "--bundle-target", "prod", "-y", "--json",
    ])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "ok": True,
        "uc_name": "main.agents.my_app",
        "version": "9",
        "app_name": "my-app",
        "bundle_target": "prod",
    }


def test_agents_register_refuses_missing_app(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the app doesn't exist in the workspace, register exits non-zero
    and never touches the registrar — no ledger entry for a nonexistent app."""
    (scaffold / "pyproject.toml").write_text(_PYPROJECT_WITH_AGENT)
    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)
    called: list[Any] = []
    monkeypatch.setattr(
        "apx_agent._apps_registry.register_apps_manifest",
        lambda *a, **k: called.append((a, k)),
    )
    _install_workspace_mock(monkeypatch, app_exists=False)

    result = CliRunner().invoke(main, [
        "agents", "register", "--uc-name", "main.agents.my_app", "-y",
    ])
    assert result.exit_code != 0
    assert not called, "registrar must not run for a nonexistent app"
    assert "refusing to register" in result.output
    assert "agents deploy --target apps" in result.output  # names the fix


def test_agents_register_failure_is_fatal(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A registrar failure here exits non-zero and exercises the confirmation
    prompt (no -y)."""
    (scaffold / "pyproject.toml").write_text(_PYPROJECT_WITH_AGENT)
    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)

    def _boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("UC write denied")

    monkeypatch.setattr("apx_agent._apps_registry.register_apps_manifest", _boom)
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", _declared_agent)
    _install_workspace_mock(monkeypatch)

    result = CliRunner().invoke(main, [
        "agents", "register", "--uc-name", "main.agents.my_app",
    ], input="y\n")
    assert result.exit_code != 0
    assert "UC registration failed" in result.output
    assert "UC write denied" in result.output


# ---------------------------------------------------------------------------
# readyz failure: ledger + recovery path (issue #401)
# ---------------------------------------------------------------------------


def _degraded_readyz(monkeypatch: pytest.MonkeyPatch) -> None:
    """Override the default 'ready' stub with a degraded /readyz result."""
    monkeypatch.setattr(
        "apx_agent.cli._check_readyz",
        lambda app_url, *, profile, **_kw: (False, {"llm": "fail"}),
    )


def test_readyz_failure_registers_manifest_with_failed_tag(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed readyz gate still ledgers the deploy: the UC manifest is
    registered, tagged apx.apps.readyz=failed, and the deploy exits non-zero
    naming the live URL (issue #401)."""
    (scaffold / "pyproject.toml").write_text(_PYPROJECT_WITH_AGENT)
    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)
    seen: dict[str, Any] = {}

    def _fake_registrar(agent, *, uc_name, model, app_name, bundle_target,
                        agent_name=None, extra_version_tags=None, experiment_id=None, profile=None):
        seen["tags"] = extra_version_tags
        from apx_agent._apps_registry import AppsManifestResult
        return AppsManifestResult(uc_name=uc_name, version="7", app_name=app_name)

    monkeypatch.setattr("apx_agent._apps_registry.register_apps_manifest", _fake_registrar)
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", _declared_agent)
    # No prior @prod version — keep the recovery hint on the generic path.
    monkeypatch.setattr(
        "apx_agent._apps_registry.get_prod_alias_version", lambda uc, **k: None,
    )
    _install_subprocess_mock(monkeypatch)
    _degraded_readyz(monkeypatch)

    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps", "--uc-name", "main.agents.my_app",
    ])
    assert result.exit_code != 0
    # The bad deploy is ledgered, marked as failed.
    assert seen["tags"] == {"apx.apps.readyz": "failed"}
    # The error says the app is live, where, and how to recover.
    assert "readyz gate failed" in result.output
    assert "STILL LIVE" in result.output
    assert "https://my-app.example.databricksapps.com" in result.output
    assert "re-deploy a known-good commit" in result.output


def test_readyz_failure_names_rollback_when_prior_prod_exists(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a prior @prod version with recorded git provenance exists, the
    readyz failure names the exact canary rollback command."""
    monkeypatch.setattr(
        "apx_agent._apps_registry.get_prod_alias_version", lambda uc, **k: "5",
    )
    monkeypatch.setattr(
        "apx_agent._apps_registry.get_version_git_sha",
        lambda uc, v, **k: "aaa111",
    )
    _install_subprocess_mock(monkeypatch)
    _degraded_readyz(monkeypatch)

    # Default scaffold pyproject has no model, so UC registration skips with a
    # notice — but the --uc-name override still resolves for the hint lookup.
    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps",
        "--uc-name", "main.agents.my_app", "--profile", "demo-profile",
    ])
    assert result.exit_code != 0
    assert "readyz gate failed" in result.output
    assert (
        "apx-agent canary rollback --target apps --to-version 5 "
        "--profile demo-profile"
    ) in result.output
    assert "main.agents.my_app" in result.output


def test_readyz_failure_recovery_hint_lookup_never_masks_the_failure(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A throwing prior-version lookup must not replace the readyz error."""
    def _boom(uc, **k):
        raise RuntimeError("UC unreachable")

    monkeypatch.setattr("apx_agent._apps_registry.get_prod_alias_version", _boom)
    _install_subprocess_mock(monkeypatch)
    _degraded_readyz(monkeypatch)

    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps", "--uc-name", "main.agents.my_app",
    ])
    assert result.exit_code != 0
    assert "readyz gate failed" in result.output
    assert "recovery-hint lookup failed (non-fatal): UC unreachable" in result.output
    # Falls back to the generic recovery path.
    assert "re-deploy a known-good commit" in result.output


def test_readyz_failure_json_output_carries_url_and_detail(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--json-output on a readyz failure emits app_url + readyz checks."""
    _install_subprocess_mock(monkeypatch)
    _degraded_readyz(monkeypatch)

    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps", "--json-output",
    ])
    assert result.exit_code != 0
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["app_name"] == "my-app"
    assert payload["app_url"] == "https://my-app.example.databricksapps.com"
    assert payload["readyz"] == {"llm": "fail"}
    assert "readyz gate failed" in payload["error"]


def test_canary_deploy_apps_uses_full_path(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`apx canary deploy --target apps` runs validate + deploy + poll against
    the canary target and the canary app name — i.e. the faithful path."""
    calls = _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, [
        "canary", "deploy", "--target", "apps", "--canary-version", "v42",
    ])
    assert result.exit_code == 0, result.output
    seq = [c for c in calls]
    # Deployed under the canary target.
    assert any(c[:2] == ["bundle", "deploy"] and "canary-v42" in c for c in seq), seq
    # Validate ran (the thin canary path used to skip it).
    assert any(c[:2] == ["bundle", "validate"] for c in seq), seq
    # Polled the CANARY app name, not prod "my-app".
    get_calls = [c for c in seq if c[:2] == ["apps", "get"]]
    assert get_calls and all("my-app-canary-v42" in c for c in get_calls), get_calls
    # canary target written into the bundle.
    assert "canary-v42" in (scaffold / "databricks.yml").read_text()


_PYPROJECT_WITH_UC = (
    '[project]\nname = "test-app"\n\n'
    '[tool.apx.deploy]\n'
    'name = "My App"\n'
    'registered_model = "main.agents.my_app"\n'
)


def test_canary_deploy_apps_registers_role_tag_end_to_end(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end: `apx canary deploy --target apps` carries apx.apps.role=canary
    all the way to the registrar, against the canary App name. Proves the tag
    survives the whole CLI path (CLI -> deploy_canary_app -> deploy_fn ->
    _deploy_apps_impl -> _register_apps_manifest_step -> register_apps_manifest),
    not just hop-by-hop."""
    (scaffold / "pyproject.toml").write_text(_PYPROJECT_WITH_UC)
    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)
    seen: dict[str, Any] = {}

    def _fake_registrar(agent, *, uc_name, model, app_name, bundle_target,
                        agent_name=None, extra_version_tags=None, experiment_id=None, profile=None):
        seen.update(tags=extra_version_tags, app_name=app_name,
                    uc_name=uc_name, bundle_target=bundle_target)
        from apx_agent._apps_registry import AppsManifestResult
        return AppsManifestResult(uc_name=uc_name, version="1", app_name=app_name)

    monkeypatch.setattr("apx_agent._apps_registry.register_apps_manifest", _fake_registrar)
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", _declared_agent)
    _install_subprocess_mock(monkeypatch)

    result = CliRunner().invoke(main, [
        "canary", "deploy", "--target", "apps", "--canary-version", "v42",
    ])
    assert result.exit_code == 0, result.output
    # The role tag reached the registrar via the full CLI path...
    assert seen.get("tags") == {"apx.apps.role": "canary"}
    # ...registered against the CANARY app name + the resolved UC name + target.
    assert seen.get("app_name") == "my-app-canary-v42"
    assert seen.get("uc_name") == "main.agents.my_app"
    assert seen.get("bundle_target") == "canary-v42"


def test_canary_deploy_apps_stamps_git_sha_end_to_end(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 end-to-end: the captured git SHA reaches the registrar as
    apx.apps.git_sha through the whole canary-deploy CLI path."""
    (scaffold / "pyproject.toml").write_text(_PYPROJECT_WITH_UC)
    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)
    seen: dict[str, Any] = {}

    def _fake_registrar(agent, *, uc_name, model, app_name, bundle_target,
                        agent_name=None, extra_version_tags=None, experiment_id=None, profile=None):
        seen["tags"] = extra_version_tags
        from apx_agent._apps_registry import AppsManifestResult
        return AppsManifestResult(uc_name=uc_name, version="1", app_name=app_name)

    monkeypatch.setattr("apx_agent._apps_registry.register_apps_manifest", _fake_registrar)
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", _declared_agent)
    monkeypatch.setattr("apx_agent.cli._git_head_sha", lambda cwd: "deadbeefcafe1234")
    _install_subprocess_mock(monkeypatch)

    result = CliRunner().invoke(main, [
        "canary", "deploy", "--target", "apps", "--canary-version", "v42",
    ])
    assert result.exit_code == 0, result.output
    assert seen.get("tags") == {
        "apx.apps.role": "canary",
        "apx.apps.git_sha": "deadbeefcafe1234",
    }


def test_canary_deploy_apps_no_git_sha_still_succeeds(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1: no git SHA available (not a repo) -> deploy still succeeds, only the
    role tag is sent (no git_sha tag), and a notice is logged."""
    (scaffold / "pyproject.toml").write_text(_PYPROJECT_WITH_UC)
    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)
    seen: dict[str, Any] = {}

    def _fake_registrar(agent, *, uc_name, model, app_name, bundle_target,
                        agent_name=None, extra_version_tags=None, experiment_id=None, profile=None):
        seen["tags"] = extra_version_tags
        from apx_agent._apps_registry import AppsManifestResult
        return AppsManifestResult(uc_name=uc_name, version="1", app_name=app_name)

    monkeypatch.setattr("apx_agent._apps_registry.register_apps_manifest", _fake_registrar)
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", _declared_agent)
    monkeypatch.setattr("apx_agent.cli._git_head_sha", lambda cwd: None)
    _install_subprocess_mock(monkeypatch)

    result = CliRunner().invoke(main, [
        "canary", "deploy", "--target", "apps", "--canary-version", "v42",
    ])
    assert result.exit_code == 0, result.output
    assert seen.get("tags") == {"apx.apps.role": "canary"}
    assert "no git SHA captured" in result.output


# ---------------------------------------------------------------------------
# P2: gate-don't-mutate promote (apps)
# ---------------------------------------------------------------------------


def _setup_promote_mocks(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch, *,
    canary_sha: str | None, head_sha: str | None, dirty: bool = False,
    canary_exists: bool = True,
) -> dict[str, Any]:
    """Wire the common promote mocks. Returns a dict capturing alias/teardown."""
    from apx_agent._apps_registry import CanaryManifest

    (scaffold / "pyproject.toml").write_text(_PYPROJECT_WITH_UC)

    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)
    captured: dict[str, Any] = {"alias": None, "teardown": 0, "registered": None}

    cm = CanaryManifest(version="4", git_sha=canary_sha) if canary_exists else None
    monkeypatch.setattr("apx_agent.find_latest_canary_version", lambda uc, **k: cm)
    monkeypatch.setattr("apx_agent.get_prod_alias_version", lambda uc, **k: "2")
    monkeypatch.setattr("apx_agent.get_latest_prod_version", lambda uc, **k: "5")

    def _set_alias(uc, v, **k):
        captured["alias"] = (uc, v)
    monkeypatch.setattr("apx_agent.set_prod_alias_version", _set_alias)

    def _teardown(**k):
        captured["teardown"] += 1
        return True
    monkeypatch.setattr("apx_agent._canary_apps._teardown_canary", _teardown)

    monkeypatch.setattr("apx_agent.cli._git_head_sha", lambda cwd: head_sha)
    monkeypatch.setattr("apx_agent.cli._git_is_dirty", lambda cwd: dirty)

    def _fake_registrar(agent, *, uc_name, model, app_name, bundle_target,
                        agent_name=None, extra_version_tags=None, experiment_id=None, profile=None):
        captured["registered"] = extra_version_tags
        from apx_agent._apps_registry import AppsManifestResult
        return AppsManifestResult(uc_name=uc_name, version="5", app_name=app_name)
    monkeypatch.setattr("apx_agent._apps_registry.register_apps_manifest", _fake_registrar)
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", _declared_agent)
    _install_subprocess_mock(monkeypatch)
    return captured


def test_promote_apps_refuses_when_head_mismatches_canary_sha(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cap = _setup_promote_mocks(scaffold, monkeypatch, canary_sha="aaa111", head_sha="bbb222")
    result = CliRunner().invoke(main, [
        "canary", "promote", "--target", "apps", "--canary-version", "v42",
    ])
    assert result.exit_code != 0
    assert "git checkout aaa111" in result.output
    assert cap["alias"] is None  # never moved prod
    assert cap["teardown"] == 0  # never tore down canary


def test_promote_apps_refuses_when_tree_dirty(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cap = _setup_promote_mocks(scaffold, monkeypatch, canary_sha="aaa111",
                               head_sha="aaa111", dirty=True)
    result = CliRunner().invoke(main, [
        "canary", "promote", "--target", "apps", "--canary-version", "v42",
    ])
    assert result.exit_code != 0
    assert "uncommitted changes" in result.output
    assert cap["alias"] is None


def test_promote_apps_errors_when_no_canary(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cap = _setup_promote_mocks(scaffold, monkeypatch, canary_sha=None,
                               head_sha="aaa111", canary_exists=False)
    result = CliRunner().invoke(main, [
        "canary", "promote", "--target", "apps", "--canary-version", "v42",
    ])
    assert result.exit_code != 0
    assert "No canary manifest" in result.output


def test_promote_apps_errors_when_canary_has_no_sha(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cap = _setup_promote_mocks(scaffold, monkeypatch, canary_sha=None, head_sha="aaa111")
    result = CliRunner().invoke(main, [
        "canary", "promote", "--target", "apps", "--canary-version", "v42",
    ])
    assert result.exit_code != 0
    assert "no recorded git SHA" in result.output


def test_promote_apps_happy_path_sets_alias_and_teardown(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cap = _setup_promote_mocks(scaffold, monkeypatch, canary_sha="aaa111", head_sha="aaa111")
    result = CliRunner().invoke(main, [
        "canary", "promote", "--target", "apps", "--canary-version", "v42",
    ])
    assert result.exit_code == 0, result.output
    # Prod re-deployed via the shared path, tagged role=prod + the soaked SHA.
    assert cap["registered"] == {"apx.apps.role": "prod", "apx.apps.git_sha": "aaa111"}
    # @prod alias moved to the new prod version; canary torn down.
    assert cap["alias"] == ("main.agents.my_app", "5")
    assert cap["teardown"] == 1
    assert "Promoted canary (commit aaa111" in result.output


def test_promote_apps_keep_canary_skips_teardown(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cap = _setup_promote_mocks(scaffold, monkeypatch, canary_sha="aaa111", head_sha="aaa111")
    result = CliRunner().invoke(main, [
        "canary", "promote", "--target", "apps", "--canary-version", "v42", "--keep-canary",
    ])
    assert result.exit_code == 0, result.output
    assert cap["teardown"] == 0
    assert cap["alias"] == ("main.agents.my_app", "5")


def test_promote_apps_json_success(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--json on a successful promote: stdout is EXACTLY one JSON object with
    the alias move + soaked commit; all progress went to stderr (issue #417)."""
    _setup_promote_mocks(scaffold, monkeypatch, canary_sha="aaa111", head_sha="aaa111")
    result = CliRunner().invoke(main, [
        "canary", "promote", "--target", "apps", "--canary-version", "v42", "--json",
    ])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["target"] == "apps"
    assert payload["uc_name"] == "main.agents.my_app"
    assert payload["app_name"] == "my-app"
    assert payload["git_sha"] == "aaa111"
    assert payload["prod_version"] == "5"
    assert payload["previous_prod_version"] == "2"
    assert payload["canary_removed"] is True


def test_promote_apps_json_failure(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--json on a refused promote (HEAD != soaked SHA): stdout is EXACTLY one
    {ok: false, error: ...} object and the exit code is non-zero."""
    cap = _setup_promote_mocks(scaffold, monkeypatch, canary_sha="aaa111", head_sha="bbb222")
    result = CliRunner().invoke(main, [
        "canary", "promote", "--target", "apps", "--canary-version", "v42", "--json",
    ])
    assert result.exit_code != 0
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "git checkout aaa111" in payload["error"]
    assert cap["alias"] is None  # never moved prod


# ---------------------------------------------------------------------------
# P2: gate-don't-mutate rollback + apps status
# ---------------------------------------------------------------------------


def _setup_rollback_mocks(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch, *,
    version_sha: str | None, head_sha: str | None,
) -> dict[str, Any]:
    (scaffold / "pyproject.toml").write_text(_PYPROJECT_WITH_UC)
    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)
    captured: dict[str, Any] = {"alias": None, "registered": None}

    monkeypatch.setattr("apx_agent.get_version_git_sha", lambda uc, v, **k: version_sha)
    monkeypatch.setattr("apx_agent.get_prod_alias_version", lambda uc, **k: "5")
    monkeypatch.setattr("apx_agent.get_latest_prod_version", lambda uc, **k: "8")

    def _set_alias(uc, v, **k):
        captured["alias"] = (uc, v)
    monkeypatch.setattr("apx_agent.set_prod_alias_version", _set_alias)

    monkeypatch.setattr("apx_agent.cli._git_head_sha", lambda cwd: head_sha)
    monkeypatch.setattr("apx_agent.cli._git_is_dirty", lambda cwd: False)

    def _fake_registrar(agent, *, uc_name, model, app_name, bundle_target,
                        agent_name=None, extra_version_tags=None, experiment_id=None, profile=None):
        captured["registered"] = extra_version_tags
        from apx_agent._apps_registry import AppsManifestResult
        return AppsManifestResult(uc_name=uc_name, version="8", app_name=app_name)
    monkeypatch.setattr("apx_agent._apps_registry.register_apps_manifest", _fake_registrar)
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", _declared_agent)
    _install_subprocess_mock(monkeypatch)
    return captured


def test_rollback_apps_requires_to_version(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_rollback_mocks(scaffold, monkeypatch, version_sha="aaa", head_sha="aaa")
    result = CliRunner().invoke(main, ["canary", "rollback", "--target", "apps"])
    assert result.exit_code != 0
    assert "--to-version is required" in result.output


def test_rollback_apps_refuses_when_head_mismatches(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cap = _setup_rollback_mocks(scaffold, monkeypatch, version_sha="aaa111", head_sha="bbb222")
    result = CliRunner().invoke(main, [
        "canary", "rollback", "--target", "apps", "--to-version", "3",
    ])
    assert result.exit_code != 0
    assert "git checkout aaa111" in result.output
    assert cap["alias"] is None


def test_rollback_apps_errors_when_version_has_no_sha(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_rollback_mocks(scaffold, monkeypatch, version_sha=None, head_sha="aaa")
    result = CliRunner().invoke(main, [
        "canary", "rollback", "--target", "apps", "--to-version", "3",
    ])
    assert result.exit_code != 0
    assert "no recorded apx.apps.git_sha" in result.output


def test_rollback_apps_happy_path_redeploys_and_sets_alias(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cap = _setup_rollback_mocks(scaffold, monkeypatch, version_sha="aaa111", head_sha="aaa111")
    result = CliRunner().invoke(main, [
        "canary", "rollback", "--target", "apps", "--to-version", "3",
    ])
    assert result.exit_code == 0, result.output
    assert cap["registered"] == {"apx.apps.role": "prod", "apx.apps.git_sha": "aaa111"}
    assert cap["alias"] == ("main.agents.my_app", "8")
    assert "Rolled back prod App my-app to the commit of version 3" in result.output


def test_status_apps_shows_prod_and_canary(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apx_agent._apps_registry import CanaryManifest

    (scaffold / "pyproject.toml").write_text(_PYPROJECT_WITH_UC)

    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)
    monkeypatch.setattr("apx_agent.get_prod_alias_version", lambda uc, **k: "5")
    monkeypatch.setattr("apx_agent.get_version_git_sha", lambda uc, v, **k: "prodsha12345")
    monkeypatch.setattr(
        "apx_agent.find_latest_canary_version",
        lambda uc, **k: CanaryManifest(version="8", git_sha="canarysha6789"),
    )
    result = CliRunner().invoke(main, ["canary", "status", "--target", "apps"])
    assert result.exit_code == 0, result.output
    assert "@prod  → version 5" in result.output
    assert "canary → version 8" in result.output
    assert "promote ships canarysha678" in result.output


def test_status_apps_json(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """canary status --target apps --json emits exactly one JSON object with
    the prod/canary versions + commits (issue #417)."""
    from apx_agent._apps_registry import CanaryManifest

    (scaffold / "pyproject.toml").write_text(_PYPROJECT_WITH_UC)

    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)
    monkeypatch.setattr("apx_agent.get_prod_alias_version", lambda uc, **k: "5")
    monkeypatch.setattr("apx_agent.get_version_git_sha", lambda uc, v, **k: "prodsha12345")
    monkeypatch.setattr(
        "apx_agent.find_latest_canary_version",
        lambda uc, **k: CanaryManifest(version="8", git_sha="canarysha6789"),
    )
    result = CliRunner().invoke(main, ["canary", "status", "--target", "apps", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload == {
        "ok": True,
        "target": "apps",
        "uc_name": "main.agents.my_app",
        "prod_version": "5",
        "prod_git_sha": "prodsha12345",
        "canary_version": "8",
        "canary_git_sha": "canarysha6789",
    }


# ---------------------------------------------------------------------------
# Deploy provenance stamping (issue #403)
# ---------------------------------------------------------------------------


def _git(args: list[str], cwd: Path) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t",
         "-c", "commit.gpgsign=false", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    )


def test_provenance_tags_from_a_real_git_repo(tmp_path: Path) -> None:
    """_provenance_version_tags reads the actual HEAD sha, dirty state, and
    uv.lock hash back from a real repo — claim vs reality, not a mock."""
    import hashlib

    from apx_agent.cli import _provenance_version_tags

    _git(["init"], tmp_path)
    (tmp_path / "uv.lock").write_text("version = 1\n")
    _git(["add", "."], tmp_path)
    _git(["commit", "-m", "init"], tmp_path)

    tags = _provenance_version_tags(tmp_path)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path,
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert tags["apx.apps.git_sha"] == head
    assert tags["apx.git_dirty"] == "false"
    assert tags["apx.lock_sha256"] == hashlib.sha256(
        (tmp_path / "uv.lock").read_bytes()
    ).hexdigest()

    # An uncommitted file flips the dirty flag on the next capture.
    (tmp_path / "extra.txt").write_text("uncommitted\n")
    assert _provenance_version_tags(tmp_path)["apx.git_dirty"] == "true"


def test_provenance_tags_omitted_outside_a_git_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No git repo and no uv.lock → empty tags, never an error."""
    from apx_agent.cli import _provenance_version_tags

    # Make sure git can't walk up into an enclosing repo.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    assert _provenance_version_tags(tmp_path) == {}


def test_plain_deploy_threads_provenance_to_registrar(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plain `deploy --target apps` stamps git sha + dirty flag + lock hash
    on the registered manifest version (issue #403)."""
    import hashlib

    (scaffold / "pyproject.toml").write_text(_PYPROJECT_WITH_AGENT)

    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)
    (scaffold / "uv.lock").write_text("version = 1\n")
    seen: dict[str, Any] = {}

    def _fake_registrar(agent, *, uc_name, model, app_name, bundle_target,
                        agent_name=None, extra_version_tags=None, experiment_id=None, profile=None):
        seen["tags"] = extra_version_tags
        from apx_agent._apps_registry import AppsManifestResult
        return AppsManifestResult(uc_name=uc_name, version="9", app_name=app_name)

    monkeypatch.setattr(
        "apx_agent._apps_registry.register_apps_manifest", _fake_registrar,
    )
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", _declared_agent)
    monkeypatch.setattr("apx_agent.cli._git_head_sha", lambda cwd: "a" * 40)
    monkeypatch.setattr("apx_agent.cli._git_is_dirty", lambda cwd: True)
    _install_subprocess_mock(monkeypatch)

    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps",
        "--uc-name", "main.agents.my_app",
    ])
    assert result.exit_code == 0, result.output
    assert seen["tags"] == {
        "apx.apps.git_sha": "a" * 40,
        "apx.git_dirty": "true",
        "apx.lock_sha256": hashlib.sha256(
            (scaffold / "uv.lock").read_bytes()
        ).hexdigest(),
    }

# ---------------------------------------------------------------------------
# issue #413: deploy flag hygiene — warn on ignored flags, --no-run skips poll
# ---------------------------------------------------------------------------






def test_default_apps_deploy_does_not_warn_about_ignored_flags(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plain apps deploy (all model-serving-only flags at defaults) prints
    no ignored-flag warnings — defaults are detected via ParameterSource, not
    value comparison."""
    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps"])
    assert result.exit_code == 0, result.output
    assert "ignored with --target apps" not in result.output
    assert "--experiment is ignored" not in result.output


def test_no_run_skips_readiness_poll_and_still_registers_manifest(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--no-run never calls _poll_app_ready or the readyz gate (the app was
    never started), but the UC manifest registration still runs — it records
    intent/version and doesn't need the app up."""
    (scaffold / "pyproject.toml").write_text(_PYPROJECT_WITH_AGENT)
    (scaffold / "agent.py").write_text(_AGENT_WITH_MODEL_PY)
    registered: list[dict[str, Any]] = []

    def _fake_registrar(agent, *, uc_name, model, app_name, bundle_target,
                        agent_name=None, extra_version_tags=None, experiment_id=None, profile=None):
        registered.append({"uc_name": uc_name, "app_name": app_name})
        from apx_agent._apps_registry import AppsManifestResult
        return AppsManifestResult(uc_name=uc_name, version="1", app_name=app_name)

    monkeypatch.setattr(
        "apx_agent._apps_registry.register_apps_manifest", _fake_registrar,
    )
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", _declared_agent)
    _install_subprocess_mock(monkeypatch)

    with patch("apx_agent.cli._poll_app_ready") as poll, \
         patch("apx_agent.cli._check_readyz") as readyz:
        result = CliRunner().invoke(main, [
            "agents", "deploy", "--target", "apps", "--no-run",
            "--uc-name", "main.agents.my_app",
        ])
    assert result.exit_code == 0, result.output
    poll.assert_not_called()
    readyz.assert_not_called()
    assert registered == [{"uc_name": "main.agents.my_app", "app_name": "my-app"}]
    assert "app not started (--no-run)" in result.output


def test_canary_deploy_apps_explicit_traffic_warns(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit --traffic under `canary deploy --target apps` warns that Apps
    has no platform traffic split — the value is a recorded hint only."""
    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, [
        "canary", "deploy", "--target", "apps",
        "--canary-version", "v42", "--traffic", "25",
    ])
    assert result.exit_code == 0, result.output
    assert "no platform-level traffic split" in result.output


def test_canary_deploy_apps_default_traffic_does_not_warn(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Leaving --traffic at its default prints no traffic warning for apps."""
    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, [
        "canary", "deploy", "--target", "apps", "--canary-version", "v42",
    ])
    assert result.exit_code == 0, result.output
    assert "no platform-level traffic split" not in result.output


# ---------------------------------------------------------------------------
# issue #404: version correlation — inject APX_GIT_SHA into the app env
# ---------------------------------------------------------------------------


_DATABRICKS_YML_WITH_CORRELATION_VAR = _DATABRICKS_YML + """
variables:
  apx_git_sha:
    default: ""
"""


_DATABRICKS_YML_WITH_TRACE_WAREHOUSE_VAR = _DATABRICKS_YML + """
variables:
  mlflow_tracing_sql_warehouse_id:
    default: ""
"""


_DATABRICKS_YML_WITH_OBSERVABILITY_VARS = """\
bundle:
  name: test-app

variables:
  catalog:
    default: main
  schema:
    default: obs
  mlflow_experiment_id:
    default: ""
  mlflow_tracing_sql_warehouse_id:
    default: ""

resources:
  apps:
    my-app:
      name: my-app
      description: test
      source_code_path: ./.build

targets:
  dev:
    default: true
    mode: development
  prod:
    mode: production
    variables:
      catalog: prod_main
      schema: prod_obs
"""


def _bundle_deploy_call(calls: list[list[str]]) -> list[str]:
    return next(c for c in calls if c[:2] == ["bundle", "deploy"])


def test_deploy_auto_experiment_binds_declared_uc_trace_storage(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When catalog/schema are declared, deploy's auto experiment is UC-backed."""
    (scaffold / "databricks.yml").write_text(_DATABRICKS_YML_WITH_OBSERVABILITY_VARS)
    seen: dict[str, Any] = {}

    def _fake_ensure_experiment(**kwargs: Any) -> str:
        seen.update(kwargs)
        return "exp-uc"

    monkeypatch.setattr("apx_agent.cli._ensure_experiment_id", _fake_ensure_experiment)
    calls = _install_subprocess_mock(monkeypatch)

    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps", "--bundle-target", "prod",
        "--no-run",
    ])
    assert result.exit_code == 0, result.output
    assert seen["catalog_name"] == "prod_main"
    assert seen["schema_name"] == "prod_obs"
    assert seen["table_prefix"] == "apx_test_app"
    deploy_call = _bundle_deploy_call(calls)
    assert "mlflow_experiment_id=exp-uc" in deploy_call


def test_deploy_injects_trace_warehouse_var_and_uses_it_for_grants(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """New Apps scaffolds inherit the UC trace warehouse from the operator env.

    That same warehouse is used for the post-deploy app-SP table grants, so
    OTel rows, APX events, and the joined timeline are readable/writable by
    the running Databricks App without hand-editing the bundle.
    """
    (scaffold / "databricks.yml").write_text(_DATABRICKS_YML_WITH_TRACE_WAREHOUSE_VAR)
    monkeypatch.setenv("MLFLOW_TRACING_SQL_WAREHOUSE_ID", "wh123")
    grant_calls: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        "apx_agent.cli._grant_experiment_to_sp",
        lambda experiment_id, sp, *, profile: True,
    )
    monkeypatch.setattr(
        "apx_agent.cli._grant_trace_uc_tables_to_sp",
        lambda experiment_id, sp, *, profile, warehouse_id=None: (
            grant_calls.append((experiment_id, warehouse_id)) or True
        ),
    )
    calls = _install_subprocess_mock(
        monkeypatch,
        get_payload=json.dumps({
            "name": "my-app",
            "url": "https://my-app.example.databricksapps.com",
            "compute_status": {"state": "ACTIVE"},
            "app_status": {"state": "RUNNING"},
            "service_principal_client_id": "sp-123",
        }),
    )

    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps", "--bundle-target", "dev",
        "--var", "mlflow_experiment_id=exp1",
    ])
    assert result.exit_code == 0, result.output
    deploy_call = _bundle_deploy_call(calls)
    var_values = [
        deploy_call[i + 1]
        for i, a in enumerate(deploy_call)
        if a == "--var"
    ]
    assert "mlflow_tracing_sql_warehouse_id=wh123" in var_values
    assert grant_calls == [("exp1", "wh123")]


def test_deploy_uses_declared_trace_warehouse_default_for_grants(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    yml = _DATABRICKS_YML_WITH_TRACE_WAREHOUSE_VAR.replace(
        'default: ""',
        'default: wh-from-yml',
    )
    (scaffold / "databricks.yml").write_text(yml)
    grant_calls: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        "apx_agent.cli._grant_experiment_to_sp",
        lambda experiment_id, sp, *, profile: True,
    )
    monkeypatch.setattr(
        "apx_agent.cli._grant_trace_uc_tables_to_sp",
        lambda experiment_id, sp, *, profile, warehouse_id=None: (
            grant_calls.append((experiment_id, warehouse_id)) or True
        ),
    )
    _install_subprocess_mock(
        monkeypatch,
        get_payload=json.dumps({
            "name": "my-app",
            "url": "https://my-app.example.databricksapps.com",
            "compute_status": {"state": "ACTIVE"},
            "app_status": {"state": "RUNNING"},
            "service_principal_client_id": "sp-123",
        }),
    )

    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps", "--bundle-target", "dev",
        "--var", "mlflow_experiment_id=exp1",
    ])

    assert result.exit_code == 0, result.output
    assert grant_calls == [("exp1", "wh-from-yml")]


def test_deploy_injects_apx_git_sha_var_when_bundle_declares_it(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the bundle declares the `apx_git_sha` variable (post-#404
    scaffolds), deploy passes the HEAD sha as `--var apx_git_sha=<sha>` so the
    app container gets APX_GIT_SHA and traces carry version identity."""
    (scaffold / "databricks.yml").write_text(_DATABRICKS_YML_WITH_CORRELATION_VAR)
    monkeypatch.setattr("apx_agent.cli._git_head_sha", lambda cwd: "e" * 40)
    monkeypatch.setattr("apx_agent.cli._git_is_dirty", lambda cwd: False)
    calls = _install_subprocess_mock(monkeypatch)

    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps", "--bundle-target", "dev",
    ])
    assert result.exit_code == 0, result.output
    deploy_call = _bundle_deploy_call(calls)
    var_values = [
        deploy_call[i + 1]
        for i, a in enumerate(deploy_call)
        if a == "--var"
    ]
    assert f"apx_git_sha={'e' * 40}" in var_values


def test_deploy_skips_apx_git_sha_var_for_pre_404_bundles(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bundles that don't declare the variable (pre-#404 scaffolds) deploy
    untouched — passing an undeclared --var would fail `bundle deploy`."""
    monkeypatch.setattr("apx_agent.cli._git_head_sha", lambda cwd: "e" * 40)
    monkeypatch.setattr("apx_agent.cli._git_is_dirty", lambda cwd: False)
    calls = _install_subprocess_mock(monkeypatch)

    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps", "--bundle-target", "dev",
    ])
    assert result.exit_code == 0, result.output
    deploy_call = _bundle_deploy_call(calls)
    assert not any(a.startswith("apx_git_sha=") for a in deploy_call)


def test_deploy_explicit_apx_git_sha_var_wins_over_injection(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An operator-passed `--var apx_git_sha=` is forwarded verbatim and the
    auto-injection stands down (no duplicate --var)."""
    (scaffold / "databricks.yml").write_text(_DATABRICKS_YML_WITH_CORRELATION_VAR)
    monkeypatch.setattr("apx_agent.cli._git_head_sha", lambda cwd: "e" * 40)
    monkeypatch.setattr("apx_agent.cli._git_is_dirty", lambda cwd: False)
    calls = _install_subprocess_mock(monkeypatch)

    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps", "--bundle-target", "dev",
        "--var", "apx_git_sha=operator-pinned",
    ])
    assert result.exit_code == 0, result.output
    deploy_call = _bundle_deploy_call(calls)
    sha_vars = [a for a in deploy_call if a.startswith("apx_git_sha=")]
    assert sha_vars == ["apx_git_sha=operator-pinned"]


def test_deploy_skips_apx_git_sha_var_outside_a_git_repo(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No HEAD sha (not a git repo) → nothing to inject, even when the bundle
    declares the variable; the yml default ("") applies."""
    (scaffold / "databricks.yml").write_text(_DATABRICKS_YML_WITH_CORRELATION_VAR)
    monkeypatch.setattr("apx_agent.cli._git_head_sha", lambda cwd: None)
    calls = _install_subprocess_mock(monkeypatch)

    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps", "--bundle-target", "dev",
    ])
    assert result.exit_code == 0, result.output
    deploy_call = _bundle_deploy_call(calls)
    assert not any(a.startswith("apx_git_sha=") for a in deploy_call)


# ---------------------------------------------------------------------------
# issue #415: --env / --secret-env runtime config for apps deploys
# ---------------------------------------------------------------------------


def test_env_flag_merges_into_bundle_config_env(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--env KEY=VALUE is merged for the bundle upload (key NAMES echoed,
    values never echoed), then scrubbed from databricks.yml so peer URLs /
    tokens do not linger in source."""
    calls = _install_subprocess_mock(monkeypatch)
    before_env = yaml.safe_load((scaffold / "databricks.yml").read_text())
    before_names = {
        e["name"]
        for e in (before_env["resources"]["apps"]["my-app"].get("config") or {}).get("env") or []
        if isinstance(e, dict) and "name" in e
    }
    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps",
        "--env", "FEATURE_FLAG=on",
        "--env", "LOG_LEVEL=debug",
    ])
    assert result.exit_code == 0, result.output

    updated = yaml.safe_load((scaffold / "databricks.yml").read_text())
    env = updated["resources"]["apps"]["my-app"]["config"]["env"]
    names = {e["name"] for e in env if isinstance(e, dict)}
    # Plaintext --env must not linger after deploy.
    assert "FEATURE_FLAG" not in names
    assert "LOG_LEVEL" not in names
    assert names == before_names or before_names.issubset(names)
    # The merge happened BEFORE bundle validate/deploy ran.
    assert [c[:2] for c in calls][0] == ["bundle", "validate"]
    # Key names are echoed; values are not.
    assert "FEATURE_FLAG" in result.output
    assert "LOG_LEVEL" in result.output
    assert "debug" not in result.output
    assert "scrub" in result.output
    assert "ephemeral" in result.output


def test_env_flag_never_clobbers_user_authored_entry(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An existing config.env entry with the same name is left untouched —
    the deploy warns and skips instead of clobbering."""
    doc = yaml.safe_load((scaffold / "databricks.yml").read_text())
    doc["resources"]["apps"]["my-app"]["config"] = {
        "env": [{"name": "FEATURE_FLAG", "value": "user-set"}],
    }
    (scaffold / "databricks.yml").write_text(
        yaml.safe_dump(doc, default_flow_style=False, sort_keys=False),
    )
    _install_subprocess_mock(monkeypatch)

    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps",
        "--env", "FEATURE_FLAG=clobber-attempt",
    ])
    assert result.exit_code == 0, result.output

    updated = yaml.safe_load((scaffold / "databricks.yml").read_text())
    env = updated["resources"]["apps"]["my-app"]["config"]["env"]
    matching = [e for e in env if e["name"] == "FEATURE_FLAG"]
    assert matching == [{"name": "FEATURE_FLAG", "value": "user-set"}]
    assert "clobber-attempt" not in (scaffold / "databricks.yml").read_text()
    assert "skipped" in result.output
    assert "FEATURE_FLAG" in result.output


def test_secret_env_emits_value_from_reference_never_a_value(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--secret-env KEY=scope/key writes a secret app resource (READ) plus a
    valueFrom env entry — no literal value anywhere in the yml or output."""
    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps",
        "--secret-env", "OPENAI_API_KEY=llm-secrets/openai",
    ])
    assert result.exit_code == 0, result.output

    updated = yaml.safe_load((scaffold / "databricks.yml").read_text())
    app = updated["resources"]["apps"]["my-app"]
    env_entry = [
        e for e in app["config"]["env"] if e["name"] == "OPENAI_API_KEY"
    ]
    assert env_entry == [
        {"name": "OPENAI_API_KEY", "valueFrom": "secret-openai-api-key"},
    ]
    # The env entry is a reference — it must not carry a literal value.
    assert "value" not in env_entry[0]
    secret_res = [
        r for r in app["resources"] if r.get("name") == "secret-openai-api-key"
    ]
    assert len(secret_res) == 1
    assert secret_res[0]["secret"] == {
        "scope": "llm-secrets", "key": "openai", "permission": "READ",
    }
    assert "OPENAI_API_KEY" in result.output




def test_model_serving_without_env_flags_does_not_warn(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defaults are detected via ParameterSource — a plain model-serving
    invocation prints no apps-only-flag warning."""
    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "model-serving",
    ])
    assert "ignored with --target model-serving" not in result.output


def test_json_output_lists_env_key_names_only(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The JSON summary carries the injected key NAMES — never values."""
    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps", "--json-output",
        "--env", "FEATURE_FLAG=super-sensitive",
        "--secret-env", "OPENAI_API_KEY=llm-secrets/openai",
    ])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["env_keys"] == ["FEATURE_FLAG"]
    assert payload["secret_env_keys"] == ["OPENAI_API_KEY"]
    assert "super-sensitive" not in result.output
    assert "super-sensitive" not in result.stdout


def test_json_output_without_env_flags_has_empty_key_lists(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No --env/--secret-env → the summary keys are present but empty."""
    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps", "--json-output",
    ])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["env_keys"] == []
    assert payload["secret_env_keys"] == []


@pytest.mark.parametrize("flag,raw,expect", [
    ("--env", "NO_EQUALS", "KEY=VALUE"),
    ("--env", "1BAD=x", "KEY=VALUE"),
    ("--secret-env", "TOK=noslash", "scope/key"),
    ("--secret-env", "TOK=/key", "scope/key"),
    ("--secret-env", "TOK=scope/", "scope/key"),
])
def test_malformed_env_flags_fail_fast(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
    flag: str, raw: str, expect: str,
) -> None:
    """Malformed pairs abort the deploy with a message naming the shape."""
    calls = _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps", flag, raw,
    ])
    assert result.exit_code != 0
    assert expect in result.output
    # Nothing was deployed and the yml was not rewritten with a bad entry.
    assert ["bundle", "deploy"] not in [c[:2] for c in calls]
    assert raw.split("=", 1)[0] not in (scaffold / "databricks.yml").read_text()


# ---------------------------------------------------------------------------
# issue #414: --dry-run plan + --timeout / --readyz-retries flags
# ---------------------------------------------------------------------------


def test_dry_run_prints_plan_without_subprocess_or_yml_write(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#414: --dry-run prints the plan on stdout and exits 0 — zero
    databricks CLI calls, and --env/--secret-env are NOT merged into
    databricks.yml (key names appear in the plan only)."""
    calls = _install_subprocess_mock(monkeypatch)
    yml_before = (scaffold / "databricks.yml").read_text()

    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps", "--dry-run",
        "--env", "FEATURE_FLAG=super-sensitive",
        "--secret-env", "OPENAI_API_KEY=llm-secrets/openai",
        "--var", "x=y",
    ])

    assert result.exit_code == 0, result.output
    assert calls == []  # no bundle validate/deploy/run, no apps get
    assert (scaffold / "databricks.yml").read_text() == yml_before
    assert "DRY RUN" in result.stdout
    assert "app_name: my-app" in result.stdout
    assert "FEATURE_FLAG" in result.stdout
    assert "OPENAI_API_KEY" in result.stdout
    assert "super-sensitive" not in result.output  # names only, never values
    assert "validate: run" in result.stdout
    assert "x=y" in result.stdout


def test_dry_run_json_output_emits_plan_object(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#414: --dry-run --json-output emits one JSON object with plan:true and
    a step list honoring --no-run / --no-readyz-gate / --no-register-uc."""
    calls = _install_subprocess_mock(monkeypatch)

    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps", "--dry-run", "--json-output",
        "--no-run", "--no-register-uc",
    ])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["plan"] is True
    assert payload["target"] == "apps"
    assert payload["target_reason"] == "explicit --target"
    assert payload["app_name"] == "my-app"
    assert payload["bundle_target"] == "dev"
    assert payload["environment"] == "dev"
    assert payload["steps"]["run"] == "skipped (--no-run)"
    assert payload["steps"]["poll"] == "skipped (--no-run)"
    assert payload["steps"]["readyz"] == "skipped (--no-run)"
    assert payload["steps"]["register_uc"] == "skipped (--no-register-uc)"
    assert calls == []


def test_timeout_flag_reaches_apps_poll(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#414: --timeout drives the apps ACTIVE/RUNNING poll budget."""
    _install_subprocess_mock(monkeypatch)
    poll = MagicMock(return_value={
        "url": "https://my-app.example.databricksapps.com",
    })
    monkeypatch.setattr("apx_agent.cli._poll_app_ready", poll)

    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps", "--timeout", "42",
    ])

    assert result.exit_code == 0, result.output
    assert poll.call_args.kwargs["timeout_seconds"] == 42


def test_readyz_retries_flag_reaches_check_readyz(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#414: --readyz-retries drives the /readyz gate attempt count."""
    _install_subprocess_mock(monkeypatch)
    gate = MagicMock(return_value=(True, {}))
    monkeypatch.setattr("apx_agent.cli._check_readyz", gate)

    result = CliRunner().invoke(main, [
        "agents", "deploy", "--target", "apps", "--readyz-retries", "9",
    ])

    assert result.exit_code == 0, result.output
    assert gate.call_args.kwargs["attempts"] == 9




# ---------------------------------------------------------------------------
# `apx-agent agents redeploy`
# ---------------------------------------------------------------------------


class TestAgentsRedeploy:
    def test_unknown_name_errors_with_manual_fallback(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "apx_agent.cli._deploy_history_path", lambda: tmp_path / "deploy-history.json",
        )
        result = CliRunner().invoke(main, ["agents", "redeploy", "main.apx.unknown"])
        assert result.exit_code != 0
        assert "No local deploy history" in result.output
        assert "apx-agent agents deploy" in result.output

    def test_stale_path_errors_without_guessing(self, tmp_path, monkeypatch):
        from apx_agent import cli

        history_path = tmp_path / "deploy-history.json"
        monkeypatch.setattr(cli, "_deploy_history_path", lambda: history_path)
        cli._record_deploy_history(
            tmp_path / "moved-away", "main.apx.my_agent", "apps", {},
        )

        result = CliRunner().invoke(main, ["agents", "redeploy", "main.apx.my_agent"])
        assert result.exit_code != 0
        assert "no longer exists" in result.output.lower()

    def test_valid_entry_shells_out_to_deploy_with_correct_cwd(
        self, scaffold: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from apx_agent import cli

        history_path = scaffold / "deploy-history.json"
        monkeypatch.setattr(cli, "_deploy_history_path", lambda: history_path)
        cli._record_deploy_history(scaffold, "main.apx.my_agent", "apps", {})

        captured: dict[str, Any] = {}

        def fake_run(args, cwd=None, **kwargs):
            captured["args"] = args
            captured["cwd"] = cwd
            return subprocess.CompletedProcess(args, 0, stdout="")

        monkeypatch.setattr("subprocess.run", fake_run)

        result = CliRunner().invoke(main, ["agents", "redeploy", "main.apx.my_agent"])
        assert result.exit_code == 0, result.output
        assert captured["args"] == ["apx-agent", "agents", "deploy"]
        assert captured["cwd"] == str(scaffold)

    def test_extra_args_forwarded_to_inner_deploy(
        self, scaffold: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from apx_agent import cli

        history_path = scaffold / "deploy-history.json"
        monkeypatch.setattr(cli, "_deploy_history_path", lambda: history_path)
        cli._record_deploy_history(scaffold, "main.apx.my_agent", "apps", {})

        captured: dict[str, Any] = {}

        def fake_run(args, cwd=None, **kwargs):
            captured["args"] = args
            return subprocess.CompletedProcess(args, 0, stdout="")

        monkeypatch.setattr("subprocess.run", fake_run)

        result = CliRunner().invoke(main, [
            "agents", "redeploy", "main.apx.my_agent",
            "--env", "FOO=bar",
        ])
        assert result.exit_code == 0, result.output
        assert captured["args"] == [
            "apx-agent", "agents", "deploy", "--env", "FOO=bar",
        ]

    def test_inner_deploy_failure_exit_code_propagates(
        self, scaffold: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from apx_agent import cli

        history_path = scaffold / "deploy-history.json"
        monkeypatch.setattr(cli, "_deploy_history_path", lambda: history_path)
        cli._record_deploy_history(scaffold, "main.apx.my_agent", "apps", {})

        monkeypatch.setattr(
            "subprocess.run",
            lambda args, cwd=None, **kwargs: subprocess.CompletedProcess(args, 1),
        )

        result = CliRunner().invoke(main, ["agents", "redeploy", "main.apx.my_agent"])
        assert result.exit_code == 1


def test_pin_mismatch_aborts_deploy(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Git pin mismatch hard-fails before bundle validate/deploy."""
    (scaffold / "pyproject.toml").write_text(
        """\
[project]
name = "test-app"
dependencies = [
  "apx-agent[eval] @ git+https://github.com/stuagano/apx-agent.git@deadbeef#subdirectory=python",
]
""",
        encoding="utf-8",
    )
    from apx_agent import _meta

    monkeypatch.setattr(
        _meta,
        "discover_framework_sha",
        lambda: _meta.DiscoveryResult(
            sha="cafebabe01234567",
            requested_ref="cafebabe01234567",
            reason="",
        ),
    )
    calls = _install_subprocess_mock(monkeypatch)
    runner = CliRunner()
    result = runner.invoke(
        main, ["agents", "deploy", "--target", "apps", "--json-output"]
    )
    assert result.exit_code != 0
    assert ["bundle", "validate"] not in [c[:2] for c in calls]
    last = result.output.strip().splitlines()[-1]
    payload = json.loads(last)
    assert payload["ok"] is False
    assert "deadbeef" in payload["error"] or "pin" in payload["error"].lower()


def test_successful_deploy_writes_workspace_state(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After poll-ready, deploy persists workspace _state (best-effort)."""
    _install_subprocess_mock(monkeypatch)
    saved: list[dict[str, Any]] = []

    def capture(**kwargs: Any) -> bool:
        saved.append(kwargs)
        return True

    monkeypatch.setattr("apx_agent.cli._maybe_write_deploy_state", capture)
    runner = CliRunner()
    result = runner.invoke(
        main,
        ["agents", "deploy", "--target", "apps", "--no-readyz-gate"],
    )
    assert result.exit_code == 0, result.output
    assert saved, "expected _maybe_write_deploy_state to be called"
    assert saved[0]["app_name"] == "my-app"
    assert saved[0]["bundle_target"] == "dev"
    assert saved[0]["app_url"] and "databricksapps.com" in saved[0]["app_url"]


def test_maybe_write_deploy_state_returns_true_on_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#823: a successful state write returns True and logs the wrote-state line."""
    from apx_agent import cli as _cli

    monkeypatch.setattr(_cli, "_make_scaffold_workspace_client", lambda profile: object())
    monkeypatch.setattr(_cli, "resolve_deployer", lambda ws: "alice@databricks.com")
    monkeypatch.setattr(_cli, "save_deploy_state", lambda *a, **k: None)
    lines: list[str] = []

    ok = _cli._maybe_write_deploy_state(
        profile=None, app_name="my-app", bundle_target="dev",
        app_url="https://my-app.example.databricksapps.com", experiment_id=None,
        pin=None, wheel_path=None, log=lines.append,
    )

    assert ok is True
    assert any("wrote deploy state" in ln for ln in lines)


def test_maybe_write_deploy_state_returns_false_and_is_loud_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#823: a swallowed state-write must return False AND surface a loud,
    consequence-naming line — not a silent pass."""
    from apx_agent import cli as _cli

    def boom(profile: Any) -> Any:
        raise PermissionError("workspace export denied")

    monkeypatch.setattr(_cli, "_make_scaffold_workspace_client", boom)
    lines: list[str] = []

    ok = _cli._maybe_write_deploy_state(
        profile=None, app_name="my-app", bundle_target="dev",
        app_url=None, experiment_id=None, pin=None, wheel_path=None,
        log=lines.append,
    )

    assert ok is False, "state-write failure must be reported, not swallowed"
    joined = "\n".join(lines)
    # Loud marker + names the consequence (audit/drift incomplete), not a
    # buried "# warning:" line.
    assert "⚠" in joined
    assert "deploy state NOT recorded" in joined
    assert "drift" in joined
    assert "my-app" in joined


@pytest.mark.parametrize("launcher", [None, "from mlflow.genai.agent_server import AgentServer\n"])
def test_retired_host_launcher_fails_before_build(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch, launcher: str | None,
) -> None:
    """#898: a missing or pre-DurableAgentServer launcher is refused before any Bundle work."""
    path = scaffold / "agent_server" / "start_server.py"
    if launcher is None:
        path.unlink()
    else:
        path.write_text(launcher)
    calls = _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps"])
    assert result.exit_code != 0
    assert "Regenerate agent_server/start_server.py" in result.output
    assert not any(call[:2] == ["bundle", "deploy"] for call in calls)


@pytest.mark.parametrize(("effective", "declared", "ok"), [
    (None, ["ai-gateway"], True),   # API leaves effective unset: fall back to the space's declared scopes
    ([], ["ai-gateway"], False),    # effective, when populated, is authoritative
    (None, [], False),              # nothing granted
])
def test_space_scope_check_uses_declared_scopes_when_effective_unset(
    monkeypatch: pytest.MonkeyPatch, effective: Any, declared: Any, ok: bool,
) -> None:
    import click
    from types import SimpleNamespace

    from databricks.sdk.errors import NotFound
    from databricks.sdk.service.apps import Space

    from apx_agent._app_space import validate_space_deployment

    client = MagicMock()
    client.workspace_client.apps.get_space.return_value = Space(
        name="app-space", effective_user_api_scopes=effective, user_api_scopes=declared)
    client.workspace_client.apps.get.side_effect = NotFound("no app yet")
    monkeypatch.setattr("databricks_agentkit._api_client._AgentBricksApiClient", lambda profile: client)
    doc = {"resources": {"apps": {"a": {"space": "app-space", "config": {
        "env": [{"name": "APX_APPS_HOST", "value": "agentbricks"}]}}}}}
    from apx_agent._apps_authorization import OperationAuthorization

    lookup = OperationAuthorization(name="lookup", execution_identity="user", requires_request_context=True,
                                    resources=(), user_api_scopes=("catalog.catalogs:read",))
    plan = SimpleNamespace(user_api_scopes=["ai-gateway", "catalog.catalogs:read"], service_resources=[],
                           operations=(lookup,), model="m", sub_agent_urls=())
    perms = SimpleNamespace(can_use_groups=[], can_manage_groups=[])
    if ok:
        client.workspace_client.apps.get_space.return_value = Space(
            name="app-space", effective_user_api_scopes=effective and [*effective, "catalog.catalogs:read"],
            user_api_scopes=[*declared, "catalog.catalogs:read"])
        validate_space_deployment(doc, bundle_key="a", app_name="mcp-x", profile="p", plan=plan, family_permissions=perms)
    else:
        with pytest.raises(click.ClickException, match="missing required scopes") as raised:
            validate_space_deployment(doc, bundle_key="a", app_name="mcp-x", profile="p", plan=plan, family_permissions=perms)
        assert "ask the space admin" in raised.value.message
        assert "ai-gateway: needed by chat model 'm'" in raised.value.message


def test_space_scope_check_names_the_tool_missing_a_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """#815: a scope the admin did not allowlist fails at deploy naming the tool, not as a runtime 500."""
    import click
    from types import SimpleNamespace

    from databricks.sdk.errors import NotFound
    from databricks.sdk.service.apps import Space

    from apx_agent._app_space import validate_space_deployment
    from apx_agent._apps_authorization import OperationAuthorization
    from apx_agent._resources import ResourceSpec

    client = MagicMock()
    client.workspace_client.apps.get_space.return_value = Space(
        name="app-space", effective_user_api_scopes=["ai-gateway"])
    client.workspace_client.apps.get.side_effect = NotFound("no app yet")
    monkeypatch.setattr("databricks_agentkit._api_client._AgentBricksApiClient", lambda profile: client)
    doc = {"resources": {"apps": {"a": {"space": "app-space", "config": {
        "env": [{"name": "APX_APPS_HOST", "value": "agentbricks"}]}}}}}
    ask = OperationAuthorization(name="ask_genie", execution_identity="user", requires_request_context=True,
                                 resources=(ResourceSpec(kind="genie_space", identifier="s1"),), user_api_scopes=())
    background = OperationAuthorization(name="background", execution_identity="service", requires_request_context=False,
                                        resources=(), user_api_scopes=())
    plan = SimpleNamespace(user_api_scopes=["ai-gateway", "genie"], service_resources=[],
                           operations=(ask, background), model="m", sub_agent_urls=())
    perms = SimpleNamespace(can_use_groups=[], can_manage_groups=[])
    with pytest.raises(click.ClickException) as raised:
        validate_space_deployment(doc, bundle_key="a", app_name="mcp-x", profile="p", plan=plan, family_permissions=perms)
    assert raised.value.message == (
        "App Space 'app-space' is missing required scopes; ask the space admin to grant them:\n"
        "  - genie: needed by tool 'ask_genie'")


_SPACE_WS = "https://ws.cloud.databricks.com"
# An App in this workspace; apps.get resolves only this one.
_SPACE_PEER = "https://peer-1234567890.aws.databricksapps.com"


def _space_preflight(monkeypatch: pytest.MonkeyPatch, plan: Any) -> Any:
    """Run App Space preflight against a fake workspace that holds one peer App."""
    from types import SimpleNamespace

    from databricks.sdk.errors import NotFound
    from databricks.sdk.service.apps import App, Space

    from apx_agent._app_space import validate_space_deployment

    def get_app(name: str) -> App:
        if name == "peer":
            return App(name="peer", url=_SPACE_PEER)
        raise NotFound(f"no app {name}")

    client = MagicMock()
    client.workspace_client.config.host = _SPACE_WS
    client.workspace_client.apps.get_space.return_value = Space(name="app-space", effective_user_api_scopes=["ai-gateway"])
    client.workspace_client.apps.get.side_effect = get_app
    monkeypatch.setattr("databricks_agentkit._api_client._AgentBricksApiClient", lambda profile: client)
    doc = {"resources": {"apps": {"a": {"space": "app-space", "config": {
        "env": [{"name": "APX_APPS_HOST", "value": "agentbricks"}]}}}}}
    perms = SimpleNamespace(can_use_groups=[], can_manage_groups=[])
    assert validate_space_deployment(doc, bundle_key="a", app_name="x", profile="p", plan=plan,
                                     family_permissions=perms).client is client
    return client


def _space_refusal(monkeypatch: pytest.MonkeyPatch, plan: Any, *callers: str) -> None:
    """Preflight refuses before reading the space, naming each caller and host."""
    import click

    with pytest.raises(click.ClickException) as raised:
        _space_preflight(monkeypatch, plan)
    assert raised.value.message == (
        "App Space apps have no public internet egress; these tools call hosts outside the workspace:\n"
        + "".join(f"  - {caller}\n" for caller in callers)
        + "See https://docs.databricks.com/aws/en/dev-tools/databricks-apps/governed-agentic-app-building")


def _space_plan(*tools: Any, sub_agent_urls: tuple[str, ...] = ()) -> Any:
    from types import SimpleNamespace

    from apx_agent._apps_authorization import infer_operation_authorization

    return SimpleNamespace(user_api_scopes=["ai-gateway"], service_resources=[], model="m",
                           operations=tuple(infer_operation_authorization(t) for t in tools),
                           sub_agent_urls=sub_agent_urls)


@pytest.mark.parametrize(("server_url", "external"), [
    ("https://mcp.example.com/sse", True),
    (f"{_SPACE_WS}/api/2.0/mcp/functions/main/tools", False),
    (f"{_SPACE_PEER}/mcp", False),
])
def test_space_rejects_tools_that_call_outside_the_workspace(
    monkeypatch: pytest.MonkeyPatch, server_url: str, external: bool,
) -> None:
    """#1068: App Space Beta has no public egress, so an external MCP tool fails at preflight, naming tool and host."""
    from apx_agent.mcp_consume import mcp_tool

    plan = _space_plan(mcp_tool(server_url, "lookup", name="lookup", description="Look up."))
    if not external:
        _space_preflight(monkeypatch, plan)
        return
    _space_refusal(monkeypatch, plan, "tool 'lookup' calls mcp.example.com")


@pytest.mark.parametrize(("url", "refused"), [
    ("https://agents.example.com/billing", "tool 'billing' calls agents.example.com"),
    (_SPACE_PEER, None),
    (f"{_SPACE_WS}/serving-endpoints/billing", None),
])
def test_space_checks_remote_agent_tool_host(
    monkeypatch: pytest.MonkeyPatch, url: str, refused: str | None,
) -> None:
    """#1080: a remote_agent_tool declares its URL, so an external peer is refused."""
    from apx_agent._agent_tool import remote_agent_tool

    plan = _space_plan(remote_agent_tool(url, name="billing", description="Billing."))
    if refused is None:
        _space_preflight(monkeypatch, plan)
        return
    _space_refusal(monkeypatch, plan, refused)


def test_space_checks_sub_agent_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1080: sub_agents=[url] reach the plan; only the non-workspace hosts are refused."""
    from apx_agent import LlmAgent
    from apx_agent._apps_authorization import compile_authorization_plan

    agent = LlmAgent(sub_agents=["https://agents.example.com/a", _SPACE_PEER, "endpoints/local"])
    plan = compile_authorization_plan(agent, model="m")
    assert plan.sub_agent_urls == ("https://agents.example.com/a", _SPACE_PEER)
    _space_refusal(monkeypatch, plan, "sub-agent 'https://agents.example.com/a' calls agents.example.com")
    _space_preflight(monkeypatch, _space_plan(sub_agent_urls=(_SPACE_PEER,)))


@pytest.mark.parametrize(("spec", "refused"), [
    ("https://specs.example.com/openapi.json", "tool 'getPet' calls specs.example.com"),
    (f"{_SPACE_WS}/files/openapi.json", None),
])
def test_space_checks_openapi_spec_url(
    monkeypatch: pytest.MonkeyPatch, spec: str, refused: str | None,
) -> None:
    """#1080: an openapi_tool URL spec is fetched from the App at startup; an external spec host is refused."""
    import httpx

    from apx_agent.http_tools import openapi_tool

    doc = {"paths": {"/pet": {"get": {"operationId": "getPet"}}}}
    monkeypatch.setattr(httpx, "get", lambda url, **kw: httpx.Response(
        200, json=doc, request=httpx.Request("GET", url)))
    plan = _space_plan(*openapi_tool(spec, "petstore"))
    if refused is None:
        _space_preflight(monkeypatch, plan)
        return
    _space_refusal(monkeypatch, plan, refused)


def test_space_openapi_local_spec_and_http_tool_stay_allowed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """#1080: http_tool egress runs on the warehouse, and a local spec file fetches nothing from the App."""
    from apx_agent.http_tools import http_tool, openapi_tool

    spec = tmp_path / "openapi.json"
    spec.write_text(json.dumps({"paths": {"/pet": {"get": {"operationId": "getPet"}}}}))
    _space_preflight(monkeypatch, _space_plan(*openapi_tool(str(spec), "petstore"), http_tool("petstore", name="raw")))


def test_space_refuses_apps_url_from_another_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1080: a *.databricksapps.com host passes only when apps.get resolves it to the same host here."""
    from apx_agent.mcp_consume import mcp_tool

    other = mcp_tool("https://other-9876543210.aws.databricksapps.com/mcp", "a", name="other", description="Other.")
    spoof = mcp_tool("https://peer-5555555555.gcp.databricksapps.com/mcp", "b", name="spoof", description="Spoof.")
    _space_refusal(monkeypatch, _space_plan(other, spoof),
                   "tool 'other' calls other-9876543210.aws.databricksapps.com",
                   "tool 'spoof' calls peer-5555555555.gcp.databricksapps.com")


def _capture_registry(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Record the env pairs merged into the bundle and the registry step call."""
    from apx_agent import cli

    seen: dict[str, Any] = {"env": [], "steps": []}
    real_merge = cli._merge_env_into_databricks_yml

    def merge(cwd, **kwargs):
        seen["env"].extend(f"{p.name}={p.value}" for p in kwargs["env_pairs"])
        return real_merge(cwd, **kwargs)

    monkeypatch.setattr(cli, "_merge_env_into_databricks_yml", merge)
    monkeypatch.setattr(cli, "_deploy_registry_step", lambda **k: seen["steps"].append(k["app_name"]))
    return seen


def test_bundle_deploy_records_registry_and_emits_its_location(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _capture_registry(monkeypatch)
    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps", "--json-output"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["registry_recorded"] is True
    assert payload["registry_table"] == "c.apx.agent_registry"
    assert len(seen["steps"]) == 1
    # Default location: the App resolves the same table via current_catalog(),
    # so nothing rides the --env merge.
    assert not any(e.startswith("APX_") and "_TABLE=" in e for e in seen["env"])


def test_bundle_deploy_emits_an_explicitly_configured_registry_location(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with (scaffold / "pyproject.toml").open("a") as f:
        f.write('\n[tool.apx.deploy]\nregistry_table = "x.y.agent_registry"\ntools_table = "x.y.agent_tools"\n')
    seen = _capture_registry(monkeypatch)
    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps", "--json-output"])
    assert result.exit_code == 0, result.output
    assert "APX_REGISTRY_TABLE=c.apx.agent_registry" in seen["env"]
    assert "APX_TOOLS_TABLE=c.apx.agent_tools" in seen["env"]


def test_bundle_deploy_no_registry_skips_step_and_env(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _capture_registry(monkeypatch)
    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps", "--no-registry", "--json-output"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["registry_recorded"] is False and payload["registry_table"] is None
    assert seen["steps"] == []
    assert not any(e.startswith("APX_REGISTRY_TABLE=") for e in seen["env"])


def test_bundle_deploy_no_run_skips_registry_step(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _capture_registry(monkeypatch)
    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps", "--no-run", "--json-output"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["registry_recorded"] is False
    assert seen["steps"] == []


def _capture_registry_grants(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from apx_agent import cli

    seen: dict[str, Any] = {}
    monkeypatch.setattr(cli, "_deploy_registry_step", lambda **k: seen.update(k))
    return seen


def test_deploy_grants_registry_access_by_default(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _capture_registry_grants(monkeypatch)
    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps", "--json-output"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["registry_recorded"] is True
    assert seen["grants"] is True


def test_registry_no_grants_flag_still_records(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _capture_registry_grants(monkeypatch)
    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(
        main, ["agents", "deploy", "--target", "apps", "--registry-no-grants", "--json-output"],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["registry_recorded"] is True
    assert seen["grants"] is False


def test_registry_grants_setting_still_records(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with (scaffold / "pyproject.toml").open("a") as handle:
        handle.write("\n[tool.apx.deploy]\nregistry_grants = false\n")
    seen = _capture_registry_grants(monkeypatch)
    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps", "--json-output"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["registry_recorded"] is True
    assert seen["grants"] is False


def test_registry_no_grants_flag_overrides_a_true_setting(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with (scaffold / "pyproject.toml").open("a") as handle:
        handle.write("\n[tool.apx.deploy]\nregistry_grants = true\n")
    seen = _capture_registry_grants(monkeypatch)
    _install_subprocess_mock(monkeypatch)
    result = CliRunner().invoke(
        main, ["agents", "deploy", "--target", "apps", "--registry-no-grants", "--json-output"],
    )
    assert result.exit_code == 0, result.output
    assert seen["grants"] is False


def test_bad_registry_grants_setting_refuses_deploy(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with (scaffold / "pyproject.toml").open("a") as handle:
        handle.write('\n[tool.apx.deploy]\nregistry_grants = "no"\n')
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps", "--json-output"])
    assert result.exit_code != 0
    assert "registry_grants" in result.output


# --- #1070: a role-required App Space refuses tools and hops that run as the user ----------------

def _role_preflight(monkeypatch: pytest.MonkeyPatch, group: str | None, *, user_tool: bool, sub_agent: bool) -> Any:
    """Run space preflight against a space whose ``assume_group_id`` is ``group``."""
    from databricks.sdk.errors import NotFound
    from databricks.sdk.service.apps import App, Space

    from apx_agent._app_space import validate_space_deployment
    from apx_agent._apps_authorization import OperationAuthorization

    def get_app(name: str) -> App:
        if name == "peer":
            return App(name="peer", url=_SPACE_PEER)
        raise NotFound(f"no app {name}")

    client = MagicMock()
    client.workspace_client.config.host = _SPACE_WS
    client.workspace_client.apps.get_space.return_value = Space(name="app-space", assume_group_id=group)
    client.workspace_client.apps.get.side_effect = get_app
    monkeypatch.setattr("databricks_agentkit._api_client._AgentBricksApiClient", lambda profile: client)
    service = OperationAuthorization(name="background", execution_identity="service", requires_request_context=False,
                                     resources=(), user_api_scopes=())
    lookup = OperationAuthorization(name="lookup", execution_identity="user", requires_request_context=True,
                                    resources=(), user_api_scopes=())
    plan = SimpleNamespace(user_api_scopes=[], service_resources=[], model=None,
                           operations=(service, lookup) if user_tool else (service,),
                           sub_agent_urls=(_SPACE_PEER,) if sub_agent else ())
    doc = {"resources": {"apps": {"a": {"space": "app-space", "config": {"env": []}}}}}
    return validate_space_deployment(doc, bundle_key="a", app_name="x", profile="p", plan=plan,
                                     family_permissions=SimpleNamespace(can_use_groups=[], can_manage_groups=[]))


def test_space_preflight_refuses_user_tools_and_hops_when_the_space_requires_a_role(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(click.ClickException) as raised:
        _role_preflight(monkeypatch, "analysts", user_tool=True, sub_agent=True)
    assert raised.value.message == (
        "App Space role: 'app-space' requires the role of group 'analysts', so these would run with the role's "
        "permissions, not the calling user's (OBO):\n"
        "  - tool 'lookup'\n"
        f"  - sub-agent '{_SPACE_PEER}'\n"
        "Deploy to an App Space that does not require a role, or run these as the app service principal: "
        "https://docs.databricks.com/aws/en/dev-tools/databricks-apps/governed-agentic-app-building")


def test_space_preflight_passes_a_role_space_without_user_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _role_preflight(monkeypatch, "analysts", user_tool=False, sub_agent=False).role == "analysts"


def test_space_preflight_passes_user_tools_when_the_space_has_no_role(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _role_preflight(monkeypatch, None, user_tool=True, sub_agent=True).role is None


# --- #1069: App Space partner-powered AI and package-proxy preflight ------------------------------

def _partner_ai_preflight(monkeypatch: pytest.MonkeyPatch, setting: Any) -> None:
    """Run space preflight with the workspace partner-powered AI setting returning ``setting``."""
    from databricks.sdk.service.catalog import GetMetastoreSummaryResponse
    from databricks.sdk.service.settings import BooleanMessage, LlmProxyPartnerPoweredWorkspace

    from apx_agent._app_space import validate_space_deployment

    client = MagicMock()
    client.workspace_client.config.host = _SPACE_WS
    client.workspace_client.metastores.summary.return_value = GetMetastoreSummaryResponse(cloud="aws", region="us-east-1")
    client.workspace_client.apps.get.return_value = SimpleNamespace(space="app-space")
    client.workspace_client.apps.get_space.return_value = SimpleNamespace(
        effective_user_api_scopes=[], user_api_scopes=[], resources=[], assume_group_id=None)
    read = client.workspace_client.settings.llm_proxy_partner_powered_workspace.get
    if isinstance(setting, Exception):
        read.side_effect = setting
    else:
        read.return_value = LlmProxyPartnerPoweredWorkspace(boolean_val=BooleanMessage(value=setting))
    monkeypatch.setattr("databricks_agentkit._api_client._AgentBricksApiClient", lambda profile: client)
    doc = {"resources": {"apps": {"a": {"space": "app-space", "config": {"env": []}}}}}
    plan = SimpleNamespace(user_api_scopes=[], service_resources=[], operations=(), model=None, sub_agent_urls=())
    try:
        validate_space_deployment(doc, bundle_key="a", app_name="x", profile="p", plan=plan,
                                  family_permissions=SimpleNamespace(can_use_groups=[], can_manage_groups=[]))
    finally:
        read.assert_called_once_with()


def test_space_preflight_refuses_partner_ai_turned_off(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(click.ClickException) as raised:
        _partner_ai_preflight(monkeypatch, False)
    assert raised.value.message == (
        "Partner-powered AI (workspace): turned off; App Space requires partner-powered AI features at account "
        "and workspace level. Ask a workspace admin to turn it on: https://docs.databricks.com/aws/en/databricks-ai/partner-powered")


def test_space_preflight_passes_partner_ai_turned_on(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _partner_ai_preflight(monkeypatch, True)
    assert "Partner-powered AI" not in capsys.readouterr().err


def test_space_preflight_warns_when_partner_ai_unreadable(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """The deploying identity may not be a workspace admin: unverified is a warning, not a refusal."""
    from databricks.sdk.errors import PermissionDenied

    _partner_ai_preflight(monkeypatch, PermissionDenied("admins only"))
    assert ("# WARNING: Partner-powered AI (workspace): could not read the workspace setting (PermissionDenied); "
            "enablement is unverified.") in capsys.readouterr().err


@pytest.mark.parametrize(("cloud", "region", "detail"), [
    ("aws", "us-gov-west-1", "GovCloud region 'us-gov-west-1' is not supported for App Space"),
    ("aws", "eu-west-2", "region 'eu-west-2' on 'aws' is not a supported App Space region"),
])
def test_space_preflight_refuses_govcloud_and_a_disallowed_region(
    monkeypatch: pytest.MonkeyPatch, cloud: str, region: str, detail: str,
) -> None:
    """#1069: deploy stops before the space read, naming GovCloud or the disallowed region."""
    from databricks.sdk.service.catalog import GetMetastoreSummaryResponse
    from databricks.sdk.service.settings import BooleanMessage, LlmProxyPartnerPoweredWorkspace

    from apx_agent._app_space import validate_space_deployment

    client = MagicMock()
    client.workspace_client.config.host = _SPACE_WS
    client.workspace_client.settings.llm_proxy_partner_powered_workspace.get.return_value = (
        LlmProxyPartnerPoweredWorkspace(boolean_val=BooleanMessage(value=True)))
    client.workspace_client.metastores.summary.return_value = GetMetastoreSummaryResponse(cloud=cloud, region=region)
    monkeypatch.setattr("databricks_agentkit._api_client._AgentBricksApiClient", lambda profile: client)
    doc = {"resources": {"apps": {"a": {"space": "app-space", "config": {"env": []}}}}}
    plan = SimpleNamespace(user_api_scopes=[], service_resources=[], operations=(), model=None, sub_agent_urls=())
    with pytest.raises(click.ClickException) as raised:
        validate_space_deployment(doc, bundle_key="a", app_name="x", profile="p", plan=plan,
                                  family_permissions=SimpleNamespace(can_use_groups=[], can_manage_groups=[]))
    assert raised.value.message == (
        f"App Space region: {detail}. Deploy from a workspace in a supported App Space Beta region. "
        "GovCloud, GCP, and Azure China (Mooncake) are not supported: "
        "https://docs.databricks.com/aws/en/dev-tools/databricks-apps/governed-agentic-app-building")
    client.workspace_client.apps.get_space.assert_not_called()


_PROXY_BYPASS_PYPROJECT = '''\
[project]
name = "agent"
dependencies = [
    "mlflow>=3",
    "apx-agent[agentbricks] @ git+https://github.com/stuagano/apx-agent.git@abc#subdirectory=python",
    "tool @ https://artifacts.example.com/tool-1.0-py3-none-any.whl",
]

[tool.uv]
extra-index-url = ["https://artifacts.example.com/simple", "https://pypi.org/simple"]

[[tool.uv.index]]
name = "corp"
url = "https://artifacts.example.com/corp/simple"

[tool.uv.sources]
helper = { git = "https://github.com/example/helper" }
apx-agent = { path = "./apx_agent-0.7.2-py3-none-any.whl" }
'''

_PUBLIC_LOCK = '''\
[[package]]
name = "mlflow"
source = { registry = "https://pypi.org/simple" }
sdist = { url = "https://files.pythonhosted.org/packages/mlflow.tar.gz" }

[[package]]
name = "staged"
source = { registry = "https://pypi-proxy.dev.databricks.com/simple" }
'''

_PROXY_BYPASS_LOCK = _PUBLIC_LOCK + '''
[[package]]
name = "helper"
source = { git = "https://github.com/example/helper#abc" }

[[package]]
name = "corp"
source = { registry = "https://artifacts.example.com/corp/simple" }
'''

_PROXY_BYPASS_LINES = [
    "pyproject.toml [project].dependencies: apx-agent[agentbricks] @ git+https://github.com/stuagano/apx-agent.git@abc#subdirectory=python",
    "pyproject.toml [project].dependencies: tool @ https://artifacts.example.com/tool-1.0-py3-none-any.whl",
    "pyproject.toml [tool.uv].extra-index-url: https://artifacts.example.com/simple",
    "pyproject.toml [[tool.uv.index]]: https://artifacts.example.com/corp/simple",
    "pyproject.toml [tool.uv.sources].helper: {'git': 'https://github.com/example/helper'}",
    "requirements.txt:1: --index-url https://artifacts.example.com/simple",
    "requirements.txt:3: -e git+https://github.com/example/helper#egg=helper",
    "uv.lock:12: source = { git = \"https://github.com/example/helper#abc\" }",
    "uv.lock:16: source = { registry = \"https://artifacts.example.com/corp/simple\" }",
]


def _write_install_inputs(source: Path, *, bypass: bool) -> None:
    source.mkdir(parents=True, exist_ok=True)
    if bypass:
        (source / "pyproject.toml").write_text(_PROXY_BYPASS_PYPROJECT)
        (source / "requirements.txt").write_text(
            "--index-url https://artifacts.example.com/simple\nrequests==2.32.0  # pinned\n"
            "-e git+https://github.com/example/helper#egg=helper\n-f ./wheels\n")
        (source / "uv.lock").write_text(_PROXY_BYPASS_LOCK)
    else:
        (source / "pyproject.toml").write_text(
            '[project]\nname = "agent"\ndependencies = ["apx-agent[agentbricks]", "mlflow>=3"]\n\n'
            '[tool.uv.sources]\napx-agent = { path = "./apx_agent-0.7.2-py3-none-any.whl" }\n')
        (source / "requirements.txt").write_text("requests==2.32.0  # pinned\n-f ./wheels\n")
        (source / "uv.lock").write_text(_PUBLIC_LOCK)


def test_space_source_refuses_install_inputs_that_bypass_the_package_proxy(tmp_path: Path) -> None:
    from apx_agent._app_space import validate_space_source

    _write_install_inputs(tmp_path / ".build", bypass=True)
    with pytest.raises(click.ClickException) as raised:
        validate_space_source(tmp_path, {"source_code_path": ".build"})
    assert raised.value.message == (
        "App Space installs packages only through Databricks-managed proxies; custom package repositories aren't "
        "supported. These staged install inputs bypass them:\n"
        + "".join(f"  - {line}\n" for line in _PROXY_BYPASS_LINES)
        + "See https://docs.databricks.com/aws/en/dev-tools/databricks-apps/governed-agentic-app-building")


def test_space_source_accepts_pypi_and_bundled_wheel_install_inputs(tmp_path: Path) -> None:
    """Public PyPI, a wheel shipped in the source, and a lock staging re-points at PyPI all pass."""
    from apx_agent._app_space import validate_space_source
    from apx_agent._doctor import space_package_bypasses

    _write_install_inputs(tmp_path / ".build", bypass=False)
    validate_space_source(tmp_path, {"source_code_path": ".build"})
    assert space_package_bypasses(tmp_path / ".build", lock=True) == []


def test_apps_api_space_package_check_skips_the_unshipped_lock(tmp_path: Path) -> None:
    """The Apps API upload excludes uv.lock, so only what it ships is checked."""
    from apx_agent._doctor import space_package_bypasses

    _write_install_inputs(tmp_path, bypass=True)
    assert space_package_bypasses(tmp_path, lock=False) == [
        line for line in _PROXY_BYPASS_LINES if not line.startswith("uv.lock")]


def test_default_durable_scaffold_outside_the_repo_passes_the_space_package_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1069: a space deploy ships the apx-agent wheel built from the scaffold's git URL, not the URL."""
    from ctk import Artifact, verify

    from apx_agent import cli
    from apx_agent._app_space import reject_package_bypasses
    from apx_agent._doctor import space_package_bypasses

    target = tmp_path / "demo"
    cli._scaffold_apps(target, "demo", force=True, catalog="", schema="", template="base",
                       ci=None, runtime="durable_agent_server")
    ref = cli._scaffold_install_ref()
    git_dep = f"apx-agent[eval,agentbricks] @ git+https://github.com/stuagano/apx-agent.git@{ref}#subdirectory=python"
    assert space_package_bypasses(target, lock=True) == [f"pyproject.toml [project].dependencies: {git_dep}"]
    wheel_name = "apx_agent-1.2.3-py3-none-any.whl"
    commands: list[list[str]] = []

    def run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        commands.append(cmd)
        if cmd[:2] == ["uv", "build"]:
            out = Path(cmd[cmd.index("--out-dir") + 1])
            out.mkdir()
            (out / wheel_name).write_bytes(b"wheel")
        if cmd == ["uv", "lock"]:
            Path(kwargs["cwd"], "uv.lock").write_text(
                f'[[package]]\nname = "apx-agent"\nsource = {{ path = "{wheel_name}" }}\n')
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(cli.subprocess, "run", run)
    wheel = cli._build_git_apx_wheel(target)
    assert wheel == target / wheel_name
    clone = commands[0][-1]
    assert commands[:3] == [
        ["git", "clone", "--quiet", "https://github.com/stuagano/apx-agent.git", clone],
        ["git", "-C", clone, "checkout", "--quiet", ref],
        ["uv", "build", "--wheel", "--out-dir", commands[2][4], f"{clone}/python"],
    ]
    build = target / ".build"
    build.mkdir()
    cli._stage_build_manifest(build, wheel)

    verify(
        Artifact(str(build / "pyproject.toml"), min_bytes=100,
                 must_contain=f'apx-agent = {{ path = "./{wheel_name}" }}', must_not_contain="@ git+https"),
        Artifact(str(build / "pyproject.toml"), must_contain='"apx-agent[agentbricks,eval]"'),
        Artifact(str(build / "uv.lock"), must_contain=wheel_name, must_not_contain="git"),
        Artifact(str(build / wheel_name), min_bytes=5),
    )
    assert space_package_bypasses(build, lock=True) == []
    reject_package_bypasses(build, lock=True)


def test_space_package_check_still_refuses_a_staged_git_dependency(tmp_path: Path) -> None:
    """Without the wheel the scaffold's manifest stages verbatim, and its git URL is refused."""
    from apx_agent import cli
    from apx_agent._app_space import reject_package_bypasses

    target = tmp_path / "demo"
    cli._scaffold_apps(target, "demo", force=True, catalog="", schema="", template="base",
                       ci=None, runtime="durable_agent_server")
    (target / ".build").mkdir()
    cli._stage_build_manifest(target / ".build", None)
    with pytest.raises(click.ClickException, match="git\\+https://github.com/stuagano/apx-agent.git"):
        reject_package_bypasses(target / ".build", lock=True)


def test_staging_refuses_a_local_file_dependency_the_app_cannot_resolve(tmp_path: Path) -> None:
    """#1175: `apx-agent @ file:///abs/path` in [project].dependencies is not a [tool.uv.sources] path, so no
    wheel is built and it would ship verbatim; the App's `uv run` cannot resolve a path on the developer's machine."""
    from apx_agent import cli

    project = tmp_path / "proj"
    (project / ".build").mkdir(parents=True)
    (project / "pyproject.toml").write_text(textwrap.dedent("""\
        [project]
        name = "proj"
        version = "0.1.0"
        dependencies = ["apx-agent[agentbricks] @ file:///Users/someone/apx-agent/python", "httpx"]
    """))

    with pytest.raises(click.ClickException, match=r"(?s)apx-agent\[agentbricks\] @ file:///Users/someone.*tool\.uv\.sources"):
        cli._stage_build_manifest(project / ".build", None)
    assert not (project / ".build" / "pyproject.toml").exists()


def test_local_file_dependencies_covers_optional_dependencies() -> None:
    from apx_agent.cli import _local_file_dependencies

    doc = {"project": {"dependencies": ["httpx", "a @ file:./a.whl"],
                       "optional-dependencies": {"dev": ["b @ file:///abs/b", "pytest"]}}}

    assert _local_file_dependencies(doc) == ["a @ file:./a.whl", "b @ file:///abs/b"]
