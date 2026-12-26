"""Eval bridge — run Mosaic AI Agent Evaluation against apx-agent agents.

Three entry points:

  * ``app_predict_fn(url, token)`` — returns a predict function that drives
    a *deployed* Databricks App over HTTP. Use when you want to evaluate
    the production endpoint as-is (auth, network, gateway all in the loop).

  * ``evaluate(agent, model, evalset, ...)`` — compiles the agent
    in-process and runs eval against the compiled ChatAgent directly. No
    HTTP, no deploy. Used for fast feedback during agent authoring and CI.

  * ``eval_against_endpoint(endpoint_url, evalset, ...)`` — same surface as
    ``evaluate()`` but routes every case through a deployed Databricks App's
    ``/invocations`` endpoint. Streams by default to avoid proxy timeouts on
    long pipelines. Pairs with ``apx-agent eval --endpoint-url <url>``.
"""

from __future__ import annotations

import json as _json
import logging
import os as _os
import subprocess as _subprocess
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ._resolved_versions import ResolvedVersion, resolved_versions, tag_run

if TYPE_CHECKING:
    from ._agents import BaseAgent

# Top-level import so tests can monkeypatch it. Falls back to a lazy import
# stub when mlflow (eval extra) isn't installed — the evaluate function
# raises a friendlier error in that case.
try:
    from ._chat_agent import compile_to_chat_agent
except ImportError:  # pragma: no cover — defensive
    compile_to_chat_agent = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


def _extract_non_stream_text(data: Any) -> str:
    """Pull the final assistant text out of a ResponsesAgent envelope.

    ``data["output"]`` is the full event list (function calls and outputs
    interleaved with assistant messages). The *last* item carrying message
    text is the agent's final answer; ``output[0]`` is often the first tool
    call or opening narration and judging it scores a near-empty response.
    Untyped items are treated as messages to stay compatible with older
    envelopes and test fixtures. Falls back to the raw payload if the shape
    is unexpected.
    """
    if isinstance(data, dict):
        for item in reversed(data.get("output") or []):
            if not isinstance(item, dict):
                continue
            if item.get("type") not in (None, "message"):
                continue
            for part in item.get("content") or []:
                if isinstance(part, dict) and part.get("text"):
                    return str(part["text"])
    return str(data)


def _durable_answer(base: str, messages: list[dict[str, Any]], headers: dict[str, str], timeout: float) -> str:
    """Ask a DurableAgentServer App, which serves ``/api/invocations`` (#980).

    Called after ``/invocations`` 404s. Same origin as the caller's own URL, so
    the bearer token goes nowhere new. Durable input takes user text only.
    """
    import uuid

    import httpx

    from ._remote import _durable_reply

    turns = [m for m in messages if m.get("role") == "user" and isinstance(m.get("content"), str)]
    response = httpx.post(
        f"{base}/api/invocations",
        json={"id": str(uuid.uuid4()), "session_id": uuid.uuid4().hex, "input": turns},
        headers=headers, timeout=timeout,
    )
    response.raise_for_status()
    replies = _durable_reply(response.json())["messages"]
    return replies[-1]["content"] if replies else ""


def app_predict_fn(url: str, token: str | None = None) -> Callable[[dict[str, Any]], str]:
    """Return a predict function for mlflow.genai.evaluate().

    ``token`` is a Databricks personal access token or OBO token used to
    authenticate against the deployed Databricks App. When omitted, no
    Authorization header is sent (suitable for local dev or public endpoints).

    Example::

        from apx_agent import app_predict_fn

        predict = app_predict_fn(
            "https://my-agent.my-workspace.databricksapps.com",
            token=dbutils.secrets.get("my-scope", "pat"),
        )
        results = mlflow.genai.evaluate(
            data=eval_dataset,
            predict_fn=predict,
            scorers=[correctness_scorer],
        )

    The predict function accepts a dict with a "messages" key (list of message
    dicts) or a plain string, posts to the agent's /invocations endpoint, and
    returns the response text.
    """
    import httpx

    base = url.rstrip("/")
    headers = {"Authorization": f"Bearer {token}"} if token else {}

    def predict(inputs: dict[str, Any]) -> str:
        if isinstance(inputs, str):
            messages = [{"role": "user", "content": inputs}]
        else:
            messages = inputs.get("messages") or [
                {"role": "user", "content": str(inputs.get("input", inputs))}
            ]

        response = httpx.post(
            f"{base}/invocations",
            json={"input": messages},
            headers=headers,
            timeout=120.0,
        )
        if response.status_code == 404:
            return _durable_answer(base, messages, headers, 120.0)
        response.raise_for_status()
        data = response.json()
        return _extract_non_stream_text(data)

    return predict


