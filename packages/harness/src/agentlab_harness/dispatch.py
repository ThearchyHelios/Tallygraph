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


class RejectedJSON(json.JSONDecodeError):
    """An invalid document can still carry metering evidence. Never return it as a result."""

    def __init__(self, root):
        super().__init__("Ambiguous or non-finite JSON", "", 0)
        self._root = root

    def values(self, *path):
        """Read all occurrences of a receipt field, including duplicates and array members."""
        nodes = [self._root]
        for key in path:
            if key is ...:
                nodes = [item for node in nodes if isinstance(node, list) for item in node]
            else:
                nodes = [value for node in nodes if isinstance(node, (dict, tuple))
                         for name, value in (node.items() if isinstance(node, dict) else node) if name == key]
        return nodes


def strict_json(text: str | bytes) -> Any:
    """One wire decoder for envelopes, arguments, tagged parameters and replay."""
    invalid = False

    def reject_number(_):
        nonlocal invalid
        invalid = True

    def finite_number(token):
        value = float(token)
        return value if math.isfinite(value) else reject_number(token)

    def checked_pairs(pairs):
        nonlocal invalid
        try:
            return unique_pairs(pairs)
        except ValueError:
            # Preserve every occurrence for accounting, never first/last-key wins.
            invalid = True
            return tuple(pairs)

    try:
        data = json.loads(text, object_pairs_hook=checked_pairs, parse_constant=reject_number,
                          parse_float=finite_number)
    except json.JSONDecodeError:
        raise
    except (ValueError, RecursionError) as exc:
        raise json.JSONDecodeError("Invalid, ambiguous or non-finite JSON", "", 0) from exc
    if invalid:
        raise RejectedJSON(data)
    return data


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
