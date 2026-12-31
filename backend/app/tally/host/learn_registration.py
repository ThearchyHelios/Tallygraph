"""Typed human decisions. Neither candidate language nor a source excerpt grants a rule."""
from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from typing import Literal

from pydantic import Field, StrictBool, StrictInt, model_validator
from sqlalchemy import select

from app.db.base import new_id, utcnow
from app.db.models import SourceSnapshot
from app.db.models_tally import TallyDependencyEdge, TallyEvent, TallyObligation, TallyRegistration

from ..contracts import Contract, Key, Label, Member, Period, Refusal, digest, require
from ..v2_contracts.host_storage import (
    ConsequenceContrast, RegistrationCommandV2, RegistrationRecord, ReviewPacket, RosterBinding,
)
from ..v2_contracts.tsm_ir import BatchControlRef
from ..tsm.knowledge import Proposal, Relation, composite, semantic_projection
from ..v2_contracts import RuleConflictWitness, SemanticProjectionDigest
from .access import KnowledgeInstant
from . import learn_obligation_core as core
from . import learn_dispositions


class BatchSelection(Contract):
    table: Member
    day: Member
    count: Member


class ReviewPacketV2(ReviewPacket):
    fact_controls: dict[Key, RosterBinding] = Field(default_factory=dict, exclude_if=lambda v: not v)
    as_of: KnowledgeInstant | None = Field(default=None, exclude_if=lambda v: v is None)
    semantic_projection: SemanticProjectionDigest | None = Field(default=None, exclude_if=lambda v: v is None)
    rule_conflicts: list[RuleConflictWitness] = Field(default_factory=list, exclude_if=lambda v: not v)


class PacketRequest(Contract):
    revision: StrictInt = Field(ge=1)
    variant_index: StrictInt = Field(ge=0)
    period: Period
    as_of: KnowledgeInstant | None = Field(default=None, exclude_if=lambda v: v is None)
    fact_controls: dict[Key, BatchSelection | Relation] = Field(default_factory=dict, max_length=24, exclude_if=lambda v: not v)
    effective_view_proofs: dict[Key, Label] = Field(default_factory=dict, max_length=24, exclude_if=lambda v: not v)
    roster: Relation | None = None
    batch: BatchSelection | None = None
    allow_empty_days: StrictBool = True
    glossary_overrides: dict[Key, Label] = Field(default_factory=dict, max_length=128)


class Selection(Contract):
    action: Literal["register", "withdraw", "restore", "defer"]
    version: str = Field(min_length=1, max_length=128)
    registration_id: str | None = Field(default=None, max_length=128)
    registration: RegistrationCommandV2 | None = None

    @model_validator(mode="after")
    def fields_for_action(self):
        expected = {"action", "version"}
        if self.action == "register":
            expected.add("registration")
            if self.registration is None:
                raise ValueError("请确认原审核包")
        elif self.action != "defer":
            expected.add("registration_id")
            if not self.registration_id:
                raise ValueError("请指定需要变更的原登记")
        if self.model_fields_set != expected:
            raise ValueError("缺少操作字段或存在不属于该操作的字段")
        return self


def execution(proposal, index, *, fact_controls=None):
    # Text, hypotheses and citations are deliberately absent from this projection.
    rule = proposal["variants"][index]
    data = {**{k: proposal[k] for k in ("name", "unit", "fact", "roster", "axes", "types")},
            **{k: rule[k] for k in ("population", "left", "right")}}
    if Proposal.model_validate(proposal).extended() or fact_controls:
        selected = dict(proposal, variants=[rule])
        data.update(extra_facts=proposal.get("extra_facts", []),
                    relations=proposal.get("relations", []) + rule.get("relations", []),
                    rule_layers=proposal.get("rule_layers", []) + rule.get("rule_layers", []),
                    semantic_projection=semantic_projection(selected, fact_controls=fact_controls).wire())
        if fact_controls:
            data["fact_controls"] = fact_controls
    return data


def atoms(rule):
    """Occurrences, including empty filters, group boundaries and ordered endpoints."""
    yield "goal", {k: rule[k] for k in ("name", "unit")}
    for role in ("fact", "roster"):
        link = rule[role]
        yield role, link
        if link:
            yield role + ".day", link["day"]
            for i, key in enumerate(link["keys"]):
                yield f"{role}.keys[{i}]", key
    for key in ("extra_facts", "relations", "rule_layers", "semantic_projection", "fact_controls"):
        if key in rule:
            yield key, rule[key]
    yield "correspondence", [rule["fact"], rule["roster"]]
    for k in ("axes", "types"):
        yield k, rule[k]
        for i, pair in enumerate(sorted(rule[k].items())):
            yield f"{k}[{i}]", list(pair)
    for slot in ("population", "left", "right"):
        part = rule[slot]
        if slot != "population":
            yield slot, None if part is None else {"op": part["op"], "field": part["field"]}
            if part is None:
                continue
            part = part["where"]
        yield slot + ".filter", {"any": len(part)}
        for branch, terms in enumerate(part):
            path = f"{slot}.any[{branch}]"
            yield path, {"all": len(terms)}
            for i, term in enumerate(terms):
                yield f"{path}.all[{i}]", term


def scope_of(state):
    scope = [state["object"], state.get("previous"), state.get("base"), state.get("feedback"),
             state["zone"], state["tables"]]
    if state.get("published_metrics"):
        scope.append(state["published_metrics"])
    if state.get("observed_only"):
        scope.append("observed_only")
    return digest(scope)


def items(scope, rule):
    return [dict(id=digest([scope, path, value]), label=path, value=value)
            for path, value in atoms(rule)]


def propose(state, task_id, revision, actor):
    """Freeze an offer, never a decision. New material supersedes the entire offer."""
    raw = state.get("proposal")
    if not raw:
        state.pop("mandate", None)
        return
    prop = Proposal.model_validate(raw).wire()
    scope = scope_of(state)
    version = digest([task_id, revision, actor, scope, digest(state["materials"]), digest(state.get("answers", [])), prop,
                      state.get("grounding"), state.get("notices")])
    state["mandate"] = dict(task_id=task_id, actor=actor, revision=revision, scope=scope,
                            material=digest(state["materials"]), answers=digest(state.get("answers", [])), original=prop,
                            positions=deepcopy(state["locations"]), status="open",
                            issue_id=digest([task_id, "registration", version]), version=version)


