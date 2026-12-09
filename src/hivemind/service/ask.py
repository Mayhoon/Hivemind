"""ask: everything an agent needs to answer a question, in one call.

The server does not write the answer; the calling agent does, from what this
returns (spec, The ask tool). So the job is retrieval with a conscience:

1. Hybrid search; keep the top max_entries hits that pass a minimum score.
2. Return each hit in full.
3. Follow links `hops` steps out (at most 2), and always to the current
   decision at the end of a supersedes chain.
4. Attach every returned entry's commits.
5. Mark superseded and rejected entries so an outdated decision is not
   taken as current.

When nothing passes, found is false and no entries come back, so the agent
says it does not know instead of answering from the nearest noise. Archived
entries are searched only when nothing current passes.

What "passes" means: RRF scores are ranks, not relevance, so the minimum
score is decided per side. A keyword hit passes when it matched every word,
or a literal substring; in keyword-only mode an any-word hit passes when it
holds at least half of the question's meaningful words. A vector hit passes
at EMBED_MIN_SIMILARITY cosine similarity (default 0.5, to be tuned on the
real model).
"""

from __future__ import annotations

import json
from typing import Iterable

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from .. import embeddings
from .entries import COLS, FROM, Retrieval, _coverage, _filters, _iso, _retrieve, _visibility, entry_dict, \
    meaningful_words, short_id
from .errors import InvalidArgument
from .model import Caller

DEFAULT_BUDGET = 12_000
MAX_HOPS = 2
MIN_COVERAGE = 0.5
CUT_BODY = 300
SUPERSEDE_CHAIN = 10
MAX_FILES = 20


def _passes(res: Retrieval, question: str) -> list:
    sem = embeddings.current()
    min_sim = sem.cfg.min_similarity if sem else 1.0
    words = meaningful_words(question)
    out = []
    for c in res.candidates:
        if c.sim is not None and c.sim >= min_sim:
            out.append(c)
        elif c.kw_rank is not None and res.match in ("all", "substring"):
            out.append(c)
        elif c.kw_rank is not None and res.match == "any" and _coverage(c.row, words) >= MIN_COVERAGE:
            out.append(c)
    return out


def _full(row, role: str) -> dict:
    d = entry_dict(row, full=True)
    d["role"] = role
    if row["status"] == "superseded":
        d["warning"] = "superseded: do not rely on this decision"
    elif row["status"] == "rejected":
        d["warning"] = "rejected: this was decided against"
    if row["archived_at"]:
        d["archived"] = True
    return d


async def _links(conn, caller: Caller, ids: list) -> list:
    params: dict = {"ids": ids}
    vis = " AND ".join(_visibility(caller, params))
    return (await conn.execute(text(f"""
        SELECT l.from_id AS src, 'out' AS dir, l.relation::text AS relation, {COLS}
          FROM entry_links l JOIN {FROM} ON e.id = l.to_id
         WHERE l.from_id = ANY(:ids) AND {vis}
        UNION ALL
        SELECT l.to_id, 'in', l.relation::text, {COLS}
          FROM entry_links l JOIN {FROM} ON e.id = l.from_id
         WHERE l.to_id = ANY(:ids) AND {vis}
    """), params)).mappings().all()


async def _successor(conn, caller: Caller, decision_id):
    params: dict = {"i": decision_id}
    vis = " AND ".join(_visibility(caller, params))
    return (await conn.execute(text(f"""
        SELECT {COLS} FROM entry_links l JOIN {FROM} ON e.id = l.from_id
         WHERE l.to_id = :i AND l.relation = 'supersedes' AND {vis}
         ORDER BY e.created_at DESC LIMIT 1
    """), params)).mappings().first()


async def _commits(conn, ids: list) -> dict:
    rows = (await conn.execute(text("""
        SELECT ec.entry_id, ec.sha, c.message, c.committed_at, c.files
          FROM entry_commits ec
          LEFT JOIN LATERAL (SELECT message, committed_at, author, files FROM commits
                              WHERE commits.sha = ec.sha LIMIT 1) c ON true
         WHERE ec.entry_id = ANY(:ids)
         ORDER BY c.committed_at DESC NULLS LAST
    """), {"ids": ids})).mappings().all()
    out: dict = {}
    for r in rows:
        files = list(r["files"] or [])
        c = {"sha": r["sha"][:10], "message": r["message"], "committed_at": _iso(r["committed_at"])}
        if files:
            c["files"] = files[:MAX_FILES] + ([f"…and {len(files) - MAX_FILES} more"] if len(files) > MAX_FILES else [])
        out.setdefault(str(r["entry_id"]), []).append(c)
    return out


