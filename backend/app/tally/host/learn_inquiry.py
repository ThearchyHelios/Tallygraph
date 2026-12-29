"""Pre-interview checks over a reserved learning turn. Never signs or grants access.

The server supplies the validated candidate and metered trial. Only select()
accepts a model choice. It resolves an opaque handle to an existing, metered
operation, without dispatching it or creating an additional budget.
"""
from __future__ import annotations

from types import SimpleNamespace

from sqlalchemy import select as query

from app.db.models_tally import TallyLearningAction as Action, TallyStudy

from ..contracts import digest, require
from ..editions import active
from ..tse import reader
from ..tsm.knowledge import Proposal, semantic_projection
from ..v2_contracts import TemporalProbeSpec
from . import learn_consequences, learn_eligibility, learn_registration as registry
from . import learn_signing, learning_turn, trials


def _tag(turn, kind, key):
    grant = turn.share_values if kind == "probe" else None
    return digest([learning_turn.implementation(), turn.actor, turn.uid, turn.vector, kind, grant, key])


async def _record(turn, source):
    current = source == turn.action_id
    result = await turn.s.execute(query(Action.usage, Action.evidence, Action.revision).where(
        Action.id == source, Action.study_id == turn.uid, Action.actor_id == turn.actor,
        Action.status == ("active" if current else "saved"),
        Action.revision == turn.revision if current else Action.revision < turn.revision))
    row = result.one_or_none()
    if (row and row.usage["method"] == learning_turn.implementation()
            and row.usage["action"] == source and row.usage["scope"] == turn.vector):
        return row
    return None


def _same_destination(turn, receipt):
    """Permission to read or reuse locally is independent of permission to send a summary."""
    return (receipt.get("share_trial") is True and turn.share_trial is True
            and turn.share_values is True and turn.consent is not None
            and receipt.get("destination") == turn.consent.destination
            and all(receipt.get(k) and receipt[k] == turn.usage.get(k)
                    for k in ("destination", "provider", "base", "model", "learning_output")))


def _shareable(turn, row):
    if not _same_destination(turn, row.usage):
        return False
    if row.usage["action"] == turn.action_id:
        return row.revision == turn.revision
    if not 1 <= row.revision < turn.revision:
        return False
    # Logged reuse cannot expand the permission on the read that populated the cache.
    event = turn.state["learning_events"][row.revision - 1]
    resources = event["payload"]["resources"]
    return (event["revision"] == row.revision and event["task_id"] == turn.uid and event["kind"] == "propose"
            and event["actor_id"] == turn.actor and event["action_id"] == row.usage["action"]
            and resources["share_trial"] is True
            and all(resources[k] == row.usage[k] for k in
                    ("action", "method", "scope", "destination", "learning_output")))


async def _observed(turn, trial, tag, *, previous=None, sharing=False):
    """Follow reuse to the original reservation and every actual TSE return."""
    action = turn.action_id if previous is None else previous["action_id"]
    current = await _record(turn, action)
    if not current or (sharing and not _shareable(turn, current)):
        return False
    if previous is not None and current.revision != previous["revision"]:
        return False
    value = {key: trial[key] for key in ("feedback", "receipts", "vector")}
    seal = digest(value)
    reads = [r for r in current.usage["reads"] if r["kind"] == "trial"]
    if not reads:
        return False
    last = reads[-1]
    if (last["key"] != tag or last["status"] not in ("received", "reused")
            or last["complete"] is not True or last["adopted"] is not True or last["digest"] != seal):
        return False
    source = last["source"] if last["status"] == "reused" else action
    origin = current if source == action else await _record(turn, source)
    if not origin or origin.revision > current.revision or (sharing and not _shareable(turn, origin)):
        return False
    for read in origin.usage["reads"]:
        if (read["kind"] != "trial" or read["status"] != "received"
                or tag not in (read["key"], read.get("resolved"))):
            continue
        memo = origin.evidence[read["key"]]
        queries = read["queries"]
        if (read["adopted"] is True and read["complete"] is True
                and read["vector"] == digest(trial["vector"]) and memo["source"] == source
                and read["digest"] == memo["digest"] == seal == digest(memo["value"])
                and len(queries) == len(trial["receipts"]) == len(trial["vector"])
                and all(q["status"] == "received" and q["complete"] is True
                        and q["rows"] == r["row_count"] and r["execution_id"] == source
                        and all(q[k] == r[k] for k in ("source_id", "query_id", "statement_hash", "snapshot"))
                        for q, r in zip(queries, trial["receipts"]))):
            return True
    return False


