"""AgentLab Full Harness Runtime (`agentlab_harness`).

OpenCode 式九大正交模块架构，面向「数据来源可依；语义、追溯可查」的全功能 Agent Harness：
- `config`      : 工作区声明式配置（`agentlab.json` 与 `.agentlab/` 目录双向同步）
- `bus`         : 类型化实时事件总线（Pub/Sub + 会话级历史回放）
- `permission`  : 统一 `allow / ask / deny` 权限策略与跨端交互门禁
- `diagnostics` : 认知与语义 LSP（7 类目录 SQL 检查、空区间假 0 探测、口径等价证明、数字回指与三档出具自愈）
- `tool`        : 五大一等领域工具集（数据源、数据目录、口径账本、确定性分析、工作流编排）
- `agent`       : 多模式主循环（`explore / governed / architect`）与专职核查子 Agent（`@blind-recompute / @adversary / @cataloger`）
- `session`     : 持久会话状态机、实时证据台账（`Q / A / M / K`）、分叉续跑与一键固化受管 DAG 工作流
- `snapshot`    : SHA-256 内容寻址封存、事件清单防篡改核验与离线自包含验真包（`bundle.html` / `proof.json`）
- `server` / `cli` : Headless Daemon（REST + SSE + MCP）与全功能命令行入口
"""
from __future__ import annotations

__version__ = "0.2.0"