# ---------------------------------------------------------------------------
# Local evaluation — compile + run in-process
# ---------------------------------------------------------------------------


def _extract_messages(inputs: Any) -> list[dict[str, Any]]:
    """Normalise mlflow.genai eval inputs to a list of message dicts.

    Eval datasets vary: some have ``request``, some have ``input``, some
    have ``messages``, some are bare strings. This pulls the user prompt
    out without forcing the dataset shape.
    """
    if isinstance(inputs, str):
        return [{"role": "user", "content": inputs}]
    if isinstance(inputs, dict):
        if "messages" in inputs and isinstance(inputs["messages"], list):
            return inputs["messages"]
        for key in ("request", "input", "prompt", "query", "question"):
            if key in inputs and inputs[key] is not None:
                return [{"role": "user", "content": str(inputs[key])}]
        return [{"role": "user", "content": str(inputs)}]
    return [{"role": "user", "content": str(inputs)}]


def _extract_response_text(response: Any) -> str:
    """Pull the final assistant message text out of a ChatAgentResponse."""
    messages = getattr(response, "messages", None) or []
    # Prefer the final assistant message that actually has text content.
    for msg in reversed(messages):
        if getattr(msg, "role", None) == "assistant":
            content = getattr(msg, "content", None)
            if content:
                return str(content)
    # Fallback: the agent terminated on a tool call with no assistant text — e.g.
    # a LoopAgent ending via finish_loop, whose handler returns the result as the
    # tool message ("Signal that the iterative task is complete and return the
    # final result"). Surface the most recent tool output instead of dropping to
    # "" (which eval scores as a silent failure). See issue #264.
    for msg in reversed(messages):
        if getattr(msg, "role", None) == "tool":
            content = getattr(msg, "content", None)
            if content:
                return str(content)
    return ""


def _normalize_evalset(evalset: Any) -> Any:
    """Normalise evalset rows so single- and double-nested ``inputs`` both work.

    ``evaluate`` builds the in-process predict as ``_predict(inputs)`` — the
    parameter is named ``inputs``. ``mlflow.genai.evaluate`` therefore requires
    each row's ``inputs`` dict to be keyed by the predict param name, i.e.
    double-nested::

        {"inputs": {"inputs": {"question": "..."}}, "expectations": {...}}

    But the docs and ``examples/data-triage-agent/eval/eval_dataset.py`` show the
    single-nested form::

        {"inputs": {"question": "..."}, "expectations": {...}}

    This wraps the single-nested form into the double-nested shape mlflow needs,
    while leaving the already-wrapped form untouched (idempotent). Only list-of-
    dicts evalsets are touched; DataFrames, paths/URIs, and other shapes pass
    through unchanged so nothing else breaks.
    """
    if not isinstance(evalset, list):
        return evalset
    normalized: list[Any] = []
    for row in evalset:
        if not isinstance(row, dict) or "inputs" not in row:
            normalized.append(row)
            continue
        row_inputs = row["inputs"]
        already_wrapped = isinstance(row_inputs, dict) and set(row_inputs) == {"inputs"}
        if already_wrapped:
            normalized.append(row)
        else:
            normalized.append({**row, "inputs": {"inputs": row_inputs}})
    return normalized


_OUTPUT_COLUMN_CANDIDATES = ("outputs", "response", "predictions")


