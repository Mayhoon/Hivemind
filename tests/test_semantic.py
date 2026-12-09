import json

import httpx
import pytest
from sqlalchemy import text

from fake_embeddings import FakeProvider
from hivemind.service.ask import AskService
from hivemind.service.embeddings import (
    EmbeddingWorker,
    OllamaProvider,
    OpenAICompatibleProvider,
    SemanticIndex,
    pending_count,
)
from hivemind.service.memory import MemoryService


@pytest.fixture
async def semantic(engine):
    provider = FakeProvider()
    index = SemanticIndex(provider=provider, min_similarity=0.3)
    worker = EmbeddingWorker(engine, index, batch_size=50)
    assert await worker.setup()
    return index, worker, provider


@pytest.fixture
def smemory(engine, semantic) -> MemoryService:
    return MemoryService(engine, semantic=semantic[0])


async def drain(worker):
    while await worker.run_once():
        pass


async def test_worker_embeds_and_skips_unchanged(smemory, semantic, world, engine):
    index, worker, provider = semantic
    a = world["callers"]["agent_a"]
    e1 = await smemory.create_entry(a, "decision", "Bestand updates go through Kafka", "Topic stock-events")
    await smemory.create_entry(a, "change", "Refactor logging", "")
    assert await pending_count(engine, provider.model) == 2
    await drain(worker)
    assert await pending_count(engine, provider.model) == 0
    assert provider.texts_embedded == 1 + 2  # one probe during setup, then two entries

    # A status-only change keeps the text identical: no new vector is computed.
    await smemory.set_status(a, e1["id"], "superseded")
    assert await pending_count(engine, provider.model) == 1
    await drain(worker)
    assert provider.texts_embedded == 3
    assert await pending_count(engine, provider.model) == 0

    # A text change does need a new vector.
    await smemory.update_entry(a, e1["id"], 2, {"body": "Topic stock-events, 12 partitions"})
    await drain(worker)
    assert provider.texts_embedded == 4


async def test_hybrid_finds_meaning_without_shared_words(smemory, semantic, world):
    _, worker, _ = semantic
    a = world["callers"]["agent_a"]
    await smemory.create_entry(a, "decision", "Bestand updates go through Kafka", "Lager events are published")
    await smemory.create_entry(a, "change", "Refactor logging", "Cleaner log lines")
    await drain(worker)

    result = await smemory.search(a, "which message broker handles inventory?", match="any")
    assert result["mode"] == "hybrid" and result["semantic"] is True
    top = result["hits"][0]
    assert top["title"] == "Bestand updates go through Kafka"
    assert top["match"] == "semantic" and top["similarity"] > 0.3
    assert "Refactor logging" not in [h["title"] for h in result["hits"]]  # below the similarity floor


async def test_entries_matching_both_ways_rank_first(smemory, semantic, world):
    _, worker, _ = semantic
    a = world["callers"]["agent_a"]
    await smemory.create_entry(a, "decision", "Kafka topic naming", "Use kebab-case for every topic")
    await smemory.create_entry(a, "change", "Queue consumer retries", "Kafka consumer retries three times")
    await drain(worker)
    hits = (await smemory.search(a, "kafka"))["hits"]
    assert {h["match"] for h in hits} == {"both"}


async def test_falls_back_to_keywords_when_provider_fails(smemory, semantic, world):
    index, worker, provider = semantic
    a = world["callers"]["agent_a"]
    await smemory.create_entry(a, "decision", "Kafka for stock events", "")
    await drain(worker)
    provider.fail = True
    result = await smemory.search(a, "kafka")
    assert result["semantic"] is False and result["mode"] == "keyword"
    assert result["hits"][0]["title"] == "Kafka for stock events"
    assert "query embedding failed" in index.last_error


async def test_dimension_mismatch_is_reported(engine):
    index = SemanticIndex(provider=FakeProvider(dims=384))
    worker = EmbeddingWorker(engine, index)
    assert await worker.setup() is False
    assert index.ready is False
    assert "EMBED_DIMS=384" in index.last_error


async def test_access_rules_apply_to_vector_side(smemory, semantic, world):
    _, worker, _ = semantic
    adm, alpha_only = world["callers"]["admin"], world["callers"]["alpha_only"]
    await smemory.create_entry(adm, "decision", "Lager events via Kafka", "", project="beta")
    await drain(worker)
    assert (await smemory.search(adm, "inventory broker", match="any"))["count"] == 1
    assert (await smemory.search(alpha_only, "inventory broker", match="any"))["count"] == 0


# ---- ask -----------------------------------------------------------------------------


@pytest.fixture
def asker(smemory) -> AskService:
    return AskService(smemory)


async def test_ask_not_found(asker, world):
    result = await asker.ask(world["callers"]["agent_a"], "how do we deploy to production?")
    assert result["found"] is False and result["entries"] == []
    assert "rather than guessing" in result["note"]


