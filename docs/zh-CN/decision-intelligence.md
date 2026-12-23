[English](../en/decision-intelligence.md) | 简体中文

# 企业决策智能（Decision Intelligence）架构与集成规范

> 本文档定义 AgentLab Full Harness 企业决策智能子系统（`agentlab_harness.decision`）的**正式分层架构、依赖倒置协议、两条诚实决策路径、数据契约与外部项目嵌入式集成指南**。

---

## 架构分层与纯内核边界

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

### 六大依赖倒置端口（`DecisionPorts`）

所有宿主平台能力均通过 [`ports.py`](../../packages/harness/src/agentlab_harness/decision/ports.py) 中定义的 6 个 `typing.Protocol` 端口注入内核：

| 端口协议 | 职责 | AgentLab 主平台实现 | 外部独立运行实现 |
| :--- | :--- | :--- | :--- |
| `FactSource` | 解析 `metric://`、`sql://`、`entity://`、`caliber://` 事实与问数轮次 | `PlatformFactSource` | `LocalFactSource` |
| `CatalogPort` | 查询可用语义指标、实体与指标历史统计 | `PlatformCatalogPort` | `LocalCatalogPort` |
| `LLMPort` | 结构化 JSON 推理（入口分流与假设工作表草拟） | `PlatformLLMPort` | `NullLLMPort` / `CallableLLMPort` |
| `DecisionRepository` | 持久化受管模型、受管决策记录与推演工作表 | `DatabaseDecisionRepository` | `FileDecisionRepository` |
| `JobRunner` | 异步后台执行长耗时受管评估与进度追踪 | `PlatformJobRunner` | `AsyncioJobRunner` |
| `ApprovalPort` | 派发人工审批待办、SHA-256 证据封存与实验性动作记录 | `PlatformApprovalPort` | `LocalApprovalPort` |

### 核心架构铁律

1. **计算与推理分离**：所有加减乘除、聚合、硬约束判断、敏感性与求解必须由 AST 公式引擎（[`executors/formula.py`](../../packages/harness/src/agentlab_harness/decision/executors/formula.py)）或注册 Python 求解器（[`solvers/registry.py`](../../packages/harness/src/agentlab_harness/decision/solvers/registry.py)）确定性执行，严禁语言模型心算数值。
2. **诚实区分「实测」与「假设」**：来自数据源查询或受管语义口径的参数固定标记为 `provenance="measured"`，模型建议值或用户试探值固定标记为 `provenance="assumption"`，且禁止跨量纲加减。
3. **单一审批操作面**：审批签批动作统一收口在主平台「待办收件箱（`TaskCard`）」完成；决策详情页只负责提交审批与追踪状态，不重复维护第二套签批表单。
4. **实验特性默认隔离**：资源软占坑、事件触发器、历史策略回放与多步外部写回统一收归 `decision/experimental/`，默认不挂载、不展示，仅在显式配置 `AGENTLAB_DECISION_EXPERIMENTAL=1` 时启用。

---

## 统一入口与两条诚实路径

传统系统常把「开放式经营探索」强行塞入制造业固定模板或重型审批流，导致用户困惑。重构后的决策系统只暴露**一个统一入口**与**两条职责清晰的执行路径**：

### 统一入口与问题形态分流（`POST /api/decisions/intake`）

[`intake.py`](../../packages/harness/src/agentlab_harness/decision/intake.py) 仅执行**单次 LLM 调用**同时判断诉求意图（`intent`）、问题形态（`problem_shape`）与已发布受管模型匹配：

| `problem_shape` | 典型问题示例 | 系统路由与诚实处理 |
| :--- | :--- | :--- |
| `compare_options` | 产能缺口加班/外协/延期对比、设备大修权衡、商业客流或定价改进 | 命中已发布受管模型走**路径 B**（若用户提到的行动未被该模型方案覆盖，返回 `uncovered_actions` 提示并支持一键转入工作表）；未命中或开放目标走**路径 A 工作表**；纯查数走 `not_decision` 改写提示 |
| `combinatorial` | 多工单跨产线排产排序、多班次排班、下料切割 | 命中已注册求解器走**路径 B**；**未注册对应求解器时如实返回 `solver_available=false` 及服务端固定诚实说明**，禁止模型手列 3 个方案冒充全局最优，仅提供带常驻「非全局最优」横幅的降级对比入口 |
| `diagnostic` | 良率为什么下降、昨天客流为何下滑 | 强制路由至 `not_decision` 归因引导卡，一键跳转「问数据」异动归因 |
| `realtime_control` | 毫秒/分钟级工艺闭环调节、PLC 实时控制 | 属于 L4 实时控制，直接拒答并建议交由 MES/APC/SCADA |

