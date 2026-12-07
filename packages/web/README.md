# `@agentlab/web` — Web Studio & Harness Workbench

Web 客户端位于仓库根目录 [`frontend/`](../../frontend)，与 `packages/sdk-ts`、`packages/tui`、`packages/sdk-py` 同构消费 `packages/harness` 暴露的 Headless Harness Server API（`/api/harness/*`、`/api/mcp`、`/api/a2a`）。

主要工作台入口：
- `/harness`：全功能 Harness 会话工作台（`explore / governed / architect` 模式切换、实时认知 LSP 诊断、单元格证据下钻、专职子 Agent 核查、会话一键固化为受管 DAG 工作流、离线验真包封存导出）
- `/studio`：19 节点受限动态编排画布
- `/catalog`：数据目录事实审阅与剖析
- `/ledger/calibers`：受管口径账本与指标本体拓扑
