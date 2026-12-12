"""Transport-independent result and failure returned by the assistant sidecar."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class DshUnavailable(RuntimeError):
    """The sidecar is not configured or did not produce a final answer."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class DshReply:
    answer: str
    citations: list[str]
    activity: list[dict[str, Any]]
    session_id: str | None
    scope: str
    passages: list[dict[str, Any]] = field(default_factory=list)
