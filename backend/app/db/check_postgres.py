"""Deployment check: python -m app.db.check_postgres after AgentLab startup.

Verify the real schema and privileges, then exercise both drivers on temporary
copies of the tables. No migrations, worker registration, or customer rows.
"""
from __future__ import annotations

import asyncio
import json
import uuid


# An absent table returns NULL. Check each privilege separately: PostgreSQL
# treats a comma-separated list passed to has_table_privilege as OR.
_ACCESS = """
    SELECT NOT current_setting('transaction_read_only')::boolean
       AND bool_and(coalesce(has_table_privilege(to_regclass(name), permission), false))
    FROM unnest(CAST({tables} AS text[])) AS names(name)
    CROSS JOIN unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE']) AS permissions(permission)
"""


async def _application() -> None:
    from sqlalchemy import select, text

    from app.db.base import Base, engine
    from app.db.models import ModelingWorkspace

    try:
        async with engine.connect() as conn:
            allowed = await conn.scalar(text(_ACCESS.format(tables=":tables")), {"tables": list(Base.metadata.tables)})
            if not allowed:
                raise RuntimeError("application schema or access")
            # No business triggers, defaults or sequences. Exclude the normal
            # schema from the search path before any test data can be written.
            await conn.exec_driver_sql(
                "CREATE TEMP TABLE modeling_workspaces (LIKE modeling_workspaces INCLUDING INDEXES) ON COMMIT DROP"
            )
            await conn.exec_driver_sql("SET LOCAL search_path = pg_temp")
            table = ModelingWorkspace.__table__
            key = uuid.uuid4().hex
            proof = {"probe": [key, 1]}
            await conn.execute(table.insert().values(id=key, name="probe", last_analysis_summary=proof))
            if await conn.scalar(select(table.c.last_analysis_summary).where(table.c.id == key)) != proof:
                raise RuntimeError("application round trip")
            await conn.rollback()
    finally:
        await engine.dispose()


async def _checkpoints(conninfo: str) -> None:
    from langgraph.checkpoint.base import empty_checkpoint
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from psycopg import AsyncConnection, sql

    names = ["checkpoints", "checkpoint_blobs", "checkpoint_writes"]
    async with await AsyncConnection.connect(conninfo, autocommit=True, application_name="agentlab-check") as conn:
        async with conn.transaction(force_rollback=True):
            cursor = await conn.execute(_ACCESS.format(tables="%s"), (names,))
            if await cursor.fetchone() != (True,):
                raise RuntimeError("checkpoint schema or access")
            for name in names:
                await conn.execute(sql.SQL(
                    "CREATE TEMP TABLE {} (LIKE {} INCLUDING INDEXES) ON COMMIT DROP"
                ).format(sql.Identifier(name), sql.Identifier(name)))
            await conn.execute("SET LOCAL search_path = pg_temp")
            # Never call setup() here: an empty or wrongly configured database must fail.
            saver = AsyncPostgresSaver(conn)
            key = uuid.uuid4().hex
            config = {"configurable": {"thread_id": key, "checkpoint_ns": ""}}
            point = empty_checkpoint()
            point["channel_values"] = {"probe": [key]}
            point["channel_versions"] = {"probe": "1"}
            saved = await saver.aput(config, point, {}, point["channel_versions"])
            await saver.aput_writes(saved, [("reply", key)], "probe-task")
            row = await saver.aget_tuple(saved)
            if (not row or row.checkpoint["channel_values"] != point["channel_values"]
                    or row.pending_writes != [("probe-task", "reply", key)]):
                raise RuntimeError("checkpoint round trip")


async def check() -> dict[str, str | bool]:
    stage = "configuration"
    try:
        # Configuration parsing can fail before either driver loads. Keep
        # exceptions (including malformed connection strings) out of the output.
        from app.core.config import settings

        conninfo = settings.checkpoint_conninfo
        if settings.db_dialect != "postgresql" or not conninfo:
            return {"ok": False, "stage": stage}
        from app.db.base import check_pgbouncer

        check_pgbouncer()
        stage = "application"
        async with asyncio.timeout(10):
            await _application()
        stage = "checkpoints"
        async with asyncio.timeout(10):
            await _checkpoints(conninfo)
    except Exception:
        return {"ok": False, "stage": stage}
    return {"ok": True, "application": "postgresql", "checkpoints": "postgresql"}


if __name__ == "__main__":
    result = asyncio.run(check())
    print(json.dumps(result, separators=(",", ":")))
    raise SystemExit(0 if result["ok"] else 1)
