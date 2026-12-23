"""问数反馈（点赞/点踩）与自进化蒸馏飞轮（结构化补丁草稿提炼 + 一键入库评测题集）。

提供能力：
1. `save_turn_feedback`：持久化写入 `ConversationTurn.meta["feedback"]`（带提交人与时间戳，并发写锁保护）。
2. `distill_turn_feedback`：结合本轮提问、执行 SQL 快照/工作流图、回答正文与用户纠错备注，确定性提炼三类结构化补丁草稿：
   - `metric_patch`：独立语义指标（公式、底表、业务时间列、有效记录过滤条件）草稿；
   - `entity_patch`：标准业务实体同义词与底层编码映射草稿；
   - `eval_case_draft`：回归评测题草稿；
   并支持 `save_to_suite_id` 一键将该轮问题写入目标 `EvalSuite`（好案例自动附带 SQL 与结果断言，坏案例附带纠错期望备注与原问题）。
3. `list_feedback_queue`：面向搭建者与管理员按提交时间倒序列出点踩待处理的坏案例队列。
"""
from __future__ import annotations

from collections.abc import Mapping
import hashlib
import re
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.coded import CodedHTTPException
from app.core import artifact_store
from app.data.catalog import QUERY_SNAPSHOT_KIND
from app.db.base import utcnow
from app.db.models import Artifact, Conversation, ConversationTurn, DataSource
from app.db.models_eval import EvalCase, EvalSuite

FEEDBACK_RATINGS = ("up", "down")
FEEDBACK_REASONS = ("wrong_table", "wrong_caliber", "missing_filter", "data_issue", "good")
FEEDBACK_INVALID = "chat_feedback_invalid"

_REASON_LABELS: dict[str, str] = {
    "wrong_table": "选错底表",
    "wrong_caliber": "口径公式偏差",
    "missing_filter": "遗漏筛选条件",
    "data_issue": "底层数据异常",
    "good": "回答准确",
}

_SELECT_AGG_RE = re.compile(
    r"\b((?:SUM|COUNT|AVG|MAX|MIN|ROUND|COALESCE)\s*\([^;]+?\))(?:\s+AS\s+[`\"\[]?([A-Za-z0-9_\u4e00-\u9fff]+)[`\"\]]?)?(?:,|\s+FROM\b)",
    re.IGNORECASE | re.DOTALL,
)
_FROM_TABLE_RE = re.compile(
    r"\bFROM\s+([`\"A-Za-z0-9_.]+)",
    re.IGNORECASE,
)
_WHERE_CLAUSE_RE = re.compile(
    r"\bWHERE\s+(.+?)(?:\bGROUP\s+BY\b|\bORDER\s+BY\b|\bLIMIT\b|\bHAVING\b|$)",
    re.IGNORECASE | re.DOTALL,
)
_DATE_COND_RE = re.compile(
    r"[`\"A-Za-z0-9_.]+\s*(?:>=|<=|>|<|BETWEEN)\s*(?:DATE\s*)?'?\d{4}-\d{2}-\d{2}[^']*'?(\s+AND\s+'?\d{4}-\d{2}-\d{2}[^']*'?)?",
    re.IGNORECASE,
)
_DATE_COL_RE = re.compile(
    r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:>=|<=|=|>|<|BETWEEN)\s*(?:DATE\s*)?'\d{4}-\d{2}-\d{2}",
    re.IGNORECASE,
)
_SQL_EQ_FILTER_RE = re.compile(
    r"([A-Za-z_][A-Za-z0-9_.]*)\s*=\s*'([^'\n]{1,80})'",
    re.IGNORECASE,
)
_NOTE_MAPPING_RE = re.compile(
    r"[「『\"']?([\u4e00-\u9fffA-Za-z0-9_-]{1,32})[」』\"']?\s*(?:对应|映射为|编码为|码值是|等于|指代|即)\s*[`\"']?([A-Za-z0-9_\u4e00-\u9fff-]{1,48})[`\"']?",
)
_NOTE_SQL_FILTER_RE = re.compile(
    r"([A-Za-z_][A-Za-z0-9_.]*\s*(?:=|!=|<>|IN|NOT\s+IN|IS\s+NOT\s+NULL|IS\s+NULL|>|<|>=|<=)\s*(?:\([^)]+\)|'[^']+'|\d+))",
    re.IGNORECASE,
)
_WHITESPACE_RE = re.compile(r"\s+")
_CELL_REF_CLEAN_RE = re.compile(r"\[\[(?:v|table):([^\]]+)\]\]")


