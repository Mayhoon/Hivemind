"""Milestone 4, as rewritten: commits are reported by the client, never fetched."""

from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import text

from conftest import ROOT_CALLER
from mimir.service import Forbidden, InvalidArgument, admin, briefing, commits, entries


def iso(minutes_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


SHA1 = "1" * 8 + "a" * 32
SHA2 = "2" * 8 + "b" * 32
SHA3 = "3" * 8 + "c" * 32


@pytest_asyncio.fixture(scope="module")
async def pushes(engine, world):
    a = world["agent-a"]["caller"]
    async with engine.begin() as conn:
        await admin.create_project(conn, ROOT_CALLER, "pushes", "Pushes")
        mk = lambda kind, title, **kw: entries.create_entry(
            conn, a, kind, title=title, project=kw.pop("project", "pushes"), use_default_project=False, **kw)
        ids = {
            "req": (await mk("requirement", "Stock writes are idempotent", paths=["src/stock/**"]))["id"],
            "glob": (await mk("reminder", "Every SQL migration needs a down step", paths=["**/*.sql"],
                              project=None))["id"],
            "done": (await mk("requirement", "Old and finished", paths=["src/**"], status="done"))["id"],
            "rule": (await mk("decision", "Decisions are not triggered", paths=["src/**"]))["id"],
            # An agent records its change with the short SHA from its terminal, before the push.
            "chg": (await mk("change", "Stock consumer", commits=[SHA1[:7]]))["id"],
        }
        # The entries existed before the commits; one written afterwards must not fire.
        await conn.execute(text("UPDATE entries SET created_at = now() - interval '1 day' WHERE id = ANY(:ids)"),
                           {"ids": list(ids.values())})
        ids["late"] = (await mk("reminder", "Written after the push", paths=["src/stock/**"]))["id"]
        tag = ids["req"].replace("-", "")[:8]
        ids["report"] = await commits.report_commits(conn, a, [
            {"sha": SHA1, "author": "Max", "committed_at": iso(40), "files": ["src/stock/Consumer.java"],
             "message": f"Add the stock consumer\n\nmm:{tag}"},
            {"sha": SHA2, "author": "Max", "committed_at": iso(30),
             "files": ["src/stock/Writer.java", "db/0007_stock.sql"], "message": "Write stock in batches"},
        ], project="pushes", repo="shop", branch="refs/heads/main")
    return ids


async def test_names_from_before_the_rename_still_work(conn, world):
    """Pushed history carries hm:<id> tags, and tokens issued as Hivemind start
    with hm_; both keep working after the rename to Mímir."""
    a = world["agent-a"]["caller"]
    await admin.create_project(conn, ROOT_CALLER, "renamed", "Renamed")
    e = await entries.create_entry(conn, a, "requirement", title="Tagged the old way", project="renamed")
    r = await commits.report_commits(conn, a, [
        {"sha": "6" * 40, "author": "Max", "committed_at": iso(5), "files": [],
         "message": f"Old tag\n\nhm:{e['short_id']}"}], project="renamed")
    assert [l["entry"] for l in r["linked"]] == [e["short_id"]]

    row, token = await admin.create_client(conn, ROOT_CALLER, "old-token", token="hm_" + "x" * 30)
    assert (await admin.client_by_token(conn, token))["id"] == row["id"]
    assert (await admin.create_client(conn, ROOT_CALLER, "new-token"))[1].startswith("mm_")


async def test_report_applies_the_rules(conn, world, pushes):
    r = pushes["report"]
    assert (r["received"], r["new"]) == (2, 2)
    short = lambda i: i.replace("-", "")[:8]
    # Rule 2: the tag links commit 1 to the requirement...
    assert [(l["entry"], l["sha"]) for l in r["linked"]] == [(short(pushes["req"]), SHA1[:10])]
    # ...and rule 3 triggers it through commit 2 only; the tagging commit's author already knew.
    trig = {(t["entry"], t["sha"], t["path"]) for t in r["triggered"]}
    assert trig == {(short(pushes["req"]), SHA2[:10], "src/stock/Writer.java"),
                    (short(pushes["glob"]), SHA2[:10], "db/0007_stock.sql")}   # a global entry too

    # Rule 1: the short SHA recorded before the push is now the full one.
    chg = await entries.get_entry(conn, world["agent-a"]["caller"], pushes["chg"])
    assert chg["commits"][0]["sha"] == SHA1[:10] and chg["commits"][0]["message"].startswith("Add the stock")


async def test_reporting_twice_changes_nothing(conn, world, pushes):
    again = await commits.report_commits(conn, world["agent-a"]["caller"], [
        {"sha": SHA2, "committed_at": iso(30), "files": ["src/stock/Writer.java"], "message": "x"}],
        project="pushes")
    assert again["new"] == 0 and again["triggered"] == [] and again["linked"] == []


async def test_briefing_shows_the_trigger_until_someone_acts(conn, world, pushes):
    a = world["agent-a"]["caller"]
    b = await briefing.get_briefing(conn, a, "pushes")
    trig = b[b.index("## Triggered by a commit"):b.index("## Rules")]
    assert "Stock writes are idempotent" in trig
    assert f"commit {SHA2[:10]} touched src/stock/Writer.java" in trig and "Write stock in batches" in trig

    await entries.set_status(conn, world["agent-b"]["caller"], pushes["req"], "in_progress",
                             note="Looking at the batch writer.")
    b = await briefing.get_briefing(conn, a, "pushes")
    assert "Stock writes are idempotent" not in b.split("## Rules")[0]


async def test_recent_commits(conn, world, pushes):
    a = world["agent-a"]["caller"]
    every = await commits.recent_commits(conn, a, "pushes")
    assert [c["sha"] for c in every] == [SHA2[:10], SHA1[:10]]
    assert every[0]["repo"] == "shop" and every[0]["branch"] == "main" and every[0]["reported_by"] == "agent-a"
    assert any(e.get("triggered_by") == "db/0007_stock.sql" for e in every[0]["entries"])

    unlinked = await commits.recent_commits(conn, a, "pushes", unlinked_only=True)
    assert [c["sha"] for c in unlinked] == [SHA2[:10]]          # commit 1 belongs to a change
    assert [c["sha"] for c in await commits.recent_commits(conn, a, "pushes", path="db/**")] == [SHA2[:10]]


async def test_suggestions_offer_and_link(conn, world, pushes):
    a = world["agent-a"]["caller"]
    s = await entries.create_entry(conn, a, "change", title="Batch writer", paths=["src/stock/**"],
                                   project="pushes", use_default_project=False)
    assert [c["sha"] for c in s["suggested_commits"]] == [SHA2[:10]]   # commit 1 is claimed
    assert s["suggested_commits"][0]["matching_files"] == ["src/stock/Writer.java"]
    await commits.link_commit(conn, a, s["id"], SHA2[:8])
    after = await entries.get_entry(conn, a, s["id"])
    assert after["commits"][0]["sha"] == SHA2[:10] and "suggested_commits" not in after

    # A change made long after a commit gets no suggestion.
    await conn.execute(text("UPDATE commits SET committed_at = now() - interval '1 day' WHERE sha = :s"),
                       {"s": SHA2})
    late = await entries.create_entry(conn, a, "change", title="Unrelated", paths=["src/stock/**"],
                                      project="pushes", use_default_project=False)
    assert "suggested_commits" not in late


async def test_short_sha_resolves_at_record_time(conn, world, pushes):
    e = await entries.create_entry(conn, world["agent-a"]["caller"], "change", title="Late record",
                                   project="pushes", commits=[SHA2[:7]], use_default_project=False)
    assert e["commits"][0]["sha"] == SHA2[:10] and e["commits"][0]["message"]


async def test_report_validation(conn, world, pushes):
    a = world["agent-a"]["caller"]
    with pytest.raises(InvalidArgument):
        await commits.report_commits(conn, a, [{"sha": "abc1234", "committed_at": iso(1)}], project="pushes")
    with pytest.raises(InvalidArgument):
        await commits.report_commits(conn, a, [{"sha": SHA3}], project="pushes")
    with pytest.raises(Forbidden):
        await commits.report_commits(conn, world["reader"]["caller"], [], project="pushes")


def test_parse_git_log():
    raw = ("\x1e" + SHA1 + "\x1fMax\x1f2026-12-09T10:00:00+01:00\x1fSubject\n\nBody with \"quotes\"\n\x1f\n\n"
           "src/a.py\nsrc/b c.py\n"
           "\x1e" + SHA2 + "\x1fMax\x1f2026-12-09T11:00:00+01:00\x1fMerge\x1f\n")
    out = commits.parse_git_log(raw)
    assert [c["sha"] for c in out] == [SHA1, SHA2]
    assert out[0]["message"] == 'Subject\n\nBody with "quotes"' and out[0]["files"] == ["src/a.py", "src/b c.py"]
    assert out[1]["files"] == []
    with pytest.raises(InvalidArgument):
        commits.parse_git_log("\x1enot\x1fenough")
