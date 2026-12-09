"""Structured errors. The MCP layer turns them into tool errors with the code
in the text, the web layer into HTTP statuses; neither invents its own."""

from __future__ import annotations

from typing import Any


class HivemindError(Exception):
    code = "error"
    http_status = 400

    def __init__(self, message: str, **data: Any):
        super().__init__(message)
        self.message = message
        self.data = data

    def to_dict(self) -> dict:
        return {"error": self.code, "message": self.message, **self.data}


class NotFound(HivemindError):
    code, http_status = "not_found", 404


class Forbidden(HivemindError):
    code, http_status = "forbidden", 403


class VersionConflict(HivemindError):
    """Carries the current entry, so the caller can merge and retry."""
    code, http_status = "version_conflict", 409


class InvalidStatus(HivemindError):
    code = "invalid_status"


class InvalidArgument(HivemindError):
    code = "invalid_argument"
