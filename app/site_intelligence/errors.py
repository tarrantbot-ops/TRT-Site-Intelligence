"""Stable, field-actionable errors for Site Intelligence routes."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class SiteIntelligenceError(Exception):
    code: str
    message: str
    status_code: int = 400
    retryable: bool = False
    context: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        Exception.__init__(self, self.message)


def not_found(resource: str) -> SiteIntelligenceError:
    return SiteIntelligenceError(
        "not_found",
        f"{resource} was not found or is not available to this account",
        status_code=404,
    )
