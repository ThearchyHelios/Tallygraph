"""Request-local dispatch contracts shared by the Host and Harness runtime."""
from __future__ import annotations

from contextvars import ContextVar
from typing import Callable

# An optional, request-local host reservation. No model or tool can install it.
invocation_meter: ContextVar[Callable | None] = ContextVar("structured_invocation_meter", default=None)
# Optional host receipt for the disposition of a returned step. No arguments,
# diagnostic text or user data are copied into the operating meter.
invocation_decision: ContextVar[Callable | None] = ContextVar("structured_invocation_decision", default=None)
# The caller may retain the action trace even when the public error carries
# only the last two diagnostic entries. This does not expose model responses.
invocation_trace: ContextVar[list | None] = ContextVar("structured_invocation_trace", default=None)
accept_named_calls: ContextVar[bool] = ContextVar("structured_accept_named_calls", default=False)
native_actions: ContextVar[bool] = ContextVar("structured_native_actions", default=False)


class Repair(ValueError):
    """A safe diagnostic to return to the model."""
