"""Focused tests for the shared runtime model-override lookup (_model_override)."""

import pytest

import apx_agent._model_override as model_override
from apx_agent._model_override import _resolve_model


@pytest.mark.parametrize(("override", "expected"), [("hot-swap-model", "hot-swap-model"),
                                                    (None, "compile-time-model"),
                                                    ("", "compile-time-model")])
def test_the_shared_model_override_lookup(override: str | None, expected: str,
                                          monkeypatch: pytest.MonkeyPatch) -> None:
    # Set and non-empty wins; unset or empty falls back to the compile-time model.
    if override is None:
        monkeypatch.delenv("APX_AGENT_MODEL_OVERRIDE", raising=False)
    else:
        monkeypatch.setenv("APX_AGENT_MODEL_OVERRIDE", override)
    assert _resolve_model("compile-time-model") == expected


def test_the_responses_host_binds_the_shared_lookup() -> None:
    # One definition: the responses host's module-level name is the shared helper itself.
    from apx_agent import _responses_agent

    assert _responses_agent._resolve_model is model_override._resolve_model
