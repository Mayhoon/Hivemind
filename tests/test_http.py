"""End to end: real HTTP server, real MCP client, real bearer tokens."""

from __future__ import annotations

import socket
import threading
import time

import httpx
import pytest
import uvicorn
from fastmcp import Client
from fastmcp.exceptions import ToolError

from hivemind.app import create_app
from hivemind.config import Settings


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start(database_url, provider=None):
    port = _free_port()
    settings = Settings(database_url=database_url, port=port, public_url=f"http://127.0.0.1:{port}",
                        token_cache_seconds=0, embed_interval_seconds=0.2, embed_min_similarity=0.3)
    config = uvicorn.Config(create_app(settings, provider=provider), host="127.0.0.1", port=port, log_level="warning")
    srv = uvicorn.Server(config)
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    return srv, thread, f"http://127.0.0.1:{port}"


@pytest.fixture
def semantic_server(database_url):
    from fake_embeddings import FakeProvider

    srv, thread, url = _start(database_url, provider=FakeProvider())
    yield url
    srv.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def server(database_url):
    port = _free_port()
    settings = Settings(database_url=database_url, port=port, public_url=f"http://127.0.0.1:{port}", token_cache_seconds=0)
    config = uvicorn.Config(create_app(settings), host="127.0.0.1", port=port, log_level="warning")
    srv = uvicorn.Server(config)
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    thread.join(timeout=5)


async def test_health(server):
    async with httpx.AsyncClient() as http:
        r = await http.get(f"{server}/healthz")
    assert r.status_code == 200 and r.json()["status"] == "ok"


async def test_rejects_missing_and_wrong_token(server, world):
    async with httpx.AsyncClient() as http:
        r = await http.post(f"{server}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.status_code == 401
        r = await http.post(
            f"{server}/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Authorization": "Bearer hm_wrong"},
        )
        assert r.status_code == 401


async def test_agent_round_trip(server, world):
    token_a = world["tokens"]["agent_a"]
    token_b = world["tokens"]["agent_b"]

    async with Client(f"{server}/mcp", auth=token_a) as client:
        tools = {t.name for t in await client.list_tools()}
        assert {
            "search", "get_entry", "list_projects", "record_change", "add_requirement",
            "add_reminder", "record_decision", "update_entry", "set_status", "link_entries",
        } <= tools
        assert "Hivemind" in (client.instructions or "")

        req = (await client.call_tool(
            "add_requirement",
            {"title": "Book goods receipts", "body": "Scan, check, store", "paths": ["src/receipts/**"]},
        )).structured_content
        change = (await client.call_tool(
            "record_change",
            {"title": "Goods receipt endpoint", "body": "POST /receipts", "implements": [req["id"]],
             "paths": ["src/receipts/api.py"]},
        )).structured_content
        assert change["created_by"] == "agent-a" and change["project"] == "alpha"

        found = (await client.call_tool("search", {"query": "receipt"})).structured_content
        assert {h["id"] for h in found["hits"]} == {req["id"], change["id"]}

        by_path = (await client.call_tool(
            "search", {"paths": ["src/receipts/models.py"], "kinds": ["requirement"]}
        )).structured_content
        assert [h["id"] for h in by_path["hits"]] == [req["id"]]

        full = (await client.call_tool("get_entry", {"id": change["id"]})).structured_content
        assert full["links"][0]["relation"] == "implements"

        edited = (await client.call_tool(
            "update_entry", {"id": change["id"], "version": 1, "body": "POST /receipts, idempotent"}
        )).structured_content
        assert edited["version"] == 2
        with pytest.raises(ToolError, match="version_conflict"):
            await client.call_tool("update_entry", {"id": change["id"], "version": 1, "title": "stale"})

    async with Client(f"{server}/mcp", auth=token_b) as client:
        with pytest.raises(ToolError, match="forbidden"):
            await client.call_tool("update_entry", {"id": req["id"], "version": 1, "title": "Mine now"})
        done = (await client.call_tool(
            "set_status", {"id": req["id"], "status": "done", "note": "Verified on staging"}
        )).structured_content
        assert done["status"] == "done" and "agent-b" in done["body"]
        with pytest.raises(ToolError, match="forbidden"):
            await client.call_tool("update_entry", {"id": change["id"], "version": 1, "title": "x"})
        projects = (await client.call_tool("list_projects", {})).structured_content
        assert any(p["project"] == "alpha" for p in projects["result"])


async def test_reader_token_cannot_write(server, world):
    async with Client(f"{server}/mcp", auth=world["tokens"]["reader"]) as client:
        with pytest.raises(ToolError, match="forbidden"):
            await client.call_tool("record_change", {"title": "x", "body": "y", "project": "alpha"})


async def test_briefing_tool_and_resource(server, world):
    import json

    async with Client(f"{server}/mcp", auth=world["tokens"]["agent_a"]) as client:
        await client.call_tool("record_decision", {"title": "Receipts are idempotent", "body": "Retry-safe",
                                                   "paths": ["src/receipts/**"]})
        await client.call_tool("add_reminder", {"title": "Rotate keys", "group": "private"})
        brief = (await client.call_tool(
            "get_briefing", {"paths": ["src/receipts/api.py"], "task": "idempotent receipts retry"}
        )).structured_content
        assert brief["project"]["slug"] == "alpha"
        assert [i["title"] for i in brief["sections"]["rules"]["items"]] == ["Receipts are idempotent"]
        assert [i["title"] for i in brief["sections"]["reminders"]["items"]] == ["Rotate keys"]
        assert brief["sections"]["path_matches"]["items"][0]["see"] == "listed above"

        templates = await client.list_resource_templates()
        assert any(t.uri_template == "hivemind://projects/{slug}/briefing" for t in templates)
        contents = await client.read_resource("hivemind://projects/alpha/briefing")
        data = json.loads(contents[0].text)
        assert data["project"]["slug"] == "alpha"


async def test_briefing_resource_respects_access(server, world):
    async with Client(f"{server}/mcp", auth=world["tokens"]["alpha_only"]) as client:
        with pytest.raises(Exception, match="not found"):
            await client.read_resource("hivemind://projects/beta/briefing")


async def test_semantic_ask_end_to_end(semantic_server, world):
    import asyncio

    async with httpx.AsyncClient() as http:
        for _ in range(50):
            status = (await http.get(f"{semantic_server}/healthz")).json()["semantic_search"]
            if status["ready"]:
                break
            await asyncio.sleep(0.1)
        assert status["ready"] and status["provider"] == "fake" and status["table_dims"] == 1024

    async with Client(f"{semantic_server}/mcp", auth=world["tokens"]["agent_a"]) as client:
        assert "ask" in {t.name for t in await client.list_tools()}
        await client.call_tool("record_decision", {"title": "Bestand updates go through Kafka",
                                                   "body": "Lager events on topic stock-events"})
        result = None
        for _ in range(50):  # the worker embeds in the background
            result = (await client.call_tool("ask", {"question": "which broker carries inventory changes?"})
                      ).structured_content
            if result["found"]:
                break
            await asyncio.sleep(0.1)
        assert result["found"] and result["semantic"]
        assert result["entries"][0]["title"] == "Bestand updates go through Kafka"
        assert result["entries"][0]["match"]["match"] == "semantic"
