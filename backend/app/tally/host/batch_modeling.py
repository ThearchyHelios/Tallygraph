"""Owner-scoped batch plans. Only the learning host may start a study or grant review eligibility."""
from __future__ import annotations

import csv
import io
import json
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Literal
from urllib.parse import urlencode

from pydantic import Field, StrictBool, StrictInt, ValidationError
from sqlalchemy import or_, select, update
from sqlalchemy.orm.attributes import set_committed_value

from app.cluster.mutex import lock
from app.data.catalog import is_date_column
from app.data.engine import masked_columns
from app.db.base import new_id, utcnow
from app.db.models import CatalogNote, DataSource
from app.db.models_tally import (
    TallyDraft, TallyEvent, TallyHead, TallyLearningAction, TallyRelease, TallyStudy,
)
from app.db.models_tally_batch import TallyModelingBatch as Batch, TallyModelingBatchItem as Item

from ..contracts import Contract, Json, Member, Refusal, digest, require
from . import access, agent, learn_preflight, learning, learning_turn

Name = Annotated[str, Field(min_length=1, max_length=180)]
TopK = Annotated[StrictInt, Field(ge=1, le=12)]
Kind = Literal["leaf", "composite"]


class RetrieveRequest(Contract):
    name: Name
    materials: str = Field(default="", max_length=200000)
    dimensions: list[Member] = Field(default_factory=list)
    source_ids: list[Member] = Field(default_factory=list)
    top_k: TopK = 8


class StructuredMetricInput(Contract):
    name: Name
    metric_key: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_]{1,64}$")
    kind: Kind | None = None
    unit: str = Field(default="", max_length=40)
    dimensions: list[Member] = Field(default_factory=list)
    materials: str = Field(min_length=1, max_length=200000)
    depends_on: list[Member] = Field(default_factory=list)
    external_release_ids: list[Member] = Field(default_factory=list)
    selected_sources: list[learning.Source] | None = None
    table_hints: list[Member] = Field(default_factory=list)


class CreateBatchRequest(Contract):
    name: Name
    zone: str = Field(default="Asia/Shanghai", max_length=80)
    raw_spec: str | None = Field(default=None, max_length=200000)
    items: list[StructuredMetricInput] | None = Field(default=None, max_length=100)
    source_ids: list[Member] = Field(default_factory=list)
    top_k: TopK = 6
    use_model: StrictBool = False
    consent: agent.Consent | None = None


class UpdateItemRequest(Contract):
    name: Name | None = None
    kind: Kind | None = None
    unit: str | None = Field(default=None, max_length=40)
    dimensions: list[Member] | None = None
    materials: str | None = Field(default=None, min_length=1, max_length=200000)
    depends_on: list[Member] | None = None
    external_release_ids: list[Member] | None = None
    selected_sources: list[learning.Source] | None = None
    status: Literal["planned", "ready", "skipped"] | None = None
    re_retrieve: StrictBool = False
    top_k: TopK = 6


class LaunchRequest(Contract):
    item_ids: list[Member] | None = None
    layer: StrictInt | None = Field(default=None, ge=0, le=16)
    consent: agent.Consent
    observed_only: StrictBool = False
    share_trial: StrictBool = False
    share_values: StrictBool = False
    max_items: StrictInt = Field(default=10, ge=1, le=20)
    expected_plan_digest: str | None = Field(default=None, max_length=64)


class LinkReleaseRequest(Contract):
    release_id: Member


def _parse(model, data):
    try:
        return model.model_validate(data)
    except ValidationError:
        raise Refusal("invalid_request", "请检查批量建模参数、指标字段及数量限制。") from None


async def _actor(s, p):
    access.manager(p)
    await access.validate_actor(s, p)
    return access.identity(p)


def _unique(values):
    return list(dict.fromkeys(values))


# Index only the public projection of the cached schema. No business database is opened.
_SYNONYMS = {
    "revenue": ("sales", "sale", "income", "turnover", "销售额", "销售", "营收", "收入", "营业额"),
    "amount": ("金额", "款额"),
    "cost": ("costs", "成本", "费用"),
    "order": ("orders", "订单", "订货"),
    "store": ("stores", "shop", "shops", "门店", "店铺"),
    "region": ("regions", "area", "大区", "区域", "地区"),
    "date": ("day", "datetime", "timestamp", "日期", "业务日"),
    "output": ("production", "产量", "完工", "产出"),
    "control": ("controls", "batch", "summary", "reconciliation", "控制", "批次", "汇总", "核对"),
    "roster": ("checklist", "清单", "名册", "台账", "应报"),
    "product": ("products", "商品", "产品"),
    "return": ("returns", "refund", "退货", "退款"),
    "dimension": ("dim", "dimensions", "维表", "维度"),
}
_ALIAS = {alias: key for key, group in _SYNONYMS.items() for alias in group}
_CHINESE = {a: key for a, key in _ALIAS.items() if not a.isascii()}
_CJK = re.compile(r"[\u3400-\u9fff]+")
_WORD = re.compile(r"[A-Z]+(?=[A-Z][a-z]|[^A-Za-z]|$)|[A-Z]?[a-z]+|[0-9]+|[\u3400-\u9fff]+")
_NUMERIC = re.compile(
    r"\b(?:tinyint|smallint|bigint|int(?:eger|\d*)|real|double|float\d*|decimal|numeric|number|money)\b", re.I)
_JOIN_WARNING = ("多个数据库中均有事实表。跨库逐行关联可能放大行数、重复计量，且传输开销较大。"
                 "建议先在各库建立叶子指标，按一致维度汇总后再用组合指标计算。")


def _tokens(*values):
    text = unicodedata.normalize("NFKC", " ".join(values))
    result = set()
    for word in _WORD.findall(text):
        if _CJK.fullmatch(word):
            result.update(word[i:i+2] for i in range(len(word) - 1))
            result.update(key for term, key in _CHINESE.items() if term in word)
            if len(word) == 1:
                result.add(word)
        else:
            word = word.casefold()
            result.add(_ALIAS.get(word, word))
    return result


def _private(name):
    return any(part.casefold().startswith("private_") for part in name.split("."))


def _hidden(db):
    return {c.rsplit(".", 1)[-1].casefold() for c in masked_columns(db.options)}


def _visible(col, hidden):
    name = col.get("name")
    return name and not _private(name) and name.casefold() not in hidden


def _value(notes, key):
    entry = notes.get(key)
    if isinstance(entry, dict):
        return None if entry.get("status") == "rejected" else entry.get("value")
    return entry


def _scrubber(hidden):
    # Also remove physical identifiers repeated in comments, copied specs and study questions.
    terms = [r"private_[\w$]*", r"[a-z][a-z0-9+.-]{0,31}://\S+",
             r"\b(?:password|token|api_key|dsn|username|host|port)\s*[=:]\s*\S+"]
    if hidden:
        terms.append(r"(?<![a-z0-9_])(?:" + "|".join(map(re.escape, sorted(hidden))) + r")(?![a-z0-9_])")
    pattern = re.compile("|".join(terms), re.I)
    return lambda text: pattern.sub("…", text) if isinstance(text, str) else ""


@dataclass
class _Table:
    overview: Json
    tokens: set[str]
    columns: dict[str, set[str]]
    measures: set[str]
    dates: list[str]
    neighbors: set[str] = field(default_factory=set)


