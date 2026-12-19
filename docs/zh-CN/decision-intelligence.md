[English](../en/decision-intelligence.md) | 简体中文

# 企业决策智能（Decision Intelligence）扩展架构与实施规范

> 本文档为 AgentLab Full Harness 面向主产品「企业决策智能（`enterprise-decision-intelligence-spec v1.0.0`）」的**演进架构与开发基准规范**（采用 **方案 A：无头决策治理内核 + 主产品垂直求解器与业务角色 UI**）。后续新增决策模块、垂直求解器或前端决策视图时，应以本文档的边界切割、数据结构契约、状态机门禁与验收标准为唯一依据。

---

## 一、 架构边界与职责切分（主产品 vs. AgentLab Harness）

核心定位：**AgentLab Full Harness 作为「L1/L2 决策协同与治理内核（Decision Harness）」，主产品专注沉淀「垂直行业求解器资产（Method-as-Code）」与「面向业务角色的决策 UI」**。

```text
┌─────────────────────────────────────────────────────────────────────────┐
│                    主产品（企业决策智能垂直应用）                         │
│                                                                         │
│  [面向业务角色的决策 UI（1 套契约原语组件 + 3 种交互形态 + 行业插槽）]  │
│   ├─ 推演沙盘形态（workbench）：事件队列 · 权衡矩阵 · 假设滑块 · 插槽图 │
│   ├─ 审批签字形态（approval）：一屏损益对比 · 点击溯源 · 写回预览 · 签批│
│   └─ 审计复盘形态（audit）：Decision Drift 看板 · Policy 历史回放对比   │
│                                                                         │
│  [垂直行业求解器资产库（Method-as-Code，纯函数前向模型 / 独立微服务）]   │
│   ├─ Tier 1：确定性核算与规则门禁（如急单报价、呆滞料处置、账期健康度）    │
│   ├─ Tier 2：参数扫掠、敏感性矩阵与蒙特卡洛风险区间（P10/P50/P90）         │
│   ├─ Tier 3：中等规模 LP / MILP 运筹求解（SciPy HiGHS / OR-Tools）        │
│   └─ Tier 4：重度组合排程与外部 APS 异步微服务（CP-SAT / 专用求解器）      │
└───────────────────────────────┬─────────────────────────────────────────┘
                                │ @harness.decision_method / REST+SSE / MCP / A2A / Webhook
┌───────────────────────────────▼─────────────────────────────────────────┐
│             AgentLab Decision Harness（通用无头治理内核）                │
│                                                                         │
│  • 事实与语义对齐：只读数据源网关 · SemanticMetric · CanonicalEntity      │
│  • 7 阶段 Gate 状态机：意图分流 · 数据新鲜度 · 准入校验 · 6 项 Pre-Flight │
│  • 有界模拟层（simulation.py）：LHS 采样 · 固定种子 MC · 临界边际 · 帕累托│
│  • 防幻觉编译与封存：零裸数字引用 · 双盲/反方核查 · SHA-256 proof/bundle  │
│  • 分级授权与安全写回：L1-L4 护栏 · Task 多签审批 · ActionRecord 幂等写回 │
│  • 闭环日志底座：DecisionLog 持久化 · Scheduler 事后回采 · Drift 事件推送 │
└─────────────────────────────────────────────────────────────────────────┘
```

### 1.1 五大能力支柱与当前代码基座映射

| 决策智能五大支柱 | 当前仓库可直接复用的核心代码资产 | 扩展补齐方向（P0–P2） |
| :--- | :--- | :--- |
| **1. 业务语义与本体层**<br/>*(Operational Ontology)* | [`CanonicalEntity`](../../backend/app/db/models_ontology.py)（对象、跨源表列绑定、编码映射、跨源关系拓扑与离散事件流）、[`SemanticMetric`](../../backend/app/data/semantic_metrics.py) + AST 口径等价证明、[`Capability`](../../backend/app/api/capabilities.py)（外部读写能力治理） | 为 `CanonicalEntity` 扩展 `action_bindings`（对象可执行动作）与 `constraint_rules`（红线规则与数据时效 TTL），沿用 `proposed → confirmed` 人工审阅流 |
| **2. 显式决策模型与方法层**<br/>*(Explicit Decision Logic)* | [`analysis/contract.py`](../../backend/app/analysis/contract.py)（11 个版本化纯函数算子、`status: refused` 与复算机制）、[`whatif.py`](../../backend/app/api/whatif.py)（级联 What-If 推演与 Goal Seek）、[`attribution`](../../packages/harness/src/agentlab_harness/attribution/__init__.py)（L0–L3 对照组归因） | 新增 `DecisionMethodRegistry`（方法边界准入 Gate 3）、有界模拟编排层 `simulation.py`（LHS/固定种子蒙特卡洛/Goal-Seek 安全边际/帕累托剪枝）、主产品侧四阶求解器资产包与 MILP 工具 |
| **3. 协同推理与编排层**<br/>*(Agentic Reasoning)* | [`agent`](../../packages/harness/src/agentlab_harness/agent/__init__.py)（`governed` 零裸数字编译、双盲复算 `@blind-recompute`、反方审稿 `@adversary`）、[Full Harness 开放协议网关](./harness.md)（REST/SSE、OpenAI、MCP、A2A） | 新增 `decision` 模式与 7 阶段 Gate 状态机、`DecisionRequest` / `DecisionOutput` 强契约、6 项 Pre-Flight 静态门禁与因果推导分级标签 |
| **4. 治理、审计与分级授权层**<br/>*(Governance & HITL)* | [`ActionRecord`](../../backend/app/process/actions.py)（`pending → sent → confirmed/unknown`、强制幂等键、`payload_hash`、`simulated` 演练与 `lookup` 核实）、[`Task`](../../backend/app/db/models_process.py)（多签 `any/all/quorum`、岗位分配与超时升级）、[`snapshot`](../../packages/harness/src/agentlab_harness/snapshot/__init__.py)（SHA-256 封存与离线 `bundle.html`） | 建立 Harness 到 `ActionRecord`/`Task` 的 L1–L4 自动化分级桥接、执行前二次事实重验（防 TOCTOU）、以及 `RECOMMENDED / NEEDS_INPUT / REFUSED` 三态对齐 |
| **5. 反馈与闭环学习层**<br/>*(Closed-Loop Feedback)* | `backend/app/scheduler/`（定时调度）、`backend/app/eval/`（评测对比）、[`webhooks`](../../packages/harness/src/agentlab_harness/webhooks/__init__.py)（事件出站）、口径 `recall` | 新增 `DecisionLog` 表、T+N 事后真实指标自动回采、Decision Drift 偏差计算与假设/策略阈值校准提案 |

