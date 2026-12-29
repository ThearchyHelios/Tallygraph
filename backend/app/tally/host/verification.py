"""Cross-check the original analysis, its plan and its own observations. Never create evidence."""
from __future__ import annotations

from app.db.models_tally import TallyAction, TallyRecord

from .. import editions
from ..contracts import Json, Refusal, digest, require
from ..tse import planning
from ..tsm import predicates
from ..tse.request import Request
from .learn_completeness import query_obligations
from ..tsm.binding import Tables
from ..tsm.graph import Scoped
from .access import Release


def reading(rel: Release, request: Request, context: Json, *, actor_id: str | None = None) -> None:
    """Old manual analyses may lack a trace. An invalid trace can never use this exception."""
    if not request.question:
        require("intent" not in context, "intent_drift", "原件格式或请求与封存的原话绑定不符。")
        return
    if not isinstance(rel.d, Scoped):
        if "intent" not in context:
            return
        require(isinstance(context["intent"], dict) and context["intent"].get("schema") == 4,
                "intent_drift", "手工定义的原话必须绑定到本人核对的执行稿。")
    from .intent import check_reading
    trace = context.get("intent")
    require(isinstance(trace, dict), "unbound_logic", "原件缺少完整的原话绑定轨迹。")
    try:
        check_reading(trace, request, rel, actor_id=actor_id)
    except (KeyError, TypeError, IndexError) as exc:
        raise Refusal("intent_drift", "原话绑定轨迹不完整，无法复现确认的条件。") from exc
    require(trace.get("manifest") == rel.row.fingerprint, "intent_drift", "原话绑定与封存的发布清单不符。")


def analysis_inputs(row: TallyRecord, action: TallyAction, graph: dict[str, TallyRecord],
                    bound: planning.Bound) -> dict[str, Json]:
    data, q = row.body, bound.request
    origin, ids = data["origin"], data["endpoints"]
    require(action and isinstance(origin, dict) and action.result_id == row.id and action.release_id == row.release_id
            and action.purpose == row.purpose and action.kind == origin.get("kind", "query"),
            "bad_result", "原始动作与分析结果不匹配。")
    require(q.release_id == row.release_id and data["approval"] == bound.approval,
            "contract_drift", "原请求与批准发布或参照不符。")
    # followup.reanalyze reuses sealed endpoints without making a new query plan.
    if action.kind == "reanalyze":
        require("plan" not in data and origin.get("anchor") and not q.question,
                "contract_drift", "沿用观测的分析不能代替原始问数计划或原话。")
    else:
        require(isinstance(data.get("plan"), dict) and data["plan"]
                and q.wire() == data["request"] and "reference_issue" in data,
                "contract_drift", "原始问数缺少封存的完整请求或计划。")
    sides = set(bound.windows)
    if data.get("reference_issue"):
        require("reference" in sides, "coordinate_drift", "参照缺口与请求不符。")
        sides.remove("reference")
    require(set(ids) == sides and len(set(ids.values())) == len(row.parents) == len(ids)
            and set(ids.values()) == set(row.parents), "coordinate_drift", "观测端点与原始依赖不符。")
    points = {}
    for side, key in ids.items():
        record = graph.get(key)
        require(record and record.kind == "observation" and record.release_id == row.release_id
                and record.actor_id == row.actor_id, "coordinate_drift", "缺少同一发布和主体的观测原件。")
        point = record.body["endpoint"]
        require(point["window"] == bound.windows[side], "coordinate_drift", "观测期间与原始请求不符。")
        points[side] = point
    return points


