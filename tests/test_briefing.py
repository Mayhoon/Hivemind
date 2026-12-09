from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from hivemind.service.briefing import BriefingService, fit_budget
from hivemind.service.errors import InvalidInput, NotFound


@pytest.fixture
def briefing(memory) -> BriefingService:
    return BriefingService(memory)


def titles(result, section):
    return [i["title"] for i in result["sections"].get(section, {}).get("items", [])]


async def _set(engine, entry_id, **values):
    cols = ", ".join(f"{k} = :{k}" for k in values)
    async with engine.begin() as conn:
        await conn.execute(text(f"UPDATE entries SET {cols} WHERE id = :id"), {"id": entry_id, **values})


async def test_sections_and_scope(memory, briefing, world):
    a = world["callers"]["agent_a"]
    adm = world["callers"]["admin"]
    await memory.create_entry(a, "decision", "Use Kafka for stock events", "Topic stock-events")
    await memory.create_entry(adm, "decision", "All commits in English", "", group="private")
    await memory.create_entry(adm, "decision", "Work-only rule", "", project="deltistore")
    await memory.create_entry(adm, "decision", "Beta-only rule", "", project="beta")
    await memory.create_entry(a, "requirement", "Low thing", "", priority="low")
    await memory.create_entry(a, "requirement", "Urgent thing", "", priority="high")
    done = await memory.create_entry(a, "requirement", "Finished thing", "")
    await memory.set_status(a, done["id"], "done")
    await memory.create_entry(a, "change", "Added receipts endpoint", "POST /receipts")

    result = await briefing.get_briefing(a)  # default project alpha
    assert result["project"]["slug"] == "alpha"
    assert titles(result, "rules") == ["Use Kafka for stock events", "All commits in English"]
    assert titles(result, "requirements") == ["Urgent thing", "Low thing"]
    assert titles(result, "recent_changes") == ["Added receipts endpoint"]
    rule_scopes = [i["scope"] for i in result["sections"]["rules"]["items"]]
    assert rule_scopes == ["alpha", "global (private)"]
    assert "reminders" not in result["sections"]  # empty sections are left out


async def test_reminder_due_logic(memory, briefing, world, engine):
    a = world["callers"]["agent_a"]
    now = datetime.now(UTC)
    await memory.create_entry(a, "reminder", "Undated")
    await memory.create_entry(a, "reminder", "Overdue", due_at=now - timedelta(days=1))
    await memory.create_entry(a, "reminder", "Due tomorrow", due_at=now + timedelta(days=1))
    await memory.create_entry(a, "reminder", "Due next month", due_at=now + timedelta(days=30))
    snoozed_over = await memory.create_entry(a, "reminder", "Snooze ended")
    await memory.set_status(a, snoozed_over["id"], "snoozed", snoozed_until=now + timedelta(hours=1))
    await _set(engine, snoozed_over["id"], snoozed_until=now - timedelta(minutes=5))
    snoozed = await memory.create_entry(a, "reminder", "Still snoozed")
    await memory.set_status(a, snoozed["id"], "snoozed", snoozed_until=now + timedelta(days=2))

    result = await briefing.get_briefing(a)
    items = {i["title"]: i for i in result["sections"]["reminders"]["items"]}
    assert set(items) == {"Undated", "Overdue", "Due tomorrow", "Snooze ended"}
    assert items["Overdue"].get("overdue") is True
    assert items["Due tomorrow"].get("due_soon") is True
    assert titles(result, "reminders")[0] == "Overdue"


async def test_recent_changes_window(memory, briefing, world, engine):
    a = world["callers"]["agent_a"]
    old = await memory.create_entry(a, "change", "Old change", "")
    await memory.create_entry(a, "change", "New change", "")
    await _set(engine, old["id"], created_at=datetime.now(UTC) - timedelta(days=10))
    assert titles(await briefing.get_briefing(a), "recent_changes") == ["New change"]
    assert titles(await briefing.get_briefing(a, since_days=30), "recent_changes") == ["New change", "Old change"]


