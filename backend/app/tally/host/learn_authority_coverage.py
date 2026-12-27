"""Check separately stated obligations against the existing, unfiltered TSE witness.

A balanced pair gives the domain in which to look. It must never supply any
literal, quantity, identity component or day of the obligation itself.
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import timedelta
from unicodedata import numeric

from ..contracts import Period, Refusal, digest
from .learn_sources import QUOTED, Sources, prose


_ROSTER = re.compile(r"应报|应到|应交|应有|必报|\bexpected\b", re.I)
_DAILY = re.compile(r"逐日|每天|每日|各日|每个?(?:业务|自然)日|\b(?:daily|each day)\b", re.I)
_DATE = re.compile(r"(?<!\d)\d{4}-\d\d-\d\d(?!\d)")
_AMOUNT = re.compile(r"(?:总计|合计|共|数量(?:为)?|数为|为)?\s*([0-9]+|[一二两三四五六七八九十])\s*"
                     r"(?:个|人|项|条|名|家|件|份|组|笔|行|户|位|次|台|所|种|张|套|枚|箱|批|只|班|辆|座|册|场|段|台次|人次"
                     r"|\b(?:members?|entries|records?|rows?)\b)", re.I)
_SUBJECT = re.compile(r"(?:的)?(?:名单|清单|名册|成员|对象|明细|业务键|身份|标识|记录|范围|集合|键值|键|项|人数|条数|总数"
                      r"|\b(?:roster|list|keys?|members?)\b)\s*", re.I)
_ASSIGN = re.compile(r"(?P<subset>(?:应当|必须|应|须|至少|还)?(?:包含|包括|含有|有)|\bincludes?\b)|"
                     r"(?:仅|只|恰好|分别)?(?:为|是|有|如下|限于|包括|包含)|[：:=]|\b(?:is|are)\b", re.I)
_TOKEN = re.compile(rf"{QUOTED.pattern}|[\w]+(?:[-./][\w]+)*")
_LIST = re.compile(r"、|，|,|以及|与|及|和|\band\b", re.I)


def _members(text, width):
    """Read a complete list of ordered keys. No projection onto one convenient component."""
    # Parentheses delimit tuples. Outside tuples the list delimiter
    # separates members and spaces separate components.
    tokens = re.findall(r"[(（]([^()（）]+)[)）]", text)
    if tokens:
        if _LIST.sub("", re.sub(r"[(（][^()（）]+[)）]", "", text)).strip():
            return
        chunks = [_LIST.sub(" ", item.strip()) for item in tokens]
    else:
        start, chunks = 0, []
        for sep in _LIST.finditer(prose(text)):
            chunks.append(text[start:sep.start()])
            start = sep.end()
        chunks.append(text[start:])
    rows = []
    for item in chunks:
        pieces = list(_TOKEN.finditer(item))
        if len(pieces) != width or _TOKEN.sub("", item).strip():
            return
        row = [m[0][1:-1] if QUOTED.fullmatch(m[0]) else m[0] for m in pieces]
        if not all(row) or row in rows:
            return
        rows.append(row)
    return rows


def _payload(text, width, book):
    subject = _SUBJECT.match(text)
    rest = text[subject.end():] if subject else text
    if count := _AMOUNT.match(rest):
        number = count[1]
        value = int(number) if number.isdecimal() else int(numeric(number.replace("两", "二")))
        rest = rest[count.end():].strip()
        if not re.search(r"[：:=、]|(?:为|包含|包括)", rest):
            return dict(kind="count", count=value)
        rest = re.sub(r"^[^\s：:=、]{0,12}?(?=[：:=]|(?:为|包含|包括))", "", rest)
    operator = _ASSIGN.match(rest)
    if not operator and not (re.match(r"[\x22“‘「'(（A-Za-z0-9]", rest) and _LIST.search(rest)):
        return
    values = rest[operator.end():] if operator else rest
    values = values.lstrip(" ：:=")
    if subject and (re.match(r"(?:列|字段|栏位|属性|独立|事前|预先)", values)
                    or set(book.fields(prose(values))) and re.fullmatch(r"业务键|身份|标识|键", subject[0].strip())):
        return
    if subject and values.strip() in {name for key, asset in book.tables.items()
                                      for name in (key, asset.get("table"), asset.get("name"))}:
        return
    rows = _members(values, width)
    if not rows:
        return dict(kind="unresolved")
    kind = "contains" if operator and operator["subset"] else "exact"
    return dict(kind=kind, members=rows)


def _size(book):
    """An ordinal needs a separate premise about this exact observed window."""
    from .active_learning import _COUNT_DAYS

    sizes = []
    for part in book.parts:
        force = book.authority(part.start, part.end)
        if (force["kind"] not in ("observation", "rule") or force["currency"] != "current"
                or not re.search(r"观察|观测|期间|窗口|核对|统计|覆盖|采集", part.body)):
            continue
        for m in _COUNT_DAYS.finditer(part.body):
            sizes.append(dict(ref=book.reference(part), days=int(m[1]) if m[1].isdigit()
                              else int(numeric(m[1].replace("两", "二")))))
    return sizes[0] if len(sizes) == 1 else None


def _changes(book, part, width, header):
    # Use the same signed-amendment parser as the interactive check. A
    # proposal that simply omitted its pending question still owes the check.
    from .active_learning import _DAY_INDEX, _MOVES, stated_change

    text = part.body.rstrip("。；;.\n")
    moves = list(_MOVES.finditer(prose(text)))
    if not moves or not stated_change((header.body if header else "") + text):
        return
    days = set(_DATE.findall(text))
    relative = list(_DAY_INDEX.finditer(text))
    for i, move in enumerate(moves):
        end = moves[i+1].start() if i+1 < len(moves) else len(text)
        target = text[move.end():end].split("，")[0].strip()
        local = _DATE.findall(target)
        day = local[0] if len(local) == 1 else next(iter(days)) if len(days) == 1 else None
        target = _DAY_INDEX.sub("", _DATE.sub("", target))
        target = re.sub(r"^\s*(?:同日|当日)?\s*(?:[\u4e00-\u9fff]*记录)?\s*", "", target)
        target = re.sub(r"(?:并且|并|且|和|及)?(?:已|实际|确定)?\s*$", "", target)
        rows = _members(target, width)
        item = dict(ref=book.reference(part), kind="contains" if move["add"] else "excludes",
                    members=rows, days=[day] if day else [])
        if header:
            item["header"] = book.reference(header)
        if len(relative) == 1 and not days:
            item["ordinal"] = relative[0][0]
        if not rows or not (day or item.get("ordinal")):
            item["kind"] = "unresolved"
        yield item


def coverage_basis(state):
    """Return only external premises, for the same trial and its cache key."""
    prop = state.get("proposal") or {}
    text = state.get("materials", "")
    if not prop.get("roster") or not (_ROSTER.search(text) or "清单" in text):
        return []
    book = Sources(state)
    obligations = requirements(book, prop)
    if not obligations:
        return []
    # Rebind only the two physical identities and their authorization context.
    # Trial._key additionally binds the complete typed projection and period.
    relation = {k: prop[k] for k in ("fact", "roster")}
    pins = {link["table"]: state["tables"][link["table"]] for link in relation.values()}
    binding = digest([state.get("zone"), relation, pins])
    size = _size(book) if any(o.get("ordinal") for o in obligations) else None
    for test in obligations:
        test["binding"] = binding
        if test.get("ordinal"):
            test["window"] = size
    return obligations


def requirements(book, prop):
    """Read the same independent premises during proposal review and trial."""
    width = len(prop["fact"]["keys"])
    obligations = []
    prior = None
    for part in book.parts:
        body = part.body.rstrip("。；;.\n")
        visible = prose(body)
        if not part.background and not part.choice:
            header = prior if prior and not prior.background and re.search(r"清单|名册|应报", prior.body) else None
            if header or re.search(r"清单|名册|应报", visible):
                obligations.extend(_changes(book, part, width, header))
        prior = part
        for section in book.statements(part):
            if not book.authority(section.start, section.end)["active"]:
                continue
            anchor = _ROSTER.search(prose(section.body))
            if not anchor:
                continue
            payload = section.body[anchor.end():].strip()
            # One row per named key declares the grain, not the daily
            # cardinality of all members. TSE enforces that uniqueness.
            head = section.body[:anchor.start()]
            if (set(prop["fact"]["keys"]) & set(book.fields(head)) and re.search(r"每|各|逐", head)
                    and re.fullmatch(r"[一1]\s*(?:条|行|份)(?:记录|明细)?", payload)):
                continue
            test = _payload(payload, width, book)
            if not test:
                continue
            days = _DATE.findall(section.body)
            daily = bool(_DAILY.search(section.body))
            if (len(days) == 2 and daily and days[0] <= days[1] and re.search(
                    rf"{_DATE.pattern}\s*(?:至|到|~|—|through)\s*{_DATE.pattern}", section.body, re.I)):
                test["range"] = True
            elif len(days) > 1:
                test = dict(kind="unresolved")
            obligations.append(dict(ref=book.reference(section), days=days, daily=daily, **test))
    return obligations


def _difference(item, groups, days):
    kind = item["kind"]
    if kind == "unresolved":
        return "unresolved"
    targets = item["days"]
    if item.get("ordinal"):
        from .active_learning import _DAY_INDEX
        if not item["window"] or item["window"]["days"] != len(days):
            return "window"
        match = _DAY_INDEX.fullmatch(item["ordinal"])
        pos = match[1] if match else None
        if pos:
            index = int(pos) if pos.isdecimal() else int(numeric(pos.replace("两", "二")))
        else:
            index = 1 if item["ordinal"] == "首日" else len(days)
        if not 1 <= index <= len(days):
            return "window"
        targets = [days[index-1]]
    if targets and not set(targets) <= groups.keys():
        return "window"
    if item.get("range"):
        targets = [d for d in days if targets[0] <= d <= targets[1]]
    if not targets and not item.get("daily") and len(days) > 1:
        if kind == "count":
            return "count" if sum(map(len, groups.values())) != item["count"] else None
        return "window"
    expected = {tuple(row) for row in item.get("members", ())}
    for day in targets or days:
        found = groups[day]
        if kind == "count" and len(found) != item["count"]:
            return "count"
        if kind in ("contains", "exact") and not expected <= found:
            return "missing"
        if kind == "exact" and found - expected:
            return "extra"
        if kind == "excludes" and found & expected:
            return "extra"


def check_coverage(basis, period, result, witness):
    """Extend a successful pre-filter proof. Preserve an earlier failure verbatim."""
    if not basis or "issue" in result:
        return result, witness
    proof = result.get("proof", {})
    window = Period.model_validate(period)
    days = [(window.start + timedelta(days=i)).isoformat() for i in range(window.days)]
    groups = defaultdict(set)
    for key in witness or ():
        groups[key[0]].add(tuple(key[1:]))
    evidence = dict(basis=digest(basis), period=period, refs=[item["ref"] for item in basis])
    verified = (proof.get("complete") is True and witness and proof.get("keys") == digest(sorted(witness))
                and set(groups) == set(days) and len(witness) == proof.get("expected") == proof.get("observed"))
    errors = []
    if not verified or ("external" in proof and proof["external"] != dict(evidence, complete=True)):
        errors.append(dict(reason="witness"))
    else:
        for item in basis:
            if reason := _difference(item, groups, days):
                errors.append(dict(ref=item["ref"], reason=reason))
    external = dict(evidence, complete=not errors)
    if errors:
        failure = dict(proof, complete=False, external=dict(external, errors=errors))
        return {"issue": Refusal("population_gap", "原件应报义务与当前业务日及完整键域未能逐项核清。",
                                 proof=failure).wire()}, None
    return {**result, "proof": dict(proof, external=external)}, witness