@dataclass
class _Catalog:
    sources: dict[str, Json]
    tables: dict[tuple[str, str], _Table]
    clean: Callable[[str | None], str]

    def check_sources(self, ids):
        require(set(ids) <= self.sources.keys(), "unknown_source", "请选择已启用且授权的只读数据源。")

    def check_selection(self, choices):
        require(len(choices) <= 12, "too_many_tables", "每个叶子指标至多选择 12 张表。")
        keys = [(c["source_id"], c["table"]) for c in choices]
        self.check_sources(sid for sid, _ in keys)
        require(len(keys) == len(set(keys)), "duplicate_table", "同一张表只能选择一次。")
        require(all(key in self.tables for key in keys), "unknown_table", "请从当前授权目录中选择表。")

    def diagnostics(self, choices):
        keys = [(c["source_id"], c["table"]) for c in choices]
        facts = {sid for sid, name in keys if (t := self.tables.get((sid, name)))
                 and t.overview["kind"] in ("fact", "log", "snapshot")}
        return dict(cross_db_sources=_unique(sid for sid, _ in keys),
                    cross_db_join_warning=_JOIN_WARNING if len(facts) > 1 else None)


def _index_table(name, meta, notes, hidden, clean):
    label = clean(_value(notes, "label"))
    comment = clean(meta.get("comment"))
    description = clean(_value(notes, "description"))
    kind = _value(notes, "kind")
    words = _tokens(name, label)
    if "roster" in words:
        kind = "roster"
    elif "control" in words:
        kind = "control"
    elif kind not in ("fact", "dimension", "control", "roster", "snapshot", "log", "config"):
        kind = "dimension" if "dimension" in words else "fact"
    columns, measures, dates = {}, set(), []
    business = _value(notes, "business_date")
    if isinstance(business, dict):
        business = business.get("column")
    annotated = bool(label or description or any(_value(notes, k) for k in ("kind", "grain", "dedup", "valid_filter")))
    for col in meta.get("columns") or []:
        if not _visible(col, hidden):
            continue
        key, data_type = col["name"], str(col.get("type") or "")
        info = notes.get("columns", {}).get(key, {})
        labels = [clean(_value(info, k)) for k in ("label", "meaning", "unit")]
        measure = _value(info, "measure")
        annotated |= bool(any(labels) or measure or key == business)
        columns[key] = _tokens(key, *labels, clean(col.get("comment")), clean(col.get("display_name")))
        name_tokens = _tokens(key)
        if key == business or is_date_column(key, data_type) or "date" in name_tokens:
            dates.append(key)
        elif measure in ("flow", "stock", "ratio") or (
                _NUMERIC.search(data_type) and measure != "identifier" and not {"id", "key"} & name_tokens):
            measures.add(key)
    keys = _value(notes, "keys")
    annotated |= bool(keys and set(keys) <= columns.keys())
    overview = dict(table=name, label=label, comment=comment, kind=kind, column_count=len(columns),
                    has_date_column=bool(dates), fk_targets=[])
    return _Table(overview, _tokens(name, label, comment, description), columns, measures, dates), annotated


async def _catalog(s, source_ids=(), *, strict=True):
    all_query = select(DataSource.id, DataSource.name, DataSource.kind, DataSource.description,
                       DataSource.current_snapshot_id, DataSource.schema_cache, DataSource.options,
                       DataSource.host, DataSource.port, DataSource.database).where(
        DataSource.enabled.is_(True), DataSource.readonly.is_(True), DataSource.origin.in_(("manual", "upload")))
    all_dbs = (await s.execute(all_query.order_by(DataSource.id))).all()
    hidden_text = {name for db in all_dbs for name in _hidden(db)}
    for db in all_dbs:
        if db.host:
            hidden_text.add(db.host)
        if db.port:
            hidden_text.add(str(db.port))
        if db.kind == "sqlite" and db.database:
            hidden_text.add(db.database)
    selected_ids = set(source_ids)
    dbs = [db for db in all_dbs if db.id in selected_ids] if selected_ids else all_dbs
    clean = _scrubber(hidden_text)
    catalog = _Catalog({}, {}, clean)
    notes = {(sid, table): data for sid, table, data in await s.execute(
        select(CatalogNote.source_id, CatalogNote.table_name, CatalogNote.notes)
        .where(CatalogNote.source_id.in_([db.id for db in dbs]))) if not _private(table)}
    for db in dbs:
        sid = db.id
        hidden = _hidden(db)
        schema = (db.schema_cache or {}).get("tables", {})
        entries, annotated = [], set()
        for name, meta in sorted(schema.items()):
            if _private(name):
                continue
            index, has_note = _index_table(name, meta, notes.get((sid, name), {}), hidden, clean)
            catalog.tables[sid, name] = index
            entries.append(index.overview)
            if has_note:
                annotated.add(name)
        for row in entries:
            name = row["table"]
            index = catalog.tables[sid, name]
            relations = notes.get((sid, name), {}).get("relations", [])
            for rel in [*(schema[name].get("foreign_keys") or []), *relations]:
                target = rel.get("to_table") or rel.get("referred_table")
                other = catalog.tables.get((sid, target))
                if not other or target == name or rel.get("status") == "rejected":
                    continue
                local = rel.get("columns") or rel.get("constrained_columns") or []
                remote = rel.get("to_columns") or rel.get("referred_columns") or schema[target].get("pk") or []
                if not set(local) <= index.columns.keys() or not set(remote) <= other.columns.keys():
                    continue
                if rel in relations:
                    annotated.add(name)
                # A lookup with no explicit kind, time or measure is a dimension.
                if (not _value(notes.get((sid, target), {}), "kind") and other.overview["kind"] == "fact"
                        and not other.measures and not other.dates):
                    other.overview["kind"] = "dimension"
                index.neighbors.add(target)
                other.neighbors.add(name)
                if target not in row["fk_targets"]:
                    row["fk_targets"].append(target)
        catalog.sources[sid] = dict(id=sid, name=clean(db.name), kind=db.kind, description=clean(db.description),
                                    snapshot_id=db.current_snapshot_id, table_count=len(entries),
                                    annotated_table_count=len(annotated), tables=entries)
    if strict:
        catalog.check_sources(source_ids)
    return catalog


async def _release(s, p, rid, zone=None):
    rel = await access.authorize(s, p, rid)
    manifest = rel.row.manifest
    definition = manifest.get("definition") or {}
    require(rel.head.release_id == rid and not rel.head.paused and manifest.get("format") == "tallygraph/2"
            and definition.get("format") == "tallygraph/2" and definition.get("lifecycle") == "published",
            "metric_unavailable", "请选择当前生效且未暂停的 TallyGraph v2 指标。")
    require(not zone or rel.d.binding.calendar.zone == zone, "metric_scope", "发布指标与批量计划的业务时区不一致。")
    return rel


async def _available(s, p, rid, zone=None):
    try:
        return await _release(s, p, rid, zone)
    except (Refusal, KeyError, TypeError, ValueError, AttributeError):
        return None


async def catalog_overview(s, p):
    await _actor(s, p)
    catalog = await _catalog(s)
    count = 0
    for rid in await s.scalars(select(TallyHead.release_id).where(TallyHead.paused.is_(False))):
        if await _available(s, p, rid):
            count += 1
    return dict(sources=list(catalog.sources.values()), total_sources=len(catalog.sources),
                total_tables=len(catalog.tables), published_metrics_count=count)


