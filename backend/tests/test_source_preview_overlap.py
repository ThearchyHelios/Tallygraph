"""切换手工数据源的库文件时，在途预览不能让后续请求重新连上原来的库。"""
import asyncio
from contextlib import closing
import sqlite3

from httpx import ASGITransport, AsyncClient
import pytest

from app.api import datasources
from app.main import app


def _sales_file(path, amounts):
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE orders (amount REAL NOT NULL)")
        db.executemany("INSERT INTO orders VALUES (?)", [(amount,) for amount in amounts])
        db.commit()
    return path


def _revenue(response):
    assert response.status_code == 200, response.text
    assert response.json()["columns"] == ["amount"]
    return sum(row[0] for row in response.json()["rows"])


@pytest.mark.parametrize("first", ["pending", "new"])
async def test_changing_source_during_preview_keeps_the_two_connections_separate(
    tmp_path, scratch_source, monkeypatch, first,
):
    old = _sales_file(tmp_path / "old.db", [100.5, 200, 300])
    new = _sales_file(tmp_path / "new.db", range(101, 141))
    source_id = await scratch_source("weekly_sales", old)
    path = f"/api/datasources/{source_id}"
    sample = path + "/tables/orders/sample?limit=50"

    # 只控制先后顺序。读源、保存新配置、连接缓存和实际查询均走原实现。
    ready, resume = asyncio.Event(), asyncio.Event()
    query = datasources.run_query

    async def pause_first_read(source, *args, **kwargs):
        if not ready.is_set():
            assert source.database == str(old)
            ready.set()
            await resume.wait()
        return await query(source, *args, **kwargs)

    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as analyst,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as editor,
    ):
        assert _revenue(await analyst.get(sample)) == 600.5
        monkeypatch.setattr(datasources, "run_query", pause_first_read)
        pending = asyncio.create_task(analyst.get(sample))
        try:
            await asyncio.wait_for(ready.wait(), timeout=10)
            updated = await editor.patch(path, json={"database": str(new)})
            assert updated.status_code == 200 and updated.json()["database"] == str(new)
            if first == "new":
                assert _revenue(await analyst.get(sample)) == 4820
        finally:
            resume.set()
            prior = await asyncio.wait_for(pending, timeout=10)

        saved = (await analyst.get("/api/datasources")).json()
        assert next(r["database"] for r in saved if r["id"] == source_id) == str(new)
        assert [_revenue(await analyst.get(sample)) for _ in range(3)] == [4820] * 3
        # 先前已开始的读取只使用原先确认的库。
        assert _revenue(prior) == 600.5
