"""主平台决策 API 与待办收件箱审批集成测试（~12 组精简接口 + 2 处兼容转发 + SDK）：

覆盖：
- `POST /api/decisions/intake` 与 `GET /api/decisions/context`（默认 `experimental_enabled=False`）；
- 路径 A 工作表 CRUD + `/evaluate` + 修改实测参数自动降级 provenance + `/promote`；
- 受管模型库 CRUD + `/publish` 黄金样例校验；
- 路径 B `POST /api/decisions`（同步与 `?background=true` 复用 `platform_jobs`）；
- `POST /api/decisions/{id}/submit-approval` 落库待办 `Task` → `/api/tasks/{task_id}/respond` 签批回调 → `/outcome` 偏差闭环；
- 兼容转发 `POST /api/harness/decisions` & `GET /api/harness/decisions/{id}`；
- 实验路由默认 404；
- Python SDK `AsyncHarnessClient.embedded()` 端到端调用。
"""
from __future__ import annotations

import asyncio

import httpx
import pytest

from agentlab_sdk import AsyncHarnessClient
from app.main import app


@pytest.mark.asyncio
async def test_platform_decision_api_full_lifecycle() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers={"X-AgentLab-Request": "1"},
    ) as client:
        # 1. Context 默认关闭实验特性
        ctx_r = await client.get("/api/decisions/context")
        assert ctx_r.status_code == 200
        assert ctx_r.json()["experimental_enabled"] is False

        # 实验端点未开启标志时一律 404
        assert (await client.get("/api/decisions/experimental/reservations")).status_code == 404
        assert (await client.get("/api/decisions/experimental/triggers")).status_code == 404

        # 2. 统一入口分流（离线模式 -> open_goal）
        in_r = await client.post("/api/decisions/intake", json={"problem": "如何才能够提升客流量", "use_llm": False})
        assert in_r.status_code == 200
        assert in_r.json()["intent"] == "open_goal"

        # 3. 路径 A 工作表创建（离线模式 -> template_mode=True）-> 实时滑块重算 -> 示例框架不可直接升级（422）
        ws_r = await client.post("/api/decisions/worksheets", json={"problem": "如何提升周末客流", "use_llm": False})
        assert ws_r.status_code == 200
        ws = ws_r.json()["worksheet"]
        ws_id = ws["worksheet_id"]
        assert ws["template_mode"] is True
        assert ws["build_status"] == "ready"
        assert len(ws_r.json()["evaluation"]["tornado"]) >= 1

        ev_r = await client.post(
            f"/api/decisions/worksheets/{ws_id}/evaluate",
            json={"overrides": {"target_change_rate": 0.25}},
        )
        assert ev_r.status_code == 200
        assert ev_r.json()["worksheet_id"] == ws_id

        # 列表与详情可读
        assert (await client.get("/api/decisions/worksheets")).status_code == 200
        assert (await client.get(f"/api/decisions/worksheets/{ws_id}")).status_code == 200

        # 未自定义的离线示例框架不可直接升级为受管模型（422）
        blocked_promo = await client.post(
            f"/api/decisions/worksheets/{ws_id}/promote",
            json={"model_id": "blocked-template-model"},
        )
        assert blocked_promo.status_code == 422

        # 通过 PUT 写入业务专属方案与公式后脱离示例模式，可正常升级并发布
        upd_r = await client.put(
            f"/api/decisions/worksheets/{ws_id}",
            json={
                "options": ws["options"],
                "formulas": ws["formulas"],
            },
        )
        assert upd_r.status_code == 200
        assert upd_r.json()["worksheet"]["template_mode"] is False

        # 升级为受管模型并校验发布（描述中不应残留「草稿」）
        promo_r = await client.post(
            f"/api/decisions/worksheets/{ws_id}/promote",
            json={
                "model_id": "test-promoted-growth",
                "title": "周末拉新受管模型",
                "industry": "零售",
                "approver_role": "运营总监审批",
            },
        )
        assert promo_r.status_code == 200
        assert promo_r.json()["model"]["status"] == "draft"
        assert "草稿" not in promo_r.json()["model"]["description"]

        # 模拟旧草稿模型描述以「草稿」结尾，发布接口必须自动剥离
        draft_model = dict(promo_r.json()["model"])
        draft_model["description"] = "由工作表升级生成的模型草稿"
        assert (await client.put("/api/decision-models/test-promoted-growth", json=draft_model)).status_code == 200

        pub_r = await client.put("/api/decision-models/test-promoted-growth/publish")
        assert pub_r.status_code == 200
        assert pub_r.json()["model"]["status"] == "published"
        assert not pub_r.json()["model"]["description"].endswith("草稿")
        assert all(g["passed"] for g in pub_r.json()["golden_verification"])

        # 清理测试创建的自定义模型
        assert (await client.delete("/api/decision-models/test-promoted-growth")).status_code == 200

        # 4. 路径 B 受管决策评估 + 提交待办收件箱审批 + 收件箱签批回调 + Stage 7 结果回填
        eval_r = await client.post(
            "/api/decisions",
            json={
                "method_id": "mfg-order-quote-gate",
                "decision_domain": "manufacturing.order_acceptance",
                "autonomy_level": "L2",
                "trigger_event": "测试急单 500 套评估",
                "facts": {
                    "order_qty": 500,
                    "target_unit_price": 420,
                    "unit_bom_cost": 300,
                    "line_available_hours": 42,
                    "hours_per_unit": 0.12,
                    "material_safety_stock": 300,
                },
            },
        )
        assert eval_r.status_code == 200
        dec = eval_r.json()
        dec_id = dec["decision_id"]
        assert dec["status"] == "RECOMMENDED"
        assert dec["recommended_option_id"] == "OPT-2"

        # 列表 & 详情 & 兼容转发端点均可读
        assert (await client.get(f"/api/decisions/{dec_id}")).status_code == 200
        assert (await client.get(f"/api/harness/decisions/{dec_id}")).status_code == 200
        list_r = await client.get("/api/decisions")
        assert any(d["decision_id"] == dec_id for d in list_r.json()["decisions"])

        # 提交待办审批
        sub_r = await client.post(
            f"/api/decisions/{dec_id}/submit-approval",
            json={"option_id": "OPT-2", "actor": "ops_user"},
        )
        assert sub_r.status_code == 200
        task_id = sub_r.json()["approval_task_id"]
        assert task_id

        # 在待办收件箱（/api/tasks/{task_id}/respond）批准
        resp_r = await client.post(
            f"/api/tasks/{task_id}/respond",
            json={"decision": "approve", "values": {"option_id": "OPT-2"}, "note": "同意按 OPT-2 执行"},
        )
        assert resp_r.status_code == 200
        assert resp_r.json()["resolved"] is True

        # 回调已自动更新决策记录为 approved
        after_approve = (await client.get(f"/api/decisions/{dec_id}")).json()
        assert after_approve["approval_status"] == "approved"
        assert after_approve["chosen_option_id"] == "OPT-2"

        # Stage 7 结果回填
        out_r = await client.post(
            f"/api/decisions/{dec_id}/outcome",
            json={"actual_metrics": {"gross_margin_rate": 0.18, "net_profit_cny": 39500}, "notes": "结单复盘"},
        )
        assert out_r.status_code == 200
        assert out_r.json()["drift_report"]["decision_id"] == dec_id