def _clean_ident(raw: str) -> str:
    return raw.strip().strip('`"[]')


def _slug_key(prefix: str, text: str) -> str:
    ascii_tokens = re.findall(r"[a-z0-9]+", (text or "").lower())
    if ascii_tokens:
        candidate = "_".join(ascii_tokens)[:48].strip("_")
        if candidate and candidate[0].isalpha():
            return candidate[:64]
        if candidate:
            return f"{prefix}_{candidate}"[:64]
    digest = hashlib.sha1((text or "draft").encode("utf-8")).hexdigest()[:8]
    return f"{prefix}_{digest}"


def _clean_summary_text(raw: str, *, max_len: int = 180) -> str:
    if not raw:
        return ""
    cleaned = _CELL_REF_CLEAN_RE.sub(r"\1", raw)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if len(cleaned) <= max_len:
        return cleaned
    return f"{cleaned[:max_len]}…"


async def save_turn_feedback(
    session: AsyncSession,
    *,
    turn_id: str,
    rating: str,
    reason: str | None = None,
    note: str | None = None,
    actor: str | None = None,
) -> dict[str, Any]:
    """核验反馈字段并写入 `ConversationTurn.meta['feedback']`。"""
    from app.chat import job as chat_job

    clean_rating = str(rating or "").strip().lower()
    if clean_rating not in FEEDBACK_RATINGS:
        raise CodedHTTPException(422, "反馈评价（rating）只能为 up 或 down", FEEDBACK_INVALID, field="rating")

    clean_reason: str | None = None
    if reason is not None and str(reason).strip() != "":
        clean_reason = str(reason).strip().lower()
        if clean_reason not in FEEDBACK_REASONS:
            allowed_str = "、".join(FEEDBACK_REASONS)
            raise CodedHTTPException(
                422,
                f"反馈原因（reason）不合法，支持：{allowed_str}",
                FEEDBACK_INVALID,
                field="reason",
            )
    elif clean_rating == "up":
        clean_reason = "good"

    clean_note = str(note or "").strip()
    if len(clean_note) > 2000:
        raise CodedHTTPException(422, "反馈备注不能超过 2000 个字符", FEEDBACK_INVALID, field="note")

    await chat_job.hold_turn(session, turn_id)
    row = await session.get(ConversationTurn, turn_id, populate_existing=True)
    if row is None:
        await session.rollback()
        raise CodedHTTPException(404, "该轮对话不存在，可能已被删除", "chat_turn_not_found")

    merged = dict(row.meta or {}) if isinstance(row.meta, dict) else {}
    existing_fb = merged.get("feedback") if isinstance(merged.get("feedback"), Mapping) else {}
    # 对同一纠错重试时保留收件时间和原题号。原因或说明改变则开启一次独立复核。
    if (existing_fb.get("rating"), existing_fb.get("reason"), existing_fb.get("note")) == (
        clean_rating, clean_reason, clean_note
    ) and existing_fb.get("submitted_at"):
        await session.commit()
        return {"ok": True, "turn_id": row.id, "feedback": dict(existing_fb)}
    now_iso = utcnow().isoformat()
    feedback_payload: dict[str, Any] = {
        "rating": clean_rating,
        "reason": clean_reason,
        "note": clean_note,
        "submitted_by": actor,
        "submitted_at": now_iso,
        "distilled": False,
    }

    merged["feedback"] = feedback_payload
    merged["v"] = 1
    row.meta = merged
    await session.commit()
    return {"ok": True, "turn_id": row.id, "feedback": feedback_payload}


