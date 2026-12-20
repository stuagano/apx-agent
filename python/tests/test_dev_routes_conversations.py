"""Focused tests for the dev-UI conversations routes (#1635).

The 503 both routes return when the conversation store raises is built in one
place (``_store_unavailable_response``); these tests pin the shared shape and
the unchanged per-route behavior.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

from fastapi import APIRouter

from apx_agent._dev_routes import conversations
from apx_agent._dev_routes.context import DevRouteContext

ERROR_BODY = {"error": "conversation store unavailable"}


def _ctx() -> DevRouteContext:
    return DevRouteContext(
        api_prefix="/_apx", instruction_source_path=None, instruction_source=None
    )


def _handlers() -> dict:
    router = APIRouter()
    conversations.register(router, _ctx())
    return {route.name: route.endpoint for route in router.routes}


def _request(store) -> MagicMock:
    req = MagicMock()
    req.app.state.conversation_store = store
    req.app.state.agent_context = None
    return req


class _ExplodingStore:
    def list_conversations(self, **kwargs):
        raise RuntimeError("store down")

    def list_items(self, conv_id, **kwargs):
        raise RuntimeError("store down")


async def test_list_conversations_returns_shared_503_when_store_raises():
    handler = _handlers()["list_conversations_api"]
    resp = await handler(_request(_ExplodingStore()))
    assert resp.status_code == 503
    assert json.loads(resp.body) == ERROR_BODY


async def test_list_conversation_items_returns_shared_503_when_store_raises():
    handler = _handlers()["list_conversation_items_api"]
    resp = await handler("conv-1", _request(_ExplodingStore()))
    assert resp.status_code == 503
    assert json.loads(resp.body) == ERROR_BODY


async def test_missing_store_still_returns_empty_list():
    handlers = _handlers()
    assert await handlers["list_conversations_api"](_request(None)) == []
    assert await handlers["list_conversation_items_api"]("conv-1", _request(None)) == []


def test_routes_keep_paths_and_names():
    router = APIRouter()
    conversations.register(router, _ctx())
    by_name = {route.name: route.path for route in router.routes}
    assert by_name == {
        "list_conversations_api": "/_apx/conversations",
        "list_conversation_items_api": "/_apx/conversations/{conv_id}/items",
    }
