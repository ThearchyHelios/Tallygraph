"""A reader can distinguish the ledger with reversals from the eligible population before asking."""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import socket
import sqlite3
from uuid import uuid4

from fastapi import FastAPI, HTTPException
import pytest
from sqlalchemy import func, select
import uvicorn

from app.auth import remember_settings
from app.chat.definitions import read
from app.data import catalog
from app.db.models import Run, Workflow
from app.db.models_apps import App, AppGrant, AppVersion
from app.db.models_metrics import SemanticMetric
from app.main import app
from app.web import mount_web
from tests.fakes import auth_env
from tests.fixtures.sources import sqlite_source
from tests.publication_samples import make_workflow, publish
from tests.test_chat_definition_choice import statement
from tests.test_ledger_nlchange import _acting, _no_internals
from tests.test_modeling_onboarding import iso_env  # noqa: F401

CASES = [
    ("retail", "实收金额", "元", "SUM(amount)", "求和", "已结算收款"),
    ("support", "已解决工单数", "件", "SUM(amount)", "求和", "已解决且未重开的工单"),
    ("subscriptions", "活跃会员数", "人", "COUNT(DISTINCT visitor)", "去重计数", "有效付费会员"),
]
ENDPOINT = "/api/chat/definitions"


async def prepare_guide(iso_env, scene):
    session, client, tmp = iso_env
    industry, title, unit, expr, _, subject = scene
    path = tmp / "records.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE facts (biz_day TEXT, amount INTEGER, visitor TEXT, eligible INTEGER)")
        db.executemany("INSERT INTO facts VALUES (?,?,?,?)", [
            ("2026-12-20", 30, "m1", 1), ("2026-12-20", 23, "m1", 1), ("2026-12-20", 800, "m2", 0),
            ("2026-12-21", 71, "m3", 1),
        ])
    sid = await sqlite_source(industry, path, schema=True)

    def note(value):
        return catalog.make_item(value, "human", "confirmed")

    await catalog.write_entry(session, sid, "facts", {
        "label": note(title + "明细"), "valid_filter": note("eligible = 1"),
        "business_date": note({"column": "biz_day", "rule": "业务发生日"}),
        "columns": {column: {"label": note(subject)} for column in ("amount", "visitor")},
    }, if_version=0, actor="admin")
    await session.commit()
    entry = dict(name=title, unit=unit, source_id=sid, table_name="facts", sql_expression=expr,
                 date_column="biz_day", filter_sql="eligible = 1", aliases=["月度核对"],
                 description="核对" + subject, status="enabled")
    for key, overrides in (("eligible_total", {}), ("unconfirmed", {"name": "内部草案", "status": "draft"})):
        result = await client.post("/api/semantic-metrics", json={**entry, "key": key, **overrides})
        assert result.status_code == 201, result.text
    graph = statement(title, expr, "db_query__" + industry, table="facts", column="biz_day", alias="月度核对")
    asset = await make_workflow(graph=graph)
    workflow = await session.get(Workflow, asset["workflow_id"])
    workflow.name = title + "全量月报"
    await session.commit()
    await publish(client, asset)
    aid = uuid4().hex
    session.add(App(id=aid, name="月度核对", published_version=1, created_by="editor"))
    await session.flush()
    pins = [{"alias": "main", "workflow_id": asset["workflow_id"], "version": 1, "use": "view"}]
    session.add(AppVersion(app_id=aid, version=1, spec={"pins": pins}, spec_hash="monthly",
                           pins=pins, bindings={"slots": {"main": {"source_id": sid}}}))
    session.add(AppGrant(app_id=aid, principal_kind="user", principal="reader", role="use"))
    await session.commit()
    return sid, asset