def _retrieve(catalog, request, hints=()):
    terms = _tokens(*map(catalog.clean, (request.name, request.materials, *request.dimensions, *hints)))
    candidates = {}
    source_hits = {sid: len(terms & _tokens(db["name"], db["description"], db["kind"]))
                   for sid, db in catalog.sources.items()}
    for (sid, name), table in catalog.tables.items():
        db, row = catalog.sources[sid], table.overview
        score, reasons = 0, []
        if hits := source_hits[sid]:
            score += min(6, 2 * hits)
            reasons.append("数据源与业务描述匹配")
        if hits := len(table.tokens & terms):
            score += min(36, 6 * hits)
            reasons.append("表名与业务注释匹配")
        if name in hints or f"{sid}.{name}" in hints:
            score += 40
            reasons.append("命中指定表提示")
        matched = [key for key, words in table.columns.items() if words & terms]
        score += min(24, 4 * len(matched))
        if key := next((key for key in matched if key in table.measures), None):
            score += 5
            reasons.append(f"命中数值字段 {key}")
        elif matched:
            reasons.append("字段名称或业务含义匹配")
        if score and table.dates:
            score += 2
            reasons.append(f"包含业务日期列 {table.dates[0]}")
        if score and table.measures:
            score += 1
            if table.dates and row["kind"] == "fact" and table.tokens & terms:
                score += 8
                reasons.append("事实表同时包含业务日期和度量")
        candidates[sid, name] = dict(source_id=sid, source_name=db["name"], source_kind=db["kind"],
                                      table=name, label=row["label"], kind_hint=row["kind"], score=score,
                                      reasons=reasons, matched_columns=matched, neighbors=sorted(table.neighbors))

    def rank(c):
        return -c["score"], c["source_id"], c["table"]

    # Choose roots before boosting. No transitive expansion through an already boosted table.
    facts = sorted((c for c in candidates.values() if c["score"] and c["kind_hint"] in ("fact", "log", "snapshot")),
                   key=rank)[:request.top_k]
    related = {(c["source_id"], name) for c in facts for name in c["neighbors"]}
    fact_sources = {c["source_id"] for c in facts}
    for key, candidate in candidates.items():
        if key in related:
            candidate["score"] += 6
            candidate["reasons"].append("外键/目录关联维表")
        if candidate["kind_hint"] in ("control", "roster") and (
                candidate["score"] or candidate["source_id"] in fact_sources):
            candidate["score"] += 4
            candidate["reasons"].append("独立控制/应报清单候选")
    top = sorted((c for c in candidates.values() if c["score"] > 0), key=rank)[:request.top_k]
    return dict(candidates=top, diagnostics=dict(scanned_sources=len(catalog.sources),
                                                  scanned_tables=len(catalog.tables), **catalog.diagnostics(top)))


async def retrieve_tables(s, p, request):
    await _actor(s, p)
    request = _parse(RetrieveRequest, request)
    return _retrieve(await _catalog(s, request.source_ids), request)


# Deterministic import and model-assisted import converge on the same typed inputs.
_HEADERS = {
    "name": ("指标名称", "指标名", "指标", "metric", "metric_name"),
    "metric_key": ("指标键", "key"), "kind": ("类型", "type", "指标类型"),
    "materials": ("口径定义", "口径", "定义", "公式", "definition", "formula"),
    "depends_on": ("依赖指标", "依赖", "dependencies"), "dimensions": ("维度",),
    "unit": ("单位",), "table_hints": ("表提示",),
}
_FIELD = {alias: key for key, aliases in _HEADERS.items() for alias in (key, *aliases)}
_KINDS = {"叶子": "leaf", "叶子指标": "leaf", "原子": "leaf", "原子指标": "leaf", "基础": "leaf",
          "复合": "composite", "复合指标": "composite", "组合": "composite", "组合指标": "composite",
          "派生": "composite"}
_MARKER = re.compile(r"(?m)^[ \t]*(?:#{1,6}[ \t]+|[-*+•][ \t]+|"
                     r"(?:[（(]?[0-9一二三四五六七八九十百]+[.、．)）])[ \t]*)")
_LIST_FIELDS = ("depends_on", "dimensions", "table_hints", "external_release_ids")


def _field(text):
    name = text.strip(" *\t").lower().replace(" ", "_")
    return _FIELD.get(name, name)


def _metric(row):
    require(isinstance(row, dict), "invalid_spec", "每个指标须为一个对象。")
    data = {}
    for header, value in row.items():
        key = _field(header)
        if value is None or value == "":
            continue
        if key == "kind" and isinstance(value, str):
            value = _KINDS.get(value, value.lower())
        elif key in _LIST_FIELDS and isinstance(value, str):
            value = [part.strip() for part in re.split(r"[,，;；、|\n]+", value) if part.strip()]
        if key == "materials" and key in data:
            value = f"{data[key]}\n{value}"
        data[key] = value
    return _parse(StructuredMetricInput, data)


def _prose(block):
    first, *rest = block.strip().splitlines()
    parts = re.split(r"[:：=＝]", first, maxsplit=1)
    name = parts[0].strip(" *\t")
    text = [parts[1].strip(" *\t")] if len(parts) == 2 else []
    row = {}
    for line in rest:
        pair = re.split(r"[:：]", line.strip(), maxsplit=1)
        if len(pair) == 2 and _field(pair[0]) in _HEADERS and _field(pair[0]) != "materials":
            row[_field(pair[0])] = pair[1].strip()
        else:
            text.append(line.strip())
    return _metric(dict(row, name=name, materials="\n".join(text).strip() or name))


def _deterministic(text):
    text = text.lstrip("\ufeff").strip()
    if text.startswith("["):
        try:
            rows = json.loads(text)
        except (ValueError, RecursionError):
            raise Refusal("invalid_spec", "请提供有效的 JSON 指标数组。") from None
        require(isinstance(rows, list), "invalid_spec", "请提供 JSON 指标数组。")
        return [_metric(row) for row in rows]
    lines = text.splitlines()
    require(lines, "invalid_spec", "请提供非空指标说明。")
    for delimiter in ("\t", "|", ","):
        if delimiter not in lines[0]:
            continue
        markdown = delimiter == "|"
        if markdown:
            rows = iter([cell.strip() for cell in line.strip().strip("|").split("|")]
                        for line in lines if line.strip())
        else:
            rows = csv.reader(io.StringIO(text), delimiter=delimiter, skipinitialspace=True, strict=True)
        try:
            headers = [_field(h) for h in next(rows)]
            if "name" not in headers or "materials" not in headers:
                continue
            items = []
            for row in rows:
                if not any(x.strip() for x in row) or (markdown and all(re.fullmatch(r":?-{2,}:?", x) for x in row)):
                    continue
                require(len(row) == len(headers), "invalid_spec", "表格列数不一致，请用引号包裹带逗号的内容。")
                items.append(_metric(dict(zip(headers, (x.strip() for x in row)))))
            return items
        except csv.Error:
            raise Refusal("invalid_spec", "请检查表格引号和分隔符。") from None
    blocks = _MARKER.split(text)
    if len(blocks) > 1:
        blocks = blocks[1:]
    elif len(lines) > 1 and all(re.search(r"[:：=＝]", line) for line in lines if line.strip()):
        blocks = lines
    return [_prose(block) for block in blocks if block.strip()]


