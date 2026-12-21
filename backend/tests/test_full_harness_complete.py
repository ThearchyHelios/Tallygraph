"""Full Harness 完整形态端到端测试套件。

覆盖：
1. 原生 RunEvent 桥接封存与 `/api/runs/{id}/evidence`、`/api/runs/{id}/bundle.html`、WebCrypto 验真互通；
2. 嵌入式 `Harness` 门面、`@harness.tool`、`@harness.hook`、`create_harness_app()` 与 `mount_harness()`；
3. 声明式外部模型直连配置解析（无需数据库 Provider）；
4. OpenAI 兼容 `/api/v1/models` 与 `/api/v1/chat/completions`（同步 JSON + SSE 流式 `[DONE]`）；
5. 开启 `local` 登录后的 Access Key 作用域（`harness.read` / `harness.run` / `protocols.use`）与跨会话权限 IDOR 防护；
6. 会话全生命周期（query/compact/export/import/cancel/delete）、`.agentlab/catalog/` 双向同步、同步 `HarnessClient` 与离线 `@adversary`/`@cataloger`；
7. 出站 Webhook HMAC-SHA256 签名投递与投递日志；
8. MCP `prompts/*`、`agentlab://harness/*` 资源、扩展 `harness_*` 工具、A2A Harness 技能与 CLI `scaffold` / `doctor` / `mcp-stdio`。
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from click.testing import CliRunner
from fastapi import FastAPI
from sqlalchemy import select

from agentlab_harness import (
    Harness,
    HarnessBus,
    HarnessConfig,
    HarnessModelConfig,
    WebhookManager,
    create_harness_app,
    mount_harness,
    verify_webhook_signature,
)
from agentlab_harness.agent import _resolve_live_or_mock_model
from agentlab_harness.cli import cli
from agentlab_harness.config import export_workspace_from_db, init_workspace, sync_workspace_to_db
from agentlab_harness.permission import PermissionBroker, PermissionRequest
from agentlab_harness.snapshot import _render_standalone_harness_verifiable_html
from agentlab_sdk import AsyncHarnessClient, HarnessAPIError, HarnessClient
from app.auth import keys
from app.db.base import SessionLocal, init_db
from app.db.models import CatalogNote, DataSource, Run
from tests.fakes import auth_env


def _seed_sales_sqlite(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE orders (
            id INTEGER PRIMARY KEY,
            order_date TEXT NOT NULL,
            region TEXT NOT NULL,
            status TEXT NOT NULL,
            amount REAL NOT NULL
        )
        """
    )
    conn.executemany(
        "INSERT INTO orders (order_date, region, status, amount) VALUES (?, ?, ?, ?)",
        [
            ("2026-11-01", "East", "paid", 1000.0),
            ("2026-11-01", "West", "paid", 600.0),
            ("2026-11-02", "East", "paid", 1400.0),
            ("2026-11-02", "North", "cancelled", 500.0),
        ],
    )
    conn.commit()
    conn.close()