def _count_empty_predictions(result: Any) -> int | None:
    """Count eval rows whose predicted output is None/empty.

    Under MLflow's parallel eval harness, some predictions come back None on
    transient FMAPI/warehouse failures (sequential runs succeed). The mean
    score then reads as a bad agent when it's really a concurrency artifact.
    Surfacing the empty-prediction count lets users tell the two apart.

    Looks at ``result.result_df`` (a pandas DataFrame) and inspects the first
    of ``outputs`` / ``response`` / ``predictions`` that's present. Returns the
    number of empty rows, or ``None`` when there's no result_df or none of the
    candidate columns exist (caller skips the warning gracefully).
    """
    import math

    result_df = getattr(result, "result_df", None)
    if result_df is None:
        return None

    columns = getattr(result_df, "columns", None)
    if columns is None:
        return None

    column = None
    for candidate in _OUTPUT_COLUMN_CANDIDATES:
        if candidate in columns:
            column = candidate
            break
    if column is None:
        return None

    empty = 0
    for value in result_df[column]:
        if value is None:
            empty += 1
        elif isinstance(value, float) and math.isnan(value):
            empty += 1
        elif isinstance(value, str) and not value.strip():
            empty += 1
    return empty


def _default_scorers(model: str | None = None) -> list[Any]:
    """Return a sensible default scorer bundle from Mosaic AI Agent Evaluation.

    Imported lazily so the eval extra is only required when actually
    running evaluation, not at apx-agent import time. Falls back to an
    empty list if the scorer classes aren't available in the installed
    mlflow version.

    ``model`` optionally overrides the LLM judge backing each scorer. The
    default judge (via MLflow's ``get_default_model()``) is
    ``openai:/gpt-4.1-mini``, which needs ``OPENAI_API_KEY``. Pass
    ``"databricks"`` to use the workspace default Databricks judge, or a
    ``"<provider>:/<model>"`` URI (e.g. ``"databricks:/databricks-claude-sonnet-4-6"``)
    to point the judge at a specific Databricks/Anthropic model. When
    ``None``, the scorer's own default applies (unchanged behaviour).
    """
    scorers: list[Any] = []
    try:
        from mlflow.genai.scorers import Correctness, RelevanceToQuery, Safety  # type: ignore[attr-defined]
        if model is not None:
            scorers.extend([Correctness(model=model), RelevanceToQuery(model=model), Safety(model=model)])
        else:
            scorers.extend([Correctness(), RelevanceToQuery(), Safety()])
    except Exception:
        logger.warning(
            "mlflow.genai.scorers.Correctness / RelevanceToQuery / Safety not available; "
            "callers should pass scorers=... explicitly."
        )
    return scorers


def clears_scorers(
    *,
    model: str | None = None,
    guidelines: str | None = None,
    include_tool_calls: bool = True,
) -> list[Any]:
    """Return the full applicable CLEARS scorer set (opt-in via ``scorers=``).

    CLEARS is Databricks' agent-quality rubric — Correctness, Latency,
    Execution, Adherence, Relevance, Safety. This helper returns the maximal
    set that is runnable as-is:

      * Always: ``Correctness`` (C), ``RelevanceToQuery`` (R), ``Safety`` (S),
        and — when ``include_tool_calls`` — ``ToolCallCorrectness`` (E).
      * ``Guidelines`` (A) ONLY when ``guidelines`` text is passed:
        ``Guidelines()`` raises without it, so it cannot be added
        unconditionally. Supply the adherence rules to activate the A
        dimension.

    Latency (L) is trace-derived, not a scorer, so it is not returned; read
    it from the run's trace timing.

    ``model`` backs the LLM-judge scorers (C, R, S, Guidelines). It is NOT
    applied to ``ToolCallCorrectness``, which is a deterministic check, not a
    judge.

    Pass the result via the existing override, e.g.::

        evaluate(..., scorers=clears_scorers(guidelines="Be concise."))

    Falls back to a partial/empty list with a warning if the scorer classes
    aren't available in the installed mlflow (same as ``_default_scorers``).
    """
    scorers: list[Any] = []
    try:
        from mlflow.genai.scorers import (  # type: ignore[attr-defined]
            Correctness,
            Guidelines,
            RelevanceToQuery,
            Safety,
            ToolCallCorrectness,
        )
        if model is not None:
            scorers.extend([Correctness(model=model), RelevanceToQuery(model=model), Safety(model=model)])
        else:
            scorers.extend([Correctness(), RelevanceToQuery(), Safety()])
        if guidelines is not None:
            scorers.append(
                Guidelines(guidelines=guidelines, model=model) if model is not None
                else Guidelines(guidelines=guidelines)
            )
        if include_tool_calls:
            # pyright reads ``name`` as required on this one scorer; at runtime it
            # defaults to "tool_call_correctness" (``is_required()`` is False), so
            # the bare call is correct. Same false-positive class as the
            # ``registered_models.list()`` ignores in _topology.py / cli.py.
            scorers.append(ToolCallCorrectness())  # type: ignore[call-arg]
    except Exception:
        logger.warning(
            "mlflow.genai CLEARS scorers not available; "
            "callers should pass scorers=... explicitly."
        )
    return scorers


