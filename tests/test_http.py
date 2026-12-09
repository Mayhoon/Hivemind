"""End to end: the real server in a subprocess, reached over HTTP the way
Claude Code and Cursor reach it, plus the web UI's guards."""

import json
import os
import socket
import subprocess
import sys
import time

import httpx
import pytest
import pytest_asyncio
from fastmcp import Client
from fastmcp.client.auth import BearerAuth

from conftest import ADMIN_TOKEN, ROOT


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server(world):
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "hivemind.cli", "serve", "--port", str(port)], cwd=ROOT,
        # Ollama configured but unreachable: the fallback path agents hit when the GPU box is down.
        env={**os.environ, "PUBLIC_URL": f"http://localhost:{port}", "EMBED_PROVIDER": "ollama",
             "EMBED_BASE_URL": "http://127.0.0.1:9"},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    base = f"http://localhost:{port}"
    for _ in range(100):
        try:
            if httpx.get(f"{base}/healthz", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.2)
    else:
        proc.kill()
        raise RuntimeError("server did not start:\n" + proc.stdout.read())
    yield base
    proc.terminate()
    proc.wait(10)


def _data(result):
    if getattr(result, "structured_content", None) is not None:
        sc = result.structured_content
        return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc
    return json.loads(result.content[0].text)


async def test_mcp_requires_a_token(server):
    r = httpx.post(f"{server}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                   headers={"Accept": "application/json, text/event-stream"})
    assert r.status_code == 401
    r = httpx.post(f"{server}/mcp", json={}, headers={"Authorization": "Bearer hm_wrong"})
    assert r.status_code == 401


async def test_mcp_round_trip(server, world):
    token = world["agent-b"]["token"]
    async with Client(f"{server}/mcp", auth=BearerAuth(token)) as c:
        names = {t.name for t in await c.list_tools()}
        assert names == {"get_briefing", "ask", "search", "get_entry", "list_projects", "record_change",
                         "add_requirement", "add_reminder", "record_decision", "update_entry",
                         "set_status", "link_entries"}
        assert "get_briefing" in (c.instructions or "")

        brief = await c.call_tool("get_briefing", {"project": "hivemind", "paths": ["src/x.py"], "task": "anything"})
        assert brief.content[0].text.startswith("# Briefing: hivemind")
        res = await c.read_resource("hivemind://projects/hivemind/briefing")
        assert res[0].text.startswith("# Briefing: hivemind")

        made = _data(await c.call_tool("record_decision", {
            "title": "Embeddings use Qwen3-Embedding-0.6B", "body": "Multilingual, 1024 dims.",
            "project": "hivemind", "tags": ["embeddings"]}))
        assert made["author"] == "agent-b" and made["version"] == 1

        found = _data(await c.call_tool("search", {"query": "qwen3", "project": "hivemind"}))
        assert found["hits"][0]["id"] == made["id"]
        assert found["semantic"] is False and found["semantic_note"]

        answer = _data(await c.call_tool("ask", {"question": "which embedding model, qwen3?", "project": "hivemind"}))
        assert answer["found"] and answer["entries"][0]["id"] == made["id"] and answer["semantic"] is False
        nothing = _data(await c.call_tool("ask", {"question": "zzqx flurble", "project": "hivemind"}))
        assert nothing["found"] is False and nothing["entries"] == []

        # Structured errors reach the agent with their code.
        res = await c.call_tool("update_entry", {"id": made["short_id"], "version": 7, "body": "x"},
                                raise_on_error=False)
        assert res.is_error and "version_conflict" in res.content[0].text

    # Another agent gets `forbidden` on update but may set status.
    async with Client(f"{server}/mcp", auth=BearerAuth(world["agent-a"]["token"])) as c:
        res = await c.call_tool("update_entry", {"id": made["id"], "version": 1, "body": "x"}, raise_on_error=False)
        assert res.is_error and "forbidden" in res.content[0].text
        done = _data(await c.call_tool("set_status", {"id": made["id"], "status": "superseded", "note": "replaced"}))
        assert done["status"] == "superseded"


async def test_web_login_and_guards(server):
    with httpx.Client(base_url=server, follow_redirects=False) as web:
        assert web.get("/entries").headers["location"] == "/login"
        assert web.post("/login", data={"token": "hm_nope"}).status_code == 401
        r = web.post("/login", data={"token": ADMIN_TOKEN})
        assert r.status_code == 303 and "hm_session" in r.headers["set-cookie"]
        assert "httponly" in r.headers["set-cookie"].lower()
        # Superseded in the test above, so only the closed/all views list it.
        assert "Embeddings use Qwen3" not in web.get("/entries?project=hivemind").text
        page = web.get("/entries?project=hivemind&state=all")
        assert page.status_code == 200 and "Embeddings use Qwen3" in page.text

        # The result count is the search's, not the tab total (they once shared a name).
        assert "1 result for" in web.get("/entries?q=qwen3&state=all").text

        # Create through the form, as the UI does.
        r = web.post("/entries", data={"kind": "reminder", "project": "hivemind", "title": "From the UI",
                                       "body": "**bold**", "priority": "normal"},
                     headers={"HX-Request": "true", "Origin": server})
        assert r.status_code == 200 and "<strong>bold</strong>" in r.text and r.headers["hx-trigger"] == "entries-changed"

        # Raw HTML in a body is shown as text, never rendered.
        r = web.post("/preview", content="<script>alert(1)</script>", headers={"Origin": server})
        assert "<script>" not in r.text

        # Cross-site writes and foreign Host headers are refused.
        assert web.post("/entries", data={"title": "x"}, headers={"Origin": "https://evil.example"}).status_code == 403
        assert web.get("/entries", headers={"Host": "evil.example"}).status_code == 403
