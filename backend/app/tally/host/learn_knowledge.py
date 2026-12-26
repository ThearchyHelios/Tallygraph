"""Durable study knowledge. An observation, interview, answer and decision are distinct events."""
from __future__ import annotations

import re
from copy import deepcopy
from functools import cached_property

from ..contracts import digest, require
from .learn_review import (
    INPUTS, MEASURE, SLOTS, UNCERTAIN, anchors, candidates, covers, differing, effects, facets, guess,
    matches, projection, slot_match, terms,
)
from .learn_sources import HISTORICAL, LIMIT, MISSING, Sources, mentions, ref, roles, root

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
NONBINDING = re.compile(
    rf"{HISTORICAL}|{VOID}|提案|草拟|假设|虚构|传言|转述|传闻|并未决定|未作决定|尚未决定|"
    r"(?:再|另|以后|稍后|之后|待|暂缓|尚未|还没|不作)(?:行|作出|做出|作|做|定)?(?:决定|裁定|裁决|定夺|确认|表决)"
    r"|(?:仅|只)(?:用作|作|为|供)(?:讨论|演示|测试|假设|说明|参考)", re.I)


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


# Strip only marked option numbers before resolving an explanation. "第一项"
# can otherwise be mistaken for a numerator, and a threshold is not a vote.
NUMBER = re.compile(r"(?:第\s*|(?:选择?|方案|候选|解释|口径)\s*)([一二三四五六七八九十]+|\d+)"
                    r"(?:号|个|条|项|种|方案|解释|口径|候选)?(?![\d.])")


_REFERENCE = re.compile(
    r"(?:^|[，,。；;\s])(?:"
    # The preamble of a current, intentional choice can identify the process.
    # Its words must not be interpreted as the chosen speaker or a data predicate.
    r"(?:本次|这次|此次)(?:(?![不没未谁若想拟]|听说|有人|据说|转述|别人|对方|假|希望|提议|建议|准备|可能|考虑|曾经|应该|要求|"
    r"反对|拒绝|能否|是否|已经有人|打算|选择|采纳|采用|同意|支持|赞成)[\u4e00-\u9fff]){0,14}?"
    r"|(?:我们|我方|我|本人|本方|业务方|业务|主管|负责人|管理方|双方|本次|这次|此次|现在|当前|"
    r"确认|决定|正式|明确|最终|裁定|批准|统一|一致|直接|只|就|\s){0,12})(?:采纳|采用|同意|选择|支持|赞成|按)"
    r"\s*([^，,。；;\n]{1,24}?)\s*的?(?:意见|建议|主张|提议|说法)(?=$|[，,。；;\s])")


def choose(response, proposal, paths, book, *, recorded=()):
    """Resolve a choice from the *displayed* alternatives, not their trial values."""
    if (not proposal or len(proposal["variants"]) < 2
            or re.search(r"拒绝|否决|不选|不采用|不接受|撤回|放弃|不是第|\b(?:reject|decline)\b", response, re.I)):
        return None
    options = proposal["variants"]
    index = ordinal(response, len(options))
    if index is not None:
        return index
    numbers = {ordinal(m[1], len(options)) for m in NUMBER.finditer(response)}
    if None in numbers or len(numbers) > 1:
        return None
    explanation = NUMBER.sub(" ", response)
    clauses = {s.strip() for s in re.split(r"[，,。；;：:\n]", explanation)}
    clauses.add(response.strip(" 。"))
    named = {k for k, v in enumerate(options) if v["meaning"] in clauses}
    speakers = {m[1].strip() for m in _REFERENCE.finditer(response)}
    if speakers:
        if len(speakers) != 1 or re.search(r"拒绝|不赞成|不采纳|不同意|反对|并非|听说|据说|假如|如果|转述", response):
            return None
        speaker = re.escape(next(iter(speakers)))
        claims = [n for _, n in recorded if n.choice and n.kind == "test"
                  and any(slot_match(n.slot, k) for k in paths)
                  and re.match(r"^\s*" + speaker + r"\s*(?:建议|提议|主张|认为|称)", n.text(book))]
        # Only statements available before the question count. Repeated
        # speakers with incompatible positions cannot identify one option.
        indicated = {i for i, rule in enumerate(options)
                     if claims and all(matches(n, proposal, rule, book, {}) for n in claims)}
        if len(indicated) != 1 or named and named != indicated:
            return None
        named = indicated
    if len(named) > 1:
        return None
    reply = Sources({"materials": explanation, "tables": book.tables})
    obligations = [n for n in anchors(reply) if n.kind in ("test", "input", "connective")
                   and not n.choice and not n.background]
    # When a number has an explanation, it must be independently consistent.
    # Do not silently discard a second, unparsed direction.
    if not named and not any(slot_match(n.slot, path) for n in obligations for path in paths):
        return None
    hits = [i for i, rule in enumerate(options)
            if (not numbers or i in numbers) and (not named or i in named)
            and all(matches(n, proposal, rule, reply, {}) for n in obligations)]
    return hits[0] if len(hits) == 1 else None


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
    expr = dict(terms(rule))[root(need.slot)]
    if not required:
        # Rejecting an optional filter is not an instruction to invert it.
        return not any(t["field"] == need.field for branch in expr for t in branch)
    return bool(expr) and all(any(t["field"] == need.field and len(t["values"]) <= 1 and covers(t, need)
                                  for t in branch) for branch in expr)


