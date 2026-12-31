"""Plan from sealed endpoint states, not from a query request or user-supplied numbers."""
from __future__ import annotations

from typing import Callable

from ..contracts import AnalysisOptions, Json, Refusal, condition, digest, exact, number, require
from ..tsm.capabilities import restriction
from ..tsm.evaluation import Model, additive, checked_unit, comparable_windows, delta_scale, delta_unit, ratio_of
from ..tsm.metrics import references
from ..v2_contracts import (
    EDITION_V3, AnalysisGoal, AnalysisPlanV3, BiTemporalEvidence, CompositeExecutionResultV3, DefinitionGraph,
    ExecutionRequestV2, ExecutionResultV2, MetricDagBundle, ObservationReuseRef, ReleaseWrapperV2,
)
from .axes import discover_axes
from .contributions import apply_display_mask, contributions, validate_partition
from .formula import formula, formula_v3, member_drilldown
from .planner import MethodRegistry, plan_analysis
from .requirements import execution_domain, execution_endpoint, requirements, same_execution_domain
from .search import search, search_v3
from .version import VersionEvidence, allocate_v2, restate_bitemporal

EDITION = "tae/1.0.0"
EDITION_V2 = "tae.graph/2.0.0"
EDITION_V2_2 = "tae.graph/2.2.0"
LABELS = {"actual": "实际变化", "target": "目标差额", "statistical": "相对统计基线",
          "forecast": "预测偏差", "scenario": "情景差额"}


def compare(m: Model, target: Json, reference: Json, *, bundle: MetricDagBundle | None = None) -> Json:
    require(reference and reference["kind"] in LABELS and target["kind"] == "actual", "reference_required",
            "实际观测必须搭配一个明确参照。")
    require(target["scope"] == reference["scope"] and target["release"] == reference["release"],
            "different_scope", "发布、授权范围或业务总体不同，请发起重述。")
    kind = reference["kind"]
    disclosure = {}
    if kind == "actual":
        a, b = target["window"], reference["window"]
        require(a["start"] != b["start"], "calendar_mismatch", "实际比较需要两个不同的业务窗口。")
        mode = m.policy.unequal_months
        unequal = a["days"] != b["days"]
        if unequal or mode == "daily_rate":
            require(comparable_windows(mode, a, b),
                    "calendar_mismatch", "不等长业务窗须获准按完整自然月或日均值比较。")
            require(all(type(w["days"]) is int and 0 < w["days"] <= 3660 for w in (a, b)),
                    "calendar_mismatch", "日均值需要有效的业务日数。")
            note = "按完整自然月比较，未折算天数" if mode == "calendar_month" else "两端分别按各自业务窗天数折算日均值"
            disclosure = {"unequal_months": mode, "note": f"{note}。参照期 {b['days']} 天，本期 {a['days']} 天。"}
        require(all(row["complete"] for ep in (target, reference) for row in ep["coverage"].values()),
                "incomplete", "有端点缺少期间覆盖依据。")
    else:
        require(reference["approval"]["kind"] == kind and all(
            reference["approval"]["period"][k] == target["window"][k] for k in ("start", "end")),
            "mismatched_approval", "批准记录的类型或期间不一致。")
    initial, current = (number(row["parent"]["value"]) for row in (reference, target))
    if disclosure.get("unequal_months") == "daily_rate":
        initial /= reference["window"]["days"]
        current /= target["window"]["days"]
    delta = (current - initial) * delta_scale(m)
    if m.policy.compare == "relative":
        require(initial > 0, "invalid_relative_base", "相对变化要求正的参照值。")
        delta = delta * 100 / initial
    identity = {"target": target["id"], "reference": reference["id"], "kind": kind,
                "quantity": m.policy.compare, "direction": "target_minus_reference", "scope": target["scope"],
                "release": target["release"], "unit": delta_unit(m, bundle=bundle), **disclosure}
    if disclosure.get("unequal_months") == "daily_rate" and m.policy.compare != "relative":
        identity["unit"] += "/天"
    sign = 1 if delta > 0 else -1 if delta < 0 else 0
    return {**identity, "id": digest(identity), "label": LABELS[kind], "base": exact(initial),
            "current": exact(current), "value": exact(delta), "change": sign,
            "favorability": sign * {"higher": 1, "lower": -1, "neutral": 0}[m.policy.direction],
            "method": "comparison/1"}


