"""Durable study knowledge. An observation, interview, answer and decision are distinct events."""
from __future__ import annotations

import re
from copy import deepcopy

from ..contracts import digest, require
from .learn_review import (
    MEASURE, SLOTS, UNCERTAIN, candidates, differing, effects, facets, guess, projection, slot_match, terms,
)
from .learn_sources import MISSING, mentions, ref, root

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
    return issue["state"] not in CLOSED


def ordinal(response, n):
    match = re.fullmatch(r"\s*(?:我|本次|确认|决定|使用|按|采用|选(?:择)?|第|方案|解释|口径|候选|\s)*"
                         r"([1-5一二三四五])(?:号|个|条|项|种|方案|解释|口径|候选|执行|计算|。|\s)*", response)
    if match:
        c = match.group(1)
        index = int(c)-1 if c.isdigit() else "一二三四五".index(c)
        if index < n:
            return index
    return None


def choose(response, proposal, paths):
    """Resolve a choice from the *displayed* alternatives, not their trial values."""
    if (not proposal or len(proposal["variants"]) < 2
            or re.search(r"拒绝|否决|不选|不采用|不接受|撤回|放弃|\b(?:reject|decline)\b", response, re.I)):
        return None
    options = proposal["variants"]
    index = ordinal(response, len(options))
    if index is None:
        named = [k for k, v in enumerate(options) if v["meaning"] == response.strip(" 。")]
        if len(named) == 1:
            return named[0]
        hits = []
        for k, v in enumerate(options):
            if any(any(slot_match(path, slot) for path in paths) and any(
                    mentions(response, x) for x in atom["values"]) for slot, atom in candidates(v)):
                hits.append(k)
        if len(hits) != 1:
            return None
        index = hits[0]
    return index