无可用 LLM 或网络异常时，**零正则拦截**，统一平滑回退为 `intent="open_goal"`、`problem_shape="compare_options"` 直接进入路径 A 假设推演工作表。

### 路径 A：通用假设推演工作表（目标与约束优先）

面向制造产线、供应链、服务运维与商业运营等全行业探索性决策（[`explore.py`](../../packages/harness/src/agentlab_harness/decision/explore.py)）：

- **显式目标与硬约束**：每张工作表声明 `objectives[]`（指标、单位、`maximize` / `minimize` 方向与权重）及 `hard_constraints[]`（AST 布尔表达式，如 `line_utilization <= 1.0`），货币只是目标量纲之一；违反硬约束的方案标记为不可行且严禁成为领先方案；多目标支持**加权综合**与**主目标优先（词典序）**实时切换，并标出帕累托前沿（`pareto_option_ids`）；
- **严隔实测与假设、透明杠杆与权衡**：来自问数快照或受管口径的数值标为 `provenance="measured"`（非 ASCII 列名自动稳定映射为 `measured_1` 等合法标识，未参与公式计算的实测数据单独列示）；每套方案透明展示关键假设杠杆（`levers` + `lever_meta`）与完整优势/代价（`pros` / `cons`）；
- **一致的敏感性与翻转临界点**：单因素龙卷风敏感性（支持 `minimize` 方向着色）、方案间胜负翻转临界点（第 1 名 vs 第 2 名）与基线盈亏平衡共用同一套目标与硬约束胜者规则；
- **诚实失败态与示例模式隔离**：工作区已配置外部模型但超时、返回异常或两次 AST/量纲校验未通过时，**绝不静默替换为通用占位模板**，而是保存为 `build_status="failed"`（记录失败阶段、可读原因、耗时、草稿节选并保留原问题全文），支持同工作表编号调用 `POST /api/decisions/worksheets/{id}/rebuild` 后台重试；仅当 `use_llm=False` 或工作区未配置外部模型时才返回标记 `template_mode=true` 的离线示例框架，不输出「当前领先」且禁止直接升级为受管模型；
- **后台建模与中文单位规范化**：工作表新建与重新建模均支持 `?background=true` 复用全平台后台作业队列（`/api/jobs`，`kind="decision_worksheet_build"`），切页不中断；入库时自动把 `days`、`hours`、`cny`、`ratio`、`pcs` 等英文单位规范化为规范中文单位，临界点文案显式给出区间两侧最优方案与当前值边界敏感提醒；
- **按需不确定性模拟与因果证据分级**：路径 A 工作表默认聚焦确定性推演，同时支持用户按需触发**不确定性模拟**（`POST /api/decisions/worksheets/{id}/simulate`，Chunked NumPy 向量化采样，同步上限 20,000 次、后台作业上限 200,000 次，固定种子可复现，显式声明参数独立假设，计算各方案胜出概率、违约概率与 P10/P50/P90 区间）；工作表参数与杠杆均标记 `evidence_grade`（`deterministic_formula` / `validated_causal` / `statistical_correlation` / `unverified_assumption`），当关键杠杆仅为统计相关性时给出显著非阻塞试点提醒；构建者可将非示例且建模成功的工作表（连同目标、硬约束与因果证据分级）一键升级（`POST /api/decisions/worksheets/{id}/promote`）为路径 B 受管 `DecisionModel`。

### 合理性检查规则包扩展（`decision.plausibility`）

[`plausibility.py`](../../packages/harness/src/agentlab_harness/decision/plausibility.py) 按量纲与目标自动挂载 4 套内置规则包，取代单一的商业算账检查：

- `general`（总是触发）：计数非负、有界比率在 `[0, 1]` 之间、`max(expr, 0)` 截断失真预警；
- `capacity`（出现利用率/产能指标时触发）：利用率超过 100%、计划产出超可用产能上限预警；
- `conservation`（声明 `part_of` 时触发）：分项之和与总量偏差超 1% 预警；
- `economics`（存在货币目标/指标时触发）：负回报被支配预警、单期净回报超投入 3 倍虚高预警（提示核查收益归属与转化率）、隐含单位成本畸高预警。

外部行业包可通过 `register_plausibility_rule(name, fn, pack="...")` 注册自定义规则，无需修改内核代码。量纲校验亦内置 `throughput`（`count / duration`）以原生支持节拍与吞吐率公式。

