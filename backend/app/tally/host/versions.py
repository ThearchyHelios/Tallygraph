"""Approved rule replay on retained primitive facts in a certified common domain."""
from __future__ import annotations

from datetime import UTC
from fractions import Fraction
from typing import Literal

from pydantic import Field, model_validator

from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal
from app.db.base import new_id, utcnow
from app.db.models_tally import TallyAction

from .. import editions
from ..contracts import Contract, Json, Key, Member, Period, Refusal, digest, exact, number, require
from ..tae import version
from ..tse import assurance, composite, executor_v2, planning
from ..tsm.evaluation import delta_scale, delta_unit
from ..tsm.identity import executable_identity, version_domain
from ..tsm.metrics import references
from ..v2_contracts import (BiTemporalAttributionResult, BiTemporalEvidence, BiTemporalMode, ExecutionRequestV2,
                            ExecutionResultV2, PredicateExpr)
from ..tae.version import allocate
from ..tse.aggregate import aggregate
from ..tse.planning import scope
from ..tsm.binding import Tables
from . import access, actions, records, service
from .access import KnowledgeInstant, Release, authorize, identity
from .service import check_enabled


class VersionRequest(Contract):
    old: Member
    new: Member
    mode: Literal["restate", "ordered", "symmetric"]


def common_domain(rel: Release, body: Json) -> Json:
    d = rel.d
    path = next(p for p in d.binding.implementations if p.key == body["path"])
    require(isinstance(path, Tables), "scalar_rules", "固定标量缺少交叉求值所需的基础量。")
    model = d.model.wire()
    # In 1.0 only formula revisions may vary on the rule axis. Changing population,
    # mappings, units or calendar needs fresh, separately authorized source reads.
    return {"space": d.binding.space_id, "object": d.model.object_id, "binding": d.binding.key,
            "model": {k: model[k] for k in ("unit", "format", "population", "facts", "dimensions", "measures")},
            "compare": model["policy"]["compare"], "float": d.model.policy.allow_binary_float,
            "calendar": d.binding.calendar.wire(),
            "physical": {name: link.model_dump(mode="json", exclude={"snapshot_id"})
                         for name, link in path.facts.items()},
            "scope": body["endpoint"]["window"]["days"],
            "access": {k: v["domain"] for k, v in body["vector"].items()},
            "filters": sorted((item["dimension"], item["op"], sorted(item["members"]))
                              for item in body["request"]["filters"])}


async def evaluate(s: AsyncSession, p: Principal, q: VersionRequest, *, replay: bool = False) -> tuple[Release, Json]:
    sources, releases, facts = [], [], []
    for uid in (q.old, q.new):
        graph = await records.load(s, p, uid)
        row = graph[uid]
        require(row.kind == "observation" and (replay or row.actor_id == identity(p)),
                "wrong_coordinate", "请选择两次实际观测的精确坐标。")
        require(replay or not any(n["kind"] != "reviewed" for n in await records.notices(s, graph)),
                "withdrawn", "不能基于已被撤回或更正的观测分配。")
        rel = await authorize(s, p, row.release_id, historical=replay, purpose="restate")
        if not replay:
            check_enabled(rel, {"C10"})
            require("C10" in rel.d.model.policy.allowed, "not_approved", "该版本未获准执行跨版对照。")
        sources.append(row)
        releases.append(rel)
        facts.append((await records.materials(s, row))["facts"])
    old, new = releases
    require(old.row.id != new.row.id and common_domain(old, sources[0].body) == common_domain(new, sources[1].body),
            "no_common_domain", "缺少两端共同的事实、角色、日历或可见范围，不能交叉应用公式。")
    axes = {"restate": ["10", "11"], "ordered": ["00", "01", "11"],
            "symmetric": ["00", "01", "10", "11"]}[q.mode]
    cells = {}
    for key in axes:
        i, j = map(int, key)
        source = sources[j]
        endpoint = source.body["endpoint"]
        material = aggregate(releases[i].d.model, facts[j], endpoint["window"], [])
        if i == j:
            require(material["parent"] == endpoint["parent"], "diagonal_mismatch", "输入无法还原原报。")
        cells[key] = {"rules": releases[i].row.id, "input": source.id, "window": endpoint["window"],
                      "value": material["parent"]["value"], "formula": material["parent"]["formula"],
                      "evidence": source.body["material_hash"]}
    return new, allocate(new.d.model, cells, q.mode)


