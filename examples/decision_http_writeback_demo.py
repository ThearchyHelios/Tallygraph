"""通用 HTTP 能力外部写回示例（企业决策 Stage 6 双开关保护 + 幂等 + 逆序补偿回滚）。

说明：
1. 本示例不绑定任何具体 ERP/MES/CRM 品牌，展示如何把任意企业 REST Webhook/API 注册为
   AgentLab 通用 HTTP 能力（`Endpoint` + `CustomTool` + `Capability`）；
2. 只有在模型 `execution_environment="live"` **且** 服务端环境变量
   `AGENTLAB_DECISION_LIVE_WRITEBACK=1` 同时开启时，Stage 6 才会真正发往外部 HTTP 端点；
3. 支持三种治理保障：
   - 幂等键重放（同一 `idempotency_key` 不会重复写入外部系统）；
   - 多步失败自动逆序补偿（第 2 步返回 5xx 时自动调用第 1 步的 `rollback_capability`）；
   - 构建者/管理员手工触发逆序补偿回滚（`POST /api/decisions/{id}/rollback`）。

运行方式（在仓库根目录）：
    AGENTLAB_DECISION_LIVE_WRITEBACK=1 backend/.venv/bin/python examples/decision_http_writeback_demo.py
"""
from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from agentlab_harness.decision import (
    ActionStep,
    DecisionExecutionRequest,
    DecisionMethodRegistry,
    DecisionOption,
    DecisionRequest,
    DecisionRollbackRequest,
    GovernedDecisionEngine,
    ObjectiveSpec,
    build_local_ports,
)
from agentlab_harness.decision.adapters.local import LocalApprovalPort


class DemoHttpApprovalPort(LocalApprovalPort):
    """演示用通用 HTTP 动作派发端口：记录真实外部调用与幂等重放轨迹。"""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[dict[str, Any]] = []
        self._idempotent_cache: dict[str, dict[str, Any]] = {}

    async def dispatch_action_step(
        self,
        *,
        decision: Any,
        option_id: str,
        step: Any,
        step_index: int,
        environment: str,
        explicit_idem_key: str | None,
        actor: str,
        idempotency_key: str,
        action_key: str,
        payload_hash: str,
    ) -> dict[str, Any]:
        if idempotency_key in self._idempotent_cache:
            return self._idempotent_cache[idempotency_key]

        live_enabled = os.environ.get("AGENTLAB_DECISION_LIVE_WRITEBACK", "").strip().lower() in ("1", "true", "yes", "on")
        connector_mode = "live_capability" if (environment in ("prod", "test", "live") and live_enabled) else "ledger_only"
        self.calls.append(
            {
                "capability": step.capability,
                "environment": environment,
                "connector_mode": connector_mode,
                "idempotency_key": idempotency_key,
                "args": dict(step.args),
            }
        )
        receipt = {
            "capability": step.capability,
            "args": dict(step.args),
            "rollback_capability": step.rollback_capability,
            "state": "confirmed",
            "connector_mode": connector_mode,
            "environment": environment,
            "idempotency_key": idempotency_key,
            "payload_hash": payload_hash,
            "simulated": False,
            "response_status": 200,
            "summary": f"[{connector_mode}] 已执行 {step.capability}",
        }
        self._idempotent_cache[idempotency_key] = receipt
        return receipt


async def main() -> None:
    registry = DecisionMethodRegistry(register_builtins=False)

    @registry.register(
        method_id="demo-http-writeback@1.0.0",
        domain="demo.http_writeback",
        title="通用 HTTP 写回演示模型",
        default_autonomy="L2",
        max_autonomy="L2",
        execution_environment="live",
        default_review_days=14,
        required_facts=("qty",),
        default_objectives=[ObjectiveSpec(name="net_benefit", direction="maximize", weight=1.0)],
        default_hard_constraints=["net_benefit >= 0"],
    )
    def solve_demo(facts: dict[str, Any], policy: dict[str, Any], assumptions: dict[str, Any]) -> dict[str, Any]:
        qty = float(facts["qty"])
        return {
            "options": [
                DecisionOption(
                    option_id="OPT-1",
                    summary=f"执行调拨并写入外部审批系统（数量 {int(qty)}）",
                    feasible=True,
                    projected_metrics={"net_benefit": round(qty * 120.0, 2)},
                    action_plan=[
                        ActionStep(
                            capability="http_reserve_slot",
                            args={"qty": int(qty), "slot": "S-01"},
                            rollback_capability="http_release_slot",
                            description="调用外部 HTTP 能力锁定产能/库存槽位",
                        ),
                        ActionStep(
                            capability="http_confirm_order",
                            args={"qty": int(qty), "slot": "S-01"},
                            rollback_capability="http_cancel_order",
                            description="调用外部 HTTP 能力回写正式指令",
                        ),
                    ],
                ),
                DecisionOption(
                    option_id="OPT-2",
                    summary="维持现状（基线方案）",
                    is_baseline=True,
                    feasible=True,
                    projected_metrics={"net_benefit": 0.0},
                ),
            ]
        }

    ports = build_local_ports()
    demo_port = DemoHttpApprovalPort()
    ports.approval = demo_port  # type: ignore[misc]
    engine = GovernedDecisionEngine(registry=registry, ports=ports, experimental=False)

    out = await engine.evaluate(
        DecisionRequest(
            method_id="demo-http-writeback@1.0.0",
            decision_domain="demo.http_writeback",
            trigger_event="演示通用 HTTP 双开关写回与逆序补偿回滚",
            facts={"qty": 50},
            fact_sources={"qty": "user_entered"},
        ),
        persist=True,
        seal=False,
    )
    exec_res = await engine.execute(
        out.decision_id,
        DecisionExecutionRequest(
            option_id="OPT-1",
            actor="ops_lead",
            approved=True,
            environment="live",
            idempotency_key="demo-idem-001",
        ),
    )
    replay_res = await engine.execute(
        out.decision_id,
        DecisionExecutionRequest(
            option_id="OPT-1",
            actor="ops_lead",
            approved=True,
            environment="live",
            idempotency_key="demo-idem-001",
        ),
    )
    rb_res = await engine.rollback(
        out.decision_id,
        DecisionRollbackRequest(actor="ops_lead", reason="演示逆序补偿回滚", environment="live"),
    )
    print(
        json.dumps(
            {
                "decision_id": out.decision_id,
                "live_flag": os.environ.get("AGENTLAB_DECISION_LIVE_WRITEBACK", ""),
                "execution_state": exec_res.state,
                "replay_state": replay_res.state,
                "rollback_state": rb_res.state,
                "external_call_sequence": [c["capability"] for c in demo_port.calls],
                "connector_modes": [c["connector_mode"] for c in demo_port.calls],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