def options(m):
    original = m["original"]
    for i, variant in enumerate(original["variants"]):
        rule = execution(original, i)
        yield dict(index=i, id=digest([m["version"], i, rule]), label=variant["meaning"],
                   execution=rule, items=items(m["scope"], rule))


def selected(m, option, control):
    prop = m["original"]
    i = option["index"]
    return dict(prop, roster=control.get("roster"), variants=[prop["variants"][i]],
                question="", unresolved=[]), [m["positions"][i]]


def eligible_offer(state, m):
    return bool(not state.get("observed_only") and m["original"]["variants"])


def actions(state, m):
    if m["status"] == "withdrawn":
        return ["register"] if m.get("re_review_required") else ["restore"]
    available = ["register"] if eligible_offer(state, m) else []
    if m["status"] == "confirmed":
        return [*available, "withdraw"]
    return [*available, "defer"]


def present(state, event, allowed):
    m = state.get("mandate")
    if not m:
        return None
    signed = m.get("signed", {})
    receipt = dict(action_id=event["action_id"], revision=event["revision"], kind=event["kind"],
                   head=event["head"], registration_id=signed.get("registration_id", ""))
    from . import access
    from ..tsm.graph import compile_rule
    choices = list(options(m))
    task = SimpleNamespace(id=m["task_id"], revision=m["revision"], state=dict(state, proposal=m["original"]))
    fact = m["original"]["fact"]
    labels = state["tables"][fact["table"]].get("labels") if fact else None
    for choice in choices:
        review = {"glossary": signed["glossary"]} if signed.get("option_id") == choice["id"] else None
        if "semantic_projection" in choice["execution"]:
            # A draft effective view has no operator attestation until the packet.
            from .learn_completeness import graph_for
            draft = Proposal.model_validate(m["original"])
            if draft.variants[choice["index"]].formulas:
                choice["execution"]["composite"] = True
            edges = draft.relations + draft.variants[choice["index"]].relations
            if (all(e.terms() for e in edges)
                    and not any(f.revision_mode == "effective_view" for f in draft.facts().values())):
                definition = graph_for(dict(task.state, control=None), choice["index"])
                choice["label"] = access.describe(definition)[0]
        else:
            definition = compile_rule(task, choice["index"], "工作区", review=review)
            book = access.vocabulary(definition, labels)
            choice["label"] = access.describe(access.business_graph(definition, glossary=book))[0]
        if m["original"].get("roster") or len(choices) > 1:
            choice["items"] = []  # Only the separate L1 observation protocol uses occurrence IDs.
    available = actions(state, m) if allowed else []
    from .learn_signing import floor
    return {**{k: m[k] for k in ("issue_id", "version", "status")},
            "options": choices, "actions": available, "enterprise_floor": floor(),
            "receipt": receipt, "period": signed.get("agreement", {}).get("period"),
            "confirmed_option": signed.get("option_id"),
            **({"fact_controls": signed["agreement"].get("fact_controls", {}), "as_of": signed["control"].get("as_of")}
               if "by_fact" in signed.get("control", {}) else {})}


def _control(state, request, *, fact=None, fid="base"):
    """Check catalog scope here. Only the paired DayBinding read can establish physical independence."""
    from .learn_signing import floor
    prop = state["mandate"]["original"]
    fact = fact or prop["fact"]
    base = state["tables"][fact["table"]]
    # Explicit roster + dated totals signs both proofs. Batch alone continues
    # to select L2 even if the proposal happened to suggest a roster.
    item = request.roster or request.batch or (prop.get("roster") if fact is prop["fact"] else None)
    require(item, "no_control", "请指定独立清单或按日批次控制表。")
    if isinstance(item, dict):
        item = Relation.model_validate(item)
    table = state["tables"].get(item.table)
    require(table and (base["source_id"], base["table"]) != (table["source_id"], table["table"]),
            "control_scope", "控制表必须在授权范围内且不同于实收明细。")
    control = dict(tag=item.table, snapshot_id=table["snapshot_id"], floor=floor(),
                   allow_empty_days=request.allow_empty_days)
    if request.batch:
        batch = request.batch
        daily = state["tables"].get(batch.table)
        require(daily and (daily["source_id"], daily["table"]) != (base["source_id"], base["table"])
                and (not request.roster or (daily["source_id"], daily["table"]) != (table["source_id"], table["table"])),
                "control_scope", "按日控制数必须来自单独的已授权控制表。")
        require(batch.day != batch.count and {batch.day, batch.count} <= daily["columns"].keys(),
                "batch_scope", "批次控制须使用不同的日期列与总数列。")
        spec = BatchControlRef(fact_id=fid, source_id=daily["source_id"], control_table=daily["table"],
                               control_day_column=batch.day, control_count_column=batch.count)
        physical = {k: daily["columns"][k] for k in (batch.day, batch.count)}
        if not request.roster:
            require(control["floor"] == "L2", "assurance_floor", "企业要求 L3 独立清单。")
            return dict(control, level="L2", batch=spec.wire(), physical=physical)
        control.update(batch=spec.wire(), batch_tag=batch.table, batch_snapshot=daily["snapshot_id"],
                       batch_physical=physical)
    require(table["snapshot_id"] and base["source_id"] != table["source_id"]
            and base["snapshot_id"] != table["snapshot_id"] and item.day not in item.keys
            and len(item.keys) == len(set(item.keys)) == len(fact["keys"])
            and {item.day, *item.keys} <= table["columns"].keys(),
            "roster_scope", "应报清单需要固定的独立快照、日期列与对应的业务键。")
    return dict(control, level="L3", roster=item.wire(), physical={k: table["columns"][k]
                                                                 for k in (item.day, *item.keys)})