async def run(s: AsyncSession, p: Principal, q: VersionRequest, key: str) -> str:
    intent = digest(q.wire())
    if prior := await actions.existing(s, p, "version", key, intent):
        return prior
    rel, result = await evaluate(s, p, q)
    action = await actions.reserve(s, p, rel, kind="version", purpose="restate", key=key, intent=intent,
                                   vector={}, budget={"queries": 0, "evaluations": len(result["cells"])})
    async with actions.dispatch(s, p, action) as work:
        record = actions.seal(s, p, rel, action, kind="version", parents=[q.old, q.new],
                              body={"request": q.wire(), "version_analysis": result})
        work.finish(record, queries=0, evaluations=len(result["cells"]))
    return record.id


async def verify(s: AsyncSession, p: Principal, uid: str) -> Json:
    row = (await records.load(s, p, uid))[uid]
    require(row.kind == "version", "wrong_type", "请选择跨版分析。")
    if row.body.get("bitemporal"):
        return await verify_bitemporal(s, p, row)
    editions.check(row.body)
    _, result = await evaluate(s, p, VersionRequest.model_validate(row.body["request"]), replay=True)
    require(result == row.body["version_analysis"], "changed_result", "原始交叉求值结果无法还原。")
    return {"id": uid, "verified": True, "edition": result["method"], "scope": "common_domain",
            "method_fingerprint": row.body["method_manifest"]["fingerprint"],
            "checks": ["identity", "common_domain", "inputs", "rules", "values"]}


class BiTemporalRequest(Contract):
    original_release_id: Member
    current_release_id: Member
    period: Period
    as_of_before: KnowledgeInstant
    as_of_after: KnowledgeInstant
    mode: BiTemporalMode = "ordered_data_first"
    groups: list[Key] = Field(default_factory=list, max_length=8)
    scope_filters: PredicateExpr | None = None
    key: Member | None = None

    @model_validator(mode="after")
    def ordered(self):
        if self.as_of_before.astimezone(UTC) > self.as_of_after.astimezone(UTC):
            raise ValueError("原报知识时点不得晚于重述时点。")
        return self


def _insufficient(q, *items):
    return BiTemporalAttributionResult(status="insufficient_evidence", method=f"bitemporal.{q.mode}/1",
                                      period=q.period, as_of_before=q.as_of_before, as_of_after=q.as_of_after,
                                      uncertain_items=list(items))


def _coordinates(q):
    """Alias identical rule/instant pairs; never read a duplicate diagonal twice."""
    slots = {"ordered_data_first": ("00", "01", "11"), "ordered_rule_first": ("00", "10", "11"),
             "symmetric": ("00", "01", "10", "11")}[q.mode]
    requests, cells, seen = {}, {}, {}
    for cell in slots:
        uid = (q.original_release_id, q.current_release_id)[int(cell[0])]
        at = (q.as_of_before, q.as_of_after)[int(cell[1])].astimezone(UTC)
        key = cells[cell] = seen.setdefault((uid, at), cell)
        requests[key] = ExecutionRequestV2(release_id=uid, period=q.period, purpose="restate", groups=q.groups,
                                           scope_filters=q.scope_filters, as_of=at, query_budget=64)
    return requests, cells


