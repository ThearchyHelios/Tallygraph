"""问数已验证编码映射与编码规律复用引擎（0 次模型调用，跨轮次与跨会话防重复排查）。

解决典型痛点：用户第一次问「10500002 的 TEEP」时模型已查明 `10500002` 是产线代码 `LN10500002`
（位于 `vi_ike_iot_kpi_info.object_id` / `vi_ike_iot_dn_productionline.line_code`），
但下次再问 `10500002` 或同类新编号 `10500009` 时又从零开始 `db_schema` + `LIKE` 摸排。

三层确定性能力：
1. **代码型编号识别与去前缀匹配**：自动识别问题中的业务编码 Token（排除日期与小整数），支持 `10500002` ↔ `LN10500002` 双向去前缀匹配；
2. **编码规律泛化（Pattern Generalization）**：从「提问词 ↔ 实际码值」或已确认 `CanonicalEntity.members` 归纳前缀 + 定长数字/字母规律（如 `LN + 8位数字`），使从未问过的同类编号 `10500009` 也能 0ms 命中目标表列与标准前缀；
3. **跨会话安全软记忆沉淀与召回**：仅对返回非空结果（`row_count > 0`）的成功查询异步提取已验证 `WHERE` 编码过滤写入数据源级 `MemoryItem(kind="entity_code_hint")`；下次提问毫秒级纯 SQL 召回（0 向量调用），作为优先验证线索注入上下文并带入对应底表（严格遵守敏感列遮罩与受限用户隔离）。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import re
from typing import Any

import sqlglot
from sqlglot import exp
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

CODE_MEMORY_KIND = "entity_code_hint"
_CODE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z0-9][A-Za-z0-9_-]{3,31})(?![A-Za-z0-9_])")
_ISO_DATE_TOKEN_RE = re.compile(r"^(?:19|20)\d{2}[-/.]\d{1,2}(?:[-/.]\d{1,2})?$")
_COMPACT_DATE_RE = re.compile(r"^(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])$")
_PREFIX_STRIP_RE = re.compile(r"^([A-Za-z]{1,4}[-_]?)([A-Za-z0-9]{4,24})$")
_DATE_COL_HINTS = ("date", "time", "day", "month", "year", "dt", "ts", "period", "created", "updated")
_GENERIC_IGNORE_TOKENS = frozenset({
    "teep", "oee", "otif", "kpi", "erp", "mes", "wms", "crm", "sql", "csv", "json", "http", "https",
    "today", "yesterday", "week", "month", "year", "null", "true", "false", "select", "where", "from",
})


def datasource_memory_scope(source_id: str) -> str:
    return f"datasource:{str(source_id or '').strip()}"


def extract_code_tokens(text: str) -> list[str]:
    """从自然语言提问中提取疑似业务对象编号 Token（如 `10500002`、`LN10500002`、`SZ-WH-02`、`M-104`）。"""
    raw = str(text or "")
    if not raw:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for m in _CODE_TOKEN_RE.finditer(raw):
        tok = m.group(1).strip("-_")
        if not tok or len(tok) < 4:
            continue
        low = tok.lower()
        if low in seen or low in _GENERIC_IGNORE_TOKENS:
            continue
        if _ISO_DATE_TOKEN_RE.match(tok) or _COMPACT_DATE_RE.match(tok):
            continue
        if tok.isdigit():
            # 纯数字要求 >= 5 位，排除年份（2026）、天数（30）、百分比（100）等普通数值
            if len(tok) < 5:
                continue
        else:
            # 含字母时必须同时含数字，避免普通英文单词误入
            if not any(ch.isdigit() for ch in tok):
                continue
        seen.add(low)
        out.append(tok)
    return out[:10]


def match_code_token_against_value(token: str, candidate_value: str) -> dict[str, Any] | None:
    """判断提问编号 `token` 与数据库码值 `candidate_value` 是否精准一致或去业务前缀一致。"""
    tok = str(token or "").strip()
    val = str(candidate_value or "").strip()
    if not tok or not val:
        return None
    if tok.lower() == val.lower():
        return {"match_kind": "exact", "prefix": "", "actual_code": val}

    # 例：token="10500002", candidate_value="LN10500002"
    m = _PREFIX_STRIP_RE.match(val)
    if m:
        prefix, body = m.group(1), m.group(2)
        if body.lower() == tok.lower() and len(body) >= 4:
            return {"match_kind": "prefix_stripped", "prefix": prefix, "actual_code": val}

    # 反向：提问带了前缀而库里不带（如 token="LN10500002", val="10500002"）
    m_rev = _PREFIX_STRIP_RE.match(tok)
    if m_rev:
        prefix, body = m_rev.group(1), m_rev.group(2)
        if body.lower() == val.lower() and len(body) >= 4:
            return {"match_kind": "prefix_added", "prefix": prefix, "actual_code": val}
    return None


def infer_code_pattern(actual_code: str, token: str | None = None) -> dict[str, Any] | None:
    """从已验证的业务码值（如 `LN10500002`）归纳可复用的定长编码模式，支持同类新编码零排查命中。"""
    val = str(actual_code or "").strip()
    if len(val) < 5 or len(val) > 32:
        return None

    m = _PREFIX_STRIP_RE.match(val)
    if m:
        prefix, body = m.group(1), m.group(2)
        if body.isdigit() and len(body) >= 5:
            lead = body[:2] if len(body) >= 6 else ""
            esc_prefix = re.escape(prefix)
            return {
                "kind": "prefixed_digits",
                "prefix": prefix,
                "digit_len": len(body),
                "leading_digits": lead,
                "regex": rf"^(?:{esc_prefix})?\d{{{len(body)}}}$",
                "tight_regex": rf"^(?:{esc_prefix})?{re.escape(lead)}\d{{{len(body) - len(lead)}}}$" if lead else rf"^(?:{esc_prefix})?\d{{{len(body)}}}$",
                "example": val,
                "sample_token": str(token or body),
            }
    elif val.isdigit() and len(val) >= 6:
        lead = val[:2]
        return {
            "kind": "fixed_digits",
            "prefix": "",
            "digit_len": len(val),
            "leading_digits": lead,
            "regex": rf"^{re.escape(lead)}\d{{{len(val) - len(lead)}}}$",
            "tight_regex": rf"^{re.escape(lead)}\d{{{len(val) - len(lead)}}}$",
            "example": val,
            "sample_token": str(token or val),
        }
    return None


def apply_code_pattern(token: str, pattern: Mapping[str, Any] | None) -> str | None:
    """用已归纳的编码模式将新提问词（如 `10500009`）规整为底层标准码（如 `LN10500009`）。"""
    if not isinstance(pattern, Mapping):
        return None
    tok = str(token or "").strip()
    if not tok:
        return None
    kind = str(pattern.get("kind") or "")
    rx = str(pattern.get("tight_regex") or pattern.get("regex") or "")
    if not rx:
        return None
    try:
        if not re.fullmatch(rx, tok, flags=re.IGNORECASE):
            return None
    except re.error:
        return None
    prefix = str(pattern.get("prefix") or "")
    if kind == "prefixed_digits" and prefix:
        if tok.upper().startswith(prefix.upper()):
            return prefix + tok[len(prefix) :]
        return f"{prefix}{tok}"
    return tok


def infer_patterns_from_entity_members(members: Sequence[Any]) -> list[dict[str, Any]]:
    """从标准业务实体的已确认成员编码列表自动归纳去重后的编码规律。"""
    seen: set[tuple[str, int, str]] = set()
    patterns: list[dict[str, Any]] = []
    for m in members or []:
        if not isinstance(m, Mapping):
            continue
        candidates = [str(m.get("value") or "").strip()]
        sc = m.get("source_codes")
        if isinstance(sc, Mapping):
            for v in sc.values():
                if isinstance(v, (list, tuple, set)):
                    candidates.extend(str(x).strip() for x in v if str(x or "").strip())
                elif v:
                    candidates.append(str(v).strip())
        for code in candidates:
            pat = infer_code_pattern(code)
            if not pat:
                continue
            sig = (str(pat.get("prefix") or "").upper(), int(pat.get("digit_len") or 0), str(pat.get("leading_digits") or ""))
            if sig not in seen:
                seen.add(sig)
                patterns.append(pat)
    return patterns[:4]


def _extract_sql_table_aliases(tree: exp.Expression) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for tbl in tree.find_all(exp.Table):
        tname = tbl.name
        if not tname:
            continue
        alias = tbl.alias or tname
        aliases[alias.lower()] = tname
        aliases[tname.lower()] = tname
    return aliases


def extract_sql_code_predicates(sql: str, *, dialect: str | None = None) -> list[dict[str, str]]:
    """从成功执行的只读 SQL 的 WHERE 子句提取 `(table_name, column_name, value)` 编码类等值过滤。"""
    text = str(sql or "").strip()
    if not text:
        return []
    read_d = "postgres" if dialect in ("postgres", "postgresql") else (dialect or "sqlite")
    try:
        tree = sqlglot.parse_one(text, read=read_d)
    except Exception:  # noqa: BLE001
        return []

    aliases = _extract_sql_table_aliases(tree)
    default_table = next(iter(aliases.values()), "") if len(set(aliases.values())) == 1 else ""
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()

    def _add(col_node: exp.Column, raw_val: str) -> None:
        col_name = col_node.name
        if not col_name:
            return
        c_low = col_name.lower()
        if any(h in c_low for h in _DATE_COL_HINTS):
            return
        val = str(raw_val or "").strip()
        if len(val) < 4 or len(val) > 48:
            return
        if _ISO_DATE_TOKEN_RE.match(val) or _COMPACT_DATE_RE.match(val):
            return
        t_ref = col_node.table.lower() if col_node.table else ""
        tname = aliases.get(t_ref) or (col_node.table or default_table)
        if not tname:
            return
        key = (tname.lower(), c_low, val.lower())
        if key not in seen:
            seen.add(key)
            out.append({"table_name": tname, "column_name": col_name, "value": val})

    for where_node in tree.find_all(exp.Where):
        for eq in where_node.find_all(exp.EQ):
            l, r = eq.this, eq.expression
            if isinstance(l, exp.Column) and isinstance(r, exp.Literal):
                _add(l, str(r.this))
            elif isinstance(r, exp.Column) and isinstance(l, exp.Literal):
                _add(r, str(l.this))
        for in_node in where_node.find_all(exp.In):
            if isinstance(in_node.this, exp.Column):
                for lit in (in_node.expressions or [])[:10]:
                    if isinstance(lit, exp.Literal):
                        _add(in_node.this, str(lit.this))
    return out


async def record_verified_code_hints_from_run(
    session: AsyncSession,
    *,
    run_id: str,
    question: str,
) -> int:
    """在问数轮次成功交付后，从返回非空行的查询快照中自动沉淀「提问编号 ↔ 表.列 = 码值」长期线索。"""
    from app.core.artifact_store import load as load_artifact
    from app.data import schema_view
    from app.data.catalog import QUERY_SNAPSHOT_KIND
    from app.db.models import Artifact, DataSource, MemoryItem
    from app.memory import store as mem_store

    tokens = extract_code_tokens(question)
    if not tokens or not run_id:
        return 0

    art_rows = list(
        (
            await session.execute(
                select(Artifact)
                .where(Artifact.run_id == run_id, Artifact.kind.in_((QUERY_SNAPSHOT_KIND, "query")))
                .order_by(Artifact.created_at.asc())
            )
        ).scalars()
    )
    if not art_rows:
        return 0

    ds_rows = list((await session.execute(select(DataSource).where(DataSource.enabled.is_(True)))).scalars())
    ds_by_name = {d.name.lower(): d for d in ds_rows}

    saved = 0
    seen_sigs: set[tuple[str, str, str, str]] = set()
    for art in art_rows:
        try:
            snap = load_artifact(art.id)
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(snap, Mapping):
            continue
        # 仅从真正查出非空数据的查询中学习，杜绝记住试探失败的空查询
        row_cnt = int(snap.get("row_count") if snap.get("row_count") is not None else len(snap.get("rows") or []))
        if row_cnt <= 0:
            continue
        src_name = str(snap.get("source") or "").strip()
        ds = ds_by_name.get(src_name.lower())
        if ds is None:
            continue
        masked = schema_view.masked_set(ds)
        sql = str(snap.get("sql") or "").strip()
        if not sql:
            continue

        preds = extract_sql_code_predicates(sql, dialect=ds.kind)
        scope = datasource_memory_scope(ds.id)
        existing_rows = list(
            (
                await session.execute(
                    select(MemoryItem).where(
                        MemoryItem.scope == scope,
                        MemoryItem.kind == CODE_MEMORY_KIND,
                    )
                )
            ).scalars()
        )
        existing_by_sig: dict[tuple[str, str, str], MemoryItem] = {}
        for er in existing_rows:
            em = er.meta if isinstance(er.meta, Mapping) else {}
            ek = (
                str(em.get("table_name") or "").lower(),
                str(em.get("column_name") or "").lower(),
                str(em.get("actual_code") or "").lower(),
            )
            if all(ek):
                existing_by_sig[ek] = er

        for pred in preds:
            tname = pred["table_name"]
            cname = pred["column_name"]
            val = pred["value"]
            if cname.lower() in masked or f"{tname}.{cname}".lower() in masked:
                continue
            for tok in tokens:
                matched = match_code_token_against_value(tok, val)
                if matched is None:
                    continue
                sig = (ds.id, tname.lower(), cname.lower(), val.lower())
                if sig in seen_sigs:
                    continue
                seen_sigs.add(sig)
                pat = infer_code_pattern(val, token=tok)
                ex_key = (tname.lower(), cname.lower(), val.lower())
                if ex_key in existing_by_sig:
                    row = existing_by_sig[ex_key]
                    row.use_count = int(row.use_count or 0) + 1
                    cur_meta = dict(row.meta or {})
                    toks_seen = list(cur_meta.get("question_tokens") or [])
                    if tok not in toks_seen:
                        toks_seen.append(tok)
                    cur_meta["question_tokens"] = toks_seen[:8]
                    cur_meta["last_run_id"] = run_id
                    if pat and not cur_meta.get("pattern"):
                        cur_meta["pattern"] = pat
                    row.meta = cur_meta
                    await session.commit()
                    saved += 1
                    continue

                prefix_note = (
                    f"（带前缀 `{matched['prefix']}`）"
                    if matched.get("prefix")
                    else ""
                )
                content = (
                    f"数据源 `{ds.name}` 的表 `{tname}` 列 `{cname}`："
                    f"用户编号 `{tok}` 对应实际码值 `{val}`{prefix_note}。"
                )
                meta_payload: dict[str, Any] = {
                    "source_id": ds.id,
                    "source_name": ds.name,
                    "table_name": tname,
                    "column_name": cname,
                    "question_token": tok,
                    "question_tokens": [tok],
                    "actual_code": val,
                    "match_kind": matched["match_kind"],
                    "prefix": matched.get("prefix") or "",
                    "pattern": pat,
                    "run_id": run_id,
                    "last_run_id": run_id,
                    "sample_question": str(question or "")[:120],
                }
                await mem_store.remember(
                    session,
                    scope=scope,
                    content=content,
                    kind=CODE_MEMORY_KIND,
                    meta=meta_payload,
                    importance=0.82,
                    dedupe=False,
                )
                saved += 1
                if saved >= 6:
                    return saved
    return saved


async def recall_code_hints_for_question(
    session: AsyncSession,
    *,
    question: str,
    sources: Sequence[Any],
    masked_by_source: Mapping[str, set[str]] | None = None,
    profile_by_source: Mapping[str, Mapping[str, Any]] | None = None,
    limit: int = 6,
) -> list[dict[str, Any]]:
    """毫秒级召回与当前问题编号匹配的跨会话已验证编码线索（精确命中 + 同类模式泛化 + 剖析样例命中）。"""
    from app.db.models import MemoryItem

    tokens = extract_code_tokens(question)
    if not tokens or not sources:
        return []

    source_by_scope = {datasource_memory_scope(ds.id): ds for ds in sources}
    scopes = list(source_by_scope.keys())
    mem_rows = list(
        (
            await session.execute(
                select(MemoryItem)
                .where(
                    MemoryItem.scope.in_(scopes),
                    MemoryItem.kind == CODE_MEMORY_KIND,
                )
                .order_by(MemoryItem.use_count.desc(), MemoryItem.created_at.desc())
                .limit(200)
            )
        ).scalars()
    )

    hits: list[tuple[int, dict[str, Any]]] = []
    seen_keys: set[tuple[str, str, str, str]] = set()

    for row in mem_rows:
        ds = source_by_scope.get(row.scope)
        if ds is None:
            continue
        meta = row.meta if isinstance(row.meta, Mapping) else {}
        tname = str(meta.get("table_name") or "").strip()
        cname = str(meta.get("column_name") or "").strip()
        actual = str(meta.get("actual_code") or "").strip()
        if not tname or not cname or not actual:
            continue
        masked = (masked_by_source or {}).get(ds.id) or set()
        if cname.lower() in masked or f"{tname}.{cname}".lower() in masked:
            continue

        stored_tokens = [str(meta.get("question_token") or "").strip(), *(str(x).strip() for x in (meta.get("question_tokens") or []))]
        pat = meta.get("pattern") if isinstance(meta.get("pattern"), Mapping) else None

        for tok in tokens:
            # 1) 精确或同码去前缀命中
            exact_hit = any(st and st.lower() == tok.lower() for st in stored_tokens) or (
                match_code_token_against_value(tok, actual) is not None
            )
            if exact_hit:
                sig = (ds.id, tname.lower(), cname.lower(), actual.lower())
                if sig not in seen_keys:
                    seen_keys.add(sig)
                    hits.append(
                        (
                            100 + min(int(row.use_count or 0), 20),
                            {
                                "source_id": ds.id,
                                "source_name": ds.name,
                                "table_name": tname,
                                "column_name": cname,
                                "question_token": tok,
                                "resolved_code": actual,
                                "confidence": "verified_exact",
                                "use_count": int(row.use_count or 1),
                                "example_code": actual,
                                "run_id": str(meta.get("last_run_id") or meta.get("run_id") or ""),
                            },
                        )
                    )
                continue

            # 2) 同类编码规律泛化命中（如曾验证 10500002 -> LN10500002，现在问 10500009 -> 推算 LN10500009）
            generalized = apply_code_pattern(tok, pat)
            if generalized:
                sig = (ds.id, tname.lower(), cname.lower(), generalized.lower())
                if sig not in seen_keys:
                    seen_keys.add(sig)
                    hits.append(
                        (
                            60 + min(int(row.use_count or 0), 20),
                            {
                                "source_id": ds.id,
                                "source_name": ds.name,
                                "table_name": tname,
                                "column_name": cname,
                                "question_token": tok,
                                "resolved_code": generalized,
                                "confidence": "verified_pattern",
                                "use_count": int(row.use_count or 1),
                                "example_code": actual,
                                "pattern_prefix": str((pat or {}).get("prefix") or ""),
                                "run_id": str(meta.get("last_run_id") or meta.get("run_id") or ""),
                            },
                        )
                    )

    # 3) 兜底：若尚无历史记忆命中，扫一遍已加载的数据剖析样例 top_values（0 额外查库）
    if profile_by_source and len(hits) < limit:
        for ds in sources:
            facts = profile_by_source.get(ds.id)
            if not isinstance(facts, Mapping):
                continue
            masked = (masked_by_source or {}).get(ds.id) or set()
            tables_facts = facts.get("tables") if isinstance(facts.get("tables"), Mapping) else facts
            if not isinstance(tables_facts, Mapping):
                continue
            for tname, tinfo in tables_facts.items():
                if not isinstance(tinfo, Mapping):
                    continue
                cols_info = tinfo.get("columns") if isinstance(tinfo.get("columns"), Mapping) else {}
                for cname, cinfo in cols_info.items():
                    if not isinstance(cinfo, Mapping):
                        continue
                    if str(cname).lower() in masked or f"{tname}.{cname}".lower() in masked:
                        continue
                    top_vals = cinfo.get("top_values") or cinfo.get("samples") or []
                    sample_strs: list[str] = []
                    for item in top_vals[:20]:
                        if isinstance(item, Mapping):
                            v = str(item.get("value") or "").strip()
                        else:
                            v = str(item or "").strip()
                        if v:
                            sample_strs.append(v)
                    if not sample_strs:
                        continue
                    for tok in tokens:
                        matched_val = None
                        for sv in sample_strs:
                            if match_code_token_against_value(tok, sv) is not None:
                                matched_val = sv
                                break
                        if matched_val:
                            sig = (ds.id, str(tname).lower(), str(cname).lower(), matched_val.lower())
                            if sig not in seen_keys:
                                seen_keys.add(sig)
                                hits.append(
                                    (
                                        40,
                                        {
                                            "source_id": ds.id,
                                            "source_name": ds.name,
                                            "table_name": str(tname),
                                            "column_name": str(cname),
                                            "question_token": tok,
                                            "resolved_code": matched_val,
                                            "confidence": "profile_sample",
                                            "use_count": 0,
                                            "example_code": matched_val,
                                        },
                                    )
                                )

    hits.sort(key=lambda pair: (-pair[0], pair[1]["table_name"], pair[1]["column_name"]))
    return [item for _, item in hits[:limit]]


async def extract_session_verified_sql_facts(
    session: AsyncSession,
    *,
    run_ids: Sequence[str],
    limit: int = 4,
) -> list[str]:
    """从当前会话前序轮次的成功 SQL 快照中提炼简短「已核实过滤条件」文本（解决同会话截断丢码值问题）。"""
    from app.core.artifact_store import load as load_artifact
    from app.data.catalog import QUERY_SNAPSHOT_KIND
    from app.db.models import Artifact

    clean_ids = [str(r).strip() for r in run_ids if str(r or "").strip()]
    if not clean_ids:
        return []
    art_rows = list(
        (
            await session.execute(
                select(Artifact)
                .where(Artifact.run_id.in_(clean_ids), Artifact.kind.in_((QUERY_SNAPSHOT_KIND, "query")))
                .order_by(Artifact.created_at.desc())
                .limit(12)
            )
        ).scalars()
    )
    facts: list[str] = []
    seen: set[str] = set()
    for art in art_rows:
        try:
            snap = load_artifact(art.id)
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(snap, Mapping):
            continue
        row_cnt = int(snap.get("row_count") if snap.get("row_count") is not None else len(snap.get("rows") or []))
        if row_cnt <= 0:
            continue
        src = str(snap.get("source") or "").strip()
        sql = str(snap.get("sql") or "").strip()
        kind = str(snap.get("kind") or "").strip() or None
        for pred in extract_sql_code_predicates(sql, dialect=kind):
            item = f"{src}.{pred['table_name']}.{pred['column_name']}='{pred['value']}'" if src else f"{pred['table_name']}.{pred['column_name']}='{pred['value']}'"
            if item not in seen:
                seen.add(item)
                facts.append(item)
                if len(facts) >= limit:
                    return facts
    return facts
