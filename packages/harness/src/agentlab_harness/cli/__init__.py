"""9b. `cli` — `agentlab` 全功能命令行入口（对标 `opencode` CLI）。

支持子命令：
- `agentlab` (无参数交互终端自动进入 TUI)
- `agentlab init`     : 在当前目录初始化 `agentlab.json` 与 `.agentlab/`
- `agentlab serve`    : 启动无头 Harness Daemon（REST + SSE + MCP + A2A）
- `agentlab run`      : 单次或续跑无头任务，支持自动固化工作流与导出离线 `bundle.html` / `proof.json`
- `agentlab tui`      : 启动终端交互界面
- `agentlab session`  : 会话列表、详情、分叉、防篡改核验与固化
- `agentlab catalog`  : 查看数据目录、静态检查 SQL 7 类算错数问题
- `agentlab caliber`  : 列出受管语义指标、证明 SQL 口径等价性、导出导入 OSI / dbt MetricFlow
- `agentlab workflow` : 列出编排图、执行 G1–G5 受管门禁检查
- `agentlab verify`   : 独立核验任意 `session_id` 或 `run_id` 的 SHA-256 封存完整性
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
from typing import Any

import click


def _bootstrap_paths() -> None:
    here = Path(__file__).resolve()
    if len(here.parents) > 4:
        repo_root = here.parents[4]
        for candidate in (
            repo_root / "packages" / "harness" / "src",
            repo_root / "packages" / "sdk-py" / "src",
            repo_root / "packages" / "tui" / "src",
            repo_root / "backend",
        ):
            p = str(candidate)
            if candidate.is_dir() and p not in sys.path:
                sys.path.insert(0, p)


_bootstrap_paths()


def _resolve_conn(ctx: click.Context | None, server: str | None, api_key: str | None = None) -> tuple[str | None, str | None]:
    import os

    obj = (ctx.obj if ctx and isinstance(ctx.obj, dict) else {}) or {}
    eff_server = server or obj.get("server") or os.environ.get("AGENTLAB_SERVER") or None
    eff_key = api_key or obj.get("api_key") or os.environ.get("AGENTLAB_API_KEY") or None
    return eff_server, eff_key


async def _get_sdk_client(server: str | None, api_key: str | None = None) -> Any:
    from agentlab_sdk import AsyncHarnessClient

    cur_ctx = click.get_current_context(silent=True)
    ctx_obj = (cur_ctx.obj if cur_ctx is not None and isinstance(cur_ctx.obj, dict) else {}) or {}
    server = server or ctx_obj.get("server") or os.environ.get("AGENTLAB_SERVER")
    api_key = api_key or ctx_obj.get("api_key") or os.environ.get("AGENTLAB_API_KEY")

    if server:
        return AsyncHarnessClient(server, api_key=api_key)
    probe = AsyncHarnessClient("http://127.0.0.1:8000", api_key=api_key, timeout=1.2, max_retries=0)
    try:
        await probe.status()
        await probe.aclose()
        return AsyncHarnessClient("http://127.0.0.1:8000", api_key=api_key)
    except Exception:  # noqa: BLE001
        await probe.aclose()
        from app.db.base import init_db

        await init_db()
        return AsyncHarnessClient.embedded(api_key=api_key)


@click.group(invoke_without_command=True)
@click.option("--server", envvar="AGENTLAB_SERVER", default=None, help="连接指定的 Harness Server 地址（未指定则自动探测本地或启用嵌入式引擎）")
@click.option("--api-key", envvar="AGENTLAB_API_KEY", default=None, help="访问密钥（Authorization: Bearer agl_...）")
@click.option("-m", "--mode", type=click.Choice(["explore", "governed", "architect"]), default="governed", help="默认会话模式")
@click.option("-s", "--session", "session_id", default=None, help="续跑指定的会话 ID")
@click.version_option("0.2.0", prog_name="agentlab")
@click.pass_context
def cli(ctx: click.Context, server: str | None, api_key: str | None, mode: str, session_id: str | None) -> None:
    """AgentLab Full Harness — 数据来源可依；语义、追溯可查的 Agent 运行时与编排工具。"""
    ctx.ensure_object(dict)
    ctx.obj["server"] = server
    ctx.obj["api_key"] = api_key
    ctx.obj["mode"] = mode
    ctx.obj["session_id"] = session_id
    if ctx.invoked_subcommand is None:
        if sys.stdin.isatty():
            from agentlab_tui import run_tui

            run_tui(server_url=server, api_key=api_key, mode=mode, session_id=session_id)  # type: ignore[arg-type]
        else:
            click.echo(ctx.get_help())


@cli.command("init")
@click.option("--dir", "directory", default=".", help="目标工作区目录")
@click.option("--name", default=None, help="工作区名称")
@click.option("--overwrite", is_flag=True, help="覆盖已存在的 agentlab.json")
def cmd_init(directory: str, name: str | None, overwrite: bool) -> None:
    """初始化工作区声明式配置 `agentlab.json` 与 `.agentlab/` 目录。"""
    from agentlab_harness.config import init_workspace

    res = init_workspace(directory, name=name, overwrite=overwrite)
    click.echo(json.dumps(res, ensure_ascii=False, indent=2))


@cli.command("serve")
@click.option("--host", default="127.0.0.1", show_default=True, help="监听地址")
@click.option("--port", default=8000, show_default=True, type=int, help="监听端口")
@click.option("--reload", is_flag=True, help="开发热重载模式")
def cmd_serve(host: str, port: int, reload: bool) -> None:
    """启动无头 Harness Daemon（托管 REST/SSE、MCP Server 与 A2A）。"""
    from agentlab_harness.server import serve_daemon

    serve_daemon(host=host, port=port, reload=reload)


@cli.command("tui")
@click.option("--server", default=None, help="连接远端或本地 Harness Server URL")
@click.option("--api-key", default=None, help="访问密钥（agl_...）")
@click.option("-m", "--mode", type=click.Choice(["explore", "governed", "architect"]), default="governed")
@click.option("-s", "--session", "session_id", default=None, help="恢复已有会话 ID")
@click.pass_context
def cmd_tui(ctx: click.Context, server: str | None, api_key: str | None, mode: str, session_id: str | None) -> None:
    """启动终端交互式 Harness 界面（类似 OpenCode TUI）。"""
    from agentlab_tui import run_tui

    eff_server, eff_key = _resolve_conn(ctx, server, api_key)
    run_tui(server_url=eff_server, api_key=eff_key, mode=mode, session_id=session_id)  # type: ignore[arg-type]


@cli.command("status")
@click.option("--server", default=None, help="连接远端或本地 Harness Server URL")
@click.option("--api-key", default=None, help="访问密钥（agl_...）")
@click.pass_context
def cmd_status(ctx: click.Context, server: str | None, api_key: str | None) -> None:
    """查看 Harness 运行时状态、工作区配置、可用工具与开放协议入口。"""
    eff_server, eff_key = _resolve_conn(ctx, server, api_key)

    async def _go() -> None:
        client = await _get_sdk_client(eff_server, eff_key)
        try:
            st = await client.status()
            click.echo(json.dumps(st, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@cli.command("doctor")
@click.option("--server", default=None, help="可选：检测远端 Harness Server 连通性")
@click.option("--api-key", default=None, help="可选：访问密钥（agl_...）")
@click.pass_context
def cmd_doctor(ctx: click.Context, server: str | None, api_key: str | None) -> None:
    """一键环境自检：Python 版本、工作区配置、数据库、数据源、受管口径与协议就绪状态。"""
    import platform

    eff_server, eff_key = _resolve_conn(ctx, server, api_key)

    async def _go() -> None:
        from agentlab_harness.config import load_config
        from app.core.config import settings
        from app.db.base import init_db

        cfg, ws_root, cfg_path = load_config()
        report: dict[str, Any] = {
            "ok": True,
            "python": platform.python_version(),
            "workspace_root": str(ws_root),
            "config_file": str(cfg_path) if cfg_path else None,
            "data_dir": str(settings.data_dir),
            "checks": [],
        }
        try:
            await init_db()
            client = await _get_sdk_client(eff_server, eff_key)
            try:
                st = await client.status()
                ds_list = await client.list_datasources()
                cals = await client.list_calibers()
                tools = await client.list_tools()
                report["checks"].append({"name": "runtime", "ok": True, "version": st.get("version"), "tools": len(tools)})
                report["checks"].append({"name": "datasources", "ok": True, "count": len(ds_list)})
                report["checks"].append({"name": "calibers", "ok": True, "metrics": len(cals.get("metrics") or [])})
                report["checks"].append(
                    {
                        "name": "model_config",
                        "ok": True,
                        "kind": cfg.model.kind or "db_or_mock",
                        "model": cfg.model.model,
                        "base_url": cfg.model.base_url,
                    }
                )
            finally:
                await client.aclose()
        except Exception as exc:  # noqa: BLE001
            report["ok"] = False
            report["checks"].append({"name": "runtime", "ok": False, "error": str(exc)})

        click.echo(json.dumps(report, ensure_ascii=False, indent=2))
        if not report["ok"]:
            sys.exit(1)

    asyncio.run(_go())


@cli.command("mcp-stdio")
def cmd_mcp_stdio() -> None:
    """以标准输入/输出（stdio）启动 MCP JSON-RPC 2.0 服务端（兼容 Claude Desktop / Cursor / Windsurf / Cline）。"""

    async def _serve_stdio() -> None:
        from app.api.mcp_server import _dispatch_one
        from app.db.base import init_db

        await init_db()
        session_id: str | None = None
        stdin = sys.stdin.buffer
        stdout = sys.stdout.buffer

        while True:
            raw_line = await asyncio.to_thread(stdin.readline)
            if not raw_line:
                break
            stripped = raw_line.strip()
            if not stripped:
                continue

            # 同时支持 LSP Content-Length 帧格式与 NDJSON 行帧格式
            if stripped.lower().startswith(b"content-length:"):
                content_len = int(stripped.split(b":", 1)[1].strip())
                while True:
                    hdr = await asyncio.to_thread(stdin.readline)
                    if not hdr or hdr in (b"\r\n", b"\n"):
                        break
                body_bytes = await asyncio.to_thread(stdin.read, content_len)
                use_lsp_frame = True
            else:
                body_bytes = stripped
                use_lsp_frame = False

            try:
                payload = json.loads(body_bytes.decode("utf-8"))
            except Exception as exc:  # noqa: BLE001
                err_resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
                out_bytes = (json.dumps(err_resp, ensure_ascii=False) + "\n").encode("utf-8")
                stdout.write(out_bytes)
                stdout.flush()
                continue

            if isinstance(payload, list):
                replies = []
                for item in payload:
                    rep, session_id = await _dispatch_one(item, session_id)
                    if rep is not None:
                        replies.append(rep)
                resp_obj: Any = replies if replies else None
            else:
                resp_obj, session_id = await _dispatch_one(payload, session_id)

            if resp_obj is None:
                continue
            encoded = json.dumps(resp_obj, ensure_ascii=False).encode("utf-8")
            if use_lsp_frame:
                stdout.write(f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii") + encoded)
            else:
                stdout.write(encoded + b"\n")
            stdout.flush()

    asyncio.run(_serve_stdio())


@cli.group("workspace")
def grp_workspace() -> None:
    """工作区声明式资产（agentlab.json 与 .agentlab/）双向同步。"""


@grp_workspace.command("sync")
@click.option("--dir", "directory", default=".", help="工作区目录")
@click.option("--server", default=None)
@click.option("--api-key", default=None)
@click.pass_context
def cmd_workspace_sync(ctx: click.Context, directory: str, server: str | None, api_key: str | None) -> None:
    """将工作区中的声明式数据源、口径、数据目录、本体与工作流同步至运行库。"""
    eff_server, eff_key = _resolve_conn(ctx, server, api_key)

    async def _go() -> None:
        client = await _get_sdk_client(eff_server, eff_key)
        try:
            res = await client.sync_workspace(directory)
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_workspace.command("export")
@click.option("--dir", "directory", default=".", help="目标工作区目录")
@click.option("--server", default=None)
@click.option("--api-key", default=None)
@click.pass_context
def cmd_workspace_export(ctx: click.Context, directory: str, server: str | None, api_key: str | None) -> None:
    """将运行库中的受管口径、数据目录、本体与固化工作流导出至 `.agentlab/`。"""
    eff_server, eff_key = _resolve_conn(ctx, server, api_key)

    async def _go() -> None:
        client = await _get_sdk_client(eff_server, eff_key)
        try:
            res = await client.export_workspace(directory)
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@cli.command("scaffold")
@click.argument("target_dir")
@click.option("--lang", type=click.Choice(["python", "ts"]), default="python", show_default=True, help="生成的外部集成模板语言")
def cmd_scaffold(target_dir: str, lang: str) -> None:
    """在指定目录快速生成可直接运行的外部项目集成脚手架（Python 嵌入式 / TypeScript SDK）。"""
    from agentlab_harness.config import init_workspace

    out_dir = Path(target_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    ws_info = init_workspace(out_dir, name=out_dir.name)
    created: list[str] = [ws_info["config_path"]]

    if lang == "python":
        main_py = out_dir / "main.py"
        main_py.write_text(
            '"""Minimal AgentLab Full Harness embedded project."""\n'
            "import asyncio\n"
            "from agentlab_harness import Harness\n\n\n"
            "async def main() -> None:\n"
            '    async with Harness(workspace=".", data_dir="./.harness_data") as harness:\n'
            '        @harness.tool(description="返回当前服务健康状态")\n'
            "        def service_health(service: str) -> dict:\n"
            '            return {"service": service, "status": "healthy"}\n\n'
            '        # 示例：await harness.register_sqlite("sales", "./sales.db")\n'
            '        turn = await harness.ask("列出当前已接入数据源与可用能力", mode="governed")\n'
            '        print("Tier:", turn["tier"])\n'
            '        print(turn["answer"])\n\n\n'
            'if __name__ == "__main__":\n'
            "    asyncio.run(main())\n",
            encoding="utf-8",
        )
        created.append(str(main_py))
    else:
        pkg_json = out_dir / "package.json"
        pkg_json.write_text(
            json.dumps(
                {
                    "name": out_dir.name,
                    "private": True,
                    "type": "module",
                    "scripts": {"start": "node --experimental-strip-types index.ts"},
                    "dependencies": {"@agentlab/sdk": "0.2.0"},
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        idx_ts = out_dir / "index.ts"
        idx_ts.write_text(
            "import { createHarnessClient } from '@agentlab/sdk'\n\n"
            "const client = createHarnessClient({\n"
            "  baseUrl: process.env.AGENTLAB_SERVER ?? 'http://127.0.0.1:8000',\n"
            "  apiKey: process.env.AGENTLAB_API_KEY,\n"
            "})\n\n"
            "const status = await client.status()\n"
            "console.log('Connected to AgentLab Harness', status.version)\n"
            "const turn = await client.ask('列出当前工作区的数据源与口径', { mode: 'governed' })\n"
            "console.log(`[${turn.tier}] ${turn.answer}`)\n",
            encoding="utf-8",
        )
        created.extend([str(pkg_json), str(idx_ts)])

    click.echo(json.dumps({"scaffolded": str(out_dir), "lang": lang, "files": created}, ensure_ascii=False, indent=2))


@cli.command("run")
@click.argument("prompt")
@click.option("--server", default=None, help="连接指定的 Harness Server URL")
@click.option("-m", "--mode", type=click.Choice(["explore", "governed", "architect"]), default="governed", show_default=True)
@click.option("-s", "--session", "session_id", default=None, help="在指定会话上续跑")
@click.option("-c", "--continue", "continue_last", is_flag=True, help="在最近一次会话上续跑")
@click.option("--solidify", "solidify_name", default=None, help="执行完成后将会话固化为指定名称的受管 DAG 工作流")
@click.option("--bundle", "bundle_path", default=None, help="导出自包含离线可验证 HTML 报告到指定文件路径")
@click.option("--proof", "proof_path", default=None, help="导出密码学 JSON 证据包到指定文件路径")
@click.option("--json", "as_json", is_flag=True, help="以结构化 JSON 输出完整轮次、诊断与封存元数据")
def cmd_run(
    prompt: str,
    server: str | None,
    mode: str,
    session_id: str | None,
    continue_last: bool,
    solidify_name: str | None,
    bundle_path: str | None,
    proof_path: str | None,
    as_json: bool,
) -> None:
    """无头运行一轮可追溯任务（适用于脚本、CI/CD、管道与自动化评测）。"""

    async def _go() -> None:
        client = await _get_sdk_client(server)
        try:
            sid = session_id
            if not sid and continue_last:
                recent = await client.list_sessions(limit=1)
                if recent:
                    sid = recent[0]["id"]
            if not sid:
                created = await client.create_session(mode=mode)  # type: ignore[arg-type]
                sid = created["id"]

            turn = await client.run_turn(sid, prompt, mode=mode)  # type: ignore[arg-type]
            solidified = None
            if solidify_name:
                solidified = await client.solidify(sid, name=solidify_name)
            if bundle_path:
                html_str = await client.export_bundle_html(sid)
                Path(bundle_path).resolve().write_text(html_str, encoding="utf-8")
            if proof_path:
                proof_obj = await client.export_proof_json(sid)
                Path(proof_path).resolve().write_text(
                    json.dumps(proof_obj, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )

            if as_json:
                out = {
                    "session_id": sid,
                    "turn": turn,
                    "solidified_workflow": solidified,
                    "bundle_path": str(Path(bundle_path).resolve()) if bundle_path else None,
                    "proof_path": str(Path(proof_path).resolve()) if proof_path else None,
                }
                click.echo(json.dumps(out, ensure_ascii=False, indent=2))
            else:
                seal = turn.get("seal") or {}
                click.echo(
                    f"[session={sid} | mode={turn.get('mode')} | tier={turn.get('tier')} | "
                    f"manifest={str(seal.get('manifest_hash') or '-')[:16]}]"
                )
                click.echo(turn.get("answer") or "")
                if solidified:
                    click.echo(f"\n[已固化受管工作流] {solidified['name']} (id={solidified['workflow_id']})")
                if bundle_path:
                    click.echo(f"[已导出离线可验证报告] {Path(bundle_path).resolve()}")
                if proof_path:
                    click.echo(f"[已导出密码学证据包] {Path(proof_path).resolve()}")
        finally:
            await client.aclose()

    asyncio.run(_go())


# ---------------------------------------------------------------------------
# `agentlab session ...`
# ---------------------------------------------------------------------------


@cli.group("session")
def grp_session() -> None:
    """管理 Harness 会话、分叉、证据与固化。"""


@grp_session.command("list")
@click.option("--server", default=None)
@click.option("--limit", default=20, type=int)
def cmd_session_list(server: str | None, limit: int) -> None:
    async def _go() -> None:
        client = await _get_sdk_client(server)
        try:
            items = await client.list_sessions(limit=limit)
            click.echo(json.dumps(items, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_session.command("show")
@click.argument("session_id")
@click.option("--server", default=None)
def cmd_session_show(session_id: str, server: str | None) -> None:
    async def _go() -> None:
        client = await _get_sdk_client(server)
        try:
            rec = await client.get_session(session_id)
            click.echo(json.dumps(rec, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_session.command("fork")
@click.argument("session_id")
@click.option("--title", default=None)
@click.option("--server", default=None)
def cmd_session_fork(session_id: str, title: str | None, server: str | None) -> None:
    async def _go() -> None:
        client = await _get_sdk_client(server)
        try:
            rec = await client.fork_session(session_id, title=title)
            click.echo(json.dumps({"id": rec["id"], "parent_session_id": rec["parent_session_id"], "title": rec["title"]}, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_session.command("solidify")
@click.argument("session_id")
@click.option("--name", required=True, help="生成的受管工作流名称")
@click.option("--description", default="", help="工作流描述")
@click.option("--server", default=None)
def cmd_session_solidify(session_id: str, name: str, description: str, server: str | None) -> None:
    async def _go() -> None:
        client = await _get_sdk_client(server)
        try:
            res = await client.solidify(session_id, name=name, description=description)
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_session.command("delete")
@click.argument("session_id")
@click.option("--server", default=None)
def cmd_session_delete(session_id: str, server: str | None) -> None:
    async def _go() -> None:
        client = await _get_sdk_client(server)
        try:
            res = await client.delete_session(session_id)
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_session.command("compact")
@click.argument("session_id")
@click.option("--keep", "keep_recent", default=4, show_default=True, type=int, help="保留最近几轮原文")
@click.option("--server", default=None)
def cmd_session_compact(session_id: str, keep_recent: int, server: str | None) -> None:
    async def _go() -> None:
        client = await _get_sdk_client(server)
        try:
            res = await client.compact_session(session_id, keep_recent=keep_recent)
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_session.command("export")
@click.argument("session_id")
@click.option("-o", "--output", default=None, help="导出归档 JSON 文件路径（留空打印至 stdout）")
@click.option("--server", default=None)
def cmd_session_export(session_id: str, output: str | None, server: str | None) -> None:
    async def _go() -> None:
        client = await _get_sdk_client(server)
        try:
            archive = await client.export_session(session_id)
            text = json.dumps(archive, ensure_ascii=False, indent=2) + "\n"
            if output:
                Path(output).resolve().write_text(text, encoding="utf-8")
                click.echo(json.dumps({"exported": str(Path(output).resolve()), "session_id": session_id}, ensure_ascii=False))
            else:
                click.echo(text)
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_session.command("import")
@click.argument("archive_path")
@click.option("--preserve-id", is_flag=True, help="保留原会话 ID")
@click.option("--server", default=None)
def cmd_session_import(archive_path: str, preserve_id: bool, server: str | None) -> None:
    async def _go() -> None:
        archive = json.loads(Path(archive_path).read_text(encoding="utf-8"))
        client = await _get_sdk_client(server)
        try:
            rec = await client.import_session(archive, preserve_id=preserve_id)
            click.echo(json.dumps({"id": rec["id"], "title": rec.get("title"), "evidence_count": len(rec.get("evidence_catalog") or {})}, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_session.command("evidence")
@click.argument("session_id")
@click.argument("alias", required=False)
@click.option("--server", default=None)
def cmd_session_evidence(session_id: str, alias: str | None, server: str | None) -> None:
    async def _go() -> None:
        client = await _get_sdk_client(server)
        try:
            res = await (client.get_evidence(session_id, alias) if alias else client.list_evidence(session_id))
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


# ---------------------------------------------------------------------------
# `agentlab datasource ...`
# ---------------------------------------------------------------------------


@cli.group("datasource")
def grp_datasource() -> None:
    """管理工作区数据源并执行受管只读查询。"""


@grp_datasource.command("list")
@click.option("--server", default=None)
def cmd_datasource_list(server: str | None) -> None:
    async def _go() -> None:
        client = await _get_sdk_client(server)
        try:
            items = await client.list_datasources()
            click.echo(json.dumps(items, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_datasource.command("add")
@click.argument("name")
@click.option("--kind", default="sqlite", show_default=True)
@click.option("--database", default="", help="SQLite 文件路径或数据库名")
@click.option("--host", default=None)
@click.option("--port", default=None, type=int)
@click.option("--username", default=None)
@click.option("--password", default=None)
@click.option("--description", default="")
@click.option("--server", default=None)
def cmd_datasource_add(
    name: str,
    kind: str,
    database: str,
    host: str | None,
    port: int | None,
    username: str | None,
    password: str | None,
    description: str,
    server: str | None,
) -> None:
    async def _go() -> None:
        db_val = str(Path(database).resolve()) if kind == "sqlite" and database else database
        client = await _get_sdk_client(server)
        try:
            res = await client.create_datasource(
                name,
                kind=kind,
                database=db_val,
                host=host,
                port=port,
                username=username,
                password=password,
                description=description,
            )
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_datasource.command("query")
@click.argument("datasource")
@click.argument("sql")
@click.option("-s", "--session", "session_id", default=None, help="关联会话 ID（留空自动创建）")
@click.option("--server", default=None)
def cmd_datasource_query(datasource: str, sql: str, session_id: str | None, server: str | None) -> None:
    async def _go() -> None:
        client = await _get_sdk_client(server)
        try:
            sid = session_id or (await client.create_session(title=f"Query {datasource}"))["id"]
            res = await client.query(sid, datasource, sql)
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


# ---------------------------------------------------------------------------
# `agentlab catalog ...`
# ---------------------------------------------------------------------------


@cli.group("catalog")
def grp_catalog() -> None:
    """检查数据目录事实与 SQL 7 类语义错误。"""


@grp_catalog.command("check-sql")
@click.argument("datasource")
@click.argument("sql")
@click.option("--server", default=None)
def cmd_catalog_check_sql(datasource: str, sql: str, server: str | None) -> None:
    """对 SQL 执行数据目录 7 类防错检查与受管口径等价比对。"""

    async def _go() -> None:
        client = await _get_sdk_client(server)
        try:
            rep = await client.diagnose_sql(datasource, sql)
            click.echo(json.dumps(rep, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_catalog.command("inspect")
@click.argument("datasource")
@click.argument("table", required=False)
def cmd_catalog_inspect(datasource: str, table: str | None) -> None:
    """查看数据源或单表的数据目录审阅详情。"""

    async def _go() -> None:
        from sqlalchemy import select

        from app.data import catalog as data_catalog
        from app.db.base import SessionLocal, init_db
        from app.db.models import DataSource

        await init_db()
        async with SessionLocal() as db:
            ds = (
                await db.execute(
                    select(DataSource).where((DataSource.name == datasource) | (DataSource.id == datasource))
                )
            ).scalar_one_or_none()
            if ds is None:
                raise click.ClickException(f"数据源 `{datasource}` 不存在")
            entries = await data_catalog.read_catalog(db, ds.id)
            if table:
                entry = entries.get(table)
                if entry is None:
                    raise click.ClickException(f"表 `{table}` 暂无目录记录")
                click.echo(json.dumps({"table": table, "version": entry.version, "notes": entry.notes}, ensure_ascii=False, indent=2))
            else:
                out = {
                    t: {"version": e.version, "status_counts": data_catalog.status_counts(e.notes)}
                    for t, e in entries.items()
                }
                click.echo(json.dumps(out, ensure_ascii=False, indent=2))

    asyncio.run(_go())


# ---------------------------------------------------------------------------
# `agentlab caliber ...`
# ---------------------------------------------------------------------------


@cli.group("caliber")
def grp_caliber() -> None:
    """管理受管语义指标、证明 SQL 口径等价性与开放语义互转（OSI / MetricFlow）。"""


@grp_caliber.command("list")
def cmd_caliber_list() -> None:
    async def _go() -> None:
        from app.data.semantic_metrics import list_metrics, metric_to_dict
        from app.db.base import SessionLocal, init_db

        await init_db()
        async with SessionLocal() as db:
            items = [metric_to_dict(m) for m in await list_metrics(db)]
        click.echo(json.dumps(items, ensure_ascii=False, indent=2))

    asyncio.run(_go())


@grp_caliber.command("prove")
@click.argument("sql")
@click.option("--metric", "metric_key", default=None, help="指定对比的语义指标 key")
@click.option("--datasource", default="sqlite", help="方言或数据源名称")
def cmd_caliber_prove(sql: str, metric_key: str | None, datasource: str) -> None:
    """形式化证明 SQL 与受管口径是否 AST 语义等价。"""

    async def _go() -> None:
        from sqlalchemy import select

        from agentlab_harness.diagnostics import prove_caliber_equivalence
        from app.data.semantic_metrics import compile_metric_sql, get_metric
        from app.data.sql_semantics import explain_sql_diff
        from app.db.base import SessionLocal, init_db
        from app.db.models import DataSource

        await init_db()
        async with SessionLocal() as db:
            ds = (
                await db.execute(select(DataSource).where(DataSource.name == datasource))
            ).scalar_one_or_none()
            dialect = ds.kind if ds else datasource
            schema_cache = ds.schema_cache if (ds and isinstance(ds.schema_cache, dict)) else None
            if metric_key:
                m = await get_metric(db, metric_key)
                eff_ds = ds or (await db.get(DataSource, m.source_id) if m.source_id else None) or DataSource(id="tmp", name="tmp", kind=dialect)
                compiled_sql, _ = compile_metric_sql(m, source=eff_ds)
                diff = explain_sql_diff(sql, str(compiled_sql), dialect=dialect, schema=schema_cache)
                click.echo(
                    json.dumps(
                        {
                            "metric_key": m.key,
                            "equivalent": diff.equivalent,
                            "compiled_sql": compiled_sql,
                            "differences": [{"aspect": i.aspect, "text": i.text} for i in diff.items],
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                proof = await prove_caliber_equivalence(
                    db,
                    source_id=ds.id if ds else None,
                    source_kind=dialect,
                    schema_cache=schema_cache,
                    sql=sql,
                )
                click.echo(json.dumps(proof.to_dict(), ensure_ascii=False, indent=2))

    asyncio.run(_go())


@grp_caliber.command("export")
@click.option("--format", "fmt", type=click.Choice(["osi", "metricflow_yaml"]), default="osi", show_default=True)
def cmd_caliber_export(fmt: str) -> None:
    """导出语义指标为 OSI JSON 或 dbt MetricFlow YAML。"""

    async def _go() -> None:
        from app.data.semantic_interchange import export_semantic_interchange
        from app.db.base import SessionLocal, init_db

        await init_db()
        async with SessionLocal() as db:
            out = await export_semantic_interchange(db, fmt=fmt)
        if isinstance(out, dict) and "yaml" in out:
            click.echo(out["yaml"])
        else:
            click.echo(json.dumps(out, ensure_ascii=False, indent=2))

    asyncio.run(_go())


# ---------------------------------------------------------------------------
# `agentlab workflow ...` & `agentlab verify ...`
# ---------------------------------------------------------------------------


@cli.group("workflow")
def grp_workflow() -> None:
    """检查编排工作流拓扑与 G1–G5 证据门禁。"""


@grp_workflow.command("list")
def cmd_workflow_list() -> None:
    async def _go() -> None:
        from sqlalchemy import select

        from app.core.artifact_store import graph_hash
        from app.db.base import SessionLocal, init_db
        from app.db.models import Workflow

        await init_db()
        async with SessionLocal() as db:
            rows = list((await db.execute(select(Workflow).order_by(Workflow.updated_at.desc()))).scalars())
        out = [
            {
                "id": w.id,
                "name": w.name,
                "published_version": w.published_version,
                "nodes": len((w.graph or {}).get("nodes") or []),
                "graph_hash": graph_hash(w.graph) if isinstance(w.graph, dict) else None,
            }
            for w in rows
        ]
        click.echo(json.dumps(out, ensure_ascii=False, indent=2))

    asyncio.run(_go())


@grp_workflow.command("lint")
@click.argument("workflow_id")
@click.option("--level", type=click.Choice(["published", "governed"]), default="governed")
def cmd_workflow_lint(workflow_id: str, level: str) -> None:
    async def _go() -> None:
        from app.data import sqlcheck
        from app.db.base import SessionLocal, init_db
        from app.db.models import Workflow
        from app.engine import governance
        from app.engine.schema import GraphSpec
        from app.providers.factory import list_providers

        await init_db()
        async with SessionLocal() as db:
            wf = await db.get(Workflow, workflow_id)
            if wf is None:
                raise click.ClickException(f"工作流 `{workflow_id}` 不存在")
            spec = GraphSpec.model_validate(wf.graph or {"nodes": [], "edges": []})
            src_names = sqlcheck.graph_sources(spec)
            checkers = await sqlcheck.load_checkers_by_name(db, src_names) if src_names else {}
            providers = await list_providers(db)
            res = governance.lint_for_publish(spec, level=level, checkers=checkers, providers=providers)
        click.echo(
            json.dumps(
                {
                    "workflow_id": wf.id,
                    "name": wf.name,
                    "level": level,
                    "valid": res.ok,
                    "issues": [
                        {
                            "level": getattr(i, "level", "error"),
                            "node_id": getattr(i, "node_id", None),
                            "message": getattr(i, "message", str(i)),
                        }
                        for i in (getattr(res, "issues", None) or [])
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )

    asyncio.run(_go())


@grp_workflow.command("run")
@click.argument("workflow_id")
@click.option("--inputs", "inputs_json", default="{}", show_default=True, help="JSON 格式入口参数")
@click.option("--class", "run_class", type=click.Choice(["formal", "exploratory"]), default="formal", show_default=True)
@click.option("--server", default=None)
def cmd_workflow_run(workflow_id: str, inputs_json: str, run_class: str, server: str | None) -> None:
    """触发受管或探索工作流运行。"""

    async def _go() -> None:
        inputs = json.loads(inputs_json) if inputs_json.strip() else {}
        client = await _get_sdk_client(server)
        try:
            res = await client.run_workflow(workflow_id, inputs=inputs, run_class=run_class)  # type: ignore[arg-type]
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@cli.group("ontology")
def grp_ontology() -> None:
    """查看、自动发现与人工审阅对象—关系—事件本体图谱。"""


@grp_ontology.command("inspect")
@click.option("--server", default=None)
@click.option("--confirmed-only", is_flag=True, help="仅显示已确认生效的关系与事件绑定")
def cmd_ontology_inspect(server: str | None, confirmed_only: bool) -> None:
    """查看标准业务实体、对象间拓扑边、离散事件绑定及指标因子关系。"""

    async def _go() -> None:
        client = await _get_sdk_client(server)
        try:
            res = await client.inspect_ontology(include_proposed=not confirmed_only)
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_ontology.command("discover")
@click.option("--datasource", default=None, help="可选：限定扫描的数据源名称或 ID")
@click.option("--note", default="", help="可选：补充扫描提示")
@click.option("--no-llm", is_flag=True, help="仅使用确定性物理表结构与指标闭合探针")
@click.option("--dry-run", is_flag=True, help="仅输出候选提案与探针证据，不写入运行库")
@click.option("--server", default=None)
def cmd_ontology_discover(
    datasource: str | None,
    note: str,
    no_llm: bool,
    dry_run: bool,
    server: str | None,
) -> None:
    """自动发现候选对象拓扑关系、离散事件绑定与指标因子并执行只读 SQL 探针。"""

    async def _go() -> None:
        client = await _get_sdk_client(server)
        try:
            res = await client.discover_ontology(
                datasource=datasource,
                note=note,
                use_llm=not no_llm,
                dry_run=dry_run,
            )
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_ontology.command("review")
@click.option("--subject", "subject_kind", type=click.Choice(["entity", "metric"]), default="entity")
@click.option("--key", "subject_key", required=True, help="标准实体标识 key 或语义指标 key")
@click.option(
    "--kind",
    "target_kind",
    type=click.Choice(["binding", "caliber_param", "relation", "event_binding", "action_binding", "constraint_rule", "link"]),
    required=True,
)
@click.option("--item-id", required=True, help="待审阅子项 ID")
@click.option("--status", type=click.Choice(["confirmed", "verified", "rejected"]), required=True)
@click.option("--reason", default="", help="审阅说明")
@click.option("--server", default=None)
def cmd_ontology_review(
    subject_kind: str,
    subject_key: str,
    target_kind: str,
    item_id: str,
    status: str,
    reason: str,
    server: str | None,
) -> None:
    """确认（confirmed）或驳回（rejected）单条候选对象拓扑边、事件绑定或指标关系。"""

    async def _go() -> None:
        client = await _get_sdk_client(server)
        try:
            res = await client.review_ontology(
                subject_kind=subject_kind,  # type: ignore[arg-type]
                subject_key=subject_key,
                target_kind=target_kind,  # type: ignore[arg-type]
                item_id=item_id,
                status=status,  # type: ignore[arg-type]
                reason=reason,
            )
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@cli.command("attribute")
@click.argument("metric_key")
@click.option("--target", "target_period", default=None, help="目标异动期次（如 2026-11-12）；留空取最新期")
@click.option("--base", "base_period", default=None, help="对比基期（如 2026-11-11）；留空取前一期")
@click.option("--hops", "max_object_hops", default=2, show_default=True, type=int, help="最大对象关系穿透跳数")
@click.option("--force-drill", is_flag=True, help="即使 L0 判定为常规波动也强制执行下钻")
@click.option("-m", "--mode", type=click.Choice(["explore", "governed", "architect"]), default="governed", show_default=True)
@click.option("-s", "--session", "session_id", default=None, help="在指定会话上执行归因")
@click.option("--solidify", "solidify_name", default=None, help="归因完成后固化为指定名称的受管 DAG 工作流")
@click.option("--bundle", "bundle_path", default=None, help="导出自包含离线可验证 HTML 报告")
@click.option("--proof", "proof_path", default=None, help="导出密码学 JSON 证据包")
@click.option("--json", "as_json", is_flag=True, help="以结构化 JSON 输出完整归因证据树 ATn 与封存元数据")
@click.option("--server", default=None)
def cmd_attribute(
    metric_key: str,
    target_period: str | None,
    base_period: str | None,
    max_object_hops: int,
    force_drill: bool,
    mode: str,
    session_id: str | None,
    solidify_name: str | None,
    bundle_path: str | None,
    proof_path: str | None,
    as_json: bool,
    server: str | None,
) -> None:
    """对指定受管语义指标执行四步漏斗自主异动归因与跨源多跳事件富集穿透。"""

    async def _go() -> None:
        client = await _get_sdk_client(server)
        try:
            sid = session_id
            if not sid:
                created = await client.create_session(title=f"异动归因 · {metric_key}", mode=mode)  # type: ignore[arg-type]
                sid = created["id"]
            turn = await client.attribute(
                sid,
                metric_key,
                target_period=target_period,
                base_period=base_period,
                max_object_hops=max_object_hops,
                force_drill=force_drill,
                mode=mode,  # type: ignore[arg-type]
            )
            solidified = None
            if solidify_name:
                solidified = await client.solidify(sid, name=solidify_name)
            if bundle_path:
                html_str = await client.export_bundle_html(sid)
                Path(bundle_path).resolve().write_text(html_str, encoding="utf-8")
            if proof_path:
                proof_obj = await client.export_proof_json(sid)
                Path(proof_path).resolve().write_text(
                    json.dumps(proof_obj, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
            if as_json:
                click.echo(
                    json.dumps(
                        {
                            "session_id": sid,
                            "turn": turn,
                            "solidified_workflow": solidified,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                seal = turn.get("seal") or {}
                tree = turn.get("attribution_tree") or {}
                click.echo(
                    f"[session={sid} | mode={turn.get('mode')} | tier={turn.get('tier')} | "
                    f"verdict={tree.get('verdict')} | manifest={str(seal.get('manifest_hash') or '-')[:16]}]"
                )
                click.echo(turn.get("answer") or "")
        finally:
            await client.aclose()

    asyncio.run(_go())


@cli.command("verify")
@click.argument("target_id")
@click.option("--server", default=None, help="可选：远端 Harness Server URL")
@click.option("--api-key", default=None, help="可选：访问密钥（agl_...）")
def cmd_verify(target_id: str, server: str | None, api_key: str | None) -> None:
    """核验会话 ID（`hs_...`）或运行 ID 的 SHA-256 封存事件链与工件完整性。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            res = (
                await client.sessions.verify(target_id)
                if target_id.startswith("hs_")
                else await client.runs.verify(target_id)
            )
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
            if res.get("ok") is False:
                sys.exit(1)
        except Exception as exc:  # noqa: BLE001
            click.echo(json.dumps({"ok": False, "target_id": target_id, "error": str(exc)}, ensure_ascii=False, indent=2))
            sys.exit(1)
        finally:
            await client.aclose()

    asyncio.run(_go())


