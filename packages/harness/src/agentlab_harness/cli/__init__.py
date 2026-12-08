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
from pathlib import Path
import sys
from typing import Any

import click


def _bootstrap_paths() -> None:
    here = Path(__file__).resolve()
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


async def _get_sdk_client(server: str | None) -> Any:
    from agentlab_sdk import AsyncHarnessClient

    if server:
        return AsyncHarnessClient(server)
    probe = AsyncHarnessClient("http://127.0.0.1:8000", timeout=1.2)
    try:
        await probe.status()
        await probe.aclose()
        return AsyncHarnessClient("http://127.0.0.1:8000")
    except Exception:  # noqa: BLE001
        await probe.aclose()
        from app.db.base import init_db

        await init_db()
        return AsyncHarnessClient.embedded()


@click.group(invoke_without_command=True)
@click.option("--server", default=None, help="连接指定的 Harness Server 地址（未指定则自动探测本地或启用嵌入式引擎）")
@click.option("-m", "--mode", type=click.Choice(["explore", "governed", "architect"]), default="governed", help="默认会话模式")
@click.option("-s", "--session", "session_id", default=None, help="续跑指定的会话 ID")
@click.version_option("0.2.0", prog_name="agentlab")
@click.pass_context
def cli(ctx: click.Context, server: str | None, mode: str, session_id: str | None) -> None:
    """AgentLab Full Harness — 数据来源可依；语义、追溯可查的 Agent 运行时与编排工具。"""
    ctx.ensure_object(dict)
    ctx.obj["server"] = server
    ctx.obj["mode"] = mode
    ctx.obj["session_id"] = session_id
    if ctx.invoked_subcommand is None:
        if sys.stdin.isatty():
            from agentlab_tui import run_tui

            run_tui(server_url=server, mode=mode, session_id=session_id)  # type: ignore[arg-type]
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
@click.option("-m", "--mode", type=click.Choice(["explore", "governed", "architect"]), default="governed")
@click.option("-s", "--session", "session_id", default=None, help="恢复已有会话 ID")
def cmd_tui(server: str | None, mode: str, session_id: str | None) -> None:
    """启动终端交互式 Harness 界面（类似 OpenCode TUI）。"""
    from agentlab_tui import run_tui

    run_tui(server_url=server, mode=mode, session_id=session_id)  # type: ignore[arg-type]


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
    type=click.Choice(["binding", "caliber_param", "relation", "event_binding", "link"]),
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
def cmd_verify(target_id: str) -> None:
    """核验会话 ID（`hs_...`）或运行 ID 的 SHA-256 封存事件链与工件完整性。"""

    async def _go() -> None:
        from agentlab_harness.session import session_manager
        from agentlab_harness.snapshot import verify_run_integrity
        from app.db.base import init_db

        await init_db()
        if target_id.startswith("hs_"):
            res = await session_manager.verify_session(target_id)
        else:
            res = await verify_run_integrity(target_id)
        click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        if res.get("ok") is False:
            sys.exit(1)

    asyncio.run(_go())


def main() -> None:
    cli()


if __name__ == "__main__":
    main()
