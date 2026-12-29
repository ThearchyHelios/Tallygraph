"""Typed human decisions. Neither candidate language nor a source excerpt grants a rule."""
from __future__ import annotations

from copy import deepcopy
from datetime import date
from typing import Literal

from pydantic import Field, StrictBool, model_validator

from ..contracts import Contract, MemberValue, Period, digest, require
from ..tsm.knowledge import Proposal
from . import learn_obligation_core as core
from . import learn_dispositions


class Registration(Contract):
    item_ids: list[str] = Field(min_length=1, max_length=4096)
    period: Period
    members: list[tuple[date, list[MemberValue]]] = Field(min_length=1, max_length=50000)
    independent: StrictBool
    complete: StrictBool
    review: learn_dispositions.Review

    @model_validator(mode="after")
    def exact(self):
        if len(set(self.item_ids)) != len(self.item_ids):
            raise ValueError("登记项不得重复")
        seen, days = set(), set()
        for day, parts in self.members:
            key = (day, *parts)
            if (key in seen or not self.period.start <= day < self.period.end
                    or not parts or not all(part.strip() for part in parts)):
                raise ValueError("独立清单不得重复、缺键或超期")
            seen.add(key)
            days.add(day)
        if len(days) != self.period.days:
            raise ValueError("清单需逐日覆盖整个期间")
        return self


class Selection(Contract):
    action: Literal["register", "withdraw", "restore", "defer"]
    version: str = Field(min_length=1, max_length=128)
    option_id: str | None = Field(default=None, max_length=128)
    registration_id: str | None = Field(default=None, max_length=128)
    registration: Registration | None = None

    @model_validator(mode="after")
    def fields_for_action(self):
        expected = {"action", "version"}
        if self.action == "register":
            expected.update(("option_id", "registration"))
            if not self.option_id or self.registration is None:
                raise ValueError("请逐项确认原展示选项")
        elif self.action != "defer":
            expected.add("registration_id")
            if not self.registration_id:
                raise ValueError("请指定需要变更的原登记")
        if self.model_fields_set != expected:
            raise ValueError("缺少操作字段或存在不属于该操作的字段")
        return self


def execution(proposal, index):
    # Text, hypotheses and citations are deliberately absent from this projection.
    rule = proposal["variants"][index]
    return {**{k: proposal[k] for k in ("name", "unit", "fact", "roster", "axes", "types")},
            **{k: rule[k] for k in ("population", "left", "right")}}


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


def selected(m, option):
    prop = m["original"]
    i = option["index"]
    return dict(prop, variants=[prop["variants"][i]], question="", unresolved=[]), [m["positions"][i]]


def eligible_offer(state, m):
    original = m["original"]
    if (state.get("observed_only") or original["unresolved"] or state.get("notices") or not original["roster"]
            or (original["question"] and len(original["variants"]) < 2)):
        return False
    a, b = original["fact"], original["roster"]
    first, second = (state["tables"][x["table"]] for x in (a, b))
    return bool(len(a["keys"]) == len(b["keys"]) and first["source_id"] != second["source_id"]
                and all(t.get("source") and t.get("domain") and t.get("snapshot_id")
                        for t in (first, second)) and first["snapshot_id"] != second["snapshot_id"])


def actions(state, m):
    if m["status"] == "withdrawn":
        return ["restore"]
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
    choices = list(options(m))
    available = actions(state, m) if allowed else []
    if "register" in available:
        for option in choices:
            try:
                option["review"] = learn_dispositions.checklist(state, option, for_choice=True)
            except (KeyError, ValueError, TypeError, Refusal):
                # Missing historical positions must not prevent reading or withdrawal.
                available.remove("register")
                break
    return {**{k: m[k] for k in ("issue_id", "version", "status")},
            "options": choices, "actions": available,
            "receipt": receipt, "period": signed.get("agreement", {}).get("period"),
            "confirmed_option": signed.get("option_id")}


def validate_agreement(option, agreement):
    reg = Registration.model_validate(agreement)
    require(reg.complete and reg.independent
            and {item["id"] for item in option["items"]} == set(reg.item_ids)
            and all(len(parts) == len(option["execution"]["fact"]["keys"]) for _, parts in reg.members),
            "registration_incomplete", "请逐项签认完整规则、两侧独立来源及全期间有序应报键。")


