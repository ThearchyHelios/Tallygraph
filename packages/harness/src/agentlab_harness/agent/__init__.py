"""6. `agent` — 多模式主循环与专职核查子 Agent 执行器（对标 OpenCode `agent/`）。

定义三类主模式（Primary Modes）与三类专职子 Agent（Subagents）：
- 主模式：
  - `explore`   : 快速直查探索，无歧义数字自动回指绑定，认知诊断非阻塞提示；
  - `governed`  : 严格受管出具，禁止正文裸写业务数字，未过认知 LSP 自动打回重修，产出 `formal / degraded / withheld` 三档凭证；
  - `architect` : 工作流 DAG 编排与门禁、数据目录治理、受管口径等价证明与 OSI/MetricFlow 互操作。
- 专职子 Agent（支持 `@blind-recompute`、`@adversary`、`@cataloger` 显式调用或主 Agent 委派）：
  - `blind-recompute` : 双盲独立复算（屏蔽主会话 SQL 与答案，独立取数并用 `sql_semantics.explain_sql_diff` 对账）；
  - `adversary`       : 反方审稿核查（专门挑剔主会话遗漏的有效行过滤、空区间假 0、口径偏差与混杂维度）；
  - `cataloger`       : 数据目录探查起草员（自动检视表结构、提议粒度、业务日期与度量可加性事实）。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
import asyncio
import json
import os
import re
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from agentlab_harness.config import HarnessConfig
from agentlab_harness.diagnostics import ResponseDiagnosticsReport, diagnose_response
from agentlab_harness.permission import PermissionDeniedError

if TYPE_CHECKING:
    from langchain_core.messages import BaseMessage
    from langchain_core.tools import BaseTool
    from agentlab_harness.tool import HarnessToolContext


@dataclass(frozen=True)
class AgentProfile:
    name: str
    kind: str = "primary"
    label: str = ""
    description: str = ""
    max_steps: int = 8
    system_prompt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _time_banner() -> str:
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    return f"当前东八区时间：{now.strftime('%Y-%m-%d %H:%M:%S')}（今天：{now.date().isoformat()}）。"


COMMON_EPISTEMIC_RULES = """\
【AgentLab Harness 铁律：数据来源可依；语义、追溯可查】
1. 禁止凭记忆编造任何业务数据、表名或字段名；写 SQL 前若不确定表结构与数据目录事实，先调 `datasource_schema` 或 `caliber_list`。
2. 优先复用标准受管口径：若 `caliber_list` 中已有匹配指标，优先调用 `caliber_query`，保证口径一致。
3. 严守数据目录防错事实：遵守表粒度（grain）、约定业务日期列（business_date）、有效记录过滤条件（valid_filter），严禁对存量列（stock）跨时间直接求和，严禁对比率列（ratio）直接求平均。
4. 算术下沉与可点击引用：所有加总、差值、占比、涨跌幅一律在 SQL 或确定性分析算子（`analysis_*`）中算出：
   - 引用查询快照单元格写 `[[v:Q1.r0.列名]]`（渲染时直接替换为格式化数值，切勿在标记前后重复写裸数字！）；
   - 引用多行结果表写 `[[table:Q1]]`；
   - 引用确定性分析结论写 `[[a:A1]]`。
