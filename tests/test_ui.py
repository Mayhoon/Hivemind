"""Milestone 5: history restore, trash, archive, the overview's numbers,
dismissed suggestions, and the screens that show them."""

from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import text

from conftest import ADMIN_TOKEN, ROOT_CALLER
from hivemind.service import Forbidden, InvalidArgument, NotFound, admin, commits, entries, retention
from test_http import server  # noqa: F401  (the module-scoped server fixture)


async def _admin(conn):
    row = await admin.client_by_token(conn, ADMIN_TOKEN)
    return await admin.caller_for_client(conn, row["id"])


async def test_restore_an_earlier_version(conn, world):
    a = world["agent-a"]["caller"]
    e = await entries.create_entry(conn, a, "reminder", title="First title", body="one\ntwo",
                                   project="webshop", use_default_project=False)
    e = await entries.update_entry(conn, a, e["id"], e["version"], title="Second title", body="one\nTWO")
    e = await entries.set_status(conn, a, e["id"], "done")
    assert e["version"] == 3

    back = await entries.restore_version(conn, a, e["id"], 1)
    # A new version, not a rewind: the history keeps all four.
    assert back["version"] == 4 and back["title"] == "First title" and back["body"] == "one\ntwo"
    assert back["status"] == "open"
    assert [h["version"] for h in (await entries.get_entry(conn, a, e["id"], history=10))["history"]] == [4, 3, 2, 1]

    with pytest.raises(NotFound):
        await entries.restore_version(conn, a, e["id"], 99)
    with pytest.raises(Forbidden):          # someone else's entry, no admin scope
        await entries.restore_version(conn, world["agent-b"]["caller"], e["id"], 2)


async def test_trash_and_undo(conn, world):
    a = world["agent-a"]["caller"]
    me = await _admin(conn)
    e = await entries.create_entry(conn, a, "decision", title="Deleted then restored",
                                   project="webshop", use_default_project=False)
    await entries.delete_entry(conn, me, e["id"])
    with pytest.raises(NotFound):
        await entries.get_entry(conn, a, e["id"])
    assert e["short_id"] in [t["short_id"] for t in await retention.trash(conn, me, "webshop")]
    with pytest.raises(Forbidden):
        await retention.restore_deleted(conn, a, e["id"])

    await retention.restore_deleted(conn, me, e["short_id"])
    assert (await entries.get_entry(conn, a, e["id"]))["title"] == "Deleted then restored"

    # Past 30 days the maintenance job removes it for good.
    await entries.delete_entry(conn, me, e["id"])
    await conn.execute(text("UPDATE entries SET deleted_at = now() - interval '31 days' WHERE id = :i"), {"i": e["id"]})
    assert await retention.purge_trash(conn) >= 1
    assert (await conn.execute(text("SELECT 1 FROM entries WHERE id = :i"), {"i": e["id"]})).first() is None


async def test_archive_rules(conn, world):
    a = world["agent-a"]["caller"]
    me = await _admin(conn)
    mk = lambda kind, title, **kw: entries.create_entry(conn, a, kind, title=title, project="webshop",
                                                         use_default_project=False, **kw)
    old_change = await mk("change", "Old change, nothing open")
    kept_change = await mk("change", "Old change implementing open work")
    open_req = await mk("requirement", "Still open")
    await entries.link_entries(conn, a, kept_change["id"], open_req["id"], "implements")
    closed = await mk("reminder", "Closed long ago")
    await entries.set_status(conn, a, closed["id"], "done")
    ids = [old_change["id"], kept_change["id"], open_req["id"], closed["id"]]
    await conn.execute(text("""UPDATE entries SET created_at = now() - interval '200 days',
                                                   updated_at = now() - interval '200 days' WHERE id = ANY(:i)"""),
                       {"i": ids})

    await retention.archive_old(conn, days=180)
    state = {r[0]: r[1] for r in (await conn.execute(
        text("SELECT id::text, archived_at IS NOT NULL FROM entries WHERE id = ANY(:i)"), {"i": ids})).all()}
    assert state == {old_change["id"]: True, kept_change["id"]: False, open_req["id"]: False, closed["id"]: True}

    # Archived entries are their own view, and restoring keeps them out for another period.
    found = await entries.search(conn, a, "", project="webshop", archived_only=True, limit=200)
    assert {old_change["id"], closed["id"]} <= {h["id"] for h in found["hits"]}
    await retention.restore_archived(conn, me, closed["id"])
    await retention.archive_old(conn, days=180)
    assert (await entries.get_entry(conn, a, closed["id"]))["archived_at"] is None


