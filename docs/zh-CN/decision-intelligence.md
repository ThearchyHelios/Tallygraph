[English](../en/decision-intelligence.md) | 简体中文

# 企业决策智能（Decision Intelligence）架构与集成规范

> 本文档定义 AgentLab Full Harness 企业决策智能子系统（`agentlab_harness.decision`）的**正式分层架构、依赖倒置协议、两条诚实决策路径、数据契约与外部项目嵌入式集成指南**。

---

## 一、 架构分层与纯内核边界

决策子系统严格采用 **依赖倒置（Ports & Adapters）** 架构，保证 `packages/harness/src/agentlab_harness/decision/` 保持**零 `app.*` 依赖**，既能无缝嵌入 AgentLab 主平台，也能在外部任意 Python / FastAPI 项目中独立运行：

```text
┌─────────────────────────────────────────────────────────────────────────┐
│                    宿主平台 / 外部业务项目适配层                          │
│  AgentLab 主平台（backend/app/decision/）：                              │
│   ├─ PlatformFactSource / PlatformCatalogPort（语义口径、数据源、本体）   │
│   ├─ PlatformLLMPort（主平台模型接入与 128K 自动预算兜底）                │
│   ├─ DatabaseDecisionRepository（SQLite / PostgreSQL 三表持久化）         │
│   ├─ PlatformJobRunner（复用 /api/jobs 全站后台作业队列）                 │
│   └─ PlatformApprovalPort（待办收件箱 TaskCard 审批与 SHA-256 封存）      │
│  外部项目独立模式（decision/adapters/local.py）：                        │
│   └─ build_local_ports(storage_dir=...) 零数据库、零主平台依赖开箱运行    │
└───────────────────────────────┬─────────────────────────────────────────┘
                                │ 6 个 Protocol 端口（DecisionPorts）
┌───────────────────────────────▼─────────────────────────────────────────┐
│             决策纯内核（packages/harness/src/agentlab_harness/decision）  │
│                                                                         │
│  1. 统一入口分流（intake.py）：单次 LLM 调用分流三态，无 LLM 零正则拦截   │
│  2. 路径 A 假设推演工作表（explore.py）：实测/假设区隔、龙卷风、盈亏平衡  │
│  3. 统一受管模型（model.py + models/builtin/ + executors/ + solvers/）   │
│  4. 路径 B 受管决策引擎（governed.py + approval.py）：7 阶段与 6 项自检   │
│  5. 精简路由工厂（api.py）：build_router(ports_factory) 暴露约 12 组接口  │
│  6. 实验隔离区（experimental/）：占坑、触发器、回放、多步写回（默认关闭） │
└─────────────────────────────────────────────────────────────────────────┘
```

### 1.1 六大依赖倒置端口（`DecisionPorts`）

所有宿主平台能力均通过 [`ports.py`](../../packages/harness/src/agentlab_harness/decision/ports.py) 中定义的 6 个 `typing.Protocol` 端口注入内核：

| 端口协议 | 职责 | AgentLab 主平台实现 | 外部独立运行实现 |
| :--- | :--- | :--- | :--- |
| `FactSource` | 解析 `metric://`、`sql://`、`entity://`、`caliber://` 事实与问数轮次 | `PlatformFactSource` | `LocalFactSource` |
| `CatalogPort` | 查询可用语义指标、实体与指标历史统计 | `PlatformCatalogPort` | `LocalCatalogPort` |
| `LLMPort` | 结构化 JSON 推理（入口分流与假设工作表草拟） | `PlatformLLMPort` | `NullLLMPort` / `CallableLLMPort` |
| `DecisionRepository` | 持久化受管模型、受管决策记录与推演工作表 | `DatabaseDecisionRepository` | `FileDecisionRepository` |
| `JobRunner` | 异步后台执行长耗时受管评估与进度追踪 | `PlatformJobRunner` | `AsyncioJobRunner` |
| `ApprovalPort` | 派发人工审批待办、SHA-256 证据封存与实验性动作记录 | `PlatformApprovalPort` | `LocalApprovalPort` |

### 1.2 核心架构铁律