async def _authorizations(s, p, q, *, replay=False):
    await access.validate_actor(s, p)
    pair = [await authorize(s, p, uid, purpose="restate", historical=replay)
            for uid in (q.original_release_id, q.current_release_id)]
    old, current = pair
    require(old.row.family == current.row.family and old.row.version <= current.row.version
            and (replay or current.row.id == current.head.release_id),
            "wrong_lineage", "只能在同一业务定义的原发布与当前有效版本之间重述。")
    releases = [service._wrapper(r) for r in pair]
    contexts = []
    for rel, release in zip(pair, releases, strict=True):
        graph = release.definition
        require(graph.policy.compare != "relative", "version_quantity", "双时间重述仅支持绝对量或百分点。")
        if not replay:
            check_enabled(rel, {"C10", "C01", *({"C02"} if q.groups else set())})
            await access.check_release_labels(s, rel.d, graph)
        bundle, children = (await governance_context(s, p, rel, replay) if references(graph) else (None, {}))
        contexts.append((bundle, children))
        dimensions = service.dimensions(graph)
        if bundle:
            from ..tae.axes import discover_axes
            dimensions = {axis.term_id for axis in discover_axes(graph, bundle=bundle).common_axes}
            if not replay:
                for child in children.values():
                    check_enabled(child, {"C01", "C10", *({"C02"} if q.groups else set())})
        require(set(q.groups) <= dimensions, "different_grain", "分组须为两端共同的业务维度。")
    return pair, releases, contexts


async def governance_context(s, p, rel, replay):
    from .governance import resolve_metrics
    return await resolve_metrics(s, p, service._wrapper(rel), manifest=rel.row.manifest,
                                 purpose="restate", historical=replay)


async def _union(s, p, pair, contexts):
    union = {}
    for rel, (bundle, children) in zip(pair, contexts, strict=True):
        for sid, item in (await service._analysis_vector(s, p, rel, bundle, children)).items():
            pin = {k: item[k] for k in ("source", "snapshot", "sha", "domain", "kind")}
            require(union.setdefault(sid, pin) == pin, "no_common_domain", "同一来源没有可共同核实的快照。")
    return union


async def _original(s, p, q, uid):
    if not uid:
        return None
    row = (await records.load(s, p, uid))[uid]
    require(row.kind == "analysis_v2" and row.actor_id == identity(p) and row.release_id == q.original_release_id,
            "wrong_anchor", "原报来源须为本人的同一发布分析。")
    await service.verify_v2(s, p, uid)
    original = ExecutionRequestV2.model_validate(row.body["request"])
    require(original.as_of == q.as_of_before and original.period == q.period
            and original.groups == q.groups and original.scope_filters == q.scope_filters,
            "wrong_anchor", "期间、分组、筛选或原报知识时点与原件不符。")
    return row


def _origin(original):
    return {"id": original.id, "fingerprint": original.fingerprint} if original else None


def _intent(q, origin):
    return digest([q.wire(), origin]) if origin else digest(q.wire())


def _repeatable(requests, vector):
    # Only the version store supplies both a fixed snapshot and its verified
    # content hash. A manual connection can be read once, never across cells.
    return len(requests) == 1 or all(v["snapshot"] and v["sha"] for v in vector.values())


def _verify_baseline(original, cell, vector):
    """Compare unmasked target observations. Purpose, plan IDs and display may legitimately differ."""
    target = service._decode_result(original.body["results"]["target"])
    old_vector = original.body["vector"]
    keys = ("source", "snapshot", "sha", "domain", "kind")
    source_match = all(sid in vector and all(entry[k] == vector[sid][k] for k in keys)
                       for sid, entry in old_vector.items())

    def observation(result):
        if hasattr(result, "dag"):
            return digest([result.dag.dependency_digest, observation(result.parent_result),
                           {k: observation(v) for k, v in result.child_results.items()},
                           {k: observation(v) for k, v in result.hybrid_local_results.items()}])
        material = result.replay_material
        coordinates = {k: material.get(k) for k in ("side", "period", "groups", "scope_filters", "source_pins",
                                                "release_id", "release_fingerprint", "graph_fingerprint",
                                                "parent_support", "raw_counts", "composite_support", "metric_ref_values")}
        return digest([coordinates, result.parent_total, result.parent_operands, result.full_partitions,
                       result.assurance.achieved_level, result.assurance.control_digest])

    require(source_match and observation(target) == observation(cell),
            "reported_baseline_drift", "历史重算与封存原报的总值、基础量、分组或来源证据不一致，无法复现原报。")


