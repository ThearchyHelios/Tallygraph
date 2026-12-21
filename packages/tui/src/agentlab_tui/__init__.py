"""`agentlab_tui` — 终端交互式 Harness 界面（对标 OpenCode TUI）。

零第三方未安装依赖（基于 Python 标准库 `readline` + ANSI 终端渲染 + `agentlab_sdk` SSE 流）：
- 支持自动连接已运行的本地/远端 Harness Daemon（`--server`），或零端口直连进程内嵌入式 Harness Runtime；
- 实时流式展示工具执行、证据编号入账（`Q1`、`A1`、`M1`）、认知 LSP 诊断告警与自动自愈重试、交互式权限确认（`[y/a/n]`）；
- 内置快捷斜杠命令：
  - `/mode <explore|governed|architect>` : 切换主模式
  - `/evidence [Q1]`                    : 查看会话证据台账或下钻到具体单元格快照与 SQL
  - `/blind [补充要求]`                  : 触发 `@blind-recompute` 双盲独立复算与 AST 语义对账
  - `/adversary [关注点]`                : 触发 `@adversary` 反方挑刺审稿
  - `/cataloger [表名]`                  : 触发 `@cataloger` 目录起草
  - `/solidify [工作流名]`               : 将当前会话一键编译固化为受管 DAG 工作流
  - `/verify`                           : 重算并校验 SHA-256 封存清单与全部内容寻址工件
  - `/bundle <输出路径.html>`            : 导出零依赖离线可验证报告
  - `/fork [新标题]`                     : 分叉当前会话（继承全部证据）
  - `/sessions`                         : 列出历史会话
  - `/help` / `/quit`
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import readline  # noqa: F401 - 激活终端行编辑与上下方向键历史
import sys
from typing import Any

from agentlab_sdk import AsyncHarnessClient, HarnessMode

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
CYAN = "\033[36m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
MAGENTA = "\033[35m"
BLUE = "\033[34m"

MODE_COLORS: dict[str, str] = {
    "governed": GREEN,
    "explore": CYAN,
    "architect": MAGENTA,
}

TIER_BADGES: dict[str, str] = {
    "formal": f"{GREEN}{BOLD}[FORMAL · 完整出具]{RESET}",
    "degraded": f"{YELLOW}{BOLD}[DEGRADED · 降档出具]{RESET}",
    "withheld": f"{RED}{BOLD}[WITHHELD · 不予出具]{RESET}",
}


async def _connect_client(server_url: str | None, api_key: str | None = None) -> tuple[AsyncHarnessClient, str]:
    if server_url:
        client = AsyncHarnessClient(server_url, api_key=api_key)
        await client.status()
        return client, server_url
    # 优先探测本地已启动的 8000 守护进程；若未启动则零配置无缝切入进程内嵌入式引擎（像 `opencode` 一敲即用）
    probe = AsyncHarnessClient("http://127.0.0.1:8000", api_key=api_key, timeout=1.5, max_retries=0)
    try:
        await probe.status()
        await probe.aclose()
        return AsyncHarnessClient("http://127.0.0.1:8000", api_key=api_key), "http://127.0.0.1:8000"
    except Exception:  # noqa: BLE001
        await probe.aclose()
        from app.db.base import init_db

        await init_db()
        return AsyncHarnessClient.embedded(api_key=api_key), "embedded://in-process"


def _print_banner(endpoint: str, session: dict[str, Any]) -> None:
    mode = str(session.get("mode") or "governed")
    m_color = MODE_COLORS.get(mode, GREEN)
    print(f"\n{BOLD}╭──────────────────────────────────────────────────────────────────────╮{RESET}")
    print(f"{BOLD}│  AgentLab Full Harness TUI  {DIM}数据来源可依 · 语义可查 · 追溯可查{RESET}{BOLD}      │{RESET}")
    print(f"{BOLD}╰──────────────────────────────────────────────────────────────────────╯{RESET}")
    print(
        f"  引擎: {CYAN}{endpoint}{RESET}  |  会话: {BOLD}{session['id']}{RESET}  |  "
        f"模式: {m_color}{BOLD}[{mode.upper()}]{RESET}"
    )
    print(f"  {DIM}输入问题开始取数分析；输入 /help 查看斜杠命令（/mode, /evidence, /blind, /solidify, /verify, /bundle）{RESET}\n")


def _print_help() -> None:
    print(f"\n{BOLD}可用斜杠命令：{RESET}")
    cmds = [
        ("/mode <explore|governed|architect>", "切换当前会话主模式"),
        ("/evidence [Q1|A1|M1]", "查看证据台账总览，或下钻检验某个编号的 SQL、SHA-256 与原始行"),
        ("/blind [关注问题]", "调用 @blind-recompute 双盲独立复算并与主查询做 AST 语义等价对账"),
        ("/adversary [审稿要求]", "调用 @adversary 反方审稿人核查漏筛条件与假 0 区间"),
        ("/cataloger [数据源/表]", "调用 @cataloger 自动探查并提议数据目录事实"),
        ("/investigator <指标/异动问题>", "调用 @investigator 执行四步漏斗异动归因与跨源事件富集下钻"),
        ("/ontology", "查看当前工作区对象—关系—事件本体图谱与待确认候选统计"),
        ("/decision [methods|logs|reservations|calibration|<id>]", "查看企业决策求解方法、决策台账、软占坑与校准提案"),
        ("/status", "查看 Harness 运行时状态、工具数、Webhook 与开放协议入口"),
        ("/tools", "列出全部内置、确定性分析与自定义插件工具"),
        ("/datasources", "列出已接入数据源与数据目录覆盖情况"),
        ("/calibers", "列出启用态受管语义指标与已发布口径工作流"),
        ("/permissions", "查看待审批与历史权限请求"),
        ("/solidify [工作流名称]", "将当前会话已查实的查询与口径编译固化为受管 DAG 工作流"),
        ("/verify", "一键重算 SHA-256 事件清单与工件哈希，校验防篡改封存"),
        ("/bundle [输出文件.html]", "导出离线零依赖浏览器自核验报告 bundle.html"),
        ("/proof [输出文件.json]", "导出密码学 JSON 证据包 proof.json"),
        ("/export [归档.json]", "导出可跨项目迁移的会话与工件归档 JSON"),
        ("/sync", "将本地工作区 agentlab.json / .agentlab/ 同步至运行库"),
        ("/compact [保留轮次]", "压缩较早对话轮次（保留全部证据台账与封存记录）"),
        ("/fork [分叉标题]", "分叉当前会话（保留全部已核实证据快照）"),
        ("/sessions", "查看最近会话列表"),
        ("/switch <session_id>", "切换到指定历史会话"),
        ("/delete", "删除当前会话并开启新会话"),
        ("/quit", "退出 TUI"),
    ]
    for c, desc in cmds:
        print(f"  {CYAN}{c:<36}{RESET} {desc}")
    print()


async def _prompt_input(prompt_str: str) -> str:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: input(prompt_str))


async def _execute_streamed_turn(
    client: AsyncHarnessClient,
    session_id: str,
    prompt: str,
    *,
    mode: HarnessMode,
) -> dict[str, Any] | None:
    completed_turn: dict[str, Any] | None = None
    streamed_any_delta = False
    async for ev in client.stream_turn(session_id, prompt, mode=mode, interactive_permissions=True):
        etype = ev.get("type")
        data = ev.get("data") or {}
        if etype == "turn.delta":
            delta_txt = str(data.get("delta") or "")
            if delta_txt:
                if not streamed_any_delta:
                    print(f"  {DIM}⋯ 流式生成中…{RESET}", flush=True)
                    streamed_any_delta = True
        elif etype == "tool.called":
            args_str = json.dumps(data.get("args") or {}, ensure_ascii=False)
            if len(args_str) > 120:
                args_str = args_str[:117] + "..."
            print(f"  {BLUE}⚙ 调用工具{RESET} {BOLD}{data.get('tool')}{RESET} {DIM}{args_str}{RESET}")
        elif etype == "evidence.recorded":
            alias = data.get("alias")
            entry = data.get("entry") or {}
            kind = entry.get("kind")
            if kind == "query":
                cal = (entry.get("caliber_proof") or {}).get("summary") or ""
                print(
                    f"  {GREEN}◈ 证据入账 [{alias}]{RESET} 源=`{entry.get('source')}` "
                    f"行数={entry.get('row_count')} SHA256=`{str(entry.get('artifact') or '')[:12]}`"
                    + (f"\n    {DIM}↳ {cal}{RESET}" if cal else "")
                )
            elif kind == "attribution_tree":
                enr = ", ".join(entry.get("enriched_events") or []) or "无"
                pru = ", ".join(entry.get("pruned_background_events") or []) or "无"
                print(
                    f"  {GREEN}◈ 归因证据树封存 [{alias}]{RESET} 指标=`{entry.get('metric_key')}` "
                    f"判定=`{entry.get('verdict')}` 富集事件=[{enr}] 剪除背景噪声=[{pru}]"
                )
            else:
                print(f"  {GREEN}◈ 证据入账 [{alias}]{RESET} ({kind})")
        elif etype == "diagnostics.published":
            phase = data.get("phase")
            rep = data.get("report") or {}
            diags = rep.get("diagnostics") or []
            if diags:
                print(f"  {YELLOW}⚡ 认知 LSP 诊断 ({phase})：{len(diags)} 项提示{RESET}")
                for d in diags[:5]:
                    sev = str(d.get("severity") or "info").upper()
                    col = RED if sev == "ERROR" else YELLOW
                    print(f"    {col}[{sev} · {d.get('code')}]{RESET} {d.get('message')}")
        elif etype == "repair.triggered":
            print(
                f"  {MAGENTA}↻ 触发受管门禁自愈重写（第 {data.get('attempt')}/{data.get('max_repairs')} 次）…{RESET}"
            )
        elif etype == "permission.asked":
            req = data.get("request") or {}
            req_id = str(req.get("id") or "")
            print(f"\n  {YELLOW}{BOLD}🔒 权限门禁请求 [{req.get('category')}]{RESET}")
            print(f"     工具: `{req.get('tool_name')}` — {req.get('summary')}")
            ans = (await _prompt_input(f"     授权操作? [y]本次允许 / [a]本会话始终允许 / [n]拒绝 (默认 n): ")).strip().lower()
            decision = "once" if ans == "y" else ("always" if ans == "a" else "reject")
            await client.reply_permission(session_id, req_id, decision)  # type: ignore[arg-type]
        elif etype == "subagent.started":
            print(f"  {MAGENTA}🕵 启动专职核查子 Agent：{data.get('label')}{RESET}")
        elif etype == "turn.completed":
            completed_turn = data.get("turn")
        elif etype == "turn.failed":
            print(f"\n  {RED}✖ 执行失败：{data.get('error')}{RESET}\n")

    if completed_turn:
        tier = str(completed_turn.get("tier") or "formal")
        badge = TIER_BADGES.get(tier, tier)
        seal = completed_turn.get("seal") or {}
        m_hash = str(seal.get("manifest_hash") or "")[:16]
        print(f"\n{ badge }" + (f"  {DIM}封存指纹: {m_hash}…{RESET}" if m_hash else ""))
        print("─" * 72)
        print(completed_turn.get("answer") or "")
        if recon := completed_turn.get("reconciliation"):
            if recon.get("compared"):
                eq_txt = f"{GREEN}AST 语义等价已证明{RESET}" if recon.get("sql_equivalent") else f"{YELLOW}存在口径差异{RESET}"
                print(f"\n{BOLD}【双盲 SQL 语义对账】{RESET}与主会话 `{recon.get('primary_alias')}` 比对：{eq_txt}")
                for d in recon.get("differences") or []:
                    print(f"  - [{d.get('aspect')}] {d.get('text')}")
        print("─" * 72 + "\n")
    return completed_turn


async def run_tui_async(
    *,
    server_url: str | None = None,
    api_key: str | None = None,
    mode: HarnessMode = "governed",
    session_id: str | None = None,
) -> None:
    client, endpoint = await _connect_client(server_url, api_key=api_key)
    try:
        if session_id:
            session = await client.get_session(session_id)
        else:
            session = await client.create_session(mode=mode)
        cur_sid = str(session["id"])
        cur_mode: HarnessMode = session.get("mode") or mode  # type: ignore[assignment]
        _print_banner(endpoint, session)

        while True:
            m_color = MODE_COLORS.get(cur_mode, GREEN)
            try:
                line = await _prompt_input(f"{m_color}{BOLD}[{cur_mode}]{RESET} {BOLD}❯{RESET} ")
            except (EOFError, KeyboardInterrupt):
                print(f"\n{DIM}已退出 Harness TUI（会话 {cur_sid} 已保存，可用 `-s {cur_sid}` 续跑）。{RESET}")
                break

            text = line.strip()
            if not text:
                continue
            if text in ("/quit", "/exit", "/q"):
                print(f"{DIM}会话 {cur_sid} 已保存。{RESET}")
                break
            if text == "/help":
                _print_help()
                continue
            if text.startswith("/mode"):
                arg = text[len("/mode") :].strip().lower()
                if arg not in ("explore", "governed", "architect"):
                    print(f"  {YELLOW}用法: /mode explore | governed | architect{RESET}")
                    continue
                cur_mode = arg  # type: ignore[assignment]
                await client.set_mode(cur_sid, cur_mode)
                print(f"  {GREEN}✓ 已切换至 [{cur_mode.upper()}] 模式{RESET}")
                continue
            if text.startswith("/evidence"):
                alias = text[len("/evidence") :].strip()
                if not alias:
                    ev_list = await client.list_evidence(cur_sid)
                    entries = ev_list.get("entries") or {}
                    if not entries:
                        print(f"  {DIM}当前会话暂无入账证据。{RESET}")
                    else:
                        print(f"\n{BOLD}会话证据台账（共 {len(entries)} 项）：{RESET}")
                        for k, v in entries.items():
                            print(
                                f"  • {GREEN}{BOLD}{k}{RESET} [{v.get('kind')}] "
                                f"源={v.get('source') or v.get('metric_key') or v.get('op')} "
                                f"SHA256=`{str(v.get('artifact') or '')[:16]}`"
                            )
                        print(f"  {DIM}提示：输入 `/evidence Q1` 可下钻查看完整 SQL 与快照单元格。{RESET}\n")
                else:
                    try:
                        detail = await client.get_evidence(cur_sid, alias)
                        snap = detail.get("snapshot") or {}
                        print(f"\n{BOLD}【证据下钻 {detail['alias']}】{RESET} SHA-256 校验: {GREEN if detail.get('sha256_verified') else RED}{detail.get('sha256_verified')}{RESET}")
                        if snap.get("sql"):
                            print(f"  SQL: {CYAN}{snap['sql']}{RESET}")
                        if snap.get("columns") is not None:
                            print(f"  列 : {', '.join(str(c) for c in snap.get('columns') or [])}")
                            for idx, r in enumerate((snap.get("rows") or [])[:10]):
                                print(f"  r{idx}: {r}")
                        print()
                    except Exception as exc:  # noqa: BLE001
                        print(f"  {RED}{exc}{RESET}")
                continue
            if text.startswith("/blind"):
                extra = text[len("/blind") :].strip()
                await _execute_streamed_turn(client, cur_sid, f"@blind-recompute {extra}".strip(), mode=cur_mode)
                continue
            if text.startswith("/adversary"):
                extra = text[len("/adversary") :].strip()
                await _execute_streamed_turn(client, cur_sid, f"@adversary {extra}".strip(), mode=cur_mode)
                continue
            if text.startswith("/cataloger"):
                extra = text[len("/cataloger") :].strip()
                await _execute_streamed_turn(client, cur_sid, f"@cataloger {extra}".strip(), mode=cur_mode)
                continue
            if text.startswith("/investigator"):
                extra = text[len("/investigator") :].strip()
                await _execute_streamed_turn(client, cur_sid, f"@investigator {extra}".strip(), mode=cur_mode)
                continue
            if text == "/ontology":
                ont = await client.inspect_ontology(include_proposed=True)
                ps = ont.get("pending_summary") or {}
                print(
                    f"\n{BOLD}对象—关系—事件本体图谱：{RESET}\n"
                    f"  标准实体: {len(ont.get('entities') or [])} 个  |  "
                    f"拓扑关系: {len(ont.get('entity_relations') or [])} 条 (待确认 {ps.get('relations', 0)})  |  "
                    f"事件绑定: {len(ont.get('event_bindings') or [])} 条 (待确认 {ps.get('event_bindings', 0)})  |  "
                    f"指标关系: {len(ont.get('semantic_metric_links') or [])} 条 (待确认 {ps.get('metric_links', 0)})\n"
                )
                continue
            if text.startswith("/decision"):
                sub = text[len("/decision") :].strip()
                try:
                    if not sub or sub == "methods":
                        methods = await client.list_decision_methods()
                        print(f"\n{BOLD}企业决策求解方法（共 {len(methods)} 个）：{RESET}")
                        for m in methods:
                            print(
                                f"  • {CYAN}{m['method_id']}{RESET} [{m.get('default_autonomy')}] "
                                f"{m.get('title')} — 领域 `{m.get('decision_domain')}`"
                            )
                        print()
                    elif sub == "logs":
                        logs = await client.list_decision_logs(limit=15)
                        print(f"\n{BOLD}最近企业决策台账（共 {len(logs)} 笔）：{RESET}")
                        for r in logs:
                            print(
                                f"  • `{r['decision_id']}` [{r.get('status')}] "
                                f"方法={r.get('method_id')} 推荐={r.get('recommended_option_id') or '-'} "
                                f"执行={r.get('execution_state') or '未执行'}"
                            )
                        print()
                    elif sub == "reservations":
                        resv = await client.list_decision_reservations(active_only=True)
                        print(f"\n{BOLD}活跃资源软占坑（共 {len(resv)} 条）：{RESET}")
                        for r in resv:
                            print(
                                f"  • {YELLOW}{r['resource_key']}{RESET} 占坑={r['quantity']} {r.get('unit') or ''} "
                                f"决策=`{r['decision_id']}` 过期={r['expires_at']}"
                            )
                        print()
                    elif sub == "calibration":
                        cal = await client.get_decision_calibration()
                        props = cal.get("proposals") or []
                        print(f"\n{BOLD}闭环校准提案（共 {len(props)} 条）：{RESET}")
                        for p in props:
                            print(f"  • [{p.get('severity')}] {p.get('title')} — {p.get('summary')}")
                        print()
                    else:
                        rec = await client.get_decision(sub)
                        out = rec.get("output") or {}
                        print(
                            f"\n{BOLD}决策详情 `{sub}`：{RESET} 状态={out.get('status')} "
                            f"等级={out.get('autonomy_level')} 推荐={out.get('recommended_option_id') or '-'}\n"
                            f"  有效期={out.get('valid_until')} | 执行={rec.get('execution_state') or '未执行'}\n"
                        )
                except Exception as exc:  # noqa: BLE001
                    print(f"  {RED}{exc}{RESET}")
                continue
            if text.startswith("/solidify"):
                wf_name = text[len("/solidify") :].strip() or None
                try:
                    res = await client.solidify(cur_sid, name=wf_name)
                    print(
                        f"\n  {GREEN}{BOLD}✓ 已固化为受管 DAG 工作流：{res['name']}{RESET}\n"
                        f"    Workflow ID : `{res['workflow_id']}`\n"
                        f"    图哈希指纹  : `{res['graph_hash']}`\n"
                        f"    口径指标数  : {res['metrics_count']} 项  |  画布路径: `{res['studio_path']}`\n"
                    )
                except Exception as exc:  # noqa: BLE001
                    print(f"  {RED}固化失败：{exc}{RESET}")
                continue
            if text == "/verify":
                vres = await client.verify(cur_sid)
                ok = vres.get("ok")
                col = GREEN if ok else YELLOW
                print(
                    f"\n  {col}{BOLD}封存防篡改核验：{'通过 ✓' if ok else '未通过 / 尚未封存'}{RESET}\n"
                    f"  清单状态: {(vres.get('manifest') or {}).get('message') or vres.get('message')}\n"
                    f"  受核工件: {vres.get('artifacts_total', 0)} 件，损坏: {len(vres.get('artifacts_corrupted') or [])} 件\n"
                )
                continue
            if text.startswith("/bundle"):
                out_arg = text[len("/bundle") :].strip() or f"harness-{cur_sid}.bundle.html"
                try:
                    html_str = await client.export_bundle_html(cur_sid)
                    out_path = Path(out_arg).resolve()
                    out_path.write_text(html_str, encoding="utf-8")
                    print(f"  {GREEN}✓ 已导出自包含离线可验证报告：{out_path}{RESET}")
                except Exception as exc:  # noqa: BLE001
                    print(f"  {RED}导出失败：{exc}{RESET}")
                continue
            if text.startswith("/fork"):
                f_title = text[len("/fork") :].strip() or None
                forked = await client.fork_session(cur_sid, title=f_title)
                cur_sid = str(forked["id"])
                print(f"  {GREEN}✓ 已分叉并切换至新会话 `{cur_sid}`（继承证据 { len(forked.get('evidence_catalog') or {}) } 项）{RESET}")
                continue
            if text == "/sessions":
                sessions = await client.list_sessions(limit=15)
                print(f"\n{BOLD}最近 Harness 会话：{RESET}")
                for s in sessions:
                    mark = "*" if s["id"] == cur_sid else " "
                    print(
                        f" {mark} `{s['id']}` [{s['mode']}] 轮次={s['turns_count']} "
                        f"证据={s['evidence_count']} 档位={s.get('latest_tier') or '-'} — {s['title']}"
                    )
                print()
                continue
            if text == "/status":
                st = await client.status()
                print(
                    f"\n{BOLD}Harness 运行时状态：{RESET}\n"
                    f"  版本: {st.get('version')}  |  工具: {st.get('tools_count', 0)} 个  |  "
                    f"会话: {st.get('sessions_count', 0)} 个  |  Webhook: {st.get('webhooks_count', 0)} 个\n"
                    f"  工作区: {st.get('workspace_root')}\n"
                )
                continue
            if text == "/tools":
                tools = await client.list_tools()
                print(f"\n{BOLD}可用工具清单（共 {len(tools)} 个）：{RESET}")
                for t in tools[:40]:
                    print(f"  • {CYAN}{t['name']:<26}{RESET} [{t.get('source')}] {str(t.get('description') or '')[:64]}")
                print()
                continue
            if text == "/datasources":
                ds_list = await client.list_datasources()
                print(f"\n{BOLD}数据源清单（共 {len(ds_list)} 个）：{RESET}")
                for ds in ds_list:
                    print(
                        f"  • {GREEN}{ds['name']}{RESET} (`{ds['kind']}`) 表={ds.get('tables_count', 0)} "
                        f"目录={ds.get('catalog_tables_count', 0)}"
                    )
                print()
                continue
            if text == "/calibers":
                cals = await client.list_calibers()
                metrics = cals.get("metrics") or []
                print(f"\n{BOLD}受管语义指标（共 {len(metrics)} 个）：{RESET}")
                for m in metrics[:25]:
                    print(f"  • {MAGENTA}{m.get('key')}{RESET} ({m.get('name')}) — `{m.get('sql_expression')}`")
                print()
                continue
            if text == "/permissions":
                perms = await client.list_permissions(status="all", limit=15)
                print(f"\n{BOLD}权限审批记录（最近 {len(perms)} 条）：{RESET}")
                for p in perms:
                    print(f"  • `{p['id']}` [{p['status']}] `{p['tool_name']}` — {p.get('summary')}")
                print()
                continue
            if text.startswith("/compact"):
                arg = text[len("/compact") :].strip()
                keep = max(1, min(50, int(arg))) if arg.isdigit() else 4
                try:
                    cres = await client.compact_session(cur_sid, keep_recent=keep)
                    print(f"  {GREEN}✓ 会话压缩完成：压缩 {cres.get('compacted_turns')} 轮，保留 {cres.get('remaining_turns')} 轮（证据台账 {cres.get('evidence_count')} 项完整保留）{RESET}")
                except Exception as exc:  # noqa: BLE001
                    print(f"  {RED}压缩失败：{exc}{RESET}")
                continue
            if text.startswith("/proof"):
                out_arg = text[len("/proof") :].strip() or f"harness-{cur_sid}.proof.json"
                try:
                    proof_obj = await client.export_proof_json(cur_sid)
                    out_path = Path(out_arg).resolve()
                    out_path.write_text(json.dumps(proof_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    print(f"  {GREEN}✓ 已导出密码学证据包：{out_path}{RESET}")
                except Exception as exc:  # noqa: BLE001
                    print(f"  {RED}导出失败：{exc}{RESET}")
                continue
            if text.startswith("/export"):
                out_arg = text[len("/export") :].strip() or f"harness-{cur_sid}.archive.json"
                archive = await client.export_session(cur_sid)
                out_path = Path(out_arg).resolve()
                out_path.write_text(json.dumps(archive, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                print(f"  {GREEN}✓ 已导出可迁移会话归档：{out_path}{RESET}")
                continue
            if text == "/sync":
                try:
                    sres = await client.sync_workspace()
                    print(f"  {GREEN}✓ 工作区同步完成：{json.dumps(sres, ensure_ascii=False)}{RESET}")
                except Exception as exc:  # noqa: BLE001
                    print(f"  {RED}工作区同步失败：{exc}{RESET}")
                continue
            if text.startswith("/switch"):
                target_sid = text[len("/switch") :].strip()
                if not target_sid:
                    print(f"  {YELLOW}用法: /switch <session_id>{RESET}")
                    continue
                try:
                    switched = await client.get_session(target_sid)
                    cur_sid = str(switched["id"])
                    cur_mode = switched.get("mode") or cur_mode  # type: ignore[assignment]
                    print(f"  {GREEN}✓ 已切换至会话 `{cur_sid}` [{cur_mode}]{RESET}")
                except Exception as exc:  # noqa: BLE001
                    print(f"  {RED}{exc}{RESET}")
                continue
            if text == "/delete":
                await client.delete_session(cur_sid)
                fresh = await client.create_session(mode=cur_mode)
                cur_sid = str(fresh["id"])
                print(f"  {GREEN}✓ 已删除旧会话并新建会话 `{cur_sid}`{RESET}")
                continue

            await _execute_streamed_turn(client, cur_sid, text, mode=cur_mode)
    finally:
        await client.aclose()


def run_tui(
    *,
    server_url: str | None = None,
    api_key: str | None = None,
    mode: HarnessMode = "governed",
    session_id: str | None = None,
) -> None:
    if not sys.stdin.isatty():
        raise RuntimeError("当前终端不是交互式 TTY，请改用 `agentlab run \"...\"` 执行无头任务。")
    asyncio.run(run_tui_async(server_url=server_url, api_key=api_key, mode=mode, session_id=session_id))
