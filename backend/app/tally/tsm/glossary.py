"""Public, deterministic descriptions. Physical bindings and authors' prose are never interpolated."""
from __future__ import annotations

from datetime import date

from ..contracts import digest, exact, number, require
from ..v2_contracts.phase3_planning import MetricDagBundle
from ..v2_contracts.tsm_ir import BusinessGlossary, DefinitionGraph, GlossaryTerm, PredicateExpr
from .identity import layer_semantics
from .metrics import verified_bundle

_COMPARISON = {"eq": "=", "ne": "≠", "gt": ">", "ge": "≥", "lt": "<", "le": "≤",
               "in": "属于", "not_in": "不属于", "is_null": "为空", "present": "有值"}
_AGG = {"sum": "求和", "count": "计数", "distinct": "去重计数", "min": "最小值",
        "max": "最大值", "latest": "末值", "avg": "平均值"}
_ARITHMETIC = {"add": " + ", "subtract": " − ", "multiply": " × ", "divide": " ÷ "}
_MISSING = {"reject": "缺失时拒算", "zero": "缺失计零", "skip": "跳过缺失"}
_DOMAIN = {"signed": "允许正负值", "nonnegative": "非负", "positive": "正值"}
_EFFECT = {"require": "必须满足", "include": "替代父层，仅纳入满足以下条件的记录",
           "exclude": "排除满足以下条件的记录"}
_MODE = {"static": "静态关联", "scd2_interval": "按有效区间关联", "as_of": "按知识截止时点关联"}
_ANCHOR = {"fact_day": "事实业务日", "period_end": "期间最后一个业务日", "as_of_date": "知识截止时点所在业务日"}
_UNMATCHED = {"allow_null": "未匹配时留空", "reject": "未匹配时拒算", "unknown_member": "未匹配时归入未知成员"}


def _relations(graph: DefinitionGraph) -> str:
    facts, terms = sorted(graph.facts), graph.glossary.terms
    lines = []
    for _, rel in sorted(graph.binding.relations.items()):
        # Role keys need not themselves be glossary terms. A stable neutral
        # reference distinguishes such roles without publishing their raw IDs.
        role = terms[rel.role].display_name if rel.role in terms else "#" + digest(rel.role)[:12]
        fields = "、".join(terms[key].display_name for key in sorted(rel.exposed_terms))
        lines.append(f"事实 {facts.index(rel.from_fact)+1} 的角色 {role}（{_MODE[rel.temporal_mode]}，"
                     f"以{_ANCHOR[rel.temporal_anchor]}为准，{_UNMATCHED[rel.unmatched_policy]}）"
                     + (f"提供{fields}" if fields else "无公开词条"))
    return "。".join(lines)


def _unit(graph: DefinitionGraph, unit: str) -> str:
    """Historical unit strings have no public approval, even on scalar and derived outputs."""
    if unit and (graph.provenance.get("legacy_format") or graph.provenance.get("replay_only")):
        return "单位#" + digest(unit)[:12]
    return unit


def _value(term: GlossaryTerm, raw) -> str:
    key = str(raw).lower() if isinstance(raw, bool) else str(raw)
    label = term.codebook.get(key)
    if label is not None:
        return f"「{label}」"
    if term.value_kind == "number":
        return exact(number(raw)) + term.unit
    if term.value_kind == "date":
        return date.fromisoformat(raw).isoformat()
    if term.value_kind == "boolean":
        return "真" if raw else "假"
    # Do not silently turn private source literals into public vocabulary.
    return "成员#" + digest([term.term_id, raw])[:12] + "（名称待核准）"


def _calendar(graph: DefinitionGraph) -> str:
    calendar = graph.binding.calendar
    parts = [f"时区 {calendar.zone}", f"切日 {calendar.cutoff.isoformat()}"]
    for name, start in sorted(calendar.shifts.items(), key=lambda entry: entry[1]):
        parts.append(f"班次#{digest(name)[:12]} 始于 {start.isoformat()}")
    for day, start in sorted(calendar.exceptions.items()):
        parts.append(f"{day.isoformat()} 例外切日 {start.isoformat()}")
    parts.append("要求闭账" if calendar.require_closed else "不要求闭账")
    if calendar.closed_through:
        parts.append(f"闭账至 {calendar.closed_through.isoformat()}")
    return "，".join(parts)