async def test_summary_counts(conn, world):
    a = world["agent-a"]["caller"]
    await admin.create_project(conn, ROOT_CALLER, "summary", "Summary")
    mk = lambda kind, title, **kw: entries.create_entry(conn, a, kind, title=title, project="summary",
                                                         use_default_project=False, **kw)
    now = datetime.now(timezone.utc)
    await mk("requirement", "High one", priority="high")
    await mk("requirement", "Normal one")
    await mk("reminder", "Overdue", due_at=(now - timedelta(days=1)).isoformat())
    await mk("reminder", "Soon", due_at=(now + timedelta(days=1)).isoformat())
    await mk("decision", "A rule")
    await mk("change", "Did a thing")
    row = next(r for r in await entries.summary(conn, a) if r["slug"] == "summary")
    assert (row["requirements"], row["requirements_high"], row["reminders"], row["overdue"], row["due_soon"],
            row["decisions"], row["changes_week"]) == (2, 1, 2, 1, 1, 1, 1)


async def test_a_dismissed_suggestion_is_not_offered_again(conn, world):
    a = world["agent-a"]["caller"]
    await admin.create_project(conn, ROOT_CALLER, "dismiss", "Dismiss")
    sha = "4" * 8 + "d" * 32
    await commits.report_commits(conn, a, [{"sha": sha, "author": "x", "message": "Touch the writer",
                                            "committed_at": datetime.now(timezone.utc).isoformat(),
                                            "files": ["src/writer.py"]}], project="dismiss")
    e = await entries.create_entry(conn, a, "change", title="Writer change", paths=["src/writer.py"],
                                   project="dismiss", use_default_project=False)
    assert [s["entry"]["id"] for s in await commits.open_suggestions(conn, a, "dismiss")] == [e["short_id"]]
    await commits.dismiss_suggestion(conn, a, e["id"], sha)
    assert "suggested_commits" not in await entries.get_entry(conn, a, e["id"])
    assert await commits.open_suggestions(conn, a, "dismiss") == []


async def test_agents_create_their_project(conn, world):
    row, _ = await admin.create_client(conn, ROOT_CALLER, "fresh-agent", scopes=("read", "write"))
    fresh = await admin.caller_for_client(conn, row["id"])

    # No default project: a change without one is refused, and the error says what to do.
    with pytest.raises(InvalidArgument, match="create_project"):
        await entries.create_entry(conn, fresh, "change", title="Where does this go?")

    made = await admin.ensure_project(conn, fresh, "New-Repo", name="New repo")
    assert made == {"slug": "new-repo", "name": "New repo", "description": "", "created": True}
    again = await admin.ensure_project(conn, fresh, "new-repo")
    assert again["created"] is False and again["name"] == "New repo"
    e = await entries.create_entry(conn, fresh, "change", title="First change", project="new-repo")
    assert e["project"] == "new-repo"

    with pytest.raises(InvalidArgument):
        await admin.ensure_project(conn, fresh, "global")
    with pytest.raises(Forbidden):                       # read-only token
        await admin.ensure_project(conn, world["reader"]["caller"], "another")
    with pytest.raises(Forbidden):                       # limited to certain projects
        await admin.ensure_project(conn, world["hm-only"]["caller"], "another")


