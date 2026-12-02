"""Bring-your-own per-tenant SQL credentials for row-level filtering.

Many deployments serve several external tenants through one app service
principal. Tenant mode (the ``tenant_sql=`` agent setting) lets
the app register a provider that turns a tenant id into a token; SQL tools that
opt in (``sql_tool(tenant=True)`` or ``Dependencies.TenantSql``) run as that
token on a pinned warehouse, so warehouse views can apply row-level filters.

apx-agent does not mint these tokens. It owns four things:

* a process-local, per-tenant token cache with refresh-before-expiry and an
  LRU bound (:class:`TenantTokenCache`), keyed by the exact tenant id;
* reading the tenant id only from trusted request context — a configured
  request field or header, honored only when the authenticated upstream
  caller is in ``trusted_callers`` (:func:`resolve_tenant_id`);
* refusing, never falling back: a missing tenant, an untrusted caller, a
  pattern mismatch, or a provider failure rejects the request before any SQL
  runs. The tenant token never lands on the per-user client (``user_ws``),
  and ``APX_ALLOW_SERVICE_PRINCIPAL_FALLBACK`` does not apply;
* scoping session and memory keys by tenant (:func:`tenant_principal`), so
  two tenants behind one upstream caller cannot share state.

Raw tokens are never logged; tenant ids are logged as audit hashes.
"""

from __future__ import annotations

import contextvars
import importlib
import json
import logging
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from ._obo import ApxIdentityError

if TYPE_CHECKING:
    from databricks.sdk import WorkspaceClient

    from ._agents import BaseAgent
    from ._models import TenantSqlConfig

logger = logging.getLogger(__name__)

__all__ = [
    "TenantRefusedError",
    "TenantSqlSession",
    "TenantToken",
    "TenantTokenCache",
    "chat_tenant_id",
    "open_tenant_session",
    "require_tenant_safe_tools",
    "resolve_request_tenant_id",
    "resolve_tenant_id",
    "tenant_principal",
    "tenant_safe",
    "tenant_tool_problems",
    "trusted_request_headers",
]


class TenantRefusedError(ApxIdentityError):
    """Tenant mode refused a request: no SQL ran and nothing fell back."""


@dataclass(frozen=True)
class TenantToken:
    """A provider's token for one tenant. ``expires_at`` is epoch seconds."""

    token: str
    expires_at: float | None = None


def _audit(tenant_id: str) -> str:
    from ._audit import hash_for_audit

    return hash_for_audit(tenant_id)


class TenantTokenCache:
    """Process-local per-tenant token cache around an app-supplied provider.

    Keys are exact tenant ids. A cached token is reused while more than
    ``refresh_before_s`` of its lifetime remains; otherwise the provider is
    called again. A provider error or an unusable token raises
    :class:`TenantRefusedError` — there is no fallback credential.
    """

    def __init__(
        self,
        provider: Callable[[str], str | TenantToken],
        *,
        refresh_before_s: float,
        default_ttl_s: float,
        max_tenants: int,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._provider = provider
        self._refresh_before_s = refresh_before_s
        self._default_ttl_s = default_ttl_s
        self._max_tenants = max_tenants
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, TenantToken] = OrderedDict()

    def token(self, tenant_id: str) -> str:
        """The token for *tenant_id*, from cache or a fresh provider call."""
        with self._lock:
            hit = self._entries.get(tenant_id)
            if hit is not None and hit.expires_at is not None and hit.expires_at - self._clock() > self._refresh_before_s:
                self._entries.move_to_end(tenant_id)
                return hit.token
        try:
            issued = self._provider(tenant_id)
        except Exception as exc:
            raise TenantRefusedError(
                f"Tenant token provider failed for tenant hash {_audit(tenant_id)} "
                f"({type(exc).__name__}); refusing the request."
            ) from exc
        if isinstance(issued, str):
            issued = TenantToken(issued, self._clock() + self._default_ttl_s)
        if not isinstance(issued, TenantToken) or not isinstance(issued.token, str) or not issued.token:
            raise TenantRefusedError(
                f"Tenant token provider returned no usable token for tenant hash {_audit(tenant_id)}."
            )
        if issued.expires_at is None:
            issued = TenantToken(issued.token, self._clock() + self._default_ttl_s)
        elif issued.expires_at <= self._clock():
            raise TenantRefusedError(
                f"Tenant token provider returned an expired token for tenant hash {_audit(tenant_id)}."
            )
        with self._lock:
            self._entries[tenant_id] = issued
            self._entries.move_to_end(tenant_id)
            while len(self._entries) > self._max_tenants:
                self._entries.popitem(last=False)
        logger.info("tenant_sql: issued token for tenant hash %s", _audit(tenant_id))
        return issued.token