1. **计算与推理分离**：所有加减乘除、聚合、硬约束判断、敏感性与求解必须由 AST 公式引擎（[`executors/formula.py`](../../packages/harness/src/agentlab_harness/decision/executors/formula.py)）或注册 Python 求解器（[`solvers/registry.py`](../../packages/harness/src/agentlab_harness/decision/solvers/registry.py)）确定性执行，严禁语言模型心算数值。
2. **诚实区分「实测」与「假设」**：来自数据源查询或受管语义口径的参数固定标记为 `provenance="measured"`，模型建议值或用户试探值固定标记为 `provenance="assumption"`，且禁止跨量纲加减。
3. **单一审批操作面**：审批签批动作统一收口在主平台「待办收件箱（`TaskCard`）」完成；决策详情页只负责提交审批与追踪状态，不重复维护第二套签批表单。
4. **实验特性默认隔离**：资源软占坑、事件触发器、历史策略回放与多步外部写回统一收归 `decision/experimental/`，默认不挂载、不展示，仅在显式配置 `AGENTLAB_DECISION_EXPERIMENTAL=1` 时启用。

---

## 二、 统一入口与两条诚实路径

传统系统常把「开放式经营探索」强行塞入制造业固定模板或重型审批流，导致用户困惑。重构后的决策系统只暴露**一个统一入口**与**两条职责清晰的执行路径**：

### 2.1 统一入口分流（`POST /api/decisions/intake`）

[`intake.py`](../../packages/harness/src/agentlab_harness/decision/intake.py) 仅执行**单次 LLM 调用**同时判断用户意图与已发布受管模型匹配，输出严格三选一的 `intent`：

- `not_decision`：纯信息查询、历史报表汇总或摘要请求。界面给出平和说明、2～3 条可点击改写建议与返回「问数据」链接，同时保留手动进入工作表的逃生通道。
- `open_goal`：开放式经营改进目标（例如「如何才能够提升客流量」）或尚无对应受管模型的行动问题。前端自动创建并跳转至**路径 A 假设推演工作表**。
- `tradeoff`：明确的方案权衡问题，且 `matched_model_id` 精确命中已发布模型集合中的某个 `model_id`（严禁模型幻觉编造 ID）。前端直接打开对应模型的**路径 B 受管评估表单**。

无可用 LLM 或网络异常时，**零正则拦截**，统一平滑回退为 `open_goal` 直接进入路径 A 假设推演工作表。

### 2.2 路径 A：假设推演工作表（Hypothesis Worksheet）

面向探索性经营问题（[`explore.py`](../../packages/harness/src/agentlab_harness/decision/explore.py)）：

- 强制将每个参数标记为 `实测`（来自问数快照或受管语义口径）或 `假设`（AI 建议值 / 用户填写）；
- 同步毫秒级计算：2～3 个候选行动方案（强制含「维持现状」基线）、单因素龙卷风敏感性（`TornadoBar`）、二分精确盈亏平衡临界点（`BreakEven`）以及「先补这些数据」决定性假设提醒（`decisive_assumptions`）；
- **不做蒙特卡洛仿真，不触发审批与外部写回**；
- 构建者可将经过讨论确认的工作表一键升级（`POST /api/decisions/worksheets/{id}/promote`）为路径 B 受管 `DecisionModel` 草稿，绑定真实 `metric://` 口径并通过黄金样例校验后发布。

### 2.3 路径 B：受管决策引擎与审批闭环（Governed Decision）

面向已发布的统一 [`DecisionModel`](../../packages/harness/src/agentlab_harness/decision/model.py)（[`governed.py`](../../packages/harness/src/agentlab_harness/decision/governed.py) 与 [`approval.py`](../../packages/harness/src/agentlab_harness/decision/approval.py)）：

- **七阶段执行状态机**：意图界定 → 事实取证与新鲜度校验 → 模型准入与黄金基线 → 确定性求解与声明式压测 → 经济学审计、6 项发前自检与 SHA-256 封存 → 待办收件箱审批（Stage 6）→ 事后实际结果回填与偏差校准（Stage 7）；
- **声明式蒙特卡洛**：仅当 `DecisionModel.simulation.distributions` 显式声明了扰动分布时才执行固定种子压测（默认 2,000 次，上限 20,000 次）；未声明时执行 0 次蒙特卡洛，拒绝虚高无依据的模拟次数；
- **内置 9 套标准模型**：覆盖通用情景权衡、多渠道资源分配（LP 求解）、服务产能与 SLA、急单报价门禁、呆滞料处置、合作方份额分配、促销定价、场馆活动运营与订阅定价留存。

