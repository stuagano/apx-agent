"""Tests for the /invocations FastAPI endpoint (the app serves /invocations;
there is no separate /responses route — the Responses input shape is answered
on /invocations, #438)."""
from fastapi.testclient import TestClient


def _stub_create_app_startup(monkeypatch):
    """Neutralize the network-touching lifespan steps, per the repo pattern."""
    import apx_agent._wiring as wiring

    async def _no_mcp(*_args, **_kwargs):
        from contextlib import nullcontext

        return nullcontext()

    monkeypatch.setattr(wiring, "_make_workspace_client", lambda: None)
    monkeypatch.setattr(wiring, "_setup_mcp", _no_mcp)
    monkeypatch.setattr(
        "apx_agent._mlflow_tracing.autolog_if_env", lambda: None, raising=False,
    )
    monkeypatch.setattr(
        "apx_agent._trace_store.install_capture_processor_at_startup",
        lambda: None,
        raising=False,
    )


def test_invocations_rejects_a_body_with_no_messages_or_input(monkeypatch):
    """A malformed body (neither 'messages' nor 'input') is a loud 422, never
    a silently-empty conversation."""
    _stub_create_app_startup(monkeypatch)
    from app import app

    # The TestClient context runs the lifespan, which mounts /invocations.
    with TestClient(app) as client:
        response = client.post(
            "/invocations",
            json={},
            headers={"Authorization": "Bearer fake-token"},
        )

    assert response.status_code == 422