async def trial_summary(state, turn, *, prior):
    """Only a pinned, consented original may inform an amendment or the next proposal."""
    if (not turn.pinned or not state.get("trial") or not _same_destination(turn, turn.usage)
            or (prior and (turn.fresh or turn.kind != "answer"))):
        return None
    try:
        previous = None
        revision = turn.revision
        if prior:
            # The owner and original head were authenticated before attaching this supplement.
            previous = learn_signing.event_store().project(state["learning_events"])
            facts = previous["current"]
            revision -= 1
            if (previous["kind"] != "propose" or previous["head"] != state["review_basis"]
                    or previous["actor_id"] != turn.actor or previous["task_id"] != turn.uid
                    or previous["revision"] != revision
                    or any(digest(facts[k]) != digest(state[k]) for k in (
                        "materials", "locations", "proposal", "tables", "zone", "trial"))):
                return None
            state = facts
        task = SimpleNamespace(id=turn.uid, revision=revision, state=state)
        trial = state["trial"]
        if prior and not trial["feedback"].get("comparisons"):
            # A previous status or gap alone is not a comparison to share.
            return None
        method = active("observation", True)["fingerprint"]
        if (trial["method"] != method or trial["rule"] != digest(state["proposal"])
                or trial["binding"] != trials._binding(task, trial) or not learn_eligibility.receipts_match(trial)):
            return None
        _, links, _ = await trials._plan(turn.s, turn.p, task)
        tag = _tag(turn, "trial", trials._trial_key(state, None, method, links))
        if (trial["vector"] != (await reader.describe_sources(turn.s, links, turn.p))["vector"]
                or not await _observed(turn, trial, tag, previous=previous, sharing=True)):
            return None
        summary = trials.model_feedback(trial, share=True)
        return summary if not prior or summary["comparisons"] else None
    except (KeyError, IndexError, ValueError, TypeError, AttributeError):
        return None


async def _registration(state, turn):
    # A re-trial following registration can have no earlier measured result.
    # authenticate checks the original choice and live grant *before* trial_missing.
    if turn.kind != "trial":
        return None
    previous = await turn.s.get(TallyStudy, turn.uid, populate_existing=True)
    if (not previous or previous.revision != turn.revision - 1 or previous.actor_id != turn.actor
            or learning_turn.prior_method(previous.state)):
        return None
    await learn_signing.authenticate(turn.s, previous, turn.p)
    if not previous.learning_head or previous.learning_gap not in ("", "trial_missing"):
        return None
    prior = learn_signing.projection(previous)["current"]
    signed = registry.confirmed(state)
    if (signed and signed["authority"] == previous.registration_grant
            and state["mandate"] == prior["mandate"] and signed == registry.confirmed(prior)):
        return registry.coverage(state)
    return None


async def _observation(state, turn, method, period):
    """No call to evaluate or any source data read. Re-resolve live access metadata."""
    task = SimpleNamespace(id=turn.uid, revision=turn.revision, state=state)
    _, links, _ = await trials._plan(turn.s, turn.p, task)
    tag = _tag(turn, "trial", trials._trial_key(state, period, method, links))
    trial = state.get("trial")
    if not trial:
        return None, tag, "trial_missing"
    feedback = trial["feedback"]
    if (trial["method"] != method or trial["rule"] != digest(state["proposal"])
            or trial["binding"] != trials._binding(task, trial)
            or (period and feedback["period"] != period)
            or not learn_eligibility.receipts_match(trial)
            or trial["vector"] != (await reader.describe_sources(turn.s, links, turn.p))["vector"]
            or not await _observed(turn, trial, tag)):
        return None, None, "trial_unverified"
    effects = feedback.get("effects") or {}
    if (not feedback["period"] or effects.get("version") != 1 or effects["period"] != feedback["period"]
            or effects["result"] != digest(feedback["results"])
            or len(effects["complete"]) != len(feedback["results"])
            or len(feedback["results"]) != len(state["proposal"]["variants"])):
        return None, None, "incomplete_witnesses"
    return feedback, None, "" if all(x is True for x in effects["complete"]) else "incomplete_observation"


