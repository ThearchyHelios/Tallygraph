"""A single business grouping, bound to a live metric and a complete result set."""
from __future__ import annotations

from dataclasses import replace
import re
from typing import Any

from app.chat import clarification, intent, meaning, metric_choice, object_filters, period
from app.data.engine import masked_columns
from app.data.names import name_key
from app.ledger.business_definition import safe_text


LABELS = "question_group_labels"
MAX_GROUPS = 100
_UNAVAILABLE = "无法确认该分组的业务名称，请联系维护者核对维度和对象名称。"
_TOO_MANY = "分组结果不完整，请把范围缩小到一百组以内再查。"
_MASKED = "分组结果受权限保护。"
_UNSUPPORTED = "一次可按一个业务维度查看区间内各组的指标值。请单独查询时间趋势、排名或比较。"


def _group(question, metric, reading):
    dims = [d for d in metric.dimensions or [] if not d.get("contribution_only")]
    labels = object_filters.spoken_labels(dims)
    # Words inside a registered measure are not instructions to group the result.
    names_in_question = [hit.span() for term in (metric.name, metric.key, *(metric.aliases or []))
                         for hit in metric_choice._occurrences(question.casefold(), term)]
    matches = []
    for dim in dims:
        label = labels[dim["key"]]
        if not label:
            continue
        names = sorted({label, object_filters.label(dim)}, key=len, reverse=True)
        term = "(?:" + "|".join(re.escape(name) for name in names if name) + ")"
        for match in re.finditer(
            r"(?:(?:按(?:照)?|分)\s*(?:各|不同)?|(?:各|每一?)(?:个|家|条|位|种|款|间)?)\s*"
            + term + r"(?:\s*(?:来)?(?:分组|分开|拆开|拆分|分别列出|逐项列出|汇总))?", question, re.I,
        ):
            if not any(i < match.end() and match.start() < j for i, j in names_in_question):
                matches.append((dim, label, match, names))
    if len(matches) > 1:
        return None, _UNSUPPORTED
    if not matches:
        if (reading and reading.kind == "breakdown") or re.search(r"按[^，。！？]{1,32}(?:分组|拆分)", question):
            available = "、".join(filter(None, labels.values()))
            return None, f"请确认要按哪一项分组，可选「{available}」。" if available else "该口径暂未配置可用的分组维度。"
        return None, ""
    dim, label, match, names = matches[0]
    if reading and reading.group and reading.group not in names and reading.group not in match[0]:
        return None, f"请确认是否按「{label}」分组。"
    return (dim, label, question[:match.start()] + " " + question[match.end():]), ""


async def resolve(session, subject, choice, reading=None):
    """Return None to continue the ordinary question path. Never invent a grouping from a model guess."""
    metric = choice.metric
    if not metric:
        return None
    selected, error = _group(subject.question, metric, reading)
    if not selected:
        return (subject, {}, error) if error else None
    dim, label, remaining = selected
    if metric.calc_mode != "expression" or not metric.date_column:
        return subject, {}, f"该口径暂不支持按「{label}」分组核对，请选择有业务日期且支持该维度的指标。"
    if (period._groups(period._normalize(remaining)) or subject.period.grain not in (None, "total")
            or period._multi_period(remaining) or re.search(r"趋势|走势|排名|排行|排序|前几|最高|最低", remaining)):
        return subject, {}, _UNSUPPORTED
    subject = clarification.require_period(replace(subject, selected=(metric.id, metric.version), intent_kind="breakdown"))
    if subject.period.reason:
        return subject, {}, subject.period.reason
    subject = replace(subject, period=replace(subject.period, grain="total"))
    filters, issue = await metric_choice.segment(
        session, intent.wording(remaining), metric, source_name=choice.explicit_source,
        grain="total", proposed=dict(subject.object_values))
    if issue:
        return subject, {}, issue
    from app.db.models import DataSource

    source = await session.get(DataSource, metric.source_id)
    if not source or not source.enabled:
        return subject, {}, metric_choice.UNAVAILABLE
    if name_key(dim["column"]) in {name_key(c) for c in masked_columns(source.options)}:
        return subject, {}, _MASKED
    scope = metric_choice.bind(meaning.bounds(subject.period), metric)
    scope.update(metric_group=dim["key"], group_label=label)
    if filters:
        scope.update(metric_filters=filters, metric_filter_labels={
            d["key"]: object_filters.label(d) for d in metric.dimensions if d["key"] in filters
        })
    return subject, scope, ""


