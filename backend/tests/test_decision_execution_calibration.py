"""Wave 4 正式执行写回与闭环校准/回放测试套件：

覆盖：
1. 执行写回双开关保护（默认 ledger_only，未同时开启模型 live 与服务端 AGENTLAB_DECISION_LIVE_WRITEBACK=1 绝不调用外部）；
2. 无外部动作模型平滑记录「已采纳，无外部动作」；
3. 防重复执行（禁止重复执行或切换方案）、TOCTOU 实时事实漂移致不可行拦截、多步逆序补偿回滚；
4. L2 审批后自动触发 `decision_execute` 后台作业、L3 护栏满足自动执行、不满足降级 L2；
5. 闭环校准最小样本门槛（< 5 样本返回「样本不足」不给建议；>= 5 样本统计改选率与偏差中位数并生成建议）；
6. 采纳校准建议生成草稿版本，发布前强制黄金样例校验；历史策略后台回放 `decision_policy_replay`。
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from agentlab_harness.decision.adapters.local import LocalApprovalPort, build_local_ports
from agentlab_harness.decision.calibration import generate_calibration_proposals
from agentlab_harness.decision.execution import resolve_execution_environment
from agentlab_harness.decision.governed import GovernedDecisionEngine
from agentlab_harness.decision.model import DecisionModel, FactDef, OptionDef, UiMetricSpec
from agentlab_harness.decision.schema import (
    ActionStep,
    DecisionExecutionRequest,
    DecisionOption,
    DecisionRollbackRequest,
    ObjectiveSpec,
)
from agentlab_sdk import AsyncHarnessClient
from app.main import app


class _RecordingApprovalPort(LocalApprovalPort):
    """记录每步正/逆向动作调用顺序与环境，用于校验双开关与逆序补偿回滚。"""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[dict[str, Any]] = []

    async def dispatch_action_step(self, **kwargs: Any) -> dict[str, Any]:
        step = kwargs["step"]
        self.calls.append(
            {
                "capability": step.capability,
                "environment": kwargs["environment"],
                "step_index": kwargs["step_index"],
                "idempotency_key": kwargs["idempotency_key"],
            }
        )
        return {
            "capability": step.capability,
            "args": dict(step.args),
            "rollback_capability": step.rollback_capability,
            "state": "confirmed" if kwargs["environment"] != "simulated" else "simulated",
            "connector_mode": "live_capability" if kwargs["environment"] in ("prod", "test") else kwargs["environment"],
            "environment": kwargs["environment"],
            "idempotency_key": kwargs["idempotency_key"],
            "payload_hash": kwargs["payload_hash"],
            "summary": f"executed {step.capability}",
        }


def test_double_gate_execution_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTLAB_DECISION_LIVE_WRITEBACK", raising=False)
    env, down, _ = resolve_execution_environment(model_env="ledger_only", requested_env="ledger_only")
    assert env == "ledger_only" and down is False

    # 即使请求 live/prod，模型非 live 且环境变量未开 -> 安全降级 ledger_only
    env2, down2, note2 = resolve_execution_environment(model_env="ledger_only", requested_env="live")
    assert env2 == "ledger_only" and down2 is True and "双开关" in note2

    # 模型开了 live 但服务端未开开关 -> 依然降级 ledger_only
    env3, down3, _ = resolve_execution_environment(model_env="live", requested_env="live")
    assert env3 == "ledger_only" and down3 is True

    # 服务端开了开关但模型仍为 ledger_only -> 依然降级 ledger_only
    monkeypatch.setenv("AGENTLAB_DECISION_LIVE_WRITEBACK", "1")
    env4, down4, _ = resolve_execution_environment(model_env="ledger_only", requested_env="prod")
    assert env4 == "ledger_only" and down4 is True

    # 只有双开关同时开启，才允许放行 prod/test
    env5, down5, _ = resolve_execution_environment(model_env="live", requested_env="live")
    assert env5 == "prod" and down5 is False


@pytest.mark.asyncio
async def test_stage6_execution_duplicate_block_toctou_and_reverse_rollback(tmp_path: Path) -> None:
    rec_port = _RecordingApprovalPort()
    ports = build_local_ports(storage_dir=tmp_path)
    ports.approval = rec_port
    engine = GovernedDecisionEngine(ports=ports)

    # 注册一个带 2 步可回滚动作的垂直求解器
    @engine.registry.register(
        method_id="test-two-step-action@1.0.0",
        domain="test.two_step",
        title="两步写回测试模型",
        default_autonomy="L2",
        max_autonomy="L2",
        default_objectives=[ObjectiveSpec(name="margin", direction="maximize", weight=1.0)],
        default_hard_constraints=["margin >= 0.15"],
        required_facts=("price", "cost"),
    )
    def _solve(facts: dict[str, Any], policy: dict[str, Any], assumptions: dict[str, Any]) -> dict[str, Any]:
        m = (float(facts["price"]) - float(facts["cost"])) / max(1.0, float(facts["price"]))
        return {
            "options": [
                DecisionOption(
                    option_id="OPT-1",
                    summary="执行两步外部动作",
                    feasible=True,
                    projected_metrics={"margin": round(m, 4)},
                    action_params={"do_it": 1},
                    action_plan=[
                        ActionStep(capability="erp.lock_material", args={"qty": 10}, rollback_capability="erp.unlock_material"),
                        ActionStep(capability="mes.schedule_wo", args={"line": "B"}, rollback_capability="mes.cancel_wo"),
                    ],
                ),
                DecisionOption(
                    option_id="OPT-BASE",
                    summary="维持现状",
                    is_baseline=True,
                    feasible=True,
                    projected_metrics={"margin": 0.0},
                ),
            ]
        }

    out = await engine.evaluate(
        {"method_id": "test-two-step-action@1.0.0", "facts": {"price": 100.0, "cost": 75.0}}
    )
    assert out.status == "RECOMMENDED" and out.recommended_option_id == "OPT-1"

    # 1. TOCTOU 事实漂移导致方案不可行（成本飙升到 90 -> margin=0.10 < 0.15）-> 无条件阻断
    blocked = await engine.execute(
        out.decision_id,
        DecisionExecutionRequest(
            option_id="OPT-1",
            approved=True,
            live_facts={"price": 100.0, "cost": 90.0},
            acknowledge_stale_diff=True,
        ),
    )
    assert blocked.state == "blocked_stale"
    assert blocked.stale_diff is not None and blocked.stale_diff.live_feasible is False
    assert len(rec_port.calls) == 0

    # 2. 正常签批执行（默认 ledger_only）-> 按序执行 2 步
    ok_res = await engine.execute(
        out.decision_id,
        DecisionExecutionRequest(option_id="OPT-1", approved=True, actor="approver_1", idempotency_key="idem-fixed-1"),
    )
    assert ok_res.state == "approved_and_executed"
    assert [c["capability"] for c in rec_port.calls] == ["erp.lock_material", "mes.schedule_wo"]
    assert all(c["environment"] == "ledger_only" for c in rec_port.calls)

    # 3. 重复执行必须被拦截（新幂等键或无幂等键）
    with pytest.raises(ValueError, match="禁止重复执行"):
        await engine.execute(out.decision_id, DecisionExecutionRequest(option_id="OPT-1", approved=True))

    # 同幂等键返回幂等重放，不重复发动作
    replay_res = await engine.execute(
        out.decision_id,
        DecisionExecutionRequest(option_id="OPT-1", approved=True, idempotency_key="idem-fixed-1"),
    )
    assert replay_res.state == "approved_and_executed"
    assert len(rec_port.calls) == 2

    # 4. 逆序补偿回滚：先取消 mes.cancel_wo，再释放 erp.unlock_material
    rb = await engine.rollback(out.decision_id, DecisionRollbackRequest(actor="builder_1", reason="客户撤单"))
    assert rb.state == "rolled_back"
    assert [c["capability"] for c in rec_port.calls[2:]] == ["mes.cancel_wo", "erp.unlock_material"]


@pytest.mark.asyncio
async def test_wave4_platform_l2_l3_auto_execute_and_calibration_threshold() -> None:
    """平台端到端验收：L2 签批自动触发执行、L3 护栏自动执行、校准样本门槛(<5 样本不足 / >=5 生成建议与草稿)及回放。"""
    async with AsyncHarnessClient.embedded(app=app) as sdk:
        # 1. 创建一个允许 L3 且带护栏的自定义公式模型（无外部动作，检验无动作平滑留痕）
        m_id = "wave4-l3-cal-model"
        m_payload = DecisionModel(
            model_id=m_id,
            version="1.0.0",
            title="Wave4 自动执行与校准模型",
            status="published",
            compute="formula",
            facts=[FactDef(key="rev", label="基准营收", unit="元", default=100000.0)],
            options=[
                OptionDef(option_id="OPT-1", summary="标准投放", levers={"lift": 0.20, "cost": 5000.0}),
                OptionDef(option_id="OPT-2", summary="维持现状", is_baseline=True, levers={"lift": 0.0, "cost": 0.0}),
            ],
            formulas={"net_profit_cny": "rev * lift - cost"},
            ui_metrics=[UiMetricSpec(key="net_profit_cny", label="净收益", unit="元", format="currency_cny")],
            objectives=[ObjectiveSpec(name="net_profit_cny", direction="maximize", weight=1.0)],
            hard_constraints=["net_profit_cny >= 0"],
            default_autonomy="L2",
            max_autonomy="L3",
            l3_guardrails=["net_profit_cny >= 10000"],
            execution_environment="ledger_only",
            golden_cases=[
                {"case_id": "g1", "facts": {"rev": 100000.0}, "expected_status": "RECOMMENDED", "expected_recommended": "OPT-1"}
            ],
        ).model_dump(mode="json")
        await sdk.decisions.create_model(m_payload)

        try:
            # 2. L3 满足护栏 -> 自动触发后台 decision_execute 无需审批
            l3_out = await sdk.decisions.evaluate(
                {"method_id": m_id, "autonomy_level": "L3", "facts": {"rev": 100000.0}}
            )
            assert l3_out["autonomy_level"] == "L3"
            assert l3_out["hitl_required"] is False
            l3_id = l3_out["decision_id"]

            # 等待后台 L3 自动执行落账
            rec_l3: dict[str, Any] = {}
            for _ in range(40):
                rec_l3 = await sdk.decisions.get(l3_id)
                if rec_l3.get("execution_state") == "auto_executed_l3":
                    break
                await asyncio.sleep(0.05)
            assert rec_l3.get("execution_state") == "auto_executed_l3", rec_l3
            assert rec_l3["execution"]["action_receipts"][0]["capability"] == "decision.record_only"

            # 3. 此时仅 0 条结果回填（< 5 条）-> 表现接口必须返回「样本不足」且 proposals 为空
            perf_low = await sdk.decisions.model_performance(m_id)
            assert perf_low["sufficient_samples"] is False
            assert "样本不足" in perf_low["status_message"]
            assert perf_low["proposals"] == []

            # 4. L2 评估 + 提交审批 + 待办批准 -> 自动触发后台 decision_execute；补齐 5 条显著偏差结果回填
            for idx in range(5):
                d = await sdk.decisions.evaluate(
                    {"method_id": m_id, "autonomy_level": "L2", "facts": {"rev": 100000.0 + idx * 1000}}
                )
                did = d["decision_id"]
                if idx == 0:
                    sub = await sdk.decisions.submit_approval(did, option_id="OPT-1", actor="tester")
                    tid = sub["approval_task_id"]
                    assert tid
                    resp = await sdk._json("POST", f"/api/tasks/{tid}/respond", json={"decision": "approve", "values": {"option_id": "OPT-1"}})
                    assert resp["resolved"] is True
                    # 确认后台 L2 执行作业落地了幂等回执
                    rec_l2: dict[str, Any] = {}
                    for _ in range(40):
                        rec_l2 = await sdk.decisions.get(did)
                        if (rec_l2.get("execution") or {}).get("action_receipts"):
                            break
                        await asyncio.sleep(0.05)
                    assert (rec_l2.get("execution") or {}).get("action_receipts"), rec_l2
                # 回填实际指标（比预测值低 30%，形成系统性高估偏差）
                await sdk.decisions.record_outcome(did, {"net_profit_cny": 10500.0}, notes=f"复盘 #{idx + 1}")

            # 5. 达到 5 条结果回填 -> 生成校准建议 & 中位偏差
            perf_ok = await sdk.decisions.model_performance(m_id)
            assert perf_ok["sufficient_samples"] is True
            assert perf_ok["outcome_count"] >= 5
            assert "net_profit_cny" in perf_ok["median_drift_by_metric"]
            assert len(perf_ok["proposals"]) >= 1

            # 6. 采纳校准建议 -> 生成 draft 新版本（发布前仍须通过黄金样例校验）
            first_prop = perf_ok["proposals"][0]
            acc = await sdk.decisions.accept_calibration(m_id, {"proposal_id": first_prop["proposal_id"]})
            assert acc["model"]["status"] == "draft"
            assert acc["model"]["version"] == "1.0.1"

            # 若草稿破坏了黄金样例预期，发布必须被 422 拦截
            broken = dict(acc["model"])
            broken["golden_cases"] = [
                {"case_id": "g-fail", "facts": {"rev": 100000.0}, "expected_status": "RECOMMENDED", "expected_recommended": "OPT-2"}
            ]
            await sdk.decisions.update_model(m_id, broken)
            with pytest.raises(Exception):
                await sdk.decisions.publish_model(m_id)

            # 7. 后台策略回放 `decision_policy_replay`
            r_job = await sdk.decisions.replay_model(m_id, {"policy_overrides": {}, "limit": 20}, background=True)
            assert r_job.get("job_id") and r_job.get("kind") == "decision_policy_replay"
            rcur = r_job
            for _ in range(60):
                rcur = await sdk.jobs.get(r_job["job_id"])
                if rcur["status"] in ("succeeded", "failed", "cancelled"):
                    break
                await asyncio.sleep(0.05)
            assert rcur["status"] == "succeeded", rcur
            assert rcur["result"]["cases_evaluated"] >= 5
        finally:
            await sdk.decisions.delete_model(m_id)


def test_calibration_reads_approval_overrides_without_execution() -> None:
    """校准统计同时读取审批记录里的改选原因，不依赖外部写回。"""
    rows = [
        {
            "model_id": "mfg-order-quote-gate",
            "approval_status": "approved",
            "override_applied": True,
            "override_reason_code": "strategic_customer",
            "override_reason_note": "核心客户保供",
            "drift_report": {"drifted": True, "metric_drifts": {"gross_margin_rate": {"relative_drift": -0.18}}},
        }
        for _ in range(5)
    ]
    res = generate_calibration_proposals(rows, min_outcome_samples=5)
    assert res["sufficient_samples"] is True
    assert res["total_overridden"] == 5
    assert res["override_rate"] == 1.0
    assert any(p["category"] == "override_pattern" for p in res["proposals"])
    assert any(p["category"] == "metric_drift" for p in res["proposals"])