# id(judge) -> (judge, version). The judge is held so its id is not reused.
# ponytail: judges are few and live as long as the process; nothing evicts them.
_JUDGE_PROMPTS: dict[int, tuple[Any, ResolvedVersion]] = {}


def pinned_judge(
    name: str,
    uri: str,
    *,
    model: str | None = None,
    loader: Callable[[str], Any] | None = None,
    **judge_kwargs: Any,
) -> Any:
    """``mlflow.genai.judges.make_judge`` with instructions from a pinned Prompt Registry version.

    ``uri`` must be an exact ``prompts:/catalog.schema.name/<version>``; an
    ``@alias`` raises. ``evaluate`` and ``eval_against_endpoint`` record the
    version on their run as ``apx.judge_prompt.key`` (the judge name) /
    ``.uri`` / ``.version`` and link it with MLflow's native prompt-to-run
    link. ``loader`` replaces ``mlflow.genai.load_prompt`` in tests. Other
    keyword arguments go to ``make_judge``.
    """
    from mlflow.genai.judges import make_judge

    from ._prompt_pins import load_prompt_uri

    loaded = load_prompt_uri(name, uri, loader=loader)
    if model is not None:
        judge_kwargs["model"] = model
    judge = make_judge(name=name, instructions=loaded.template, **judge_kwargs)
    version = ResolvedVersion(kind="judge_prompt", key=name, name=loaded.name, uri=loaded.uri, version=str(loaded.version))
    _JUDGE_PROMPTS[id(judge)] = (judge, version)
    return judge


def _judge_versions(scorers: list[Any]) -> list[ResolvedVersion]:
    """Pinned prompt versions behind the ``pinned_judge`` judges in ``scorers``."""
    found: list[ResolvedVersion] = []
    for scorer in scorers:
        entry = _JUDGE_PROMPTS.get(id(scorer))
        if entry is not None:
            found.append(entry[1])
    return found


def _evaluate_versioned(mlflow: Any, versions: list[ResolvedVersion], **evaluate_kwargs: Any) -> Any:
    """``mlflow.genai.evaluate`` inside a run that records ``versions``.

    ``mlflow.genai.evaluate`` keeps an already active run, so tags and prompt
    links set first land on the eval run. A run opened here is closed here.
    """
    if not versions:
        return mlflow.genai.evaluate(**evaluate_kwargs)  # type: ignore[attr-defined]
    opened = mlflow.active_run() is None
    run = mlflow.start_run() if opened else mlflow.active_run()
    try:
        tag_run(run.info.run_id, versions)
        return mlflow.genai.evaluate(**evaluate_kwargs)  # type: ignore[attr-defined]
    finally:
        if opened:
            mlflow.end_run()


def _mlflow_eval_bootstrap(caller: str, experiment: str | None, *, databricks_hint: bool = False) -> Any:
    """Import mlflow and select ``experiment`` — the bootstrap both eval entry points share.

    ``databricks_hint`` adds the workspace-path guidance to a failed
    ``set_experiment``; only :func:`evaluate` carries it.
    """
    try:
        import mlflow
    except ImportError as e:  # pragma: no cover — exercised only without extra
        raise ImportError(
            f"{caller} requires mlflow. Install with: pip install 'apx-agent[eval]'"
        ) from e

    if experiment:
        try:
            mlflow.set_experiment(experiment)
        except Exception as e:
            message = f"mlflow.set_experiment({experiment!r}) failed: {e}."
            if databricks_hint:
                message += (
                    " For Databricks-hosted MLflow, experiment names are workspace "
                    "paths (e.g. '/Users/you@company.com/agents/my_agent')."
                )
            raise RuntimeError(message) from e
    return mlflow