def _contrasts(results, witnesses, index):
    chosen = results[index]
    output = []
    left = witnesses[index]
    for i, other in enumerate(results):
        if i == index:
            continue
        right = witnesses[i]
        changed = [key for key in left if left[key] != right[key]]
        rows = [dict(day=k[0], key=list(k[1:]), selected=left[k].get("values", {}),
                     alternative=right[k].get("values", {})) for k in (changed or list(left))[:5]]
        output.append(ConsequenceContrast(contrast_id=digest([index, i, rows]), summary=f"解释 {index+1} 与解释 {i+1}",
                      variant_values={f"解释 {index+1}": chosen["display"], f"解释 {i+1}": other["display"]},
                      affected_row_count=len(changed), sample_witnesses=rows))
    if not output:
        keys = list(left)
        rows = [dict(day=k[0], key=list(k[1:]), selected=left[k].get("values", {})) for k in keys[:5]]
        output.append(ConsequenceContrast(contrast_id=digest([index, rows]), summary="按所选条件计入的记录",
                      variant_values={"计算结果": chosen["display"], "实收": str(len(keys)),
                                      "计入": str(chosen["proof"]["participants"])},
                      affected_row_count=len(keys) - chosen["proof"]["participants"], sample_witnesses=rows))
    return output


def _selected_digest(result):
    """Compare the chosen consequence across distinct reads, ignoring transport IDs."""
    proof = result.get("proof", {})
    return digest([result.get("value"), result.get("inputs"), proof.get("keys"),
                   proof.get("membership"), proof.get("assurance")])


def _exceptions(state, option, period, result, census):
    from .learn_omissions import discrepancy
    # The same comparison must survive a fresh read. Query IDs and action IDs
    # change on every trial, while the reference, period and consequence must not.
    trial = dict(feedback=dict(period=period, results=[result]), binding=digest([period, result.get("value")]))
    comparison = discrepancy(state.get("reported"), trial, state["proposal"]["unit"])
    if comparison:
        comparison["observed"] = result.get("value")
    original = state["mandate"]["original"]
    return learn_dispositions.exceptions(dict(state, reconciliation=comparison, proposal=original), option, census)


def check_trial_exceptions(state, signed):
    agreement = RegistrationCommandV2.model_validate(signed["agreement"])
    option = list(options(state["mandate"]))[agreement.variant_index]
    feedback = state["trial"]["feedback"]
    result, = feedback["results"]
    current = _exceptions(state, option, feedback["period"], result, result.get("census", {}))
    learn_dispositions.check_dispositions(current, agreement.exception_dispositions)


async def _packet(s, p, task, request, packet_id):
    from . import access, learn_omissions, learn_signing, learning, trials
    state = task.state
    m = state.get("mandate")
    require(m and "register" in actions(state, m) and task.learning_head,
            "registration_unavailable", "本次提议仅可探索，或当前修订无法核实。")
    options_by_id = list(options(m))
    require(task.revision == request.revision and request.variant_index < len(options_by_id),
            "stale_study", "请刷新当前修订并重新选择解释。", status=409)
    option = options_by_id[request.variant_index]
    identifiers = await access.catalog_identifiers(s, state["tables"].values())
    original = m["original"]
    access.check_labels(identifiers, [original["name"], original["unit"], *original.get("aliases", []),
                                      *original["axes"].values(), *request.glossary_overrides.values()])
    if Proposal.model_validate(original).extended() or request.fact_controls:
        return await _graph_packet(s, p, task, request, packet_id, option, identifiers)
    require(not request.as_of, "unsupported_as_of", "指定知识时点需要事实知识时点列。")
    require(not request.effective_view_proofs, "view_proof", "未声明生效视图。")
    control = _control(state, request)
    grant = await learn_signing.authority(s, p, state, control)
    require(grant, "registration_authority", "当前账号无权登记所选来源。", status=403)
    proposal = {**m["original"], "roster": control.get("roster")}
    preview = dict(state, proposal=proposal, control=control, observation=None)
    definitions, links, _ = await trials._plan(s, p, SimpleNamespace(id=task.id, revision=task.revision, state=preview))
    # Both preview and register-v2 open fresh checked transactions through
    # reader.read. Never reuse the prior packet's physical identity check.
    raw, receipts, vector = await learning.read_trial(s, p, links, period=request.period)
    runs = [trials._result(d, raw, request.period) for d in definitions]
    for result, _ in runs:
        if "issue" in result:
            issue = result["issue"]
            raise Refusal(**issue)
    results, witnesses = zip(*runs)
    index = request.variant_index
    definition, proof = definitions[index], results[index]["proof"]
    table = state["tables"][control["tag"]]
    content = proof["assurance"]["control_digest"]
    if control["level"] == "L3":
        # The snapshot attests the entire roster, including windows outside the
        # trial. Keep the separate in-period key seal for the fresh trial.
        control["period_digest"] = content
        content = vector[table["source_id"]]["sha"]
        require(content, "roster_digest", "缺少独立清单快照的内容摘要。")
    binding = RosterBinding(mode="L3_roster_snapshot" if control["level"] == "L3" else "L2_batch_control",
                            source_id=table["source_id"], table=table["table"], snapshot_id=table["snapshot_id"],
                            row_count=proof["expected"], content_digest=content,
                            allow_empty_days=request.allow_empty_days)
    if control["level"] == "L3":
        # The independent pinned projection passed the full pre-filter comparison.
        # Human confirmation on the recommended binding is still an explicit step.
        control["roster_digest"] = binding.content_digest
        definition.program.evidence["control"] = control
    base = state["tables"][proposal["fact"]["table"]]
    glossary = access.vocabulary(definition, base.get("labels"))
    for term, text in request.glossary_overrides.items():
        require(term in glossary.terms and text not in base["columns"], "unknown_term", "请使用已选业务词条。")
        glossary.terms[term].display_name = text
    graph = access.business_graph(definition, glossary=glossary)
    access.check_public_graph(graph, identifiers=identifiers)
    rendered, population = access.describe(graph)
    census = learn_omissions.census(definition, raw["base"], request.period, witnesses[index],
                                   learn_omissions.fields(state))
    exceptions = _exceptions(state, option, request.period.wire(), results[index], census)
    evidence = digest([task.learning_head, vector, [r["content"] for r in receipts], results, census,
                       [ex.wire() for ex in exceptions]])
    packet = ReviewPacketV2(packet_id=packet_id, study_id=task.id, actor_id=task.actor_id, head_revision=task.revision,
                          selected_variant_index=index, option_digest=digest([option["id"], control, glossary.wire()]),
                          evidence_digest=evidence, authority_digest=grant, period=request.period,
                          rendered_definition=rendered, rendered_population=population,
                          contrasts=_contrasts(results, witnesses, index), exceptions=exceptions,
                          achieved_assurance=control["level"], recommended_roster=binding)
    return packet, control, glossary.wire(), _selected_digest(results[index])