### 1.2 明确的非目标与架构红线（Hard Boundaries）

1. **严禁将 L4 毫秒–分钟级高频自主闭环塞入本架构热路径**：实时动态定价、AGV 路径调度、工业实时工艺控制必须由独立低延迟实时引擎（Rust / Go / C++ / Flink / PLC）执行；本架构只承接 **L1 决策支持、L2 决策增强、L3 低频规则护栏与异常升级**，以及对 L4 的**离线复盘与参数校准**。
2. **严禁把重型垂直运筹算法硬编码进 AgentLab 单体**：垂直行业算法（APS 排程、BOM 多级齐套、行业定价模型）必须沉淀在主产品侧，以插件或独立微服务接入 Harness。
3. **严禁跳过执行前二次状态核验（防 TOCTOU 资源竞态）**：L2 审批往往耗时数十分钟至数小时，审批通过后、调用 `ActionRecord` 写回 ERP/MES/WMS 之前，必须重新拉取核心库存/产能状态并重验硬约束；状态漂移超阈值时自动中止写回并退回重新确认。
4. **严禁混同确定性计算值与主观行为假设**：财务/产能恒等式结果（`deterministic_formula`）、对照组统计富集（`controlled_enrichment`）与外部/人工行为弹性假设（`explicit_assumption`，如“提价 15 元预计丢单 20%”）必须在数据结构和界面中严格隔离。
5. **严禁绕过 `ActionRecord` 对外部系统执行不可逆写操作**：所有写回动作必须经由幂等键、`payload_hash`、`simulated / test / prod` 环境隔离与结果 `unknown` 核实机制落账。

---

## 二、 `packages/harness/decision/` 目标模块规范（P0–P2）

在 [`packages/harness/src/agentlab_harness/`](../../packages/harness/src/agentlab_harness/__init__.py) 下规划第 13 个正交模块 `decision/`，与现有 12 个模块解耦并复用其总线、诊断、工具、会话与封存能力。

### 2.1 模块目录结构与顶层 Python API

```text
packages/harness/src/agentlab_harness/decision/
├── __init__.py       # 公开契约导出、单例 decision_engine 与 ContextVar 隔离绑定
├── schema.py         # Pydantic 强类型输入输出契约、枚举、改选归因与因果分级标签
├── methods.py        # DecisionMethodRegistry、@harness.decision_method 与内置参考求解器
├── constraints.py    # 安全 AST 硬约束求值器、多目标加权/Pareto 排序与强制 Baseline 校验
├── simulation.py     # 有界模拟层：Grid/LHS、固定种子蒙特卡洛、Goal-Seek 边际与最小修复建议
├── contention.py     # 跨决策稀缺资源软预占与冲突检测台账（ResourceContentionLedger）
├── engine.py         # 7 阶段 Gate 执行状态机（Stage 1–5）、6 项 Pre-Flight 门禁与 SHA-256 封存
├── execution.py      # Stage 6：L1–L4 授权、TTL/TOCTOU 差量重验、Shadow 模式与 ActionRecord 桥接
├── log.py            # Stage 7：DecisionLog 持久化、改选归因聚类、偏差校准提案与历史 Policy Replay
└── triggers.py       # 事件驱动主动决策触发器（KPI/事件条件评估、冷却去重与主动推卡）
```

顶层 `Harness` 门面（[`runtime/__init__.py`](../../packages/harness/src/agentlab_harness/runtime/__init__.py)）新增扩展原语：

```python
@harness.decision_method(
    method_id="mfg-order-quote-gate@1.0.0",
    domain="manufacturing.order_acceptance",
    default_autonomy="L2",
    freshness_ttl_seconds=900,
)
def solve_rush_order(facts: dict, policy: dict, assumptions: dict) -> dict:
    ...

decision = await harness.decide(request_payload)                                                # Stage 1–5 -> DecisionOutput + SHA-256 封存
sim_out = await harness.simulate_decision(decision["decision_id"], assumptions_override={...})  # 有界重演 / 压力测试（固定种子、不写状态）
exec_out = await harness.execute_decision(decision["decision_id"], option_id="OPT-2", actor="sales_vp")  # Stage 6（支持 shadow / TTL / TOCTOU 差量核验）
drift = await harness.record_decision_outcome(decision["decision_id"], actual_metrics={"gross_margin_rate": 0.179})  # Stage 7
replay = await harness.replay_decision_policy("mfg-order-quote-gate@1.0.0", policy_overrides={"min_margin": 0.18})   # 历史策略回放
```

### 2.2 跨 Agent 标准 JSON 契约（`DecisionRequest` / `DecisionOutput`）

#### 标准输入契约（`DecisionRequest`）

