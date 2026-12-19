[English](../en/harness.md) | 简体中文

# Full Harness 架构、外部 API 与跨项目嵌入指南

AgentLab 提供了一套完整形态的 **无头可嵌入 Full Harness 框架**，围绕**「数据来源可依；语义、追溯可查」**将受管取数、认知与因果 LSP 诊断、对象—关系—事件自主归因、DAG 固化编排与 SHA-256 防篡改封存统一封装为确定性运行时：
- **对内**：无缝融入 Web 业务工作台（「问数据」「数据 → 业务本体」「口径」「编排」「记录」「设置 → 访问密钥 / 运行环境」），不增加割裂页面；
- **对外**：提供完整的开放协议网关（REST + SSE、OpenAI 兼容 `/api/v1/*`、MCP Streamable HTTP & `mcp-stdio`、A2A、HMAC-SHA256 出站 Webhook）与访问密钥作用域门禁；
- **跨项目复用**：支持通过顶层 `Harness`、`create_harness_app()`、`mount_harness()` 与 `@harness.tool` / `@harness.hook` 将整套框架在 5 行代码内直接嵌入任意外部 Python / FastAPI / TypeScript 项目；面向「企业决策智能（Decision Intelligence）」主产品的无头决策治理扩展规范、垂直求解器沉淀指南与业务角色 UI 蓝图见 [企业决策智能扩展架构](./decision-intelligence.md)。

---

## 一、 十二大模块与 `packages/` 多包工程结构

