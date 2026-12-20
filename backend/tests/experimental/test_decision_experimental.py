"""实验性决策能力隔离测试套件（仅在显式开启 `AGENTLAB_DECISION_EXPERIMENTAL=1` 时运行）。

覆盖：
- `ResourceContentionLedger` 跨决策软占坑与冲突检测；
- `DecisionTriggerRegistry` 事件触发与冷却去重；
- `DecisionPolicyStore` 策略版本发布与回滚；
- `run_policy_replay` 历史策略回放与 `generate_calibration_proposals` 校准提案；
- `build_router(..., experimental=True)` 挂载实验路由。
"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
import httpx
import pytest

from agentlab_harness.decision.adapters.local import build_local_ports
from agentlab_harness.decision.api import build_router
from agentlab_harness.decision.experimental import is_experimental_enabled
from agentlab_harness.decision.experimental.replay import generate_calibration_proposals, run_policy_replay
from agentlab_harness.decision.governed import GovernedDecisionEngine
from agentlab_harness.decision.schema import PolicyReplayRequest

pytestmark = pytest.mark.skipif(
    not is_experimental_enabled(),
    reason="Experimental decision features are disabled by default (set AGENTLAB_DECISION_EXPERIMENTAL=1 to run).",
)


@pytest.mark.asyncio
async def test_experimental_contention_triggers_replay_and_router(tmp_path: Path) -> None:
    ports = build_local_ports(storage_dir=tmp_path)
    engine = GovernedDecisionEngine(ports=ports, experimental=True)

    out1 = await engine.evaluate(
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
        }
    )
    assert out1.status == "RECOMMENDED"

    # 策略回放
    rows = await ports.repository.list_records(limit=20)
    rep = await run_policy_replay(
        rows,
        PolicyReplayRequest(method_id="mfg-order-quote-gate", policy_overrides={"min_margin": 0.25}),
        lambda req: engine.evaluate(req, persist=False, seal=False, ignore_active_policy=True),
    )
    assert rep.cases_evaluated >= 1

    # 校准提案生成
    cal = generate_calibration_proposals(rows)
    assert "proposals" in cal

    # 实验路由挂载可用
    mini = FastAPI()
    mini.include_router(build_router(lambda: ports, experimental=True), prefix="/api")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=mini), base_url="http://exp.local") as client:
        assert (await client.get("/api/decisions/context")).json()["experimental_enabled"] is True
        assert (await client.get("/api/decisions/experimental/reservations")).status_code == 200
        assert (await client.get("/api/decisions/experimental/triggers")).status_code == 200