```json
{
  "request_id": "dec-req-20261218-001",
  "decision_domain": "manufacturing.order_acceptance",
  "autonomy_level": "L2",
  "trigger_event": "客户请求在7天内紧急加单500套A型组件，目标单价420元",
  "objectives": [
    { "name": "gross_margin_rate", "direction": "maximize", "weight": 0.6 },
    { "name": "on_time_delivery_rate", "direction": "maximize", "weight": 0.4 }
  ],
  "hard_constraints": [
    "gross_margin_rate >= 0.15",
    "existing_vip_orders_delay_days == 0"
  ],
  "context_refs": [
    "erp://orders/active",
    "mes://line_b/capacity_next_14d",
    "wms://inventory/bom_a"
  ],
  "policy_overrides": {},
  "assumptions_override": {},
  "as_of_timestamp": "2026-12-18T08:00:00Z"
}
```

#### 标准输出契约（`DecisionOutput`）

```json
{
  "decision_id": "dec_9f2a1c4b8e7d",
  "request_id": "dec-req-20261218-001",
  "session_id": "hs_...",
  "run_id": "run_...",
  "manifest_hash": "sha256:...",
  "status": "RECOMMENDED",
  "autonomy_level": "L2",
  "method_used": {
    "method_id": "mfg-order-quote-gate@1.2.0",
    "execution_engine": "deterministic_python_solver",
    "policy_version": "pol_2026_q4"
  },
  "recommended_option_id": "OPT-2",
  "baseline_option_id": "OPT-3",
  "options": [
    {
      "option_id": "OPT-1",
      "is_baseline": false,
      "summary": "按客户目标价420元全量接单，7天内交付",
      "feasible": false,
      "constraint_violations": ["加班费与加急空运导致毛利率降至11.2%，低于15%硬红线"],
      "projected_metrics": { "gross_margin_rate": 0.112, "net_profit_cny": 23520, "vip_delay_days": 0 },
      "metric_deltas_vs_baseline": { "net_profit_cny": 23520 },
      "trade_offs": [],
      "action_plan": []
    },
    {
      "option_id": "OPT-2",
      "is_baseline": false,
      "summary": "分批交付：7天先交300套，第12天交余下200套，单价435元",
      "feasible": true,
      "constraint_violations": [],
      "projected_metrics": { "gross_margin_rate": 0.184, "net_profit_cny": 40020, "vip_delay_days": 0 },
      "metric_deltas_vs_baseline": { "net_profit_cny": 40020 },
      "trade_offs": ["需与客户协商分批交付及小幅提价，存在约20%丢单风险（显式假设）"],
      "action_plan": [{ "capability": "erp.reserve_material", "args": { "sku": "M-104", "qty": 300 } }]
    },
    {
      "option_id": "OPT-3",
      "is_baseline": true,
      "summary": "拒绝本次急单，维持既有排产计划（基线方案）",
      "feasible": true,
      "constraint_violations": [],
      "projected_metrics": { "gross_margin_rate": 0.0, "net_profit_cny": 0, "vip_delay_days": 0 },
      "metric_deltas_vs_baseline": { "net_profit_cny": 0 },
      "trade_offs": ["零排产扰动风险，但错失当期增量营收217,500元"],
      "action_plan": []
    }
  ],
  "assumptions": [
    { "key": "weekend_overtime_factor", "label": "周末加班人工系数", "value": 2.0, "editable": true, "range": [1.5, 3.0] },
    { "key": "price_hike_loss_prob", "label": "提价分批丢单概率", "value": 0.2, "editable": true, "range": [0.05, 0.5] }
  ],
  "sensitivity_matrix": { "x_param": "material_cost_pct", "y_param": "overtime_factor", "cells": [] },
  "simulation_summary": {
    "engine": "lhs_plus_monte_carlo",
    "seed": 419820731,
    "evaluations": 500,
    "feasible_count": 142,
    "pareto_count": 3,
    "breach_probability_by_option": { "OPT-2": 0.06, "OPT-3": 0.0 },
    "safety_margins": [{ "option_id": "OPT-2", "variable": "material_cost_pct", "max_drift_before_breach": "+6.4%" }],
    "minimal_fixes": [{ "option_id": "OPT-1", "variable": "target_unit_price", "current_value": 420.0, "required_value": 438.5, "summary": "单价提高至 >= 438.5 元即可恢复毛利率 >= 15% 红线" }]
  },
  "contention_warnings": [],
  "valid_until": "2026-12-18T12:00:00Z",
  "fact_fingerprint": "sha256:...",
  "shadow_mode": false,
  "evidence_refs": [
    {
      "claim": "当前B产线未来7天剩余可用工时为42小时",
      "artifact_alias": "Q1",
      "artifact_sha256": "...",
      "source": "mes://line_b/capacity_next_14d",
      "snapshot_time": "2026-12-18T07:55:00Z",
      "formula_or_query": "SUM(available_hours) - SUM(locked_wo_hours)",
      "causal_grade": "deterministic_formula"
    }
  ],
  "missing_inputs": [],
  "refusal_reason": null,
  "hitl_required": true,
  "required_approver_role": "销售总监与生产计划经理联合审批",
  "rollback_or_followup": "若客户接受OPT-2，需在ERP锁定物料M-104并在T+14d追踪实际工时与毛利偏差"
}
```

**关键语义枚举**：
- `status`：`RECOMMENDED`（数据齐全、方法适用且至少存在 1 个满足全部硬约束的可行方案）｜`NEEDS_INPUT`（关键事实或约束缺失，必须在 `missing_inputs` 中列出字段、缺口原因与获取方式）｜`REFUSED`（越出方法边界、违反合规红线或无任何满足硬约束的可行解）。
- `causal_grade`：`deterministic_formula`（会计/物理恒等式）｜`controlled_enrichment`（经对照组检验的 L3 归因富集）｜`statistical_correlation`（统计相关性，禁止包装为因果承诺）｜`explicit_assumption`（人工/外模假设参数）。

### 2.3 7 阶段执行状态机与 Pre-Flight 6 项硬门禁