async def build_review_packet(s, p, uid, request: PacketRequest) -> ReviewPacketV2:
    from . import access, learning
    task = await learning.study(s, p, uid, request.revision)
    learning._require_current(task)
    require(not task.in_flight, "busy_study", "有操作正在进行。", status=409)
    packet, _, _, _ = await _packet(s, p, task, request, new_id())
    record = access.event(p, uid, "review_packet", request=request.wire(), seal=digest(packet.wire()))
    record.id = packet.packet_id
    s.add(record)
    await s.commit()
    return packet


async def verify_packet(s, p, task, cmd):
    record = await s.get(TallyEvent, cmd.packet_id, populate_existing=True)
    require(record and record.kind == "review_packet" and record.subject_id == task.id == cmd.study_id
            and record.actor_id == task.actor_id and task.revision == cmd.expected_head_revision,
            "packet_missing", "审核包与当前账号或修订不符。", status=409)
    request = PacketRequest.model_validate(record.details["request"])
    packet, control, glossary, consequence = await _packet(s, p, task, request, cmd.packet_id)
    bound = cmd.roster_binding.model_copy(update={"independent_attested": False})
    require(digest(packet.wire()) == record.details["seal"] and cmd.option_digest == packet.option_digest
            and cmd.variant_index == packet.selected_variant_index and cmd.period == packet.period
            and cmd.fact_controls == {fid: _attested(b) for fid, b in packet.fact_controls.items()}
            and not packet.rule_conflicts and bound == packet.recommended_roster and cmd.assurance_level == packet.achieved_assurance
            and cmd.glossary_overrides == request.glossary_overrides and cmd.preview_trial_id is None,
            "packet_changed", "执行条件、证据、来源、授权或期间已变化，请重新核对。", status=409)
    learn_dispositions.check_dispositions(packet.exceptions, cmd.exception_dispositions)
    require(cmd.roster_binding == _attested(packet.recommended_roster), "packet_changed", "清单确认与审核包不符。")
    return dict(control=control, glossary=glossary, authority=packet.authority_digest,
                evidence_digest=packet.evidence_digest, consequence=consequence, agreement=cmd.wire())


async def register_v2(s, p, cmd: RegistrationCommandV2):
    from . import learning
    task = await learning.study(s, p, cmd.study_id, cmd.expected_head_revision)
    m = task.state.get("mandate")
    require(m, "registration_unavailable", "没有待登记解释。")
    request = learning.Continue(revision=task.revision, request_id=cmd.packet_id, issue_id=m["issue_id"],
                                selection=Selection(action="register", version=m["version"], registration=cmd))
    if composite(task.state.get("proposal")):
        from .trials import composite_turn
        return await composite_turn(s, p, task, request)
    return await learning._advance(s, p, task, deepcopy(task.state), request)


def apply_selection(state, issue, choice, *, task_id, revision, action_id, actor, authority, verified=None):
    """Called only after the current task, grant and preceding event have been verified."""
    m = state.get("mandate")
    require(m and m["task_id"] == task_id and m["actor"] == actor and m["issue_id"] == issue
            and m["version"] == choice.version and m["scope"] == scope_of(state)
            and m["answers"] == digest(state.get("answers", []))
            and m["material"] == digest(state["materials"]) and choice.action in actions(state, m),
            "stale_issue", "登记位置、原文、选项或来源已经变更。", status=409)
    require(authority, "registration_authority", "缺少有权登记人的当前授权。", status=403)
    prior = m.get("signed", {})
    if choice.action in ("restore", "withdraw"):
        require(choice.registration_id == prior.get("registration_id"), "stale_registration",
                "只能变更当前登记。", status=409)
    if choice.action in ("register", "restore"):
        if choice.action == "restore":
            require(prior["authority"] == authority, "grant_changed", "授权变化后须重新签认。")
            verified = {k: prior[k] for k in ("agreement", "authority", "control", "evidence_digest", "glossary", "consequence")}
        require(verified and verified["authority"] == authority, "packet_changed", "缺少同版审核依据。")
        cmd = RegistrationCommandV2.model_validate(verified["agreement"])
        option = list(options(m))[cmd.variant_index]
        state["control"] = verified["control"]
        state["proposal"], state["locations"] = selected(m, option, state["control"])
        signed = dict(**verified, action_id=action_id, actor=actor, revision=revision,
                      kind=choice.action, option_id=option["id"], replaces=prior.get("registration_id"),
                      rule=execution(state["proposal"], 0, fact_controls=verified["agreement"].get("fact_controls")))
        signed["policy"] = digest(policy(state, signed)["controls"])
        signed["registration_id"] = digest([task_id, m["version"], signed])
        m.pop("re_review_required", None)
        m.update(signed=signed, status="confirmed")
        state["question"] = ""
    else:
        m["status"] = "deferred" if choice.action == "defer" else "withdrawn"
    m["command"] = dict(kind=choice.action, action=action_id, digest=digest([issue, choice.wire()]))
    state.pop("trial", None)
    state.pop("observation", None)


def confirmed(state):
    """Validate the typed decision relative to the original offer. No access grant here."""
    m = state.get("mandate") or {}
    if m.get("status") != "confirmed":
        return None
    signed = m["signed"]
    option = next((o for o in options(m) if o["id"] == signed["option_id"]), None)
    if (not option or not eligible_offer(state, m)
            or selected(m, option, signed["control"]) != (state.get("proposal"), state.get("locations"))
            or signed["rule"] != execution(state["proposal"], 0, fact_controls=signed["agreement"].get("fact_controls"))
            or signed["agreement"].get("fact_controls", {}) != signed["control"].get("fact_controls", {})
            or state.get("control") != signed["control"]
            or signed["policy"] != digest(policy(state, signed)["controls"])
            or signed["actor"] != m["actor"] or m["scope"] != scope_of(state)
            or m.get("answers") != digest(state.get("answers", []))
            or m["material"] != digest(state["materials"]) or state.get("question")
            or signed["registration_id"] != digest([m["task_id"], m["version"],
                                                   {k: v for k, v in signed.items() if k != "registration_id"}])):
        return None
    RegistrationCommandV2.model_validate(signed['agreement'])
    return signed