_caches: dict[str, TenantTokenCache] = {}
_caches_lock = threading.Lock()


def _cache_for(cfg: TenantSqlConfig) -> TenantTokenCache:
    """The process-wide cache for *cfg*'s provider, built on first use."""
    key = cfg.model_dump_json()
    with _caches_lock:
        cache = _caches.get(key)
        if cache is None:
            module_name, attr = cfg.provider.split(":")
            provider = getattr(importlib.import_module(module_name), attr)
            if not callable(provider):
                raise TypeError(f"tenant_sql.provider {cfg.provider!r} is not callable")
            cache = TenantTokenCache(
                cast("Callable[[str], str | TenantToken]", provider),
                refresh_before_s=cfg.refresh_before_s,
                default_ttl_s=cfg.default_ttl_s,
                max_tenants=cfg.max_tenants,
            )
            _caches[key] = cache
        return cache


def resolve_tenant_id(
    cfg: TenantSqlConfig,
    *,
    callers: Iterable[str | None],
    fields: Mapping[str, Any] | None,
    header_value: str | None = None,
) -> str:
    """The request's tenant id, or :class:`TenantRefusedError`.

    *callers* are the authenticated upstream caller's identities (user id,
    user name, email) from a source the client cannot spoof — the Apps proxy
    headers or the runtime's verified principal. *fields* is the request
    payload (``custom_inputs`` or the native invocation input); *header_value*
    is ``cfg.tenant_header`` read from the request headers. Both are honored
    only after the caller is found in ``trusted_callers``.
    """
    known = {c for c in callers if c}
    if not known:
        raise TenantRefusedError("Tenant mode requires an authenticated upstream caller; refusing the request.")
    if known.isdisjoint(cfg.trusted_callers):
        raise TenantRefusedError("The upstream caller is not in tenant_sql.trusted_callers; refusing the request.")
    from_field = fields.get(cfg.tenant_field) if fields else None
    if from_field is not None and header_value is not None and from_field != header_value:
        raise TenantRefusedError("The request names two different tenants; refusing the request.")
    tenant_id = from_field if from_field is not None else header_value
    if tenant_id is None:
        raise TenantRefusedError(f"Tenant mode requires {cfg.tenant_field!r} on the request; refusing the request.")
    if not isinstance(tenant_id, str) or re.fullmatch(cfg.tenant_pattern, tenant_id) is None:
        raise TenantRefusedError("The tenant id does not match tenant_sql.tenant_pattern; refusing the request.")
    return tenant_id


def resolve_request_tenant_id(
    cfg: TenantSqlConfig, headers: Any, fields: Mapping[str, Any] | None
) -> str:
    """:func:`resolve_tenant_id` for an HTTP request behind the Apps proxy.

    The upstream caller is read only from ``X-Forwarded-User`` /
    ``X-Forwarded-Email`` in *headers*, never from *fields*.
    """
    from ._obo import _coerce_headers, _header_lookup

    h = _coerce_headers(headers)
    return resolve_tenant_id(
        cfg,
        callers=(_header_lookup(h, "X-Forwarded-User"), _header_lookup(h, "X-Forwarded-Email")),
        fields=fields,
        header_value=_header_lookup(h, cfg.tenant_header) if cfg.tenant_header else None,
    )


_TRUSTED_HEADERS: contextvars.ContextVar[Mapping[str, str] | None] = contextvars.ContextVar(
    "apx_tenant_trusted_headers", default=None
)


@contextmanager
def trusted_request_headers(headers: Mapping[str, str]) -> Iterator[None]:
    """Hand a served route's proxy headers to the ChatAgent for one turn.

    ``ChatAgent.predict`` sees only ``custom_inputs``, which the client
    controls, so tenant mode reads the upstream caller from these headers.
    A turn run outside a served route has none and is refused.
    """
    token = _TRUSTED_HEADERS.set(dict(headers))
    try:
        yield
    finally:
        _TRUSTED_HEADERS.reset(token)


def chat_tenant_id(cfg: TenantSqlConfig, custom_inputs: Mapping[str, Any] | None) -> str:
    """The ChatAgent turn's tenant: trusted route headers plus ``custom_inputs``."""
    return resolve_request_tenant_id(cfg, _TRUSTED_HEADERS.get(), custom_inputs)