| 阶段 | 执行动作 | 准入闸门（Gate）与不通过处置 | 复用的 AgentLab 原语 |
| :--- | :--- | :--- | :--- |
| **Stage 1：触发与界定** | 识别触发事件、决策域、目标（G）、硬约束（C）、自动化等级（L1–L4）与时间窗 | **Gate 1**：普通查数/汇总路由回现有 `governed` 问数链路；核心目标缺失则追问或返 `NEEDS_INPUT` | `agent` 路由 + `DecisionRequest` 校验 |
| **Stage 2：数据与口径对齐** | 拉取关联实体最新状态，核验字段口径、单位、货币、时间截点与缺失率 | **Gate 2**：关键输入缺失或超过 `freshness_ttl` → 禁止编造默认值，记录 `missing_inputs` 并返 `NEEDS_INPUT` | `CanonicalEntity`、`SemanticMetric`、目录 7 类 SQL LSP |
| **Stage 3：方法匹配与准入** | 按 `decision_domain` 从 `DecisionMethodRegistry` 匹配版本化方法并执行 `eligibility_check()` | **Gate 3**：超出方法适用边界或违背前置假设 → 直接返 `REFUSED` 并写明拒答依据 | `DecisionMethodRegistry`（参照 `analysis/contract.py`） |
| **Stage 4：推演与方案生成** | 调用确定性求解器生成 `>=2` 方案（含强制基线）、敏感性矩阵，逐一校验硬约束并排序 | **Gate 4**：100% 确定性计算落盘工件 `D1..Dn`；违背硬约束的方案标记 `feasible=false` 且禁止推荐 | 垂直 Solver + `whatif.py` + `constraints.py` |
| **Stage 5：风险与拒答闸门** | 运行 **6 项 Pre-Flight 认知 LSP 门禁**，绑定证据引用，判定最终状态并封存 | **Gate 5**：全部 6 项自检通过后执行 `persist_and_seal_harness_run()`，产出 `manifest_hash` / `proof.json` / `bundle.html` | `diagnostics/` + `@blind-recompute` + `snapshot/` |
| **Stage 6：分级审批与写回** | `L1` 仅展示；`L2` 签发多签 `Task`；`L3` 护栏内直执/超界升 `L2`；执行前执行 **TOCTOU 二次状态重验** | **Gate 6**：权限、幂等键、`payload_hash` 与二次硬约束重验全部通过后才经 `ActionRecord` 写回 | `Task`、`TaskAssignment`、`ActionRecord` |
| **Stage 7：结果追踪与校准** | 写入 `DecisionLog`，由定时任务在 T+N 观察窗回查 `actual_metrics` 并计算 Decision Drift | **Gate 7**：决策日志与偏差记录完整入库，超阈值推送 `decision.drifted` 并生成待审校准提案 | `DecisionLog` + `scheduler/` + `webhooks/` |

**Stage 5 固化的 6 项 Pre-Flight 静态门禁（由 `diagnostics/` 强制执行）**：
1. 明确区分硬约束与软目标，且 `recommended_option_id` 对应方案 `feasible == true`、零违约；
2. 所有量化指标均绑定确定性工件引用（`Q/A/D/S`），无模型心算裸数字；
3. `options` 至少包含 2 个方案且强制包含 1 个 `is_baseline == true` 基线方案，并列出 `trade_offs`；
4. 显式列出全部前置 `assumptions`、数据截点 `as_of_timestamp` 与 `causal_grade`；
5. 存在关键输入缺失或方法越界时已如实输出 `NEEDS_INPUT` 或 `REFUSED`；
6. 已按自动化等级（`L1`–`L4`）标明 `hitl_required`、`required_approver_role` 与回滚/跟进预案。

### 2.4 外部开放协议扩展面（REST / OpenAI / MCP / A2A / Access Keys）

- **REST + SSE 端点（挂载于 `/api/harness/*`）**：
  - `GET /api/harness/decision-methods`（`harness.read`）：列出已注册垂直决策方法、版本、适用域与声明式 `ui_schema`；
  - `POST /api/harness/decisions`（`harness.run`）：提交 `DecisionRequest`（支持 `stream=true` 推送 `decision.stage.entered` / `decision.solver.completed` / `decision.evaluated` 事件，支持 `shadow=true` 影子模式），返回封存后的 `DecisionOutput`；
  - `GET /api/harness/decisions/{decision_id}`（`harness.read`）：读取单次决策完整输出与当前执行/预约状态；
  - `POST /api/harness/decisions/{decision_id}/simulate`（`harness.run`）：基于已封存事实快照调整 `assumptions_override` / `policy_overrides` 或运行固定种子蒙特卡洛压力测试；
  - `POST /api/harness/decisions/{decision_id}/execute`（`harness.run`）：按 L1–L4 发起审批或护栏内写回，支持 `override_reason_code` 改选归因、TTL/TOCTOU 差量核验与 `shadow=true` 演练；
  - `POST /api/harness/decisions/replay`（`harness.run`）：基于历史封存 `DecisionLog` 快照一键执行 Policy Replay 并输出收益/拦截差异报告；
  - `GET /api/harness/decision-logs` / `POST /api/harness/decision-logs/{decision_id}/outcome` / `GET /api/harness/decision-logs/calibration`（`harness.read` / `harness.run`）：查询决策日志、回写事后实测值、读取 Decision Drift 与改选归因校准提案；
  - `GET /api/harness/decision-reservations`（`harness.read`）：查看当前活跃的跨决策稀缺资源软预占台账；
  - `GET /api/harness/decision-triggers` / `POST /api/harness/decision-triggers` / `DELETE /api/harness/decision-triggers/{trigger_id}` / `POST /api/harness/decision-triggers/fire`（`harness.read` / `harness.run`）：管理与触发事件驱动主动决策订阅。