async def test_screens(server, world):  # noqa: F811
    with httpx.Client(base_url=server, follow_redirects=False) as web:
        assert web.post("/login", data={"token": ADMIN_TOKEN}).status_code == 303
        hx = {"HX-Request": "true", "Origin": server}

        assert web.get("/").headers["location"] == "/overview"
        page = web.get("/overview")
        assert page.status_code == 200 and "Open requirements" in page.text and "Quick add" in page.text
        assert web.get("/overview?project=hivemind").status_code == 200

        # Quick add lands on the new entry.
        r = web.post("/overview/add", data={"kind": "reminder", "title": "Quick one", "project": "hivemind",
                                            "priority": "normal"}, headers={"Origin": server})
        assert r.status_code == 303 and r.headers["location"].startswith("/entries/")
        sid = r.headers["location"].split("/")[2].split("?")[0]
        bad = web.post("/overview/add", data={"kind": "reminder", "title": ""}, headers={"Origin": server})
        assert "error=" in bad.headers["location"]

        # Edit, then diff and restore through the history.
        entry = web.get(f"/entries/{sid}/edit", headers=hx)
        assert entry.status_code == 200
        web.post(f"/entries/{sid}", data={"title": "Quick one, renamed", "body": "new line", "version": "1",
                                          "status": "open", "priority": "normal"}, headers=hx)
        diff = web.get(f"/entries/{sid}/diff/2", headers=hx)
        assert "Quick one, renamed" in diff.text and "new line" in diff.text and "Restore" not in diff.text
        assert "Restore v1" in web.get(f"/entries/{sid}/diff/1", headers=hx).text
        r = web.post(f"/entries/{sid}/restore", data={"version": "1"}, headers=hx)
        assert r.status_code == 200 and "<h1" in r.text and ">Quick one<" in r.text

        # Linking by short id from the detail pane; a bad id is shown, not dropped.
        other = web.post("/overview/add", data={"kind": "decision", "title": "Linked rule", "project": "hivemind"},
                         headers={"Origin": server}).headers["location"].split("/")[2].split("?")[0]
        r = web.post(f"/entries/{sid}/links", data={"relation": "relates_to", "target": other}, headers=hx)
        assert "Linked rule" in r.text
        r = web.post(f"/entries/{sid}/links", data={"relation": "relates_to", "target": "ffffffff"}, headers=hx)
        assert r.status_code == 200 and "no entry" in r.text

        # Delete with undo.
        r = web.post(f"/entries/{sid}/delete", headers=hx)
        assert "Undo" in r.text
        r = web.post(f"/trash/{sid}/restore", headers={**hx, "HX-Target": "detail"})
        assert r.status_code == 200 and "Quick one" in r.text

        # Filters: path, sort, archived.
        assert web.get("/entries?project=hivemind&sort=priority").status_code == 200
        assert web.get("/entries?project=hivemind&path=src/x.py").status_code == 200
        assert "archived result" in web.get("/entries?project=hivemind&state=archived").text

        settings = web.get("/projects/hivemind/settings")
        assert settings.status_code == 200 and "pre-push" in settings.text and "Trash" in settings.text
        r = web.post("/projects/hivemind/settings", data={"name": "Hivemind!", "description": "memory"},
                     headers={"Origin": server})
        assert "Saved." in r.text and 'value="Hivemind!"' in r.text
        assert web.get("/projects/nope/settings").status_code == 404

        # htmx comes from the app, not a CDN.
        assert '<script src="/static/htmx.min.js">' in web.get("/overview").text
        js = web.get("/static/htmx.min.js")
        assert js.status_code == 200 and 'version:"2.0.11"' in js.text

        # A global entry's trash is on the Overview: it has no project settings page.
        g = web.post("/overview/add", data={"kind": "decision", "title": "Global and deleted", "project": ""},
                     headers={"Origin": server}).headers["location"].split("/")[2].split("?")[0]
        web.post(f"/entries/{g}/delete", headers=hx)
        assert "Global and deleted" in web.get("/overview?project=global").text
        assert "Global and deleted" in web.get("/overview").text           # every project's trash
        assert "Global and deleted" not in web.get("/overview?project=hivemind").text
        r = web.post(f"/trash/{g}/restore?back=%2Foverview%3Fproject%3Dglobal", headers={"Origin": server})
        assert r.status_code == 303 and r.headers["location"] == "/overview?project=global"
        assert web.get(f"/entries/{g}", headers=hx).status_code == 200
        assert web.get("/commits?project=hivemind").status_code == 200