def _assurance(graph: DefinitionGraph) -> str:
    a = graph.assurance
    controls = [("闭合水位" if c.watermark_column else "按日控制总数")
                + (f"（允许迟到 {c.max_lateness_minutes} 分钟）" if c.max_lateness_minutes else "")
                for c in a.batch_controls]
    controls += ["独立清单" if r.independent_attested else "待核准清单" for r in a.effective_rosters()]
    days = "允许已核实的空日" if a.allow_empty_days else "不允许空日"
    return "，".join([f"企业底线 {a.enterprise_floor}", f"发布门槛 {a.minimum_publish_level}", days, *sorted(controls)])


def _precision(graph: DefinitionGraph) -> str:
    n = graph.numeric
    if n.mode == "strict_exact":
        return "严格精确值"
    rounding = "四舍五入" if n.rounding == "HALF_UP" else "中点取偶"
    return f"筛选前保留 {n.decimal_scale} 位小数（{rounding}）"


class GlossaryRenderer:
    def render_predicate(self, expr: PredicateExpr | None, glossary: BusinessGlossary) -> str:
        if expr is None:
            return "无附加限制"
        if expr.op == "leaf":
            leaf = expr.leaf
            term = glossary.terms.get(leaf.term_id)
            require(term, "unknown_term", "条件引用了未核准的词条。")
            values = "、".join(_value(term, v) for v in leaf.values)
            if leaf.op in ("in", "not_in"):
                values = "{" + values + "}"
            return f"{term.display_name} {_COMPARISON[leaf.op]} {values}".rstrip()
        children = [self.render_predicate(child, glossary) for child in expr.children]
        if expr.op == "not":
            return f"非（{children[0]}）"
        return "（" + (" 且 " if expr.op == "all" else " 或 ").join(children) + "）"

    def _population(self, graph: DefinitionGraph) -> str:
        parts = [self.render_predicate(graph.evaluation_scope.population, graph.glossary)]
        for i, fid in enumerate(sorted(graph.facts), 1):
            fact = graph.facts[fid]
            if fact.population:
                parts.append(f"事实 {i} 另须满足 " + self.render_predicate(fact.population, graph.glossary))
        layers = sorted(graph.rule_layers, key=lambda r: r.layer_id)
        positions = {layer.layer_id: i for i, layer in enumerate(layers, 1)}
        order = graph.topological_order()
        for i, layer in enumerate(layers, 1):
            scope = "共同总体"
            if layer.target_scope != "population":
                op = graph.operands[layer.target_scope]
                label = graph.glossary.terms[op.measure_term].display_name if op.measure_term else "记录"
                scope = f"仅第{order.index(layer.target_scope)+1}项（{label}）"
            window = f"[{layer.effective.start}, {layer.effective.end})" if layer.effective else "全期间"
            guard = ("仅在 " + self.render_predicate(layer.applies_to, graph.glossary) + " 为真时"
                     if layer.applies_to else "全部记录")
            overrides = ("，覆盖层 " + "、".join(str(j) for j in sorted(positions[k] for k in layer.overrides))
                         if layer.overrides else "")
            parts.append(f"规则层 {i}（{scope}，{window}，{guard}{overrides}）{_EFFECT[layer.effect]} "
                         + self.render_predicate(layer.predicate, graph.glossary))
        return "。".join(parts)

    def _calculation(self, graph: DefinitionGraph, bundle: MetricDagBundle | None = None) -> str:
        if graph.scalar_only:
            return "固定工作流输出" + (f"（{_unit(graph, graph.unit)}）" if graph.unit else "")
        # Name nodes once, in DAG order, to avoid exponential expansion of shared subexpressions.
        names, lines = {}, []
        facts = sorted(graph.facts)
        units = graph.inferred_units()
        child_units = verified_bundle(graph, bundle).resolved_units() if bundle else {}
        metric_numbers = {}
        for i, key in enumerate(graph.topological_order(), 1):
            names[key] = f"第{i}项"
            if graph.policy.ratio and key in graph.policy.ratio:
                names[key] += "（分子）" if key == graph.policy.ratio[0] else "（分母）"
            if key in graph.operands:
                op = graph.operands[key]
                subject = graph.glossary.terms[op.measure_term].display_name if op.measure_term else "记录"
                source = f"事实 {facts.index(op.fact_id) + 1} 的" if len(facts) > 1 else ""
                text = f"{_AGG[op.op]}（{source}{subject}）"
                if op.where:
                    text += "，仅计入 " + self.render_predicate(op.where, graph.glossary)
                if op.missing != "reject":
                    text += "，" + _MISSING[op.missing]
                if op.domain != "signed":
                    text += "，" + _DOMAIN[op.domain]
            else:
                node = graph.formulas[key]
                if node.op == "constant":
                    text = exact(number(node.constant_value))
                elif node.op == "metric_ref":
                    ref = node.metric_ref
                    index = metric_numbers.setdefault(ref.release_id, len(metric_numbers) + 1)
                    term = graph.glossary.terms.get(ref.object_id)
                    name = term.display_name if term else f"指标 {index}"
                    text = f"固定引用「{name}」（版本 {ref.version}）"
                    if bundle:
                        child = bundle.resolved_releases[ref.release_id].definition
                        units[key] = units[key] or _unit(child, child_units[ref.release_id])
                else:
                    text = _ARITHMETIC[node.op].join(names[ref] for ref in node.inputs)
                    if node.op == "divide":
                        text += "（分母须为正）" if node.denominator == "positive" else "（分母须非零）"
            unit = _unit(graph, units[key] or (graph.unit if key == graph.output else ""))
            lines.append(f"{names[key]} = {text}" + (f" [{unit}]" if unit else ""))
        return "。".join(lines)

    def render_definition(self, graph: DefinitionGraph, *, bundle: MetricDagBundle | None = None) -> tuple[str, str]:
        population = self._population(graph)
        roles = _relations(graph)
        calculation = self._calculation(graph, bundle)
        description = (f"共同总体为{population}。{roles + '。' if roles else ''}{calculation}。{_calendar(graph)}。"
                       f"{_precision(graph)}。{_assurance(graph)}。")
        return description, population

    def render_diff(self, before: DefinitionGraph, after: DefinitionGraph) -> str:
        changes = []
        left, right = before.wire(), after.wire()
        for wire, graph in ((left, before), (right, after)):
            wire["rule_layers"] = [layer_semantics(r) for r in sorted(graph.rule_layers, key=lambda r: r.layer_id)]

        def identify(label, old, new):
            if old != new:
                # Same-shaped, unlabelled changes still need distinct review
                # coordinates. Never interpolate their source strings.
                changes.append(f"{label}由 #{digest(old)[:12]} 改为 #{digest(new)[:12]}")

        for label, render, keys in (
            ("总体", self._population, ("evaluation_scope", "facts", "rule_layers")),
            ("关联角色", _relations, ()),
            ("计算", self._calculation, ("operands", "formulas", "output")),
            ("业务日历", _calendar, ()),
            ("完整性", _assurance, ("assurance",)),
            ("精度", _precision, ("numeric",)),
        ):
            old, new = render(before), render(after)
            if old != new:
                changes.append(f"{label}由「{old}」改为「{new}」")
            else:
                identify(label, [left[k] for k in keys], [right[k] for k in keys])
        for label, key in (("事实字段映射", "facts"), ("关联映射", "relations"), ("工作流", "workflow")):
            identify(label, left["binding"][key], right["binding"][key])
        if (before.unit, before.display_format, before.digits) != (after.unit, after.display_format, after.digits):
            changes.append(f"结果单位或显示精度由 {_unit(before, before.unit)}（{before.digits} 位）"
                           f"改为 {_unit(after, after.unit)}（{after.digits} 位）")
        identify("分析或比较策略", left["policy"], right["policy"])
        return "。".join(changes) + "。" if changes else "计算口径未变更。"