### 路径 B：受管决策引擎、分级治理与闭环执行（Governed Decision）

面向已发布的统一 [`DecisionModel`](../../packages/harness/src/agentlab_harness/decision/model.py)（[`governed.py`](../../packages/harness/src/agentlab_harness/decision/governed.py)、[`approval.py`](../../packages/harness/src/agentlab_harness/decision/approval.py)、[`execution.py`](../../packages/harness/src/agentlab_harness/decision/execution.py) 与 [`calibration.py`](../../packages/harness/src/agentlab_harness/decision/calibration.py)）：

- **七阶段执行状态机与分级治理硬护栏**：意图界定 → 事实取证与新鲜度校验 → 模型准入与黄金基线 → 确定性求解与声明式压测 → 经济学审计、L3 护栏核验、因果相关性提醒、6 项发前自检与 SHA-256 封存 → 待办收件箱审批与 写回执行 → 事后结果回填、偏差校准与历史回放；
- **自动化上限与职责分离（SoD）**：所有受管模型显式声明 `max_autonomy`（全部 10 个内置模型默认收口至 `L2`），运行时强制截断越权请求并核验 `l3_guardrails`（未满足自动降级 `L2`）；审批人按模型 `approver_groups` + `approval_policy`（`any` / `all`）派发（缺省回退管理员组，严禁 `"anyone"`），登录模式下强制拦截发起人自批（HTTP 403 `decision_self_approval_forbidden`）；
- **声明式蒙特卡洛**：仅当 `DecisionModel.simulation.distributions` 显式声明了扰动分布时才执行固定种子压测（默认 2,000 次，同步上限 20,000 次，后台作业上限 200,000 次）；未声明时执行 0 次蒙特卡洛；
- **双门禁执行写回与逆序补偿回滚**：默认 `execution_environment="ledger_only"`（无外部副作用的 `decision.record_only` 审计台账）；真实外部写回必须同时满足模型 `execution_environment="live"` 与服务端 `AGENTLAB_DECISION_LIVE_WRITEBACK=1` 双门禁，执行前复核状态与防重入，失败或手工触发支持逆序补偿回滚；
- **闭环校准与历史回放**：当单个模型累计 `>= 5` 条带实测偏差的结果记录时，自动汇总中位数偏差与双源改选率，生成可回放、可一键接受的草稿校准提案（不绕过发布流程直接篡改已发布版本）；
- **内置 10 套标准模型与组合优化求解器**：除 9 套通用/制造/采购/商业模型外，内置基于 OR-Tools CP-SAT 的 `mfg-job-sequencing`（[`solvers/sequencing.py`](../../packages/harness/src/agentlab_harness/decision/solvers/sequencing.py)），支持多工单多产线带换型排序、交期硬红线否决、最优性证明 / `optimality_gap_pct` 报告及排程甘特图渲染；未注册求解器的其他组合优化问题仍诚实返回 `solver_available=false`。
- **ARM64 实测性能基准（4 核 `aarch64`）**：路径 A 工作表向量化蒙特卡洛 10,000 次约 `61 ms`、50,000 次约 `36 ms`、200,000 次上限约 `118 ms`；OR-Tools CP-SAT 10 工单 2 产线约 `2.0 s` 证明全局最优（`OPTIMAL`，gap `0.0%`），30 工单 3 产线 5 秒预算内将加权延误较现状基线降低 85.8%（`214.25 h` → `30.5 h`）。
- **三视角切换与管理概览**：提供 `GET /api/decisions/summary` 与 `/decisions/overview` 管理概览页，支持在「管理概览 / 探索推演 / 我的待办」三视角间一键切换，严格复用现有账号权限与拥有者隔离，不引入额外 RBAC 角色。

---

## API 契约与开放协议

### 核心 REST 接口清单

所有路由均由 [`api.py`](../../packages/harness/src/agentlab_harness/decision/api.py) 的 `build_router(ports_factory)` 统一生成，并挂载于 `/api` 前缀下：

