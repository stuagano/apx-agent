"""Unified OBO (on-behalf-of) header extraction.

The apx-agent SDK accepts OBO context in two conventions:

  * **Request body** (e.g. ``compile_to_chat_agent``, local dev, the eval
    bridge): the OBO token is plumbed through
    ``custom_inputs={"user_token": ..., "workspace_host": ...}``, so a pyfunc
    sees it in the request payload.

  * **Databricks Apps** (``compile_to_responses_agent``): the Apps proxy
    auto-injects ``X-Forwarded-Access-Token``, ``X-Forwarded-User``, and
    ``X-Forwarded-Email`` per request. The agent reads them directly from the
    incoming HTTP headers via ``mlflow.genai.agent_server.get_request_headers``.

Both conventions must end up at the same place — a per-request user-scoped
``WorkspaceClient`` whose tools see the calling user's grants. The single
source of truth is :func:`extract_obo_headers`, which normalizes BOTH input
shapes into a uniform dict::

    {"user_token": "...", "workspace_host": "...", "user_id": "...",
     "user_email": "..."}

Any field may be missing. Downstream consumers can plug ``user_token`` and
``workspace_host`` straight into ``WorkspaceClient(token=..., host=...)``.

Precedence rule (matters when both conventions are present in one request):

  1. ``custom_inputs.user_token`` — caller-supplied wins. This preserves the
     existing semantics from ``_invocations.py`` and the eval bridge, where a
     batch caller may want to override the route-injected token.
  2. ``X-Forwarded-Access-Token`` HTTP header — Apps runtime fallback.

The same ``custom_inputs``-first rule applies to ``workspace_host``
(``custom_inputs.workspace_host`` beats ``DATABRICKS_HOST``). For
``user_id`` / ``user_email`` (#615): in the Databricks Apps runtime, proxy
``X-Forwarded-User`` / ``X-Forwarded-Email`` win when present — body values
must not spoof session/memory/approval scoping. Outside Apps, ``custom_inputs``
still wins (local dev).
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Mapping

if TYPE_CHECKING:
    from ._defaults import DatabricksAppsHeaders

logger = logging.getLogger(__name__)

__all__ = [
    "ApxIdentityError",
    "apply_obo_to_custom_inputs",
    "apps_inbound_oauth_headers",
    "extract_obo_headers",
    "make_obo_workspace_client",
    "reauthorize_hint",
    "remote_hop_headers",
    "resolve_caller_token",
    "resolve_no_obo_or_raise",
    "resolve_ws_and_headers",
    "scope_session_key",
]


def reauthorize_hint(exc: Exception) -> RuntimeError | None:
    """Translate an OBO scope-denial 403 into a re-authorize instruction.

    Databricks Apps OBO tokens carry only the scopes the user consented to.
    When a bundle adds a ``user_api_scopes`` entry but the caller's token
    predates that grant, Databricks APIs 403 with ``Invalid scope, required
    scopes: …`` even though the bundle declares it. The fix is operational:
    the user must re-authorize the app to mint a token carrying the new scope.
    """
    msg = str(exc)
    if "required scopes" not in msg and "Invalid scope" not in msg:
        return None
    return RuntimeError(
        f"{msg}\n\n"
        "This is a stale OBO consent, not a missing bundle scope: the app's "
        "forwarded-user token predates a newly-added user_api_scope. "
        "Re-authorize the app (open its URL in a browser and approve the "
        "permissions prompt) to mint a token that carries the new scope, "
        "then retry."
    )


def apps_inbound_oauth_headers(*, oauth_token: str) -> dict[str, str]:
    """Authorization headers for calling a Databricks Apps URL as an API.

    The Apps URL is SSO for a PAT. Pass a user-to-machine or machine-to-machine
    OAuth access token, not ``DATABRICKS_TOKEN``. Does not log the token.
    """
    if not oauth_token:
        raise ValueError("oauth_token is required to call a Databricks Apps URL")
    if oauth_token.startswith("dapi"):
        raise ValueError(
            "PAT cannot invoke a Databricks Apps URL (SSO). Use U2M or M2M OAuth."
        )
    return {"Authorization": f"Bearer {oauth_token}"}

def resolve_caller_token(headers: DatabricksAppsHeaders) -> str | None:
    """The caller's OBO token from Apps request headers, or ``None``.

    The forwarded ``token`` header wins; only when it is absent does the
    durable-host ``auth_headers()`` resolver run — a closed request context
    raises there, and that error must propagate (fail closed).
    """
    token = headers.token.get_secret_value() if headers.token is not None else None
    if token is None and headers.auth_headers is not None:
        # Durable host: ask the SDK's request-user client now. A closed
        # request context raises here — fail closed, nothing is sent.
        token = headers.auth_headers()["Authorization"].removeprefix("Bearer ")
    return token


def remote_hop_headers(token: str | None, host: str | None = None) -> dict[str, str]:
    """The OBO headers to forward on a remote agent hop — the per-hop trust rule.

    Per-hop user OBO is the A2A trust boundary (docs/design/a2a-trust-model.md):
    the caller's user token rides to the callee, so the downstream hop runs
    under the user's grants. The token goes as ``X-Forwarded-Access-Token`` and
    as ``Authorization: Bearer`` — the Apps OAuth ingress authenticates on
    ``Authorization`` and 302s to login with only the forwarded token
    (live-proven app-to-app on ``*.databricksapps.com``). No token (local dev,
    no user in scope) forwards no credentials. Does not log the token.
    """
    forwarded: dict[str, str] = {}
    if token:
        forwarded["X-Forwarded-Access-Token"] = token
        forwarded["Authorization"] = f"Bearer {token}"
    if host:
        forwarded["X-Forwarded-Host"] = host
    return forwarded


# Scoping identity — always overwrite body with extract_obo_headers result (#615).
_IDENTITY_CUSTOM_INPUT_KEYS = frozenset({"user_id", "user_email"})


def apply_obo_to_custom_inputs(
    custom_inputs: dict[str, Any],
    obo: Mapping[str, Any],
) -> None:
    """Merge extracted OBO fields into ``custom_inputs`` in place.

    Token / host keys use ``setdefault`` (body wins). Identity keys
    (``user_id``, ``user_email``) always overwrite so Apps proxy identity
    cannot be stuck behind a spoofed body value after extraction (#615).
    """
    for key, val in obo.items():
        if key in _IDENTITY_CUSTOM_INPUT_KEYS:
            custom_inputs[key] = val
        else:
            custom_inputs.setdefault(key, val)


def scope_session_key(
    custom_inputs: "dict[str, Any] | None",
    principal: str | None,
    tenant_id: str | None = None,
) -> "dict[str, Any] | None":
    """Namespace the client ``session_id`` / ``thread_id`` by *principal* (#491).

    The checkpoint thread and conversation are keyed by the client-supplied
    session id. Without a principal component, two users who pick the same
    session id string collide on one thread/conversation — so on a shared-table
    App one user's history/pending interrupt can leak to another. Prefixing the
    key with a hash of the OBO principal isolates them.

    Transparent to clients: they always send the RAW session id, and the server
    re-derives the same namespaced key from their principal — so the same user
    resumes their own thread, while a different user with the same raw id gets a
    different key. Returns *custom_inputs* unchanged when there is no principal
    (local dev) — nothing to isolate by.

    In tenant mode, *tenant_id* is folded into the namespace, so two tenants
    behind the same upstream caller and raw session id get different keys.
    """
    if tenant_id is not None:
        from ._tenant_sql import tenant_principal  # noqa: PLC0415

        principal = tenant_principal(principal, tenant_id)
    if not custom_inputs or not principal:
        return custom_inputs
    from ._audit import hash_for_audit  # noqa: PLC0415

    ns = hash_for_audit(principal)
    scoped = dict(custom_inputs)
    for key in ("session_id", "thread_id"):
        if scoped.get(key):
            scoped[key] = f"{ns}:{scoped[key]}"
    return scoped

# Operators that genuinely run an agent as a service principal opt in here.
_SP_FALLBACK_ENV = "APX_ALLOW_SERVICE_PRINCIPAL_FALLBACK"

# G2: warn at most once per process when a request falls open to the app SP.
_warned_no_obo_in_app = False


class ApxIdentityError(PermissionError):
    """A served request resolved no caller identity and the fail-closed policy
    rejected it rather than run as the app service principal (G2)."""


def _sp_fallback_allowed() -> bool:
    """True when an operator has explicitly opted into the app-SP fallback.

    Absence of the env var means *not opted in* — i.e. fail closed. That safe
    default is the point of this gate, so we read with no inline default and
    treat unset (``None``) as disabled.
    """
    val = os.environ.get(_SP_FALLBACK_ENV)
    return val is not None and val.strip().lower() in ("1", "true", "yes", "on")


def resolve_no_obo_or_raise() -> None:
    """Identity policy for a served request that resolved **no** OBO user token.

    Fails CLOSED in the Databricks Apps (multi-user) runtime: raises
    :class:`ApxIdentityError` so the request is rejected rather than silently
    running tools as the app service principal (cross-user data access).

    Operators that genuinely run as a service principal opt in with
    ``APX_ALLOW_SERVICE_PRINCIPAL_FALLBACK=true``, which downgrades the reject to
    a one-time warning. Outside the Apps runtime (local dev) this is a no-op
    so the existing behavior is unchanged. See ``docs/design/served-path-guards-and-identity.md`` (G2).
    """
    if not _in_databricks_app():
        return
    if _sp_fallback_allowed():
        warn_once_no_obo_in_app()
        return
    raise ApxIdentityError(
        "Rejected: no OBO user token on this request in the Databricks Apps "
        "runtime. apx-agent fails closed — otherwise tools would run as the app "
        "service principal with cross-user data access. Forward the caller's "
        "X-Forwarded-Access-Token (or custom_inputs.user_token) per request."
        " To intentionally run as the app service principal, set "
        f"{_SP_FALLBACK_ENV}=true. See "
        "docs/design/served-path-guards-and-identity.md (G2)."
    )


def warn_once_no_obo_in_app() -> None:
    """Log one WARNING when a request resolves no OBO user token while running in
    the Databricks Apps (multi-user) runtime.

    In that case tools run as the **app service principal** (not the caller) and
    memory falls back to a single shared principal — cross-user identity bleed.
    Fires at most once per process. The fail-closed fix is tracked separately;
    see ``docs/design/served-path-guards-and-identity.md`` (G2).
    """
    global _warned_no_obo_in_app
    if _warned_no_obo_in_app or not _in_databricks_app():
        return
    _warned_no_obo_in_app = True
    logger.warning(
        "apx-agent: a request resolved no OBO user token in the Databricks Apps "
        "runtime — tools run as the app service principal (not the caller) and "
        "memory falls back to a shared principal (cross-user identity bleed). "
        "Forward X-Forwarded-Access-Token or custom_inputs.user_token per "
        "request. See docs/design/served-path-guards-and-identity.md (G2)."
    )


def _in_databricks_app() -> bool:
    """True when running inside the Databricks Apps runtime.

    Apps auto-injects reserved env vars including ``DATABRICKS_APP_NAME`` and
    ``DATABRICKS_APP_URL`` (see the Databricks Apps "system environment" docs).
    Their presence is a reliable App-context marker, used to suppress the
    ``X-Forwarded-Host`` workspace-host fallback (that header is the app's own
    hostname in an App, not the workspace API host).
    """
    return bool(
        os.environ.get("DATABRICKS_APP_NAME")
        or os.environ.get("DATABRICKS_APP_URL")
    )


def _coerce_headers(headers: Any) -> Mapping[str, str]:
    """Return a mapping-like view of ``headers``.

    Accepts:
      * ``None`` → ``{}``
      * ``dict[str, str]``
      * Any object with both ``.get`` and ``.items`` (``starlette.Headers``,
        ``requests.structures.CaseInsensitiveDict``, etc.).
      * Any object with just ``.get`` (treated as opaque getter).
      * Iterable of ``(key, value)`` tuples.
    """
    if headers is None:
        return {}
    if isinstance(headers, Mapping):
        return headers

    has_get = hasattr(headers, "get")
    has_items = hasattr(headers, "items")

    if has_get and has_items:
        class _GetItemsAdapter(Mapping):  # type: ignore[type-arg]
            """Wrap an object that has ``.get`` + ``.items`` but isn't a Mapping."""

            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def __getitem__(self, k: str) -> str:
                v = self._inner.get(k)
                if v is None:
                    raise KeyError(k)
                return v

            def get(self, k: str, default: Any = None) -> Any:
                return self._inner.get(k, default)

            def items(self):  # type: ignore[override]
                return list(self._inner.items())

            def __iter__(self):
                return iter(k for k, _ in self._inner.items())

            def __len__(self) -> int:
                return len(list(self._inner.items()))

        return _GetItemsAdapter(headers)

    if has_get:
        class _GetOnly(Mapping):  # type: ignore[type-arg]
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def __getitem__(self, k: str) -> str:
                v = self._inner.get(k)
                if v is None:
                    raise KeyError(k)
                return v

            def get(self, k: str, default: Any = None) -> Any:
                return self._inner.get(k, default)

            def __iter__(self):  # pragma: no cover — never iterated
                return iter(())

            def __len__(self) -> int:  # pragma: no cover
                return 0

        return _GetOnly(headers)

    try:
        return dict(headers)  # iterable of pairs as last resort
    except TypeError:
        return {}


def _header_lookup(headers: Mapping[str, str], name: str) -> str | None:
    """Case-insensitive header lookup with hyphen/underscore tolerance."""
    if not headers:
        return None

    # Direct hit
    if name in headers:
        v = headers.get(name)
        if v:
            return v

    # Case-insensitive / underscore-tolerant scan
    candidates = {
        name.lower(),
        name.replace("-", "_").lower(),
        name.replace("_", "-").lower(),
    }
    try:
        items = headers.items()  # type: ignore[attr-defined]
    except AttributeError:
        # The _GetOnly adapter has no items(). Try direct get on case variants.
        for variant in candidates:
            v = headers.get(variant, None)
            if v:
                return v
            v = headers.get(variant.upper(), None)
            if v:
                return v
            v = headers.get("-".join(p.capitalize() for p in variant.split("-")), None)
            if v:
                return v
        return None
    for k, v in items:
        if k and k.lower() in candidates and v:
            return v
    return None


def extract_obo_headers(
    *,
    custom_inputs: Mapping[str, Any] | None = None,
    headers: Any = None,
) -> dict[str, str]:
    """Normalize OBO context from either runtime convention.

    Args:
        custom_inputs: The ``custom_inputs`` dict on a ``ChatAgentRequest`` or
            ``ResponsesAgentRequest`` (passed verbatim through to the agent). May contain ``user_token``,
            ``workspace_host``, ``user_id``, ``user_email``.
        headers: Per-request HTTP headers. Accepts dicts, starlette
            ``Headers``, or any object exposing ``.get(name, default)``. The
            recognized header names are:

              * ``X-Forwarded-Access-Token`` — OBO token injected by the
                Databricks Apps proxy.
              * ``X-Forwarded-User`` — Databricks user id.
              * ``X-Forwarded-Email`` — User email.

    Returns:
        Dict with keys ``user_token``, ``workspace_host``, ``user_id``, and
        ``user_email``. Keys whose value is unknown are omitted. The output
        is suitable to spread into a ``WorkspaceClient`` call via::

            obo = extract_obo_headers(custom_inputs=..., headers=...)
            ws = WorkspaceClient(token=obo["user_token"], host=obo["workspace_host"])

    Precedence:
      * ``user_token`` — ``custom_inputs`` wins over headers (body callers
        supply the token in the request).
      * ``workspace_host`` — ``custom_inputs`` > ``DATABRICKS_HOST`` >
        ``X-Forwarded-Host`` (outside Apps only).
      * ``user_id`` / ``user_email`` — in the Databricks Apps runtime, proxy
        ``X-Forwarded-*`` headers win when present (#615); otherwise
        ``custom_inputs`` wins (local dev).
    """
    ci = dict(custom_inputs) if custom_inputs else {}
    hdrs = _coerce_headers(headers)
    out: dict[str, str] = {}

    # --- user_token (load-bearing field) -----------------------------------
    token = ci.get("user_token")
    if not token:
        token = _header_lookup(hdrs, "X-Forwarded-Access-Token")
    if token:
        out["user_token"] = str(token)

    # --- workspace_host ----------------------------------------------------
    # Precedence: caller-supplied custom_inputs > DATABRICKS_HOST env (Apps
    # runtime injects the workspace API host here) > X-Forwarded-Host (last
    # resort — in Apps this is the App's public hostname, NOT the workspace
    # API URL, so it's only useful for non-Apps proxies that pass the API
    # host through). Verified on fe-stable 2026-05-20: the App proxy's
    # X-Forwarded-Host is the user-facing app subdomain and using it as the
    # workspace_host produces a hostname that does not serve the workspace
    # REST API.
    host = ci.get("workspace_host")
    if not host:
        host = os.environ.get("DATABRICKS_HOST")
    if not host and not _in_databricks_app():
        # X-Forwarded-Host last resort — ONLY outside the Databricks Apps
        # runtime. Inside an App this header is the app's OWN public hostname
        # (…databricksapps.com), NOT the workspace REST API host. Using it as
        # workspace_host makes user-scoped SDK calls loop back to the app
        # (which doesn't serve /api/2.0/*), each attempt read-times-out at 60s
        # and the SDK retries to its 300s ceiling → a 5-minute hang. In-App we
        # rely on DATABRICKS_HOST (auto-injected); if it's anomalously absent
        # we leave workspace_host unset so the SDK fails fast with a clear
        # config error instead of hanging. Kept for non-Apps proxies that do
        # pass the workspace API host through this header.
        host = _header_lookup(hdrs, "X-Forwarded-Host")
    if host:
        out["workspace_host"] = str(host)

    # --- user_id / user_email (#615) ----------------------------------------
    # In Apps, the proxy identity is authoritative for session/memory/approval
    # scoping. A client-supplied custom_inputs.user_id must not override
    # X-Forwarded-User (confused-deputy / cross-principal resume). Outside
    # Apps (local dev), custom_inputs still wins.
    header_user = _header_lookup(hdrs, "X-Forwarded-User")
    if _in_databricks_app() and header_user:
        out["user_id"] = str(header_user)
    else:
        user_id = ci.get("user_id") or header_user
        if user_id:
            out["user_id"] = str(user_id)

    header_email = _header_lookup(hdrs, "X-Forwarded-Email")
    if _in_databricks_app() and header_email:
        out["user_email"] = str(header_email)
    else:
        user_email = ci.get("user_email") or header_email
        if user_email:
            out["user_email"] = str(user_email)

    return out


@dataclass(frozen=True)
class _WsAndHeaders:
    """Distinct per-request user/service clients plus identity headers.

    Shared result of :func:`resolve_ws_and_headers`; the ChatAgent runtime
    exposes it as ``_chat_agent._WsAndHeaders`` and the ResponsesAgent runtime
    as ``_responses_agent._WsAuth``.
    """

    user_ws: Any | None
    service_ws: Any
    headers: Any  # DatabricksAppsHeaders | None


def resolve_ws_and_headers(
    *,
    custom_inputs: dict[str, Any] | None,
    headers: Any = None,
    ambient_user_ws: bool,
) -> _WsAndHeaders:
    """Resolve distinct user/service clients and request identity headers.

    One pipeline for both runtimes (#1722): :func:`extract_obo_headers`
    normalizes identity from ``custom_inputs`` and, when ``headers`` is given,
    the inbound Apps request headers; the service client always uses the
    ambient App/default auth chain; the user client is built from the OBO
    token — or, only when ``ambient_user_ws`` is set and the process is not
    running inside a Databricks App, from the ambient auth chain. Inside an
    App the user slot is never filled with the App service client.

    Args:
        custom_inputs: ``custom_inputs`` from the request (may carry
            ``user_token`` / ``workspace_host`` / ``user_id`` / ``user_email``).
        headers: Inbound HTTP request headers to consider for identity, or
            ``None`` when the runtime has no HTTP-header source.
        ambient_user_ws: Whether a tokenless request outside a Databricks App
            gets an ambient user client.

    Returns:
        A :class:`_WsAndHeaders`. ``headers`` is a
        :class:`DatabricksAppsHeaders` instance when a ``user_token`` or a
        ``user_id`` is present, else ``None``. The token is the load-bearing
        field — it's what A2A forwarding passes downstream — so a request that
        carries a token but no user_id must still produce headers, else the
        sub-agent hop launders the caller's privilege away (#467). With
        neither present ``headers`` stays ``None`` to preserve the
        null-principal semantics tools rely on via ``if ctx.headers``.
    """
    from pydantic import SecretStr

    from ._defaults import DatabricksAppsHeaders, _make_workspace_client

    obo = extract_obo_headers(custom_inputs=custom_inputs, headers=headers)

    # The user slot is only ever filled by the caller's OBO token (or, outside
    # an App, the ambient dev auth) — never the App service principal.
    if obo.get("user_token"):
        user_ws = _make_workspace_client(
            token=obo["user_token"],
            host=obo.get("workspace_host"),
        )
    elif ambient_user_ws and not _in_databricks_app():
        user_ws = _make_workspace_client()
    else:
        user_ws = None

    service_ws = _make_workspace_client()

    req_headers: Any = None
    token_raw = obo.get("user_token")
    if token_raw or obo.get("user_id"):
        req_headers = DatabricksAppsHeaders(
            host=obo.get("workspace_host"),
            user_name=None,
            user_id=obo.get("user_id"),
            user_email=obo.get("user_email"),
            request_id=None,
            token=SecretStr(token_raw) if token_raw else None,
        )

    return _WsAndHeaders(
        user_ws=user_ws,
        service_ws=service_ws,
        headers=req_headers,
    )


def make_obo_workspace_client(obo: Mapping[str, Any]) -> Any:
    """Build a ``WorkspaceClient`` that authenticates as the calling user.

    Apps containers ship with the App service principal's ``DATABRICKS_CLIENT_ID`` /
    ``DATABRICKS_CLIENT_SECRET`` in the environment for ambient SP auth. Passing
    ``token=`` and ``host=`` directly to ``WorkspaceClient`` does NOT suppress
    those ambient credentials — the SDK's ``Config.validate`` raises
    ``"more than one authorization method configured: oauth and pat"`` because
    both PAT (the OBO token) and OAuth M2M (the SP env vars) are present.

    This helper constructs an explicit ``Config`` with ``auth_type="pat"`` so
    the SDK uses ONLY the OBO token. The resulting WorkspaceClient's API calls
    run as the calling user (the principal the OBO token was minted for), not
    the App SP.

    Verified on fe-stable 2026-05-20: with this helper, ``current_user.me()``
    returns the calling user's email; without it the bare-``token=`` pattern
    fails with the multi-auth ValueError.

    Args:
        obo: Dict returned by :func:`extract_obo_headers`. Must contain
            ``user_token`` and ``workspace_host``.

    Returns:
        A ``databricks.sdk.WorkspaceClient`` configured for OBO auth.

    Raises:
        ImportError: If ``databricks-sdk`` is not installed.
        ValueError: If ``obo`` is missing ``user_token`` or ``workspace_host``.
    """
    token = obo.get("user_token")
    host = obo.get("workspace_host")
    if not token:
        raise ValueError("make_obo_workspace_client: obo['user_token'] is required")
    if not host:
        raise ValueError("make_obo_workspace_client: obo['workspace_host'] is required")
    try:
        from databricks.sdk import WorkspaceClient
        from databricks.sdk.core import Config
    except ImportError as exc:  # pragma: no cover — defensive
        raise ImportError(
            "make_obo_workspace_client requires databricks-sdk; "
            "install apx-agent[runtime]."
        ) from exc
    cfg = Config(host=str(host), token=str(token), auth_type="pat")
    return WorkspaceClient(config=cfg)