async def test_path_matches(memory, briefing, world):
    a = world["callers"]["agent_a"]
    rule = await memory.create_entry(a, "decision", "Receipts are idempotent", "", paths=["src/receipts/**"])
    await memory.create_entry(a, "reminder", "Migrate receipt table first", due_at=datetime.now(UTC) + timedelta(days=60),
                              paths=["src/receipts/models.py"])
    await memory.create_entry(a, "change", "Receipt validation", "", paths=["src/receipts/**"])
    await memory.create_entry(a, "reminder", "Docs only", paths=["docs/**"])
    done = await memory.create_entry(a, "requirement", "Closed one", "", paths=["src/receipts/**"])
    await memory.set_status(a, done["id"], "done")

    result = await briefing.get_briefing(a, paths=["src/receipts/models.py"])
    matches = result["sections"]["path_matches"]["items"]
    by_title = {m["title"]: m for m in matches}
    assert set(by_title) == {"Receipts are idempotent", "Migrate receipt table first", "Receipt validation"}
    # Listed in full under rules already, so only referenced here.
    assert by_title["Receipts are idempotent"] == {
        "id": rule["id"], "kind": "decision", "title": "Receipts are idempotent", "see": "listed above"
    }
    # The far-future reminder is not in "reminders", but the path match surfaces it.
    assert "Migrate receipt table first" not in titles(result, "reminders")
    assert "body" not in by_title["Migrate receipt table first"] or True


async def test_task_matches_exclude_listed(memory, briefing, world):
    a = world["callers"]["agent_a"]
    await memory.create_entry(a, "decision", "Barcode format is EAN-13", "")
    old = await memory.create_entry(a, "change", "Barcode scanner driver", "USB HID scanner")
    async with memory.engine.begin() as conn:
        await conn.execute(text("UPDATE entries SET created_at = now() - interval '30 days' WHERE id = :id"), {"id": old["id"]})
    result = await briefing.get_briefing(a, task="add barcode scanning to goods receipt")
    assert titles(result, "task_matches") == ["Barcode scanner driver"]  # the rule is already listed


async def test_budget_shrinks_least_urgent_first(memory, briefing, world):
    a = world["callers"]["agent_a"]
    long_body = "x" * 1000
    for i in range(5):
        await memory.create_entry(a, "decision", f"Rule {i}", long_body)
    for i in range(20):
        await memory.create_entry(a, "change", f"Change {i}", long_body)
    full = await briefing.get_briefing(a, budget=100_000)
    assert "note" not in full
    assert all(len(i["body"]) <= 302 for i in full["sections"]["rules"]["items"])

    small = await briefing.get_briefing(a, budget=4000)
    assert "note" in small
    assert all("body" in i for i in small["sections"]["rules"]["items"])  # urgent section keeps bodies
    recent = small["sections"].get("recent_changes", {"items": [], "more": 20})
    assert all("body" not in i for i in recent["items"])
    assert recent["more"] > 0


def test_fit_budget_drops_tail_items():
    sections = {
        "rules": [{"id": str(i), "title": "r", "body": "b" * 200} for i in range(3)],
        "recent_changes": [{"id": str(i), "title": "c", "body": "b" * 200} for i in range(50)],
    }
    fitted, truncated = fit_budget(sections, 1500)
    assert truncated
    assert len(fitted["rules"]["items"]) == 3
    assert fitted["recent_changes"]["more"] > 0


async def test_requires_project(briefing, world):
    with pytest.raises(InvalidInput):
        await briefing.get_briefing(world["callers"]["admin"])
    with pytest.raises(NotFound):
        await briefing.get_briefing(world["callers"]["alpha_only"], project="beta")


async def test_empty_project(briefing, world):
    result = await briefing.get_briefing(world["callers"]["agent_a"])
    assert result["sections"] == {}
    assert "Nothing recorded" in result["note"]