async def _load_turn_sql_snapshots(session: AsyncSession, run_id: str | None) -> list[dict[str, Any]]:
    if not run_id:
        return []
    rows = (
        await session.execute(
            select(Artifact)
            .where(Artifact.run_id == run_id, Artifact.kind == QUERY_SNAPSHOT_KIND)
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
        )
    ).scalars().all()
    snapshots: list[dict[str, Any]] = []
    for ref in rows:
        try:
            snap = artifact_store.load(ref.id)
        except ValueError:
            continue
        if not isinstance(snap, Mapping):
            continue
        sql_text = str(snap.get("sql") or "").strip()
        if not sql_text:
            continue
        meta = ref.meta if isinstance(ref.meta, Mapping) else {}
        source_id = str(meta.get("source_id") or "").strip()
        source_name = str(snap.get("source") or "").strip()
        if not source_id and source_name:
            source_id = str(
                await session.scalar(select(DataSource.id).where(DataSource.name == source_name)) or ""
            ).strip()
        masked = bool(snap.get("masked_at_query") or snap.get("masked_cells") or snap.get("masked_whole"))
        snapshots.append(
            {
                "artifact_id": ref.id,
                "node_id": ref.node_id,
                "source_id": source_id,
                "source_name": source_name,
                "sql": sql_text,
                "columns": [str(c) for c in (snap.get("columns") or [])],
                "rows": [list(r) if isinstance(r, (list, tuple)) else [r] for r in (snap.get("rows") or [])],
                "row_count": snap.get("row_count"),
                "masked": masked,
            }
        )
    return snapshots


def _extract_sql_clues(sql: str) -> dict[str, Any]:
    if not sql:
        return {"table_name": "", "agg_expr": "", "filter_sql": "", "date_column": "", "eq_pairs": []}

    table_match = _FROM_TABLE_RE.search(sql)
    table_name = _clean_ident(table_match.group(1)).rsplit(".", 1)[-1] if table_match else ""

    agg_match = _SELECT_AGG_RE.search(sql)
    agg_expr = _WHITESPACE_RE.sub(" ", agg_match.group(1)).strip() if agg_match else ""

    date_col_match = _DATE_COL_RE.search(sql)
    date_column = _clean_ident(date_col_match.group(1)).rsplit(".", 1)[-1] if date_col_match else ""

    filter_sql = ""
    where_match = _WHERE_CLAUSE_RE.search(sql)
    if where_match:
        raw_where = _WHITESPACE_RE.sub(" ", where_match.group(1)).strip()
        stripped = _DATE_COND_RE.sub("", raw_where)
        stripped = re.sub(r"^\s*AND\b|\bAND\s*$", "", stripped, flags=re.IGNORECASE).strip()
        stripped = re.sub(r"\bAND\s+AND\b", "AND", stripped, flags=re.IGNORECASE).strip()
        if stripped and stripped not in ("()", "1=1"):
            filter_sql = stripped

    eq_pairs: list[tuple[str, str]] = []
    for col_raw, val_raw in _SQL_EQ_FILTER_RE.findall(sql):
        col_clean = _clean_ident(col_raw).rsplit(".", 1)[-1]
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", val_raw.strip()):
            eq_pairs.append((col_clean, val_raw.strip()))

    return {
        "table_name": table_name,
        "agg_expr": agg_expr,
        "filter_sql": filter_sql,
        "date_column": date_column,
        "eq_pairs": eq_pairs,
    }


def _infer_sql_from_graph(graph: Mapping[str, Any] | None) -> str:
    if not isinstance(graph, Mapping):
        return ""
    for node in graph.get("nodes") or []:
        if not isinstance(node, Mapping):
            continue
        cfg = ((node.get("data") or {}).get("config") or {}) if isinstance(node.get("data"), Mapping) else {}
        if not isinstance(cfg, Mapping):
            continue
        args = cfg.get("args") if isinstance(cfg.get("args"), Mapping) else {}
        sql_val = cfg.get("sql") or (args.get("sql") if isinstance(args, Mapping) else None)
        if isinstance(sql_val, str) and sql_val.strip():
            return sql_val.strip()
    return ""


