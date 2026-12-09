"""Who is calling: the client behind a token, with its scopes and allow-lists."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from .errors import Forbidden

READ, WRITE, ADMIN = "read", "write", "admin"
ALL_SCOPES = (READ, WRITE, ADMIN)


@dataclass(frozen=True)
class Caller:
    client_id: UUID
    name: str
    scopes: frozenset[str]
    # None means "no restriction". visible_group_ids also covers groups of allowed projects.
    visible_group_ids: frozenset[UUID] | None = None
    project_ids: frozenset[UUID] | None = None
    default_project_id: UUID | None = None
    extra: dict[str, Any] = field(default_factory=dict, compare=False)

    @property
    def is_admin(self) -> bool:
        return ADMIN in self.scopes

    def require(self, scope: str) -> None:
        if scope not in self.scopes and not self.is_admin:
            raise Forbidden(f"this client lacks the '{scope}' scope")

    def can_see(self, group_id: UUID, project_id: UUID | None) -> bool:
        if self.visible_group_ids is not None and group_id not in self.visible_group_ids:
            return False
        if project_id is not None and self.project_ids is not None and project_id not in self.project_ids:
            return False
        return True

    # Serialisation into token claims, so the MCP layer can rebuild the caller cheaply.
    def to_claims(self) -> dict[str, Any]:
        return {
            "hm_client_id": str(self.client_id),
            "hm_name": self.name,
            "hm_scopes": sorted(self.scopes),
            "hm_groups": None if self.visible_group_ids is None else sorted(map(str, self.visible_group_ids)),
            "hm_projects": None if self.project_ids is None else sorted(map(str, self.project_ids)),
            "hm_default_project": str(self.default_project_id) if self.default_project_id else None,
        }

    @classmethod
    def from_claims(cls, claims: dict[str, Any]) -> "Caller":
        groups = claims.get("hm_groups")
        projects = claims.get("hm_projects")
        default = claims.get("hm_default_project")
        return cls(
            client_id=UUID(claims["hm_client_id"]),
            name=claims["hm_name"],
            scopes=frozenset(claims["hm_scopes"]),
            visible_group_ids=None if groups is None else frozenset(UUID(g) for g in groups),
            project_ids=None if projects is None else frozenset(UUID(p) for p in projects),
            default_project_id=UUID(default) if default else None,
        )
