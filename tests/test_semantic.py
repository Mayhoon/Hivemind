"""Milestone 3: providers, the embedding worker, hybrid search and ask.

No real model runs here. FakeEmbedder folds a handful of English and German
words onto shared dimensions ("stock" and "Lagerbestand" are one concept),
hashes every other word into the rest, and so behaves like a tiny
multilingual model: entries are found by meaning across languages, and
unrelated words land far apart. The providers are tested against mocked HTTP.
"""

from __future__ import annotations

import asyncio
import json
import math
import sys
import zlib

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text

from conftest import ROOT_CALLER
from hivemind import embeddings
from hivemind.embeddings.providers import (
    QWEN3_PREFIX, EmbedConfig, OllamaProvider, OpenAICompatibleProvider, ProviderError,
    SentenceTransformersProvider, config_from_env,
)
from hivemind.service import admin, ask, entries
from hivemind.service.entries import _COMMON, _WORD

DIMS = 64
CONCEPTS = {
    1: "kafka queue warteschlange broker",
    2: "stock inventory lager bestand lagerbestand",
    3: "event events ereignis ereignisse",
    4: "night nightly nacht nachts",
    5: "receipt receipts wareneingang goods",
    6: "booking booked book buchung gebucht",
    7: "login password passwort anmeldung",
}
WORD_DIM = {w: d for d, ws in CONCEPTS.items() for w in ws.split()}


class FakeEmbedder:
    def __init__(self, model="fake-1", dims=DIMS):
        self.model_name, self.dims = model, dims
        self.fail = False
        self.calls = 0

    async def embed(self, texts):
        self.calls += 1
        if self.fail:
            raise ProviderError("the fake provider is down")
        out = []
        for t in texts:
            v = [0.0] * self.dims
            for w in (w.lower() for w in _WORD.findall(t)):
                if len(w) > 2 and w not in _COMMON:
                    v[WORD_DIM.get(w, 16 + zlib.crc32(w.encode()) % (self.dims - 16))] += 1
            n = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / n for x in v])
        return out

    async def aclose(self):
        pass


def cfg(model="fake-1", **kw) -> EmbedConfig:
    return EmbedConfig(**{"provider": "fake", "model": model, "dims": DIMS, "base_url": None, "api_key": None,
                          "query_prefix": "", "min_similarity": 0.5, "floor": 0.3, **kw})


async def drain(engine, sem):
    while await embeddings.embed_pending(engine, sem):
        pass


@pytest_asyncio.fixture(scope="module")
async def sem(engine, world):
    async with engine.begin() as conn:
        await embeddings.ensure_table(conn, DIMS)
    s = embeddings.configure(cfg(), FakeEmbedder())
    s.mark_ok()
    yield s
    embeddings.reset()     # later modules test keyword-only behaviour


@pytest_asyncio.fixture(scope="module")
async def memo(engine, world, sem):
    """One project, small enough to reason about every ranking in it."""
    a = world["agent-a"]["caller"]
    async with engine.begin() as conn:
        await admin.create_project(conn, ROOT_CALLER, "memo", "Memo")
        mk = lambda kind, title, body="", **kw: entries.create_entry(
            conn, a, kind, title=title, body=body, project="memo", use_default_project=False, **kw)
        ids = {}
        ids["old"] = (await mk("decision", "Stock events are written straight to the database",
                               "Simple, but the shop and the warehouse fight over row locks."))["id"]
        ids["new"] = (await mk("decision", "Ereignisse zum Lagerbestand laufen über Kafka",
                               "Ersetzt das direkte Schreiben. Shop und Lager entkoppeln sich über die Queue.",
                               supersedes=[ids["old"]]))["id"]
        ids["req"] = (await mk("requirement", "Goods receipts are booked at night",
                               "The warehouse closes at 22:00; booking runs after."))["id"]
        ids["chg"] = (await mk("change", "Nightly booking job for goods receipts", "Cron at 23:00.",
                               implements=[ids["req"]], commits=["abc1234"]))["id"]
        ids["tick"] = (await mk("change", "Ticket SEM-4711: fix the slow login page",
                                "Cached the session lookup."))["id"]
        ids["arch"] = (await mk("change", "Replaced the label printer driver", "Zebra driver 2.3."))["id"]
        await conn.execute(text("UPDATE entries SET archived_at = now() WHERE id = :i"), {"i": ids["arch"]})
    await drain(engine, sem)
    return ids


# ---- the worker ---------------------------------------------------------------

async def test_table_rebuilds_on_a_new_size(engine, sem):
    async with engine.begin() as conn:
        assert await embeddings.ensure_table(conn, DIMS) is False
        assert (await conn.execute(text(embeddings.schema.DIMS_SQL))).scalar() == DIMS


