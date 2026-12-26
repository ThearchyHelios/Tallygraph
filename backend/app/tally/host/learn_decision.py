"""Resolve what a respondent did, separately from which proposal would match.

A vote needs a complete act with an object. A fragment of a report, a quoted
sentence, a hypothetical and an unparsed modifier cannot provide that act.
Negative acts can constrain another explicit choice but never select a default.
"""
from __future__ import annotations

from dataclasses import dataclass
import re

from .learn_review import INPUTS, anchors, slot_match
from .learn_sources import ROLES, Sources, clauses, prose, root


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
_OPTION = re.compile(r"(?:第\s*)?(?:方案|备选|候选|解释|口径|选项)?\s*([1-5一二三四五])"
                     r"(?:号|个|条|项|种)?(?:方案|备选|候选|解释|口径|选项)?"
                     r"(?:来)?(?:执行|计算|办理|处理)?")
_SPEAKER = re.compile(r"([\w·]{1,32}?)的?(?:意见|建议|主张|提议|说法)")
_ROLE = re.compile("|".join(f"(?P<{key}>{ROLES[key]})" for key in INPUTS), re.I)
_EXPLANATION = re.compile(r"(?:也?就是(?:说)?|也?即|具体(?:为|是)|含义是|换言之|说明)[：: ]*")
_CONTEXT = re.compile(r"(?:经(?:过)?|通过)(?:讨论|审议|评议|核实|核对|复核)(?:后)?|"
                      r"(?:按|依照)(?:该|此|这个|这一|上述|以上)(?:意见|条件|规则|口径|建议|方案|解释)(?:执行|办理|处理)?|"
                      r"(?:今后|以后|继续)(?:沿用|执行)|无需(?:更多|补充)?(?:证据|资料)")
_REASON = re.compile(r"(?:因为|由于|理由(?:是|为|如下)?[：:]?|原因(?:是|为|如下)?[：:]?|为了|这样(?:能|可))\S")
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


def speech(piece):
    """Only complete leading subjects and predicates may govern an object."""
    raw = piece[0].strip()
    text = _consume(_ACTOR, raw)
    act = "statement"
    if _CONTEXT.fullmatch(raw):
        act = "context"
    elif _REASON.match(raw):
        act = "reason"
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
            if verb := _CHOOSE.match(text):
                act = "change" if verb[0].startswith("改") else "choose" if act == "statement" else act
                text = text[verb.end():].lstrip(" 是为：:")
    return Speech(piece.start(), piece.end(), raw, act, text.strip(), side)


def parse(text):
    return [speech(piece) for piece in clauses(text) if piece[0].strip()]


def ordinal(text, count):
    match = _OPTION.fullmatch(text.strip(" 。!！."))
    if match:
        value = match[1]
        index = int(value)-1 if value.isdigit() else "一二三四五".index(value)
        if index < count:
            return index


def affirmative(piece, needs):
    """Verify the full speech frame around a parsed business predicate."""
    if piece.act not in ("statement", "choose", "change", "explanation") or not needs:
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
        body = _EXPLANATION.sub("", body, count=1) if piece.act == "explanation" else body
        body = _consume(_ACTOR, body.strip())
        body = _consume(_CHOOSE, body)
        body = _ROLE.sub(" ", body)
        body = re.sub(r"(?:的(?:记录|对象))?(?:执行|计算|办理|处理|才计入|才纳入)?$", "", body.strip())
        return not _consume(_GOVERNOR, body)
    return piece.act in ("choose", "change") or bool(re.match(
        r"单位|业务日|唯一键|主键|分子|分母|总体", piece.body))


def withdrawal(piece):
    if piece.act != "withdraw":
        return False
    if not piece.payload:
        return True
    return bool(_PREVIOUS.fullmatch(piece.payload) or _OPTION.fullmatch(piece.payload)
                or re.fullmatch(r"[\w·]{1,32}?(?:的)?" + _PREVIOUS.pattern, piece.payload))


def boundary(piece):
    match = _BOUNDARY.fullmatch(piece.payload)
    if match:
        verb = match["after"] or match["before"]
        return verb != "排除" and not verb.startswith("不")


def boundary_indices(piece, options, paths, recorded, required):
    """Compare exact pre-interview endpoints, independently of model labels."""
    from .learn_claim_guard import exact_atom
    from .learn_review import terms

    by_end = {}
    for _, need in recorded:
        if (need.kind != "test" or need.op not in ("ge", "le", "gt", "lt") or not need.field
                or not any(slot_match(need.slot, p) for p in paths)):
            continue
        family = "lower" if need.op in ("ge", "gt") else "upper"
        if re.search(r"下[界限]|起点", piece.payload) and family != "lower":
            continue
        if re.search(r"上[界限]", piece.payload) and family != "upper":
            continue
        for path in paths:
            if not slot_match(need.slot, path):
                continue
            for i, rule in enumerate(options):
                expr = dict(terms(rule)).get(root(path))
                if expr and all(any(exact_atom(test, need) for test in branch) for branch in expr):
                    key = path, family, need.value
                    by_end.setdefault(key, {}).setdefault(need.op in ("ge", "le"), set()).add(i)
    contrasts = [pair for pair in by_end.values() if len(pair) == 2 and not pair[True] & pair[False]]
    if len(contrasts) == 1:
        return contrasts[0][required]
    return set()


def references(text, options, paths, book, recorded):
    """Return independently constrained indices and predicates, or no mandate."""
    if re.search(r"[?？]", prose(text)):
        return
    all_ids = set(range(len(options)))
    allowed = all_ids.copy()
    explicit = directed = False
    rejected = set()
    requirements = []
    speakers = set()
    pieces = parse(text)
    exact = {i for i, option in enumerate(options) if option["meaning"] == text.strip(" 。")}
    if exact and len(pieces) > 1:
        # A complete displayed name can include a qualifier, e.g. an
        # endpoint. It is checked by Knowledge.named_boundary during review.
        if any(p.act in ("reject", "withdraw") for p in pieces):
            return
        allowed &= exact
        explicit = True
        pieces = []
    for piece in pieces:
        if piece.side and not any(root(k) == piece.side for k in paths):
            return
        if piece.act == "context":
            continue
        if piece.act == "reason" and directed and not book.fields(piece.body):
            continue
        if piece.act == "withdraw":
            return
        target = piece.payload
        index = ordinal(target, len(options))
        by_name = {i for i, opt in enumerate(options) if opt["meaning"] in (piece.body, target)}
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
        if not any(slot_match(n.slot, k) for n in needs for k in paths):
            return
        requirements.extend((need, local) for need in needs)
    if rejected and not directed:
        return
    if not explicit and not requirements:
        return
    return allowed - rejected, explicit, speakers, requirements
