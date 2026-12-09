"""The service layer: the rules both the MCP tools and the web UI rely on."""

import pytest

from hivemind.service import Forbidden, InvalidArgument, InvalidStatus, NotFound, VersionConflict, entries


async def test_kinds_statuses_and_default_project(conn, world):
    a = world["agent-a"]["caller"]
    ch = await entries.create_entry(conn, a, "change", title="Add stock event consumer",
                                    body="Consumes `StockChanged` from Kafka.", paths=["src/stock/**"])
    assert ch["status"] == "recorded" and ch["project"] == "deltistore" and ch["author"] == "agent-a"
    req = await entries.create_entry(conn, a, "requirement", title="Stock events are idempotent", body="", priority="high")
    assert req["status"] == "open" and req["priority"] == "high"
    rem = await entries.create_entry(conn, a, "reminder", title="Rotate the Kafka creds", use_default_project=False)
    assert rem["project"] is None          # no project = global
    dec = await entries.create_entry(conn, a, "decision", title="Stock events go through Kafka",
                                     body="Not REST polling: ordering matters.", project="deltistore")
    assert dec["status"] == "active" and dec["history"][0]["version"] == 1

    with pytest.raises(InvalidStatus):
        await entries.set_status(conn, a, req["id"], "superseded")
    with pytest.raises(InvalidArgument):
        await entries.create_entry(conn, a, "change", title="two\nlines")


async def test_edit_rights_and_versions(conn, world):
    a, b = world["agent-a"]["caller"], world["agent-b"]["caller"]
    e = await entries.create_entry(conn, a, "requirement", title="Retry failed imports", body="Three times.")

    # The author edits; a stale version is a conflict carrying the current entry.
    e2 = await entries.update_entry(conn, a, e["short_id"], e["version"], body="Five times.")
    assert e2["version"] == 2 and e2["body"] == "Five times."
    with pytest.raises(VersionConflict) as exc:
        await entries.update_entry(conn, a, e["id"], 1, body="stale")
    assert exc.value.data["current"]["version"] == 2

    # Another agent may not edit it, but may set the status with a note.
    with pytest.raises(Forbidden):
        await entries.update_entry(conn, b, e["id"], 2, body="hijack")
    e3 = await entries.set_status(conn, b, e["id"], "in_progress", note="Picking this up.")
    assert e3["status"] == "in_progress" and "**agent-b**" in e3["body"] and "Picking this up." in e3["body"]
    assert [h["version"] for h in e3["history"]] == [3, 2, 1]
    assert e3["history"][0]["changed_by"] == "agent-b"

    # Read-only clients write nothing.
    with pytest.raises(Forbidden):
        await entries.create_entry(conn, world["reader"]["caller"], "reminder", title="x")


async def test_supersedes_and_links(conn, world):
    a = world["agent-a"]["caller"]
    old = await entries.create_entry(conn, a, "decision", title="Any agent may edit any entry", project="hivemind")
    new = await entries.create_entry(conn, a, "decision", title="Agents edit only their own entries",
                                     project="hivemind", supersedes=[old["short_id"]])
    assert (await entries.get_entry(conn, a, old["id"]))["status"] == "superseded"
    assert new["links"][0]["relation"] == "supersedes" and new["links"][0]["id"] == old["id"]
    back = await entries.get_entry(conn, a, old["id"])
    assert back["links"][0]["direction"] == "in"

    req = await entries.create_entry(conn, a, "requirement", title="Ownership check", project="hivemind")
    ch = await entries.create_entry(conn, a, "change", title="Enforce ownership in update_entry",
                                    project="hivemind", implements=[req["id"]], commits=["3f2a1bd"])
    assert ch["links"][0]["relation"] == "implements"
    assert ch["commits"][0]["sha"] == "3f2a1bd" and ch["commits"][0]["source"] == "manual"
    with pytest.raises(InvalidArgument):
        await entries.link_entries(conn, a, ch["id"], req["id"], "supersedes")


async def test_keyword_search(conn, world):
    a = world["agent-a"]["caller"]
    await entries.create_entry(conn, a, "change", title="Refactor WareneingangService",
                               body="Splits the goods receipt booking.", tags=["wareneingang"])
    await entries.create_entry(conn, a, "decision", title="Ticket DS-1234: receipts are booked nightly",
                               body="Der Wareneingang wird nachts gebucht.")

    # Prefix: a word finds longer identifiers and plurals.
    r = await entries.search(conn, a, "Wareneingang")
    assert r["total"] == 2 and r["match"] == "all"
    assert (await entries.search(conn, a, "receipt"))["total"] >= 2
    # Exact identifiers, ticket ids.
    assert (await entries.search(conn, a, "DS-1234"))["hits"][0]["title"].startswith("Ticket DS-1234")
    # Plain-language questions fall back to any-word matching until vectors exist.
    r = await entries.search(conn, a, "why are receipts booked at night?")
    assert r["match"] == "any" and r["total"] >= 1
    # Filters.
    assert (await entries.search(conn, a, "", tags=["wareneingang"]))["total"] == 1
    assert all(h["kind"] == "decision" for h in (await entries.search(conn, a, "", kinds=["decision"]))["hits"])
    hits = (await entries.search(conn, a, "", project="deltistore", paths=["src/stock/consumer/Main.java"]))["hits"]
    assert [h["title"] for h in hits] == ["Add stock event consumer"]
    assert (await entries.search(conn, a, "", project="deltistore", paths=["README.md"]))["total"] == 0


async def test_project_allow_list(conn, world):
    a, limited = world["agent-a"]["caller"], world["hm-only"]["caller"]
    secret = await entries.create_entry(conn, a, "decision", title="Deltistore-only rule", project="deltistore")
    with pytest.raises(NotFound):
        await entries.get_entry(conn, limited, secret["id"])
    with pytest.raises(NotFound):
        await entries.create_entry(conn, limited, "change", title="x", project="deltistore")
    assert "deltistore" not in [p["slug"] for p in await entries.list_projects(conn, limited)]
    assert all(h["project"] in ("hivemind", None) for h in (await entries.search(conn, limited, ""))["hits"])


async def test_short_ids(conn, world):
    a = world["agent-a"]["caller"]
    e = await entries.create_entry(conn, a, "reminder", title="Short ids resolve", use_default_project=False)
    assert (await entries.get_entry(conn, a, e["short_id"]))["id"] == e["id"]
    with pytest.raises(NotFound):
        await entries.get_entry(conn, a, "zzzz")


async def test_board(conn, world):
    a = world["agent-a"]["caller"]
    await entries.create_entry(conn, a, "reminder", title="Due yesterday", due_at="2020-01-01",
                               project="deltistore", use_default_project=False)
    sections = {s["key"]: s for s in await entries.board(conn, a, project="deltistore")}
    assert any(i["title"] == "Due yesterday" and "overdue" in i["flags"] for i in sections["attention"]["items"])
    assert "decisions" in sections and "changes" in sections