- **开放协议**：
  - OpenAI 兼容网关新增虚拟模型 `agentlab-harness-decision`；
  - MCP 新增 `harness_list_decision_methods`、`harness_evaluate_decision`、`harness_simulate_decision`、`harness_execute_decision`、`harness_replay_decision_policy`；
  - A2A 新增技能 `harness:decision`；
  - Outbound Webhook 新增事件 `decision.evaluated`、`decision.triggered`、`decision.approval_requested`、`decision.contention_detected`、`decision.executed`、`decision.drifted`。

### 2.5 有界模拟层设计规范（`simulation.py`，Bounded Simulation Layer）

企业决策中**不存在且不应追求「暴力穷举所有可能性」**：一方面多维动作与环境扰动会迅速触发组合爆炸，另一方面缺少显式物理/财务模型支撑的推演极易退化为 LLM 幻觉，且多目标企业决策的合理输出本质上是**帕累托前沿（Pareto Frontier）上的有限折中解**，而非单一“完美解”。

在 Stage 4 引入**行业无关的通用有界模拟层（`packages/harness/src/agentlab_harness/decision/simulation.py`）**，复用于所有垂直求解器（主产品只需提供单次确定性前向模型 `evaluate(action, env) -> metrics` 或复用既有 [`whatif.py`](../../backend/app/api/whatif.py) 口径卡 DAG，无需重复造轮子）：

| 模拟引擎模式 | 适用问题形态 | 避免组合爆炸的机制 | 标准产出 |
| :--- | :--- | :--- | :--- |
| **1. 决策空间采样（Grid / LHS / Sobol）** | 2–6 个可控决策变量（报价、拆单比例、加班班次等） | 低维网格，中高维采用拉丁超立方（LHS）采样 200–2,000 个代表点，禁止全量笛卡尔积 | 可行域轮廓、帕累托最优 Top 3 方案 |
| **2. 不确定性压力测试（Fixed-Seed Monte Carlo）** | 外生不可控扰动（原料涨跌、工时波动、丢单率分布） | 给外生变量配置显式概率分布，对候选动作执行固定种子重算（200–1,000 次） | P10 / P50 / P90 分布与硬红线违约概率（`breach_probability`） |
| **3. 临界边界反推（Goal-Seek Safety Margin）** | 探测单个方案的临界抗压边界（“原料涨多少会跌破 15% 红线？”） | 直接复用 [`whatif.py`](../../backend/app/api/whatif.py) 的受保护割线法 + 二分法，10–20 次迭代精确定位 | `safety_margins[]` 临界安全边际与 Tornado 敏感性排序 |
| **4. 约束定向寻优（OR / NSGA-II）** | 高维组合变量（多工单排产、多供应商分配、多仓调拨） | 路由至 HiGHS / OR-Tools / 多目标进化算法在约束空间内定向求解 | 满足硬约束且不被支配的前沿方案集 |

**模拟层必须强制执行的 5 条工程铁律**：
1. **可控动作（Action）与不可控环境（Uncertainty）严格分离**：按 `Action × Scenario` 鲁棒矩阵评估每个候选动作，优先过滤“基准高利润但轻微扰动即击穿红线”的脆弱方案。
2. **三段式压缩漏斗（严禁把千行模拟表丢给用户或 LLM）**：`采样/求解 N 点` → `硬约束剪枝（淘汰 feasible=false）` → `帕累托非支配剪枝（淘汰被全面支配的劣解）` → `按策略标签聚类输出 3 个代表方案（利润优先 / 均衡推荐 / 保守抗风险）+ 强制基线方案`。
3. **固定随机种子（Deterministic Seed）**：LHS 与蒙特卡洛默认由 `request_id` 哈希派生 `seed`（或由调用方显式传入），确保同输入任意时刻重放得出逐位一致的 P50/P90 与推荐序，兼容 SHA-256 封存与离线验真。
4. **外生分布强制显式归因**：所有引入的扰动分布与行为弹性参数自动写入 `DecisionOutput.assumptions[]` 并标定 `causal_grade: "explicit_assumption"`，严禁伪装为确定性事实。
5. **计算预算熔断与 LLM 隔离**：单次同步模拟受 `max_evaluations`（默认 2,000）与 `timeout_ms`（默认 5,000ms）双预算约束，超界自动降级或转异步作业；LLM 仅允许在模拟前协助提出“值得加测的场景边界”、在模拟后用业务语言解释权衡，**严禁由 LLM 充当模拟器**。

### 2.6 六项企业级决策护栏与闭环特性（Enterprise Decision Guardrails）

为确保决策智能在真实企业生产环境中可落地、敢签字、不撞车，内核内置 6 项确定性护栏：

1. **不可行方案的最小修复建议（Counterfactual Feasibility Fixes）**：对每个 `feasible=false` 方案及全局 `REFUSED` 结论，自动调用 Goal-Seek 单变量边界反推，输出 `minimal_fixes[]`（精确指出“至少调高单价/拉长交期多少即可恢复可行”），把拒答转化为可操作的谈判底牌。
2. **跨决策资源竞争与软预占（Multi-Decision Contention Guard）**：通过 `ResourceContentionLedger` 对审批中的稀缺本体资源（产线工时、安全库存、信用额度、预算）登记带 TTL 的软预占；并发决策在 Stage 2/4 立即检出冲突并输出 `contention_warnings[]`，防止多个孤立可行方案同时获批导致超卖爆仓。
3. **决策保质期与过期差量门禁（Decision TTL & Stale-Diff Gate）**：每个 `DecisionOutput` 携带 `valid_until` 与 `fact_fingerprint`；在 Stage 6 发起执行时若已过保质期或核心事实漂移，强制拦截盲签并返回结构化 `StaleDiffReport`（逐项对比评估时 vs 实时指标及红线变化），须显式重算或携带 `acknowledge_stale_diff` 确认后方可放行。
4. **在线影子模式与历史策略回放（Shadow Mode & Historical Policy Replay）**：`shadow=true` 完整执行 7 阶段校验但不写回外部业务系统；`replay_policy()` 基于历史封存快照重演新版本算法或新阈值策略，量化输出采纳变更率、预期净收益差值与拦截高风险单数量，作为 L1 → L2 → L3 升级的必经安全桥梁。
5. **结构化人工改选归因与校准提案（Override Taxonomy & Calibration Proposals）**：审批人改选非推荐方案时记录标准原因枚举（`strategic_customer` / `unmodeled_constraint` / `stale_fact` / `risk_preference` / `formula_bug` / `external_negotiation` / `other`）与最终执行参数，Stage 7 结合事后实测偏差（Decision Drift）聚类生成可人工审阅的参数/约束校准提案。
6. **事件驱动主动决策触发（Proactive Event Triggers）**：通过 `DecisionTriggerRegistry` 订阅本体指标阈值或业务异常事件（带冷却时间去重），满足条件时自动后台跑完 Stage 1–5 并向 `HarnessBus` / Webhook 推送 `decision.triggered` 与 `decision.approval_requested`，实现「决策找人」。