async def test_ask_returns_full_entries_and_links(asker, smemory, semantic, world):
    _, worker, _ = semantic
    a = world["callers"]["agent_a"]
    req = await smemory.create_entry(a, "requirement", "Book goods into the warehouse", "Scan, check quantity, store")
    long_body = "Implemented the Wareneingang flow. " + "Details. " * 50
    await smemory.create_entry(a, "change", "Wareneingang booking", long_body, implements=[req["id"]])
    await drain(worker)

    result = await asker.ask(a, "how does Wareneingang booking work?")
    assert result["found"] is True and result["semantic"] is True
    main = {e["title"]: e for e in result["entries"]}
    assert main["Wareneingang booking"]["body"] == long_body  # full text, not a snippet
    linked_titles = [e["title"] for e in result["linked"]] + list(main)
    assert "Book goods into the warehouse" in linked_titles

    no_hops = await asker.ask(a, "how does Wareneingang booking work?", hops=0, max_entries=1)
    assert no_hops["linked"] == []


async def test_ask_resolves_superseded_decisions(asker, smemory, semantic, world):
    _, worker, _ = semantic
    a = world["callers"]["agent_a"]
    old = await smemory.create_entry(a, "decision", "Robot API uses REST polling", "Poll every 5 s")
    mid = await smemory.create_entry(a, "decision", "Robot API uses webhooks", "Push instead", supersedes=old["id"])
    new = await smemory.create_entry(a, "decision", "Robot API uses Kafka events", "Async", supersedes=mid["id"])
    await drain(worker)

    result = await asker.ask(a, "REST polling for the robot API?", max_entries=1, hops=0)
    first = result["entries"][0]
    assert first["id"] == old["id"] and first["status"] == "superseded"
    assert new["id"] in first["warning"]
    assert [e["id"] for e in result["linked"]] == [new["id"]]


async def test_ask_searches_archive_last(asker, smemory, semantic, world, engine):
    _, worker, _ = semantic
    a = world["callers"]["agent_a"]
    e = await smemory.create_entry(a, "change", "Moved invoices to Postgres", "From MySQL")
    await drain(worker)
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE entries SET archived_at = now() WHERE id = :id"), {"id": e["id"]})
    result = await asker.ask(a, "where are invoices stored?")
    assert result["found"] is True and result["from_archive"] is True
    assert "archived" in result["note"]


async def test_ask_budget_cuts_linked_first(asker, smemory, semantic, world):
    _, worker, _ = semantic
    a = world["callers"]["agent_a"]
    req = await smemory.create_entry(a, "requirement", "Receipts must be idempotent", "r" * 2000)
    await smemory.create_entry(a, "change", "Idempotent receipts", "c" * 2000, implements=[req["id"]])
    await drain(worker)
    result = await asker.ask(a, "idempotent receipts", max_entries=1, budget=3000)
    assert len(json.dumps(result)) <= 3500
    assert result["entries"][0]["title"] in {"Idempotent receipts", "Receipts must be idempotent"}
    assert "shortened" in result["note"]


async def test_ask_without_semantic_search(memory, world):
    a = world["callers"]["agent_a"]
    await memory.create_entry(a, "decision", "Kafka for stock events", "")
    result = await AskService(memory).ask(a, "kafka stock")
    assert result["found"] is True and result["semantic"] is False
    assert "keyword" in result["note"]


# ---- providers over HTTP (mocked) --------------------------------------------------------


async def test_ollama_provider_pulls_missing_model_then_embeds():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "other:latest", "model": "other:latest"}]})
        if request.url.path == "/api/pull":
            assert json.loads(request.content) == {"model": "qwen3-embedding:0.6b", "stream": False}
            return httpx.Response(200, json={"status": "success"})
        if request.url.path == "/api/embed":
            body = json.loads(request.content)
            return httpx.Response(200, json={"embeddings": [[0.1, 0.2]] * len(body["input"])})
        return httpx.Response(404)

    provider = OllamaProvider("http://ollama:11434", "qwen3-embedding:0.6b", 2,
                              query_prefix="Query: ", transport=httpx.MockTransport(handler))
    await provider.prepare()
    assert await provider.embed(["a", "b"]) == [[0.1, 0.2], [0.1, 0.2]]
    assert await provider.embed_query("x") == [0.1, 0.2]
    assert [p for _, p in seen] == ["/api/tags", "/api/pull", "/api/embed", "/api/embed"]
    await provider.aclose()


async def test_ollama_provider_skips_pull_when_present():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/tags"
        return httpx.Response(200, json={"models": [{"name": "qwen3-embedding:0.6b", "model": "qwen3-embedding:0.6b"}]})

    provider = OllamaProvider("http://ollama:11434", "qwen3-embedding:0.6b", 2, transport=httpx.MockTransport(handler))
    await provider.prepare()
    await provider.aclose()


async def test_openai_compatible_provider_orders_by_index():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer secret"
        assert request.url.path == "/v1/embeddings"
        return httpx.Response(200, json={"data": [{"index": 1, "embedding": [2.0]}, {"index": 0, "embedding": [1.0]}]})

    provider = OpenAICompatibleProvider("https://api.example.com/v1", "m", 1, api_key="secret",
                                        transport=httpx.MockTransport(handler))
    assert await provider.embed(["first", "second"]) == [[1.0], [2.0]]
    await provider.aclose()


async def test_rebuild_table_changes_dimensions(engine):
    from hivemind.service.embeddings import rebuild_table, table_dims

    await rebuild_table(engine, 384)
    assert await table_dims(engine) == 384
    await rebuild_table(engine, 1024)
    assert await table_dims(engine) == 1024
