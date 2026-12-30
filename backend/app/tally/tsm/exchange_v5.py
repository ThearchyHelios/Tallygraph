"""Loss-disclosed, offline exchange of a bounded metric DAG and its effective inputs.

The external document carries the actual aggregation, ordered edges and filters.
The optional TSM companion is accepted only on exact re-projection. It preserves
the original declaration (including scope boundaries, units and proof duties).
Neither a manifest nor an exchange digest grants publication or source access.
"""
from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Callable
from typing import Any

from ..contracts import Json, Refusal, digest
from ..v2_contracts.phase5_platform import (
    ExchangeFormat,
    LossDisclosure,
    SemanticExchangeAdapter,
    SemanticExchangeEnvelope,
    compute_exchange_digest,
    seal_exchange_envelope,
)
from ..v2_contracts.tsm_ir import AnalysisPolicyV2, DefinitionGraph, NumericPolicy, PredicateExpr
from .binding import Calendar

_ALL_OPS = tuple(AnalysisPolicyV2().allowed)
# These labels narrow the operations named in a disclosure. Every changed
# field is blocking, including newly introduced fields with no label here.
_POLICY_OPERATIONS = {
    "policy.entry": ("C06", "C08"),
    "policy.ratio": ("C06", "C08"),
    "policy.compare": ("C04", "C05", "C06", "C07", "C08", "C10"),
    "policy.unequal_months": ("C04", "C05", "C06", "C07", "C08", "C10"),
    "policy.direction": ("C04",),
    "policy.max_groups": ("C02", "C03", "C05", "C06", "C07", "C08"),
}
_MAX_JSON_DEPTH = 16  # Frozen SemanticExchangeEnvelope.payload, root at zero.
_AGGS = {"sum", "count", "min", "max", "distinct", "avg"}
_MF_AGG = {"distinct": "count_distinct", "avg": "average"}
_MF_TYPES = {"string": "text", "decimal": "number", "integer": "number", "boolean": "boolean", "date": "date"}
_OPS = {"add": "+", "subtract": "-", "multiply": "*", "divide": "/"}
_JOIN = {"1:1": "ONE_TO_ONE", "N:1": "MANY_TO_ONE"}
_IDENT = r"[A-Za-z_][A-Za-z0-9_]*"
_BINARY = re.compile(rf"({_IDENT})\s*([+*/-])\s*({_IDENT})")
_AGG_EXPR = re.compile(rf"(SUM|MIN|MAX|COUNT|AVG)\(\s*(DISTINCT\s+)?({_IDENT}|\*|1)\s*\)", re.I)
_TYPE = re.compile(
    r"(?:(?:VAR)?CHAR(?:\(\d+\))?|TEXT|STRING|UUID|DATE|TIMESTAMP(?: WITH TIME ZONE)?|DATETIME|"
    r"BOOL(?:EAN)?|(?:BIG|SMALL|TINY)?INT(?:EGER)?|(?:DECIMAL|NUMERIC)(?:\(\d+(?:,\s*\d+)?\))?|"
    r"REAL|DOUBLE(?: PRECISION)?|FLOAT(?:4|8)?)", re.I,
)


def _loss(path: str, feature: str, reason: str, *operations: str, scoped: bool = False) -> LossDisclosure:
    return LossDisclosure(
        element_path=path[:256], feature=feature, severity="scoped" if scoped else "blocking",
        reason=reason, affected_operations=list(operations or ("C01",)),
    )


class _Blocked(Exception):
    """A loss that prevents constructing even a partial executable metric."""

    def __init__(self, path: str, feature: str, reason: str, *operations: str):
        self.loss = _loss(path, feature, reason, *operations)


def _check_json(value: Any, depth: int = 0) -> int:
    """Return maximum depth using the frozen envelope's root-zero convention."""
    # Check before model_dump(mode="json") or hashing can coerce keys or non-finite values.
    if depth <= _MAX_JSON_DEPTH:
        if isinstance(value, (dict, list)):
            if isinstance(value, dict) and not all(isinstance(k, str) for k in value):
                raise Refusal("invalid_exchange_json", "交换对象的键必须为字符串。")
            children = value.values() if isinstance(value, dict) else value
            return max((_check_json(child, depth + 1) for child in children), default=depth)
        if value is None or isinstance(value, (str, bool, int)) or isinstance(value, float) and math.isfinite(value):
            return depth
    raise Refusal("invalid_exchange_json", "交换内容必须是有界、有限的 JSON。")


def _source_trace(payload: Json, depth: int, source_digest: str) -> Json:
    if depth < _MAX_JSON_DEPTH:
        return {"source_payload": payload}
    # The import adds a wrapper level. Retain the exact canonical bytes used
    # by digest() when a nested source object would exceed the wire limit.
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return {"source_payload_json": encoded, "source_payload_digest": source_digest}


def _draft_wire(graph: DefinitionGraph) -> Json:
    draft = graph.wire()
    try:
        _check_json(draft, depth=1)
    except Refusal:
        # A short expression in a standalone manifest can expand into an
        # over-depth predicate tree. Retain the source, never trim its filters.
        raise _Blocked("tsm_draft", "draft_depth", "候选定义超过信封嵌套上限，仅保留原文。") from None
    return draft


def _check_keys(value: Any) -> None:
    # DefinitionGraph's Contract strips even JSON map keys. Codebook keys are
    # explicitly literal and are the exception (including significant spaces).
    if isinstance(value, dict):
        for key, child in value.items():
            if key != key.strip():
                raise Refusal("invalid_exchange_key", "定义中含有会被规范化的键。")
            if key != "codebook":
                _check_keys(child)
    elif isinstance(value, list):
        for item in value:
            _check_keys(item)


def _unsafe(value: Any, path: str = "$", *, metadata: bool = False) -> None:
    if isinstance(value, str) and any(marker in value for marker in ("{{", "{%", "{#")):
        raise _Blocked(path, "opaque_expression", "不交换含模板宏的声明。")
    if isinstance(value, list):
        for index, child in enumerate(value):
            _unsafe(child, f"{path}[{index}]", metadata=metadata)
    elif isinstance(value, dict):
        for key in sorted(value):
            name = key.strip().casefold().replace("_", "")
            if name == "refsql":
                raise _Blocked(path, "wren_ref_sql", "自由 refSql 不能作为受管模型执行。")
            if (name in {"sql", "sqltemplate", "sqlexpression", "filtersql", "rawsql", "macros", "statement"}
                    or metadata and name in {"expr", "expression", "wheresqltemplate", "macro"}):
                raise _Blocked(path, "opaque_expression", "自由 SQL 或宏缺少可验证的语义映射。")
            if name == "jointype" and value[key] in ("MANY_TO_MANY", "ONE_TO_MANY", "N:M", "1:N"):
                raise _Blocked(path, "join_fanout", "展开关系缺少逐项守恒证明。", "C01", "C05", "C06")
            _unsafe(value[key], f"{path}.{key}", metadata=metadata or name in {"meta", "metadata", "provenance"})


def _obj(value: Any, path: str, fields: str | None = None) -> Json:
    if not isinstance(value, dict):
        raise _Blocked(path, "invalid_shape", "此项必须是有明确字段的对象。")
    if fields is not None and set(value).difference(fields.split()):
        raise _Blocked(path, "unmapped_field", "存在未映射字段，无法证明计算或筛选保持不变。")
    return value


def _rows(value: Any, path: str, fields: str, limit: int = 128) -> list[Json]:
    if not isinstance(value, list) or len(value) > limit:
        raise _Blocked(path, "invalid_shape", "需要有界的声明列表。")
    return [_obj(v, f"{path}[{i}]", fields) for i, v in enumerate(value)]