def claim(kind: str, scope: str, basis: list[str], payload: Json, *, limit: str = "") -> Json:
    material = {"kind": kind, "scope": scope, "basis": basis, "payload": payload, "limit": limit}
    return {"id": digest(material), **material, "status": "verified"}


def analyze(m: Model, options: AnalysisOptions, target: Json, reference: Json | None, *,
            disabled: tuple[str, ...] = (), reference_issue: Json | None = None,
            needs: list[Json], receipts: Json, rollups: Json, version: VersionEvidence | None = None,
            release: ReleaseWrapperV2 | None = None, grouped_c07: bool = False) -> Json:
    edition = EDITION
    if isinstance(m, DefinitionGraph):
        edition = EDITION_V2_2 if grouped_c07 else EDITION_V2
    checks, views, claims, failures = [], {}, [], {}
    comparison = None
    table = None
    for need in needs:
        op = need["operation"]
        issue = None
        actual = [target] + ([reference] if "reference" in receipts[op]["observed"] else [])
        try:
            if reason := restriction(m, op, disabled):
                raise Refusal("policy_disabled", reason)
            gap = receipts[op]["issue"]
            independent = op in ("C02", "C03") and "target" in receipts[op]["observed"]
            if gap and not independent:
                raise Refusal(gap["code"], gap["message"])
            if op == "C01":
                claims.append(claim("C01", target["scope"], [target["id"]],
                                    {"value": target["parent"]["value"], "unit": checked_unit(m),
                                     "window": target["window"]}))
            if op == "C02":
                for point in actual:
                    issue_data = point.get("partition_issue", {})
                    require(options.groups and point["groups"] == options.groups and point["cells"],
                            issue_data.get("code", "no_cells"), issue_data.get("message", "缺少所需粒度的完整分组。"))
                payload = {"groups": options.groups}
                if not options.display or options.display.include_hidden_summary:
                    payload["counts"] = [len(p["cells"]) for p in actual]
                claims.append(claim(op, target["scope"], [p["id"] for p in actual], payload,
                                    limit="分组展示不证明各组数值可以直接相加。"))
            if op == "C03":
                require(rollups, "no_rollup", "缺少所需分区或可合并状态。")
                for point in actual:
                    proof = rollups.get(point["id"], {})
                    problem = proof.get("issue", {})
                    require(proof.get("parent") == digest(point["parent"]) and proof.get("groups") == options.groups,
                            problem.get("code", "no_rollup"), problem.get("message", "未还原所选总体。"))
                claims.append(claim(op, target["scope"], [p["id"] for p in actual], {"rollups": rollups},
                                    limit="同一业务窗内合并基础状态，父值独立取自相同的有效事实。"))
            if gap:
                # Preserve independently proved target material while disclosing the missing side.
                raise Refusal(gap["code"], gap["message"])
            if op == "C04":
                if reference_issue:
                    raise Refusal(reference_issue["code"], reference_issue["message"])
                comparison = compare(m, target, reference)
                claims.append(claim("C04", comparison["id"], [target["id"], reference["id"]], comparison))
            if op in {"C05", "C06", "C07", "C08"}:
                require(comparison, "comparison_required", "比较未成立。")
                require(reference["kind"] == "actual", "scalar_reference", "该参照只有总值，未提供可核验的构成。")
                require(m.policy.compare != "relative", "relative_total_only", "相对变化暂只支持总差。")
                require(comparison.get("unequal_months") != "daily_rate", "daily_rate_total_only",
                        "日均比较不能使用未折算的月度构成。")
                require(target["parent"].get("states") and reference["parent"].get("states"),
                        "scalar_only", "只有精确标量，不能反推基础量。")
                if op == "C07":
                    result = formula(m, reference, target, options)
                    if (edition == EDITION_V2_2 and options.groups and "C02" not in failures
                            and all(additive(m, k) for k in m.operands)
                            and all(node.op != "metric_ref" for node in m.formulas.values())):
                        # D selects members, never formula players. Both views
                        # independently reconcile to the same unmasked parents.
                        drilldown = member_drilldown(m, reference, target, options)
                        result["drilldown"] = drilldown
                        for key in ("visible_net", "hidden_net", "hidden_count"):
                            if key in drilldown:
                                result[key] = drilldown[key]
                else:
                    require("C02" not in failures and options.groups and target["groups"] == options.groups,
                            "groups_required", "所选分组材料不足。")
                    ratio = op == "C06" or op == "C08" and bool(ratio_of(m))
                    require(ratio_of(m) if ratio else additive(m, m.output),
                            "method_ineligible", "该指标不适用所选方法。")
                    required_op = "C06" if ratio else "C05"
                    require(required_op in m.policy.allowed, "basis_not_allowed", "贡献基准未获授权。")
                    if table is None:
                        table = contributions(m, reference, target, ratio=ratio)
                    if op == "C08":
                        result = search(m, table, options.search, base=reference, target=target, display=options.display)
                    else:
                        result = apply_display_mask(table, options.display) if options.display else table
                if op != "C08":
                    require(result["delta"] == comparison["value"], "different_quantity", "计算量与比较差额不同。")
                view_id = digest([comparison["id"], op, result["method"], result])
                views[op] = {"id": view_id, "comparison_id": comparison["id"], **result}
                claims.append(claim(op, comparison["id"], [comparison["id"], view_id],
                                    {"method": result["method"], "unit": result["unit"],
                                     "total": result.get("total"), "totals": result.get("totals"),
                                     "view": view_id}, limit="联合群体可重叠，排名不表示因果。" if op == "C08"
                                    else "仅解释本视角的会计贡献，不能推定业务原因。"))
            if op == "C10" and isinstance(m, DefinitionGraph) and version is not None:
                require(release is not None and release.definition == m, "version_material", "缺少当前发布身份。")
                if reference is not None or "C04" in failures:
                    require(comparison, "comparison_required", "两端窗口或比较量未经核实，不能重述。")
                result = allocate_v2(version.previous, release, version.cells, version.mode)
                if comparison and version.mode == "restate":
                    require(result["restated"] == comparison["value"] and result["unit"] == comparison["unit"],
                            "different_quantity", "重述的比较量与同一参照不一致。")
                view_id = digest([target["id"], op, result])
                views[op] = {"id": view_id, **result}
                claims.append(claim(op, target["scope"], [target["id"], view_id],
                                    {"method": result["method"], "unit": result["unit"], "view": view_id,
                                     "total": result.get("restated", result.get("delta"))}))
            elif op in {"C09", "C10"}:
                raise Refusal("separate_action", "调查和跨版求值需在选定原件后独立发起。")
        except Refusal as exc:
            issue = exc
            failures[op] = exc.wire()
        checks.append(condition(op, issue.code if issue else "verified", "violated" if issue else "satisfied",
                                issue.message if issue else "已按原件核对。", stage="verify",
                                limit="不得出具本项结论" if issue else ""))
    # A C08-only request still needs the exact joint table to audit a later union.
    if "C08" in views and not options.display and not {"C06", "C05"} & views.keys():
        views["C08"]["basis_table"] = table
    required = [n["operation"] for n in needs if n["required"] and n["operation"] in failures]
    return {"edition": edition, "receipts": receipts, "options": options.wire(), "comparison": comparison, "needs": needs,
            "views": views, "claims": claims, "checks": checks, "missing": required,
            "status": "partial" if required else "complete"}