def tenant_principal(principal: str | None, tenant_id: str) -> str:
    """The session/memory principal for *tenant_id* behind upstream *principal*.

    Distinct for every (caller, tenant) pair: a JSON pair, so no choice of
    caller or tenant string can collide with another pair.
    """
    return json.dumps(["tenant", principal, tenant_id])


@dataclass(frozen=True)
class TenantSqlSession:
    """One request's tenant: its id and a SQL client built from its token.

    Built per request and never shared across tenants. The client is separate
    from ``user_ws``; only tools that declare ``Dependencies.TenantSql`` see it.
    """

    tenant_id: str
    ws: WorkspaceClient
    warehouse_id: str

    def run(self, statement: str) -> list[dict[str, Any]]:
        """Run *statement* as the tenant on the pinned warehouse."""
        from ._sql import run_sql

        return run_sql(self.ws, statement, warehouse_id=self.warehouse_id, warm_up=False)


def open_tenant_session(cfg: TenantSqlConfig, tenant_id: str, *, host: str | None) -> TenantSqlSession:
    """Fetch (or reuse) *tenant_id*'s token and build its per-request SQL client."""
    from ._obo import make_obo_workspace_client

    if not host:
        raise TenantRefusedError("Tenant mode could not resolve the workspace host; refusing the request.")
    token = _cache_for(cfg).token(tenant_id)
    ws = make_obo_workspace_client({"user_token": token, "workspace_host": host})
    return TenantSqlSession(tenant_id=tenant_id, ws=ws, warehouse_id=cfg.warehouse_id)


def tenant_safe(fn: Any) -> Any:
    """Mark a tool as safe to run in tenant mode without per-tenant credentials.

    Use only for a tool that reaches no data through a workspace client the
    tenant token does not govern.
    """
    fn.__apx_tenant_safe__ = True
    return fn


def tenant_tool_problems(agent: BaseAgent, cfg: TenantSqlConfig) -> list[str]:
    """Why each tool in *agent* cannot run in tenant mode (empty when all can).

    A tool may declare ``Dependencies.TenantSql``, ``Principal``, ``Progress``
    or ``State``, or be marked :func:`tenant_safe`. A tool on any other
    credentialed dependency, a remote sub-agent, or an agent.toml platform tool
    is refused. No tool may expose a tenant parameter to the model.
    """
    from ._defaults import (
        _get_request,
        _get_sql_runner,
        _get_user_client,
        _get_workspace_client,
        get_databricks_headers,
    )
    from ._inspection import _inspect_tool_fn, _tool_dependency_callables
    from ._platform_tools import platform_tool_leaves
    from ._resources import _iter_sub_agents, _iter_tool_fns

    credentialed = {_get_user_client, _get_sql_runner, _get_workspace_client, get_databricks_headers, _get_request}
    problems: list[str] = []
    for fn in _iter_tool_fns(agent):
        name = getattr(fn, "__name__", repr(fn))
        exposed = [p for p in _inspect_tool_fn(fn).plain_params if p == cfg.tenant_field or "tenant" in p.lower()]
        if exposed:
            problems.append(f"{name}: exposes tenant parameter(s) {exposed} to the model")
        if getattr(fn, "__apx_tenant_safe__", False):
            continue
        if hasattr(fn, "__apx_sub_agent_url__"):
            problems.append(f"{name}: remote sub-agent tools cannot use per-tenant credentials")
            continue
        deps = sorted(
            dep for dep, target in _tool_dependency_callables(fn).items() if target in credentialed
        )
        if deps:
            problems.append(
                f"{name}: dependency {', '.join(deps)} cannot use per-tenant credentials "
                "(use Dependencies.TenantSql, or mark the tool tenant_safe)"
            )
    problems += [f"sub-agent {url}: cannot use per-tenant credentials" for url in _iter_sub_agents(agent)]
    if getattr(agent, "_apx_remote_leaf_bindings", {}):
        problems.append("bound remote leaves cannot use per-tenant credentials")
    problems += [f"platform_tools on {getattr(leaf, '_name', None)!r}: cannot use per-tenant credentials"
                 for leaf, _ in platform_tool_leaves(agent)]
    return problems


def require_tenant_safe_tools(agent: BaseAgent, cfg: TenantSqlConfig) -> None:
    """Raise ``ValueError`` when any tool cannot run in tenant mode."""
    problems = tenant_tool_problems(agent, cfg)
    if problems:
        raise ValueError("tenant_sql: tools refused in tenant mode:\n  - " + "\n  - ".join(problems))