async def _decompose(s, p, request, catalog):
    require(request.items or request.raw_spec, "empty_batch", "请提供非空指标列表或指标说明。")
    if request.use_model:
        require(request.consent is not None, "consent", "需明确授权本次模型拆解。")
        await learning_turn.check_destination(s, request.consent)
        require(request.raw_spec, "invalid_spec", "请提供需要模型拆解的指标说明。")

        async def validate(obj):
            rows = obj.get("items") if isinstance(obj, dict) else obj
            if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
                raise agent.Repair("请输出含 1 至 100 个结构化指标的 items 数组。")
            return [StructuredMetricInput.model_validate(row) for row in rows]

        prompt = ('只拆解用户的指标需求。输出 {"items":[...]}。每项须含 name、materials（原文口径和公式），'
                  '可含 metric_key（英文数字下划线）、kind（leaf 或 composite）、unit、dimensions、'
                  'depends_on（指标键数组）、table_hints。保留全部限制，不添加来源、发布编号或授权。')
        try:
            result, _ = await agent.ask(s, p, request.consent, prompt,
                                        {"raw_spec": catalog.clean(request.raw_spec)}, validate, tokens=12000)
        except Refusal as exc:
            raise Refusal(exc.code, "模型未能完成指标拆解，请核对授权与说明。", status=exc.status) from None
        specs = [_parse(StructuredMetricInput, row) for row in result]
    else:
        specs = request.items or _deterministic(request.raw_spec)
    require(1 <= len(specs) <= 100, "batch_size", "每个批量计划须包含 1 到 100 个指标。")
    return specs


def _keys(specs):
    explicit = [spec.metric_key for spec in specs if spec.metric_key]
    used = set(explicit)
    require(len(explicit) == len(used), "duplicate_metric_key", "同一批次内的指标键须唯一。")
    for spec in specs:
        if spec.metric_key:
            yield spec.metric_key
            continue
        base = re.sub("[^a-z0-9]+", "_", spec.name.lower()).strip("_")[:64]
        if not base or not re.search("[a-z]", base):
            base = "m_" + digest(spec.name)[:16]
        candidate, index = base, 1
        while candidate in used:
            index += 1
            suffix = f"_{index}"
            candidate = base[:64-len(suffix)] + suffix
        used.add(candidate)
        yield candidate


def _resolve_dependencies(items, changed):
    names = Counter(item.name.casefold() for item in items)
    aliases = {item.name.casefold(): item.metric_key for item in items if names[item.name.casefold()] == 1}
    aliases.update({item.metric_key.casefold(): item.metric_key for item in items})
    aliases.update({item.metric_key: item.metric_key for item in items})
    # Prefer the longest complete name. A reference to e.g. net_sales does not imply sales.
    pattern = "|".join(re.escape(x) for x in sorted(aliases, key=len, reverse=True))
    refs = re.compile(r"(?<![a-z0-9_])(?:" + pattern + r")(?![a-z0-9_])", re.I)
    keys = {item.metric_key for item in items}
    for item in changed:
        explicit = [aliases.get(x, aliases.get(x.casefold(), x)) for x in item.depends_on]
        inferred = []
        for match in refs.finditer(item.materials):
            term = match.group()
            target = aliases.get(term, aliases.get(term.casefold()))
            if target and target != item.metric_key:
                inferred.append(target)
        item.depends_on = _unique([*explicit, *inferred])
        item.diagnostics = dict(item.diagnostics, explicit=_unique(explicit))
        item.kind = ("composite" if item.depends_on or item.external_release_ids
                     else item.diagnostics.get("declared_kind") or "leaf")
    graph = {item.metric_key: item.depends_on for item in items}
    require(all(set(deps) <= keys for deps in graph.values()), "unknown_dependency", "依赖指标不在当前计划中。")
    layers = {}
    try:
        for key in TopologicalSorter(graph).static_order():
            layers[key] = max((layers[dep] + 1 for dep in graph[key]), default=0)
    except CycleError:
        raise Refusal("metric_cycle", "指标之间存在循环依赖，请调整公式或依赖。") from None
    require(max(layers.values()) <= 16, "dag_depth_exceeded", "指标依赖深度不能超过 16。")
    for item in items:
        item.layer = layers[item.metric_key]


def _recommend(item, catalog, top_k, selection):
    if selection is not None:
        catalog.check_selection(selection)
    if item.kind == "composite":
        item.selected_sources = []
        item.recommended_sources = []
        return
    request = RetrieveRequest(name=item.name, materials=item.materials, dimensions=item.dimensions, top_k=top_k)
    top = _retrieve(catalog, request, item.diagnostics.get("hints", []))["candidates"]
    item.recommended_sources = top
    item.selected_sources = selection if selection is not None else [
        dict(source_id=c["source_id"], table=c["table"]) for c in top[:6]]


_DIMENSION_LABELS = {"region": "大区", "store": "门店", "date": "日期", "product": "产品"}
_PLAN_FIELDS = ("metric_key", "name", "kind", "unit", "dimensions", "materials", "depends_on",
                "external_release_ids", "selected_sources", "layer")


def _plan_digest(batch, items, rows=None):
    by_id = {row["id"]: row for row in (rows or ())}
    return digest([batch.name, batch.zone, batch.source_ids, batch.conformed_dimensions, [
        {k: getattr(i, k) for k in _PLAN_FIELDS} | {
            "skipped": i.status == "skipped",
            "linked": (i.diagnostics or {}).get("linked"),
            "release_id": by_id[i.id]["release_id"] if i.id in by_id else i.release_id,
            "resolved_upstream": by_id[i.id]["diagnostics"]["resolved_upstream"] if i.id in by_id else {},
        } for i in items]])


def _plan(batch, items, catalog):
    dimensions, annotations, warnings = {}, defaultdict(set), []

    def warn(code, metric_key, message):
        warnings.append(dict(code=code, severity="caution", metric_key=metric_key, message=message))

    for item in items:
        for dimension in item.dimensions:
            parts = re.split(r"[:：=＝(\[（【]", dimension, maxsplit=1)
            label = parts[0].strip() or dimension
            key = _ALIAS.get(label.casefold(), label.casefold())
            dim = dimensions.setdefault(key, dict(key=key, label=_DIMENSION_LABELS.get(key, label),
                                                   metrics=[], conflict=None))
            if item.metric_key not in dim["metrics"]:
                dim["metrics"].append(item.metric_key)
            if len(parts) > 1:
                annotations[key].add(parts[1].strip(" )）]】").casefold())
                if len(annotations[key]) > 1 and not dim["conflict"]:
                    dim["conflict"] = "同一维度使用了不同的单位或类型，请统一后再组合。"
                    warn("dimension_conflict", item.metric_key, f"{dim['label']}的单位或类型不一致。")
        if item.kind == "composite":
            if len(item.depends_on) + len(item.external_release_ids) > 32:
                warn("fan_in_exceeds_32", item.metric_key, "依赖超过 32 项，建议先按业务域建立中间汇总指标。")
        else:
            if not item.recommended_sources and not item.selected_sources:
                warn("no_candidate_tables", item.metric_key, "未检索到匹配表，请补充口径或手动选择数据表。")
            if catalog.diagnostics(item.selected_sources)["cross_db_join_warning"]:
                warn("cross_db_multi_fact", item.metric_key, _JOIN_WARNING)
    batch.conformed_dimensions = list(dimensions.values())
    batch.warnings = warnings
    batch.plan_digest = _plan_digest(batch, items)