_LIVE_GAP = "实时连接只有连接标识，跨次读取没有统一的不可变内容快照，无法核实差额。"


def _composite_attribution(evidence, bundles):
    """C10's local-rule kernel cannot prove a child DAG. Allocate only after full per-cell replay."""
    a, b = evidence.original_release.definition, evidence.current_release.definition
    require(version_domain(a) == version_domain(b) and delta_unit(a, bundle=bundles[0]) == delta_unit(b, bundle=bundles[1]),
            "no_common_domain", "重述口径的业务身份、日历、单位或精度不同。")
    daily = b.policy.unequal_months == "daily_rate"
    scale = Fraction(delta_scale(b), evidence.period.days if daily else 1)
    unit = delta_unit(b, bundle=bundles[1]) + ("/天" if daily else "")
    require(len(unit) <= 40, "invalid_unit", "重述计量单位超过上限。")
    seen, values, coordinates = {}, {}, {}
    rules = [executable_identity(graph, bundle=bundle) for graph, bundle in zip((a, b), bundles, strict=True)]
    for slot in ("00", "01", "10", "11"):
        cell = getattr(evidence, "cell_" + slot)
        if cell is None:
            continue
        mat = cell.replay_material
        observed = digest([cell.parent_total, cell.parent_operands, mat.get("metric_ref_values"),
                           mat.get("parent_support"), mat.get("composite_support")])
        key = rules[int(slot[0])], mat["as_of"]
        require(seen.setdefault(key, observed) == observed, "inconsistent_observation", "相同口径与时点的观测不一致。")
        values[slot] = number(cell.parent_total) * scale
        coordinates[slot] = dict(plan_id=cell.plan_id, release_id=mat["release_id"], observation=observed,
                                 input=digest([mat["actor_domain"], mat["source_pins"], mat["as_of"]]),
                                 assurance=cell.assurance.achieved_level)
    delta = values["11"] - values["00"]
    if evidence.mode == "ordered_data_first":
        data = values["01"] - values["00"]
    elif evidence.mode == "ordered_rule_first":
        data = values["11"] - values["10"]
    else:
        data = (values["01"] - values["00"] + values["11"] - values["10"]) / 2
    return BiTemporalAttributionResult(
        method=f"bitemporal.{evidence.mode}/1", period=evidence.period, as_of_before=evidence.as_of_before,
        as_of_after=evidence.as_of_after, unit=unit, coordinates=coordinates, original_reported=exact(values["00"]),
        current_restated=exact(values["11"]), total_delta=exact(delta), data_revision_delta=exact(data),
        qualification_and_rule_delta=exact(delta - data))


