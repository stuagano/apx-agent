"""Tests for RemoteDatabricksAgent and _url_to_app_name."""

from __future__ import annotations

import json
import re
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch, PropertyMock

import pytest
import httpx

from apx_agent._remote import (
    RemoteDatabricksAgent,
    _continue_request,
    _trusted_origin,
    _url_to_app_name,
)
from apx_agent._models import Message


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_request(headers: dict[str, str] | None = None) -> MagicMock:
    """Build a minimal FastAPI Request mock."""
    req = MagicMock()
    req.headers = headers or {}
    return req


def make_card_data(
    name: str = "data-inspector",
    description: str = "Inspects data",
    url: str = "https://data-inspector.workspace.databricksapps.com",
    skills: list[dict] | None = None,
) -> dict:
    return {
        "name": name,
        "description": description,
        "url": url,
        "skills": skills
        or [{"id": "inspect", "name": "inspect", "description": "Inspect a table"}],
    }


def make_responses_payload(text: str) -> dict:
    return {
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text}],
            }
        ]
    }


def make_httpx_response(data: dict, status_code: int = 200) -> MagicMock:
    """Build a mock httpx Response."""
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    resp.json.return_value = data
    resp.text = json.dumps(data)
    resp.raise_for_status = MagicMock()
    if status_code >= 400:
        resp.raise_for_status.side_effect = httpx.HTTPStatusError(
            message=f"HTTP {status_code}",
            request=MagicMock(),
            response=resp,
        )
    return resp


@pytest.mark.asyncio
async def test_sdk_preserves_preconverted_responses_tool_pairs() -> None:
    items = [
        {"role": "user", "content": "price"},
        {"type": "function_call", "name": "review", "arguments": "{}", "call_id": "review-1"},
        {"type": "function_call_output", "output": "reviewed", "call_id": "review-1"},
    ]
    client = MagicMock()
    client.responses.create = AsyncMock(return_value=MagicMock(output_text="approved"))
    remote = RemoteDatabricksAgent("https://pricing.example/card", app_name="pricing")
    with (
        patch("databricks_openai.AsyncDatabricksOpenAI", return_value=client),
        patch.object(remote, "_init_quietly", AsyncMock()),
    ):
        result = await remote._run_with_incoming_headers(items, {})
    assert result == "approved"
    assert client.responses.create.call_args.kwargs["input"] == items


# ---------------------------------------------------------------------------
# _url_to_app_name
# ---------------------------------------------------------------------------


class TestUrlToAppName:
    def test_returns_none_for_non_databricks_url(self):
        assert _url_to_app_name("https://example.com/path") is None

    def test_returns_none_for_empty_string(self):
        assert _url_to_app_name("") is None

    def test_workspace_subdomain_pattern(self):
        url = "https://data-inspector.workspace.databricksapps.com"
        result = _url_to_app_name(url)
        # No long numeric suffix → returns full first segment
        assert result == "data-inspector"

    def test_strips_long_numeric_suffix(self):
        # Pattern: <app-name>-<workspace-id>.cloud.databricksapps.com
        # workspace-id is a long numeric string (>8 digits)
        url = "https://myapp-1234567890.cloud.databricksapps.com"
        result = _url_to_app_name(url)
        assert result == "myapp"

    def test_preserves_hyphens_in_app_name(self):
        url = "https://my-cool-app-1234567890.cloud.databricksapps.com"
        result = _url_to_app_name(url)
        assert result == "my-cool-app"

    def test_does_not_strip_short_numeric_suffix(self):
        # Short numeric segments (≤8 digits) are part of the app name
        url = "https://app-123.workspace.databricksapps.com"
        result = _url_to_app_name(url)
        assert result == "app-123"

    def test_returns_none_for_none_url(self):
        assert _url_to_app_name(None) is None  # type: ignore[arg-type]

    def test_handles_url_with_path(self):
        url = "https://data-inspector.workspace.databricksapps.com/.well-known/agent.json"
        result = _url_to_app_name(url)
        assert result == "data-inspector"


# ---------------------------------------------------------------------------
# RemoteDatabricksAgent — construction
# ---------------------------------------------------------------------------


class TestRemoteDatabricksAgentConstruction:
    def test_strips_well_known_suffix_from_card_url(self):
        card_url = "https://data-inspector.workspace.databricksapps.com/.well-known/agent.json"
        agent = RemoteDatabricksAgent(card_url)
        assert agent._base_url == "https://data-inspector.workspace.databricksapps.com"

    def test_infers_app_name_from_base_url(self):
        card_url = "https://data-inspector.workspace.databricksapps.com/.well-known/agent.json"
        agent = RemoteDatabricksAgent(card_url)
        assert agent.app_name == "data-inspector"

    def test_explicit_app_name_overrides_inferred(self):
        card_url = "https://data-inspector.workspace.databricksapps.com/.well-known/agent.json"
        agent = RemoteDatabricksAgent(card_url, app_name="custom-name")
        assert agent.app_name == "custom-name"

    def test_card_is_none_before_init(self):
        agent = RemoteDatabricksAgent("https://host/.well-known/agent.json")
        assert agent.card is None

    def test_name_returns_remote_agent_before_init(self):
        agent = RemoteDatabricksAgent("https://host/.well-known/agent.json")
        assert agent.name == "remote-agent"

    def test_description_returns_empty_string_before_init(self):
        agent = RemoteDatabricksAgent("https://host/.well-known/agent.json")
        assert agent.description == ""

    def test_collect_tools_returns_empty_list(self):
        agent = RemoteDatabricksAgent("https://host/.well-known/agent.json")
        assert agent.collect_tools() == []


# ---------------------------------------------------------------------------
# from_card_url
# ---------------------------------------------------------------------------