def plan_context(rel: Release, action: TallyAction, data: Json, request: Request) -> None:
    context = data["plan"]["context"]
    # Activation and policy may have changed. Compare the frozen generation and disabled set.
    expected = {**rel.context, "generation": action.reserved["generation"], "disabled": data["disabled"]}
    require(all(context[k] == v for k, v in expected.items()) and context.get("principal"),
            "contract_drift", "计划与当时的发布、启用配置或执行主体不符。")
    scoped = isinstance(rel.d, Scoped)
    require(context.get("methods") == {kind: editions.active(kind, scoped)["fingerprint"]
                                       for kind in ("analysis", "observation")},
            "method_unavailable", "封存计划与原始计算方法不符。", status=409)
    if scoped:
        require(context.get("obligations") == query_obligations(rel.d, request), "obligation_drift",
                "计划与原件求值条件或适用输入不一致。")
    reading(rel, request, context, actor_id=action.actor_id)
    if action.kind == "query":
        # gateway.execute sends no origin or snapshot overrides. The idempotency digest
        # binds the submitted request and plan, never the meaning of natural language.
        # Consent is not stored separately. A partial plan always required consent.
        plan = data["plan"]
        flags = (True,) if plan["status"] == "partial" else (False, True)
        require(any(action.intent == digest([data["request"], action.purpose, plan["plan_id"], partial,
                                             data["run_id"], None, None]) for partial in flags),
                "contract_drift", "问数动作与当时提交的请求或计划不符。")


def link(row: TallyRecord, record: TallyRecord, side: str, choice: Json, scope: str) -> None:
    """An ordinary query seals the analysis and all direct observations in one dispatch."""
    data, observed = row.body, record.body
    frozen, point = data["plan"], observed["endpoint"]
    require(point["side"] == side and point["scope"] == scope and observed["path"] == choice["key"]
            and observed["vector"] == choice["source"]["vector"],
            "coordinate_drift", "观测的端点、范围、快照或执行路径与计划不符。")
    if data.get("scoped"):
        require(observed["binding"]["projection"] == choice["projection"],
                "projection_drift", "封存字段与批准计划不同。")
        if data["origin"].get("kind") == "workflow" and data["origin"].get("anchor"):
            # A fixed workflow deliberately uses the anchor's original action and plan ID.
            previous = Request.model_validate(observed["request"])
            require(previous.model_copy(update={"question": "", "implementation": choice["key"]}).wire()
                    == data["request"], "anchor_drift", "固定观测与工作流的原始请求不符。")
            return
        require(observed["binding"].get("intent") == frozen["context"].get("intent"),
                "intent_drift", "观测与计划的原话绑定不一致。")
    else:
        require(observed.get("binding", {}).get("intent") == frozen["context"].get("intent"),
                "intent_drift", "手工观测与计划的原话绑定不一致。")
        require(point["groups"] == choice["groups"] or (not point["groups"] and point.get("partition_issue")),
                "coordinate_drift", "观测分组与原计划不符。")
    require(record.action_id == row.action_id and record.run_id == row.run_id and record.purpose == row.purpose
            and observed["attempt"] == data["attempt"] and observed["origin"] == data["origin"]
            and observed["plan_id"] == frozen["plan_id"] and observed["request"] == data["request"],
            "coordinate_drift", "观测不属于原请求、计划或执行动作。")


def observation(record: TallyRecord, rel: Release, q: Request) -> None:
    body = record.body
    point = body["endpoint"]
    expected = {"execution": record.action_id, "attempt": body["attempt"], "path": body["path"],
                "side": point["side"], "output": rel.d.model.output, "cell": "parent"}
    require(record.release_id == rel.row.id == q.release_id == point["release"] and point["id"] == record.id
            and point["kind"] == "actual" and point["coordinate"] == expected and body.get("plan_id")
            and body["request"] == q.wire(), "coordinate_drift", "观测原件与请求或执行坐标不一致。")


def coordinate(item: Json) -> tuple[str, int]:
    location = item.get("coordinate")
    require(isinstance(location, list) and len(location) == 2 and isinstance(location[0], str)
            and type(location[1]) is int, "invalid_coordinate", "计入事实缺少有效的原取数坐标。")
    return location[0], location[1]


