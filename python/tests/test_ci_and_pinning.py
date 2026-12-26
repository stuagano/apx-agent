"""Tests for CI template rendering and framework pin comparison."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from apx_agent._ci_templates import (
    render_ci_files,
    render_github_workflows,
    render_gitlab_ci,
)
from apx_agent._meta import (
    PinComparison,
    compare_pinned_sha,
    read_pinned_framework_ref,
)


def test_render_github_workflows_has_four_files() -> None:
    files = render_github_workflows("demo_agent")
    assert set(files) == {
        "pr-to-main.yml",
        "pr-to-release.yml",
        "release-deploy-prod.yml",
        "preview-env.yml",
    }
    assert "apx-agent agents deploy --target apps --bundle-target staging" in files["pr-to-release.yml"]
    assert "apx-agent agents deploy --target apps --bundle-target prod" in files["release-deploy-prod.yml"]
    assert "environment:" in files["release-deploy-prod.yml"]
    # GitHub expressions must survive (no accidental .format() collision).
    assert "${{ github.workflow }}" in files["pr-to-main.yml"]
    assert "${{ secrets.DATABRICKS_HOST_STAGING }}" in files["pr-to-release.yml"]


def test_render_ci_files_github_paths() -> None:
    files = render_ci_files("demo_agent", "github")
    assert ".github/workflows/pr-to-main.yml" in files
    assert ".github/workflows/release-deploy-prod.yml" in files


def test_render_gitlab_ci_substitutes_app_name() -> None:
    body = render_gitlab_ci("demo_agent")
    assert "demo_agent" in body
    assert "__APP_NAME__" not in body
    assert "bundle-target staging" in body
    assert "when: manual" in body


# sha256 digests of the rendered CI files as captured before the shared
# step-block dedupe — pins the rendered bytes (whitespace included) so the
# shared bootstrap and profile blocks stay byte-identical.
_RENDERED_DIGESTS = {
    "pr-to-main.yml": "c31542a718f331a99a51f1781f35b9f09a61e8898b8f29dc74c3d2598ea7f40c",
    "pr-to-release.yml": "ec4add8a5f73722d4d8aa2426df275897f7ae8e7b48a6c9d6907e7d581f7d048",
    "release-deploy-prod.yml": "a1621770f23f8a5fdaa83b7a5311aad62400d1f90a9222dcda1999272b95077c",
    "preview-env.yml": "dd53aa61d479194ce9fee163321eca6e05eac3a27da0877abd51407d2718901f",
    ".gitlab-ci.yml": "c7da895f6b9acbae65adeee8b9f20da732554821cf5c33f9c60ae222b23d0440",
}


def test_rendered_ci_files_match_pre_refactor_output() -> None:
    digests = {
        name: hashlib.sha256(body.encode()).hexdigest()
        for name, body in render_github_workflows("demo_agent").items()
    }
    gitlab = render_gitlab_ci("demo_agent")
    digests[".gitlab-ci.yml"] = hashlib.sha256(gitlab.encode()).hexdigest()
    assert digests == _RENDERED_DIGESTS
    # render_ci_files returns the same bodies under repo-relative paths.
    assert render_ci_files("demo_agent", "github") == {
        f".github/workflows/{name}": body
        for name, body in render_github_workflows("demo_agent").items()
    }
    assert render_ci_files("demo_agent", "gitlab") == {".gitlab-ci.yml": gitlab}


def test_read_pinned_framework_ref_git_url(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        """\
[project]
name = "demo"
dependencies = [
  "apx-agent[eval] @ git+https://github.com/stuagano/apx-agent.git@abc1234#subdirectory=python",
  "mlflow>=3.0",
]
""",
        encoding="utf-8",
    )
    assert read_pinned_framework_ref(pyproject) == "abc1234"


def test_read_pinned_framework_ref_absent(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        """\
[project]
name = "demo"
dependencies = ["mlflow>=3.0"]
""",
        encoding="utf-8",
    )
    assert read_pinned_framework_ref(pyproject) is None


def test_compare_pinned_sha_skips_without_git_pin(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        """\
[project]
name = "demo"
dependencies = ["apx-agent[eval]"]
""",
        encoding="utf-8",
    )
    result = compare_pinned_sha(tmp_path)
    assert isinstance(result, PinComparison)
    assert result.skipped is True
    assert result.matches is True


def test_compare_pinned_sha_mismatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "pyproject.toml").write_text(
        """\
[project]
name = "demo"
dependencies = [
  "apx-agent[eval] @ git+https://github.com/stuagano/apx-agent.git@aaaa1111#subdirectory=python",
]
""",
        encoding="utf-8",
    )
    from apx_agent import _meta

    monkeypatch.setattr(
        _meta,
        "discover_framework_sha",
        lambda: _meta.DiscoveryResult(
            sha="bbbb2222cccccccc",
            requested_ref="bbbb2222cccccccc",
            reason="",
        ),
    )
    result = compare_pinned_sha(tmp_path)
    assert result.skipped is False
    assert result.matches is False
    assert "aaaa1111" in result.message
    assert "bbbb2222" in result.message