def analyze_v2(graph: DefinitionGraph | ReleaseWrapperV2, request: ExecutionRequestV2, target: ExecutionResultV2,
               reference: ExecutionResultV2 | None = None, *, options: AnalysisOptions | None = None,
               disabled: tuple[str, ...] = (), version: VersionEvidence | None = None,
               release: ReleaseWrapperV2 | None = None) -> Json:
    """Replay the original 2.0 view and claim digests, including grouped C07 queries."""
    return _analyze_graph(graph, request, target, reference, options=options, disabled=disabled,
                          version=version, release=release, grouped_c07=False)


def analyze_v2_2(graph: DefinitionGraph | ReleaseWrapperV2, request: ExecutionRequestV2, target: ExecutionResultV2,
                 reference: ExecutionResultV2 | None = None, *, options: AnalysisOptions | None = None,
                 disabled: tuple[str, ...] = (), version: VersionEvidence | None = None,
                 release: ReleaseWrapperV2 | None = None) -> Json:
    """Include the independently reconciled member breakdown in the 2.2 view digest."""
    return _analyze_graph(graph, request, target, reference, options=options, disabled=disabled,
                          version=version, release=release, grouped_c07=True)


def _analyze_graph(graph: DefinitionGraph | ReleaseWrapperV2, request: ExecutionRequestV2, target: ExecutionResultV2,
                   reference: ExecutionResultV2 | None, *, options: AnalysisOptions | None, disabled: tuple[str, ...],
                   version: VersionEvidence | None, release: ReleaseWrapperV2 | None, grouped_c07: bool) -> Json:
    """Discharge the analysis requirements against the two sealed V2 outputs."""
    if isinstance(graph, ReleaseWrapperV2):
        require(release is None or graph == release, "release_mismatch", "执行发布身份不一致。")
        release = graph
        graph = release.definition
    options = options or AnalysisOptions()
    require(not options.groups or options.groups == request.groups, "different_grain", "分析与执行的维度不同。")
    require(not options.display or not request.display or options.display == request.display,
            "different_display", "分析和执行的展示规则不同。")
    options = options.model_copy(update={"groups": request.groups, "display": request.display or options.display})
    if version is not None:
        require(release and isinstance(version.previous, ReleaseWrapperV2) and request.purpose == "restate",
                "version_material", "跨版分析须固定发布并获重述授权。")
        require(version.cells.get("11") == target, "diagonal_mismatch", "跨版求值的新口径本期原件不匹配。")
        version.bind_reference(release, request, reference)
    scope = execution_domain(target)
    points = {}
    rollups = {}
    for side, result, period in (("target", target, request.period),
                                 ("reference", reference, request.reference_period)):
        if result is None:
            continue
        require(period, "reference_required", "参照端点缺少获准业务窗。")
        require(result.assurance.achieved_level >= request.requested_assurance,
                "insufficient_assurance", "执行完整性未达到请求门槛。")
        point = execution_endpoint(graph, result, request.groups, request=request, side=side, release=release)
        point.update(release=request.release_id, scope=scope, window={**period.wire(), "days": period.days})
        points[side] = point
    if reference:
        same_execution_domain(reference, target)
    needs = requirements(graph, options, request.reference_period is not None, scope=scope,
                         actual_pair=request.reference_period is not None)
    receipts = {}
    for need in needs:
        observed, issue = {}, None
        for side in need["sides"]:
            point = points.get(side)
            if not point:
                issue = Refusal("missing_side", "缺少对照端点。").wire()
                break
            observed[side] = {"observation": point["id"], "parent": digest(point["parent"]),
                              "partition": digest(point["partition"]), "assurance": point["assurance"]}
            if need["operation"] == "C03":
                try:
                    validate_partition(graph, point, tuple(graph.operands))
                    rollups[point["id"]] = {"parent": digest(point["parent"]), "groups": request.groups}
                except Refusal as exc:
                    issue = exc.wire()
        receipts[need["operation"]] = {"need": digest(need), "observed": observed, "issue": issue}
    result = analyze(graph, options, points["target"], points.get("reference"), disabled=disabled,
                     needs=needs, receipts=receipts, rollups=rollups, version=version, release=release,
                     grouped_c07=grouped_c07)
    for statement in result["claims"]:
        evidence = receipts[statement["kind"]]["observed"]
        statement["payload"] = {**statement["payload"],
                                "assurance": {side: v["assurance"] for side, v in evidence.items()}}
        statement["id"] = digest({k: v for k, v in statement.items() if k not in ("id", "status")})
    return result