@pytest.mark.asyncio
async def test_native_harness_run_evidence_bundle_and_webcrypto(tmp_path: Path) -> None:
    """Harness 封存后的 Run 能直接打通 `/api/runs/{id}/evidence`、官方 `bundle.html`、运行级 verify/proof 与 WebCrypto 兜底验真。"""
    from app.main import app

    await init_db()
    db_file = tmp_path / "native_seal.sqlite"
    _seed_sales_sqlite(db_file)
    ds_name = f"native_ds_{uuid.uuid4().hex[:6]}"
    async with SessionLocal() as db:
        db.add(DataSource(name=ds_name, kind="sqlite", database=str(db_file), readonly=True))
        await db.commit()

    async with AsyncHarnessClient.embedded() as client:
        turn = await client.ask(f"查询数据源 {ds_name} 的 orders 订单汇总", mode="governed")
        sid = turn["session_id"]
        run_id = turn["run_id"]
        assert turn["tier"] == "formal"
        assert turn["seal"]["manifest_hash"]

        # 运行级 verify 与 proof.json
        v_run = await client.runs.verify(run_id)
        assert v_run["ok"] is True
        assert v_run["artifacts_corrupted"] == []
        assert v_run["manifest"]["ok"] is True

        proof = await client.runs.proof(run_id)
        assert proof["manifest_hash"] == turn["seal"]["manifest_hash"]
        assert any(e.get("data_sha256") for e in proof["events"])
        assert any(a.get("sha256") for a in proof["artifacts"])

        # 与核心平台 /api/runs/{id}/evidence 和 /api/runs/{id}/bundle.html 原生互通
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as raw:
            ev_resp = await raw.get(f"/api/runs/{run_id}/evidence")
            assert ev_resp.status_code == 200, ev_resp.text
            ev_body = ev_resp.json()
            assert ev_body["run_id"] == run_id
            assert ev_body["mode"] == "cited"
            assert ev_body["seal"]["sealed"] is True
            assert ev_body["seal"]["ok"] is True
            assert ev_body["reports"] and ev_body["reports"][0]["hash_ok"] is True
            assert ev_body["evidence"]

            b_resp = await raw.get(f"/api/runs/{run_id}/bundle.html")
            assert b_resp.status_code == 200, b_resp.text
            assert "<!doctype html>" in b_resp.text.lower()

        # 确认主库 Run 记录 origin_kind == "harness" 且携带 _issuance/_evidence
        async with SessionLocal() as db:
            run_row = await db.get(Run, run_id)
            assert run_row is not None
            assert run_row.origin_kind == "harness"
            assert (run_row.output or {}).get("_issuance", {}).get("tier") == "formal"
            assert isinstance((run_row.output or {}).get("_evidence"), dict)

        # 验证离线兜底 HTML 内置真实浏览器 WebCrypto SHA-256 核验脚本
        standalone = _render_standalone_harness_verifiable_html(proof)
        assert "crypto.subtle.digest('SHA-256'" in standalone
        assert proof["manifest_hash"] in standalone

        await client.delete_session(sid)