---

## 三、 垂直行业求解器工程沉淀指南（主产品侧）

### 3.1 四阶求解器选型金字塔

主产品团队应按业务问题复杂度匹配求解技术，**80% 以上的高 ROI 场景应优先从 Tier 1–3 切入**：

| 阶梯 | 核心定位 | 推荐技术与库 | 典型耗时与部署形态 |
| :--- | :--- | :--- | :--- |
| **Tier 1** | 确定性核算、规则红线与有限方案枚举 | Python `Decimal` + Pydantic + 公式树 | `< 50ms`，进程内直嵌 Harness |
| **Tier 2** | 双因素敏感性扫掠、目标反求与蒙特卡洛仿真 | NumPy / Pandas + `whatif.py` 引擎 | `50ms – 500ms`，进程内或 Worker 池 |
| **Tier 3** | 资源配额、多供应商分配与多仓调拨规划（LP/MILP） | `scipy.optimize.milp`（内置 HiGHS 开源求解器）或 `OR-Tools` | `50ms – 3s`，无状态纯函数封装 |
| **Tier 4** | 多产线序列换型排程（APS）与复杂路径优化（VRP） | 独立 `OR-Tools CP-SAT` / 商业 APS 微服务 | `3s – 120s`，异步任务 + HTTP Capability / MCP 接入 |

### 3.2 Method-as-Code 标准求解器包规范

所有垂直求解器必须遵守以下 5 条工程纪律，确保业务专家可审、版本可回滚、结果可复验：

1. **纯函数与零副作用**：`solve(facts, policy, assumptions)` 禁止直接连库、调外部 HTTP 或读系统时钟（时间统一通过 `as_of_timestamp` 传入），确保相同输入在任何机器上逐位复现。
2. **策略配置与算法代码分离**：毛利红线、安全库存系数、单源份额上限等业务阈值全部声明在版本化的 `PolicyConfig` 中，允许运营人员在历史快照上做 **Policy Replay（策略回放）** 验证收益后再上线。
3. **显式边界与结构化拒答**：每个求解器必须实现 `check_eligibility(facts, policy)`，明确列出缺什么返回 `NEEDS_INPUT`、越界什么返回 `REFUSED`（例如“仅覆盖单工厂离散组件急单，不覆盖跨境保税多币种转口订单”）。
4. **必须输出基线方案与瓶颈诊断**：除业务候选方案外强制输出 1 个 `is_baseline=True` 基线方案；对无解或不可行方案明确指出违背的硬约束及松弛敏感度。
5. **黄金案例回归门禁（`golden_cases/`）**：每个求解器至少沉淀 5–20 个历史真实签字案例；任何代码改动升级版本号（如 `v1.2.0 → v1.3.0`）时，CI 自动全量重跑并输出新旧版本方案差异报告（Shadow Diff）。
6. **前向模型接口与声明式 UI 元数据（`ui_schema`）**：求解器可额外暴露单次前向评估函数 `evaluate(action, env) -> metrics` 以免费接入 Harness 的有界模拟层（LHS / 蒙特卡洛 / 帕累托剪枝 / 安全边际），并在 manifest 中声明 `ui_schema`（主展示 KPI 列、格式单位、可调参数范围、可选 `visual_plugin` 插槽 ID），驱动前端通用组件零重写渲染。

### 3.3 参考求解器蓝图与从 0 到 1 沉淀飞轮

以规范中的「制造业急单接单与报价（`mfg-order-quote-gate@1.0.0`）」为例，主产品侧实现骨架如下：

```python
from decimal import Decimal
from typing import Any

class MfgOrderQuoteV1:
    method_id = "mfg-order-quote-gate@1.0.0"
    decision_domain = "manufacturing.order_acceptance"
    default_autonomy = "L2"
    required_facts = ("order_qty", "target_unit_price", "unit_bom_cost", "line_available_hours", "hours_per_unit", "material_safety_stock")

    def check_eligibility(self, facts: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
        missing = [k for k in self.required_facts if facts.get(k) is None]
        if missing:
            return {"status": "NEEDS_INPUT", "missing_inputs": missing}
        if Decimal(str(facts["order_qty"])) <= 0:
            return {"status": "REFUSED", "reason": "急单数量必须大于 0"}
        return {"status": "OK"}

    def solve(self, facts: dict[str, Any], policy: dict[str, Any], assumptions: dict[str, Any]) -> dict[str, Any]:
        # 1. 使用 Decimal 确定性计算 OPT-1(全量加急)、OPT-2(分批小幅提价)、OPT-3(拒绝基线)
        # 2. 逐条核验硬约束(gross_margin_rate >= policy["min_margin"], vip_delay_days == 0)
        # 3. 产出 options[]、sensitivity_matrix、assumptions[] 与 action_plan[]
        ...
```