def _default_goal(request: ExecutionRequestV2, options: AnalysisOptions) -> AnalysisGoal:
    comparing = request.reference_period is not None
    operations = options.operations + options.preferred
    kind = "compare" if comparing else "read"
    if "C10" in operations:
        kind = "restate"
    elif comparing:
        if "C08" in operations:
            kind = "multi_dim_discover"
        elif {"C05", "C06"} & set(operations):
            kind = "locate_drivers"
        elif "C07" in operations:
            kind = "formula_decompose"
    preferred = [op for op in operations if op != "C07" or options.method == "auto"]
    if "C07" in operations and options.method != "auto":
        preferred.append(options.method)
    return AnalysisGoal(goal=kind, comparing=comparing, groups=request.groups, preferred_methods=preferred,
                        allow_auto_axis=bool(request.groups))


def _v3_points(graph, release, request, target, reference, bundle):
    points = {}
    raw = {}
    for side, result, period in (("target", target, request.period),
                                 ("reference", reference, request.reference_period)):
        if result is None:
            continue
        require(period, "reference_required", "参照端点缺少获准业务窗。")
        if isinstance(result, CompositeExecutionResultV3):
            require(result.dag == bundle, "release_mismatch", "两端复合指标依赖图不一致。")
            raw[side] = result.parent_result
        else:
            require(not references(graph), "unresolved_metric", "复合指标须提供完整的子发布执行证明。")
            raw[side] = result
        point = execution_endpoint(graph, result, request.groups, request=request, side=side, release=release)
        point.update(release=request.release_id, scope=execution_domain(raw[side]),
                     window={**period.wire(), "days": period.days})
        points[side] = point
    if reference is not None:
        same_execution_domain(raw["reference"], raw["target"])
    return points, raw["target"].replay_material


