"""Durable study knowledge. An observation, interview, answer and decision are distinct events."""
from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import replace
from functools import cached_property

from ..contracts import Refusal, digest, require
from .learn_claim_evidence import dependencies, project_evidence, stale
from .learn_claim_guard import atoms, contrast, edit_for, exact_atom, family, protected, required_endpoint, satisfies
from .learn_claims import (
    Subjects, alternative_key, append_event, distinguishable, overlaps,
    publish, question_terms, replay, same_subject, signature, statements,
)
from .learn_decision import (
    affirmative, boundary, choice_paths, components, description_conflicts, description_differences, executable_choices,
    indirect_withdrawal, mentions_withdrawal, named_indices, ordinal, parse, position, positioned, previous_vote, references,
    selector_spans, withdrawal, withdrawal_object, withdrawal_owner,
)
from .learn_review import (
    INPUTS, MEASURE, SLOTS, UNCERTAIN, anchors, atom_key, candidates, covers, differing, effects, facets, guess,
    matches, report_matches, slot_match, terms,
)
from .learn_sources import HISTORICAL, HYPOTHETICAL, LIMIT, MISSING, OBSERVED, ROLES, Sources, prose, ref, roles, root

IMPACT = {
    "identity": "改变同一业务日内哪些记录代表同一对象。", "time": "改变记录所属业务日和可比期间。",
    "roster": "决定能否逐日核清应报和实报，缺报不能算作零。", "unit": "改变结果的量纲或展示倍率。",
    "population": "改变所有输入共同覆盖的对象。", "left": "改变第一输入的计入对象或计入量。",
    "right": "改变分母的计入对象或计入量。", "condition": "改变记录的计入资格或例外。",
    "scope": "改变业务决定的适用范围或期间。", "axes": "改变对象的分组归属。",
    "types": "改变原值的业务类型和比较结果。", "name": "改变所指业务概念。",
    "goal": "决定应当计算的业务量及其范围。",
}
CLOSED = ("decided", "evidenced", "superseded")
UNDECIDED = rf"{UNCERTAIN}|暂缓|再议|再查|不决定|无法回答|不知道|待查|可能|再说|待补|不确定|另议|再确认|暂不"
NARROW = r"仅本次查询|仅作试算|临时|仅限本期|单次查询|仅供|仅本期|仅适用|仅对|\b(?:temporary|only for)\b"


# A fragment cannot confer present authority when the complete utterance
# explicitly denies its validity or defers the decision.
VOID = r"作废|撤销|撤回|废止|否决|失实|不实|无效|伪造|失效|取消原决定|\b(?:withdrawn|revoked|void|retracted)\b"
REFERENCE = rf"{HISTORICAL}|{HYPOTHETICAL}|提案|草拟|假设|虚构|传言|转述|传闻"
ASIDE = re.compile(
    rf"{REFERENCE}|并未决定|未作决定|尚未决定|"
    r"(?:再|另|以后|稍后|之后|待|暂缓|尚未|还没|不作)(?:行|作出|做出|作|做|定)?(?:决定|裁定|裁决|定夺|确认|表决)"
    r"|(?:仅|只)(?:用作|作|为|供)(?:讨论|演示|测试|假设|说明|参考)", re.I)
NONBINDING = re.compile(rf"{ASIDE.pattern}|{VOID}", re.I)
DENIED = rf"(?:不|未|没有|并未|无需)(?:得|可|能|予|会|被|曾|再)?(?:{VOID})"


def prior_program(state):
    if state.get("proposal"):
        return state["proposal"]
    if base := state.get("base"):
        return {**{k: v for k, v in base.items() if k != "rule"}, "variants": [base["rule"]]}
    return None


def proposal_input(stored):
    """Return DNF to the small, original model wire before revalidation."""
    result = deepcopy(stored)
    for rule in result["variants"]:
        for side, expr in terms(rule):
            branches = [branch[0] if len(branch) == 1 else {"all": branch} for branch in expr]
            value = {"any": branches} if len(branches) > 1 else next(iter(branches), None)
            if side == "population":
                rule[side] = value
            elif rule.get(side):
                rule[side]["where"] = value
    return result


def live(issue):
    # A challenge blocks new use, but cannot silently change a recorded vote.
    return bool(issue.get("concern")) or issue["state"] not in CLOSED


def unusable(answers, pointer):
    """Only the active span of an answer can support a claim at this citation."""
    for answer in answers:
        if not overlaps(answer["ref"], pointer):
            continue
        if not any(a["state"] in ("fact", "lead", "decision", "correction", "received")
                   and overlaps(a.get("basis", a["ref"]), pointer)
                   for a in answer.get("parts", (answer,))):
            return True
    return False


def linked_display(item, asked):
    """Only an independently grounded pair may expose a conflict as choices."""
    if not item.get("conflicts"):
        return True
    proof = asked.get("subject", {}).get("dispute")
    return (bool(proof) and [proof["pair"]] == item["conflicts"] and proof["order"] == asked["order"]
            and asked["options"] == 2 and all(p in asked["refs"] for p in proof["pair"]))


def offered_choices(state, issue_id, *, include_execution=False):
    """Derive the response controls from the exact interview, never a later draft."""
    ledger = state.get("knowledge") or {}
    item = next((i for i in ledger.get("issues", ()) if i["id"] == issue_id), None)
    if (not item or item.get("kind") != "decision" or not (item["state"] in ("asked", "partial") or item.get("concern"))
            or not item.get("interview")):
        return
    events = ledger.get("events", ())
    asked = next((e for e in events if e["id"] == item["interview"] and e["kind"] == "asked"), None)
    if (not asked or asked["value"]["issue_id"] != issue_id or asked["revision"] < item.get("reopened", 0)
            or asked["source"] != ledger.get("source") or not linked_display(item, asked["value"])):
        return
    displays = [e for e in events if e["kind"] == "options" and e["dependencies"] == [asked["id"]]]
    if len(displays) != 1:
        return
    display, = displays
    for event in (asked, display):
        if (event["revision"] != asked["revision"] or event["scope"] != ledger.get("scope")
                or event["source"] != asked["source"]
                or event["id"] != digest({k: v for k, v in event.items() if k != "id"})):
            return
    prop = display["value"]
    order = [digest(plan) for plan in effects(prop)]
    question = asked["value"]
    if (len(order) != question["options"] or description_conflicts(
            prop, state["tables"], focus=question["paths"], question=question["question"])
            or question["order"] and question["order"] != order):
        return
    offer = {"revision": asked["revision"], "question": question["question"], "variants": deepcopy(prop["variants"])}
    if include_execution:
        offer["execution"] = executable_choices(prop, focus=question["paths"])
    return offer


def scoped_choice(options, hits, paths, obligations):
    """A reply can determine one predicate without picking an entire draft.

    Require the same complete, mandatory occurrence in every matching rule.
    A shared atom in one disjunct, an incidental bound or a field name alone
    gives no authority to choose a projection.
    """
    unique = hits[0] if len(hits) == 1 else None
    if not hits or len(paths) != 1 or len(obligations) != 1:
        return unique
    need, = obligations
    path, = paths
    side = root(path)
    if (need.kind != "test" or not need.field or need.period or side not in INPUTS
            or path != side + "." + need.field or not slot_match(need.slot, path)):
        return unique
    branches = [dict(terms(v))[side] for v in options]
    related = [i for i, expr in enumerate(branches)
               if any(exact_atom(t, need) for branch in expr for t in branch)]
    if len(related) < 2:
        return unique
    if hits != related or len(hits) == len(options):
        return None
    occurrences = set()
    for i in hits:
        for branch in branches[i]:
            own = [t for t in branch if t["field"] == need.field]
            if len(own) != 1 or not exact_atom(own[0], need):
                return None
            occurrences.add(atom_key(own[0]))
    return tuple(hits) if len(occurrences) == 1 else None


def choose(response, proposal, paths, book, *, recorded=()):
    """Ground a complete choice in the display, independently of trial values."""
    if not proposal or len(proposal["variants"]) < 2:
        return None
    options = proposal["variants"]
    recorded = list(recorded)
    selection = references(response, options, paths, book, recorded)
    if selection is None:
        return None
    allowed, explicit, speakers, requirements = selection
    if speakers:
        if len(speakers) != 1:
            return None
        speaker = re.escape(next(iter(speakers)))
        claims = [n for _, n in recorded if n.choice and n.kind == "test"
                  and any(slot_match(n.slot, k) for k in paths)
                  and re.match(r"^\s*" + speaker + r"\s*(?:建议|提议|主张|认为|称)", n.text(book))]
        indicated = {i for i, rule in enumerate(options)
                     if claims and all(matches(n, proposal, rule, book, {}) for n in claims)}
        if len(indicated) != 1:
            return None
        allowed &= indicated
    hits = [i for i, rule in enumerate(options)
            if i in allowed and all(matches(n, proposal, rule, local, {})
                                    or required_endpoint(n, proposal, rule) for n, local in requirements)]
    if explicit:
        return hits[0] if len(hits) == 1 else None
    return scoped_choice(options, hits, paths, [n for n, _ in requirements])


def polarity(text):
    answer = text.strip(" 。.!！").lower()
    answer = re.sub(r"[，, ]*(?:按|依照)?(?:该|此|这个|这一|上述|以上)(?:条件|规则|口径|建议|方案|解释)"
                    r"(?:执行|办理|处理)?$", "", answer)
    if answer in ("是", "是的", "对", "同意", "确认", "yes"):
        return True
    if answer in ("否", "不是", "不同意", "不用", "no"):
        return False
    return None


def holds(need, required, proposal, rule, book):
    """A confirmed filter must hold in every branch, even on the first proposal."""
    if not need:
        return False
    if need.kind != "test":
        return required and matches(need, proposal, rule, book, {})
    expr = dict(terms(rule)).get(root(need.slot))
    if expr is None:
        return False
    if not required:
        # Rejecting an optional filter is not an instruction to invert it.
        rejected = {need.value, *need.alternatives}
        return not any(t["field"] == need.field and (
            not t["values"] or rejected.intersection(str(x) for x in t["values"]))
            for branch in expr for t in branch)
    return bool(expr) and all(any(t["field"] == need.field and len(t["values"]) <= 1 and covers(t, need)
                                  for t in branch) for branch in expr)


def _occurrences(needs):
    # Two comparisons in one clause share offsets but have different indices.
    out = {}
    for need in needs:
        if not need.background and need.kind in ("test", "input", "unit", "day", "key"):
            out.setdefault(need.start, []).append(need)
    return out


def _locate(occurrences, book, support):
    pointer, index = support
    group = occurrences.get(pointer[0], [])
    if 0 <= index < len(group) and group[index].cite(book) == pointer:
        return group[index]


def _selected_rule(row, vote, display):
    """Recover exactly the addressed projection of the sealed alternatives."""
    if not vote or not display or vote.get("interview") != row.get("interview"):
        return
    indices = [vote["choice"]] if "choice" in vote else vote.get("matching_options", [])
    plans = effects(display)
    if not indices or not all(0 <= i < len(plans) for i in indices):
        return
    index = indices[0]
    if "choice" in vote and vote.get("choice_id") != digest(plans[index]):
        return
    paths = vote["applies"]
    if (not paths or any(row["selected"] != {p: plans[i].get(p) for p in paths} for i in indices)
            or row.get("contrast") != contrast(display, paths, index)):
        return
    return display["variants"][index]


def _applied_revision(row, answer):
    return (row["state"] == "evidenced" and row["kind"] == "decision" and answer is not None
            and answer["state"] == "correction" and bool(answer.get("replaces"))
            and row.get("report") == row.get("answer") == answer["revision"])


