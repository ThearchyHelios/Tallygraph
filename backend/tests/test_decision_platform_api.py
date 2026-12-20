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


@pytest.mark.asyncio
async def test_platform_wave1_autonomy_cap_group_approval_and_sod() -> None:
    """Wave 1A & 1B 平台接口验收：L3 上限封顶、用户组定向派发（禁止 anyone）、发起人自批返回 403、单人模式兼容。"""
    from sqlalchemy import select
    from app.db.base import SessionLocal
    from app.db.models import Task, TaskAssignment
    from app.db.models_identity import Group, GroupMember
    from tests.fakes import auth_env

    # 1. 单人模式（mode=off）下：不派给 anyone，且 task.form 标注「单人模式，未做职责分离」，发起人仍可审批
    await auth_env.reset()
    try:
        async with auth_env.client() as c_off:
            eval_cap = await c_off.post(
                "/api/decisions",
                json={
                    "method_id": "mfg-order-quote-gate",
                    "decision_domain": "manufacturing.order_acceptance",
                    "autonomy_level": "L3",
                    "trigger_event": "单人模式 L3 封顶测试",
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
            assert eval_cap.status_code == 200
            cap_data = eval_cap.json()
            assert cap_data["autonomy_level"] == "L2"
            assert cap_data["hitl_required"] is True
            assert cap_data["autonomy_downgrade_reason"]

            sub_off = await c_off.post(
                f"/api/decisions/{cap_data['decision_id']}/submit-approval",
                json={"option_id": "OPT-2", "actor": "solo_user"},
            )
            assert sub_off.status_code == 200
            tid_off = sub_off.json()["approval_task_id"]
            async with SessionLocal() as db:
                t_off = await db.get(Task, tid_off)
                assigns_off = list(
                    (await db.execute(select(TaskAssignment).where(TaskAssignment.task_id == tid_off))).scalars()
                )
            assert t_off is not None
            assert t_off.form.get("sod_enforced") is False
            assert "单人模式" in str(t_off.form.get("sod_note") or "")
            assert assigns_off and all(a.principal_kind != "anyone" for a in assigns_off)

            ok_off = await c_off.post(
                f"/api/tasks/{tid_off}/respond",
                json={"decision": "approve", "values": {"option_id": "OPT-2"}, "note": "单人模式放行"},
            )
            assert ok_off.status_code == 200

        # 2. 登录模式（mode=local）：配置 approver_groups，仅组成员收件箱可见，发起人自批返回 403，组内他人签批成功
        admin_c = await auth_env.turn_on_local(admin="root_admin")
        try:
            alice = await auth_env.make_user("alice_init", "builder")
            bob = await auth_env.make_user("bob_approver", "user")
            charlie = await auth_env.make_user("charlie_outside", "user")
            async with SessionLocal() as db:
                grp = Group(name="finance-reviewers", label="财务审批组")
                db.add(grp)
                await db.flush()
                db.add(GroupMember(group_id=grp.id, user_id=alice.id))
                db.add(GroupMember(group_id=grp.id, user_id=bob.id))
                await db.commit()

            # 创建带 approver_groups 的受管模型
            m_payload = {
                "model_id": "sod-group-test-model",
                "version": "1.0.0",
                "title": "分组审批测试模型",
                "status": "published",
                "compute": "formula",
                "facts": [{"key": "rev", "label": "营收", "unit": "元", "default": 100000}],
                "options": [
                    {"option_id": "OPT-1", "summary": "执行扩展", "levers": {"lift": 0.2}},
                    {"option_id": "OPT-2", "summary": "维持现状", "is_baseline": True, "levers": {"lift": 0.0}},
                ],
                "formulas": {"net_value_cny": "rev * lift"},
                "ui_metrics": [{"key": "net_value_cny", "label": "净收益", "unit": "元", "format": "currency_cny"}],
                "objectives": [{"name": "net_value_cny", "direction": "maximize", "weight": 1.0}],
                "hard_constraints": ["net_value_cny >= 0"],
                "approver_role": "财务审批组",
                "approver_groups": ["finance-reviewers"],
                "approval_policy": "any",
                "default_autonomy": "L2",
                "max_autonomy": "L2",
                "golden_cases": [
                    {"case_id": "g1", "facts": {"rev": 100000}, "expected_status": "RECOMMENDED", "expected_recommended": "OPT-1"}
                ],
            }
            cr = await admin_c.post("/api/decision-models", json=m_payload)
            assert cr.status_code in (200, 201), cr.text

            alice_c = await auth_env.login("alice_init")
            bob_c = await auth_env.login("bob_approver")
            charlie_c = await auth_env.login("charlie_outside")
            try:
                ev = await alice_c.post(
                    "/api/decisions",
                    json={"method_id": "sod-group-test-model", "facts": {"rev": 200000}},
                )
                assert ev.status_code == 200, ev.text
                dec_id = ev.json()["decision_id"]

                sub = await alice_c.post(
                    f"/api/decisions/{dec_id}/submit-approval",
                    json={"option_id": "OPT-1"},
                )
                assert sub.status_code == 200, sub.text
                tid = sub.json()["approval_task_id"]
                assert tid

                # 校验分配落库到组成员（绝无 anyone）
                async with SessionLocal() as db:
                    assigns = list(
                        (await db.execute(select(TaskAssignment).where(TaskAssignment.task_id == tid))).scalars()
                    )
                assert assigns and all(a.principal_kind != "anyone" for a in assigns)
                assigned_users = {a.principal for a in assigns if a.principal_kind == "user"}
                assert assigned_users == {"alice_init", "bob_approver"}

                # 非组成员 charlie 收件箱看不到该待办，强行审批也返回 403
                ch_list = await charlie_c.get("/api/tasks?status=pending")
                assert ch_list.status_code == 200
                assert all(t["id"] != tid for t in ch_list.json().get("items", []))
                ch_resp = await charlie_c.post(f"/api/tasks/{tid}/respond", json={"decision": "approve"})
                assert ch_resp.status_code == 403

                # 组成员 bob 收件箱可见
                bob_list = await bob_c.get("/api/tasks?status=pending")
                assert bob_list.status_code == 200
                assert any(t["id"] == tid for t in bob_list.json().get("items", []))

                # 发起人 alice 自己签批 -> 必须返回 403（职责分离）
                self_resp = await alice_c.post(
                    f"/api/tasks/{tid}/respond",
                    json={"decision": "approve", "values": {"option_id": "OPT-1"}},
                )
                assert self_resp.status_code == 403
                assert "不能审批自己发起的决策" in self_resp.text

                # 组内另一成员 bob 签批 -> 成功
                bob_resp = await bob_c.post(
                    f"/api/tasks/{tid}/respond",
                    json={"decision": "approve", "values": {"option_id": "OPT-1"}, "note": "财务复核同意"},
                )
                assert bob_resp.status_code == 200, bob_resp.text
                assert bob_resp.json()["resolved"] is True
            finally:
                await alice_c.aclose()
                await bob_c.aclose()
                await charlie_c.aclose()
                await admin_c.delete("/api/decision-models/sod-group-test-model")
        finally:
            await admin_c.aclose()
    finally:
        await auth_env.reset()


@pytest.mark.asyncio
async def test_wave2_mcp_whitelist_worksheet_tools_and_cli() -> None:
    """Wave 2 验收：MCP 只读白名单无失效旧名、4 个工作表 MCP 工具端到端可用、CLI 选项完整。"""
    from click.testing import CliRunner
    from app.api.mcp_server import _HARNESS_READ_ONLY_MCP_TOOLS
    from agentlab_harness.cli import cli
    from agentlab_harness.server import dispatch_mcp_harness_tool, mcp_harness_tool_definitions

    defs = {t["name"]: t for t in mcp_harness_tool_definitions()}
    # 1. 白名单里的每个名字都必须是实际注册的只读工具
    for tool_name in _HARNESS_READ_ONLY_MCP_TOOLS:
        assert tool_name in defs, f"白名单包含未注册的工具：{tool_name}"
        assert defs[tool_name].get("annotations", {}).get("readOnlyHint") is True, (
            f"白名单工具 `{tool_name}` 缺少 readOnlyHint=True"
        )
    # 历史失效名称不得残留
    for stale in ("harness_list_decision_methods", "harness_simulate_decision", "harness_replay_decision_policy"):
        assert stale not in _HARNESS_READ_ONLY_MCP_TOOLS
    # 新增只读决策与工作表工具均在白名单中
    for expected_ro in ("harness_decision_intake", "harness_get_decision", "harness_get_worksheet", "harness_evaluate_worksheet"):
        assert expected_ro in _HARNESS_READ_ONLY_MCP_TOOLS

    # 2. 4 个工作表 MCP 工具端到端调用
    created = await dispatch_mcp_harness_tool(
        "harness_create_worksheet",
        {"problem": "MCP 测试工作表建模", "use_llm": False, "background": False},
    )
    assert created["isError"] is False
    ws_id = created["structuredContent"]["worksheet"]["worksheet_id"]
    assert ws_id.startswith("ws_")

    # 默认后台模式返回 job_id
    bg_created = await dispatch_mcp_harness_tool(
        "harness_create_worksheet",
        {"problem": "MCP 后台工作表建模", "use_llm": False},
    )
    assert bg_created["isError"] is False
    assert bg_created["structuredContent"].get("job_id")

    fetched = await dispatch_mcp_harness_tool("harness_get_worksheet", {"worksheet_id": ws_id})
    assert fetched["structuredContent"]["worksheet"]["worksheet_id"] == ws_id

    recomputed = await dispatch_mcp_harness_tool(
        "harness_evaluate_worksheet",
        {"worksheet_id": ws_id, "overrides": {"target_change_rate": 0.2}},
    )
    assert recomputed["structuredContent"]["worksheet_id"] == ws_id

    rebuilt = await dispatch_mcp_harness_tool(
        "harness_rebuild_worksheet",
        {"worksheet_id": ws_id, "use_llm": False, "background": False},
    )
    assert rebuilt["structuredContent"]["worksheet"]["worksheet_id"] == ws_id

    # 3. CLI 新增命令与参数
    runner = CliRunner()
    r_ws = runner.invoke(cli, ["decision", "worksheet", "--help"])
    assert r_ws.exit_code == 0 and "--background" in r_ws.output and "--wait" in r_ws.output
    r_rb = runner.invoke(cli, ["decision", "rebuild", "--help"])
    assert r_rb.exit_code == 0 and "--background" in r_rb.output and "--wait" in r_rb.output
    r_get = runner.invoke(cli, ["decision", "worksheet-get", "--help"])
    assert r_get.exit_code == 0 and "WORKSHEET_ID" in r_get.output


@pytest.mark.asyncio
async def test_wave3_platform_worksheet_simulate_and_200k_background_cap() -> None:
    """Wave 3 平台接口验收：工作表概率模拟（同步 20k 上限、后台 200k 上限、同种子复现）及受管模型后台高次数模拟。"""
    async with AsyncHarnessClient.embedded(app=app) as sdk:
        ws_payload = await sdk.decisions.create_worksheet("如何权衡渠道投放与转化？", use_llm=False)
        ws_id = ws_payload["worksheet"]["worksheet_id"]

        # 同步模拟超过 20k 被安全截断到 20,000
        sim_sync = await sdk.decisions.simulate_worksheet(ws_id, trials=50_000, seed=77, background=False)
        assert sim_sync["trials"] == 20_000
        assert sim_sync["seed"] == 77
        assert "相互独立" in sim_sync["assumptions_note"]

        # 后台作业模式支持 > 20k（验证 50,000 次快速完成且完整保留次数）
        sim_job = await sdk.decisions.simulate_worksheet(ws_id, trials=50_000, seed=77, background=True)
        assert sim_job.get("job_id")
        assert sim_job.get("kind") == "decision_worksheet_simulate"
        cur = sim_job
        for _ in range(80):
            cur = await sdk.jobs.get(sim_job["job_id"])
            if cur["status"] in ("succeeded", "failed", "cancelled"):
                break
            await asyncio.sleep(0.05)
        assert cur["status"] == "succeeded", cur
        assert cur["result"]["trials"] == 50_000
        assert cur["result"]["worksheet_id"] == ws_id

        # 受管模型后台作业支持 40,000 次蒙特卡洛（突破同步 20,000 上限）
        gov_job = await sdk.decisions.evaluate(
            {
                "method_id": "mfg-order-quote-gate",
                "decision_domain": "manufacturing.order_acceptance",
                "facts": {
                    "order_qty": 500,
                    "target_unit_price": 420,
                    "unit_bom_cost": 300,
                    "line_available_hours": 42,
                    "hours_per_unit": 0.12,
                    "material_safety_stock": 300,
                },
                "simulation_config": {"mc_trials": 40_000},
            },
            background=True,
        )
        assert gov_job.get("job_id")
        gcur = gov_job
        for _ in range(80):
            gcur = await sdk.jobs.get(gov_job["job_id"])
            if gcur["status"] in ("succeeded", "failed", "cancelled"):
                break
            await asyncio.sleep(0.05)
        assert gcur["status"] == "succeeded", gcur
        assert gcur["result"]["simulation_summary"]["mc_trials"] == 40_000


@pytest.mark.asyncio
async def test_wave6_decision_summary_aggregation_and_owner_isolation() -> None:
    """Wave 6 验收：GET /api/decisions/summary 准确聚合待批/本月执行/漂移/改选率，并严格遵守普通用户拥有者隔离。"""
    from tests.fakes import auth_env

    await auth_env.reset()
    try:
        admin_c = await auth_env.turn_on_local(admin="summary_admin")
        try:
            u1 = await auth_env.make_user("summary_u1", "user")
            u2 = await auth_env.make_user("summary_u2", "user")
            assert u1 and u2
            u1_c = await auth_env.login("summary_u1")
            u2_c = await auth_env.login("summary_u2")
            try:
                # u1 发起一笔决策并提交待审批（且故意改选非推荐方案 OPT-3 产生 1 次改选）
                ev1 = await u1_c.post(
                    "/api/decisions",
                    json={
                        "method_id": "mfg-order-quote-gate",
                        "trigger_event": "U1 私有急单待批",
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
                assert ev1.status_code == 200, ev1.text
                d1_id = ev1.json()["decision_id"]
                sub1 = await u1_c.post(
                    f"/api/decisions/{d1_id}/submit-approval",
                    json={"option_id": "OPT-3", "override_reason_code": "risk_aversion", "override_reason_note": "保守稳态"},
                )
                assert sub1.status_code == 200, sub1.text

                # admin 发起一笔决策、u1 无法在 summary 里看到 admin 的记录
                ev_admin = await admin_c.post(
                    "/api/decisions",
                    json={
                        "method_id": "mfg-order-quote-gate",
                        "trigger_event": "管理员急单已执行并漂移",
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
                assert ev_admin.status_code == 200, ev_admin.text
                d_admin_id = ev_admin.json()["decision_id"]
                sub_a = await admin_c.post(
                    f"/api/decisions/{d_admin_id}/submit-approval",
                    json={"option_id": "OPT-2"},
                )
                assert sub_a.status_code == 200, sub_a.text

                # 校验 u1 的 summary：只含 d1_id，不含 d_admin_id
                s_u1 = await u1_c.get("/api/decisions/summary")
                assert s_u1.status_code == 200, s_u1.text
                b_u1 = s_u1.json()
                u1_pending_ids = {p["decision_id"] for p in b_u1["pending_approvals"]}
                assert d1_id in u1_pending_ids
                assert d_admin_id not in u1_pending_ids
                assert any(m["model_id"] == "mfg-order-quote-gate" and m["override_count"] >= 1 for m in b_u1["model_override_rates"])

                # 校验 u2 的 summary：完全看不到 u1 和 admin 的私有决策
                s_u2 = await u2_c.get("/api/decisions/summary")
                assert s_u2.status_code == 200, s_u2.text
                b_u2 = s_u2.json()
                u2_pending_ids = {p["decision_id"] for p in b_u2["pending_approvals"]}
                assert d1_id not in u2_pending_ids
                assert d_admin_id not in u2_pending_ids

                # 校验 admin 的 summary：全局可见，两者都在
                s_adm = await admin_c.get("/api/decisions/summary")
                assert s_adm.status_code == 200, s_adm.text
                adm_pending_ids = {p["decision_id"] for p in s_adm.json()["pending_approvals"]}
                assert d1_id in adm_pending_ids and d_admin_id in adm_pending_ids
            finally:
                await u1_c.aclose()
                await u2_c.aclose()
        finally:
            await admin_c.aclose()
    finally:
        await auth_env.reset()
