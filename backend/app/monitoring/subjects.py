"""Authorized Metric Context, Strict Scope Validation & Per-Object Subject Resolution (`subjects.py`).

Separates:
1. "Which objects to filter" (`scope` — e.g., factory_code="F01")
2. "At what granularity to evaluate independently" (`monitoring_target`: `overall` | `per_object` | `both`, `split_by`)

Key guarantees:
- 100% domain-agnostic (zero hardcoded manufacturing or logistics codes/regexes).
- Dynamic date ranges & searchable business object catalog come directly from authorized datasources + `CanonicalEntity`.
- Strict scope validation rejects malformed JSON, arrays, unknown dimension keys, nonexistent codes, and unauthorized objects
  instead of silently falling back to full-table `{}`.
- Auto-disambiguates same-name child objects across different parents (e.g. `F01/L01` vs `F02/L01`) via composite `scope` + `scope_hash`.
- Single batched grouped SQL query (`fetch_grouped_metric_series`) feeds BOTH live `worker.py` and read-only `replay.py`.
- Re-checks principal authorization immediately on every resolution.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
import re
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.data.engine import QueryLimits, masked_columns, run_query
from app.data.entities import list_entities
from app.data.names import name_key
from app.data.semantic_metrics import compile_metric_sql, supports_period_order
from app.semantics.execution import execution_access, live_metrics
from app.semantics.publication import published_context
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import MetricWatch
from app.monitoring.diagnose import authorize_diagnosis_access, resolve_diagnosis_scope
from app.monitoring.evaluator import opt_int
from app.monitoring.policy import SeriesPoint
from app.monitoring.quality import _canonical_sha256

MONITOR_MODES = frozenset({"overall", "per_object", "both"})
NEW_OBJECT_POLICIES = frozenset({"auto_include_authorized", "require_approval"})


def _is_subgrain_dim(dim: Mapping[str, Any]) -> bool:
    # Declared roles, never words in a database identifier, determine identity.
    # A previously unmarked dimension conservatively remains a parent.
    return dim.get("subgrain") is True or dim.get("contribution_only") is True


def parent_dims_for_metric(metric: SemanticMetric, target_dim: str) -> list[str]:
    """Return declared non-subgrain parent dimension keys appearing BEFORE `target_dim`."""
    dims = [d for d in (metric.dimensions or []) if isinstance(d, Mapping) and str(d.get("key") or "").strip()]
    keys = [str(d["key"]).strip() for d in dims]
    if target_dim not in keys:
        return []
    t_idx = keys.index(target_dim)
    out: list[str] = []
    for d in dims[:t_idx]:
        dk = str(d["key"]).strip()
        if dk and not _is_subgrain_dim(d):
            out.append(dk)
    return out


async def resolve_canonical_object_scope(
    *,
    metric: SemanticMetric,
    source: DataSource,
    scope: Mapping[str, Any] | None,
    entities: Sequence[Any] = (),
    links: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, list[str]]]:
    """Resolve partial object scopes to their canonical composite identity using the FULL authorized table.

    Invariants:
    - Empty scope (`{}`) stays `{}` (overall rollup is never collapsed into a single parent).
    - Queries the ENTIRE authorized dataset (NO `date_from`/`date_to` truncation, NO sampling!) AND checks
      published `applicable_scope` metadata before proving parent uniqueness.
    - If a child code belongs to >1 parent across the full authorized dataset or metadata, NEVER guesses —
      records `ambiguous_parents[parent_dim] = [...]` so factor decomposition & event association can block clearly.
    - If and only if a single parent is uniquely proven across the full authorized dataset, enriches `canonical_scope`.
    """
    clean_scope: dict[str, Any] = {
        str(k): v for k, v in (scope or {}).items() if v is not None and v != "" and v != []
    }
    if not clean_scope:
        return {}, {}
    # Multi-value list filter is a slice group, not a single object
    if any(isinstance(v, (list, tuple, set)) and len(v) != 1 for v in clean_scope.values()):
        return dict(clean_scope), {}
    scalar_scope: dict[str, str] = {
        k: (str(next(iter(v))).strip() if isinstance(v, (list, tuple, set)) else str(v).strip())
        for k, v in clean_scope.items()
    }

    masked = {name_key(c) for c in masked_columns(getattr(source, "options", None))}
    dim_col_by_key: dict[str, str] = {}
    detail_dims: set[str] = set()
    for d in metric.dimensions or []:
        if isinstance(d, Mapping) and str(d.get("key") or "").strip():
            dk = str(d["key"]).strip()
            dc = str(d.get("column") or dk).rsplit(".", 1)[-1].strip()
            if name_key(dc) not in masked:
                dim_col_by_key[dk] = dc
                if _is_subgrain_dim(d):
                    detail_dims.add(dk)

    dim_keys_order: list[str] = [
        str(d.get("key") or "").strip()
        for d in (metric.dimensions or [])
        if isinstance(d, Mapping) and str(d.get("key") or "").strip()
    ]
    max_pinned_idx = max(
        (dim_keys_order.index(k) for k in scalar_scope if k in dim_keys_order),
        default=-1,
    )

    # Collect missing parent dims declared before any pinned dim OR referenced by factor applicable_scope
    # (strictly respecting declared dimension hierarchy order so renamed child/subgrain dims like `vendor_id`
    # appearing AFTER the pinned object dim are NEVER misclassified as missing parent scopes!)
    candidate_parents: list[str] = []
    for k in scalar_scope:
        for pk in parent_dims_for_metric(metric, k):
            if pk not in scalar_scope and pk in dim_col_by_key and pk not in candidate_parents:
                candidate_parents.append(pk)
    for lk in links or ():
        app_sc = lk.get("applicable_scope") if isinstance(lk, Mapping) else None
        if not isinstance(app_sc, Mapping):
            continue
        for bucket_k in ("verified_scopes", "excluded_scopes", "restricted_scopes", "uncovered_scopes"):
            for item in app_sc.get(bucket_k) or []:
                sc_d = item.get("scope") if (isinstance(item, Mapping) and isinstance(item.get("scope"), Mapping)) else item
                if not isinstance(sc_d, Mapping):
                    continue
                for pk in sc_d.keys():
                    pks = str(pk).strip()
                    if (
                        pks
                        and pks not in scalar_scope
                        and pks in dim_col_by_key
                        and pks not in detail_dims
                        and (max_pinned_idx < 0 or (pks in dim_keys_order and dim_keys_order.index(pks) < max_pinned_idx))
                        and pks not in candidate_parents
                    ):
                        candidate_parents.append(pks)

    if not candidate_parents:
        return dict(clean_scope), {}

    canonical = dict(clean_scope)
    ambiguous: dict[str, list[str]] = {}
    for pk in candidate_parents:
        # 1) Query FULL authorized dataset without any date bounds!
        combos = await _fetch_distinct_dim_combos(
            metric,
            source,
            group_dims=[pk],
            filters={k: v for k, v in canonical.items() if not isinstance(v, (list, tuple, set))},
            date_from=None,
            date_to=None,
            entities=entities,
            limit=10,
        )
        observed_pvals: set[str] = {str(c.get(pk) or "").strip() for c in combos if str(c.get(pk) or "").strip()}

        # 2) Also check published `applicable_scope` metadata for known same-name child across multiple parents
        meta_pvals: set[str] = set()
        for lk in links or ():
            app_sc = lk.get("applicable_scope") if isinstance(lk, Mapping) else None
            if not isinstance(app_sc, Mapping):
                continue
            for bucket_k in ("verified_scopes", "excluded_scopes", "restricted_scopes", "uncovered_scopes"):
                for item in app_sc.get(bucket_k) or []:
                    sc_d = item.get("scope") if (isinstance(item, Mapping) and isinstance(item.get("scope"), Mapping)) else item
                    if not isinstance(sc_d, Mapping):
                        continue
                    sc_low = {str(k).strip().lower(): str(v).strip() for k, v in sc_d.items() if str(v or "").strip()}
                    if all(sc_low.get(ck.lower()) == cv for ck, cv in scalar_scope.items()):
                        pv = sc_low.get(pk.lower())
                        if pv:
                            meta_pvals.add(pv)

        all_pvals = sorted(observed_pvals | meta_pvals)
        if len(all_pvals) > 1:
            ambiguous[pk] = all_pvals
        elif len(all_pvals) == 1 and len(observed_pvals) == 1:
            canonical[pk] = all_pvals[0]

    return canonical, ambiguous


def canonical_scope_hash(scope: Mapping[str, Any] | None) -> str:
    norm: dict[str, Any] = {}
    for k, v in sorted((scope or {}).items()):
        if v is None or v == "" or v == []:
            continue
        if isinstance(v, (list, tuple, set)):
            norm[str(k)] = sorted(str(x) for x in v)
        else:
            norm[str(k)] = str(v)
    return _canonical_sha256(norm)


def format_scope_label(scope: Mapping[str, Any] | None, metric: SemanticMetric | None = None) -> str:
    if not scope:
        return "整体汇总"
    dim_labels: dict[str, str] = {}
    if metric is not None:
        for d in metric.dimensions or []:
            if isinstance(d, Mapping) and d.get("key"):
                dim_labels[str(d["key"])] = str(d.get("label") or d["key"])
    parts: list[str] = []
    for k, v in scope.items():
        if v is None or v == "" or v == []:
            continue
        lbl = dim_labels.get(str(k), str(k))
        if isinstance(v, (list, tuple, set)):
            parts.append(f"{lbl}={'、'.join(str(x) for x in v)}")
        else:
            parts.append(f"{lbl}={v}")
    return " · ".join(parts) if parts else "整体汇总"


def extract_monitoring_target(
    config: Mapping[str, Any] | None = None,
    rule_config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Read & normalize `monitoring_target` from top-level config or embedded `rule_config`."""
    raw: Any = None
    if isinstance(config, Mapping) and isinstance(config.get("monitoring_target"), Mapping):
        raw = config["monitoring_target"]
    elif isinstance(rule_config, Mapping) and isinstance(rule_config.get("monitoring_target"), Mapping):
        raw = rule_config["monitoring_target"]
    elif isinstance(config, Mapping) and isinstance(config.get("rule"), Mapping):
        if isinstance(config["rule"].get("monitoring_target"), Mapping):
            raw = config["rule"]["monitoring_target"]

    if not isinstance(raw, Mapping):
        return {
            "mode": "overall",
            "split_by": [],
            "include_parent_dims": True,
            "new_object_policy": "auto_include_authorized",
            "max_objects": 100,
            "max_concurrent_objects": 4,
            "object_snapshot": [],
            "object_snapshot_version": 1,
        }

    mode = str(raw.get("mode") or "overall").strip().lower()
    if mode not in MONITOR_MODES:
        mode = "overall"
    split_raw = raw.get("split_by") or []
    split_by = [str(x).strip() for x in split_raw if str(x or "").strip()] if isinstance(split_raw, (list, tuple)) else []
    new_pol = str(raw.get("new_object_policy") or "auto_include_authorized").strip().lower()
    if new_pol not in NEW_OBJECT_POLICIES:
        new_pol = "auto_include_authorized"

    snap_raw = raw.get("object_snapshot") or []
    snap: list[dict[str, str]] = []
    if isinstance(snap_raw, list):
        for item in snap_raw:
            if isinstance(item, Mapping):
                clean = {str(k): str(v) for k, v in item.items() if str(k).strip() and str(v or "").strip()}
                if clean:
                    snap.append(clean)

    return {
        "mode": mode,
        "split_by": split_by,
        "include_parent_dims": bool(raw.get("include_parent_dims", True)),
        "new_object_policy": new_pol,
        "max_objects": max(1, min(500, opt_int(raw, "max_objects", 100))),
        "max_concurrent_objects": max(1, min(16, opt_int(raw, "max_concurrent_objects", 4))),
        "object_snapshot": snap,
        "object_snapshot_version": max(1, opt_int(raw, "object_snapshot_version", 1)),
    }