def _attribution(q, releases, results, vector, domain, contexts, *, original=None):
    requests, aliases = _coordinates(q)
    require(_repeatable(requests, vector), "unrepeatable_live_source", _LIVE_GAP)
    pins = service._source_pins(vector)
    bundles = [bundle for bundle, _ in contexts]
    required = [planning.v2_source_requirements(bundle or rel.definition)
                for bundle, rel in zip(bundles, releases, strict=True)]
    require(results.keys() == requests.keys() and pins.keys() == set().union(
        *required),
        "different_scope", "重述端点或授权来源不完整。")
    checked = {}
    for key, request in requests.items():
        cell = service._parent(results[key])
        index = int(key[0])
        release = releases[index]
        graph, mat = release.definition, cell.replay_material
        require(mat["source_pins"] == {sid: pins[sid] for sid in required[index]}
                and mat["actor_domain"] == domain and cell.assurance.achieved_level in ("L2", "L3"),
                "different_scope", "重述输入快照、授权或事实完整度不一致。")
        if bundles[index]:
            require(results[key].dag == bundles[index], "release_mismatch", "重述使用的固定依赖不一致。")
            composite.verify_composite_replay(results[key], request)
        else:
            assurance.verify_replay_proofs(graph, request, cell, release_fingerprint=release.fingerprint)
        require(cell.parent_total is not None, "no_value", "重述缺少经核实的母体值。")
        if original and key == "00":
            _verify_baseline(original, results[key], vector)
        # TSE replay binds the exact per-rule plan. TAE's input axis covers
        # both authorized source sets. Never mutate the original TSE seal.
        checked[key] = cell.model_copy(update={"replay_material": dict(mat, source_pins=pins)})
    evidence = BiTemporalEvidence(
        original_release=releases[0], current_release=releases[1], mode=q.mode, period=q.period,
        as_of_before=q.as_of_before, as_of_after=q.as_of_after,
        **{"cell_" + slot: checked[key] for slot, key in aliases.items()})
    return _composite_attribution(evidence, bundles) if any(bundles) else version.restate_bitemporal(evidence)


async def restate_bitemporal(s, p, q: BiTemporalRequest, *, key=None, anchor_id=None):
    require(q.as_of_after <= utcnow(), "future_cutoff", "不能使用未来的知识时点。")
    pair, releases, contexts = await _authorizations(s, p, q)
    require(not key or not q.key or key == q.key, "request_conflict", "重述操作标识不一致。")
    key = key or q.key or new_id()
    original = await _original(s, p, q, anchor_id)
    origin = _origin(original)
    intent = _intent(q, origin)
    if prior := await actions.existing(s, p, "bitemporal", key, intent):
        row = (await records.load(s, p, prior))[prior]
        await verify_bitemporal(s, p, row)
        return BiTemporalAttributionResult.model_validate(row.body["version_analysis"])
    deps = [child for bundle, _ in contexts if bundle for child in bundle.resolved_releases.values()]
    if any(not b.known_at_column for r in [*releases, *deps] for b in r.definition.binding.facts.values()):
        return _insufficient(q, "unsupported_as_of（缺少事实知识时点列，无法核实历史版本）")
    try:
        vector = await _union(s, p, pair, contexts)
        requests, _ = _coordinates(q)
        repeatable = _repeatable(requests, vector)
        if not repeatable and not original:
            return _insufficient(q, f"unrepeatable_live_source（{_LIVE_GAP}）")
        generation = await access.grant_generation(s, p)
        domain = digest([identity(p), generation, p.key_id, p.mode, vector])
        budget = dict(queries=256, timeout_s=240, grant_generation=generation, scope=domain, vector_hash=digest(vector),
                      **access.registration_budget([*releases, *deps]))
        if deps:
            budget.update(full_results=True, dependency_heads={r.row.family: r.head.generation
                                                              for _, children in contexts for r in children.values()})
        action = await actions.reserve(s, p, pair[1], kind="bitemporal", purpose="restate", key=key, intent=intent,
                                       vector=vector, budget=budget)
        async with actions.dispatch(s, p, action) as work:
            results = {}
            for slot, request in requests.items():
                await work.guard()
                release = releases[int(slot[0])]
                bundle = contexts[int(slot[0])][0]
                graph = bundle or release.definition
                pins = {sid: service._source_pins(vector)[sid] for sid in planning.v2_source_requirements(graph)}
                executor = await executor_v2.PlanExecutor.from_session(
                    s, p, graph, source_pins=pins, actor_domain=domain, meter=work, query_budget=request.query_budget)
                try:
                    results[slot] = (await composite.execute_composite(bundle, request, executor=executor)
                                     if bundle else await executor.run(graph, request, release_fingerprint=release.fingerprint))
                except Refusal as exc:
                    if (exc.code == "unmatched_relation" and request.as_of is not None
                            and request.as_of.astimezone(UTC) == q.as_of_before.astimezone(UTC)):
                        raise Refusal("missing_history", "unmatched_relation（原报知识时点缺少有效的维度归属。）") from exc
                    raise
                if not repeatable:
                    # An anchored live request may diagnose a changed baseline
                    # with one transaction. Never open a second live cell.
                    _verify_baseline(original, results["00"], vector)
                    raise Refusal("unrepeatable_live_source", _LIVE_GAP)
            live, approved, current = await _authorizations(s, p, q)
            require(approved == releases and await _union(s, p, live, current) == vector,
                    "binding_drift", "重述期间来源或发布已变更。", status=409)
            if original:
                require(_origin(await records.original(s, original.id)) == origin,
                        "wrong_anchor", "重述期间原报凭据已变化。")
            result = _attribution(q, releases, results, vector, domain, contexts, original=original)
            body = dict(request=q.wire(), bitemporal=True, vector=vector, actor_domain=domain, origin=origin,
                        results={slot: cell.wire() for slot, cell in results.items()}, version_analysis=result.wire())
            row = actions.seal(s, p, pair[1], action, kind="version", body=body,
                               parents=[original.id] if original else [])
            if q.original_release_id != q.current_release_id:
                from .learn_registration import edge
                edge(s, "release", q.original_release_id, "record", row.id)
            work.finish(row, **service._analysis_cost(body["results"], {}))
        return result
    except Refusal as exc:
        if exc.code in {"reported_baseline_drift", "unrepeatable_live_source",
                        "unsupported_as_of", "no_common_domain", "no_value", "population_gap", "control_mismatch",
                        "missing_history", "snapshot_expired", "snapshot_lost", "insufficient_assurance"}:
            return _insufficient(q, f"{exc.code}（{exc.message}）")
        if not p.at_least("builder"):
            exc.details = access.public_observation(exc.details)
        raise