def _formula_view(graph, base, current, options, bundle, method, plan):
    result = formula_v3(graph, base, current, options, method=method, bundle=bundle)
    if not options.groups:
        return result
    selected = any(s.method_id == "member_drilldown" for s in plan.selected_steps)
    try:
        if not selected:
            reason = next((r for r in plan.rejected_methods if r.method_id == "member_drilldown"), None)
            raise Refusal(reason.code if reason else "plan_budget", reason.reason if reason else "分组分解超出规划预算。")
        for endpoint in base, current:
            if issue := endpoint.get("partition_issue"):
                raise Refusal(issue["code"], issue["message"])
        drilldown = member_drilldown(graph, base, current, options, bundle=bundle)
        result["drilldown"] = drilldown
        for key in ("visible_net", "hidden_net", "hidden_count"):
            if key in drilldown:
                result[key] = drilldown[key]
    except Refusal as exc:
        result["drilldown_issue"] = exc.wire()
    return result


def _verify_reuse(observations, points, material, request):
    """A preview's reuse list is a request. Only a verified endpoint can discharge it."""
    # _v3_points already established the common release, actor and pins.
    for obs in observations or ():
        point = points.get(obs.side)
        period = request.period if obs.side == "target" else request.reference_period
        require(point and point["id"] == obs.observation_id and point["groups"] == obs.groups
                and all(p["id"] != obs.observation_id for side, p in points.items() if side != obs.side)
                and point["partition"]["side"] == obs.side and period == obs.period and request.as_of == obs.as_of
                and material["release_fingerprint"] == obs.release_fingerprint
                and digest(material["source_pins"]) == obs.source_pins_digest
                and material["actor_domain"] == obs.actor_domain,
                "observation_mismatch", "复用观测的标识、端点或授权坐标与已核验原件不同。")