def _id(value: Any, path: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(_IDENT, value):
        raise _Blocked(path, "opaque_expression", "只支持单一、无歧义的列名或标识符。")
    return value


def _table(value: Any, path: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(rf"{_IDENT}(?:\.{_IDENT}){{0,2}}", value):
        raise _Blocked(path, "table_reference", "需要受管的表或视图引用。")
    return value


def _unique(mapping: dict, key: str, path: str) -> None:
    if key.casefold() in (k.casefold() for k in mapping):
        raise _Blocked(path, "ambiguous_name", "名称重复或仅大小写不同，无法唯一解析。")


def _agg(value: Any, path: str) -> str:
    if isinstance(value, str):
        name = value.lower()
        name = {"average": "avg", "count_distinct": "distinct"}.get(name, name)
        if name in _AGGS:
            return name
    raise _Blocked(path, "unsupported_aggregation", "缺少聚合或不支持该聚合，禁止替换或近似。", "C01", "C03")


def _predicate(value: Any) -> PredicateExpr | None:
    """Accept typed predicates or the finite comparison grammar emitted below."""
    if value is None:
        return None
    if isinstance(value, str):
        return _parse_filter(value)
    if isinstance(value, list):
        if not value or len(value) > 64 or None in value:
            raise _Blocked("filter", "invalid_filter", "筛选列表不能为空或包含空项。")
        return _and(*(_predicate(item) for item in value))
    row = _obj(value, "filter")
    if set(row) == {"where_filters"} and isinstance(row["where_filters"], list):
        return _predicate(row["where_filters"])
    if set(row) == {"where_sql_template"} and isinstance(row["where_sql_template"], str):
        return _parse_filter(row["where_sql_template"])
    if row.get("op") in ("leaf", "all", "any", "not"):
        expr = PredicateExpr.model_validate(row)
        for leaf in expr.leaves():
            _id(leaf.term_id, "filter")
        return expr
    data = dict(row)
    for alias in ("field", "dimension", "column"):
        if alias in data and "term_id" not in data:
            data["term_id"] = data.pop(alias)
    if "value" in data and "values" not in data:
        data["values"] = [data.pop("value")]
    _id(data.get("term_id"), "filter")
    return PredicateExpr(op="leaf", leaf=data)


def _and(*filters: PredicateExpr | None) -> PredicateExpr | None:
    terms = [f for f in filters if f is not None]
    if len(terms) < 2:
        return terms[0] if terms else None
    return PredicateExpr(op="all", children=terms)


_CMP = {"eq": "=", "ne": "<>", "gt": ">", "ge": ">=", "lt": "<", "le": "<=",
        "in": "IN", "not_in": "NOT IN", "is_null": "IS NULL", "present": "IS NOT NULL"}


def _literal(value: str | int | bool) -> str:
    if isinstance(value, str):
        if any(s in value for s in ("{{", "{%", "{#", "\\", "\x00")):
            raise _Blocked("filter", "opaque_expression", "筛选值包含模板或方言相关转义。")
        return "'" + value.replace("'", "''") + "'"
    return str(value).upper()


def _render_filter(expr: PredicateExpr) -> str:
    if expr.leaf:
        atom = expr.leaf
        lhs = _id(atom.term_id, "filter")
        values = [_literal(v) for v in atom.values]
        rhs = f"({', '.join(values)})" if atom.op in ("in", "not_in") else "".join(values)
        return f"{lhs} {_CMP[atom.op]} {rhs}".rstrip()
    if expr.op == "not":
        return f"NOT ({_render_filter(expr.children[0])})"
    sep = " AND " if expr.op == "all" else " OR "
    return "(" + sep.join(_render_filter(child) for child in expr.children) + ")"


# No parser fallback. Only names, quoted literals, integers and comparison
# tokens can reach a predicate. Reject comments, templates, calls and trailing SQL.
_TOKEN = re.compile(rf"\s*('(?:[^']|'')*'|{_IDENT}|-?\d+|<>|!=|>=|<=|[(),=<>])")


def _parse_filter(text: str) -> PredicateExpr:
    def reject() -> None:
        raise _Blocked("filter", "opaque_filter", "筛选不属于可证明的比较语法，不能忽略。")

    if len(text) > 16384 or any(k in text for k in ("{{", "{%", "{#", "\\", "\x00")):
        reject()
    tokens = []
    cursor = 0
    text = text.strip()
    while cursor < len(text):
        token = _TOKEN.match(text, cursor)
        if token is None or len(tokens) >= 2048:
            reject()
        tokens.append(token[1])
        cursor = token.end()
    tokens.reverse()

    def take(word: str) -> bool:
        if tokens and tokens[-1].upper() == word:
            tokens.pop()
            return True
        return False

    def literal() -> str | int | bool:
        if take("TRUE"):
            return True
        if take("FALSE"):
            return False
        if not tokens:
            reject()
        value = tokens.pop()
        if value.startswith("'"):
            return value[1:-1].replace("''", "'")
        if not re.fullmatch("-?[0-9]+", value):
            reject()
        return int(value)

    def atom(depth: int) -> PredicateExpr:
        if depth > 12 or not tokens:
            reject()
        if take("NOT"):
            return PredicateExpr(op="not", children=[atom(depth + 1)])
        if take("("):
            tree = group(depth + 1)
            if not take(")"):
                reject()
            return tree
        key = _id(tokens.pop(), "filter")
        values = []
        if take("IS"):
            op = "present" if take("NOT") else "is_null"
            if not take("NULL"):
                reject()
        elif tokens and tokens[-1].upper() in ("NOT", "IN"):
            op = "not_in" if take("NOT") else "in"
            if not take("IN") or not take("("):
                reject()
            values.append(literal())
            while take(","):
                values.append(literal())
            if not take(")"):
                reject()
        else:
            op = "ne" if take("!=") else next((k for k, v in _CMP.items() if take(v)), None)
            if op is None:
                reject()
            values.append(literal())
        return PredicateExpr(op="leaf", leaf={"term_id": key, "op": op, "values": values})

    def group(depth: int) -> PredicateExpr:
        branches = []
        while True:
            parts = [atom(depth)]
            while take("AND"):
                parts.append(atom(depth))
            branches.append(_and(*parts))
            if not take("OR"):
                break
        return branches[0] if len(branches) == 1 else PredicateExpr(op="any", children=branches)

    result = group(1)
    if tokens:
        reject()
    return result


def _filter(graph: DefinitionGraph, oid: str) -> PredicateExpr | None:
    op = graph.operands[oid]
    return _and(graph.evaluation_scope.population, graph.facts[op.fact_id].population, op.where)


def _standalone_policy(graph: DefinitionGraph) -> AnalysisPolicyV2:
    """The only native policy evidence is an ordered, additive ratio at the root."""
    root = graph.formulas.get(graph.output)
    if root and root.op == "divide":
        n, d = root.inputs
        if n != d and graph.is_linear_additive(n) and graph.is_linear_additive(d):
            return AnalysisPolicyV2(ratio=(n, d))
    return AnalysisPolicyV2()


def _policy_losses(graph: DefinitionGraph, policy: AnalysisPolicyV2, numeric: NumericPolicy) -> list[LossDisclosure]:
    """Diff complete wire declarations, including absent fields and list order."""
    losses = []
    for prefix, source, restored in (
        ("policy", graph.policy.wire(), policy.wire()),
        ("numeric", graph.numeric.wire(), numeric.wire()),
    ):
        for field in sorted(source.keys() | restored.keys()):
            if field in source and field in restored and source[field] == restored[field]:
                continue
            path = f"{prefix}.{field}"
            operations = _POLICY_OPERATIONS.get(path, _ALL_OPS)
            if path == "policy.allowed":
                # A subset changes authorization. Reordering and duplicate
                # entries also fail exact wire equality, even with the same set.
                before, after = source.get(field, []), restored.get(field, [])
                changed = set(before) ^ set(after)
                operations = tuple(op for op in _ALL_OPS if op in changed) or tuple(
                    op for op in _ALL_OPS if op in before
                    and (before.count(op) != after.count(op) or before.index(op) != after.index(op))
                )
            losses.append(_loss(path, f"nonportable_policy_{field}",
                                "独立核心无法原样恢复该策略字段，禁止静默改用导入默认值。", *operations))
    return losses


def _losses(graph: DefinitionGraph, *, wren: bool) -> list[LossDisclosure]:
    # Check before projecting, including staged inputs that cannot be read
    # independently of TSE and graphs with other blocking losses.
    losses = _policy_losses(graph, _standalone_policy(graph), NumericPolicy())

    def scoped(path, feature, reason, *ops):
        losses.append(_loss(path, feature, reason, *ops, scoped=True))

    for collection, bindings in (("facts", graph.binding.facts), ("relations", graph.binding.relations)):
        for key, binding in sorted(bindings.items()):
            if binding.snapshot_id is not None:
                scoped(f"binding.{collection}.{key}.snapshot_id", "snapshot_pin_externalized",
                       "独立核心不绑定快照，须由 TSE 固定并核验来源版本。", "C01", "C04", "C10")
    for oid, operand in sorted(graph.operands.items()):
        if operand.missing != "skip":
            losses.append(_loss(f"operands.{oid}.missing", "missing_value_policy",
                                "独立聚合只跳过空值，无法保留遇空拒绝或聚合前补零。", "C01", "C03"))
    if graph.scalar_only or graph.binding.workflow:
        losses.append(_loss("binding.workflow", "workflow", "工作流输出没有可移植的事实聚合。"))
    if graph.rule_layers:
        losses.append(_loss("rule_layers", "rule_layers", "时段规则和覆盖优先级不能展开成静态筛选。", "C01", "C10"))
    if graph.binding.calendar != Calendar():
        scoped("binding.calendar", "business_calendar", "业务日、切日与闭账由 TSE 解析。", "C04", "C10")
    if graph.assurance.effective_rosters():
        path = "assurance.roster" if graph.assurance.roster else "assurance.rosters"
        scoped(path, "roster", "独立清单与完整性证明保留在 TSE。", "C01", "C05", "C06")
    if graph.assurance.batch_controls:
        scoped("assurance.batch_controls", "batch_control", "水位和按日控制总数由 TSE 核对。", "C01", "C04")
    if set(graph.binding.facts) != set(graph.facts) or set(graph.facts) != {v.fact_id for v in graph.operands.values()}:
        losses.append(_loss("facts", "unused_fact", "计算图与物理事实未逐一对应。"))
    grains = set()
    for fid, fact in sorted(graph.facts.items()):
        fb = graph.binding.facts[fid]
        path = f"binding.facts.{fid}"
        keys = [fb.term_columns[t].casefold() for t in [fact.day_term, *fact.grain_terms]]
        if fb.term_columns[fact.day_term] != fb.day_column or len(set(keys)) != len(keys):
            losses.append(_loss(path, "invalid_grain", "业务日与粒度键须直接且独立绑定。"))
        grains.add((fact.day_term, tuple(fact.grain_terms), fb.day_kind, fact.moved_day_policy))
        if fact.revision_mode == "rows":
            losses.append(_loss(path, "non_unique_grain", "来源行不保证粒度唯一，不能声明主键。"))
        if fb.known_at_column:
            scoped(path + ".known_at_column", "bitemporal_cutoff", "知识时点截止由 TSE 在修订前执行。", "C10")
        if fact.revision_mode in ("latest", "increments") or fb.revision_column:
            scoped(path + ".revision_column", "revision_chain", "TSE 必须先验证并还原有效修订。", "C10")
        if fb.cancelled_column:
            scoped(path + ".cancelled_column", "cancellation", "TSE 在修订闭合后排除撤销项。", "C10")
        if fb.day_kind != "business_date":
            scoped(path + ".day_kind", "business_day", "TSE 先按时区和切日生成业务日期。", "C04")
        if fact.missing_group != "unknown":
            scoped(f"facts.{fid}.missing_group", "structural_zero", "缺组补零须由 TSE 核实。", "C02", "C05", "C06")
    if len(grains) > 1:
        losses.append(_loss("facts", "unaligned_grain", "事实粒度不一致，缺少无扇出的对齐证明。", "C01", "C06"))
    for eid, edge in sorted(graph.binding.relations.items()):
        path = f"binding.relations.{eid}"
        if edge.cardinality not in _JOIN:
            losses.append(_loss(path, "join_fanout", "展开关系缺少逐项守恒证明。", "C01", "C05", "C06"))
        elif not wren:
            losses.append(_loss(path, "role_path", "此投影不推断跨模型角色路径。", "C01", "C02"))
        elif edge.temporal_mode != "static" or edge.unmatched_policy != "allow_null":
            losses.append(_loss(path, "temporal_join", "不能将时态关联或未匹配策略改为静态等值连接。"))
        elif edge.to_source_id != graph.binding.facts[edge.from_fact].source_id:
            losses.append(_loss(path, "cross_source_join", "MDL 关系只支持同一受管来源。"))
    for oid, operand in sorted(graph.operands.items()):
        path = f"operands.{oid}"
        if operand.op not in _AGGS:
            losses.append(_loss(path + ".op", "unsupported_aggregation", "对象末态依赖有序状态，禁止替换聚合。", "C01", "C03"))
        if operand.measure_term and operand.measure_term not in graph.binding.facts[operand.fact_id].term_columns:
            losses.append(_loss(path, "related_measure", "关系量不能直接当作本地列。"))
        elif (operand.measure_term and graph.glossary.terms[operand.measure_term].value_kind != "number"
              and operand.op not in ("count", "distinct")):
            losses.append(_loss(path, "measure_type", "此聚合要求数值列。"))
        if operand.domain != "signed" or operand.merge_axes != "all":
            scoped(path, "operand_constraints", "适用域和可合并轴由 TSE 检查。", "C01", "C03")

    # Compare all branches in topological order. Never distribute a numerator
    # predicate to a denominator, even if they name the very same measure.
    scopes = {}
    for key in graph.topological_order() if not graph.scalar_only else ():
        if key in graph.operands:
            expr = _filter(graph, key)
            binding = graph.binding.facts[graph.operands[key].fact_id]
            if expr and not expr.referenced_terms() <= binding.term_columns.keys():
                losses.append(_loss(f"operands.{key}.where", "related_filter", "关联字段筛选需要角色路径证明。"))
            scopes[key] = {digest(expr.wire() if expr else None)}
        else:
            node = graph.formulas[key]
            path = f"formulas.{key}"
            scopes[key] = set().union(*(scopes[c] for c in node.inputs))
            if node.op == "metric_ref":
                losses.append(_loss(path, "metric_ref", "未提供固定修订的完整依赖闭包。", "C01", "C07"))
            elif node.op not in _OPS or len(node.inputs) != 2:
                losses.append(_loss(path, "unsupported_formula", "只支持有序二元算术，禁止伪造基础量。"))
            if node.op == "divide" and node.denominator != "positive":
                scoped(path + ".denominator", "denominator_domain", "分母定义域由 TSE 逐次验证。", "C01", "C06")
            if len(scopes[key]) > 1:
                scoped(path, "branch_filters", "分支筛选各自生效，TSE 分别核验每项的计入范围。",
                       "C06" if node.op == "divide" else "C07")
    return losses


def _source(graph: DefinitionGraph, fid: str) -> str:
    """Revision feeds must never appear as directly aggregatable source tables."""
    fb = graph.binding.facts[fid]
    table = _table(fb.table, "binding.facts.table")
    if fb.known_at_column or fb.cancelled_column or fb.revision_column or fb.day_kind != "business_date":
        # Logical input slot. A host must bind it to the TSE-effective rows.
        return "tse_effective_" + digest([graph.wire(), fid])[:24]
    return table


def _ref(table: str) -> Json:
    return dict(zip(("table", "schema", "catalog"), reversed(table.split("."))))


def _node_relation(table: str) -> Json:
    ref = _ref(table)
    return {"alias": ref["table"], "schema_name": ref.get("schema", ""),
            "database": ref.get("catalog"), "relation_name": table}


def _check_core(source: DefinitionGraph, core: DefinitionGraph) -> None:
    """Check ordered nodes and input scopes independently of all TSM metadata."""
    _draft_wire(core)  # A standalone re-import must fit in a draft envelope.
    if (source.output != core.output or source.operands.keys() != core.operands.keys()
            or source.formulas.keys() != core.formulas.keys()):
        raise _Blocked("metrics", "core_mismatch", "外部核心无法独立还原原计算图。")
    for fid, fact in source.facts.items():
        other = core.facts[fid]
        if (fact.day_term, fact.grain_terms) != (other.day_term, other.grain_terms):
            raise _Blocked(f"facts.{fid}", "core_mismatch", "外部核心更改了日期轴或有序粒度。")
    for key, node in source.formulas.items():
        other = core.formulas[key]
        if (node.op, node.inputs) != (other.op, other.inputs):
            raise _Blocked(f"formulas.{key}", "core_mismatch", "外部核心更改了算术或输入顺序。")
    for key, op in source.operands.items():
        other = core.operands[key]
        gate = _filter(source, key)
        if ((op.op, op.fact_id, op.measure_term) != (other.op, other.fact_id, other.measure_term)
                or op.missing != other.missing
                or digest(gate.wire() if gate else None) != digest(other.where.wire() if other.where else None)):
            raise _Blocked(f"operands.{key}", "core_mismatch", "外部核心更改了聚合、来源、空值策略或筛选。")
    recovered = core.inferred_units()
    for key, unit in source.inferred_units().items():
        if recovered[key] != (unit or (source.unit if key == source.output else "")):
            raise _Blocked(f"metrics.{key}", "core_mismatch", "外部核心更改了单位。")


def _metrics(graph: DefinitionGraph, *, wren: bool) -> list[Json]:
    metrics = []
    units = graph.inferred_units()

    def local_filter(key: str) -> Json:
        if key not in graph.operands or not (expr := _filter(graph, key)):
            return {}
        if wren:
            return {"filter": expr.wire()}
        return {"filter": {"where_filters": [{"where_sql_template": _render_filter(expr)}]}}

    for key in graph.topological_order():
        _id(key, "metrics.name")
        item = graph.operands.get(key) or graph.formulas[key]
        unit = units[key] or (graph.unit if key == graph.output else "")
        metric = {"name": key, "label": item.label}
        if wren:
            metric["unit"] = unit
        else:
            metric["config"] = {"meta": {"unit": unit}}
        if key in graph.operands:
            operand = graph.operands[key]
            metric.update(type="simple", **local_filter(key))
            if wren:
                column = _id(operand.measure_term, "column") if operand.measure_term else "*"
                expression = (f"COUNT(DISTINCT {column})" if operand.op == "distinct"
                              else f"{operand.op.upper()}({column})")
                metric.update(baseObject=operand.fact_id, expression=expression)
            else:
                metric["type_params"] = {"measure": {"name": key}}
        else:
            node = graph.formulas[key]
            left, right = node.inputs
            params = {}
            if node.op == "divide":
                metric["type"] = "ratio"
                for branch, child in (("numerator", left), ("denominator", right)):
                    # Each input is fully evaluable both by name and in its
                    # ratio. Repeating the identical gate is idempotent.
                    params[branch] = {"name": child, **local_filter(child)}
            else:
                metric["type"] = "derived"
                params = {"expr": f"{left} {_OPS[node.op]} {right}", "metrics": [{"name": k} for k in node.inputs]}
            if wren:
                metric.update(params)
            else:
                metric["type_params"] = params
        metrics.append(metric)
    return metrics


def _metricflow(graph: DefinitionGraph, version: str) -> Json:
    models = []
    for fid, fact in sorted(graph.facts.items()):
        fb = graph.binding.facts[fid]
        dimensions, entities, measures = [], [], []
        _id(fid, "semantic_models.name")
        ordered = [*fact.grain_terms, *sorted(fb.term_columns.keys() - set(fact.grain_terms))]
        for key in ordered:
            column = fb.term_columns[key]
            entry = {"name": _id(key, "dimensions.name"), "expr": _id(column, "dimensions.expr")}
            if key in fact.grain_terms:
                primary = len(fact.grain_terms) == 1 and fact.moved_day_policy == "reject_moved_day"
                entities.append({**entry, "type": "primary" if primary else "natural"})
            elif key == fact.day_term:
                dimensions.append({**entry, "type": "time", "type_params": {"time_granularity": "day"}})
            else:
                term = graph.glossary.terms.get(key)
                kind = term.value_kind if term else "text"
                datatype = {"number": "decimal", "date": "date", "boolean": "boolean"}.get(kind, "string")
                dimensions.append({**entry, "type": "categorical", "datatype": datatype})
        for oid, op in sorted(graph.operands.items()):
            if op.fact_id == fid:
                measures.append({"name": oid, "agg": _MF_AGG.get(op.op, op.op),
                                 "expr": fb.term_columns[op.measure_term] if op.measure_term else "1",
                                 "agg_time_dimension": fact.day_term})
        model = {"name": fid, "label": fact.label, "node_relation": _node_relation(_source(graph, fid)),
                 "defaults": {"agg_time_dimension": fact.day_term}, "entities": entities,
                 "dimensions": dimensions, "measures": measures, "config": {"meta": {"source_id": fb.source_id}}}
        if not any(e["type"] == "primary" for e in entities):
            # A virtual primary entity names the row grain. No individual
            # natural-key column is asserted unique across business days.
            model["primary_entity"] = fid
        models.append(model)
    if "project_configuration" in graph.provenance and "time_spine" in graph.provenance:
        raise _Blocked("project_configuration", "time_spine", "不能同时指定两套日期轴。")
    if "project_configuration" in graph.provenance:
        project = graph.provenance["project_configuration"]
    elif "time_spine" in graph.provenance:
        project = {"time_spine_table_configurations": [graph.provenance["time_spine"]]}
    else:
        # Direct aggregation uses only observed business dates. This axis
        # names a real binding, never a fictitious dense calendar table.
        project = {"time_spine": {"semantic_model": models[0]["name"],
                                  "column_name": models[0]["defaults"]["agg_time_dimension"], "grain": "day"}}
    _check_spine(project, models)
    return {"format_version": version, "semantic_models": models, "metrics": _metrics(graph, wren=False),
            "project_configuration": project}


def _column(graph, key, column, types):
    term = graph.glossary.terms.get(key)
    kind = term.value_kind if term else "identity"
    typ = types.get(column, {"date": "DATE", "number": "DECIMAL", "boolean": "BOOLEAN"}.get(kind, "VARCHAR"))
    if not _TYPE.fullmatch(typ):
        raise _Blocked("columns.type", "column_type", "物理类型无法安全投影。")
    return {"name": _id(key, "columns.name"), "type": typ, "expression": _id(column, "columns.expression")}


def _wren(graph: DefinitionGraph, version: str, *, models_only: bool = False) -> Json:
    models, relationships = {}, []
    for fid, fact in sorted(graph.facts.items()):
        _id(fid, "models.name")
        _unique(models, fid, "models")
        fb = graph.binding.facts[fid]
        columns = [_column(graph, k, c, fb.physical_types) for k, c in sorted(fb.term_columns.items())]
        model = {"name": fid, "columns": columns, "tableReference": _ref(_source(graph, fid)),
                 "timeDimension": fact.day_term, "sourceId": fb.source_id}
        if fact.revision_mode in ("unique", "effective_view"):
            keys = list(fact.grain_terms)
            if fact.moved_day_policy == "day_scoped":
                keys.insert(0, fact.day_term)
            model["primaryKey"] = keys[0] if len(keys) == 1 else keys
        models[fid] = model
    for eid, edge in sorted(graph.binding.relations.items()):
        target = _id(edge.role, "relationships.role")
        _unique(models, target, "relationships.role")
        source = models[edge.from_fact]
        columns = [_column(graph, k, c, edge.physical_types) for k, c in sorted(edge.exposed_terms.items())]
        conditions, keys = [], []
        for left, right in edge.join_keys:
            a = next((c for c in source["columns"] if c["expression"] == left), None)
            if not a:
                a = _column(graph, left, left, graph.binding.facts[edge.from_fact].physical_types)
                source["columns"].append(a)
            b = next((c for c in columns if c["expression"] == right), None)
            if not b:
                b = _column(graph, right, right, {right: edge.physical_types.get(right, a["type"])})
                columns.append(b)
            keys.append(b["name"])
            conditions.append(f"{edge.from_fact}.{a['name']} = {target}.{b['name']}")
        models[target] = {"name": target, "columns": columns, "tableReference": _ref(_table(edge.to_table, "to_table")),
                          "primaryKey": keys[0] if len(keys) == 1 else keys, "sourceId": edge.to_source_id}
        relationships.append({"name": _id(eid, "relationships.name"), "models": [edge.from_fact, target],
                              "joinType": _JOIN[edge.cardinality], "condition": " AND ".join(conditions)})
    return {"format_version": version, "layoutVersion": 3, "catalog": "tse", "schema": graph.binding.key,
            "models": list(models.values()), "relationships": relationships,
            "metrics": [] if models_only else _metrics(graph, wren=True)}


def _relation(value: Any) -> str:
    row = _obj(value, "node_relation", "alias schema_name database relation_name")
    parts = [row.get("database"), row.get("schema_name"), row.get("alias")]
    name = ".".join(_id(v, "node_relation") for v in parts if v not in (None, ""))
    if name and row.get("relation_name") and name != row["relation_name"]:
        raise _Blocked("node_relation", "table_reference", "表引用与限定名称不一致。")
    return _table(name or row.get("relation_name"), "node_relation")


def _check_spine(project: Any, models: list[Json]) -> None:
    path = "project_configuration"
    if not isinstance(project, dict) or not project:
        raise _Blocked(path, "time_spine", "缺少已绑定的日期轴。")
    conf = _obj(project, path, "time_spine time_spines time_spine_table_configurations metadata dsi_package_version")
    choices = [key for key in ("time_spine", "time_spines", "time_spine_table_configurations") if conf.get(key)]
    if len(choices) != 1:
        raise _Blocked(path, "time_spine", "必须指定唯一可解析的日期轴。")
    kind = choices[0]
    configs = [conf[kind]] if kind == "time_spine" else conf[kind]
    if not isinstance(configs, list) or len(configs) != 1:
        raise _Blocked(path, "time_spine", "此版本只交换单一日粒度时间轴。")
    if kind == "time_spines":
        row = _obj(configs[0], path, "node_relation primary_column custom_granularities")
        _relation(row.get("node_relation"))
        primary = _obj(row.get("primary_column"), path, "name time_granularity")
        _id(primary.get("name"), path)
        valid = primary.get("time_granularity") == "day" and not row.get("custom_granularities")
    else:
        row = _obj(configs[0], path, "location column_name grain semantic_model")
        column = _id(row.get("column_name"), path)
        valid = row.get("grain") == "day"
        if "semantic_model" in row:
            valid &= kind == "time_spine" and "location" not in row and any(
                sm.get("name") == row["semantic_model"] and
                _obj(sm.get("defaults"), path).get("agg_time_dimension") == column for sm in models
            )
        else:
            _table(row.get("location"), path)
    if not valid:
        raise _Blocked(path, "time_spine", "日期轴必须绑定到有效业务日。")


def _unit(row: Json) -> str:
    meta = _obj(row.get("meta", {}), "meta")
    config = _obj(row.get("config", {}), "config", "meta")
    config_meta = _obj(config.get("meta", {}), "config.meta")
    values = [v["unit"] for v in (row, meta, config_meta) if "unit" in v]
    if any(v != values[0] for v in values):
        raise _Blocked("unit", "ambiguous_unit", "不接受互相冲突的单位。")
    return values[0] if values else ""


def _kind(typ: str) -> str:
    if not isinstance(typ, str) or not _TYPE.fullmatch(typ):
        raise _Blocked("columns.type", "column_type", "列缺少明确的受支持类型。")
    if re.match(r"(?:DATE|TIMESTAMP)", typ, re.I):
        return "date"
    if typ.upper().startswith("BOOL"):
        return "boolean"
    if re.match(r"(?:(?:VAR)?CHAR|TEXT|STRING|UUID)", typ, re.I):
        return "text"
    return "number"


_METRIC_FIELDS = "name label unit description filter config meta type "


class _Draft:
    """Construct a single connected candidate. Resolve every reference before sealing."""

    def __init__(self):
        self.terms: Json = {}
        self.facts: Json = {}
        self.bindings: Json = {}
        self.relations: Json = {}
        self.provenance: Json = {}
        self.measures: Json = {}
        self.nodes: Json = {}
        self.operands: Json = {}
        self.formulas: Json = {}
        self.resolved: dict[tuple[str, str], str] = {}
        self.visiting: set[str] = set()

    def term(self, key, value_kind, kind="dimension"):
        row = {"term_id": key, "display_name": key, "kind": kind, "value_kind": value_kind}
        if key in self.terms and self.terms[key]["value_kind"] != value_kind:
            raise _Blocked("columns", "ambiguous_type", "同名字段的类型不一致。")
        self.terms[key] = row

    def fact(self, name, table, source, day, keys, columns, types, *, global_key=False):
        _unique(self.facts, name, "models")
        if re.fullmatch(r"tse_effective_[0-9a-f]{24}", table):
            raise _Blocked(name, "effective_source", "受管输入槽缺少对应的 TSE 生效规则。")
        if not keys or day not in columns or not set(keys) <= columns.keys():
            raise _Blocked("models", "missing_primary", "需要直接绑定的日期轴和完整事实键。")
        self.facts[name] = {"fact_id": name, "label": name, "day_term": day, "grain_terms": keys,
                            "revision_mode": "unique",
                            "moved_day_policy": "reject_moved_day" if global_key else "day_scoped"}
        self.bindings[name] = {"fact_id": name, "source_id": source, "table": table, "day_column": columns[day],
                               "term_columns": columns, "physical_types": types}

    def measure(self, name, fid, agg, column, unit, where=None):
        _unique(self.measures, name, "measures")
        op = _agg(agg, "measures.agg")
        if fid not in self.bindings:
            raise _Blocked("measures", "unknown_model", "聚合必须引用唯一事实。")
        if op == "count" and column in ("1", "*", None):
            column = None
        elif _id(column, "measures.expr") not in self.bindings[fid]["term_columns"]:
            raise _Blocked("measures", "unknown_column", "聚合引用的列不存在。")
        self.measures[name] = {"fact_id": fid, "op": op, "measure_term": column,
                               "unit": unit, "where": where, "missing": "skip"}

    def _input(self, value: Any, path: str) -> tuple[str, PredicateExpr | None]:
        ref = {"name": value} if isinstance(value, str) else _obj(value, path, "name filter")
        return _id(ref.get("name"), path), _predicate(ref.get("filter"))

    def metric(self, row, *, wren):
        name = _id(row.get("name"), "metrics.name")
        _unique(self.nodes, name, "metrics")
        node = {"label": row.get("label", name), "unit": _unit(row), "filter": _predicate(row.get("filter"))}
        kind = row.get("type")
        if wren:
            params = {k: v for k, v in row.items() if k not in _METRIC_FIELDS.split()}
        else:
            params = _obj(row.get("type_params"), "metrics.type_params")
        if kind == "ratio":
            _obj(params, "ratio", "numerator denominator")
            for key in ("numerator", "denominator"):
                if not params.get(key):
                    raise _Blocked(f"metrics.{name}.{key}", "missing_" + key, "比率必须明确指定分子与分母。", "C01", "C06")
            node["op"] = "divide"
            node["inputs"] = [self._input(params[k], k) for k in ("numerator", "denominator")]
        elif kind == "derived":
            _obj(params, "derived", "expr metrics")
            expr = params.get("expr")
            match = isinstance(expr, str) and _BINARY.fullmatch(expr)
            if not match:
                raise _Blocked("metrics.expr", "opaque_expression", "只支持两个命名输入之间的算术。")
            left, symbol, right = match.groups()
            node["op"] = next(k for k, v in _OPS.items() if v == symbol)
            refs = params.get("metrics", [left, right])
            if not isinstance(refs, list) or len(refs) != 2:
                raise _Blocked("metrics.metrics", "ambiguous_inputs", "二元公式需要两个输入。")
            node["inputs"] = [self._input(v, "metrics.metrics") for v in refs]
            if [v[0] for v in node["inputs"]] != [left, right]:
                raise _Blocked("metrics.expr", "ambiguous_inputs", "公式与已声明的有序输入不符。")
        elif wren and kind in (None, "simple"):
            _obj(params, "metrics", "baseObject model expression agg aggregation column")
            if "expression" in params:
                _obj(params, "metrics", "baseObject model expression")
                expr = params["expression"]
                match = isinstance(expr, str) and _AGG_EXPR.fullmatch(expr)
                if not match or (match[2] and match[1].lower() != "count"):
                    raise _Blocked("metrics.expression", "opaque_expression", "只支持单列聚合或显式行计数。")
                agg = "distinct" if match[2] else match[1]
                column = match[3]
            else:
                agg = params.get("aggregation", params.get("agg"))
                column = params.get("column")
            if ("agg" in params and "aggregation" in params) or ("model" in params and "baseObject" in params):
                raise _Blocked("metrics", "ambiguous_measure", "每个聚合只能声明一个来源和一个算子。")
            fid = params.get("baseObject", params.get("model"))
            self.measure(name, _id(fid, "baseObject"), agg, column, node["unit"])
            node["measure"] = name
        elif not wren and kind == "simple":
            _obj(params, "simple", "measure")
            measure, extra = self._input(params.get("measure"), "measure")
            node["measure"] = measure
            node["filter"] = _and(node["filter"], extra)
        else:
            raise _Blocked("metrics.type", "unsupported_metric", "不支持该指标类型。")
        self.nodes[name] = node

    def resolve(self, key: str, where: PredicateExpr | None = None) -> str:
        node = self.nodes.get(key, {"measure": key, "label": key, "unit": ""})
        gate = node.get("filter")
        if gate is not None and digest(gate.wire()) != digest(where.wire() if where else None):
            where = _and(where, gate)
        cache_key = (key, digest(where.wire() if where else None))
        if cache_key in self.resolved:
            return self.resolved[cache_key]
        if key in self.visiting or len(self.visiting) > 32 or len(self.resolved) >= 128:
            raise _Blocked("metrics", "invalid_dag", "指标引用存在循环或超过图大小上限。")
        self.visiting.add(key)
        # One measure can appear under different branch-local filters.
        # Never memoize solely by name or merge scopes into the population.
        nid = key
        if key in self.operands or key in self.formulas:
            nid = "branch_" + digest(cache_key)[:24]
            if nid in self.nodes or nid in self.measures or nid in self.operands or nid in self.formulas:
                raise _Blocked("metrics", "ambiguous_name", "分支标识冲突。")
        if "measure" in node:
            measure = self.measures.get(node["measure"])
            if measure is None:
                raise _Blocked("metrics.measure", "unknown_measure", "无法解析基础量，禁止替代为行计数。")
            if node["unit"] and measure["unit"] and node["unit"] != measure["unit"]:
                raise _Blocked("metrics.unit", "ambiguous_unit", "基础量与指标的单位不一致。")
            self.operands[nid] = {**measure, "operand_id": nid, "label": node["label"],
                                  "unit": node["unit"] or measure["unit"], "where": _and(where, measure["where"])}
        else:
            inputs = [self.resolve(k, _and(where, gate)) for k, gate in node["inputs"]]
            self.formulas[nid] = {"node_id": nid, "label": node["label"], "unit": node["unit"],
                                  "op": node["op"], "inputs": inputs}
        self.visiting.remove(key)
        self.resolved[cache_key] = nid
        return nid

    def finish(self, space_id: str) -> DefinitionGraph:
        roots = self.nodes.keys() - {k for node in self.nodes.values() for k, _ in node.get("inputs", [])}
        if len(roots) != 1:
            raise _Blocked("metrics", "ambiguous_output", "需指定单一连通的指标输出。")
        output = self.resolve(next(iter(roots)))
        if not self.nodes.keys() <= {k for k, _ in self.resolved}:
            raise _Blocked("metrics", "disconnected_metrics", "存在未接入输出的指标。")
        data = {**self.operands, **self.formulas}[output]
        graph = DefinitionGraph.model_validate({
            "lifecycle": "draft_explore", "space_id": space_id, "object_id": output,
            "name": data["label"], "unit": data["unit"], "owner": "exchange", "output": output,
            "glossary": {"terms": self.terms}, "facts": self.facts,
            "binding": {"facts": self.bindings, "relations": self.relations, "uses": ["explore"]},
            "operands": self.operands, "formulas": self.formulas, "provenance": self.provenance,
        })
        policy = _standalone_policy(graph)
        if graph.policy != policy:
            graph = DefinitionGraph.model_validate({**graph.wire(), "policy": policy.wire()})
        return graph


def _public_model_losses(payload: Json, losses: list[LossDisclosure], *, wren: bool) -> list[LossDisclosure]:
    """Replace physical path components from either reader without changing the imported graph."""
    collection = "models" if wren else "semantic_models"
    models = payload.get(collection)
    if not losses or not isinstance(models, list):
        return losses

    def folded(value: str) -> str:
        return unicodedata.normalize("NFKC", value).casefold()

    paths = {}
    for index, model in enumerate(models):
        if not isinstance(model, dict):
            continue
        relation = model.get("tableReference" if wren else "node_relation")
        references = [model.get("sourceId" if wren else "model")]
        if isinstance(relation, dict):
            references.extend(relation.values())
        for field in (("columns",) if wren else ("entities", "dimensions", "measures")):
            columns = model.get(field)
            if isinstance(columns, list):
                references.extend(col.get("expression" if wren else "expr", col.get("name"))
                                  for col in columns if isinstance(col, dict))
        for reference in references:
            if isinstance(reference, str):
                for part in folded(reference).split("."):
                    paths.setdefault(part, f"{collection}[{index}]")

    public = []
    for loss in losses:
        path = ".".join(paths.get(folded(part), part) for part in loss.element_path.split("."))
        public.append(loss if path == loss.element_path else loss.model_copy(update={"element_path": path[:256]}))
    return public


def _read_metricflow(payload: Json, space_id: str) -> DefinitionGraph:
    _obj(payload, "$", "format_version semantic_models metrics project_configuration meta description")
    draft = _Draft()
    fields = ("name label description model node_relation defaults primary_entity "
              "entities dimensions measures config meta")
    models = _rows(payload.get("semantic_models"), "semantic_models", fields, 24)
    _check_spine(payload.get("project_configuration"), models)
    draft.provenance["project_configuration"] = payload["project_configuration"]
    for model in models:
        fid = _id(model.get("name"), "semantic_models.name")
        if "node_relation" in model and "model" in model:
            raise _Blocked(fid, "table_reference", "模型不能同时声明两个来源。")
        table = _relation(model["node_relation"]) if "node_relation" in model else _table(model.get("model"), fid)
        config = _obj(model.get("config", {}), fid, "meta")
        meta = _obj(config.get("meta", model.get("meta", {})), fid)
        columns, untyped = {}, set()
        primary, natural, days = [], [], []
        for entity in _rows(model.get("entities", []), "entities", "name type expr label description"):
            key = _id(entity.get("name"), "entities.name")
            _unique(columns, key, "entities")
            columns[key] = _id(entity.get("expr", key), "entities.expr")
            if entity.get("type") == "primary":
                primary.append(key)
            elif entity.get("type") == "natural":
                natural.append(key)
            elif entity.get("type") not in ("foreign", "unique"):
                raise _Blocked("entities.type", "entity_type", "实体基数未明确。")
            draft.term(key, "identity", "identity")
        virtual = model.get("primary_entity")
        if virtual is not None:
            _id(virtual, "primary_entity")
        if len(primary) > 1 or (primary and virtual and primary != [virtual]):
            raise _Blocked(fid, "ambiguous_primary", "主实体声明不唯一。")
        keys = primary or (natural if virtual == fid else [])
        if not keys:
            raise _Blocked(fid, "missing_primary", "缺少主实体或可绑定的行身份。")
        fields = "name type datatype expr type_params label description"
        for dim in _rows(model.get("dimensions", []), "dimensions", fields):
            key = _id(dim.get("name"), "dimensions.name")
            _unique(columns, key, "dimensions")
            columns[key] = _id(dim.get("expr", key), "dimensions.expr")
            if dim.get("type") == "time":
                params = _obj(dim.get("type_params", {}), "dimensions.type_params", "time_granularity")
                if params.get("time_granularity", "day") != "day" or dim.get("datatype", "date") != "date":
                    raise _Blocked(key, "time_dimension", "无法解释非日粒度时间。")
                days.append(key)
                draft.term(key, "date", "date")
            elif dim.get("type") == "categorical" and not dim.get("type_params"):
                if "datatype" not in dim:
                    untyped.add(key)
                kind = _MF_TYPES.get(dim.get("datatype", "string"))
                if not kind:
                    raise _Blocked(key, "column_type", "维度类型无法无损映射。")
                draft.term(key, kind, "measure" if kind == "number" else "dimension")
            else:
                raise _Blocked(key, "dimension_type", "维度声明不能无损映射。")
        defaults = _obj(model.get("defaults", {}), fid, "agg_time_dimension")
        day = defaults.get("agg_time_dimension", days[0] if len(days) == 1 else None)
        if day not in days:
            raise _Blocked(fid, "time_dimension", "缺少唯一、明确的聚合时间维度。")
        draft.fact(fid, table, meta.get("source_id", fid), day, keys, columns, {}, global_key=bool(primary))
        measures = _rows(model.get("measures", []), "measures",
                         "name agg expr label description unit agg_time_dimension filter config meta", 64)
        for measure in measures:
            name = _id(measure.get("name"), "measures.name")
            op = _agg(measure.get("agg"), f"{fid}.measures.{name}.agg")
            if measure.get("agg_time_dimension", day) != day:
                raise _Blocked(name, "time_dimension", "基础量与模型日期轴不一致。")
            expr = measure.get("expr", name)
            if op == "count" and expr in ("*", "1", 1) and not isinstance(expr, bool):
                key = None
            else:
                expr = _id(expr, "measures.expr")
                matches = [k for k, value in columns.items() if value == expr]
                if len(matches) > 1:
                    raise _Blocked(name, "ambiguous_measure", "无法确定列对应的唯一词条。")
                key = matches[0] if matches else expr
                if not matches:
                    _unique(columns, key, "measures.expr")
                    columns[key] = expr
                    draft.term(key, "text" if op in ("count", "distinct") else "number", "measure")
                elif op not in ("count", "distinct") and key in untyped:
                    draft.terms[key].update(value_kind="number", kind="measure")
            draft.measure(name, fid, op, key, _unit(measure), _predicate(measure.get("filter")))
    for metric in _rows(payload.get("metrics"), "metrics", _METRIC_FIELDS + "type_params"):
        draft.metric(metric, wren=False)
    return draft.finish(space_id)


def _read_wren(payload: Json, space_id: str) -> DefinitionGraph:
    _obj(payload, "$", "format_version layoutVersion catalog schema models relationships metrics meta description")
    if payload.get("layoutVersion", 1) not in (1, 2, 3, 4):
        raise _Blocked("layoutVersion", "layout_version", "不支持此 MDL 布局。")
    catalog = _id(payload.get("catalog"), "catalog")
    _id(payload.get("schema"), "schema")
    draft = _Draft()
    models = {}
    for model in _rows(payload.get("models"), "models",
                       "name tableReference primaryKey columns timeDimension sourceId", 56):
        name = _id(model.get("name"), "models.name")
        _unique(models, name, "models")
        ref = _obj(model.get("tableReference"), "tableReference", "catalog schema table")
        table = _table(ref.get("table"), "tableReference.table")
        for qualifier in ("schema", "catalog"):
            if ref.get(qualifier):
                table = _id(ref[qualifier], "tableReference") + "." + table
        columns, types, kinds = {}, {}, {}
        for col in _rows(model.get("columns"), "columns", "name type expression isCalculated notNull", 256):
            key = _id(col.get("name"), "columns.name")
            _unique(columns, key, "columns")
            if col.get("isCalculated", False) is not False:
                raise _Blocked(key, "calculated_column", "不自动执行计算列。")
            physical = _id(col.get("expression", key), "columns.expression")
            _unique(types, physical, "columns.expression")
            kinds[key] = _kind(col.get("type"))
            columns[key] = physical
            types[physical] = col["type"]
        pk = model.get("primaryKey")
        keys = [pk] if isinstance(pk, str) else pk
        if not isinstance(keys, list) or not keys or any(not isinstance(k, str) or k not in columns for k in keys):
            raise _Blocked(name, "missing_primary", "模型需要完整、可核实的主键。")
        if len(keys) != len(set(keys)):
            raise _Blocked(name, "non_unique_grain", "主键包含重复列。")
        days = [k for k in kinds if kinds[k] == "date"]
        day = model.get("timeDimension", days[0] if len(days) == 1 else None)
        models[name] = {"keys": keys, "kinds": kinds, "day": day, "table": _table(table, "tableReference"),
                        "columns": columns, "types": types, "source": model.get("sourceId", catalog)}
    edges = _rows(payload.get("relationships", []), "relationships", "name models joinType condition", 32)
    targets = set()
    for edge in edges:
        name = _id(edge.get("name"), "relationships.name")
        _unique(draft.relations, name, "relationships")
        ends = edge.get("models")
        if not isinstance(ends, list) or len(ends) != 2 or not all(isinstance(k, str) and k in models for k in ends):
            raise _Blocked(name, "relationship_models", "关系两端必须是已声明模型。")
        source, target = ends
        left, right = models[source], models[target]
        kind = edge.get("joinType")
        if kind not in _JOIN.values() or target in targets or source == target:
            raise _Blocked(name, "join_fanout", "缺少唯一且无扇出的角色路径。")
        targets.add(target)
        pairs = []
        condition = edge.get("condition")
        if not isinstance(condition, str) or len(condition) > 4096:
            raise _Blocked(name, "join_condition", "需要有界的等值关系。")
        for term in re.split(r"\s+AND\s+", condition, flags=re.I):
            match = re.fullmatch(rf"{source}\.({_IDENT})\s*=\s*{target}\.({_IDENT})", term)
            if not match or match[1] not in left["columns"] or match[2] not in right["columns"]:
                raise _Blocked(name, "join_condition", "关系仅支持已声明列的等值连接。")
            pairs.append(match.groups())
        if ([b for _, b in pairs] != right["keys"] or
                kind == "ONE_TO_ONE" and [a for a, _ in pairs] != left["keys"]):
            raise _Blocked(name, "join_proof", "关联键未覆盖唯一键。")
        exposed = {k: v for k, v in right["columns"].items() if k not in right["keys"]}
        for key in exposed:
            draft.term(key, right["kinds"][key])
        draft.relations[name] = {
            "edge_id": name, "from_fact": source, "role": target, "to_table": right["table"],
            "to_source_id": right["source"], "physical_types": right["types"], "exposed_terms": exposed,
            "cardinality": "1:1" if kind == "ONE_TO_ONE" else "N:1",
            "join_keys": [[left["columns"][a], right["columns"][b]] for a, b in pairs],
        }
    for name, model in models.items():
        if name in targets:
            continue
        day, keys = model["day"], model["keys"]
        if (not isinstance(day, str) or model["kinds"].get(day) != "date"
                or model["types"][model["columns"][day]].upper() != "DATE"):
            raise _Blocked(name, "time_dimension", "事实需要唯一的业务日期列。")
        for key, kind in model["kinds"].items():
            role = "measure" if kind == "number" else "dimension"
            if key == day or key in keys:
                role = "date" if key == day else "identity"
            draft.term(key, kind, role)
        draft.fact(name, model["table"], model["source"], day, [k for k in keys if k != day],
                   model["columns"], model["types"], global_key=day not in keys)
    fields = _METRIC_FIELDS + "baseObject model expression agg aggregation column numerator denominator expr metrics"
    for metric in _rows(payload.get("metrics"), "metrics", fields):
        draft.metric(metric, wren=True)
    return draft.finish(space_id)


def _envelope(adapter, direction, ids, source_digest, payload, losses, *, unsupported=False):
    if len(losses) > 64:
        losses = losses[:63] + [_loss("$", "loss_limit", "限制项超过信封上限，拒绝执行。")]
    if any(loss.severity == "blocking" for loss in losses):
        level = "unsupported" if unsupported else "roundtrip_only"
    else:
        level = "scoped_equivalent" if losses else "full_equivalent"
    _check_json(payload)
    try:
        return seal_exchange_envelope(
            **ids, format=adapter.format, format_version=adapter.format_version, direction=direction,
            source_definition_digest=source_digest, payload=payload, losses=losses, equivalence=level,
            executable_in_tse=level in ("full_equivalent", "scoped_equivalent"),
            no_silent_numeric_drift=True, auto_published=False,
        )
    except (TypeError, ValueError, OverflowError):
        raise Refusal("invalid_exchange", "交换标识或信封内容不符合契约。") from None


def _graph_input(definition: Json | DefinitionGraph) -> Json:
    if isinstance(definition, DefinitionGraph):
        try:
            _check_json(definition.provenance)
            if definition.binding.workflow:
                _check_json(definition.binding.workflow.fixed_inputs)
            definition = definition.model_dump(mode="json", warnings="error")
        except (AttributeError, ValueError, TypeError):
            raise Refusal("invalid_exchange_json", "定义中包含不符合类型声明的值。") from None
    if not isinstance(definition, dict):
        raise Refusal("invalid_definition", "需要 TSM 定义对象。")
    _check_json(definition)
    _check_keys(definition)
    return definition


def _validate_graph(raw: Json) -> DefinitionGraph:
    for key, operand in _obj(raw.get("operands", {}), "operands").items():
        op = _obj(operand, "operands").get("op")
        # OperandSpec has a default. External input must be explicit.
        if op != "latest":
            _agg(op, f"operands.{key}.op")
    for key, formula in _obj(raw.get("formulas", {}), "formulas").items():
        if _obj(formula, "formulas").get("op") == "divide":
            inputs = formula.get("inputs")
            if not isinstance(inputs, list) or len(inputs) != 2 or not inputs[1]:
                raise _Blocked(f"formulas.{key}", "missing_denominator", "比率缺少明确的分母。", "C01", "C06")
    try:
        return DefinitionGraph.model_validate(raw)
    except (ValueError, KeyError, TypeError):
        raise _Blocked("$", "invalid_definition", "定义不能通过 TSM 图、类型与绑定验证。") from None


class _Adapter:
    format: ExchangeFormat
    format_version: str
    _project: Callable[[DefinitionGraph, str], Json]
    _read: Callable[[Json, str], DefinitionGraph]

    def _empty(self) -> Json:
        raise NotImplementedError

    def _opaque(self, ids: Json, source_digest: str) -> SemanticExchangeEnvelope:
        # An unsafe free-form source must not be echoed into a portable document.
        payload = {**self._empty(), "tsm": {"refused_digest": source_digest}}
        return _envelope(self, "export", ids, source_digest, payload,
                         [_loss("$", "opaque_expression", "不交换自由 SQL、宏或工作流输入。")], unsupported=True)

    def export_definition(
        self, definition: Json | DefinitionGraph, *, exchange_id: str, tenant_id: str, space_id: str,
    ) -> SemanticExchangeEnvelope:
        ids = dict(exchange_id=exchange_id, tenant_id=tenant_id, space_id=space_id)
        raw = _graph_input(definition)
        wren = self.format == "wren_mdl_v1"
        losses = []
        payload = self._empty()
        graph = None
        try:
            graph = _validate_graph(raw)
            raw = graph.wire()
        except _Blocked as exc:
            losses.append(exc.loss)
        source_digest = digest(raw)
        companion = {"definition": raw, "definition_digest": source_digest}
        try:
            _unsafe(raw)
        except _Blocked:
            return self._opaque(ids, source_digest)
        if graph is None:
            payload["tsm"] = companion
            return _envelope(self, "export", ids, source_digest, payload, losses, unsupported=True)
        if graph.binding.workflow:
            return self._opaque(ids, source_digest)
        try:
            losses = _losses(graph, wren=wren)
            blockers = {item.feature for item in losses if item.severity == "blocking"}
            if wren and blockers == {"non_unique_grain"}:
                payload = _wren(graph, self.format_version, models_only=True)
            elif not blockers:
                projected = self._project(graph, self.format_version)
                staged = {"bitemporal_cutoff", "revision_chain", "cancellation", "business_day"}
                if not any(loss.feature in staged for loss in losses):
                    core = self._read(projected, space_id)
                    _check_core(graph, core)
                    losses.extend(_policy_losses(graph, core.policy, core.numeric))
                if not any(loss.severity == "blocking" for loss in losses):
                    payload = projected
        except _Blocked as exc:
            losses.append(exc.loss)
        except (TypeError, KeyError, ValueError):
            losses.append(_loss("$", "unmappable_definition", "定义超过可无损投影的语法或类型范围。"))
        payload["tsm"] = companion
        return _envelope(self, "export", ids, source_digest, payload, losses)

    def import_definition(
        self, payload: Json, *, exchange_id: str, tenant_id: str, space_id: str,
    ) -> SemanticExchangeEnvelope:
        ids = dict(exchange_id=exchange_id, tenant_id=tenant_id, space_id=space_id)
        return self._import(payload, ids)

    def _import(self, payload: Json, ids: Json, *, legacy_paths: bool = False) -> SemanticExchangeEnvelope:
        space_id = ids["space_id"]
        depth = _check_json(payload)
        if not isinstance(payload, dict) or payload.get("format_version") != self.format_version:
            raise Refusal("unsupported_format_version", "缺少或不支持此交换格式版本。")
        source_digest = digest(payload)
        result = {**_source_trace(payload, depth, source_digest), "tsm_draft": None}
        wren = self.format == "wren_mdl_v1"
        try:
            _unsafe(payload)
            if "tsm" in payload:
                companion = _obj(payload["tsm"], "tsm", "definition definition_digest")
                original = _obj(companion.get("definition"), "tsm.definition")
                replay = self.export_definition(original, **ids)
                if source_digest != digest(replay.payload):
                    raise _Blocked("tsm", "projection_mismatch", "外部核心与 TSM 声明的独立投影不一致。")
                losses = replay.losses
                if replay.executable_in_tse:
                    candidate = {**original, "space_id": space_id, "lifecycle": "draft_explore"}
                    graph = DefinitionGraph.model_validate(candidate)
                    result["tsm_draft"] = _draft_wire(graph)
            else:
                graph = self._read(payload, space_id)
                losses = _losses(graph, wren=wren)
                if not any(loss.severity == "blocking" for loss in losses):
                    # No portable approval or policy proof. The only accepted
                    # export profile uses the frozen baseline policy. Retain
                    # those semantics in a draft restricted to exploration.
                    losses.append(_loss("policy", "standalone_policy_defaults",
                                        "独立清单无 TSM 策略，草稿仅供探索。默认绝对差、最小样本量 1、C01–C10，须经治理复核。",
                                        *_ALL_OPS, scoped=True))
                    result["tsm_draft"] = _draft_wire(graph)
        except _Blocked as exc:
            losses = [exc.loss]
        except (ValueError, KeyError, TypeError, Refusal):
            losses = [_loss("$", "invalid_candidate", "外部声明未通过类型、引用或作用域校验。")]
        if not legacy_paths and "tsm" not in payload:
            losses = _public_model_losses(payload, losses, wren=wren)
        return _envelope(self, "import", ids, source_digest, result, losses)

    def verify_exchange_offline(self, envelope: SemanticExchangeEnvelope | Json) -> SemanticExchangeEnvelope:
        verified = verify_exchange_offline(envelope)
        if verified.format != self.format:
            raise Refusal("exchange_mismatch", "交换格式与适配器不符。", status=409)
        return verified


class DbtMetricFlowV1Adapter(_Adapter):
    format: ExchangeFormat = "dbt_metricflow_v1"
    format_version = "0.214.0"
    _project = staticmethod(_metricflow)
    _read = staticmethod(_read_metricflow)

    def _empty(self) -> Json:
        return {"format_version": self.format_version, "semantic_models": [],
                "metrics": [], "project_configuration": {}}


class WrenMdlV1Adapter(_Adapter):
    format: ExchangeFormat = "wren_mdl_v1"
    format_version = "0.9.0"
    _project = staticmethod(_wren)
    _read = staticmethod(_read_wren)

    def _empty(self) -> Json:
        return {"format_version": self.format_version, "catalog": "tse", "schema": "default",
                "models": [], "relationships": [], "metrics": []}


def get_exchange_adapter(fmt: ExchangeFormat) -> SemanticExchangeAdapter:
    if fmt == "dbt_metricflow_v1":
        return DbtMetricFlowV1Adapter()
    if fmt == "wren_mdl_v1":
        return WrenMdlV1Adapter()
    raise Refusal("unsupported_exchange_format", "不支持此语义交换格式。")


def export_semantic_definition(
    fmt: ExchangeFormat, definition: Json, *, exchange_id: str, tenant_id: str, space_id: str,
) -> SemanticExchangeEnvelope:
    return get_exchange_adapter(fmt).export_definition(
        definition, exchange_id=exchange_id, tenant_id=tenant_id, space_id=space_id,
    )


def import_semantic_payload(
    fmt: ExchangeFormat, payload: Json, *, exchange_id: str, tenant_id: str, space_id: str,
) -> SemanticExchangeEnvelope:
    return get_exchange_adapter(fmt).import_definition(
        payload, exchange_id=exchange_id, tenant_id=tenant_id, space_id=space_id,
    )


def verify_exchange_offline(envelope: SemanticExchangeEnvelope | Json) -> SemanticExchangeEnvelope:
    """Check the raw seal, frozen invariants and reproducibility without opening any source."""
    try:
        env = SemanticExchangeEnvelope.model_validate(envelope)
        if env.envelope_digest != compute_exchange_digest(envelope):
            raise ValueError
        adapter = get_exchange_adapter(env.format)
        if env.format_version != adapter.format_version:
            raise ValueError
        ids = dict(exchange_id=env.exchange_id, tenant_id=env.tenant_id, space_id=env.space_id)
        if env.direction == "import":
            if "source_payload_json" in env.payload:
                if env.payload["source_payload_digest"] != env.source_definition_digest:
                    raise ValueError
                source = json.loads(env.payload["source_payload_json"])
            else:
                source = env.payload["source_payload"]
            # Re-import binds both the source digest and the exact trace
            # encoding. Duplicate keys and noncanonical strings cannot replay.
            replay = adapter.import_definition(source, **ids)
            if replay.envelope_digest != env.envelope_digest and isinstance(adapter, _Adapter):
                # Old imports sealed the original path. Require exact whole-envelope
                # reproduction of that format too, never trust a supplied loss path.
                replay = adapter._import(source, ids, legacy_paths=True)
        elif isinstance(adapter, _Adapter) and "refused_digest" in env.payload["tsm"]:
            replay = adapter._opaque(ids, env.source_definition_digest)
        else:
            replay = adapter.export_definition(env.payload["tsm"]["definition"], **ids)
        if replay.envelope_digest != env.envelope_digest:
            raise ValueError
        return env
    except (Refusal, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        raise Refusal("exchange_mismatch", "交换信封版本、摘要、损失声明或投影不一致。", status=409) from None