def _probes(state, method, turn):
    from .learning_checks import probe_key

    prop = state["proposal"]
    fact, roster = prop["fact"], prop.get("roster")

    def probe(kind, args, tables, purpose):
        key = probe_key(state, method, kind, args, tables)
        return kind, args, _tag(turn, "probe", key), purpose

    proposal = Proposal.model_validate(prop)
    facts = proposal.facts()
    if not facts:
        return
    if proposal.extended():
        request = turn.execution_request
        period = request.period if request else getattr(turn.body, "period", None)
        as_of = request.as_of if request else None
        for edge in [*proposal.relations, *(e for v in proposal.variants for e in v.relations)]:
            if edge.temporal_anchor == "period_end" and period is None:
                continue
            if (edge.temporal_mode == "as_of" or edge.temporal_anchor == "as_of_date") and as_of is None:
                continue
            parent = facts[edge.from_fact] if edge.from_fact else proposal.fact
            spec = edge.probe(parent, period=period, as_of=as_of)
            yield probe("check_relation_cardinality", spec.wire(), [spec.table, spec.dimension_table],
                        "role_attribution")
        for link in facts.values():
            if link.revision_mode in ("rows", "effective_view") or (as_of and not link.known_at_col):
                # TemporalProbeSpec cannot express this historical read. Never
                # substitute today's coverage for the requested cutoff.
                continue
            if not (link.revision_mode or link.known_at_col or link.cancelled_col or link.moved_day_policy):
                continue
            temporal = TemporalProbeSpec(
                table=link.table, day_col=link.day, key_cols=link.keys, revision_mode=link.revision_mode or "unique",
                revision_col=link.revision_col, cancelled_col=link.cancelled_col, known_at_col=link.known_at_col,
                period=period, as_of=as_of,
                require_continuous_increments=link.revision_mode == "increments",
            )
            yield probe("check_temporal_coverage", temporal.wire(), [link.table], "revision_coverage")

    for role in ("fact", "roster"):
        link = prop.get(role)
        if link and 0 < len(link["keys"]) <= 8:
            args = dict(table=link["table"], day=link["day"], keys=list(link["keys"]), dependent=None)
            yield probe("check_identity", args, [link["table"]], role + ".identity")
    if (roster and fact["table"] != roster["table"]
            and 0 < len(fact["keys"]) == len(roster["keys"]) <= 8):
        args = dict(table=fact["table"], day=fact["day"], keys=list(fact["keys"]),
                    other_table=roster["table"], other_day=roster["day"], other_keys=list(roster["keys"]))
        yield probe("check_correspondence", args, [fact["table"], roster["table"]], "observed_keys")
    fields = {f.table: set() for f in facts.values()}
    for variant in proposal.variants:
        fields[proposal.fact.table].update(t.field for branch in variant.population for t in branch)
        for part in variant.inputs().values():
            table = facts[part.fact_id].table if part.fact_id else proposal.fact.table
            fields[table].update(t.field for branch in part.where for t in branch)
            if part.field:
                fields[table].add(part.field)
    for table, columns in fields.items():
        names = sorted(columns)
        for offset in range(0, len(names), 8):
            args = dict(table=table, columns=names[offset:offset + 8])
            yield probe("profile", args, [table], "observed_columns")


def _actions(state, turn, fingerprint, period, method, trial_tag, probe, targets):
    # A handle is neither a dispatch nor a receipt. Only the original
    # Turn.evidence entry can account for the selection and unblock the turn.
    seen = {r["key"] for r in turn.usage["reads"]}
    if set(turn.usage.get("inquiry_actions", [])) - seen:
        return [], "awaiting_dispatch"
    remaining = turn.resources["remaining"]
    if not turn.consent or turn.kind == "trial":
        return [], "no_model_authorization"
    if (min(turn.steps_left, remaining["steps"], remaining["reads"], remaining["seconds"]) <= 0
            or remaining["output_tokens"] < 3200):
        return [], "budget_exhausted"
    candidates = []
    if trial_tag and turn.share_trial:
        candidates.append(("trial", {"period": period}, trial_tag, "joint_observation"))
    if probe and turn.share_values and (not state.get("trial") or turn.share_trial):
        if sum(r["kind"] == "probe" and r["status"] != "reused" for r in turn.usage["reads"]) < 3:
            candidates.extend(_probes(state, method, turn))
        elif not candidates:
            return [], "probe_limit"
    for use in [*turn.past, turn.usage]:
        for read in use["reads"]:
            seen.update([read["key"], read.get("resolved")])
    actions = []
    for kind, args, tag, purpose in candidates:
        if tag in seen:
            continue
        seen.add(tag)
        binding = dict(scope=turn.vector, method=method, read_key=tag, purpose=purpose,
                       target=fingerprint, obligations=targets, period=period if kind == "trial" else None,
                       extent="trial_window" if kind == "trial" else "snapshot_diagnostic")
        actions.append(dict(action_id=digest([kind, binding]), kind=kind, args=args, binding=binding))
    if actions:
        return actions, "investigate"
    if candidates:
        return [], "no_new_read"
    return [], "share_not_granted" if trial_tag or probe else "no_applicable_read"


