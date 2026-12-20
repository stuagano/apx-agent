"""Bring-your-own per-tenant SQL credentials for row-level filtering.

Many deployments serve several external tenants through one app service
principal. Tenant mode (the ``tenant_sql=`` agent setting) lets
the app register a provider that turns a tenant id into a token; SQL tools that
opt in (``sql_tool(tenant=True)`` or ``Dependencies.TenantSql``) run as that
token on a pinned warehouse, so warehouse views can apply row-level filters.

apx-agent does not mint these tokens unless the app opts into the built-in
provider (``provider="apx:custom_claim"``), which mints the app service
principal's OAuth token with ``custom_claim=<tenant_id>`` so one service
principal plus a dynamic view or ABAC policy filters rows per tenant. It owns
four things:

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

import base64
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
from typing import TYPE_CHECKING, Any, TypeVar, cast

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
    "chat_optional_tenant_id",
    "chat_tenant_id",
    "open_tenant_session",
    "require_tenant_safe_tools",
    "resolve_optional_request_tenant_id",
    "resolve_optional_tenant_id",
    "resolve_request_tenant_id",
    "resolve_tenant_id",
    "tenant_principal",
    "tenant_safe",
    "tenant_sql_for",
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
        except TenantRefusedError:
            raise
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


def _provider_for(cfg: TenantSqlConfig) -> Callable[[str], str | TenantToken]:
    """The token provider *cfg* selects: the built-in custom-claim minter or ``module:attr``."""
    from ._models import CUSTOM_CLAIM_PROVIDER

    if cfg.provider == CUSTOM_CLAIM_PROVIDER:
        def provide(tenant_id: str) -> TenantToken:
            return _mint_custom_claim_token(tenant_id, grant=cfg.claim_grant)

        return provide
    module_name, attr = cfg.provider.split(":")
    provider = getattr(importlib.import_module(module_name), attr)
    if not callable(provider):
        raise TypeError(f"tenant_sql.provider {cfg.provider!r} is not callable")
    return cast("Callable[[str], str | TenantToken]", provider)


def _cache_for(cfg: TenantSqlConfig) -> TenantTokenCache:
    """The process-wide cache for *cfg*'s provider, built on first use."""
    key = cfg.model_dump_json()
    with _caches_lock:
        cache = _caches.get(key)
        if cache is None:
            cache = TenantTokenCache(
                _provider_for(cfg),
                refresh_before_s=cfg.refresh_before_s,
                default_ttl_s=cfg.default_ttl_s,
                max_tenants=cfg.max_tenants,
            )
            _caches[key] = cache
        return cache


# --- built-in OAuth custom identity claim provider ----------------------------
#
# https://docs.databricks.com/aws/en/dev-tools/auth/oauth-custom-identity-claims
# One service principal serves every tenant: the token carries
# ``custom_claim=<tenant_id>`` and Unity Catalog filters rows with
# ``current_oauth_custom_identity_claim()``. The claim is readable by anyone
# holding the token, so it is always the validated tenant id — never a secret.

_TOKEN_EXCHANGE_GRANT = "urn:ietf:params:oauth:grant-type:token-exchange"
_JWT_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:jwt"
_MAX_CLAIM_CHARS = 1000


def _validate_claim_value(claim: str) -> None:
    """Refuse a claim the token endpoint would reject with ``400 invalid_request``.

    Printable ASCII only (spaces and punctuation allowed), not blank, at most
    1,000 characters. Runs before any token request, so an invalid tenant id
    is refused before any SQL runs.
    """
    if (
        not claim
        or len(claim) > _MAX_CLAIM_CHARS
        or not claim.strip()
        or any(ord(c) < 0x20 or ord(c) > 0x7E for c in claim)
    ):
        raise TenantRefusedError(
            "The tenant id is not a valid OAuth custom claim (printable ASCII, "
            "not blank, at most 1000 characters); refusing the request."
        )


def _oidc_token_request(url: str, data: dict[str, str], auth: tuple[str, str] | None) -> TenantToken:
    """One POST to the workspace OIDC token endpoint.

    The response body is never logged and never included in an error: it may
    carry the freshly minted token.
    """
    import httpx

    try:
        resp = httpx.post(url, data=data, auth=auth, timeout=30)
    except httpx.HTTPError as exc:
        raise TenantRefusedError(f"Could not reach the token endpoint ({type(exc).__name__}); refusing the request.") from exc
    if resp.status_code != 200:
        raise TenantRefusedError(f"The token endpoint returned HTTP {resp.status_code}; refusing the request.")
    body = resp.json()
    token = body.get("access_token")
    if not isinstance(token, str) or not token:
        raise TenantRefusedError("The token endpoint returned no access token; refusing the request.")
    expires_in = body.get("expires_in")
    return TenantToken(token, time.time() + float(expires_in) if expires_in else None)


def _custom_claim_of(token: str) -> str | None:
    """The custom identity claim in a minted JWT; ``None`` when absent or undecodable.

    Inspection only — the token arrives over TLS from the workspace's own
    token endpoint and is used as a bearer secret either way.
    """
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except ValueError:
        return None
    custom = payload.get("custom")
    return custom.get("claim") if isinstance(custom, dict) else None


