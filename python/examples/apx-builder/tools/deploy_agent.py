from databricks.sdk.errors import NotFound
from apx_agent import Dependencies

from tools.scaffold_project import _validate_app_name


def deploy_agent(app_name: str, workspace_path: str, ws: Dependencies.UserClient) -> str:
    """Create (if needed) and deploy an apx-agent project as a Databricks App. Returns app_name."""
    app_name = _validate_app_name(app_name)
    try:
        ws.apps.get(app_name)
    except NotFound:
        ws.apps.create(name=app_name, description="Agent built by apx-builder")

    ws.apps.deploy(app_name=app_name, source_code_path=workspace_path)
    try:
        _record_in_registry(app_name, ws)
    except Exception as exc:
        # The deploy succeeded; report the registry failure without hiding it.
        return f"{app_name}\nwarning: deployed, but the agent-registry write failed: {exc}"
    return app_name


def _record_in_registry(app_name: str, ws: Dependencies.UserClient) -> None:
    """Promote the deployed app in the agent registry (#1438).

    Upserts the app's prod row and retires the same-named preview it replaced
    (e.g. its sandbox preview). A failed deploy never reaches this, so no prod
    row is written for an app that did not go out.
    """
    from apx_agent import promote_agent_to_prod
    from apx_agent._registry import resolve_registry_tables

    try:
        endpoint_url = ws.apps.get(app_name).url
    except Exception:
        # A missing URL must not hide the promotion: record the row without it.
        endpoint_url = None
    tables = resolve_registry_tables(ws)
    promote_agent_to_prod(
        name=app_name,
        description="Agent built by apx-builder",
        endpoint_url=endpoint_url,
        registry_table=tables.agents,
        ws=ws,
    )
