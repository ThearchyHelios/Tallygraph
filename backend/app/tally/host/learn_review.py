"""Bidirectional checks between independent text anchors and executable occurrences.

No inferred rule is executed here. Ambiguous text is an obligation, never a
default. A catalog match proves a column exists, not what it means.
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass

from ..contracts import digest
from ..tsm.predicates import INVERSE
from .learn_sources import (
    CHOICE, HISTORICAL, LIMIT, MISSING, NEGATIVE, ROLES, Sources, mentions, related, roles, root,
)

SLOTS = frozenset((*ROLES, "goal", "name", "types", "condition"))
INPUTS = ("population", "left", "right")
SUM = r"求和|加总|合计|\bsum\b"
COUNT = r"计数|条数|个数|次数|按.+?计次|\bcount\b"
RATIO = r"比率|比例|占比|百分比|除以|\b(?:ratio|divided by|percentage)\b"
FILTER = r"条件|资格|限定|纳入|计入|筛选|排除|限制|\b(?:filter|eligible|include)\w*\b"
MEASURE = rf"{SUM}|{COUNT}|{RATIO}|计算|业务量|指标|定义|含义|统计|\b(?:metric|calculate|measure)\b"
CLEAR = r"不(?:受限|限制|限|设条件)|无(?:限制|条件|需筛选)|全量|全部计|一律计|\bunrestricted\b"
COMPARISONS = {
    "ge": r">=|≥|大于等于|至少|不(?:低|小|少)于|at least", "le": r"<=|≤|小于等于|最多|不(?:高|大|多)于|at most",
    "ne": r"!=|<>|≠|不等于|不是|不为|排除|not equal to", "gt": r">|高于|大于|超过|greater than",
    "lt": r"<|低于|小于|少于|less than", "present": r"非空|不为空|is not null",
    "is_null": r"为空|缺值|is null", "eq": r"==?|＝|等于|为|是|属于|equals?|is",
}
OP = re.compile(r"\s*(?:" + "|".join(f"(?P<{k}>{v})" for k, v in COMPARISONS.items()) + r")\s*", re.I)
VALUE = re.compile(r"""(?:[“'‘"]([^"’”'“‘]+)["’”']|([+-]?[A-Za-z0-9_.%/-]+|[\u4e00-\u9fff]{1,24}))""")
UNIT = re.compile(r"(?:单位|(?i:\bunit\b))\s*(?:[：:=]|是|为|用|按|(?i:is))?\s*[“「\"']?([^\s，。；、：:\"”'」,;!?）)]+)")
UNCERTAIN = rf"{CHOICE}|{MISSING}|待核|未明确|说法不一|冲突|矛盾"


def terms(rule):
    for role in INPUTS:
        obj = rule.get(role)
        yield role, (obj if role == "population" else obj and obj["where"]) or []


def atom_key(test):
    op = {"eq": "in", "ne": "not_in"}.get(test["op"], test["op"])
    values = sorted(set(digest(v) for v in test["values"]))
    return digest([test["field"], op, values])


def projection(expr, allowed):
    """Project out only the occurrences that a scoped edit can touch."""
    return sorted({digest(sorted({atom_key(t) for t in branch if t["field"] not in allowed}))
                   for branch in expr if any(t["field"] not in allowed for t in branch)})


def facets(proposal, rule):
    """Fingerprints never depend on free text, list order of alternatives, or totals."""
    fact = proposal["fact"]
    out = {"identity": [fact["table"], fact["keys"]], "time": fact["day"],
           "roster": proposal.get("roster"), "name": proposal["name"], "unit": proposal["unit"]}
    for k in ("axes", "types"):
        out.update({k + "." + col: label for col, label in proposal.get(k, {}).items()})
    for role, expr in terms(rule):
        if role != "population" and rule.get(role):
            part = rule[role]
            out[role] = [part["op"], part.get("field")]
        by_field = defaultdict(set)
        for branch in expr:
            for test in branch:
                by_field[test["field"]].add(atom_key(test))
        for field, values in by_field.items():
            out[role + "." + field] = sorted(values)
        if expr:
            out[role + ".$logic"] = projection(expr, set())
    return {k: digest(v)[:24] for k, v in out.items()}