def _matches_report(row, answer, proposal, book):
    """Check a statement at its own position, including a menu-free decision."""
    text = book.read(answer.get("basis", answer["ref"]))
    if not text:
        return False
    addressed = (row["kind"] == "decision" and answer["state"] in ("decision", "correction")
                 and len(answer["applies"]) == 1)
    slot = answer["applies"][0] if addressed else row["slot"]
    needs = [n for n in statements(text, book) if slot_match(n.slot, slot)]
    if not needs or any(n.choice or n.background or n.period for n in needs):
        return False
    if answer["state"] == "fact" and not Knowledge.report_target(row, needs):
        return False
    source = Sources({"materials": text, "tables": book.tables})
    for need in needs:
        if addressed and need.kind == "test" and root(need.slot) == "condition" and root(slot) in INPUTS:
            need = replace(need, slot=root(slot)+"."+need.field)
        if not all(report_matches(need, proposal, v, source) for v in proposal["variants"]):
            return False
    if root(slot) in ("identity", "time", "roster"):
        link = proposal.get("roster" if root(slot) == "roster" else "fact")
        return bool(link and all(n.kind == "key" and n.value in link["keys"]
                                 or n.kind == "day" and n.value == link["day"] for n in needs))
    return True


def _matches_decision(row, proposal, plans, book, locate, vote, display):
    if not vote:
        return False
    if _applied_revision(row, vote) or "selected" not in row and "polar" not in row:
        return _matches_report(row, vote, proposal, book)
    original = None
    if "selected" in row:
        original = _selected_rule(row, vote, display)
        if original is None:
            return False
    if not all(satisfies(row, plan, rule, original) for plan, rule in zip(plans, proposal["variants"])):
        return False
    if "polar" in row:
        need = locate(row["support"][0]) if row.get("support") else None
        return all(holds(need, row["polar"], proposal, rule, book) for rule in proposal["variants"])
    return True


def decision_gaps(state, *, book=None) -> list[dict]:
    """Replay accepted answers against the actual draft without opening a turn.

    Held drafts have no current effect. Pending items (including challenged
    votes) are reported separately by the existing interview projection.
    """
    prop = state.get("proposal")
    ledger = dict(state.get("knowledge") or {})
    if not prop or not prop.get("variants") or not ledger:
        return []
    damaged = False
    try:
        replay(ledger)  # Replaces only top-level views on the private copy.
    except Refusal:
        damaged = True
    answers = {(part["issue_id"], part["revision"]): part for answer in ledger.get("answers", ())
               for part in answer.get("parts", (answer,)) if part["state"] in ("decision", "correction")}
    rows = [r for r in ledger.get("issues", ()) if not live(r)
            and (r["state"] == "decided" or _applied_revision(r, answers.get((r["id"], r.get("answer")))))]
    if damaged:
        return [dict(slot=r["slot"], issue_id=r["id"], reason="决定事件或引用顺序不一致，请恢复原访谈记录。")
                for r in rows]
    if not rows:
        return []
    events = {e["id"]: e for e in ledger.get("events", ())}
    plans = effects(prop)
    if book is None:
        book = Sources(state)
    occurrences = _occurrences(anchors(book)) if any("polar" in r for r in rows) else {}
    focus = {path for r in rows for path in r["paths"] or [r["slot"]]}
    differences = list(description_differences(prop, book.tables, focus=focus))

    def locate(support):
        return _locate(occurrences, book, support)

    gaps = []
    for row in rows:
        answer = answers.get((row["id"], row.get("answer")))
        interview = events.get(answer.get("interview", row.get("interview"))) if answer else None
        display = events.get(answer.get("display")) if answer else None
        paths = answer["applies"] if answer else row["paths"]
        gap = dict(slot=paths[0] if len(paths) == 1 else row["slot"], issue_id=row["id"])
        if answer:
            gap["ref"] = list(answer.get("basis", answer["ref"]))
        if (not interview or interview["kind"] != "asked" or interview["value"]["actor"] != answer["actor"]
                or interview["revision"] >= answer["revision"] or not book.read(answer["ref"])
                or not book.read(gap["ref"]) or not answer["ref"][0] <= gap["ref"][0] < gap["ref"][1] <= answer["ref"][1]
                or display and (display["kind"] != "options" or display["dependencies"] != [interview["id"]]
                                or display["source"] != interview["source"] or display["revision"] != interview["revision"])):
            gap["reason"] = "当前决定无法对应原访谈、答复人或原话，请恢复该版记录后重核。"
        elif not _matches_decision(row, prop, plans, book, locate, answer, display and display["value"]):
            gap["reason"] = "执行条件与当前决定不一致，请恢复所选条件或基于原访谈明确修订。"
        elif any(slot_match(slot, p) for _, slot in differences for p in paths):
            gap["reason"] = "候选说明与该项决定的执行条件不一致，请按实际执行内容更正说明。"
        else:
            continue
        gaps.append(gap)
    return gaps


def scoped(slot, scope, response, book):
    """A free-text scope cannot expand the affected position."""
    if not scope or scope in ("task", "本任务", "当前任务", "本次", "本定义", "本次任务"):
        return True
    if root(scope) in SLOTS:
        return slot_match(slot, scope) and ("." not in scope or scope.partition(".")[2] in book.columns)
    cue = guess(scope, book, "")
    if not cue or not slot_match(slot, cue) or root(cue) not in ROLES:
        return False
    field = cue.partition(".")[2]
    return bool(re.fullmatch(r"(?:本任务|本定义|当前任务)?(?:的)?(?:" + ROLES[root(cue)] + r")\s*"
                             + re.escape(field), scope, re.I))


def covers_paths(paths, scope, text, book, display):
    return bool(paths) and (all(scoped(path, scope, text, book) for path in paths)
                            or bool(display) and position(scope, display["variants"], paths, book) == "")


def same_predicate(need, original):
    """An omitted role may be supplied by the cited occurrence, nothing else."""
    return (original and original.kind == need.kind == "test" and root(original.slot) in INPUTS
            and original.field == need.field and slot_match(original.slot, need.slot)
            and signature(replace(need, slot=original.slot)) == signature(original))


def withdrawn_predicate(piece, book):
    """A reference to a document or a column alone is not a business vote."""
    if piece.act != "withdraw" or withdrawal(piece):
        return None
    parts = parse(piece.payload)
    needs = statements(piece.payload, book)
    if (len(parts) == 1 and parts[0].act == "statement" and len(needs) == 1
            and needs[0].kind == "test" and affirmative(parts[0], needs)):
        return needs[0]


def requests_evidence(text):
    """Conservative fallback for an unlabelled reply. Never infers a decision."""
    if re.search(r"不用|无需|不需要|不必|无须|不要求|\b(?:no need|do not|don't)\b", text, re.I):
        return False
    return bool(re.search(
        r"(?:请先|还需|需要先|需先|先要|要先|等到|等待|须先|先看|先查|需要更多|需要补充)"
        r"[^。！？\n]{0,36}?(?:补证|查证|核对|证据|资料|试算|数据|影响|差异|后果|反例|样本|明细|结果|对比)"
        r"|(?:试算|核对|补证|查证|证据|资料|数据|结果|对比)[^。！？\n]{0,24}?(?:之后|后|才能|再)(?:再|做|作)?(?:决定|判断|选择|确认)"
        r"|\b(?:need|show me|please check)\b.{0,35}\b(?:evidence|data|examples?|consequences?|results?)\b",
        text, re.I))


def answer_signal(response, slot, book):
    if not response.strip() or re.search(UNDECIDED, response, re.I):
        return False
    if re.fullmatch(r"好(?:的)?|收到|继续|谢谢|请继续|同上|看情况|已阅|如前|ok|[-。？！?. ]+", response, re.I):
        return False
    if re.search(r"[?？]", response):
        return False
    if ordinal(response, 5) is not None:
        return True
    cue = guess(response, book, "")
    if cue and root(slot) != "goal" and not slot_match(slot, cue):
        return False
    field = slot.partition(".")[2]
    if field and book.fields(response) and field not in book.fields(response):
        return False
    return bool(cue or book.fields(response) or re.search(
        rf"{MEASURE}|选|采用|按|同意|不同意|纳入|沿用|改为|排除|^(?:是|否|包含|不含|保留|不用|不保留|yes|no)[。.]?$",
        response, re.I))