def coverage(state):
    signed = confirmed(state)
    if signed:
        return dict(id=signed["registration_id"], period=signed["agreement"]["period"],
                    control=signed["control"].get("period_digest", signed["agreement"]["roster_binding"]["content_digest"]))


def literal(state):
    """A literal proves only its own occurrence, wholly inside one supplied source."""
    if len(state["locations"]) != 1:
        return None
    start, end = state["locations"][0]
    text = state["materials"]
    if not (0 <= start < end <= len(text)
            and text[start:end] == state["proposal"]["variants"][0]["quote"]):
        return None
    for source in state.get("source_log", ()):
        a, b = source.get("start", 0), source.get("end", len(text))
        if (0 <= a <= start and end <= b <= len(text) and digest(text[a:b]) == source.get("digest")
                and (source.get("action") or source.get("kind") == "release")):
            return digest(text), start, end


def _spec(rule):
    for path, value in atoms(rule):
        yield path, value, ["human"]
    yield "@decision", "chosen", ["human"]
    yield "@source", "literal", ["literal"]
    basis = "pinned_metrics" if not rule["fact"] else "independent" if rule["roster"] else "dated_count"
    yield "@control", basis, ["human", "catalog"]
    yield "@coverage", "exact", ["human", "tse"]
    yield "@execution", digest(rule), ["tse", "derivation"]


def _position(scope, target, period, grain, path, value):
    return dict(target=target, purpose=path, scope=scope, period=digest(period),
                grain=grain, atom=digest(value))


def policy(state, signed):
    """No candidate text, references, actual trial outcomes or supplied proof paths."""
    m = state["mandate"]
    rule, agreement = signed["rule"], signed["agreement"]
    grain = digest([rule["fact"], rule["roster"]])
    controls = []
    for path, value, roles in _spec(rule):
        fields = _position(m["scope"], state["object"], agreement["period"], grain, path, value)
        controls.append(dict(id="c" + digest(fields), **fields, expr={
            "op": "ALL", "independent": path in ("@control", "@coverage"),
            "children": [dict(need=r, role=r) for r in roles]}))
    return dict(version=digest(controls), coverage="closed",
                controls=controls, evidence=[])


def obligations(state, signed):
    """Bind the complete frozen controls against the independently compiled execution."""
    snapshot = policy(state, signed)
    agreement = signed["agreement"]
    actual = execution(state["proposal"], 0, fact_controls=agreement.get("fact_controls"))
    grain = digest([actual["fact"], actual["roster"]])
    uses = []
    current = scope_of(state)
    for path, value, _ in _spec(actual):
        fields = _position(current, state["object"], agreement["period"], grain, path, value)
        uses.append(dict(id="u" + digest(fields), **fields))
    return snapshot, uses


def compare_external(basis, window, result, members):
    """Attach only a statement about what TSE observed at these exact coordinates."""
    if not basis or members is None or "issue" in result:
        return result, members
    actual = digest(sorted(members))
    proof = result["proof"]
    match = (basis["period"] == window and actual == proof["keys"]
             and proof["assurance"]["control_digest"] == basis["control"]
             and proof["complete"] is True and proof["membership"] == digest(list(members.items())))
    return dict(result, proof=dict(proof, external=dict(registration=basis["id"], period=window,
                                                      keys=actual, complete=match))), members


def _facts(state, signed):
    trial = state.get("trial") or {}
    feedback = trial.get("feedback") or {}
    vector = trial.get("vector") or {}
    if "by_fact" in signed["control"]:
        from .trials import verify_trial_graph
        return verify_trial_graph(state, signed)
    assets = [state["tables"][tag] for tag in (signed["rule"]["fact"]["table"], signed["control"]["tag"])]
    if batch := signed["control"].get("batch_tag"):
        assets.append(state["tables"][batch])
    pins = {a["source_id"] for a in assets} == set(vector) and all(
        (pin := vector[a["source_id"]]).get("snapshot") == a["snapshot_id"]
        and (not pin["snapshot"] or pin.get("sha"))
        and pin.get("source") == a["source"] and pin.get("domain") == a["domain"] for a in assets)
    results = feedback.get("results", [])
    result = results[0] if len(results) == 1 else {}
    proof = result.get("proof", {})
    basis = coverage(state)
    binding = signed["agreement"]["roster_binding"]
    size = binding["row_count"]
    if "period_digest" in signed["control"]:
        pins = pins and vector[assets[1]["source_id"]]["sha"] == binding["content_digest"]
    good = (pins and basis and "issue" not in result and result.get("value") is not None
            and feedback.get("period") == basis["period"]
            and proof.get("complete") is True and proof.get("expected") == proof.get("observed") == size
            and proof.get("keys") and proof.get("membership")
            and proof.get("assurance", {}).get("control_digest") == basis["control"]
            and proof["assurance"]["achieved_level"] == signed["agreement"]["assurance_level"]
            and proof.get("contexts") and not any(proof["differences"].values())
            and proof.get("external") == dict(registration=basis["id"], period=basis["period"],
                                               keys=proof["keys"], complete=True))
    return pins, good


