import json
import os
import subprocess
import sys

import pytest
from starlette.testclient import TestClient

from hivemind.store import MemoryStore, fts_query, normalise_tags
from hivemind.web import build_app


@pytest.fixture
def store(tmp_path):
    s = MemoryStore(tmp_path / "m.db")
    yield s
    s.close()


def test_tags_are_normalised():
    assert normalise_tags("Auth, auth,  Big Decision") == ["auth", "big-decision"]
    assert normalise_tags("auth api") == ["auth", "api"]
    assert normalise_tags(["Big Decision", "x/y"]) == ["big-decision", "x/y"]


def test_fts_query_survives_punctuation():
    assert fts_query('what about "auth"-flow?') == '"what"* OR "about"* OR "auth"* OR "flow"*'
    assert fts_query("?!") is None


def test_add_search_update_delete(store):
    a = store.add("The API uses JWT auth with 15 minute expiry", tags=["auth", "api"], project="web", agent="claude")
    store.add("User prefers tabs over spaces", tags="style")
    store.add("Deploys go out on Tuesdays", tags=["ops"], project="web", pinned=True)

    hits, total = store.search("authentication expiry")
    assert total == 1 and hits[0].id == a.id and hits[0].score is not None

    _, total = store.search("", project="web")
    assert total == 2
    hits, _ = store.search("", project="web")
    assert hits[0].pinned  # pinned first

    hits, _ = store.search("", tags=["auth"])
    assert [m.id for m in hits] == [a.id]
    hits, _ = store.search("", tags=["au"])  # whole-tag match only
    assert hits == []

    store.update(a.id, content="The API uses session cookies", tags=["auth"])
    assert store.search("JWT")[1] == 0
    assert store.search("cookies")[1] == 1

    assert store.delete(a.id)
    assert store.get(a.id) is None
    assert store.search("cookies")[1] == 0
    assert {t["tag"] for t in store.tags()} == {"style", "ops"}


def test_web_api(store):
    c = TestClient(build_app(store), base_url="http://localhost")
    assert "Hivemind" in c.get("/").text
    r = c.post("/api/memories", json={"content": "hello world", "tags": "greeting", "project": "p"})
    assert r.status_code == 201
    mid = r.json()["id"]
    assert c.get("/api/memories?q=hello").json()["total"] == 1
    assert c.patch(f"/api/memories/{mid}", json={"pinned": True}).json()["pinned"] is True
    facets = c.get("/api/facets").json()
    assert facets["stats"]["total"] == 1 and facets["projects"][0]["project"] == "p"
    assert c.delete(f"/api/memories/{mid}").status_code == 204
    assert c.delete(f"/api/memories/{mid}").status_code == 404
    assert c.post("/api/memories", json={"content": "  "}).status_code == 400


def test_web_guards(store):
    app = build_app(store)
    assert TestClient(app, base_url="http://evil.example").get("/api/facets").status_code == 403
    c = TestClient(app, base_url="http://localhost")
    assert c.get("/api/facets", headers={"origin": "https://evil.example"}).status_code == 403
    r = c.post("/api/memories", content="content=x", headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 415


def test_mcp_stdio_roundtrip(tmp_path):
    """Drive the real server over stdio with raw JSON-RPC."""
    env = {**os.environ, "HIVEMIND_DB": str(tmp_path / "m.db"), "HIVEMIND_AGENT": "tester"}
    proc = subprocess.Popen(
        [sys.executable, "-m", "hivemind"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, env=env, text=True, encoding="utf-8",
    )

    def send(msg):
        proc.stdin.write(json.dumps(msg) + "\n"); proc.stdin.flush()

    def recv(want_id):
        while True:
            line = proc.stdout.readline()
            assert line, proc.stderr.read()
            msg = json.loads(line)
            if msg.get("id") == want_id:
                return msg

    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"}}})
        assert recv(1)["result"]["serverInfo"]["name"] == "hivemind"
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = {t["name"] for t in recv(2)["result"]["tools"]}
        assert {"remember", "recall", "forget", "update_memory"} <= names

        send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
            "name": "remember", "arguments": {"content": "Hivemind test fact", "tags": ["test"]}}})
        res = recv(3)["result"]
        assert not res.get("isError"), res
        assert json.loads(res["content"][0]["text"])["agent"] == "tester"

        send({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
            "name": "recall", "arguments": {"query": "fact"}}})
        assert json.loads(recv(4)["result"]["content"][0]["text"])["total"] == 1
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)