def _eval_with_recorded_versions(
    mlflow: Any,
    *,
    scorers: list[Any] | None,
    judge_model: str | None,
    data: Any,
    predict_fn: Any,
    **mlflow_kwargs: Any,
) -> Any:
    """Resolve default scorers and dispatch with resolved + pinned-judge versions recorded."""
    eval_scorers = scorers if scorers is not None else _default_scorers(judge_model)
    return _evaluate_versioned(
        mlflow,
        resolved_versions() + _judge_versions(eval_scorers),
        data=data,
        predict_fn=predict_fn,
        scorers=eval_scorers,
        **mlflow_kwargs,
    )


def evaluate(
    agent: "BaseAgent",
    *,
    model: str,
    evalset: Any,
    scorers: list[Any] | None = None,
    judge_model: str | None = None,
    user_token: str | None = None,
    workspace_host: str | None = None,
    experiment: str | None = None,
    **mlflow_kwargs: Any,
) -> Any:
    """Run Mosaic AI Agent Evaluation against an apx-agent locally.

    Compiles ``agent`` to a ChatAgent once and dispatches each evalset
    entry through the compiled graph in-process. No deployment, no HTTP
    roundtrips — fast feedback during authoring and CI.

    Args:
        agent: The apx-agent ``BaseAgent`` to evaluate.
        model: Databricks serving endpoint name for the LLM.
        evalset: Eval dataset. Accepts anything ``mlflow.genai.evaluate``
            accepts: a pandas DataFrame, a list of dicts, a path/URI to a
            CSV/JSON/Parquet/MLflow dataset, etc. The wrapper tolerates
            varied column names (``request`` / ``input`` / ``prompt`` /
            ``messages``) when extracting the user prompt.
        scorers: List of Mosaic AI Agent Evaluation scorers to run.
            Defaults to ``[Correctness(), RelevanceToQuery()]`` when
            available in the installed mlflow.
        judge_model: Optional LLM judge override for the *default* scorers.
            Ignored when ``scorers`` is passed explicitly. The default judge
            needs ``OPENAI_API_KEY``; pass ``"databricks"`` or a
            ``"<provider>:/<model>"`` URI to use a Databricks/Anthropic judge
            instead.
        user_token: Optional OBO token. When provided, every evaluated
            request runs as that user — the compiled graph's tools see
            the user's UC grants. When omitted, evaluation runs as the
            default workspace identity (SP via env vars, or CLI auth).
        workspace_host: Optional workspace host for the OBO token. Required
            alongside ``user_token`` if ``DATABRICKS_HOST`` isn't in the
            environment.
        experiment: Optional MLflow experiment name (path or numeric id).
            When set, ``mlflow.set_experiment(experiment)`` is called
            before the eval run so results land in that experiment.
        **mlflow_kwargs: Forwarded verbatim to ``mlflow.genai.evaluate``.

    Returns:
        Whatever ``mlflow.genai.evaluate`` returns (typically a
        ``mlflow.models.EvaluationResult``).

    Requires the ``eval`` extra (mlflow)::

        pip install 'apx-agent[eval]'
    """
    mlflow = _mlflow_eval_bootstrap("evaluate", experiment, databricks_hint=True)

    if compile_to_chat_agent is None:
        raise ImportError(
            "evaluate requires mlflow (eval extra). "
            "Install with: pip install 'apx-agent[eval]'"
        )

    from pathlib import Path

    from ._prompt_pins import apply_pinned_prompts

    apply_pinned_prompts(agent, Path.cwd())
    chat_agent = compile_to_chat_agent(agent, model=model)

    custom_inputs: dict[str, Any] | None = None
    if user_token:
        custom_inputs = {"user_token": user_token}
        if workspace_host:
            custom_inputs["workspace_host"] = workspace_host

    def _predict(inputs: Any = None, **fields: Any) -> str:
        from mlflow.types.agent import ChatAgentMessage

        # mlflow calls predict_fn(**row_inputs): a managed dataset row
        # {"question": ...} arrives as fields, not as ``inputs``.
        msg_dicts = _extract_messages(fields if inputs is None else inputs)
        chat_messages = [
            ChatAgentMessage(
                role=m.get("role", "user"),
                content=m.get("content", ""),
                id=m.get("id"),
            )
            for m in msg_dicts
        ]
        response = chat_agent.predict(chat_messages, custom_inputs=custom_inputs)
        return _extract_response_text(response)

    return _eval_with_recorded_versions(
        mlflow,
        scorers=scorers,
        judge_model=judge_model,
        data=_normalize_evalset(evalset),
        predict_fn=_predict,
        **mlflow_kwargs,
    )