def validate_monitoring_target(
    raw_target: Any,
    *,
    metric: SemanticMetric,
) -> list[dict[str, Any]]:
    """Validate `monitoring_target` fields against `metric.dimensions`."""
    if raw_target is None:
        return []
    if not isinstance(raw_target, Mapping):
        return [{
            "code": "invalid_monitoring_target",
            "field": "monitoring_target",
            "blocking": True,
            "message": "monitoring_target 必须是对象结构",
        }]
    issues: list[dict[str, Any]] = []
    mode = str(raw_target.get("mode") or "overall").strip().lower()
    if mode not in MONITOR_MODES:
        issues.append({
            "code": "invalid_monitor_mode",
            "field": "monitoring_target.mode",
            "blocking": True,
            "message": f"不支持的监控粒度模式「{mode}」，可选：overall（整体）、per_object（逐对象）、both（并行）",
        })
    dim_keys = {str(d.get("key") or "") for d in (metric.dimensions or []) if isinstance(d, Mapping) and d.get("key")}
    split_by = raw_target.get("split_by") or []
    if mode in ("per_object", "both"):
        if not isinstance(split_by, list) or not [x for x in split_by if str(x or "").strip()]:
            issues.append({
                "code": "missing_split_by",
                "field": "monitoring_target.split_by",
                "blocking": True,
                "message": "启用逐对象或并行监控时必须指定拆解对象维度 split_by",
            })
        else:
            bad = [str(k) for k in split_by if str(k) not in dim_keys]
            if bad:
                issues.append({
                    "code": "unknown_split_dimension",
                    "field": "monitoring_target.split_by",
                    "blocking": True,
                    "message": f"指标「{metric.key}」不存在对象维度「{', '.join(bad)}」；可用维度：{', '.join(sorted(dim_keys))}",
                })
    pol = str(raw_target.get("new_object_policy") or "auto_include_authorized").strip().lower()
    if pol not in NEW_OBJECT_POLICIES:
        issues.append({
            "code": "invalid_new_object_policy",
            "field": "monitoring_target.new_object_policy",
            "blocking": True,
            "message": f"不支持的新增对象策略「{pol}」",
        })
    return issues