async def test_worker_keeps_embeddings_current(engine, world, sem, memo):
    async with engine.connect() as conn:
        assert await embeddings.pending_count(conn, sem.model) == 0
    a = world["agent-a"]["caller"]
    async with engine.begin() as conn:
        e = await entries.get_entry(conn, a, memo["tick"])
        await entries.update_entry(conn, a, memo["tick"], e["version"], body="Cached the session lookup in Redis.")
    async with engine.connect() as conn:
        assert await embeddings.pending_count(conn, sem.model) == 1     # the edit made it stale
    await drain(engine, sem)

    # A model switch with the same size re-embeds everything, no DDL.
    async with engine.connect() as conn:
        assert await embeddings.pending_count(conn, "fake-2") > 5


async def test_worker_loop_backs_off_and_recovers(engine, world, sem, memo):
    fake = sem.provider
    a = world["agent-a"]["caller"]
    async with engine.begin() as conn:
        await entries.create_entry(conn, a, "reminder", title="Embed me later", project="memo",
                                   use_default_project=False)
    fake.fail = True
    stop = asyncio.Event()
    task = asyncio.create_task(embeddings.run_worker(engine, sem, stop))
    await asyncio.sleep(0.3)
    assert sem.state == "down" and "fake provider is down" in sem.error
    fake.fail = False
    sem_wait = asyncio.get_running_loop().time() + 15
    while asyncio.get_running_loop().time() < sem_wait:
        async with engine.connect() as conn:
            if sem.state == "ok" and await embeddings.pending_count(conn, sem.model) == 0:
                break
        await asyncio.sleep(0.2)
    stop.set()
    await asyncio.wait_for(task, 5)
    assert sem.state == "ok"


# ---- hybrid search ----------------------------------------------------------------

async def test_finds_by_meaning_across_languages(conn, world, memo):
    a = world["agent-a"]["caller"]
    r = await entries.search(conn, a, "why do stock events go through the queue?", project="memo")
    assert r["semantic"] is True and r["match"] == "vector"
    top = [h["id"] for h in r["hits"][:2]]
    # The German decision shares no word with the question, and is found anyway.
    assert memo["new"] in top


async def test_rrf_rewards_both_lists_and_keeps_exact_ids(conn, world, memo):
    a = world["agent-a"]["caller"]
    r = await entries.search(conn, a, "nightly booking", project="memo")
    assert r["match"] == "all" and r["hits"][0]["id"] == memo["chg"]     # in both lists
    assert memo["req"] in [h["id"] for h in r["hits"]]                    # by meaning only
    assert r["hits"][0]["score"] > r["hits"][1]["score"]

    r = await entries.search(conn, a, "SEM-4711", project="memo")
    assert r["hits"][0]["id"] == memo["tick"]


async def test_keyword_only_when_the_model_is_down(conn, world, sem, memo):
    a = world["agent-a"]["caller"]
    sem.provider.fail = True
    try:
        r = await entries.search(conn, a, "nightly booking", project="memo")
        assert r["semantic"] is False and "fake provider is down" in r["semantic_note"]
        assert r["hits"][0]["id"] == memo["chg"]
        # Once down, queries stop trying until the worker sees it come back.
        calls = sem.provider.calls
        await entries.search(conn, a, "anything at all", project="memo")
        assert sem.provider.calls == calls
    finally:
        sem.provider.fail = False
        sem.mark_ok()


# ---- ask --------------------------------------------------------------------------

async def test_ask_follows_supersedes_to_the_current_decision(conn, world, memo):
    a = world["agent-a"]["caller"]
    r = await ask.ask(conn, a, "how are stock events written?", project="memo")
    assert r["found"] and r["semantic"]
    by_id = {e["id"]: e for e in r["entries"]}
    assert memo["old"] in by_id and memo["new"] in by_id
    old = by_id[memo["old"]]
    assert old["status"] == "superseded" and old["superseded_by"] == memo["new"].replace("-", "")[:8]
    assert "current decision" in old["warning"]
    assert "warning" not in by_id[memo["new"]]


async def test_ask_adds_links_and_commits(conn, world, memo):
    a = world["agent-a"]["caller"]
    r = await ask.ask(conn, a, "when are goods receipts booked?", project="memo", max_entries=1)
    assert [e["role"] for e in r["entries"]] == ["hit", "linked"]
    assert {e["id"] for e in r["entries"]} == {memo["req"], memo["chg"]}
    assert "implements" in r["entries"][1]["linked_via"]
    chg = next(e for e in r["entries"] if e["id"] == memo["chg"])
    assert chg["commits"][0]["sha"] == "abc1234"

    r0 = await ask.ask(conn, a, "when are goods receipts booked?", project="memo", max_entries=1, hops=0)
    assert len(r0["entries"]) == 1