def prove(state, signed):
    """Only the live, independently verified signer and sealed trial may supply these records.

    Structured sources are addressed by record ordinal. Literal offsets count code points.
    An unavailable record leaves its original obligation in place.
    """
    snapshot, uses = obligations(state, signed)
    planned = core.plan(snapshot, uses)
    controls = {c["id"]: c for c in snapshot["controls"]}
    references = []
    quote = literal(state)
    pins, good = _facts(state, signed)
    trial = state.get("trial") or {}
    signature = signed["registration_id"]
    signed_ids = {item["id"]: i for i, item in enumerate(items(scope_of(state), signed["rule"]))}
    values = dict(atoms(signed["rule"]))
    for instance in planned["instances"]:
        if not instance["use"]:
            continue
        c = controls[instance["control"]]
        for child in c["expr"]["children"]:
            role = child["role"]
            if role == "literal" and quote:
                source, start, end = quote
                origin = "material/" + source
            elif role == "human":
                item_id = digest([c["scope"], c["purpose"], values.get(c["purpose"])])
                if c["purpose"] == "@control" and signed["agreement"]["confirm_authority"]:
                    start = len(signed_ids)
                elif c["purpose"] == "@coverage" and signed["agreement"]["confirm_semantics"]:
                    start = len(signed_ids) + 1
                elif c["purpose"] == "@decision" and signed["option_id"] and signed["kind"] in ("register", "restore"):
                    start = len(signed_ids) + 2
                elif item_id in signed_ids:
                    start = signed_ids[item_id]
                else:
                    continue
                source, origin, end = signature, "person/" + signed["actor"], start + 1
            elif role == "catalog" and pins:
                source, origin, start, end = digest(state["tables"]), "catalog/" + c["scope"], 0, 1
            elif role == "tse" and good:
                source, origin = digest(trial["feedback"]), "tse/" + digest(trial["receipts"])
                start, end = 0, 1
            elif role == "derivation" and good and trial.get("binding"):
                source, origin, start, end = trial["binding"], "tse/" + digest(trial["receipts"]), 0, 1
            else:
                continue
            snapshot["evidence"].append(dict(id="e" + digest([c["id"], source, role, start, end]),
                                             control=c["id"], need=role, role=role, origin=origin,
                                             source=source, start=start, end=end, active=True))
            references.append(dict(use=instance["use"], source=source, start=start, end=end))
    report = core.check(snapshot, uses, references)
    report["dependencies"] = dict(material=digest(state["materials"]), grant=signed["authority"],
                                  answers=digest(state.get("answers", [])), registration=signature,
                                  scope=scope_of(state), trial=trial.get("binding"))
    if "based_on" in state:
        report["dependencies"]["source_registration"] = state["based_on"]["registration_id"]
    report["positions"] = {k: v["purpose"] for k, v in controls.items()}
    report["claims"] = {k: claim_kind(v["purpose"]) for k, v in controls.items()}
    report["evidence"] = snapshot["evidence"]
    return report


def review_receipt(state):
    """A bounded audit locator for the draft, including the control digest."""
    signed = confirmed(state)
    require(signed, "registration_missing", "未找到同版完整登记。")
    return dict(id=signed["registration_id"], revision=signed["revision"], decision=signed["kind"],
                issue=state["mandate"]["issue_id"], action=signed["action_id"],
                option=signed["option_id"], grant=signed["authority"], scope=scope_of(state),
                period=signed["agreement"]["period"], obligations=signed["policy"],
                keys=signed["agreement"]["roster_binding"]["content_digest"], trial=state["trial"]["binding"],
                assurance_level=signed["agreement"]["assurance_level"], sealed_trial_id=state["resources"]["action"],
                omission_review=digest(signed["agreement"]["exception_dispositions"]),
                **({"semantic_projection": signed["rule"]["semantic_projection"],
                    "fact_controls": signed["agreement"].get("fact_controls", {})} if "by_fact" in signed["control"] else {}))


def edge(session, upstream, key, downstream, target, relation="derives_from"):
    session.add(TallyDependencyEdge(upstream_kind=upstream, upstream_id=key, downstream_kind=downstream,
                                    downstream_id=target, relation=relation))


def _record(uid, signed):
    cmd = signed["agreement"]
    return RegistrationRecord(registration_id=signed["registration_id"], study_id=uid, actor_id=signed["actor"],
                              revision=signed["revision"], action_id=signed["action_id"],
                              assurance_level=cmd["assurance_level"], authority_digest=signed["authority"],
                              definition_digest=cmd["option_digest"], roster_binding=cmd["roster_binding"],
                              fact_controls=cmd.get("fact_controls", {}),
                              period=cmd["period"]).wire()


def matches(row, task, signed, *, allow_pending_review=False):
    fields = _record(task.id, signed)
    return (row.fact_controls == fields.get("fact_controls", {})
            and row.status in ("pending_trial", "active") and (allow_pending_review or not row.re_review_required)
            and all(getattr(row, k) == v for k, v in fields.items()
                    if k not in ("created_at", "status", "sealed_trial_id", "re_review_required")))


def _proofs(state, signed):
    report = prove(state, signed)
    require(report["ready"], "trial_incomplete", "当期核对与登记依据不一致，请重新审核。")
    return {r["control"]: (report["claims"][r["control"]], r["evidence"]) for r in report["proofs"]}


async def _obligations(s, key):
    return {o.control_key: o for o in await s.scalars(select(TallyObligation).where(
        TallyObligation.registration_id == key).execution_options(populate_existing=True))}


def _check_obligations(task, signed, rows, *, active):
    if active:
        expected = _proofs(task.state, signed)
    else:
        expected = {c["id"]: (claim_kind(c["purpose"]), []) for c in policy(task.state, signed)["controls"]}
    status = "satisfied" if active else "pending"
    require(rows.keys() == expected.keys() and all(
        o.study_id == task.id and o.revision == task.revision and o.status == status
        and (o.claim_kind, o.evidence_refs) == expected[k] for k, o in rows.items()),
        "obligation_changed", "登记义务与本次试算凭据不一致。", status=409)


async def verify_obligations(s, task, signed):
    check_trial_exceptions(task.state, signed)
    rows = await _obligations(s, signed["registration_id"])
    _check_obligations(task, signed, rows, active=True)


async def persist(s, task, state, last):
    """Persist a new decision, supersession or withdrawal in the study CAS transaction."""
    kind = last["kind"]
    old = confirmed(task.state)
    if old:
        row = await s.get(TallyRegistration, old["registration_id"], populate_existing=True)
        require(row and matches(row, task, old, allow_pending_review=True), "registration_missing", "原登记已不可用。")
        row.status = "withdrawn" if kind == "withdraw" else "superseded"
    signed = confirmed(state)
    if not signed:
        return
    key = signed["registration_id"]
    if kind in ("register", "restore"):
        data = _record(task.id, signed)
        data.pop("created_at")
        s.add(TallyRegistration(**data))
        await s.flush()
        if "by_fact" in signed["control"]:
            tags = bound_tags(state["proposal"], signed["control"])
            for ref in Proposal.model_validate(state["proposal"]).metric_refs().values():
                edge(s, "release", ref.release_id, "registration", key)
        else:
            tags = {signed["rule"]["fact"]["table"], signed["control"]["tag"]}
            if batch := signed["control"].get("batch_tag"):
                tags.add(batch)
        assets = [state["tables"][t] for t in tags]
        for field, name in (("source_id", "source"), ("snapshot_id", "snapshot")):
            for item in {a[field] for a in assets if a.get(field)}:
                edge(s, name, item, "registration", key, "reads")
        if ref := state.get("based_on"):
            edge(s, "registration", ref["registration_id"], "registration", key)
        if state.get("previous"):
            edge(s, "release", state["previous"], "registration", key)
        for item in policy(state, signed)["controls"]:
            obligation = digest([key, item["id"]])
            s.add(TallyObligation(id=obligation, registration_id=key, study_id=task.id, revision=last["revision"],
                                  control_key=item["id"], claim_kind=claim_kind(item["purpose"]),
                                  status="pending", evidence_refs=[], detail=item["purpose"]))
            edge(s, "registration", key, "obligation", obligation, "attests")
        return


