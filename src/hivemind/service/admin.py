"""Administration: groups, projects and clients (tokens).

Used by the CLI now and by the web UI later. Agents never reach these functions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from ..db import clients, project_groups, projects
from ..security import display_prefix, hash_token, new_token
from .caller import ALL_SCOPES, Caller
from .errors import InvalidInput, NotFound

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
REPO_HOSTS = ("github", "bitbucket")


def _check_slug(slug: str) -> str:
    slug = slug.strip().lower()
    if not SLUG_RE.match(slug):
        raise InvalidInput(f"invalid slug '{slug}': use lowercase letters, digits and dashes")
    return slug


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass
class NewClient:
    id: UUID
    name: str
    token: str  # shown once, never stored


async def caller_for_client_row(conn: AsyncConnection, row: Any) -> Caller:
    """Build a Caller from a clients row, expanding allow-lists into visible groups."""
    visible_groups: set[UUID] | None = set(row.group_ids) if row.group_ids else None
    project_ids: set[UUID] | None = set(row.project_ids) if row.project_ids else None
    if project_ids is not None:
        result = await conn.execute(select(projects.c.group_id).where(projects.c.id.in_(project_ids)))
        project_groups_of_allowed = {r.group_id for r in result}
        visible_groups = project_groups_of_allowed if visible_groups is None else visible_groups & project_groups_of_allowed
    return Caller(
        client_id=row.id,
        name=row.name,
        scopes=frozenset(row.scopes),
        visible_group_ids=frozenset(visible_groups) if visible_groups is not None else None,
        project_ids=frozenset(project_ids) if project_ids is not None else None,
        default_project_id=row.default_project_id,
    )


class AdminService:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine

    # ---- groups ---------------------------------------------------------------

    async def create_group(self, slug: str, name: str | None = None) -> dict:
        slug = _check_slug(slug)
        async with self.engine.begin() as conn:
            exists = await conn.scalar(select(project_groups.c.id).where(project_groups.c.slug == slug))
            if exists:
                raise InvalidInput(f"group '{slug}' already exists")
            row = (
                await conn.execute(
                    project_groups.insert()
                    .values(slug=slug, name=name or slug.capitalize(), created_at=_now())
                    .returning(project_groups)
                )
            ).one()
        return dict(row._mapping)

    async def list_groups(self) -> list[dict]:
        async with self.engine.connect() as conn:
            rows = await conn.execute(select(project_groups).order_by(project_groups.c.slug))
            return [dict(r._mapping) for r in rows]

    # ---- projects -------------------------------------------------------------

    async def create_project(
        self,
        group: str,
        slug: str,
        name: str | None = None,
        description: str = "",
        repo_url: str | None = None,
        repo_host: str | None = None,
        default_branch: str | None = None,
    ) -> dict:
        slug = _check_slug(slug)
        if repo_host is not None and repo_host not in REPO_HOSTS:
            raise InvalidInput(f"repo_host must be one of {', '.join(REPO_HOSTS)}")
        async with self.engine.begin() as conn:
            group_id = await conn.scalar(select(project_groups.c.id).where(project_groups.c.slug == group))
            if group_id is None:
                raise NotFound(f"group '{group}' does not exist")
            if await conn.scalar(select(projects.c.id).where(projects.c.slug == slug)):
                raise InvalidInput(f"project '{slug}' already exists")
            row = (
                await conn.execute(
                    projects.insert()
                    .values(
                        group_id=group_id,
                        slug=slug,
                        name=name or slug,
                        description=description,
                        repo_url=repo_url,
                        repo_host=repo_host,
                        default_branch=default_branch,
                        created_at=_now(),
                    )
                    .returning(projects.c.id, projects.c.slug, projects.c.name, projects.c.group_id)
                )
            ).one()
        return dict(row._mapping)

    async def list_projects(self) -> list[dict]:
        async with self.engine.connect() as conn:
            rows = await conn.execute(
                select(projects.c.slug, projects.c.name, project_groups.c.slug.label("group"), projects.c.repo_url)
                .join(project_groups, project_groups.c.id == projects.c.group_id)
                .order_by(project_groups.c.slug, projects.c.slug)
            )
            return [dict(r._mapping) for r in rows]

    # ---- clients --------------------------------------------------------------

    async def create_client(
        self,
        name: str,
        scopes: list[str] | None = None,
        groups: list[str] | None = None,
        projects_: list[str] | None = None,
        default_project: str | None = None,
        token: str | None = None,
    ) -> NewClient:
        name = name.strip()
        if not name:
            raise InvalidInput("client name is required")
        scopes = scopes or ["read", "write"]
        bad = [s for s in scopes if s not in ALL_SCOPES]
        if bad:
            raise InvalidInput(f"unknown scopes: {', '.join(bad)}")
        token = token or new_token()
        async with self.engine.begin() as conn:
            if await conn.scalar(select(clients.c.id).where(clients.c.name == name)):
                raise InvalidInput(f"client '{name}' already exists")
            group_ids = await self._ids_for(conn, project_groups, groups or [], "group")
            project_ids = await self._ids_for(conn, projects, projects_ or [], "project")
            default_id = None
            if default_project:
                default_id = (await self._ids_for(conn, projects, [default_project], "project"))[0]
            row = (
                await conn.execute(
                    clients.insert()
                    .values(
                        name=name,
                        token_hash=hash_token(token),
                        token_prefix=display_prefix(token),
                        scopes=sorted(set(scopes)),
                        group_ids=group_ids,
                        project_ids=project_ids,
                        default_project_id=default_id,
                        created_at=_now(),
                    )
                    .returning(clients.c.id)
                )
            ).one()
        return NewClient(id=row.id, name=name, token=token)

    async def _ids_for(self, conn: AsyncConnection, table, slugs: list[str], what: str) -> list[UUID]:
        ids = []
        for slug in slugs:
            found = await conn.scalar(select(table.c.id).where(table.c.slug == slug))
            if found is None:
                raise NotFound(f"{what} '{slug}' does not exist")
            ids.append(found)
        return ids

    async def list_clients(self) -> list[dict]:
        async with self.engine.connect() as conn:
            rows = await conn.execute(
                select(
                    clients.c.name,
                    clients.c.token_prefix,
                    clients.c.scopes,
                    clients.c.last_seen_at,
                    clients.c.revoked_at,
                ).order_by(clients.c.name)
            )
            return [dict(r._mapping) for r in rows]

    async def revoke_client(self, name: str) -> None:
        async with self.engine.begin() as conn:
            result = await conn.execute(
                update(clients)
                .where(clients.c.name == name, clients.c.revoked_at.is_(None))
                .values(revoked_at=_now())
            )
            if result.rowcount == 0:
                raise NotFound(f"no active client named '{name}'")

    async def ensure_bootstrap(self, admin_token: str, group: str = "private") -> bool:
        """On an empty database, create a default group and an admin client.

        Returns True when something was created.
        """
        if not admin_token:
            return False
        async with self.engine.connect() as conn:
            has_clients = await conn.scalar(select(func.count()).select_from(clients))
        if has_clients:
            return False
        groups = await self.list_groups()
        if not groups:
            await self.create_group(group)
        await self.create_client("admin", scopes=list(ALL_SCOPES), token=admin_token)
        return True

    # ---- token lookup (used by the verifier) ---------------------------------

    async def caller_for_token(self, token: str) -> Caller | None:
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    select(clients).where(clients.c.token_hash == hash_token(token), clients.c.revoked_at.is_(None))
                )
            ).one_or_none()
            if row is None:
                return None
            await conn.execute(update(clients).where(clients.c.id == row.id).values(last_seen_at=_now()))
            return await caller_for_client_row(conn, row)
