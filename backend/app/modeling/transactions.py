"""Keep remote probes out of the application database's write transaction."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import sqlite3

from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import DataSource
from app.db.models_modeling import ModelingCandidate, ModelingQuestion, ModelingSourceDoc, ModelingWorkspace
from app.monitoring.store import MonitoringConflictError


def sqlite_busy(exc: OperationalError) -> bool:
    # Extended codes (including BUSY_SNAPSHOT) share the low byte.
    return isinstance(exc.orig, sqlite3.OperationalError) and (
        getattr(exc.orig, "sqlite_errorcode", 0) & 0xff
    ) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


async def reserve_workspace_write(session: AsyncSession, workspace_id: str) -> None:
    """Reserve only the short, local part of a write. Never replay a business action."""
    if session.get_bind().dialect.name != "sqlite":
        await session.execute(select(ModelingWorkspace.id).where(
            ModelingWorkspace.id == workspace_id
        ).with_for_update())
        return

    conn = await session.connection()
    # With sqlite3's legacy transaction control, a SELECT starts a SQLAlchemy
    # transaction but not a physical SQLite transaction. Respect caller-owned writes.
    if (await conn.get_raw_connection()).driver_connection.in_transaction:
        return
    timeout = int((await conn.exec_driver_sql("PRAGMA busy_timeout")).scalar_one())
    try:
        if timeout > 500:
            await conn.exec_driver_sql("PRAGMA busy_timeout=500")
        for attempt in range(4):
            try:
                await conn.exec_driver_sql("BEGIN IMMEDIATE")
                return
            except OperationalError as exc:
                if not sqlite_busy(exc) or attempt == 3:
                    raise
                await asyncio.sleep(0.025 * 2**attempt)
    finally:
        if timeout > 500:
            await conn.exec_driver_sql(f"PRAGMA busy_timeout={timeout}")


async def _input_versions(session: AsyncSession, workspace_id: str) -> tuple:
    # Read columns directly, bypassing ORM objects already edited by the calculation.
    ws = (await session.execute(select(
        ModelingWorkspace.revision, ModelingWorkspace.updated_at, ModelingWorkspace.source_ids,
    ).where(ModelingWorkspace.id == workspace_id))).one_or_none()
    if ws is None:
        return ()
    versions = []
    for model in (ModelingSourceDoc, ModelingCandidate, ModelingQuestion):
        versions.append((await session.execute(select(model.id, model.updated_at).where(
            model.workspace_id == workspace_id
        ).order_by(model.id))).all())
    sources = (await session.execute(select(
        DataSource.id, DataSource.updated_at, DataSource.schema_synced_at, DataSource.current_snapshot_id,
    ).where(DataSource.id.in_(ws.source_ids or [])).order_by(DataSource.id))).all()
    return ws, *versions, sources


@asynccontextmanager
async def staged_calculation(session: AsyncSession, workspace_id: str) -> AsyncIterator[None]:
    """Compute in memory. Publish the entire result only if the inputs are still current."""
    try:
        with session.no_autoflush:
            before = await _input_versions(session, workspace_id)
            yield
            await reserve_workspace_write(session, workspace_id)
            if before != await _input_versions(session, workspace_id):
                raise MonitoringConflictError(
                    "计算期间建模资料、数据源或确认结果有更新。已保留最新修改，请刷新后重新计算。",
                    code="modeling_inputs_changed",
                )
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