class Knowledge:
    def __init__(self, state, turn, book):
        self.turn, self.book = turn, book
        self.rev = turn.revision
        self.last = prior_program(state)
        self.base = state.get("base")
        self.actions = []
        self.new = None
        self.carry = state.get("question", "")
        prev = deepcopy(state.get("knowledge") or {})
        scope = digest([turn.uid, turn.actor, state["object"], state.get("previous")])
        if prev:
            require(prev.get("scope") == scope, "scope_changed", "学习主体或任务已变化，请重新核对权限。", status=403)
            require(prev.get("version") == 1 and prev.get("revision", 0) < self.rev,
                    "knowledge_version", "学习记录版本不匹配，请恢复原任务。")
            size, stamp = prev["material"]
            require(digest(book.text[:size]) == stamp, "material_changed", "原文引用已失效，请恢复该任务的资料版本。")
            self.last = state.get("proposal") or prev.pop("held", None) or self.last
        self.ledger = prev or {"version": 1, "scope": scope, "issues": [], "answers": [], "trials": [],
                               "restricted": [], "excluded": [], "claims": [], "shared_data": bool(state.get("probes"))}
        self.before = replay(self.ledger)
        self.issues = self.ledger["issues"]
        self.answers = self.ledger["answers"]
        for start, end in self.ledger.get("seen", []):
            book.shown.update(i for i, t in enumerate(book.parts) if start <= t.start and t.end <= end)
        goal = next((t for t in book.parts if not t.background and re.search(MEASURE, t.body, re.I)),
                    book.parts[0] if book.parts else None)
        self.goal = self.ledger.setdefault("goal", goal.body[:140] if goal else "")
        if goal:
            self.ledger.setdefault("goal_ref", book.reference(goal))
        self.source = digest([state["tables"], state.get("zone")])
        self.pins = dependencies(state["tables"], state.get("zone"))
        if prev and prev.get("source") != self.source:
            self.actions.append("来源批次或目录已变更，重新核验数据证据。")
            for proof in self.ledger["excluded"]:
                if proof["kind"] == "counterexample" and stale(proof.get("pins"), self.pins):
                    proof["current"] = False
            for item in self.issues:
                if item["state"] == "evidenced" and item.get("data") and stale(item.get("pins"), self.pins):
                    item.update(state="open", reason="来源已变更", reopened=self.rev)
        self.ledger.update(material=[len(book.text), digest(book.text)], revision=self.rev, source=self.source)
        if self.carry and not prev and not self.base:
            # Legacy questions have no attestation of actual interview or actor.
            self.issue(guess(self.carry, book), "decision", self.carry, reason="旧版待核，未推断访谈历史")
        if turn.incoming:
            self.receive(turn.incoming, state.get("progress", {}).get("issue_id"))
            if self.new["kind"] == "correction" and self.new["state"] == "unbound" and not self.new["issue_id"]:
                self.retract_original(state)
            if (self.new["kind"] == "correction" and self.new["state"] == "partial"
                    and not self.new["issue_id"] and not self.new["scope"] and not self.pending()
                    and state.get("review_basis") and state.get("proposal")
                    and (state.get("knowledge") or {}).get("source") == self.source):
                # A pure restatement cannot authorize a replacement, resolve
                # an unrelated decision or bring back expired trial evidence.
                from .learn_evidence import identity, source_confirmation
                relation = self.ledger.get("relation", {})
                if (relation.get("pair") == identity(self.last) and not relation.get("pending")
                        and source_confirmation(book, self.last, self.new["ref"])):
                    self.new.update(state="confirmation", no_change=True, relation=digest(relation))
            self.answer_effect(turn.incoming)
            if self.new["kind"] in ("correction", "decision") and self.new["state"] in (
                    "partial", "limited", "out_of_scope", "unbound") and not self.pending() and not self.new.get("no_change"):
                slot = guess(turn.incoming["response"], self.book)
                self.issue(slot, "unknown", reason="尚无法把本次补充限定在对应位置或范围", refs=[self.new["ref"]])

    @cached_property
    def subjects(self):
        return Subjects(self.book)

    def issue(self, slot, kind, question="", *, reason="", refs=(), impact="", paths=(), options=()):
        """Find the obligation, independently of the latest proposal's ordering."""
        return self._issue(slot, kind, question, reason=reason, refs=refs, impact=impact, paths=paths, options=options)

    def _issue(self, slot, kind, question="", *, reason="", refs=(), impact="", paths=(), options=(),
               assertion=None, conflict=None):
        paths = sorted(set(paths or (differing(options) if options else ())))
        if options and question and len(paths) > 1:
            focused = self.subjects.focus(slot, question, paths)
            for other in sorted(set(paths) - set(focused)):
                self.issue(other, kind, paths=[other], options=options, reason="另有未访谈的业务差异")
            if not focused:
                return self.issue(slot, "unknown", reason="问题未定位单项业务差异", refs=refs)
            paths = focused
        refs = [list(p) for p in refs if self.book.read(p)]
        subject, refs = self.subjects.describe(slot, question, refs, paths, options)
        if assertion:
            subject.update(assertions=[assertion], premises=[assertion])
        if conflict:
            # One shared clause may belong to several independent pairs.
            found = [r for r in self.issues if r["slot"] == slot and (
                conflict in r.get("conflicts", ()) or not r["asked"]
                and r.get("subject", {}).get("dispute", {}).get("pair") == conflict)]
        else:
            proof = (self.subjects.dispute(slot, question, refs, paths, options, unusable=self.unusable)
                     if kind == "decision" else None)
            found = []
            if proof:
                subject["dispute"] = proof
                found = [i for i in self.issues if i.get("conflicts") == [proof["pair"]] and i["slot"] == slot]
            if not found:
                found = [i for i in self.issues if not (options and i.get("conflicts"))
                         and same_subject(i, slot, kind, question, subject, refs, paths)]
        if not found and paths and not refs and kind == "decision":
            found = self.option_rows(paths, subject, options)
        if not found and question and not refs and not options and self.new and self.new.get("conflicting"):
            found = [r for r in self.pending() if r.get("reopened") == self.rev and r.get("conflicts")
                     and slot_match(slot, r["slot"]) and self.new["ref"][0] < r["conflicts"][-1][1][1]]
        identity = digest([self.ledger["scope"], slot, kind, subject, refs, paths,
                           "" if subject["offer"] else question or reason])
        exact = [i for i in self.issues if i.get("origin") == identity]
        row = found[0] if len(found) == 1 else next(iter(exact), None)
        if row is None:
            row = {"id": "i_" + identity[:20], "origin": identity, "subject": subject, "slot": slot, "kind": kind,
                   "state": "open", "since": self.rev, "question": "", "asked": [], "refs": [],
                   "impact": impact or IMPACT[root(slot)], "reason": reason, "paths": []}
            self.issues.append(row)
        if live(row):
            if (options and question and row["asked"] and row["asked"][-1]["revision"] < self.rev
                    and (prior := self.interview(row)) and prior["options"] and not self.display(row)):
                # A contradictory or unbound display gave no usable order.
                # Preserve that event and allow a corrected comparison.
                row["reopened"] = self.rev
            if (options and question and self.new and self.new["state"] == "withdrawal"
                    and row["id"] == self.new["issue_id"]):
                # A fresh comparison after withdrawal has its own revision.
                # Never project the earlier order onto the new question.
                row["reopened"] = self.rev
            if question and (not row["asked"] or row.get("reopened") == self.rev):
                row["question"] = question[:700]
            elif question and question != row["question"] and question not in row.get("aliases", ()):
                row.setdefault("aliases", []).append(question)
            if reason:
                row["reason"] = reason[:180]
            if impact:
                row["impact"] = impact[:180]
            if row["kind"] == "unknown":
                row["kind"] = kind
            for pointer in refs:
                if pointer not in row["refs"]:
                    row["refs"].append(pointer)
            row.setdefault("subject", {}).update({k: v for k, v in subject.items() if v})
            if paths and (not row["asked"] or row.get("reopened") == self.rev):
                row["paths"] = paths
                if options:
                    row["order"] = [digest(v) for v in options]
                    row["options"] = len(set(row["order"]))
        return row

    def option_rows(self, paths, subject, options):
        """Attach displayed contrasts to independently located source choices."""
        result = []
        for row in self.issues:
            prior = row.get("subject", {})
            if (row["kind"] != "decision" or row.get("conflicts") or not row["refs"]
                    or prior.get("offer") and subject["offer"]
                    or not any(slot_match(row["slot"], p) for p in paths)):
                continue
            needs = [n for n in self.subjects.needs if n.choice and n.kind in ("test", "input")
                     and any(overlaps(n.cite(self.book), p) for p in row["refs"])
                     and any(slot_match(n.slot, p) for p in paths)]
            if options:
                # No inverse lookup of a hash or interpretation of a model label.
                # Only compare independently reconstructed, exact source effects.
                if any(self.subjects.incidence(n, options, paths) for n in needs):
                    result.append(row)
            elif not subject["assertions"] and len({signature(n) for n in needs}) >= 2:
                # Compatibility with callers passing only paths. No ordinal
                # will be usable until the matching display is sealed at save.
                result.append(row)
        return result

    def asked(self, item, question):
        """The sole interview transition. No charge or event for a proposed question."""
        require(any(row is item for row in self.issues) and live(item) and question.strip()
                and not self.interview(item)
                and (not item["asked"] or item.get("reopened", 0) > item["asked"][-1]["revision"])
                and not any(q["revision"] == self.rev for row in self.issues for q in row["asked"]),
                "interview_target", "访谈目标不存在、已确认或本项已经询问。")
        item["asked"].append({"revision": self.rev, "question": question})
        item.update(state="asked", question=question)
        self._record_interview(item)

    def _record_interview(self, item):
        item.pop("parent", None)
        q = item["asked"][-1]
        event = append_event(self.ledger, "asked", {
            **q, "issue_id": item["id"], "slot": item["slot"], "actor": self.turn.actor,
            "paths": item["paths"] or [item["slot"]], "refs": item["refs"],
            "end": len(self.book.text), "order": item.get("order", []),
            "subject": item.get("subject", {}), "options": item.get("options", 0),
        }, dependencies=[item["id"]])
        item["interview"] = event["id"]

    def interview(self, item):
        if not item or not item.get("interview"):
            return None
        event = next((e for e in self.ledger["events"] if e["id"] == item["interview"]), None)
        if (event and event["kind"] == "asked" and event["value"]["issue_id"] == item.get("parent", item["id"])
                and event["value"]["actor"] == self.turn.actor
                and event["revision"] >= item.get("reopened", 0)):
            asked = event["value"]
            original = asked["subject"].get("assertions", ())
            selected = item["subject"].get("assertions", ())
            if item.get("parent") or (not asked["options"] and len(original) > 1
                                      and len(selected) == 1 and selected[0] in original):
                # This is a projection of an actual compound interview. Never
                # invent a second charge or lend the parent's option order.
                return dict(asked, paths=item["paths"] or [item["slot"]], refs=item["refs"],
                            subject=item["subject"], options=0, order=[])
            return asked

    def display(self, item):
        return next((e["value"] for e in self.ledger.get("events", ()) if e["kind"] == "options"
                     and e["dependencies"] == [item.get("interview")]), None)

    def answer_parts(self):
        """Yield the claims in a reply without changing its revision identity."""
        for answer in self.answers:
            yield from answer.get("parts", (answer,))

    def answer_for(self, row):
        return next((a for a in self.answer_parts() if a["revision"] == row.get("answer")
                     and a["issue_id"] == row["id"]), None)

    def current_vote(self, row):
        """An unresolved challenge suspends use without erasing the original act."""
        if not row or not row.get("answer"):
            return
        prior = self.answer_for(row)
        if not prior or prior["actor"] != self.turn.actor:
            return
        if (prior["state"] == "decision" and (row["state"] == "decided" or row.get("concern"))
                or _applied_revision(row, prior) and prior.get("interview")):
            return prior

    def prior_match(self, row, prior, display, text, claims):
        """Compare a complete referent to an existing vote, including a projected reply."""
        paths = prior["applies"]
        if display and "choice" in prior:
            index = choose(text, display, paths, self.book, recorded=self.sources(row))
            if isinstance(index, int):
                return index == prior["choice"]
            return
        pieces = parse(text)
        if len(claims) == len(pieces) == 1 and affirmative(pieces[0], claims):
            claim, = claims
            for loc in row.get("support", ()):
                old = self.locate(loc)
                if (old and old.kind == claim.kind == "test" and old.field == claim.field
                        and slot_match(claim.slot, old.slot) and family(old.op) == family(claim.op)):
                    if same_predicate(claim, old):
                        return row.get("polar", True)
                    # Declining a condition does not endorse a different one.
                    # Two exclusions of disjoint values can both be current.
                    if (not row.get("polar", True) or old.op in ("ne", "not_in") and claim.op in ("ne", "not_in")
                            and {old.value, *old.alternatives}.isdisjoint({claim.value, *claim.alternatives})):
                        continue
                    return False

    def confirm_vote(self, row, prior):
        self.new.update(state="confirmation", applies=list(prior["applies"]), confirms=prior["revision"],
                        issue_id=row["id"], interview=prior["interview"], change="unchanged", no_change=True)
        for key in ("display", "choice_id"):
            if key in prior:
                self.new[key] = prior[key]
        row.pop("concern", None)
        row.update(state="decided", reason="已确认原业务决定，仍需正式审核")

    def suspend_votes(self, rows):
        for row in rows:
            row.update(concern=self.rev, reason="补述可能改变原决定，尚未定位。请针对原问题确认、改选或明确撤销。")
        self.new["affected"] = [row["id"] for row in rows]
        self.actions.append("已暂停受影响的决定，原答复仍保留。请指明要更正的原问题及决定。")

    def answer_effect(self, incoming):
        """Record what changed in this revision, never infer consent from silence."""
        record = self.new
        if "withdraws" in record and record["state"] != "decision":
            # The second act may be unresolved. It cannot revive an earlier
            # vote explicitly withdrawn in the first part of the same reply.
            target = next((r for r in self.issues if r["id"] == record["issue_id"]
                           and r.get("answer") == record["withdraws"]), None)
            if target and self.current_vote(target):
                self.revoke(target, "已撤回前次决定，需重新核对候选。", "withdrawn")
            record["state"] = "withdrawal"
        if record["state"] in ("decision", "withdrawal", "correction"):
            record["change"] = "changed"
            return
        if record["state"] == "confirmation" or record.get("no_change"):
            record.update(change="unchanged", no_change=True)
            return
        record["change"] = "unknown"
        if record.get("affected") or record["state"] not in ("partial", "unbound", "lead", "fact", "out_of_scope"):
            return
        text = incoming["response"]
        explicit = incoming.get("issue_id")
        parts = parse(text)
        # Only an existing speech act or a contradictory assertion can
        # challenge a vote. A mention, report or deferred question cannot.
        if (not parts or re.search(r"[?？]", prose(text)) or ASIDE.search(prose(text))
                or re.search(rf"{OBSERVED}|{DENIED}", prose(text), re.I)):
            return
        rejection = len(parts) == 1 and parts[0].act == "reject"
        referent = parts[0].payload if rejection else text
        challenge = mentions_withdrawal(text) or any(p.act == "change" for p in parts)
        # Split an ordinal from its attached explanation before detecting
        # input roles. The ordinal itself is never an input address.
        pieces = list(components(parse(referent)))
        claims = [n for p in pieces if ordinal(p.payload, 5) is None
                  for n in statements(p.body, self.book) if not n.choice and not n.period]
        sides = {p.side for p in parts + pieces if p.side}
        affected, unchanged = [], []
        for row in self.issues:
            prior = self.current_vote(row)
            if not prior or explicit and explicit != row["id"]:
                continue
            if (not explicit and record["issue_id"] and record["issue_id"] != row["id"]
                    and not (challenge or claims or sides)):
                continue
            paths = prior["applies"]
            display = self.display(row)
            if (sides and not sides.intersection(map(root, paths))
                    or claims and not any(slot_match(n.slot, path) for n in claims for path in paths)
                    or not covers_paths(paths, record["scope"], text, self.book, display)):
                continue
            same = self.prior_match(row, prior, display, referent, claims)
            if same is not None and same != rejection:
                unchanged.append((row, prior))
                continue
            conflict = same is not None or rejection and previous_vote(parts[0])
            if not conflict and display and "choice" in prior:
                rule = display["variants"][prior["choice"]]
                conflict = any(any(slot_match(n.slot, path) for path in paths)
                               and not report_matches(n, display, rule, self.book) for n in claims)
            if not (challenge or conflict or rejection and record["issue_id"] == row["id"]):
                continue
            affected.append(row)
        if affected:
            # A new factual assertion must still reach Review.discover for
            # independent comparison against the prior rule and its evidence.
            if record["kind"] != "fact" or not claims or challenge or rejection:
                record["state"] = "partial"
            self.suspend_votes(affected)
        elif len(unchanged) == 1:
            row, prior = unchanged[0]
            if (not rejection and record["kind"] in ("decision", "correction") and self.interview(row)
                    and any(e["id"] == prior["interview"] and e["source"] == self.source
                            for e in self.ledger["events"])):
                self.confirm_vote(row, prior)
            else:
                # Rejection of an unselected option creates no affirmative authority.
                record.update(state="partial", change="unchanged", no_change=True)

    @staticmethod
    def refresh_answer(answer):
        """The envelope is a view of the live parts of this single response."""
        active = [p for p in answer["parts"] if p["state"] == "decision"]
        answer["applies"] = sorted({path for p in active for path in p["applies"]})
        if not active:
            retired = max(answer["parts"], key=lambda p: p["until"])
            answer.update(state=retired["state"], until=retired["until"])
        elif len(active) < len(answer["parts"]):
            answer["partial"] = True

    def seal_question(self, work):
        for row in self.issues:
            if not row["asked"] or row["asked"][-1]["revision"] != self.rev:
                continue
            # Legacy Session.result sets the original two fields directly.
            # A proposal alone, a pending row or a prior unlogged question
            # cannot manufacture an interview.
            if not self.interview(row) and work.get("question") == row["asked"][-1]["question"]:
                self._record_interview(row)
            asked = self.interview(row)
            prop = work.get("proposal")
            if not asked or not asked["options"] or not prop or not linked_display(row, asked):
                continue
            plans = effects(prop)
            if (len(plans) != asked["options"] or not distinguishable(plans, asked["paths"])
                    or asked["order"] and asked["order"] != [digest(v) for v in plans]
                    or not asked["order"] and prop.get("question") != asked["question"]):
                continue
            if errors := description_conflicts(prop, self.book.tables, focus=asked["paths"], question=asked["question"]):
                row.update(state="open", reason="、".join(errors)+"，请更正说明后重新展示原问题。")
                self.actions.append("原展示未绑定。" + row["reason"])
                continue
            append_event(self.ledger, "options", prop, dependencies=[row["interview"]])
            row["subject"].update(offer=alternative_key(plans, asked["paths"]),
                                  choice_key=self.subjects.choice_key(plans, asked["paths"]))

    def conflict(self, slot, old, new):
        prior = [a for a in self.answer_parts() if a["ref"] == old and a["state"] in ("decision", "conflict")
                 and any(slot_match(slot, path) for path in a["applies"])]
        rows = [r for r in self.issues if any(r.get("answer") == a["revision"] and r["id"] == a["issue_id"]
                                             for a in prior)]
        if len(rows) > 1:
            affected = [n for n in self.subjects.at(new) if n.kind == "test"]
            rows = [r for r in rows if any(
                (n := self.locate(p)) and n.field == other.field and family(n.op) == family(other.op)
                and (family(n.op) != "member" or n.value == other.value)
                for p in r.get("support", ()) for other in affected)]
        row = rows[0] if len(rows) == 1 else None
        if row:
            affected = [n for n in self.subjects.needs if n.kind == "test" and n.cite(self.book) == new]
            basis = [self.locate(p) for p in row.get("support", [])]
            if affected and basis and not any(
                    old_need and slot_match(old_need.slot, n.slot) and family(old_need.op) == family(n.op)
                    and old_need.period == n.period for old_need in basis for n in affected):
                return None
        else:
            row = self._issue(slot, "decision", refs=[old, new], conflict=[old, new])
        pair = [old, new]
        known = row.setdefault("conflicts", [])
        if pair not in known:
            fresh = all(self.book.read(p) for p in pair) and self.book.read(new) not in {
                self.book.read(p[1]) for p in known}
            known.append(pair)
            if fresh and (live(row) or new[0] >= row.get("decision_end", 0)):
                if row["state"] == "decided":
                    self.revoke(row, "原决定收到矛盾依据", "conflict")
                row.update(state="conflict", reason="同一适用位置有相互冲突的原文", reopened=self.rev,
                           kind="decision")
                row["refs"] = [list(p) for p in dict.fromkeys(map(tuple, row["refs"] + pair))]
                if self.new and new[1] > self.new["ref"][0]:
                    self.new["conflicting"] = True
        return row

    def ambiguity(self, slot, pointer):
        if self.unusable(pointer):
            return
        part = self.book.read(pointer)
        if self.new and pointer[1] > self.new["ref"][0] and not re.search(
                r"是否|还是|未定|待裁决|有争议|待确认", part):
            return
        kind = "fact" if root(slot) in ("identity", "time", "roster", "types") and re.search(MISSING, part) else "decision"
        slot, refs = self.subjects.source(slot, pointer)
        terms = {signature(n) for n in self.subjects.at(pointer) if n.choice and n.kind == "test"}
        if terms and terms <= {term for row in self.issues if row["kind"] == kind and pointer in row["refs"]
                               for term in row.get("subject", {}).get("assertions", [])}:
            return
        self.issue(slot, kind, reason="原文未确定适用解释", refs=refs)

    @cached_property
    def obligations(self):
        return _occurrences(self.subjects.needs)

    def locate(self, support):
        return _locate(self.obligations, self.book, support)

    def sources(self, item):
        # Evidence available when the interview actually occurred. A later
        # observation may not retroactively supply a missing premise.
        asked = self.interview(item)
        if not asked:
            return
        end = asked["end"]
        for start, group in self.obligations.items():
            if start >= end:
                break
            for index, need in enumerate(group):
                pointer = need.cite(self.book)
                if asked["refs"] and not any(overlaps(pointer, p) for p in asked["refs"]):
                    continue
                if need.end <= end and not self.unusable(pointer) and not any(
                        a["ref"][0] < need.end and a["ref"][1] > need.start
                        and a["state"] in ("fact", "lead") for a in self.answers):
                    yield [pointer, index], need

    def polar_support(self, item, required):
        """Bind a short reply only to one grounded proposition actually asked."""
        question = self.interview(item)["question"]
        if (not re.search(r"是否|应否|要不要|吗|么|\b(?:should|whether)\b", question, re.I)
                or re.search(r"还是|或|哪|分别|以及|同时|且|、|\b(?:or|and)\b", question, re.I)
                or len(set(INPUTS).intersection(roles(question))) > 1):
            return None
        asked = Sources({"materials": question, "tables": self.book.tables})
        concrete = [n for n in anchors(asked) if n.kind not in ("unclear", "ratio")]
        if len(concrete) != 1:
            return None
        n = concrete[0]
        if (n.background or not slot_match(n.slot, item["slot"])
                or not scoped(n.slot, self.new["scope"], "", self.book)
                or (n.kind == "test" and asked.fields(question) != (n.field,))
                or root(n.slot) not in (*INPUTS, "unit", "time", "identity")
                or (not required and (n.kind != "test" or not re.search(LIMIT, question, re.I)))):
            return None
        for support, prior in self.sources(item):
            if ((prior.slot, prior.kind, prior.op, prior.value) == (n.slot, n.kind, n.op, n.value)
                    and (not item["refs"] or any(prior.start < p[1] and prior.end > p[0] for p in item["refs"]))):
                return support

    def choice_support(self, item, paths, index):
        # Use original predicates to describe the business choice, never
        # candidate labels, quoted model output, results or observed literals.
        display = self.display(item)
        variants = display["variants"]
        support = []
        for loc, need in self.sources(item):
            if not any(slot_match(need.slot, path) for path in paths):
                continue
            hits = [matches(need, display, v, self.book, {}) or required_endpoint(need, display, v)
                    for v in variants]
            if hits[index] and not all(hits):
                support.append(loc)
                if len(support) == 12:
                    break
        return support

    def revoke(self, item, reason, state):
        """Remove the current authority, keeping the original answer event."""
        answer = self.answer_for(item)
        require(answer, "knowledge_history", "决定与原答复无法对应。")
        answer.update(state=state, until=self.rev)
        for parent in self.answers:
            if parent["revision"] == answer["revision"] and "parts" in parent:
                self.refresh_answer(parent)
        for proof in self.ledger["excluded"]:
            if (proof["kind"] == "decision" and proof["ref"] == answer["ref"]
                    and proof.get("issue_id", item["id"]) == item["id"]):
                proof.update(current=False, until=self.rev)
        if state == "withdrawn" and item.get("polar") and not self.display(item):
            item["withdrawn_support"] = item["support"][0]
            # A separately cited companion in an earlier, accepted compound
            # reply may store the interview only on the answer part.
            if answer.get("assertion") and not item.get("interview"):
                event = next((e for e in self.ledger["events"] if e["id"] == answer["interview"]
                              and e["kind"] == "asked" and not e["value"]["options"]), None)
                if event:
                    item.update(parent=event["value"]["issue_id"], interview=event["id"])
        asked = self.interview(item)
        reuse = (state == "withdrawn" and asked and not item.get("conflicts")
                 and (asked["options"] and self.display(item) or item.get("withdrawn_support")))
        for key in ("selected", "answer", "decision_end", "support", "polar", "contrast", "options", "order", "concern"):
            item.pop(key, None)
        if reuse:
            # Keep the same question and order available for a fresh vote.
            # The old decision and its exclusions have already lost effect.
            item.update(state="partial", question=asked["question"], order=asked["order"],
                        options=asked["options"], reason=reason)
        else:
            item.update(state="open", question="", reopened=self.rev, reason=reason)
        return answer

    def retract_original(self, state):
        """A single direct source withdrawal needs both an old binding and a new retirement.

        Never infer a waiver from an absent vote or a proposed deletion.
        Recheck the prior revision before using its execution and source links.
        """
        from .learn_eligibility import trial_permission

        prior = state.get("knowledge")
        if (not prior or self.base or state.get("previous") or not state.get("proposal")
                or prior.get("source") != self.source or state.get("progress", {}).get("status") != "review"
                or len(self.last["variants"]) != 1 or any(row["kind"] == "decision" for row in self.issues)):
            return
        record = self.new
        text = self.book.read(record["ref"])
        pieces = parse(text)
        if len(pieces) != 1 or not (need := withdrawn_predicate(pieces[0], self.book)):
            return
        piece, = pieces
        path = piece.side + "." + need.field
        if (piece.side not in INPUTS or need.period or not slot_match(need.slot, path)
                or not scoped(path, record["scope"], text, self.book)):
            return
        size = prior["material"][0]
        if not trial_permission(dict(state, materials=self.book.text[:size])):
            return
        assertion = signature(replace(need, slot=path))
        bindings = [b for b in self.ledger["bindings"].values()
                    if b["kind"] == "test" and b["slot"] == path and b["assertion"] == assertion]
        if len(bindings) != 1:
            return
        binding, = bindings
        pointer = binding["ref"]
        if (binding["answers"] or binding["issues"] or binding["period"] or binding["use"] != "draft"
                or not any(e["kind"] == "material" and e["start"] <= pointer[0] < pointer[1] <= e["end"]
                           for e in state["source_log"])):
            return
        status = self.book.disposition(*pointer[:2])
        if status["active"] or status["currency"] != "retired" or status["conflicts"]:
            return
        # A reinstatement keeps its earlier objections for history. The
        # original authority identifies which notices retired this binding.
        notices = [p for p in status["opposition"] if p in status["basis"]]
        if len(notices) != 1 or any(p[1] > pointer[0] for p in status["opposition"] if p not in notices):
            return
        notice, = notices
        start, end, _ = record["ref"]
        if not size <= notice[0] <= start + piece.start < start + piece.end <= notice[1] <= end:
            return
        # Removing a whole disjunct has different semantics. Only edit a
        # unique mandatory predicate, leaving the other terms to protected().
        expr = dict(terms(self.last["variants"][0]))[piece.side]
        if len(expr) != 1:
            return
        targets = [atom_key(t) for t in expr[0] if exact_atom(t, need)]
        if len(targets) == 1:
            record.update(state="withdrawal", applies=[path], edit=dict(path=path, replace=targets, remove=True))

    def withdrawal_target(self, piece, record, explicit, claim=None):
        """Check every provided reference against the still-active answer."""
        speaker = withdrawal_owner(piece)
        previous = ordinal(piece.payload, 5)
        if not (explicit or piece.payload):
            return None
        targets = []
        for item in self.issues:
            answer = self.current_vote(item)
            if not answer or explicit and item["id"] != explicit:
                continue
            if not any(e["kind"] == "asked" and e["id"] == answer.get("interview") and e["source"] == self.source
                       for e in self.ledger.get("events", ())):
                continue
            paths = answer["applies"]
            if not covers_paths(paths, record["scope"], piece.body, self.book, self.display(item)):
                continue
            if piece.side and piece.side not in {root(p) for p in paths}:
                continue
            if not withdrawal(piece):
                display = self.display(item)
                if claim:
                    if self.prior_match(item, answer, display, piece.payload, [claim]) is not True:
                        continue
                elif (not display or "choice" not in answer
                      or named_indices(piece.payload, display["variants"], self.book) != {answer["choice"]}):
                    continue
            if previous is not None and answer.get("choice") != previous:
                continue
            if speaker and not any((n := self.locate(p)) and re.match(
                    r"^\s*" + re.escape(speaker) + r"\s*(?:建议|提议|主张|认为|称)", n.text(self.book))
                    for p in item.get("support", ())):
                continue
            targets.append(item)
        if len(targets) == 1:
            return targets[0]

    def withdraw_parts(self, pieces, record, explicit):
        """Bind all separate retractions before changing any answer or exclusion."""
        if len(pieces) < 2 or not all(p.act == "withdraw" for p in pieces):
            return False
        targets, parts = [], []
        start = record["ref"][0]
        for piece in pieces:
            target = self.withdrawal_target(piece, record, explicit, withdrawn_predicate(piece, self.book))
            if not target or target in targets:
                return False
            targets.append(target)
            prior = self.current_vote(target)
            part = dict(record, issue_id=target["id"], state="withdrawal", applies=list(prior["applies"]),
                        withdraws=prior["revision"], interview=prior["interview"],
                        basis=ref(self.book.text, start+piece.start, start+piece.end))
            if "display" in prior:
                part["display"] = prior["display"]
            if "choice_id" in prior:
                part["withdrawn_choice_id"] = prior["choice_id"]
            parts.append(part)
        for target in targets:
            self.revoke(target, "已撤回本项决定，请按原问题明确新条件。", "withdrawn")
        record.update(state="withdrawal", parts=parts, issue_id="",
                      applies=sorted({p for part in parts for p in part["applies"]}))
        return True

    def unrelated_attribute(self, piece, record):
        """An unused source attribute cannot retract the role of that source."""
        from .learn_evidence import named, source_revocations

        if (not self.last or record["scope"] or piece.side or withdrawal(piece) or roles(piece.payload)
                or not self.book.fields(piece.payload)):
            return False
        tables = named(piece.payload, self.book.tables)
        fields = set(self.book.fields(piece.payload))
        if len(tables) != 1 or len(fields) != 1:
            return False
        table, = tables
        links = [self.last[k] for k in ("fact", "roster") if self.last.get(k) and self.last[k]["table"] == table]
        if not links or fields.intersection(self.book.fields(self.book.text[:record["ref"][0]])):
            return False
        used = {c for link in links for c in [link["day"], *link["keys"]]}
        used.update(self.last.get("axes", {}))
        used.update(self.last.get("types", {}))
        for rule in self.last["variants"]:
            used.update(t["field"] for _, t in candidates(rule))
            used.update(rule[k].get("field") for k in ("left", "right") if rule.get(k))
        return not fields.intersection(used) and not source_revocations(
            {"tables": self.book.tables, "materials": self.book.text, "proposal": self.last})

    def reselection(self, text, pieces, record, explicit):
        """Identify a change of vote before treating a predicate as a new edit.

        A reference can point to a display even when its qualifier contradicts
        it. Never retry such a failed vote as a free-standing correction.
        """
        requested = pieces[0].act == "change" and (
            record["kind"] == "decision" or not statements(text, self.book))
        targets = []
        for row in self.issues:
            if not self.current_vote(row) or explicit and row["id"] != explicit:
                continue
            asked, prior = self.interview(row), self.answer_for(row)
            if (not asked or not asked["options"] or not prior or prior["state"] != "decision"
                    or prior.get("interview") != row["interview"] or prior["actor"] != self.turn.actor):
                continue
            display = self.display(row)
            if not display or not linked_display(row, asked):
                continue
            options, paths = display["variants"], asked["paths"]
            acts = components(positioned(pieces, options, paths, self.book))
            # A separate objection can constrain an explicit change. choose()
            # will check every objection and qualifier against the same offer.
            act = next((p for p in acts if p.act not in ("context", "position", "reject")), None)
            targeted = record["kind"] == "correction" and explicit == row["id"]
            if not act or act.act != "change" and not (targeted and act.act in ("statement", "choose")):
                continue
            selector = ordinal(act.payload, len(options))
            if selector is None and choose(text, display, paths, self.book, recorded=self.sources(row)) is None:
                continue
            requested = True
            if not covers_paths(paths, record["scope"], text, self.book, display):
                continue
            if act.side and act.side not in {root(p) for p in paths}:
                continue
            targets.append(row)
        if len(targets) > 1:
            targets = [r for r in targets if choose(text, self.display(r), self.interview(r)["paths"],
                                                    self.book, recorded=self.sources(r)) is not None]
        return requested, targets[0] if len(targets) == 1 else None

    def correct(self, text, record, explicit):
        record["state"] = "partial"
        if NONBINDING.search(text) or re.search(UNDECIDED, text, re.I):
            return
        entries = [n for n in statements(text, self.book) if not n.choice]
        if self.last and len(entries) == 2 and {n.kind for n in entries} == {"input", "test"}:
            # A repetition of the unchanged aggregation is context, never a
            # second edit. An altered aggregation stays unresolved.
            aggregate = next(n for n in entries if n.kind == "input")
            if all(not v.get("right") and matches(aggregate, self.last, v, self.book, {})
                   for v in self.last["variants"]):
                entries.remove(aggregate)
        if len(entries) != 1:
            return
        n, = entries
        pieces = parse(text)
        if len(pieces) != 1 or not affirmative(pieces[0], entries):
            return
        scope = record["scope"]
        slot = n.slot
        if root(slot) == "condition" and root(scope) in INPUTS:
            slot = root(scope) + "." + n.field
        elif root(slot) == "condition" and self.last and n.kind == "test":
            # Resolve the subject from an actual occurrence, its operator
            # family and role across all prior variants. A lone issue or
            # column name alone cannot distinguish a population from an input.
            positions = [{p for p, atom in candidates(v) if atom["field"] == n.field
                          and family(atom["op"]) == family(n.op)} for v in self.last["variants"]]
            if positions and all(not v.get("right") for v in self.last["variants"]) and all(
                    places == {"left." + n.field} for places in positions):
                slot = "left." + n.field
        if not scoped(slot, scope, text, self.book) or not answer_signal(text, slot, self.book):
            return
        candidates_for_edit = [i for i in self.issues if i["state"] in ("decided", "evidenced")
                               and (not explicit or i["id"] == explicit)
                               and any(p == slot for p in i["paths"] or [i["slot"]])]
        if explicit and not candidates_for_edit:
            return
        if n.kind == "test":
            if root(slot) not in INPUTS:
                return
            bound = [key for row in candidates_for_edit if explicit
                     for key in row.get("contrast", {}).get(slot, {}).get("required", [])]
            edit = edit_for(self.last, slot, n, bound=bound)
            if not edit:
                return
            if edit.get("unchanged"):
                record.update(state="confirmation", applies=[slot])
                return
            candidates_for_edit = [row for row in candidates_for_edit if
                                   set(edit["replace"]).intersection(row.get("contrast", {}).get(slot, {}).get("required", []))
                                   or any(need and need.kind == "test" and any(exact_atom(t, need) for t in edit["prior"])
                                          for need in (self.locate(k) for k in row.get("support", [])))]
            record["edit"] = edit
        elif n.kind not in ("input", "unit", "day", "key"):
            return
        if len(candidates_for_edit) > 1 or explicit and not candidates_for_edit:
            return
        if candidates_for_edit:
            row, = candidates_for_edit
            if row.get("document"):
                return
            prior = self.revoke(row, "有明确修订，须重新核对此项", "superseded")
            row.update(state="revised", report=self.rev)
            record.update(replaces=prior["revision"], issue_id=row["id"])
            if prior.get("interview"):
                record["interview"] = prior["interview"]
        else:
            record["issue_id"] = ""
        record.update(state="correction", applies=[slot])

    def authorize_filter(self, item, record, support, required):
        """A direct answer may add/remove only this exact predicate."""
        need = self.locate(support)
        item.pop("withdrawn_support", None)
        item.update(polar=required, support=[support])
        if self.last and need.kind == "test":
            prior = {key for rule in self.last["variants"] for key, t in atoms(rule, need.slot).items()
                     if exact_atom(t, need)}
            if bool(prior) != required:
                record["edit"] = {"path": need.slot, "replace": sorted(prior),
                                  "remove": not required, "support": support}

    def compound(self, item, record, pieces):
        """Resolve explicit, independently grounded parts of one reply atomically.

        A second item must be present in the original question or have an
        independent, cited source proposition already on file at that time.
        A shared field, an unasked ordinal or a bare "yes" cannot identify it.
        """
        asked = self.interview(item)
        if not asked or asked["options"] or item.get("conflicts"):
            return False
        assertions = [n for n in question_terms(asked["question"], self.book) if n.kind == "test"]
        if item.get("parent") or item.get("withdrawn_support"):
            assertions = [n for n in assertions if signature(n) in item["subject"]["assertions"]]
        if not assertions or len(assertions) < 2 and len(pieces) < 2:
            return False
        if re.search(r"还是|择一|或者?|二选一", asked["question"]):
            return False
        terms = {signature(n): n for n in assertions}
        supports = {}
        for support, n in self.sources(item):
            key = signature(n)
            if key in terms:
                supports.setdefault(key, []).append(support)
        if any(len(supports.get(key, [])) != 1 for key in terms):
            return False
        # Do not look for further targets in the response itself. Each
        # identifier and occurrence is taken from the pre-answer ledger.
        targets = {key: None for key in terms}
        prior = {}
        for start, group in self.obligations.items():
            if start >= asked["end"]:
                break
            for idx, need in enumerate(group):
                if need.kind == "test" and need.choice and need.end <= asked["end"]:
                    prior.setdefault(signature(need), []).append([need.cite(self.book), idx])
        for row in self.pending():
            if (row is item or row["kind"] != "decision" or row["since"] > asked["revision"]
                    or row.get("options") or row.get("conflicts") or row.get("reopened", 0) > asked["revision"]
                    or not row["refs"]):
                continue
            subject = row["subject"]
            keys = subject.get("assertions") or subject.get("premises")
            if not keys or len(keys) != 1 or keys[0] in terms:
                continue
            key, = keys
            for pointer, idx in prior.get(key, ()):
                if not self.unusable(pointer) and any(overlaps(pointer, p) for p in row["refs"]):
                    supports.setdefault(key, []).append([pointer, idx])
                    targets[key] = row
        positive, disputed = {}, set()
        held = []
        for piece in pieces:
            if piece.act == "context":
                continue
            needs = statements(piece.body, self.book)
            limited = re.search(rf"{UNDECIDED}|{NARROW}", piece.body, re.I)
            if not needs and limited and piece.side:
                held.append(piece.side)
                continue
            if len(needs) != 1 or needs[0].kind != "test" or piece.act == "explanation":
                return False
            n, = needs
            key = signature(n)
            if root(n.slot) == "condition":
                # Only the role may be implicit. Retain operator, typed
                # operand, period and branch identity of the original claim.
                linked = []
                for candidate in targets:
                    if len(supports.get(candidate, ())) != 1:
                        continue
                    original = self.locate(supports[candidate][0])
                    if (same_predicate(n, original) and signature(original) == candidate
                            and scoped(original.slot, record["scope"], piece.body, self.book)):
                        linked.append((candidate, original))
                if len(linked) != 1:
                    return False
                key, n = linked[0]
            if key not in targets or len(supports[key]) != 1 or root(n.slot) not in INPUTS:
                return False
            if limited or piece.act == "reject" or not scoped(n.slot, record["scope"], piece.body, self.book):
                disputed.add(key)
            elif affirmative(piece, needs):
                positive[key] = piece
            else:
                return False
        for key in disputed:
            positive.pop(key, None)
        if held:
            positive = {key: p for key, p in positive.items() if p.side not in held}
        primary = next((key for key in terms if key in positive), None)
        if not primary:
            return False
        targets[primary] = item
        if len(terms) > 1:
            # Project the interview but keep the original event, question and
            # source refs intact. Each remaining term has an independent id.
            item.update(refs=[supports[primary][0][0]], slot=terms[primary].slot, paths=[terms[primary].slot])
            item["subject"].update(assertions=[primary], premises=[primary])
            for key, n in terms.items():
                if key == primary:
                    continue
                row = self._issue(n.slot, "decision", refs=[supports[key][0][0]], paths=[n.slot],
                                  assertion=key, reason="原提问中此项尚未答复")
                if not row["asked"]:
                    row.update(parent=item["id"], interview=item["interview"])
                targets[key] = row
        start, end, _ = record["ref"]
        parts = []
        for key, piece in positive.items():
            row = targets[key]
            if not live(row):
                continue
            support, = supports[key]
            n = self.locate(support)
            part = dict(record, state="decision", applies=[n.slot], assertion=key, issue_id=row["id"],
                        basis=ref(self.book.text, start+piece.start, start+piece.end),
                        interview=row.get("interview", item["interview"]))
            if not row.get("interview"):
                row.update(parent=asked["issue_id"], interview=part["interview"])
            row.update(state="decided", decision_end=end, answer=self.rev,
                       reason="本任务业务决定，仍需正式审核")
            self.authorize_filter(row, part, support, True)
            parts.append(part)
        if len(parts) == 1:
            record.update(parts[0])
        else:
            record.update(state="decision", parts=parts, interview=item["interview"])
            self.refresh_answer(record)
        if disputed or held or set(terms) - positive.keys():
            record["partial"] = True
        return True

    def receive(self, incoming, latest):
        text = incoming["response"]
        kind = incoming.get("answer_kind") or "unspecified"
        scope = incoming.get("scope") or ""
        explicit = incoming.get("issue_id")
        target = explicit or latest or ""
        require(text and self.book.text.endswith(text), "answer_location", "本轮答复无法在追加资料中定位。")
        pointer = ref(self.book.text, len(self.book.text)-len(text), len(self.book.text))
        record = {"revision": self.rev, "actor": self.turn.actor, "kind": kind, "scope": scope, "issue_id": target,
                  "ref": pointer, "state": "received", "applies": []}
        self.answers.append(record)
        self.new = record
        item = next((i for i in self.issues if i["id"] == target), None)
        if explicit and not item:
            record["state"] = "out_of_scope"
            return
        pieces = parse(text)
        if (kind == "decision" and item and live(item) and not self.current_vote(item) and item["kind"] == "decision"
                and not re.search(rf"{NARROW}|[?？]", scope) and not re.search(r"[?？]", text)
                and not requests_evidence(text) and scoped(item["slot"], scope, text, self.book)
                and any(e["id"] == item.get("interview") and e["source"] == self.source
                        for e in self.ledger.get("events", ()))
                and self.compound(item, record, pieces)):
            return
        if re.search(NARROW, scope + " " + text, re.I) or any(
                n.period or n.kind == "scope" for n in self.subjects.needs if overlaps(n.cite(self.book), pointer)):
            record["state"] = "limited"
            if item and live(item):
                item.update(state="limited", reason="答复有额外适用范围，不能扩为长期定义")
            return
        if mentions_withdrawal(text) and re.search(rf"{REFERENCE}|{DENIED}", prose(text), re.I):
            record.update(state="partial", no_change=True, act="reference")
            return
        # A signed document can lose force in a passive report; that is a
        # different object from the respondent's own choice.
        if kind in ("fact", "correction", "decision") and self.withdraw_document(text, record, item if explicit else None):
            return
        if indirect_withdrawal(pieces):
            record.update(state="partial", no_change=True, act="reference")
            return
        replacing = False
        if kind in ("correction", "decision") and pieces:
            first = pieces[0]
            if first.act == "withdraw" and not re.search(r"[?？]", text):
                if self.withdraw_parts(pieces, record, explicit):
                    return
                first, details, following = withdrawal_object(pieces)
                claim = withdrawn_predicate(first, self.book)
                if not explicit and len(pieces) == 1 and not claim and self.unrelated_attribute(first, record):
                    record.update(state="partial", no_change=True, act="reference")
                    return
                item = self.withdrawal_target(first, record, explicit, claim)
                if not item:
                    record["state"] = "unbound"
                    return
                prior = self.current_vote(item)
                record.update(state="partial", issue_id=item["id"], interview=prior["interview"])
                # A contradiction in the object suspends use of the vote.
                # Do not record a withdrawal until every reference agrees.
                if details is None or any(
                        self.prior_match(item, prior, self.display(item), part, statements(part, self.book)) is not True
                        for part in details):
                    self.suspend_votes([item])
                    return
                # A predicate mentioned as the old half of an edit can also
                # be a source assertion. Check both halves before replacing
                # it. A direct retraction of the vote stands on its own.
                if not following or withdrawal(first):
                    record.update(state="withdrawal", applies=list(prior["applies"]), withdraws=prior["revision"])
                    if "choice_id" in prior:
                        record["withdrawn_choice_id"] = prior["choice_id"]
                if "display" in prior:
                    record["display"] = prior["display"]
                if not following or following[0].act not in ("change", "choose"):
                    return
                text = text[following[0].start:]
                replacing = True
                record["basis"] = ref(self.book.text, pointer[1]-len(text), pointer[1])
            else:
                replacing, target = self.reselection(text, pieces, record, explicit)
                if replacing:
                    item = target
            if not replacing and item and item.get("concern") and self.current_vote(item):
                replacing = True
        if not replacing and (kind == "correction" or self.base and not item and kind == "unspecified"):
            self.correct(text, record, explicit)
            return
        asked = self.interview(item)
        display = self.display(item) if asked and asked["options"] and linked_display(item, asked) else None
        if display and description_conflicts(display, self.book.tables, focus=asked["paths"], question=asked["question"]):
            record["state"] = "unbound"
            if live(item):
                item.update(state="open", reopened=self.rev, reason="原展示说明与实际计算冲突，须更正候选。")
            return
        if display and (kind == "decision" or replacing):
            # A generic question slot is intentionally compatible with many
            # input positions. The immutable offer says which were asked.
            applies = covers_paths(asked["paths"], scope, text, self.book, display)
        else:
            applies = not item or scoped(item["slot"], scope, text, self.book)
        if not applies:
            record["state"] = "out_of_scope"
            return
        if asked:
            record["interview"] = item["interview"]
            if display:
                record["display"] = next(e["id"] for e in self.ledger["events"]
                                         if e["kind"] == "options" and e["dependencies"] == [item["interview"]])
        if replacing:
            if not self.current_vote(item) or not display:
                record["state"] = "unbound"
                return
            record["issue_id"] = item["id"]
        if asked and (kind == "decision" or replacing):
            event = next(e for e in self.ledger["events"] if e["id"] == item["interview"])
            if event["source"] != self.source:
                record["state"] = "unbound"
                if live(item):
                    item.update(state="open", reopened=self.rev, reason="来源已变更，须按本次依据重新核对选项")
                return
        if kind == "need_evidence" or (item and live(item) and kind in ("unspecified", "decision")
                                       and requests_evidence(text)):
            record["state"] = "requested"
            if item and live(item):
                item.update(state="evidence_requested", reason="需要独立证据后再决定")
            return
        if not item or not live(item) and not replacing or (not asked and kind != "fact"):
            record["state"] = "lead" if kind in ("fact", "unspecified") else "unbound"
            return
        if kind == "fact" and item["kind"] in ("fact", "material") and not NONBINDING.search(text):
            evidence = [n for n in statements(text, self.book) if not n.choice and slot_match(n.slot, item["slot"])]
            if self.report_target(item, evidence) and answer_signal(text, item["slot"], self.book):
                record.update(state="fact", applies=[item["slot"]])
                item.update(state="reported", report=self.rev, reason="已有事实线索，须与候选对应")
                return
        if kind != "decision" and not replacing or item["kind"] != "decision":
            record["state"] = "lead" if kind in ("fact", "unspecified") else "partial"
            item.update(state="partial", reason="已收到补充，尚未形成该项业务决定")
            return
        record.update(state="partial")
        if not replacing:
            item.update(state="partial", reason="答复未唯一确定待选解释，请对照原问题明确作用位置和执行条件。")
        if display and re.search(UNDECIDED, text, re.I):
            # An ordinal, its address and its explanation can be separate
            # clauses. Keep the entire contiguous act for choose() to prove.
            clauses = parse(text)
            active = [p for p in clauses if not re.search(UNDECIDED, p.body, re.I)]
            if not active:
                return
            start, end = active[0].start, active[-1].end
            for p in clauses:
                if p in active:
                    continue
                if start < p.start < end or re.search(HISTORICAL, p.body, re.I):
                    return
                other = guess(p.body, self.book, "")
                if not other or any(slot_match(other, path) for path in asked["paths"]):
                    return
                cited = {signature(n) for n in statements(p.body, self.book) if n.kind == "test"}
                siblings = [r for r in self.pending() if r is not item and r["since"] <= asked["revision"]
                            and slot_match(other, r["slot"]) and r["refs"]
                            and cited <= set(r["subject"].get("premises", ()))]
                if len(siblings) != 1:
                    return
            offset = pointer[1] - len(text)
            record.update(partial=True, basis=ref(self.book.text, offset+start, offset+end))
            text = text[start:end]
        elif re.search(UNDECIDED, text, re.I):
            # A deferment must itself be locatable outside the decided part.
            parts = list(re.finditer(r"[^，,。；;\n]+", text))
            signals = [p for p in parts if answer_signal(p.group(), item["slot"], self.book)]
            if len(signals) != 1:
                return
            piece, = signals
            for part in parts:
                if part != piece:
                    if not re.search(UNDECIDED, part.group(), re.I) or re.search(HISTORICAL, part.group(), re.I):
                        return
                    other = guess(part.group(), self.book, "")
                    if not other or slot_match(other, item["slot"]):
                        deferred = {signature(n) for n in statements(part.group(), self.book)}
                        siblings = [r for r in self.pending() if r is not item and
                                    deferred.intersection(r.get("subject", {}).get("premises", []))]
                        positive = {signature(n) for n in statements(piece.group(), self.book)}
                        compound = set(asked["subject"].get("assertions", ()))
                        if (not deferred or positive.intersection(deferred)
                                or len(siblings) != 1 and not (positive and positive | deferred <= compound)):
                            return
            record.update(partial=True, basis=ref(self.book.text, pointer[0]+piece.start(), pointer[0]+piece.end()))
            text = piece.group()
        if NONBINDING.search(text) or re.search(r"[?？]", text):
            return
        paths = list(asked["paths"])
        required = polarity(text)
        index = None
        if required is not None:
            if item.get("withdrawn_support"):
                item["reason"] = "该项原确认已撤回，请明确需重新采用的条件及作用位置。"
                return
            support = self.polar_support(item, required)
            if not support or len(paths) != 1:
                return
            need = self.locate(support)
            paths = [need.slot]
            if display:
                hits = [i for i, v in enumerate(display["variants"])
                        if holds(need, required, display, v, self.book)]
                if len(hits) == 1:
                    index = hits[0]
        elif display:
            index = choose(text, display, paths, self.book, recorded=self.sources(item))
        elif not asked["options"]:
            direct = [n for n in statements(text, self.book) if not n.choice and
                      any(slot_match(n.slot, p) for p in paths)]
            pieces = parse(text)
            if (len(direct) != 1 or len(pieces) != 1 or not affirmative(pieces[0], direct)
                    or not answer_signal(text, direct[0].slot, self.book)):
                return
            need, = direct
            asked_terms = asked["subject"].get("assertions") or asked["subject"].get("premises", [])
            if asked_terms and signature(need) not in asked_terms:
                return
            support = next((loc for loc, n in self.sources(item) if signature(n) == signature(need)), None)
            if (not support and not asked_terms) or root(need.slot) == "condition":
                return
            if support:
                required = True
            paths = [need.slot]
            # Compound claims must already have been partitioned and
            # independently grounded by compound().
            if len(asked["subject"].get("assertions", ())) > 1:
                return
        if asked["options"] and index is None:
            return
        if replacing:
            original = self.answer_for(item)
            if index is None or not original:
                return
            if original.get("choice") == index and "withdraws" not in record:
                self.confirm_vote(item, original)
                return
            # The replacement is established against the same immutable offer
            # before withdrawing any authority. No new interview is charged.
            prior = self.revoke(item, "改选原访谈中的另一项", "superseded")
            item.pop("reopened")
            item.update(question=asked["question"], order=asked["order"], options=asked["options"])
            record.update(replaces=prior["revision"])
        if index is not None:
            if isinstance(index, tuple):
                record["matching_options"] = list(index)
                index = index[0]  # Only the common effect on the addressed paths is used.
            else:
                record.update(choice=index, named=display["variants"][index]["meaning"] == text.strip(" 。"))
                span, addresses = selector_spans(text, index, display["variants"], paths, self.book)
                if span:
                    offset = record["basis"][0] if "basis" in record else pointer[1]-len(text)
                    record["selector"] = ref(self.book.text, offset+span[0], offset+span[1])
                    if addresses:
                        record["positions"] = [ref(self.book.text, offset+a, offset+b) for a, b in addresses]
            plans = effects(display)
            plan = plans[index]
            if "choice" in record:
                record["choice_id"] = digest(plan)
            paths = choice_paths(plans, paths, index)
            item["selected"] = {k: plan.get(k) for k in paths}
            item["contrast"] = contrast(display, paths, index)
            item["support"] = self.choice_support(item, paths, index)
            for other in plans:
                if any(plan.get(p) != other.get(p) for p in paths):
                    self.exclude("decision", digest(other), pointer, "本任务选择了另一个解释",
                                 issue_id=item["id"], interview=item["interview"], paths=paths)
        if required is not None:
            if display:
                item.update(polar=required, support=[support])
            else:
                self.authorize_filter(item, record, support, required)
        record.update(state="decision", applies=paths)
        item.update(state="decided", decision_end=pointer[1], answer=self.rev, reason="本任务业务决定，仍需正式审核")

    def unusable(self, pointer):
        return unusable(self.answers, pointer)

    def answer_part(self, part, slot):
        return any(a["state"] in ("decision", "correction", "fact")
                   and overlaps(a.get("basis", a["ref"]), (part.start, part.end))
                   and any(slot_match(slot, path) for path in a["applies"]) for a in self.answer_parts())

    def named_boundary(self, need):
        """Resolve a qualifier in a label or explanation from the chosen source operator."""
        if need.kind != "restriction" or need.field:
            return None
        pieces = parse(need.text(self.book))
        if len(pieces) != 1 or (included := boundary(pieces[0])) is None:
            return None
        answer = next((a for a in self.answer_parts() if "choice" in a and a["state"] == "decision"
                       and overlaps(a.get("basis", a["ref"]), need.cite(self.book))), None)
        if not answer:
            return None
        item = next((i for i in self.issues if i["state"] == "decided" and i["id"] == answer["issue_id"]), None)
        if not item:
            return None
        entries = [self.locate(x) for x in item.get("support", [])]
        terms = {n for n in entries if n and n.kind == "test" and n.slot in item.get("selected", {})}
        if len(terms) == 1:
            endpoint = terms.pop()
            if endpoint.op in (("ge", "le") if included else ("lt", "gt")) and slot_match(need.slot, endpoint.slot):
                return endpoint
        return None

    def superseded(self, need):
        pointer = need.cite(self.book)
        for answer in self.answer_parts():
            # A proved input address names the subject of a vote. It is not
            # another free-standing restriction on the rows being counted.
            if (need.kind == "restriction" and answer["state"] == "decision" and answer.get("selector")
                    and any(overlaps(pointer, p) for p in answer.get("positions", ()))
                    and any(slot_match(need.slot, path) for path in answer["applies"])):
                return True
            if (answer["state"] == "decision" and answer.get("selector")
                    and overlaps(pointer, answer["selector"]) and need.kind in ("test", "structure")):
                # Some ordinals are also input aliases. Their role in this
                # reply was resolved separately, before checking the complete
                # attached predicate against the original display. Discard
                # only the extra parse introduced by this exact selector.
                sides = {root(p) for p in answer["applies"]}
                alias = set(roles(self.book.read(answer["selector"]))).intersection(INPUTS)
                if alias - sides and (need.kind == "structure" or root(need.slot) in alias - sides):
                    row = next((r for r in self.issues if r["id"] == answer["issue_id"]
                                and r.get("answer") == answer["revision"] and r["state"] == "decided"), None)
                    if row and any((n := self.locate(p)) and root(n.slot) in sides and n.kind == "test"
                                   and (need.kind == "structure" or n.field == need.field and n.op == need.op
                                        and n.value == need.value and n.alternatives == need.alternatives)
                                   for p in row.get("support", ())):
                        return True
            if answer["ref"][0] < need.end or not any(slot_match(need.slot, p) for p in answer["applies"]):
                continue
            if answer["state"] == "correction":
                if need.kind == "test":
                    if root(need.slot) == "condition" and self.last:
                        roles_bound = {p for v in self.last["variants"] for p, t in candidates(v)
                                       if exact_atom(t, need)}
                        if roles_bound != set(answer["applies"]):
                            continue
                    if any(exact_atom(test, need) for test in answer.get("edit", {}).get("prior", [])):
                        return True
                elif need.kind in ("unit", "day", "key", "input") and need.slot in answer["applies"]:
                    return True
            if answer["state"] != "decision":
                continue
            item = next((i for i in self.issues if i.get("answer") == answer["revision"]
                         and i["id"] == answer["issue_id"] and i["state"] == "decided"), None)
            if not item:
                continue
            if item.get("polar") and self.locate(item["support"][0]) == need:
                continue
            asked = self.interview(item)
            if not asked or not any(overlaps(pointer, p) for p in asked["refs"]):
                continue
            if any(pointer in pair for pair in item.get("conflicts", [])):
                proof = asked["subject"].get("dispute")
                if not proof:
                    return True
                # The selected declaration remains mandatory evidence. Only
                # the competing claim loses force, never its clause siblings.
                return (signature(need) in proof["claims"]
                        and not any(need == self.locate(p) for p in item["support"]))
            if answer.get("assertion") and not any(overlaps(pointer, p) for p in item["refs"]):
                continue
            claims = item["subject"].get("assertions") or asked["subject"].get("premises")
            if need.kind == "unclear" or need.choice and (not claims or signature(need) in claims):
                return True
        return False

    def decision_at(self, pointer):
        return any(a["state"] in ("decision", "correction") and a["ref"][0] <= pointer[0]
                   and a["ref"][1] >= pointer[1] and overlaps(a.get("basis", a["ref"]), pointer)
                   for a in self.answer_parts())

    def selected(self, slot, rule):
        if self.last:
            # A condition with no explicit side has the same unique input
            # here as in Review.conditions. Never borrow the population.
            if root(slot) == "condition" and not rule.get("right"):
                slot = "left" + slot[len("condition"):]
            value = facets(self.last, rule).get(slot)
            return any(r["state"] == "decided" and r.get("selected", {}).get(slot) == value
                       for r in self.issues if value)
        return False

    def inherited(self, slot, test):
        return self.base and any(p == slot and t == test for p, t in candidates(self.base["rule"]))

    def exclude(self, kind, effect, pointer, reason, **evidence):
        self.ledger["excluded"].append({"kind": kind, "effect": effect, "ref": pointer, "reason": reason,
                                        "revision": self.rev, "source": self.source, "current": True, **evidence})

    def pending(self):
        return [r for r in self.issues if live(r)]

    def protect(self, proposal, repair_paths=()):
        """Preserve the chosen alternatives, unaffected siblings and branch context."""
        plans = effects(proposal)
        order = [digest(plan) for plan in plans]
        focus = set()
        for row in self.issues:
            asked = self.interview(row)
            if asked and asked["order"] and asked["order"] == order:
                focus.update(asked["paths"])
            elif len(order) == 1 and (vote := self.current_vote(row)):
                focus.update(vote["applies"])
        errors = description_conflicts(proposal, self.book.tables, focus=focus)
        restore = {}
        changes = []
        for row in self.issues:
            display = self.display(row)
            vote = self.answer_for(row) if row.get("answer") else None
            if row["state"] == "decided" or _applied_revision(row, vote):
                if not _matches_decision(row, proposal, plans, self.book, self.locate, vote, display):
                    errors.append(row["slot"])
            # Selecting from the originally shown alternatives remains possible
            # after an intermediate draft containing only one of them.
            if display and (live(row) or row.get("answer") == self.rev):
                paths = row["paths"]
                for path, change in contrast(display, paths, 0).items():
                    restore[path] = {**change, "allowed": [
                        sorted(set(atoms(v, path)).intersection(change["atoms"])) for v in display["variants"]]}
            elif self.last and live(row) and row.get("withdrawn_support"):
                need = self.locate(row["withdrawn_support"])
                if need and need.kind == "test":
                    prior = {key for rule in self.last["variants"] for key, t in atoms(rule, need.slot).items()
                             if exact_atom(t, need)}
                    if prior:
                        changes.append((dict(path=need.slot, replace=sorted(prior), remove=True, optional=True), need))
        # This removal applies only in the turn which proved the retirement.
        # The negative notice cannot support a positive rule in a later draft.
        if self.new and self.new["state"] == "withdrawal" and self.new.get("edit"):
            piece, = parse(self.book.read(self.new["ref"]))
            changes.append((self.new["edit"], withdrawn_predicate(piece, self.book)))
        allowed = set(repair_paths)
        for answer in self.answer_parts():
            if answer["state"] not in ("correction", "decision", "fact") or answer.get("applied"):
                continue
            if answer["state"] == "decision" and not answer.get("edit"):
                continue
            text = self.book.read(answer.get("basis", answer["ref"]))
            for path in answer["applies"]:
                support = answer.get("edit", {}).get("support")
                needs = ([self.locate(support)] if support else
                         [n for n in statements(text, self.book) if not n.choice and slot_match(n.slot, path)])
                if not needs or not all(needs):
                    errors.append(path)
                    continue
                for need in needs:
                    local = Sources({"materials": text, "tables": self.book.tables})
                    if (not self.last or need.kind != "test") and not all(
                            matches(need, proposal, rule, local, {}) for rule in proposal["variants"]):
                        errors.append(path)
                    if need.kind == "key":
                        actual = proposal.get("roster" if root(path) == "roster" else "fact")
                        if not actual or actual["keys"] != [n.value for n in needs if n.kind == "key"]:
                            errors.append(path)
                    if need.kind == "test":
                        edit = answer.get("edit") or edit_for(self.last, path, need)
                        if not edit:
                            errors.append(path)
                        elif not edit.get("unchanged"):
                            changes.append((edit, need))
                    else:
                        allowed.add(path)
        if self.last:
            errors += protected(self.last, proposal, allowed, changes, restore)
        return sorted(set(errors))

    def withdraw_document(self, text, record, item):
        """Suspend only a referenced report, not an unrelated approval or decision."""
        if not re.search(VOID, prose(text), re.I) or re.search(
                rf"{NARROW}|是否|[?？]|{DENIED}",
                record["scope"] + " " + text, re.I):
            return False
        linked = [row for row in self.issues if row.get("document") and row["state"] == "evidenced"
                  and scoped(row["slot"], record["scope"], text, self.book)]
        cited = {row["answer"] for row in linked if row is item or (
            not item and row["document"].get("category") and row["document"]["category"] in text)}
        # A reference to the last document without naming its subject is
        # meaningful only if exactly one such document is still in effect.
        if not cited and not item and re.search(
                r"(?:该|此|上述|这项|上次|此前|原先|原)(?:的)?(?:文书|文件|补件|规定|标准|通知|规范)", text):
            cited = {row["answer"] for row in linked}
        if len(cited) != 1:
            return False
        rev = next(iter(cited))
        prior = next(a for a in self.answers if a["revision"] == rev)
        prior["state"] = "withdrawn"
        record.update(state="withdrawal", applies=prior["applies"], withdraws=rev)
        for row in linked:
            if row["answer"] == rev:
                row["document"]["verification"] = "withdrawn"
                row.update(state="open", reopened=self.rev, reason="签发材料效力已受质疑，需重新取得适用依据")
        return True

    def document_basis(self, proposal, review):
        """A reported document can substantiate a draft, never a signature or a vote.

        Require prior independent delegation, an attributed issuance, one named
        criterion and its exact executable occurrence. A bare fact, an opinion
        or a model assertion cannot perform this transition.
        """
        a = self.new
        if (not a or a["kind"] != "fact" or a["state"] not in ("lead", "fact")
                or a["scope"] or len(proposal["variants"]) != 1 or review.gaps or review.conflicts):
            return
        text = self.book.read(a["ref"])
        if (NONBINDING.search(text) or not re.search(r"长期|正式|规定|规范|决定|即日起|持续|今后|生效|规则|口径", text)
                or re.search(rf"{NARROW}|{UNDECIDED}|未签|无权|撤回|草案|签发前|建议|考虑|如果|[？?]|代签|否认|不予|传闻|据说|疑似", text)):
            return
        links = [(n, review.defined_by(n)) for n in review.needs
                 if n.kind == "restriction" and n not in review.exempt and n.end < a["ref"][0]]
        links = [(n, t) for n, t in links if t and t.start >= a["ref"][0]
                 and matches(t, proposal, proposal["variants"][0], self.book, {})]
        if len(links) != 1:
            return
        required, definition = links[0]
        applicable = {required.slot, definition.slot}
        name = review.class_name(required)
        earlier = self.book.text[:self.answers[0]["ref"][0]]
        # The issuer must have been identified independently, for this
        # particular class. A later mention of a different issuer is ambiguous.
        authority = set()
        for m in re.finditer(r"(?:(?:须|需|应|必须|应当|只能)?(?:由|交给|交予|仅限|只有|仅|须请)|^|(?<=[。；，：\n]))"
                             r"([\w·]{2,16}?)(?:方可|才可|才有权|有权|负责|来|作出|负责作出|最终|正式|独立)?"
                             r"(?:裁定|认定|决定|定夺|签发|制定|审批|拍板|裁决|确定|定(?=$|[。，；：\n]))", earlier):
            role = m[1]
            line = re.split(r"[。；\n]", earlier[:m.start()])[-1] + re.split(r"[。；\n]", earlier[m.start():])[0]
            if name not in line or re.search(r"无权|不可|不能|不得|未获|不由|无授权|没有权|历史|曾由|建议由|如由", line):
                continue
            issuer = re.search(r"(?:^|[，。；：\s]|由|收到|提供|附上|提交|据)" + re.escape(role)
                               + r"(?:现已|已|新|刚|现|正式|已经|最新|书面|亲自|于[\d年月日.-]+){0,4}"
                                 r"(?:签发|签署|签章|签字|签认|核准|签批)", text)
            if (issuer and issuer.start() <= definition.end - a["ref"][0]
                    and not re.search(r"另行|另作|另有|另由|转述|代为|拟定|拟订|签发|签署|签章|签字|签认|核准|签批",
                                      text[issuer.end():])):
                authority.add(tuple(ref(self.book.text, m.start(), m.end())))
        if len(authority) != 1:
            return
        assigned = next((x for x in self.pending() if x["id"] == a["issue_id"] and x.get("needs_policy")
                         and required.cite(self.book) in x["refs"] and slot_match(x["slot"], definition.slot)), None)
        if not assigned:
            return
        # An anonymous suggestion may be another parser view of this missing
        # definition. Link only the competing boundary in the delegated class.
        # Never close a separately asked question just because the field matches.
        mandate = list(next(iter(authority)))
        for row in self.pending():
            if row is not assigned:
                if (row["kind"] != "decision" or row["asked"] or row["question"] or row.get("needs_policy")
                        or row.get("conflicts") or row.get("options") or not row["refs"]):
                    continue
                suggestions = [n for n in review.needs if n.kind == "test" and n.choice
                               and n.cite(self.book) in row["refs"]]
                if not suggestions or not all(
                        mandate[0] <= n.start < len(earlier) and slot_match(n.slot, required.slot)
                        and n.field == definition.field and n.value == definition.value
                        and family(n.op) == family(definition.op) and n.period == definition.period
                        for n in suggestions):
                    continue
            evidence = {"authority": mandate, "statement": definition.cite(self.book),
                        "requirement": required.cite(self.book), "category": name, "verification": "pending_review"}
            row.update(state="evidenced", reason="收到与原定职责和资格对应的签发材料，待核原件及权限。",
                       document=evidence, answer=self.rev)
        a["applies"] = sorted(applicable)
        self.actions.append("已按原文核对补件中的资格定义。签发身份和文书真实性仍须审核。")

    def check_reports(self, proposal):
        """Check the pending assertion, its exact report and every executable occurrence."""
        for row in self.pending():
            if row["state"] not in ("reported", "revised"):
                continue
            answer = next((a for a in self.answers if a["revision"] == row.get("report")
                           and a["issue_id"] == row["id"] and a["state"] in ("fact", "correction")), None)
            if answer and _matches_report(row, answer, proposal, self.book):
                row.update(state="evidenced", reason="补充内容已与该项主张核对，未作审批", answer=answer["revision"])

    @staticmethod
    def report_target(item, needs):
        claims = item.get("subject", {}).get("assertions", [])
        return bool(needs and all(not n.choice and not n.period and
                                  (not claims or signature(n) in claims) for n in needs))

    def save(self, work, review):
        if work.get("proposal"):
            for answer in self.answer_parts():
                if answer["state"] in ("correction", "fact", "decision"):
                    answer.setdefault("applied", self.rev)
            self.ledger.pop("held", None)
        elif self.last:
            # No live proposal survives a failed or question-only turn. The
            # prior candidate is retained solely for change control and recall.
            self.ledger["held"] = self.last
        project_evidence(self, work, review)
        self.ledger["gaps"] = review.gaps[:32]
        self.ledger["unread"] = self.book.unread()
        self.ledger["seen"] = self.book.seen_ranges()
        if self.book.calls:
            self.actions.insert(0, f"检索获准原文或目录 {len(self.book.calls)} 次。")
        work["retrievals"] = self.book.calls
        self.seal_question(work)
        publish(self.ledger, self.before)
        work["knowledge"] = self.ledger

    def summary(self):
        facts = []
        for a in self.answer_parts():
            if a["state"] in ("decision", "correction", "fact", "lead", "limited"):
                label = {"decision": "本任务决定", "correction": "修订", "fact": "事实陈述", "lead": "线索",
                         "limited": "限定范围"}[a["state"]]
                loc = a.get("basis", a["ref"])
                facts.append(f"{label}（{loc[0]}）{self.book.read(loc)[:120]}")
        return facts

    def snapshot(self, share):
        pending = [{"id": item["id"], "位置": item["slot"], "状态": item["state"],
                    "依据位置": [r[0] for r in item["refs"][:3]], "已访谈": bool(self.interview(item))}
                   for item in self.pending()[:20]]
        info = {"目标线索": self.goal, "待核": pending, "决定和线索": self.summary()[-10:],
                "最近补充": self.new and {k: self.new[k] for k in ("ref", "kind", "state", "applies", "scope")}}
        info["上轮待核依据"] = [[g["slot"], g["ref"][0], g["problem"]] for g in self.ledger.get("gaps", [])[:6]]
        info["限用原文位置"] = [[g["slot"], g["ref"][0]] for g in self.ledger["restricted"][:8]]
        # A short reply (for example an ordinal) has no meaning without
        # the actual question and the original order of the alternatives.
        can_recall = not self.ledger["shared_data"] or share
        if can_recall:
            events = self.ledger.get("events", [])
            displays = {e["dependencies"][0]: e["value"] for e in events if e["kind"] == "options"}
            info["近期访谈"] = []
            rows = {row["id"]: row for row in self.issues}
            for event in [e for e in events if e["kind"] == "asked"][-3:]:
                q = event["value"]
                row = rows[q["issue_id"]]
                message = {"位置": q["slot"], "编号": row["id"], "提问": q["question"], "涉及": q["paths"],
                           "轮次": q["revision"], "现状": row["state"], "影响": row["impact"][:180]}
                if display := displays.get(event["id"]):
                    message["当时选项顺序"] = [v["meaning"] for v in display["variants"]]
                info["近期访谈"].append(message)
        elif any(row["asked"] for row in self.issues):
            info["访谈限制"] = "原提问或备选含曾获准使用的数据，本轮未获完整反馈授权。不可猜测选项序号。"
        selected = []
        for row in self.issues:
            if row["state"] != "decided":
                continue
            for support in row.get("support", []):
                if need := self.locate(support):
                    selected.append({"位置": need.slot, "原文起点": need.start, "同句第几处": support[1]+1,
                                     "运算": need.op, "采用": row.get("polar", True)})
        if selected:
            info["本任务已选原文依据"] = selected[-12:]
        if self.last and can_recall:
            info["上次草案"] = proposal_input(self.last)
        return info
