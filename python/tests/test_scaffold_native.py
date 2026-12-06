"""New Apps projects select native hosting without changing existing declarations."""
from pathlib import Path
import runpy
import tomllib

import pytest
import click
from click.testing import CliRunner

from apx_agent import cli
from ctk import Artifact, verify


@pytest.fixture(autouse=True)
def offline_scaffold(monkeypatch):
    monkeypatch.setattr(cli, "_make_ws_for_scaffold", lambda *_: None)
    monkeypatch.setattr(cli, "_schema_manifest_for_scaffold", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_probe_first_table", lambda *a: None)
    monkeypatch.setattr(cli, "_discover_default_data", lambda *a: None)


@pytest.mark.parametrize("template", ["base", "data", "coworker"])
@pytest.mark.parametrize("editable", [False, True])
def test_new_apps_scaffold_defaults_to_native(tmp_path, template, monkeypatch, editable):
    monkeypatch.setattr(cli, "_is_inside_framework_repo", lambda _: editable)
    result = CliRunner().invoke(cli.main, ["agents", "scaffold", "orders", "--here", "--dir", str(tmp_path),
                                        "--template", template, "--no-interactive"])
    assert result.exit_code == 0, result.output
    root = tmp_path / "orders"
    # 3b-3b: runtime settings are literal kwargs on agent.py's root constructor.
    verify(Artifact(str(root / "agent.py"), min_bytes=40, must_contain="target='durable_agent_server'"))
    project = tomllib.loads((root / "pyproject.toml").read_text())
    assert any(dep.startswith("apx-agent[eval,agentbricks]") for dep in project["project"]["dependencies"])
    from packaging.requirements import Requirement
    dependency = Requirement(project["project"]["dependencies"][0])
    if editable:
        assert dependency.url is None
        assert project["tool"]["uv"]["sources"]["apx-agent"]["editable"] is True
    else:
        assert dependency.url.startswith("git+https://github.com/stuagano/apx-agent.git@")
    assert not any((root / name).exists() for name in ("databricks.yml", "agent_server", "scripts/quickstart.py", ".github"))
    assert "agent" not in project["tool"]["apx"]
    monkeypatch.chdir(root)
    agent = runpy.run_path(str(root / "agent.py"))["agent"]
    assert agent._name == "orders"
    from apx_agent._inspection import _load_agent_config
    from apx_agent._settings import resolve_settings
    toml = _load_agent_config(pyproject_path=root / "pyproject.toml")
    assert toml.target == "durable_agent_server"  # read statically from agent.py, before any import
    effective = resolve_settings(agent, toml)
    assert effective.session is not None and effective.session.model_dump(exclude_none=True) == {
        "type": "managed", "store_name": "apx-orders-sessions",
        "auto_create": False, "validate_at_boot": True,
    }
    assert effective.memory is None


@pytest.mark.parametrize("runtime", ["responses_agent", "durable_agent_server"])
def test_force_scaffold_preserves_existing_runtime(tmp_path: Path, runtime):
    args = ["agents", "scaffold", "orders", "--here", "--dir", str(tmp_path), "--template", "base", "--no-interactive"]
    first = CliRunner().invoke(cli.main, args + ["--runtime", runtime])
    assert first.exit_code == 0, first.output
    repeated = CliRunner().invoke(cli.main, args + ["--force"])
    assert repeated.exit_code == 0, repeated.output
    from apx_agent._inspection import static_agent_setting
    assert static_agent_setting(tmp_path / "orders" / "agent.py", "target") == runtime  # 3b-3c
    before = (tmp_path / "orders" / "pyproject.toml").read_bytes()
    other = "responses_agent" if runtime == "durable_agent_server" else "durable_agent_server"
    rejected = CliRunner().invoke(cli.main, args + ["--force", "--runtime", other])
    assert rejected.exit_code != 0 and "does not migrate" in rejected.output
    assert (tmp_path / "orders" / "pyproject.toml").read_bytes() == before


def test_gallery_runtime_defaults_preserve_explicit_contracts():
    from apx_agent import AgentConfig

    assert cli._scaffold_runtime_config(AgentConfig(name="orders"), None).target == "durable_agent_server"
    explicit = AgentConfig(name="orders", target="responses_agent")
    assert cli._scaffold_runtime_config(explicit, None).target == "responses_agent"
    assert cli._scaffold_runtime_config(explicit, "durable_agent_server").target == "durable_agent_server"
    incompatible = AgentConfig(name="orders", target="responses_agent", session={"type": "lakebase"})
    with pytest.raises(click.ClickException, match="incompatible with durable_agent_server"):
        cli._scaffold_runtime_config(incompatible, "durable_agent_server")


def test_force_preserves_legacy_project_without_runtime_config(tmp_path):
    root = tmp_path / "orders"
    root.mkdir()
    (root / "agent.py").write_text("agent = None\n")
    result = CliRunner().invoke(cli.main, ["agents", "scaffold", "orders", "--here", "--dir", str(tmp_path),
                                        "--template", "base", "--no-interactive", "--force"])
    assert result.exit_code == 0, result.output
    from apx_agent._inspection import static_agent_setting
    assert static_agent_setting(root / "agent.py", "target") == "responses_agent"  # 3b-3c


@pytest.mark.parametrize("options", [["--ci", "github"]])  # --lakebase: test_scaffold_apps (#1135)
def test_native_scaffold_rejects_incompatible_options(tmp_path, options):
    result = CliRunner().invoke(cli.main, ["agents", "scaffold", "orders", "--here", "--dir", str(tmp_path),
                                        "--template", "base", "--no-interactive", *options])
    assert result.exit_code != 0
    assert "responses_agent" in result.output
    assert not (tmp_path / "orders" / "agent.py").exists()


# --- scope pre-declaration flags (#1330) -------------------------------------


def _declared_user_scopes(root: Path) -> list[str]:
    from apx_agent._agent_toml import load_agent_toml

    project = load_agent_toml(root)
    assert project is not None and project.user_auth.required is True
    return sorted(str(s) for s in project.user_auth.additional_api_scopes)


def test_native_scaffold_scope_flags_declare_genie_and_vector_search(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_is_inside_framework_repo", lambda _: False)
    result = CliRunner().invoke(cli.main, ["agents", "scaffold", "orders", "--here", "--dir", str(tmp_path),
                                           "--template", "data", "--catalog", "samples", "--schema", "nyctaxi",
                                           "--no-interactive", "--genie", "--vector-search"])
    assert result.exit_code == 0, result.output
    manifest = tmp_path / "orders" / "agent.toml"
    verify(Artifact(str(manifest), min_bytes=60, must_contain='"vector-search"'))
    assert _declared_user_scopes(tmp_path / "orders") == ["ai-gateway", "genie", "sql", "vector-search"]


def test_native_scaffold_without_scope_flags_keeps_the_plan_scopes(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_is_inside_framework_repo", lambda _: False)
    result = CliRunner().invoke(cli.main, ["agents", "scaffold", "orders", "--here", "--dir", str(tmp_path),
                                           "--template", "data", "--catalog", "samples", "--schema", "nyctaxi",
                                           "--no-interactive"])
    assert result.exit_code == 0, result.output
    assert _declared_user_scopes(tmp_path / "orders") == ["ai-gateway", "sql"]


def test_scope_flags_require_the_native_runtime(tmp_path):
    result = CliRunner().invoke(cli.main, ["agents", "scaffold", "orders", "--here", "--dir", str(tmp_path),
                                           "--template", "base", "--no-interactive",
                                           "--runtime", "responses_agent", "--genie"])
    assert result.exit_code != 0 and "durable_agent_server" in result.output
    assert not (tmp_path / "orders" / "agent.py").exists()


# --- agent-bricks- name budget (#1333) ---------------------------------------


def test_agent_bricks_app_name_prefixes_once():
    from apx_agent._agentbricks_deploy import agent_bricks_app_name

    assert agent_bricks_app_name("apx-pixels-agent") == "agent-bricks-apx-pixels-agent"
    assert agent_bricks_app_name("agent-bricks-apx-pixels-agent") == "agent-bricks-apx-pixels-agent"


def test_native_scaffold_shows_remaining_name_budget(tmp_path):
    result = CliRunner().invoke(cli.main, ["agents", "scaffold", "apx-pixels-agent", "--here", "--dir",
                                           str(tmp_path), "--template", "base", "--no-interactive"])
    assert result.exit_code == 0, result.output
    assert "apx-pixels-agent deploys as agent-bricks-apx-pixels-agent" in result.output
    assert "29/30 characters used, 1 remaining" in result.output
    assert "Warning" not in result.output


def test_native_scaffold_at_name_budget_boundary_does_not_warn(tmp_path):
    name = "a" * 17  # agent-bricks- + 17 = exactly the 30-character limit
    result = CliRunner().invoke(cli.main, ["agents", "scaffold", name, "--here", "--dir",
                                           str(tmp_path), "--template", "base", "--no-interactive"])
    assert result.exit_code == 0, result.output
    assert "30/30 characters used, 0 remaining" in result.output
    assert "Warning" not in result.output


def test_native_scaffold_over_name_budget_warns_but_scaffolds(tmp_path):
    name = "a" * 18  # deploys as 31 characters — one over the limit
    result = CliRunner().invoke(cli.main, ["agents", "scaffold", name, "--here", "--dir",
                                           str(tmp_path), "--template", "base", "--no-interactive"])
    assert result.exit_code == 0, result.output
    assert f"Warning: agent-bricks-{name} is 31 characters — over the 30-character Apps limit" in result.output
    assert "17 characters for the declared name" in result.output
    verify(Artifact(str(tmp_path / name / "agent.py"), min_bytes=40, must_contain="target='durable_agent_server'"))




# --- default model (#955) ---------------------------------------------------


def test_pick_default_model_takes_the_first_served_candidate(monkeypatch):
    first, second = cli._DEFAULT_MODEL_CANDIDATES[:2]
    monkeypatch.setattr(cli, "_make_scaffold_workspace_client", lambda profile: object())
    probed: list[str] = []

    def probe(ws, name):
        probed.append(name)
        return "served" if name == second else "403 PERMISSION_DENIED"

    monkeypatch.setattr(cli, "_probe_model", probe)
    assert cli._pick_default_model("p") == second
    assert probed == [first, second]  # stops at the first served candidate
    monkeypatch.setattr(cli, "_probe_model", lambda ws, name: "404 NOT_FOUND")
    assert cli._pick_default_model("p") == first  # nothing served: first candidate


def test_pick_default_model_without_a_workspace_is_the_first_candidate(monkeypatch):
    def unreachable(profile):
        raise RuntimeError("host does not resolve")

    monkeypatch.setattr(cli, "_make_scaffold_workspace_client", unreachable)
    assert cli._pick_default_model("p") == cli._DEFAULT_MODEL_CANDIDATES[0]


@pytest.mark.parametrize("profile", [None, "p"])
def test_native_scaffold_writes_the_picked_model(tmp_path, monkeypatch, profile):
    """Only an explicit --profile probes; without one no network call is made."""
    picked: list[str | None] = []

    def pick(p):
        picked.append(p)
        return "system.ai.claude-opus-4-7"

    monkeypatch.setattr(cli, "_pick_default_model", pick)
    args = ["agents", "scaffold", "orders", "--here", "--dir", str(tmp_path), "--template", "base",
            "--no-interactive"] + (["--profile", profile] if profile else [])
    result = CliRunner().invoke(cli.main, args)
    assert result.exit_code == 0, result.output
    from apx_agent._inspection import static_agent_setting

    model = static_agent_setting(tmp_path / "orders" / "agent.py", "model")
    if profile:
        assert (picked, model) == (["p"], "system.ai.claude-opus-4-7")
    else:
        assert (picked, model) == ([], cli._DEFAULT_MODEL_CANDIDATES[0])