def scoped(slot, scope, response, book):
    """A free-text scope cannot expand the affected position."""
    if not scope or scope in ("task", "本任务", "当前任务", "本次", "本定义", "本次任务"):
        return True
    cue = scope if root(scope) in SLOTS else guess(scope, book, "")
    return bool(cue and slot_match(slot, cue))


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
        if prev and prev.get("source") != self.source:
            self.actions.append("来源批次或目录已变更，重新核验数据证据。")
            for proof in self.ledger["excluded"]:
                if proof["kind"] == "counterexample":
                    proof["current"] = False
            for item in self.issues:
                if item["state"] == "evidenced" and item.get("data"):
                    item.update(state="open", reason="来源已变更", reopened=self.rev)
        self.ledger.update(material=[len(book.text), digest(book.text)], revision=self.rev, source=self.source)
        self.changed = set()
        if self.carry and not prev and not self.base:
            # Legacy questions have no attestation of actual interview or actor.
            self.issue(guess(self.carry, book), "decision", self.carry, reason="旧版待核，未推断访谈历史")
        if turn.incoming:
            self.receive(turn.incoming, state.get("progress", {}).get("issue_id"))
            if self.new["kind"] in ("correction", "decision") and self.new["state"] in (
                    "partial", "limited", "out_of_scope", "unbound") and not self.pending():
                slot = guess(turn.incoming["response"], self.book)
                self.issue(slot, "unknown", reason="尚无法把本次补充限定在对应位置或范围", refs=[self.new["ref"]])

    def issue(self, slot, kind, question="", *, reason="", refs=(), impact="", paths=()):
        # One obligation per semantic occurrence. Labels, spelling changes and
        # variant order never create another interview.
        found = [i for i in self.issues if slot_match(slot, i["slot"])
                 or any(slot_match(slot, p) for p in i.get("paths", []))]
        exact = [i for i in found if slot == i["slot"]]
        row = next(iter(exact or found), None)
        if row is None:
            row = {"id": "i_" + digest([self.ledger["scope"], slot])[:16], "slot": slot, "kind": kind,
                   "state": "open", "since": self.rev, "question": "", "asked": [], "refs": [],
                   "impact": impact or IMPACT[root(slot)], "reason": reason, "paths": []}
            self.issues.append(row)
        if live(row):
            if question and (not row["asked"] or row.get("reopened") == self.rev):
                row["question"] = question[:700]
            if reason:
                row["reason"] = reason[:180]
            if impact:
                row["impact"] = impact[:180]
            if row["kind"] == "unknown":
                row["kind"] = kind
            if row["kind"] != "decision" and kind == "decision" and not row["asked"]:
                row["kind"] = kind
            for pointer in refs:
                if pointer not in row["refs"]:
                    row["refs"].append(pointer)
            for path in paths:
                if path not in row["paths"]:
                    row["paths"].append(path)
        return row

    def conflict(self, slot, old, new):
        row = self.issue(slot, "decision", refs=[old, new])
        pair = [old, new]
        known = row.setdefault("conflicts", [])
        if pair not in known:
            fresh = all(self.book.read(p) for p in pair) and self.book.read(new) not in {
                self.book.read(p[1]) for p in known}
            known.append(pair)
            if fresh and (live(row) or new[0] >= row.get("decision_end", 0)):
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
        self.issue(slot, kind, reason="原文未确定适用解释", refs=[pointer])

    def receive(self, incoming, latest):
        text = incoming["response"]
        kind = incoming.get("answer_kind") or "unspecified"
        scope = incoming.get("scope") or ""
        target = incoming.get("issue_id") or latest or ""
        require(text and self.book.text.endswith(text), "answer_location", "本轮答复无法在追加资料中定位。")
        pointer = ref(self.book.text, len(self.book.text)-len(text), len(self.book.text))
        record = {"revision": self.rev, "actor": self.turn.actor, "kind": kind, "scope": scope, "issue_id": target,
                  "ref": pointer, "state": "received", "applies": []}
        self.answers.append(record)
        self.new = record
        item = next((i for i in self.issues if i["id"] == target), None)
        if (incoming.get("issue_id") and not item) or (item and not scoped(item["slot"], scope, text, self.book)):
            record["state"] = "out_of_scope"
            return
        if kind == "need_evidence":
            record["state"] = "requested"
            if item and live(item):
                item.update(state="evidence_requested", reason="需要独立证据后再决定")
            return
        if item and kind == "decision" and re.search(UNDECIDED, text, re.I):
            parts = [part for part in re.finditer(r"[^，,。；;\n]+", text)
                     if slot_match(guess(part.group(), self.book, ""), item["slot"])
                     and answer_signal(part.group(), item["slot"], self.book)]
            if len(parts) == 1:
                piece = parts[0]
                record.update(partial=True, basis=ref(self.book.text, pointer[0]+piece.start(), pointer[0]+piece.end()))
                text = piece.group()
        if re.search(NARROW, scope + " " + text, re.I):
            record["state"] = "limited"
            if item and live(item):
                item.update(state="limited", reason="答复有额外适用范围，不能扩为长期定义")
            return
        if kind == "correction" or (self.base and not item and kind == "unspecified"):
            cue = guess(text, self.book, "")
            slot = scope if root(scope) in SLOTS else guess(scope, self.book, "") or cue
            if cue and slot_match(slot, cue) and "." in cue:
                slot = cue
            if not slot and item:
                slot = item["slot"]
            if slot and answer_signal(text, slot, self.book):
                record.update(state="correction", applies=[slot])
                self.changed.add(slot)
                for changed in self.issues:
                    if slot_match(changed["slot"], slot):
                        changed.update(state="revised", reopened=self.rev, reason="有明确修订，须重新核对该位置")
                        changed.pop("selected", None)
                for proof in self.ledger["excluded"]:
                    if proof["kind"] == "decision" and any(slot in a["applies"] and a["ref"] == proof["ref"]
                                                           for a in self.answers):
                        proof["current"] = False
            else:
                record["state"] = "partial"
            return
        if not item or not live(item) or (not item["asked"] and kind != "fact"):
            record["state"] = "lead" if kind in ("fact", "unspecified") else "unbound"
            return
        if kind == "decision" and item["kind"] == "decision" and (
                answer_signal(text, item["slot"], self.book) or (
                    self.last and item.get("options") and not re.search(UNDECIDED, text, re.I)
                    and any(v["meaning"] == text.strip(" 。") for v in self.last["variants"]))):
            paths = item["paths"] or [item["slot"]]
            index = choose(text, self.last, paths)
            if len(paths) > 1 and index is None:
                # A free-form answer to a multi-position question cannot
                # silently bind its siblings.
                paths = [p for p in paths if p.partition(".")[2] and mentions(text, p.partition(".")[2])]
            if not paths or (item.get("options") and index is None):
                record.update(state="partial", applies=paths)
                item.update(state="partial", reason="答复未唯一确定待选解释")
                return
            if index is not None:
                record["choice"] = index
                plan = effects(self.last)[index]
                item["selected"] = {k: plan.get(k) for k in paths}
                for j, other in enumerate(effects(self.last)):
                    if j != index:
                        self.exclude("decision", digest(other), pointer, "本任务选择了另一个解释")
            record.update(state="decision", applies=paths)
            item.update(state="decided", decision_end=pointer[1], answer=self.rev, reason="本任务业务决定，仍需正式审核")
            self.changed.update(paths)
        elif kind == "fact" and item["kind"] in ("fact", "material") and answer_signal(text, item["slot"], self.book):
            record.update(state="fact", applies=[item["slot"]])
            item.update(state="reported", reason="已有事实线索，须与候选对应")
        else:
            record["state"] = "lead" if kind in ("fact", "unspecified") else "partial"
            item.update(state="partial", reason="已收到补充，尚未形成该项业务决定")

    def unusable(self, pointer):
        return any(a["ref"][0] < pointer[1] and a["ref"][1] > pointer[0] and
                   a["state"] in ("unbound", "out_of_scope", "requested", "limited", "conflict", "partial")
                   for a in self.answers)

    def answer_part(self, part, slot):
        return any(a["ref"][0] < part.end and a["ref"][1] > part.start and
                   any(slot_match(slot, path) for path in a["applies"]) for a in self.answers)

    def superseded(self, need):
        return any(a["state"] in ("correction", "decision") and a["ref"][0] >= need.end and
                   any(slot_match(need.slot, k) for k in a["applies"])
                   and (need.kind == "unclear" or need.choice or a["state"] == "correction"
                        or any(need.cite(self.book) in p for issue in self.issues
                               for p in issue.get("conflicts", [])))
                   for a in self.answers)

    def decision_at(self, pointer):
        return any(a["state"] in ("decision", "correction") and a["ref"][0] <= pointer[0]
                   and a["ref"][1] >= pointer[1] for a in self.answers)

    def selected(self, slot, rule):
        if self.last:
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

    def protect(self, proposal):
        """Preserve unrelated siblings, local logic, and previous explicit choices."""
        plans = effects(proposal)
        errors = []
        for row in self.issues:
            if row["state"] == "decided":
                if any(plan.get(path) != value for path, value in row.get("selected", {}).items() for plan in plans):
                    errors.append(row["slot"])
        if not self.last:
            return errors
        previous = effects(self.last)
        # Changes are attached to the affected occurrence, never to a new
        # free-text paraphrase of a question. Recheck every untouched branch.
        allowed = set(self.changed)
        allowed.update(row["slot"] for row in self.pending() if row["state"] in ("reported", "revised"))
        if not proposal.get("roster") and self.last.get("roster"):
            errors.append("roster")
        for new_rule, plan in zip(proposal["variants"], plans):
            alternatives = []
            for old_rule, prior in zip(self.last["variants"], previous):
                diff = [path for path in differing([prior, plan]) if not any(slot_match(path, p) for p in allowed)]
                for (side, old), (_, new) in zip(terms(old_rule), terms(new_rule)):
                    if any(k == side for k in allowed):
                        continue
                    removed = {k.partition(".")[2] for k in allowed if slot_match(k, side)}
                    if projection(old, removed) != projection(new, removed):
                        diff.append(side)
                alternatives.append(diff)
            errors += min(alternatives, key=len)
        return sorted(set(errors))

    def check_reports(self, proposal):
        """A recorded fact can close only its own verifiable occurrence."""
        for row in self.pending():
            if row["state"] not in ("reported", "revised") or not self.new:
                continue
            slot = row["slot"]
            if not any(slot_match(slot, target) for target in self.new["applies"]):
                continue
            answer = self.book.read(self.new["ref"])
            fields = self.book.fields(answer)
            link = proposal.get("roster" if root(slot) == "roster" else "fact")
            if root(slot) in ("identity", "time", "roster"):
                if not link or not fields or not set(fields) <= {*link["keys"], link["day"]}:
                    continue
            elif not all(any(slot_match(slot, p) and (t["field"] in fields or any(
                    mentions(answer, v) for v in t["values"])) for p, t in candidates(rule))
                         for rule in proposal["variants"]):
                continue
            row.update(state="evidenced", reason="补充内容已与该位置核对，未作审批", answer=self.rev)

    def save(self, work, review):
        if work.get("proposal"):
            self.ledger.pop("held", None)
            self.ledger["claims"] = [dict(row, revision=self.rev, source=self.source) for row in review.claims]
        elif self.last:
            # No live proposal survives a failed or question-only turn. The
            # prior candidate is retained solely for change control and recall.
            self.ledger["held"] = self.last
        self.ledger["restricted"] = review.restricted
        self.ledger["gaps"] = review.gaps[:32]
        self.ledger["unread"] = self.book.unread()
        self.ledger["seen"] = self.book.seen_ranges()
        if work.get("probes"):
            self.ledger.setdefault("probe_refs", []).append({
                "revision": self.rev, "source": self.source, "receipt": digest(work["probes"])})
        if self.book.calls:
            self.actions.insert(0, f"检索获准原文 {len(self.book.calls)} 次。")
        work["knowledge"] = self.ledger

    def summary(self):
        facts = []
        for a in self.answers:
            if a["state"] in ("decision", "correction", "fact", "lead", "limited"):
                label = {"decision": "本任务决定", "correction": "修订", "fact": "事实陈述", "lead": "线索",
                         "limited": "限定范围"}[a["state"]]
                loc = a.get("basis", a["ref"])
                facts.append(f"{label}（{loc[0]}）{self.book.read(loc)[:120]}")
        return facts

    def snapshot(self, share):
        pending = [{"id": item["id"], "位置": item["slot"], "状态": item["state"],
                    "依据位置": [r[0] for r in item["refs"][:3]], "已访谈": bool(item["asked"])}
                   for item in self.pending()[:20]]
        info = {"目标线索": self.goal, "待核": pending, "决定和线索": self.summary()[-10:],
                "最近补充": self.new and {k: self.new[k] for k in ("ref", "kind", "state", "applies", "scope")}}
        info["上轮待核依据"] = [[g["slot"], g["ref"][0], g["problem"]] for g in self.ledger.get("gaps", [])[:6]]
        info["限用原文位置"] = [[g["slot"], g["ref"][0]] for g in self.ledger["restricted"][:8]]
        if self.last and (not self.ledger["shared_data"] or share):
            info["上次草案"] = proposal_input(self.last)
        return info