def _mint_custom_claim_token(tenant_id: str, *, grant: str) -> TenantToken:
    """Mint the app service principal's OAuth token with ``custom_claim=<tenant_id>``.

    Credentials come from the Databricks SDK config (the app service
    principal's ``DATABRICKS_CLIENT_ID`` / ``DATABRICKS_CLIENT_SECRET``,
    injected on Databricks Apps). ``grant="token_exchange"`` mints a plain
    service-principal token first and exchanges it with the claim. The minted
    token's claim is read back: an exchange on a token that already carries a
    claim keeps that claim, and running as the wrong tenant is never allowed.
    """
    _validate_claim_value(tenant_id)
    from databricks.sdk.config import Config

    dcfg = Config()
    host, client_id, client_secret = dcfg.host, dcfg.client_id, dcfg.client_secret
    if not host or not client_id or not client_secret:
        raise TenantRefusedError(
            "The built-in custom-claim provider needs the app service principal's "
            "OAuth credentials (host, client id and client secret) in the Databricks "
            "SDK config; refusing the request."
        )
    url = f"{host.rstrip('/')}/oidc/v1/token"
    if grant == "token_exchange":
        subject = _oidc_token_request(url, {"grant_type": "client_credentials", "scope": "sql"}, (client_id, client_secret))
        issued = _oidc_token_request(url, {
            "grant_type": _TOKEN_EXCHANGE_GRANT,
            "client_id": client_id,
            "subject_token": subject.token,
            "subject_token_type": _JWT_TOKEN_TYPE,
            "scope": "sql",
            "custom_claim": tenant_id,
        }, None)
    else:
        issued = _oidc_token_request(
            url,
            {"grant_type": "client_credentials", "scope": "sql", "custom_claim": tenant_id},
            (client_id, client_secret),
        )
    if _custom_claim_of(issued.token) != tenant_id:
        raise TenantRefusedError(
            "The token endpoint did not mint the requested custom claim; refusing "
            "rather than run SQL as the wrong tenant."
        )
    return issued


def tenant_sql_for(agent: Any) -> TenantSqlConfig | None:
    """The agent's claim-path config, or ``None``.

    A declared ``tenant_sql=`` wins; otherwise ``query_identity=`` with
    ``trusted_callers`` derives the equivalent config (#1448). Read the config
    through here so direct ``compile_to_langgraph`` / ``chat_agent_for`` calls
    — which never pass through ``setup_agent`` wiring — behave like served ones.
    """
    cfg = getattr(agent, "tenant_sql", None)
    if cfg is not None:
        return cfg
    qi = getattr(agent, "query_identity", None)
    if qi is not None and qi.trusted_callers:
        return qi._as_tenant_sql()
    return None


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


_T = TypeVar("_T")


def _resolve_request_tenant(
    cfg: TenantSqlConfig,
    headers: Any,
    fields: Mapping[str, Any] | None,
    resolver: Callable[..., _T],
) -> _T:
    """The header reading shared by the request tenant resolvers.

    Reads the upstream caller from ``X-Forwarded-User`` / ``X-Forwarded-Email``
    and the tenant from ``cfg.tenant_header`` in *headers*, never from
    *fields*, then passes them to *resolver* with *fields*.
    """
    from ._obo import _coerce_headers, _header_lookup

    h = _coerce_headers(headers)
    return resolver(
        cfg,
        callers=(_header_lookup(h, "X-Forwarded-User"), _header_lookup(h, "X-Forwarded-Email")),
        fields=fields,
        header_value=_header_lookup(h, cfg.tenant_header) if cfg.tenant_header else None,
    )


def resolve_request_tenant_id(
    cfg: TenantSqlConfig, headers: Any, fields: Mapping[str, Any] | None
) -> str:
    """:func:`resolve_tenant_id` for an HTTP request behind the Apps proxy.

    The upstream caller is read only from ``X-Forwarded-User`` /
    ``X-Forwarded-Email`` in *headers*, never from *fields*.
    """
    return _resolve_request_tenant(cfg, headers, fields, resolve_tenant_id)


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


def resolve_optional_tenant_id(
    cfg: TenantSqlConfig,
    *,
    callers: Iterable[str | None],
    fields: Mapping[str, Any] | None,
    header_value: str | None = None,
) -> str | None:
    """The request's claim value, or ``None`` when it names none.

    The lenient counterpart of :func:`resolve_tenant_id`, used when the agent
    declares ``query_identity=``: a request naming no external user or tenant
    resolves to ``None`` and runs as the OBO user or the app service
    principal. A request that *does* name one faces the full trusted-caller
    rules — an untrusted, anonymous, or malformed claim is refused, never
    silently dropped.
    """
    from_field = fields.get(cfg.tenant_field) if fields else None
    if from_field is None and header_value is None:
        return None
    return resolve_tenant_id(cfg, callers=callers, fields=fields, header_value=header_value)


def resolve_optional_request_tenant_id(
    cfg: TenantSqlConfig, headers: Any, fields: Mapping[str, Any] | None
) -> str | None:
    """:func:`resolve_optional_tenant_id` for an HTTP request behind the Apps proxy."""
    return _resolve_request_tenant(cfg, headers, fields, resolve_optional_tenant_id)


def chat_optional_tenant_id(cfg: TenantSqlConfig, custom_inputs: Mapping[str, Any] | None) -> str | None:
    """The ChatAgent turn's claim value: trusted route headers plus ``custom_inputs``."""
    return resolve_optional_request_tenant_id(cfg, _TRUSTED_HEADERS.get(), custom_inputs)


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
    """Raise ``ValueError`` when any tool cannot run under the claim path."""
    problems = tenant_tool_problems(agent, cfg)
    if not problems:
        return
    if getattr(agent, "query_identity", None) is not None:
        raise ValueError("query_identity: tools refused under the custom-claim path:\n  - " + "\n  - ".join(problems))
    raise ValueError("tenant_sql: tools refused in tenant mode:\n  - " + "\n  - ".join(problems))