def _resolve_default_source(
    *,
    snapshots: list[dict[str, Any]],
    meta: Mapping[str, Any],
) -> tuple[str, str]:
    for snap in snapshots:
        if snap.get("source_id"):
            return str(snap["source_id"]), str(snap.get("source_name") or "")

    grounding = meta.get("grounding") if isinstance(meta.get("grounding"), Mapping) else {}
    for m in (grounding.get("metrics") or []) if isinstance(grounding, Mapping) else []:
        if isinstance(m, Mapping) and (source := m.get("datasource_id") or m.get("source_id")):
            return str(source), str(m.get("datasource_name") or m.get("source_name") or "")

    for s in (grounding.get("narrowed_sources") or []) if isinstance(grounding, Mapping) else []:
        if isinstance(s, Mapping) and s.get("id"):
            return str(s["id"]), str(s.get("name") or "")

    for s in (meta.get("scope") or []):
        if isinstance(s, Mapping) and s.get("id"):
            return str(s["id"]), str(s.get("name") or "")

    # 没有来源证据时不把问题悄悄绑定到另一个业务的数据源。
    return "", ""


def _build_eval_case_draft_payload(
    *,
    turn: ConversationTurn,
    run_id: str | None,
    primary_snap: dict[str, Any] | None,
    source_id: str,
    is_bad_case: bool,
    reason: str | None,
    effective_note: str,
    actor: str | None,
) -> dict[str, Any]:
    question = (turn.question or "").strip() or "未命名问题"
    datasource_ids = [source_id] if source_id else []
    tags = ["distilled", "bad_case" if is_bad_case else "good_case"]
    if reason:
        tags.append(reason)

    if is_bad_case:
        reason_zh = _REASON_LABELS.get(reason or "", "待修正")
        from app.eval.cases import POINT_MAX

        point_text = effective_note or f"点踩原因：{reason_zh}，需核查选表、筛选条件与指标口径"
        # 用户的例外条件常在最后。保留完整说明，按题集每条要点的长度上限拆分。
        points = [point_text[i:i + POINT_MAX] for i in range(0, len(point_text), POINT_MAX)]
        return {
            "kind": "ask",
            "question": question,
            "datasource_ids": datasource_ids,
            "gold": None,
            "expectations": [
                {
                    "id": "e1",
                    "kind": "text",
                    "label": "纠错期望备注",
                    "required": False,
                    "points": [p for p in points if p.strip()],
                }
            ],
            "tags": tags,
        }

    # 好案例：优先附带真实执行的 SQL 与结果断言；无查询快照时附带答案文本断言
    if primary_snap and not primary_snap.get("masked") and primary_snap.get("source_id") and primary_snap.get("sql"):
        snap_rows = primary_snap.get("rows") or []
        snap_cols = primary_snap.get("columns") or []
        gold: dict[str, Any]
        if run_id and primary_snap.get("artifact_id"):
            gold = {
                "kind": "from_run",
                "datasource_id": primary_snap["source_id"],
                "sql": primary_snap["sql"],
                "run_id": run_id,
                "query": primary_snap["artifact_id"],
                "node_id": primary_snap.get("node_id"),
                "confirmed_by": actor,
                "confirmed_at": utcnow().isoformat(),
            }
        else:
            gold = {
                "kind": "sql",
                "datasource_id": primary_snap["source_id"],
                "sql": primary_snap["sql"],
            }

        expectations: list[dict[str, Any]] = []
        if not snap_rows:
            expectations.append({"id": "e1", "kind": "none", "label": "预期查询无记录"})
        elif snap_cols:
            first_row = snap_rows[0] if isinstance(snap_rows[0], list) else [snap_rows[0]]
            chosen_idx: int | None = None
            for idx in range(min(len(snap_cols), len(first_row)) - 1, -1, -1):
                cell = first_row[idx]
                if isinstance(cell, (int, float)) and not isinstance(cell, bool):
                    chosen_idx = idx
                    break
            if chosen_idx is not None:
                expectations.append(
                    {
                        "id": "e1",
                        "kind": "scalar",
                        "column": snap_cols[chosen_idx],
                        "row": 0,
                    }
                )
            else:
                non_null_idx = next(
                    (idx for idx in range(min(len(snap_cols), len(first_row))) if first_row[idx] is not None),
                    None,
                )
                if non_null_idx is not None:
                    expectations.append(
                        {
                            "id": "e1",
                            "kind": "set",
                            "column": snap_cols[non_null_idx],
                            "top_n": min(len(snap_rows), 10),
                            "ordered": False,
                        }
                    )
                else:
                    expectations.append({"id": "e1", "kind": "none", "label": "预期结果为空值"})

        ans_summary = _clean_summary_text(turn.answer or effective_note, max_len=180)
        if ans_summary:
            expectations.append(
                {
                    "id": f"e{len(expectations) + 1}",
                    "kind": "text",
                    "label": "答案关键结论",
                    "required": False,
                    "points": [ans_summary],
                }
            )
        if expectations:
            return {
                "kind": "ask",
                "question": question,
                "datasource_ids": [primary_snap["source_id"]],
                "gold": gold,
                "expectations": expectations,
                "tags": tags,
            }

    fallback_point = _clean_summary_text(turn.answer or effective_note or question, max_len=180)
    return {
        "kind": "ask",
        "question": question,
        "datasource_ids": datasource_ids,
        "gold": None,
        "expectations": [
            {
                "id": "e1",
                "kind": "text",
                "label": "标准答案要点",
                "required": False,
                "points": [fallback_point],
            }
        ],
        "tags": tags,
    }