def effects(proposal):
    return [facets(proposal, v) for v in proposal["variants"]]


def differing(plans):
    paths = set().union(*(v.keys() for v in plans))
    changed = {path for path in paths if len({v.get(path) for v in plans}) > 1}
    return sorted(p for p in changed if not p.endswith(".$logic")
                  or not any(x != p and root(x) == root(p) for x in changed))


def guess(text, book, default="goal"):
    cues = roles(text)
    role = next((k for k in INPUTS if k in cues), None)
    if not role:
        role = next(iter(cues), None)
    if not role and re.search(rf"{FILTER}|{LIMIT}", text, re.I):
        role = "condition"
    fields = book.fields(text)
    if role in (*INPUTS, "condition", "types", "axes") and len(fields) == 1:
        return role + "." + fields[0]
    return role or default


def slot_match(one, other):
    if "condition" in (root(one), root(other)):
        a, b = one.partition(".")[2], other.partition(".")[2]
        return (root(one) in (*INPUTS, "condition") and root(other) in (*INPUTS, "condition")
                and (not a or not b or a == b))
    return related(one, other)


def literal_in(value, body):
    if type(value) is bool:
        return bool(re.search(r"\btrue\b|为真|是真" if value else r"\bfalse\b|为假|是假", body, re.I))
    return mentions(body, value)


def normalized_unit(value):
    return "%" if value in {"百分比", "百分数", "％", "percent"} else value


@dataclass(frozen=True)
class Need:
    """A source obligation, independent of all variants and model annotations."""
    slot: str
    kind: str
    start: int
    end: int
    value: str = ""
    op: str = ""
    choice: bool = False
    background: bool = False
    period: str = ""

    def cite(self, book):
        from .learn_sources import ref
        return ref(book.text, self.start, self.end)

    def text(self, book):
        return book.text[self.start:self.end]

    @property
    def field(self):
        return self.slot.partition(".")[2]


# A document's stated use and a schema type declaration do not define
# membership. Keep quoted literals, equality signs and restricted clauses.
_PURPOSE = re.compile(r"\s*(?:本文(?:档)?|资料|数据)?仅(?:作|用作|用于|限于)?(?:技术|内部|教学|功能|开发|方法|系统|软件|流程|操作|公开|数据|研究|分析)*"
                      r"(?:演示|示范|说明|模拟|测试|示例|参考|练习|培训|验证|用途)\s*")
_TYPE = re.compile(r"\s*(?:列|字段|类型|的数据类型)?\s*(?:是|为|属于|is)\s*"
                   r"(?:整数|小数|数字|数值|文本|字符串|日期|布尔|integer|decimal|numeric|text|string|date|boolean)"
                   r"(?:类型|型|列|字段)?\s*", re.I)