# ---------------------------------------------------------------------------
# HTTP-endpoint evaluation — drive a deployed Databricks App via /invocations
# ---------------------------------------------------------------------------


def _extract_question(inputs: Any) -> str:
    """Pull a single user prompt out of varied eval-row shapes.

    Accepts: bare strings, ``{"question": ...}``, ``{"request": ...}``,
    ``{"input": ...}``, ``{"prompt": ...}``, ``{"query": ...}``, or
    ``{"messages": [...]}`` (uses the last user message).
    """
    if isinstance(inputs, str):
        return inputs
    if isinstance(inputs, dict):
        if "messages" in inputs and isinstance(inputs["messages"], list):
            for msg in reversed(inputs["messages"]):
                if isinstance(msg, dict) and msg.get("role") == "user":
                    return str(msg.get("content", ""))
            return str(inputs["messages"])
        for key in ("question", "request", "input", "prompt", "query"):
            if key in inputs and inputs[key] is not None:
                return str(inputs[key])
        return str(inputs)
    return str(inputs)


def _resolve_endpoint_token(
    token: str | None = None,
    *,
    profile: str | None = None,
) -> str:
    """Resolve a Databricks bearer token for the endpoint call.

    Fallback chain:

      1. Explicit ``token`` argument.
      2. ``DATABRICKS_TOKEN`` env var.
      3. ``databricks auth token --profile <profile>`` via subprocess, where
         ``<profile>`` is the explicit ``profile`` arg or
         ``$DATABRICKS_CONFIG_PROFILE``.

    Raises ``RuntimeError`` with an actionable message if none of the above
    yield a token.
    """
    if token:
        return token
    env_token = _os.environ.get("DATABRICKS_TOKEN")
    if env_token:
        return env_token
    resolved_profile = profile or _os.environ.get("DATABRICKS_CONFIG_PROFILE")
    if resolved_profile:
        try:
            result = _subprocess.run(
                ["databricks", "auth", "token", "--profile", resolved_profile],
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            )
        except (FileNotFoundError, _subprocess.CalledProcessError, _subprocess.TimeoutExpired) as e:
            raise RuntimeError(
                f"Could not resolve a Databricks token. The `databricks auth token "
                f"--profile {resolved_profile}` fallback failed: {e}. "
                "Pass `token=...` explicitly, set `DATABRICKS_TOKEN`, or fix the CLI profile."
            ) from e
        try:
            payload = _json.loads(result.stdout)
            access = payload.get("access_token")
            if access:
                return str(access)
        except _json.JSONDecodeError:
            pass
        raise RuntimeError(
            f"`databricks auth token --profile {resolved_profile}` did not return a "
            "parseable access_token. Pass `token=...` explicitly or set `DATABRICKS_TOKEN`."
        )
    raise RuntimeError(
        "Could not resolve a Databricks token for the endpoint. Tried: "
        "explicit `token=...`, $DATABRICKS_TOKEN, and `databricks auth token` "
        "(no $DATABRICKS_CONFIG_PROFILE set). Pass one of these."
    )