async def stage_trial(s, task, state, turn):
    """Stage the verdict with the action and CAS. A rejected observation is still a saved trial."""
    signed = confirmed(state)
    if not signed:
        return
    key = signed["registration_id"]
    require(turn.revision > signed["revision"], "trial_missing", "请重新试算。")
    row = await s.get(TallyRegistration, key, populate_existing=True)
    require(row and matches(row, task, signed), "registration_missing", "登记无效。")
    trial = state["trial"]
    require(trial["receipts"] and all(r["execution_id"] == turn.action_id for r in trial["receipts"]),
            "trial_missing", "登记后必须重新读取并封存试算。")
    obligations = await _obligations(s, key)
    try:
        # Never repair missing or altered evidence by overwriting it on retrial.
        _check_obligations(task, signed, obligations, active=row.status == "active")
        proofs = _trial_proofs(task.id, state, signed)
        require(obligations.keys() == proofs.keys(), "obligation_changed", "登记义务已变化。", status=409)
    except Refusal as exc:
        # Persist the refusal inside the authenticated trial so an idempotent
        # replay returns the same decision without another read or a new seal.
        trial["review_failure"] = dict(code=exc.code, message=exc.message, status=exc.status)
        row.status, row.sealed_trial_id, row.re_review_required = "pending_trial", None, True
        for obligation in obligations.values():
            obligation.status, obligation.evidence_refs, obligation.revision = "pending", [], turn.revision
        return
    for k, obligation in obligations.items():
        obligation.status, obligation.revision = "satisfied", turn.revision
        obligation.claim_kind, obligation.evidence_refs = proofs[k]
    row.status, row.sealed_trial_id = "active", turn.action_id


def _trial_proofs(uid, state, signed):
    from .learn_inventory import audit
    results = state["trial"]["feedback"]["results"]
    require(len(results) == 1 and signed["consequence"] == _selected_digest(results[0]),
            "consequence_changed", "审核后所选解释的实收对象或计算结果已变动，请重新核对。", status=409)
    check_trial_exceptions(state, signed)
    inventory = audit(uid, state, signed)
    require(not inventory["rejected"] and not inventory["unproved_columns"]
            and inventory["disposed"] == inventory["paragraphs"],
            "unbound_evidence", "登记依据未覆盖全部执行字段。")
    return _proofs(state, signed)


def claim_kind(path):
    return {"@decision": "hypothetical", "@coverage": "factual", "@source": "factual",
            "@execution": "derived"}.get(path, "normative")


def _attested(binding):
    return binding.model_copy(update={"independent_attested": binding.mode == "L3_roster_snapshot"})


def bound_tags(proposal, control):
    prop = Proposal.model_validate(proposal)
    tags = {f.table for f in prop.facts().values()}
    tags.update(e.dimension_table for e in prop.relations)
    tags.update(e.dimension_table for v in prop.variants for e in v.relations)
    if control:
        for ctl in control["by_fact"].values():
            tags.add(ctl["tag"])
            if ctl.get("batch_tag"):
                tags.add(ctl["batch_tag"])
    elif prop.roster:
        tags.add(prop.roster.table)
    return tags


async def _graph_control(s, state, request, prop):
    from .learn_signing import floor
    from .learn_inventory import checked_refs
    facts = prop.facts()
    chosen = dict(prop.wire(), variants=[prop.variants[request.variant_index].wire()])
    refs = checked_refs(state, chosen)
    child_level = min((state["published_metrics"][k]["assurance_level"] for k in refs), default="L3")
    require(child_level >= floor(), "assurance_floor", "依赖发布未达到工作区保障要求。")
    if prop.fact is None:
        require(refs and not (request.batch or request.roster or request.fact_controls or request.effective_view_proofs),
                "control_scope", "纯组合指标只能沿用固定依赖的核对依据。")
        require(not request.as_of or request.as_of <= utcnow(), "future_cutoff", "不能使用未来的知识时点。")
        return dict(level=child_level, floor=floor(), by_fact={}, roster=None,
                    allow_empty_days=request.allow_empty_days, variant=request.variant_index,
                    as_of=request.wire().get("as_of"), effective_view_proofs={}, overrides=request.glossary_overrides)
    main = prop.fact.fact_id or "base"
    require(request.fact_controls.keys() <= facts.keys() and
            (main not in request.fact_controls or not (request.batch or request.roster)),
            "control_scope", "请为每个已声明事实单独指定一次控制依据。")
    require(request.effective_view_proofs.keys() == {k for k, f in facts.items() if f.revision_mode == "effective_view"},
            "view_proof", "每项生效视图都须有上游闭合依据。")
    require(not request.as_of or request.as_of <= utcnow(), "future_cutoff", "不能使用未来的知识时点。")
    by_fact = {}
    actual = {f.table for f in facts.values()}
    for fid, fact in facts.items():
        choice = request.fact_controls.get(fid)
        require(choice or fid == main, "no_control", "每个事实必须有独立的控制依据。")
        selection = request.model_copy(update={
            "batch": choice if isinstance(choice, BatchSelection) else None,
            "roster": choice if isinstance(choice, Relation) else None,
        }) if choice else request
        ctl = _control(state, selection, fact=None if fid == main else fact.wire(), fid=fid)
        require(ctl["tag"] not in actual and ctl.get("batch_tag") not in actual,
                "control_scope", "控制依据不能指向实收事实。")
        if ctl.get("roster"):
            snap = await s.get(SourceSnapshot, ctl["snapshot_id"], populate_existing=True)
            require(snap and not snap.retired_at and snap.db_sha256, "roster_digest", "独立清单快照不可用。")
            ctl["roster_digest"] = snap.db_sha256
        by_fact[fid] = ctl
    level = min(child_level, *(c["level"] for c in by_fact.values()))
    return dict(level=level, floor=by_fact[main]["floor"], tag=by_fact[main]["tag"], by_fact=by_fact,
                roster=by_fact[main].get("roster"), allow_empty_days=request.allow_empty_days,
                variant=request.variant_index, as_of=request.wire().get("as_of"),
                effective_view_proofs=request.effective_view_proofs, overrides=request.glossary_overrides)


