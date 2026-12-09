from datetime import UTC, datetime, timedelta

import pytest

from hivemind.service.errors import Forbidden, InvalidInput, InvalidStatus, NotFound, VersionConflict


async def test_record_change_uses_default_project(memory, world):
    a = world["callers"]["agent_a"]
    entry = await memory.create_entry(
        a, "change", "Add goods receipt endpoint", "POST /receipts", paths=["src/receipts/**"], tags=["API", " api "]
    )
    assert entry["project"] == "alpha"
    assert entry["group"] == "private"
    assert entry["status"] == "recorded"
    assert entry["tags"] == ["api"]
    assert entry["created_by"] == "agent-a"
    assert entry["version"] == 1


async def test_global_reminder_in_group(memory, world):
    a = world["callers"]["agent_a"]
    entry = await memory.create_entry(a, "reminder", "Rotate the API keys", group="private")
    assert entry["project"] is None and entry["group"] == "private"


async def test_requirement_cannot_be_global(memory, world):
    with pytest.raises(InvalidInput):
        await memory.create_entry(world["callers"]["agent_a"], "requirement", "X", group="private")


async def test_no_project_and_no_default(memory, world):
    with pytest.raises(InvalidInput, match="no default project"):
        await memory.create_entry(world["callers"]["admin"], "change", "X")


async def test_title_must_be_one_line(memory, world):
    with pytest.raises(InvalidInput):
        await memory.create_entry(world["callers"]["agent_a"], "change", "two\nlines")


async def test_reader_cannot_write(memory, world):
    with pytest.raises(Forbidden):
        await memory.create_entry(world["callers"]["reader"], "change", "X", project="alpha")


async def test_edit_rights(memory, world):
    a, b, adm = (world["callers"][k] for k in ("agent_a", "agent_b", "admin"))
    entry = await memory.create_entry(a, "requirement", "Validate EAN codes", "Reject invalid check digits")

    with pytest.raises(Forbidden):
        await memory.update_entry(b, entry["id"], 1, {"title": "Hijacked"})

    # Another agent may still change status and add notes.
    updated = await memory.set_status(b, entry["id"], "in_progress", note="Picking this up")
    assert updated["status"] == "in_progress"
    assert "Picking this up" in updated["body"] and "agent-b" in updated["body"]
    assert updated["version"] == 2

    # The owner edits with the current version; admin can edit anything.
    owned = await memory.update_entry(a, entry["id"], 2, {"priority": "high"})
    assert owned["priority"] == "high" and owned["version"] == 3
    admin_edit = await memory.update_entry(adm, entry["id"], 3, {"title": "Validate EAN-13 codes"})
    assert admin_edit["title"] == "Validate EAN-13 codes"


async def test_version_conflict(memory, world):
    a = world["callers"]["agent_a"]
    entry = await memory.create_entry(a, "change", "First", "body")
    await memory.update_entry(a, entry["id"], 1, {"body": "second"})
    with pytest.raises(VersionConflict) as info:
        await memory.update_entry(a, entry["id"], 1, {"body": "stale"})
    assert info.value.data["current"]["version"] == 2


async def test_status_rules(memory, world):
    a = world["callers"]["agent_a"]
    rem = await memory.create_entry(a, "reminder", "Check logs")
    with pytest.raises(InvalidStatus):
        await memory.set_status(a, rem["id"], "in_progress")
    with pytest.raises(InvalidInput):
        await memory.set_status(a, rem["id"], "snoozed")
    later = datetime.now(UTC) + timedelta(days=2)
    snoozed = await memory.set_status(a, rem["id"], "snoozed", snoozed_until=later)
    assert snoozed["status"] == "snoozed" and snoozed["snoozed_until"]
    done = await memory.set_status(a, rem["id"], "done")
    assert done["snoozed_until"] is None