# A plan never grants eligibility. Re-open studies and pinned releases on every detail read.
_EDITABLE = {"planned", "ready", "failed", "skipped"}
_INBOX = {
    "needs_clarification": ("存在待澄清的业务问题。", "回答问题"),
    "needs_registration": ("请核对候选口径并登记。", "审核登记"),
    "needs_trial": ("请按登记期间试算。", "开始试算"),
    "ready_to_submit": ("已满足送审条件。", "提交审核"),
    "draft_pending_review": ("草案等待业务定义和本地绑定审核。", "查看草案"),
    "ready_to_launch_next_wave": ("当前依赖均已满足。", "启动建模"),
    "failed": ("建模未完成。", "核对并重试"),
}
_ACTIONS = set(_INBOX) - {"ready_to_launch_next_wave", "failed"}


async def _load(s, p, batch_id):
    actor = await _actor(s, p)
    batch = await s.scalar(select(Batch).where(Batch.id == batch_id, Batch.actor_id == actor)
                           .execution_options(populate_existing=True))
    require(batch, "batch_not_found", "找不到对应的批量建模计划。", status=404)
    items = list(await s.scalars(select(Item).where(Item.batch_id == batch.id, Item.actor_id == actor)
                                 .order_by(Item.created_at, Item.id).execution_options(populate_existing=True)))
    items.sort(key=lambda i: i.diagnostics.get("position", 0))
    return batch, items


def _item(items, item_id):
    found = next((i for i in items if i.id == item_id), None)
    require(found, "item_not_found", "找不到对应的建模指标。", status=404)
    return found


def _study_status(view, study):
    progress = view.get("progress") or {}
    registration = progress.get("registration") or {}
    if getattr(study, "in_flight", False):
        return "studying"
    if progress.get("can_submit"):
        return "ready_to_submit"
    if view.get("question") or progress.get("status") == "interview":
        return "needs_clarification"
    if registration.get("re_review_required"):
        return "needs_registration"
    if registration.get("lifecycle") == "pending_trial" or progress.get("status") == "trial":
        return "needs_trial"
    if progress.get("status") == "error":
        return "failed"
    if registration or view.get("proposal"):
        return "needs_registration"
    return "studying"


def _public_keys(batch, items, catalog):
    mapping = {}
    for item in items:
        key = item.metric_key
        mapping[key] = key if catalog.clean(key) == key else f"m_{digest([batch.id, item.id, key])[:10]}"
    return mapping


def _clear_launch_markers(item):
    diag = {k: v for k, v in (item.diagnostics or {}).items()
            if k not in ("launch_request_id", "launch_request_key", "launch_action_id", "launch_expires_ts")}
    if diag != item.diagnostics:
        item.diagnostics = diag


async def _reconcile_item_launch(s, actor, item, *, interrupted=False):
    """Reconcile an interrupted or in-flight launch against durable TallyLearningAction records."""
    if item.study_id:
        _clear_launch_markers(item)
        return
    req_key = (item.diagnostics or {}).get("launch_request_key")
    if not req_key and item.status != "launching":
        return
    action = None
    if req_key:
        action = await s.scalar(select(TallyLearningAction).where(
            TallyLearningAction.request_key == req_key, TallyLearningAction.actor_id == actor
        ).execution_options(populate_existing=True))
    now = utcnow()
    if action is None:
        expires_ts = (item.diagnostics or {}).get("launch_expires_ts")
        if (not interrupted and item.status == "launching"
                and isinstance(expires_ts, (int, float)) and expires_ts > now.timestamp()):
            # Live reservation lease during source preparation before TallyLearningAction commits.
            return
        _clear_launch_markers(item)
        if item.status == "launching":
            item.status = "failed" if req_key else "planned"
            item.last_error = "上次启动已中断，未创建学习任务，可直接编辑或重试。" if req_key else None
        return
    if action.status == "saved":
        exists = await s.scalar(select(TallyStudy.id).where(
            TallyStudy.id == action.study_id, TallyStudy.actor_id == actor))
        if exists:
            item.study_id = action.study_id
            item.status = "studying"
            item.last_error = None
            _clear_launch_markers(item)
            return
    if action.status == "active" and action.expires_at > now:
        item.status = "launching"
        item.last_error = None
        return
    if action.status in ("failed", "abandoned"):
        _clear_launch_markers(item)
        item.status = "failed"
        item.last_error = item.last_error or "上次启动失败或已放弃，可核对后编辑或重试。"
        return
    # Action outcome is unknown (or an expired active slot): block duplicate launches until resolved.
    item.diagnostics = {**(item.diagnostics or {}), "launch_request_key": req_key, "launch_action_id": action.id}
    item.status = "failed"
    item.last_error = "上次启动结果未明，请先在 AI 业务学习中核对操作记录后再继续。"


async def _reconcile_launching(s, actor, items):
    for item in items:
        await _reconcile_item_launch(s, actor, item)


async def _lineage(s, actor, objects):
    """A reviewer may publish on the author's behalf. Attribute the draft to its study, not its reviewer."""
    by_object = {obj: study for study, obj in objects.items() if obj}
    drafts, active, unavailable = {}, {}, {}
    if not objects:
        return drafts, active, unavailable
    data = TallyDraft.definition
    studies = list(objects)
    origins = (data["provenance"]["study"].as_string(), data["program"]["study"].as_string(),
               data["study_id"].as_string())
    object_id = data["object_id"].as_string()
    query = select(TallyDraft.id, *origins, object_id).where(
        TallyDraft.actor_id == actor, or_(*(origin.in_(studies) for origin in origins),
                                         object_id.in_(list(by_object)))
    ).order_by(TallyDraft.created_at.desc(), TallyDraft.id.desc())
    parents = {}
    for draft_id, provenance, program, study_id, obj in await s.execute(query):
        study = provenance or program or study_id or by_object.get(obj)
        if study in objects:
            parents[draft_id] = study
    rejected = set(await s.scalars(select(TallyEvent.subject_id).where(
        TallyEvent.kind == "reject", TallyEvent.subject_id.in_(list(parents))))) if parents else set()
    published_drafts = set(await s.scalars(select(TallyEvent.subject_id).where(
        TallyEvent.kind == "publish", TallyEvent.subject_id.in_(list(parents))))) if parents else set()
    all_releases = select(
        TallyRelease.id, TallyRelease.draft_id, TallyRelease.object_id, TallyHead.release_id, TallyHead.paused
    ).outerjoin(TallyHead, TallyHead.family == TallyRelease.family).where(or_(
        TallyRelease.draft_id.in_(list(parents)), TallyRelease.object_id.in_(list(by_object))
    )).order_by(TallyRelease.created_at.desc(), TallyRelease.id.desc())
    for rid, draft_id, obj, head_rid, head_paused in await s.execute(all_releases):
        if draft_id:
            published_drafts.add(draft_id)
        study = parents.get(draft_id) or by_object.get(obj)
        if study not in objects:
            continue
        if head_rid == rid and head_paused is False:
            active.setdefault(study, rid)
        else:
            unavailable.setdefault(study, rid)
    for draft_id, study in parents.items():
        if draft_id not in rejected and draft_id not in published_drafts:
            drafts.setdefault(study, draft_id)
    return drafts, active, unavailable