---

## 三、 API 契约与开放协议

### 3.1 核心 REST 接口清单

所有路由均由 [`api.py`](../../packages/harness/src/agentlab_harness/decision/api.py) 的 `build_router(ports_factory)` 统一生成，并挂载于 `/api` 前缀下：

| 分组 | 方法与路径 | 说明 |
| :--- | :--- | :--- |
| 统一入口 | `POST /api/decisions/intake` | 意图分类与已发布受管模型匹配 |
| 统一入口 | `GET /api/decisions/context` | 获取可用语义指标、实体、问数轮次与实验标志 |
| 路径 A 工作表 | `POST /api/decisions/worksheets` | 新建假设推演工作表并返回初始推演结果 |
| 路径 A 工作表 | `GET /api/decisions/worksheets` | 列出假设推演工作表 |
| 路径 A 工作表 | `GET / PUT /api/decisions/worksheets/{id}` | 读取或保存工作表参数与公式 |
| 路径 A 工作表 | `POST /api/decisions/worksheets/{id}/evaluate` | 拖动滑块时的同步重算（龙卷风 + 盈亏平衡） |
| 路径 A 工作表 | `POST /api/decisions/worksheets/{id}/promote` | 将工作表升级为受管模型草稿（构建者权限） |
| 受管模型库 | `GET / POST /api/decision-models` | 列出或创建受管决策模型 |
| 受管模型库 | `GET / PUT / DELETE /api/decision-models/{id}` | 读取、更新或删除自定义受管模型 |
| 受管模型库 | `PUT /api/decision-models/{id}/publish` | 执行黄金样例回归校验并发布模型新版本 |
| 路径 B 决策 | `POST /api/decisions` | 执行受管评估（支持 `?background=true` 进 `/api/jobs`） |
| 路径 B 决策 | `GET /api/decisions`、`GET /api/decisions/{id}` | 列出或查看受管决策记录详情与证据链 |
| 路径 B 审批闭环 | `POST /api/decisions/{id}/submit-approval` | 创建待办收件箱审批任务（改选须填原因代码） |
| 路径 B 审批闭环 | `POST /api/decisions/{id}/outcome` | Stage 7 回填实际指标并计算 Decision Drift 偏差 |

为平滑过渡，旧路径 `POST /api/harness/decisions` 与 `GET /api/harness/decisions/{decision_id}` 保留一个版本的兼容转发。

### 3.2 MCP 工具与 CLI / SDK 支持

- **MCP 精简工具集（3 个）**：`harness_decision_intake`、`harness_evaluate_decision`、`harness_get_decision`。
- **Python SDK（`agentlab-sdk >= 1.0.0`）与 TypeScript SDK（`@agentlab/sdk >= 1.0.0`）**：通过 `client.decisions.*` 提供完整类型化封装。
- **CLI（`agentlab decision ...`）**：支持 `intake`、`worksheet`、`models`、`publish-model`、`evaluate`、`list`、`get`、`submit-approval` 与 `outcome`。

---

## 四、 嵌入外部项目（独立无平台模式）

外部 Python 或 FastAPI 项目无需依赖 AgentLab 数据库或 `backend/app`，仅需引入 `agentlab_harness.decision` 即可完成嵌入：

```python
from pathlib import Path
from fastapi import FastAPI
from agentlab_harness.decision import build_local_ports, build_router

ports = build_local_ports(storage_dir=Path("./data/decisions"))
app = FastAPI()
app.include_router(build_router(lambda: ports), prefix="/api")
```

如需对接外部业务系统的数据库、大语言模型或企业审批流，只需按需替换 `DecisionPorts` 中对应的 `FactSource`、`LLMPort`、`DecisionRepository` 或 `ApprovalPort` 实现即可。完整可运行独立脚本见 [`examples/decision_intelligence_demo.py`](../../examples/decision_intelligence_demo.py)。
