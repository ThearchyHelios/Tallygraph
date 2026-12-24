"""双轨问数自适应意图路由与多轮对话上下文提取。

职责：
1. `classify_question_depth`：确定性识别问题复杂度，在 `requested_depth == "auto"` 或显式开启 `auto_route=True` 时，
   自动将复杂归因、根因拆解、统计相关性、趋势预测、跨源对账、假设推演类问题升级到 `deep`（深度分析），其余走 `fast`（快速直查）；
   当存量调用显式传 `depth="fast"` 且未开启 `auto_route` 时，严格保持 `fast` 不变。
2. `extract_conversation_context`：从当前对话最近 3 轮已完成或历史轮次提取问题、答案摘要与已命中的语义锚点
   （指标卡片、标准业务实体、物理底表），供 `DirectChatDriver` 传入 `ground_question(..., history_text=...)` 与运行输入。
"""
from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ConversationTurn

VALID_DEPTHS = ("fast", "deep", "auto")

# 确定性复杂分析意图规则：(规则分类标识, 面向界面的升级原因说明, 编译后的正则模式)
_COMPLEX_INTENT_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "attribution",
        "检测到归因与根因分析意图，已自动升级为深度分析",
        re.compile(
            r"(?:为什么|为何|根因|归因|什么原因|主要原因|核心原因|原因是什么|原因分析|怎么回事|受什么影响|什么导致|异动原因)",
            re.IGNORECASE,
        ),
    ),
    (
        "decomposition",
        "检测到多维拆解与驱动贡献分析意图，已自动升级为深度分析",
        re.compile(
            r"(?:拆解|贡献度|贡献率|驱动因素|驱动因子|结构变化|结构拆解|因子分析|多层下钻|逐层下钻)",
            re.IGNORECASE,
        ),
    ),
    (
        "correlation",
        "检测到相关性与统计检验分析意图，已自动升级为深度分析",
        re.compile(
            r"(?:相关性|相关系数|显著性|因果关系|因果推断|回归分析|线性回归|皮尔逊|斯皮尔曼|pearson|spearman|p[\s_-]*value)",
            re.IGNORECASE,
        ),
    ),
    (
        "forecast",
        "检测到趋势预测与外推估算意图，已自动升级为深度分析",
        re.compile(
            r"(?:预测|预估|趋势外推|未来走势|未来\s*\d+|下个?月预估|下季度预估|全年预测|销量预测|客流预测|营收预测|forecast)",
            re.IGNORECASE,
        ),
    ),
    (
        "reconciliation",
        "检测到跨源对账与口径差异核查意图，已自动升级为深度分析",
        re.compile(
            r"(?:跨源|跨库|对账|核对差异|口径差异|两套账|数据不一致|差异对账|交叉核对|两边不一致)",
            re.IGNORECASE,
        ),
    ),
    (
        "what_if",
        "检测到假设推演与敏感性测算意图，已自动升级为深度分析",
        re.compile(
            r"(?:假设推演|假设|推演|敏感性分析|模拟测算|沙盘模拟|what[\s_-]*if|如果.{1,20}(?:提升|下降|涨|跌|调整|变化|增加|减少))",
            re.IGNORECASE,
        ),
    ),
    (
        "decision",
        "检测到企业规范性决策与多方案权衡意图，已自动路由至深度决策分析链路",
        re.compile(
            r"(?:是否应该|应不应该|应该.{0,12}(?:还是|采取|选|接|拒|报|调|停|买|补)|接不接单|要不要(?:接|做|买|降价|促销|清仓|提价|分批)|怎么(?:报价|排产|分配|定价|处置)|如何(?:处置|排产|报价|分配|权衡|决策)|选哪个方案|哪个方案更优|份额分配|促销定价|权衡方案|决策建议|多方案对比|最优方案)",
            re.IGNORECASE,
        ),
    ),
)

_DECISION_INTENT_RE = _COMPLEX_INTENT_RULES[-1][2]


def is_decision_intent(question: str) -> bool:
    """判定自然语言请求是否属于规范性企业决策问题（意图识别）。"""
    clean_q = str(question or "").strip()
    return bool(clean_q and _DECISION_INTENT_RE.search(clean_q))

_WHITESPACE_RE = re.compile(r"\s+")
_CELL_REF_RE = re.compile(r"\[\[(?:v|table):([^\]]+)\]\]")


def classify_question_depth(
    question: str,
    *,
    requested_depth: str,
    auto_route: bool = False,
) -> tuple[str, str | None]:
    """根据用户提问与请求的模式参数，确定性判定实际执行深度（`fast` 或 `deep`）及升级原因。

    兼容约定：
    - `requested_depth == "deep"`：始终返回 `("deep", None)`；
    - `requested_depth == "fast"` 且 `auto_route is False`：严格保持 `("fast", None)`，不破坏存量单测与显式直查调用；
    - `requested_depth == "auto"` 或 `auto_route is True`：命中复杂归因/拆解/相关性/预测/跨源对账/假设推演时升级为 `("deep", reason)`，
      否则走 `("fast", None)`；
    - `requested_depth` 为空且 `auto_route is False`：保持默认 `("deep", None)`。
    """
    req = str(requested_depth or "").strip().lower()
    if req == "deep":
        return "deep", None
    if req == "fast" and not auto_route:
        return "fast", None
    if not req and not auto_route:
        return "deep", None

    clean_q = str(question or "").strip()
    if not clean_q:
        return "fast", None

    for _kind, reason, pattern in _COMPLEX_INTENT_RULES:
        if pattern.search(clean_q):
            return "deep", reason

    return "fast", None


