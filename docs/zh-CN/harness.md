[English](../en/harness.md) | 简体中文

# Full Harness 架构与使用指南

AgentLab 在 `feat/full-harness` 分支上提供了类 OpenCode 的 **无头底座 + 多端同构 Full Harness**，围绕**「数据来源可依；语义、追溯可查」**将编排工作流、可验证数字、受管口径、数据目录与自主归因统一封装为确定性运行时：对内作为 Web 各业务板块（「问数据」「数据 → 业务本体」「口径」「编排」「记录」）共享的能力底座，对外提供 CLI、交互式 TUI、Python/TypeScript SDK 与 MCP 无头协议接入。

---

## 一、 `packages/` 多包工程结构

```text
/
├── agentlab                      # 根级 CLI / TUI 一键启动器
├── agentlab.example.json         # 工作区声明式配置模板（支持随 Git 版本化）
├── pnpm-workspace.yaml           # 前端与 TypeScript SDK 工作区定义
├── packages/
│   ├── harness/                  # 【核心运行时包 `agentlab-harness`】十大正交器官：
│   │   └── src/agentlab_harness/
│   │       ├── config/           # 1. 工作区配置发现与 `.agentlab/{calibers,catalog,ontology,workflows}` 双向同步
│   │       ├── bus/              # 2. 类型化 Pub/Sub 实时事件总线与历史回放
│   │       ├── permission/       # 3. 统一 `allow / ask / deny` 权限策略与跨端交互门禁
│   │       ├── diagnostics/      # 4. 认知与因果 LSP（目录 SQL 检查、空区间假 0 探测、口径等价证明、伪归因拦截）
│   │       ├── tool/             # 5. 六大领域一等工具包（数据源、数据目录、口径账本、本体拓扑、确定性分析与归因、工作流固化）
│   │       ├── agent/            # 6. 多模式主循环（`governed / explore / architect`）与核查/调查子 Agent（含 `@investigator`）
│   │       ├── session/          # 7. 持久化会话、实时证据台账（`Q / A / M / AT`）、会话分叉与一键固化受管 DAG
│   │       ├── snapshot/         # 8. SHA-256 内容寻址封存、清单防篡改核验与离线 `bundle.html` / `proof.json`
│   │       ├── attribution/      # 9. 对象—关系—事件四步漏斗自主归因与跨源多跳对照组富集引擎
│   │       ├── server/           # 10a. Headless Daemon（`/api/harness/*` REST + SSE）及 `/api/mcp` 扩展
│   │       └── cli/              # 10b. `agentlab` 命令行工具集
│   ├── sdk-py/                   # 【Python SDK `agentlab-sdk`】支持远程守护进程与零端口进程内嵌入模式
│   ├── sdk-ts/                   # 【TypeScript SDK `@agentlab/sdk`】供 Web 与外部 TS Agent 共用
│   ├── tui/                      # 【终端交互界面 `agentlab-tui`】实时流、认知诊断、证据下钻与交互审批
│   └── web/                      # 【Web 业务板块同构归位说明】对应 `frontend/` 下问数据、数据（业务本体）、口径、编排与记录
└── backend/app/harness/          # 与既有 FastAPI 主服务无缝挂载的桥接层
```

---

## 二、 快速上手（CLI 与交互式 TUI）

### 1. 初始化声明式工作区
```bash
./agentlab init --name my-data-workspace
```
自动在当前目录生成 `agentlab.json` 与 `.agentlab/{calibers,catalog,ontology,workflows}`，支持放置 OSI JSON / dbt MetricFlow YAML 口径、本体关系与固化工作流。

### 2. 启动终端交互式 TUI（零端口即开即用，或连守护进程）
```bash
./agentlab tui -m governed
```
内置斜杠命令：
- `/mode <governed|explore|architect>`：切换受管出具、探索直查或编排架构模式
- `/evidence [Q1|AT1]`：查看证据台账或下钻检验具体编号的 SQL、SHA-256、单元格与归因树快照
- `/investigator [metric_key]`：启动 `@investigator` 执行四步漏斗自主异动归因与对象关系多跳下钻
- `/ontology`：检视当前已确认本体关系、事件绑定、指标因果图谱及待审阅候选
- `/blind`：启动 `@blind-recompute` 双盲独立复算，并用 `sql_semantics` 做 AST 语义等价对账
- `/adversary`：启动 `@adversary` 反方审稿人挑刺核查漏筛条件与空区间假 0
- `/solidify <名称>`：**方案 3A 双核协同**——将当前会话已查实证据（含归因漏斗查询）一键编译固化为带受控口径卡与三档出具契约的 DAG 工作流
- `/verify` / `/bundle report.bundle.html`：核验 SHA-256 封存完整性并导出离线零依赖浏览器自核验报告

### 3. 无头单次执行与 CI 管道封存
```bash
./agentlab run "核查各区域实付销售额汇总" \
  --mode governed \
  --solidify "区域实付日报" \
  --bundle ./daily-report.bundle.html \
  --proof ./daily-report.proof.json \
  --json
```

### 4. 静态认知诊断与口径等价证明命令
```bash
./agentlab catalog check-sql <数据源名> "SELECT SUM(amount) FROM orders"
./agentlab caliber prove "SELECT SUM(amount) FROM orders WHERE status = 'paid'" --metric paid_gmv
./agentlab caliber export --format metricflow_yaml
```

### 5. 本体拓扑自动发现与一键异动归因命令
```bash
./agentlab ontology inspect
./agentlab ontology discover
./agentlab ontology review --subject entity --key store --kind relation --item-id <item_id> --status confirmed
./agentlab attribute paid_gmv --mode governed --hops 2 --json
```

---

## 三、 对象—关系—事件自主归因层

### 1. 模型辅助发现、只读 SQL 探针与人工确认闭环
归因层复用语义层的统一本体（`CanonicalEntity`）与指标账本（`SemanticMetric`），通过 `ontology_discover` 自动扫描已同步数据源目录与现有指标定义，生成三类 `proposed` 候选并自动附加实测只读 SQL 探针证据（`probe_evidence`）：
- **对象关系拓扑（`relations`）**：实测关联命中率、双侧基数（`1:1 / N:1 / 1:N / M:N`）与一对多膨胀风险（`fanout_risk`）。
- **离散事件流绑定（`event_bindings`）**：识别时间戳、实体关联键与事件类型列，自动剔除脱敏（PII）字段并采样高频事件分布。
- **指标因子分解与上游驱动边（`SemanticMetric.links`）**：校验乘法或比率因子分解的算术闭合残差（`closure_max_rel_err`），标记跨源领先滞后驱动指标（`upstream_driver`）。

在 `governed` 受管模式下，所有 `proposed` 候选必须经人工确认（`confirmed / verified`）后方可参与多跳归因与正式出具；`explore` 探索模式允许临时沿着待确认候选下钻，但强制标注未确认拓扑提示。

### 2. 四步确定性漏斗与因果措辞门禁
`attribution_investigate` 与 `@investigator` 按确定性漏斗逐层收敛并封存 `AT1..ATn` 归因树工件：
- **L0 异动门禁（`analysis_baseline`）**：基于 `1.4826 * MAD` 稳健基线与未完结周期保护拦截正常波动，避免无意义重型多跳查询；常规按日趋势查询在发现显著异动时也会推送轻量 `anomaly.detected` 下钻建议。
- **L1 指标因子分解（`analysis_decompose`）**：沿已确认因子 DAG 执行对数均值迪氏指数（LMDI）或比率拆解，剪枝贡献微弱的健康分支，锁定主责叶子指标。
- **L2 多维实体定位（`analysis_rca`）**：按解释力与惊奇度锁定异常实体组（`S_anom`），并切分同周期健康对照组（`S_ctrl`）。
- **L3 跨源 1–2 跳穿透与对照组事件富集（`analysis_differ` / `analysis_cochange`）**：同源采用内联只读 `WITH` CTE，跨源通过有界实体集合与 `CanonicalEntity.translate_entity_value` 编码翻译下推；对离散事件按去重实体数构造 `2x2` 列联表执行 Fisher 精确检验与 Holm 步进多重检验校正，自动剪除全量同步发生的背景噪声事件（`pruned_background_events`，如全站例行促销或海报更换），仅对显著富集事件拉取脱敏样本行。
- **L4 归因树封存与伪归因拦截**：认知 LSP 的 `attribution.spurious_event_claim` 与 `attribution.unconfirmed_topology_claim` 规则会确定性拦截将被排除背景噪声事件当作异动原因、或将未确认候选关系当作既定事实的叙述，并触发重修闭环。

---

## 四、 Python SDK 与 MCP 外部 Agent 接入

### Python SDK（支持零端口 `embedded()` 或远程 URL）
```python
from agentlab_sdk import AsyncHarnessClient

async with AsyncHarnessClient.embedded() as client:
    discovered = await client.discover_ontology()
    session = await client.create_session(mode="governed")
    attr = await client.attribute(session["id"], "paid_gmv", max_object_hops=2)
    turn = await client.run_turn(session["id"], "@investigator 归因 paid_gmv 异动")
    blind = await client.run_subagent(session["id"], "blind-recompute")
    wf = await client.solidify(session["id"], name="实付异动归因受管流")
    verified = await client.verify(session["id"])
```

### MCP 外部 Agent 证据闭环原语（`POST /api/mcp`）
外部 Agent（如 Claude Code、Cursor、Codex）接入 `/api/mcp` 后可直接调用：
- `harness_open_session`
- `harness_query_grounded`（返回 `Q1` 快照句柄、引用提示 `[[v:Q1.r0.col]]` 与认知 LSP 诊断）
- `harness_prove_caliber`（形式化 AST 等价证明）
- `harness_ontology_inspect` / `harness_ontology_discover`（检视与自动发现对象关系、事件流与因子拓扑）
- `harness_attribution_investigate`（执行 L0–L3 四步漏斗跨源归因并返回封存的 `ATn` 归因树与引用句柄）
- `harness_verify_draft`（拦截裸数字、未绑定判断词与伪归因结论，返回三档出具判定与重修指令）
- `harness_solidify_workflow`
- `harness_verify_seal`