@pytest.mark.asyncio
async def test_embeddable_harness_facade_plugins_and_asgi_mount(tmp_path: Path) -> None:
    """外部项目可通过 `Harness`、`@harness.tool`、`@harness.hook`、`create_harness_app()` 与 `mount_harness()` 直接复用全套框架。"""
    sales_db = tmp_path / "embed_sales.sqlite"
    _seed_sales_sqlite(sales_db)

    events_seen: list[str] = []
    async with Harness(
        workspace=tmp_path,
        model={"kind": "mock"},
        api_keys=["ext-secret-key"],
    ) as h:
        ds_name = f"embed_sales_{uuid.uuid4().hex[:6]}"
        ds_info = await h.register_sqlite(ds_name, sales_db, description="Embedded test DB")
        assert ds_info["tables_count"] == 1

        @h.tool(description="查询区域预算指标", record_evidence=True)
        def lookup_budget(region: str) -> dict[str, Any]:
            return {"region": region, "budget": 3000.0}

        @h.hook("before_turn")
        def on_before(payload: dict[str, Any]) -> dict[str, Any]:
            events_seen.append("before_turn")
            return {"prompt": payload["prompt"]}

        @h.hook("on_seal")
        def on_seal(payload: dict[str, Any]) -> None:
            events_seen.append(f"on_seal:{payload['seal']['tier']}")

        @h.hook("after_tool")
        def on_after_tool(payload: dict[str, Any]) -> None:
            events_seen.append(f"after_tool:{payload['tool']}")

        turn = await h.ask(f"查询数据源 {ds_name} 的 orders 订单总额", mode="governed")
        sid = turn["session_id"]
        assert turn["tier"] == "formal"
        assert "before_turn" in events_seen
        assert "on_seal:formal" in events_seen

        # 直接调用自定义插件工具并自动记录内容寻址证据 T1
        t_res = await h.invoke_tool("lookup_budget", {"region": "East"}, session_id=sid)
        assert t_res["ok"] is True
        assert "3000.0" in t_res["output"]
        assert "T1" in t_res["evidence_added"]
        assert "after_tool:lookup_budget" in events_seen

        # 独立 Headless ASGI 工厂 + Bearer API Key 鉴权
        standalone_app = create_harness_app(
            harness=h,
            api_keys=["ext-secret-key"],
            include_openai_compat=True,
            include_mcp=False,
            include_a2a=False,
        )
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=standalone_app), base_url="http://ext.local") as raw:
            assert (await raw.get("/health")).status_code == 200
            assert (await raw.get("/api/harness/status")).status_code == 401
            assert (await raw.get("/api/harness/status", headers={"Authorization": "Bearer wrong"})).status_code == 401

            auth_hdr = {"Authorization": "Bearer ext-secret-key"}
            st = await raw.get("/api/harness/status", headers=auth_hdr)
            assert st.status_code == 200
            caps = await raw.get("/api/harness/capabilities", headers=auth_hdr)
            assert caps.status_code == 200
            tool_names = [t["name"] for t in caps.json()["tools"]]
            assert "lookup_budget" in tool_names

            # OpenAI 兼容网关同步 + 流式
            models_resp = await raw.get("/api/v1/models", headers=auth_hdr)
            assert models_resp.status_code == 200
            model_ids = [m["id"] for m in models_resp.json()["data"]]
            assert "agentlab-harness-governed" in model_ids

            oai_sync = await raw.post(
                "/api/v1/chat/completions",
                headers=auth_hdr,
                json={
                    "model": "agentlab-harness-governed",
                    "messages": [{"role": "user", "content": f"核实数据源 {ds_name} orders 总额"}],
                },
            )
            assert oai_sync.status_code == 200, oai_sync.text
            oai_data = oai_sync.json()
            assert oai_data["object"] == "chat.completion"
            assert oai_data["choices"][0]["message"]["content"]
            assert oai_data["x_agentlab"]["manifest_hash"]
            assert oai_sync.headers.get("x-harness-session-id") == oai_data["x_agentlab"]["session_id"]

            oai_stream = await raw.post(
                "/api/v1/chat/completions",
                headers=auth_hdr,
                json={
                    "model": "agentlab-harness-explore",
                    "stream": True,
                    "messages": [{"role": "user", "content": f"流式核实数据源 {ds_name} orders"}],
                },
            )
            assert oai_stream.status_code == 200
            assert "text/event-stream" in oai_stream.headers.get("content-type", "")
            assert "chat.completion.chunk" in oai_stream.text
            assert "data: [DONE]" in oai_stream.text

        # 挂载到已有第三方 FastAPI 应用（自定义路由 + 挂载前缀）
        host_app = FastAPI()

        @host_app.get("/biz/ping")
        async def _ping() -> dict[str, bool]:
            return {"ok": True}

        mount_harness(host_app, harness=h, prefix="/embedded", api_keys=["mount-token"])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=host_app), base_url="http://host.local") as raw:
            assert (await raw.get("/biz/ping")).json() == {"ok": True}
            assert (await raw.get("/embedded/api/harness/status")).status_code == 401
            ok_r = await raw.get("/embedded/api/harness/status", headers={"Authorization": "Bearer mount-token"})
            assert ok_r.status_code == 200


@pytest.mark.asyncio
async def test_declarative_external_llm_model_config() -> None:
    """工作区 `HarnessModelConfig` 显式声明外部 OpenAI 兼容端点时无需 Web UI 数据库 Provider 即可解析出真实模型客户端。"""
    cfg_mock = HarnessConfig(model=HarnessModelConfig(kind="mock", model="mock-fast"))
    _, lbl_m, is_mock = await _resolve_live_or_mock_model(cfg_mock)
    assert is_mock is True
    assert "mock" in lbl_m

    cfg_ext = HarnessConfig(
        model=HarnessModelConfig(
            kind="openai_compatible",
            base_url="http://127.0.0.1:11434/v1",
            model="qwen3:8b",
            api_key="dummy-local-key",
        )
    )
    model_obj, lbl_ext, is_mock_ext = await _resolve_live_or_mock_model(cfg_ext)
    assert is_mock_ext is False
    assert lbl_ext == "openai_compatible/qwen3:8b"
    assert model_obj is not None