def anchors(book: Sources):
    """Extract exact data constraints plus softer, unbound restrictions.

    Track headings over fragments. Never carry a local numerator condition
    into another input, or a historical example into the present domain.
    """
    for part in book.parts:
        role = None
        for block in re.finditer(r"[^，,。；;\n！？?]+", part.body):
            body = block.group()
            local = roles(body)
            explicit = next((k for k in INPUTS if k in local), None)
            if explicit or any(k in local for k in ("time", "roster", "identity", "unit", "scope")):
                role = explicit
            fields = book.fields(body)
            a, b = part.start + block.start(), part.start + block.end()
            choice = bool(re.search(UNCERTAIN, body, re.I))
            background = bool(re.search(HISTORICAL, body, re.I)) or (
                part.background and not re.search(r"当前|现行|新规|本次|现在|\bcurrent\b", body, re.I))
            optional = not choice and re.search(r"^(?:也可|可考虑|可供|备选|\s*optional\b)", body, re.I)
            period = re.search(r"(?<!\d)(?:19|20)\d{2}年", body)

            def need(slot, kind, value="", op=""):
                return Need(slot, kind, a, b, value, op, choice, background, period.group() if period else "")

            if choice and (local or fields or re.search(rf"{MEASURE}|{FILTER}|{LIMIT}", body, re.I)):
                yield need(guess(body, book, role or "goal"), "unclear")
            if unit := UNIT.search(body):
                raw = unit.group(1).removesuffix(".")
                if not re.search(UNCERTAIN, raw, re.I):
                    yield need("unit", "unit", normalized_unit(raw))
            elif re.search(r"百分(?:数|比)|以\s*[%％]\s*(?:表示|计)|\bpercent(?:age)?\b", body, re.I):
                yield need("unit", "unit", "%")
            if re.search(RATIO, body, re.I) or role == "right":
                yield need("right", "ratio")
            if (period and explicit) or ("scope" in local and re.search(
                    r"\d{4}|开始|以前|之后|截至|仅限|\b(?:from|until)\b", body, re.I)):
                yield need("scope", "scope")
            if "roster" in local and not re.search(r"无需|没有|缺少|暂无", body):
                yield need("roster", "roster")
            if "identity" in local and fields and not optional and not re.search(
                    r"重复|不唯一|冲突|\bduplicate", body, re.I):
                for col in fields:
                    yield need("roster" if "roster" in local else "identity", "key", col)
            if "time" in local and fields and "identity" not in local:
                # One date role can be checked. Several mentioned dates are
                # possible alternatives, not multiple required date columns.
                candidates = [f for f in fields if any(
                    "DATE" in str(t["columns"].get(f, "")).upper() for t in book.tables.values())]
                if len(candidates or fields) == 1 and not re.search(r"[<>]=?", body):
                    yield need("roster" if "roster" in local else "time", "day", (candidates or fields)[0])

            matches = list(book.names.finditer(body))
            tests = []
            for i, match in enumerate(matches):
                field = match.group()
                suffix = body[match.end():]
                if not explicit and not body[:match.start()].strip() and _TYPE.fullmatch(suffix):
                    continue
                op = OP.match(suffix)
                if not op:
                    continue
                operator = op.lastgroup
                tail = suffix[op.end():]
                value = VALUE.match(tail)
                if operator in ("present", "is_null"):
                    raw = ""
                elif value:
                    raw = value.group(1) or value.group(2).removesuffix(".")
                    if not value.group(1):
                        raw = re.split(r"时|则|并且|且|才|或者|以及|除外|的(?:记录|对象)|不计|计入", raw)[0]
                    if not raw or re.search(rf"{UNCERTAIN}|{MEASURE}|{ROLES['identity']}|{ROLES['time']}", raw, re.I):
                        continue
                else:
                    continue
                # An explicit negation of a predicate applies to that
                # occurrence. It does not change the entire population.
                before = body[matches[i-1].end() if i else 0:match.start()]
                if re.search(NEGATIVE, before, re.I) or re.search(
                        r"^\s*(?:时|的记录)?(?:除外|不计|排除)", tail[value.end():] if value else ""):
                    operator = INVERSE[operator]
                tests.append(need((role or "condition") + "." + field, "test", raw, operator))
            yield from tests
            if len(tests) > 1 and re.search(r"同时|并且|且|以及|\band\b|或|\bor\b", body, re.I):
                yield need(role or "condition", "connective", "any" if re.search(r"或|\bor\b", body, re.I) else "all")
            if role != "population":
                for op, marker in [("sum", SUM), ("count", COUNT)]:
                    if re.search(marker, body, re.I):
                        used = [c for c in fields if c not in {t.field for t in tests}]
                        yield need(role or "goal", "input", used[0] if op == "sum" and len(used) == 1 else "", op)
            limited = re.search(LIMIT, body, re.I) or (
                explicit and (re.search(FILTER, body, re.I) or (role == "population" and fields)))
            if limited and not tests and not re.search(CLEAR, body, re.I):
                if re.fullmatch(r"\s*(?:例外|限制|条件|exceptions?)\s*[:：]?\s*", body, re.I):
                    continue
                if not fields and not local and _PURPOSE.fullmatch(body):
                    continue
                # A statement solely about the control or the identity is
                # not itself a membership predicate.
                if not explicit and set(local).intersection({"identity", "roster", "time", "unit", "axes"}):
                    continue
                field = "." + fields[0] if len(fields) == 1 else ""
                yield need((role or "condition") + field, "restriction", "",
                           "negative" if re.search(NEGATIVE, body, re.I) else "")