@pytest.mark.parametrize("scene", CASES, ids=lambda scene: scene[0])
async def test_business_reader_sees_authorized_current_definitions_without_executing(iso_env, scene):
    session, client, _ = iso_env
    sid, asset = await prepare_guide(iso_env, scene)
    _, title, _, _, method, subject = scene
    count = select(func.count()).select_from(Run)
    before = await session.scalar(count)
    with _acting("reader"):
        items = await read(session, [sid], [])
        assert len(items) == 2 and {e["name"] for e in items} == {title}
        assert all(e["aliases"] == ["月度核对"] for e in items)
        refs = [entry["ref"] for entry in reversed(items)]
        details = await read(session, [sid], refs)
        assert refs == [row["ref"] for row in details]
        issued, local = sorted(details, key=lambda d: d["kind"], reverse=True)
        assert issued["kind"] == "published" and issued["inclusion"] == "含撤销记录"
        assert local["inclusion"] == "仅计入目录确认的有效记录"
        assert local["subject"] == subject and local["calculation"] == method
        assert local["date_basis"] == "业务发生日" and local["owner"] == ""
        assert "核对" + subject == local["definition"]
        _no_internals(details, workflow_id=asset["workflow_id"])
        assert not any(k in str(details) for k in ("eligible", "visitor", "db_query__", "biz_day", sid))
        assert await read(session, ["unknown"], []) == []
    with _acting("other"):
        assert await read(session, [], []) == []
        with pytest.raises(HTTPException) as revoked:
            await read(session, [], refs)
        assert revoked.value.status_code == 409
    metric = await session.scalar(select(SemanticMetric).filter_by(key="eligible_total"))
    metric.version += 1
    await session.commit()
    stale = await client.post(ENDPOINT, json={"refs": refs})
    assert stale.status_code == 409 and title not in stale.text
    assert await session.scalar(count) == before


@pytest.mark.skipif(not os.getenv("AGENTLAB_MODELING_DIST"), reason="requires production UI and Chrome")
@pytest.mark.parametrize("scene", CASES, ids=lambda scene: scene[0])
async def test_reader_compares_definitions_in_browser(iso_env, scene):
    session, _, tmp = iso_env
    sid, _ = await prepare_guide(iso_env, scene)
    industry, name, unit, _, method, subject = scene
    static = FastAPI()
    mount_web(static, Path(os.environ["AGENTLAB_MODELING_DIST"]).resolve())
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp)) / industry
    out.mkdir(parents=True, exist_ok=True)
    root = Path(__file__).resolve().parents[2]

    async def local(scope, receive, send):
        await (app if scope["path"].startswith("/api/") else static)(scope, receive, send)

    before = await session.scalar(select(func.count()).select_from(Run))
    admin = await auth_env.turn_on_local(admin="editor", password=uuid4().hex)
    try:
        password = uuid4().hex
        await auth_env.make_user("reader", "user", password=password)
        enabled = await admin.put("/api/auth/settings", json={"user_can_chat": True})
        assert enabled.status_code == 200 and enabled.json()["user_can_chat"]
        async with asyncio.timeout(120):
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                server = uvicorn.Server(uvicorn.Config(local, lifespan="off", access_log=False, log_level="error"))
                task = asyncio.create_task(server.serve(sockets=[sock]))
                try:
                    while not server.started:
                        assert not task.done()
                        await asyncio.sleep(.05)
                    browser = await asyncio.create_subprocess_exec(
                        "node", str(root / "scripts/check-definition-guide.mjs"), str(sock.getsockname()[1]), str(out),
                        stdin=asyncio.subprocess.PIPE, cwd=root,
                    )
                    try:
                        await browser.communicate(json.dumps(dict(
                            password=password, name=name, unit=unit, method=method, subject=subject, sid=sid,
                        )).encode())
                        assert browser.returncode == 0
                    finally:
                        if browser.returncode is None:
                            browser.kill()
                            await browser.wait()
                finally:
                    server.should_exit = True
                    await task
        assert await session.scalar(select(func.count()).select_from(Run)) == before
    finally:
        await admin.aclose()
        remember_settings({})
