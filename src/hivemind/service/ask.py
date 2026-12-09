"""The ask tool: everything an agent needs to answer a question, in one call.

``search`` points to entries; ``ask`` returns them. For the best-matching entries it
returns the full text, the entries they link to (``hops`` steps out), and the current
decision at the end of any ``supersedes`` chain, so the agent never relies on an
outdated rule. The server writes no answer itself: the calling agent does.

When nothing current matches, the archive is searched. When that finds nothing
either, ``found`` is false so the agent says it doesn't know instead of guessing.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from sqlalchemy import or_, select

from ..db import entry_links
from .caller import READ, Caller
from .memory import MemoryService, entry_dict

DEFAULT_BUDGET = 12000
LINKED_BODY_CHARS = 500
MAIN_BODY_CHARS = 2500


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rstrip() + " …"


def _size(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, default=str))


class AskService:
    def __init__(self, memory: MemoryService):
        self.memory = memory
        self.engine = memory.engine

    async def ask(
        self,
        caller: Caller,
        question: str,
        project: str | None = None,
        kinds: list[str] | None = None,
        max_entries: int = 5,
        hops: int = 1,
        budget: int = DEFAULT_BUDGET,
    ) -> dict[str, Any]:
        caller.require(READ)
        question = (question or "").strip()
        max_entries = max(1, min(int(max_entries), 10))
        hops = max(0, min(int(hops), 2))

        result = await self.memory.search(caller, question, project=project, kinds=kinds, limit=max_entries, match="any")
        from_archive = False
        if not result["hits"]:
            result = await self.memory.search(
                caller, question, project=project, kinds=kinds, limit=max_entries, match="any", include_archived=True
            )
            from_archive = bool(result["hits"])
        semantic = result["semantic"]
        hits = result["hits"]

        if not hits:
            return {
                "question": question,
                "found": False,
                "semantic": semantic,
                "entries": [],
                "linked": [],
                "note": "Nothing in the shared memory matches this question. Say so rather than guessing.",
            }

        main: list[dict[str, Any]] = []
        linked: list[dict[str, Any]] = []
        seen: set[str] = set()
        async with self.engine.connect() as conn:
            for hit in hits:
                row = await self.memory._load_entry(conn, caller, hit["id"])
                item = entry_dict(row)
                item["match"] = {k: hit[k] for k in ("match", "similarity", "score") if k in hit}
                main.append(item)
                seen.add(item["id"])

            # Breadth-first along links, both directions, up to `hops` steps.
            frontier = [m["id"] for m in main]
            for depth in range(1, hops + 1):
                next_frontier: list[str] = []
                for source_id in frontier:
                    for link in await self._links(conn, source_id):
                        other = link["other"]
                        if other in seen:
                            continue
                        try:
                            row = await self.memory._load_entry(conn, caller, other)
                        except Exception:
                            continue  # not visible to this client
                        item = entry_dict(row)
                        item["via"] = {"from": source_id, "relation": link["relation"], "direction": link["direction"],
                                       "hops": depth}
                        linked.append(item)
                        seen.add(other)
                        next_frontier.append(other)
                frontier = next_frontier

            # Always resolve superseded decisions to the decision in force today.
            for item in main + linked:
                if item["kind"] == "decision" and item["status"] == "superseded":
                    current = await self._current_decision(conn, caller, item["id"])
                    if current:
                        item["warning"] = f"superseded; the decision in force is {current['id']}"
                        if current["id"] not in seen:
                            current["via"] = {"from": item["id"], "relation": "superseded_by", "direction": "in",
                                              "hops": 1}
                            linked.append(current)
                            seen.add(current["id"])
                elif item["status"] == "rejected":
                    item["warning"] = "rejected requirement; not to be built"

        response: dict[str, Any] = {
            "question": question,
            "found": True,
            "semantic": semantic,
            "from_archive": from_archive,
            "entries": main,
            "linked": linked,
        }
        truncated = self._fit(response, budget)
        notes = []
        if from_archive:
            notes.append("Only archived entries matched; they may be outdated.")
        if not semantic:
            notes.append("Semantic search was unavailable, so only keyword matches were used.")
        if truncated:
            notes.append("Some text was shortened to keep this answer small; use get_entry for the full text.")
        if notes:
            response["note"] = " ".join(notes)
        return response

    async def _links(self, conn, entry_id: str) -> list[dict[str, str]]:
        rows = await conn.execute(
            select(entry_links.c.from_id, entry_links.c.to_id, entry_links.c.relation).where(
                or_(entry_links.c.from_id == UUID(entry_id), entry_links.c.to_id == UUID(entry_id))
            )
        )
        out = []
        for r in rows:
            if str(r.from_id) == entry_id:
                out.append({"other": str(r.to_id), "relation": r.relation, "direction": "out"})
            else:
                out.append({"other": str(r.from_id), "relation": r.relation, "direction": "in"})
        return out

    async def _current_decision(self, conn, caller: Caller, decision_id: str, max_steps: int = 20) -> dict | None:
        """Follow 'supersedes' links forward to the newest decision."""
        current_id = decision_id
        for _ in range(max_steps):
            newer = await conn.scalar(
                select(entry_links.c.from_id).where(
                    entry_links.c.to_id == UUID(current_id), entry_links.c.relation == "supersedes"
                )
            )
            if newer is None:
                break
            current_id = str(newer)
        if current_id == decision_id:
            return None
        try:
            return entry_dict(await self.memory._load_entry(conn, caller, current_id))
        except Exception:
            return None

    @staticmethod
    def _fit(response: dict[str, Any], budget: int) -> bool:
        """Cut linked entries before main ones. Returns True if anything was shortened."""
        truncated = False
        for item in response["entries"]:
            if len(item["body"]) > MAIN_BODY_CHARS:
                item["body"] = _cut(item["body"], MAIN_BODY_CHARS)
                truncated = True
        for item in response["linked"]:
            if len(item["body"]) > LINKED_BODY_CHARS:
                item["body"] = _cut(item["body"], LINKED_BODY_CHARS)
                truncated = True
        if _size(response) <= budget:
            return truncated
        for item in reversed(response["linked"]):
            item.pop("body", None)
            if _size(response) <= budget:
                return True
        while response["linked"] and _size(response) > budget:
            response["linked"].pop()
        for item in reversed(response["entries"]):
            if _size(response) <= budget:
                break
            item["body"] = _cut(item["body"], 500)
        return True