def candidates(rule):
    for role, expr in terms(rule):
        for branch in expr:
            for test in branch:
                yield role + "." + test["field"], test


def covers(test, need):
    if need.kind == "restriction":
        return not need.op or test["op"] in ("ne", "not_in", "is_null", "present", "gt", "lt", "ge", "le")
    if need.op not in ("eq", "ne"):
        return need.op == test["op"] and (not need.value or any(
            str(v) == need.value for v in test["values"]))
    permitted = ("eq", "in") if need.op == "eq" else ("ne", "not_in")
    return test["op"] in permitted and any(
        str(v) == need.value or (type(v) is bool and literal_in(v, need.value)) for v in test["values"])


def conflict_pairs(needs):
    """Compare singleton declarations at *the same occurrence* only."""
    grouped = defaultdict(list)
    for item in needs:
        if item.choice or item.background or item.kind not in ("unit", "day", "test", "input"):
            continue
        group = grouped[item.slot, item.kind]
        for prior in group:
            if item.period and prior.period and item.period != prior.period:
                continue
            if (item.value, item.op) == (prior.value, prior.op):
                continue
            if item.kind == "test":
                distinct = (item.op == prior.op == "eq" and item.start != prior.start)
                inverted = item.value == prior.value and item.op == INVERSE.get(prior.op)
                if not (distinct or inverted):
                    continue
            elif item.kind == "input" and item.slot == "goal":
                continue
            yield prior, item
            break
        if not any((item.value, item.op, item.period) == (p.value, p.op, p.period) for p in group):
            group.append(item)


def matches(need, proposal, rule, book, basis):
    role, value = root(need.slot), need.value
    if need.kind == "ratio":
        return bool(rule.get("right"))
    if need.kind == "unit":
        return normalized_unit(proposal["unit"]) == value
    if need.kind == "scope":
        # A trial period or a time column cannot represent a validity interval.
        return False
    if need.kind == "roster":
        return True  # Missing control is a distinct material stop, never a model-format repair.
    if need.kind in ("key", "day"):
        link = proposal.get("roster" if role == "roster" else "fact")
        return bool(link and (value == link["day"] or (need.kind == "key" and value in link["keys"])))
    if need.kind == "input":
        return any(rule.get(side) and rule[side]["op"] == need.op
                   and (not value or rule[side]["field"] == value)
                   for side in (("left", "right") if role == "goal" else (role,)))
    body = need.text(book)
    if need.kind == "test":
        # A mandatory atom accidentally placed on just one OR branch is
        # still an omission. Preserve the source's own disjunctions.
        disjoint = re.search(r"或|\bor\b", body, re.I)
        for path, expr in terms(rule):
            if not expr or not slot_match(need.slot, path):
                continue
            def present(test):
                if need.op == "eq" and len(test["values"]) > 1 and not disjoint:
                    return False
                return test["field"] == need.field and covers(test, need)
            branches = [any(present(test) for test in group) for group in expr]
            if (any if disjoint else all)(branches):
                return True
        return False
    if need.kind == "connective":
        names = set(book.fields(body))
        for path, expr in terms(rule):
            if not slot_match(need.slot, path):
                continue
            sets = [{t["field"] for t in group} for group in expr]
            if value == "all" and sets and all(names <= s for s in sets):
                return True
            if value == "any" and len(names) == 1 and (
                    len(sets) > 1 or any(t["op"] == "in" for group in expr for t in group)):
                return True
            if value == "any" and len(sets) > 1 and names <= set.union(*sets) and not all(names <= s for s in sets):
                return True
        return False
    for slot, test in candidates(rule):
        if not slot_match(slot, need.slot) or not covers(test, need):
            continue
        if need.field:
            return True
        if (any(literal_in(v, body) for v in test["values"]) or mentions(body, test["field"])
                or any(related(k, slot) and loc[0] < need.end and loc[1] > need.start for k, loc in basis.items())):
            return True
    return False