def _gap(position, reason, scope):
    return dict(id=digest([scope, position]), position=position, status="unknown", reason=reason)


def _interview(turn, decisions, study, period):
    asked = {u.get("inquiry_question") for u in turn.past if u["interview"]}
    for decision in decisions:
        if decision["status"] != "necessary":
            continue
        change = next(r for r in decision["comparisons"] if r["status"] == "different")
        key = digest([study, decision["id"], period, change["condition"], change["keys"]])
        decision["question_id"] = key
        if key in asked:
            continue
        if not turn.consent or turn.kind == "trial":
            return "", "manual_only"
        remaining = turn.resources["remaining"]
        if min(turn.interviews_left, remaining["interviews"], remaining["seconds"]) <= 0:
            return "", "interview_limit"
        turn.usage["inquiry_question"] = key
        return (f"仅核对 {decision['position']}。相同条件下候选 {change['a']+1} 和 "
                f"{change['b']+1} 的执行结果有差异，请确认此处适用哪一项或补充依据。"), "interview"
    return "", "already_asked"


def exploratory(state, turn):
    request = turn.execution_request
    return bool(state.get("observed_only") or state.get("assurance_level") in ("L1", "L2")
                or state.get("requested_assurance") in ("L1", "L2")
                or request and request.requested_assurance in ("L1", "L2"))