def _compact_text(raw: str, *, max_chars: int) -> str:
    if not raw:
        return ""
    cleaned = _CELL_REF_RE.sub(r"\1", raw)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return f"{cleaned[:max_chars]}…"


def _extract_turn_anchors(meta: Any) -> str:
    """从前序轮次的 `meta['grounding']` 提取已命中的指标、标准业务实体与物理底表锚点。"""
    if not isinstance(meta, Mapping):
        return ""
    grounding = meta.get("grounding")
    if not isinstance(grounding, Mapping):
        return ""

    anchor_parts: list[str] = []

    metrics = grounding.get("metrics")
    if isinstance(metrics, list) and metrics:
        m_names: list[str] = []
        for m in metrics[:3]:
            if not isinstance(m, Mapping):
                continue
            name = str(m.get("name") or "").strip()
            key = str(m.get("key") or "").strip()
            label = f"{name}（{key}）" if name and key else (name or key)
            if label and label not in m_names:
                m_names.append(label)
        if m_names:
            anchor_parts.append(f"指标：{'、'.join(m_names)}")

    entities = grounding.get("entities")
    if isinstance(entities, list) and entities:
        e_names: list[str] = []
        for e in entities[:3]:
            if not isinstance(e, Mapping):
                continue
            member = e.get("matched_member") if isinstance(e.get("matched_member"), Mapping) else None
            m_label = str((member or {}).get("canonical_label") or (member or {}).get("matched_term") or "").strip()
            e_label = str(e.get("label") or e.get("key") or "").strip()
            token = m_label or e_label
            if token and token not in e_names:
                e_names.append(token)
        if e_names:
            anchor_parts.append(f"实体：{'、'.join(e_names)}")

    tables = grounding.get("tables")
    if isinstance(tables, list) and tables:
        t_names: list[str] = []
        for t in tables[:3]:
            if not isinstance(t, Mapping):
                continue
            tname = str(t.get("table_name") or "").strip()
            sname = str(t.get("source_name") or "").strip()
            full = f"{sname}.{tname}" if sname and tname else tname
            if full and full not in t_names:
                t_names.append(full)
        if t_names:
            anchor_parts.append(f"底表：{'、'.join(t_names)}")

    return "；".join(anchor_parts)


async def extract_conversation_context(
    session: AsyncSession,
    conversation_id: str | None,
    before_seq: int | None = None,
    *,
    limit: int = 3,
    after_seq: int | None = None,
) -> str:
    """提取当前对话最近 `limit`（默认 3）轮的前序问题、答案摘要及语义预命中锚点。

    输出按时间正序排列（最新一轮在末尾），确保 `ground_question` 的尾部窗口始终覆盖紧邻上一轮的
    问题原文、指标卡片名称、标准业务实体值与物理底表名。
    """
    if not conversation_id:
        return ""

    safe_limit = max(1, min(int(limit or 3), 10))
    stmt = select(ConversationTurn).where(
        ConversationTurn.conversation_id == conversation_id,
        ConversationTurn.status != "running",
    )
    if before_seq is not None:
        stmt = stmt.where(ConversationTurn.seq < int(before_seq))
    if after_seq is not None:
        stmt = stmt.where(ConversationTurn.seq > after_seq)
    stmt = stmt.order_by(ConversationTurn.seq.desc()).limit(safe_limit)

    rows = list((await session.execute(stmt)).scalars().all())
    if not rows:
        return ""
    rows.reverse()

    blocks: list[str] = []
    run_ids_seen: list[str] = []
    for row in rows:
        q_text = _compact_text(row.question or "", max_chars=160)
        if not q_text:
            continue
        ans_raw = (row.answer or "").strip() or (row.explanation or "").strip()
        ans_text = _compact_text(ans_raw, max_chars=220)
        anchors = _extract_turn_anchors(row.meta)
        rid = str(getattr(row, "run_id", None) or "").strip()
        if not rid and isinstance(row.meta, Mapping):
            rid = str(row.meta.get("runId") or "").strip()
        if rid and rid not in run_ids_seen:
            run_ids_seen.append(rid)
        lines = [f"问：{q_text}"]
        if ans_text:
            lines.append(f"答：{ans_text}")
        if anchors:
            lines.append(f"已命中语义：{anchors}")
        blocks.append("\n".join(lines))

    if run_ids_seen:
        try:
            from app.chat.code_memory import extract_session_verified_sql_facts

            sql_facts = await extract_session_verified_sql_facts(session, run_ids=run_ids_seen[-3:], limit=5)
            if sql_facts:
                blocks.append(f"本会话已核实编码筛选：{'；'.join(sql_facts)}")
        except Exception:  # noqa: BLE001
            pass

    return "\n\n".join(blocks)