def retained_facts(path: Tables, bound: planning.Bound, body: Json, original: Json) -> None:
    """Check every original coordinate. Only Scoped can also replay from raw rows."""
    scoped = isinstance(bound.definition, Scoped)
    window = bound.windows.get(body["endpoint"]["side"])
    require(window and original["clock"] == window, "window_drift", "材料期间与原始请求不符。")
    require(isinstance(original["facts"], dict) and original["facts"].keys() == bound.definition.model.facts.keys(),
            "missing_fact", "基础事实与批准的来源不符。")
    receipts = {r["query_id"]: r for r in body["receipts"]}
    links = bound.definition.program.links() if scoped else path.facts
    sources = {link.source_id for link in links.values()}
    require(len(receipts) == len(body["receipts"]) == len(sources)
            and {r["source_id"] for r in receipts.values()} == set(body["vector"]) == sources,
            "invalid_coordinate", "原取数回执与计划来源不一致。")
    used = set()
    for name, rows in original["facts"].items():
        source = links[name].source_id
        version = body["vector"][source]
        if not scoped:
            membership = predicates.Membership(
                predicates.fixed_population(bound.definition.model.facts[name].population),
                predicates.member_filter(bound.request.filters))
        for item in rows:
            query_id, index = coordinate(item)
            receipt = receipts.get(query_id)
            require(receipt and receipt["execution_id"] == body["action"] and receipt["attempt"] == body["attempt"]
                    and not receipt["truncated"] and 0 <= index < receipt["row_count"]
                    and receipt["source_id"] == source and receipt["snapshot"] == version["snapshot"]
                    and receipt["domain"] == version["domain"] and (query_id, index) not in used,
                    "invalid_coordinate", "计入事实不在原取数回执中，或来源、快照与坐标不符。")
            used.add((query_id, index))
            if scoped:
                # qualified.replay uses the full logic tree, including disjunction and negation.
                continue
            if not links[name].key:
                # facts.effective derives an unkeyed row's identity from its original receipt position.
                key = digest([query_id, index])
                require(item["id"] == digest([name, source, key]), "invalid_coordinate",
                        "无业务键事实的身份与原取数坐标不一致。")
            members = item["members"]
            require(window["start"] <= item["day"] < window["end"]
                    and membership.classify(members)[1],
                    "scope_mismatch", "留存的有效事实不符合原始期间、筛选或固定总体。")


def levels(request: Request, *, scoped: bool, planned: bool, analysis: Json, tier: str, missing_expected: list[str],
           confirmed: bool = False) -> Json:
    """Called only after the entire numerical replay and issuance check succeeded."""
    if request.question:
        text = {"status": "verified", "reason": "原话可读，与封存请求、计划和观测中的文字一致。"}
        intent = ({"status": "verified", "reason": "已按原话分段和绑定轨迹重建并核对结构化请求。"}
                  if scoped or confirmed else
                  {"status": "limited", "reason": "旧格式未封存原话绑定轨迹，无法重建最初的自然语言意图。"})
    else:
        text = {"status": "not_applicable", "reason": "本次请求没有原话。"}
        intent = {"status": "not_applicable", "reason": "没有需要重建的自然语言意图。"}
    grade = {"formal": "正式出具", "degraded": "受限出具", "withheld": "暂缓出具"}[tier]
    basis = f"必需项缺口 {len(analysis['missing'])} 项，期望项缺口 {len(missing_expected)} 项，复算与原等级「{grade}」一致。"
    return {
        "text": text, "intent": intent,
        "request": {"status": "verified", "reason": "已核对结构化请求、批准定义、观测范围和分析选项。"},
        "plan": ({"status": "verified", "reason": "已按封存上下文重建计划并核对需求、选定路径和观测。"}
                 if planned else {"status": "not_applicable", "reason": "本次重新分析沿用原观测，无新取数计划。"}),
        "analysis": {"status": "verified", "reason": f"已用留存材料和原方法复算，核对结果及 {len(analysis['claims'])} 项声明。"},
        "issuance": {"status": "verified", "reason": basis},
    }
