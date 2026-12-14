"""Proof of concept for #1408: an apx ``LlmAgent`` with a tool running inside a Databricks Sandbox.

Findings doc: ``docs/design/sandbox-agent-host.md``.

Setup inside a sandbox (the managed image ships ``uv`` but no ``pip``)::

    uv venv ~/venv
    uv pip install --python ~/venv/bin/python apx-agent 'mlflow[databricks]>=3.14'

Run (anywhere, no model endpoint needed — the model is a fake)::

    ~/venv/bin/python sandbox-agent-host-poc.py
    ~/venv/bin/python sandbox-agent-host-poc.py --with-mlflow /Users/<you>/apx-sandbox-poc

What it shows:

1. ``apx-agent`` installs and an ``LlmAgent`` with a tool runs a full
   model -> tool -> model turn in the sandbox.
2. The sandbox's provisioned ``DEFAULT`` profile resolves to the sandbox's
   identity — the user who created the sandbox for SDK/CLI-created sandboxes
   (public docs), so a tool that takes no explicit client still acts as that
   identity.
3. With ``--with-mlflow``, the agent turn runs under ``mlflow.langchain.autolog()``
   and the trace is read back from the workspace's MLflow tracking server with
   ``mlflow.search_traces`` — the write and read path evals use.

The fake-model seam (patching ``apx_agent._compile._build_chat_databricks`` with a
``GenericFakeChatModel``) is the same one the apx-agent test suite uses. With a real
serving endpoint reachable from the sandbox, drop the patch and pass the endpoint
name in ``AgentConfig``/``apx.toml`` instead.
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

import apx_agent._compile as _compile
from apx_agent import Agent, Message


class _ScriptedModel(GenericFakeChatModel):
    """Queue-driven chat model; ``bind_tools`` returns self so tool schemas attach."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self


def add(a: int, b: int) -> int:
    """Add two integers and return the sum."""
    return a + b


class _State:
    """Minimal app.state stand-in: no agent_context, no pinned workspace client."""

    workspace_client = None


class _App:
    state = _State()


class _Request:
    """Duck-typed stand-in for the served FastAPI request: no OBO header."""

    headers: dict[str, str] = {}
    app = _App()


def _install_fake_model() -> None:
    scripted = _ScriptedModel(
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[{"name": "add", "args": {"a": 2, "b": 40}, "id": "call-1"}],
                ),
                AIMessage(content="The sum is 42."),
            ]
        )
    )

    def factory(endpoint: str, *, temperature: Any = None, max_tokens: Any = None) -> Any:
        return scripted

    _compile._build_chat_databricks = factory  # same seam the apx tests monkeypatch


async def _run_turn() -> str:
    agent = Agent(
        name="sandbox-poc",
        instructions="You are a calculator. Always use the add tool for arithmetic.",
        tools=[add],
    )
    return await agent.run([Message(role="user", content="What is 2 + 40?")], _Request())


def _print_identity() -> None:
    from databricks.sdk import WorkspaceClient

    me = WorkspaceClient().current_user.me()
    print(f"databricks identity (DEFAULT profile): {me.user_name}")


def _trace_turn(experiment: str) -> None:
    import mlflow

    mlflow.set_tracking_uri("databricks")
    mlflow.set_experiment(experiment)
    mlflow.langchain.autolog()
    text = asyncio.run(_run_turn())
    print(f"agent output (traced): {text}")
    # Trace export is async; flush before reading back or the search races the queue.
    mlflow.flush_trace_async_logging()
    traces = mlflow.search_traces(locations=[mlflow.get_experiment_by_name(experiment).experiment_id])
    print(f"traces read back from experiment {experiment!r}: {len(traces)}")


def main() -> None:
    _install_fake_model()
    _print_identity()
    if "--with-mlflow" in sys.argv:
        _trace_turn(sys.argv[sys.argv.index("--with-mlflow") + 1])
        return
    print(f"agent output: {asyncio.run(_run_turn())}")


if __name__ == "__main__":
    main()