@pytest.mark.asyncio
async def test_access_key_scopes_and_permission_idor(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证开启 local 登录下 `harness.read` / `harness.run` / `protocols.use` 作用域隔离，以及跨会话权限 IDOR 拦截。"""
    monkeypatch.setattr(keys, "RATE_PER_MINUTE", 10_000)
    await auth_env.reset()
    await auth_env.turn_on_local()
    try:
        svc = await auth_env.make_service()
        _, read_secret = await auth_env.make_key(svc, name="harness-reader", scopes=("harness.read",))
        _, full_secret = await auth_env.make_key(
            svc, name="harness-runner", scopes=("harness.read", "harness.run", "protocols.use")
        )

        c_read = auth_env.keyed(read_secret)
        assert (await c_read.get("/api/harness/status")).status_code == 200
        assert (await c_read.get("/api/harness/capabilities")).status_code == 200
        r_forbid = await c_read.post("/api/harness/sessions", json={"title": "denied"})
        assert r_forbid.status_code == 403 and r_forbid.json()["code"] == "key_scope_missing"
        r_proto = await c_read.get("/api/v1/models")
        assert r_proto.status_code == 403 and r_proto.json()["code"] == "key_scope_missing"

        c_full = auth_env.keyed(full_secret)
        created = await c_full.post("/api/harness/sessions", json={"title": "keyed-session", "mode": "governed"})
        assert created.status_code == 200
        sid = created.json()["id"]

        # 受保护的本地工作区同步仍不对 Access Key 开放
        ws_sync = await c_full.post("/api/harness/workspace/sync", json={})
        assert ws_sync.status_code == 403 and ws_sync.json()["code"] == "key_route_forbidden"

        # 开放协议网关均可使用 Access Key 调通
        assert (await c_full.get("/api/v1/models")).status_code == 200
        mcp_r = await c_full.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "prompts/list"})
        assert mcp_r.status_code == 200
        assert len(mcp_r.json()["result"]["prompts"]) >= 4

        a2a_card = await c_full.get("/api/a2a/agent-card")
        assert a2a_card.status_code == 200
        skill_ids = [s["id"] for s in a2a_card.json()["skills"]]
        assert "harness:governed" in skill_ids

        # 跨会话权限 IDOR 拦截测试
        broker = PermissionBroker()
        req = PermissionRequest(
            id="perm_idor_test",
            session_id="hs_session_owner",
            turn_id="t1",
            category="datasource_write",
            tool_name="datasource_query",
            summary="write",
        )
        broker._pending[req.id] = req
        with pytest.raises(KeyError):
            broker.reply(req.id, "once", session_id="hs_other_attacker")
        resolved = broker.reply(req.id, "once", session_id="hs_session_owner")
        assert resolved["status"] == "approved_once"

        await c_full.delete(f"/api/harness/sessions/{sid}")
    finally:
        await auth_env.reset()


@pytest.mark.asyncio
async def test_session_lifecycle_catalog_sync_subagents_and_sync_sdk(tmp_path: Path) -> None:
    """验证会话 query/compact/export/import/delete、.agentlab/catalog/ 双向同步、离线 @adversary/@cataloger 与同步 HarnessClient。"""
    await init_db()
    db_file = tmp_path / "lifecycle.sqlite"
    _seed_sales_sqlite(db_file)
    ds_name = f"lc_ds_{uuid.uuid4().hex[:6]}"
    async with SessionLocal() as db:
        ds = DataSource(name=ds_name, kind="sqlite", database=str(db_file), readonly=True)
        db.add(ds)
        await db.flush()
        db.add(
            CatalogNote(
                source_id=ds.id,
                table_name="orders",
                notes={"grain": {"value": "每行一笔订单", "status": "confirmed", "source": "human"}},
                version=1,
                updated_by="test",
            )
        )
        await db.commit()
        ds_id = ds.id

    # 1. .agentlab/catalog/ 双向导出与导入恢复
    ws_dir = tmp_path / "ws"
    init_workspace(ws_dir, name="cat-sync-test")
    async with SessionLocal() as db:
        exp = await export_workspace_from_db(db, start_dir=ws_dir)
        assert any(ds_name in fn for fn in exp["catalog_files"])
        # 删除库中 CatalogNote 后再 sync 回库
        note = (
            await db.execute(select(CatalogNote).where(CatalogNote.source_id == ds_id, CatalogNote.table_name == "orders"))
        ).scalar_one()
        await db.delete(note)
        await db.commit()

    async with SessionLocal() as db:
        syn = await sync_workspace_to_db(db, start_dir=ws_dir)
        assert syn["synced_catalog_tables"] >= 1
        restored = (
            await db.execute(select(CatalogNote).where(CatalogNote.source_id == ds_id, CatalogNote.table_name == "orders"))
        ).scalar_one_or_none()
        assert restored is not None
        assert restored.notes["grain"]["value"] == "每行一笔订单"

    # 2. 会话全生命周期 + 离线 @adversary & @cataloger
    async with AsyncHarnessClient.embedded() as client:
        s = await client.sessions.create(title="生命周期验证", mode="governed")
        sid = s["id"]
        q = await client.sessions.query(sid, ds_name, 'SELECT COUNT(*) AS cnt, SUM(amount) AS total FROM "orders"')
        assert q["alias"] == "Q1"
        assert q["snapshot"]["row_count"] == 1

        # 触发离线 @adversary 与 @cataloger
        adv = await client.sessions.run_subagent(sid, "adversary", task="审计当前查询")
        assert "反方审稿报告" in adv["answer"]
        cat = await client.sessions.run_subagent(sid, "cataloger", task="探查目录")
        assert "数据目录探查" in cat["answer"]

        # 多轮后压缩会话，验证证据台账完整保留
        await client.sessions.run_turn(sid, f"核实 {ds_name} orders 金额")
        comp = await client.sessions.compact(sid, keep_recent=1)
        assert comp["compacted"] is True
        assert comp["remaining_turns"] == 1
        assert comp["evidence_count"] >= 1

        # 导出并重新导入会话归档
        archive = await client.sessions.export(sid)
        assert archive["format"] == "agentlab.harness.session.v1"
        assert archive["artifacts"]
        imported = await client.sessions.import_archive(archive)
        assert imported["id"] != sid
        assert "Q1" in imported["evidence_catalog"]

        # 404 错误映射为结构化 HarnessAPIError
        with pytest.raises(HarnessAPIError) as exc_info:
            await client.sessions.get("hs_nonexistent_12345")
        assert exc_info.value.status_code == 404

        await client.sessions.delete(sid)
        await client.sessions.delete(imported["id"])

    # 3. 同步客户端 HarnessClient 冒烟测试
    with HarnessClient.embedded() as sync_client:
        st = sync_client.status()
        assert st["version"] == "0.2.0"
        ds_list = sync_client.list_datasources()
        assert any(d["name"] == ds_name for d in ds_list)


@pytest.mark.asyncio
async def test_webhook_hmac_signature_and_delivery() -> None:
    """出站 Webhook 收到总线事件后应计算正确 HMAC-SHA256 签名并记录成功投递日志。"""
    received: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        received.append(
            {
                "url": str(request.url),
                "event": request.headers.get("x-agentlab-event"),
                "delivery": request.headers.get("x-agentlab-delivery"),
                "signature": request.headers.get("x-agentlab-signature"),
                "body": request.content,
            }
        )
        return httpx.Response(200, json={"received": True})

    bus = HarnessBus()
    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    mgr = WebhookManager(bus=bus, http_client=mock_client)
    try:
        reg = mgr.register(
            "https://hooks.example.com/agentlab",
            events=["session.sealed"],
            secret="super-webhook-secret",
            description="Test HMAC hook",
        )
        assert reg["has_secret"] is True
        assert "secret" not in reg

        bus.publish("turn.started", session_id="hs_wh_1", data={"x": 1})
        bus.publish("session.sealed", session_id="hs_wh_1", run_id="run_1", data={"manifest_hash": "abc123"})
        await mgr.flush(timeout_s=3.0)

        assert len(received) == 1
        rec = received[0]
        assert rec["event"] == "session.sealed"
        assert rec["delivery"]
        assert verify_webhook_signature("super-webhook-secret", rec["body"], rec["signature"] or "") is True
        assert verify_webhook_signature("wrong-secret", rec["body"], rec["signature"] or "") is False

        deliveries = mgr.list_deliveries(reg["id"])
        assert len(deliveries) == 1
        assert deliveries[0]["ok"] is True
        assert deliveries[0]["status_code"] == 200
        mgr.unregister(reg["id"])
    finally:
        await mock_client.aclose()


@pytest.mark.asyncio
async def test_mcp_prompts_resources_tools_and_a2a_harness_skills(tmp_path: Path) -> None:
    """验证 MCP prompts/list|get、agentlab://harness/* 资源、新 harness_* 工具，以及 A2A Harness 技能执行。"""
    from app.main import app

    await init_db()
    db_file = tmp_path / "proto.sqlite"
    _seed_sales_sqlite(db_file)
    ds_name = f"proto_ds_{uuid.uuid4().hex[:6]}"
    async with SessionLocal() as db:
        db.add(DataSource(name=ds_name, kind="sqlite", database=str(db_file), readonly=True))
        await db.commit()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # MCP initialize -> prompts capability
        init_r = await client.post(
            "/api/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        )
        assert init_r.status_code == 200
        assert "prompts" in init_r.json()["result"]["capabilities"]

        # MCP prompts/list & prompts/get
        pl = await client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "prompts/list"})
        p_names = [p["name"] for p in pl.json()["result"]["prompts"]]
        assert {"governed_analysis", "anomaly_attribution", "caliber_audit", "blind_recompute"} <= set(p_names)

        pg = await client.post(
            "/api/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "prompts/get",
                "params": {"name": "governed_analysis", "arguments": {"question": "核查营收", "datasource": ds_name}},
            },
        )
        assert "harness_query_grounded" in pg.json()["result"]["messages"][0]["content"]["text"]

        # MCP resources/list & resources/read for harness
        rl = await client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 4, "method": "resources/list"})
        uris = [r["uri"] for r in rl.json()["result"]["resources"]]
        assert "agentlab://harness/status" in uris
        assert "agentlab://harness/ontology" in uris

        rr = await client.post(
            "/api/mcp",
            json={"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": "agentlab://harness/status"}},
        )
        status_doc = json.loads(rr.json()["result"]["contents"][0]["text"])
        assert status_doc["version"] == "0.2.0"

        # MCP new harness tools
        tl = await client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 6, "method": "tools/list"})
        t_names = {t["name"] for t in tl.json()["result"]["tools"]}
        assert {"harness_list_datasources", "harness_list_calibers", "harness_run_subagent", "harness_export_proof"} <= t_names

        ds_call = await client.post(
            "/api/mcp",
            json={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "harness_list_datasources", "arguments": {}}},
        )
        assert ds_call.json()["result"]["isError"] is False
        assert any(d["name"] == ds_name for d in ds_call.json()["result"]["structuredContent"]["datasources"])

        # A2A Harness skills: harness:governed -> harness:verify
        a2a_run = await client.post(
            "/api/a2a",
            json={
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tasks/send",
                "params": {
                    "skill_id": "harness:governed",
                    "message": {"role": "user", "parts": [{"type": "text", "text": f"查询数据源 {ds_name} orders 汇总"}]},
                },
            },
        )
        assert a2a_run.status_code == 200
        a2a_task = a2a_run.json()["result"]
        assert a2a_task["status"]["state"] == "completed"
        h_data = a2a_task["artifacts"][0]["parts"][1]["data"]
        assert h_data["tier"] == "formal"
        h_sid = h_data["session_id"]

        a2a_ver = await client.post(
            "/api/a2a",
            json={
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tasks/send",
                "params": {
                    "skill_id": "harness:verify",
                    "message": {"role": "user", "parts": [{"type": "data", "data": {"session_id": h_sid}}]},
                },
            },
        )
        assert a2a_ver.json()["result"]["artifacts"][0]["parts"][1]["data"]["ok"] is True