async def test_ask_says_when_nothing_is_known(conn, world, memo):
    a = world["agent-a"]["caller"]
    r = await ask.ask(conn, a, "how do I descale the coffee machine?", project="memo")
    assert r["found"] is False and r["entries"] == [] and r["searched_archive"]


async def test_ask_reaches_the_archive_last(conn, world, memo):
    a = world["agent-a"]["caller"]
    r = await ask.ask(conn, a, "which label printer driver do we use?", project="memo")
    assert r["found"] and r["searched_archive"] and r["entries"][0]["id"] == memo["arch"]
    assert r["entries"][0]["archived"] is True
    # Plain search leaves the archive out.
    s = await entries.search(conn, a, "label printer driver", project="memo")
    assert memo["arch"] not in [h["id"] for h in s["hits"]]


async def test_ask_budget_cuts_linked_before_hits(engine, world, sem):
    a = world["agent-a"]["caller"]
    async with engine.begin() as conn:
        await admin.create_project(conn, ROOT_CALLER, "budget", "Budget")
        first = None
        for n in range(6):
            e = await entries.create_entry(conn, a, "decision", title=f"Stock events rule {n}",
                                           body="Stock events and the queue. " * 120, project="budget",
                                           use_default_project=False)
            if first:
                await entries.link_entries(conn, a, e["id"], first, "relates_to")
            first = first or e["id"]
    await drain(engine, sem)
    async with engine.connect() as conn:
        r = await ask.ask(conn, a, "stock events queue", project="budget", max_entries=3, budget=4000)
    assert len(json.dumps(r, ensure_ascii=False)) <= 4000
    assert [e["role"] for e in r["entries"]].count("hit") >= 1
    assert r.get("omitted", {}).get("linked", 0) > 0 or any("(cut;" in e["body"] for e in r["entries"])


# ---- providers over mocked HTTP --------------------------------------------------

async def test_ollama_provider():
    seen = {}

    def handler(req: httpx.Request):
        seen.update(json.loads(req.content))
        if seen["model"] == "missing":
            return httpx.Response(404, json={"error": 'model "missing" not found, try pulling it first'})
        return httpx.Response(200, json={"embeddings": [[0.5] * 4 for _ in seen["input"]]})

    p = OllamaProvider("http://ollama:11434", "qwen3-embedding:0.6b", 4, transport=httpx.MockTransport(handler))
    assert await p.embed(["a", "b"]) == [[0.5] * 4, [0.5] * 4]
    assert seen["input"] == ["a", "b"] and seen["truncate"] is True

    wrong = OllamaProvider("http://ollama:11434", "x", 8, transport=httpx.MockTransport(handler))
    with pytest.raises(ProviderError, match="EMBED_DIMS=4"):
        await wrong.embed(["a"])
    missing = OllamaProvider("http://ollama:11434", "missing", 4, transport=httpx.MockTransport(handler))
    with pytest.raises(ProviderError, match="ollama pull missing"):
        await missing.embed(["a"])


async def test_openai_compatible_provider():
    def handler(req: httpx.Request):
        assert req.url.path == "/v1/embeddings" and req.headers["authorization"] == "Bearer sk-test"
        n = len(json.loads(req.content)["input"])
        # Out of order on purpose: the index decides.
        return httpx.Response(200, json={"data": [{"index": i, "embedding": [float(i)] * 3} for i in reversed(range(n))]})

    p = OpenAICompatibleProvider("https://api.example/v1", "m", 3, api_key="sk-test",
                                 transport=httpx.MockTransport(handler))
    assert await p.embed(["a", "b"]) == [[0.0] * 3, [1.0] * 3]


async def test_unreachable_and_missing_providers(monkeypatch):
    def refuse(req):
        raise httpx.ConnectError("connection refused")
    p = OllamaProvider("http://ollama:11434", "m", 3, transport=httpx.MockTransport(refuse))
    with pytest.raises(ProviderError, match="cannot reach"):
        await p.embed(["a"])

    monkeypatch.setitem(sys.modules, "sentence_transformers", None)
    with pytest.raises(ProviderError, match="extra local"):
        await SentenceTransformersProvider("BAAI/bge-m3", 1024).embed(["a"])


def test_config_from_env(monkeypatch):
    for k in ("EMBED_PROVIDER", "EMBED_MODEL", "EMBED_DIMS", "EMBED_BASE_URL", "EMBED_QUERY_PREFIX"):
        monkeypatch.delenv(k, raising=False)
    c = config_from_env()
    assert (c.provider, c.model, c.dims, c.base_url) == ("ollama", "qwen3-embedding:0.6b", 1024, "http://ollama:11434")
    assert c.query_prefix == QWEN3_PREFIX           # Qwen3 wants an instruction on queries
    monkeypatch.setenv("EMBED_MODEL", "bge-m3")
    assert config_from_env().query_prefix == ""
    monkeypatch.setenv("EMBED_PROVIDER", "none")
    assert not config_from_env().enabled