async def test_supersede_decision_and_links(memory, world):
    a, b = world["callers"]["agent_a"], world["callers"]["agent_b"]
    old = await memory.create_entry(a, "decision", "Use REST for the robot API", "Simple to debug")
    new = await memory.create_entry(b, "decision", "Use Kafka for robot events", "Async, replayable", supersedes=old["id"])
    old_now = await memory.get_entry(a, old["id"])
    assert old_now["status"] == "superseded"
    assert old_now["links"] == [
        {"direction": "in", "relation": "supersedes", "id": new["id"], "kind": "decision",
         "title": "Use Kafka for robot events", "status": "active"}
    ]
    assert old_now["history"][0]["status"] == "active"


async def test_implements_requires_requirement(memory, world):
    a = world["callers"]["agent_a"]
    req = await memory.create_entry(a, "requirement", "Book goods in", "Scan and store")
    note = await memory.create_entry(a, "reminder", "Not a requirement")
    change = await memory.create_entry(a, "change", "Goods-in booking", "Done", implements=[req["id"]])
    full = await memory.get_entry(a, change["id"])
    assert full["links"][0]["relation"] == "implements" and full["links"][0]["id"] == req["id"]
    with pytest.raises(InvalidInput):
        await memory.create_entry(a, "change", "Bad", "x", implements=[note["id"]])


async def test_link_entries(memory, world):
    a = world["callers"]["agent_a"]
    x = await memory.create_entry(a, "requirement", "Schema migration", "")
    y = await memory.create_entry(a, "requirement", "New endpoint", "")
    link = await memory.link_entries(a, x["id"], y["id"], "blocks")
    assert link["relation"] == "blocks"
    with pytest.raises(InvalidInput):
        await memory.link_entries(a, x["id"], x["id"], "blocks")


async def test_access_limits(memory, world):
    adm, alpha_only, work_only = (world["callers"][k] for k in ("admin", "alpha_only", "work_only"))
    beta_entry = await memory.create_entry(adm, "change", "Beta thing", "", project="beta")
    work_entry = await memory.create_entry(adm, "change", "Work thing", "", project="deltistore")
    private_global = await memory.create_entry(adm, "decision", "Private rule", "", group="private")

    with pytest.raises(NotFound):
        await memory.get_entry(alpha_only, beta_entry["id"])
    with pytest.raises(NotFound):
        await memory.get_entry(alpha_only, work_entry["id"])
    # Globals of the group of an allowed project are visible.
    assert (await memory.get_entry(alpha_only, private_global["id"]))["title"] == "Private rule"

    with pytest.raises(NotFound):
        await memory.get_entry(work_only, private_global["id"])
    assert [p["project"] for p in await memory.list_projects(work_only)] == ["deltistore"]
    assert [p["project"] for p in await memory.list_projects(alpha_only)] == ["alpha"]
    with pytest.raises(NotFound):
        await memory.create_entry(alpha_only, "change", "X", project="beta")


async def test_list_projects_counts(memory, world):
    a = world["callers"]["agent_a"]
    await memory.create_entry(a, "requirement", "R1", "")
    r2 = await memory.create_entry(a, "requirement", "R2", "")
    await memory.set_status(a, r2["id"], "done")
    await memory.create_entry(a, "decision", "D1", "")
    alpha = next(p for p in await memory.list_projects(a) if p["project"] == "alpha")
    assert alpha["open_requirements"] == 1
    assert alpha["active_decisions"] == 1
    assert alpha["is_default"] is True


async def test_search_keyword_and_scope(memory, world):
    adm = world["callers"]["admin"]
    await memory.create_entry(adm, "decision", "Stock events go through Kafka", "Topic stock-events, keyed by SKU",
                              project="alpha")
    await memory.create_entry(adm, "change", "Refactor logging", "Nothing about messaging", project="alpha")
    await memory.create_entry(adm, "decision", "Kafka retention is 7 days", "Global rule", group="private")
    await memory.create_entry(adm, "decision", "Kafka at work", "Other group", project="deltistore")

    result = await memory.search(adm, "kafka", project="alpha")
    titles = [h["title"] for h in result["hits"]]
    assert result["mode"] == "keyword"
    assert "Stock events go through Kafka" in titles
    assert "Kafka retention is 7 days" in titles  # global entry of the same group
    assert "Kafka at work" not in titles  # other group
    assert "Refactor logging" not in titles
    assert all("«" in h["snippet"] or "Kafka" in h["title"] for h in result["hits"])

    only_changes = await memory.search(adm, "", project="alpha", kinds=["change"])
    assert only_changes["mode"] == "filter"
    assert [h["title"] for h in only_changes["hits"]] == ["Refactor logging"]