async def _sync_batch(s, p, batch, items, catalog):
    from . import trials

    await _reconcile_launching(s, batch.actor_id, items)
    public_keys = _public_keys(batch, items, catalog)
    pk = lambda key: public_keys.get(key, catalog.clean(key))
    views, objects = {}, {}
    for item in items:
        if not item.study_id:
            continue
        try:
            study = await learning.study(s, p, item.study_id)
            view = await trials.project_study(s, p, learning.view(study), study)
            objects[item.study_id] = study.state.get("object")
            views[item.id] = (view["revision"], catalog.clean(view.get("question")) or None)
            item.status = _study_status(view, study)
            item.last_error = "未取得完整提议，请在建模任务中复核。" if item.status == "failed" else None
        except (Refusal, KeyError, TypeError, ValueError, AttributeError):
            item.status, item.last_error = "failed", "当前无法核对原建模任务，请检查授权和来源。"
    drafts, active, unavailable = await _lineage(s, batch.actor_id, objects)
    cache = {}

    async def live(rid):
        if rid not in cache:
            cache[rid] = bool(await _available(s, p, rid, batch.zone))
        return cache[rid]

    published = {}
    paused_studies = set()
    for item in items:
        item.draft_id = drafts.get(item.study_id)
        rid = item.diagnostics.get("linked") or active.get(item.study_id)
        if rid and await live(rid):
            item.release_id, item.status, item.last_error = rid, "published", None
            item.draft_id = None
            published[item.metric_key] = rid
        else:
            item.release_id = None
            if item.draft_id:
                item.status = "draft_pending_review"
            elif item.study_id and (item.study_id in unavailable or active.get(item.study_id)):
                paused_studies.add(item.id)
                item.status = "planned"
                item.last_error = None
            elif item.status == "published":
                item.status = "planned"

    rows = []
    for item in items:
        resolved = {key: published[key] for key in item.depends_on if key in published}
        missing = [key for key in item.depends_on if key not in resolved]
        for rid in item.external_release_ids:
            if not await live(rid):
                missing.append(rid)
        diagnostics = dict(**catalog.diagnostics(item.selected_sources),
                           resolved_upstream={pk(k): v for k, v in resolved.items()},
                           missing_upstream=[pk(k) if k in public_keys else catalog.clean(k) for k in missing])
        reason = None
        if item.status == "skipped":
            reason = "已跳过此指标。"
        elif item.status == "launching":
            reason = "正在启动建模任务，请稍后刷新进度。"
        elif (item.diagnostics or {}).get("launch_action_id"):
            reason = "上次启动结果未明，请先在 AI 业务学习中核对操作记录。"
        elif item.id in paused_studies:
            reason = "已发布版本当前已暂停或不可用，请在「发布版本」恢复启用或重新修订。"
        elif item.diagnostics.get("linked") and not item.release_id:
            # A suspended pin must not turn a reused metric into a fresh launch.
            reason = "已关联版本不可用，请核对生效状态或重新关联。"
            if not item.study_id:
                item.status = "planned"
        elif item.status in _EDITABLE and not item.study_id:
            if item.kind == "leaf":
                if not item.selected_sources:
                    reason = "请先选择至少一张授权表。"
                else:
                    try:
                        catalog.check_selection(item.selected_sources)
                    except Refusal as exc:
                        reason = exc.message
            elif missing:
                reason = "上游指标尚未发布、已暂停或不在当前授权范围。"
            elif not resolved and not item.external_release_ids:
                reason = "请指定上游指标或已发布版本。"
            elif len(set(resolved.values()) | set(item.external_release_ids)) > 32:
                reason = "依赖的发布版本超过 32 个，请拆分组合指标。"
            if item.status != "failed":
                item.status = "planned" if reason else "ready"
        revision, question = views.get(item.id, (None, None))
        # A previously matched column may have been masked since the last retrieval.
        recommendations = []
        for rec in item.recommended_sources:
            table = catalog.tables.get((rec["source_id"], rec["table"]))
            if table:
                recommendations.append(dict(rec, label=table.overview["label"],
                                            source_name=catalog.sources[rec["source_id"]]["name"],
                                            matched_columns=[c for c in rec["matched_columns"] if c in table.columns],
                                            neighbors=sorted(table.neighbors),
                                            reasons=[catalog.clean(r) for r in rec["reasons"]]))
        editable = (item.status in _EDITABLE and not item.study_id and not item.release_id
                    and not (item.diagnostics or {}).get("launch_action_id"))
        row = {k: getattr(item, k) for k in (*_PLAN_FIELDS, "id", "status", "study_id", "draft_id",
                                            "release_id", "last_error")}
        row.update(metric_key=pk(item.metric_key), depends_on=[pk(k) for k in item.depends_on],
                   name=catalog.clean(item.name), materials=catalog.clean(item.materials),
                   unit=catalog.clean(item.unit), dimensions=list(map(catalog.clean, item.dimensions)),
                   recommended_sources=recommendations, diagnostics=diagnostics, blocked_reason=reason,
                   can_edit=editable,
                   can_launch=item.status in ("ready", "failed") and not item.study_id and not reason,
                   study_revision=revision, study_question=question)
        rows.append(row)
    return rows


def _inbox(rows):
    inbox = {key: [] for key in _INBOX}
    for row in rows:
        status = row["status"]
        bucket = "ready_to_launch_next_wave" if status == "ready" and row["can_launch"] else status
        if bucket not in inbox:
            continue
        summary, label = _INBOX[bucket]
        href = "/tally/models"
        if row["study_id"] and status != "draft_pending_review":
            href += "?" + urlencode({"study": row["study_id"]})
        entry = {key: row[key] for key in ("metric_key", "name", "kind", "layer", "status", "study_id",
                                           "draft_id", "release_id")}
        inbox[bucket].append(dict(entry, item_id=row["id"], summary=row["last_error"] or row["study_question"] or summary,
                                  action_label=label, action_href=href))
    return inbox


def _counts(rows):
    statuses = Counter(row["status"] for row in rows)
    return dict(total=len(rows), leaf=sum(row["kind"] == "leaf" for row in rows),
                composite=sum(row["kind"] == "composite" for row in rows),
                ready=statuses["ready"], studying=statuses["studying"] + statuses["launching"],
                needs_action=sum(statuses[k] for k in _ACTIONS),
                published=statuses["published"], failed=statuses["failed"])


def _base(batch):
    return dict(id=batch.id, name=batch.name, zone=batch.zone, source_ids=batch.source_ids,
                revision=batch.revision, status=batch.status,
                created_at=batch.created_at.isoformat(), updated_at=batch.updated_at.isoformat())


async def _detail(s, p, batch, items, catalog):
    with s.no_autoflush:
        rows = await _sync_batch(s, p, batch, items, catalog)
    summary = _counts(rows)
    summary.pop("ready")
    summary.update(ready_to_launch=sum(row["can_launch"] for row in rows), in_progress=summary.pop("studying"),
                   layers=1 + max(row["layer"] for row in rows),
                   distinct_databases=len({c["source_id"] for row in rows for c in row["selected_sources"]}))
    if all(row["status"] in ("published", "skipped") for row in rows):
        batch.status = "completed"
    elif summary["needs_action"] or summary["failed"]:
        batch.status = "awaiting_review"
    elif summary["in_progress"]:
        batch.status = "running"
    else:
        batch.status = "ready" if summary["ready_to_launch"] else "draft"
    batch.plan_digest = _plan_digest(batch, items, rows)
    await s.flush()
    public_keys = _public_keys(batch, items, catalog)
    pk = lambda key: public_keys.get(key, catalog.clean(key))
    dimensions = [dict(d, key=catalog.clean(d["key"]), label=catalog.clean(d["label"]),
                       metrics=[pk(k) for k in d["metrics"]])
                  for d in batch.conformed_dimensions]
    warnings = [dict(w, metric_key=pk(w["metric_key"]) if w.get("metric_key") else None,
                     message=catalog.clean(w["message"]))
                for w in batch.warnings]
    return dict(_base(batch), name=catalog.clean(batch.name), plan_digest=batch.plan_digest,
                conformed_dimensions=dimensions, warnings=warnings,
                summary=summary, items=rows, inbox=_inbox(rows))