@cli.group("decision")
def grp_decision() -> None:
    """企业决策智能（DI）：查看求解方法、执行 7 阶段决策、有界模拟、策略回放与校准提案。"""


@grp_decision.command("methods")
@click.option("--server", default=None)
@click.option("--api-key", default=None)
@click.option("--domain", default=None, help="按 decision_domain 过滤")
def cmd_decision_methods(server: str | None, api_key: str | None, domain: str | None) -> None:
    """列出已注册的垂直行业确定性求解方法。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            items = await client.decisions.methods(domain=domain)
            click.echo(json.dumps({"count": len(items), "methods": items}, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_decision.command("evaluate")
@click.option("--server", default=None)
@click.option("--api-key", default=None)
@click.option("--file", "req_file", type=click.Path(exists=True), default=None, help="DecisionRequest JSON 文件路径")
@click.option("--domain", default="", help="决策域（如 manufacturing.order_acceptance）")
@click.option("--method", "method_id", default=None, help="指定求解方法 ID")
@click.option("--facts", "facts_json", default="{}", help="业务事实 JSON 字符串")
@click.option("--shadow", is_flag=True, help="启用 Shadow 影子模式（不预占资源、不写外部系统）")
@click.option("--background", is_flag=True, help="以 202 后台解耦作业模式提交并立即返回 job_id")
def cmd_decision_evaluate(
    server: str | None,
    api_key: str | None,
    req_file: str | None,
    domain: str,
    method_id: str | None,
    facts_json: str,
    shadow: bool,
    background: bool,
) -> None:
    """执行 Stage 1–5 企业决策评估、有界模拟与 SHA-256 封存。"""
    if req_file:
        payload = json.loads(Path(req_file).read_text(encoding="utf-8"))
        if shadow:
            payload["shadow"] = True
    else:
        payload = {
            "decision_domain": domain,
            "method_id": method_id,
            "facts": json.loads(facts_json),
            "shadow": shadow,
        }

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            res = (
                await client.decisions.create_job("evaluate", request=payload)
                if background
                else await client.decisions.evaluate(payload)
            )
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_decision.command("replay")
@click.option("--server", default=None)
@click.option("--api-key", default=None)
@click.option("--method", "method_id", default=None, help="历史源方法 ID")
@click.option("--domain", default=None, help="按决策域过滤")
@click.option("--policy", "policy_json", default="{}", help="候选策略阈值覆盖 JSON")
@click.option("--limit", default=100, type=int)
def cmd_decision_replay(
    server: str | None,
    api_key: str | None,
    method_id: str | None,
    domain: str | None,
    policy_json: str,
    limit: int,
) -> None:
    """基于历史封存决策快照执行确定性 Policy Replay。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            res = await client.decisions.replay(
                method_id=method_id,
                decision_domain=domain,
                policy_overrides=json.loads(policy_json),
                limit=limit,
            )
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_decision.command("calibration")
@click.option("--server", default=None)
@click.option("--api-key", default=None)
@click.option("--method", "method_id", default=None)
def cmd_decision_calibration(server: str | None, api_key: str | None, method_id: str | None) -> None:
    """查看人工改选归因聚类与 Decision Drift 校准提案。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            res = await client.decisions.calibration(method_id=method_id)
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_decision.command("get")
@click.argument("decision_id")
@click.option("--server", default=None)
@click.option("--api-key", default=None)
def cmd_decision_get(decision_id: str, server: str | None, api_key: str | None) -> None:
    """查询单笔已持久化决策的完整快照、执行历史与阶段七偏差报告。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            res = await client.decisions.get(decision_id)
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_decision.command("simulate")
@click.argument("decision_id")
@click.option("--assumptions", "assumptions_json", default="{}", help="假设滑块覆盖 JSON")
@click.option("--policy", "policy_json", default="{}", help="策略参数覆盖 JSON")
@click.option("--facts", "facts_json", default="{}", help="反事实事实覆盖 JSON")
@click.option("--server", default=None)
@click.option("--api-key", default=None)
def cmd_decision_simulate(
    decision_id: str,
    assumptions_json: str,
    policy_json: str,
    facts_json: str,
    server: str | None,
    api_key: str | None,
) -> None:
    """对既有决策执行确定性 What-If 反事实重算。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            res = await client.decisions.simulate(
                decision_id,
                assumptions_override=json.loads(assumptions_json),
                policy_overrides=json.loads(policy_json),
                facts_override=json.loads(facts_json),
            )
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_decision.command("execute")
@click.argument("decision_id")
@click.option("--option", "option_id", default=None, help="选定执行的方案 ID（默认取推荐方案）")
@click.option("--approved", is_flag=True, help="标记人工已批准（L2 直接执行）")
@click.option("--shadow", is_flag=True, help="启用影子演练模式")
@click.option("--env", "environment", type=click.Choice(["simulated", "test", "prod"]), default="simulated", show_default=True)
@click.option("--override-reason", "override_reason_code", default=None, help="改选原因枚举代码")
@click.option("--note", "override_note", default="", help="审批或改选备注")
@click.option("--server", default=None)
@click.option("--api-key", default=None)
def cmd_decision_execute(
    decision_id: str,
    option_id: str | None,
    approved: bool,
    shadow: bool,
    environment: str,
    override_reason_code: str | None,
    override_note: str,
    server: str | None,
    api_key: str | None,
) -> None:
    """执行 Stage 6 分级授权与业务写回（含保质期与资源竞争护栏）。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            res = await client.decisions.execute(
                decision_id,
                option_id=option_id,
                approved=approved,
                shadow=shadow,
                environment=environment,
                override_reason_code=override_reason_code,
                override_note=override_note,
            )
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_decision.command("logs")
@click.option("--method", "method_id", default=None)
@click.option("--domain", default=None)
@click.option("--status", default=None)
@click.option("--limit", default=30, type=int)
@click.option("--server", default=None)
@click.option("--api-key", default=None)
def cmd_decision_logs(
    method_id: str | None,
    domain: str | None,
    status: str | None,
    limit: int,
    server: str | None,
    api_key: str | None,
) -> None:
    """列出决策日志台账。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            rows = await client.list_decision_logs(
                method_id=method_id,
                decision_domain=domain,
                status=status,
                limit=limit,
            )
            click.echo(json.dumps({"count": len(rows), "logs": rows}, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_decision.command("outcome")
@click.argument("decision_id")
@click.option("--actual", "actual_json", required=True, help="事后实际观测指标 JSON")
@click.option("--note", default="", help="复盘备注")
@click.option("--drift-threshold", default=0.10, type=float)
@click.option("--server", default=None)
@click.option("--api-key", default=None)
def cmd_decision_outcome(
    decision_id: str,
    actual_json: str,
    note: str,
    drift_threshold: float,
    server: str | None,
    api_key: str | None,
) -> None:
    """Stage 7：回填实际业务观测结果并测算预期偏差（Decision Drift）。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            res = await client.record_decision_outcome(
                decision_id,
                json.loads(actual_json),
                notes=note,
                drift_threshold=drift_threshold,
            )
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_decision.command("reservations")
@click.option("--all", "include_all", is_flag=True, help="包含已释放或过期的历史占坑记录")
@click.option("--resource", "resource_key", default=None)
@click.option("--server", default=None)
@click.option("--api-key", default=None)
def cmd_decision_reservations(
    include_all: bool,
    resource_key: str | None,
    server: str | None,
    api_key: str | None,
) -> None:
    """查看跨决策共享资源软占坑台账。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            rows = await client.list_decision_reservations(
                active_only=not include_all,
                resource_key=resource_key,
            )
            click.echo(json.dumps({"count": len(rows), "reservations": rows}, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_decision.command("triggers")
@click.option("--event-type", default=None)
@click.option("--server", default=None)
@click.option("--api-key", default=None)
def cmd_decision_triggers(event_type: str | None, server: str | None, api_key: str | None) -> None:
    """列出已注册的事件驱动决策触发器。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            rows = await client.list_decision_triggers(event_type=event_type)
            click.echo(json.dumps({"count": len(rows), "triggers": rows}, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_decision.command("fire-event")
@click.argument("event_type")
@click.option("--payload", "payload_json", default="{}", help="业务事件载荷 JSON")
@click.option("--server", default=None)
@click.option("--api-key", default=None)
def cmd_decision_fire_event(event_type: str, payload_json: str, server: str | None, api_key: str | None) -> None:
    """向决策触发器投递业务事件并自动执行匹配的决策求解器。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            res = await client.fire_decision_event(event_type, json.loads(payload_json))
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_decision.command("ground-facts")
@click.option("--ref", "context_refs", multiple=True, help="实时引用 URI（metric://、sql://、entity://），可重复传入")
@click.option("--bind", "bindings", multiple=True, help="字段绑定 fact_key=uri，可重复传入")
@click.option("--server", default=None)
@click.option("--api-key", default=None)
def cmd_decision_ground_facts(
    context_refs: tuple[str, ...],
    bindings: tuple[str, ...],
    server: str | None,
    api_key: str | None,
) -> None:
    """按 metric://、sql://、entity:// 实时解析带 SHA-256 证据指纹的决策事实与本体约束。"""
    fact_bindings: dict[str, str] = {}
    for item in bindings:
        if "=" not in item:
            raise click.ClickException(f"--bind 参数格式须为 key=uri，当前为：{item}")
        k, v = item.split("=", 1)
        fact_bindings[k.strip()] = v.strip()

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            res = await client.decisions.ground_facts(
                context_refs=list(context_refs),
                fact_bindings=fact_bindings,
            )
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_decision.command("rollback")
@click.argument("decision_id")
@click.option("--reason", default="", help="补偿回滚原因说明")
@click.option("--env", "environment", type=click.Choice(["simulated", "test", "prod"]), default="simulated", show_default=True)
@click.option("--server", default=None)
@click.option("--api-key", default=None)
def cmd_decision_rollback(
    decision_id: str,
    reason: str,
    environment: str,
    server: str | None,
    api_key: str | None,
) -> None:
    """按逆序执行已生效决策的补偿动作（rollback_capability）并释放资源预占。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            res = await client.decisions.rollback(decision_id, reason=reason, environment=environment)
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_decision.command("policies")
@click.option("--method", "method_id", default=None, help="按决策方法 ID 过滤策略版本")
@click.option("--server", default=None)
@click.option("--api-key", default=None)
def cmd_decision_policies(method_id: str | None, server: str | None, api_key: str | None) -> None:
    """查看企业决策方法的版本化策略配置与发布历史。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            rows = await client.decisions.list_policies(method_id=method_id)
            click.echo(json.dumps({"count": len(rows), "policies": rows}, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_decision.command("publish-policy")
@click.argument("method_id")
@click.option("--policy", "policy_json", default="{}", help="策略阈值覆盖 JSON")
@click.option("--assumptions", "assumptions_json", default="{}", help="假设参数覆盖 JSON")
@click.option("--note", default="", help="版本发布说明")
@click.option("--server", default=None)
@click.option("--api-key", default=None)
def cmd_decision_publish_policy(
    method_id: str,
    policy_json: str,
    assumptions_json: str,
    note: str,
    server: str | None,
    api_key: str | None,
) -> None:
    """发布一个新的版本化决策策略配置并即时生效。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            res = await client.decisions.publish_policy(
                method_id,
                policy_overrides=json.loads(policy_json),
                assumptions_override=json.loads(assumptions_json),
                note=note,
            )
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_decision.command("rollback-policy")
@click.argument("method_id")
@click.argument("policy_version")
@click.option("--server", default=None)
@click.option("--api-key", default=None)
def cmd_decision_rollback_policy(
    method_id: str,
    policy_version: str,
    server: str | None,
    api_key: str | None,
) -> None:
    """将指定决策方法的生效策略回滚到历史版本。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            res = await client.decisions.rollback_policy(method_id, policy_version)
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_decision.command("verify-golden")
@click.argument("method_id")
@click.option("--server", default=None)
@click.option("--api-key", default=None)
def cmd_decision_verify_golden(method_id: str, server: str | None, api_key: str | None) -> None:
    """对指定决策方法的黄金基准用例执行确定性回归校验。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            res = await client.decisions.verify_golden(method_id)
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
            if not res.get("all_passed", res.get("ok")):
                sys.exit(1)
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_decision.command("jobs")
@click.option("--active-only", is_flag=True, help="仅显示排队中或运行中的决策后台作业")
@click.option("--kind", type=click.Choice(["evaluate", "replay", "trigger_fire"]), default=None)
@click.option("--limit", default=30, type=int)
@click.option("--server", default=None)
@click.option("--api-key", default=None)
def cmd_decision_jobs(
    active_only: bool,
    kind: str | None,
    limit: int,
    server: str | None,
    api_key: str | None,
) -> None:
    """列出企业决策后台作业与执行进度。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            res = await client.decisions.list_jobs(active_only=active_only, kind=kind, limit=limit)
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_decision.command("job-get")
@click.argument("job_id")
@click.option("--server", default=None)
@click.option("--api-key", default=None)
def cmd_decision_job_get(job_id: str, server: str | None, api_key: str | None) -> None:
    """查看单笔企业决策后台作业状态与执行结果。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            res = await client.decisions.get_job(job_id)
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_decision.command("job-cancel")
@click.argument("job_id")
@click.option("--server", default=None)
@click.option("--api-key", default=None)
def cmd_decision_job_cancel(job_id: str, server: str | None, api_key: str | None) -> None:
    """显式取消正在执行的企业决策后台作业。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            res = await client.decisions.cancel_job(job_id)
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


# ---------------------------------------------------------------------------
# `agentlab jobs ...`
# ---------------------------------------------------------------------------


@cli.group("jobs")
def grp_jobs() -> None:
    """管理全平台统一后台作业中心（/api/jobs）。"""


@grp_jobs.command("summary")
@click.option("--active-only", is_flag=True, help="仅显示进行中的后台任务")
@click.option("--limit", default=40, type=int)
@click.option("--server", default=None)
@click.option("--api-key", default=None)
def cmd_jobs_summary(active_only: bool, limit: int, server: str | None, api_key: str | None) -> None:
    """聚合查看全平台所有模块的后台任务进度摘要。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            res = await client.jobs.summary(active_only=active_only, limit=limit)
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_jobs.command("list")
@click.option("--active-only", is_flag=True)
@click.option("--kind", default=None)
@click.option("--limit", default=40, type=int)
@click.option("--server", default=None)
@click.option("--api-key", default=None)
def cmd_jobs_list(active_only: bool, kind: str | None, limit: int, server: str | None, api_key: str | None) -> None:
    """列出 PlatformJobManager 后台作业。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            res = await client.jobs.list(active_only=active_only, kind=kind, limit=limit)
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_jobs.command("get")
@click.argument("job_id")
@click.option("--server", default=None)
@click.option("--api-key", default=None)
def cmd_jobs_get(job_id: str, server: str | None, api_key: str | None) -> None:
    """查询单笔平台后台作业详情。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            res = await client.jobs.get(job_id)
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


@grp_jobs.command("cancel")
@click.argument("job_id")
@click.option("--server", default=None)
@click.option("--api-key", default=None)
def cmd_jobs_cancel(job_id: str, server: str | None, api_key: str | None) -> None:
    """取消指定平台后台作业。"""

    async def _go() -> None:
        client = await _get_sdk_client(server, api_key)
        try:
            res = await client.jobs.cancel(job_id)
            click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await client.aclose()

    asyncio.run(_go())


def main() -> None:
    cli()


if __name__ == "__main__":
    main()
