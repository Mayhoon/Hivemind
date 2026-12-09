"""Errors raised by the service layer. Each carries a stable machine-readable code."""

from __future__ import annotations

from typing import Any


class ServiceError(Exception):
    code = "error"

    def __init__(self, message: str, data: dict[str, Any] | None = None):
        super().__init__(message)
        self.message = message
        self.data = data or {}

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


class NotFound(ServiceError):
    code = "not_found"


class Forbidden(ServiceError):
    code = "forbidden"


class VersionConflict(ServiceError):
    code = "version_conflict"


class InvalidStatus(ServiceError):
    code = "invalid_status"


class InvalidInput(ServiceError):
    code = "invalid_input"