async def create_batch(s, p, request):
    actor = await _actor(s, p)
    request = _parse(CreateBatchRequest, request)
    zone = learn_preflight.calendar(request.zone).zone
    catalog = await _catalog(s, request.source_ids)
    specs = await _decompose(s, p, request, catalog)
    if request.use_model:
        # A model turn can outlive the catalog snapshot used for the consented prompt.
        catalog = await _catalog(s, request.source_ids)
    batch = Batch(id=new_id(), actor_id=actor, name=catalog.clean(request.name), zone=zone, revision=1,
                  source_ids=_unique(request.source_ids), raw_spec=catalog.clean(request.raw_spec))
    items = []
    for position, (spec, key) in enumerate(zip(specs, _keys(specs))):
        require(catalog.clean(key) == key, "invalid_metric_key", "请使用公开的业务指标键。")
        diagnostics = dict(position=position, declared_kind=spec.kind, hints=list(map(catalog.clean, spec.table_hints)))
        items.append(Item(id=new_id(), batch_id=batch.id, actor_id=actor, metric_key=key,
                          name=catalog.clean(spec.name), kind=spec.kind or "leaf", unit=catalog.clean(spec.unit),
                          dimensions=_unique(map(catalog.clean, spec.dimensions)), materials=catalog.clean(spec.materials),
                          depends_on=spec.depends_on, external_release_ids=_unique(spec.external_release_ids),
                          status="planned", diagnostics=diagnostics))
    _resolve_dependencies(items, items)
    for item, spec in zip(items, specs):
        _recommend(item, catalog, request.top_k,
                   None if spec.selected_sources is None else [c.wire() for c in spec.selected_sources])
    _plan(batch, items, catalog)
    s.add_all([batch, *items])
    result = await _detail(s, p, batch, items, catalog)
    await s.commit()
    return result


async def list_batches(s, p):
    actor = await _actor(s, p)
    catalog = await _catalog(s, strict=False)
    batches = await s.scalars(select(Batch).where(Batch.actor_id == actor).order_by(Batch.updated_at.desc(), Batch.id)
                              .execution_options(populate_existing=True))
    groups = defaultdict(list)
    query = select(Item.batch_id, Item.kind, Item.layer, Item.status).where(Item.actor_id == actor)
    for row in (await s.execute(query)).mappings():
        groups[row["batch_id"]].append(row)
    result = []
    for batch in batches:
        rows = groups[batch.id]
        layers = 1 + max((r["layer"] for r in rows), default=-1)
        result.append(dict(_base(batch), name=catalog.clean(batch.name),
                           item_counts=_counts(rows), layers=layers, warning_count=len(batch.warnings)))
    return {"batches": result}


async def get_batch(s, p, batch_id):
    async with lock("tally-batch:" + batch_id):
        batch, items = await _load(s, p, batch_id)
        catalog = await _catalog(s, batch.source_ids, strict=False)
        result = await _detail(s, p, batch, items, catalog)
        await s.commit()
        return result


async def update_item(s, p, batch_id, item_id, request):
    async with lock("tally-batch:" + batch_id):
        batch, items = await _load(s, p, batch_id)
        await _reconcile_launching(s, batch.actor_id, items)
        item = _item(items, item_id)
        body = _parse(UpdateItemRequest, request)
        require(item.status in _EDITABLE and not item.study_id and not item.release_id
                and not (item.diagnostics or {}).get("launch_action_id"),
                "item_locked", "已启动、结果未明或已发布的指标不能编辑。", status=409)
        catalog = await _catalog(s, batch.source_ids, strict=False)
        reverse_keys = {v: k for k, v in _public_keys(batch, items, catalog).items()}
        try:
            fields = body.model_dump(exclude_none=True, exclude={"top_k", "re_retrieve"})
            previous_kind = item.kind
            if body.kind:
                item.diagnostics = dict(item.diagnostics, declared_kind=body.kind)
            if item.diagnostics.get("linked"):
                item.diagnostics = {k: v for k, v in item.diagnostics.items() if k != "linked"}
            item.depends_on = item.diagnostics.get("explicit", item.depends_on)
            for key, value in fields.items():
                if key in ("name", "unit", "materials"):
                    value = catalog.clean(value)
                elif key == "dimensions":
                    value = _unique(map(catalog.clean, value))
                elif key == "depends_on":
                    value = [reverse_keys.get(dep, dep) for dep in value]
                elif key == "external_release_ids":
                    value = _unique(value)
                setattr(item, key, value)
            _resolve_dependencies(items, [item])
            if body.re_retrieve or previous_kind != item.kind or item.kind == "composite":
                _recommend(item, catalog, body.top_k, fields.get("selected_sources"))
            else:
                catalog.check_selection(item.selected_sources)
            if body.status is None and item.status != "skipped":
                item.status = "planned"
            item.last_error = None
            batch.revision += 1
            _plan(batch, items, catalog)
            result = await _detail(s, p, batch, items, catalog)
        except Refusal:
            await s.rollback()
            raise
        await s.commit()
        return result


async def link_release(s, p, batch_id, item_id, release_id):
    async with lock("tally-batch:" + batch_id):
        batch, items = await _load(s, p, batch_id)
        await _reconcile_launching(s, batch.actor_id, items)
        item = _item(items, item_id)
        require(item.status != "launching" and not (item.diagnostics or {}).get("launch_action_id"),
                "item_locked", "此指标正在启动建模或结果未明。", status=409)
        request = _parse(LinkReleaseRequest, release_id if isinstance(release_id, dict) else {"release_id": release_id})
        await _release(s, p, request.release_id, batch.zone)
        catalog = await _catalog(s, batch.source_ids, strict=False)
        item.diagnostics = dict(item.diagnostics, linked=request.release_id)
        item.release_id, item.status, item.last_error = request.release_id, "published", None
        batch.revision += 1
        _plan(batch, items, catalog)
        result = await _detail(s, p, batch, items, catalog)
        await s.commit()
        return result


@asynccontextmanager
async def _learning_catalog(s, choices, clean):
    """Give learning.tables a narrower initial ORM view without changing a source or its identity.

    The host builds its inventory from the session's cached DataSource, then reopens the
    real row with populate_existing=True for scope and version checks. Only project that
    first read. Changing options would invalidate the host's authenticated source digest.
    """
    projected = []
    try:
        for sid in _unique(c.source_id for c in choices):
            db = await s.get(DataSource, sid, populate_existing=True)
            require(db and db.enabled and db.readonly and db.origin in ("manual", "upload"),
                    "unknown_source", "请选择已启用且授权的只读数据源。")
            schema = db.schema_cache or {}
            tables = {}
            hidden = _hidden(db)
            for choice in choices:
                if choice.source_id != sid:
                    continue
                table = (schema.get("tables") or {}).get(choice.table)
                require(table and not _private(choice.table), "unknown_table", "请重新选择授权表。")
                columns = [col for col in table.get("columns", []) if _visible(col, hidden)]
                require(columns, "unknown_table", "所选表缺少可用字段。")
                tables[choice.table] = dict(table, columns=columns)
            view = {"tables": tables}
            projected.append((db, "schema_cache", schema, view))
            set_committed_value(db, "schema_cache", view)
            name = clean(db.name)
            if name != db.name:
                projected.append((db, "name", db.name, name))
                set_committed_value(db, "name", name)
        yield
    finally:
        for db, attr, original, view in projected:
            if vars(db).get(attr) is view:
                set_committed_value(db, attr, original)


