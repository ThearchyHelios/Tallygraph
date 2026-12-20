"""企业决策智能（Decision Intelligence）决策层全链路端到端测试套件。

覆盖：
1. `enterprise-decision-intelligence-spec v1.0.0` §6.2 精确数值复现、6 项 Pre-Flight 门禁与 SHA-256 / `proof.json` / `bundle.html` 封存互通；
2. Gate 1/2/3（空请求、新鲜度 TTL 过期、未知域、越界订单、缺参）诚实返回 `NEEDS_INPUT` / `REFUSED`；
3. 有界模拟层（固定种子确定性重放、LHS 采样 + 帕累托剪枝、蒙特卡洛压力测试、Goal-Seek 临界安全边际、预算熔断）与护栏 #1（不可行最小修复建议）；
4. 安全 AST 约束求值器防注入测试；
5. 护栏 #2（跨决策稀缺资源软预占与超卖冲突阻断）；
6. 护栏 #3（决策保质期 TTL 与 TOCTOU 实时事实漂移差量门禁）；
7. Stage 6 L1–L4 分级授权、L3 超护栏自动升级 L2、人工改选强制归因与真实 `Task` / `ActionRecord` 数据库落账；
8. 护栏 #4（Shadow 影子模式与历史 Policy Replay 收益/拦截测算）与护栏 #5（Decision Drift 偏差 + 改选归因校准提案）；
9. 护栏 #6（事件驱动主动决策触发器、冷却去重与 HMAC-SHA256 Webhook 投递）；
10. 全开放协议（REST / SSE / OpenAI `agentlab-harness-decision` / MCP / A2A `harness:decision` / Python 异步&同步 SDK / CLI / Access Key 租户隔离）；
11. `CanonicalEntity` 本体 `action_bindings` & `constraint_rules` 建模与人工审阅流。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any

from click.testing import CliRunner
import httpx
import pytest
from sqlalchemy import select

from agentlab_harness import Harness, create_harness_app, verify_webhook_signature
from agentlab_harness.cli import cli
from agentlab_harness.decision import (
    ConstraintSyntaxError,
    DecisionEngine,
    DecisionOption,
    DecisionRequest,
    evaluate_expression,
)
from agentlab_harness.decision.methods import _mfg_eval_action
from agentlab_harness.decision.schema import utc_iso
from agentlab_sdk import AsyncHarnessClient, HarnessClient
from app.auth import keys
from app.data.entities import create_entity, entity_to_dict, review_entity_item
from app.db.base import SessionLocal, init_db
from app.db.models import ActionRecord, Task
from tests.fakes import auth_env

SPEC_FACTS: dict[str, Any] = {
    "order_qty": 500,
    "target_unit_price": 420,
    "unit_bom_cost": 300,
    "line_available_hours": 42,
    "hours_per_unit": 0.12,
    "material_safety_stock": 300,
}


@pytest.mark.asyncio
async def test_spec_6_2_exact_math_preflight_and_sha256_seal(tmp_path: Path) -> None:
    """精确复现企业决策规范 §6.2 算例、全部 6 项 Pre-Flight 门禁与 SHA-256 封存验真。"""
    async with Harness(data_dir=tmp_path / "data", model={"kind": "mock"}, isolated=True) as h:
        out = await h.decide(
            {
                "request_id": "dec-req-20261218-001",
                "decision_domain": "manufacturing.order_acceptance",
                "autonomy_level": "L2",
                "trigger_event": "客户请求在7天内紧急加单500套A型组件，目标单价420元",
                "facts": SPEC_FACTS,
                "context_refs": [
                    "erp://orders/active",
                    "mes://line_b/capacity_next_14d",
                    "wms://inventory/bom_a",
                ],
                "as_of_timestamp": "2026-12-18T08:00:00Z",
            }
        )
        assert out["status"] == "RECOMMENDED"
        assert out["recommended_option_id"] == "OPT-2"
        assert out["baseline_option_id"] == "OPT-3"
        assert out["hitl_required"] is True
        assert out["run_id"] and out["manifest_hash"]
        assert len(out["preflight_checks"]) == 6
        assert all(c["passed"] for c in out["preflight_checks"])

        by_id = {o["option_id"]: o for o in out["options"]}
        assert by_id["OPT-1"]["feasible"] is False
        assert by_id["OPT-1"]["projected_metrics"]["gross_margin_rate"] == 0.112
        assert by_id["OPT-1"]["projected_metrics"]["net_profit_cny"] == 23520.0
        assert by_id["OPT-2"]["feasible"] is True
        assert by_id["OPT-2"]["projected_metrics"]["gross_margin_rate"] == 0.184
        assert by_id["OPT-2"]["projected_metrics"]["net_profit_cny"] == 40020.0
        assert by_id["OPT-3"]["is_baseline"] is True
        assert by_id["OPT-3"]["projected_metrics"]["net_profit_cny"] == 0.0

        # 原生封存核验、proof.json 与离线 WebCrypto bundle.html 互通
        from agentlab_harness.snapshot import (
            build_cryptographic_proof,
            build_offline_html_bundle,
            verify_run_integrity,
        )

        ver = await verify_run_integrity(out["run_id"])
        assert ver["ok"] is True
        assert ver["artifacts_corrupted"] == []
        proof = await build_cryptographic_proof(out["run_id"])
        assert proof["manifest_hash"] == out["manifest_hash"]
        html = await build_offline_html_bundle(out["run_id"])
        assert "<!doctype html>" in html.lower() and out["manifest_hash"] in html


@pytest.mark.asyncio
async def test_gates_1_2_3_needs_input_stale_freshness_and_refused(tmp_path: Path) -> None:
    """验证 Gate 1/2/3 诚实返回 NEEDS_INPUT 与 REFUSED，绝不编造默认值或越界强推。"""
    engine = DecisionEngine(storage_dir=tmp_path / "dec")

    # Gate 1: 完全未界定问题
    g1 = await engine.evaluate(DecisionRequest(), persist=False, seal=False)
    assert g1.status == "NEEDS_INPUT"
    assert g1.recommended_option_id is None
    assert any(m.field == "decision_domain" for m in g1.missing_inputs)

    # Gate 2: 输入快照超过新鲜度 TTL（900s）
    g2 = await engine.evaluate(
        DecisionRequest(
            decision_domain="manufacturing.order_acceptance",
            facts=SPEC_FACTS,
            as_of_timestamp="2026-12-18T08:00:00Z",
            fact_timestamps={"mes://line_b/capacity_next_14d": "2026-12-18T07:00:00Z"},
        ),
        persist=False,
        seal=False,
    )
    assert g2.status == "NEEDS_INPUT"
    assert any("mes://line_b" in m.field for m in g2.missing_inputs)

    # Gate 3: 未知决策域 -> REFUSED
    g3_unknown = await engine.evaluate(
        DecisionRequest(decision_domain="aerospace.orbital_burn", trigger_event="轨道修正"),
        persist=False,
        seal=False,
    )
    assert g3_unknown.status == "REFUSED"
    assert g3_unknown.refusal_reason and g3_unknown.recommended_option_id is None

    # Gate 3: 缺失关键字段 -> NEEDS_INPUT
    g3_missing = await engine.evaluate(
        DecisionRequest(decision_domain="manufacturing.order_acceptance", facts={"order_qty": 500}),
        persist=False,
        seal=False,
    )
    assert g3_missing.status == "NEEDS_INPUT"
    assert {m.field for m in g3_missing.missing_inputs} >= {"target_unit_price", "unit_bom_cost", "line_available_hours"}

    # Gate 3: 超出方法适用边界（跨境保税 / 超量）-> REFUSED
    g3_oob = await engine.evaluate(
        DecisionRequest(
            decision_domain="manufacturing.order_acceptance",
            facts={**SPEC_FACTS, "cross_border_bonded": True},
        ),
        persist=False,
        seal=False,
    )
    assert g3_oob.status == "REFUSED"
    assert "跨境保税" in (g3_oob.refusal_reason or "")
    assert all(c.passed for c in g3_oob.preflight_checks)


@pytest.mark.asyncio
async def test_bounded_simulation_deterministic_seed_pareto_margins_and_minimal_fixes(tmp_path: Path) -> None:
    """验证有界模拟层固定种子逐位复现、LHS 帕累托剪枝、蒙特卡洛压测、临界安全边际、预算熔断与护栏 #1 最小修复建议。"""
    engine = DecisionEngine(storage_dir=tmp_path / "dec_sim")
    req = DecisionRequest(
        request_id="dec-req-deterministic-seed-42",
        decision_domain="manufacturing.order_acceptance",
        facts=SPEC_FACTS,
        simulation_config={
            "explore_action_space": True,
            "n_samples": 60,
            "mc_trials": 80,
            "max_pareto_representatives": 3,
        },
        reserve_resources=False,
    )
    out_a = await engine.evaluate(req, persist=False, seal=False)
    out_b = await engine.evaluate(req, persist=False, seal=False)

    assert out_a.simulation_summary is not None and out_b.simulation_summary is not None
    # 同 request_id 固定种子重放逐位一致
    assert out_a.simulation_summary.seed == out_b.simulation_summary.seed
    assert out_a.simulation_summary.evaluations == out_b.simulation_summary.evaluations
    assert out_a.simulation_summary.breach_probability_by_option == out_b.simulation_summary.breach_probability_by_option
    assert out_a.simulation_summary.percentiles_by_option == out_b.simulation_summary.percentiles_by_option
    assert out_a.recommended_option_id == out_b.recommended_option_id

    # 帕累托漏斗压缩：新增模拟方案不超过 3 个
    sim_added = [o for o in out_a.options if o.option_id.startswith("OPT-SIM-")]
    assert 1 <= len(sim_added) <= 3

    # 外生扰动分布自动写入 assumptions 且标定 explicit_assumption
    stress_assumptions = [a for a in out_a.assumptions if a.key.startswith("stress_dist.")]
    assert len(stress_assumptions) >= 2
    assert all(a.causal_grade == "explicit_assumption" for a in stress_assumptions)

    # 临界安全边际与 Tornado 敏感性非空
    assert len(out_a.simulation_summary.safety_margins) >= 1
    assert len(out_a.simulation_summary.tornado_sensitivity) >= 1

    # 护栏 #1：OPT-1 最小修复建议代回前向模型后必须严格满足硬约束 gross_margin_rate >= 0.15
    fixes = [f for f in out_a.simulation_summary.minimal_fixes if f.option_id == "OPT-1"]
    assert len(fixes) >= 1
    price_fix = next(f for f in fixes if f.variable == "unit_price")
    assert price_fix.required_value > 420.0
    re_check = _mfg_eval_action(
        {"unit_price": price_fix.required_value, "first_batch_qty": 500},
        SPEC_FACTS,
        {"min_margin": 0.15, "max_weekend_overtime_hours": 24},
        {"weekend_overtime_factor": 2.0, "price_hike_loss_prob": 0.2, "material_cost_pct": 0.0, "labor_hours_variance_pct": 0.0},
    )
    assert re_check["projected_metrics"]["gross_margin_rate"] >= 0.15

    # 计算预算熔断测试
    tight = await engine.evaluate(
        DecisionRequest(
            request_id="dec-req-budget-cap",
            decision_domain="manufacturing.order_acceptance",
            facts=SPEC_FACTS,
            simulation_config={"explore_action_space": True, "n_samples": 100, "mc_trials": 200, "max_evaluations": 15},
            reserve_resources=False,
        ),
        persist=False,
        seal=False,
    )
    assert tight.simulation_summary is not None
    assert tight.simulation_summary.budget_exhausted is True
    assert tight.simulation_summary.evaluations <= 15


def test_safe_ast_constraints_blocks_unsafe_expressions() -> None:
    """安全 AST 求值器阻断任意代码执行、属性访问与非法函数调用。"""
    assert evaluate_expression("gross_margin_rate >= 0.15 and vip_delay_days == 0", {"gross_margin_rate": 0.184, "vip_delay_days": 0}) is True
    assert evaluate_expression("min(a, b) + abs(-3) == 5", {"a": 2, "b": 10}) is True
    for malicious in (
        "__import__('os').system('echo pwn')",
        "(1).__class__.__base__",
        "eval('1+1')",
        "[x for x in range(5)]",
    ):
        with pytest.raises(ConstraintSyntaxError):
            evaluate_expression(malicious, {})


@pytest.mark.asyncio
async def test_multi_decision_contention_guard_and_soft_reservations(tmp_path: Path) -> None:
    """护栏 #2：多个并行 L2 审批共享稀缺产线/库存时自动检出 blocking 竞争告警并拦截超卖写回。"""
    engine = DecisionEngine(storage_dir=tmp_path / "dec_cont")
    d1 = await engine.evaluate(
        DecisionRequest(decision_domain="manufacturing.order_acceptance", facts=SPEC_FACTS),
        persist=True,
        seal=False,
    )
    assert d1.contention_warnings == []
    assert len(engine.contention.list_reservations(active_only=True, decision_id=d1.decision_id)) == 2

    # 并行第二单试图使用同一条 B 产线和同一批 M-104 安全库存
    d2 = await engine.evaluate(
        DecisionRequest(decision_domain="manufacturing.order_acceptance", facts={**SPEC_FACTS, "order_qty": 450}),
        persist=True,
        seal=False,
    )
    assert any(w.severity == "blocking" for w in d2.contention_warnings)

    # 未显式协调确认前，Stage 6 阻断执行
    blocked = await engine.execute(d2.decision_id, {"option_id": "OPT-2", "approved": True})
    assert blocked.state == "blocked_contention"
    assert len(blocked.contention_warnings) >= 1

    # 显式确认后（或前置单释放后）可继续落账
    ok = await engine.execute(
        d2.decision_id,
        {"option_id": "OPT-2", "approved": True, "acknowledge_contention": True, "environment": "simulated"},
    )
    assert ok.state == "approved_and_executed"


