"""标准业务实体（CanonicalEntity）的校验、持久化与跨源键值对齐。

核心铁律：
1. 物理表列绑定（bindings）与口径参数映射（caliber_params）分设 proposed / verified / confirmed / rejected 四态；
   运行时自动穿透、跨源实体值翻译、参数传递**只认 verified / confirmed**，proposed 候选绝不自动参与穿透。
2. 跨源实体值翻译（translate_entity_value）坚持确定性映射：有标准成员表（members）时只按显式 source_codes /
   标准值 / 别名精确匹配，映射不上返回 None，严禁靠子串猜测。
3. 受限视角（restricted=True，如普通 user 角色）隐去物理表名、物理列名与跨源底层编码，只暴露业务实体名与标准值。
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import new_id, utcnow
from app.db.models_ontology import CanonicalEntity

ENTITY_STATUSES = ("proposed", "verified", "confirmed", "rejected")
ACTIVE_ENTITY_STATUSES = ("verified", "confirmed")
ENTITY_SOURCES = ("human", "rule", "ai", "profile")
RELATION_CARDINALITIES = ("1:1", "N:1", "1:N", "M:N")

_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class EntityInvalid(ValueError):
    """标准实体请求格式或取值不合法。"""

    def __init__(self, message: str, *, field: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.field = field


class EntityConflict(ValueError):
    """标准实体版本冲突或唯一键冲突。"""

    def __init__(self, message: str, *, field: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.field = field


class EntityNotFound(LookupError):
    """标准实体或子项不存在。"""


def _norm_token(value: Any) -> str:
    return str(value or "").strip().lower()


def normalize_entity_key(raw: Any, *, field: str = "key") -> str:
    if not isinstance(raw, str) or not _KEY_RE.match(raw.strip()):
        raise EntityInvalid("实体标识（key）须以小写字母开头，仅含小写字母、数字和下划线（最长 64 字符）", field=field)
    return raw.strip()


def _clean_str_list(raw: Any, *, field: str) -> list[str]:
    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        raise EntityInvalid(f"字段「{field}」需要是字符串列表", field=field)
    seen: set[str] = set()
    out: list[str] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, str):
            raise EntityInvalid(f"字段「{field}[{idx}]」需要是字符串", field=f"{field}[{idx}]")
        val = item.strip()
        if val and val.lower() not in seen:
            seen.add(val.lower())
            out.append(val)
    return out


def _clean_col_map(raw: Any, *, field: str) -> dict[str, str]:
    if raw in (None, {}):
        return {}
    if not isinstance(raw, Mapping):
        raise EntityInvalid(f"字段「{field}」需要是「维度键 → 物理列名」映射对象", field=field)
    out: dict[str, str] = {}
    for k, v in raw.items():
        ks = str(k or "").strip()
        vs = str(v or "").strip()
        if ks and vs:
            out[ks] = vs
    return out


def normalize_member(raw: Any, *, index: int = 0) -> dict[str, Any]:
    at = f"members[{index}]"
    if not isinstance(raw, Mapping):
        raise EntityInvalid("实体成员需要是对象", field=at)
    value = str(raw.get("value") or "").strip()
    if not value:
        raise EntityInvalid("实体成员缺少标准值（value）", field=f"{at}.value")
    label = str(raw.get("label") or value).strip() or value
    aliases = _clean_str_list(raw.get("aliases"), field=f"{at}.aliases")
    raw_codes = raw.get("source_codes")
    source_codes: dict[str, str] = {}
    if raw_codes not in (None, {}):
        if not isinstance(raw_codes, Mapping):
            raise EntityInvalid("跨源编码（source_codes）需要是「数据源名 → 编码」对象", field=f"{at}.source_codes")
        for src, code in raw_codes.items():
            src_key = str(src or "").strip()
            code_val = str(code or "").strip()
            if src_key and code_val:
                source_codes[src_key] = code_val
    return {"value": value, "label": label, "aliases": aliases, "source_codes": source_codes}


def normalize_binding(raw: Any, *, index: int = 0, actor: str | None = None,
                      force_proposed: bool = False) -> dict[str, Any]:
    at = f"bindings[{index}]"
    if not isinstance(raw, Mapping):
        raise EntityInvalid("物理表列绑定需要是对象", field=at)
    source_name = str(raw.get("source_name") or "").strip()
    source_id = str(raw.get("source_id") or "").strip() or None
    table_name = str(raw.get("table_name") or "").strip()
    column_name = str(raw.get("column_name") or "").strip()
    if not source_name:
        raise EntityInvalid("物理绑定缺少数据源名称（source_name）", field=f"{at}.source_name")
    if not table_name:
        raise EntityInvalid("物理绑定缺少表名（table_name）", field=f"{at}.table_name")
    if not column_name:
        raise EntityInvalid("物理绑定缺少列名（column_name）", field=f"{at}.column_name")
    source = str(raw.get("source") or "human").strip()
    if source not in ENTITY_SOURCES:
        raise EntityInvalid(f"绑定来源「{source}」无效，可选：{', '.join(ENTITY_SOURCES)}", field=f"{at}.source")
    status = "proposed" if (force_proposed or source in ("ai", "profile") and "status" not in raw) else str(
        raw.get("status") or "confirmed"
    ).strip()
    if force_proposed:
        status = "proposed"
    if status not in ENTITY_STATUSES:
        raise EntityInvalid(f"绑定状态「{status}」无效，可选：{', '.join(ENTITY_STATUSES)}", field=f"{at}.status")
    return {
        "id": str(raw.get("id") or "").strip() or new_id()[:12],
        "source_id": source_id,
        "source_name": source_name,
        "table_name": table_name,
        "column_name": column_name,
        "status": status,
        "source": source,
        "note": str(raw.get("note") or "").strip(),
        "reason": str(raw.get("reason") or "").strip(),
        "updated_at": str(raw.get("updated_at") or utcnow().isoformat()),
        "updated_by": str(raw.get("updated_by") or actor or "").strip() or None,
    }


def normalize_caliber_param(raw: Any, *, index: int = 0, force_proposed: bool = False) -> dict[str, Any]:
    at = f"caliber_params[{index}]"
    if not isinstance(raw, Mapping):
        raise EntityInvalid("口径参数映射需要是对象", field=at)
    workflow_id = str(raw.get("workflow_id") or "").strip()
    card_id = str(raw.get("card_id") or "").strip()
    param_name = str(raw.get("param_name") or "").strip()
    if not workflow_id or not param_name:
        raise EntityInvalid("口径参数映射须写明工作流 ID（workflow_id）与参数名（param_name）", field=at)
    source = str(raw.get("source") or "human").strip()
    if source not in ENTITY_SOURCES:
        raise EntityInvalid(f"口径参数映射来源「{source}」无效", field=f"{at}.source")
    status = "proposed" if force_proposed else str(raw.get("status") or "confirmed").strip()
    if status not in ENTITY_STATUSES:
        raise EntityInvalid(f"口径参数映射状态「{status}」无效", field=f"{at}.status")
    return {
        "id": str(raw.get("id") or "").strip() or new_id()[:12],
        "workflow_id": workflow_id,
        "card_id": card_id,
        "param_name": param_name,
        "status": status,
        "source": source,
        "note": str(raw.get("note") or "").strip(),
    }


def normalize_relation(
    raw: Any,
    *,
    index: int = 0,
    self_key: str = "",
    actor: str | None = None,
    force_proposed: bool = False,
) -> dict[str, Any]:
    at = f"relations[{index}]"
    if not isinstance(raw, Mapping):
        raise EntityInvalid("对象拓扑关系需要是对象", field=at)
    relation_type = normalize_entity_key(raw.get("relation_type"), field=f"{at}.relation_type")
    target_entity_key = normalize_entity_key(raw.get("target_entity_key"), field=f"{at}.target_entity_key")
    if self_key and target_entity_key == self_key and relation_type == "same_as":
        raise EntityInvalid("对象拓扑关系不能指向自身的等价关系", field=f"{at}.target_entity_key")
    cardinality = str(raw.get("cardinality") or "N:1").strip().upper()
    if cardinality not in RELATION_CARDINALITIES:
        raise EntityInvalid(
            f"关系基数「{cardinality}」无效，可选：{', '.join(RELATION_CARDINALITIES)}",
            field=f"{at}.cardinality",
        )
    join_source_id = str(raw.get("join_source_id") or "").strip() or None
    join_source_name = str(raw.get("join_source_name") or "").strip()
    join_table = str(raw.get("join_table") or "").strip()
    from_column = str(raw.get("from_column") or "").strip()
    to_column = str(raw.get("to_column") or "").strip()
    if not join_source_name:
        raise EntityInvalid("对象拓扑关系缺少桥接数据源名称（join_source_name）", field=f"{at}.join_source_name")
    if not join_table:
        raise EntityInvalid("对象拓扑关系缺少桥接物理表名（join_table）", field=f"{at}.join_table")
    if not from_column or not to_column:
        raise EntityInvalid("对象拓扑关系须同时指定源实体列（from_column）与目标实体列（to_column）", field=at)
    source = str(raw.get("source") or "human").strip()
    if source not in ENTITY_SOURCES:
        raise EntityInvalid(f"关系来源「{source}」无效，可选：{', '.join(ENTITY_SOURCES)}", field=f"{at}.source")
    status = "proposed" if (force_proposed or (source in ("ai", "profile") and "status" not in raw)) else str(
        raw.get("status") or "confirmed"
    ).strip()
    if force_proposed:
        status = "proposed"
    if status not in ENTITY_STATUSES:
        raise EntityInvalid(f"关系状态「{status}」无效，可选：{', '.join(ENTITY_STATUSES)}", field=f"{at}.status")
    out: dict[str, Any] = {
        "id": str(raw.get("id") or "").strip() or new_id()[:12],
        "relation_type": relation_type,
        "target_entity_key": target_entity_key,
        "cardinality": cardinality,
        "join_source_id": join_source_id,
        "join_source_name": join_source_name,
        "join_table": join_table,
        "from_column": from_column,
        "to_column": to_column,
        "scope_columns": _clean_col_map(raw.get("scope_columns"), field=f"{at}.scope_columns"),
        "date_column": str(raw.get("date_column") or "").strip(),
        "filter_sql": str(raw.get("filter_sql") or "").strip(),
        "status": status,
        "source": source,
        "note": str(raw.get("note") or "").strip(),
        "reason": str(raw.get("reason") or "").strip(),
        "updated_at": str(raw.get("updated_at") or utcnow().isoformat()),
        "updated_by": str(raw.get("updated_by") or actor or "").strip() or None,
    }
    if isinstance(raw.get("probe_evidence"), Mapping):
        out["probe_evidence"] = dict(raw["probe_evidence"])
    return out


EVENT_TIMESTAMP_KINDS: tuple[str, ...] = (
    "",
    "auto",
    "offset_aware",
    "naive_local",
    "date_only",
    "native_timestamp",
    "require_offset_or_stored_tz",
)


def event_binding_channel_key(entity_key: str, eb: Mapping[str, Any]) -> str:
    """Return a deterministic, non-credential identity key for a single event stream channel.

    Distinguishes cross-source same-name tables and same-table multi-channel bindings
    (e.g. different `event_type_column` or `entity_column`).
    """
    ekey = str(entity_key or eb.get("entity_key") or "").strip().lower()
    src_ref = str(eb.get("source_id") or eb.get("source_name") or "").strip().lower()
    tbl = str(eb.get("table_name") or "").strip().lower()
    ecol = str(eb.get("entity_column") or "").strip().lower()
    tcol = str(eb.get("event_type_column") or "").strip().lower()
    return f"{ekey}::{src_ref}::{tbl}::{ecol}::{tcol}"


def normalize_event_binding(
    raw: Any,
    *,
    index: int = 0,
    actor: str | None = None,
    force_proposed: bool = False,
) -> dict[str, Any]:
    at = f"event_bindings[{index}]"
    if not isinstance(raw, Mapping):
        raise EntityInvalid("离散事件表绑定需要是对象", field=at)
    name = str(raw.get("name") or "").strip()
    source_id = str(raw.get("source_id") or "").strip() or None
    source_name = str(raw.get("source_name") or "").strip()
    table_name = str(raw.get("table_name") or "").strip()
    entity_column = str(raw.get("entity_column") or "").strip()
    timestamp_column = str(raw.get("timestamp_column") or "").strip()
    event_type_column = str(raw.get("event_type_column") or "").strip()
    if not source_name:
        raise EntityInvalid("离散事件绑定缺少数据源名称（source_name）", field=f"{at}.source_name")
    if not table_name:
        raise EntityInvalid("离散事件绑定缺少事件物理表名（table_name）", field=f"{at}.table_name")
    if not entity_column:
        raise EntityInvalid("离散事件绑定缺少关联实体列（entity_column）", field=f"{at}.entity_column")
    if not timestamp_column:
        raise EntityInvalid("离散事件绑定缺少事件发生时间列（timestamp_column）", field=f"{at}.timestamp_column")
    if not event_type_column:
        raise EntityInvalid("离散事件绑定缺少事件类型列（event_type_column）", field=f"{at}.event_type_column")
    raw_key = str(raw.get("key") or "").strip().lower()
    if not raw_key:
        slug = re.sub(r"[^a-z0-9_]+", "_", table_name.lower()).strip("_")
        raw_key = slug if slug and slug[0].isalpha() else f"evt_{index + 1}"
    key = normalize_entity_key(raw_key, field=f"{at}.key")
    if not name:
        name = key
    severity_column = str(raw.get("severity_column") or "").strip()
    detail_columns = _clean_str_list(raw.get("detail_columns"), field=f"{at}.detail_columns")
    scope_columns = _clean_col_map(raw.get("scope_columns"), field=f"{at}.scope_columns")
    parent_scope_columns = _clean_col_map(raw.get("parent_scope_columns"), field=f"{at}.parent_scope_columns")
    for pk, pv in parent_scope_columns.items():
        scope_columns.setdefault(pk, pv)
    record_id_column = str(raw.get("record_id_column") or "").strip()
    raw_lag = raw.get("event_window_lag_periods")
    event_window_lag_periods: int | None = None
    if raw_lag is not None and raw_lag != "":
        try:
            lag_int = int(raw_lag)
        except (TypeError, ValueError) as exc:
            raise EntityInvalid("事件时间窗口滞后期数（event_window_lag_periods）须为 0~12 的整数", field=f"{at}.event_window_lag_periods") from exc
        if lag_int < 0 or lag_int > 12:
            raise EntityInvalid("事件时间窗口滞后期数（event_window_lag_periods）须在 0~12 之间", field=f"{at}.event_window_lag_periods")
        event_window_lag_periods = lag_int
    require_onsite_confirmation = (
        bool(raw.get("require_onsite_confirmation"))
        if raw.get("require_onsite_confirmation") is not None
        else True
    )
    raw_cutoff = raw.get("business_day_cutoff_hour")
    business_day_cutoff_hour: int | None = None
    if raw_cutoff is not None and raw_cutoff != "":
        try:
            cutoff_int = int(raw_cutoff)
        except (TypeError, ValueError) as exc:
            raise EntityInvalid("业务日切分小时（business_day_cutoff_hour）须为 0~23 的整数", field=f"{at}.business_day_cutoff_hour") from exc
        if cutoff_int < 0 or cutoff_int > 23:
            raise EntityInvalid("业务日切分小时（business_day_cutoff_hour）须在 0~23 之间", field=f"{at}.business_day_cutoff_hour")
        business_day_cutoff_hour = cutoff_int
    rule_version = str(raw.get("rule_version") or "").strip()[:120]
    rule_source = str(raw.get("rule_source") or "").strip()[:120]
    tz_name = str(raw.get("timezone") or "").strip()[:64]
    stored_tz = str(raw.get("stored_timezone") or "").strip()[:64]
    timestamp_kind = str(raw.get("timestamp_kind") or "").strip().lower()[:40]
    if timestamp_kind not in EVENT_TIMESTAMP_KINDS:
        raise EntityInvalid(
            f"事件时间规范类型（timestamp_kind）「{timestamp_kind}」无效，可选：{', '.join(k for k in EVENT_TIMESTAMP_KINDS if k)}",
            field=f"{at}.timestamp_kind",
        )
    calendar_ref = str(raw.get("calendar_ref") or "").strip()[:80]
    shift_mode = str(raw.get("shift_mode") or "").strip()[:32]
    non_working_days = [
        str(d).strip()
        for d in (raw.get("non_working_days") or [])
        if str(d).strip() in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    ]
    non_working_dates = [
        str(d).strip()[:10]
        for d in (raw.get("non_working_dates") or [])
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(d).strip())
    ]
    owner_ws_eb = str(raw.get("owner_workspace_id") or "").strip()[:32] or None
    cross_day_attr = str(raw.get("cross_day_attribution") or "").strip()[:48]
    source = str(raw.get("source") or "human").strip()
    if source not in ENTITY_SOURCES:
        raise EntityInvalid(f"事件绑定来源「{source}」无效，可选：{', '.join(ENTITY_SOURCES)}", field=f"{at}.source")
    status = "proposed" if (force_proposed or (source in ("ai", "profile") and "status" not in raw)) else str(
        raw.get("status") or "confirmed"
    ).strip()
    if force_proposed:
        status = "proposed"
    if status not in ENTITY_STATUSES:
        raise EntityInvalid(f"事件绑定状态「{status}」无效，可选：{', '.join(ENTITY_STATUSES)}", field=f"{at}.status")
    out: dict[str, Any] = {
        "id": str(raw.get("id") or "").strip() or new_id()[:12],
        "key": key,
        "name": name[:100],
        "source_id": source_id,
        "source_name": source_name,
        "table_name": table_name,
        "entity_column": entity_column,
        "timestamp_column": timestamp_column,
        "event_type_column": event_type_column,
        "severity_column": severity_column,
        "detail_columns": detail_columns,
        "scope_columns": scope_columns,
        "parent_scope_columns": parent_scope_columns,
        "record_id_column": record_id_column,
        "event_window_lag_periods": event_window_lag_periods,
        "require_onsite_confirmation": require_onsite_confirmation,
        "rule_version": rule_version,
        "rule_source": rule_source,
        "timezone": tz_name,
        "stored_timezone": stored_tz,
        "timestamp_kind": timestamp_kind,
        "calendar_ref": calendar_ref,
        "shift_mode": shift_mode,
        "non_working_days": non_working_days,
        "non_working_dates": non_working_dates,
        "owner_workspace_id": owner_ws_eb,
        "business_day_cutoff_hour": business_day_cutoff_hour,
        "cross_day_attribution": cross_day_attr,
        "filter_sql": str(raw.get("filter_sql") or "").strip(),
        "status": status,
        "source": source,
        "note": str(raw.get("note") or "").strip(),
        "reason": str(raw.get("reason") or "").strip(),
        "updated_at": str(raw.get("updated_at") or utcnow().isoformat()),
        "updated_by": str(raw.get("updated_by") or actor or "").strip() or None,
    }
    if isinstance(raw.get("probe_evidence"), Mapping):
        out["probe_evidence"] = dict(raw["probe_evidence"])
    return out


def normalize_entity_payload(payload: Mapping[str, Any], *, partial: bool = False,
                             actor: str | None = None) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise EntityInvalid("请求内容需要是对象")
    out: dict[str, Any] = {}
    if not partial or "key" in payload:
        out["key"] = normalize_entity_key(payload.get("key"))
    if not partial or "label" in payload:
        label = str(payload.get("label") or "").strip()
        if not label:
            raise EntityInvalid("实体名称（label）不能为空", field="label")
        if len(label) > 100:
            raise EntityInvalid("实体名称不能超过 100 个字符", field="label")
        out["label"] = label
    if not partial or "description" in payload:
        out["description"] = str(payload.get("description") or "").strip()
    if not partial or "aliases" in payload:
        out["aliases"] = _clean_str_list(payload.get("aliases"), field="aliases")
    if not partial or "members" in payload:
        raw_members = payload.get("members") or []
        if not isinstance(raw_members, list):
            raise EntityInvalid("成员列表（members）需要是数组", field="members")
        seen_vals: set[str] = set()
        members: list[dict[str, Any]] = []
        for idx, m in enumerate(raw_members):
            norm = normalize_member(m, index=idx)
            vkey = norm["value"].lower()
            if vkey in seen_vals:
                raise EntityInvalid(f"实体成员值「{norm['value']}」重复", field=f"members[{idx}].value")
            seen_vals.add(vkey)
            members.append(norm)
        out["members"] = members
    if not partial or "bindings" in payload:
        raw_bindings = payload.get("bindings") or []
        if not isinstance(raw_bindings, list):
            raise EntityInvalid("物理绑定列表（bindings）需要是数组", field="bindings")
        seen_cols: set[tuple[str, str, str]] = set()
        bindings: list[dict[str, Any]] = []
        for idx, b in enumerate(raw_bindings):
            norm = normalize_binding(b, index=idx, actor=actor)
            col_key = (norm["source_name"].lower(), norm["table_name"].lower(), norm["column_name"].lower())
            if col_key in seen_cols:
                raise EntityInvalid(
                    f"数据源「{norm['source_name']}」表「{norm['table_name']}.{norm['column_name']}」重复绑定",
                    field=f"bindings[{idx}]",
                )
            seen_cols.add(col_key)
            bindings.append(norm)
        out["bindings"] = bindings
    if not partial or "caliber_params" in payload:
        raw_params = payload.get("caliber_params") or []
        if not isinstance(raw_params, list):
            raise EntityInvalid("口径参数映射（caliber_params）需要是数组", field="caliber_params")
        out["caliber_params"] = [normalize_caliber_param(p, index=idx) for idx, p in enumerate(raw_params)]
    self_key = str(out.get("key") or payload.get("key") or "").strip().lower()
    if not partial or "relations" in payload:
        raw_relations = payload.get("relations") or []
        if not isinstance(raw_relations, list):
            raise EntityInvalid("对象拓扑关系列表（relations）需要是数组", field="relations")
        seen_rels: set[tuple[str, str, str, str, str, str]] = set()
        relations: list[dict[str, Any]] = []
        for idx, rel in enumerate(raw_relations):
            norm = normalize_relation(rel, index=idx, self_key=self_key, actor=actor)
            rel_key = (
                norm["relation_type"].lower(),
                norm["target_entity_key"].lower(),
                norm["join_source_name"].lower(),
                norm["join_table"].lower(),
                norm["from_column"].lower(),
                norm["to_column"].lower(),
            )
            if rel_key in seen_rels:
                continue
            seen_rels.add(rel_key)
            relations.append(norm)
        out["relations"] = relations
    if not partial or "event_bindings" in payload:
        raw_evts = payload.get("event_bindings") or []
        if not isinstance(raw_evts, list):
            raise EntityInvalid("离散事件绑定列表（event_bindings）需要是数组", field="event_bindings")
        seen_evts: set[tuple[str, str, str, str, str]] = set()
        event_bindings: list[dict[str, Any]] = []
        for idx, ev in enumerate(raw_evts):
            norm = normalize_event_binding(ev, index=idx, actor=actor)
            ev_key = (
                str(norm.get("source_id") or norm["source_name"]).strip().lower(),
                norm["table_name"].lower(),
                norm["entity_column"].lower(),
                norm["event_type_column"].lower(),
                norm.get("filter_sql", "").strip().lower(),
            )
            if ev_key in seen_evts:
                continue
            seen_evts.add(ev_key)
            event_bindings.append(norm)
        out["event_bindings"] = event_bindings
    if not partial or "action_bindings" in payload:
        raw_actions = payload.get("action_bindings") or []
        if not isinstance(raw_actions, list):
            raise EntityInvalid("可执行动作绑定列表（action_bindings）需要是数组", field="action_bindings")
        action_bindings: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_actions):
            if not isinstance(item, Mapping):
                raise EntityInvalid(f"action_bindings[{idx}] 需要是对象", field=f"action_bindings[{idx}]")
            cap = str(item.get("capability_name") or item.get("capability") or "").strip()
            if not cap:
                raise EntityInvalid(f"action_bindings[{idx}] 缺少 capability_name", field=f"action_bindings[{idx}]")
            st = str(item.get("status") or "proposed").strip()
            if st not in ENTITY_STATUSES:
                raise EntityInvalid(f"action_bindings[{idx}] 状态无效", field=f"action_bindings[{idx}]")
            action_bindings.append(
                {
                    "id": str(item.get("id") or f"act_{idx + 1}"),
                    "name": str(item.get("name") or cap),
                    "capability_name": cap,
                    "arg_mapping": dict(item.get("arg_mapping") or item.get("args_template") or {}),
                    "min_autonomy_level": str(item.get("min_autonomy_level") or "L2"),
                    "rollback_capability": str(item.get("rollback_capability") or "") or None,
                    "approval_role": str(item.get("approval_role") or "").strip() or None,
                    "description": str(item.get("description") or item.get("note") or "").strip(),
                    "status": st,
                    "note": str(item.get("note") or item.get("description") or ""),
                    "updated_by": actor or item.get("updated_by"),
                }
            )
        out["action_bindings"] = action_bindings
    if not partial or "constraint_rules" in payload:
        raw_rules = payload.get("constraint_rules") or []
        if not isinstance(raw_rules, list):
            raise EntityInvalid("业务约束规则列表（constraint_rules）需要是数组", field="constraint_rules")
        constraint_rules: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_rules):
            if not isinstance(item, Mapping):
                raise EntityInvalid(f"constraint_rules[{idx}] 需要是对象", field=f"constraint_rules[{idx}]")
            expr = str(item.get("expression") or "").strip()
            if not expr:
                raise EntityInvalid(f"constraint_rules[{idx}] 缺少 expression", field=f"constraint_rules[{idx}]")
            st = str(item.get("status") or "proposed").strip()
            if st not in ENTITY_STATUSES:
                raise EntityInvalid(f"constraint_rules[{idx}] 状态无效", field=f"constraint_rules[{idx}]")
            sev = str(item.get("severity") or "hard").strip()
            if sev not in ("hard", "soft"):
                raise EntityInvalid(f"constraint_rules[{idx}] severity 须为 hard 或 soft", field=f"constraint_rules[{idx}]")
            constraint_rules.append(
                {
                    "id": str(item.get("id") or f"rule_{idx + 1}"),
                    "name": str(item.get("name") or expr[:40]),
                    "expression": expr,
                    "severity": sev,
                    "freshness_ttl_seconds": int(item.get("freshness_ttl_seconds") or 900),
                    "status": st,
                    "note": str(item.get("note") or ""),
                    "updated_by": actor or item.get("updated_by"),
                }
            )
        out["constraint_rules"] = constraint_rules
    if "owner_workspace_id" in payload:
        raw_ows = payload.get("owner_workspace_id")
        out["owner_workspace_id"] = str(raw_ows).strip()[:32] if raw_ows is not None and str(raw_ows).strip() else None
    return out


# --------------------------------------------------------------------------
# 运行时对齐与状态过滤（只认 verified / confirmed）
# --------------------------------------------------------------------------


def _as_dict(entity: CanonicalEntity | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(entity, Mapping):
        return dict(entity)
    return {
        "id": entity.id,
        "key": entity.key,
        "label": entity.label,
        "description": entity.description or "",
        "aliases": list(entity.aliases or []),
        "members": list(entity.members or []),
        "bindings": list(entity.bindings or []),
        "caliber_params": list(entity.caliber_params or []),
        "relations": list(getattr(entity, "relations", None) or []),
        "event_bindings": list(getattr(entity, "event_bindings", None) or []),
        "action_bindings": list(getattr(entity, "action_bindings", None) or []),
        "constraint_rules": list(getattr(entity, "constraint_rules", None) or []),
        "owner_workspace_id": getattr(entity, "owner_workspace_id", None),
        "version": int(entity.version or 1),
        "created_by": entity.created_by,
        "updated_by": entity.updated_by,
        "created_at": entity.created_at.isoformat() if getattr(entity, "created_at", None) else None,
        "updated_at": entity.updated_at.isoformat() if getattr(entity, "updated_at", None) else None,
    }


def entity_to_dict(entity: CanonicalEntity | Mapping[str, Any], *, restricted: bool = False) -> dict[str, Any]:
    """序列化标准实体；受限视角（user 角色）隐去物理表名、列名、数据源内部 ID 与底层编码。"""
    data = _as_dict(entity)
    if not restricted:
        return data
    return {
        "id": data["id"],
        "key": data["key"],
        "label": data["label"],
        "description": data["description"],
        "aliases": list(data.get("aliases") or []),
        "members": [
            {"value": m.get("value"), "label": m.get("label"), "aliases": list(m.get("aliases") or [])}
            for m in (data.get("members") or []) if isinstance(m, Mapping)
        ],
        "version": data["version"],
    }


def confirmed_bindings(
    entity: CanonicalEntity | Mapping[str, Any],
    *,
    source_id: str | None = None,
    source_name: str | None = None,
    table_name: str | None = None,
) -> list[dict[str, Any]]:
    """返回已生效（verified / confirmed）的物理列绑定；proposed 与 rejected 一律排除。"""
    data = _as_dict(entity)
    out: list[dict[str, Any]] = []
    for item in data.get("bindings") or []:
        if not isinstance(item, Mapping) or item.get("status") not in ACTIVE_ENTITY_STATUSES:
            continue
        if source_id and str(item.get("source_id") or "") != source_id:
            continue
        if source_name and _norm_token(item.get("source_name")) != _norm_token(source_name):
            continue
        if table_name and _norm_token(item.get("table_name")) != _norm_token(table_name):
            continue
        out.append(dict(item))
    return out


def confirmed_caliber_params(
    entity: CanonicalEntity | Mapping[str, Any],
    *,
    workflow_id: str | None = None,
    card_id: str | None = None,
) -> list[dict[str, Any]]:
    """返回已生效（verified / confirmed）的口径输入参数映射。"""
    data = _as_dict(entity)
    out: list[dict[str, Any]] = []
    for item in data.get("caliber_params") or []:
        if not isinstance(item, Mapping) or item.get("status") not in ACTIVE_ENTITY_STATUSES:
            continue
        if workflow_id and str(item.get("workflow_id") or "") != workflow_id:
            continue
        if card_id and item.get("card_id") and str(item.get("card_id") or "") != card_id:
            continue
        out.append(dict(item))
    return out


def confirmed_relations(
    entity: CanonicalEntity | Mapping[str, Any],
    *,
    target_entity_key: str | None = None,
    include_proposed: bool = False,
) -> list[dict[str, Any]]:
    """返回已生效（verified / confirmed；或 explore 显式允许时的 proposed）的对象拓扑关系边。"""
    data = _as_dict(entity)
    allowed = (*ACTIVE_ENTITY_STATUSES, "proposed") if include_proposed else ACTIVE_ENTITY_STATUSES
    out: list[dict[str, Any]] = []
    for item in data.get("relations") or []:
        if not isinstance(item, Mapping) or item.get("status") not in allowed:
            continue
        if target_entity_key and _norm_token(item.get("target_entity_key")) != _norm_token(target_entity_key):
            continue
        out.append(dict(item))
    return out


def confirmed_event_bindings(
    entity: CanonicalEntity | Mapping[str, Any],
    *,
    source_name: str | None = None,
    include_proposed: bool = False,
) -> list[dict[str, Any]]:
    """返回已生效（verified / confirmed；或 explore 显式允许时的 proposed）的离散事件表绑定。"""
    data = _as_dict(entity)
    allowed = (*ACTIVE_ENTITY_STATUSES, "proposed") if include_proposed else ACTIVE_ENTITY_STATUSES
    out: list[dict[str, Any]] = []
    for item in data.get("event_bindings") or []:
        if not isinstance(item, Mapping) or item.get("status") not in allowed:
            continue
        if source_name and _norm_token(item.get("source_name")) != _norm_token(source_name):
            continue
        out.append(dict(item))
    return out


def confirmed_action_bindings(
    entity: CanonicalEntity | Mapping[str, Any],
    *,
    include_proposed: bool = False,
) -> list[dict[str, Any]]:
    """返回已生效（或显式允许时的 proposed）的对象可执行动作绑定。"""
    data = _as_dict(entity)
    allowed = (*ACTIVE_ENTITY_STATUSES, "proposed") if include_proposed else ACTIVE_ENTITY_STATUSES
    return [dict(item) for item in (data.get("action_bindings") or []) if isinstance(item, Mapping) and item.get("status") in allowed]


def confirmed_constraint_rules(
    entity: CanonicalEntity | Mapping[str, Any],
    *,
    include_proposed: bool = False,
) -> list[dict[str, Any]]:
    """返回已生效（或显式允许时的 proposed）的对象硬/软约束规则。"""
    data = _as_dict(entity)
    allowed = (*ACTIVE_ENTITY_STATUSES, "proposed") if include_proposed else ACTIVE_ENTITY_STATUSES
    return [dict(item) for item in (data.get("constraint_rules") or []) if isinstance(item, Mapping) and item.get("status") in allowed]


def resolve_caliber_param(
    entity: CanonicalEntity | Mapping[str, Any],
    *,
    workflow_id: str,
    card_id: str | None = None,
) -> str | None:
    """把标准业务实体解析为目标口径的入口参数名（优先匹配指定 card_id，其次匹配同工作流通用参数）。"""
    matches = confirmed_caliber_params(entity, workflow_id=workflow_id)
    if card_id:
        for item in matches:
            if str(item.get("card_id") or "") == card_id:
                return str(item["param_name"])
    for item in matches:
        if not item.get("card_id") or card_id is None:
            return str(item["param_name"])
    return str(matches[0]["param_name"]) if matches else None


class SourceCode(str):
    """A verified local operand. Keep its origin across in-memory metric and drill-down calls."""

    source_name: str

    def __new__(cls, value: str, source_name: str):
        code = super().__new__(cls, value)
        code.source_name = source_name
        return code

    def __getnewargs__(self):
        return str(self), self.source_name


def translate_entity_value(
    entity: CanonicalEntity | Mapping[str, Any],
    raw_value: Any,
    *,
    from_source: str | None = None,
    to_source: str | None = None,
) -> dict[str, str] | None:
    """把源侧实体值确定性地翻译成标准值与目标源编码。

    - 有标准成员表（members 非空）时：严格按 from_source 的 source_codes、标准 value、label、aliases 精确匹配，
      再用 to_source 的 source_codes（缺省回退标准 value）给出 target_value；找不到返回 None，绝不模糊猜测。
    - 成员表为空（开放式编码域，如千万级订单号/批次号）时：仅当两侧数据源在该实体上均有已确认绑定时原样透传。
    """
    if not from_source and isinstance(raw_value, SourceCode):
        from_source = raw_value.source_name
    probe = str(raw_value or "").strip()
    if not probe:
        return None
    data = _as_dict(entity)
    members = [m for m in (data.get("members") or []) if isinstance(m, Mapping)]
    probe_norm = probe.lower()

    if members:
        matched: Mapping[str, Any] | None = None
        if from_source:
            src_norm = _norm_token(from_source)
            for member in members:
                codes = member.get("source_codes")
                if isinstance(codes, Mapping):
                    for k, v in codes.items():
                        if _norm_token(k) == src_norm and _norm_token(v) == probe_norm:
                            matched = member
                            break
                if matched is not None:
                    break
        if matched is None:
            for member in members:
                candidates = [member.get("value"), member.get("label"), *(member.get("aliases") or [])]
                codes = member.get("source_codes")
                if not from_source and isinstance(codes, Mapping):
                    candidates.extend(codes.values())
                if any(_norm_token(c) == probe_norm for c in candidates if c is not None):
                    matched = member
                    break
        if matched is None:
            return None
        canonical = str(matched.get("value") or "").strip()
        label = str(matched.get("label") or canonical).strip()
        target_value = canonical
        if to_source and isinstance(matched.get("source_codes"), Mapping):
            dst_norm = _norm_token(to_source)
            for k, v in matched["source_codes"].items():
                if _norm_token(k) == dst_norm and str(v or "").strip():
                    target_value = str(v).strip()
                    break
        return {"canonical": canonical, "label": label, "target_value": target_value}

    if from_source and not (
        confirmed_bindings(data, source_name=from_source)
        or confirmed_event_bindings(data, source_name=from_source)
    ):
        return None
    if to_source and not (
        confirmed_bindings(data, source_name=to_source)
        or confirmed_event_bindings(data, source_name=to_source)
    ):
        return None
    return {"canonical": probe, "label": probe, "target_value": probe}


def entities_bridging_sources(
    entities: Iterable[CanonicalEntity | Mapping[str, Any]],
    *,
    source_name: str,
    tables: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """找出在当前数据源（及可选表集合）上有已确认绑定、并且同时桥接到其他数据源的标准实体。"""
    table_keys = {_norm_token(t) for t in tables} if tables is not None else None
    out: list[dict[str, Any]] = []
    for entity in entities:
        data = _as_dict(entity)
        active = confirmed_bindings(data)
        here = [
            b for b in active
            if _norm_token(b.get("source_name")) == _norm_token(source_name)
            and (table_keys is None or _norm_token(b.get("table_name")) in table_keys)
        ]
        if not here:
            continue
        peers = [b for b in active if _norm_token(b.get("source_name")) != _norm_token(source_name)]
        out.append({
            "entity_id": data["id"],
            "key": data["key"],
            "label": data["label"],
            "local_bindings": here,
            "peer_bindings": peers,
            "peer_sources": sorted({str(b["source_name"]) for b in peers}),
        })
    return out


# --------------------------------------------------------------------------
# 数据库读写与乐观锁审阅
# --------------------------------------------------------------------------


async def list_entities(
    session: AsyncSession,
    *,
    source_name: str | None = None,
    only_active_bindings: bool = False,
) -> list[CanonicalEntity]:
    rows = list((await session.execute(select(CanonicalEntity).order_by(CanonicalEntity.key.asc()))).scalars())
    if not source_name:
        return rows
    src_norm = _norm_token(source_name)
    matched: list[CanonicalEntity] = []
    for row in rows:
        bindings = confirmed_bindings(row) if only_active_bindings else (row.bindings or [])
        if any(isinstance(b, Mapping) and _norm_token(b.get("source_name")) == src_norm for b in bindings):
            matched.append(row)
    return matched


async def get_entity(session: AsyncSession, entity_id: str) -> CanonicalEntity | None:
    return await session.get(CanonicalEntity, str(entity_id or "").strip())


async def get_entity_by_key(session: AsyncSession, key: str) -> CanonicalEntity | None:
    clean = str(key or "").strip().lower()
    if not clean:
        return None
    return (
        await session.execute(select(CanonicalEntity).where(CanonicalEntity.key == clean).limit(1))
    ).scalar_one_or_none()


async def create_entity(
    session: AsyncSession,
    payload: Mapping[str, Any],
    *,
    actor: str | None = None,
) -> CanonicalEntity:
    fields = normalize_entity_payload(payload, partial=False, actor=actor)
    existing = await get_entity_by_key(session, fields["key"])
    if existing is not None:
        raise EntityConflict(f"标准实体标识「{fields['key']}」已存在", field="key")
    row = CanonicalEntity(
        key=fields["key"],
        label=fields["label"],
        description=fields["description"],
        aliases=fields["aliases"],
        members=fields["members"],
        bindings=fields["bindings"],
        caliber_params=fields["caliber_params"],
        relations=fields.get("relations", []),
        event_bindings=fields.get("event_bindings", []),
        action_bindings=fields.get("action_bindings", []),
        constraint_rules=fields.get("constraint_rules", []),
        owner_workspace_id=fields.get("owner_workspace_id"),
        version=1,
        created_by=actor,
        updated_by=actor,
    )
    session.add(row)
    await session.flush()
    return row


async def update_entity(
    session: AsyncSession,
    entity_id: str,
    payload: Mapping[str, Any],
    *,
    actor: str | None = None,
) -> CanonicalEntity:
    row = await get_entity(session, entity_id)
    if row is None:
        raise EntityNotFound(f"标准实体「{entity_id}」不存在")
    expected_version = payload.get("version")
    if expected_version is not None:
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version != row.version:
            raise EntityConflict(
                f"标准实体「{row.label}」已被其他人修改（当前版本 v{row.version}），请刷新后再保存",
                field="version",
            )
    fields = normalize_entity_payload(payload, partial=True, actor=actor)
    if "key" in fields and fields["key"] != row.key:
        clash = await get_entity_by_key(session, fields["key"])
        if clash is not None and clash.id != row.id:
            raise EntityConflict(f"标准实体标识「{fields['key']}」已存在", field="key")
        row.key = fields["key"]
    for attr in ("label", "description", "aliases", "members", "bindings", "caliber_params", "relations", "event_bindings", "action_bindings", "constraint_rules", "owner_workspace_id"):
        if attr in fields:
            setattr(row, attr, fields[attr])
    row.version = int(row.version or 1) + 1
    row.updated_by = actor
    await session.flush()
    return row


async def review_entity_item(
    session: AsyncSession,
    entity_id: str,
    *,
    target_kind: str,
    item_id: str,
    status: str,
    reason: str = "",
    actor: str | None = None,
    expected_version: int | None = None,
) -> CanonicalEntity:
    """审阅单条物理表列绑定、口径参数映射、对象拓扑关系或离散事件绑定（confirmed / rejected / verified）。"""
    attr_map = {
        "binding": "bindings",
        "caliber_param": "caliber_params",
        "relation": "relations",
        "event_binding": "event_bindings",
        "action_binding": "action_bindings",
        "constraint_rule": "constraint_rules",
    }
    if target_kind not in attr_map:
        raise EntityInvalid(
            "审阅对象类型须为 binding、caliber_param、relation、event_binding、action_binding 或 constraint_rule",
            field="target_kind",
        )
    if status not in ENTITY_STATUSES:
        raise EntityInvalid(f"状态「{status}」无效，可选：{', '.join(ENTITY_STATUSES)}", field="status")
    row = await get_entity(session, entity_id)
    if row is None:
        raise EntityNotFound(f"标准实体「{entity_id}」不存在")
    if expected_version is not None and int(expected_version) != int(row.version or 1):
        raise EntityConflict(f"标准实体「{row.label}」版本已变更（当前 v{row.version}），请刷新后重试", field="version")

    attr = attr_map[target_kind]
    items = [dict(x) for x in (getattr(row, attr) or []) if isinstance(x, Mapping)]
    found = False
    now = utcnow().isoformat()
    for item in items:
        if str(item.get("id") or "") == str(item_id or "").strip():
            item["status"] = status
            if reason.strip():
                item["reason"] = reason.strip()
            item["updated_at"] = now
            item["updated_by"] = actor
            found = True
            break
    if not found:
        raise EntityNotFound(f"标准实体「{row.label}」中不存在子项「{item_id}」")
    setattr(row, attr, items)
    row.version = int(row.version or 1) + 1
    row.updated_by = actor
    await session.flush()
    return row


async def delete_entity(session: AsyncSession, entity_id: str) -> bool:
    row = await get_entity(session, entity_id)
    if row is None:
        return False
    await session.delete(row)
    await session.flush()
    return True