def scoped(slot, scope, response, book):
    """A free-text scope cannot expand the affected position."""
    if not scope or scope in ("task", "本任务", "当前任务", "本次", "本定义", "本次任务"):
        return True
    cue = scope if root(scope) in SLOTS else guess(scope, book, "")
    return bool(cue and slot_match(slot, cue))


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

    @cached_property
    def obligations(self):
        # Index only the authorized material. Two comparisons in one clause
        # share offsets but have different occurrence numbers.
        out = {}
        for need in anchors(self.book):
            if need.background or need.kind not in ("test", "input", "unit", "day", "key"):
                continue
            out.setdefault(need.start, []).append(need)
        return out

    def locate(self, support):
        pointer, index = support
        group = self.obligations.get(pointer[0], [])
        if 0 <= index < len(group) and group[index].cite(self.book) == pointer:
            return group[index]

    def sources(self, item):
        # Evidence available when the interview actually occurred. A later
        # observation may not retroactively supply a missing premise.
        asked = item["asked"][-1]["revision"]
        end = next((a["ref"][0] for a in self.answers if a["revision"] > asked), 0)
        for start, group in self.obligations.items():
            if start >= end:
                break
            for index, need in enumerate(group):
                pointer = need.cite(self.book)
                if need.end <= end and not self.unusable(pointer) and not any(
                        a["ref"][0] < need.end and a["ref"][1] > need.start
                        and a["state"] in ("fact", "lead") for a in self.answers):
                    yield [pointer, index], need

    def polar_support(self, item, required):
        """Bind a short reply only to one grounded proposition actually asked."""
        question = item["asked"][-1]["question"]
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
        variants = self.last["variants"]
        support = []
        for loc, need in self.sources(item):
            if not any(slot_match(need.slot, path) for path in paths):
                continue
            hits = [matches(need, self.last, v, self.book, {}) for v in variants]
            if hits[index] and not all(hits):
                support.append(loc)
                if len(support) == 12:
                    break
        return support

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
        if kind == "need_evidence" or (item and live(item) and kind in ("unspecified", "decision")
                                       and requests_evidence(text)):
            record["state"] = "requested"
            if item and live(item):
                item.update(state="evidence_requested", reason="需要独立证据后再决定")
            return
        if kind in ("fact", "correction", "decision") and self.withdraw_document(text, record, item):
            return
        if kind == "decision" and NONBINDING.search(text) and not re.search(r"撤回|撤销|作废|取消原决定", text):
            record["state"] = "partial"
            if item and live(item):
                item.update(state="partial", reason="仅有示例、失效或待定的说明，不能作为本次选择")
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
        if (kind in ("correction", "decision") and re.search(r"撤回|撤销|作废|取消原决定", text)
                and not re.search(r"是否|[?？]|不(?:得|可|能|予)?(?:撤回|撤销|作废)|未撤", text)):
            decided = [i for i in self.issues if i["state"] == "decided" and (not target or target == i["id"])]
            if len(decided) != 1 or not scoped(decided[0]["slot"], scope, text, self.book):
                record["state"] = "unbound"
                return
            decision = decided[0]
            prior = next(a for a in self.answers if a["revision"] == decision["answer"])
            fields = self.book.fields(text)
            applies = prior["applies"]
            aligned = any(path.partition(".")[2] in fields for path in applies)
            previous = re.search(r"(?:上次|此前|刚才|之前|先前|原来|原有|原|前次)(?:的)?(?:选择|决定|确认|意见|答复|裁决|裁定)", text)
            if not target and not (aligned or (previous and not fields)):
                record["state"] = "unbound"
                return
            prior["state"] = "withdrawn"
            record.update(state="withdrawal", issue_id=decision["id"], applies=list(applies))
            self.changed.update(applies)
            for proof in self.ledger["excluded"]:
                if proof["kind"] == "decision" and proof["ref"] == prior["ref"]:
                    proof["current"] = False
            for field in ("selected", "answer", "decision_end", "support", "polar"):
                decision.pop(field, None)
            decision.update(state="open", question="", reopened=self.rev, reason="已撤回前次决定，需重新核对候选。")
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
                        changed.pop("polar", None)
                        changed.pop("support", None)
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
        required = polarity(text)
        choice_reply = (self.last and item.get("options") and not re.search(UNDECIDED, text, re.I)
                        and not re.search(r"[?？]", text) and (NUMBER.search(text) or _REFERENCE.search(text) or any(
                            v["meaning"] == text.strip(" 。") for v in self.last["variants"])))
        if kind == "decision" and item["kind"] == "decision" and (
                required is not None or choice_reply or answer_signal(text, item["slot"], self.book)):
            paths = item["paths"] or [item["slot"]]
            index = None
            if required is not None:
                support = self.polar_support(item, required)
                if support and len(paths) == 1:
                    need = self.locate(support)
                    paths = [need.slot]
                    if item.get("options") and self.last:
                        hits = [i for i, v in enumerate(self.last["variants"])
                                if holds(need, required, self.last, v, self.book)]
                        if len(hits) == 1:
                            index = hits[0]
                else:
                    paths = []
            elif item.get("options"):
                index = choose(text, self.last, paths, self.book, recorded=self.sources(item))
            elif ordinal(text, 5) is not None or NUMBER.search(text):
                paths = []
            elif (root(item["slot"]) in INPUTS and "." in item["slot"]
                  and any(n.kind == "test" and n.slot == item["slot"] for _, n in self.sources(item))):
                # A vague assent to a field restriction is neither a new
                # specification nor an ordinal into a displayed option set.
                reply = Sources({"materials": text, "tables": self.book.tables})
                if not any(n.kind == "test" and not n.choice and not n.background
                           and slot_match(n.slot, item["slot"]) for n in anchors(reply)):
                    paths = []
            if len(paths) > 1 and index is None:
                # A free-form answer to a multi-position question cannot
                # silently bind its siblings.
                paths = [p for p in paths if p.partition(".")[2] and mentions(text, p.partition(".")[2])]
            if not paths or (item.get("options") and index is None):
                record.update(state="partial", applies=paths)
                item.update(state="partial", reason="答复未唯一确定待选解释")
                return
            item.pop("polar", None)
            item.pop("selected", None)
            item.pop("support", None)
            if index is not None:
                record["choice"] = index
                record["named"] = self.last["variants"][index]["meaning"] == text.strip(" 。")
                plans = effects(self.last)
                plan = plans[index]
                selected = item["selected"] = {k: plan.get(k) for k in paths}
                item["support"] = self.choice_support(item, paths, index)
                for j, other in enumerate(plans):
                    if j != index:
                        # A third variant can make a field differ across the
                        # group while these two differ only by AND versus OR.
                        if all(other.get(k) == v for k, v in selected.items()):
                            selected.update({k: plan.get(k) for k in differing([plan, other])})
                        self.exclude("decision", digest(other), pointer, "本任务选择了另一个解释")
            else:
                self.changed.update(paths)
            if required is not None:
                item.update(polar=required, support=[support])
            record.update(state="decision", applies=paths)
            item.update(state="decided", decision_end=pointer[1], answer=self.rev, reason="本任务业务决定，仍需正式审核")
        elif kind == "fact" and item["kind"] in ("fact", "material") and answer_signal(text, item["slot"], self.book):
            record.update(state="fact", applies=[item["slot"]])
            item.update(state="reported", reason="已有事实线索，须与候选对应")
        else:
            record["state"] = "lead" if kind in ("fact", "unspecified") else "partial"
            item.update(state="partial", reason="已收到补充，尚未形成该项业务决定")

    def unusable(self, pointer):
        return any(a["ref"][0] < pointer[1] and a["ref"][1] > pointer[0] and
                   a["state"] in ("unbound", "out_of_scope", "requested", "limited", "conflict", "partial", "withdrawn", "withdrawal")
                   for a in self.answers)

    def answer_part(self, part, slot):
        return any(a["ref"][0] < part.end and a["ref"][1] > part.start and
                   any(slot_match(slot, path) for path in a["applies"]) for a in self.answers)

    def named_boundary(self, need):
        """A boundary qualifier in a label must agree with independent source evidence."""
        if (need.kind != "restriction" or need.field or
                not re.fullmatch(r"\s*(?:不计(?:入)?|不含|不包括|不纳入|排除)(?:等号|端点|边界(?:值)?|临界值)\s*",
                                 need.text(self.book))):
            return None
        answer = next((a for a in self.answers if a.get("named") and a["state"] == "decision"
                       and a["ref"][0] <= need.start and a["ref"][1] >= need.end), None)
        if not answer:
            return None
        item = next((i for i in self.issues if i["state"] == "decided" and i["answer"] == answer["revision"]), None)
        if not item:
            return None
        entries = [self.locate(x) for x in item.get("support", [])]
        terms = {n for n in entries if n and n.kind == "test" and n.slot in item.get("selected", {})}
        if len(terms) == 1:
            boundary = terms.pop()
            if boundary.op in ("lt", "gt") and slot_match(need.slot, boundary.slot):
                return boundary
        return None

    def superseded(self, need):
        if any(i["state"] == "decided" and i.get("polar") and self.locate(i["support"][0]) == need
               for i in self.issues):
            return False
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

    def protect(self, proposal, repair_paths=()):
        """Preserve unrelated siblings, local logic, and previous explicit choices."""
        plans = effects(proposal)
        errors = []
        for row in self.issues:
            if row["state"] == "decided":
                if any(plan.get(path) != value for path, value in row.get("selected", {}).items() for plan in plans):
                    errors.append(row["slot"])
                if "polar" in row:
                    need = self.locate(row["support"][0])
                    if not all(holds(need, row["polar"], proposal, v, self.book) for v in proposal["variants"]):
                        errors.append(row["slot"])
        if not self.last:
            return errors
        previous = effects(self.last)
        # Changes are attached to the affected occurrence, never to a new
        # free-text paraphrase of a question. Recheck every untouched branch.
        # Selecting a complete alternative grants no editing rights. Scoped
        # changes and witnessed repairs cannot authorize a parent aggregation.
        allowed = self.changed.union(repair_paths)
        allowed.update(row["slot"] for row in self.pending() if row["state"] in ("reported", "revised"))
        if not proposal.get("roster") and self.last.get("roster"):
            errors.append("roster")
        for new_rule, plan in zip(proposal["variants"], plans):
            alternatives = []
            for old_rule, prior in zip(self.last["variants"], previous):
                diff = [path for path in differing([prior, plan]) if path not in allowed
                        and not (root(path) in ("types", "axes") and root(path) in allowed)]
                for (side, old), (_, new) in zip(terms(old_rule), terms(new_rule)):
                    removed = {k.partition(".")[2] for k in allowed if root(k) == side}
                    if projection(old, removed) != projection(new, removed):
                        diff.append(side)
                alternatives.append(diff)
            errors += min(alternatives, key=len)
        return sorted(set(errors))

    def withdraw_document(self, text, record, item):
        """Suspend only a referenced report, not an unrelated approval or decision."""
        if not re.search(VOID, text, re.I) or re.search(
                rf"{NARROW}|是否|[?？]|(?:不|未|没有|并未|无需)(?:得|可|能|予|会|被|曾|再)?(?:{VOID})",
                record["scope"] + " " + text, re.I):
            return False
        linked = [row for row in self.issues if row.get("document") and row["state"] == "evidenced"]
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
        record.update(state="withdrawal", applies=prior["applies"])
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
        for row in self.pending():
            if row["kind"] != "decision" or row.get("conflicts") or row.get("options"):
                continue
            slot = row["slot"]
            located = slot_match(slot, definition.slot) and slot_match(slot, required.slot)
            named = name in row["question"] or any(name in self.book.read(p) for p in row["refs"])
            # Discovery can also hold an anonymous goal for exactly the
            # same source clause. A different open goal must remain open.
            if slot == "goal" and not row["question"] and row["refs"] and assigned:
                named = named or all(p in assigned["refs"] and definition.field in self.book.fields(self.book.read(p))
                                     for p in row["refs"])
            if not ((located and (named or slot.partition(".")[2] == definition.field)) or
                    (slot == "goal" and named)):
                continue
            evidence = {"authority": list(next(iter(authority))), "statement": definition.cite(self.book),
                        "requirement": required.cite(self.book), "category": name, "verification": "pending_review"}
            row.update(state="evidenced", reason="收到与原定职责和资格对应的签发材料，待核原件及权限。",
                       document=evidence, answer=self.rev)
            a["applies"] = sorted(applicable)
            self.actions.append("已按原文核对补件中的资格定义。签发身份和文书真实性仍须审核。")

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
            self.actions.insert(0, f"检索获准原文或目录 {len(self.book.calls)} 次。")
        work["retrievals"] = self.book.calls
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
        # A short reply (for example an ordinal) has no meaning without
        # the actual question and the original order of the alternatives.
        can_recall = not self.ledger["shared_data"] or share
        if can_recall:
            asked = [(q["revision"], row, q) for row in self.issues for q in row["asked"]]
            info["近期访谈"] = [{"位置": row["slot"], "编号": row["id"], "提问": q["question"],
                                 "轮次": rev, "现状": row["state"], "影响": row["impact"][:180]}
                                for rev, row, q in sorted(asked, key=lambda t: t[0])[-3:]]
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