async def verify_bitemporal(s, p, row):
    data = row.body
    actions.check_graph_method(data)
    try:
        q = BiTemporalRequest.model_validate(data["request"])
        require(len(row.parents) <= 1, "wrong_anchor", "重述只能引用一份原报。")
        original = await _original(s, p, q, row.parents[0]) if row.parents else None
        origin = _origin(original)
        require(data.get("origin") == origin and row.parents == ([original.id] if original else []),
                "wrong_anchor", "重述原报的身份或指纹与原件不符。")
        _, releases, contexts = await _authorizations(s, p, q, replay=True)
        action = await s.get(TallyAction, row.action_id, populate_existing=True)
        results = {k: service._decode_result(v) for k, v in data["results"].items()}
        require(q.current_release_id == row.release_id == action.release_id and row.purpose == action.purpose == "restate"
                and action.kind == "bitemporal" and action.result_id == row.id and action.intent == _intent(q, origin)
                and action.reserved["scope"] == data["actor_domain"]
                and action.reserved["vector_hash"] == digest(data["vector"]),
                "action_mismatch", "重述操作与原始凭据不符。")
        await actions.verify_execution(s, action, data["results"], service._analysis_cost(data["results"], {}))
        result = _attribution(q, releases, results, data["vector"], data["actor_domain"], contexts, original=original)
        require(result.wire() == data["version_analysis"], "changed_result", "重述结果无法还原。")
    except (ValueError, TypeError, AttributeError, KeyError, IndexError):
        raise Refusal("contract_drift", "重述缺少可核实的原始回执。") from None
    return dict(id=row.id, verified=True, edition=result.method, scope="bitemporal",
                checks=["identity", "source_pins", "fact_proofs", "as_of", "attribution",
                        *(["original_record"] if original else [])])