def analyze_v3(
    graph: DefinitionGraph | ReleaseWrapperV2, request: ExecutionRequestV2,
    target: ExecutionResultV2 | CompositeExecutionResultV3,
    reference: ExecutionResultV2 | CompositeExecutionResultV3 | None = None, *,
    goal: AnalysisGoal | None = None, plan: AnalysisPlanV3 | None = None,
    options: AnalysisOptions | None = None, disabled: tuple[str, ...] = (),
    release: ReleaseWrapperV2 | None = None, bundle: MetricDagBundle | None = None,
    existing_observations: list[ObservationReuseRef] | None = None,
    version: BiTemporalEvidence | None = None, cancellation_budget: int = 1,
) -> Json:
    """Execute only the selected methods on the exact endpoints that discharged the goal."""
    if isinstance(graph, ReleaseWrapperV2):
        require(release is None or graph == release, "release_mismatch", "执行发布身份不一致。")
        release, graph = graph, graph.definition
    if isinstance(target, CompositeExecutionResultV3):
        bundle = bundle or target.dag
        release = release or bundle.parent_release
    options = options or AnalysisOptions()
    require(not options.groups or options.groups == request.groups, "different_grain", "分析与执行的维度不同。")
    require(not options.display or not request.display or options.display == request.display,
            "different_display", "分析和执行的展示规则不同。")
    options = options.model_copy(update={"groups": request.groups, "display": request.display or options.display})
    points, material = _v3_points(graph, release, request, target, reference, bundle)
    current, base = points["target"], points.get("reference")
    if plan:
        require(goal is None or plan.goal == goal, "plan_mismatch", "分析目标与计划不一致。")
        goal = plan.goal
        if existing_observations is None:
            existing_observations = [o for s in plan.selected_steps for o in s.reused_observations]
    goal = goal or _default_goal(request, options)
    require(goal.comparing == (request.reference_period is not None)
            and (not goal.groups or goal.groups == request.groups), "plan_mismatch", "分析目标与请求坐标不同。")
    if not plan and request.groups and not goal.groups:
        goal = goal.model_copy(update={"groups": request.groups})
    if not plan and options.method != "auto" and goal.goal in ("locate_drivers", "formula_decompose"):
        preferences = list(dict.fromkeys([options.method, *goal.preferred_methods]))
        goal = goal.model_copy(update={"preferred_methods": preferences})
    _verify_reuse(existing_observations, points, material, request)
    expected = plan_analysis(
        graph, goal, release_fingerprint=material["release_fingerprint"], actor_domain=material["actor_domain"],
        source_pins_digest=digest(material["source_pins"]), period=request.period,
        reference_period=request.reference_period, as_of=request.as_of, disabled=disabled,
        existing_observations=existing_observations, bundle=bundle, players=options.players,
    )
    require(plan is None or plan == expected, "plan_mismatch", "所选方法、预算或执行坐标与已核对的计划不同。")
    require(not plan or all(step.groups == request.groups for step in plan.selected_steps),
            "different_grain", "计划所需的分组与执行原件不同。")
    plan = expected
    axes = discover_axes(graph, bundle=bundle)
    specs = {s.method_id: s for s in MethodRegistry().list_methods()}
    claims, checks, missing, views, receipts = [], [], [], {}, {}
    comparison = table = None
    # Retain explicit requirements even if the planner rejected the method.
    drilldown_required = bool({"member_drilldown", "C07.member_drilldown"}.intersection(goal.preferred_methods))
    for step in plan.selected_steps:
        op = step.operation
        if step.method_id == "member_drilldown":
            # The parent and its optional drilldown share one view digest.
            drilldown_required = step.required
            continue
        observed = {side: {"observation": p["id"], "parent": digest(p["parent"]),
                           "partition": digest(p["partition"]), "assurance": p["assurance"]}
                    for side, p in points.items() if side in step.sides}
        receipt = {"need": digest(step.wire()), "observed": observed, "issue": None}
        receipts[op] = receipt
        try:
            if reason := restriction(graph, op, disabled, bundle=bundle):
                raise Refusal("policy_disabled", reason)
            if op not in ("C01", "C10"):
                require(set(observed) == set(step.sides), "missing_side", "缺少对照端点。")
            scope = current["scope"]
            basis = [p["observation"] for p in observed.values()]
            if op == "C01":
                payload = {"value": current["parent"]["value"], "unit": checked_unit(graph, bundle=bundle),
                           "window": current["window"]}
                basis = [current["id"]]
            elif op in ("C02", "C03"):
                require(step.groups == request.groups, "different_grain", "尚未取得规划所需的完整分组。")
                payload = {"groups": step.groups}
                for point in points.values():
                    issue = point.get("partition_issue", {})
                    require(point["cells"], issue.get("code", "no_cells"), issue.get("message", "缺少完整分区。"))
                    if op == "C03":
                        validate_partition(graph, point, tuple(graph.operands), bundle=bundle)
                if not options.display or options.display.include_hidden_summary:
                    payload["counts"] = [len(p["cells"]) for p in points.values()]
            elif op == "C04":
                comparison = compare(graph, current, base, bundle=bundle)
                payload, scope = comparison, comparison["id"]
            else:
                if op == "C10":
                    require(isinstance(version, BiTemporalEvidence) and release == version.current_release
                            and version.cell_11 == target and request.purpose == "restate",
                            "version_material", "缺少与本次执行一致的双时间重述证明。")
                    allocation = restate_bitemporal(version)
                    require(allocation.status == "verified", "insufficient_evidence", "重述证据不完整。")
                    result = allocation.wire()
                else:
                    require(comparison and base, "comparison_required", "比较未成立。")
                    scope, basis = comparison["id"], [comparison["id"]]
                    if op == "C07":
                        result = _formula_view(graph, base, current, options, bundle, step.method_id, plan)
                    else:
                        require("C02" in receipts and not receipts["C02"]["issue"] and step.groups == request.groups,
                                "groups_required", "缺少规划所需的已证分组。")
                        if op == "C08":
                            require(table, "no_basis", "缺少已核对的全量联合格。")
                            result = search_v3(graph, table, options.search, base=base, target=current,
                                               display=options.display, cancellation_budget=cancellation_budget,
                                               bundle=bundle).wire()
                        else:
                            full = contributions(graph, base, current, ratio=op == "C06", bundle=bundle)
                            require(full["delta"] == comparison["value"], "different_quantity", "贡献与比较量不一致。")
                            table = full
                            result = apply_display_mask(full, options.display) if options.display else full
                    if op != "C08":
                        require(result["delta"] == comparison["value"], "different_quantity", "贡献与比较量不一致。")
                view_id = digest([EDITION_V3, plan.plan_id, scope, op, result])
                views[op] = {"id": view_id, "comparison_id": scope, **result}
                basis.append(view_id)
                payload = {"view": view_id, "method": result["method"], "unit": result["unit"],
                           "total": result.get("total", result.get("total_delta"))}
            payload = {**payload, "assurance": {side: v["assurance"] for side, v in observed.items()}}
            claims.append(claim(op, scope, basis, payload, limit=specs[step.method_id].non_causal_limit))
            checks.append(condition(op, "verified", "satisfied", "已核对获准执行材料。", stage="verify"))
        except Refusal as exc:
            receipt["issue"] = exc.wire()
            if step.required:
                missing.append(op)
            checks.append(condition(op, exc.code, "violated", exc.message, stage="verify", limit="不得出具本项结论"))
    if drilldown_required and "drilldown" not in views.get("C07", {}):
        issue = views.get("C07", {}).get("drilldown_issue")
        reason = next((r for r in plan.rejected_methods if r.method_id == "member_drilldown"), None)
        if not issue:
            issue = Refusal(reason.code if reason else "missing_prerequisite",
                            reason.reason if reason else "未能核验所需的公式成员分解。").wire()
        missing.append("member_drilldown")
        checks.append(condition("C07", issue["code"], "violated", issue["message"], subject="member_drilldown",
                                stage="verify", limit="不得出具成员分解结论"))
    requested = set(options.operations) | {"C01"}
    if goal.groups:
        requested.add("C02")
    if goal.comparing:
        requested.add("C04")
    required = {"formula_decompose": "C07", "multi_dim_discover": "C08", "restate": "C10"}
    if goal.goal in required:
        requested.add(required[goal.goal])
    if goal.goal == "locate_drivers" and not views.keys() & {"C05", "C06", "C07"}:
        requested.add("C06" if ratio_of(graph, bundle=bundle) else "C05")
    for op in sorted(requested - receipts.keys()):
        reason = next((r for r in plan.rejected_methods if r.operation == op), None)
        missing.append(op)
        checks.append(condition(op, reason.code if reason else "plan_budget", "violated",
                                reason.reason if reason else "所需方法未在预算内完成。"))
    return {"edition": EDITION_V3, "plan": plan.wire(), "axis_discovery": axes.wire(), "options": options.wire(),
            "receipts": receipts, "needs": [s.wire() for s in plan.selected_steps], "comparison": comparison,
            "views": views, "claims": claims, "checks": checks, "missing": missing,
            "status": "partial" if missing or not plan.complete else "complete"}


# Replay must select the exact registered edition. Never fall back to the active method.
METHODS: dict[str, Callable] = {EDITION: analyze, EDITION_V2: analyze_v2, EDITION_V2_2: analyze_v2_2,
                                EDITION_V3: analyze_v3}