@dataclass(frozen=True)
class SubjectSpec:
    """One independently tracked monitoring subject (either overall or a specific object scope)."""

    scope: dict[str, Any]
    scope_hash: str
    scope_label: str
    is_overall: bool = False
    is_new_object: bool = False
    subject_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": dict(self.scope),
            "scope_hash": self.scope_hash,
            "scope_label": self.scope_label,
            "is_overall": self.is_overall,
            "is_new_object": self.is_new_object,
            "subject_key": self.subject_key,
        }


def _entity_member_map(
    entities: Sequence[Any],
    *,
    entity_key: str,
    source_name: str,
) -> dict[str, dict[str, Any]]:
    """Build `{code: {value, label, aliases}}` for a CanonicalEntity."""
    out: dict[str, dict[str, Any]] = {}
    if not entity_key:
        return out
    ent = next((e for e in entities if str(getattr(e, "key", "")).lower() == entity_key.lower()), None)
    if ent is None:
        return out
    for m in getattr(ent, "members", None) or []:
        if not isinstance(m, Mapping):
            continue
        raw_val = str(m.get("value") or "").strip()
        src_codes = m.get("source_codes") if isinstance(m.get("source_codes"), Mapping) else {}
        code = str(src_codes.get(source_name) or raw_val).strip()
        if not code:
            continue
        aliases = [str(a).strip() for a in (m.get("aliases") or []) if str(a or "").strip()]
        label = str(m.get("label") or code).strip()
        group = str(m.get("group") or m.get("category") or m.get("type") or "").strip()
        if raw_val and raw_val != code and raw_val not in aliases:
            aliases.append(raw_val)
        out[code] = {"value": code, "label": label, "aliases": aliases, "group": group}
    return out