async def inspect(state, turn):
    """Return a Host report for this live Turn. Do not put it into model messages."""
    require(state is turn.state and turn.record is not None and turn.input_hash == digest(state["materials"])
            and turn.usage["method"] == learning_turn.implementation(),
            "stale_inquiry", "查证任务、材料或版本已变更。", status=409)
    turn.settled()
    await turn.check()
    prop = state.get("proposal") or {}
    variants = prop.get("variants", [])
    shape = {k: prop.get(k) for k in ("name", "unit", "fact", "roster", "axes", "types")}
    extended = bool(variants and Proposal.model_validate(prop).extended())
    if extended:
        shape["semantic_projection"] = semantic_projection(prop).combined_digest
    scope = digest([turn.uid, turn.vector, registry.scope_of(state), shape])
    method = active("observation", True)["fingerprint"]
    request = getattr(turn.body, "period", None)
    period = request.wire() if request else None
    fingerprint = digest([scope, turn.action_id, turn.revision, turn.actor, turn.usage["method"], method,
                          turn.input_hash, prop, period, state.get("mandate"), state.get("notices"),
                          state.get("grounding"), state.get("locations"), state.get("trial"),
                          turn.share_values, turn.share_trial, turn.usage["reads"],
                          turn.usage.get("inquiry_actions", [])])
    feedback = tag = signed = None
    pending = []
    if not variants:
        reason = "missing_proposal"
    elif not prop.get("fact"):
        reason = "composite_unmeasured"
    elif not prop.get("roster"):
        reason = "missing_roster"
    elif extended and not state.get("trial"):
        # A legacy single-fact diagnostic cannot attest a role, lifecycle or rule-layer choice.
        reason = "trial_missing"
    elif not turn.pinned:
        reason = "unfixed_snapshot"
    else:
        try:
            registered = (state.get("mandate") or {}).get("status") == "confirmed"
            if registered:
                signed = await _registration(state, turn)
            if registered and (not signed or (period and period != signed["period"])):
                reason = "registration_unverified"
            else:
                # learning._advance resolves a missing manual period from the
                # signed agreement before passing it to trials.evaluate.
                if signed:
                    period = signed["period"]
                feedback, tag, reason = await _observation(state, turn, method, period)
        except (KeyError, IndexError, ValueError, TypeError, AttributeError):
            reason = "invalid_observation"
    decisions = learn_consequences.compare(variants, scope=scope, fingerprint=fingerprint, feedback=feedback)
    if reason:
        pending.append(_gap("observation", reason, scope))
    if signed and not reason and feedback:
        external = feedback["results"][0]["proof"].get("external", {})
        if (external.get("complete") is True and external.get("keys") == signed["members"]
                and external.get("period") == signed["period"] and external.get("registration") == signed["id"]):
            decisions = learn_consequences.compare(state["mandate"]["original"]["variants"],
                                                   scope=scope, fingerprint=fingerprint, feedback=None)
            for d in decisions:
                d.update(status="eliminated", reason="verified_registration", evidence=signed["id"],
                         missing=[], comparisons=[], window={"period": signed["period"], "fingerprint": fingerprint})
        else:
            pending.append(_gap("registration", "unverified_coverage", scope))
    else:
        pending.append(_gap("registration", "current_independent_basis_required", scope))
    for i, _ in enumerate(state.get("notices", [])):
        pending.append(_gap(f"notices[{i}]", "unverified_notice", scope))
    for i, _ in enumerate(prop.get("unresolved", [])):
        pending.append(_gap(f"unresolved[{i}]", "unverified_issue", scope))
    if not decisions and (state.get("question") or len(variants) > 1 or state.get("notices")):
        pending.append(_gap("alternatives", "missing_contrast", scope))
    for d in decisions:
        if d["window"]:
            d["window"].update(zone=state["zone"], scope=turn.vector, method=method,
                               receipts=digest(state["trial"]["receipts"]))
        if d["missing"] or d["status"] == "unknown":
            pending.append(_gap(d["position"], "missing_contrast" if d["missing"] else d["reason"], scope))

    await turn.check()
    need = any(d["status"] == "necessary" for d in decisions)
    probe = bool(variants and prop.get("fact") and (extended or reason in {"incomplete_observation", "missing_roster"}
                               or any(x["kind"] == "fact" for x in state.get("notices", []))))
    targets = [g["id"] for g in pending if g["reason"] in {
        "unverified_notice", "trial_missing", "missing_roster", "incomplete_observation"}]
    actions, stop = _actions(state, turn, fingerprint, period, method, tag, probe, targets)
    question = ""
    if need and not reason and not actions and stop != "awaiting_dispatch":
        question, stop = _interview(turn, decisions, [scope, method], feedback["period"])
    if not need and not tag and not probe and stop != "awaiting_dispatch":
        stop = "evidence_required" if reason else "no_necessary_question"
    # Exploratory studies may need a clarification before a roster or a
    # contrast exists. A question alone never discharges an evidence gap.
    can_clarify = exploratory(state, turn) or (variants and not prop.get("roster"))
    clarification = state.get("question") or prop.get("question")
    if (not question and can_clarify and clarification and turn.consent and turn.kind != "trial"
            and turn.interviews_left and stop not in ("already_asked", "awaiting_dispatch")):
        key = digest([scope, "clarification", clarification])
        if not any(u.get("inquiry_question") == key for u in turn.past if u["interview"]):
            question = clarification
            if not actions or turn.available_steps < turn.policy.reserve_reextract_steps + 3:
                turn.usage["inquiry_question"] = key
                stop = "clarification"
    checks = []
    if feedback:
        # Only diagnostic completeness for the measured projections. Never
        # let a matching pair certify the external population or its authority.
        for i, complete in enumerate(feedback["effects"]["complete"]):
            checks.append(dict(candidate=i, complete=complete is True, period=feedback["period"],
                               result=digest(feedback["results"][i]), scope=turn.vector,
                               receipts=digest(state["trial"]["receipts"])))
    return dict(fingerprint=fingerprint, decisions=decisions, gaps=pending, checks=checks,
                actions=actions, ask=bool(question), question=question, stop=stop)


def menu(report):
    """Opaque choices only. No material, field values, receipts or model-authored arguments."""
    return dict(fingerprint=report["fingerprint"],
                actions=[dict(action_id=row["action_id"], kind=row["kind"],
                              purpose=row["binding"]["purpose"], binding=digest(row["binding"]))
                         for row in report["actions"]])


async def select(state, turn, choice):
    """Consume one server-issued read handle. The caller dispatches via Turn.evidence."""
    require(type(choice) is dict and choice.keys() == {"action_id", "fingerprint"}
            and all(type(x) is str for x in choice.values()), "invalid_inquiry", "请只选择本轮列出的查证动作。")
    report = await inspect(state, turn)
    action = next((a for a in report["actions"] if choice["action_id"] == a["action_id"]), None)
    require(action and choice["fingerprint"] == report["fingerprint"], "invalid_inquiry",
            "查证动作已使用、已过期或不在本轮授权与额度内。", status=409)
    turn.usage.setdefault("inquiry_actions", []).append(action["binding"]["read_key"])
    return action