async def _prepare_distilled_case(
    session: AsyncSession, suite_id: str, draft: dict[str, Any], actor: str | None,
) -> tuple[dict[str, Any], dict[str, Any] | None, int]:
    """与题集编辑器使用相同的校验和试算。试算期间不能占用纠错的写锁。"""
    from app.api.evals import _gate, _trial, _trial_record, _validated

    suite = await session.get(EvalSuite, suite_id)
    _require_active(suite)
    fields = await _validated(session, suite, draft, trusted_gold=(draft.get("gold") or {}).get("kind") == "from_run")
    outcome = await _trial(session, suite, fields, actor)
    _gate(outcome)
    return fields, _trial_record(outcome, actor), suite.version


def _require_active(suite: EvalSuite | None) -> None:
    if suite is None:
        raise CodedHTTPException(404, "目标评测题集不存在，可能已被删除", "eval_suite_not_found")
    if suite.archived:
        raise CodedHTTPException(409, "目标评测题集已归档，无法写入新题目", "eval_suite_archived")


async def _link_case(
    session: AsyncSession, suite_id: str, prepared: tuple[dict[str, Any], dict[str, Any] | None, int],
    feedback: dict[str, Any], actor: str | None,
) -> dict[str, Any]:
    """调用方已锁定本轮反馈。题目和原纠错的关联由同一事务提交。"""
    from app.api.evals import _next_seq
    from app.eval.cases import case_fields, case_hash

    fields, trial, expected_version = prepared
    suite = await session.get(EvalSuite, suite_id, populate_existing=True, with_for_update=True)
    _require_active(suite)
    if suite.version != expected_version:
        raise CodedHTTPException(409, "题集已经修改，请刷新后重新确认", "eval_suite_changed")
    case_id = feedback.get("saved_case_id")
    row = await session.get(EvalCase, case_id) if case_id else None
    if row is not None and row.suite_id != suite_id:
        raise CodedHTTPException(409, "这条反馈已加入其他题集，请刷新后核对", "feedback_already_saved")
    if row is None:
        row = EvalCase(suite_id=suite_id, seq=await _next_seq(session, suite_id), case_hash=case_hash(fields),
                       trial=trial, created_by=actor, **fields)
        session.add(row)
        try:
            await session.flush()
        except IntegrityError as exc:
            await session.rollback()
            raise CodedHTTPException(409, "题集正在并发写入，请重试", "eval_case_conflict") from exc
    feedback.update(saved_case_id=row.id, saved_suite_id=suite_id)
    return {**case_fields(row), "case_hash": row.case_hash, "trial": row.trial}


def _changed() -> CodedHTTPException:
    return CodedHTTPException(409, "原问题或纠错说明已有变化，请刷新并重新核对", "feedback_changed")


