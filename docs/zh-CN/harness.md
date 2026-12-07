[English](../en/harness.md) | 简体中文

# Full Harness 架构与使用指南

AgentLab 在 `feat/full-harness` 分支上提供了类 OpenCode 的 **Client-Server 多端同构全功能 Harness**，围绕**「数据来源可依；语义、追溯可查」**将编排工作流、可验证数字、受管口径与数据目录统一封装为可嵌入、可终端交互、可跨协议调用的确定性运行时。

---

## 一、 `packages/` 多包工程结构

```text
/
├── agentlab                      # 根级 CLI / TUI 一键启动器
├── agentlab.example.json         # 工作区声明式配置模板（支持随 Git 版本化）
├── pnpm-workspace.yaml           # 前端与 TypeScript SDK 工作区定义
├── packages/
│   ├── harness/                  # 【核心运行时包 `agentlab-harness`】九大正交器官：
│   │   └── src/agentlab_harness/
│   │       ├── config/           # 1. 工作区配置发现与 `.agentlab/{calibers,catalog,workflows}` 双向同步
│   │       ├── bus/              # 2. 类型化 Pub/Sub 实时事件总线与历史回放
│   │       ├── permission/       # 3. 统一 `allow / ask / deny` 权限策略与跨端交互门禁
│   │       ├── diagnostics/      # 4. 认知与数据 LSP（7 类目录 SQL 检查、空区间假 0 探测、口径等价证明、数字回指自愈）
│   │       ├── tool/             # 5. 五大领域一等工具包（数据源、数据目录、口径账本、确定性分析、工作流编排与固化）
│   │       ├── agent/            # 6. 多模式主循环（`governed / explore / architect`）与专职核查子 Agent
│   │       ├── session/          # 7. 持久化会话、实时证据台账（`Q / A / M`）、会话分叉与一键固化受管 DAG
│   │       ├── snapshot/         # 8. SHA-256 内容寻址封存、清单防篡改核验与离线 `bundle.html` / `proof.json`
│   │       ├── server/           # 9a. Headless Daemon（`/api/harness/*` REST + SSE）及 `/api/mcp` 扩展
│   │       └── cli/              # 9b. `agentlab` 命令行工具集
│   ├── sdk-py/                   # 【Python SDK `agentlab-sdk`】支持远程守护进程与零端口进程内嵌入模式
│   ├── sdk-ts/                   # 【TypeScript SDK `@agentlab/sdk`】供 Web 与外部 TS Agent 共用
│   ├── tui/                      # 【终端交互界面 `agentlab-tui`】实时流、认知诊断、证据下钻与交互审批
│   └── web/                      # 【Web 工作台说明】对应 `frontend/src/pages/harness/HarnessPage.tsx`（路由 `/harness`）
└── backend/app/harness/          # 与既有 FastAPI 主服务无缝挂载的桥接层
```

---

## 二、 快速上手（CLI 与交互式 TUI）

### 1. 初始化声明式工作区
```bash
./agentlab init --name my-data-workspace
```
自动在当前目录生成 `agentlab.json` 与 `.agentlab/{calibers,catalog,workflows}`，支持放置 OSI JSON / dbt MetricFlow YAML 口径与固化工作流。

### 2. 启动终端交互式 TUI（零端口即开即用，或连守护进程）
```bash
./agentlab tui -m governed
```
内置斜杠命令：
- `/mode <governed|explore|architect>`：切换受管出具、探索直查或编排架构模式
- `/evidence [Q1]`：查看证据台账或下钻检验具体编号的 SQL、SHA-256 与单元格快照
- `/blind`：启动 `@blind-recompute` 双盲独立复算，并用 `sql_semantics` 做 AST 语义等价对账
- `/adversary`：启动 `@adversary` 反方审稿人挑刺核查漏筛条件与空区间假 0
- `/solidify <名称>`：**方案 3A 双核协同**——将当前会话已查实证据一键编译固化为带受控口径卡与三档出具契约的 DAG 工作流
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

---

## 三、 Python SDK 与 MCP 外部 Agent 接入

### Python SDK（支持零端口 `embedded()` 或远程 URL）
```python
from agentlab_sdk import AsyncHarnessClient

async with AsyncHarnessClient.embedded() as client:
    session = await client.create_session(mode="governed")
    turn = await client.run_turn(session["id"], "查询实付订单汇总")
    blind = await client.run_subagent(session["id"], "blind-recompute")
    wf = await client.solidify(session["id"], name="实付日报受管流")
    verified = await client.verify(session["id"])
```

### MCP 外部 Agent 证据闭环原语（`POST /api/mcp`）
外部 Agent（如 Claude Code、Cursor、Codex）接入 `/api/mcp` 后可直接调用：
- `harness_open_session`
- `harness_query_grounded`（返回 `Q1` 快照句柄、引用提示 `[[v:Q1.r0.col]]` 与认知 LSP 诊断）
- `harness_prove_caliber`（形式化 AST 等价证明）
- `harness_verify_draft`（拦截裸数字与未绑定判断词，返回三档出具判定与重修指令）
- `harness_solidify_workflow`
- `harness_verify_seal`
