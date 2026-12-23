"""Deterministic execution of business-authored plans over governed metrics.

Nodes only select published identifiers. Text from documents, the assistant and
manual edits is never parsed as a data query or an expression.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import logging

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
import sqlglot
from sqlglot import exp

from app.api import deps
from app.data.engine import QueryLimits, masked_columns, run_query
from app.data.entities import list_entities
from app.data.names import name_key
from app.data.request_budget import SourceRequestLimitExceeded
from app.data.semantic_metrics import _normalize_metric_payload, compile_metric_sql, confirmed_metric_links
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.monitoring.budget import DiagnosisLedger
from app.monitoring.diagnose import authorize_diagnosis_access
from app.monitoring.drilldown import check_factor_links_applicable_scope
from app.monitoring.plan_math import PlanIssue, Reading, check_formula, closes, formula_result, number
from app.monitoring.plan_types import PlanDocument, PlanNode
from app.monitoring.reconcile import reconcile_metric_periods
from app.monitoring.subjects import parent_dims_for_metric, resolve_canonical_object_scope
from app.monitoring.watch_context import published_watch_context
from app.semantics.windows import period_days

log = logging.getLogger(__name__)
_MAX_GROUPS = 200


@dataclass
class _Bound:
    root: SemanticMetric
    source: DataSource
    metrics: dict[str, SemanticMetric]
    steps: list[tuple[PlanNode, str]]

    @property
    def grain(self):
        return self.root.default_time_grain


def _dimension(metric, key):
    return next((d for d in metric.dimensions if d.get("key") == key), None)


def _steps(document: PlanDocument, root: str, metrics, masked):
    """Keep author order among siblings, even after moving a parent in the editor."""
    if not document.nodes:
        raise PlanIssue("请添加至少一个分析步骤。")
    resolved = {}
    focuses = {"": {root}}
    ancestry = {}
    pending = list(document.nodes)
    while pending:
        node = next(n for n in pending if not n.parent_id or n.parent_id in resolved)
        pending.remove(node)
        key = node.metric_key or resolved.get(node.parent_id, root)
        if key not in focuses[node.parent_id]:
            raise PlanIssue(f"「{node.label}」请沿用上级指标，或选择上级的构成项或证据指标。")
        focus = metrics[key]
        focuses[node.id] = {key}
        ancestors = ancestry.get(node.parent_id, set())
        if node.kind == "formula":
            check_formula(node.operation, focus, [metrics[k] for k in node.operands])
            focuses[node.id].update(node.operands)
            if ancestors.intersection(node.operands) or key in ancestors:
                raise PlanIssue(f"「{node.label}」的公式循环引用了上级指标。")
        elif node.kind == "dimension":
            dim = _dimension(focus, node.dimension)
            if not dim or not dim.get("column") or dim.get("contribution_only"):
                raise PlanIssue(f"「{node.label}」需要一个可单独分组的业务维度。")
            if name_key(dim["column"].split(".")[-1]) in masked:
                raise PlanIssue(f"「{node.label}」选择的维度已被遮罩，请更换维度。")
        elif node.kind == "hypothesis" and key == node.evidence_key:
            raise PlanIssue("不能用指标本身作为原因的证据，请另选证据指标或保留人工核实。")
        elif node.evidence_key:
            focuses[node.id].add(node.evidence_key)
        resolved[node.id] = key
        ancestry[node.id] = (ancestors | {key}) if node.kind == "formula" else ancestors
        yield node, key


async def _bind(session, metric_key, draft, principal):
    try:
        document = PlanDocument.model_validate(draft)
    except ValidationError:
        raise PlanIssue("请检查分析步骤的名称、层级、条件和引用。") from None
    keys = document.references(metric_key)
    metrics = {m.key: m for m in await session.scalars(
        select(SemanticMetric).where(SemanticMetric.key.in_(keys)).execution_options(populate_existing=True)
    )}
    root = metrics.get(metric_key)
    if root is None:
        raise PlanIssue("未找到主指标，请重新选择。")
    await authorize_diagnosis_access(session, metric=root, principal=principal)
    source = await session.get(DataSource, root.source_id, populate_existing=True)
    if not source or not source.enabled:
        raise PlanIssue("当前数据源不可用，请检查连接。")
    if any(k not in metrics or metrics[k].status != "enabled" or metrics[k].source_id != root.source_id for k in keys):
        raise PlanIssue("指标已停用、不可访问或与主指标不属于同一数据源，请重新选择。")
    if any(not m.date_column or m.default_time_grain != root.default_time_grain for m in metrics.values()):
        raise PlanIssue("各指标需指定业务日期，并与主指标的统计周期一致。")
    if root.default_time_grain not in ("day", "week", "month"):
        raise PlanIssue("请选择按日、周或月统计的主指标。")
    masked = {name_key(c) for c in masked_columns(source.options)}
    steps = list(_steps(document, metric_key, metrics, masked))
    # Re-check actual definitions (including inactive conditional paths) with
    # the same catalog and column policy as the metric editor. Never dispatch a
    # source query just to check a branch whose trigger did not fire.
    for metric in metrics.values():
        try:
            await _normalize_metric_payload(session, {"links": []}, existing=metric)
        except (LookupError, ValueError):
            raise PlanIssue(f"「{metric.name}」的来源字段已变化、不可用或已被遮罩，请重新核对指标。") from None
    return _Bound(root, source, metrics, steps)


async def validate_plan(session: AsyncSession, *, metric_key: str, draft: dict, principal) -> list[str]:
    """A binding check alone never authorizes publication. A successful trial is also required."""
    try:
        await _bind(session, metric_key, draft, principal)
    except PlanIssue as exc:
        return [str(exc)]
    except PermissionError:
        return ["当前身份无权读取这些指标。"]
    return []


def _additive(metric, context) -> bool:
    spec = context.get("reconcile_spec") or {}
    if spec:
        return (spec.get("measure") or {}).get("kind") in ("sum", "count")
    if metric.calc_mode != "expression":
        return False
    # Treat only a standalone SUM or COUNT as additive. A division can
    # also start with SUM(...), and DISTINCT counts may overlap.
    try:
        expression = sqlglot.parse_one(metric.sql_expression)
    except sqlglot.errors.SqlglotError:
        return False
    return isinstance(expression, (exp.Sum, exp.Count)) and expression.find(exp.Distinct) is None


def _test(delta, direction: str, threshold: float = 0) -> bool:
    if direction == "always":
        return True
    if not delta or abs(delta) < number(threshold):
        return False
    return direction == "any" or (direction == "drop" and delta < 0) or (direction == "rise" and delta > 0)


class _Execution:
    """The read cache is local to one period pair, one principal and one scope."""
    def __init__(self, session, bound: _Bound, periods, scope, entities, ledger):
        self.session = session
        self.plan = bound
        self.periods = periods
        self.scope = scope
        self.entities = entities
        self.ledger = ledger
        self.values: dict[str, Reading] = {}
        self.contexts: dict[str, dict] = {}
        self.evidence: dict[str, dict] = {}
        self.groupings: dict[tuple[str, str], dict] = {}

    async def read(self, key: str) -> Reading:
        if key in self.values:
            return self.values[key]
        metric = self.plan.metrics[key]
        context = self.contexts[key] = await published_watch_context(self.session, metric)
        if key != self.plan.root.key:
            root = self.contexts[self.plan.root.key]
            if (context.get("timezone", "Asia/Shanghai") != root.get("timezone", "Asia/Shanghai")
                    or context.get("rule", {}).get("business_day_cutoff_hour", 0)
                    != root.get("rule", {}).get("business_day_cutoff_hour", 0)):
                raise PlanIssue(f"「{metric.name}」的时区或切日时间与主指标不同，请先统一统计期间。")
        # The watch's outer ledger.run already guards every source dispatch
        # and the deadline. Only real reconciliation is prerequisite work.
        reconcile_stage = self.ledger if context.get("reconcile_spec") else None
        if reconcile_stage:
            previous = reconcile_stage.stage
            reconcile_stage.enter_stage("reconciliation")
        try:
            result = await reconcile_metric_periods(
                self.session, metric=metric, source=self.plan.source, scope=self.scope,
                base_period=self.periods[0], target_period=self.periods[1],
                time_grain=self.plan.grain, entities=self.entities,
                timezone_name=context.get("timezone") or "Asia/Shanghai",
                reconcile_spec=context.get("reconcile_spec"), calendar_tags=context.get("calendar_tags"),
            )
        finally:
            if reconcile_stage:
                reconcile_stage.stage = previous
        if result.blocks_attribution:
            if any(b.code == "no_data" for b in result.blockers):
                raise PlanIssue(f"「{metric.name}」缺少有效的基期或目标期数据，请检查日期、对象及分母。")
            raise PlanIssue(f"「{metric.name}」两期可比性或独立复算未通过，请先检查该指标。")
        reading = Reading(key, metric.name, metric.unit, number(result.base.value), number(result.target.value))
        self.evidence[key] = {
            **reading.values(), "definition_hash": result.definition_snapshot.definition_hash,
            "version": metric.version, "trust_level": result.trust_level,
        }
        self.values[key] = reading
        return reading

    async def groups(self, reading: Reading, dimension: str) -> dict:
        if dimension in self.scope:
            raise PlanIssue("该维度已固定为单一对象，请改用其他维度或扩大检查范围。")
        metric = self.plan.metrics[reading.key]
        # Preserve composite identity. A member code can recur under multiple parents.
        parents = parent_dims_for_metric(metric, dimension)
        group_keys = [k for k in parents if k not in self.scope] + [dimension]
        grouped = []
        for period in self.periods:
            first, last = period_days(period, self.plan.grain)
            sql, _ = compile_metric_sql(
                metric, source=self.plan.source, entities=self.entities, filters=self.scope,
                group_by_date=True, time_grain=self.plan.grain, group_by=group_keys,
                date_from=first.isoformat(), date_to=last.isoformat(), limit=_MAX_GROUPS + 1,
            )
            rows = await run_query(self.plan.source, sql, limits=QueryLimits(timeout_seconds=12, max_rows=_MAX_GROUPS))
            if rows.truncated:
                raise PlanIssue("分组过多，无法核对完整结果。请缩小检查范围。")
            by_member = {}
            for row in rows.rows:
                if (len(row) != len(group_keys) + 2 or str(row[0]) != period
                        or any(x is None or not str(x).strip() for x in row[1:-1])):
                    raise PlanIssue("期间或分组标识缺失，请检查业务维度。")
                member = tuple(map(str, row[1:-1]))
                if member in by_member:
                    raise PlanIssue("同一对象在同一期有多个分组结果，请检查统计层级。")
                by_member[member] = number(row[-1])
            if not by_member:
                raise PlanIssue("没有可核对的分组明细。")
            grouped.append(by_member)
        base, target = grouped
        additive = _additive(metric, self.contexts[reading.key])
        if additive and (not closes(reading.base, sum(base.values())) or not closes(reading.target, sum(target.values()))):
            raise PlanIssue("分组合计与指标读数不一致，已停止计算贡献。")
        # Do not assume a missing member was zero for that period.
        matched = base.keys() == target.keys()
        closed = additive and matched
        items = []
        for member in sorted(base.keys() | target.keys()):
            a, b = base.get(member), target.get(member)
            delta = float(b - a) if a is not None and b is not None else None
            items.append({"member": " / ".join(member), "scope": {**self.scope, **dict(zip(group_keys, member))},
                          "base_value": float(a) if a is not None else None, "target_value": float(b) if b is not None else None,
                          "delta": delta, "contribution": delta if closed else None})
        items.sort(key=lambda item: abs(item["delta"] or 0), reverse=True)

        def value(item):
            return "缺数" if item is None else f"{item:g}{metric.unit}"

        details = [f"{row['member']}　{value(row['base_value'])} → {value(row['target_value'])}" +
                   (f"，贡献 {row['contribution']:+g} {reading.delta_unit}" if closed else "") for row in items[:10]]
        if len(items) > 10:
            details.append(f"共 {len(items)} 组，展示变化最大的 10 组。")
        summary = "分组合计与两期读数一致，不同维度之间不能相加。" if closed else (
            "部分对象缺少一期记录，未将缺失值视作零。" if not matched else "已按组重算，两期分组值仅供比较，不能直接相加。")
        return {"status": "verified" if matched else "pending", "summary": summary, "details": details,
                "dimension": dimension, "slices": items, "closure_verified": closed}

    async def step(self, node: PlanNode, key: str):
        focus = await self.read(key)
        if not _test(focus.delta, node.condition, node.threshold):
            return {"status": "skipped", "summary": f"「{focus.name}」变化 {focus.delta:+g} {focus.delta_unit}，未达到触发条件。"}
        if node.kind == "formula":
            links = [link for link in confirmed_metric_links(self.plan.metrics[key], kind="factor")
                     if link.get("target_metric_key") in node.operands]
            if links and not check_factor_links_applicable_scope(links, self.scope)[0]:
                raise PlanIssue("当前对象超出了构成指标的已核验范围，请重新选择。")
            return formula_result(node.operation, focus, [await self.read(k) for k in node.operands])
        if node.kind == "dimension":
            group = key, node.dimension
            if group not in self.groupings:
                self.groupings[group] = await self.groups(focus, node.dimension)
            return self.groupings[group]
        details = []
        if not node.evidence_key:
            return {"status": "pending", "summary": "尚未绑定证据指标，需要业务人员补充核实。",
                    "details": details, "signal": "unknown"}
        evidence = await self.read(node.evidence_key)
        explicit = node.evidence_direction != "any"
        supports = _test(evidence.delta, node.evidence_direction)
        summary = ("证据指标符合预期方向。" if supports else "证据指标未按预期变化，存在反例。") if explicit else "已读取同期证据。"
        details.insert(0, f"{evidence.name}　{evidence.base:g} → {evidence.target:g} {evidence.unit}")
        return {"status": "pending", "summary": summary + "同期变化无法证明先后顺序及因果，需人工复核。",
                "signal": ("supports" if supports else "opposes") if explicit else "observed",
                "evidence_key": node.evidence_key, "details": details}


async def _check_scope(bound, scope, entities):
    if not scope:
        return
    if not isinstance(scope, dict) or any(not isinstance(v, (str, int, float)) or not str(v).strip()
                                          for v in scope.values()):
        raise PlanIssue("请给每个筛选项选择一个有效业务对象。")
    for key in scope:
        root_dim = _dimension(bound.root, key)
        for metric in bound.metrics.values():
            dim = _dimension(metric, key)
            if (not root_dim or not dim or dim.get("contribution_only")
                    or (dim.get("entity_key") or "") != (root_dim.get("entity_key") or "")):
                raise PlanIssue(f"「{metric.name}」无法使用同一业务对象筛选，请核对各指标的范围。")
    if any(set(parent_dims_for_metric(bound.root, key)) - scope.keys() for key in scope):
        _, ambiguous = await resolve_canonical_object_scope(
            metric=bound.root, source=bound.source, scope=scope, entities=entities)
        if ambiguous:
            raise PlanIssue("同名对象位于多个上级范围，请补充上级对象后再检查。")


def _match_report(report, root, reading, periods, scope, definition):
    """The watch evidence describes one pair, scope and revision, rounded to 4 places."""
    if (report.get("status") != "completed" or str(report.get("trust_level", "")).startswith("blocked")
            or report.get("metric_key") != root.key or report.get("scope") != scope
            or report.get("base_period") != periods[0] or report.get("target_period") != periods[1]
            or report.get("time_grain") != root.default_time_grain
            or report.get("metric_version") != root.version
            or report.get("definition_hash") != definition
            or report.get("unit") != root.unit):
        raise PlanIssue("监控报告与本次指标、范围、版本或期间不符，请重新核对。")
    for observed, field in [(reading.base, "base_value"), (reading.target, "target_value")]:
        if abs(observed - number(report.get(field))) > Decimal("0.00005001"):
            raise PlanIssue("本次重读与监控报告的数值不同，请复核来源后重试。")


def _failure(exc):
    if isinstance(exc, SourceRequestLimitExceeded):
        return "本次核对已达到查询预算，请缩小检查范围或减少分析步骤。"
    if isinstance(exc, PlanIssue):
        return str(exc)
    if isinstance(exc, PermissionError):
        return "当前身份无权读取这些指标。"
    log.warning("Unable to resolve attribution inputs (%s)", type(exc).__name__)
    return "未能读取完整数据，请检查指标的日期、字段、数据权限和来源连接。"


async def evaluate_plan(
    session: AsyncSession, *, metric_key: str, draft: dict, base_period: str, target_period: str,
    scope: dict, principal, report: dict | None = None, ledger: DiagnosisLedger | None = None,
) -> dict:
    """Replay one historical pair or execute one watch-bound version, without mutations."""
    periods = (base_period, target_period)
    out = dict(status="blocked", base_period=base_period, target_period=target_period,
               base_value=None, target_value=None, unit="", issues=[], results=[])
    # Direct reads and independent recomputation both consult the current RLS principal.
    token = deps.set_principal(principal)
    try:
        bound = await _bind(session, metric_key, draft, principal)
        out["unit"] = bound.root.unit
        try:
            first, second = (period_days(p, bound.grain)[0] for p in periods)
            length = 7 if bound.grain == "month" else 10
            if first >= second or any(d.isoformat()[:length] != p for d, p in zip((first, second), periods)):
                raise ValueError
        except (ValueError, TypeError, OverflowError):
            raise PlanIssue("请按指标周期填写先后有序的两期，周统计需填周一，月统计需填年月。") from None
        entities = await list_entities(session)
        await _check_scope(bound, scope, entities)
        execution = _Execution(session, bound, periods, scope, entities, ledger)
        root = await execution.read(metric_key)
        if report is not None:
            _match_report(report, bound.root, root, periods, scope, execution.evidence[metric_key]["definition_hash"])
        out.update(base_value=float(root.base), target_value=float(root.target), evidence=execution.evidence,
                   trust_level=execution.evidence[metric_key]["trust_level"])
        statuses = {}
        for node, focus in bound.steps:
            if statuses.get(node.parent_id) in ("blocked", "skipped"):
                result = {"status": "skipped", "summary": "上级步骤未执行或未通过，本步骤跳过。"}
            else:
                try:
                    result = await execution.step(node, focus)
                except SourceRequestLimitExceeded:
                    raise
                except Exception as exc:
                    result = {"status": "blocked", "summary": _failure(exc)}
                    out["issues"].append(f"「{node.label}」{result['summary']}")
            if node.countercheck and result["status"] in ("verified", "pending"):
                # Reused dimension readings must not inherit another step's review note.
                result = {**result, "details": [*result.get("details", []), f"人工排查反例　{node.countercheck}"]}
            statuses[node.id] = result["status"]
            out["results"].append(dict(id=node.id, label=node.label, kind=node.kind,
                                       metric_key=focus, parent_id=node.parent_id, **result))
        if not out["issues"]:
            out["status"] = "passed"
    except Exception as exc:
        out["issues"].append(_failure(exc))
    finally:
        deps.reset_principal(token)
    return out
