"""Resolve what a respondent did, separately from which proposal would match.

A vote needs a complete act with an object. A fragment of a report, a quoted
sentence, a hypothetical and an unparsed modifier cannot provide that act.
Negative acts can constrain another explicit choice but never select a default.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace

from ..contracts import digest
from .learn_claim_guard import contrast, exact_atom, family
from .learn_review import (
    COUNT, INPUTS, OP, SUM, UNIT, anchors, atom_key, candidates, differing, effects, report_matches, slot_match, terms,
)
from .learn_sources import QUOTED, ROLES, Sources, clauses, encode, prose, root


_OPERATORS = {"eq": "=", "ne": "≠", "gt": ">", "ge": "≥", "lt": "<", "le": "≤",
              "in": "属于", "not_in": "不属于", "is_null": "为空", "present": "非空"}


def _predicate(test):
    op, values = test["op"], test["values"]
    condition = f'{encode(test["field"])} {_OPERATORS[op]}'
    if not values:
        return condition
    return condition + " " + encode(values if op in ("in", "not_in") else values[0])


def _conditions(expr):
    if not expr:
        return "不限"
    groups = [" 且 ".join(map(_predicate, branch)) for branch in expr]
    return groups[0] if len(groups) == 1 else " 或 ".join(f"（{group}）" for group in groups)


def _summary(rule):
    conditions = dict(terms(rule))
    parts = ["总体 " + _conditions(conditions["population"])]
    for side, label in (("left", "分子" if rule.get("right") else "第一输入"), ("right", "分母")):
        if item := rule.get(side):
            measure = "计数" if item["op"] == "count" else f'对 {encode(item["field"])} 求和'
            parts.append(f"{label} {measure}（条件 {_conditions(conditions[side])}）")
    return "。".join(parts)


def choice_paths(plans, paths, index):
    """A third alternative can conceal a contrast in the branch structure."""
    selected = plans[index]
    result = list(paths)
    for other in plans:
        if other != selected and all(selected.get(k) == other.get(k) for k in result):
            result.extend(p for p in differing([selected, other]) if p.endswith(".$logic")
                          and any(root(p) == root(k) for k in paths))
    return result


def executable_choices(prop, *, focus=()):
    """Project the normalized offer using the very same effect IDs as the ledger."""
    plans = effects(prop)
    paths = focus or differing(plans)
    return [dict(id=digest(plan), number=i+1, summary=_summary(rule), paths=choice_paths(plans, paths, i))
            for i, (rule, plan) in enumerate(zip(prop["variants"], plans))]


_ACTOR = re.compile(
    r"我们|我方|本人|本方|我|业务方|业务|主管|负责人|管理方|双方|"
    r"本次|这次|此次|现(?:在)?|当前|最终|正式|明确|一致|统一|直接|就|已(?:经)?|"
    r"(?:经(?:过)?|通过)?(?:讨论|审议|评议|签发|核实|核对|复核)(?:后)?|而是|但是|但|\s+")
_CHOOSE = re.compile(
    r"确认|决定|裁定|批准|采纳|采取|采用|使用|选用|选择?|同意|支持|赞成|认可|执行|按(?:照)?|"
    r"改选|改用|改为|改成|改采(?:用)?|改(?:为)?选(?:择)?")
_REJECT = re.compile(r"(?:不|拒绝)(?:予以?)?(?:" + _CHOOSE.pattern + r")|反对|拒绝|否决")
_RETRACT = re.compile(r"撤回|撤销|取消|收回|废止|作废")
_PREVIOUS = re.compile(r"(?:上次|此前|刚才|之前|先前|原来|原有|原先|原|前次|之前做出)(?:的)?"
                       r"(?:选择|决定|确认|意见|答复|裁决|裁定|决议)")
_OWNER = re.compile(r"([\w·]{1,32}?)的?" + _PREVIOUS.pattern)
_OPTION = re.compile(r"(?:第\s*)?(?:方案|备选|候选|解释|口径|选项)?\s*([1-5一二三四五])"
                     r"(?:号|个|条|项|种)?(?:方案|备选|候选|解释|口径|选项)?"
                     r"(?:来)?(?:执行|计算|办理|处理)?")
_SPEAKER = re.compile(r"([\w·]{1,32}?)的?(?:意见|建议|主张|提议|说法)")
_ROLE = re.compile("|".join(f"(?P<{key}>{ROLES[key]})" for key in INPUTS), re.I)
_EXPLANATION = re.compile(r"(?:也?就是(?:说)?|也?即|具体(?:为|是)|含义是|换言之|说明)[：: ]*")
_CONTEXT = re.compile(r"(?:经(?:过)?|通过)(?:讨论|审议|评议|核实|核对|复核)(?:后)?|"
                      r"(?:按|依照)(?:该|此|这个|这一|上述|以上)(?:意见|条件|规则|口径|建议|方案|解释)(?:执行|办理|处理)?|"
                      r"(?:今后|以后|继续)(?:沿用|执行)|无需(?:更多|补充)?(?:证据|资料)")
_REASON = re.compile(r"(?:因为|由于|(?:理由|原因)(?:是|为|如下)?[：:]?|为了|这样(?:能|可))\s*(?=\S)")
# A direct statement under answer_kind=decision may specify its own business
# proposition. Account for the full governing phrase outside the operand.
_GOVERNOR = re.compile(
    r"应(?:当)?|须|必须|将|按(?:照)?|采用|限定|改为|改成|改用|取|为|是|定为|算|仅|只|计入|计|"
    r"纳入|保留|排除|剔除|不(?:计入|计|纳入|包括|含)|包括|包含|含|满足|要求|条件|使用|统计|计数|"
    r"求和|加总|合计|累加|累计|的|且|并且|同时|或(?:者)?|以及|[:：()（）\s]")

# Whether a boundary is included is a semantic property of an actual pair of
# alternatives. Resolve this shorthand only after grounding the contrast.
_ENDPOINT = r"等号|端点|边界(?:值)?|临界值|起点|下限|下界|上限|上界"
_INCLUDE = r"(?:计入|计|算入|算|含|包括|包含|纳入|保留)"
_BOUNDARY = re.compile(
    rf"(?:{_ENDPOINT})(?:也|要|应|的记录|的对象)?(?P<after>不?{_INCLUDE}|排除)|"
    rf"(?P<before>不?{_INCLUDE}|排除)(?:{_ENDPOINT})")


def _consume(pattern, text):
    while match := pattern.match(text):
        text = text[match.end():].lstrip()
    return text


@dataclass(frozen=True)
class Speech:
    start: int
    end: int
    body: str
    act: str
    payload: str
    side: str = ""
    addressed: bool = False


def speech(piece):
    """Only complete leading subjects and predicates may govern an object."""
    raw = piece[0].strip()
    text = _consume(_ACTOR, raw)
    act = "statement"
    if _CONTEXT.fullmatch(raw):
        act = "context"
    elif marker := _REASON.match(raw):
        act, text = "reason", raw[marker.end():]
    elif marker := _EXPLANATION.match(raw):
        act, text = "explanation", raw[marker.end():]
    elif marker := _REJECT.match(text):
        act, text = "reject", text[marker.end():]
    else:
        text = re.sub(r"^的(?=决定|选择)", "", text)
        while verb := _CHOOSE.match(text):
            if verb[0].startswith("改"):
                act = "change"
            elif act == "statement":
                act = "choose"
            text = text[verb.end():].lstrip(" 是为：:")
        if verb := _RETRACT.match(text):
            act, text = "withdraw", text[verb.end():]
    side = ""
    if match := _ROLE.match(text):
        # 第一项 and 第二项 also denote option numbers. Never consume a
        # displayed ordinal as a numerator or denominator.
        if not match[0].startswith(("第一项", "第二项")):
            side = match.lastgroup
            text = text[match.end():].lstrip(" ：:")
            # An action inside the object of a rejection, retraction or
            # explanation is not a second independent instruction.
            if act in ("statement", "choose", "change"):
                if verb := _REJECT.match(text):
                    act, text = "reject", text[verb.end():]
                elif verb := _CHOOSE.match(text):
                    act = "change" if verb[0].startswith("改") else "choose" if act == "statement" else act
                    text = text[verb.end():].lstrip(" 是为：:")
                elif act == "statement" and (verb := _RETRACT.match(text)):
                    act, text = "withdraw", text[verb.end():].strip()
    return Speech(piece.start(), piece.end(), raw, act, text.strip(), side)


def parse(text):
    return [speech(piece) for piece in clauses(text) if piece[0].strip()]


def position(text, options, paths, book):
    """Consume an explicitly identified position of the sealed contrast.

    A source 'condition' can stand for a local filter only at the actual
    input where the displayed rules differ. An unnumbered input requires
    one physical input in *every* variant. A field cannot change that role.
    Return the remaining text, or None if the position is not established.
    """
    sides = {root(k) for k in paths}
    if len(sides) != 1 or not sides <= set(INPUTS):
        return None
    side, = sides
    body = text.strip()
    role = ""
    if head := _ROLE.match(body):
        if _OPTION.fullmatch(head[0]):
            return None  # An option index cannot also locate the input.
        role, body = head.lastgroup, body[head.end():]
    elif head := re.match(r"(left|right|population)(?![a-zA-Z_0-9])", body):
        role, body = head[1], body[head.end():].removeprefix(".")
    elif head := re.match(r"(?:计算)?输入", body):
        if not options or not all(v.get("left") and not v.get("right") for v in options):
            return None
        role, body = "left", body[head.end():]
    if role and role != side:
        return None
    if role:
        body = body.strip().removeprefix("的").lstrip()
    if field := book.names.match(body):
        if set(paths) != {side+"."+field[0]}:
            return None
        body = body[field.end():].strip().removeprefix("的").lstrip()
    elif not role:
        return None
    if body.startswith("条件"):
        body = body[2:].strip().removeprefix("的").lstrip()
    return body.strip()


def positioned(pieces, options, paths, book):
    """Bind a position before or after the act, without discarding any words.

    Position-only clauses carry no authority. A separate choice must be
    present, and every original position still has to match the same offer.
    """
    for piece in pieces:
        if piece.act not in ("statement", "choose", "change"):
            yield piece
            continue
        body = piece.body
        target = position(body.removeprefix("用于"), options, paths, book)
        if target == "":
            yield replace(piece, act="position", addressed=True)
            continue
        if target is not None:
            rest = _consume(_ACTOR, target.lstrip("：: "))
            verb = _CHOOSE.match(rest)
            if verb or target.startswith(("：", ":")):
                selector = rest[verb.end():].lstrip("：: ") if verb else rest
                if ordinal(selector, len(options)) is not None:
                    action = "change" if verb and verb[0].startswith("改") else "choose"
                    yield replace(piece, act=action, payload=selector, addressed=True)
                    continue
        subject = _consume(_ACTOR, body)
        if piece.act in ("choose", "change") and _CHOOSE.match(subject):
            target = position(_consume(_CHOOSE, subject), options, paths, book)
            if target and ordinal(target, len(options)) is not None:
                yield replace(piece, payload=target, addressed=True)
                continue
        yield piece


def ordinal(text, count):
    match = _OPTION.fullmatch(text.strip(" 。!！."))
    if match:
        value = match[1]
        index = int(value)-1 if value.isdigit() else "一二三四五".index(value)
        if index < count:
            return index


def affirmative(piece, needs):
    """Verify the full speech frame around a parsed business predicate."""
    if piece.act not in ("statement", "choose", "change") or not needs:
        return False
    if any(n.choice or n.background or n.period for n in needs):
        return False
    tests = [n for n in needs if n.kind == "test" and n.span]
    if tests:
        # Match the same spans parsed from this clause. Neither a code nor
        # a comparison embedded in another person's statement is sufficient.
        body = piece.body
        for need in sorted(tests, key=lambda n: n.span, reverse=True):
            body = body[:need.span[0]] + " " + body[need.span[1]:]
        body = _consume(_ACTOR, body.strip())
        body = _consume(_CHOOSE, body)
        if re.search(r"第[一二]项", body):
            return False
        body = _ROLE.sub(" ", body)
        body = re.sub(r"(?:的(?:记录|对象))?(?:执行|计算|办理|处理|才计入|才纳入)?$", "", body.strip())
        return not _consume(_GOVERNOR, body)
    if len(needs) != 1:
        return False
    need, = needs
    if need.kind == "input":
        # The complete reduction, including its own operand, must be the
        # object of the affirmative act. A mention elsewhere has no force.
        body = piece.payload
        if need.value:
            body = body.replace(need.value, "", 1).strip()
        return bool(re.fullmatch(SUM if need.op == "sum" else COUNT, body, re.I))
    if need.kind == "unit":
        return bool(UNIT.fullmatch(piece.payload))
    if need.kind in ("day", "key") and root(need.slot) in ROLES:
        return bool(re.fullmatch(r"(?:" + ROLES[root(need.slot)] + r")\s*(?:采用|按|改为|是|为|[：:=])?\s*"
                                 + re.escape(need.value), piece.payload, re.I))
    return False


def withdrawal(piece):
    if piece.act != "withdraw":
        return False
    if not piece.payload:
        return True
    return bool(_PREVIOUS.fullmatch(piece.payload) or _OPTION.fullmatch(piece.payload)
                or _OWNER.fullmatch(piece.payload))


def mentions_withdrawal(text):
    return bool(_RETRACT.search(prose(text)))


def indirect_withdrawal(pieces):
    """An embedded or quoted verb alone does not address a decision."""
    from .active_learning import _CONTINGENT

    found = False
    for piece in pieces:
        if piece.act in ("withdraw", "choose", "change"):
            return False
        if not _RETRACT.search(piece.body):
            continue
        found = True
        visible = prose(piece.body)
        verb = _RETRACT.search(visible)
        if verb and piece.act == "statement":
            before = visible[:verb.start()]
            if _ACTOR.match(before) and not _CONTINGENT.search(before):
                return False  # The speaker may be challenging their own decision.
    return found


def previous_vote(piece):
    return bool(_PREVIOUS.fullmatch(piece.payload))


def withdrawal_owner(piece):
    if previous_vote(piece):
        return ""
    who = _OWNER.fullmatch(piece.payload)
    if who and who[1] not in ("我", "本人", "我方", "我们"):
        return who[1]
    return ""


def boundary(piece):
    match = _BOUNDARY.fullmatch(piece.payload)
    if match:
        verb = match["after"] or match["before"]
        return verb != "排除" and not verb.startswith("不")


def _endpoint_family(text):
    if re.search(r"下[界限]|起点", text):
        return "lower"
    if re.search(r"上[界限]", text):
        return "upper"


def _title(text):
    """Only a separately delimited title, never a shared substring."""
    header = re.fullmatch(r"([^（(：:）)]+?)(?:[（(].+[）)]|[：:].+)", prose(text))
    if header:
        return text[:header.end(1)].strip()


def _unquote(text):
    return text[1:-1] if QUOTED.fullmatch(text) else text


def named_indices(text, options, book):
    name = _unquote(text.strip())
    if not name or _ROLE.fullmatch(name) or name in book.columns:
        return set()
    return {i for i, option in enumerate(options)
            for label in (option["meaning"], _title(option["meaning"]))
            if label and name == _unquote(label)}


def _description_error(text, prop, index, paths, tables, focus):
    """Check assertions in the label. A bare title is never evidence for a rule."""
    rule = prop["variants"][index]
    source = Sources({"materials": text, "tables": tables})
    fields = {p.partition(".")[2] for p in paths if "." in p and not p.endswith(".$logic")}
    # An operator without a field can describe a unique displayed contrast.
    if len(fields) == 1 and not source.fields(text) and OP.match(text):
        source = Sources({"materials": next(iter(fields)) + " " + text, "tables": tables})
    for need in anchors(source):
        # A parser diagnostic is not a contrary assertion. Review checks
        # evidence for the actual rule independently of the display label.
        if need.background or need.kind not in ("test", "connective", "input", "ratio", "unit"):
            continue
        if root(need.slot) == "condition":
            # A fixed condition in another role cannot rescue a false explanation.
            targets = {root(p) for p in paths if slot_match(need.slot, p)}
            if len(targets) == 1:
                need = replace(need, slot=next(iter(targets)) + need.slot[len("condition"):])
        if not report_matches(need, prop, rule, source):
            return need.slot
    pieces = parse(text)
    if title := _title(text):
        pieces.extend(parse(title))
    for piece in pieces:
        include = boundary(piece)
        if include is None:
            continue
        axis = _endpoint_family(piece.payload)
        # An implicit endpoint refers to the contrast actually interviewed.
        # No pair, no bound position, or multiple distinct endpoints gives
        # no proof that a generic title contradicts a particular predicate.
        delta = contrast(prop, paths, index)
        endpoints = {(path, family(t["op"]), digest(t["values"]), t["op"] in ("ge", "le"))
                     for path, t in candidates(rule)
                     if (root(path) == piece.side if piece.side else path in focus)
                     and (not delta or atom_key(t) in delta.get(path, {}).get("required", ()))
                     and family(t["op"]) in ((axis,) if axis else ("lower", "upper"))}
        if len(endpoints) == 1:
            path, _, _, inclusive = endpoints.pop()
            if inclusive != include:
                return path


def description_differences(prop, tables, *, focus, question=""):
    """Keep the option and execution position available to downstream checks."""
    # After selection the contrast is no longer present in a singleton
    # draft. Resolve an omitted role from the original interview then.
    paths = differing(effects(prop)) or sorted(focus)
    descriptions = [(i, v["meaning"]) for i, v in enumerate(prop["variants"])]
    for prompt in dict.fromkeys((prop.get("question", ""), question)):
        for piece in parse(prompt):
            number = _OPTION.match(piece.body)
            if number and piece.body[number.end():].lstrip().startswith(("：", ":", "（", "(")):
                index = ordinal(number[0], len(prop["variants"]))
                if index is not None:
                    descriptions.append((index, piece.body[number.end():].strip(" ：:（()）")))
    for i, text in descriptions:
        if slot := _description_error(text, prop, i, paths, tables, focus):
            yield i, slot


def description_conflicts(prop, tables, *, focus, question=""):
    """Never let a label or a numbered explanation reverse a displayed calculation."""
    return [f"候选 {i+1} 说明与执行不一致（{slot}）"
            for i, slot in description_differences(prop, tables, focus=focus, question=question)]


def boundary_indices(piece, options, paths, recorded, required):
    """Compare exact pre-interview endpoints, independently of model labels."""
    by_end = {}
    for _, need in recorded:
        if (need.kind != "test" or need.op not in ("ge", "le", "gt", "lt") or not need.field
                or not any(slot_match(need.slot, p) for p in paths)):
            continue
        axis = family(need.op)
        if _endpoint_family(piece.payload) not in (None, axis):
            continue
        for path in paths:
            if not slot_match(need.slot, path):
                continue
            for i, rule in enumerate(options):
                expr = dict(terms(rule)).get(root(path))
                if expr and all(any(exact_atom(test, need) for test in branch) for branch in expr):
                    key = path, axis, need.value
                    by_end.setdefault(key, {}).setdefault(need.op in ("ge", "le"), set()).add(i)
    contrasts = [pair for pair in by_end.values() if len(pair) == 2 and not pair[True] & pair[False]]
    if len(contrasts) == 1:
        return contrasts[0][required]
    return set()


def components(pieces):
    """A parenthesis or colon can attach a qualification to an ordinal.

    Keep both checks. In particular an ordinal cannot become a role in a
    predicate, and the predicate cannot override the ordinal.
    """
    for piece in pieces:
        number = _OPTION.match(piece.payload)
        if not number or piece.act not in ("choose", "change", "statement", "withdraw"):
            yield piece
            continue
        rest = piece.payload[number.end():].strip()
        if not rest or rest[0] not in "（(：:":
            yield piece
            continue
        if rest[0] in "（(" and rest[-1] not in "）)":
            yield piece
            continue
        text = rest[1:-1] if rest[0] in "（(" else rest[1:]
        if not text.strip():
            yield piece
            continue
        yield replace(piece, payload=number[0], body=piece.body[:-len(rest)].strip())
        for clause in parse(text):
            yield replace(clause, act="explanation") if clause.act == "statement" else clause


def withdrawal_object(pieces):
    """Keep an ordinal's enclosed and following qualifications with the old act.

    An inner act never starts a replacement. Keep each qualification's
    original role, which speech() has already removed from its payload.
    """
    first, *details = components(pieces[:1])
    if first is not pieces[0] and not details:
        return first, None, ()  # The group contained no verifiable clause.
    end = 1
    while end < len(pieces) and pieces[end].act == "explanation":
        details.append(pieces[end])
        end += 1
    if any(p.act != "explanation" for p in details):
        return first, None, ()
    objects = [p.body[m.end():] if (m := _EXPLANATION.match(p.body)) else p.body for p in details]
    return first, objects, pieces[end:]


def selector_spans(text, choice, options, paths, book):
    """Locate the original selector, independently of the role in its qualifier."""
    addresses = []
    selector = None
    for piece in positioned(parse(text), options, paths, book):
        if piece.addressed:
            addresses.append((piece.start, piece.end))
        if piece.act not in ("choose", "change", "statement"):
            continue
        number = _OPTION.match(piece.payload)
        if number and ordinal(number[0], len(options)) == choice:
            start = piece.start + text[piece.start:piece.end].rfind(piece.payload)
            selector = start, start+len(number[0])
    return selector, addresses


def references(text, options, paths, book, recorded):
    """Return independently constrained indices and predicates, or no mandate."""
    if re.search(r"[?？]", prose(text)):
        return
    allowed = set(range(len(options)))
    explicit = directed = located = False
    rejected = set()
    requirements = []
    speakers = set()
    pieces = parse(text)
    exact = named_indices(text.strip(" 。"), options, book)
    if exact and len(pieces) > 1:
        # A complete displayed name can include a qualifier, e.g. an
        # endpoint. It is checked by Knowledge.named_boundary during review.
        if any(p.act in ("reject", "withdraw") for p in pieces):
            return
        allowed &= exact
        explicit = True
        pieces = []
    for piece in components(positioned(pieces, options, paths, book)):
        if piece.side and not any(root(k) == piece.side for k in paths):
            return
        if piece.act == "context":
            continue
        if piece.act == "position":
            located = True
            continue
        if piece.act in ("explanation", "reason"):
            if not explicit and not requirements:
                return
            if (piece.act == "reason" and not piece.side and not book.fields(piece.body)
                    and not _OPTION.fullmatch(piece.payload) and not re.search(_ENDPOINT, piece.payload)
                    and not _CHOOSE.search(piece.payload) and not _REJECT.search(piece.payload)):
                continue
            plain = _EXPLANATION.sub("", piece.body, count=1) if piece.act == "explanation" else (
                _REASON.sub("", piece.body, count=1))
            piece = replace(piece, act="statement", body=plain)
        if piece.act == "withdraw":
            return
        target = piece.payload
        index = ordinal(target, len(options))
        if index is not None and piece.act == "statement" and not piece.side and target != piece.body:
            return
        by_name = named_indices(target, options, book)
        if piece.act != "reject":
            by_name |= named_indices(piece.body, options, book)
        if piece.act == "reject":
            if index is None and not by_name:
                return
            rejected.update({index} if index is not None else by_name)
            continue
        directed |= piece.act in ("choose", "change")
        if index is not None:
            allowed &= {index}
            explicit = True
            continue
        if by_name:
            allowed &= by_name
            explicit = True
            continue
        if (speaker := _SPEAKER.fullmatch(target)) and piece.act in ("choose", "change"):
            speakers.add(speaker[1])
            explicit = True
            continue
        if (include := boundary(piece)) is not None:
            allowed &= boundary_indices(piece, options, paths, recorded, include)
            explicit = True
            continue
        local = Sources({"materials": piece.body, "tables": book.tables})
        needs = [n for n in anchors(local) if n.kind in ("test", "input", "connective", "structure")]
        if not affirmative(piece, needs) or any(n.kind == "structure" for n in needs):
            return
        if not all(any(slot_match(n.slot, k) for k in paths) for n in needs):
            return
        requirements.extend((need, local) for need in needs)
    if (rejected or located) and not directed:
        return
    if not explicit and not requirements:
        return
    return allowed - rejected, explicit, speakers, requirements