def _dependency_control(result, level, vector):
    for rid in result["dag"]["topological_releases"]:
        child = result["dag"]["resolved_releases"][rid]["definition"]
        receipt = result["child_results"][rid]["assurance"]
        policy = child["assurance"]
        rosters = policy["rosters"] + ([policy["roster"]] if policy["roster"] else [])
        controls = rosters if level == "L3" else policy["batch_controls"]
        for ctrl in controls:
            proof = receipt["fact_proofs"][ctrl["fact_id"]]
            if proof["achieved_level"] != level:
                continue
            sid = ctrl["source_id"]
            return RosterBinding(mode="L3_roster_snapshot" if level == "L3" else "L2_batch_control",
                                 source_id=sid, table=ctrl.get("control_table") or ctrl.get("table"),
                                 snapshot_id=vector[sid]["snapshot"], row_count=proof["raw_row_count"],
                                 content_digest=ctrl.get("content_digest") or proof["control_digest"],
                                 allow_empty_days=policy["allow_empty_days"])
    raise Refusal("no_control", "无法核实依赖发布的完整性依据。")


async def _graph_packet(s, p, task, request, packet_id, option, identifiers):
    from ..tsm.rules import detect_conflicts
    from . import access, learn_completeness, learn_signing, trials
    state = task.state
    original = state["mandate"]["original"]
    control = await _graph_control(s, state, request, Proposal.model_validate(original))
    prop, locations = selected(state["mandate"], option, control)
    preview = dict(state, proposal=prop, locations=locations, control=control, observation=None)
    grant = await learn_signing.authority(s, p, preview, control)
    require(grant, "registration_authority", "不能登记当前来源。", status=403)
    graph = learn_completeness.graph_for(preview, overrides=control["overrides"])
    access.check_public_graph(graph, identifiers=identifiers)
    definition, population = access.describe(graph)
    base = dict(packet_id=packet_id, study_id=task.id, actor_id=task.actor_id, head_revision=task.revision,
                selected_variant_index=request.variant_index, period=request.period, as_of=request.as_of,
                rendered_definition=definition, rendered_population=population)
    conflicts = [c for target in sorted({l.target_scope for l in graph.rule_layers})
                 for c in detect_conflicts(graph, target_scope=target)]
    if conflicts:
        # MDD counterexamples are available without a business read. No command can sign this packet.
        packet = ReviewPacketV2(**base, achieved_assurance="L1", authority_digest=grant, rule_conflicts=conflicts,
                                evidence_digest=digest([c.wire() for c in conflicts]), option_digest=option["id"])
        return packet, control, graph.glossary.wire(), None
    result, vector, _ = await trials.run_graph(s, p, preview, request.period, request.as_of)
    assurance = result["proof"]["assurance"]
    bindings = {}
    for fid, ctl in control["by_fact"].items():
        proof = assurance["fact_proofs"][fid]
        table = state["tables"][ctl["tag"]]
        binding = RosterBinding(mode="L3_roster_snapshot" if ctl["level"] == "L3" else "L2_batch_control",
                                table=table["table"], source_id=table["source_id"], snapshot_id=table["snapshot_id"],
                                row_count=proof["raw_row_count"], allow_empty_days=request.allow_empty_days,
                                content_digest=ctl.get("roster_digest") or proof["control_digest"])
        bindings[fid] = binding
    control["fact_controls"] = {k: _attested(b).wire() for k, b in bindings.items()}
    projection = semantic_projection(prop, fact_controls=control["fact_controls"])
    grant = await learn_signing.authority(s, p, preview, control)
    require(grant, "registration_authority", "登记依据或授权已变更。", status=403)
    recommended = next((b for b in bindings.values() if b.mode.startswith(control["level"])), None)
    if recommended is None:
        # RegistrationCommandV2 requires a real control at the declared floor even
        # when every fact belongs to a pinned child. Never invent a local roster.
        recommended = _dependency_control(result["composite"], control["level"], vector)
    exceptions = _exceptions(state, option, request.period.wire(), result, result["census"])
    contrasts = trials.graph_contrasts(graph, result)

    def partitions(entry):
        return {digest(row["members"]): digest([row["value"], row["operands"]])
                for row in entry["execution"]["full_partitions"]}

    chosen = partitions(result)
    for i, variant in enumerate(original["variants"]):
        if i == request.variant_index:
            continue
        alternative = dict(preview, proposal=dict(prop, variants=[variant]))
        try:
            other, _, _ = await trials.run_graph(s, p, alternative, request.period, request.as_of, overrides={})
            value = other["display"]
            compared = partitions(other)
            affected = sum(chosen.get(k) != compared.get(k) for k in chosen.keys() | compared.keys())
            summary = "候选计算结果对照（按分组汇总行统计）"
        except Refusal as exc:
            if exc.code != "rule_conflict":
                raise
            value, affected, summary = "规则冲突，无法试算", 0, "候选存在规则冲突，未比较分组"
        contrasts.insert(0, ConsequenceContrast(
            contrast_id=digest([i, option["id"], value]), summary=summary,
            variant_values={f"解释 {request.variant_index + 1}": result["display"], f"解释 {i+1}": value},
            affected_row_count=affected))
    evidence = digest([task.learning_head, vector, result, [e.wire() for e in exceptions]])
    packet = ReviewPacketV2(**base, option_digest=digest([option["id"], projection.wire(), control, graph.glossary.wire()]),
                            evidence_digest=evidence, authority_digest=grant, contrasts=contrasts[:12],
                            exceptions=exceptions, achieved_assurance=control["level"], recommended_roster=recommended,
                            fact_controls=bindings, semantic_projection=projection)
    return packet, control, graph.glossary.wire(), _selected_digest(result)