**团队沉淀求解器的 4 步飞轮**：
1. **专家陪跑拆 Excel**：先用 AgentLab 现有 `governed` 问数 + `whatif` 处理 5–10 个真实业务案例，把专家脑中的隐性红线和测算表全部显性化；
2. **代码化 + 黄金用例**：抽离为 Tier 1/2/3 纯函数求解器（`v1.0.0`）并固化 `golden_cases/`；
3. **L1/L2 影子伴跑**：上线供人参考与审批，采集「系统推荐 vs 人类最终拍板 + 改选理由」；
4. **高频改选反哺升版**：把人类高频否决中暴露的真实业务约束沉淀为 `policy` 参数或新约束条款，迭代升版，并将成熟低风险子集逐步放开至 L3 护栏自动执行。

---

## 四、 面向业务角色的决策 UI 设计规范（主产品侧）

### 4.1 核心设计原则：Decision-First, Chat-Second

业务拍板者（销售总监、生产经理、采购经理）不希望写长 Prompt，也不敢对着 800 字大模型散文签字。主产品决策 UI 应以 **`DecisionOutput` 结构化卡片** 为主界面，将自然语言对话收敛为右侧可折叠的副驾驶抽屉（绑定同一 `session_id` 与证据台账用于临场追问）。

### 4.2 跨角色与跨项目的三层复用架构（严禁按岗位硬编码页面）

在主产品演进或将整套框架复用于其他垂直项目时，**严禁按「岗位头衔」（销售总监页、计划员页、采购经理页、CFO 页……）逐个硬编码定制前端页面**。前端应拆为以下三层复用架构（80%+ 代码跨角色、跨项目直接复用）：

1. **第一层：1 套契约驱动的通用决策原语组件库（建议独立打包，如 `@org/decision-ui`）**
   - 直接绑定 `DecisionOutput` 标准 JSON 契约，提供 7 个原子组件：`<OptionComparisonMatrix>`（多方案与基线对比）、`<ConstraintBadges>`（红线违约状态）、`<EvidenceDrawer>`（点击数字滑出 `evidence_refs` 与离线验真）、`<AssumptionList>`（假设清单与 `causal_grade` 标签）、`<WhatIfControls>`（按 `ui_schema` 自动生成调参滑块）、`<GovernanceActionBar>`（按 L1–L4 与权限渲染签批/驳回/提交按钮）、`<ExceptionStateCard>`（统一承接 `NEEDS_INPUT` 与 `REFUSED`）。
2. **第二层：只沉淀 3 种「交互动作形态容器（Shells）」，不按岗位建页**
   - 无论行业或岗位，人类在决策闭环里只处于三种交互姿态：`mode="approval"`（审批签字卡，可直接嵌入企微/飞书/钉钉或业务审批流）、`mode="workbench"`（参数推演与权衡沙盘）、`mode="audit"`（证据核验、偏差复盘与策略回放台）。存量 ERP/CRM/MES 项目亦可直接以**嵌入式侧滑抽屉**挂载，无需独立门户。
3. **第三层：声明式 View Profile 配置 + 可选行业可视化插槽（`<DomainVisualSlot>`）**
   - **角色与项目差异靠配置**：由求解器 `ui_schema` + 角色 View Profile 决定默认折叠模块、主 KPI 排序、高亮风险与可执行按钮权限，零重写页面。
   - **15%–20% 垂直专属图表靠插槽隔离**：仅对通用表格无法替代的专业视图（如排程甘特图、物流/选址地图拓扑、BOM 缺料依赖 DAG、价量利润热力矩阵）开发独立插件挂载进 `<DomainVisualSlot>`；未配置插件时自动降级为通用指标对比矩阵，保证新项目开箱可用。

### 4.3 三类交互形态视图与异常态体验规范

| 交互形态与典型覆盖角色 | 主容器形态 | 必须呈现的核心模块 | 严禁出现的反模式 |
| :--- | :--- | :--- | :--- |
| **推演沙盘形态（`workbench`）**<br/>*计划员 / 采购员 / 定价与销售运营* | **事件驱动决策队列 + 多方案权衡工作台** | 1. 顶部触发事件、L1–L4 等级、数据截点与 7 阶段 Gate 进度条；<br/>2. 并排 2–4 张方案卡（含灰色「维持现状」基线卡、红色违约标签一票否决、相对基线 Delta、鲁棒性违约率、临界安全边际与可选行业插槽图）；<br/>3. 左侧/下方交互式**假设沙盘**（拖动假设滑块调用 `/simulate` 实时重算）。 | 只给单一文本建议；允许手改计算结果数字；要求专员手写 SQL 或配置 DAG 图 |
| **审批签字形态（`approval`）**<br/>*销售总监 / 生产经理 / CFO / 区域总* | **一屏签字决策卡**（Web / 企微 / 飞书 / 嵌入式抽屉） | 1. 推荐方案 vs 基线方案的损益与代价摘要；<br/>2. **可点击溯源的数字胶囊**（点击即展开 `evidence_refs` 与一键打开 `bundle.html` 离线验真页）；<br/>3. 执行写回单据预览、影响面与回滚预案；<br/>4. 三个明确按钮：`批准推荐` / `改选其他可行方案（必填快捷改选理由标签）` / `驳回补数`。 | 隐藏风险与代价；数字点不开出处；改选方案不采集原因 |
| **审计复盘形态（`audit`）**<br/>*运营负责人 / 风控 / 领域专家 / CoE* | **偏差复盘与策略回放台** | 1. Decision Drift 看板（事前预测 vs 事后实测误差、采纳率、人类高频否决原因聚类）；<br/>2. **策略红线历史回放（Policy Replay）**：调整阈值并用近 90 天历史快照一键重演对比。 | 线上静默改规则不留版本；无事后偏差追踪 |