def test_cli_scaffold_doctor_and_mcp_stdio(tmp_path: Path) -> None:
    """验证 CLI `scaffold`（python/ts）与 `mcp-stdio` JSON-RPC 帧交互。"""
    runner = CliRunner()

    py_dir = tmp_path / "starter_py"
    res_py = runner.invoke(cli, ["scaffold", str(py_dir), "--lang", "python"])
    assert res_py.exit_code == 0, res_py.output
    assert (py_dir / "agentlab.json").is_file()
    assert (py_dir / "main.py").is_file()

    ts_dir = tmp_path / "starter_ts"
    res_ts = runner.invoke(cli, ["scaffold", str(ts_dir), "--lang", "ts"])
    assert res_ts.exit_code == 0, res_ts.output
    assert (ts_dir / "package.json").is_file()
    assert (ts_dir / "index.ts").is_file()

    # 子进程测试 `mcp-stdio` NDJSON 帧收发
    repo_root = Path(__file__).resolve().parents[2]
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": ":".join(
            [
                str(repo_root / "packages" / "harness" / "src"),
                str(repo_root / "packages" / "sdk-py" / "src"),
                str(repo_root / "packages" / "tui" / "src"),
                str(repo_root / "backend"),
            ]
        ),
        "AGENTLAB_DATA_DIR": str(tmp_path / "stdio_data"),
    }
    req_lines = (
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "prompts/list"})
        + "\n"
    )
    proc = subprocess.run(
        [sys.executable, "-m", "agentlab_harness.cli", "mcp-stdio"],
        input=req_lines,
        text=True,
        capture_output=True,
        env=env,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [json.loads(ln) for ln in proc.stdout.strip().splitlines() if ln.strip()]
    assert len(lines) == 2
    assert lines[0]["id"] == 1 and "prompts" in lines[0]["result"]["capabilities"]
    assert lines[1]["id"] == 2 and len(lines[1]["result"]["prompts"]) >= 4


@pytest.mark.asyncio
async def test_audit_security_isolation_and_protocol_contracts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """全量审计回归：验证 api_key_env 拦截、跨租户会话隔离、已发布工作流 MCP/A2A 鉴权、子 Agent 封存与嵌入式 DB 隔离。"""
    from app.core.config import settings
    from app.db.models import Workflow, WorkflowVersion
    from app.main import app

    monkeypatch.setattr(keys, "RATE_PER_MINUTE", 10_000)
    await init_db()

    # 1. 嵌入式 Harness(data_dir=...) 应完全隔离 SQLite，不污染外层主库
    iso_dir = tmp_path / "iso_harness_data"
    sample_db = tmp_path / "iso_biz.sqlite"
    _seed_sales_sqlite(sample_db)
    iso_ds_name = f"iso_only_{uuid.uuid4().hex[:6]}"
    async with Harness(workspace=tmp_path, data_dir=iso_dir, model={"kind": "mock"}) as h_iso:
        await h_iso.register_sqlite(iso_ds_name, sample_db)
        assert (iso_dir / "agentlab.db").is_file()
    async with SessionLocal() as outer_db:
        leaked = (await outer_db.execute(select(DataSource).where(DataSource.name == iso_ds_name))).scalar_one_or_none()
        assert leaked is None

    # 2. 禁止通过 /api/harness/datasources 将平台自身 agentlab.db 注册为业务数据源
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as raw:
        bad_ds = await raw.post(
            "/api/harness/datasources",
            json={"name": "steal_app_db", "kind": "sqlite", "database": str(settings.db_path)},
        )
        assert bad_ds.status_code == 422

        # 3. 子 Agent 轮次（含 OpenAI agentlab-harness-investigator / @adversary）均产生真实 SHA-256 封存
        s_resp = await raw.post("/api/harness/sessions", json={"title": "subagent-seal", "mode": "governed"})
        sid_sub = s_resp.json()["id"]
        sub_turn = await raw.post(f"/api/harness/sessions/{sid_sub}/subagents/adversary", json={"task": "核查口径"})
        assert sub_turn.status_code == 200
        sub_body = sub_turn.json()
        assert sub_body["seal"]["manifest_hash"]
        ver_sub = await raw.get(f"/api/harness/runs/{sub_body['run_id']}/verify")
        assert ver_sub.status_code == 200 and ver_sub.json()["ok"] is True

        # 不存在的 run_id 返回 404 而非 500
        assert (await raw.get("/api/harness/runs/nonexistent_run_999/verify")).status_code == 404
        assert (await raw.get("/api/harness/runs/nonexistent_run_999/proof.json")).status_code == 404
        await raw.delete(f"/api/harness/sessions/{sid_sub}")

    # 4. 开启登录后：拦截 api_key_env 与权限放宽、跨密钥会话隔离、已发布工作流下 MCP/A2A + /.well-known/agent.json 正常响应
    await auth_env.reset()
    await auth_env.turn_on_local()
    wf_id: str | None = None
    try:
        async with SessionLocal() as db:
            wf = Workflow(name="审计测试发布流", published_version=1, graph={"nodes": [], "edges": []})
            db.add(wf)
            await db.flush()
            wf_id = wf.id
            db.add(WorkflowVersion(workflow_id=wf.id, version=1, graph={"nodes": [], "edges": []}))
            await db.commit()

        svc_a = await auth_env.make_service("svc-audit-a")
        svc_b = await auth_env.make_service("svc-audit-b")
        _, key_a = await auth_env.make_key(svc_a, scopes=("harness.read", "harness.run", "protocols.use"))
        _, key_b_ro = await auth_env.make_key(svc_b, scopes=("harness.read", "protocols.use"))

        ca = auth_env.keyed(key_a)
        cb = auth_env.keyed(key_b_ro)

        # 拒绝通过 HTTP 会话读取服务端环境变量 api_key_env 或放宽权限
        r_env = await ca.post("/api/harness/sessions", json={"model": {"api_key_env": "AGENTLAB_SECRET_KEY"}})
        assert r_env.status_code == 403
        r_perm = await ca.post("/api/harness/sessions", json={"permissions": {"datasource_write": "allow"}})
        assert r_perm.status_code == 403

        # 跨密钥会话隔离：svc_a 创建的会话对 svc_b 不可见且禁止读取
        sa = (await ca.post("/api/harness/sessions", json={"title": "tenant-a-only"})).json()
        assert all(item["id"] != sa["id"] for item in (await cb.get("/api/harness/sessions")).json()["sessions"])
        assert (await cb.get(f"/api/harness/sessions/{sa['id']}")).status_code == 403

        # 存在已发布工作流时，MCP tools/list、A2A agent-card 与 /.well-known/agent.json 均不崩溃（can_read_workflow）
        mcp_list = await cb.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert mcp_list.status_code == 200 and "result" in mcp_list.json()
        wk_card = await cb.get("/.well-known/agent.json")
        assert wk_card.status_code == 200 and "skills" in wk_card.json()

        # 只读密钥（无 harness.run）通过 MCP/A2A 调用执行类工具/技能应被拦截
        mcp_mut = await cb.post(
            "/api/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "harness_run", "arguments": {"prompt": "hi"}}},
        )
        assert mcp_mut.json()["result"]["isError"] is True

        await ca.delete(f"/api/harness/sessions/{sa['id']}")
    finally:
        if wf_id:
            async with SessionLocal() as db:
                from sqlalchemy import delete

                await db.execute(delete(WorkflowVersion).where(WorkflowVersion.workflow_id == wf_id))
                await db.execute(delete(Workflow).where(Workflow.id == wf_id))
                await db.commit()
        await auth_env.reset()