```text
/
├── agentlab                      # 根级便携 CLI / TUI 启动器（自动探测虚拟环境与 Conda）
├── agentlab.example.json         # 工作区声明式配置模板（模型直连、权限、归因、Webhook）
├── examples/                     # 四套可运行跨项目集成示例（嵌入式 Python / FastAPI / TS / MCP）
├── packages/
│   ├── harness/                  # 【核心运行时包 `agentlab-harness`】
│   │   └── src/agentlab_harness/
│   │       ├── config/           # 1. 工作区配置发现与 `.agentlab/{calibers,catalog,ontology,workflows}` 双向同步
│   │       ├── bus/              # 2. 类型化 Pub/Sub 实时事件总线、历史回放与本地监听器 `bus.on()`
│   │       ├── permission/       # 3. `allow / ask / deny` 权限策略、通配符匹配与跨会话隔离交互门禁
│   │       ├── diagnostics/      # 4. 认知与因果 LSP（目录 7 类 SQL 检查、假 0 探测、口径等价证明、伪归因拦截）
│   │       ├── tool/             # 5. 全领域一等工具集（数据源、目录、口径、本体、分析算子、工作流固化、直接调用）
│   │       ├── agent/            # 6. 多模式主循环（`governed / explore / architect`，支持流式 Token）与 4 类专职子 Agent
│   │       ├── session/          # 7. 持久化会话、证据台账（`Q / A / M / AT / T`）、压缩、导入导出、分叉与固化
│   │       ├── snapshot/         # 8. 原生标准 RunEvent 桥接、SHA-256 防篡改封存与 WebCrypto 自验真 `bundle.html` / `proof.json`
│   │       ├── attribution/      # 9. 对象—关系—事件 L0–L3 四步确定性漏斗归因与对照组噪声事件剪除
│   │       ├── webhooks/         # 10. 出站事件 Webhook 注册中心与 HMAC-SHA256 签名重试投递器
│   │       ├── plugin/           # 11. 可扩展 `ToolRegistry`（Python / HTTP 工具）与 `HookRegistry` 生命周期中间件
│   │       ├── runtime/          # 12. 嵌入式门面 `Harness`、`create_harness_app()` 与 `mount_harness()`
│   │       ├── server/           # REST/SSE Daemon（`/api/harness/*`）、OpenAI 兼容网关（`/api/v1/*`）与 MCP 桥接
│   │       └── cli/              # `agentlab` 命令行工具集（含 `doctor` / `mcp-stdio` / `scaffold`）
│   ├── sdk-py/                   # 【Python SDK `agentlab-sdk`】异步 + 同步双客户端、Bearer Key、自动重试、命名空间
│   ├── sdk-ts/                   # 【TypeScript SDK `@agentlab/sdk`】编译产出 ESM JS + `.d.ts`，支持 Node/Edge/Browser
│   ├── tui/                      # 【终端交互界面 `agentlab-tui`】流式输出、证据下钻、权限审批与 18+ 斜杠命令
│   └── web/                      # Web 业务板块同构归位说明
└── backend/app/harness/          # 与 FastAPI 主服务无缝挂载的桥接层
```

---

## 二、 在其他项目中快速复用（嵌入与挂载）

### 方式 1：Python 项目进程内直接嵌入（零端口）
```python
import asyncio
from agentlab_harness import Harness

async def main() -> None:
    async with Harness(
        workspace="./my_project",
        data_dir="./.harness_data",
        # 可直接声明外部 OpenAI / Anthropic / OpenAI 兼容端点，无需 Web UI 预配置
        model={
            "kind": "openai_compatible",
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-chat",
            "api_key_env": "DEEPSEEK_API_KEY",
        },
    ) as harness:
        await harness.register_sqlite("sales", "./sales.sqlite")

        @harness.tool(description="查询 SKU 安全库存阈值", record_evidence=True)
        def sku_threshold(sku: str) -> dict:
            return {"sku": sku, "min_stock": 50}

        @harness.hook("on_seal")
        def audit_seal(payload: dict) -> None:
            print("Sealed:", payload["seal"]["manifest_hash"])

        turn = await harness.ask("核查 sales 中的有效订单汇总", mode="governed")
        verify = await harness.verify(turn["session_id"])
        print(turn["tier"], verify["ok"], turn["answer"])

asyncio.run(main())
```
完整可运行脚本见 [`examples/python-embedded/main.py`](../../examples/python-embedded/main.py)。

### 方式 2：挂载到已有 FastAPI 项目或启动独立 Headless 微服务
```python
from fastapi import FastAPI
from agentlab_harness import Harness, create_harness_app, mount_harness

# A. 一行创建带 Bearer Key 鉴权的独立 Headless Harness ASGI 服务
standalone_app = create_harness_app(
    workspace="./my_project",
    data_dir="./.harness_data",
    api_keys=["sk-my-service-secret"],
    include_openai_compat=True,
    include_mcp=True,
    include_a2a=True,
)

# B. 或挂载到你现有的 FastAPI 服务
app = FastAPI()
harness = Harness(data_dir="./.harness_data", api_keys=["sk-my-service-secret"])
mount_harness(app, harness=harness, api_keys=["sk-my-service-secret"], include_openai_compat=True)
```
完整示例见 [`examples/fastapi-plugin/app.py`](../../examples/fastapi-plugin/app.py)。

### 方式 3：脚手架一键生成外部项目模板
```bash
./agentlab scaffold ./my-analytics-agent --lang python
./agentlab scaffold ./my-ts-consumer --lang ts
```

---

## 三、 外部 API 与开放协议生态

开启登录后，在 **设置 → 访问密钥** 创建服务账号或个人访问密钥（`Authorization: Bearer agl_...`），按需勾选以下作用域：
- `harness.read`：读取 Harness 状态、能力、会话、证据台账、工具、数据源摘要、口径、本体、Webhook 与 SHA-256 封存核验/证明包；
- `harness.run`：发起轮次、受管查数、执行工具、子 Agent 核查、异动归因、固化工作流、会话压缩/导入与 Webhook 管理；
- `protocols.use`：调用 OpenAI 兼容协议（`/api/v1/*`）、MCP（`/api/mcp`）与 A2A（`/api/a2a`）。

### 1. OpenAI Chat Completions 兼容网关（`/api/v1/*`）
支持 `GET /api/v1/models` 与 `POST /api/v1/chat/completions`（含 `stream: true` 标准 SSE `[DONE]`），可用任意 OpenAI SDK / LangChain / Dify 直连：
- 虚拟模型：`agentlab-harness-governed`、`agentlab-harness-explore`、`agentlab-harness-architect`、`agentlab-harness-investigator`；
- 返回体附加 `x_agentlab`（`session_id`、`run_id`、`tier`、`manifest_hash`、`verify_url`、`proof_url`、`bundle_url`），响应头附加 `X-Harness-Session-Id` / `X-Harness-Tier`。

### 2. Full Harness REST + SSE（`/api/harness/*`）
- 自省与状态：`GET /api/harness/status`、`GET /api/harness/capabilities`
- 会话全生命周期：`POST/GET /sessions`、`GET/PATCH/DELETE /sessions/{id}`、`POST /fork | /cancel | /compact | /turns | /query | /tools/{name} | /subagents/{name} | /attribute | /solidify`、`GET /events | /evidence | /export | /verify | /bundle.html | /proof.json`、`POST /sessions/import`
- 运行级验真：`GET /api/harness/runs/{run_id}/verify | /proof.json | /bundle.html`
- 工具、数据源、口径、工作流、本体与诊断：`GET /tools`、`GET /permissions`、`GET/POST /datasources`、`GET /calibers`、`POST /calibers/prove`、`GET /calibers/export`、`GET /workflows`、`POST /workflows/{id}/lint | /run`、`GET /ontology`、`POST /ontology/discover | /review`、`POST /diagnostics/sql | /draft`
- 出站事件 Webhook：`GET/POST /api/harness/webhooks`、`DELETE /webhooks/{id}`、`GET /webhooks/{id}/deliveries`（带 `X-AgentLab-Signature: sha256=<hmac>` 签名头与自动退避重试）

### 3. MCP（Streamable HTTP & `mcp-stdio`）与 A2A
- **MCP HTTP**：`POST/GET /api/mcp`（含 15 个 `harness_*` 证据闭环工具、4 个受管工作流 Prompt 模板 `prompts/list|get`、以及 `agentlab://harness/status` 与 `agentlab://harness/ontology` 资源）；
- **MCP stdio**：运行 `./agentlab mcp-stdio`（同时兼容 `Content-Length` 与 NDJSON 帧格式，配置示例见 [`examples/mcp-client-config.json`](../../examples/mcp-client-config.json)）；
- **A2A**：`GET /.well-known/agent.json`、`POST /api/a2a` 原生暴露 `harness:governed`、`harness:explore`、`harness:attribute`、`harness:verify` 四项协作技能。

---

## 四、 Python SDK、TypeScript SDK、CLI 与 TUI

### Python SDK（异步 `AsyncHarnessClient` + 同步 `HarnessClient`）
```python
from agentlab_sdk import HarnessClient

with HarnessClient("http://127.0.0.1:8000", api_key="agl_...") as client:
    turn = client.ask("核查最近一月各区域实付营收", mode="governed")
    seal = client.verify(turn["session_id"])
    print(turn["tier"], seal["ok"])
```

### TypeScript SDK（`@agentlab/sdk`）
已配置 `pnpm --dir packages/sdk-ts build` 输出编译后的 `dist/index.js` + `dist/index.d.ts`，支持在外部 Node.js 18+ / Edge / 浏览器项目中直接导入：
```ts
import { createHarnessClient } from '@agentlab/sdk'

const client = createHarnessClient({ baseUrl: 'http://127.0.0.1:8000', apiKey: process.env.AGENTLAB_API_KEY })
const turn = await client.ask('核查本月核心指标', { mode: 'governed' })
const seal = await client.sessions.verify(turn.session_id)
```

### CLI & TUI 常用命令
```bash
./agentlab doctor                                         # 环境与数据库/工具/口径一键自检
./agentlab init --name my-workspace                       # 初始化声明式 agentlab.json 与 .agentlab/
./agentlab workspace sync && ./agentlab workspace export  # .agentlab/{calibers,catalog,ontology,workflows} 双向同步
./agentlab run "核查订单总额" --mode governed --bundle ./out.html --proof ./out.json --json
./agentlab tui -m governed                                # 交互式终端界面（支持 /tools /datasources /calibers /compact /proof /verify 等）
./agentlab mcp-stdio                                      # 启动 stdio MCP Server 供 Claude Desktop / Cursor 接入
./agentlab serve --host 0.0.0.0 --port 8000               # 启动无头 Harness Daemon
```
