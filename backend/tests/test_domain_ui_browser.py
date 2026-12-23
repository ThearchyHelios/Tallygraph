"""Use the production bundle, a temporary app DB and real uploaded workbooks."""
import asyncio
import os
from pathlib import Path
import socket
from urllib.parse import urlsplit

from fastapi import FastAPI
from openpyxl import Workbook
import pytest
import uvicorn

from app.main import app
from app.web import mount_web
from tests.appdb import isolated_sqlite_app_db


def workbook(path, title, rows):
    book = Workbook()
    sheet = book.active
    sheet.title = title
    for row in rows:
        sheet.append(row)
    book.save(path)


@pytest.mark.skipif(not os.getenv("AGENTLAB_MODELING_DIST"), reason="requires production UI and Chrome")
@pytest.mark.parametrize("scene", ["retail", "subscriptions", "support"])
async def test_domain_workspace(scene, tmp_path):
    root = Path(__file__).resolve().parents[2]
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp_path)) / scene
    out.mkdir(parents=True, exist_ok=True)
    if scene == "retail":
        workbook(out / "business.xlsx", "sales_log", [
            ["biz_date", "branch", "amount", "goal"],
            ["2026-04-08", "S1", 77, 100],
            ["2026-04-15", "S1", 120, 100],
        ])
        rows = [("2026-04-08", 77), ("2026-04-15", 120)]
        spec = "销售达成率为销售额除以销售目标，允许超额。"
    elif scene == "support":
        workbook(out / "business.xlsx", "feedback", [
            ["biz_date", "branch", "score", "respondents"],
            ["2026-04-08", "S1", 5, 3], ["2026-04-12", "S1", 1, 1],
            ["2026-04-14", "S1", 2, 1], ["2026-04-17", "S1", 4, 1],
        ])
        rows = [("2026-04-06", 4), ("2026-04-13", 3)]
        spec = "客服满意度按周汇总，以答卷人数为权重，统计平均评分。"
    else:
        workbook(out / "business.xlsx", "visits", [
            ["biz_date", "branch", "member_id"],
            ["2026-04-08", "S1", "a"], ["2026-04-10", "S1", "a"], ["2026-04-15", "S1", "b"],
            ["2026-05-08", "S1", "b"], ["2026-05-10", "S1", "b"], ["2026-05-15", "S1", "b"],
        ])
        rows = [("2026-04", 2), ("2026-05", 1)]
        spec = "月活用户按每月不同的会员标识统计。"
    (out / "spec.md").write_text(spec, encoding="utf-8")
    workbook(out / "ledger.xlsx", "reference", [["period", "expected_value"], *rows])

    static = FastAPI()
    mount_web(static, Path(os.environ["AGENTLAB_MODELING_DIST"]).resolve())

    async def local(scope, receive, send):
        target = app if scope["path"].startswith("/api/") else static
        await target(scope, receive, send)

    model = os.getenv("AGENTLAB_WATCH_LIVE_MODEL")
    async with isolated_sqlite_app_db(tmp_path) as session, asyncio.timeout(180 if model else 120):
        if model:
            from app.core.crypto import encrypt
            from app.db.models import Provider

            endpoint = Path(os.environ["AGENTLAB_WATCH_LIVE_ENDPOINT_FILE"]).read_text().strip()
            target = urlsplit(endpoint)
            if target.scheme != "http" or target.hostname not in ("localhost", "127.0.0.1", "::1"):
                raise ValueError("The watch browser test expects an isolated loopback provider.")
            session.add(Provider(
                name="watch-assistant", kind="openai_compatible", default_model=model,
                base_url=endpoint, api_key=encrypt("local"), enabled=True,
            ))
            await session.commit()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            server = uvicorn.Server(uvicorn.Config(local, lifespan="off", access_log=False, log_level="error"))
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                while not server.started:
                    assert not task.done()
                    await asyncio.sleep(0.05)
                check = await asyncio.create_subprocess_exec(
                    "node", str(root / "scripts/check-domain-ui.mjs"),
                    str(sock.getsockname()[1]), str(out), scene, cwd=root,
                )
                try:
                    assert await check.wait() == 0
                finally:
                    if check.returncode is None:
                        check.terminate()
                        await check.wait()
            finally:
                server.should_exit = True
                await task
