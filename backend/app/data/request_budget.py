"""Task-local admission control for external data requests.

The application database, connection setup and driver session settings do
not constitute data requests. Each dispatched source query does, including
retries, pagination, schema reflection and attempts which later fail.
"""
from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine


class SourceRequestLimitExceeded(RuntimeError):
    """A resource limit refused the request before dispatch."""


_admit: ContextVar[Callable[[bool], None] | None] = ContextVar("source_request_admission", default=None)


@contextmanager
def source_request_guard(admit: Callable[[bool], None]) -> Iterator[None]:
    """Bind a synchronous check-and-debit callback to this task and its children."""
    parent = _admit.get()
    if parent is None or parent == admit:
        effective = admit
    else:
        # Nested ledgers must not replace the root deadline or its remaining
        # allowance. Check both before charging either. No await in between.
        def effective(debit: bool) -> None:
            parent(False)
            admit(False)
            if debit:
                parent(True)
                admit(True)
    token = _admit.set(effective)
    try:
        yield
    finally:
        _admit.reset(token)


def reserve_source_request() -> None:
    if (admit := _admit.get()) is not None:
        admit(True)


@asynccontextmanager
async def reflection_connection(engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    """Account for every metadata query, even SQLAlchemy's per-table retries."""
    admit = _admit.get()
    if admit is None:
        async with engine.connect() as conn:
            yield conn
        return

    # Refuse an exhausted budget before opening a connection. Charge only
    # actual cursor dispatches. Reflection can mask failures as partial schema.
    admit(False)
    refused: SourceRequestLimitExceeded | None = None

    def before_cursor_execute(*_args: object) -> None:
        nonlocal refused
        try:
            admit(True)
        except SourceRequestLimitExceeded as exc:
            refused = exc
            raise

    async with engine.connect() as conn:
        event.listen(conn.sync_connection, "before_cursor_execute", before_cursor_execute)
        try:
            yield conn
            if refused is not None:
                raise refused
        finally:
            event.remove(conn.sync_connection, "before_cursor_execute", before_cursor_execute)
