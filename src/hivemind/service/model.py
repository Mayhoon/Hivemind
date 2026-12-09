"""Vocabulary shared by every layer: kinds, statuses, the caller."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from uuid import UUID

from .errors import Forbidden, InvalidArgument, InvalidStatus

KINDS = ("change", "requirement", "reminder", "decision")
PRIORITIES = ("low", "normal", "high")
RELATIONS = ("implements", "relates_to", "blocks", "supersedes")

# Must match the status_matches_kind constraint in the initial migration.
STATUSES: dict[str, tuple[str, ...]] = {
    "change": ("recorded",),
    "requirement": ("open", "in_progress", "done", "rejected"),
    "reminder": ("open", "snoozed", "done"),
    "decision": ("active", "superseded"),
}
INITIAL_STATUS = {"change": "recorded", "requirement": "open", "reminder": "open", "decision": "active"}
# What counts as still needing attention, for counts and (later) retention.
OPEN_STATUSES = {"requirement": ("open", "in_progress"), "reminder": ("open", "snoozed"), "decision": ("active",)}

SCOPES = ("read", "write", "admin")


@dataclass(frozen=True)
class Caller:
    """Who is calling: one client, resolved from its token or web session."""

    client_id: UUID
    name: str
    scopes: frozenset[str]
    group_ids: tuple[UUID, ...] = ()        # empty = every group
    project_ids: tuple[UUID, ...] = ()      # empty = every project
    default_project_id: UUID | None = None

    @property
    def is_admin(self) -> bool:
        return "admin" in self.scopes

    def require(self, scope: str) -> None:
        # admin implies read and write
        if scope not in self.scopes and not self.is_admin:
            raise Forbidden(f"this client lacks the '{scope}' scope")

    def may_see(self, group_id: UUID, project_id: UUID | None) -> bool:
        if self.group_ids and group_id not in self.group_ids:
            return False
        # Global entries apply to every project in their group, so a client
        # limited to some projects still sees its group's global entries.
        if project_id is not None and self.project_ids and project_id not in self.project_ids:
            return False
        return True


def check_kind(kind: str) -> str:
    if kind not in KINDS:
        raise InvalidArgument(f"kind must be one of {', '.join(KINDS)}")
    return kind


def check_status(kind: str, status: str) -> str:
    if status not in STATUSES[kind]:
        raise InvalidStatus(
            f"'{status}' is not a status of a {kind}; use one of {', '.join(STATUSES[kind])}",
            allowed=list(STATUSES[kind]),
        )
    return status


def check_priority(priority: str) -> str:
    if priority not in PRIORITIES:
        raise InvalidArgument(f"priority must be one of {', '.join(PRIORITIES)}")
    return priority


_TAG_JUNK = re.compile(r"[^\w\-./:]+")


def clean_tags(tags) -> list[str]:
    if tags is None:
        return []
    if isinstance(tags, str):
        tags = tags.split(",")
    out: list[str] = []
    for t in tags:
        t = _TAG_JUNK.sub("-", str(t).strip().lower()).strip("-")
        if t and t not in out:
            out.append(t)
    return out


def clean_paths(paths) -> list[str]:
    if paths is None:
        return []
    if isinstance(paths, str):
        paths = paths.splitlines()
    out: list[str] = []
    for p in paths:
        p = str(p).strip()
        if p and p not in out:
            out.append(p)
    return out


def to_utc(value) -> datetime | None:
    """Accept a datetime, a date or an ISO string; naive means UTC. A bare
    date means the start of that day."""
    if value is None or value == "":
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise InvalidArgument(f"not an ISO date or datetime: {value!r}")
    if isinstance(value, date) and not isinstance(value, datetime):
        value = datetime(value.year, value.month, value.day)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
