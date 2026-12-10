"""RemoteDatabricksAgent — card-based discovery for remote agents.

Fetches an A2A agent card from ``/.well-known/agent.json``, extracts
name/description/skills metadata, and proxies ``run()``/``stream()``
calls to the remote agent.

Prefers ``DatabricksOpenAI.responses.create(model="apps/<name>")`` for
automatic OBO token forwarding through the Supervisor gateway. Falls
back to direct ``POST /invocations`` when the app name cannot be resolved.

Extends ``BaseAgent`` so it can be composed in ``SequentialAgent``,
``ParallelAgent``, ``RouterAgent``, or ``HandoffAgent``.

Example::

    # From a base URL or a full agent card URL (both accepted, #441)
    remote = await RemoteDatabricksAgent.from_card_url(
        "https://data-inspector.workspace.databricksapps.com"
    )

    # From a Databricks App name
    remote = await RemoteDatabricksAgent.from_app_name("data-inspector")

    # Compose in a pipeline
    pipeline = SequentialAgent([local_analyzer, remote])
"""

from __future__ import annotations

import json as _json
import logging
import os
import uuid
from collections.abc import AsyncGenerator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast
from urllib.parse import urlparse

from fastapi import Request

from ._a2a_models import data_parts
from ._agents import BaseAgent
from ._models import (
    A2ASkill,
    AgentCard,
    AgentTool,
    Message,
    message_input_schema,
    sanitize_tool_schema,
    structured_input_schema,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _RemoteLeafBinding:
    logical_name: str
    card_url: str
    # Sibling node names a handoff peer may transfer to (FR-4 local-graph
    # allowlist). Empty for non-handoff positions; a handoff peer's reconstructed
    # ``transfer_to:<target>`` is rejected when the target is not in this set.
    transfer_targets: frozenset[str] = frozenset()
    transport: str = "a2a"
    timeout_s: float = 60


@dataclass(frozen=True)
class _RemoteReply:
    """A remote reply's text plus an optional structured control signal.

    Lint bans ``tuple[...]`` returns; this names the two halves so a control
    reply and its content coexist (FR-6) without positional ambiguity."""

    text: str
    control: Any | None  # ControlSignal | None (typed lazily to dodge an import cycle)
    data_parts: list[dict[str, Any]] = field(default_factory=list)


def _is_control_sentinel(name: str) -> bool:
    """True when a function_call name is a control-flow sentinel (finish_loop /
    transfer_to_<target>)."""
    from ._agents import HandoffAgent, LoopAgent  # noqa: PLC0415

    return name == LoopAgent.FINISH_TOOL or name.startswith(HandoffAgent.TRANSFER_PREFIX)


def _extract_remote_control(data: Any) -> Any | None:
    """The trailing control sentinel on a Responses reply as a ``ControlSignal``.

    Sibling to ``_reply_text``: scans ``data["output"]`` for the last
    ``function_call`` item whose name is a control sentinel and reconstructs the
    serialized tool_call. ``None`` when the reply carries no control item — an
    ordinary (non-control) reply, byte-for-byte the prior behavior (NFR-1).

    The wire carrier is the existing structured ``function_call`` output item
    (already emitted by ``_langchain_to_output_item``), never reply text (FR-4/G4).
    """
    from ._a2a_models import ControlSignal  # noqa: PLC0415

    items = data.get("output") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return None
    for item in reversed(items):
        if not isinstance(item, dict) or item.get("type") != "function_call":
            continue
        name = item.get("name")
        if not isinstance(name, str) or not _is_control_sentinel(name):
            continue
        raw_args = item.get("arguments")
        try:
            args = _json.loads(raw_args) if isinstance(raw_args, str) and raw_args else {}
        except _json.JSONDecodeError:
            args = {}
        return ControlSignal(
            name=name,
            args=args if isinstance(args, dict) else {},
            id=item.get("call_id"),
        )
    return None


def _responses_input(messages: Sequence[Message | dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep compiled Responses items intact and legacy text messages compatible."""
    return [
        {k: v for k, v in message.items() if k != "apx_data_parts"}
        if isinstance(message, dict) else {"role": message.role, "content": message.content}
        for message in messages
    ]


def _responses_data_inputs(messages: Sequence[Message | dict[str, Any]]) -> dict[str, Any]:
    """Carry the latest structured context outside the standard Responses items."""
    for message in reversed(messages):
        if isinstance(message, dict) and "apx_data_parts" in message:
            parts = data_parts(message)
            return {"apx_data_parts": parts} if parts else {}
    return {}


def _obo_custom_inputs(headers: Mapping[str, str]) -> dict[str, str]:
    """Preserve the caller token when an Apps proxy strips hop headers."""
    token = headers.get("X-Forwarded-Access-Token")
    return {"user_token": token} if token else {}


# Host suffixes allowed for an *explicit* ``from_app_name`` remap of
# ``card.url`` (workspace host → that app's ``*.databricksapps.com`` URL).
# Never treat every Apps host as trusted for OBO (#614) — only same-origin, or
# a candidate whose ``_url_to_app_name`` matches the operator-supplied app name.
_APPS_HOST_SUFFIXES = (".databricksapps.com",)

_WELL_KNOWN_CARD_PATH = "/.well-known/agent.json"


def _reply_error(name: str, status: int, body: str, *, stream: bool = False) -> RuntimeError:
    """A non-2xx peer reply. A 3xx is the Apps proxy sending the hop to sign-in:
    no user credential reached the peer (#1178). The redirect URL is not echoed."""
    what = "stream returned" if stream else "returned"
    if status < 400:
        return RuntimeError(f"Remote agent {name} {what} {status}: redirected to sign-in, so no user "
                            "credential reached the peer. Call the root as a signed-in user, or run it "
                            "under `agentbricks dev` with a workspace profile.")
    return RuntimeError(f"Remote agent {name} {what} {status}: {body}")


def _normalize_card_url(url: str) -> str:
    """Accept a base URL or a full card URL; return the full card URL.

    Mirrors the declarative ``sub_agents`` path, which appends the
    well-known path to a declared base URL (#441), so both entry points
    share one contract.
    """
    url = url.rstrip("/")
    if url.endswith(_WELL_KNOWN_CARD_PATH):
        return url
    return f"{url}{_WELL_KNOWN_CARD_PATH}"


def _default_port(scheme: str) -> int:
    return 443 if scheme == "https" else 80


def _same_origin(candidate: str, configured: str) -> bool:
    """True when ``candidate`` and ``configured`` share scheme + host + port."""
    try:
        c = urlparse(candidate if "://" in candidate else f"https://{candidate}")
        ref = urlparse(configured if "://" in configured else f"https://{configured}")
    except Exception:
        return False
    if not c.hostname or not ref.hostname:
        return False
    return (
        c.scheme == ref.scheme
        and c.hostname == ref.hostname
        and (c.port or _default_port(c.scheme)) == (ref.port or _default_port(ref.scheme))
    )


def _is_apps_https_host(hostname: str | None) -> bool:
    if not hostname:
        return False
    host = hostname.lower()
    return any(host == suffix.lstrip(".") or host.endswith(suffix) for suffix in _APPS_HOST_SUFFIXES)


def _trusted_origin(
    candidate: str,
    configured: str,
    *,
    expected_app_name: str | None = None,
) -> bool:
    """True if ``candidate``'s origin is safe to forward credentials to.

    Safe means:

    * same origin as the operator-supplied ``configured`` card URL, or
    * ``expected_app_name`` is set (``from_app_name``) and ``candidate`` is an
      https Apps host whose app name matches that explicit name (#614).

    An open ``*.databricksapps.com`` wildcard is intentionally **not** trusted —
    a malicious card must not retarget OBO to a different Apps host.
    """
    if _same_origin(candidate, configured):
        return True

    if not expected_app_name:
        return False

    try:
        c = urlparse(candidate if "://" in candidate else f"https://{candidate}")
    except Exception:
        return False
    if c.scheme != "https" or not _is_apps_https_host(c.hostname):
        return False
    return _url_to_app_name(candidate) == expected_app_name


def _url_to_app_name(url: str) -> str | None:
    """Extract Databricks App name from URL.

    Pattern: ``https://<app-name>-<workspace-id>.cloud.databricksapps.com``
    or:      ``https://<app-name>.workspace.databricksapps.com``

    Returns None if the URL is not a Databricks Apps URL.
    """
    if not url or "databricksapps.com" not in url:
        return None
    try:
        host = urlparse(url).hostname or ""
        parts = host.split(".")
        if parts:
            name_with_id = parts[0]
            segments = name_with_id.split("-")
            for i in range(len(segments) - 1, 0, -1):
                if segments[i].isdigit() and len(segments[i]) > 8:
                    return "-".join(segments[:i])
            return name_with_id
    except Exception:
        pass
    return None


def _reply_text(data: Any, *, url: str, agent_name: str) -> str:
    """Extract the assistant text from either /invocations reply shape (#438).

    A deployed AgentServer runtime answers in the Responses shape
    (``{"output": [{"content": [{"text": ...}]}]}``); a locally served
    ``create_app`` peer answers in the MLflow ChatAgent shape
    (``{"messages": [..., {"role": "assistant", "content": ...}]}``). Accept
    both. Anything else is a contract violation — raise naming the URL and
    the shape received (with a truncated body for debugging) instead of
    silently returning a JSON blob the parent LLM would relay as an "answer".
    """
    try:
        # The final answer is the LAST message item — earlier output items
        # are often function_call/function_call_output entries.
        for item in reversed(data["output"]):
            if item.get("type") == "message" or "content" in item:
                return item["content"][0]["text"]
    except (KeyError, IndexError, TypeError):
        pass
    msgs = data.get("messages") if isinstance(data, dict) else None
    if isinstance(msgs, list):
        for m in reversed(msgs):
            if (
                isinstance(m, dict)
                and m.get("role") == "assistant"
                and isinstance(m.get("content"), str)
                and m["content"]
            ):
                return m["content"]
    parts = data_parts(data.get("custom_outputs")) if isinstance(data, dict) else []
    if parts:
        payloads = [part["data"] for part in parts]
        return _json.dumps(payloads[0] if len(payloads) == 1 else payloads, ensure_ascii=False, allow_nan=False)
    shape = sorted(data) if isinstance(data, dict) else type(data).__name__
    raise RuntimeError(
        f"Remote agent {agent_name} at {url} replied with an unrecognized "
        f"shape (top-level: {shape}); expected Responses ('output') or "
        f"ChatAgent ('messages'). Body (truncated): {_json.dumps(data)[:500]}"
    )


def _durable_reply(data: Any) -> dict[str, Any]:
    """A DurableAgentServer reply as the ChatAgent ``messages`` shape ``_reply_text`` reads.

    The durable contract answers ``{"output": {"status", "messages": [...]}}``
    with LangChain message dumps (``{"type": "ai", "content": ...}``).
    """
    output = data.get("output") if isinstance(data, dict) else None
    messages = output.get("messages") if isinstance(output, dict) else None
    if not isinstance(messages, list):
        return data if isinstance(data, dict) else {"output": data}
    replies = []
    for message in messages:
        if not isinstance(message, dict) or message.get("type") != "ai":
            continue
        content = message.get("content")
        if isinstance(content, list):
            content = "".join(block["text"] for block in content if isinstance(block, dict) and "text" in block)
        if isinstance(content, str) and content:
            replies.append({"role": "assistant", "content": content})
    return {"messages": replies}


def _continue_request(event: Any) -> dict[str, Any] | None:
    """The event's ``task_continue_request`` as a re-sendable dict, else None.

    Supervisor Agent long-task mode pauses before timing out and emits this
    item; the client must echo it back paired with a ``task_continue_response``
    to resume (see ``_stream_via_sdk``). Returns a plain dict rather than the
    SDK event object because the value is both read (``id``) and re-sent as
    JSON in the next request's ``input``.

    ``None`` for any non-matching event, a missing ``item``, or a match with
    no ``id`` — an unpairable continuation must never be emitted.
    """
    if getattr(event, "type", None) != "response.output_item.done":
        return None
    item = getattr(event, "item", None)
    if item is None:
        return None

    def _field(name: str) -> Any:
        if isinstance(item, Mapping):
            return item.get(name)
        return getattr(item, name, None)

    if _field("type") != "task_continue_request":
        return None
    item_id = _field("id")
    if not item_id:
        logger.warning(
            "task_continue_request with no usable 'id' (step %r) — cannot pair a "
            "continuation, treating as task end; the response may be truncated.",
            _field("step"),
        )
        return None
    return {"type": "task_continue_request", "id": item_id, "step": _field("step")}


class RemoteDatabricksAgent(BaseAgent):
    """A remote agent discovered via its A2A agent card.

    Parameters
    ----------
    card_url:
        URL of the remote agent — either its base URL
        (``https://data-inspector.workspace.databricksapps.com``) or the
        full agent card URL ending in ``/.well-known/agent.json``. The
        well-known path is appended when missing (#441).
    app_name:
        Databricks App name (e.g. ``"data-inspector"``). If provided
        alongside ``card_url``, used for the ``model="apps/<name>"``
        shortcut via ``DatabricksOpenAI``.
    headers:
        Extra headers to forward on every request (merged with OBO
        headers extracted from the incoming FastAPI ``Request``).
    timeout:
        HTTP request timeout in seconds. Default 120.
    long_task:
        Enable Supervisor Agent long-running task mode. When set, sends
        ``databricks_options={"long_task": True}`` and resumes paused tasks
        via the continuation protocol. Off by default; only meaningful for
        remotes that implement it (most apx-agent apps do not).
    max_continuations:
        Maximum continuation rounds before raising. Defaults to 10.
    """

    # The peer's DurableAgentServer endpoint, read from its card (#980).
    _durable_url: str | None = None

    def __init__(
        self,
        card_url: str,
        *,
        app_name: str | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 120.0,
        long_task: bool = False,
        max_continuations: int = 10,
    ) -> None:
        self._card_url = _normalize_card_url(card_url)
        self._base_url = self._card_url[: -len(_WELL_KNOWN_CARD_PATH)]
        self._app_name = app_name or _url_to_app_name(self._base_url)
        self._extra_headers = headers or {}
        self._timeout = timeout
        self._long_task = long_task
        self._max_continuations = max_continuations
        self._card: AgentCard | None = None
        self._last_http_url = f"{self._base_url}/invocations"

    # ------------------------------------------------------------------
    # Factory methods
    # ------------------------------------------------------------------

    @classmethod
    async def from_card_url(
        cls,
        card_url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 120.0,
        long_task: bool = False,
        max_continuations: int = 10,
    ) -> RemoteDatabricksAgent:
        """Create a RemoteDatabricksAgent from a base URL or full card URL.

        Accepts either form — ``/.well-known/agent.json`` is appended when
        missing (#441). The card is fetched eagerly so metadata is
        available immediately.
        """
        agent = cls(
            card_url,
            headers=headers,
            timeout=timeout,
            long_task=long_task,
            max_continuations=max_continuations,
        )
        await agent.init()
        return agent

    @classmethod
    async def from_app_name(
        cls,
        app_name: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 120.0,
        long_task: bool = False,
        max_continuations: int = 10,
    ) -> RemoteDatabricksAgent:
        """Create a RemoteDatabricksAgent from a Databricks App name.

        Constructs the card URL from ``DATABRICKS_HOST``::

            https://<host>/apps/<app_name>/.well-known/agent.json

        Raises ``ValueError`` if ``DATABRICKS_HOST`` is not set.
        """
        host = os.environ.get("DATABRICKS_HOST")
        if not host:
            raise ValueError(
                "RemoteDatabricksAgent.from_app_name requires DATABRICKS_HOST. "
                "Use from_card_url() with a full URL instead."
            )
        host = host.rstrip("/")
        card_url = f"{host}/apps/{app_name}/.well-known/agent.json"
        agent = cls(
            card_url,
            app_name=app_name,
            headers=headers,
            timeout=timeout,
            long_task=long_task,
            max_continuations=max_continuations,
        )
        await agent.init()
        return agent

    # ------------------------------------------------------------------
    # Initialization — fetch agent card
    # ------------------------------------------------------------------

    async def init(self, headers: Mapping[str, str] | None = None) -> None:
        """Fetch the agent card. Safe to call multiple times (idempotent).

        ``headers`` are trusted-origin credentials (from ``_obo_headers``); a
        private Databricks App 302s the card request without them.
        """
        if self._card is not None:
            return
        await self._fetch_card(headers)

    async def _init_quietly(self, headers: Mapping[str, str] | None = None) -> None:
        """init(), but card-fetch failure is non-fatal.

        Startup fetches without credentials and a private App 302s it; each call
        retries with the caller's credentials, so the card (and a durable peer's
        endpoint, #980) is learned on first authenticated use.
        """
        try:
            await self.init(headers)
        except Exception as e:
            logger.warning(
                "Agent card fetch failed for %s: %s — proceeding without card",
                self._card_url,
                e,
            )

    async def _fetch_card(self, headers: Mapping[str, str] | None = None) -> None:
        from httpx import AsyncClient

        async with AsyncClient(timeout=10.0) as client:
            response = await client.get(self._card_url, headers={**self._extra_headers, **(headers or {})})
            response.raise_for_status()
            try:
                data = response.json()
            except ValueError as e:
                # A dev-UI landing page answers 200 text/html here; a naked
                # JSONDecodeError gives no hint what was hit (#441).
                content_type = response.headers.get("content-type", "unknown")
                raise RuntimeError(
                    f"Expected agent card JSON at {self._card_url}, got "
                    f"{content_type} (HTTP {response.status_code}). "
                    f"Body (truncated): {response.text[:200]!r}"
                ) from e

        self._card = AgentCard(
            name=data.get("name", "remote-agent"),
            description=data.get("description", ""),
            url=data.get("url", self._base_url),
            skills=[
                A2ASkill(
                    id=s.get("id", s.get("name", "")),
                    name=s.get("name", ""),
                    description=s.get("description", ""),
                    # Carry the card's real schemas — dropping them here is
                    # what collapsed every remote tool to {message} (#442).
                    inputSchema=s.get("inputSchema"),
                    outputSchema=s.get("outputSchema"),
                )
                for s in data.get("skills", [])
            ],
        )

        # Update base URL from card only when the card's origin is trusted
        # (same-origin as configured card_url, or an explicit from_app_name
        # remap to that app's Apps host — #614). A malicious card must not
        # redirect the forwarded OBO token to a different Apps host.
        if self._card.url:
            candidate = self._card.url.rstrip("/")
            if _trusted_origin(
                candidate, self._card_url, expected_app_name=self._app_name
            ):
                self._base_url = candidate
            else:
                logger.warning(
                    "Ignoring card.url %s for %s: origin differs from configured "
                    "card_url %s and is not an allowlisted app remap; keeping %s",
                    candidate,
                    self._card.name,
                    self._card_url,
                    self._base_url,
                )

        # A durable peer serves /api/invocations, not MLflow's /invocations. The
        # user token rides this request, so only the endpoint's path is used,
        # joined to the trusted base: a card cannot redirect the token, and a
        # card built inside the App container (https://localhost:8000) still works.
        endpoint = data.get("invocationsEndpoint")
        if isinstance(endpoint, str) and endpoint:
            from urllib.parse import urlsplit

            path = urlsplit(endpoint).path
            if path.startswith("/"):
                self._durable_url = f"{self._base_url}{path}"

        # Try to infer app name if not already set
        if not self._app_name:
            self._app_name = _url_to_app_name(self._base_url)

        logger.info(
            "RemoteDatabricksAgent initialized: name=%s, app_name=%s, skills=%d",
            self._card.name,
            self._app_name,
            len(self._card.skills),
        )

    # ------------------------------------------------------------------
    # Metadata accessors
    # ------------------------------------------------------------------

    @property
    def card(self) -> AgentCard | None:
        return self._card

    @property
    def name(self) -> str:
        return self._card.name if self._card else "remote-agent"

    @property
    def description(self) -> str:
        """Card description, preferring the card's own ``instructions``.

        A foreign agent's card carries the prompt the mesh should use. The
        short ``description`` stays the fallback for cards that omit it.
        """
        if not self._card:
            return ""
        return self._card.instructions or self._card.description

    @property
    def app_name(self) -> str | None:
        return self._app_name

    # ------------------------------------------------------------------
    # BaseAgent interface
    # ------------------------------------------------------------------

    def _sdk_drops_user_token(self, obo_headers: Mapping[str, str]) -> bool:
        """True when the Apps SDK path would run the peer as the calling app's SP.

        ``apps/<name>`` authenticates the outbound call with the default
        WorkspaceClient (inside an App, the app service principal). Its
        ``BearerAuth`` hook overwrites ``Authorization`` after ``extra_headers``
        are applied, so the request-user token cannot ride that path. A present
        user token must take the direct-HTTP transport instead (#903).
        """
        return bool(obo_headers.get("X-Forwarded-Access-Token"))

    async def run(self, messages: list[Message], request: Request) -> str:
        return await self._run_with_incoming_headers(messages, request.headers)

    async def _run_with_incoming_headers(
        self,
        messages: Sequence[Message | dict[str, Any]],
        incoming_headers: Mapping[str, str],
    ) -> str:
        await self._init_quietly(self._obo_headers(incoming_headers))
        obo_headers = self._obo_headers(incoming_headers)
        corr_headers = self._correlation_headers()

        # Long-task mode requires the streaming Responses path (continuation
        # events only arrive on a stream) and deliberately does NOT fall back
        # to HTTP: /invocations cannot resume a paused task, so falling back
        # would silently truncate it. That path also cannot carry a
        # request-user token — the SDK signs as the app SP (#903) — so a
        # long-running peer of an authenticated caller runs as the app.
        if self._app_name and self._long_task:
            return "".join(
                [chunk async for chunk in self._stream_via_sdk(messages, corr_headers)]
            )

        # DatabricksOpenAI authenticates as the app SP and overwrites
        # Authorization, so a request-user token takes direct HTTP instead. A
        # durable peer has its own contract, so it always takes direct HTTP.
        if self._app_name and self._durable_url is None and not self._sdk_drops_user_token(obo_headers):
            try:
                response = await self._post_via_sdk(messages, corr_headers)
            except Exception as exc:
                logger.warning(
                    "DatabricksOpenAI call to apps/%s failed (%s), falling back to direct HTTP",
                    self._app_name,
                    exc,
                )
            else:
                # Parse completed replies outside the transport fallback: an
                # invalid payload must not replay a call with tool effects.
                if not response.output_text:
                    data = response.model_dump()
                    if data_parts(data.get("custom_outputs")):
                        return _reply_text(data, url=self._last_http_url, agent_name=self.name)
                return response.output_text

        # Direct POST /responses (also the user-token path for Apps peers).
        return await self._call_via_http(messages, {**obo_headers, **corr_headers})

    async def stream(self, messages: list[Message], request: Request) -> AsyncGenerator[str, None]:
        await self._init_quietly(self._obo_headers(request.headers))
        obo_headers = self._obo_headers(request.headers)
        corr_headers = self._correlation_headers()

        # Long-task mode: no HTTP fallback (see run() for why). Continuation
        # stays on the SDK even when a user token is present.
        if self._app_name and self._long_task:
            async for chunk in self._stream_via_sdk(messages, corr_headers):
                yield chunk
            return

        # Try DatabricksOpenAI first — true streaming, deltas relayed as
        # they arrive (#447). Fall back to HTTP only when nothing has been
        # yielded yet; a mid-stream failure must not replay from the start.
        # Skip it when a user token is present: the SDK signs as the app SP.
        if self._app_name and self._durable_url is None and not self._sdk_drops_user_token(obo_headers):
            emitted = False
            try:
                async for chunk in self._stream_via_sdk(messages, corr_headers):
                    emitted = True
                    yield chunk
                return
            except Exception as exc:
                if emitted:
                    raise
                logger.warning(
                    "DatabricksOpenAI stream to apps/%s failed (%s), falling back to direct HTTP",
                    self._app_name,
                    exc,
                )

        # Fallback: direct HTTP with SSE parsing
        async for chunk in self._stream_via_http(messages, {**obo_headers, **corr_headers}):
            yield chunk

    def collect_tools(self) -> list[AgentTool]:
        """Remote agents don't expose local tools."""
        return []

    def _tools_from_card(self) -> list[AgentTool]:
        """Tools declared on the card itself, ahead of the skill fallback.

        A card we did not author lists its tools under ``tools``. Skills stay
        the fallback when that list is empty — existing cards keep working.
        """
        if not self._card or not self._card.tools:
            return []
        tools: list[AgentTool] = []
        for spec in self._card.tools:
            schema = spec.get("input_schema")
            if not isinstance(schema, dict):
                schema = spec.get("inputSchema")
            input_schema = (
                sanitize_tool_schema(schema) if isinstance(schema, dict) else None
            )
            name = spec.get("name")
            if not isinstance(name, str) or not name:
                continue
            description = spec.get("description")
            tools.append(
                AgentTool(
                    name=name,
                    description=description if isinstance(description, str) else "",
                    input_schema=input_schema,
                    sub_agent_url=self._base_url,
                )
            )
        return tools

    async def fetch_remote_tools(self) -> list[AgentTool]:
        """Return the remote agent's tools as AgentTool descriptors.

        The card's own ``tools`` win. Otherwise each skill's
        ``inputSchema``/``outputSchema`` is carried through
        (sanitized — an untrusted card must not 500 the orchestrator's LLM
        calls via ``additionalProperties: true``, #439). The ``{message}``
        wrapper is the *fallback* for skills that advertise no usable
        structured schema, not the blanket interface (#442).
        """
        await self.init()
        if not self._card:
            return []

        declared = self._tools_from_card()
        if declared:
            return declared

        tools: list[AgentTool] = []
        for skill in self._card.skills:
            structured = structured_input_schema(skill.inputSchema)
            if isinstance(skill.outputSchema, dict) and skill.outputSchema:
                output_schema = sanitize_tool_schema(skill.outputSchema)
            else:
                output_schema = {"type": "string"}
            tools.append(
                AgentTool(
                    name=skill.name.replace("-", "_").replace(" ", "_"),
                    description=skill.description,
                    input_schema=structured if structured is not None else message_input_schema(),
                    output_schema=output_schema,
                    sub_agent_url=self._base_url,
                )
            )
        return tools

    # ------------------------------------------------------------------
    # Internal: OBO header extraction
    # ------------------------------------------------------------------

    def _obo_headers(self, incoming_headers: Mapping[str, str]) -> dict[str, str]:
        """Extract OBO-relevant headers from the incoming header mapping.

        Credential headers (the user's OBO token) are only forwarded when the
        outbound ``_base_url`` is a trusted origin relative to the operator-
        supplied ``card_url``. This is defense-in-depth against a base URL that
        was redirected to an untrusted host.
        """
        headers = dict(self._extra_headers)
        forward_credentials = _trusted_origin(
            self._base_url, self._card_url, expected_app_name=self._app_name
        )
        if not forward_credentials:
            logger.warning(
                "Not forwarding OBO credentials to untrusted base_url %s (configured card_url %s)",
                self._base_url,
                self._card_url,
            )
        for key in ("Authorization", "X-Forwarded-Access-Token", "X-Forwarded-Host"):
            if not forward_credentials and key in ("Authorization", "X-Forwarded-Access-Token"):
                continue
            value = incoming_headers.get(key, "")
            if value:
                headers[key] = value
        return headers

    def _correlation_headers(self) -> dict[str, str]:
        """Cross-agent trace-correlation headers for this outbound call (#443).

        ``traceparent`` (W3C — derived from the caller's active span when one
        exists) plus ``x-apx-caller`` (this app's own name, when known from
        the Databricks Apps runtime env) plus ``x-apx-conversation`` (#1391 —
        this turn's conversation id: the inbound one if this hop received a
        valid header, else the local session id, so the first hop originates
        it). These carry correlation identity, NOT credentials, so they are
        sent regardless of the trusted-origin credential gating in
        ``_obo_headers``.

        Also stamps ``apx.outbound.trace_id`` on the CALLER's active trace —
        A's trace records the id it sent, B's trace records the id it
        received, so the two are joinable by one tag equality.
        """
        from ._audit import (
            CALLER_HEADER,
            CONVERSATION_HEADER,
            TRACEPARENT_HEADER,
            build_traceparent,
            stamp_outbound_trace_id,
        )
        from ._mlflow_tracing import current_conversation_id, inject_tracing_headers

        headers = {TRACEPARENT_HEADER: build_traceparent()}
        caller = os.environ.get("DATABRICKS_APP_NAME")
        if caller:
            headers[CALLER_HEADER] = caller
        conversation = current_conversation_id()
        if conversation:
            headers[CONVERSATION_HEADER] = conversation
        inject_tracing_headers(headers)
        stamp_outbound_trace_id(headers[TRACEPARENT_HEADER])
        return headers

    # ------------------------------------------------------------------
    # Internal: DatabricksOpenAI SDK path
    # ------------------------------------------------------------------

    async def _post_via_sdk(
        self, messages: Sequence[Message | dict[str, Any]], extra_headers: dict[str, str],
    ) -> Any:
        """Retain the SDK response envelope for structured compiled callers."""
        from databricks_openai import AsyncDatabricksOpenAI

        client = AsyncDatabricksOpenAI()
        # Use EasyInputMessage form (no "type": "message") so string content
        # survives. With type="message" the Responses API expects content as a
        # list of InputContent parts and drops a plain string.
        custom = _responses_data_inputs(messages)
        options: dict[str, Any] = {"extra_body": {"custom_inputs": custom}} if custom else {}
        return await client.responses.create(
            model=f"apps/{self._app_name}",
            # The EasyInputMessage dict form (above comment) is intentional; the
            # openai stub types `input` narrowly, so cast past it.
            input=cast(
                Any,
                _responses_input(messages),
            ),
            extra_headers=extra_headers,
            **options,
        )

    async def _stream_via_sdk(
        self,
        messages: Sequence[Message | dict[str, Any]],
        extra_headers: dict[str, str],
    ) -> AsyncGenerator[str, None]:
        """Stream via ``responses.create(model="apps/<name>", stream=True)``.

        Relays ``response.output_text.delta`` events as they arrive, so
        first-token latency matches the remote agent's instead of the old
        buffer-everything-then-yield-once behavior (#447).

        When ``long_task`` is set, sends ``databricks_options={"long_task":
        True}`` and implements Supervisor Agent's task-continuation protocol:
        a paused remote emits a ``task_continue_request``, which is echoed
        back paired with a ``task_continue_response`` so the task resumes.
        Bounded by ``max_continuations``; exhausting it raises rather than
        returning a partial answer as if it were final.
        """
        from databricks_openai import AsyncDatabricksOpenAI

        client = AsyncDatabricksOpenAI()
        # EasyInputMessage dict form (no "type": "message") so string content
        # survives — same as _post_via_sdk.
        payload: list[Any] = _responses_input(messages)
        options: dict[str, Any] = (
            {"databricks_options": {"long_task": True}} if self._long_task else {}
        )
        custom = _responses_data_inputs(messages)
        if custom:
            options["extra_body"] = {"custom_inputs": custom}
        last_step: Any = None

        for _round in range(self._max_continuations + 1):
            pending: dict[str, Any] | None = None
            stream = cast(
                Any,
                await client.responses.create(
                    model=f"apps/{self._app_name}",
                    input=cast(Any, payload),
                    stream=True,
                    extra_headers=extra_headers,
                    **options,
                ),
            )
            async for event in stream:
                if event.type == "response.output_text.delta" and event.delta:
                    yield event.delta
                elif self._long_task:
                    found = _continue_request(event)
                    if found is not None:
                        pending = found
            if pending is None:
                return
            last_step = pending["step"]
            payload = [
                *payload,
                pending,
                {
                    "type": "task_continue_response",
                    "continue_request_id": pending["id"],
                },
            ]

        raise RuntimeError(
            f"remote agent {self._app_name!r} exceeded max_continuations="
            f"{self._max_continuations} (last step {last_step}); the task did "
            "not complete. Raise max_continuations or split the task."
        )

    # ------------------------------------------------------------------
    # Internal: direct HTTP path
    # ------------------------------------------------------------------

    async def _post_via_http(
        self,
        messages: Sequence[Message | dict[str, Any]],
        headers: dict[str, str],
    ) -> dict[str, Any]:
        """Direct POST /invocations; return the raw reply.

        The structured body — needed to recover a control ``function_call`` item
        (``_extract_remote_control``) as well as the answer text. ``_call_via_http``
        wraps this for the text-only callers.
        """
        from httpx import AsyncClient

        if self._durable_url is not None:
            return await self._post_durable(messages, headers, self._durable_url)
        payload: dict[str, Any] = {
            "input": _responses_input(messages),
        }
        custom_inputs = {**_responses_data_inputs(messages), **_obo_custom_inputs(headers)}
        if custom_inputs:
            payload["custom_inputs"] = custom_inputs
        url = f"{self._base_url}/invocations"

        async with AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(
                url,
                json=payload,
                headers={"Content-Type": "application/json", **headers},
            )
        if resp.status_code >= 300:
            raise _reply_error(self.name, resp.status_code, resp.text)

        data = resp.json()
        self._last_http_url = url
        return data

    async def _post_durable(
        self,
        messages: Sequence[Message | dict[str, Any]],
        headers: dict[str, str],
        url: str,
    ) -> dict[str, Any]:
        """POST the durable contract: user text only, one fresh invocation and session.

        The durable input accepts user text messages only; the peer keeps its own
        history per session, and each delegated call is its own session.
        """
        from httpx import AsyncClient

        user_turns = [
            {"role": "user", "content": item["content"]}
            for item in _responses_input(messages)
            if item.get("role") == "user" and isinstance(item.get("content"), str)
        ]
        payload = {"id": str(uuid.uuid4()), "session_id": uuid.uuid4().hex, "input": user_turns}
        async with AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(url, json=payload, headers={"Content-Type": "application/json", **headers})
        if resp.status_code >= 300:
            raise _reply_error(self.name, resp.status_code, resp.text)
        self._last_http_url = url
        return _durable_reply(resp.json())

    async def run_with_control(
        self,
        messages: Sequence[Message | dict[str, Any]],
        incoming_headers: Mapping[str, str],
    ) -> _RemoteReply:
        """Run the remote leg, returning the answer text plus any control signal.

        The control-aware sibling of ``_run_with_incoming_headers`` used by the
        bound-leaf runnable so remote loop/handoff peers route like local ones.
        HTTP and ordinary SDK calls retain the response envelope, including
        business DataParts. Long-task continuation remains text-only.
        """
        await self._init_quietly(self._obo_headers(incoming_headers))
        obo_headers = self._obo_headers(incoming_headers)
        corr_headers = self._correlation_headers()

        if self._app_name and self._long_task:
            # Long-task continuation remains a text API; no structured guarantee.
            # Stream directly rather than through _run_with_incoming_headers,
            # which would rebuild headers and post the task a second time.
            text = "".join([chunk async for chunk in self._stream_via_sdk(messages, corr_headers)])
            return _RemoteReply(text=text, control=None)

        # The Apps SDK signs as the calling app's SP, so a request-user token
        # goes straight to direct HTTP (same as a peer with no app name).
        if self._app_name and self._durable_url is None and not self._sdk_drops_user_token(obo_headers):
            try:
                response = await self._post_via_sdk(messages, corr_headers)
            except Exception as exc:
                logger.warning("SDK call failed (%s); falling back to direct HTTP", exc)
                data = await self._post_via_http(messages, {**obo_headers, **corr_headers})
            else:
                data = response.model_dump()
        else:
            data = await self._post_via_http(messages, {**obo_headers, **corr_headers})
        parts = data_parts(data.get("custom_outputs"))
        return _RemoteReply(
            text=_reply_text(data, url=self._last_http_url, agent_name=self.name),
            control=_extract_remote_control(data),
            data_parts=parts,
        )

    async def _call_via_http(
        self,
        messages: Sequence[Message | dict[str, Any]],
        headers: dict[str, str],
    ) -> str:
        """Direct POST /invocations.

        The payload is the Responses ``input`` list. ``/invocations`` accepts
        that shape and answers with ``output`` (and with Responses stream
        events when ``stream`` is set). Reply parsing accepts both shapes.
        """
        data = await self._post_via_http(messages, headers)
        return _reply_text(data, url=self._last_http_url, agent_name=self.name)

    async def _stream_via_http(
        self,
        messages: Sequence[Message | dict[str, Any]],
        headers: dict[str, str],
    ) -> AsyncGenerator[str, None]:
        """Direct POST /invocations with stream=true, parsing SSE."""
        from httpx import AsyncClient

        if self._durable_url is not None:
            # ponytail: one chunk — the durable SSE event format isn't parsed here.
            data = await self._post_durable(messages, headers, self._durable_url)
            yield _reply_text(data, url=self._last_http_url, agent_name=self.name)
            return
        payload: dict[str, Any] = {
            "input": _responses_input(messages),
            "stream": True,
        }
        custom_inputs = {**_responses_data_inputs(messages), **_obo_custom_inputs(headers)}
        if custom_inputs:
            payload["custom_inputs"] = custom_inputs

        async with AsyncClient(timeout=self._timeout) as client:
            async with client.stream(
                "POST",
                f"{self._base_url}/invocations",
                json=payload,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                    **headers,
                },
            ) as resp:
                if resp.status_code >= 300:
                    body = await resp.aread()
                    raise _reply_error(self.name, resp.status_code, body.decode(), stream=True)

                async for line in resp.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    payload_str = line[6:].strip()
                    if payload_str == "[DONE]":
                        return

                    try:
                        event: dict[str, Any] = _json.loads(payload_str)
                        delta = event.get("delta")
                        if isinstance(delta, str) and delta:
                            yield delta
                        elif (
                            isinstance(delta, dict)
                            and isinstance(delta.get("content"), str)
                            and delta["content"]
                        ):
                            # MLflow ChatAgentChunk: delta is a message dict —
                            # what a locally served create_app peer streams (#438).
                            yield delta["content"]
                        elif isinstance(event.get("text"), str):
                            yield event["text"]
                    except _json.JSONDecodeError:
                        if payload_str:
                            yield payload_str