| 分组 | 方法与路径 | 说明 |
| :--- | :--- | :--- |
| 统一入口 | `POST /api/decisions/intake` | 意图分类与已发布受管模型匹配 |
| 统一入口 | `GET /api/decisions/context` | 获取可用语义指标、实体、问数轮次与实验标志 |
| 管理概览 | `GET /api/decisions/summary` | 按当前拥有者聚合待批决策、本月执行量、漂移预警、高风险假设与各模型改选率 |
| 路径 A 工作表 | `POST /api/decisions/worksheets` | 新建假设推演工作表（支持 `?background=true` 进 `/api/jobs` 后台建模） |
| 路径 A 工作表 | `POST /api/decisions/worksheets/{id}/rebuild` | 沿用原编号重新建模（失败重试或配置模型后替换示例框架，支持 `?background=true`） |
| 路径 A 工作表 | `GET /api/decisions/worksheets` | 列出假设推演工作表（含 `build_status` 与 `template_mode` 标记） |
| 路径 A 工作表 | `GET / PUT /api/decisions/worksheets/{id}` | 读取或保存工作表参数与公式 |
| 路径 A 工作表 | `POST /api/decisions/worksheets/{id}/evaluate` | 拖动滑块时的同步重算（龙卷风 + 盈亏平衡） |
| 路径 A 工作表 | `POST /api/decisions/worksheets/{id}/simulate` | 按需蒙特卡洛不确定性模拟（同步上限 2 万次，后台上限 20 万次，含 P10/P50/P90 与胜率/违约率） |
| 路径 A 工作表 | `POST /api/decisions/worksheets/{id}/promote` | 将非示例且就绪的工作表升级为受管模型（构建者权限，示例/失败态返回 422） |
| 受管模型库 | `GET / POST /api/decision-models` | 列出或创建受管决策模型 |
| 受管模型库 | `GET / PUT / DELETE /api/decision-models/{id}` | 读取、更新或删除自定义受管模型 |
| 受管模型库 | `PUT /api/decision-models/{id}/publish` | 执行黄金样例回归校验并发布模型新版本 |
| 闭环校准与回放 | `GET /api/decision-models/{id}/performance` | 查看模型运行表现、改选率、偏差中位数与校准提案（`>= 5` 样本解锁） |
| 闭环校准与回放 | `POST /api/decision-models/{id}/replay` | 在历史决策快照上回放候选参数或新策略并对比翻盘率 |
| 闭环校准与回放 | `POST /api/decision-models/{id}/calibration/accept` | 将校准建议生成新版本草稿模型（需走发布流程校验） |
| 路径 B 决策 | `POST /api/decisions` | 执行受管评估（支持 `?background=true` 进 `/api/jobs`，后台压测上限 20 万次） |
| 路径 B 决策 | `GET /api/decisions`、`GET /api/decisions/{id}` | 列出或查看受管决策记录详情与证据链 |
| 路径 B 审批与执行 | `POST /api/decisions/{id}/submit-approval` | 创建待办收件箱审批任务（按 `approver_groups` 派发并强制 SoD；改选须填原因代码） |
| 路径 B 审批与执行 | `POST /api/decisions/{id}/execute` | 写回执行（双门禁保护，默认台账留痕，L2 签批后与 L3 护栏内亦自动触发后台执行） |
| 路径 B 审批与执行 | `POST /api/decisions/{id}/rollback` | 逆序补偿回滚已执行的动作步骤 |
| 路径 B 审批与执行 | `POST /api/decisions/{id}/outcome` | 回填实际指标并计算 Decision Drift 偏差 |

为平滑过渡，旧路径 `POST /api/harness/decisions` 与 `GET /api/harness/decisions/{decision_id}` 保留一个版本的兼容转发。

### MCP 工具与 CLI / SDK 支持

- **MCP 工具集（7 个）**：
  - 只读工具（位于 `_HARNESS_READ_ONLY_MCP_TOOLS` 白名单）：`harness_decision_intake`、`harness_get_decision`、`harness_get_worksheet`、`harness_evaluate_worksheet`；
  - 执行与建模工具：`harness_evaluate_decision`、`harness_create_worksheet`（默认后台返回 `job_id`）、`harness_rebuild_worksheet`（支持归属人隔离与后台重试）。
- **Python SDK（`agentlab-sdk >= 1.0.0`）与 TypeScript SDK（`@agentlab/sdk >= 1.0.0`）**：`@agentlab/sdk` 作为工作表与受管决策类型契约的唯一来源，被前端直接复用，并通过 `client.decisions.*` 提供完整类型化封装。
- **CLI（`agentlab decision ...`）**：支持 `intake`、`worksheet [--background] [--wait]`、`rebuild <worksheet_id> [--background] [--wait]`、`worksheet-get <worksheet_id>`、`models`、`publish-model`、`evaluate`、`list`、`get`、`submit-approval` 与 `outcome`。

---

## 嵌入外部项目（独立无平台模式）

外部 Python 或 FastAPI 项目无需依赖 AgentLab 数据库或 `backend/app`，仅需引入 `agentlab_harness.decision` 即可完成嵌入：

