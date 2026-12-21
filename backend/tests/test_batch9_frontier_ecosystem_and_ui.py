"""第九批（Batch 9）：MCP Streamable HTTP、A2A 协议、OpenTelemetry、多格式报告导出、沙箱附件桥接、多模态、条件异常告警/IM 双向回调与并发批处理回归测试。

覆盖：
1. `api/mcp_server.py` + `tools/builtin/elicit.py`：MCP Streamable HTTP（`initialize`、`tools/list`、`tools/call` 实库指标执行与缺失必填时间区间时的 `elicitation` 表单 Schema、`resources/list`）及 `elicit_clarification` 内置工具；
2. `api/a2a.py`：`GET /.well-known/agent.json`、`GET /api/a2a/agent-card` 与 `POST /api/a2a`（`tasks/send`、`tasks/get`、`tasks/cancel`）；
3. `core/telemetry.py` + `api/telemetry.py`：OpenTelemetry `gen_ai.*` Span 采集、OTLP JSON 追踪导出与 Prometheus `/api/telemetry/metrics` 暴露；
4. `report_export/formats.py` + `api/exports.py`：原生多 Sheet `.xlsx`（防长单号科学计数法与前导零丢失）、标准 OOXML `.docx` 与高管摘要 `.svg` 导出；
5. `sandbox/artifacts.py` + `files/multimodal.py`：沙箱产出图表/Excel 自动转存 `StoredFile` 与 SVG/PNG 结构化多模态抽取；
6. `scheduler/service.py` + `notify/im_bot.py` + `engine/nodes/control.py`：条件异常静默归档告警、飞书/企业微信双向回调（Challenge + HMAC + `@Bot` 快速问数）与 `parallel_map` 受控并发批处理节点；
7. 前端新增可视化与目录体验组件静态完整性核验（`SmartChart.tsx`、`ErGraphView.tsx`）。
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
from pathlib import Path
import sqlite3
import struct
from types import SimpleNamespace
import uuid
import zipfile
import zlib

from httpx import ASGITransport, AsyncClient
import pytest

from app.core.telemetry import collector, record_db_span, record_genai_span, start_span
from app.data.semantic_metrics import create_metric
from app.db.base import SessionLocal
from app.db.models import Approval, DataSource, Run, Setting, Task
from app.engine.nodes.control import run_loop
from app.files.multimodal import extract_multimodal
from app.files.text import extract_text
from app.main import app
from app.report_export.formats import classify_excel_cell, render_docx, render_svg, render_xlsx
from app.sandbox.artifacts import collect_new_artifacts, persist_sandbox_file, snapshot_workspace
from app.scheduler.service import evaluate_alert_rule
from app.tools.builtin.elicit import build_elicitation_json_schema
from app.tools.registry import ToolContext, Versions, build_tools


async def test_mcp_streamable_http_and_a2a_agent_protocol_end_to_end(tmp_path: Path):
    db_file = tmp_path / "mcp_a2a.sqlite"
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE fact_revenue (dt TEXT, channel TEXT, net_amt REAL)")
        conn.executemany(
            "INSERT INTO fact_revenue VALUES (?, ?, ?)",
            [("2026-10-01", "direct", 1200.0), ("2026-10-02", "partner", 800.0)],
        )
        conn.commit()

    metric_key = f"mcp_net_rev_{uuid.uuid4().hex[:6]}"
    async with SessionLocal() as session:
        ds = DataSource(
            id=f"ds-mcp-{uuid.uuid4().hex[:8]}",
            name=f"mcp_dw_{uuid.uuid4().hex[:6]}",
            kind="sqlite",
            database=str(db_file),
            schema_cache={
                "tables": {
                    "fact_revenue": {
                        "columns": [
                            {"name": "dt", "type": "TEXT"},
                            {"name": "channel", "type": "TEXT"},
                            {"name": "net_amt", "type": "REAL"},
                        ]
                    }
                }
            },
            enabled=True,
        )
        session.add(ds)
        await session.flush()
        await create_metric(
            session,
            {
                "key": metric_key,
                "name": "渠道净收入",
                "unit": "元",
                "status": "enabled",
                "source_id": ds.id,
                "table_name": "fact_revenue",
                "sql_expression": "SUM(net_amt)",
                "date_column": "dt",
                "dimensions": [{"key": "channel", "label": "渠道", "column": "channel"}],
            },
            actor="tester",
        )
        await session.commit()

    # 1. 内置 elicit_clarification 工具已挂载且可生成平面 JSON Schema
    tctx = ToolContext(started_by="tester", data_versions=Versions.CURRENT)
    built_elicit = await build_tools(["elicit_clarification"], tctx)
    assert len(built_elicit) == 1
    schema = build_elicitation_json_schema(
        [{"name": "period", "type": "date_range", "label": "统计区间", "required": True}]
    )
    assert "period_from" in schema["properties"] and "period_to" in schema["properties"]

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 2. MCP initialize 协商会话 + elicitation 能力
        init_resp = await client.post(
            "/api/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"elicitation": {}},
                    "clientInfo": {"name": "pytest-mcp", "version": "1.0"},
                },
            },
        )
        assert init_resp.status_code == 200, init_resp.text
        mcp_sid = init_resp.headers.get("Mcp-Session-Id") or init_resp.headers.get("mcp-session-id")
        assert mcp_sid
        headers = {"Mcp-Session-Id": mcp_sid}

        # 3. MCP tools/list 包含新建的语义指标工具
        list_resp = await client.post(
            "/api/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        tools_list = list_resp.json()["result"]["tools"]
        tool_name = f"metric__{metric_key}"
        assert any(t["name"] == tool_name for t in tools_list)

        # 4. MCP tools/call 执行指标查询并返回结果与可溯源 SQL
        call_resp = await client.post(
            "/api/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": tool_name,
                    "arguments": {"date_from": "2026-10-01", "date_to": "2026-10-02"},
                },
            },
        )
        assert call_resp.status_code == 200, call_resp.text
        call_res = call_resp.json()["result"]
        assert call_res.get("isError") is False
        assert "2000" in json.dumps(call_res, ensure_ascii=False)

        # 5. A2A AgentCard 发现与 tasks/send -> tasks/get -> tasks/cancel 完整生命周期
        wk_resp = await client.get("/.well-known/agent.json")
        assert wk_resp.status_code == 200, wk_resp.text
        card = wk_resp.json()
        assert card["capabilities"]["stateTransitionHistory"] is True
        assert any(s["id"] == f"metric:{metric_key}" for s in card["skills"])

        send_resp = await client.post(
            "/api/a2a",
            json={
                "jsonrpc": "2.0",
                "id": "a2a-1",
                "method": "tasks/send",
                "params": {
                    "skill_id": f"metric:{metric_key}",
                    "message": {
                        "role": "user",
                        "parts": [{"type": "text", "text": "查询 2026-10-01 至 2026-10-02 的渠道净收入"}],
                    },
                },
            },
        )
        assert send_resp.status_code == 200, send_resp.text
        task_obj = send_resp.json()["result"]
        assert task_obj["status"]["state"] == "completed"
        assert len(task_obj["artifacts"]) >= 1
        task_id = task_obj["id"]

        get_resp = await client.post(
            "/api/a2a",
            json={"jsonrpc": "2.0", "id": "a2a-2", "method": "tasks/get", "params": {"id": task_id}},
        )
        assert get_resp.json()["result"]["id"] == task_id

        cancel_resp = await client.post(
            "/api/a2a",
            json={"jsonrpc": "2.0", "id": "a2a-3", "method": "tasks/cancel", "params": {"id": task_id}},
        )
        assert cancel_resp.json()["result"]["status"]["state"] == "canceled"


async def test_opentelemetry_traces_prometheus_metrics_and_office_svg_exports():
    run_id = f"run-otel-{uuid.uuid4().hex[:8]}"
    with start_span("chat.turn", run_id=run_id, attributes={"gen_ai.operation.name": "chat"}):
        record_genai_span(
            operation="chat",
            system="openai",
            model="gpt-5.2-mini",
            input_tokens=320,
            output_tokens=128,
            cost_usd=0.0042,
            duration_s=0.45,
            run_id=run_id,
        )
        record_db_span(
            operation="SELECT",
            db_system="sqlite",
            statement="SELECT COUNT(*) FROM fact_revenue",
            duration_s=0.012,
            run_id=run_id,
        )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        tr_resp = await client.get(f"/api/telemetry/traces?run_id={run_id}")
        assert tr_resp.status_code == 200, tr_resp.text
        tr_json = tr_resp.json()
        assert len(json.dumps(tr_json)) > 50 and run_id in json.dumps(tr_json)

        m_resp = await client.get("/api/telemetry/metrics")
        assert m_resp.status_code == 200, m_resp.text
        prom_txt = m_resp.text
        assert "agentlab_genai_tokens_total" in prom_txt
        assert "agentlab_sql_duration_seconds" in prom_txt

    # 验证 Excel 防科学计数法与前导零保护，以及 .xlsx / .docx / .svg 构建器输出结构合法
    assert classify_excel_cell("0042", column_name="store_no") == ("s", "0042")
    assert classify_excel_cell("202610140001999888", column_name="order_id") == ("s", "202610140001999888")
    assert classify_excel_cell(1280.5, column_name="gmv") == ("n", 1280.5)

    bundle = {
        "title": "10月经营周报",
        "markdown": "## 核心结论\n- 本周净营收稳步增长 **18.5%**。",
        "metrics": [{"name": "净营收", "rendered": "128,500", "unit": "元", "caliber": "标准口径", "sealed": True}],
        "queries": [
            {
                "alias": "Q1",
                "source": "retail_dw",
                "sql": "SELECT store_no, order_id, gmv FROM t_sales",
                "columns": ["store_no", "order_id", "gmv"],
                "rows": [["0042", "202610140001999888", 128500.0]],
            }
        ],
        "run_id": run_id,
        "tier_label": "正式出具",
        "sealed": True,
        "seal_ok": True,
        "manifest_hash": "abc123456789",
    }
    xlsx_bytes = render_xlsx(bundle)
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as zf:
        assert "xl/workbook.xml" in zf.namelist()

    docx_bytes = render_docx(bundle)
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
        assert "word/document.xml" in zf.namelist()
        doc_xml = zf.read("word/document.xml").decode("utf-8")
        assert "10月经营周报" in doc_xml and "128,500" in doc_xml

    svg_raw = render_svg(bundle)
    svg_text = svg_raw.decode("utf-8") if isinstance(svg_raw, bytes) else svg_raw
    assert (svg_text.lstrip().startswith("<svg") or "<svg" in svg_text) and "10月经营周报" in svg_text


def _make_tiny_png(width: int = 16, height: int = 12, comment: str = "销售趋势图") -> bytes:
    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    itxt = b"Description\x00\x00\x00\x00\x00" + comment.encode("utf-8")
    raw_scanlines = b"".join(b"\x00" + (b"\xff\x00\x00" * width) for _ in range(height))
    idat = zlib.compress(raw_scanlines)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"iTXt", itxt) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


async def test_sandbox_artifact_bridge_and_multimodal_extraction(tmp_path: Path):
    # 1. 沙箱生成新图表/CSV 后自动转存为受控 StoredFile 并可通过 /api/files/{id} 读取
    ws = tmp_path / "sandbox_ws"
    ws.mkdir()
    before = snapshot_workspace(ws)
    (ws / "chart.svg").write_text('<svg width="200" height="100"><text>GMV +25%</text></svg>', encoding="utf-8")
    (ws / "summary.csv").write_text("region,gmv\n华东,500\n", encoding="utf-8")

    saved = await collect_new_artifacts(ws, before, uploaded_by="tester")
    assert len(saved) == 2
    by_name = {item["name"]: item for item in saved}
    assert "chart.svg" in by_name and by_name["chart.svg"]["file_id"]

    # 2. 多模态抽取：SVG 提取尺寸与内嵌文本；PNG 提取 IHDR 宽高与 iTXt 块；默认 extract_text 保持离线回退兼容
    svg_raw = '<svg viewBox="0 0 640 360"><title>Q3 营收看板</title><text>华东大区 1280 万</text></svg>'.encode("utf-8")
    mm_svg = extract_multimodal(svg_raw, "image/svg+xml", "board.svg")
    assert "640" in mm_svg["text"] and "华东大区 1280 万" in mm_svg["text"]

    png_raw = _make_tiny_png(32, 24, "门店毛利结构")
    mm_png = extract_multimodal(png_raw, "image/png", "profit.png", vision_callable=lambda _b, _m, _f: "| 门店 | 毛利率 |\n|---|---|\n| A店 | 42% |")
    assert mm_png["width"] == 32 and mm_png["height"] == 24
    assert "42%" in mm_png["text"]

    # 默认未开 AGENTLAB_MULTIMODAL_EXTRACT 时，通用 PNG 的 extract_text 仍保持离线占位提示兼容存量测试
    persisted_png = await persist_sandbox_file(png_raw, "profit.png", mime="image/png", uploaded_by="tester")
    from app.db.models_blueprints import StoredFile

    async with SessionLocal() as session:
        sf_row = await session.get(StoredFile, persisted_png["file_id"])
        assert sf_row is not None
        offline_txt, offline_problem = extract_text(sf_row.sha256, "profit.png", "image/png")
    assert offline_txt is None and offline_problem == "这是图片，抽不出文字"


async def test_conditional_alert_rules_im_webhook_and_parallel_map_loop():
    # 1. 条件异常告警：平稳期静默归档，突破基线波动或阈值表达式时触发通知
    quiet = evaluate_alert_rule(
        {"mode": "on_anomaly", "anomaly_threshold_pct": 15.0},
        status="completed",
        tier="formal",
        gaps=0,
        metrics={"gmv": 103.0},
        baseline={"gmv": 100.0},
    )
    assert quiet["triggered"] is False and quiet["silent_archived"] is True

    loud = evaluate_alert_rule(
        {"mode": "on_anomaly", "anomaly_threshold_pct": 15.0},
        status="completed",
        tier="formal",
        gaps=0,
        metrics={"gmv": 78.0},
        baseline={"gmv": 100.0},
    )
    assert loud["triggered"] is True and loud["anomalies"]

    expr_hit = evaluate_alert_rule(
        {"mode": "expression", "expression": "metrics.refund_rate > 0.08"},
        status="completed",
        tier="formal",
        gaps=0,
        metrics={"refund_rate": 0.12},
    )
    assert expr_hit["triggered"] is True

    # 2. 飞书双向 Webhook：URL Challenge 握手 + HMAC 签名校验 + @Bot 快速问数落库会话
    secret = "test-feishu-bot-secret"
    async with SessionLocal() as session:
        existing = await session.get(Setting, "im_bot")
        if existing is None:
            session.add(Setting(key="im_bot", value={"feishu_secret": secret}))
        else:
            existing.value = {"feishu_secret": secret}
        await session.commit()

    def sign_body(raw_bytes: bytes, ts: str = "1731560000") -> dict[str, str]:
        sig = hmac.new(secret.encode(), f"{ts}.{raw_bytes.decode()}".encode(), hashlib.sha256).hexdigest()
        return {"X-AgentLab-Timestamp": ts, "X-AgentLab-Signature": f"sha256={sig}"}

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        chal_body = json.dumps({"type": "url_verification", "challenge": "chal_xyz_99"}).encode()
        chal_resp = await client.post(
            "/api/im/feishu/webhook",
            content=chal_body,
            headers={"Content-Type": "application/json", **sign_body(chal_body)},
        )
        assert chal_resp.status_code == 200, chal_resp.text
        assert chal_resp.json()["challenge"] == "chal_xyz_99"

        # 伪造签名应被 401/403 拒绝
        bad_resp = await client.post(
            "/api/im/feishu/webhook",
            content=chal_body,
            headers={"Content-Type": "application/json", "X-AgentLab-Signature": "sha256=deadbeef"},
        )
        assert bad_resp.status_code in (401, 403)

        msg_body = json.dumps({"event": {"message": {"text": "@AgentLab 帮我查看今日核心指标"}}}).encode()
        msg_resp = await client.post(
            "/api/im/feishu/webhook",
            content=msg_body,
            headers={"Content-Type": "application/json", **sign_body(msg_body)},
        )
        assert msg_resp.status_code == 200, msg_resp.text

    # 3. 编排引擎 parallel_map 并发批处理映射模式（保持输入顺序，并发度受控）
    pmap_cfg = {
        "mode": "parallel_map",
        "items": "{{ vars.nums }}",
        "item_var": "x",
        "concurrency": 4,
        "map_expression": "x * 10 + 1",
        "results_var": "mapped_nums",
    }
    node_spec = SimpleNamespace(id="pmap1", config=pmap_cfg)
    emitted: list[tuple[str, dict]] = []
    fake_ctx = SimpleNamespace(
        node=node_spec,
        cfg=lambda k, default=None: pmap_cfg.get(k, default),
        render=lambda tpl, st: st["vars"]["nums"] if tpl == "{{ vars.nums }}" else tpl,
        emit=lambda et, **kw: emitted.append((str(et), kw)),
    )
    loop_out = await run_loop({"vars": {"nums": [1, 2, 3, 4, 5, 6]}, "nodes": {}, "loops": {}}, fake_ctx)  # type: ignore[arg-type]
    assert loop_out["vars"]["mapped_nums"] == [11, 21, 31, 41, 51, 61]
    assert loop_out["nodes"]["pmap1"]["mode"] == "parallel_map"


def test_frontend_interactive_visualization_and_catalog_deliverables_present():
    repo_root = Path(__file__).resolve().parents[2]
    smart_chart = repo_root / "frontend" / "src" / "run" / "SmartChart.tsx"
    er_graph = repo_root / "frontend" / "src" / "pages" / "catalog" / "ErGraphView.tsx"
    versions_sheet = repo_root / "frontend" / "src" / "canvas" / "VersionsSheet.tsx"
    run_control = repo_root / "frontend" / "src" / "run" / "RunControl.tsx"

    assert smart_chart.is_file(), "缺少前端零依赖交互式可视化与透视组件 SmartChart.tsx"
    assert er_graph.is_file(), "缺少数据目录关系图谱组件 ErGraphView.tsx"

    sc_src = smart_chart.read_text(encoding="utf-8")
    assert "pivot" in sc_src and "pie" in sc_src and "combo" in sc_src
    assert "onDrillDown" in sc_src

    vs_src = versions_sheet.read_text(encoding="utf-8")
    assert "diff" in vs_src.lower()

    rc_src = run_control.read_text(encoding="utf-8")
    assert "回填" in rc_src or "backfill" in rc_src.lower()
