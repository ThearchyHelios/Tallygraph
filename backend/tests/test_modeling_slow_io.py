"""在慢调用停住时通过独立 HTTP 请求修改建模输入，验证两种应用库的写入和结果时效性。"""
from __future__ import annotations

import asyncio
from pathlib import Path

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import event

from app.db import base
from app.main import app
from app.modeling import analyzer, verifier
from tests.appdb import isolated_sqlite_app_db

SAMPLE = "/api/modeling/samples/mfg_teep_pack/download"


@pytest.fixture
async def workspaces(tmp_path: Path):
    async with isolated_sqlite_app_db(tmp_path):
        if base.engine.dialect.name == "sqlite":
            # 保留实际 WAL 和多连接，仅缩短复现回归时等写锁的时间。
            @event.listens_for(base.engine.sync_engine, "checkout")
            def short_wait(conn, *_):
                cur = conn.cursor()
                cur.execute("PRAGMA busy_timeout=150")
                cur.close()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            data = (await client.get(f"{SAMPLE}/data_xlsx")).raise_for_status().content
            source = await client.post(
                "/api/datasources/upload", files={"file": ("factory.xlsx", data)}, data={"name": "factory"},
            )
            assert source.status_code == 201, source.text
            urls = []
            for name in ("生产分析", "独立小组"):
                res = await client.post("/api/modeling/workspaces", json={
                    "name": name, "domain_label": "离散制造", "source_ids": [source.json()["source"]["id"]],
                })
                assert res.status_code == 201, res.text
                urls.append(f"/api/modeling/workspaces/{res.json()['id']}")
            spec = (await client.get(f"{SAMPLE}/spec_docx")).raise_for_status().content
            doc = await client.post(f"{urls[0]}/documents/upload", files={"file": ("spec.docx", spec)})
            assert doc.status_code == 201, doc.text
            yield client, *urls


def _pause_stage(monkeypatch, stage):
    module, name = {
        "llm": (analyzer, "_run_modeling_llm_assist"),
        "topology": (analyzer.entity_discovery, "discover_ontology_candidates"),
        "verify": (verifier, "_eval_metric_def_for_periods"),
    }[stage]
    original = getattr(module, name)
    reached, resume = asyncio.Event(), asyncio.Event()
    metrics = set()

    async def paused(*args, **kwargs):
        # 单独试算时等第一个指标已修改、第二个指标开始查业务库，覆盖隐式 autoflush。
        if stage == "verify":
            metrics.add(args[0]["key"])
        if not reached.is_set() and (stage != "verify" or len(metrics) >= 2):
            reached.set()
            await resume.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(module, name, paused)
    return reached, resume


@pytest.mark.parametrize("stage,change", [
    ("llm", "independent"), ("topology", "independent"), ("verify", "independent"),
    ("llm", "detach"), ("topology", "detach"), ("verify", "detach"),
    ("topology", "upload"), ("verify", "answer"),
])
async def test_edit_during_slow_modeling(workspaces, monkeypatch, stage, change):
    client, current, other = workspaces
    if stage == "verify":
        analysis = await client.post(f"{current}/analyze")
        assert analysis.status_code == 200, analysis.text
        assert len([c for c in analysis.json()["candidates"] if c["kind"] == "metric"]) >= 2

    reached, resume = _pause_stage(monkeypatch, stage)
    operation = "verify" if stage == "verify" else "analyze"
    slow = asyncio.create_task(client.post(f"{current}/{operation}", json={}))
    target = other if change == "independent" else current
    try:
        await asyncio.wait_for(reached.wait(), timeout=10)
        async with asyncio.timeout(5):
            if change == "upload":
                edit = await client.post(f"{target}/documents/upload",
                                         files={"file": ("supplement.csv", b"metric,day\nyield,2026-11-30\n")})
                assert edit.status_code == 201, edit.text
                assert not edit.json()["deduplicated"]
            elif change == "answer":
                q = next(q for q in analysis.json()["questions"] if q["question_key"] == "cross_day_shift_attribution")
                edit = await client.post(f"{target}/questions/{q['id']}/resolve", json={
                    "action": "answer", "expected_revision": q["revision"], "selected_option": q["recommended_option"],
                })
                assert edit.status_code == 200, edit.text
                assert edit.json()["question"]["status"] == "answered"
            else:
                edit = await client.patch(target, json={"source_ids": []})
                assert edit.status_code == 200, edit.text
                assert edit.json()["source_ids"] == []
            committed = (await client.get(target)).raise_for_status().json()
    finally:
        resume.set()
        result = await slow

    saved = (await client.get(target)).raise_for_status().json()
    if change != "independent":
        assert result.status_code == 409, result.text
        assert result.json()["code"] == "modeling_inputs_changed"
    else:
        assert result.status_code == 200, result.text
        detail = (await client.get(current)).raise_for_status().json()
        assert detail["source_ids"]
        assert any(c["kind"] == "metric" for c in detail["candidates"])
    for field in ("source_ids", "revision", "candidates", "questions", "documents", "last_analysis_summary"):
        assert saved[field] == committed[field]


async def test_answer_is_saved_even_if_recalculation_is_superseded(workspaces, monkeypatch):
    client, current, _ = workspaces
    analysis = (await client.post(f"{current}/analyze")).raise_for_status().json()
    q = next(q for q in analysis["questions"] if q["question_key"] == "cross_day_shift_attribution")
    answer = {"action": "answer", "expected_revision": q["revision"], "selected_option": q["recommended_option"]}
    path = f"{current}/questions/{q['id']}/resolve"
    # Change the input after the decision is durable, while recalculation is still in flight.
    evaluate = verifier.evaluate_workspace_candidates

    async def change_input(*args, **kwargs):
        result = await evaluate(*args, **kwargs)
        changed = await client.patch(current, json={"source_ids": []})
        assert changed.status_code == 200, changed.text
        return result

    monkeypatch.setattr(verifier, "evaluate_workspace_candidates", change_input)
    result = await client.post(path, json=answer)
    assert result.status_code == 200, result.text
    assert result.json()["verification_notice"]
    assert result.json()["reverified_candidates"] == []
    assert result.json()["question"]["status"] == "answered"
    assert (await client.post(path, json=answer)).status_code == 409
    detail = (await client.get(current)).raise_for_status().json()
    assert detail["source_ids"] == []
    assert all(c["verification_status"] == "unverified" for c in detail["candidates"] if c["kind"] == "metric")
