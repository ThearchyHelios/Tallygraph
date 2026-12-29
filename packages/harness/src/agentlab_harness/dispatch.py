"""Explicit per-run ports for the structured harness. No ambient model or request state."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable


@dataclass(frozen=True)
class Dispatch:
    meter: Callable[[Any, list], Awaitable[Any]] | None = None
    observe: Callable[[str, dict], None] | None = None
    call_key: Callable[[str, dict], str] | None = None
    run_tool: Callable[[Any, str, dict, dict], Awaitable[Any]] | None = None
    named: bool = False
    native: bool = False
    max_repair_attempts: int | None = None
    max_feedback_chars: int = 480


class Repair(ValueError):
    """Safe feedback. An optional diagnostic describes this attempt without its data."""

    def __init__(self, message: str, *, diagnostic: dict | None = None, response=None):
        super().__init__(message)
        self.diagnostic = diagnostic
        self.response = response


class _LegacyMeter:
    """Temporary no-op for W4 learning._advance's set/reset pair. Never stores a callback."""

    def set(self, _meter):
        return None

    def reset(self, _token):
        pass


invocation_meter = _LegacyMeter()