```python
from pathlib import Path
from fastapi import FastAPI
from agentlab_harness.decision import build_local_ports, build_router

ports = build_local_ports(storage_dir=Path("./data/decisions"))
app = FastAPI()
app.include_router(build_router(lambda: ports), prefix="/api")
```

如需对接外部业务系统的数据库、大语言模型或企业审批流，只需按需替换 `DecisionPorts` 中对应的 `FactSource`、`LLMPort`、`DecisionRepository` 或 `ApprovalPort` 实现即可。完整可运行独立脚本见 [`examples/decision_intelligence_demo.py`](../../examples/decision_intelligence_demo.py) 与通用 HTTP 能力双开关写回示例 [`examples/decision_http_writeback_demo.py`](../../examples/decision_http_writeback_demo.py)。

---

## 事实核查、运筹优化与结果复核

绑定实测值时，先确定要重新计算还是沿用已出具的报表。搭建者可用以下两种引用，使用者只需核对报表名称、期间、筛选范围和取证时间。

- `metric://receipts?version=2&date_from=2026-09-01&date_to=2026-09-30&region=east` 按当前启用的指标重新计算。版本号可省略，填入时必须和当前版本一致。区域等筛选项须为这张指标卡已声明的维度。
- `caliber://workflow_id?version=2&run_id=run_id&card=card_id&metric=receipts` 沿用已封存的正式结果。将占位标识换成实际编号。省略版本时使用当前发布版。没有运行编号时，需提供完整报表参数，例如 `date_from`、`date_to` 和 `region`，使用这些参数下最近一次符合条件的结果。证据时间取自运行完成时刻。同名指标无法唯一确定、质量检查未通过或无权查看时，先核对绑定，不会改用其他数字。

- **诚实数据边界与示例值门禁**：每项输入均显式标记来源（`bound` 已绑定指标 / `turn` 问数实测带入 / `user_entered` 人工填报 / `model_example` 模型示例值）。若必填输入仍含模型示例值，评估结果强制降级为仅供参考（`L1`）并展示水印横幅，发布前自检第 5 项标红，`POST /api/decisions/{id}/submit-approval` 返回 `HTTP 409`（`decision_example_facts`）严禁进入审批。
- **问数预填、口径绑定与表格型输入**：支持 `POST /api/decisions/prefill-turn` 将问数轮次实测结果直接映射至受管模型（映射不上的必填项留空待补充）；模型库提供 `metric://` 下拉绑定；支持 `value_type="table"` 表格型输入（如工单排程），支持数据表导入（`POST /api/decisions/table-sample`）、CSV 粘贴与表格逐行编辑。
- **两层字典序 CP-SAT 与数据驱动不确定性分布**：多工单多产线排程求解器采用两层字典序 CP-SAT（第 1 层最小化纯延误并给出延误理论下界差距，第 2 层保持延误最优并最小化换型与总完工时间），支持 WSPT/EDD 启发式热启动与共享总时间预算；工作表蒙特卡洛优先使用历史 P10–P90 或区间预测 P10/P50/P90 分布，并显式标示各参数分布来源。
- **自动复盘取数与通用 HTTP 写回**：每个受管模型可配置 `default_review_days`（默认 30 天）与 `outcome_metric_bindings`，审批/执行后自动记录 `review_at`，到期后由定时调度器或 `POST /api/decisions/harvest-outcomes` 自动采数计算偏差并附带证据链；外部 HTTP 能力写回严格受模型 `execution_environment="live"` 与服务端 `AGENTLAB_DECISION_LIVE_WRITEBACK=1` 双开关保护，具备幂等重放与逆序补偿回滚。
- **通用约束优化（LP/MILP）、预测型分流与试点实验设计器**：
  - 未注册专用求解器的排班、配比与分配问题可通过 `POST /api/decisions/optimize`（OR-Tools GLOP / SCIP，规模硬上限 2000 变量 / 2000 约束 + 跨量纲校验）求得最优解与对偶影子价格（默认 `L1` 仅供参考，确认后可升级为受管模型草稿）；
  - 入口路由识别 `forecast` 未来预测类问题引导至「问数据」区间预测，预测轮次支持一键「基于这个预测做决策」；
  - 针对停留在「统计相关」或「主观假设」的关键参数，工作表内置确定性试点实验设计器（`POST /api/decisions/worksheets/{id}/pilot-design` 与 `/pilot-complete`），计算两样本 Z 检验所需样本量与周期，并在试点完成后将参数证据等级升级为 `controlled_enrichment`。
