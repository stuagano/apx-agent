"""Pin the _publish.py registry MERGE templates to their pre-builder SQL.

The three MERGEs write the live UC registry and are never run against a real
warehouse in CI, so each template built by ``_merge_from_spec`` is compared
to the literal pre-refactor SQL below after whitespace normalization: any
token change — a reordered column, a different COALESCE rule, a lost
placeholder — fails here.
"""

from __future__ import annotations

from apx_agent import _publish


def _norm(sql: str) -> str:
    return " ".join(sql.split())


_REGISTRY_MERGE_BEFORE = """
MERGE INTO {table} AS target
USING (SELECT
  {agent_id}   AS agent_id,
  {name}       AS name,
  {display_name} AS display_name,
  {description} AS description,
  {endpoint_url} AS endpoint_url,
  {endpoint_type} AS endpoint_type,
  {workspace_host} AS workspace_host,
  {supervisor_agent_id} AS supervisor_agent_id,
  {published_by} AS published_by,
  {published_at} AS published_at,
  {updated_at}  AS updated_at,
  {runtime_target} AS runtime_target,
  {stage}       AS stage,
  {owner}       AS owner
) AS src ON target.agent_id = src.agent_id
WHEN MATCHED THEN UPDATE SET
  name = src.name,
  display_name = src.display_name,
  description = src.description,
  endpoint_url = src.endpoint_url,
  endpoint_type = src.endpoint_type,
  workspace_host = src.workspace_host,
  supervisor_agent_id = COALESCE(src.supervisor_agent_id, target.supervisor_agent_id),
  published_by = src.published_by,
  updated_at = src.updated_at,
  runtime_target = src.runtime_target,
  stage = COALESCE(target.stage, src.stage),
  owner = COALESCE(target.owner, src.owner)
WHEN NOT MATCHED THEN INSERT (
  agent_id, name, display_name, description, endpoint_url, endpoint_type,
  workspace_host, supervisor_agent_id, published_by, published_at, updated_at,
  runtime_target, stage, owner
) VALUES (
  src.agent_id, src.name, src.display_name, src.description, src.endpoint_url,
  src.endpoint_type, src.workspace_host, src.supervisor_agent_id,
  src.published_by, src.published_at, src.updated_at,
  src.runtime_target, src.stage, src.owner
)
"""

_SANDBOX_PREVIEW_MERGE_BEFORE = """
MERGE INTO {table} AS target
USING (SELECT
  {agent_id}   AS agent_id,
  {name}       AS name,
  {display_name} AS display_name,
  {description} AS description,
  {workspace_host} AS workspace_host,
  {published_by} AS published_by,
  {published_at} AS published_at,
  {updated_at}  AS updated_at,
  'sandbox'    AS runtime_target,
  'preview'    AS stage,
  {owner}      AS owner,
  {version}    AS version,
  {sandbox_name} AS sandbox_name,
  {expires_at} AS expires_at,
  {status}     AS status,
  {last_seen}  AS last_seen
) AS src ON target.agent_id = src.agent_id
WHEN MATCHED THEN UPDATE SET
  name = src.name,
  display_name = src.display_name,
  description = src.description,
  workspace_host = src.workspace_host,
  published_by = src.published_by,
  updated_at = src.updated_at,
  runtime_target = src.runtime_target,
  stage = src.stage,
  owner = COALESCE(target.owner, src.owner),
  version = src.version,
  sandbox_name = src.sandbox_name,
  expires_at = src.expires_at,
  status = src.status,
  last_seen = src.last_seen
WHEN NOT MATCHED THEN INSERT (
  agent_id, name, display_name, description, workspace_host, published_by,
  published_at, updated_at, runtime_target, stage, owner, version,
  sandbox_name, expires_at, status, last_seen
) VALUES (
  src.agent_id, src.name, src.display_name, src.description, src.workspace_host,
  src.published_by, src.published_at, src.updated_at, src.runtime_target,
  src.stage, src.owner, src.version, src.sandbox_name, src.expires_at,
  src.status, src.last_seen
)
"""

_PROMOTE_MERGE_BEFORE = """
MERGE INTO {table} AS target
USING (SELECT
  {agent_id}   AS agent_id,
  {name}       AS name,
  {display_name} AS display_name,
  {description} AS description,
  {endpoint_url} AS endpoint_url,
  'apps'       AS endpoint_type,
  {workspace_host} AS workspace_host,
  {published_by} AS published_by,
  {published_at} AS published_at,
  {updated_at}  AS updated_at,
  'app'        AS runtime_target,
  'prod'       AS stage,
  {owner}      AS owner,
  {run_as}     AS run_as,
  {version}    AS version
) AS src ON target.agent_id = src.agent_id
WHEN MATCHED THEN UPDATE SET
  name = src.name,
  display_name = src.display_name,
  description = src.description,
  endpoint_url = COALESCE(src.endpoint_url, target.endpoint_url),
  endpoint_type = src.endpoint_type,
  workspace_host = src.workspace_host,
  published_by = src.published_by,
  updated_at = src.updated_at,
  runtime_target = src.runtime_target,
  stage = src.stage,
  owner = COALESCE(target.owner, src.owner),
  run_as = COALESCE(src.run_as, target.run_as),
  version = COALESCE(src.version, target.version)
WHEN NOT MATCHED THEN INSERT (
  agent_id, name, display_name, description, endpoint_url, endpoint_type,
  workspace_host, published_by, published_at, updated_at, runtime_target,
  stage, owner, run_as, version
) VALUES (
  src.agent_id, src.name, src.display_name, src.description, src.endpoint_url,
  src.endpoint_type, src.workspace_host, src.published_by, src.published_at,
  src.updated_at, src.runtime_target, src.stage, src.owner, src.run_as,
  src.version
)
"""


def test_registry_merge_matches_pre_builder_sql() -> None:
    assert _norm(_publish._REGISTRY_MERGE) == _norm(_REGISTRY_MERGE_BEFORE)


def test_sandbox_preview_merge_matches_pre_builder_sql() -> None:
    assert _norm(_publish._SANDBOX_PREVIEW_MERGE) == _norm(_SANDBOX_PREVIEW_MERGE_BEFORE)


def test_promote_merge_matches_pre_builder_sql() -> None:
    assert _norm(_publish._PROMOTE_MERGE) == _norm(_PROMOTE_MERGE_BEFORE)