def _size(d: dict) -> int:
    return len(json.dumps(d, ensure_ascii=False))


async def ask(
    conn: AsyncConnection,
    caller: Caller,
    question: str,
    *,
    project: str | None = None,
    kinds: Iterable[str] | None = None,
    max_entries: int = 5,
    hops: int = 1,
    budget: int = DEFAULT_BUDGET,
) -> dict:
    caller.require("read")
    q = (question or "").strip()
    if not q:
        raise InvalidArgument("ask needs a question")
    max_entries = max(1, min(int(max_entries), 20))
    hops = max(0, min(int(hops), MAX_HOPS))
    budget = max(2000, min(int(budget), 100_000))

    searched_archive = False
    where, params = await _filters(conn, caller, project=project, kinds=kinds)
    res = await _retrieve(conn, where, params, q)
    hits = _passes(res, q)
    if not hits:
        where, params = await _filters(conn, caller, project=project, kinds=kinds, include_archived=True)
        res = await _retrieve(conn, where, params, q)
        hits = _passes(res, q)
        searched_archive = True

    head = {"question": q, "found": bool(hits), "semantic": res.semantic}
    if not res.semantic:
        head["semantic_note"] = res.semantic_note
    if searched_archive:
        head["searched_archive"] = True
    if not hits:
        return {**head, "entries": [],
                "note": "Nothing recorded answers this. Say that you don't know rather than guess."}

    hits = hits[:max_entries]
    main = []
    for c in hits:
        d = _full(c.row, "hit")
        d["relevance"] = round(c.score, 4)
        if c.sim is not None:
            d["similarity"] = round(c.sim, 3)
        main.append(d)
    seen = {d["id"] for d in main}
    linked: list[dict] = []

    # Links, hops steps out, breadth first so nearer entries come first.
    frontier = [c.row["id"] for c in hits]
    for _ in range(hops):
        nxt = []
        for r in await _links(conn, caller, frontier):
            if str(r["id"]) in seen:
                continue
            seen.add(str(r["id"]))
            d = _full(r, "linked")
            src = short_id(r["src"])
            d["linked_via"] = (f"[{src}] {r['relation'].replace('_', ' ')} this" if r["dir"] == "out"
                               else f"this {r['relation'].replace('_', ' ')} [{src}]")
            linked.append(d)
            nxt.append(r["id"])
        frontier = nxt
        if not frontier:
            break

    # Every superseded decision points to the current one, however far the chain goes.
    for d in main + linked:
        if d["status"] != "superseded":
            continue
        cur, steps = d["id"], 0
        while steps < SUPERSEDE_CHAIN:
            nxt_row = await _successor(conn, caller, cur)
            if nxt_row is None:
                break
            steps += 1
            cur = str(nxt_row["id"])
            if nxt_row["status"] != "superseded":
                d["superseded_by"] = short_id(cur)
                d["warning"] = f"superseded: the current decision is [{short_id(cur)}]"
            if cur not in seen:
                seen.add(cur)
                e = _full(nxt_row, "linked")
                e["linked_via"] = f"supersedes [{d['short_id']}]"
                linked.append(e)
            if nxt_row["status"] != "superseded":
                break

    commits = await _commits(conn, [d["id"] for d in main + linked])
    for d in main + linked:
        if d["id"] in commits:
            d["commits"] = commits[d["id"]]

    # Budget: hits in full first, then linked entries while they fit; if the
    # hits alone are too long, cut the lowest-ranked bodies, then drop hits.
    used = _size(head) + 200
    sizes = [_size(d) for d in main]
    for i in range(len(main) - 1, -1, -1):
        if used + sum(sizes) <= budget:
            break
        body = main[i]["body"] or ""
        if len(body) > CUT_BODY:
            main[i]["body"] = body[:CUT_BODY].rstrip() + f"… (cut; get_entry {main[i]['short_id']} has the rest)"
            sizes[i] = _size(main[i])
    dropped_hits = 0
    while len(main) > 1 and used + sum(sizes) > budget:
        main.pop()
        sizes.pop()
        dropped_hits += 1
    used += sum(sizes)
    kept_linked, dropped_linked = [], 0
    for d in linked:
        s = _size(d)
        if used + s <= budget:
            kept_linked.append(d)
            used += s
        else:
            dropped_linked += 1

    out = {**head, "match": res.match, "entries": main + kept_linked,
           "note": "Answer from these entries and cite their short ids. Entries with a warning are outdated."}
    if dropped_hits or dropped_linked:
        out["omitted"] = {"hits": dropped_hits, "linked": dropped_linked}
    return out