def endpoint_predict_fn(
    endpoint_url: str,
    *,
    token: str | None = None,
    profile: str | None = None,
    stream: bool = True,
    timeout: float = 300.0,
) -> Callable[[Any], str]:
    """Return a predict function that POSTs to a deployed App's ``/invocations``.

    Mirrors the pattern from ``examples/data-triage-agent/eval/eval_dataset.py``.
    When ``stream=True`` (the default) the predict function consumes the
    server-sent-events stream and accumulates ``text`` chunks. When
    ``stream=False`` it expects a single JSON body and extracts the response
    text from the standard ResponsesAgent envelope.

    ``token`` resolves via the fallback chain in :func:`_resolve_endpoint_token`.
    """
    resolved_token = _resolve_endpoint_token(token, profile=profile)
    base = endpoint_url.rstrip("/")
    url = f"{base}/invocations"
    headers = {
        "Authorization": f"Bearer {resolved_token}",
        "Content-Type": "application/json",
    }

    def predict(inputs: Any = None, **fields: Any) -> str:
        import urllib.error
        import urllib.request

        question = _extract_question(fields if inputs is None else inputs)
        try:
            return _predict_responses(question)
        except urllib.error.HTTPError as err:
            if err.code != 404:
                raise
            return _durable_answer(base, [{"role": "user", "content": question}], headers, timeout)

    def _predict_responses(question: str) -> str:
        import urllib.request

        # ``/invocations`` (ResponsesAgent) takes the list form of ``input``.
        body = _json.dumps(
            {"input": [{"role": "user", "content": question}], "stream": stream}
        ).encode()
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")

        if stream:
            full_text = ""
            completed = None
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                for raw_line in resp:
                    line = raw_line.decode("utf-8").strip()
                    if not line.startswith("data: "):
                        continue
                    try:
                        chunk = _json.loads(line[6:])
                    except (_json.JSONDecodeError, TypeError):
                        continue
                    if not isinstance(chunk, dict):
                        continue
                    if chunk.get("type") == "response.completed" and isinstance(chunk.get("response"), dict):
                        completed = chunk["response"]
                    text = chunk.get("text") or chunk.get("delta") or ""
                    if text:
                        full_text += text
            if completed is not None:
                return _extract_non_stream_text(completed)
            return full_text

        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = _json.loads(resp.read().decode("utf-8"))
        return _extract_non_stream_text(data)

    return predict


def eval_against_endpoint(
    endpoint_url: str,
    evalset: Any,
    *,
    token: str | None = None,
    profile: str | None = None,
    scorers: list[Any] | None = None,
    experiment: str | None = None,
    stream: bool = True,
    timeout: float = 300.0,
    **mlflow_kwargs: Any,
) -> Any:
    """Run ``mlflow.genai.evaluate`` against a deployed apx-agent endpoint.

    Drives each evalset row through the App's ``/invocations`` endpoint over
    HTTP. Returns whatever ``mlflow.genai.evaluate`` returns — the same
    shape as :func:`evaluate`.

    Args:
        endpoint_url: Base URL of the deployed Databricks App (e.g.
            ``https://my-agent.my-workspace.databricksapps.com``). The
            ``/invocations`` suffix is appended automatically.
        evalset: Eval dataset. Same shape ``mlflow.genai.evaluate`` accepts —
            list of dicts, DataFrame, or path-like.
        token: Databricks bearer token. Falls back to ``$DATABRICKS_TOKEN``
            then ``databricks auth token --profile $DATABRICKS_CONFIG_PROFILE``.
        profile: Optional Databricks CLI profile name. Used as part of the
            token-resolution fallback chain.
        scorers: List of Mosaic AI Agent Evaluation scorers. Defaults to
            ``[Correctness(), RelevanceToQuery()]`` when available.
        experiment: Optional MLflow experiment name/path.
        stream: Whether to use the streaming branch (default ``True``) —
            matches the data-triage-agent example, avoids proxy timeouts.
        timeout: Per-request timeout in seconds (default 300).
        **mlflow_kwargs: Forwarded verbatim to ``mlflow.genai.evaluate``.

    Version pins in ``./agent.toml`` are loaded with the checks
    :func:`evaluate` uses and recorded on the eval run, together with any
    :func:`pinned_judge` versions in ``scorers``. They are the pins this
    checkout declares; the deployed App must have been deployed from it.

    Requires ``mlflow`` (the ``eval`` extra). Does NOT require the
    ``langgraph`` extra — there's no in-process compile.
    """
    mlflow = _mlflow_eval_bootstrap("eval_against_endpoint", experiment)

    predict_fn = endpoint_predict_fn(
        endpoint_url,
        token=token,
        profile=profile,
        stream=stream,
        timeout=timeout,
    )

    from pathlib import Path

    from ._prompt_pins import load_pinned_prompts

    # The App loaded its pins at its own startup. These are the pins in the
    # local agent.toml, loaded with the same checks so the run records them.
    load_pinned_prompts(Path.cwd())
    return _eval_with_recorded_versions(
        mlflow,
        scorers=scorers,
        judge_model=None,
        data=evalset,
        predict_fn=predict_fn,
        **mlflow_kwargs,
    )
