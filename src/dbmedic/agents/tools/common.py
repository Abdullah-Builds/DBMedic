"""Shared MCP observation envelope."""

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import AwareDatetime

from ..schemas import Contract


class ToolObservation(Contract):
    source: Literal["postgresql", "elasticsearch"]
    target: str
    captured_at: AwareDatetime
    truncated: bool = False
    data: dict[str, Any]


def observation(source, target, *, truncated=False, **data) -> ToolObservation:
    return ToolObservation(
        source=source, target=target, captured_at=datetime.now(UTC), truncated=truncated, data=data
    )