@pytest.mark.asyncio
async def test_decision_ttl_and_toctou_stale_diff_gate(tmp_path: Path) -> None:
    """护栏 #3：验证决策保质期 TTL 过期拦截与 TOCTOU 事实漂移导致硬约束破线时的无条件阻断。"""
    engine = DecisionEngine(storage_dir=tmp_path / "dec_ttl")
    base_time = datetime(2026, 12, 18, 8, 0, 0, tzinfo=timezone.utc)
    d = await engine.evaluate(
        DecisionRequest(
            decision_domain="manufacturing.order_acceptance",
            facts=SPEC_FACTS,
            as_of_timestamp=utc_iso(base_time),
            ttl_seconds=600,
            reserve_resources=False,
        ),
        persist=True,
        seal=False,
    )

    # 1. 超过 valid_until（10 分钟后），未传 acknowledge_stale_diff -> blocked_stale
    after_ttl = utc_iso(base_time + timedelta(seconds=900))
    res_expired = await engine.execute(d.decision_id, {"option_id": "OPT-2", "approved": True, "as_of_timestamp": after_ttl})
    assert res_expired.state == "blocked_stale"
    assert res_expired.stale_diff is not None and res_expired.stale_diff.expired is True
    assert res_expired.stale_diff.live_feasible is True

    # 显式确认差量后可放行
    res_ack = await engine.execute(
        d.decision_id,
        {"option_id": "OPT-2", "approved": True, "as_of_timestamp": after_ttl, "acknowledge_stale_diff": True},
    )
    assert res_ack.state == "approved_and_executed"

    # 2. 另起一笔待执行决策验证 TOCTOU 实时 BOM 成本暴涨至 365 元 -> OPT-2 跌破 15% 硬红线 -> 即使传 acknowledge_stale_diff=True 也无条件阻断！
    d2 = await engine.evaluate(
        DecisionRequest(
            decision_domain="manufacturing.order_acceptance",
            facts=SPEC_FACTS,
            as_of_timestamp=utc_iso(base_time),
            ttl_seconds=600,
            reserve_resources=False,
        ),
        persist=True,
        seal=False,
    )
    res_toctou = await engine.execute(
        d2.decision_id,
        {
            "option_id": "OPT-2",
            "approved": True,
            "as_of_timestamp": utc_iso(base_time + timedelta(seconds=60)),
            "live_facts": {"unit_bom_cost": 365},
            "acknowledge_stale_diff": True,
        },
    )
    assert res_toctou.state == "blocked_stale"
    assert res_toctou.stale_diff is not None
    assert res_toctou.stale_diff.facts_drifted is True
    assert res_toctou.stale_diff.live_feasible is False
    assert "gross_margin_rate" in res_toctou.stale_diff.metric_diffs


@pytest.mark.asyncio
async def test_autonomy_levels_l1_l2_l3_l4_override_taxonomy_and_db_bridge(tmp_path: Path) -> None:
    """验证 L1/L2/L3/L4 授权边界、L3 超护栏升 L2、人工改选强制归因与真实数据库 Task / ActionRecord 落账。"""
    async with Harness(data_dir=tmp_path / "data", model={"kind": "mock"}, isolated=True) as h:
        # L1 只读支持
        d_l1 = await h.decide(
            {"decision_domain": "manufacturing.order_acceptance", "autonomy_level": "L1", "facts": SPEC_FACTS, "reserve_resources": False}
        )
        ex_l1 = await h.execute_decision(d_l1["decision_id"], option_id="OPT-2", approved=True)
        assert ex_l1["state"] == "read_only_l1"

        # L4 热路径红线拒绝
        d_l4 = await h.decide(
            {"decision_domain": "manufacturing.order_acceptance", "autonomy_level": "L4", "facts": SPEC_FACTS, "reserve_resources": False}
        )
        ex_l4 = await h.execute_decision(d_l4["decision_id"], option_id="OPT-2", approved=True)
        assert ex_l4["state"] == "refused_l4_hotpath"

        # L2 未签字 -> 落盘真实 Task 待办
        d_l2 = await h.decide(
            {"decision_domain": "manufacturing.order_acceptance", "autonomy_level": "L2", "facts": SPEC_FACTS, "reserve_resources": False}
        )
        ex_wait = await h.execute_decision(d_l2["decision_id"], option_id="OPT-2", approved=False)
        assert ex_wait["state"] == "awaiting_approval"
        assert ex_wait["task_id"]
        async with SessionLocal() as db:
            t_row = await db.get(Task, ex_wait["task_id"])
            assert t_row is not None and t_row.kind == "approve"

        # L2 改选非推荐方案 OPT-3 缺少 override_reason_code -> 拒绝
        with pytest.raises(ValueError, match="override_reason_code"):
            await h.execute_decision(d_l2["decision_id"], option_id="OPT-3", approved=True)

        # L2 批准推荐方案 -> 落盘真实 ActionRecord（含幂等键与 payload_hash）
        ex_ok = await h.execute_decision(d_l2["decision_id"], option_id="OPT-2", approved=True, environment="simulated")
        assert ex_ok["state"] == "approved_and_executed"
        assert len(ex_ok["action_receipts"]) == 2
        assert ex_ok["action_receipts"][0]["action_record_id"]
        async with SessionLocal() as db:
            a_rows = list((await db.execute(select(ActionRecord).where(ActionRecord.run_id == d_l2["run_id"]))).scalars())
            assert len(a_rows) == 2
            assert all(r.state == "simulated" and r.payload_hash for r in a_rows)

        # L3 护栏内自动执行（呆滞料减值 <= 50000 且回收率 >= 45%）
        d_l3_ok = await h.decide(
            {
                "decision_domain": "inventory.slow_moving_disposal",
                "facts": {"stock_qty": 400, "unit_book_cost": 100, "salvage_unit_price": 60, "internal_substitute_qty": 200},
            }
        )
        ex_l3_ok = await h.execute_decision(d_l3_ok["decision_id"], environment="simulated")
        assert ex_l3_ok["state"] == "auto_executed_l3"

        # L3 超护栏（减值 > 50000）-> 自动升级 L2 审批
        d_l3_esc = await h.decide(
            {
                "decision_domain": "inventory.slow_moving_disposal",
                "facts": {"stock_qty": 3000, "unit_book_cost": 100, "salvage_unit_price": 45, "internal_substitute_qty": 200},
            }
        )
        ex_l3_esc = await h.execute_decision(d_l3_esc["decision_id"], environment="simulated")
        assert ex_l3_esc["state"] == "escalated_to_l2"
        assert len(ex_l3_esc["guardrail_violations"]) >= 1
        assert ex_l3_esc["task_id"]


@pytest.mark.asyncio
async def test_shadow_mode_policy_replay_drift_and_calibration_proposals(tmp_path: Path) -> None:
    """护栏 #4 & #5：Shadow 影子模式、Decision Drift 计算、改选归因聚类校准提案与历史 Policy Replay。"""
    engine = DecisionEngine(storage_dir=tmp_path / "dec_replay")

    # 1. Shadow 影子模式不占资源锁、执行落 shadow_recorded
    d_shadow = await engine.evaluate(
        DecisionRequest(decision_domain="manufacturing.order_acceptance", facts=SPEC_FACTS, shadow=True),
        persist=True,
        seal=False,
    )
    assert d_shadow.shadow_mode is True
    assert engine.contention.list_reservations(active_only=True) == []
    ex_sh = await engine.execute(d_shadow.decision_id, {"option_id": "OPT-2", "approved": True})
    assert ex_sh.state == "shadow_recorded"

    # 2. 两笔历史决策（含人工改选 + 事后亏损观测）
    for i in range(2):
        d = await engine.evaluate(
            DecisionRequest(
                request_id=f"hist-req-{i}",
                decision_domain="manufacturing.order_acceptance",
                facts=SPEC_FACTS,
                reserve_resources=False,
            ),
            persist=True,
            seal=False,
        )
        await engine.execute(
            d.decision_id,
            {
                "option_id": "OPT-3",
                "approved": True,
                "override_reason_code": "strategic_customer",
                "override_note": "客户优先保留产线给头部大客户",
                "environment": "simulated",
            },
        )
        # 模拟事后实际毛利率远低于预期，触发 Decision Drift
        drift = await engine.record_outcome(
            d.decision_id,
            {"actual_metrics": {"gross_margin_rate": 0.11, "net_profit_cny": -5000.0}},
        )
        assert drift.drifted is True

    # 3. 校准提案聚类：同时捕获高频人工改选 + 系统性偏差
    cal = engine.logs.generate_calibration_proposals(method_id="mfg-order-quote-gate@1.0.0")
    assert cal["total_overridden"] >= 2
    assert cal["total_drifted"] >= 2
    assert any(p["category"] == "override_pattern" for p in cal["proposals"])

    # 4. 历史 Policy Replay：把毛利红线从 15% 提高至 20% -> OPT-2(18.4%) 不再可行，全部翻转为基线 OPT-3 并拦截事后亏损单！
    replay = await engine.replay_policy(
        {"method_id": "mfg-order-quote-gate@1.0.0", "policy_overrides": {"min_margin": 0.20}}
    )
    assert replay.cases_evaluated == 3
    assert replay.cases_changed == 3
    assert replay.flip_rate == 1.0
    assert replay.newly_blocked_loss_cases >= 2


@pytest.mark.asyncio
async def test_proactive_event_triggers_cooldown_and_webhook_delivery(tmp_path: Path) -> None:
    """护栏 #6：验证事件驱动主动决策触发、冷却时间去重与 HMAC-SHA256 出站 Webhook 自动投递。"""
    received: list[tuple[dict[str, str], dict[str, Any]]] = []
    secret = "whsec_di_test_secret"

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        sig = request.headers.get("x-agentlab-signature", "")
        assert verify_webhook_signature(secret, request.content, sig)
        received.append((dict(request.headers), json.loads(request.content.decode("utf-8"))))
        return httpx.Response(200, json={"ok": True})

    async with Harness(data_dir=tmp_path / "data", model={"kind": "mock"}, isolated=True) as h:
        h.webhooks.set_http_client(httpx.AsyncClient(transport=httpx.MockTransport(_mock_handler)))
        h.register_webhook(
            "https://hooks.example.com/di",
            events=["decision.triggered", "decision.evaluated"],
            secret=secret,
        )
        trig = h.register_decision_trigger(
            {
                "name": "高库存呆滞料触发器",
                "event_type": "inventory.slow_moving_alert",
                "condition": "stock_qty >= 500",
                "decision_domain": "inventory.slow_moving_disposal",
                "cooldown_seconds": 300,
            }
        )
        assert trig["id"]

        # 不满足条件 -> 不触发
        miss = await h.fire_decision_event("inventory.slow_moving_alert", {"stock_qty": 100})
        assert miss["matched_count"] == 0

        # 满足条件 -> 自动完成 Stage 1-5 评估并投递 HMAC 签名 Webhook
        hit = await h.fire_decision_event(
            "inventory.slow_moving_alert",
            {"stock_qty": 800, "unit_book_cost": 100, "salvage_unit_price": 55, "internal_substitute_qty": 200},
        )
        assert hit["matched_count"] == 1
        assert hit["triggered"][0]["status"] == "RECOMMENDED"
        await h.webhooks.flush(timeout_s=3.0)
        assert any(hdrs.get("x-agentlab-event") == "decision.triggered" for hdrs, _ in received)

        # 冷却期内重复事件 -> 自动跳过
        cool = await h.fire_decision_event(
            "inventory.slow_moving_alert",
            {"stock_qty": 900, "unit_book_cost": 100, "salvage_unit_price": 55},
        )
        assert cool["matched_count"] == 0
        assert any(s["reason"] == "cooldown_active" for s in cool["skipped"])