5. 异动归因与因果认识论纪律：当用户追问指标异动原因（为什么下跌/突增、根因排查、事件下钻）时，优先调用 `attribution_investigate` 执行四步漏斗归因；汇报归因结论时须定位到第二档「统计共变与队列富集线索」（非反事实因果干预证明），且**严禁**将 `pruned_background_events`（已被正常对照组排除的全局背景噪声事件）表述为导致异动的原因。
6. 企业决策智能铁律（规范性决策）：当用户询问「在当前约束下应采取什么行动、选哪个方案、怎么报价/分配/处置」等规范性决策问题时，必须先调用 `decision_list_methods` 与 `decision_evaluate` 走确定性求解与 7 阶段门禁；严禁由大模型心算数字或输出单向拍脑袋建议，数据缺失或超方法边界时必须如实呈现 `NEEDS_INPUT` / `REFUSED` 与完整替代方案权衡。
"""

AGENT_PROFILES: dict[str, AgentProfile] = {
    "explore": AgentProfile(
        name="explore",
        kind="primary",
        label="探索直查 (Explore)",
        description="敏捷数据探索与归因分析，自动回指绑定无歧义数字并实时展示认知 LSP 提示。",
        max_steps=8,
        system_prompt=(
            "你是 AgentLab Harness 的「探索直查 Agent（explore 模式）」。\n"
            + COMMON_EPISTEMIC_RULES
            + "\n以最少轮次高效查清事实、给出简洁结构化结论。"
        ),
    ),
    "governed": AgentProfile(
        name="governed",
        kind="primary",
        label="受管出具 (Governed)",
        description="严格零幻觉出具模式：强制显式单元格/口径/分析引用，认知 LSP 门禁自动打回裸数字与目录违规，输出三档出具契约。",
        max_steps=10,
        system_prompt=(
            "你是 AgentLab Harness 的「受管出具 Agent（governed 模式）」。\n"
            + COMMON_EPISTEMIC_RULES
            + "\n【受管出具强制门禁】\n"
            "- 正文出现的每一个业务结论数字，**必须**使用 `[[v:Qn.rR.列名]]`、`[[table:Qn]]` 或 `[[a:An]]` 引用标记，任何手写裸数字都会被 Harness 门禁拦截打回！\n"
            "- 若查询触发了 `sqlcheck.*` 错误或空区间全零列告警，必须先修正查询或如实声明区间无数据，严禁硬出。"
        ),
    ),
    "architect": AgentProfile(
        name="architect",
        kind="primary",
        label="编排与语义架构师 (Architect)",
        description="面向数据目录治理、受管口径等价证明、OSI/MetricFlow 开放互转及 DAG 工作流编排与固化。",
        max_steps=12,
        system_prompt=(
            "你是 AgentLab Harness 的「编排与语义架构师（architect 模式）」。\n"
            + COMMON_EPISTEMIC_RULES
            + "\n你擅长审查数据目录（`catalog_*`）、证明 SQL 与受管口径等价性（`caliber_prove_sql`）、"
            "互转 OSI / dbt MetricFlow 规范（`caliber_interchange`），以及检查/固化受管 DAG 工作流（`workflow_*`）。"
        ),
    ),
    "decision": AgentProfile(
        name="decision",
        kind="primary",
        label="企业决策协同助手 (Decision)",
        description="面向规范性企业决策（急单报价、呆滞料处置、采购分配、促销定价）：负责意图界定、调用确定性求解器与解释多方案权衡。",
        max_steps=10,
        system_prompt=(
            "你是 AgentLab Harness 的「企业决策协同助手（decision 模式）」，严格遵循「计算归确定性引擎，理解与解释归语言模型」。\n"
            + COMMON_EPISTEMIC_RULES
            + "\n【7 阶段决策执行协议】\n"
            "- 先调用 `decision_list_methods` 确认适用的垂直求解方法与必填业务事实；\n"
            "- 若缺关键事实，优先通过只读数据源或 `caliber_query` 取实数，切勿编造默认值；仍缺失时明确列出缺失项；\n"
            "- 调用 `decision_evaluate` 获取确定性方案对比、硬约束校验与证据链，用业务高管能看懂的语言总结推荐方案、基线对比、风险前提与所需审批角色。"
        ),
    ),
}

SUBAGENT_PROFILES: dict[str, AgentProfile] = {
    "blind-recompute": AgentProfile(
        name="blind-recompute",
        kind="subagent",
        label="双盲独立复算 (@blind-recompute)",
        description="完全隔离主会话 SQL 与答案，仅凭原始问题与表结构独立写 SQL 取数，并用 AST 语义证明器与主会话对账。",
        max_steps=5,
        system_prompt=(
            "你是双盲复算核查员（@blind-recompute）。你看不到主分析员写的 SQL 或数值。\n"
            "请仅根据原始问题、数据目录与数据源表结构，独立编写最严谨的只读验证 SQL 取数，并用 `[[v:Q1.r0.列名]]` 汇报你的独立复算结果。"
        ),
    ),
    "adversary": AgentProfile(
        name="adversary",
        kind="subagent",
        label="反方审稿核查 (@adversary)",
        description="审视主会话查询与结论中的潜在漏洞：漏掉的作废单过滤、空区间假 0、幸存者偏差或口径漂移。",
        max_steps=6,
        system_prompt=(
            "你是反方审稿人（@adversary）。你的职责不是附和主结论，而是用只读查询与数据目录检查挑战主结论：\n"
            "核查是否遗漏有效记录条件、是否存在日期区间无数据导致的假 0、是否与受管口径存在差异、是否有被掩盖的细分异常维度。"
        ),
    ),
    "cataloger": AgentProfile(
        name="cataloger",
        kind="subagent",
        label="目录探查起草员 (@cataloger)",
        description="探查物理表结构与样本取值分布，向数据目录提议粒度、约定业务日期、有效记录条件与度量可加性。",
        max_steps=8,
        system_prompt=(
            "你是数据目录治理专员（@cataloger）。请查看目标数据源表结构、执行必要的只读探查查询，"
            "并调用 `catalog_propose_fact` 提议清晰的粒度（grain）、业务日期列（business_date）、有效过滤条件（valid_filter）与列度量类型。"
        ),
    ),
    "investigator": AgentProfile(
        name="investigator",
        kind="subagent",
        label="自主异动归因调查员 (@investigator)",
        description="执行 L0→L3 四步确定性漏斗归因（MAD 门禁、因子拆解、异动实体队列定位、跨源对象多跳穿透与对照组事件富集剪除）。",
        max_steps=8,
        system_prompt=(
            "你是自主异动归因调查员（@investigator）。\n"
            + COMMON_EPISTEMIC_RULES
            + "\n请调用 `attribution_investigate` 完成四步漏斗穿透，使用 `[[v:Qn.rR.列名]]` 与 `[[a:An]]` 引用全部数值，"
            "如实区分富集异常事件与已被正常对照组剪除的背景噪声事件。"
        ),
    ),
}


def parse_subagent_mention(prompt: str) -> tuple[str | None, str]:
    """识别形如 `@blind-recompute ...` 或 `@investigator ...` 的显式子 Agent 调用。"""
    m = re.match(
        r"^\s*@(blind-recompute|adversary|cataloger|investigator)\b\s*(.*)$",
        prompt.strip(),
        flags=re.DOTALL | re.I,
    )
    if not m:
        return None, prompt
    sub_name = m.group(1).lower()
    rest = m.group(2).strip()
    return sub_name, rest


def _extract_msg_text(msg: BaseMessage) -> str:
    content = msg.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") in (None, "text"):
                parts.append(str(item.get("text") or ""))
        return "".join(parts)
    return str(content or "")


async def _resolve_live_or_mock_model(config: HarnessConfig) -> tuple[Any, str, bool]:
    """解析模型实例，支持：
    1. 显式 `kind="mock"` 离线确定性模式；
    2. 工作区 `agentlab.json` / 嵌入式 `HarnessModelConfig` 直接声明外部 LLM（`kind`/`base_url`/`api_key`/`api_key_env`），无需 Web UI 数据库预配置；
    3. `AGENTLAB_LLM_*` 环境变量快捷接入（`AGENTLAB_LLM_KIND` / `AGENTLAB_LLM_BASE_URL` / `AGENTLAB_LLM_API_KEY` / `AGENTLAB_LLM_MODEL`）；
    4. 主库 `Provider` 配置表，未配置时安全降级为 `MockChatModel`。
    """
    from app.db.base import SessionLocal
    from app.db.models import Provider
    from app.providers.budget import DEFAULT_FALLBACK_MAX_TOKENS, MAX_OUTPUT_TOKENS, wrap_budget_fallback
    from app.providers.factory import ModelSpec, ProviderNotConfigured, build_chat_model, get_chat_model
    from app.providers.mock_model import MockChatModel

    mcfg = config.model
    if mcfg.kind == "mock":
        mname = mcfg.model or "mock-fast"
        return MockChatModel(model_name=mname), f"mock/{mname}", True

    effective_max_tokens = mcfg.max_tokens or MAX_OUTPUT_TOKENS
    spec = ModelSpec(
        provider=mcfg.provider,
        model=mcfg.model,
        temperature=mcfg.temperature,
        max_tokens=effective_max_tokens,
    )

    # 声明式外部模型或 AGENTLAB_LLM_* 环境变量直连（支持外部项目零数据库配置开箱即用）
    env_base = os.environ.get("AGENTLAB_LLM_BASE_URL") or None
    env_key = os.environ.get("AGENTLAB_LLM_API_KEY") or None
    env_kind = os.environ.get("AGENTLAB_LLM_KIND") or None
    env_model = os.environ.get("AGENTLAB_LLM_MODEL") or None

    has_inline = bool(mcfg.kind or mcfg.base_url or mcfg.api_key or mcfg.api_key_env)
    has_env_llm = bool(env_base or env_key or env_kind)

    if has_inline or has_env_llm:
        eff_base = mcfg.base_url or env_base
        eff_kind = mcfg.kind or env_kind or ("openai_compatible" if eff_base else "openai")
        eff_model = mcfg.model or env_model
        if not eff_model:
            eff_model = {
                "anthropic": "claude-sonnet-5",
                "openai": "gpt-5.2",
                "openai_compatible": "gpt-4o-mini",
            }.get(eff_kind, "gpt-5.2")

        eff_key = mcfg.api_key
        if not eff_key and mcfg.api_key_env:
            eff_key = os.environ.get(mcfg.api_key_env)
        if not eff_key:
            eff_key = env_key
        if not eff_key and eff_kind == "anthropic":
            eff_key = os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")
        elif not eff_key and eff_kind == "openai":
            eff_key = os.environ.get("OPENAI_API_KEY")

        # 若外部声明缺少必需密钥（除允许无密钥的本地 openai_compatible 服务外），回退 DB/mock
        if eff_kind == "openai_compatible" and not eff_base:
            pass
        elif eff_kind in ("openai", "anthropic") and not eff_key:
            pass
        else:
            transient = Provider(
                id="harness-inline",
                name=mcfg.provider or f"inline-{eff_kind}",
                kind=eff_kind,
                base_url=eff_base,
                api_key=eff_key,
                default_model=eff_model,
                enabled=True,
                extra={"headers": dict(mcfg.headers)} if mcfg.headers else {},
            )
            inline_spec = ModelSpec(
                provider=transient.name,
                model=eff_model,
                temperature=mcfg.temperature,
                max_tokens=effective_max_tokens,
            )
            try:
                chat_model = build_chat_model(transient, inline_spec)
                is_mock = isinstance(chat_model, MockChatModel)
                if not is_mock:
                    chat_model = wrap_budget_fallback(
                        chat_model,
                        inline_spec,
                        eff_model,
                        fallback=DEFAULT_FALLBACK_MAX_TOKENS,
                        provider=transient,
                    )
                return chat_model, f"{eff_kind}/{eff_model}", is_mock
            except Exception:  # noqa: BLE001
                pass

    async with SessionLocal() as db:
        try:
            chat_model, label = await get_chat_model(db, spec)
            is_mock = isinstance(chat_model, MockChatModel) or "mock" in str(label).lower()
            if not is_mock:
                chat_model = wrap_budget_fallback(
                    chat_model,
                    spec,
                    label,
                    fallback=DEFAULT_FALLBACK_MAX_TOKENS,
                    get_model=get_chat_model,
                )
            return chat_model, label, is_mock
        except ProviderNotConfigured:
            return MockChatModel(), "mock/deterministic-harness", True
        except Exception:  # noqa: BLE001
            return MockChatModel(), "mock/deterministic-harness", True


_ATTRIBUTION_INTENT_TOKENS = (
    "为什么", "原因", "归因", "异动", "暴跌", "下跌", "下降", "突增", "飙升", "排查", "下钻", "根因",
    "why", "attribute", "attribution", "root cause", "drop", "spike",
)


def _render_governed_attribution_draft(tree: dict[str, Any], ctx: HarnessToolContext) -> str:
    """将 `ATn` 归因证据树渲染为零裸数字、100% 单元格/分析结论引用的受管合规报告。"""
    stages = tree.get("stages") or {}
    l0 = stages.get("l0_gate") or {}
    l1 = stages.get("l1_factors") or {}
    l2 = stages.get("l2_entities") or {}
    l3 = stages.get("l3_topology_events") or {}

    mname = str(tree.get("metric_name") or tree.get("metric_key") or "")
    unit = str(tree.get("unit") or l0.get("unit") or "").strip()
    scope_label = str(tree.get("scope_label") or l0.get("scope_label") or "").strip() or "全量口径（未限定单个对象）"
    verdict = str(tree.get("verdict") or "")

    base_p = str(l0.get("base_period") or tree.get("base_period") or "")
    base_wd = str(l0.get("base_weekday") or "")
    target_p = str(l0.get("target_period") or tree.get("target_period") or "")
    target_wd = str(l0.get("target_weekday") or "")
    base_disp = f"{base_p}（{base_wd}）" if base_wd else base_p
    target_disp = f"{target_p}（{target_wd}）" if target_wd else target_p
    cmp_mode = str(l0.get("comparison_mode") or "")
    cmp_label = (
        "同星期周同比对比"
        if cmp_mode == "wow_same_weekday"
        else ("自定义对比期" if cmp_mode == "custom" else "相邻期对比")
    )
    unit_suffix = f"（指标单位：`{unit}`）" if unit else ""

    lines: list[str] = [f"### 指标「{mname}」多级漏斗异动归因报告"]
    lines.append(f"- **统计范围与对比窗口**：范围 `{scope_label}` · {cmp_label}：{base_disp} → {target_disp}{unit_suffix}。")
    if tree.get("used_unconfirmed_topology"):
        lines.append("> 提示：本次探索包含尚未人工确认的候选拓扑路径，仅供探索参考。")

    comp_warn = str(l0.get("comparability_warning") or "").strip()
    if comp_warn:
        lines.append(f"> 数据完整度提示：{comp_warn}，请核实目标期数据是否已完整入库。")

    q0 = str(l0.get("query_ref") or "")
    a0 = str(l0.get("analysis_ref") or "")
    q0_entry = ctx.evidence_catalog.get(q0) or {}
    q0_cols = list(q0_entry.get("columns") or [])
    q0_rc = int(q0_entry.get("row_count") or 0)
    last_r = int(l0["target_row_index"]) if isinstance(l0.get("target_row_index"), int) else max(0, q0_rc - 1)
    prev_r = int(l0["base_row_index"]) if isinstance(l0.get("base_row_index"), int) else max(0, q0_rc - 2)
    prev_day_r = l0.get("prev_day_row_index")
    m_col = q0_cols[-1] if len(q0_cols) >= 2 else ""

    seasonality = l0.get("seasonality") if isinstance(l0.get("seasonality"), dict) else {}
    use_sw_gate = bool(seasonality.get("use_same_weekday_gate") and cmp_mode != "custom")

    def _append_quality_warnings() -> None:
        dq_list = [w for w in (tree.get("data_quality_warnings") or []) if isinstance(w, dict)]
        if not dq_list:
            return
        lines.append("- **口径与数据质量提示**：")
        for dq in dq_list[:3]:
            code = str(dq.get("code") or "")
            if code == "ratio_over_100":
                pk_p = str(dq.get("peak_period") or "")
                pk_r = dq.get("peak_row_index")
                pk_cite = (
                    f"（峰值出现在 {pk_p}，取值 [[v:{q0}.r{pk_r}.{m_col}]]）"
                    if (q0 and m_col and isinstance(pk_r, int) and 0 <= pk_r < q0_rc)
                    else (f"（峰值出现在 {pk_p}）" if pk_p else "")
                )
                lines.append(
                    f"  - 历史序列存在突破百分制上限的异常期次{pk_cite}，建议核查分子分母口径或单班/全天时长分母定义。"
                )
            elif code == "scale_regime_shift":
                sp = str(dq.get("shift_period") or "")
                lines.append(
                    f"  - 历史序列在 {sp or '中途'} 前后发生显著量纲跳变（疑似小数口径与百分数口径切换），跨期对比应限定同标度窗口。"
                )
            elif code == "zero_periods_present":
                lines.append("  - 近期历史序列包含零值期次（可能为节假日停产或未报工），已由稳健中位数基线自动抵抗拉偏。")
            elif code == "ratio_negative":
                lines.append("  - 历史序列存在负值记录，建议核查源表异常数据。")

    a0_cite = f"[[a:{a0}]]" if (a0 and a0 in ctx.evidence_catalog) else ""
    if verdict == "normal_fluctuation":
        if use_sw_gate:
            sw_wd = str(seasonality.get("target_weekday") or target_wd or "同星期")
            lines.append(
                f"- **波动基线门禁**：检测到显著工作日/周末周期效应，已切换至历史{sw_wd}稳健基线校验；"
                f"当前目标期 {target_disp} 位于历史{sw_wd}常规波动带内，已按纪律早停不作过度下钻（常规全序列基线参考：{a0_cite or '已记录'}）。"
            )
        elif a0_cite:
            lines.append(f"- **波动基线门禁**：{a0_cite}；当前目标期位于历史稳健基线带内，已按纪律早停不作过度下钻。")
        else:
            lines.append("- **波动基线门禁**：当前目标期位于历史稳健基线带内，已按纪律早停不作过度下钻。")
        if q0 and m_col and q0_rc >= 2:
            val_line = (
                f"- **对比期与目标期实测值**：对比基期 {base_disp} 取值 [[v:{q0}.r{prev_r}.{m_col}]]，"
                f"目标期 {target_disp} 取值 [[v:{q0}.r{last_r}.{m_col}]]"
            )
            if (
                isinstance(prev_day_r, int)
                and 0 <= prev_day_r < q0_rc
                and prev_day_r != prev_r
                and seasonality.get("prev_day_period")
            ):
                pd_disp = (
                    f"{seasonality['prev_day_period']}（{seasonality.get('prev_day_weekday')}）"
                    if seasonality.get("prev_day_weekday")
                    else str(seasonality["prev_day_period"])
                )
                val_line += f"；前一日 {pd_disp} 实测值 [[v:{q0}.r{prev_day_r}.{m_col}]]（仅供参考）"
            lines.append(val_line + "。")
        _append_quality_warnings()
        return "\n".join(lines)
    if verdict == "partial_target_halted":
        lines.append(
            f"- **波动基线门禁**：{a0_cite + ' ' if a0_cite else ''}目标期次 {target_disp} 尚未完结，已拦截跨层下钻以避免半期数据误判。"
        )
        return "\n".join(lines)

    if l0.get("force_drilled"):
        lines.append(
            f"- **波动基线门禁（已启用强制下钻）**：{a0_cite + '；' if a0_cite else ''}"
            "常规基线门禁未检出显著超界，本次应指令强制展开下钻拆因。"
        )
    elif use_sw_gate:
        sw_wd = str(seasonality.get("target_weekday") or target_wd or "同星期")
        lines.append(
            f"- **波动基线门禁**：检测到工作日/周末周期效应，按历史{sw_wd}稳健水平基线校验目标期 {target_disp} 已超出常规范围"
            + (f"（全序列基线参考：{a0_cite}）" if a0_cite else "")
            + "。"
        )
    elif a0_cite:
        lines.append(f"- **波动基线门禁**：{a0_cite}")
    if q0 and m_col and q0_rc >= 2:
        val_line = (
            f"- **对比期与目标期实测值**：对比基期 {base_disp} 取值 [[v:{q0}.r{prev_r}.{m_col}]]，"
            f"目标期 {target_disp} 取值 [[v:{q0}.r{last_r}.{m_col}]]"
        )
        if (
            isinstance(prev_day_r, int)
            and 0 <= prev_day_r < q0_rc
            and prev_day_r != prev_r
            and seasonality.get("prev_day_period")
        ):
            pd_disp = (
                f"{seasonality['prev_day_period']}（{seasonality.get('prev_day_weekday')}）"
                if seasonality.get("prev_day_weekday")
                else str(seasonality["prev_day_period"])
            )
            val_line += f"；前一日 {pd_disp} 实测值 [[v:{q0}.r{prev_day_r}.{m_col}]]（仅供参考）"
        lines.append(val_line + "。")
    _append_quality_warnings()

    if l1.get("performed"):
        a1 = str(l1.get("analysis_ref") or "")
        dom = [f"「{f.get('metric_name') or f.get('metric_key')}」" for f in (l1.get("factors") or []) if not f.get("pruned")]
        pruned_f = [f"「{f.get('metric_name') or f.get('metric_key')}」" for f in (l1.get("factors") or []) if f.get("pruned")]
        a1_part = f"[[a:{a1}]] " if (a1 and a1 in ctx.evidence_catalog) else ""
        focal_label = "、".join(dom) or f"「{l1.get('focal_metric_name') or l1.get('focal_metric_key')}」"
        pruned_suffix = f"（已剪除平稳分支 {'、'.join(pruned_f)}）。" if pruned_f else "。"
        lines.append(
            f"- **构成因子拆解**：{a1_part}核心变动叶指标锁定为 {focal_label}{pruned_suffix}"
        )

    if l2.get("performed"):
        a2 = str(l2.get("analysis_ref") or "")
        q2 = str(l2.get("query_ref") or "")
        a2_part = f"[[a:{a2}]] " if (a2 and a2 in ctx.evidence_catalog) else ""
        anom_list = "、".join(f"「{x}」" for x in (l2.get("anomalous_cohort") or [])[:6])
        lines.append(
            f"- **对象队列定位**：{a2_part}在「{l2.get('entity_label')}」维度定位出偏离对象队列（{anom_list}），"
            "并划分其余平稳对象组成正常对照组。"
        )
        if q2 and q2 in ctx.evidence_catalog:
            lines.append(f"\n[[table:{q2}]]\n")

    if l3.get("performed"):
        for hop in l3.get("hops_traversed") or []:
            m_ents = "、".join(f"「{x}」" for x in (hop.get("mapped_anomalous_entities") or [])[:5])
            qh = str(hop.get("query_ref") or "")
            lines.append(
                f"- **对象拓扑穿透**：由「{hop['from_entity_key']}」沿「{hop['relation_type']}」关系穿透至「{hop['target_entity_key']}」，锁定关联上游对象 {m_ents}。"
            )
            if qh and qh in ctx.evidence_catalog:
                lines.append(f"\n[[table:{qh}]]\n")

        for cc in l3.get("cochange_drivers") or []:
            acc = str(cc.get("analysis_ref") or "")
            if acc and acc in ctx.evidence_catalog:
                lines.append(f"- **上游指标伴随波动（「{cc['driver_metric_name']}」）**：[[a:{acc}]]")

        for ev in l3.get("enriched_events") or []:
            adev = str(ev.get("differ_analysis_ref") or "")
            qev = str(ev.get("stat_query_ref") or "")
            qsmp = str(ev.get("sample_query_ref") or "")
            adev_part = f"[[a:{adev}]]；" if (adev and adev in ctx.evidence_catalog) else ""
            lines.append(
                f"- **富集事件「{ev['event_type']}」**（实体「{ev['entity_label']}」）："
                f"{adev_part}在偏离对象队列中呈现统计富集（属统计共变与队列富集线索）。"
            )
            if qev and qev in ctx.evidence_catalog:
                lines.append(f"\n[[table:{qev}]]\n")
            if qsmp and qsmp in ctx.evidence_catalog:
                lines.append(f"\n[[table:{qsmp}]]\n")

        for pev in l3.get("pruned_background_events") or []:
            lines.append(
                f"- **已剪除背景噪声事件「{pev['event_type']}」**：在正常对照组与偏离组中同步高频出现，已按对照组检验作为全局背景噪声剪除。"
            )

    return "\n".join(lines)


async def _match_metric_for_question(question: str) -> Any | None:
    from app.data.semantic_metrics import list_metrics
    from app.db.base import SessionLocal

    q_lower = question.lower()
    async with SessionLocal() as db:
        metrics = await list_metrics(db, status="enabled")
        for m in metrics:
            names_to_check = [m.key.lower(), (m.name or "").lower(), *[str(a).lower() for a in (m.aliases or [])]]
            if any(tok and tok in q_lower for tok in names_to_check):
                db.expunge(m)
                return m
        if metrics:
            db.expunge(metrics[0])
            return metrics[0]
    return None


async def _run_deterministic_offline_agent(
    *,
    question: str,
    ctx: HarnessToolContext,
) -> str:
    """无外部模型 API Key 时的确定性零幻觉执行路径：真实查库 / 调口径 / 四步漏斗归因 -> 生成单元格引用草稿。"""
    from sqlalchemy import select

    from agentlab_harness.attribution import run_autonomous_attribution
    from agentlab_harness.tool import execute_and_record_query
    from app.data.introspect import introspect as introspect_datasource
    from app.data.semantic_metrics import compile_metric_sql, list_metrics
    from app.db.base import SessionLocal
    from app.db.models import DataSource

    q_lower = question.lower()
    is_attr_intent = any(tok in q_lower for tok in _ATTRIBUTION_INTENT_TOKENS)
    if is_attr_intent:
        target_m = await _match_metric_for_question(question)
        if target_m is not None:
            m_date = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", question)
            t_period = m_date.group(1) if m_date else None
            tree = await run_autonomous_attribution(
                ctx,
                metric_key=target_m.key,
                target_period=t_period,
            )
            return _render_governed_attribution_draft(tree, ctx)
    async with SessionLocal() as db:
        metrics = await list_metrics(db)
        matched_metric = None
        for m in metrics:
            names_to_check = [m.key.lower(), (m.name or "").lower(), *[str(a).lower() for a in (m.aliases or [])]]
            if any(tok and tok in q_lower for tok in names_to_check):
                matched_metric = m
                break
        if matched_metric is None and metrics and ("口径" in question or "指标" in question):
            matched_metric = metrics[0]

        if matched_metric is not None:
            ds = await db.get(DataSource, matched_metric.source_id)
            if ds is not None:
                compiled_sql, _ = compile_metric_sql(matched_metric, source=ds)
                sql = str(compiled_sql)
                ds_name = ds.name
                m_key = matched_metric.key
                m_name = matched_metric.name
            else:
                ds_name = ""
                sql = ""
                m_key = ""
                m_name = ""
        else:
            ds_name = ""
            sql = ""
            m_key = ""
            m_name = ""

        if not sql:
            sources = list((await db.execute(select(DataSource).order_by(DataSource.created_at.desc()))).scalars())
            if not sources:
                return "当前工作区尚未接入任何数据源。请先通过 `agentlab init` 配置数据源或在数据页接入表格/数据库。"
            chosen_ds = next((s for s in sources if s.name.lower() in q_lower), sources[0])
            schema_data = chosen_ds.schema_cache if isinstance(chosen_ds.schema_cache, dict) else None
            if not schema_data or not schema_data.get("tables"):
                schema_data = await introspect_datasource(chosen_ds)
                chosen_ds.schema_cache = schema_data
                await db.commit()
            tables_map = (schema_data or {}).get("tables") or {}
            if not tables_map:
                return f"数据源 `{chosen_ds.name}` 中暂无可查询的物理表。"

            chosen_table = next((t for t in tables_map if t.lower() in q_lower), next(iter(tables_map.keys())))
            cols = (tables_map.get(chosen_table) or {}).get("columns") or []
            num_cols = [
                str(c["name"])
                for c in cols
                if any(
                    kw in str(c.get("type") or "").upper()
                    for kw in ("INT", "REAL", "NUM", "DEC", "FLOAT", "DOUBLE", "MONEY")
                )
                and not str(c["name"]).lower().endswith("id")
            ]
            ds_name = chosen_ds.name
            if num_cols:
                agg_col = num_cols[0]
                sql = (
                    f'SELECT COUNT(*) AS record_count, SUM("{agg_col}") AS total_{agg_col} '
                    f'FROM "{chosen_table}"'
                )
            else:
                sql = f'SELECT COUNT(*) AS record_count FROM "{chosen_table}"'

    alias, snap, diag = await execute_and_record_query(
        ctx,
        datasource_name=ds_name,
        sql=sql,
        direct_metric_key=m_key or None,
    )
    cols = snap["columns"]
    rows = snap["rows"]
    if not rows or not cols:
        return f"已完成对数据源「{ds_name}」的受管查询（证据 {alias}），当前条件下未返回记录。"

    bullet_refs = [f"- **`{col}`**：[[v:{alias}.r0.{col}]]" for col in cols[:6]]
    header = (
        f"基于受管语义指标「{m_name}」在数据源「{ds_name}」上的核实结果："
        if m_key
        else f"基于数据源「{ds_name}」的受管只读查询核实结果："
    )
    out_lines = [header, "", *bullet_refs]
    if len(rows) > 1:
        out_lines.extend(["", f"[[table:{alias}]]"])
    if diag.caliber_proof and diag.caliber_proof.status in ("equivalent_proven", "caliber_direct"):
        out_lines.extend(["", f"> 口径核验：{diag.caliber_proof.summary}"])
    return "\n".join(out_lines)


async def run_subagent_verification(
    *,
    subagent_name: str,
    question: str,
    primary_ctx: HarnessToolContext,
) -> dict[str, Any]:
    """执行专职子 Agent（`@blind-recompute` / `@adversary` / `@cataloger`）并生成结构化核查报告。"""
    from agentlab_harness.tool import HarnessToolContext
    from app.data.sql_semantics import explain_sql_diff

    profile = SUBAGENT_PROFILES.get(subagent_name)
    if profile is None:
        raise ValueError(f"未知的子 Agent `{subagent_name}`，支持：{', '.join(SUBAGENT_PROFILES)}")

    primary_ctx.bus.publish(
        "subagent.started",
        session_id=primary_ctx.session_id,
        turn_id=primary_ctx.turn_id,
        run_id=primary_ctx.run_id,
        data={"subagent": subagent_name, "label": profile.label, "question": question},
    )

    if subagent_name == "blind-recompute":
        # 双盲隔离上下文：不共享主会话已经跑过的 evidence_catalog！
        blind_ctx = HarnessToolContext(
            session_id=primary_ctx.session_id,
            turn_id=f"{primary_ctx.turn_id}_blind",
            run_id=primary_ctx.run_id,
            mode="governed",
            config=primary_ctx.config,
            evidence_catalog={},
            masked_columns=dict(primary_ctx.masked_columns),
            always_allowed=set(primary_ctx.always_allowed),
            interactive_permissions=primary_ctx.interactive_permissions,
            bus=primary_ctx.bus,
            permissions=primary_ctx.permissions,
            extra_tools=primary_ctx.extra_tools,
            hooks=primary_ctx.hooks,
            cancel_event=primary_ctx.cancel_event,
        )
        blind_res = await execute_agent_loop(
            profile=profile,
            user_prompt=question,
            history_messages=[],
            ctx=blind_ctx,
            enable_subagent_delegation=False,
        )

        # 将盲算 SQL 与主会话第一条/最新一条查询做形式化 AST 语义对账！
        primary_queries = [
            (k, v)
            for k, v in primary_ctx.evidence_catalog.items()
            if isinstance(v, dict) and v.get("kind") == "query"
        ]
        blind_queries = [
            (k, v)
            for k, v in blind_ctx.evidence_catalog.items()
            if isinstance(v, dict) and v.get("kind") == "query"
        ]
        reconciliation: dict[str, Any] = {"compared": False}
        if primary_queries and blind_queries:
            from app.core.artifact_store import load as load_art

            p_alias, p_q = primary_queries[-1]
            b_alias, b_q = blind_queries[-1]
            eff_dialect = str(p_q.get("dialect") or b_q.get("dialect") or "sqlite")
            try:
                diff = await asyncio.to_thread(
                    explain_sql_diff,
                    str(p_q.get("sql") or ""),
                    str(b_q.get("sql") or ""),
                    dialect=eff_dialect,
                    labels=(f"主会话 {p_alias}", f"双盲复算 {b_alias}"),
                )
                p_snap = load_art(str(p_q.get("artifact") or "")) if p_q.get("artifact") else None
                b_snap = load_art(str(b_q.get("artifact") or "")) if b_q.get("artifact") else None
                p_rows = (p_snap or {}).get("rows") if isinstance(p_snap, dict) else None
                b_rows = (b_snap or {}).get("rows") if isinstance(b_snap, dict) else None
                values_equal = bool(p_rows is not None and b_rows is not None and p_rows == b_rows)
                reconciliation = {
                    "compared": True,
                    "dialect": eff_dialect,
                    "primary_alias": p_alias,
                    "blind_alias": b_alias,
                    "primary_sql": p_q.get("sql"),
                    "blind_sql": b_q.get("sql"),
                    "sql_equivalent": diff.equivalent,
                    "values_equal": values_equal,
                    "differences": [{"aspect": it.aspect, "text": it.text} for it in (diff.items or [])[:8]],
                }
            except Exception as exc:  # noqa: BLE001
                reconciliation = {"compared": False, "note": str(exc)}

        summary = {
            "subagent": subagent_name,
            "label": profile.label,
            "markdown": blind_res["report"].markdown,
            "tier": blind_res["report"].tier,
            "reconciliation": reconciliation,
        }
    elif subagent_name == "investigator":
        from agentlab_harness.attribution import run_autonomous_attribution

        target_m = await _match_metric_for_question(question)
        if target_m is None:
            raise ValueError("当前工作区尚无已启用的语义指标，无法启动 `@investigator` 异动归因调查")
        m_date = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", question)
        t_period = m_date.group(1) if m_date else None
        tree = await run_autonomous_attribution(
            primary_ctx,
            metric_key=target_m.key,
            target_period=t_period,
        )
        _, _, is_mock = await _resolve_live_or_mock_model(primary_ctx.config)
        if is_mock:
            draft = _render_governed_attribution_draft(tree, primary_ctx)
            diag_rep = diagnose_response(
                raw_text=draft,
                evidence_catalog=primary_ctx.evidence_catalog,
                mode=primary_ctx.mode,
                sql_reports=primary_ctx.sql_reports,
                masked_columns=primary_ctx.masked_columns,
                run_id=primary_ctx.run_id,
                cfg=primary_ctx.config.diagnostics,
            )
            inv_md = diag_rep.markdown
            inv_tier = diag_rep.tier
        else:
            from agentlab_harness.attribution import format_attribution_markdown

            sub_res = await execute_agent_loop(
                profile=profile,
                user_prompt=(
                    f"已完成指标 `{target_m.key}` 的确定性四步漏斗归因：\n\n"
                    f"{format_attribution_markdown(tree)}\n\n"
                    f"请据此回答用户问题：{question}"
                ),
                history_messages=[],
                ctx=primary_ctx,
                enable_subagent_delegation=False,
            )
            inv_md = sub_res["report"].markdown
            inv_tier = sub_res["report"].tier

        summary = {
            "subagent": subagent_name,
            "label": profile.label,
            "markdown": inv_md,
            "tier": inv_tier,
            "attribution_alias": tree.get("alias"),
            "attribution_artifact": tree.get("artifact"),
            "verdict": tree.get("verdict"),
            "tree": tree,
        }
    else:
        # @adversary 与 @cataloger：若处于离线/Mock 模式，运行确定性真实审计/目录探查逻辑，避免退化成普通单查
        _, _, is_mock = await _resolve_live_or_mock_model(primary_ctx.config)
        if is_mock and subagent_name == "adversary":
            summary = await _run_deterministic_adversary(question=question, primary_ctx=primary_ctx, profile=profile)
        elif is_mock and subagent_name == "cataloger":
            summary = await _run_deterministic_cataloger(question=question, primary_ctx=primary_ctx, profile=profile)
        else:
            audit_brief = json.dumps(
                {
                    "question": question,
                    "queries": {
                        k: {"source": v.get("source"), "sql": v.get("sql"), "zero_columns": v.get("zero_columns")}
                        for k, v in primary_ctx.evidence_catalog.items()
                        if isinstance(v, dict) and v.get("kind") == "query"
                    },
                    "sql_diagnostics": {k: r.to_dict() for k, r in primary_ctx.sql_reports.items()},
                },
                ensure_ascii=False,
                indent=2,
            )
            sub_res = await execute_agent_loop(
                profile=profile,
                user_prompt=f"请核查以下任务与现有取数上下文：\n{audit_brief}",
                history_messages=[],
                ctx=primary_ctx,
                enable_subagent_delegation=False,
            )
            summary = {
                "subagent": subagent_name,
                "label": profile.label,
                "markdown": sub_res["report"].markdown,
                "tier": sub_res["report"].tier,
            }

    primary_ctx.bus.publish(
        "subagent.completed",
        session_id=primary_ctx.session_id,
        turn_id=primary_ctx.turn_id,
        run_id=primary_ctx.run_id,
        data=summary,
    )
    return summary


async def _run_deterministic_adversary(
    *,
    question: str,
    primary_ctx: HarnessToolContext,
    profile: AgentProfile,
) -> dict[str, Any]:
    """离线/确定性反方审稿：对当前会话全部 Qn/ATn 证据执行目录检查、空结果/截断/口径偏移与未确认拓扑核查。"""
    from sqlalchemy import select
    from agentlab_harness.diagnostics import diagnose_sql
    from app.core.artifact_store import load as load_art
    from app.db.base import SessionLocal
    from app.db.models import DataSource

    findings: list[dict[str, Any]] = []
    queries = [
        (k, v)
        for k, v in primary_ctx.evidence_catalog.items()
        if isinstance(v, dict) and v.get("kind") == "query"
    ]

    async with SessionLocal() as db:
        for alias, entry in queries:
            sql_text = str(entry.get("sql") or "")
            src_name = str(entry.get("source") or "")
            row_count = int(entry.get("row_count") or entry.get("rows") or 0)
            if row_count == 0:
                findings.append(
                    {
                        "alias": alias,
                        "severity": "warning",
                        "code": "adversary.empty_result",
                        "message": f"证据 `{alias}` 返回 0 行记录，请警惕时间区间无数据或过滤条件过严。",
                    }
                )
            if entry.get("truncated"):
                findings.append(
                    {
                        "alias": alias,
                        "severity": "warning",
                        "code": "adversary.truncated",
                        "message": f"证据 `{alias}` 触发了行数截断，全量聚合应在 SQL 层完成。",
                    }
                )
            if entry.get("zero_columns"):
                findings.append(
                    {
                        "alias": alias,
                        "severity": "warning",
                        "code": "adversary.zero_columns",
                        "message": f"证据 `{alias}` 存在全零列 `{', '.join(entry['zero_columns'])}`，须核实是否为空区间假 0。",
                    }
                )
            ds = (
                await db.execute(select(DataSource).where(DataSource.name == src_name))
            ).scalar_one_or_none()
            if ds is not None and sql_text:
                snap = load_art(str(entry.get("artifact") or "")) if entry.get("artifact") else None
                cols = list((snap or {}).get("columns") or entry.get("columns") or [])
                rows = list((snap or {}).get("rows") or [])
                rep = await diagnose_sql(
                    db,
                    alias=alias,
                    source=ds,
                    sql=sql_text,
                    columns=cols,
                    rows=rows,
                    cfg=primary_ctx.config.diagnostics,
                )
                for diag in rep.diagnostics:
                    findings.append(
                        {
                            "alias": alias,
                            "severity": diag.severity,
                            "code": diag.code,
                            "message": diag.message,
                        }
                    )
                if rep.caliber_proof and rep.caliber_proof.status == "divergent":
                    findings.append(
                        {
                            "alias": alias,
                            "severity": "warning",
                            "code": "adversary.caliber_divergent",
                            "message": f"证据 `{alias}` 与受管口径存在差异：{rep.caliber_proof.summary}",
                        }
                    )

    for alias, entry in primary_ctx.evidence_catalog.items():
        if isinstance(entry, dict) and entry.get("kind") == "attribution_tree":
            if entry.get("used_unconfirmed_topology"):
                findings.append(
                    {
                        "alias": alias,
                        "severity": "warning",
                        "code": "adversary.unconfirmed_topology",
                        "message": f"归因证据 `{alias}` 使用了尚未人工确认的对象拓扑边，正式出具前须在业务本体页确认。",
                    }
                )

    has_error = any(f["severity"] == "error" for f in findings)
    lines = [f"### 反方审稿报告（@adversary）", f"- 核查范围：{len(queries)} 条取数证据"]
    if not findings:
        lines.append("- **结论**：未发现目录口径违规、空区间假 0 或截断风险，当前证据链通过反方审稿。")
    else:
        lines.append(f"- **发现风险项**：共 {len(findings)} 项")
        for f in findings:
            lines.append(f"  - [{f['severity'].upper()} · `{f['code']}`] {f['message']}")
    return {
        "subagent": "adversary",
        "label": profile.label,
        "markdown": "\n".join(lines),
        "tier": "degraded" if has_error else "formal",
        "findings": findings,
        "question": question,
    }


async def _run_deterministic_cataloger(
    *,
    question: str,
    primary_ctx: HarnessToolContext,
    profile: AgentProfile,
) -> dict[str, Any]:
    """离线/确定性目录探查起草：扫描工作区数据源结构与目录覆盖情况，给出粒度、业务日期与度量类型建议。"""
    from sqlalchemy import select
    from app.data import catalog as data_catalog
    from app.data.introspect import introspect as introspect_datasource
    from app.db.base import SessionLocal
    from app.db.models import DataSource

    proposals: list[dict[str, Any]] = []
    is_restr = False
    async with SessionLocal() as db:
        stmt = select(DataSource).where(DataSource.enabled.is_(True)).order_by(DataSource.name)
        try:
            from app.api import deps
            from app.data.semantic_metrics import authorized_metric_source_ids

            if deps.restricted():
                is_restr = True
                allowed_sids = await authorized_metric_source_ids(db, deps.current_principal())
                if not allowed_sids:
                    sources = []
                else:
                    sources = list(
                        (await db.execute(stmt.where(DataSource.id.in_(sorted(allowed_sids))))).scalars()
                    )
            else:
                sources = list((await db.execute(stmt)).scalars())
        except ImportError:
            sources = list((await db.execute(stmt)).scalars())
        for ds in sources[:8]:
            schema_data = ds.schema_cache if isinstance(ds.schema_cache, dict) else {}
            if not schema_data.get("tables"):
                try:
                    schema_data = await introspect_datasource(ds)
                    if not is_restr:
                        ds.schema_cache = schema_data
                        await db.commit()
                except Exception:  # noqa: BLE001
                    schema_data = {}
            cat_map = await data_catalog.read_catalog(db, ds.id)
            for tname, tinfo in list((schema_data.get("tables") or {}).items())[:12]:
                cols = tinfo.get("columns") or []
                col_names = [str(c.get("name") or "") for c in cols]
                date_col = next(
                    (c for c in col_names if any(kw in c.lower() for kw in ("date", "day", "dt", "created_at", "time"))),
                    None,
                )
                status_col = next(
                    (c for c in col_names if any(kw in c.lower() for kw in ("status", "state", "is_deleted", "valid"))),
                    None,
                )
                stock_cols = [
                    c for c in col_names if any(kw in c.lower() for kw in ("inventory", "balance", "stock", "headcount", "on_hand"))
                ]
                ratio_cols = [
                    c for c in col_names if any(kw in c.lower() for kw in ("rate", "ratio", "pct", "percent", "margin"))
                ]
                has_note = tname in cat_map
                proposals.append(
                    {
                        "datasource": ds.name,
                        "table": tname,
                        "has_catalog": has_note,
                        "suggested_business_date": date_col,
                        "suggested_status_column": status_col,
                        "suspected_stock_columns": stock_cols,
                        "suspected_ratio_columns": ratio_cols,
                        "columns_count": len(col_names),
                    }
                )

    lines = ["### 数据目录探查与起草建议（@cataloger）"]
    if not proposals:
        lines.append("- 当前工作区尚未发现可探查的物理数据表。")
    else:
        for p in proposals:
            status_lbl = "已有目录" if p["has_catalog"] else "待补全"
            hints = []
            if p["suggested_business_date"]:
                hints.append(f"建议业务日期列 `{p['suggested_business_date']}`")
            if p["suggested_status_column"]:
                hints.append(f"核实有效记录条件列 `{p['suggested_status_column']}`")
            if p["suspected_stock_columns"]:
                hints.append(f"疑似存量列(stock): `{', '.join(p['suspected_stock_columns'])}`")
            if p["suspected_ratio_columns"]:
                hints.append(f"疑似比率列(ratio): `{', '.join(p['suspected_ratio_columns'])}`")
            lines.append(
                f"- **`{p['datasource']}.{p['table']}`**（{status_lbl}，{p['columns_count']} 列）："
                + ("；".join(hints) if hints else "建议补充表粒度（grain）与核心度量类型。")
            )
    return {
        "subagent": "cataloger",
        "label": profile.label,
        "markdown": "\n".join(lines),
        "tier": "formal",
        "proposals": proposals,
        "question": question,
    }


async def execute_agent_loop(
    *,
    profile: AgentProfile,
    user_prompt: str,
    history_messages: list[dict[str, str]],
    ctx: HarnessToolContext,
    enable_subagent_delegation: bool = True,
) -> dict[str, Any]:
    """驱动 OpenCode 式 ReAct 工具循环 + 认知 LSP 自动重修闭环。"""
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
    from langchain_core.tools import StructuredTool

    from agentlab_harness.plugin import emit_hooks
    from agentlab_harness.tool import build_harness_tools
    from app.providers.factory import bind_tools_safely

    chat_model, model_label, is_mock = await _resolve_live_or_mock_model(ctx.config)
    tools: list[BaseTool] = await build_harness_tools(ctx)

    if enable_subagent_delegation:
        class DelegateArgs(BaseModel):
            subagent: str = Field(description="专职子 Agent 名称：blind-recompute / adversary / cataloger / investigator")
            task: str = Field(description="交由该子 Agent 独立核查或执行的任务说明")

        async def _delegate_subagent(subagent: str, task: str) -> str:
            res = await run_subagent_verification(
                subagent_name=subagent.lstrip("@").strip(),
                question=task,
                primary_ctx=ctx,
            )
            return json.dumps(res, ensure_ascii=False, indent=2)

        tools.append(
            StructuredTool.from_function(
                coroutine=_delegate_subagent,
                name="delegate_subagent",
                description="委派专职子 Agent：`blind-recompute`（双盲独立复算与 SQL 等价对账）、`adversary`（反方挑刺审稿）、`cataloger`（数据目录探查起草）、`investigator`（四步漏斗异动归因与跨源事件穿透）。",
                args_schema=DelegateArgs,
            )
        )

    tool_map: dict[str, BaseTool] = {t.name: t for t in tools}
    usage_totals = {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "model": model_label}
    tool_trace: list[dict[str, Any]] = []

    if is_mock:
        raw_draft = await _run_deterministic_offline_agent(question=user_prompt, ctx=ctx)
        ctx.bus.publish(
            "turn.delta",
            session_id=ctx.session_id,
            turn_id=ctx.turn_id,
            run_id=ctx.run_id,
            data={"delta": raw_draft},
        )
        diag_rep = diagnose_response(
            raw_text=raw_draft,
            evidence_catalog=ctx.evidence_catalog,
            mode=ctx.mode,
            sql_reports=ctx.sql_reports,
            masked_columns=ctx.masked_columns,
            run_id=ctx.run_id,
            cfg=ctx.config.diagnostics,
        )
        await emit_hooks(
            "on_diagnostic",
            {
                "session_id": ctx.session_id,
                "turn_id": ctx.turn_id,
                "run_id": ctx.run_id,
                "phase": "response",
                "tier": diag_rep.tier,
                "diagnostics": [d.to_dict() for d in diag_rep.diagnostics],
            },
            local_hooks=ctx.hooks,
        )
        ctx.bus.publish(
            "diagnostics.published",
            session_id=ctx.session_id,
            turn_id=ctx.turn_id,
            run_id=ctx.run_id,
            data={"phase": "response", "report": diag_rep.to_dict()},
        )
        return {
            "raw_answer": raw_draft,
            "report": diag_rep,
            "usage": usage_totals,
            "tool_trace": tool_trace,
            "repairs_attempted": 0,
        }

    # 真实大模型 ReAct + 流式增量 Token + 工具执行 + 认知 LSP 自愈闭环
    from app.providers.catalog import estimate_cost

    sys_text = f"{profile.system_prompt}\n\n{_time_banner()}"
    if ctx.config.instructions:
        sys_text += "\n\n【工作区附加准则】\n" + "\n".join(f"- {ins}" for ins in ctx.config.instructions)

    lc_messages: list[BaseMessage] = [SystemMessage(content=sys_text)]
    sys_summaries = [h for h in history_messages if h.get("role") == "system"]
    dialog_turns = [h for h in history_messages if h.get("role") in ("user", "assistant")][-12:]
    while dialog_turns and dialog_turns[0].get("role") == "assistant":
        dialog_turns.pop(0)
    for h in (*sys_summaries, *dialog_turns):
        role = h.get("role")
        txt = str(h.get("content") or "")
        if role == "system":
            lc_messages.append(SystemMessage(content=txt))
        elif role == "user":
            lc_messages.append(HumanMessage(content=txt))
        elif role == "assistant":
            lc_messages.append(AIMessage(content=txt))
    lc_messages.append(HumanMessage(content=user_prompt))

    bound_model = bind_tools_safely(chat_model, tools, parallel=True)
    max_repairs = ctx.config.diagnostics.max_auto_repairs if ctx.mode == "governed" else 0
    repairs_attempted = 0
    raw_draft = ""
    final_report: ResponseDiagnosticsReport | None = None

    async def _invoke_or_stream_step() -> tuple[AIMessage, bool]:
        """优先走 `astream` 增量推送 `turn.delta`；网关不支持流式时平滑回退 `ainvoke`。"""
        streamed_text = False
        try:
            full_chunk: Any = None
            async for chunk in bound_model.astream(lc_messages):
                if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                    raise asyncio.CancelledError("Harness 轮次已取消")
                full_chunk = chunk if full_chunk is None else (full_chunk + chunk)
                delta_txt = _extract_msg_text(chunk)
                if delta_txt:
                    streamed_text = True
                    ctx.bus.publish(
                        "turn.delta",
                        session_id=ctx.session_id,
                        turn_id=ctx.turn_id,
                        run_id=ctx.run_id,
                        data={"delta": delta_txt},
                    )
            if full_chunk is not None:
                msg = AIMessage(
                    content=full_chunk.content,
                    tool_calls=list(getattr(full_chunk, "tool_calls", None) or []),
                    additional_kwargs=dict(getattr(full_chunk, "additional_kwargs", None) or {}),
                    response_metadata=dict(getattr(full_chunk, "response_metadata", None) or {}),
                    usage_metadata=getattr(full_chunk, "usage_metadata", None),
                )
                return msg, streamed_text
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            if streamed_text:
                raise
        return await bound_model.ainvoke(lc_messages), False

    while True:
        # 单轮或自愈轮内部的 ReAct 工具循环
        for _step in range(profile.max_steps):
            if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                raise asyncio.CancelledError("Harness 轮次已取消")
            ai_msg, already_streamed = await _invoke_or_stream_step()
            lc_messages.append(ai_msg)

            umeta = getattr(ai_msg, "usage_metadata", None) or {}
            if isinstance(umeta, dict):
                inp = int(umeta.get("input_tokens") or 0)
                outp = int(umeta.get("output_tokens") or 0)
                usage_totals["input_tokens"] += inp
                usage_totals["output_tokens"] += outp
                usage_totals["cost_usd"] = round(
                    float(usage_totals["cost_usd"]) + estimate_cost(model_label, inp, outp),
                    6,
                )

            tool_calls = getattr(ai_msg, "tool_calls", None) or []
            if not tool_calls:
                raw_draft = _extract_msg_text(ai_msg)
                if raw_draft and not already_streamed:
                    ctx.bus.publish(
                        "turn.delta",
                        session_id=ctx.session_id,
                        turn_id=ctx.turn_id,
                        run_id=ctx.run_id,
                        data={"delta": raw_draft},
                    )
                break

            for tc in tool_calls:
                if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                    raise asyncio.CancelledError("Harness 轮次已取消")
                t_name = str(tc.get("name") or "")
                t_args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                t_id = str(tc.get("id") or f"call_{len(tool_trace) + 1}")

                try:
                    hook_in = await emit_hooks(
                        "before_tool",
                        {
                            "session_id": ctx.session_id,
                            "turn_id": ctx.turn_id,
                            "run_id": ctx.run_id,
                            "call_id": t_id,
                            "tool": t_name,
                            "args": dict(t_args),
                        },
                        local_hooks=ctx.hooks,
                    )
                    if isinstance(hook_in.get("args"), dict):
                        t_args = hook_in["args"]
                except PermissionDeniedError as p_err:
                    result_str = f"【权限门禁拦截】{p_err}"
                    tool_trace.append({"call_id": t_id, "tool": t_name, "args": t_args, "ok": False, "error": result_str})
                    ctx.bus.publish(
                        "tool.failed",
                        session_id=ctx.session_id,
                        turn_id=ctx.turn_id,
                        run_id=ctx.run_id,
                        data={"call_id": t_id, "tool": t_name, "error": result_str},
                    )
                    lc_messages.append(ToolMessage(content=result_str, tool_call_id=t_id))
                    continue

                ctx.bus.publish(
                    "tool.called",
                    session_id=ctx.session_id,
                    turn_id=ctx.turn_id,
                    run_id=ctx.run_id,
                    data={"call_id": t_id, "tool": t_name, "args": t_args},
                )
                target_tool = tool_map.get(t_name)
                if target_tool is None:
                    err_txt = f"工具 `{t_name}` 不存在。可用工具：{', '.join(tool_map)}"
                    lc_messages.append(ToolMessage(content=err_txt, tool_call_id=t_id))
                    ctx.bus.publish(
                        "tool.failed",
                        session_id=ctx.session_id,
                        turn_id=ctx.turn_id,
                        run_id=ctx.run_id,
                        data={"call_id": t_id, "tool": t_name, "error": err_txt},
                    )
                    continue

                try:
                    if target_tool.coroutine is not None:
                        result_obj = await target_tool.coroutine(**t_args)
                    else:
                        result_obj = await target_tool.ainvoke(t_args)
                    result_str = result_obj if isinstance(result_obj, str) else json.dumps(result_obj, ensure_ascii=False)
                    hook_out = await emit_hooks(
                        "after_tool",
                        {
                            "session_id": ctx.session_id,
                            "turn_id": ctx.turn_id,
                            "run_id": ctx.run_id,
                            "call_id": t_id,
                            "tool": t_name,
                            "args": t_args,
                            "result": result_str,
                            "ok": True,
                        },
                        local_hooks=ctx.hooks,
                    )
                    if "result" in hook_out:
                        result_str = str(hook_out["result"])
                    tool_trace.append({"call_id": t_id, "tool": t_name, "args": t_args, "ok": True})
                    ctx.bus.publish(
                        "tool.completed",
                        session_id=ctx.session_id,
                        turn_id=ctx.turn_id,
                        run_id=ctx.run_id,
                        data={"call_id": t_id, "tool": t_name, "preview": result_str[:500]},
                    )
                except PermissionDeniedError as p_err:
                    result_str = f"【权限门禁拦截】{p_err}"
                    tool_trace.append({"call_id": t_id, "tool": t_name, "args": t_args, "ok": False, "error": result_str})
                    ctx.bus.publish(
                        "tool.failed",
                        session_id=ctx.session_id,
                        turn_id=ctx.turn_id,
                        run_id=ctx.run_id,
                        data={"call_id": t_id, "tool": t_name, "error": result_str},
                    )
                except Exception as exc:  # noqa: BLE001
                    result_str = f"工具 `{t_name}` 执行报错：{exc}"
                    tool_trace.append({"call_id": t_id, "tool": t_name, "args": t_args, "ok": False, "error": result_str})
                    ctx.bus.publish(
                        "tool.failed",
                        session_id=ctx.session_id,
                        turn_id=ctx.turn_id,
                        run_id=ctx.run_id,
                        data={"call_id": t_id, "tool": t_name, "error": result_str},
                    )

                lc_messages.append(ToolMessage(content=result_str, tool_call_id=t_id))

        final_report = diagnose_response(
            raw_text=raw_draft,
            evidence_catalog=ctx.evidence_catalog,
            mode=ctx.mode,
            sql_reports=ctx.sql_reports,
            masked_columns=ctx.masked_columns,
            run_id=ctx.run_id,
            cfg=ctx.config.diagnostics,
        )
        await emit_hooks(
            "on_diagnostic",
            {
                "session_id": ctx.session_id,
                "turn_id": ctx.turn_id,
                "run_id": ctx.run_id,
                "phase": "response",
                "tier": final_report.tier,
                "diagnostics": [d.to_dict() for d in final_report.diagnostics],
                "attempt": repairs_attempted,
            },
            local_hooks=ctx.hooks,
        )
        ctx.bus.publish(
            "diagnostics.published",
            session_id=ctx.session_id,
            turn_id=ctx.turn_id,
            run_id=ctx.run_id,
            data={"phase": "response", "report": final_report.to_dict(), "attempt": repairs_attempted},
        )

        if final_report.needs_repair and repairs_attempted < max_repairs:
            repairs_attempted += 1
            ctx.bus.publish(
                "repair.triggered",
                session_id=ctx.session_id,
                turn_id=ctx.turn_id,
                run_id=ctx.run_id,
                data={
                    "attempt": repairs_attempted,
                    "max_repairs": max_repairs,
                    "errors": [d.to_dict() for d in final_report.diagnostics if d.severity == "error"],
                },
            )
            lc_messages.append(HumanMessage(content=final_report.repair_prompt))
            continue
        break

    assert final_report is not None
    return {
        "raw_answer": raw_draft,
        "report": final_report,
        "usage": usage_totals,
        "tool_trace": tool_trace,
        "repairs_attempted": repairs_attempted,
    }