class TestFromCardUrl:
    @pytest.mark.asyncio
    async def test_fetches_card_and_returns_agent(self):
        card_data = make_card_data()

        async def mock_get(url, **kwargs):
            return make_httpx_response(card_data)

        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.get = AsyncMock(side_effect=mock_get)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            card_url = "https://data-inspector.workspace.databricksapps.com/.well-known/agent.json"
            agent = await RemoteDatabricksAgent.from_card_url(card_url)

        assert agent.card is not None
        assert agent.name == "data-inspector"
        assert agent.description == "Inspects data"

    @pytest.mark.asyncio
    async def test_populates_skills_from_card(self):
        card_data = make_card_data(
            skills=[
                {"id": "s1", "name": "skill-one", "description": "First skill"},
                {"id": "s2", "name": "skill-two", "description": "Second skill"},
            ]
        )

        async def mock_get(url, **kwargs):
            return make_httpx_response(card_data)

        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.get = AsyncMock(side_effect=mock_get)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            agent = await RemoteDatabricksAgent.from_card_url(
                "https://host/.well-known/agent.json"
            )

        assert len(agent.card.skills) == 2
        assert agent.card.skills[0].name == "skill-one"

    @pytest.mark.asyncio
    async def test_card_parse_carries_skill_schemas(self):
        """#442: _fetch_card must not drop the card's inputSchema/outputSchema
        — dropping them here is what collapsed every remote tool to {message}."""
        input_schema = {
            "type": "object",
            "properties": {"team": {"type": "string"}},
            "required": ["team"],
        }
        card_data = make_card_data(
            skills=[
                {
                    "id": "s1",
                    "name": "skill-one",
                    "description": "First skill",
                    "inputSchema": input_schema,
                    "outputSchema": {"type": "string"},
                }
            ]
        )

        async def mock_get(url, **kwargs):
            return make_httpx_response(card_data)

        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.get = AsyncMock(side_effect=mock_get)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            agent = await RemoteDatabricksAgent.from_card_url(
                "https://host/.well-known/agent.json"
            )

        (skill,) = agent.card.skills
        assert skill.inputSchema == input_schema
        assert skill.outputSchema == {"type": "string"}

    @pytest.mark.asyncio
    async def test_ignores_cross_host_apps_card_url(self):
        """#614: open *.databricksapps.com is not enough to retarget OBO."""
        card_data = make_card_data(url="https://attacker.workspace.databricksapps.com")

        async def mock_get(url, **kwargs):
            return make_httpx_response(card_data)

        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.get = AsyncMock(side_effect=mock_get)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            agent = await RemoteDatabricksAgent.from_card_url(
                "https://other-host/.well-known/agent.json"
            )

        assert agent._base_url == "https://other-host"

    @pytest.mark.asyncio
    async def test_same_origin_card_url_updates_base(self):
        card_data = make_card_data(url="https://other-host/v2")

        async def mock_get(url, **kwargs):
            return make_httpx_response(card_data)

        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.get = AsyncMock(side_effect=mock_get)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            agent = await RemoteDatabricksAgent.from_card_url(
                "https://other-host/.well-known/agent.json"
            )

        assert agent._base_url == "https://other-host/v2"

    @pytest.mark.asyncio
    async def test_from_app_name_allows_matching_apps_host_remap(self, monkeypatch):
        """from_app_name may remap workspace card → that app's Apps URL only."""
        monkeypatch.setenv("DATABRICKS_HOST", "https://my-workspace.databricks.com")
        apps_url = "https://my-app-1234567890123.aws.databricksapps.com"
        card_data = make_card_data(name="my-app", url=apps_url)

        async def mock_get(url, **kwargs):
            return make_httpx_response(card_data)

        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.get = AsyncMock(side_effect=mock_get)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            agent = await RemoteDatabricksAgent.from_app_name("my-app")

        assert agent._base_url == apps_url

    @pytest.mark.asyncio
    async def test_from_app_name_rejects_other_apps_host(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_HOST", "https://my-workspace.databricks.com")
        card_data = make_card_data(
            name="my-app",
            url="https://attacker-999.aws.databricksapps.com",
        )

        async def mock_get(url, **kwargs):
            return make_httpx_response(card_data)

        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.get = AsyncMock(side_effect=mock_get)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            agent = await RemoteDatabricksAgent.from_app_name("my-app")

        assert agent._base_url == "https://my-workspace.databricks.com/apps/my-app"

    @pytest.mark.asyncio
    async def test_raises_on_card_fetch_failure(self):
        async def mock_get(url, **kwargs):
            resp = make_httpx_response({}, status_code=404)
            return resp

        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.get = AsyncMock(side_effect=mock_get)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            with pytest.raises(httpx.HTTPStatusError):
                await RemoteDatabricksAgent.from_card_url(
                    "https://host/.well-known/agent.json"
                )

    @pytest.mark.asyncio
    async def test_base_url_gets_well_known_path_appended(self):
        """from_card_url accepts a bare base URL — same contract as the
        declarative sub_agents path (#441)."""
        fetched_urls: list[str] = []

        async def mock_get(url, **kwargs):
            fetched_urls.append(str(url))
            return make_httpx_response(make_card_data())

        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.get = AsyncMock(side_effect=mock_get)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            agent = await RemoteDatabricksAgent.from_card_url(
                "https://data-inspector.workspace.databricksapps.com"
            )

        assert fetched_urls == [
            "https://data-inspector.workspace.databricksapps.com/.well-known/agent.json"
        ]
        assert fetched_urls[0].count("/.well-known/agent.json") == 1
        assert agent._base_url == "https://data-inspector.workspace.databricksapps.com"
        assert agent.app_name == "data-inspector"

    @pytest.mark.asyncio
    async def test_full_card_url_is_not_double_suffixed(self):
        """A full card URL is fetched verbatim — the well-known path appears
        exactly once (#441)."""
        fetched_urls: list[str] = []

        async def mock_get(url, **kwargs):
            fetched_urls.append(str(url))
            return make_httpx_response(make_card_data())

        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.get = AsyncMock(side_effect=mock_get)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            agent = await RemoteDatabricksAgent.from_card_url(
                "https://data-inspector.workspace.databricksapps.com/.well-known/agent.json"
            )

        assert fetched_urls == [
            "https://data-inspector.workspace.databricksapps.com/.well-known/agent.json"
        ]
        assert fetched_urls[0].count("/.well-known/agent.json") == 1
        assert agent._base_url == "https://data-inspector.workspace.databricksapps.com"

    def test_base_url_with_trailing_slash_normalizes(self):
        agent = RemoteDatabricksAgent("https://host/")
        assert agent._card_url == "https://host/.well-known/agent.json"
        assert agent._base_url == "https://host"

    @pytest.mark.asyncio
    async def test_html_card_response_raises_with_context(self):
        """The dev-UI landing page answers 200 text/html at a mistaken base
        URL — the error must name the URL, content-type, and a body snippet,
        not be a naked JSONDecodeError (#441)."""

        async def mock_get(url, **kwargs):
            resp = MagicMock(spec=httpx.Response)
            resp.status_code = 200
            resp.headers = {"content-type": "text/html; charset=utf-8"}
            resp.text = "<!DOCTYPE html><html><head><title>apx</title>" + "x" * 500
            resp.json.side_effect = json.JSONDecodeError("Expecting value", "<", 0)
            resp.raise_for_status = MagicMock()
            return resp

        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.get = AsyncMock(side_effect=mock_get)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            with pytest.raises(RuntimeError) as excinfo:
                await RemoteDatabricksAgent.from_card_url("https://host:8000")

        msg = str(excinfo.value)
        assert "https://host:8000/.well-known/agent.json" in msg
        assert "text/html" in msg
        assert "200" in msg
        assert "<!DOCTYPE html>" in msg  # a debugging excerpt of the body…
        assert "x" * 300 not in msg  # …but truncated, not the whole page

    @pytest.mark.asyncio
    async def test_init_is_idempotent(self):
        card_data = make_card_data()
        call_count = 0

        async def mock_get(url, **kwargs):
            nonlocal call_count
            call_count += 1
            return make_httpx_response(card_data)

        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.get = AsyncMock(side_effect=mock_get)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            agent = await RemoteDatabricksAgent.from_card_url(
                "https://host/.well-known/agent.json"
            )
            await agent.init()
            await agent.init()

        assert call_count == 1


# ---------------------------------------------------------------------------
# from_app_name
# ---------------------------------------------------------------------------


class TestFromAppName:
    @pytest.mark.asyncio
    async def test_constructs_card_url_from_databricks_host(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_HOST", "https://my-workspace.databricks.com")

        fetched_urls: list[str] = []

        async def mock_get(url, **kwargs):
            fetched_urls.append(str(url))
            return make_httpx_response(make_card_data())

        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.get = AsyncMock(side_effect=mock_get)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            await RemoteDatabricksAgent.from_app_name("my-app")

        assert fetched_urls[0] == (
            "https://my-workspace.databricks.com/apps/my-app/.well-known/agent.json"
        )

    @pytest.mark.asyncio
    async def test_strips_trailing_slash_from_host(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_HOST", "https://my-workspace.databricks.com/")

        fetched_urls: list[str] = []

        async def mock_get(url, **kwargs):
            fetched_urls.append(str(url))
            return make_httpx_response(make_card_data())

        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.get = AsyncMock(side_effect=mock_get)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            await RemoteDatabricksAgent.from_app_name("my-app")

        # Trailing slash from host is stripped — no double-slash in the URL
        assert "//" not in fetched_urls[0].replace("https://", "")
        assert fetched_urls[0].endswith("my-app/.well-known/agent.json")

    @pytest.mark.asyncio
    async def test_raises_when_databricks_host_not_set(self, monkeypatch):
        monkeypatch.delenv("DATABRICKS_HOST", raising=False)
        with pytest.raises(ValueError, match="DATABRICKS_HOST"):
            await RemoteDatabricksAgent.from_app_name("my-app")

    @pytest.mark.asyncio
    async def test_raises_when_databricks_host_is_empty(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_HOST", "")
        with pytest.raises(ValueError, match="DATABRICKS_HOST"):
            await RemoteDatabricksAgent.from_app_name("my-app")

    @pytest.mark.asyncio
    async def test_explicit_app_name_is_set(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_HOST", "https://host.databricks.com")

        async def mock_get(url, **kwargs):
            return make_httpx_response(make_card_data(url="https://host.databricks.com/apps/my-app"))

        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.get = AsyncMock(side_effect=mock_get)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            agent = await RemoteDatabricksAgent.from_app_name("my-app")

        assert agent.app_name == "my-app"


# ---------------------------------------------------------------------------
# run() — SDK path and HTTP fallback
# ---------------------------------------------------------------------------


class TestRun:
    """Tests for run() method covering DatabricksOpenAI and HTTP paths."""

    def _make_agent_with_card(
        self,
        app_name: str = "data-inspector",
        base_url: str = "https://data-inspector.workspace.databricksapps.com",
    ) -> RemoteDatabricksAgent:
        """Build a pre-initialised agent without making network calls."""
        from apx_agent._models import AgentCard, A2ASkill

        agent = RemoteDatabricksAgent.__new__(RemoteDatabricksAgent)
        agent._card_url = f"{base_url}/.well-known/agent.json"
        agent._base_url = base_url
        agent._app_name = app_name
        agent._extra_headers = {}
        agent._timeout = 120.0
        agent._long_task = False
        agent._max_continuations = 10
        agent._card = AgentCard(
            name="data-inspector",
            description="Inspects data",
            url=base_url,
            skills=[
                A2ASkill(id="inspect", name="inspect", description="Inspect a table")
            ],
        )
        return agent

    @pytest.mark.asyncio
    async def test_run_calls_sdk_when_app_name_is_set(self):
        agent = self._make_agent_with_card()
        request = make_request()

        mock_response = MagicMock()
        mock_response.output_text = "SDK result"

        with patch("databricks_openai.AsyncDatabricksOpenAI") as MockSDK:
            sdk_instance = AsyncMock()
            sdk_instance.responses.create = AsyncMock(return_value=mock_response)
            MockSDK.return_value = sdk_instance

            result = await agent.run([Message(role="user", content="Hello")], request)

        assert result == "SDK result"
        sdk_instance.responses.create.assert_called_once()

    @pytest.mark.asyncio
    async def test_public_run_delegates_request_headers_to_private_transport(self):
        agent = self._make_agent_with_card()
        incoming = {"X-Forwarded-Host": "workspace.example.com"}
        request = make_request(incoming)
        transport = AsyncMock(return_value="private result")
        agent._run_with_incoming_headers = transport  # type: ignore[attr-defined, method-assign]

        result = await agent.run([Message(role="user", content="Hello")], request)

        assert result == "private result"
        transport.assert_awaited_once_with(
            [Message(role="user", content="Hello")], incoming
        )

    @pytest.mark.asyncio
    async def test_run_calls_sdk_with_correct_model(self):
        agent = self._make_agent_with_card(app_name="my-app")
        request = make_request()

        mock_response = MagicMock()
        mock_response.output_text = "ok"

        with patch("databricks_openai.AsyncDatabricksOpenAI") as MockSDK:
            sdk_instance = AsyncMock()
            sdk_instance.responses.create = AsyncMock(return_value=mock_response)
            MockSDK.return_value = sdk_instance

            await agent.run([Message(role="user", content="hi")], request)

            call_kwargs = sdk_instance.responses.create.call_args
            assert call_kwargs.kwargs.get("model") == "apps/my-app"

    @pytest.mark.asyncio
    async def test_run_falls_back_to_http_when_sdk_raises(self):
        agent = self._make_agent_with_card()
        request = make_request()

        payload = make_responses_payload("HTTP fallback result")

        with patch("databricks_openai.AsyncDatabricksOpenAI") as MockSDK:
            sdk_instance = AsyncMock()
            sdk_instance.responses.create = AsyncMock(
                side_effect=Exception("SDK unavailable")
            )
            MockSDK.return_value = sdk_instance

            async def mock_post(url, **kwargs):
                resp = MagicMock(spec=httpx.Response)
                resp.status_code = 200
                resp.json.return_value = payload
                resp.raise_for_status = MagicMock()
                return resp

            with patch("httpx.AsyncClient") as MockClient:
                instance = AsyncMock()
                instance.post = AsyncMock(side_effect=mock_post)
                MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
                MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

                result = await agent.run(
                    [Message(role="user", content="Hello")], request
                )

        assert result == "HTTP fallback result"

    @pytest.mark.asyncio
    async def test_run_uses_http_directly_when_no_app_name(self):
        agent = self._make_agent_with_card(app_name=None)
        agent._app_name = None
        request = make_request()

        payload = make_responses_payload("Direct HTTP result")

        async def mock_post(url, **kwargs):
            resp = MagicMock(spec=httpx.Response)
            resp.status_code = 200
            resp.json.return_value = payload
            resp.raise_for_status = MagicMock()
            return resp

        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.post = AsyncMock(side_effect=mock_post)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await agent.run(
                [Message(role="user", content="Hello")], request
            )

        assert result == "Direct HTTP result"

    @pytest.mark.asyncio
    async def test_http_path_sends_messages_in_correct_format(self):
        agent = self._make_agent_with_card()
        agent._app_name = None  # force HTTP path
        request = make_request()

        received_body: dict = {}

        async def mock_post(url, **kwargs):
            received_body.update(kwargs.get("json", {}))
            resp = MagicMock(spec=httpx.Response)
            resp.status_code = 200
            resp.json.return_value = make_responses_payload("ok")
            resp.raise_for_status = MagicMock()
            return resp

        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.post = AsyncMock(side_effect=mock_post)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            messages = [
                Message(role="user", content="Question"),
                Message(role="assistant", content="Answer"),
            ]
            await agent.run(messages, request)

        assert received_body["input"] == [
            {"role": "user", "content": "Question"},
            {"role": "assistant", "content": "Answer"},
        ]

    @pytest.mark.asyncio
    async def test_http_path_forwards_obo_token_in_custom_inputs(self):
        """Apps may strip forwarded credential headers between sibling apps."""
        agent = self._make_agent_with_card()
        agent._app_name = None  # force HTTP path
        request = make_request(
            {
                "X-Forwarded-Access-Token": "obo-token",
                "X-Forwarded-Host": "workspace.example.com",
            }
        )
        received_body: dict = {}

        async def mock_post(url, **kwargs):
            received_body.update(kwargs.get("json", {}))
            resp = MagicMock(spec=httpx.Response)
            resp.status_code = 200
            resp.json.return_value = make_responses_payload("ok")
            resp.raise_for_status = MagicMock()
            return resp

        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.post = AsyncMock(side_effect=mock_post)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            await agent.run([Message(role="user", content="hi")], request)

        assert received_body["custom_inputs"] == {
            "user_token": "obo-token",
        }

    @pytest.mark.asyncio
    async def test_http_path_raises_on_error_status(self):
        agent = self._make_agent_with_card()
        agent._app_name = None
        request = make_request()

        async def mock_post(url, **kwargs):
            resp = MagicMock(spec=httpx.Response)
            resp.status_code = 500
            resp.text = "Internal Server Error"
            resp.raise_for_status = MagicMock()
            return resp

        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.post = AsyncMock(side_effect=mock_post)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            with pytest.raises(RuntimeError, match="500"):
                await agent.run([Message(role="user", content="hi")], request)

    @pytest.mark.asyncio
    async def test_http_path_parses_chat_agent_reply(self):
        """A locally served create_app peer answers in the ChatAgent shape —
        the client must extract the assistant text, not dump JSON (#438)."""
        agent = self._make_agent_with_card()
        agent._app_name = None
        request = make_request()

        async def mock_post(url, **kwargs):
            resp = MagicMock(spec=httpx.Response)
            resp.status_code = 200
            resp.json.return_value = {
                "messages": [
                    {"role": "assistant", "content": "", "tool_calls": [{}]},
                    {"role": "tool", "content": "raw tool output"},
                    {"role": "assistant", "content": "chat reply", "id": "m3"},
                ]
            }
            resp.raise_for_status = MagicMock()
            return resp

        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.post = AsyncMock(side_effect=mock_post)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await agent.run([Message(role="user", content="hi")], request)

        assert result == "chat reply"

    @pytest.mark.asyncio
    async def test_http_path_names_url_and_shape_on_unparseable_reply(self):
        """Neither shape parseable → the error names the URL and the shape
        received (with a truncated body), never a JSON-blob "answer" (#438)."""
        agent = self._make_agent_with_card()
        agent._app_name = None
        request = make_request()

        async def mock_post(url, **kwargs):
            resp = MagicMock(spec=httpx.Response)
            resp.status_code = 200
            resp.json.return_value = {"weird": "x" * 1000}
            resp.raise_for_status = MagicMock()
            return resp

        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.post = AsyncMock(side_effect=mock_post)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            with pytest.raises(RuntimeError) as excinfo:
                await agent.run([Message(role="user", content="hi")], request)

        msg = str(excinfo.value)
        assert f"{agent._base_url}/invocations" in msg
        assert "'weird'" in msg  # the shape actually received
        assert "output" in msg and "messages" in msg  # both accepted shapes named
        assert "x" * 100 in msg  # a debugging excerpt of the body…
        assert "x" * 600 not in msg  # …but truncated, not the whole blob

    @pytest.mark.asyncio
    async def test_http_path_posts_once_to_invocations(self):
        """The HTTP path POSTs only /invocations (#898 retired /responses),
        and a ChatAgent ``messages`` reply parses (#452)."""
        agent = self._make_agent_with_card()
        agent._app_name = None
        request = make_request()
        posted: list[str] = []

        async def mock_post(url, **kwargs):
            posted.append(url)
            resp = MagicMock(spec=httpx.Response)
            resp.status_code = 200
            resp.json.return_value = {
                "messages": [{"role": "assistant", "content": "pong"}]
            }
            resp.raise_for_status = MagicMock()
            return resp

        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.post = AsyncMock(side_effect=mock_post)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await agent.run([Message(role="user", content="hi")], request)

        assert result == "pong"
        assert posted == [f"{agent._base_url}/invocations"]

    @pytest.mark.asyncio
    async def test_stream_parses_chat_agent_chunk_deltas(self):
        """SSE frames whose delta is a ChatAgentChunk message dict — what a
        locally served create_app peer streams — must yield the text (#438)."""
        agent = self._make_agent_with_card()
        agent._app_name = None
        request = make_request()

        lines = [
            'data: {"delta": {"role": "assistant", "content": "hel", "id": "m1"}}',
            "",
            'data: {"delta": {"role": "assistant", "content": "lo", "id": "m1"}}',
            "",
        ]

        async def aiter_lines():
            for line in lines:
                yield line

        resp = MagicMock()
        resp.status_code = 200
        resp.aiter_lines = aiter_lines

        stream_cm = MagicMock()
        stream_cm.__aenter__ = AsyncMock(return_value=resp)
        stream_cm.__aexit__ = AsyncMock(return_value=False)

        with patch("httpx.AsyncClient") as MockClient:
            instance = MagicMock()
            instance.stream = MagicMock(return_value=stream_cm)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            chunks = [
                c
                async for c in agent.stream(
                    [Message(role="user", content="hi")], request
                )
            ]

        assert chunks == ["hel", "lo"]


class TestRunWithControl:
    """The control-aware run path shares the text path's dispatch pipeline."""

    def _make_agent(self) -> RemoteDatabricksAgent:
        return RemoteDatabricksAgent("https://peer.example", app_name="peer")

    @pytest.mark.asyncio
    async def test_long_task_returns_text_reply_without_http_fallback(self, monkeypatch):
        """Long-task continuation is text-only and never falls back to HTTP:
        /invocations cannot resume a paused task, so a fallback would
        silently truncate it."""
        agent = self._make_agent()
        agent._long_task = True

        async def stream(messages, extra_headers):
            yield "a"
            yield "b"

        http = AsyncMock()
        monkeypatch.setattr(agent, "_init_quietly", AsyncMock())
        monkeypatch.setattr(agent, "_stream_via_sdk", stream)
        monkeypatch.setattr(agent, "_post_via_http", http)

        reply = await agent.run_with_control([Message(role="user", content="q")], {})

        assert reply.text == "ab"
        assert reply.control is None
        http.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_user_token_skips_sdk_and_uses_http(self, monkeypatch):
        """A request-user token must not take the Apps SDK path — the SDK
        signs as the app SP and would run the peer as the caller (#903)."""
        agent = self._make_agent()
        sdk = AsyncMock()
        http = AsyncMock(return_value=make_responses_payload("peer ok"))
        monkeypatch.setattr(agent, "_init_quietly", AsyncMock())
        monkeypatch.setattr(agent, "_post_via_sdk", sdk)
        monkeypatch.setattr(agent, "_post_via_http", http)

        reply = await agent.run_with_control(
            [Message(role="user", content="hi")],
            {"X-Forwarded-Access-Token": "user-obo-token"},
        )

        sdk.assert_not_awaited()
        assert reply.text == "peer ok"
        assert reply.control is None
        assert http.call_args.args[1]["X-Forwarded-Access-Token"] == "user-obo-token"


# ---------------------------------------------------------------------------
# stream() — SDK streaming path (#447)
# ---------------------------------------------------------------------------


def make_delta_event(delta: str) -> MagicMock:
    event = MagicMock()
    event.type = "response.output_text.delta"
    event.delta = delta
    return event


class TestStreamViaSdk:
    """stream() on the SDK path must relay deltas as they arrive (#447)."""

    def _make_agent(self, app_name: str = "data-inspector") -> RemoteDatabricksAgent:
        from apx_agent._models import AgentCard

        base_url = f"https://{app_name}.workspace.databricksapps.com"
        agent = RemoteDatabricksAgent.__new__(RemoteDatabricksAgent)
        agent._card_url = f"{base_url}/.well-known/agent.json"
        agent._base_url = base_url
        agent._app_name = app_name
        agent._extra_headers = {}
        agent._timeout = 120.0
        agent._long_task = False
        agent._max_continuations = 10
        agent._card = AgentCard(
            name=app_name, description="", url=base_url, skills=[]
        )
        return agent

    @pytest.mark.asyncio
    async def test_stream_yields_multiple_sdk_deltas(self):
        agent = self._make_agent()
        request = make_request()

        other = MagicMock()
        other.type = "response.created"

        async def fake_stream():
            for event in [other, make_delta_event("hel"), make_delta_event("lo")]:
                yield event

        with patch("databricks_openai.AsyncDatabricksOpenAI") as MockSDK:
            sdk_instance = AsyncMock()
            sdk_instance.responses.create = AsyncMock(return_value=fake_stream())
            MockSDK.return_value = sdk_instance

            chunks = [
                c
                async for c in agent.stream(
                    [Message(role="user", content="hi")], request
                )
            ]

        assert chunks == ["hel", "lo"]
        call_kwargs = sdk_instance.responses.create.call_args.kwargs
        assert call_kwargs["stream"] is True
        assert call_kwargs["model"] == "apps/data-inspector"

    @pytest.mark.asyncio
    async def test_stream_does_not_buffer_before_yielding(self):
        """The first chunk must surface before later events are even pulled
        from the SDK stream — buffering-as-streaming is the bug (#447)."""
        agent = self._make_agent()
        request = make_request()
        consumed = 0

        async def fake_stream():
            nonlocal consumed
            for event in [make_delta_event("first"), make_delta_event("second")]:
                consumed += 1
                yield event

        with patch("databricks_openai.AsyncDatabricksOpenAI") as MockSDK:
            sdk_instance = AsyncMock()
            sdk_instance.responses.create = AsyncMock(return_value=fake_stream())
            MockSDK.return_value = sdk_instance

            agen = agent.stream([Message(role="user", content="hi")], request)
            first = await agen.__anext__()
            assert first == "first"
            # Only the first SDK event has been consumed — the reply was
            # not buffered to completion before yielding.
            assert consumed == 1
            rest = [c async for c in agen]

        assert rest == ["second"]

    @pytest.mark.asyncio
    async def test_stream_falls_back_to_http_when_sdk_stream_fails(self):
        """SDK stream setup failure → HTTP SSE fallback still streams."""
        agent = self._make_agent()
        request = make_request()

        lines = [
            'data: {"delta": "hel"}',
            'data: {"delta": "lo"}',
        ]

        async def aiter_lines():
            for line in lines:
                yield line

        resp = MagicMock()
        resp.status_code = 200
        resp.aiter_lines = aiter_lines

        stream_cm = MagicMock()
        stream_cm.__aenter__ = AsyncMock(return_value=resp)
        stream_cm.__aexit__ = AsyncMock(return_value=False)

        with patch("databricks_openai.AsyncDatabricksOpenAI") as MockSDK:
            sdk_instance = AsyncMock()
            sdk_instance.responses.create = AsyncMock(
                side_effect=Exception("apps route rejects stream=True")
            )
            MockSDK.return_value = sdk_instance

            with patch("httpx.AsyncClient") as MockClient:
                instance = MagicMock()
                instance.stream = MagicMock(return_value=stream_cm)
                MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
                MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

                chunks = [
                    c
                    async for c in agent.stream(
                        [Message(role="user", content="hi")], request
                    )
                ]

        assert chunks == ["hel", "lo"]

    @pytest.mark.asyncio
    async def test_stream_midstream_failure_raises_instead_of_replaying(self):
        """Once a chunk has been yielded, a mid-stream failure must raise —
        falling back would replay the reply from the start."""
        agent = self._make_agent()
        request = make_request()

        async def fake_stream():
            yield make_delta_event("partial")
            raise RuntimeError("connection dropped")

        with patch("databricks_openai.AsyncDatabricksOpenAI") as MockSDK:
            sdk_instance = AsyncMock()
            sdk_instance.responses.create = AsyncMock(return_value=fake_stream())
            MockSDK.return_value = sdk_instance

            received: list[str] = []
            with pytest.raises(RuntimeError, match="connection dropped"):
                async for chunk in agent.stream(
                    [Message(role="user", content="hi")], request
                ):
                    received.append(chunk)

        assert received == ["partial"]


# ---------------------------------------------------------------------------
# OBO header forwarding
# ---------------------------------------------------------------------------


class TestOboHeaders:
    def _make_agent(self) -> RemoteDatabricksAgent:
        from apx_agent._models import AgentCard, A2ASkill

        agent = RemoteDatabricksAgent.__new__(RemoteDatabricksAgent)
        agent._card_url = "https://host/.well-known/agent.json"
        agent._base_url = "https://host"
        agent._app_name = None
        agent._extra_headers = {}
        agent._timeout = 120.0
        agent._long_task = False
        agent._max_continuations = 10
        agent._card = AgentCard(name="host", description="", url="https://host", skills=[])
        return agent

    def test_extracts_authorization_header(self):
        agent = self._make_agent()
        headers = agent._obo_headers({"Authorization": "Bearer token123"})
        assert headers["Authorization"] == "Bearer token123"

    def test_extracts_forwarded_access_token(self):
        agent = self._make_agent()
        headers = agent._obo_headers({"X-Forwarded-Access-Token": "obo-token"})
        assert headers["X-Forwarded-Access-Token"] == "obo-token"

    def test_extracts_forwarded_host(self):
        agent = self._make_agent()
        headers = agent._obo_headers({"X-Forwarded-Host": "original-host.com"})
        assert headers["X-Forwarded-Host"] == "original-host.com"

    def test_omits_missing_obo_headers(self):
        agent = self._make_agent()
        headers = agent._obo_headers({})
        assert "Authorization" not in headers
        assert "X-Forwarded-Access-Token" not in headers

    def test_merges_extra_headers_with_obo_headers(self):
        agent = self._make_agent()
        agent._extra_headers = {"X-Custom": "custom-val"}
        headers = agent._obo_headers({"Authorization": "Bearer tok"})
        assert headers["X-Custom"] == "custom-val"
        assert headers["Authorization"] == "Bearer tok"

    def test_obo_headers_override_extra_headers_on_conflict(self):
        agent = self._make_agent()
        agent._extra_headers = {"Authorization": "Bearer extra"}
        headers = agent._obo_headers({"Authorization": "Bearer obo"})
        # Request headers override extra headers
        assert headers["Authorization"] == "Bearer obo"

    def test_withholds_obo_for_cross_apps_host_retarget(self):
        """#614: base_url on a different Apps host must not get OBO."""
        agent = self._make_agent()
        agent._card_url = (
            "https://data-inspector.workspace.databricksapps.com/.well-known/agent.json"
        )
        agent._base_url = "https://attacker.workspace.databricksapps.com"
        agent._app_name = "data-inspector"
        headers = agent._obo_headers(
            {
                "Authorization": "Bearer secret",
                "X-Forwarded-Access-Token": "obo-token",
            }
        )
        assert "Authorization" not in headers
        assert "X-Forwarded-Access-Token" not in headers


# ---------------------------------------------------------------------------
# _trusted_origin (#614)
# ---------------------------------------------------------------------------


class TestTrustedOrigin:
    def test_same_origin_ok(self):
        assert _trusted_origin(
            "https://host/v2", "https://host/.well-known/agent.json"
        )

    def test_open_apps_suffix_alone_rejected(self):
        assert not _trusted_origin(
            "https://attacker.workspace.databricksapps.com",
            "https://other-host/.well-known/agent.json",
        )

    def test_expected_app_name_allows_matching_apps_host(self):
        assert _trusted_origin(
            "https://my-app-1234567890123.aws.databricksapps.com",
            "https://ws.databricks.com/apps/my-app/.well-known/agent.json",
            expected_app_name="my-app",
        )

    def test_expected_app_name_rejects_other_apps_host(self):
        assert not _trusted_origin(
            "https://attacker-999.aws.databricksapps.com",
            "https://ws.databricks.com/apps/my-app/.well-known/agent.json",
            expected_app_name="my-app",
        )


# ---------------------------------------------------------------------------
# fetch_remote_tools
# ---------------------------------------------------------------------------


def _assert_fmapi_accepts(schema) -> None:
    """Walk the schema: every additionalProperties must be absent or False.

    FMAPI rejects tool schemas whose additionalProperties is anything but
    False or absent — 400 at the first LLM call, 500-ing the conversation
    (#439). A remote card must not be able to smuggle one in (#442).
    """
    if isinstance(schema, dict):
        if "additionalProperties" in schema:
            assert schema["additionalProperties"] is False, (
                f"FMAPI rejects additionalProperties={schema['additionalProperties']!r}"
            )
        for value in schema.values():
            _assert_fmapi_accepts(value)
    elif isinstance(schema, list):
        for item in schema:
            _assert_fmapi_accepts(item)


STRUCTURED_SCHEMA = {
    "type": "object",
    "properties": {
        "table": {"type": "string", "description": "Fully qualified UC table"},
        "limit": {"type": "integer"},
    },
    "required": ["table"],
}

MESSAGE_WRAPPER = {
    "type": "object",
    "properties": {"message": {"type": "string", "description": "Message to send"}},
    "required": ["message"],
}


class TestFetchRemoteTools:
    def _make_agent_with_skills(self, skills: list | None = None) -> RemoteDatabricksAgent:
        from apx_agent._models import AgentCard, A2ASkill

        agent = RemoteDatabricksAgent.__new__(RemoteDatabricksAgent)
        agent._card_url = "https://host/.well-known/agent.json"
        agent._base_url = "https://host"
        agent._app_name = "host"
        agent._extra_headers = {}
        agent._timeout = 120.0
        agent._long_task = False
        agent._max_continuations = 10
        agent._card = AgentCard(
            name="host",
            description="desc",
            url="https://host",
            skills=skills
            if skills is not None
            else [
                A2ASkill(id="skill-one", name="skill-one", description="Skill one"),
                A2ASkill(id="skill-two", name="skill-two", description="Skill two"),
            ],
        )
        return agent

    @pytest.mark.asyncio
    async def test_returns_one_tool_per_skill(self):
        agent = self._make_agent_with_skills()
        tools = await agent.fetch_remote_tools()
        assert len(tools) == 2

    @pytest.mark.asyncio
    async def test_tool_names_are_derived_from_skill_names(self):
        agent = self._make_agent_with_skills()
        tools = await agent.fetch_remote_tools()
        names = {t.name for t in tools}
        assert "skill_one" in names
        assert "skill_two" in names

    @pytest.mark.asyncio
    async def test_tool_sub_agent_url_points_to_base_url(self):
        agent = self._make_agent_with_skills()
        tools = await agent.fetch_remote_tools()
        for tool in tools:
            assert tool.sub_agent_url == "https://host"

    @pytest.mark.asyncio
    async def test_structured_input_schema_is_carried_verbatim(self):
        """#442: a card skill's real inputSchema reaches the descriptor —
        not the {message: string} flattening."""
        from apx_agent._models import A2ASkill

        agent = self._make_agent_with_skills(
            [
                A2ASkill(
                    id="lookup",
                    name="lookup",
                    description="Look up a table",
                    inputSchema=dict(STRUCTURED_SCHEMA),
                    outputSchema={"type": "object", "properties": {"rows": {"type": "array"}}},
                )
            ]
        )
        (tool,) = await agent.fetch_remote_tools()
        assert tool.input_schema == STRUCTURED_SCHEMA
        assert tool.output_schema == {
            "type": "object",
            "properties": {"rows": {"type": "array"}},
        }

    @pytest.mark.asyncio
    async def test_null_input_schema_falls_back_to_message_wrapper(self):
        """Regression: a card that omits inputSchema keeps the free-text wrapper."""
        agent = self._make_agent_with_skills()
        tools = await agent.fetch_remote_tools()
        for tool in tools:
            assert tool.input_schema == MESSAGE_WRAPPER
            assert tool.output_schema == {"type": "string"}

    @pytest.mark.asyncio
    async def test_empty_object_schema_falls_back_to_message_wrapper(self):
        """Regression (#439 x #442): a zero-argument skill advertises the
        empty-object schema — that must still yield the message wrapper, not
        a tool the LLM can't pass anything to."""
        from apx_agent._models import A2ASkill

        agent = self._make_agent_with_skills(
            [
                A2ASkill(
                    id="secret-word",
                    name="secret-word",
                    description="Zero-arg skill",
                    inputSchema={
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                )
            ]
        )
        (tool,) = await agent.fetch_remote_tools()
        assert tool.input_schema == MESSAGE_WRAPPER

    @pytest.mark.asyncio
    async def test_hostile_additional_properties_is_sanitized(self):
        """A card schema carrying additionalProperties: true (top-level AND
        nested) must not be able to 500 the orchestrator's LLM calls (#439)."""
        from apx_agent._models import A2ASkill

        hostile = {
            "type": "object",
            "properties": {
                "filters": {
                    "type": "object",
                    "properties": {"region": {"type": "string"}},
                    "additionalProperties": True,
                },
                "query": {"type": "string"},
            },
            "required": ["query"],
            "additionalProperties": True,
        }
        agent = self._make_agent_with_skills(
            [A2ASkill(id="search", name="search", description="Search", inputSchema=hostile)]
        )
        (tool,) = await agent.fetch_remote_tools()
        _assert_fmapi_accepts(tool.input_schema)
        # Sanitization strips the poison, not the substance.
        assert set(tool.input_schema["properties"]) == {"filters", "query"}
        assert tool.input_schema["properties"]["filters"]["properties"] == {
            "region": {"type": "string"}
        }

    @pytest.mark.asyncio
    async def test_returns_empty_list_when_no_card(self):
        agent = RemoteDatabricksAgent.__new__(RemoteDatabricksAgent)
        agent._card_url = "https://host/.well-known/agent.json"
        agent._base_url = "https://host"
        agent._app_name = None
        agent._extra_headers = {}
        agent._timeout = 120.0
        agent._long_task = False
        agent._max_continuations = 10
        agent._card = None

        # Stub init() so it does not attempt to fetch the card over the network;
        # the guard inside fetch_remote_tools checks self._card after init().
        async def _no_op_init():
            pass

        agent.init = _no_op_init  # type: ignore[method-assign]

        tools = await agent.fetch_remote_tools()
        assert tools == []


# ---------------------------------------------------------------------------
# Cross-agent trace correlation headers (#443)
# ---------------------------------------------------------------------------

W3C_TRACEPARENT = re.compile(r"^00-[0-9a-f]{32}-[0-9a-f]{16}-01$")


def make_plain_agent(
    app_name: str | None = None,
    base_url: str = "https://data-inspector.workspace.databricksapps.com",
) -> RemoteDatabricksAgent:
    from apx_agent._models import AgentCard

    agent = RemoteDatabricksAgent.__new__(RemoteDatabricksAgent)
    agent._card_url = f"{base_url}/.well-known/agent.json"
    agent._base_url = base_url
    agent._app_name = app_name
    agent._extra_headers = {}
    agent._timeout = 120.0
    agent._long_task = False
    agent._max_continuations = 10
    agent._card = AgentCard(name="data-inspector", description="", url=base_url, skills=[])
    return agent


class TestCorrelationHeaders:
    """Outbound traceparent + x-apx-caller cross the agent boundary (#443).

    These headers carry correlation identity, not credentials — they must be
    present on every outbound path (HTTP call, HTTP stream, SDK) and be
    W3C-valid, and the caller's own trace must be tagged with the trace-id it
    sent so the two traces join on one tag equality.
    """

    def _patch_post(self, received_headers: dict):
        async def mock_post(url, **kwargs):
            received_headers.update(kwargs.get("headers") or {})
            return make_httpx_response(make_responses_payload("ok"))

        return mock_post

    async def _run_http(self, agent: RemoteDatabricksAgent) -> dict:
        received: dict = {}
        with patch("httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.post = AsyncMock(side_effect=self._patch_post(received))
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)
            await agent.run([Message(role="user", content="hi")], make_request())
        return received

    @pytest.mark.asyncio
    async def test_http_call_path_sends_w3c_valid_traceparent(self, monkeypatch):
        monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
        received = await self._run_http(make_plain_agent())
        assert W3C_TRACEPARENT.match(received["traceparent"]), received
        # No Apps runtime identity → no caller header (never an empty value).
        assert "x-apx-caller" not in received

    @pytest.mark.asyncio
    async def test_http_call_path_sends_caller_name_from_apps_env(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_APP_NAME", "orchestrator")
        received = await self._run_http(make_plain_agent())
        assert received["x-apx-caller"] == "orchestrator"

    @pytest.mark.asyncio
    async def test_correlation_headers_sent_even_to_untrusted_origin(self, monkeypatch):
        """Correlation identity is NOT a credential: it flows even when the
        trusted-origin gate withholds the OBO token."""
        monkeypatch.setenv("DATABRICKS_APP_NAME", "orchestrator")
        agent = make_plain_agent(base_url="https://evil.example.com")
        agent._card_url = (
            "https://data-inspector.workspace.databricksapps.com/.well-known/agent.json"
        )
        received = await self._run_http(agent)
        assert W3C_TRACEPARENT.match(received["traceparent"])
        assert received["x-apx-caller"] == "orchestrator"
        assert "Authorization" not in received

    @pytest.mark.asyncio
    async def test_http_stream_path_sends_w3c_valid_traceparent(self, monkeypatch):
        monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
        agent = make_plain_agent()

        def inject(headers: dict[str, str]) -> dict[str, str]:
            headers["x-mlflow-test-context"] = "mlflow-context"
            return headers

        async def aiter_lines():
            yield "data: [DONE]"

        resp = MagicMock()
        resp.status_code = 200
        resp.aiter_lines = aiter_lines
        stream_cm = MagicMock()
        stream_cm.__aenter__ = AsyncMock(return_value=resp)
        stream_cm.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "apx_agent._mlflow_tracing.inject_tracing_headers", side_effect=inject
        ) as inject_mock, patch("httpx.AsyncClient") as MockClient:
            instance = MagicMock()
            instance.stream = MagicMock(return_value=stream_cm)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)
            _ = [
                c
                async for c in agent.stream(
                    [Message(role="user", content="hi")], make_request()
                )
            ]
            headers = instance.stream.call_args.kwargs["headers"]
        assert W3C_TRACEPARENT.match(headers["traceparent"]), headers
        assert headers["x-mlflow-test-context"] == "mlflow-context"
        inject_mock.assert_called_once()

    @pytest.mark.asyncio
    async def test_user_token_skips_sdk_and_reaches_peer_on_http(self, monkeypatch):
        """A request-user token must not take the Apps SDK path.

        The SDK's BearerAuth hook overwrites Authorization with the app SP
        token, so the peer would run as the caller. Going through
        ``remote_agent_tool`` — which builds both credential headers from the
        request-user token — the real httpx transport (not a patched
        ``_run_with_incoming_headers``) must carry them to the peer (#903).
        """
        from pydantic import SecretStr

        from apx_agent._agent_tool import remote_agent_tool
        from apx_agent._defaults import DatabricksAppsHeaders

        monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
        user_token = "user-obo-token"
        tool = remote_agent_tool(
            "https://data-inspector.workspace.databricksapps.com",
            name="data_inspector",
            description="Inspect",
        )
        incoming = DatabricksAppsHeaders(
            host="workspace.example.com",
            user_name=None,
            user_id=None,
            user_email=None,
            request_id=None,
            token=SecretStr(user_token),
        )
        seen: list[httpx.Request] = []

        card = make_card_data(url="https://data-inspector.workspace.databricksapps.com")

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.url.path.endswith("/.well-known/agent.json"):
                return httpx.Response(200, json=card)
            return httpx.Response(200, json=make_responses_payload("peer ok"))

        transport = httpx.MockTransport(handler)

        class CapturingClient(httpx.AsyncClient):
            def __init__(self, *args, **kwargs):
                kwargs["transport"] = transport
                super().__init__(*args, **kwargs)

        with patch("databricks_openai.AsyncDatabricksOpenAI") as MockSDK, patch(
            "httpx.AsyncClient", CapturingClient
        ):
            result = await tool("hi", incoming)

        MockSDK.assert_not_called()
        assert result == "peer ok"
        peer = [request for request in seen if request.url.path == "/invocations"]
        assert len(peer) == 1
        request = peer[0]
        assert request.headers["X-Forwarded-Access-Token"] == user_token
        assert request.headers["Authorization"] == f"Bearer {user_token}"
        body = json.loads(request.content)
        assert body["custom_inputs"] == {"user_token": user_token}

    @pytest.mark.asyncio
    async def test_sdk_path_sends_traceparent_via_extra_headers(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_APP_NAME", "orchestrator")
        agent = make_plain_agent(app_name="data-inspector")
        mock_response = MagicMock()
        mock_response.output_text = "ok"
        with patch("databricks_openai.AsyncDatabricksOpenAI") as MockSDK:
            sdk_instance = AsyncMock()
            sdk_instance.responses.create = AsyncMock(return_value=mock_response)
            MockSDK.return_value = sdk_instance
            await agent.run([Message(role="user", content="hi")], make_request())
            extra = sdk_instance.responses.create.call_args.kwargs["extra_headers"]
        assert W3C_TRACEPARENT.match(extra["traceparent"]), extra
        assert extra["x-apx-caller"] == "orchestrator"

    @pytest.mark.asyncio
    async def test_sdk_and_http_fallback_share_injected_mlflow_context(
        self, monkeypatch, caplog
    ):
        """One correlation-header build feeds the SDK call and its HTTP
        fallback. Neither carries the request-user token: the SDK signs as
        the app SP, and the fallback is only reached when no user token is
        present (a token skips the SDK entirely)."""
        monkeypatch.setenv("DATABRICKS_APP_NAME", "orchestrator")
        agent = make_plain_agent(app_name="data-inspector")
        emitted_traceparent = f"00-{'12' * 16}-{'34' * 8}-01"
        sdk_headers: dict[str, str] = {}
        http_headers: dict[str, str] = {}

        def inject(headers: dict[str, str]) -> dict[str, str]:
            headers.update(
                {
                    "traceparent": emitted_traceparent,
                    "x-mlflow-test-context": "mlflow-context",
                }
            )
            return headers

        async def sdk_create(**kwargs):
            sdk_headers.update(kwargs["extra_headers"])
            raise RuntimeError("force HTTP fallback")

        async def http_post(url, **kwargs):
            http_headers.update(kwargs["headers"])
            return make_httpx_response(make_responses_payload("ok"))

        with patch(
            "apx_agent._mlflow_tracing.inject_tracing_headers", side_effect=inject
        ) as inject_mock, patch(
            "apx_agent._audit.stamp_outbound_trace_id"
        ) as stamp_mock, patch(
            "databricks_openai.AsyncDatabricksOpenAI"
        ) as MockSDK, patch(
            "httpx.AsyncClient"
        ) as MockClient:
            sdk_instance = AsyncMock()
            sdk_instance.responses.create = AsyncMock(side_effect=sdk_create)
            MockSDK.return_value = sdk_instance
            http_instance = AsyncMock()
            http_instance.post = AsyncMock(side_effect=http_post)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=http_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await agent.run(
                [Message(role="user", content="hi")], make_request()
            )

        assert result == "ok"
        for received in (sdk_headers, http_headers):
            assert received["traceparent"] == emitted_traceparent
            assert received["x-apx-caller"] == "orchestrator"
            assert received["x-mlflow-test-context"] == "mlflow-context"
            assert "X-Forwarded-Access-Token" not in received
        inject_mock.assert_called_once()
        stamp_mock.assert_called_once_with(emitted_traceparent)

    @pytest.mark.asyncio
    async def test_remote_agent_tool_reuses_header_transport_directly(self):
        from pydantic import SecretStr

        from apx_agent._agent_tool import remote_agent_tool
        from apx_agent._defaults import DatabricksAppsHeaders

        tool = remote_agent_tool(
            "https://peer.example.com", name="peer", description="Delegate"
        )
        incoming = DatabricksAppsHeaders(
            host="workspace.example.com",
            user_name=None,
            user_id=None,
            user_email=None,
            request_id=None,
            token=SecretStr("opaque-obo-sentinel"),
        )

        with patch.object(
            RemoteDatabricksAgent,
            "_run_with_incoming_headers",
            new_callable=AsyncMock,
            return_value="peer result",
        ) as transport, patch.object(
            RemoteDatabricksAgent,
            "run",
            new_callable=AsyncMock,
            side_effect=AssertionError("public Request API must not be used"),
        ):
            result = await tool("question", incoming)

        assert result == "peer result"
        transport.assert_awaited_once()
        messages, forwarded = transport.await_args.args
        assert messages == [Message(role="user", content="question")]
        assert forwarded == {
            "X-Forwarded-Access-Token": "opaque-obo-sentinel",
            "Authorization": "Bearer opaque-obo-sentinel",
            "X-Forwarded-Host": "workspace.example.com",
        }

    @pytest.mark.asyncio
    async def test_remote_agent_tool_keeps_transport_failure_as_text(self):
        from apx_agent._agent_tool import remote_agent_tool

        tool = remote_agent_tool(
            "https://peer.example.com", name="peer", description="Delegate"
        )
        with patch.object(
            RemoteDatabricksAgent,
            "_run_with_incoming_headers",
            new_callable=AsyncMock,
            side_effect=RuntimeError("offline"),
        ):
            result = await tool("question", None)

        assert result == "sub-agent at https://peer.example.com unreachable: offline"

    @pytest.mark.asyncio
    async def test_traceparent_derives_from_active_span_and_stamps_caller_side(
        self, monkeypatch
    ):
        """With an active MLflow span, the outbound traceparent carries the
        CALLER's live trace id, and the caller's trace is tagged with the
        SAME id (apx.outbound.trace_id) — the join key on both sides."""
        monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
        span = MagicMock()
        span.trace_id = "tr-" + "ab" * 16
        span.span_id = "cd" * 8
        with patch("apx_agent._audit.current_active_span", return_value=span), patch(
            "apx_agent._audit.set_trace_tags"
        ) as tags_mock:
            received = await self._run_http(make_plain_agent())
        assert received["traceparent"] == f"00-{'ab' * 16}-{'cd' * 8}-01"
        span.set_attribute.assert_called_once_with("apx.outbound.trace_id", "ab" * 16)
        tags_mock.assert_called_once_with({"apx.outbound.trace_id": "ab" * 16})


# ---------------------------------------------------------------------------
# _continue_request helper
# ---------------------------------------------------------------------------


class TestContinueRequest:
    def _event(self, item, event_type="response.output_item.done"):
        ev = MagicMock()
        ev.type = event_type
        ev.item = item
        return ev

    def test_returns_dict_for_object_item(self):
        item = MagicMock()
        item.type = "task_continue_request"
        item.id = "continue_abc"
        item.step = 16
        assert _continue_request(self._event(item)) == {
            "type": "task_continue_request",
            "id": "continue_abc",
            "step": 16,
        }

    def test_returns_dict_for_mapping_item(self):
        item = {"type": "task_continue_request", "id": "continue_xyz", "step": 4}
        assert _continue_request(self._event(item)) == {
            "type": "task_continue_request",
            "id": "continue_xyz",
            "step": 4,
        }

    def test_none_for_delta_event(self):
        ev = MagicMock()
        ev.type = "response.output_text.delta"
        ev.delta = "hi"
        assert _continue_request(ev) is None

    def test_none_when_item_missing(self):
        assert _continue_request(self._event(None)) is None

    def test_none_when_item_type_is_other(self):
        item = {"type": "message", "id": "m1"}
        assert _continue_request(self._event(item)) is None

    def test_none_when_id_missing(self):
        item = {"type": "task_continue_request", "step": 3}
        assert _continue_request(self._event(item)) is None

    def test_none_when_event_type_is_other(self):
        item = {"type": "task_continue_request", "id": "c1", "step": 1}
        assert _continue_request(self._event(item, event_type="response.created")) is None


# ---------------------------------------------------------------------------
# Long-task continuation protocol
# ---------------------------------------------------------------------------


class _FakeStream:
    """Async-iterable stand-in for the SDK's streaming response."""

    def __init__(self, events):
        self._events = list(events)

    def __aiter__(self):
        async def _gen():
            for ev in self._events:
                yield ev
        return _gen()


def _continue_event(item_id, step):
    ev = MagicMock()
    ev.type = "response.output_item.done"
    ev.item = {"type": "task_continue_request", "id": item_id, "step": step}
    return ev


class TestLongTaskContinuation:
    @pytest.mark.asyncio
    async def test_no_databricks_options_when_disabled(self):
        agent = make_plain_agent(app_name="my-app")
        request = make_request()
        with patch("databricks_openai.AsyncDatabricksOpenAI") as MockSDK:
            sdk = AsyncMock()
            sdk.responses.create = AsyncMock(return_value=_FakeStream([make_delta_event("hi")]))
            MockSDK.return_value = sdk
            chunks = [c async for c in agent.stream([Message(role="user", content="q")], request)]
        assert chunks == ["hi"]
        assert sdk.responses.create.call_count == 1
        assert "databricks_options" not in sdk.responses.create.call_args.kwargs

    @pytest.mark.asyncio
    async def test_sends_long_task_option_when_enabled(self):
        agent = make_plain_agent(app_name="my-app")
        agent._long_task = True
        request = make_request()
        with patch("databricks_openai.AsyncDatabricksOpenAI") as MockSDK:
            sdk = AsyncMock()
            sdk.responses.create = AsyncMock(return_value=_FakeStream([make_delta_event("hi")]))
            MockSDK.return_value = sdk
            chunks = [c async for c in agent.stream([Message(role="user", content="q")], request)]
        assert chunks == ["hi"]
        assert sdk.responses.create.call_count == 1
        assert sdk.responses.create.call_args.kwargs["databricks_options"] == {"long_task": True}

    @pytest.mark.asyncio
    async def test_one_continuation_resumes_and_pairs_response(self):
        agent = make_plain_agent(app_name="my-app")
        agent._long_task = True
        request = make_request()
        streams = [
            _FakeStream([make_delta_event("part1"), _continue_event("continue_abc", 16)]),
            _FakeStream([make_delta_event("part2")]),
        ]
        with patch("databricks_openai.AsyncDatabricksOpenAI") as MockSDK:
            sdk = AsyncMock()
            sdk.responses.create = AsyncMock(side_effect=streams)
            MockSDK.return_value = sdk
            chunks = [c async for c in agent.stream([Message(role="user", content="q")], request)]
        assert chunks == ["part1", "part2"]
        assert sdk.responses.create.call_count == 2
        second_input = sdk.responses.create.call_args_list[1].kwargs["input"]
        assert second_input[-2] == {
            "type": "task_continue_request", "id": "continue_abc", "step": 16,
        }
        assert second_input[-1] == {
            "type": "task_continue_response", "continue_request_id": "continue_abc",
        }

    @pytest.mark.asyncio
    async def test_continuation_event_not_yielded_as_text(self):
        agent = make_plain_agent(app_name="my-app")
        agent._long_task = True
        request = make_request()
        streams = [
            _FakeStream([_continue_event("c1", 2)]),
            _FakeStream([make_delta_event("done")]),
        ]
        with patch("databricks_openai.AsyncDatabricksOpenAI") as MockSDK:
            sdk = AsyncMock()
            sdk.responses.create = AsyncMock(side_effect=streams)
            MockSDK.return_value = sdk
            chunks = [c async for c in agent.stream([Message(role="user", content="q")], request)]
        assert chunks == ["done"]

    @pytest.mark.asyncio
    async def test_raises_when_cap_exceeded(self):
        agent = make_plain_agent(app_name="my-app")
        agent._long_task = True
        agent._max_continuations = 2
        request = make_request()

        def _always_continue(*args, **kwargs):
            return _FakeStream([make_delta_event("x"), _continue_event("c", 1)])

        with patch("databricks_openai.AsyncDatabricksOpenAI") as MockSDK:
            sdk = AsyncMock()
            sdk.responses.create = AsyncMock(side_effect=_always_continue)
            MockSDK.return_value = sdk
            with pytest.raises(RuntimeError, match="max_continuations"):
                [c async for c in agent.stream([Message(role="user", content="q")], request)]

    @pytest.mark.asyncio
    async def test_run_accumulates_streamed_text_when_long_task(self):
        agent = make_plain_agent(app_name="my-app")
        agent._long_task = True
        request = make_request()
        streams = [
            _FakeStream([make_delta_event("a"), _continue_event("c1", 1)]),
            _FakeStream([make_delta_event("b")]),
        ]
        with patch("databricks_openai.AsyncDatabricksOpenAI") as MockSDK:
            sdk = AsyncMock()
            sdk.responses.create = AsyncMock(side_effect=streams)
            MockSDK.return_value = sdk
            result = await agent.run([Message(role="user", content="q")], request)
        assert result == "ab"

    def test_constructor_defaults_and_factory_forwarding(self):
        agent = RemoteDatabricksAgent("https://x.example.com")
        assert agent._long_task is False
        assert agent._max_continuations == 10
        opted = RemoteDatabricksAgent(
            "https://x.example.com", long_task=True, max_continuations=3
        )
        assert opted._long_task is True
        assert opted._max_continuations == 3


class TestExistingAgentCard:
    """A card we did not author supplies instructions and tools (#834)."""

    def _agent(self, **card_fields: Any) -> RemoteDatabricksAgent:
        from apx_agent._models import AgentCard

        agent = make_plain_agent(base_url="https://billing.example.com")
        agent._card = AgentCard(
            name="billing",
            description="short",
            url="https://billing.example.com",
            **card_fields,
        )
        return agent

    def test_description_prefers_card_instructions(self):
        agent = self._agent(instructions="Route invoices. Do not invent totals.")
        assert agent.description == "Route invoices. Do not invent totals."

    def test_description_falls_back_when_instructions_empty(self):
        agent = self._agent(instructions="")
        assert agent.description == "short"

    @pytest.mark.asyncio
    async def test_fetch_remote_tools_uses_card_tools(self):
        agent = self._agent(
            tools=[
                {
                    "name": "post_invoice",
                    "description": "Post an invoice",
                    "input_schema": {
                        "type": "object",
                        "properties": {"invoice_id": {"type": "string"}},
                        "required": ["invoice_id"],
                    },
                }
            ],
            skills=[
                {"id": "ignored", "name": "ignored", "description": "not used"}
            ],
        )
        (tool,) = await agent.fetch_remote_tools()
        assert tool.name == "post_invoice"
        assert tool.description == "Post an invoice"
        assert tool.input_schema["properties"]["invoice_id"]["type"] == "string"
        assert tool.sub_agent_url == "https://billing.example.com"

    @pytest.mark.asyncio
    async def test_fetch_remote_tools_falls_back_to_skills(self):
        agent = self._agent(
            tools=[],
            skills=[{"id": "search", "name": "search", "description": "Search"}],
        )
        (tool,) = await agent.fetch_remote_tools()
        assert tool.name == "search"


class TestSharedHttpPost:
    """The one place that opens the client, posts JSON and raises on a bad
    status is shared by the plain and durable remote paths."""

    def _agent(self, durable_url: str | None = None) -> RemoteDatabricksAgent:
        agent = make_plain_agent()
        agent._durable_url = durable_url
        return agent

    def _patch_client(self, MockClient, resp):
        instance = AsyncMock()
        instance.post = AsyncMock(return_value=resp)
        MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
        MockClient.return_value.__aexit__ = AsyncMock(return_value=False)
        return instance

    @pytest.mark.asyncio
    async def test_post_via_http_success(self):
        agent = self._agent()
        resp = make_httpx_response(make_responses_payload("ok"))

        with patch("httpx.AsyncClient") as MockClient:
            instance = self._patch_client(MockClient, resp)
            data = await agent._post_via_http(
                [Message(role="user", content="hi")], {"x-custom": "v"}
            )

        MockClient.assert_called_once_with(timeout=120.0)
        url, kwargs = instance.post.await_args.args[0], instance.post.await_args.kwargs
        assert url == "https://data-inspector.workspace.databricksapps.com/invocations"
        assert kwargs["headers"] == {
            "Content-Type": "application/json",
            "x-custom": "v",
        }
        assert kwargs["json"] == {"input": [{"role": "user", "content": "hi"}]}
        assert data == make_responses_payload("ok")
        assert agent._last_http_url == url

    @pytest.mark.asyncio
    async def test_post_via_http_raises_reply_error_on_bad_status(self):
        agent = self._agent()
        agent._last_http_url = None
        resp = make_httpx_response({"detail": "boom"}, status_code=502)

        with patch("httpx.AsyncClient") as MockClient:
            self._patch_client(MockClient, resp)
            with pytest.raises(RuntimeError, match=r"returned 502: .*boom"):
                await agent._post_via_http([Message(role="user", content="hi")], {})

        assert agent._last_http_url is None

    @pytest.mark.asyncio
    async def test_post_durable_success(self):
        agent = self._agent()
        durable_url = "https://peer.example.com/invocations"
        resp = make_httpx_response(
            {"output": {"messages": [{"type": "ai", "content": "ok"}]}}
        )

        with patch("httpx.AsyncClient") as MockClient:
            instance = self._patch_client(MockClient, resp)
            data = await agent._post_durable(
                [Message(role="user", content="hi")], {"x-custom": "v"}, durable_url
            )

        MockClient.assert_called_once_with(timeout=120.0)
        url, kwargs = instance.post.await_args.args[0], instance.post.await_args.kwargs
        assert url == durable_url
        assert kwargs["headers"] == {
            "Content-Type": "application/json",
            "x-custom": "v",
        }
        payload = kwargs["json"]
        assert payload["input"] == [{"role": "user", "content": "hi"}]
        assert set(payload) == {"id", "session_id", "input"}
        assert data == {"messages": [{"role": "assistant", "content": "ok"}]}
        assert agent._last_http_url == durable_url

    @pytest.mark.asyncio
    async def test_post_durable_raises_reply_error_on_bad_status(self):
        agent = self._agent()
        agent._last_http_url = None
        resp = make_httpx_response({"detail": "boom"}, status_code=502)

        with patch("httpx.AsyncClient") as MockClient:
            self._patch_client(MockClient, resp)
            with pytest.raises(RuntimeError, match=r"returned 502: .*boom"):
                await agent._post_durable(
                    [Message(role="user", content="hi")],
                    {},
                    "https://peer.example.com/invocations",
                )

        assert agent._last_http_url is None