def apply_selection(state, issue, choice, *, task_id, revision, action_id, actor, authority):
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
        restoring = choice.action == "restore"
        option_id = prior["option_id"] if restoring else choice.option_id
        option = next((o for o in options(m) if o["id"] == option_id), None)
        require(option and eligible_offer(state, m), "option_missing", "当前候选不能用于登记。")
        agreement = prior["agreement"] if restoring else choice.registration.wire()
        validate_agreement(option, agreement)
        if not restoring:
            learn_dispositions.reviewed(state, option, agreement, for_choice=True)
            learn_dispositions.snapshot(state)
        signed = dict(action_id=action_id, actor=actor, authority=authority, revision=revision,
                      kind=choice.action, option_id=option_id, agreement=agreement,
                      replaces=prior.get("registration_id"), rule=deepcopy(option["execution"]))
        # Generated once from the registration, before any evidence is resolved.
        signed["policy"] = digest(policy(state, signed)["controls"])
        signed["registration_id"] = digest([task_id, m["version"], signed])
        m.update(signed=signed, status="confirmed")
        state["proposal"], state["locations"] = selected(m, option)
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
    if (not option or not eligible_offer(state, m) or signed["rule"] != option["execution"]
            or signed["policy"] != digest(policy(state, signed)["controls"])
            or signed["actor"] != m["actor"] or m["scope"] != scope_of(state)
            or m.get("answers") != digest(state.get("answers", []))
            or m["material"] != digest(state["materials"]) or state.get("question")
            or selected(m, option) != (state.get("proposal"), state.get("locations"))
            or signed["registration_id"] != digest([m["task_id"], m["version"],
                                                   {k: v for k, v in signed.items() if k != "registration_id"}])):
        return None
    validate_agreement(option, signed["agreement"])
    return signed


def coverage(state):
    signed = confirmed(state)
    if signed:
        return dict(id=signed["registration_id"], period=signed["agreement"]["period"],
                    members=digest(sorted((day, *parts) for day, parts in signed["agreement"]["members"])))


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
    yield "@control", "independent", ["human", "catalog"]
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
    return dict(version=digest(controls), coverage="closed" if agreement["complete"] else "unknown",
                controls=controls, evidence=[])


def obligations(state, signed):
    """Bind the complete frozen controls against the independently compiled execution."""
    snapshot = policy(state, signed)
    agreement = signed["agreement"]
    actual = execution(state["proposal"], 0)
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
    match = (basis["period"] == window and basis["members"] == actual == proof["keys"]
             and proof["complete"] is True and proof["membership"] == digest(list(members.items())))
    return dict(result, proof=dict(proof, external=dict(registration=basis["id"], period=window,
                                                      keys=actual, complete=match))), members


def _facts(state, signed):
    trial = state.get("trial") or {}
    feedback = trial.get("feedback") or {}
    vector = trial.get("vector") or {}
    expected = {state["tables"][signed["rule"][slot]["table"]]["source_id"]:
                state["tables"][signed["rule"][slot]["table"]] for slot in ("fact", "roster")}
    pins = len(expected) == 2 and set(expected) == set(vector) and all(
        pin.get("sha") and pin.get("snapshot") == expected[k]["snapshot_id"]
        and pin.get("source") == expected[k]["source"] and pin.get("domain") == expected[k]["domain"]
        for k, pin in vector.items())
    results = feedback.get("results", [])
    result = results[0] if len(results) == 1 else {}
    proof = result.get("proof", {})
    basis = coverage(state)
    size = len(signed["agreement"]["members"])
    good = (pins and basis and "issue" not in result and result.get("value") is not None
            and feedback.get("period") == basis["period"]
            and proof.get("complete") is True and proof.get("expected") == proof.get("observed") == size
            and proof.get("keys") == basis["members"] and proof.get("membership")
            and proof.get("contexts") and not any(proof["differences"].values())
            and proof.get("external") == dict(registration=basis["id"], period=basis["period"],
                                               keys=basis["members"], complete=True))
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
    signed_ids = {item: i for i, item in enumerate(signed["agreement"]["item_ids"])}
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
                if c["purpose"] == "@control" and signed["agreement"]["independent"]:
                    start = len(signed_ids)
                elif c["purpose"] == "@coverage" and signed["agreement"]["complete"]:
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
    kinds = {"@decision": "assumption", "@coverage": "fact", "@source": "fact", "@execution": "derivation"}
    report["claims"] = {k: kinds.get(v["purpose"], "norm") for k, v in controls.items()}
    report["evidence"] = snapshot["evidence"]
    return report


def review_receipt(state):
    """A bounded audit locator for the draft. Never disclose the signed member list."""
    signed = confirmed(state)
    require(signed, "registration_missing", "未找到同版完整登记。")
    return dict(id=signed["registration_id"], revision=signed["revision"], decision=signed["kind"],
                issue=state["mandate"]["issue_id"], action=signed["action_id"],
                option=signed["option_id"], grant=signed["authority"], scope=scope_of(state),
                period=signed["agreement"]["period"], obligations=signed["policy"],
                keys=coverage(state)["members"], trial=state["trial"]["binding"],
                omission_review=digest(signed["agreement"]["review"]))