async def test_search_title_ranks_above_body(memory, world):
    adm = world["callers"]["admin"]
    await memory.create_entry(adm, "change", "Unrelated title", "mentions barcode once", project="alpha")
    await memory.create_entry(adm, "requirement", "Barcode scanner support", "details", project="alpha")
    hits = (await memory.search(adm, "barcode", project="alpha"))["hits"]
    assert hits[0]["title"] == "Barcode scanner support"


async def test_search_prefix_matches(memory, world):
    adm = world["callers"]["admin"]
    await memory.create_entry(adm, "change", "Rename WareneingangService", "Split into two classes", project="alpha")
    await memory.create_entry(adm, "requirement", "Book goods receipts", "Scan and store", project="alpha")
    result = await memory.search(adm, "Wareneingang", project="alpha")
    assert result["mode"] == "keyword"
    assert [h["title"] for h in result["hits"]] == ["Rename WareneingangService"]
    result = await memory.search(adm, "receipt", project="alpha")
    assert [h["title"] for h in result["hits"]] == ["Book goods receipts"]


async def test_search_substring_fallback(memory, world):
    adm = world["callers"]["admin"]
    await memory.create_entry(adm, "change", "Rename WareneingangService", "Split into two classes", project="alpha")
    result = await memory.search(adm, "eingangservice", project="alpha")
    assert result["mode"] == "substring"
    assert result["hits"][0]["title"] == "Rename WareneingangService"


async def test_search_phrase_and_exclusion(memory, world):
    adm = world["callers"]["admin"]
    await memory.create_entry(adm, "decision", "Kafka for stock events", "", project="alpha")
    await memory.create_entry(adm, "decision", "Kafka for order events", "", project="alpha")
    result = await memory.search(adm, '"stock events" OR order', project="alpha")
    assert {h["title"] for h in result["hits"]} == {"Kafka for stock events", "Kafka for order events"}


async def test_search_by_paths(memory, world):
    adm = world["callers"]["admin"]
    await memory.create_entry(adm, "reminder", "Keep receipts idempotent", project="alpha",
                              paths=["src/**/receipts/**"])
    await memory.create_entry(adm, "reminder", "Docs only", project="alpha", paths=["docs/**"])
    await memory.create_entry(adm, "reminder", "No paths", project="alpha")
    result = await memory.search(adm, project="alpha", paths=["src/main/java/receipts/ReceiptService.java"])
    assert [h["title"] for h in result["hits"]] == ["Keep receipts idempotent"]


async def test_search_excludes_archived_by_default(memory, world, engine):
    from sqlalchemy import text

    adm = world["callers"]["admin"]
    e = await memory.create_entry(adm, "change", "Ancient change", "old stuff", project="alpha")
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE entries SET archived_at = now() WHERE id = :id"), {"id": e["id"]})
    assert (await memory.search(adm, "ancient"))["count"] == 0
    assert (await memory.search(adm, "ancient", include_archived=True))["count"] == 1


@pytest.mark.parametrize("glob", ["src/x[", "[z-a]", "!negated", "# comment"])
async def test_invalid_path_glob(memory, world, glob):
    with pytest.raises(InvalidInput):
        await memory.create_entry(world["callers"]["agent_a"], "change", "X", paths=[glob])


async def test_revoked_token(admin, world):
    await admin.revoke_client("agent-a")
    assert await admin.caller_for_token(world["tokens"]["agent_a"]) is None
    assert await admin.caller_for_token("hm_not_a_real_token") is None
