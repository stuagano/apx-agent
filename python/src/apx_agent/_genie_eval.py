"""Score a Genie space directly against an eval dataset — no agent (#1323).

``apx-agent eval genie-space SPACE_ID DATASET`` asks each dataset record's
question through the Conversation API as the invoking user and scores the
answers with the :mod:`apx_agent._genie_scorers` bundle. Before the first
question it proves the caller's access with the ``_genie_access`` space
checks (#1316): a missing space or missing ``CAN RUN`` / ``CAN USE`` fails
the command with the findings, so an access problem reads as itself rather
than as a score of zero. Table-level findings are left to the turns — a
question the caller cannot answer scores ``error`` and stays visible.

Every turn starts a new conversation: eval questions are independent, so
follow-up context would leak one record into the next.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


class GenieEvalError(RuntimeError):
    """Direct-space eval cannot run; the message names the access finding."""


def _check_space_access(ws: Any, space_id: str) -> None:
    """Fail with the #1316 findings when the calling user cannot run the space."""
    from ._genie_access import SpaceBinding, inspect_space

    try:
        principal = ws.current_user.me().user_name
    except Exception as exc:
        raise GenieEvalError(f"Could not resolve the calling user: {exc}") from exc
    if not isinstance(principal, str) or not principal:
        raise GenieEvalError("Could not resolve the calling user.")
    report = inspect_space(ws, SpaceBinding(space_id, "user", "eval genie-space"), principal)
    if report.space_missing:
        raise GenieEvalError(f"Genie space {space_id} does not exist.")
    platform = [item for item in report.missing if item.startswith("CAN ")]
    if platform:
        raise GenieEvalError(
            f"{principal} cannot run Genie space {space_id}: {'; '.join(platform)}. "
            "Grant them and retry; table-level grants are printed by `apx-agent doctor --online`."
        )
    if report.unreadable is not None:
        logger.warning("genie-space eval: could not read space %s (%s); proceeding", space_id, report.unreadable)


def _turn_payload(ws: Any, space_id: str, question: str) -> dict[str, Any]:
    """Ask one question and return the scorer-facing dict (never row values)."""
    from . import genie_trace
    from .genie import _extract_rows, _extract_text

    try:
        msg = ws.genie.start_conversation_and_wait(space_id=space_id, content=question)
    except Exception as exc:
        return {
            "question": question,
            "answer": None,
            **genie_trace.turn_from_error(
                exc, mode=genie_trace.MODE_CHAT, space_id=space_id
            ).to_dict(),
        }
    turn = genie_trace.turn_from_message(msg, mode=genie_trace.MODE_CHAT, space_id=space_id)
    try:
        result = _extract_rows(ws, space_id, msg)
        if result.columns:
            turn.columns = result.columns
        if result.rows:
            turn.row_count = len(result.rows)
    except Exception as exc:
        logger.debug("genie-space eval: result shape unreadable (%s)", exc)
    answer = _extract_text(msg)
    return {
        "question": question,
        "answer": answer if answer else None,
        **turn.to_dict(),
    }


def evaluate_genie_space(
    space_id: str,
    data: Any,
    *,
    experiment: str | None = None,
    scorers: list[Any] | None = None,
    workspace_client: Any = None,
    max_turns: int | None = None,
    explain: bool = False,
) -> Any:
    """Score ``space_id`` against ``data`` through ``mlflow.genai.evaluate``.

    ``data`` is anything ``mlflow.genai.evaluate`` accepts — a UC eval
    dataset from the harvest (records with ``inputs.question`` and
    expectations) or a list of eval dicts. Each record's question is asked
    through the Conversation API as the invoking user; the predict output is
    the turn dict the Genie scorers read. Returns what
    ``mlflow.genai.evaluate`` returns. ``max_turns`` caps the records scored
    (a local file is sliced; a managed dataset is materialized and sliced).
    """
    import mlflow

    ws = workspace_client
    if ws is None:
        from databricks.sdk import WorkspaceClient

        ws = WorkspaceClient()
    _check_space_access(ws, space_id)
    if experiment:
        mlflow.set_experiment(experiment)
    rows: Any = data
    if max_turns is not None:
        rows = data[:max_turns] if isinstance(data, list) else data.to_df().head(max_turns)

    def predict(question: Any = None, **fields: Any) -> dict[str, Any]:
        text = question if isinstance(question, str) and question else str(fields)
        return _turn_payload(ws, space_id, text)

    eval_scorers = scorers if scorers is not None else _genie_scorers(ws, explain=explain)
    return mlflow.genai.evaluate(data=rows, predict_fn=predict, scorers=eval_scorers)  # type: ignore[attr-defined]


def _genie_scorers(ws: Any, *, explain: bool) -> list[Any]:
    from ._genie_scorers import genie_scorers

    return genie_scorers(workspace_client=ws, explain=explain)
