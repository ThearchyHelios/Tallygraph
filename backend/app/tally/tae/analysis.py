"""Plan from sealed endpoint states, not from a query request or user-supplied numbers."""
from __future__ import annotations

from typing import Callable

from ..contracts import AnalysisOptions, Json, Refusal, condition, digest, exact, number, require
from ..tsm.capabilities import restriction
from ..tsm.evaluation import Model, additive, checked_unit, comparable_windows, delta_scale, delta_unit, ratio_of
from ..v2_contracts import DefinitionGraph, ExecutionRequestV2, ExecutionResultV2, ReleaseWrapperV2
from .contributions import apply_display_mask, contributions, validate_partition
from .formula import formula, member_drilldown
from .requirements import execution_domain, execution_endpoint, requirements, same_execution_domain
from .search import search
from .version import VersionEvidence, allocate_v2

EDITION = "tae/1.0.0"
EDITION_V2 = "tae.graph/2.0.0"
EDITION_V2_2 = "tae.graph/2.2.0"
LABELS = {"actual": "实际变化", "target": "目标差额", "statistical": "相对统计基线",
          "forecast": "预测偏差", "scenario": "情景差额"}


def compare(m: Model, target: Json, reference: Json) -> Json:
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
                "release": target["release"], "unit": delta_unit(m), **disclosure}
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


# Replay must select the exact registered edition. Never fall back to the active method.
METHODS: dict[str, Callable] = {EDITION: analyze, EDITION_V2: analyze_v2, EDITION_V2_2: analyze_v2_2}