async def distill_turn_feedback(
    session: AsyncSession,
    *,
    turn: ConversationTurn,
    note: str | None = None,
    save_to_suite_id: str | None = None,
    expected_submitted_at: str | None = None,
    actor: str | None = None,
) -> dict[str, Any]:
    """从单轮问数记录与用户反馈自动蒸馏结构化补丁草稿（指标公式、业务实体映射、回归评测题），可选一键入库题集。"""
    from app.api.conversations import turn_run_id
    from app.chat import job as chat_job

    meta = dict(turn.meta or {}) if isinstance(turn.meta, dict) else {}
    feedback_obj = meta.get("feedback") if isinstance(meta.get("feedback"), Mapping) else {}
    rating = str(feedback_obj.get("rating") or "").strip().lower()
    reason = str(feedback_obj.get("reason") or "").strip().lower() or None
    effective_note = str(note if note is not None else (feedback_obj.get("note") or "")).strip()
    if expected_submitted_at is not None and feedback_obj.get("submitted_at") != expected_submitted_at:
        raise _changed()
    if save_to_suite_id:
        if rating not in FEEDBACK_RATINGS:
            raise CodedHTTPException(422, "请先提交评价，再选择题集", "feedback_required")
        if note is not None and effective_note != (feedback_obj.get("note") or ""):
            raise _changed()
    is_bad_case = rating == "down"

    run_id = turn_run_id(turn)
    snapshots = await _load_turn_sql_snapshots(session, run_id)
    primary_snap = snapshots[0] if snapshots else None
    sql_text = (primary_snap or {}).get("sql") or _infer_sql_from_graph(turn.graph)
    sql_clues = _extract_sql_clues(sql_text)
    source_id, source_name = _resolve_default_source(snapshots=snapshots, meta=meta)

    grounding = meta.get("grounding") if isinstance(meta.get("grounding"), Mapping) else {}
    grounded_metrics = grounding.get("metrics") if isinstance(grounding.get("metrics"), list) else []
    grounded_entities = grounding.get("entities") if isinstance(grounding.get("entities"), list) else []
    grounded_tables = grounding.get("tables") if isinstance(grounding.get("tables"), list) else []

    # 1. 提炼 metric_patch（指标公式与有效过滤补丁草稿）
    base_metric = grounded_metrics[0] if (grounded_metrics and isinstance(grounded_metrics[0], Mapping)) else {}
    base_table = (
        sql_clues["table_name"]
        or str(base_metric.get("table_name") or "").strip()
        or (str(grounded_tables[0].get("table_name") or "").strip() if grounded_tables and isinstance(grounded_tables[0], Mapping) else "")
    )
    note_sql_filters = _NOTE_SQL_FILTER_RE.findall(effective_note)
    merged_filter_parts = [p for p in (sql_clues["filter_sql"], *note_sql_filters) if p]
    merged_filter_sql = " AND ".join(dict.fromkeys(merged_filter_parts))

    metric_name = str(base_metric.get("name") or "").strip() or _clean_summary_text(turn.question or "蒸馏指标草稿", max_len=24)
    metric_key = str(base_metric.get("key") or "").strip() or _slug_key("metric", f"{base_table}_{metric_name}")
    sql_expression = sql_clues["agg_expr"] or str(base_metric.get("sql_expression") or "").strip()
    metric_patch = {
        "kind": "metric_patch",
        "title": f"指标口径草稿：{metric_name}",
        "reason": effective_note or (_REASON_LABELS.get(reason or "", "") or "从本轮取数 SQL 与反馈备注自动提炼"),
        "payload": {
            "key": metric_key,
            "name": metric_name,
            "source_id": source_id,
            "source_name": source_name,
            "calc_mode": "expression",
            "table_name": base_table,
            "sql_expression": sql_expression,
            "sql_template": sql_text if not sql_clues["agg_expr"] and sql_text else "",
            "date_column": sql_clues["date_column"] or str(base_metric.get("date_column") or ""),
            "filter_sql": merged_filter_sql,
            "default_time_grain": base_metric.get("default_time_grain") or None,
            "status": "draft",
            "description": _clean_summary_text(
                effective_note or f"源自问数蒸馏：{turn.question}",
                max_len=200,
            ),
        },
    }

    # 2. 提炼 entity_patch（标准业务实体同义词与编码映射补丁草稿）
    note_mappings = _NOTE_MAPPING_RE.findall(effective_note)
    grounded_ent = grounded_entities[0] if (grounded_entities and isinstance(grounded_entities[0], Mapping)) else {}
    matched_member = grounded_ent.get("matched_member") if isinstance(grounded_ent.get("matched_member"), Mapping) else {}
    if note_mappings:
        alias_term, target_code = note_mappings[0]
        ent_col = sql_clues["eq_pairs"][0][0] if sql_clues["eq_pairs"] else ""
    elif sql_clues["eq_pairs"]:
        ent_col, target_code = sql_clues["eq_pairs"][0]
        alias_term = str(matched_member.get("canonical_label") or target_code)
    else:
        ent_col = ""
        alias_term = str(matched_member.get("matched_term") or _clean_summary_text(effective_note or turn.question, max_len=16))
        target_code = str(matched_member.get("canonical_value") or "")

    entity_label = str(grounded_ent.get("label") or "").strip() or (ent_col or "业务维值映射")
    entity_key = str(grounded_ent.get("key") or "").strip() or _slug_key("entity", f"{base_table}_{ent_col or entity_label}")
    entity_patch = {
        "kind": "entity_patch",
        "title": f"业务实体映射草稿：{entity_label}",
        "reason": effective_note or "从过滤条件与用户备注提炼业务同义词及底层编码映射",
        "payload": {
            "entity_key": entity_key,
            "label": entity_label,
            "source_name": source_name,
            "table_name": base_table,
            "column_name": ent_col,
            "alias": alias_term,
            "canonical_label": alias_term,
            "target_code": target_code,
            "note": effective_note,
        },
    }

    # 3. 提炼 eval_case_draft（回归评测题草稿）
    eval_draft_payload = _build_eval_case_draft_payload(
        turn=turn,
        run_id=run_id,
        primary_snap=primary_snap,
        source_id=source_id,
        is_bad_case=is_bad_case,
        reason=reason,
        effective_note=effective_note,
        actor=actor,
    )
    eval_case_draft = {
        "kind": "eval_case_draft",
        "title": f"回归测试题草稿：{_clean_summary_text(turn.question, max_len=32)}",
        "reason": "坏案例沉淀期望纠错备注" if is_bad_case else "好案例沉淀标准取数 SQL 与答案断言",
        "payload": eval_draft_payload,
    }

    # 没有公式或编码依据时，不凭空提议按天计数或从提问中猜出维值。
    patches = []
    if base_table and (sql_expression or sql_text):
        patches.append(metric_patch)
    if alias_term and target_code:
        patches.append(entity_patch)
    patches.append(eval_case_draft)

    prepared = await _prepare_distilled_case(session, save_to_suite_id, eval_draft_payload, actor) if save_to_suite_id else None
    # 生成草稿或试算时原问题可能重跑，反馈也可能已修改。重新读取后只接受同一次提交。
    original = (turn.question, turn.answer, run_id, feedback_obj.get("submitted_at"))
    await chat_job.hold_turn(session, turn.id)
    fresh_turn = await session.get(ConversationTurn, turn.id, populate_existing=True)
    if fresh_turn is None:
        raise CodedHTTPException(404, "该轮对话不存在，可能已被删除", "chat_turn_not_found")
    fresh_meta = dict(fresh_turn.meta or {})
    fb = dict(fresh_meta.get("feedback") or {})
    if original != (fresh_turn.question, fresh_turn.answer, turn_run_id(fresh_turn), fb.get("submitted_at")):
        raise _changed()
    saved_case = None
    if prepared is not None and save_to_suite_id:
        saved_case = await _link_case(session, save_to_suite_id, prepared, fb, actor)
    fb.update(distilled=True, distilled_at=utcnow().isoformat(), distilled_by=actor)
    fresh_turn.meta = {**fresh_meta, "feedback": fb, "v": 1}
    await session.commit()

    summary_msg = (
        "已加入评测题集，正式口径未变"
        if saved_case is not None
        else f"已提炼 {len(patches)} 项草稿，本次未写入题集"
    )
    return {
        "ok": True,
        "summary": summary_msg,
        "turn_id": turn.id,
        "is_bad_case": is_bad_case,
        "sql": sql_text or None,
        "patches": patches,
        "metric_patch": metric_patch["payload"] if metric_patch in patches else None,
        "entity_patch": entity_patch["payload"] if entity_patch in patches else None,
        "eval_case_draft": eval_case_draft["payload"],
        "saved_case": saved_case,
        "saved_eval_case": saved_case,
    }