class Review:
    """Recoverable source conflicts and a per-variant audit of grounded claims."""

    def __init__(self, book, memory):
        self.book = book
        self.memory = memory
        self.needs = list(anchors(book))
        self.gaps = []
        self.claims = []
        self.restricted = []
        self.exempt = set()
        self.conflicts = []
        self.lookups = []

    def discover(self, aside):
        # "Background" is a limited use of evidence, not deletion. Strong
        # current declarations cannot be waived by supplying a plausible reason.
        live = []
        for need in self.needs:
            loc = need.cite(self.book)
            why = next((reason for span, reason in aside if span[0] <= need.start and need.end <= span[1]), "")
            if self.memory.unusable(loc):
                self.exempt.add(need)
                self.restricted.append({"slot": need.slot, "ref": loc, "why": "答复未覆盖该项，不作为业务决定"})
            elif self.memory.superseded(need):
                self.exempt.add(need)
                self.restricted.append({"slot": need.slot, "ref": loc, "why": "该位置有范围相同的修订，旧说法仅作历史依据"})
            elif need.background or (why and any(
                    span[0] <= need.start and need.end <= span[1] and re.search(HISTORICAL, self.book.read(span), re.I)
                    and not need.field and not need.op for span, _ in aside)):
                self.exempt.add(need)
                self.restricted.append({"slot": need.slot, "ref": loc, "why": why or "示例或历史说法，未用作当前规范"})
            elif need.kind == "unclear" or need.choice:
                self.memory.ambiguity(need.slot, loc)
            else:
                live.append(need)
        for x, y in conflict_pairs(live):
            self.conflicts.extend((x, y))
            self.memory.conflict(x.slot, x.cite(self.book), y.cite(self.book))
        # A later statement may contradict a resolved choice even when the
        # original text expressed a question rather than two declarations.
        if self.memory.new and self.memory.last and self.memory.new["state"] in ("lead", "fact"):
            for need in live:
                if need.end <= self.memory.new["ref"][0] or need.kind not in ("test", "input", "unit", "day"):
                    continue
                for issue in self.memory.issues:
                    if issue["state"] != "decided" or not slot_match(need.slot, issue["slot"]):
                        continue
                    if not any(matches(need, self.memory.last, v, self.book, {}) for v in self.memory.last["variants"]):
                        prior = next(a for a in self.memory.answers if a["revision"] == issue["answer"])
                        self.conflicts.append(need)
                        self.memory.conflict(need.slot, prior["ref"], need.cite(self.book))

    def gap(self, index, slot, message, loc):
        item = {"variant": index, "slot": slot, "problem": message, "ref": loc}
        if item not in self.gaps:
            self.gaps.append(item)

    def check(self, answer, basis):
        prop, locations = answer["proposal"], answer["locations"]
        effects_seen = set()
        for i, rule in enumerate(prop["variants"]):
            loc = self.book.cite(rule["quote"])
            if loc[:2] != list(locations[i]):
                self.gap(i, "goal", "原文位置已失效", loc)
            impact = facets(prop, rule)
            # Name, meaning and quote cannot create distinct alternatives.
            if digest(impact) in effects_seen:
                self.gap(i, "goal", "调整措辞或次序没有形成新的计算解释", loc)
            effects_seen.add(digest(impact))
            refs = defaultdict(list)
            for need in self.needs:
                if need in self.exempt or need.kind == "unclear":
                    continue
                if matches(need, prop, rule, self.book, basis):
                    refs[need.slot].append(need.cite(self.book))
                elif need not in self.conflicts and not need.choice:
                    self.gap(i, need.slot, {
                        "scope": "当前表达式不能证明适用期，应明确限用或待定",
                        "key": "身份键未逐项对应", "day": "时间角色不同", "ratio": "遗漏分母",
                        "unit": "单位不同", "input": "聚合方式或输入列不同", "roster": "缺少独立应报依据",
                        "connective": "条件的合取或析取未保留",
                    }.get(need.kind, "限制、取值、否定或所在输入未对应"), need.cite(self.book))
            for slot in {n.slot for n in self.conflicts}:
                if slot not in refs and not any(k == slot for k, _ in candidates(rule)):
                    self.gap(i, slot, "存在冲突，不能从所有解释中略去该位置", loc)
            self.forward(i, prop, rule, loc, basis, refs)
            self.claims.append({"effect": digest(impact), "quote": loc,
                                "support": {k: v[:6] for k, v in refs.items()}})
        return self.gaps

    def forward(self, i, prop, rule, loc, basis, refs):
        body = self.book.read(loc)
        informative = (self.book.fields(body) or re.search(rf"{MEASURE}|{LIMIT}|{FILTER}", body, re.I)
                       or roles(body) or mentions(body, prop["name"]) or self.memory.decision_at(loc))
        if not informative or self.memory.unusable(loc) or re.search(HISTORICAL, body, re.I) and not refs:
            self.gap(i, "goal", "引文不能支持本次业务主张", loc)
        if prop["unit"] and not refs.get("unit") and not mentions(self.book.text, prop["unit"]) and not (
                prop["unit"] == "%" and re.search(RATIO, self.book.text, re.I)):
            self.gap(i, "unit", "单位缺乏业务依据", loc)
        if rule.get("right") and not any(r == "right" for r in refs) and not re.search(
                rf"{RATIO}|{ROLES['right']}|[%％/]", self.book.text, re.I):
            self.gap(i, "right", "原文未定位分母或比率依据", loc)
        for side in ("left", "right"):
            term = rule.get(side)
            if not term or not term.get("field"):
                continue
            field = term["field"]
            if not mentions(self.book.text, field) and side not in basis and not re.search(SUM, body, re.I):
                self.gap(i, side, "求和列未与原文对应，请用 basis 补充原句", loc)
            elif side in basis:
                refs[side].append(basis[side])
        for slot, test in candidates(rule):
            evidence = [key for key in refs if slot_match(key, slot)]
            linked = basis.get(slot) or basis.get(root(slot))
            if linked and not self.memory.unusable(linked):
                refs[slot].append(linked)
            # Test every literal separately, even on an IN branch. Catalog
            # membership, a nearby unrelated number, and observed frequency
            # are insufficient to define a condition.
            for value in test["values"] or [None]:
                if self.memory.inherited(slot, test):
                    continue
                found = False
                for part in self.book.parts:
                    if value is not None and not literal_in(value, part.body):
                        continue
                    direct = test["field"] in part.fields
                    linked_here = linked and linked[0] < part.end and linked[1] > part.start
                    relevant = (part.limit or part.choice or set(INPUTS).intersection(part.roles)
                                or re.search(rf"{FILTER}|{MEASURE}", part.body, re.I))
                    if not (direct or linked_here or relevant or self.memory.answer_part(part, slot)):
                        continue
                    if part.background and not linked_here and not evidence:
                        continue
                    anchor = self.book.reference(part)
                    if self.memory.unusable(anchor):
                        continue
                    bindings = [n for n in self.needs if n.kind == "test" and n.value == str(value)
                                and part.start <= n.start < part.end]
                    if bindings and not any(slot_match(n.slot, slot) and covers(test, n)
                                            and (n not in self.exempt or self.memory.selected(slot, rule))
                                            for n in bindings):
                        continue
                    if value is None and not re.search(r"空|缺失|null|missing|present", part.body, re.I):
                        continue
                    if not evidence:
                        refs[slot].append(anchor)
                    found = True
                    break
                if not found:
                    if (value is not None and not any(n.kind == "test" and slot_match(n.slot, slot)
                                                     for n in self.needs) and not self.memory.inherited(slot, test)):
                        self.lookups.append((slot, loc))
                    self.gap(i, slot, "条件或具体原值缺乏适用的业务依据，请检索或补对应原句", loc)
                    break