@pytest.mark.asyncio
async def test_custom_solver_all_protocols_sdks_cli_and_access_key_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证自定义 @harness.decision_method、REST/SSE、OpenAI 网关、MCP、A2A、Python SDK、CLI 与 Access Key 权限隔离。"""
    from app.main import app as main_app

    monkeypatch.setattr(keys, "RATE_PER_MINUTE", 10_000)

    # 1. 独立嵌入式 Harness + 自定义垂直求解器 + create_harness_app()
    iso_harness = Harness(data_dir=tmp_path / "iso_di", model={"kind": "mock"}, isolated=True)

    @iso_harness.decision_method(
        method_id="pricing-promo-gate@1.0.0",
        domain="commercial.promo_pricing",
        title="渠道促销定价门禁",
        default_autonomy="L2",
        default_hard_constraints=["net_margin >= 0.12"],
        required_facts=("list_price", "unit_cost"),
    )
    def solve_promo(facts: dict[str, Any], policy: dict[str, Any], assumptions: dict[str, Any]) -> dict[str, Any]:
        lp = float(facts["list_price"])
        uc = float(facts["unit_cost"])
        promo_p = lp * 0.9
        m_promo = round((promo_p - uc) / promo_p, 4)
        m_base = round((lp - uc) / lp, 4)
        return {
            "options": [
                DecisionOption(
                    option_id="OPT-PROMO",
                    summary="9 折限时促销",
                    projected_metrics={"net_margin": m_promo, "expected_profit": round((promo_p - uc) * 1200, 2)},
                    trade_offs=["单品毛利略降，但预计销量放大 20%"],
                ),
                DecisionOption(
                    option_id="OPT-KEEP",
                    summary="维持原价（基线）",
                    is_baseline=True,
                    projected_metrics={"net_margin": m_base, "expected_profit": round((lp - uc) * 1000, 2)},
                    trade_offs=["毛利稳健，无增量拉新"],
                ),
            ]
        }

    iso_app = create_harness_app(harness=iso_harness, include_openai_compat=True, include_mcp=True, include_a2a=True)
    async with iso_harness:
        async with AsyncHarnessClient.embedded(app=iso_app) as client:
            methods = await client.decisions.methods()
            assert any(m["method_id"] == "pricing-promo-gate@1.0.0" for m in methods)

            # REST 评估 + SSE 流式评估
            dec = await client.decisions.evaluate(
                {"decision_domain": "commercial.promo_pricing", "facts": {"list_price": 100, "unit_cost": 70}}
            )
            assert dec["status"] == "RECOMMENDED"
            assert dec["recommended_option_id"] == "OPT-PROMO"

            sse_types: list[str] = []
            async for ev in client.decisions.stream_evaluate(
                {"decision_domain": "commercial.promo_pricing", "facts": {"list_price": 100, "unit_cost": 70}, "shadow": True}
            ):
                sse_types.append(str(ev.get("type")))
            assert "decision.stage.entered" in sse_types
            assert "decision.result" in sse_types

            # 无副作用 simulate
            sim = await client.decisions.simulate(dec["decision_id"], hard_constraints=["net_margin >= 0.25"])
            assert sim["recommended_option_id"] == "OPT-KEEP"

            # OpenAI 兼容网关 agentlab-harness-decision（同步 JSON）
            models = await client.openai.models()
            assert any(m["id"] == "agentlab-harness-decision" for m in models["data"])
            chat = await client.openai.chat_completions(
                [{"role": "user", "content": "评估渠道 9 折促销是否可行"}],
                model="agentlab-harness-decision",
                metadata={"decision_domain": "commercial.promo_pricing", "facts": {"list_price": 100, "unit_cost": 70}},
            )
            assert chat["x_agentlab"]["status"] == "RECOMMENDED"
            assert "OPT-PROMO" in chat["choices"][0]["message"]["content"]

        # 同步 Python SDK 验证
        with HarnessClient.embedded(app=iso_app) as sync_c:
            sync_methods = sync_c.list_decision_methods(domain="commercial.promo_pricing")
            assert len(sync_methods) == 1

    # 2. 主应用上的 MCP / A2A / Access Key 作用域与跨租户隔离
    await init_db()
    await auth_env.reset()
    await auth_env.turn_on_local()
    try:
        svc_a = await auth_env.make_service("svc-di-a")
        svc_b = await auth_env.make_service("svc-di-b")
        _, key_a = await auth_env.make_key(svc_a, scopes=("harness.read", "harness.run", "protocols.use"))
        _, key_b_ro = await auth_env.make_key(svc_b, scopes=("harness.read", "protocols.use"))
        ca = auth_env.keyed(key_a)
        cb = auth_env.keyed(key_b_ro)

        # A 创建决策，B 无法跨租户读取；受限密钥禁止 environment="prod"
        r_dec = await ca.post(
            "/api/harness/decisions",
            json={"decision_domain": "manufacturing.order_acceptance", "facts": SPEC_FACTS, "reserve_resources": False},
        )
        assert r_dec.status_code == 200, r_dec.text
        did_a = r_dec.json()["decision_id"]

        assert (await cb.get(f"/api/harness/decisions/{did_a}")).status_code == 403
        assert (await ca.post(f"/api/harness/decisions/{did_a}/execute", json={"option_id": "OPT-2", "approved": True, "environment": "prod"})).status_code == 403
        assert (await cb.post("/api/harness/decisions", json={"decision_domain": "manufacturing.order_acceptance", "facts": SPEC_FACTS})).status_code == 403

        # MCP tools/list & tools/call
        mcp_tools = (await ca.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})).json()["result"]["tools"]
        mcp_names = {t["name"] for t in mcp_tools}
        assert {"harness_list_decision_methods", "harness_evaluate_decision", "harness_simulate_decision", "harness_execute_decision", "harness_replay_decision_policy"} <= mcp_names

        mcp_call = (
            await ca.post(
                "/api/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "harness_evaluate_decision",
                        "arguments": {"decision_domain": "manufacturing.order_acceptance", "facts": SPEC_FACTS, "shadow": True},
                    },
                },
            )
        ).json()["result"]
        assert mcp_call["isError"] is False
        assert mcp_call["structuredContent"]["status"] == "RECOMMENDED"

        # A2A agent-card & harness:decision skill
        card = (await ca.get("/.well-known/agent.json")).json()
        assert any(s["id"] == "harness:decision" for s in card["skills"])
        a2a_res = (
            await ca.post(
                "/api/a2a",
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tasks/send",
                    "params": {
                        "skill_id": "harness:decision",
                        "message": {
                            "role": "user",
                            "parts": [
                                {"type": "text", "text": "评估急单 500 套"},
                                {"type": "data", "data": {"decision_domain": "manufacturing.order_acceptance", "facts": SPEC_FACTS, "shadow": True}},
                            ],
                        },
                    },
                },
            )
        ).json()["result"]
        assert a2a_res["status"]["state"] == "completed"
        data_part = next(p["data"] for p in a2a_res["artifacts"][0]["parts"] if p["type"] == "data")
        assert data_part["status"] == "RECOMMENDED"
    finally:
        await auth_env.reset()


def test_cli_decision_commands() -> None:
    """CLI `agentlab decision methods` 冒烟验证（同步入口）。"""
    runner = CliRunner()
    res_cli = runner.invoke(cli, ["decision", "methods"])
    assert res_cli.exit_code == 0, res_cli.output
    parsed_cli = json.loads(res_cli.output)
    assert parsed_cli["count"] >= 2


@pytest.mark.asyncio
async def test_canonical_entity_action_bindings_and_constraint_rules() -> None:
    """验证 CanonicalEntity 本体扩展字段 action_bindings / constraint_rules 与人工审阅流。"""
    from sqlalchemy import delete
    from app.db.models_ontology import CanonicalEntity

    await init_db()
    ekey = "di_test_prod_line"
    async with SessionLocal() as db:
        await db.execute(delete(CanonicalEntity).where(CanonicalEntity.key == ekey))
        await db.commit()

        ent = await create_entity(
            db,
            {
                "key": ekey,
                "label": "测试产线实体",
                "action_bindings": [
                    {
                        "id": "act_lock_wo",
                        "name": "锁定急单排程工单",
                        "capability_name": "mes.lock_work_order",
                        "min_autonomy_level": "L2",
                        "rollback_capability": "mes.release_work_order",
                        "status": "proposed",
                    }
                ],
                "constraint_rules": [
                    {
                        "id": "rule_vip_zero_delay",
                        "name": "VIP 订单零延期红线",
                        "expression": "existing_vip_orders_delay_days == 0",
                        "severity": "hard",
                        "freshness_ttl_seconds": 600,
                        "status": "proposed",
                    }
                ],
            },
            actor="architect",
        )
        await db.commit()
        d0 = entity_to_dict(ent)
        assert len(d0["action_bindings"]) == 1 and d0["action_bindings"][0]["status"] == "proposed"
        assert len(d0["constraint_rules"]) == 1 and d0["constraint_rules"][0]["severity"] == "hard"

        ent = await review_entity_item(
            db,
            ent.id,
            target_kind="action_binding",
            item_id="act_lock_wo",
            status="confirmed",
            actor="ops_lead",
        )
        ent = await review_entity_item(
            db,
            ent.id,
            target_kind="constraint_rule",
            item_id="rule_vip_zero_delay",
            status="confirmed",
            actor="ops_lead",
        )
        await db.commit()
        d1 = entity_to_dict(ent)
        assert d1["action_bindings"][0]["status"] == "confirmed"
        assert d1["constraint_rules"][0]["status"] == "confirmed"
        assert d1["version"] == 3

        await db.execute(delete(CanonicalEntity).where(CanonicalEntity.key == ekey))
        await db.commit()


# ---------------------------------------------------------------------------
# Wave 1–3 综合安全隔离、审批闭环、本体、工具、调度与 CLI/SDK 回归测试
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave1_decision_approval_task_respond_and_reject(tmp_path: Path):
    """验证 Stage 6 生成的 `agentlab.decision_approval/1` 待办可通过 `/api/tasks/{id}/respond` 真正执行与驳回释放占坑。"""
    import httpx
    from app.db.base import SessionLocal, init_db
    from app.db.models import Task
    from app.main import app as fastapi_app
    from agentlab_harness.decision import get_active_decision_engine

    await init_db()
    eng = get_active_decision_engine()

    # 1. 评估一笔 L2 急单，发起待办（不直接 approved），验证落盘 Task.form 含完整审批信息
    d_approve = await eng.evaluate(
        DecisionRequest(
            request_id="req-task-approve-001",
            decision_domain="manufacturing.order_acceptance",
            autonomy_level="L2",
            facts=dict(SPEC_FACTS),
        ),
        persist=True,
        seal=True,
        owner="alice",
    )
    exec_pending = await eng.execute(d_approve.decision_id, {"option_id": "OPT-2", "actor": "alice", "approved": False})
    assert exec_pending.state == "awaiting_approval"
    assert exec_pending.task_id is not None

    async with SessionLocal() as db:
        trow = await db.get(Task, exec_pending.task_id)
        assert trow is not None
        assert trow.form["format"] == "agentlab.decision_approval/1"
        assert trow.form["decision_id"] == d_approve.decision_id
        assert len(trow.form["options"]) >= 2
        assert len(trow.form["evidence_refs"]) >= 1

    # 2. 通过标准 `/api/tasks/{task_id}/respond` 批准并验证 Stage 6 续行执行
    transport = httpx.ASGITransport(app=fastapi_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        resp = await client.post(
            f"/api/tasks/{exec_pending.task_id}/respond",
            json={"decision": "approve", "values": {"option_id": "OPT-2", "environment": "simulated"}, "note": "同意分批接单"},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["resolved"] is True
        assert data["task"]["outcome"]["execution"]["state"] == "approved_and_executed"

    rec_after = eng.logs.get(d_approve.decision_id)
    assert rec_after["execution_state"] == "approved_and_executed"
    assert rec_after.get("outcome_due_at") is not None

    # 3. 验证驳回路径：创建第二笔待办，驳回后释放资源软占坑
    d_reject = await eng.evaluate(
        DecisionRequest(
            request_id="req-task-reject-002",
            decision_domain="manufacturing.order_acceptance",
            autonomy_level="L2",
            facts=dict(SPEC_FACTS),
        ),
        persist=True,
        seal=True,
        owner="alice",
    )
    res_before = eng.contention.list_reservations(active_only=True, decision_id=d_reject.decision_id)
    assert len(res_before) >= 1
    exec_pend2 = await eng.execute(d_reject.decision_id, {"option_id": "OPT-2", "actor": "alice", "approved": False})
    assert exec_pend2.task_id is not None

    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        resp2 = await client.post(
            f"/api/tasks/{exec_pend2.task_id}/respond",
            json={"decision": "reject", "note": "客户取消紧急加单"},
        )
        assert resp2.status_code == 200, resp2.text
        assert resp2.json()["task"]["outcome"]["execution"]["state"] == "rejected"

    res_after = eng.contention.list_reservations(active_only=True, decision_id=d_reject.decision_id)
    assert res_after == []
    assert eng.logs.get(d_reject.decision_id)["execution_state"] == "rejected"


@pytest.mark.asyncio
async def test_wave1_engine_hardening_double_exec_semver_l3_and_preflight(tmp_path: Path):
    """验证 Wave 1B：双次执行防重、payload_hash 冲突、SemVer 排序、Pre-Flight 硬降级与墙钟占坑限制。"""
    from datetime import datetime, timedelta, timezone
    from agentlab_harness.decision import (
        DecisionEngine,
        DecisionMethodSpec,
        DecisionOption,
        EligibilityResult,
    )
    from agentlab_harness.decision.schema import EvidenceRef, utc_iso

    eng = DecisionEngine(storage_dir=tmp_path / "dec_hardening")

    # 1. SemVer: 1.10.0 必须高于 1.9.0
    def _dummy_solve(facts, policy, assumptions):
        return {
            "options": [
                DecisionOption(option_id="OPT-1", summary="执行", feasible=True, projected_metrics={"score": 1.0}),
                DecisionOption(option_id="OPT-2", summary="基线", is_baseline=True, feasible=True, projected_metrics={"score": 0.0}),
            ],
            "evidence_refs": [EvidenceRef(claim="ok", source="test://ok")],
            "rollback_or_followup": "可回滚",
        }

    for ver in ("1.2.0", "1.9.0", "1.10.0"):
        eng.registry.register_spec(
            DecisionMethodSpec(
                method_id=f"ver-check@{ver}",
                version=ver,
                decision_domain="test.semver",
                title=f"v{ver}",
                eligibility_fn=lambda f, p: EligibilityResult(eligible=True),
                solve_fn=_dummy_solve,
            )
        )
    resolved = eng.registry.resolve(decision_domain="test.semver")
    assert resolved is not None and resolved.method_id == "ver-check@1.10.0"

    # 2. Pre-Flight 硬降级：若 solver 漏掉 rollback_or_followup，强制降级 REFUSED
    def _bad_solve(facts, policy, assumptions):
        return {
            "options": [
                DecisionOption(option_id="OPT-1", summary="缺回滚", feasible=True, projected_metrics={"score": 1.0}),
                DecisionOption(option_id="OPT-2", summary="基线", is_baseline=True, feasible=True, projected_metrics={"score": 0.0}),
            ],
            "evidence_refs": [EvidenceRef(claim="ok", source="test://ok")],
            "rollback_or_followup": "",
        }

    eng.registry.register_spec(
        DecisionMethodSpec(
            method_id="bad-preflight@1.0.0",
            version="1.0.0",
            decision_domain="test.bad_preflight",
            title="Bad PreFlight",
            eligibility_fn=lambda f, p: EligibilityResult(eligible=True),
            solve_fn=_bad_solve,
        )
    )
    bad_out = await eng.evaluate(
        DecisionRequest(decision_domain="test.bad_preflight", facts={"x": 1}),
        persist=False,
        seal=False,
    )
    assert bad_out.status == "REFUSED"
    assert bad_out.recommended_option_id is None
    assert bad_out.refusal_reason and "Pre-Flight" in bad_out.refusal_reason
    assert all(c.passed for c in bad_out.preflight_checks)

    # 3. 重复执行防重 & 同 idempotency_key 换方案冲突拦截
    d_ok = await eng.evaluate(
        DecisionRequest(
            decision_domain="manufacturing.order_acceptance",
            autonomy_level="L2",
            facts=dict(SPEC_FACTS),
        ),
        persist=True,
        seal=False,
    )
    r1 = await eng.execute(
        d_ok.decision_id,
        {"option_id": "OPT-2", "approved": True, "idempotency_key": "idem-fixed-1"},
    )
    assert r1.state == "approved_and_executed"
    # 同幂等键同方案 -> 幂等回放
    r1_dup = await eng.execute(
        d_ok.decision_id,
        {"option_id": "OPT-2", "approved": True, "idempotency_key": "idem-fixed-1"},
    )
    assert r1_dup.state == "approved_and_executed"
    # 同幂等键换方案 -> 拒绝
    with pytest.raises(ValueError, match="禁止重复|完成执行|不一致|冲突|已执行"):
        await eng.execute(
            d_ok.decision_id,
            {
                "option_id": "OPT-3",
                "approved": True,
                "override_reason_code": "risk_preference",
                "idempotency_key": "idem-fixed-1",
            },
        )
    # 换新幂等键重复执行已完结决策 -> 拒绝
    with pytest.raises(ValueError, match="禁止重复|完成执行|已执行"):
        await eng.execute(
            d_ok.decision_id,
            {"option_id": "OPT-2", "approved": True, "idempotency_key": "idem-fixed-2"},
        )

    # 4. 远期伪造时间戳软占坑不得超墙钟上限（<= now + 7d）
    from agentlab_harness.decision.schema import ResourceClaim

    far_future_dt = datetime.now(timezone.utc) + timedelta(days=3650)
    resvs = eng.contention.reserve(
        "dec_wall_test",
        [ResourceClaim(resource_key="line_b_hours", quantity=10.0, unit="h")],
        ttl_seconds=3600,
        now=far_future_dt,
        owner="tester",
    )
    assert len(resvs) == 1
    exp_dt = datetime.fromisoformat(resvs[0]["expires_at"].replace("Z", "+00:00"))
    assert exp_dt <= datetime.now(timezone.utc) + timedelta(seconds=3700)


@pytest.mark.asyncio
async def test_wave1_multitenant_isolation_and_restricted_key_guards(tmp_path: Path):
    """验证 Wave 1A：跨用户隔离（reservations/triggers/A2A）、受限密钥拦截（prod/test/L2 bypass/OpenAI/MCP）。"""
    await auth_env.reset()
    await auth_env.turn_on_local()
    try:
        svc_a = await auth_env.make_service("svc-di-a")
        svc_b = await auth_env.make_service("svc-di-b")
        _, key_a_full = await auth_env.make_key(svc_a, scopes=("harness.read", "harness.run", "protocols.use"))
        _, key_a_proto_only = await auth_env.make_key(svc_a, scopes=("protocols.use",))
        _, key_a_read_only = await auth_env.make_key(svc_a, scopes=("harness.read", "protocols.use"))
        _, key_b_full = await auth_env.make_key(svc_b, scopes=("harness.read", "harness.run", "protocols.use"))

        ca = auth_env.keyed(key_a_full)
        cb = auth_env.keyed(key_b_full)
        c_proto = auth_env.keyed(key_a_proto_only)
        c_ro = auth_env.keyed(key_a_read_only)

        # 1. OpenAI 端点必须校验 harness.run 作用域
        r_oai = await c_proto.post(
            "/api/v1/chat/completions",
            json={"model": "agentlab-harness-decision", "messages": [{"role": "user", "content": "{}"}]},
        )
        assert r_oai.status_code == 403

        # 2. MCP 仅持有 protocols.use 无 harness.read/run 时隐藏 harness 工具；只读 key 隐藏写工具
        r_mcp_proto = await c_proto.post(
            "/api/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert r_mcp_proto.status_code == 200
        names_proto = [t["name"] for t in r_mcp_proto.json()["result"]["tools"]]
        assert not any(n.startswith("harness_") for n in names_proto)

        r_mcp_ro = await c_ro.post(
            "/api/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        names_ro = [t["name"] for t in r_mcp_ro.json()["result"]["tools"]]
        assert "harness_list_decision_methods" in names_ro
        assert "harness_execute_decision" not in names_ro

        # 3. 用户 A 创建决策与触发器，用户 B 无法读取/删除/误触发
        r_dec = await ca.post(
            "/api/harness/decisions",
            json={
                "decision_domain": "manufacturing.order_acceptance",
                "autonomy_level": "L2",
                "facts": dict(SPEC_FACTS),
                "stream": False,
            },
        )
        assert r_dec.status_code == 200
        did = r_dec.json()["decision_id"]

        # 受限密钥禁止对 prod/test 直接写回或 L2 直接 approved=True 跳过审批
        r_prod = await ca.post(
            f"/api/harness/decisions/{did}/execute",
            json={"option_id": "OPT-2", "approved": True, "environment": "prod"},
        )
        assert r_prod.status_code == 403
        r_l2_bypass = await ca.post(
            f"/api/harness/decisions/{did}/execute",
            json={"option_id": "OPT-2", "approved": True, "environment": "simulated"},
        )
        assert r_l2_bypass.status_code == 403

        # reservations 隔离：B 看不到 A 的软占坑
        res_b = await cb.get("/api/harness/decision-reservations")
        assert res_b.status_code == 200
        assert not any(r["decision_id"] == did for r in res_b.json()["reservations"])

        # triggers 隔离：A 注册触发器，B 看不到也不能删
        r_trg = await ca.post(
            "/api/harness/decision-triggers",
            json={
                "name": "A 专属触发器",
                "event_type": "iso.order.urgent",
                "condition": "order_qty >= 100",
                "method_id": "mfg-order-quote-gate@1.0.0",
                "shadow": True,
            },
        )
        assert r_trg.status_code == 200
        tid = r_trg.json()["id"]
        assert not any(t["id"] == tid for t in (await cb.get("/api/harness/decision-triggers")).json()["triggers"])
        assert (await cb.delete(f"/api/harness/decision-triggers/{tid}")).status_code == 403
        assert (await ca.delete(f"/api/harness/decision-triggers/{tid}")).status_code == 200

        # A2A 任务隔离：A 创建任务，B 不能 tasks/get 或 tasks/cancel
        a2a_send = await ca.post(
            "/api/a2a",
            json={
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tasks/send",
                "params": {
                    "skill_id": "harness:decision",
                    "message": {
                        "role": "user",
                        "parts": [
                            {"type": "text", "text": "隔离测试"},
                            {"type": "data", "data": {"decision_domain": "manufacturing.order_acceptance", "facts": SPEC_FACTS, "shadow": True}},
                        ],
                    },
                },
            },
        )
        a2a_tid = a2a_send.json()["result"]["id"]
        a2a_b_get = await cb.post(
            "/api/a2a",
            json={"jsonrpc": "2.0", "id": 10, "method": "tasks/get", "params": {"id": a2a_tid}},
        )
        assert "error" in a2a_b_get.json()
    finally:
        await auth_env.reset()


@pytest.mark.asyncio
async def test_wave3_tools_hooks_scheduler_and_ontology_graph(tmp_path: Path):
    """验证 Wave 3：内置 5 个决策工具、on_permission Hook 触发、调度器到期回填扫描、本体图谱暴露动作/约束。"""
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import delete
    from agentlab_harness.config import HarnessConfig
    from agentlab_harness.decision import DecisionRequest, get_active_decision_engine
    from agentlab_harness.decision.schema import utc_iso
    from agentlab_harness.permission import PermissionBroker, PermissionDeniedError
    from agentlab_harness.plugin import hook_registry
    from agentlab_harness.tool import list_tool_descriptors
    from app.data.entities import create_entity, review_entity_item
    from app.db.base import SessionLocal, init_db
    from app.db.models_ontology import CanonicalEntity
    from app.ledger.ontology import build_published_ontology_graph
    from app.scheduler.loop import _decision_outcome_tick

    await init_db()

    # 1. 内置工具包含 5 个企业决策工具与决策配置
    cfg = HarnessConfig()
    assert cfg.decision.outcome_harvest_days == 7
    assert cfg.policy_for("decision_execute") == "ask"
    descs = await list_tool_descriptors()
    tool_names = {d["name"] for d in descs}
    for expected in (
        "decision_list_methods",
        "decision_evaluate",
        "decision_simulate",
        "decision_execute",
        "decision_replay_policy",
    ):
        assert expected in tool_names

    # 2. on_permission Hook 真实触发
    hook_events: list[str] = []

    @hook_registry.on("on_permission")
    async def _cap_perm(payload: dict) -> dict:
        hook_events.append(str(payload.get("phase")))
        return payload

    try:
        broker = PermissionBroker()
        with pytest.raises(PermissionDeniedError):
            await broker.check_or_ask(
                session_id="s_hook",
                turn_id="t1",
                category="decision_execute",
                tool_name="decision_execute",
                summary="测试权限钩子",
                arguments={},
                mode="governed",
                config=cfg,
                always_allowed=set(),
                interactive_wait=False,
            )
        assert "asked" in hook_events and "replied" in hook_events
    finally:
        hook_registry._hooks["on_permission"] = [
            fn for fn in hook_registry._hooks.get("on_permission", []) if fn is not _cap_perm
        ]

    # 3. Scheduler Stage 7 到期自动扫描通知（幂等不重复）
    eng = get_active_decision_engine()
    d_sched = await eng.evaluate(
        DecisionRequest(
            request_id="req-sched-harvest-001",
            decision_domain="manufacturing.order_acceptance",
            autonomy_level="L2",
            facts=dict(SPEC_FACTS),
        ),
        persist=True,
        seal=False,
    )
    await eng.execute(d_sched.decision_id, {"option_id": "OPT-2", "approved": True})
    past_iso = utc_iso(datetime.now(timezone.utc) - timedelta(hours=1))
    with eng.logs._lock:
        eng.logs._records[d_sched.decision_id]["outcome_due_at"] = past_iso
        snap = dict(eng.logs._records[d_sched.decision_id])
    eng.logs._persist_one(d_sched.decision_id, snap)

    notified_1 = await _decision_outcome_tick()
    assert d_sched.decision_id in notified_1
    notified_2 = await _decision_outcome_tick()
    assert d_sched.decision_id not in notified_2

    # 4. 本体图谱暴露已确认的 action_bindings 与 constraint_rules
    ekey = "di_graph_test_entity"
    async with SessionLocal() as db:
        await db.execute(delete(CanonicalEntity).where(CanonicalEntity.key == ekey))
        await db.commit()
        ent = await create_entity(
            db,
            {
                "key": ekey,
                "label": "图谱测试产线",
                "action_bindings": [
                    {
                        "id": "act_g1",
                        "name": "锁定产能",
                        "capability_name": "mes.lock_capacity",
                        "min_autonomy_level": "L2",
                        "status": "proposed",
                    }
                ],
                "constraint_rules": [
                    {
                        "id": "rule_g1",
                        "name": "毛利红线",
                        "expression": "gross_margin_rate >= 0.15",
                        "severity": "hard",
                        "status": "proposed",
                    }
                ],
            },
            actor="architect",
        )
        await review_entity_item(db, ent.id, target_kind="action_binding", item_id="act_g1", status="confirmed", actor="lead")
        await review_entity_item(db, ent.id, target_kind="constraint_rule", item_id="rule_g1", status="confirmed", actor="lead")
        await db.commit()
        graph = await build_published_ontology_graph(db, include_proposed=False)
        assert any(a.get("capability_name") == "mes.lock_capacity" for a in graph.get("action_bindings", []))
        assert any(r.get("expression") == "gross_margin_rate >= 0.15" for r in graph.get("constraint_rules", []))
        await db.execute(delete(CanonicalEntity).where(CanonicalEntity.key == ekey))
        await db.commit()


def test_wave3_cli_and_sync_sdk_parity():
    """验证 Wave 3：CLI 全量子命令与同步 SDK 方法完备性。"""
    from click.testing import CliRunner
    from agentlab_harness.cli import cli
    from agentlab_sdk import HarnessClient

    runner = CliRunner()
    res_help = runner.invoke(cli, ["decision", "--help"])
    assert res_help.exit_code == 0
    for cmd in ("methods", "evaluate", "get", "simulate", "execute", "logs", "outcome", "replay", "calibration", "reservations", "triggers", "fire-event"):
        assert cmd in res_help.output

    for attr in (
        "list_decision_logs",
        "list_decision_triggers",
        "delete_decision_trigger",
        "inspect_ontology",
        "discover_ontology",
        "review_ontology",
    ):
        assert hasattr(HarnessClient, attr)


@pytest.mark.asyncio
async def test_productized_decision_jobs_schemas_and_isolation(tmp_path: Path):
    """验证产品化升级：后台解耦 DecisionJobManager（evaluate/replay/trigger_fire/cancel/reap）、
    结构化 fact_schema/policy_schema、审批表单 ui_schema 以及多租户受限密钥隔离。"""
    import asyncio as _asyncio
    import httpx
    from agentlab_harness.decision import DecisionEngine, DecisionJobManager
    from agentlab_harness.decision.jobs import DecisionJob
    from app.db.base import SessionLocal, init_db
    from app.db.models import Task
    from app.main import app as fastapi_app

    await init_db()

    # 1. 启动回收 reap_interrupted：模拟磁盘遗留的 running 作业
    iso_mgr = DecisionJobManager(storage_dir=tmp_path / "reap_jobs")
    orphan = DecisionJob(
        job_id="djob_orphan_001",
        kind="evaluate",
        title="异常重启残留测试任务",
        status="running",
        owner="tester",
    )
    iso_mgr._register_job(orphan)
    iso_mgr2 = DecisionJobManager(storage_dir=tmp_path / "reap_jobs")
    reaped = iso_mgr2.reap_interrupted()
    assert reaped == 1
    assert iso_mgr2.get("djob_orphan_001")["status"] == "interrupted"

    # 2. 方法列表返回完整结构化 fact_schema / policy_schema
    transport = httpx.ASGITransport(app=fastapi_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        r_methods = await client.get("/api/harness/decision-methods")
        assert r_methods.status_code == 200
        methods = r_methods.json()["methods"]
        mfg = next(m for m in methods if m["method_id"] == "mfg-order-quote-gate@1.0.0")
        assert len(mfg["fact_schema"]) >= 5
        assert len(mfg["policy_schema"]) >= 2
        assert any(f["key"] == "order_qty" and f["label"] for f in mfg["fact_schema"])

        # 3. 提交后台 evaluate 作业（202 Accepted），验证断连安全、SSE 回放与最终落盘
        r_sub = await client.post(
            "/api/harness/decision-jobs",
            json={
                "kind": "evaluate",
                "request": {
                    "decision_domain": "manufacturing.order_acceptance",
                    "autonomy_level": "L2",
                    "trigger_event": "后台作业产品化回归验证急单",
                    "facts": dict(SPEC_FACTS),
                },
            },
        )
        assert r_sub.status_code == 202, r_sub.text
        job = r_sub.json()
        jid = job["job_id"]
        assert job["kind"] == "evaluate"

        # 轮询直至完成（最多 5s）
        done_job = job
        for _ in range(50):
            r_poll = await client.get(f"/api/harness/decision-jobs/{jid}")
            assert r_poll.status_code == 200
            done_job = r_poll.json()
            if done_job["status"] in ("succeeded", "failed", "cancelled"):
                break
            await _asyncio.sleep(0.05)
        assert done_job["status"] == "succeeded", done_job
        assert done_job["decision_id"] is not None
        assert done_job["result"]["status"] == "RECOMMENDED"
        assert done_job["result"]["recommended_option_id"] == "OPT-2"

        # SSE 流对已完成作业返回 snapshot 后立即优雅结束
        r_sse = await client.get(f"/api/harness/decision-jobs/{jid}/events")
        assert r_sse.status_code == 200
        assert "event: decision.job.snapshot" in r_sse.text
        assert jid in r_sse.text

        # 状态接口暴露 active_decision_jobs_count
        r_st = await client.get("/api/harness/status")
        assert r_st.status_code == 200
        assert "active_decision_jobs_count" in r_st.json()

        # 4. 审批桥接 Task.form 携带 ui_schema / method_id
        did = done_job["decision_id"]
        r_exec = await client.post(
            f"/api/harness/decisions/{did}/execute",
            json={
                "option_id": "OPT-2",
                "approved": False,
                "environment": "simulated",
                "acknowledge_contention": True,
            },
        )
        assert r_exec.status_code == 200, r_exec.text
        assert r_exec.json()["state"] == "awaiting_approval", r_exec.json()
        tid = r_exec.json()["task_id"]
        assert tid is not None
        async with SessionLocal() as db:
            trow = await db.get(Task, tid)
            assert trow is not None
            assert isinstance(trow.form.get("ui_schema"), dict)
            assert trow.form.get("method_id") == "mfg-order-quote-gate@1.0.0"

        # 5. 提交后台 replay 与 trigger_fire 作业
        r_rep = await client.post(
            "/api/harness/decision-jobs",
            json={
                "kind": "replay",
                "replay": {
                    "method_id": "mfg-order-quote-gate@1.0.0",
                    "policy_overrides": {"min_gross_margin_rate": 0.22},
                    "limit": 10,
                },
            },
        )
        assert r_rep.status_code == 202, r_rep.text
        rjid = r_rep.json()["job_id"]
        rep_done = r_rep.json()
        for _ in range(50):
            rep_done = (await client.get(f"/api/harness/decision-jobs/{rjid}")).json()
            if rep_done["status"] in ("succeeded", "failed", "cancelled"):
                break
            await _asyncio.sleep(0.05)
        assert rep_done["status"] == "succeeded", rep_done
        assert rep_done["result"]["cases_evaluated"] >= 1

        r_fire = await client.post(
            "/api/harness/decision-jobs",
            json={
                "kind": "trigger_fire",
                "event_type": "noop.product.test",
                "payload": {"order_qty": 10},
            },
        )
        assert r_fire.status_code == 202, r_fire.text
        fjid = r_fire.json()["job_id"]
        fire_done = r_fire.json()
        for _ in range(50):
            fire_done = (await client.get(f"/api/harness/decision-jobs/{fjid}")).json()
            if fire_done["status"] in ("succeeded", "failed", "cancelled"):
                break
            await _asyncio.sleep(0.05)
        assert fire_done["status"] == "succeeded", fire_done

        # 显式取消接口对已结束或新作业均可正常返回 200
        r_cancel = await client.post(f"/api/harness/decision-jobs/{fjid}/cancel")
        assert r_cancel.status_code == 200

    # 6. 多租户受限密钥隔离：svc_a 创建后台决策作业，svc_b 无法列出、查看、订阅或取消
    await auth_env.reset()
    await auth_env.turn_on_local()
    try:
        svc_a = await auth_env.make_service("svc-djob-a")
        svc_b = await auth_env.make_service("svc-djob-b")
        _, key_a = await auth_env.make_key(svc_a, scopes=("harness.read", "harness.run"))
        _, key_b = await auth_env.make_key(svc_b, scopes=("harness.read", "harness.run"))
        ca = auth_env.keyed(key_a)
        cb = auth_env.keyed(key_b)

        ra = await ca.post(
            "/api/harness/decision-jobs",
            json={
                "kind": "evaluate",
                "request": {"decision_domain": "manufacturing.order_acceptance", "facts": dict(SPEC_FACTS)},
            },
        )
        assert ra.status_code == 202, ra.text
        ja_id = ra.json()["job_id"]

        for _ in range(40):
            st_a = (await ca.get(f"/api/harness/decision-jobs/{ja_id}")).json()
            if st_a["status"] in ("succeeded", "failed"):
                break
            await _asyncio.sleep(0.05)

        assert (await cb.get(f"/api/harness/decision-jobs/{ja_id}")).status_code == 403
        assert (await cb.get(f"/api/harness/decision-jobs/{ja_id}/events")).status_code == 403
        assert (await cb.post(f"/api/harness/decision-jobs/{ja_id}/cancel")).status_code == 403
        b_list = (await cb.get("/api/harness/decision-jobs")).json()["jobs"]
        assert not any(j["job_id"] == ja_id for j in b_list)
    finally:
        await auth_env.reset()


@pytest.mark.asyncio
async def test_wave3_wave4_vertical_solvers_grounding_rollback_policies_router_and_sdk_cli(tmp_path: Path):
    """验证 Wave 3A/3B/4B：4 大垂直求解器黄金回归、Tier 3 LP、实时事实锚定、Stage 6 补偿回滚、Stage 7 策略版本发布回滚、决策意图路由与 SDK/CLI 对齐。"""
    from click.testing import CliRunner
    from sqlalchemy import delete

    from agentlab_harness.cli import cli as agentlab_cli
    from agentlab_harness.decision import DecisionEngine, DecisionRequest
    from agentlab_harness.decision.solvers import solve_linear_program
    from agentlab_sdk import AsyncHarnessClient
    from app.chat.router import is_decision_intent
    from app.data.entities import create_entity, review_entity_item
    from app.db.base import SessionLocal, init_db
    from app.db.models_ontology import CanonicalEntity
    from app.main import app as fastapi_app

    await init_db()

    # 1. Tier 3 线性规划确定性求解器
    lp = solve_linear_program(
        c=[-3.0, -2.0],
        A_ub=[[2.0, 1.0]],
        b_ub=[6.0],
        A_eq=[[1.0, 1.0]],
        b_eq=[4.0],
        bounds=[(0.0, 4.0), (0.0, 4.0)],
    )
    assert lp["success"] is True, lp
    assert lp["x"][0] == pytest.approx(2.0, abs=1e-3)
    assert lp["x"][1] == pytest.approx(2.0, abs=1e-3)

    # 2. 问答路由规范性决策意图识别
    assert is_decision_intent("客户紧急加单500套单价420元，我应该全量接单还是分批接单？") is True
    assert is_decision_intent("今年第一季度华东区毛利率是多少？") is False

    # 3. 独立引擎验证全部 4 个垂直求解器 Golden Cases + 策略版本发布与回滚
    eng = DecisionEngine(storage_dir=tmp_path / "dec_wave34")
    for mid in (
        "mfg-order-quote-gate@1.0.0",
        "inv-slow-moving-disposal@1.0.0",
        "proc-supplier-allocation@1.0.0",
        "sales-promo-pricing@1.0.0",
    ):
        report = await eng.verify_golden_cases(mid)
        assert report["ok"] is True, report
        assert report["total"] >= 1

    v1 = eng.policies.publish(
        method_id="mfg-order-quote-gate@1.0.0",
        policy_overrides={"min_gross_margin_rate": 0.16},
        published_by="ops_lead",
        note="提高毛利红线到 16%",
    )
    v2 = eng.policies.publish(
        method_id="mfg-order-quote-gate@1.0.0",
        policy_overrides={"min_gross_margin_rate": 0.25},
        published_by="ops_lead",
        note="临时提高到 25%",
    )
    assert v2.active is True
    out_v2 = await eng.evaluate(
        DecisionRequest(decision_domain="manufacturing.order_acceptance", facts=dict(SPEC_FACTS)),
        persist=False,
        seal=False,
    )
    assert out_v2.method_used is not None
    assert out_v2.method_used.policy_version == v2.policy_version

    restored = eng.policies.rollback(method_id="mfg-order-quote-gate@1.0.0", target_version=v1.policy_version, actor="ops_lead")
    assert restored.policy_version == v1.policy_version
    assert eng.policies.get_active_policy("mfg-order-quote-gate@1.0.0").policy_version == v1.policy_version  # type: ignore[union-attr]

    # 4. 实时事实锚定（entity:// 约束自动注入 + sql:// 真实 SQLite 取数 + 缺失 metric:// 如实报告不编造）
    import sqlite3
    from urllib.parse import quote
    from app.db.models import DataSource

    ekey = "di_ground_line_b"
    ds_name = "di_ground_sqlite_src"
    db_file = tmp_path / "di_ground.sqlite"
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE line_cap (line_name TEXT, avail_hours REAL)")
        conn.execute("INSERT INTO line_cap VALUES ('line_b', 42.5)")
        conn.commit()

    async with SessionLocal() as db:
        await db.execute(delete(CanonicalEntity).where(CanonicalEntity.key == ekey))
        await db.execute(delete(DataSource).where(DataSource.name == ds_name))
        await db.commit()
        db.add(DataSource(id="ds_di_ground_01", name=ds_name, kind="sqlite", database=str(db_file), readonly=True))
        ent = await create_entity(
            db,
            {
                "key": ekey,
                "label": "B 产线实体",
                "constraint_rules": [
                    {
                        "id": "rule_min_margin",
                        "name": "毛利红线",
                        "expression": "gross_margin_rate >= 0.15",
                        "severity": "hard",
                        "freshness_ttl_seconds": 300,
                        "status": "proposed",
                    }
                ],
            },
            actor="architect",
        )
        await review_entity_item(db, ent.id, target_kind="constraint_rule", item_id="rule_min_margin", status="confirmed", actor="ops")
        await db.commit()

    try:
        async with AsyncHarnessClient.embedded(app=fastapi_app) as sdk:
            # 4a. ground_facts API + SDK（entity:// + sql:// + missing metric://）
            sql_q = "SELECT avail_hours FROM line_cap WHERE line_name = 'line_b'"
            sql_uri = f"sql://{ds_name}?sql={quote(sql_q)}"
            g = await sdk.decisions.ground_facts(
                context_refs=[f"entity://{ekey}"],
                fact_bindings={
                    "line_available_hours": sql_uri,
                    "missing_cost": "metric://nonexistent_metric_xyz",
                },
            )
            assert "gross_margin_rate >= 0.15" in g["ontology_hard_constraints"]
            assert g["ontology_freshness_ttl"] == 300
            assert g["facts"]["line_available_hours"] == pytest.approx(42.5)
            assert any("nonexistent_metric_xyz" in str(m.get("ref") or "") for m in g["unresolved_refs"])
            assert any(e.get("artifact_sha256") for e in g["evidence_refs"])

            # 4b. verify_golden + Stage 6 execute + rollback via SDK
            vg = await sdk.decisions.verify_golden("proc-supplier-allocation@1.0.0")
            assert vg["ok"] is True

            ev = await sdk.decisions.evaluate(
                {
                    "decision_domain": "commercial.channel_promotion",
                    "autonomy_level": "L2",
                    "facts": {
                        "base_price_cny": 500,
                        "unit_cost_cny": 250,
                        "baseline_volume": 1200,
                        "available_stock_qty": 1800,
                        "promo_budget_cny": 100000,
                    },
                }
            )
            assert ev["status"] == "RECOMMENDED"
            ex = await sdk.decisions.execute(ev["decision_id"], option_id=ev["recommended_option_id"], approved=True, environment="simulated")
            assert ex["state"] == "approved_and_executed"
            rb = await sdk.decisions.rollback(ev["decision_id"], reason="测试撤销回滚", environment="simulated")
            assert rb["state"] == "rolled_back"
            assert (await sdk.decisions.get(ev["decision_id"]))["execution_state"] == "rolled_back"

            # 4c. policies API via SDK（测试完毕恢复全局策略状态避免污染后续用例）
            from agentlab_harness.decision import get_active_decision_engine

            g_pol = get_active_decision_engine().policies
            p_path = g_pol._file_path()
            orig_bytes = p_path.read_bytes() if p_path.is_file() else None
            try:
                pol = await sdk.decisions.publish_policy(
                    "sales-promo-pricing@1.0.0",
                    policy_overrides={"min_margin_rate": 0.22},
                    note="SDK 测试策略发布",
                )
                assert pol["active"] is True
                pol_list = await sdk.decisions.list_policies(method_id="sales-promo-pricing@1.0.0")
                assert any(p["policy_version"] == pol["policy_version"] for p in pol_list)
            finally:
                if orig_bytes is not None:
                    p_path.write_bytes(orig_bytes)
                elif p_path.is_file():
                    p_path.unlink()
                g_pol._loaded_path = None
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(CanonicalEntity).where(CanonicalEntity.key == ekey))
            await db.execute(delete(DataSource).where(DataSource.name == ds_name))
            await db.commit()

    # 5. CLI 新命令组完整性校验（jobs + decision 新子命令）
    runner = CliRunner()
    r_jobs_help = runner.invoke(agentlab_cli, ["jobs", "--help"])
    assert r_jobs_help.exit_code == 0, r_jobs_help.output
    for sub in ("summary", "list", "get", "cancel"):
        assert sub in r_jobs_help.output

    r_dec_help = runner.invoke(agentlab_cli, ["decision", "--help"])
    assert r_dec_help.exit_code == 0, r_dec_help.output
    for sub in ("ground-facts", "rollback", "policies", "publish-policy", "rollback-policy", "verify-golden", "jobs", "job-get", "job-cancel"):
        assert sub in r_dec_help.output


@pytest.mark.asyncio
async def test_step10_review_security_and_correctness_regressions(tmp_path: Path):
    """回归覆盖 Step 10 多视角代码审查修复的核心安全与正确性缺陷。"""
    from agentlab_harness.config import HarnessConfig
    from agentlab_harness.decision import DecisionEngine, DecisionRequest
    from agentlab_harness.decision.constraints import evaluate_hard_constraints, validate_expression_ast
    from agentlab_harness.decision.solvers import RemoteSolverAdapter
    from agentlab_harness.permission import PermissionBroker, PermissionDeniedError
    from agentlab_harness.tool import HarnessToolContext, invoke_harness_tool
    from app.api import deps
    from app.api.deps import Principal

    # 1. AST 静态全树校验拦截短路右侧属性访问；约束比较 TypeError 安全失败
    with pytest.raises(ValueError):
        validate_expression_ast("False and (1).__class__")
    ok_c, violations_c, _ = evaluate_hard_constraints(["x >= 10"], {"x": "non-numeric"})
    assert ok_c is False and violations_c

    # 2. RemoteSolverAdapter SSRF 防护拦截云元数据地址（即使 allow_intranet=True）
    remote_bad = RemoteSolverAdapter(
        "http://169.254.169.254/latest/meta-data",
        allow_intranet=True,
    )
    with pytest.raises(ValueError):
        await remote_bad.solve(dict(SPEC_FACTS), {}, {})

    # 3. 模拟层注入 policy_<k>（Solver #2 蒙特卡洛与安全裕度正常产出且不再报错）
    eng = DecisionEngine(storage_dir=tmp_path)
    inv_spec = eng.registry.get("inv-slow-moving-disposal@1.0.0")
    out_inv = await eng.evaluate(
        DecisionRequest(
            decision_domain="inventory.slow_moving_disposal",
            autonomy_level="L2",
            facts=dict(inv_spec.golden_cases[0]["facts"]),
            simulation_config={"enable_monte_carlo": True, "monte_carlo_trials": 30},
        ),
        persist=True,
        seal=False,
    )
    assert out_inv.status == "RECOMMENDED"
    assert out_inv.simulation_summary is not None
    assert out_inv.simulation_summary.breach_probability_by_option
    assert out_inv.simulation_summary.breach_probability_by_option[out_inv.recommended_option_id] < 1.0

    # 4. 校准提案 deterministic proposal_id 跨重启持久化，且 shadow/awaiting 不计入 total_executed
    out_sh = await eng.evaluate(
        DecisionRequest(
            decision_domain="manufacturing.order_acceptance",
            autonomy_level="L2",
            facts=dict(SPEC_FACTS),
            shadow=True,
        ),
        persist=True,
        seal=False,
    )
    await eng.execute(out_sh.decision_id, {"option_id": "OPT-2", "shadow": True})
    for _ in range(2):
        d_ov = await eng.evaluate(
            DecisionRequest(
                decision_domain="manufacturing.order_acceptance",
                autonomy_level="L2",
                facts=dict(SPEC_FACTS),
            ),
            persist=True,
            seal=False,
        )
        await eng.execute(
            d_ov.decision_id,
            {
                "option_id": "OPT-3",
                "approved": True,
                "override_reason_code": "risk_preference",
                "environment": "simulated",
            },
        )
    cal1 = eng.logs.generate_calibration_proposals(method_id="mfg-order-quote-gate@1.0.0")
    assert cal1["total_executed"] == 2
    assert cal1["proposals"]
    pid = cal1["proposals"][0]["proposal_id"]
    eng.policies.review_proposal(pid, status="accepted", actor="tester", note="确认采纳")
    # 重新创建引擎实例（模拟重启加载），deterministic proposal_id 与已落盘审阅记录完全对齐
    eng_reloaded = DecisionEngine(storage_dir=tmp_path)
    cal2 = eng_reloaded.logs.generate_calibration_proposals(method_id="mfg-order-quote-gate@1.0.0")
    assert cal2["proposals"][0]["proposal_id"] == pid
    assert eng_reloaded.policies.proposal_reviews()[pid]["status"] == "accepted"

    # 5. PermissionBroker 显式 deny 规则优先于 always_allowed
    cfg_deny = HarnessConfig.model_validate({"permissions": {"datasource_write": "deny"}})
    broker = PermissionBroker()
    assert (
        broker.evaluate(
            category="datasource_write",
            tool_name="datasource_query",
            mode="explore",
            config=cfg_deny,
            always_allowed={"datasource_write", "datasource_write:datasource_query"},
        )
        == "deny"
    )

    # 6. 受限账号调用 Harness 写工具被直接拦截
    tok = deps.set_principal(
        Principal(username="restricted-user", role="user", verified=True, mode="local", via="key")
    )
    try:
        tctx = HarnessToolContext(
            session_id="sess_restr_test",
            turn_id="t1",
            run_id="r1",
            mode="governed",
            config=HarnessConfig(),
        )
        with pytest.raises(PermissionDeniedError):
            await invoke_harness_tool(
                tctx,
                "catalog_propose_fact",
                {"datasource": "any", "table": "t", "grain": "row"},
            )
        with pytest.raises(PermissionDeniedError):
            await invoke_harness_tool(
                tctx,
                "workflow_solidify",
                {"name": "blocked-wf"},
            )
    finally:
        deps.reset_principal(tok)


@pytest.mark.asyncio
async def test_cross_industry_100k_mc_catalog_guard_ontology_actions_and_chat_decision_tools(tmp_path: Path):
    """回归覆盖：跨行业通用求解器、十万级向量化仿真与相关系数冲击、问题/数据起草、数据目录防错拦截、本体动作绑定与问数工具集成。"""
    import sqlite3
    from urllib.parse import quote
    from sqlalchemy import delete

    from agentlab_harness.decision import DecisionEngine, DecisionRequest
    from agentlab_sdk import AsyncHarnessClient
    from app.auth.chat_policy import CHAT_BUILTIN_TOOLS
    from app.data.entities import create_entity, review_entity_item
    from app.db.base import SessionLocal, init_db
    from app.db.models import CatalogNote, DataSource
    from app.db.models_ontology import CanonicalEntity
    from app.main import app as fastapi_app
    from app.tools.decision import DECISION_TOOLS
    from app.tools.registry import ToolContext, all_specs, build_tools

    await init_db()

    # 1. 全部 6 套求解器（含 2 套跨行业通用求解器）黄金回归通过，且支持 100,000 次向量化 Cholesky 联动仿真
    eng = DecisionEngine(storage_dir=tmp_path / "di_100k")
    methods = eng.registry.list_methods()
    assert len(methods) >= 6
    for m in methods:
        assert m.get("supports_vectorized_mc") is True
        res = await eng.verify_golden_cases(m["method_id"])
        assert res["ok"] is True, res

    out_100k = await eng.evaluate(
        DecisionRequest(
            method_id="universal-resource-allocation@1.0.0",
            facts={"total_budget_cny": 1_000_000, "bucket_a_roi": 3.2, "bucket_b_roi": 2.6, "bucket_c_roi": 2.1},
            simulation_config={
                "mode": "monte_carlo",
                "mc_trials": 100_000,
                "correlations": [{"var_a": "roi_env_shock_pct", "var_b": "execution_cost_overrun_pct", "rho": -0.4}],
            },
        ),
        persist=False,
        seal=False,
    )
    assert out_100k.status == "RECOMMENDED"
    sim = out_100k.simulation_summary
    assert sim is not None and sim.vectorized is True and sim.mc_trials == 100_000
    assert sim.win_probability_by_option and sim.tail_risk_by_option and sim.histograms_by_option
    rec_hist = sim.histograms_by_option[out_100k.recommended_option_id]
    assert rec_hist["total"] == 100_000 and len(rec_hist["counts"]) == 20

    # 2. 平台「问数」工具注册与普通用户白名单完整打通
    specs = all_specs()
    for tname in DECISION_TOOLS:
        assert tname in specs
        assert tname in CHAT_BUILTIN_TOOLS
    t_objs = await build_tools(["decision_methods", "decision_evaluate"], ToolContext(run_id="", node_id="agent1"))
    assert len(t_objs) == 2

    # 3. 数据目录 7 类防错拦截 + 本体 action_bindings 注入 Stage 6 + 问题/数据起草接口
    db_file = tmp_path / "cat_guard_di.db"
    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE inv_snap (snap_date TEXT, on_hand_qty REAL, status TEXT)")
    conn.execute("INSERT INTO inv_snap VALUES ('2026-12-18', 120.0, 'active'), ('2026-12-19', 130.0, 'active')")
    conn.commit()
    conn.close()

    ds_name = f"ds_di_cat_{tmp_path.name[:8]}"
    ekey = f"ent_di_act_{tmp_path.name[:8]}"
    async with SessionLocal() as db:
        ds = DataSource(
            name=ds_name,
            kind="sqlite",
            database=str(db_file),
            readonly=True,
            enabled=True,
            schema_cache={
                "tables": {
                    "inv_snap": {
                        "columns": [
                            {"name": "snap_date", "type": "TEXT"},
                            {"name": "on_hand_qty", "type": "REAL"},
                            {"name": "status", "type": "TEXT"},
                        ]
                    }
                }
            },
        )
        db.add(ds)
        await db.flush()
        # 在数据目录标记 on_hand_qty 为存量列（stock）并配置有效过滤条件，触发目录防错检查
        db.add(
            CatalogNote(
                source_id=ds.id,
                table_name="inv_snap",
                version=1,
                notes={
                    "grain": {"value": "每日库存快照", "status": "confirmed", "source": "human"},
                    "valid_filter": {"value": "status = 'active'", "status": "confirmed", "source": "human"},
                    "columns": {
                        "on_hand_qty": {"measure": {"value": "stock", "status": "confirmed", "source": "human"}}
                    },
                },
            )
        )
        ent = await create_entity(
            db,
            {
                "key": ekey,
                "label": "渠道定价策略",
                "constraint_rules": [{"id": "cr_1", "expression": "margin_rate >= 0.10", "severity": "hard", "status": "proposed"}],
                "action_bindings": [
                    {
                        "id": "ab_1",
                        "capability": "crm.apply_pricing_tier",
                        "rollback_capability": "crm.revert_pricing_tier",
                        "approval_role": "商业定价委员会",
                        "description": "发布定价策略至 CRM",
                        "status": "proposed",
                    }
                ],
            },
            actor="architect",
        )
        await review_entity_item(db, ent.id, target_kind="constraint_rule", item_id="cr_1", status="confirmed", actor="ops")
        await review_entity_item(db, ent.id, target_kind="action_binding", item_id="ab_1", status="confirmed", actor="ops")
        await db.commit()

    try:
        async with AsyncHarnessClient.embedded(app=fastapi_app) as sdk:
            # 3a. 可视化绑定目录接口返回实体与数据源表
            cat = await sdk.decisions.grounding_catalog()
            assert any(e["key"] == ekey and e["action_count"] == 1 for e in cat["entities"])
            assert any(d["name"] == ds_name for d in cat["datasources"])

            # 3b. 违反数据目录的 sql://（对存量列 SUM 且漏有效过滤）必须触发 catalog_diagnostics 告警/拦截
            bad_sql = "SELECT SUM(on_hand_qty) AS base_revenue FROM inv_snap"
            g_bad = await sdk.decisions.ground_facts(
                context_refs=[f"entity://{ekey}"],
                fact_bindings={"base_revenue": f"sql://{ds_name}?sql={quote(bad_sql)}"},
            )
            assert g_bad["catalog_diagnostics"], g_bad
            assert any(a["capability"] == "crm.apply_pricing_tier" for a in g_bad["ontology_action_bindings"])

            # 3c. 从问题自动起草 SaaS 定价决策并绑定本体实体 -> 推荐方案自动挂载本体动作与审批角色
            draft = await sdk.decisions.draft(
                mode="problem",
                problem="SaaS 续费季我们要不要给年付客户打85折换现金流？",
                entity_keys=[ekey],
                mc_trials=100_000,
            )
            assert draft["archetype"] == "pricing_retention"
            ev = await sdk.decisions.evaluate(draft["decision_request"])
            assert ev["status"] == "RECOMMENDED"
            assert ev["simulation_summary"]["mc_trials"] == 100_000
            assert "商业定价委员会" in ev["required_approver_role"]
            rec_opt = next(o for o in ev["options"] if o["option_id"] == ev["recommended_option_id"])
            assert any(s["capability"] == "crm.apply_pricing_tier" and s["rollback_capability"] == "crm.revert_pricing_tier" for s in rec_opt["action_plan"])

            # 3d. 从真实数据表起草决策（Data-First）
            draft_data = await sdk.decisions.draft(
                mode="data",
                datasource=ds_name,
                table="inv_snap",
                problem="基于库存数据评估扩容方案",
                mc_trials=10_000,
                use_llm=False,
            )
            assert draft_data["data_profile"].get("table", {}).get("sampled_rows") == 2
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(CatalogNote).where(CatalogNote.table_name == "inv_snap"))
            await db.execute(delete(CanonicalEntity).where(CanonicalEntity.key == ekey))
            await db.execute(delete(DataSource).where(DataSource.name == ds_name))
            await db.commit()


@pytest.mark.asyncio
async def test_turn_context_real_unit_footfall_modeling_and_llm_ast_gate(tmp_path: Path):
    """回归覆盖：问数 ConversationTurn 真实取证、张园客流保单位不误判制造业报价、表列语义挑选与 LLM AST 门禁。"""
    import sqlite3
    import uuid
    from sqlalchemy import delete

    from agentlab_harness.decision.composer import _validate_and_normalize_llm_draft
    from agentlab_sdk import AsyncHarnessClient
    from app.core.artifact_store import put_json
    from app.data.catalog import QUERY_SNAPSHOT_KIND
    from app.db.base import SessionLocal, init_db
    from app.db.models import Artifact, Conversation, ConversationTurn, DataSource, Run
    from app.main import app as fastapi_app

    await init_db()

    db_file = tmp_path / "zhangyuan_test.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE footfall_daily_stat (stat_date TEXT, mmbl_sys REAL, zy_total_sys REAL)")
    conn.execute(
        "INSERT INTO footfall_daily_stat VALUES "
        "('2026-12-01', 11000, 22000), ('2026-12-02', 11500, 23000), ('2026-12-03', 10500, 21000)"
    )
    conn.commit()
    conn.close()

    ds_name = f"zy_test_{uuid.uuid4().hex[:6]}"
    conv_id = f"conv_{uuid.uuid4().hex[:10]}"
    run_id = f"run_{uuid.uuid4().hex[:10]}"
    turn_id = f"turn_{uuid.uuid4().hex[:10]}"
    art_id = await put_json(
        {
            "source": ds_name,
            "sql": "SELECT stat_date, zy_total_sys FROM footfall_daily_stat ORDER BY stat_date DESC LIMIT 3",
            "columns": ["stat_date", "zy_total_sys"],
            "rows": [["2026-12-03", 21000], ["2026-12-02", 23000], ["2026-12-01", 22000]],
            "row_count": 3,
            "truncated": False,
        },
        kind=QUERY_SNAPSHOT_KIND,
        run_id=run_id,
        node_id="agent1",
    )

    async with SessionLocal() as db:
        db.add(
            DataSource(
                name=ds_name,
                kind="sqlite",
                database=str(db_file),
                enabled=True,
                schema_cache={
                    "tables": {
                        "footfall_daily_stat": {
                            "columns": [{"name": "stat_date"}, {"name": "mmbl_sys"}, {"name": "zy_total_sys"}]
                        }
                    }
                },
            )
        )
        db.add(Conversation(id=conv_id, kind="chat", title="张园客流分析"))
        db.add(Run(id=run_id, workflow_id=None, status="done"))
        db.add(
            ConversationTurn(
                id=turn_id,
                conversation_id=conv_id,
                seq=1,
                question="张园昨天的客流量如何？周末要不要做快闪活动？",
                answer="张园近三日日均客流约 22,000 人，昨日为 21,000 人。",
                run_id=run_id,
                status="done",
            )
        )
        await db.commit()

    try:
        async with AsyncHarnessClient.embedded(app=fastapi_app) as sdk:
            # 1. grounding-catalog?turn_id=... 必须真实读取 ConversationTurn 并返回建议预选，不再报 Turn ImportError
            cat = await sdk.decisions.grounding_catalog(turn_id=turn_id)
            tc = cat.get("turn_context")
            assert tc is not None and tc["turn_id"] == turn_id
            assert tc["query_count"] == 1
            assert "footfall_daily_stat" in tc["tables"]
            assert tc["suggestions"]["datasource"] == ds_name
            assert tc["suggestions"]["table"] == "footfall_daily_stat"

            # 2. 张园包含「急单」二字的问题绝不能误判为制造业急单报价模板！
            zy_draft = await sdk.decisions.draft(
                mode="problem",
                problem="张园有企业包场活动急单，怎么评估客流承接与活动投入？",
                mc_trials=10_000,
                use_llm=False,
            )
            assert zy_draft["decision_request"]["method_id"] == "universal-scenario-decision@1.0.0"
            assert zy_draft["archetype"] == "metric_operations"
            assert "制造业" not in zy_draft["archetype_label"]

            # 3. 从问数轮次 + 张园客流表起草决策：优先选中 zy_total_sys（非 mmbl_sys），保留单位「人」且不伪造 base_revenue
            turn_draft = await sdk.decisions.draft(
                mode="turn",
                turn_id=turn_id,
                datasource=ds_name,
                table="footfall_daily_stat",
                mc_trials=10_000,
                use_llm=False,
            )
            assert not any("cannot import name 'Turn'" in n for n in turn_draft.get("notes") or [])
            assert turn_draft["data_profile"]["table"]["primary_column"] == "zy_total_sys"
            assert "base_revenue" not in turn_draft["decision_request"].get("fact_bindings", {})
            assert turn_draft["editable_facts"][0]["unit"] == "人"
            assert turn_draft["editable_facts"][0]["is_assumption"] is False

            ev = await sdk.decisions.evaluate(turn_draft["decision_request"])
            assert ev["status"] == "RECOMMENDED"
            ui_metrics = ev["ui_schema"]["primary_metrics"]
            assert any(m.get("key") == "projected_metric" and m.get("unit") == "人" for m in ui_metrics)

        # 4. LLM 语义建模 AST 校验门禁：通过合法自定义模型，拒收不安全代码或无差异死公式
        good_llm = _validate_and_normalize_llm_draft(
            {
                "archetype_label": "张园周末快闪与夜间延时运营权衡",
                "problem_summary": "评估张园周末快闪市集与夜间延时运营的客流与投入产出",
                "approver_role": "园区运营总监与财务经理",
                "baseline_facts": {
                    "daily_footfall": {"label": "日均客流基线", "value": 22000, "unit": "人", "source": "footfall_daily_stat", "is_assumption": False},
                    "avg_spend": {"label": "人均消费贡献", "value": 35, "unit": "元/人", "source": "参考假设", "is_assumption": True},
                },
                "options_spec": [
                    {"option_id": "OPT-1", "summary": "主题快闪 + 夜间延时至 22 点", "is_baseline": False, "params": {"uplift": 0.22, "budget": 80000}, "trade_offs": ["客流增量高但人力成本上升"]},
                    {"option_id": "OPT-2", "summary": "维持常规运营", "is_baseline": True, "params": {"uplift": 0.0, "budget": 0}, "trade_offs": ["零额外投入"]},
                ],
                "metric_formulas": {
                    "projected_footfall": "daily_footfall * (1 + uplift * (1 + demand_shock))",
                    "net_contribution_cny": "(projected_footfall - daily_footfall) * avg_spend - budget * (1 + cost_shock)",
                },
                "ui_metrics_spec": [
                    {"key": "projected_footfall", "label": "预计日均客流", "unit": "人", "format": "number", "direction": "maximize"},
                    {"key": "net_contribution_cny", "label": "预计净贡献", "unit": "元", "format": "currency_cny", "direction": "maximize"},
                ],
                "objectives": [
                    {"name": "projected_footfall", "direction": "maximize", "weight": 0.5},
                    {"name": "net_contribution_cny", "direction": "maximize", "weight": 0.5},
                ],
                "hard_constraints": ["projected_footfall >= 18000"],
            },
            clean_problem="张园周末快闪评估",
            empirical_cv=0.10,
        )
        assert good_llm is not None
        assert good_llm["facts"]["approver_role"] == "园区运营总监与财务经理"
        assert good_llm["facts"]["ui_metrics_spec"][0]["unit"] == "人"

        bad_llm = _validate_and_normalize_llm_draft(
            {
                "baseline_facts": {"x": 100},
                "options_spec": [
                    {"summary": "A", "params": {"k": 1}},
                    {"summary": "B", "is_baseline": True, "params": {"k": 0}},
                ],
                "metric_formulas": {"bad": "__import__('os').system('echo hacked')"},
            },
            clean_problem="hack",
            empirical_cv=0.1,
        )
        assert bad_llm is None
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(Artifact).where(Artifact.id == art_id))
            await db.execute(delete(ConversationTurn).where(ConversationTurn.id == turn_id))
            await db.execute(delete(Run).where(Run.id == run_id))
            await db.execute(delete(Conversation).where(Conversation.id == conv_id))
            await db.execute(delete(DataSource).where(DataSource.name == ds_name))
            await db.commit()


@pytest.mark.asyncio
async def test_systemic_gate1_dimensions_economic_sanity_sandbox_and_blueprints(tmp_path: Path):
    """全链路验证三阶段系统性治理方案：Gate 1 立项定界、指标可决策性分级、编译期量纲校验、经济学理智门禁、沙盘/受管双态隔离与受管蓝图库/一键固化。"""
    import sqlite3
    import uuid
    from sqlalchemy import delete

    from agentlab_harness.decision import DecisionEngine, DecisionRequest
    from agentlab_harness.decision.composer import _validate_and_normalize_llm_draft
    from agentlab_harness.decision.semantics import classify_metric_decisionability
    from agentlab_sdk import AsyncHarnessClient
    from app.core.artifact_store import put_json
    from app.data.catalog import QUERY_SNAPSHOT_KIND
    from app.db.base import SessionLocal, init_db
    from app.db.models import Artifact, Conversation, ConversationTurn, DataSource, Run
    from app.db.models_metrics import SemanticMetric
    from app.main import app as fastapi_app

    await init_db()

    # 1. 指标可决策性分级：准确区分系统观测计数与经营结果 KPI
    obs_cls = classify_metric_decisionability(
        key="narrative_audit_action_cnt",
        name="月报AI总结操作次数",
        unit="次",
        table_name="narrative_audit_logs",
    )
    assert obs_cls["decision_role"] == "observability" and obs_cls["actionable"] is False
    kpi_cls = classify_metric_decisionability(
        key="zy_total_footfall",
        name="张园总客流",
        unit="人次",
        table_name="footfall_daily_stat",
    )
    assert kpi_cls["decision_role"] == "outcome_kpi" and kpi_cls["actionable"] is True

    # 2. 编译期量纲类型校验：禁止把「人/次（count）」和「元（currency）」直接相加
    eng = DecisionEngine(storage_dir=tmp_path / "sys_dec")
    bad_dim_out = await eng.evaluate(
        DecisionRequest(
            method_id="universal-scenario-decision@1.0.0",
            facts={
                "baseline_metric": 1000,
                "action_budget_cny": 50000,
                "_fact_dimensions": {"baseline_metric": "count", "action_budget_cny": "currency"},
                "options_spec": [
                    {"option_id": "OPT-1", "summary": "错乱量纲方案", "is_baseline": False, "params": {"budget_ratio": 1.0}},
                    {"option_id": "OPT-2", "summary": "维持现状", "is_baseline": True, "params": {"budget_ratio": 0.0}},
                ],
                "metric_formulas": {
                    "nonsense_mix": "baseline_metric + action_budget_cny * budget_ratio",
                },
            },
        ),
        persist=False,
        seal=False,
    )
    assert bad_dim_out.status == "REFUSED"
    assert bad_dim_out.dimensional_checks
    assert "量纲冲突" in (bad_dim_out.refusal_reason or "")

    # LLM IR 校验门禁同样拦截跨量纲加减
    bad_llm_dim = _validate_and_normalize_llm_draft(
        {
            "baseline_facts": {
                "daily_footfall": {"label": "日均客流", "value": 20000, "unit": "人"},
                "promo_cost": {"label": "活动费用", "value": 50000, "unit": "元"},
            },
            "options_spec": [
                {"option_id": "OPT-1", "summary": "活动", "is_baseline": False, "params": {"k": 1}},
                {"option_id": "OPT-2", "summary": "基线", "is_baseline": True, "params": {"k": 0}},
            ],
            "metric_formulas": {
                "mixed_bad": "daily_footfall + promo_cost * k",
            },
        },
        clean_problem="测试量纲拦截",
        empirical_cv=0.1,
    )
    assert bad_llm_dim is None

    # 3. 经济学理智与隐含影子价格门禁：复现 dec_6345d42e065543（花 ¥5,500 换 +0.38 次，净亏 -¥5,481）
    absurd_facts = {
        "baseline_metric": 2.92,
        "action_budget_cny": 10000.0,
        "target_uplift_pct": 0.18,
        "unit_economic_value_cny": 50.0,
        "_grounding_status": "mixed_assumptions",
        "_unverified_fact_keys": ["action_budget_cny", "target_uplift_pct", "unit_economic_value_cny"],
        "options_spec": [
            {"option_id": "OPT-1", "summary": "全量投入 1 万", "is_baseline": False, "params": {"uplift_factor": 1.0, "budget_ratio": 1.0, "execution_risk": 0.08}},
            {"option_id": "OPT-2", "summary": "稳健投入 5500 元", "is_baseline": False, "params": {"uplift_factor": 0.72, "budget_ratio": 0.55, "execution_risk": 0.04}},
            {"option_id": "OPT-3", "summary": "维持现状基线", "is_baseline": True, "params": {"uplift_factor": 0.0, "budget_ratio": 0.0, "execution_risk": 0.0}},
        ],
        "metric_formulas": {
            "projected_metric": "baseline_metric * (1 + target_uplift_pct * uplift_factor * (1 + demand_shock) - execution_risk * risk_shock)",
            "incremental_metric": "projected_metric - baseline_metric",
            "action_spend_cny": "action_budget_cny * budget_ratio * (1 + cost_shock)",
            "estimated_net_value_cny": "incremental_metric * unit_economic_value_cny - action_spend_cny",
        },
    }
    guarded_out = await eng.evaluate(
        DecisionRequest(
            method_id="universal-scenario-decision@1.0.0",
            autonomy_level="L2",
            facts=dict(absurd_facts),
            objectives=[
                {"name": "projected_metric", "direction": "maximize", "weight": 0.6},
                {"name": "estimated_net_value_cny", "direction": "maximize", "weight": 0.4},
            ],
            hard_constraints=["action_spend_cny <= policy_max_investment_cny"],
            policy_overrides={"max_investment_cny": 15000.0},
            assumptions_attested=False,
        ),
        persist=True,
        seal=False,
    )
    assert guarded_out.status == "RECOMMENDED"
    # 经济学门禁阻止亏本方案 OPT-1/OPT-2，自动推荐「维持现状」OPT-3！
    assert guarded_out.recommended_option_id == "OPT-3"
    assert guarded_out.economic_audit is not None
    assert guarded_out.economic_audit["passed"] is False
    assert "OPT-2" in guarded_out.economic_audit["dominated_option_ids"]
    codes = {f["code"] for f in guarded_out.economic_audit["findings"]}
    assert "negative_roi_dominated" in codes and "excessive_shadow_price" in codes

    # 4. 沙盘 vs 受管双态隔离：未签认假设强锁 L1 / sandbox，Stage 6 拒绝正式审批写回
    assert guarded_out.governance_tier == "sandbox"
    assert guarded_out.autonomy_level == "L1"
    sandbox_exec = await eng.execute(
        guarded_out.decision_id,
        {"option_id": "OPT-3", "approved": True, "environment": "simulated"},
    )
    assert sandbox_exec.state == "read_only_l1"

    # 显式开启战略补贴 + 业务签认假设 -> 解锁受管 L2，且负 ROI 方案转为警告放行
    attested_out = await eng.evaluate(
        DecisionRequest(
            method_id="universal-scenario-decision@1.0.0",
            autonomy_level="L2",
            facts=dict(absurd_facts),
            objectives=[
                {"name": "projected_metric", "direction": "maximize", "weight": 0.6},
                {"name": "estimated_net_value_cny", "direction": "maximize", "weight": 0.4},
            ],
            hard_constraints=["action_spend_cny <= policy_max_investment_cny"],
            policy_overrides={"max_investment_cny": 15000.0, "allow_negative_roi_subsidy": True},
            assumptions_attested=True,
        ),
        persist=True,
        seal=False,
    )
    assert attested_out.governance_tier == "governed"
    assert attested_out.autonomy_level == "L2"
    assert attested_out.economic_audit is not None and attested_out.economic_audit["passed"] is True
    gov_exec = await eng.execute(
        attested_out.decision_id,
        {"option_id": attested_out.recommended_option_id, "approved": True, "environment": "simulated"},
    )
    assert gov_exec.state == "approved_and_executed"

    # 5. 端到端 Gate 1 定界（复现「给出最新一个月AI总结」+ 观测指标）+ 受管蓝图库 CRUD + 一键固化
    db_file = tmp_path / "sys_monthly.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE monthly_reports (month TEXT, publish_count INTEGER)")
    conn.execute("INSERT INTO monthly_reports VALUES ('2026-10', 3), ('2026-11', 2), ('2026-12', 4)")
    conn.commit()
    conn.close()

    ds_name = f"sys_ds_{uuid.uuid4().hex[:6]}"
    mk_obs = f"narrative_audit_action_cnt_{uuid.uuid4().hex[:4]}"
    conv_id = f"conv_{uuid.uuid4().hex[:10]}"
    run_id = f"run_{uuid.uuid4().hex[:10]}"
    turn_id = f"turn_{uuid.uuid4().hex[:10]}"
    art_id = await put_json(
        {
            "source": ds_name,
            "sql": "SELECT month, publish_count FROM monthly_reports ORDER BY month DESC LIMIT 3",
            "columns": ["month", "publish_count"],
            "rows": [["2026-12", 4], ["2026-11", 2], ["2026-10", 3]],
            "row_count": 3,
            "truncated": False,
        },
        kind=QUERY_SNAPSHOT_KIND,
        run_id=run_id,
        node_id="agent1",
    )

    async with SessionLocal() as db:
        ds = DataSource(
            name=ds_name,
            kind="sqlite",
            database=str(db_file),
            enabled=True,
            schema_cache={
                "tables": {"monthly_reports": {"columns": [{"name": "month"}, {"name": "publish_count"}]}}
            },
        )
        db.add(ds)
        await db.flush()
        db.add(
            SemanticMetric(
                key=mk_obs,
                name="月报AI总结操作次数",
                unit="次",
                source_id=ds.id,
                table_name="monthly_reports",
                sql_expression="SUM(publish_count)",
                status="enabled",
            )
        )
        db.add(Conversation(id=conv_id, kind="chat", title="月报总结"))
        db.add(Run(id=run_id, workflow_id=None, status="done"))
        db.add(
            ConversationTurn(
                id=turn_id,
                conversation_id=conv_id,
                seq=1,
                question="给出最新一个月（有记录的）AI 总结",
                answer="2026 年 12 月张园客流月报共发布 4 次，AI 总结已归档。",
                run_id=run_id,
                status="done",
            )
        )
        await db.commit()

    created_bp_id: str | None = None
    try:
        async with AsyncHarnessClient.embedded(app=fastapi_app) as sdk:
            # 5a. grounding-catalog 返回蓝图列表、指标可决策性标签与 Gate 1 framing_preview
            cat = await sdk.decisions.grounding_catalog(turn_id=turn_id)
            assert len(cat.get("blueprints") or []) >= 4
            obs_m = next((m for m in cat["metrics"] if m["key"] == mk_obs), None)
            assert obs_m is not None and obs_m["decision_role"] == "observability" and obs_m["actionable"] is False
            tc = cat["turn_context"]
            assert tc["framing_preview"]["status"] == "needs_framing"
            assert mk_obs not in tc["suggestions"]["metric_keys"]

            # 5b. 直接对纯总结轮次起草决策 -> Gate 1 准确拦截并给出建议议题与蓝图
            framed = await sdk.decisions.draft(mode="turn", turn_id=turn_id, use_llm=False)
            assert framed["status"] == "needs_framing"
            assert framed["framing"]["observability_warnings"]
            assert framed["framing"]["suggested_framings"]
            assert framed["suggested_blueprints"]

            # 5c. 选用受管企业蓝图 bp_venue_event_ops -> 实例化成功且不被 publish_count 污染基线
            bp_draft = await sdk.decisions.draft(
                mode="turn",
                turn_id=turn_id,
                blueprint_id="bp_venue_event_ops",
                problem="对比周末快闪与夜间延时对张园客流和净收益的权衡",
                mc_trials=10_000,
                use_llm=False,
            )
            assert bp_draft["status"] == "drafted"
            assert bp_draft["modeling_source"] == "governed_blueprint"
            assert bp_draft["decision_request"]["facts"]["baseline_metric"] == 20000.0

            # 5d. 评估并一键固化为企业受管蓝图 -> 列表可见 -> 删除清理
            ev_bp = await sdk.decisions.evaluate({**bp_draft["decision_request"], "assumptions_attested": True})
            assert ev_bp["status"] == "RECOMMENDED"
            assert ev_bp["governance_tier"] == "governed"
            sol = await sdk.decisions.solidify_blueprint(
                ev_bp["decision_id"],
                name="张园周末快闪标准蓝图",
                industry="商业园区运营",
            )
            assert sol["ok"] is True
            created_bp_id = sol["blueprint"]["blueprint_id"]
            bps = await sdk.decisions.list_blueprints()
            assert any(b["blueprint_id"] == created_bp_id for b in bps)
            del_res = await sdk.decisions.delete_blueprint(created_bp_id)
            assert del_res["ok"] is True
            created_bp_id = None
    finally:
        if created_bp_id:
            try:
                from agentlab_harness.decision import get_active_decision_engine

                get_active_decision_engine().blueprints.delete(created_bp_id)
            except Exception:
                pass
        async with SessionLocal() as db:
            await db.execute(delete(SemanticMetric).where(SemanticMetric.key == mk_obs))
            await db.execute(delete(Artifact).where(Artifact.id == art_id))
            await db.execute(delete(ConversationTurn).where(ConversationTurn.id == turn_id))
            await db.execute(delete(Run).where(Run.id == run_id))
            await db.execute(delete(Conversation).where(Conversation.id == conv_id))
            await db.execute(delete(DataSource).where(DataSource.name == ds_name))
            await db.commit()


@pytest.mark.asyncio
async def test_gate1_llm_framing_classifier_and_fallback(monkeypatch):
    """Gate 1 语义闸门优先调用 LLM 判断开放式增长诉求 vs 纯 BI 查数，支持缓存与安全回退。"""
    import json as _json
    from types import SimpleNamespace
    from langchain_core.messages import AIMessage
    from app.providers import factory as prov_factory
    from agentlab_harness.decision import composer as comp
    from agentlab_harness.decision.semantics import assess_decision_framing, normalize_llm_framing_result

    comp._FRAMING_CACHE.clear()

    # 1. 离线规则兜底也绝不误拦「如何才能够提升客流量」（含中间副词 + 从问数轮次带入）
    rule_open = assess_decision_framing(
        problem="如何才能够提升客流量",
        mode="turn",
        turn_context={"question": "给出张园 3 月总结", "answer_excerpt": "3 月客流汇总", "tables": ["zy_footfall"]},
        discovered_metrics=[],
    )
    assert rule_open["status"] == "ready"
    assert rule_open["judged_by"] == "rule_fallback"
    assert rule_open["intent_category"] == "open_action_goal"

    # 2. normalize_llm_framing_result 严格过滤无效蓝图 key 并保留观测指标告警
    fb = assess_decision_framing(
        problem="给出最新一个月 AI 总结",
        mode="turn",
        discovered_metrics=[{"key": "narrative_publish_count", "name": "月报发布次数", "unit": "次"}],
    )
    norm = normalize_llm_framing_result(
        {
            "intent_category": "pure_bi_lookup",
            "status": "needs_framing",
            "reason": "这是月报摘要查询请求，尚未界定要对比的业务行动。",
            "suggested_framings": [
                {"label": "周末主题活动权衡", "problem": "对比快闪活动与常规运营的客流与净利", "blueprint_key": "venue_event_ops"},
                {"label": "无效蓝图测试", "problem": "对比延长营业时间方案", "blueprint_key": "not_a_real_bp"},
            ],
        },
        fallback_result=fb,
        model_id="deepseek-v4.1-flash-1214",
        available_blueprint_keys={"venue_event_ops"},
    )
    assert norm is not None
    assert norm["status"] == "needs_framing" and norm["judged_by"] == "llm"
    assert norm["observability_warnings"] == ["月报发布次数"]
    assert norm["suggested_framings"][0]["blueprint_key"] == "venue_event_ops"
    assert "blueprint_key" not in norm["suggested_framings"][1]

    # 3. 挂载模拟真实外部模型：验证 LLM 放行「如何才能够提升客流量」、拦截纯查数，以及命中缓存与异常回退
    fake_provider = SimpleNamespace(
        id="prov-llm-gate1",
        name="litellm-test",
        kind="openai_compatible",
        default_model="deepseek-v4.1-flash-1214",
        enabled=True,
    )
    calls: list[str] = []
    next_reply: dict[str, Any] = {"mode": "ok", "payload": {}}

    class _FakeFramingLLM:
        async def ainvoke(self, messages, *args, **kwargs):
            calls.append(str(messages[-1].content))
            if next_reply["mode"] == "error":
                raise RuntimeError("upstream unavailable")
            if next_reply["mode"] == "garbage":
                return AIMessage(content="这不是 JSON")
            return AIMessage(content=_json.dumps(next_reply["payload"], ensure_ascii=False))

    async def _fake_resolve(_db, _p, _m):
        return fake_provider

    monkeypatch.setattr(prov_factory, "resolve_provider", _fake_resolve)
    monkeypatch.setattr(prov_factory, "build_chat_model", lambda _p, _s: _FakeFramingLLM())

    # 3a. 开放式增长诉求 -> LLM 判定 open_action_goal -> ready，且同请求二次调用命中缓存
    next_reply["mode"] = "ok"
    next_reply["payload"] = {
        "intent_category": "open_action_goal",
        "status": "ready",
        "reason": "已明确提升客流量的经营增长目标，可直接生成候选运营抓手方案与维持现状基线对比。",
        "refined_problem": "对比不同商业运营抓手在提升张园客流量与净收益间的权衡",
        "suggested_framings": [],
    }
    res1 = await comp._try_llm_assess_framing(
        None,
        problem="如何才能够提升客流量",
        mode="turn",
        turn_context={"question": "给出张园 3 月总结", "tables": ["zy_footfall"]},
        discovered_metrics=[{"key": "narrative_publish_count", "name": "月报发布次数", "unit": "次"}],
        available_blueprints=[{"key": "venue_event_ops", "name": "商业园区活动", "industry": "商业园区"}],
    )
    assert res1["status"] == "ready"
    assert res1["judged_by"] == "llm"
    assert res1["intent_category"] == "open_action_goal"
    assert res1["judge_model"] == "deepseek-v4.1-flash-1214"
    assert len(calls) == 1

    res1_cached = await comp._try_llm_assess_framing(
        None,
        problem="如何才能够提升客流量",
        mode="turn",
        turn_context={"question": "给出张园 3 月总结", "tables": ["zy_footfall"]},
        discovered_metrics=[{"key": "narrative_publish_count", "name": "月报发布次数", "unit": "次"}],
        available_blueprints=[{"key": "venue_event_ops", "name": "商业园区活动", "industry": "商业园区"}],
    )
    assert res1_cached["status"] == "ready" and len(calls) == 1, "同问题命中 Gate 1 缓存，不重复调模型"

    # 3b. 纯 BI 查数总结 -> LLM 判定 pure_bi_lookup -> needs_framing 并返回定制建议议题
    next_reply["payload"] = {
        "intent_category": "pure_bi_lookup",
        "status": "needs_framing",
        "reason": "该请求旨在获取 3 月历史客流汇总，尚未提出准备采取的行动方案。",
        "suggested_framings": [
            {"label": "周末主题快闪 vs 延时营业", "problem": "对比周末主题快闪与延长夜间营业对客流与净利的权衡", "blueprint_key": "venue_event_ops"},
        ],
    }
    res2 = await comp._try_llm_assess_framing(
        None,
        problem="帮我汇总张园 3 月客流情况",
        mode="turn",
        turn_context={"question": "帮我汇总张园 3 月客流情况", "tables": ["zy_footfall"]},
        available_blueprints=[{"key": "venue_event_ops", "name": "商业园区活动", "industry": "商业园区"}],
    )
    assert res2["status"] == "needs_framing"
    assert res2["judged_by"] == "llm"
    assert res2["intent_category"] == "pure_bi_lookup"
    assert res2["suggested_framings"][0]["label"] == "周末主题快闪 vs 延时营业"

    # 3c. 模型输出乱码或调用失败 -> 安全回退确定性规则，不中断流程
    next_reply["mode"] = "garbage"
    res3 = await comp._try_llm_assess_framing(
        None,
        problem="怎样才能提高门店复购率",
        mode="problem",
    )
    assert res3["status"] == "ready" and res3["judged_by"] == "rule_fallback"

    next_reply["mode"] = "error"
    res4 = await comp._try_llm_assess_framing(
        None,
        problem="给出上月销售额总结",
        mode="problem",
    )
    assert res4["status"] == "needs_framing" and res4["judged_by"] == "rule_fallback"
    comp._FRAMING_CACHE.clear()