**拒答与示弱的专业 UI 规范**：
- **`NEEDS_INPUT`**：自动将 `missing_inputs[]` 渲染为结构化缺口补录表单（支持直接填值或派单给对应岗位补录），填完后原位触发续跑；
- **`REFUSED`**：渲染中性专业的红线/边界冲突诊断卡，列出瓶颈约束与无解原因，引导用户放宽软条件重算或转人工特批流程，绝不展示技术报错栈。

### 4.4 前端与 AgentLab Harness 的集成契约

主产品前端直接通过 [`@agentlab/sdk`](../../packages/sdk-ts/README.md)（或经自有 BFF 转发）消费四类接口，**无需重写溯源与存证界面**：
1. **决策生成与重算**：`POST /api/harness/decisions`（支持 SSE 渲染 Stage 1–5 实时状态）与 `POST /api/harness/decisions/{id}/simulate`（驱动假设沙盘滑块）；
2. **证据零重写下钻**：数字胶囊悬浮读 `evidence_refs`，点击「核验完整证据包」直接调用 `/api/harness/runs/{run_id}/verify` 或下载离线自验真 `/bundle.html` / `proof.json`；
3. **审批与执行**：复用平台 `Task`（`/api/tasks/{id}/respond`）与 `ActionRecord`（`/api/actions/{id}`）状态流呈现签字与外部系统回执；
4. **副驾驶追问**：右侧追问抽屉复用同一 `session_id` 调用 `/api/harness/sessions/{id}/turns`，保证追问回答与主决策卡共享同一份证据快照。

---

## 五、 平台底层扩展点与分阶段实施路线图

### 5.1 底层平台需同步补齐的 3 处结构性扩展

1. **本体动作与约束元数据（[`models_ontology.py`](../../backend/app/db/models_ontology.py)）**：
   - 在 `CanonicalEntity` 新增 `action_bindings`（`{id, name, capability_name, arg_mapping, min_autonomy_level, rollback_capability, status}`）与 `constraint_rules`（`{id, expression, severity: "hard"|"soft", freshness_ttl_seconds, status}`），沿用现有 `proposed → confirmed` 审阅与乐观锁机制。
2. **L1–L4 执行桥接与 TOCTOU 二次核验（`decision/execution.py` ↔ [`actions.py`](../../backend/app/process/actions.py)）**：
   - 统一封装 `L1`（只读）、`L2`（建 `Task` 多签审批 → 获批后重验事实 → 调 `ActionRecord`）、`L3`（校验护栏表达式 → 护栏内重验并写回，超界升 `L2`）、`L4`（熔断器 + 外置引擎契约）。
3. **决策日志与事后偏差闭环（`decision_logs` 表 + `scheduler` 任务）**：
   - 持久化存储每次决策的 `request_id`、`method_id@version`、`policy_version`、`status`、`recommended_option_id`、`chosen_option_id`、`override_reason_tags`、`projected_metrics`、`assumptions`、`action_record_ids`、`run_id`、`manifest_hash`、`outcome_due_at`、`actual_metrics` 与 `drift_report`；
   - 调度器定期扫描到期日志，调用对应 `SemanticMetric` 回采真实结果并计算偏差，触发 `decision.drifted` Webhook 与待审校准提案。

### 5.2 分阶段实施路线图与验收门禁（P0 → P1 → P2）

| 阶段 | 核心交付物 | 验收门禁（可量化测试） |
| :--- | :--- | :--- |
| **P0：Decision Harness 核心协议层** | `packages/harness/src/agentlab_harness/decision/{schema,methods,constraints,engine}.py`；`decision` 模式与 `POST /api/harness/decisions` / `/simulate`；6 项 Pre-Flight 门禁；MCP/A2A/OpenAI 决策入口；1 个参考求解器 `mfg-order-quote-gate@1.0.0` | 1. 强 Schema 契约单测覆盖 `RECOMMENDED / NEEDS_INPUT / REFUSED` 三态；<br/>2. 违反硬约束方案被 100% 阻断推荐；<br/>3. 输出自动落盘 SHA-256 封存并通过 `proof.json` / `bundle.html` 核验；<br/>4. 新增路由通过 `test_access_key_gate.py` 门禁检查 |
| **P1：本体动作、有界模拟层与 L1–L4 写回桥接** | `CanonicalEntity.action_bindings` & `constraint_rules`；`decision/simulation.py`（LHS 采样 / 固定种子蒙特卡洛 / Goal-Seek 临界边际 / 帕累托剪枝 / 预算熔断）与 HiGHS 工具封装；`decision/execution.py` 桥接 `Task` + `ActionRecord` + TOCTOU 二次状态重验 | 1. 相同 `request_id` / `seed` 重跑模拟结果逐位一致，超 `max_evaluations` 正确熔断；<br/>2. L2 决策审批通过后若底层库存/产能已变化超阈值，自动中止写回并退回确认；<br/>3. L3 超护栏金额/毛利边界自动降级为 L2 人工待办；<br/>4. `simulated` 演练与 `unknown` 状态 `lookup` 核实全链路跑通 |
| **P2：`DecisionLog` 闭环校准与首个主产品垂直落地** | `decision_logs` 持久化 + `scheduler` T+N 自动回采 + Decision Drift 计算与 `decision.drifted` Webhook；沉淀通用决策原语组件库（3 形态容器 + `<DomainVisualSlot>`），主产品落地首个垂直试点（急单报价/呆滞料处置任选其一）并运行 30 天影子伴跑 | 1. 人类改选理由 100% 留痕入库；<br/>2. 支持基于历史决策快照一键跑 Policy Replay 对比；<br/>3. 新增第二类决策方法仅需配置 `ui_schema` 即可复用全部通用审批/沙盘视图；<br/>4. 端到端产出真实采纳率、预测偏差与财务量化收益报告 |
