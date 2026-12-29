"""Explicit per-run ports for the structured harness. No ambient model or request state."""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
from typing import Any, Awaitable, Callable


def unique_pairs(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate JSON property")
        result[name] = value
    return result


def _invalid_number(_):
    raise ValueError("Non-finite JSON number")


def _finite_number(token):
    value = float(token)
    if not math.isfinite(value):
        _invalid_number(token)
    return value


def strict_json(text: str | bytes) -> Any:
    """One wire decoder for envelopes, arguments, tagged parameters and replay."""
    try:
        return json.loads(text, object_pairs_hook=unique_pairs, parse_constant=_invalid_number,
                          parse_float=_finite_number)
    except json.JSONDecodeError:
        raise
    except (ValueError, RecursionError) as exc:
        raise json.JSONDecodeError("Invalid, ambiguous or non-finite JSON", "", 0) from exc


@dataclass(frozen=True)
class Dispatch:
    meter: Callable[[Any, list], Awaitable[Any]] | None = None
    diagnose: Callable[[str, str, str], dict] | None = None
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