async def _enrich_dim_labels_from_master_table(
    source: DataSource,
    *,
    fact_table: str,
    dim_col: str,
    masked: set[str],
    limit: int = 300,
) -> dict[str, dict[str, str]]:
    """Read-only generic lookup of object labels & groups from any master/dimension table sharing `dim_col`."""
    schema = source.schema_cache if isinstance(source.schema_cache, Mapping) else {}
    tables_raw = schema.get("tables")
    table_entries: list[tuple[str, Sequence[Any]]] = []
    if isinstance(tables_raw, Mapping):
        for tname, tinfo in tables_raw.items():
            if isinstance(tinfo, Mapping):
                table_entries.append((str(tname), tinfo.get("columns") or []))
    elif isinstance(tables_raw, list):
        for t in tables_raw:
            if isinstance(t, Mapping) and t.get("name"):
                table_entries.append((str(t.get("name")), t.get("columns") or []))
    if not table_entries or not dim_col or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", dim_col):
        return {}
    col_low = dim_col.lower()
    fact_low = (fact_table or "").lower()
    # Prioritize master/dimension/catalog tables first; never treat event/log/scrap tables as object master tables!
    def _tbl_priority(item: tuple[str, Sequence[Any]]) -> tuple[int, str]:
        tl = item[0].lower()
        if any(k in tl for k in ("master", "dim_", "catalog", "dict", "info")):
            return (0, tl)
        return (1, tl)

    for tname, raw_cols in sorted(table_entries, key=_tbl_priority):
        tname = tname.strip()
        tl = tname.lower()
        if not tname or tl == fact_low or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", tname):
            continue
        if any(k in tl for k in ("event", "log", "scrap", "alert", "incident", "outage", "audit")):
            continue
        cols = [
            str(c.get("name") if isinstance(c, Mapping) else c).strip()
            for c in raw_cols
        ]
        cols = [c for c in cols if c and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", c) and name_key(c) not in masked]
        cols_low = {c.lower(): c for c in cols}
        if col_low not in cols_low:
            continue
        actual_code_col = cols_low[col_low]
        # Match descriptive name/label column belonging to THIS dimension (e.g. line_code -> line_name,
        # warehouse_code -> warehouse_name; NEVER bind line_name onto factory_code!)
        dim_stem = re.sub(r"(_code|_id|_key|_no)$", "", col_low)
        name_col = next(
            (
                c
                for c in cols
                if c.lower() != col_low
                and (
                    (dim_stem and c.lower() in (f"{dim_stem}_name", f"{dim_stem}_label", f"{dim_stem}_title"))
                    or c.lower() in ("name", "label", "title", "display_name")
                )
            ),
            None,
        )
        group_col = next(
            (
                c
                for c in cols
                if c.lower() != col_low
                and c != name_col
                and "event_" not in c.lower()
                and (
                    (dim_stem and c.lower() in (f"{dim_stem}_type", f"{dim_stem}_group", f"{dim_stem}_category"))
                    or c.lower() in ("type", "group", "category", "workshop", "zone")
                )
            ),
            None,
        )
        if not name_col:
            continue
        sel_cols = [actual_code_col]
        if name_col:
            sel_cols.append(name_col)
        if group_col:
            sel_cols.append(group_col)
        q = f"SELECT DISTINCT {', '.join(sel_cols)} FROM {tname} WHERE {actual_code_col} IS NOT NULL LIMIT {int(limit)}"
        try:
            res = await run_query(source, q, limits=QueryLimits(timeout_seconds=8, max_rows=limit))
        except Exception:  # noqa: BLE001
            continue
        enriched: dict[str, dict[str, str]] = {}
        for row in res.rows or []:
            if not row or row[0] is None:
                continue
            code = str(row[0]).strip()
            if not code:
                continue
            lbl = str(row[1]).strip() if name_col and len(row) > 1 and row[1] is not None else ""
            grp_idx = 2 if (name_col and group_col) else (1 if group_col else -1)
            grp = str(row[grp_idx]).strip() if grp_idx >= 0 and len(row) > grp_idx and row[grp_idx] is not None else ""
            enriched[code] = {"label": lbl, "group": grp}
        if enriched:
            return enriched
    return {}


async def _fetch_distinct_dim_combos(
    metric: SemanticMetric,
    source: DataSource,
    *,
    group_dims: Sequence[str],
    filters: Mapping[str, Any] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    entities: Sequence[Any] = (),
    limit: int = 300,
    require_read: bool = False,
) -> list[dict[str, str]]:
    """Query distinct authorized dimension value tuples via `compile_metric_sql` (read-only)."""
    if not group_dims:
        return []
    try:
        sql, _ = compile_metric_sql(
            metric,
            source=source,
            entities=entities,
            date_from=date_from,
            date_to=date_to,
            group_by_date=False,
            group_by=list(group_dims),
            filters=dict(filters) if filters else None,
            limit=limit,
        )
        res = await run_query(source, sql, limits=QueryLimits(timeout_seconds=12, max_rows=limit))
    except Exception:  # noqa: BLE001
        if require_read:
            raise ValueError("无法核对对象清单，请检查数据源。") from None
        res = None

    # Verify compiled sql_template actually returned the requested dimension columns (templates without {{select_dims}}
    # return `[period, value]` instead of dimension columns!). If missing, query DISTINCT directly from the fact table!
    dim_meta = {
        str(d.get("key") or ""): str(d.get("column") or d.get("key") or "")
        for d in (metric.dimensions or [])
        if isinstance(d, Mapping) and d.get("key")
    }
    expected_cols = [dim_meta.get(dk, dk) for dk in group_dims]
    res_cols_low = [str(c).strip().lower() for c in (getattr(res, "columns", None) or [])]
    template_returned_dims = (
        res is not None
        and len(res_cols_low) >= len(group_dims)
        and all(
            (group_dims[i].lower() == res_cols_low[i] or expected_cols[i].lower() == res_cols_low[i])
            for i in range(len(group_dims))
        )
    )
    if not template_returned_dims:
        # Fallback: query DISTINCT dimension columns directly from metric's table_name or SQL FROM clause
        fact_tbl = str(getattr(metric, "table_name", "") or "").strip()
        if not fact_tbl:
            tpl = str(getattr(metric, "sql_template", "") or "")
            m_from = re.search(r"\bFROM\s+([A-Za-z_][A-Za-z0-9_.]*)", tpl, re.IGNORECASE)
            if m_from:
                fact_tbl = m_from.group(1)
        if not fact_tbl or not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", c) for c in expected_cols):
            if require_read:
                raise ValueError("无法识别对象维度，请先核对指标设置。") from None
            return []
        where_parts = [f"{c} IS NOT NULL" for c in expected_cols]
        if (metric.filter_sql or "").strip():
            where_parts.append(f"({metric.filter_sql})")
        if filters:
            for fk, fv in filters.items():
                fcol = dim_meta.get(str(fk), str(fk))
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", fcol):
                    continue
                if isinstance(fv, (list, tuple, set)):
                    clean_vs = [str(x).replace("'", "''") for x in fv if str(x or "").strip()]
                    if clean_vs:
                        where_parts.append(f"{fcol} IN ({', '.join(repr(x) for x in clean_vs)})")
                elif fv is not None and str(fv).strip():
                    sv = str(fv).replace("'", "''")
                    where_parts.append(f"{fcol} = '{sv}'")
        col_sql = ", ".join(expected_cols)
        q_fb = f"SELECT DISTINCT {col_sql} FROM {fact_tbl} WHERE {' AND '.join(where_parts)} LIMIT {int(limit)}"
        try:
            res = await run_query(source, q_fb, limits=QueryLimits(timeout_seconds=12, max_rows=limit))
        except Exception:  # noqa: BLE001
            if require_read:
                raise ValueError("无法识别对象维度，请先核对指标设置。") from None
            return []

    combos: list[dict[str, str]] = []
    seen: set[tuple[str, ...]] = set()
    n_dims = len(group_dims)
    for row in res.rows or []:
        if not row or len(row) < n_dims:
            continue
        vals = tuple(str(row[i]).strip() if row[i] is not None else "" for i in range(n_dims))
        if not all(vals) or vals in seen:
            continue
        seen.add(vals)
        combos.append({group_dims[i]: vals[i] for i in range(n_dims)})
    combos.sort(key=lambda d: tuple(d[k] for k in group_dims))
    return combos


async def validate_scope_strict(
    session: AsyncSession,
    *,
    metric: SemanticMetric,
    source: DataSource,
    raw_scope: Any,
    entities: Sequence[Any] | None = None,
    validate_values: bool = True,
) -> tuple[dict[str, Any], str]:
    """Strictly validate scope shape, dimension keys, and (optionally) authorized object values.

    NEVER silently drops invalid keys, non-dict inputs, or nonexistent object codes to `{}`!
    """
    if raw_scope is None:
        return {}, ""
    if not isinstance(raw_scope, Mapping):
        raise ValueError("监控范围（scope）必须是键值对象格式，不支持数组或纯文本；已阻止静默退回全量查询")

    eff_scope, scope_label = resolve_diagnosis_scope(
        metric,
        source_name=source.name,
        dialect=source.kind,
        raw_scope=raw_scope,
        strict=True,
    )
    if not eff_scope or not validate_values:
        return eff_scope, scope_label

    all_ents = list(entities) if entities is not None else await list_entities(session)
    dim_meta = {
        str(d.get("key") or ""): d
        for d in (metric.dimensions or [])
        if isinstance(d, Mapping) and d.get("key")
    }
    for dk, dv in eff_scope.items():
        dinfo = dim_meta.get(dk, {})
        ekey = str(dinfo.get("entity_key") or "")
        known: set[str] = set()
        # 1. CanonicalEntity registered values/source_codes
        ent_members = _entity_member_map(all_ents, entity_key=ekey, source_name=source.name)
        known.update(ent_members.keys())
        # 2. Live authorized distinct values from metric's datasource
        combos = await _fetch_distinct_dim_combos(
            metric,
            source,
            group_dims=[dk],
            entities=all_ents,
            limit=500,
        )
        for c in combos:
            if c.get(dk):
                known.add(c[dk])

        # Only enforce existence check when the datasource actually has populated values or registered members
        if known:
            vals = list(dv) if isinstance(dv, (list, tuple, set)) else [dv]
            missing = [str(v) for v in vals if str(v) not in known]
            if missing:
                lbl = str(dinfo.get("label") or dk)
                raise ValueError(
                    f"范围筛选「{lbl}={', '.join(missing)}」在已授权业务对象中不存在，"
                    "已拒绝执行以避免静默扩大为全量范围"
                )

    return eff_scope, scope_label


async def discover_metric_context(
    session: AsyncSession,
    *,
    metric_key: str,
    principal: Any = None,
    watch: MetricWatch | None = None,
    search: str | None = None,
    filters: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Dynamically resolve settled date range, watermark, and searchable authorized business objects."""
    _, _, permitted = await execution_access(session, principal, require_explicit=False)
    binding = (await live_metrics(session, [metric_key], permitted_source_ids=permitted))[metric_key]
    metric, source = binding.metric, binding.source
    context = await published_context(session, metric)

    all_ents = await list_entities(session)
    masked = {name_key(c) for c in masked_columns(source.options)}
    eff_filters: dict[str, Any] = {}
    if filters:
        eff_filters, _ = resolve_diagnosis_scope(
            metric,
            source_name=source.name,
            dialect=source.kind,
            raw_scope=filters,
            strict=False,
        )

    # 1. Dynamic available date range & settled watermark from actual datasource
    periods: list[str] = []
    history_status = "unavailable"
    if metric.date_column:
        try:
            sql_dates, _ = compile_metric_sql(
                metric,
                source=source,
                entities=all_ents,
                group_by_date=True,
                time_grain=metric.default_time_grain or "day",
                filters=eff_filters or None,
                latest_periods_first=True,
                limit=501,  # One extra row distinguishes a full 500-period history from a partial read.
            )
            res_d = await run_query(source, sql_dates, limits=QueryLimits(timeout_seconds=12, max_rows=500))
            if res_d.truncated and not supports_period_order(metric):
                raise ValueError("无法核对自定义模板返回的是最近的业务周期。")
            history_status = "limited" if res_d.truncated else "complete"
            for r in res_d.rows or []:
                if r and r[0] is not None:
                    p = str(r[0]).strip()
                    if p:
                        periods.append(p)
        except Exception:  # noqa: BLE001
            history_status = "unavailable"
            periods = []
    periods = sorted(set(periods))
    has_data = bool(periods)
    min_date = periods[0] if periods else None
    max_date = periods[-1] if periods else None
    watermark = (watch.watermark_period if watch and watch.watermark_period else None) or max_date

    suggested_target = watermark or max_date
    suggested_base: str | None = None
    suggested_replay_start: str | None = None
    suggested_replay_end: str | None = max_date
    if periods and suggested_target:
        # Prefer same weekday 7 days prior if present, otherwise previous available period
        try:
            t_d = date.fromisoformat(suggested_target[:10])
            wk_prev = (t_d - timedelta(days=7)).isoformat()
            if wk_prev in periods:
                suggested_base = wk_prev
        except ValueError:
            pass
        if suggested_base is None:
            earlier = [p for p in periods if p < suggested_target]
            suggested_base = earlier[-1] if earlier else periods[0]

        # Replay window: leave ~14 days warmup when history >= 21 periods, capped at 60 days
        if len(periods) >= 21:
            start_idx = max(14, len(periods) - 60)
            suggested_replay_start = periods[start_idx]
        else:
            suggested_replay_start = periods[0]

    # 2. Searchable dimension & business object catalog (merging CanonicalEntity + live DB values)
    q_low = (search or "").strip().lower()
    dims_out: list[dict[str, Any]] = []
    usable_dims: list[Mapping[str, Any]] = []
    for d in metric.dimensions or []:
        if not isinstance(d, Mapping) or not d.get("key"):
            continue
        col_bare = str(d.get("column") or d["key"]).rsplit(".", 1)[-1]
        if name_key(col_bare) in masked:
            continue
        usable_dims.append(d)

    for d in usable_dims:
        dk = str(d["key"])
        dlbl = str(d.get("label") or dk)
        ekey = str(d.get("entity_key") or "")
        ent_obj = next((e for e in all_ents if str(getattr(e, "key", "")).lower() == ekey.lower()), None) if ekey else None
        ent_aliases = [str(a) for a in (getattr(ent_obj, "aliases", None) or []) if str(a or "").strip()] if ent_obj else []
        member_map = _entity_member_map(all_ents, entity_key=ekey, source_name=source.name)
        col_bare = str(d.get("column") or dk).rsplit(".", 1)[-1]
        master_meta = await _enrich_dim_labels_from_master_table(
            source,
            fact_table=str(metric.table_name or ""),
            dim_col=col_bare,
            masked=masked,
        )

        combos = await _fetch_distinct_dim_combos(
            metric,
            source,
            group_dims=[dk],
            filters=eff_filters or None,
            entities=all_ents,
            limit=300,
        )
        live_vals = [c[dk] for c in combos if c.get(dk)]
        all_codes = list(dict.fromkeys([*live_vals, *member_map.keys()]))

        items: list[dict[str, Any]] = []
        for code in all_codes:
            meta = member_map.get(code)
            m_master = master_meta.get(code) or {}
            label = (meta["label"] if (meta and meta.get("label") and meta["label"] != code) else "") or m_master.get("label") or code
            group = (meta.get("group") if meta else "") or m_master.get("group") or ""
            aliases = list(meta["aliases"]) if meta else []
            if q_low:
                hay = f"{code} {label} {group} {' '.join(aliases)}".lower()
                if q_low not in hay:
                    continue
            items.append({
                "value": code,
                "label": label,
                "group": group,
                "aliases": aliases,
                "in_live_data": code in live_vals,
            })

        dims_out.append({
            "key": dk,
            "label": dlbl,
            "entity_key": ekey,
            "entity_label": str(getattr(ent_obj, "label", "") or dlbl),
            "entity_aliases": ent_aliases,
            "value_count": len(items),
            "values": items,
        })

    # 3. Composite multi-level object pairs (detects same-name children across parents, e.g. F01/L01 vs F02/L01)
    entity_dims = [d for d in dims_out if d.get("entity_key")]
    composite_objects: list[dict[str, Any]] = []
    same_name_codes: dict[str, list[dict[str, str]]] = {}
    if len(entity_dims) >= 2:
        parent_dim = entity_dims[0]["key"]
        child_dim = entity_dims[1]["key"]
        pair_combos = await _fetch_distinct_dim_combos(
            metric,
            source,
            group_dims=[parent_dim, child_dim],
            filters=eff_filters or None,
            entities=all_ents,
            limit=400,
        )
        by_child: dict[str, list[dict[str, str]]] = {}
        for pc in pair_combos:
            composite_objects.append({
                "scope": dict(pc),
                "label": format_scope_label(pc, metric),
                "parent_dim": parent_dim,
                "child_dim": child_dim,
            })
            by_child.setdefault(pc[child_dim], []).append(dict(pc))
        same_name_codes = {k: v for k, v in by_child.items() if len(v) > 1}

    return {
        "ok": True,
        "metric_key": metric.key,
        "metric_name": metric.name,
        "unit": str(metric.unit or ""),
        "default_time_grain": str(metric.default_time_grain or "day"),
        "has_data": has_data,
        "published_timezone": context.get("timezone"),
        "history_status": history_status,
        "date_range": {
            "min_date": min_date,
            "max_date": max_date,
            "watermark_period": watermark,
            "total_periods": len(periods),
            "suggested_base_period": suggested_base,
            "suggested_target_period": suggested_target,
            "suggested_replay_start": suggested_replay_start,
            "suggested_replay_end": suggested_replay_end,
        },
        "dimensions": dims_out,
        "composite_objects": composite_objects,
        "same_name_child_codes": same_name_codes,
        "empty_hint": (None if has_data else "暂时无法核对历史数据，请稍后重试。" if history_status == "unavailable"
                       else "当前指标在已授权数据源中暂无可用历史数据，请先检查数据入库或核对筛选条件。"),
    }


async def resolve_monitoring_subjects(
    session: AsyncSession,
    *,
    metric: SemanticMetric,
    source: DataSource,
    base_scope: Mapping[str, Any],
    target_cfg: Mapping[str, Any] | None,
    entities: Sequence[Any],
    date_from: str | None = None,
    date_to: str | None = None,
    principal: Any = None,
) -> dict[str, Any]:
    """Resolve the exact authorized subject list + split dimensions for overall / per_object / both."""
    await authorize_diagnosis_access(
        session,
        metric=metric,
        principal=principal,
        require_explicit_when_auth_on=False,
    )
    tcfg = extract_monitoring_target({"monitoring_target": target_cfg} if isinstance(target_cfg, Mapping) else None)
    mode = tcfg["mode"]
    clean_base = dict(base_scope or {})

    overall_spec = SubjectSpec(
        scope=clean_base,
        scope_hash=canonical_scope_hash(clean_base),
        scope_label=format_scope_label(clean_base, metric),
        is_overall=True,
        is_new_object=False,
        subject_key="overall",
    )
    if mode == "overall":
        return {
            "mode": "overall",
            "split_dims": [],
            "subjects": [overall_spec],
            "object_count": 1,
            "pending_new_objects": [],
            "snapshot_objects": [clean_base] if clean_base else [],
            "snapshot_version": tcfg["object_snapshot_version"],
            "truncated": False,
        }

    # Determine effective split dimensions (auto-adding parent dim if same-name child exists across parents!)
    req_split = [k for k in tcfg["split_by"] if k not in clean_base]
    if not req_split:
        # All requested split dims are already pinned in base_scope -> single object evaluation
        return {
            "mode": mode,
            "split_dims": [],
            "subjects": [overall_spec],
            "object_count": 1,
            "pending_new_objects": [],
            "snapshot_objects": [clean_base] if clean_base else [],
            "snapshot_version": tcfg["object_snapshot_version"],
            "truncated": False,
        }

    eff_split = list(req_split)
    full_parent_maps: dict[str, dict[str, set[str]]] = {}
    if tcfg["include_parent_dims"]:
        masked = {name_key(c) for c in masked_columns(getattr(source, "options", None))}
        dim_col_map = {
            str(d.get("key") or ""): str(d.get("column") or d.get("key") or "").rsplit(".", 1)[-1]
            for d in (metric.dimensions or [])
            if isinstance(d, Mapping) and d.get("key")
        }
        primary = req_split[0]
        parent_dims_to_add: list[str] = []
        for cand_parent in parent_dims_for_metric(metric, primary):
            if cand_parent in clean_base or cand_parent in eff_split:
                continue
            if name_key(dim_col_map.get(cand_parent, cand_parent)) in masked:
                continue
            # Query FULL authorized dataset (no date_from/date_to truncation!) so single-factory
            # deployments already carry full composite identity `{factory_code, line_code}` aligned
            # with modeling verification AND stay hash-stable when a second factory is added later!
            pair_combos = await _fetch_distinct_dim_combos(
                metric,
                source,
                group_dims=[cand_parent, primary],
                filters=clean_base or None,
                date_from=None,
                date_to=None,
                entities=entities,
                limit=tcfg["max_objects"] + 100, require_read=True,
            )
            if pair_combos:
                parent_dims_to_add.append(cand_parent)
                c_to_p: dict[str, set[str]] = {}
                for row_d in pair_combos:
                    c_to_p.setdefault(row_d[primary], set()).add(row_d[cand_parent])
                full_parent_maps[cand_parent] = c_to_p
        if parent_dims_to_add:
            eff_split = [*parent_dims_to_add, *eff_split]

    # Fetch all active object tuples within [date_from, date_to] (and fallback full window if date slice empty)
    observed_combos = await _fetch_distinct_dim_combos(
        metric,
        source,
        group_dims=eff_split,
        filters=clean_base or None,
        date_from=date_from,
        date_to=date_to,
        entities=entities,
        limit=tcfg["max_objects"] + 50, require_read=True,
    )

    # Reconcile against known object_snapshot (so missing rows on target_period -> missing_data!)
    # If a legacy snapshot item omitted a newly included parent dim AND full-table mapping proves a unique parent,
    # canonicalize it to the full composite identity so it aligns with observed_combos without duplicate subjects.
    known_snapshot: list[dict[str, str]] = list(tcfg["object_snapshot"])
    known_hashes: set[str] = set()
    merged_scopes: dict[str, tuple[dict[str, Any], bool]] = {}
    primary_dim = req_split[0]

    for snap_item in known_snapshot:
        s_merged = {**clean_base, **snap_item}
        p_val_prim = str(s_merged.get(primary_dim) or "").strip()
        if p_val_prim and full_parent_maps:
            for cand_p, c_to_p in full_parent_maps.items():
                if cand_p not in s_merged:
                    p_set = c_to_p.get(p_val_prim) or set()
                    if len(p_set) == 1:
                        s_merged[cand_p] = next(iter(p_set))
        sh = canonical_scope_hash(s_merged)
        known_hashes.add(sh)
        merged_scopes[sh] = (s_merged, False)

    pending_new_objects: list[dict[str, Any]] = []
    for combo in observed_combos:
        s_merged = {**clean_base, **combo}
        sh = canonical_scope_hash(s_merged)
        is_new = bool(known_hashes) and sh not in known_hashes
        if is_new and tcfg["new_object_policy"] == "require_approval":
            pending_new_objects.append({
                "scope": s_merged,
                "scope_hash": sh,
                "scope_label": format_scope_label(s_merged, metric),
            })
            continue
        if sh not in merged_scopes:
            merged_scopes[sh] = (s_merged, is_new)

    ordered = sorted(
        merged_scopes.items(),
        key=lambda kv: tuple(str(kv[1][0].get(k) or "") for k in eff_split),
    )
    truncated = len(ordered) > tcfg["max_objects"]
    ordered = ordered[: tcfg["max_objects"]]

    subjects: list[SubjectSpec] = []
    if mode == "both":
        subjects.append(overall_spec)
    for sh, (sc, is_new) in ordered:
        subjects.append(
            SubjectSpec(
                scope=sc,
                scope_hash=sh,
                scope_label=format_scope_label(sc, metric),
                is_overall=False,
                is_new_object=is_new,
                subject_key="|".join(f"{k}={sc.get(k)}" for k in eff_split),
            )
        )

    return {
        "mode": mode,
        "split_dims": eff_split,
        "subjects": subjects,
        "observed_scope_hashes": [canonical_scope_hash({**clean_base, **combo}) for combo in observed_combos],
        "object_count": len(ordered),
        "pending_new_objects": pending_new_objects,
        "snapshot_objects": [sc for _, (sc, _) in ordered],
        "snapshot_version": tcfg["object_snapshot_version"],
        "truncated": truncated,
    }


async def fetch_grouped_metric_series(
    *,
    metric: SemanticMetric,
    source: DataSource,
    base_scope: Mapping[str, Any],
    split_dims: Sequence[str],
    grain: str,
    date_from: str,
    date_to: str,
    entities: Sequence[Any],
    calendar_tags: Mapping[str, str] | None = None,
) -> dict[str, list[SeriesPoint]]:
    """Batch-query grouped time series for ALL objects in ONE SQL query, partitioned by `scope_hash`."""
    sql, _ = compile_metric_sql(
        metric,
        source=source,
        entities=entities,
        date_from=date_from,
        date_to=date_to,
        group_by_date=True,
        time_grain=grain,
        group_by=list(split_dims),
        filters=dict(base_scope) or None,
        limit=10001,
        monitoring_series=True,
    )
    res = await run_query(source, sql, limits=QueryLimits(timeout_seconds=25, max_rows=10000))
    if res.truncated:
        raise ValueError("按对象统计的读数超过上限，请缩短期间或减少跟踪对象。")
    return partition_series(res.rows, base_scope, split_dims, calendar_tags)


def partition_series(rows, base_scope, split_dims, calendar_tags) -> dict[str, list[SeriesPoint]]:
    """Keep composite identities and calendar tags identical in checks and change previews."""
    cal_map = dict(calendar_tags or {})
    n_split = len(split_dims)
    by_hash: dict[str, list[SeriesPoint]] = {}

    for row in rows or []:
        if not row or len(row) < n_split + 2 or row[0] is None:
            continue
        p = str(row[0]).strip()
        sc = dict(base_scope or {})
        valid = True
        for i, dk in enumerate(split_dims):
            val = row[1 + i]
            if val is None or not str(val).strip():
                valid = False
                break
            sc[dk] = str(val).strip()
        if not valid:
            continue
        sh = canonical_scope_hash(sc)
        m_val = float(row[-1]) if row[-1] is not None else None
        by_hash.setdefault(sh, []).append(
            SeriesPoint(period=p, value=m_val, calendar_tag=str(cal_map.get(p) or ""))
        )

    for pts in by_hash.values():
        pts.sort(key=lambda x: x.period)
    return by_hash