@pytest.mark.asyncio
async def test_platform_background_job_and_compat_shim_and_sdk() -> None:
    async with AsyncHarnessClient.embedded(app=app) as sdk:
        # 1. SDK 模型列表
        models = await sdk.decisions.list_models(status="published")
        assert len(models) >= 9

        # 2. SDK 后台模式提交受管评估（走主平台 /api/jobs）
        job = await sdk.decisions.evaluate(
            {
                "method_id": "universal-resource-allocation",
                "decision_domain": "general.resource_allocation",
                "autonomy_level": "L2",
                "trigger_event": "渠道预算分配后台压测",
                "facts": {
                    "total_budget_cny": 500000,
                    "channel_a_roi": 2.4,
                    "channel_b_roi": 1.8,
                    "channel_c_roi": 1.4,
                    "channel_a_cap_cny": 200000,
                    "channel_b_cap_cny": 250000,
                    "channel_c_cap_cny": 300000,
                },
            },
            background=True,
        )
        assert job.get("job_id")
        for _ in range(40):
            cur = await sdk.jobs.get(job["job_id"])
            if cur["status"] in ("succeeded", "failed", "cancelled"):
                break
            await asyncio.sleep(0.05)
        assert cur["status"] == "succeeded"
        assert cur["result"]["status"] == "RECOMMENDED"

        # 3. 1 个版本的兼容转发接口 POST /api/harness/decisions
        compat = await sdk._json(
            "POST",
            "/api/harness/decisions",
            json={
                "method_id": "inv-slow-moving-disposal",
                "decision_domain": "inventory.slow_moving_disposal",
                "facts": {
                    "stock_qty": 800,
                    "unit_book_cost": 100,
                    "salvage_unit_price": 55,
                    "internal_substitute_qty": 200,
                },
            },
        )
        assert compat["status"] == "RECOMMENDED"

        # 4. 路径 A 工作表后台建模与同编号后台重新建模（?background=true，走 /api/jobs）
        ws_job = await sdk.decisions.create_worksheet("如何优化仓储拣货班次？", use_llm=False, background=True)
        assert ws_job.get("job_id")
        assert ws_job.get("kind") == "decision_worksheet_build"
        ws_cur = ws_job
        for _ in range(40):
            ws_cur = await sdk.jobs.get(ws_job["job_id"])
            if ws_cur["status"] in ("succeeded", "failed", "cancelled"):
                break
            await asyncio.sleep(0.05)
        assert ws_cur["status"] == "succeeded"
        created_ws_id = ws_cur["result"]["worksheet"]["worksheet_id"]
        assert ws_cur["result"]["worksheet"]["template_mode"] is True

        rebuild_job = await sdk.decisions.rebuild_worksheet(created_ws_id, use_llm=False, background=True)
        assert rebuild_job.get("job_id")
        rb_cur = rebuild_job
        for _ in range(40):
            rb_cur = await sdk.jobs.get(rebuild_job["job_id"])
            if rb_cur["status"] in ("succeeded", "failed", "cancelled"):
                break
            await asyncio.sleep(0.05)
        assert rb_cur["status"] == "succeeded"
        assert rb_cur["result"]["worksheet"]["worksheet_id"] == created_ws_id