async def reopen_feedback(session: AsyncSession, suite_id: str, case_id: str | None = None) -> None:
    """随题目一起删除入库回执，保留原始纠错。调用者负责提交删除事务。"""
    from app.chat import job as chat_job

    fb = ConversationTurn.meta["feedback"]
    query = select(ConversationTurn.id).where(fb["saved_suite_id"].as_string() == suite_id)
    if case_id is not None:
        query = query.where(fb["saved_case_id"].as_string() == case_id)
    for turn_id in await session.scalars(query.order_by(ConversationTurn.id)):
        await chat_job.hold_turn(session, turn_id)
        turn = await session.get(ConversationTurn, turn_id, populate_existing=True)
        if turn is None:
            continue
        meta = dict(turn.meta or {})
        receipt = dict(meta.get("feedback") or {})
        if receipt.get("saved_suite_id") != suite_id or (case_id and receipt.get("saved_case_id") != case_id):
            continue
        receipt.pop("saved_suite_id", None)
        receipt.pop("saved_case_id", None)
        turn.meta = {**meta, "feedback": receipt}


async def list_feedback_queue(
    session: AsyncSession,
    *,
    reason: str | None = None,
    unhandled_only: bool = True,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """按提交时间倒序列出点踩（`rating == "down"`）的坏案例队列（搭建者及以上可见）。"""
    safe_limit = max(1, min(int(limit or 50), 200))
    # 先找待处理纠错，再截取列表。其他对话的更新不能将早先的反馈挤出队列。
    # 只有确已保存且仍存在的题目才算入库。仅提炼、保存失败或删除原题均可继续处理。
    fb_json = ConversationTurn.meta["feedback"]
    filters = [Conversation.kind == "chat", fb_json["rating"].as_string() == "down"]
    clean_reason = str(reason or "").strip().lower()
    if clean_reason:
        filters.append(fb_json["reason"].as_string() == clean_reason)
    if unhandled_only:
        filters.append(~select(EvalCase.id).where(EvalCase.id == fb_json["saved_case_id"].as_string()).exists())
    query = (select(ConversationTurn, Conversation.title, Conversation.created_by)
             .join(Conversation, Conversation.id == ConversationTurn.conversation_id)
             .where(*filters))
    total = await session.scalar(select(func.count()).select_from(query.subquery()))
    rows = (await session.execute(query.order_by(
        func.coalesce(fb_json["submitted_at"].as_string(), "").desc(), ConversationTurn.updated_at.desc(),
        ConversationTurn.id.desc()).offset(offset).limit(safe_limit))).all()
    matched_items: list[dict[str, Any]] = []
    for turn, conv_title, conv_owner in rows:
        meta = turn.meta or {}
        fb = meta["feedback"]
        submitted_at = str(fb.get("submitted_at") or (turn.updated_at.isoformat() if turn.updated_at else ""))
        matched_items.append(
            {
                "turn_id": turn.id,
                "conversation_id": turn.conversation_id,
                "conversation_title": conv_title or "",
                "conversation_owner": conv_owner,
                "seq": turn.seq,
                "question": turn.question,
                "answer": _clean_summary_text(turn.answer or "", max_len=240),
                "run_id": turn.run_id or meta.get("runId"),
                "status": turn.status,
                "depth": meta.get("depth") or "deep",
                "feedback": dict(fb),
                "submitted_at": submitted_at,
                "created_at": turn.created_at.isoformat() if turn.created_at else None,
            }
        )

    return {"items": matched_items, "total": total}