def _materials(batch, item, releases):
    aligned = [d["label"] for d in batch["conformed_dimensions"] if item["metric_key"] in d["metrics"]]
    parts = [f"指标「{item['name']}」", f"单位为{item['unit'] or '待确认'}。"]
    if aligned:
        parts.append(f"与同批指标对齐维度和粒度（{'、'.join(aligned)[:2000]}）。")
    else:
        parts.append("请核对与同批指标一致的业务日期和汇总粒度。")
    if releases:
        refs = item["diagnostics"]["resolved_upstream"]
        tags = {rid: f"M{i}" for i, rid in enumerate(releases, 1)}
        bindings = [f"{key}={tags[rid]}" for key, rid in refs.items()]
        bindings.extend(tag for rid, tag in tags.items() if rid not in refs.values())
        parts.append(f"按已发布指标组合计算（{'，'.join(bindings)}）。")
    parts.append("口径与公式\n" + item["materials"])
    return "\n".join(parts)[:24000]


def _launch_error(exc):
    # Agent/driver exceptions can include secrets, schema names or diagnostics. Never echo them.
    if isinstance(exc, TimeoutError) or isinstance(exc, Refusal) and exc.code == "model_timeout":
        return "模型响应超时，请核对建模任务后重试。"
    if isinstance(exc, Refusal):
        if exc.code in ("unknown_source", "unknown_table", "scope_changed"):
            return "来源或权限已变化，请重新核对所选表。"
        if exc.code in ("paused", "superseded", "unavailable", "metric_scope", "metric_unavailable"):
            return "上游指标不可用，请核对生效版本与业务时区。"
        if exc.code == "consent":
            return "模型授权已变化，请重新确认。"
    return "启动建模失败，请检查输入、权限和模型接入。"


def _launch_fingerprint(detail, row):
    releases = _unique([*row["diagnostics"]["resolved_upstream"].values(), *row["external_release_ids"]])
    return digest([
        detail["zone"],
        row["kind"],
        row["name"],
        row["unit"],
        row["materials"],
        row["selected_sources"],
        releases,
        _materials(detail, row, releases),
    ])


async def launch_wave(s, p, batch_id, request):
    # Pick the wave and snapshot approved item inputs under a short lock without pre-locking later items.
    async with lock("tally-batch:" + batch_id):
        batch, items = await _load(s, p, batch_id)
        body = _parse(LaunchRequest, request)
        await learning_turn.check_destination(s, body.consent)
        catalog = await _catalog(s, batch.source_ids, strict=False)
        detail = await _detail(s, p, batch, items, catalog)
        if body.expected_plan_digest is not None:
            require(body.expected_plan_digest == detail["plan_digest"], "plan_changed",
                    "批量计划或上游生效版本已变更，请刷新并重新确认授权后再启动。", status=409)
        ready = [row for row in detail["items"] if row["can_launch"]]
        if body.item_ids is not None:
            selected = set(body.item_ids)
            require(selected <= {i.id for i in items}, "item_not_found", "找不到对应的建模指标。", status=404)
            ready = [row for row in ready if row["id"] in selected]
        elif ready:
            layer = body.layer if body.layer is not None else min(row["layer"] for row in ready)
            ready = [row for row in ready if row["layer"] == layer]
        wave = ready[:body.max_items]
        approved_digests = {row["id"]: _launch_fingerprint(detail, row) for row in wave}
        actor = batch.actor_id
        await s.commit()

    results = []
    for row in wave:
        req_id = f"batch:{batch_id}:{row['id']}:{new_id()}"
        req_key = digest([actor, None, req_id])
        changed_error = None
        # Reserve ONLY this single item right before dispatching, verifying approved inputs did not drift.
        async with lock("tally-batch:" + batch_id):
            batch, items = await _load(s, p, batch_id)
            catalog = await _catalog(s, batch.source_ids, strict=False)
            live_detail = await _detail(s, p, batch, items, catalog)
            current = next((r for r in live_detail["items"] if r["id"] == row["id"]), None)
            if not current or not current["can_launch"]:
                await s.commit()
                continue
            if _launch_fingerprint(live_detail, current) != approved_digests[row["id"]]:
                changed_error = "启动期间该指标的选表、口径或依赖已变更，需要重新确认授权后再启动。"
                await s.commit()
            else:
                item = _item(items, row["id"])
                item.status, item.last_error = "launching", None
                item.diagnostics = {
                    **(item.diagnostics or {}),
                    "launch_request_id": req_id,
                    "launch_request_key": req_key,
                    "launch_expires_ts": utcnow().timestamp() + 300,
                }
                batch.status = "running"
                batch.revision += 1
                await s.commit()
                row = current
        if changed_error:
            results.append(dict(item_id=row["id"], metric_key=current["metric_key"],
                                outcome="failed", study_id=None, error=changed_error))
            continue

        study_id = error = None
        interrupted = False
        try:
            await _actor(s, p)
            sources, releases = [], []
            if row["kind"] == "leaf":
                sources = [learning.Source(**source) for source in row["selected_sources"]]
            else:
                releases = _unique([*row["diagnostics"]["resolved_upstream"].values(), *row["external_release_ids"]])
                for rid in releases:
                    await _release(s, p, rid, live_detail["zone"])
            start = learning.Begin(consent=body.consent, zone=live_detail["zone"], sources=sources,
                                    request_id=req_id,
                                    published_metrics=releases, materials=_materials(live_detail, row, releases),
                                    observed_only=body.observed_only, share_values=body.share_values,
                                    share_trial=body.share_trial)
            async with _learning_catalog(s, sources, catalog.clean):
                study_id = (await learning.begin(s, p, start))["id"]
            await s.flush()
        except Exception as exc:
            # begin() commits its own durable reservations and studies. A rollback can
            # only discard this item's pending work; earlier outcomes are already durable.
            await s.rollback()
            study_id = None
            error = _launch_error(exc)
        except BaseException:
            interrupted = True
            await s.rollback()
            try:
                async with lock("tally-batch:" + batch_id):
                    _, cur_items = await _load(s, p, batch_id)
                    cur_item = _item(cur_items, row["id"])
                    await _reconcile_item_launch(s, actor, cur_item, interrupted=True)
                    await s.commit()
            except BaseException:
                await s.rollback()
            raise

        if not interrupted:
            async with lock("tally-batch:" + batch_id):
                _, cur_items = await _load(s, p, batch_id)
                cur_item = _item(cur_items, row["id"])
                if study_id:
                    if cur_item.study_id is None or cur_item.study_id == study_id:
                        cur_item.study_id = study_id
                        cur_item.status = "studying"
                        cur_item.last_error = None
                        _clear_launch_markers(cur_item)
                    else:
                        study_id = cur_item.study_id
                    await s.commit()
                else:
                    await _reconcile_item_launch(s, actor, cur_item, interrupted=True)
                    if cur_item.study_id:
                        study_id, error = cur_item.study_id, None
                    elif not (cur_item.diagnostics or {}).get("launch_action_id"):
                        cur_item.status, cur_item.last_error = "failed", error
                    else:
                        error = cur_item.last_error
                    await s.commit()
            results.append(dict(item_id=row["id"], metric_key=row["metric_key"],
                                outcome="failed" if error else "launched", study_id=study_id, error=error))
    return dict(batch=await get_batch(s, p, batch_id), results=results)
