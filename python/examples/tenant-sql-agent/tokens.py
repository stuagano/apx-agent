"""Sample tenant token provider — a stand-in for a real token service.

apx-agent calls ``for_tenant`` with a validated tenant id and runs the SQL it
gets back as that token. This sample reads per-tenant tokens from environment
variables so the example runs without any other moving parts:

    TENANT_SQL_TOKEN_ACME=<token for the acme principal>
    TENANT_SQL_TOKEN_GLOBEX=<token for the globex principal>

The env var name is the tenant id uppercased with every non-alphanumeric
character replaced by ``_`` (``acme`` -> ``TENANT_SQL_TOKEN_ACME``).

A real deployment replaces the lookup with a call to its own token service
(one service principal per tenant, or whatever issues tenant-scoped
credentials); the contract apx-agent sees — ``(tenant_id) -> TenantToken`` —
stays the same.

Tokens are secrets: this module never logs or prints them, and neither does
apx-agent (tenant ids appear in logs only as audit hashes).
"""
from __future__ import annotations

import os
import re
import time

from apx_agent import TenantToken

_ENV_PREFIX = "TENANT_SQL_TOKEN_"
# How long the stand-in claims its env-var tokens live. A real provider
# returns the token's actual expiry so the cache refreshes before it lapses.
_STAND_IN_TTL_S = 3600.0


def _env_name(tenant_id: str) -> str:
    return _ENV_PREFIX + re.sub(r"[^A-Z0-9]", "_", tenant_id.upper())


def for_tenant(tenant_id: str) -> TenantToken:
    """The token for *tenant_id* from the environment.

    Raises ``KeyError`` when no token is configured for the tenant; apx-agent
    turns any provider exception into a refusal before any SQL runs.
    """
    token = os.environ.get(_env_name(tenant_id))
    if not token:
        raise KeyError(f"no token configured for this tenant (set {_env_name(tenant_id)})")
    return TenantToken(token, expires_at=time.time() + _STAND_IN_TTL_S)