def translations(scope, metric, source, entities):
    """Keep only confirmed codes of this source. None rejects an inconsistent or hidden binding."""
    dims = [d for d in metric.dimensions or [] if not d.get("contribution_only")]
    key = scope.get("metric_group")
    eligible = [d for d in dims if d["key"] == key]
    if (len(eligible) != 1 or metric.calc_mode != "expression" or key == metric.key
            or object_filters.spoken_labels(dims)[key] != scope.get("group_label")):
        return None
    dim = eligible[0]
    if name_key(dim["column"]) in {name_key(c) for c in masked_columns(source.options)}:
        return None
    linked = list(object_filters._entities(metric, dim, entities, source))
    if len(linked) > 1 or (not linked and dim.get("entity_key")):
        return None
    names = {}
    for member in (linked[0].members or []) if linked else ():
        codes = [code for owner, code in (member.get("source_codes") or {}).items()
                 if name_key(owner) == name_key(source.name)]
        code = str(codes[0] if codes else member["value"])
        if code in names or len(codes) > 1:
            return None
        names[code] = safe_text(member.get("label"), raw=code)
    return names


def _business_name(name):
    return bool(safe_text(name) and re.fullmatch(r"[\w ·（）()\-]{1,120}", name))


def project(payload, scope, labels, *, masked=False):
    """Only a complete one-to-one set of business labels can be used for grouped evidence."""
    rows = payload.get("rows")
    if masked or labels is None:
        return [], _MASKED if masked else _UNAVAILABLE
    if payload.get("truncated") or not isinstance(rows, list) or len(rows) > MAX_GROUPS:
        return [], _TOO_MANY
    if ([name_key(c) for c in payload.get("columns", [])] != [name_key(scope["metric_group"]), name_key(scope["metric_key"])]
            or payload.get("row_count") != len(rows)):
        return [], _UNAVAILABLE
    shown, seen = [], set()
    for row in rows:
        if not isinstance(row, list) or len(row) != 2 or row[0] is None:
            return [], _UNAVAILABLE
        raw = str(row[0])
        label = labels.get(raw) if labels else safe_text(raw, raw=raw)
        if not _business_name(label) or name_key(label) in seen:
            return [], _UNAVAILABLE
        seen.add(name_key(label))
        shown.append([label, row[1]])
    return shown, ""


async def present(ctx, payload, scope, *, masked=False, known=None):
    """Separate the restricted code mapping from the names visible to the reader and the model."""
    from app.core.artifact_store import put_json
    from app.engine.masking import masked_cell

    rows, issue = project(payload, scope, ctx.extra.get(LABELS), masked=masked)
    # The catalog name itself can contain a value protected by an earlier query.
    if known and any(masked_cell(name, known) != name for name, _ in rows):
        rows, issue = [], _MASKED
    extra: dict[str, Any] = {}
    if not issue and rows:
        # This private artifact lets a builder trace every displayed row back to the SQL result.
        extra["group_origin"] = await put_json(
            {"codes": [r[0] for r in payload["rows"]], "labels": [r[0] for r in rows]},
            kind="metric_group_origin", run_id=ctx.run_id or "", node_id=ctx.node_id or "")
    if issue:
        extra["group_issue"] = issue
    visible = {**payload, "rows": rows, "row_count": len(rows)}
    if rows:
        visible["column_types"] = {**(payload.get("column_types") or {}), payload["columns"][0]: "text"}
    if issue:
        visible["message"] = issue
    if issue == _TOO_MANY:
        visible["truncated"] = True
    return visible, extra


def issue(snap):
    reason = snap.get("group_issue")
    return reason if reason in (_UNAVAILABLE, _MASKED, _TOO_MANY) else _UNAVAILABLE


def answer(scope, info, snap, header, value):
    """Render both labels and measures as evidence cells, never as model-produced values."""
    if snap.get("group_issue"):
        return issue(snap)
    if snap.get("no_data"):
        return header + "数据覆盖不完整，无法确认每个分组的结果。"
    label = scope.get("group_label")
    if (not snap.get("group_origin") or not _business_name(label) or len(info.rows) > MAX_GROUPS
            or len(info.rows) != snap.get("row_count") or not re.fullmatch(r"\w+", info.columns[0])):
        return _UNAVAILABLE
    from app.core.artifact_store import load

    try:
        origin = load(snap["group_origin"])
    except (ValueError, OSError):
        return _UNAVAILABLE
    if (not isinstance(origin, dict) or origin.get("labels") != [row[0] for row in info.rows]
            or len(origin.get("codes", [])) != len(info.rows)):
        return _UNAVAILABLE
    lines = [header, "", f"| {label} | 指标值 |", "| --- | ---: |"]
    for i, row in enumerate(info.rows):
        if not _business_name(row[0]):
            return _UNAVAILABLE
        lines.append(f"| [[v:{info.alias}.r{i}.{info.columns[0]}]] | {value(i)} |")
    return "\n".join(lines)
