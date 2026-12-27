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
from .learn_sources import QUOTED, Sources, clauses, prose, ref


_ROSTER = re.compile(r"应报|应到|应交|应有|必报|\bexpected\b", re.I)
_LISTING = re.compile(r"清单|名册|" + _ROSTER.pattern, re.I)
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


def _split(text):
    start = 0
    for sep in _LIST.finditer(prose(text)):
        yield text[start:sep.start()]
        start = sep.end()
    yield text[start:]


def _members(text, width):
    """Read a complete list of ordered keys. No projection onto one convenient component."""
    # Parentheses delimit tuples. Outside tuples the list delimiter
    # separates members and spaces separate components.
    tokens = list(re.finditer(r"[(（]([^()（）]+)[)）]", prose(text)))
    if tokens:
        chunks, start = [], 0
        for token in tokens:
            if _LIST.sub("", text[start:token.start()]).strip():
                return
            components = list(_split(text[slice(*token.span(1))]))
            if not all(component.strip() for component in components):
                return
            chunks.append(" ".join(components))
            start = token.end()
        if text[start:].strip():
            return
    else:
        chunks = _split(text)
    rows, seen = [], set()
    for item in chunks:
        pieces = list(_TOKEN.finditer(item))
        if len(pieces) != width or _TOKEN.sub("", item).strip():
            return
        row = [m[0][1:-1] if QUOTED.fullmatch(m[0]) else m[0] for m in pieces]
        if not all(row) or tuple(row) in seen:
            return
        seen.add(tuple(row))
        rows.append(row)
    return rows


def _payload(text, width, book):
    subject = _SUBJECT.match(text)
    rest = text[subject.end():] if subject else text
    quantity = None
    if count := _AMOUNT.match(rest):
        number = count[1]
        quantity = int(number) if number.isdecimal() else int(numeric(number.replace("两", "二")))
        rest = rest[count.end():].strip()
        if unit := _SUBJECT.match(rest):
            rest = rest[unit.end():].strip()
        if not rest:
            return dict(kind="count", count=quantity)
        if separator := _LIST.match(rest):
            rest = rest[separator.end():].strip()
    operator = _ASSIGN.match(rest)
    if not operator and quantity is None and not (re.match(r"[\x22“‘「'(（A-Za-z0-9]", rest) and _LIST.search(rest)):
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
    test = dict(kind=kind, members=rows)
    if quantity is not None:
        if quantity < len(rows) or kind == "exact" and quantity != len(rows):
            return dict(kind="unresolved")
        test["count"] = quantity
    return test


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


def _continuation(sections, index):
    """Locate the full payload before parsing any of its members."""
    from .active_learning import _MOVES
    from .learn_evidence import _IDENTIFIER

    end = sections[index].end
    for following in sections[index + 1:]:
        text = following.body.strip()
        if not (_IDENTIFIER.match(text) or QUOTED.match(text) or text.startswith(("(", "（"))):
            break
        if following.fields or following.roles or _MOVES.search(prose(text)):
            break
        end = following.end
    return end


def _changes(book, sections, width, header):
    """Interpret actions inside one continuous, current scope only."""
    from .active_learning import (
        _CONTINGENT, _DAY_INDEX, _MOVES, _NEGATED_ACTION, _SIGNATURE, stated_change,
    )

    start, end = sections[0].start, sections[-1].end
    text = prose(book.text[start:end])
    if not _MOVES.search(text):
        return
    notice = (prose(book.read(header)) if header else "") + text
    signed = stated_change(notice)
    if not signed and (_CONTINGENT.search(notice) or any(
            _NEGATED_ACTION.search(notice[:m.start()]) for m in _SIGNATURE.finditer(notice))):
        return
    days = set(_DATE.findall(text))
    relative = list(_DAY_INDEX.finditer(text))
    for pos, section in enumerate(sections):
        visible = prose(section.body)
        moves = list(_MOVES.finditer(visible))
        if not moves:
            continue
        dates = set(_DATE.findall(visible))
        local = dates or days
        day = next(iter(local)) if len(local) == 1 else None
        ordinals = list(_DAY_INDEX.finditer(visible)) or relative
        until = _continuation(sections, pos)
        body = book.text[section.start:until]
        for i, move in enumerate(moves):
            if _NEGATED_ACTION.search(visible[:move.start()]):
                continue
            stop = moves[i+1].start() if i+1 < len(moves) else len(body)
            target = body[move.end():stop].strip()
            # Mask only dates and ordinals outside quoted code values.
            for pattern in (_DATE, _DAY_INDEX):
                for match in pattern.finditer(prose(target)):
                    target = target[:match.start()] + " " * len(match[0]) + target[match.end():]
            target = re.sub(r"^\s*(?:同日|当日)?\s*(?:[\u4e00-\u9fff]*记录)?\s*", "", target)
            target = re.sub(r"(?:并且|并|且|和|及)?(?:已|实际|确定)?\s*$", "", target)
            rows = _members(target, width)
            if not signed and not (days or relative):
                continue
            item = dict(ref=ref(book.text, section.start, until), kind="contains" if move["add"] else "excludes",
                        members=rows, days=[day] if day else [])
            if header or len(sections) > 1:
                item["header"] = ref(book.text, header[0] if header else start, end)
            if len(ordinals) == 1 and not local:
                item["ordinal"] = ordinals[0][0]
            if not signed or not rows or not (day or item.get("ordinal")):
                item["kind"] = "unresolved"
            yield item


def coverage_basis(state):
    """Return only external premises, for the same trial and its cache key."""
    prop = state.get("proposal") or {}
    text = state.get("materials", "")
    if not prop.get("roster") or not _LISTING.search(text):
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


def _passages(book):
    """A retrieval cut inside a token, tuple or list cannot terminate a requirement.

    Reassemble only uninterrupted passages on the original character axis.
    Clause segmentation is the source reader's own; each range must still
    pass the original authority check in _current_sections.
    """
    start = None
    for index, part in enumerate(book.parts):
        start = part.start if start is None else start
        if index + 1 < len(book.parts):
            gap = book.text[part.end:book.parts[index+1].start]
            last = part.body[-1]
            if (not gap.strip(" \t") and last.strip("。；;.\n ")
                    and (any(book._overlapping(part.end-1, part.end)) or _LIST.fullmatch(last))):
                continue
        if start == part.start:
            yield part, book.statements(part)
        else:
            passage = book._part(start, part.end, False)
            pieces = [book._part(start + m.start(), start + m.end(), False)
                      for m in clauses(passage.body) if m[0].strip()]
            yield passage, pieces
        start = None


def _current_sections(book, statements, selected):
    """Split on a change of authority or a different named subject."""
    from .active_learning import _MOVES, stated_change
    from .learn_evidence import named
    from .learn_knowledge import NONBINDING
    from .learn_review import _ATTRIBUTION, _OPINION

    current = []
    for section in statements:
        text = prose(section.body).strip()
        heading = _LISTING.search(text) or _MOVES.search(text)
        owners = named(text[:heading.start()], book.tables) if heading else set()
        if (not book.authority(section.start, section.end)["active"]
                or NONBINDING.search(text) and not (_MOVES.search(text) and stated_change(text))
                or _ATTRIBUTION.match(text) or _OPINION.search(text)
                or owners and not selected.intersection(owners)
                or book.text[section.end:section.end+1] in ("?", "？")):
            if current:
                yield current
            current = []
        else:
            current.append(section)
    if current:
        yield current


def _lists(book, prop, sections, width):
    from .active_learning import _MOVES

    for i, section in enumerate(sections):
        visible = prose(section.body)
        anchor = _ROSTER.search(visible)
        if not anchor or _MOVES.search(visible):
            continue
        payload = section.body[anchor.end():].strip()
        # One row per named key declares the grain, not the daily
        # cardinality of all members. TSE enforces that uniqueness.
        head = section.body[:anchor.start()]
        if (set(prop["fact"]["keys"]) & set(book.fields(head)) and re.search(r"每|各|逐", head)
                and re.fullmatch(r"[一1]\s*(?:条|行|份)(?:记录|明细)?", payload)):
            continue
        tail = i
        if (i+1 < len(sections) and _AMOUNT.search(payload)
                and _ASSIGN.match(sections[i+1].body.strip())):
            tail += 1
        end = _continuation(sections, tail)
        payload = book.text[section.start+anchor.end():end].strip()
        test = _payload(payload, width, book)
        if not test:
            continue
        days = _DATE.findall(visible)
        daily = bool(_DAILY.search(visible))
        if (len(days) == 2 and daily and days[0] <= days[1] and re.search(
                rf"{_DATE.pattern}\s*(?:至|到|~|—|through)\s*{_DATE.pattern}", visible, re.I)):
            test["range"] = True
        elif len(days) > 1:
            test = dict(kind="unresolved")
        yield dict(ref=ref(book.text, section.start, end), days=days, daily=daily, **test)


def requirements(book, prop):
    """Read the same independent premises during proposal review and trial."""
    from .active_learning import _SIGNATURE

    width = len(prop["fact"]["keys"])
    selected = {prop[side]["table"] for side in ("fact", "roster")}
    obligations = []
    prior = None
    for part, statements in _passages(book):
        header, prior = prior, None
        for sections in _current_sections(book, statements, selected):
            start, end = sections[0].start, sections[-1].end
            text = prose(book.text[start:end])
            own = _LISTING.search(text)
            if start != part.start or own and _SIGNATURE.search(text):
                header = None
            if header or own:
                obligations.extend(_changes(book, sections, width, header))
            obligations.extend(_lists(book, prop, sections, width))
            if own and not book.text[end:part.end].strip("。；;.\n "):
                prior = ref(book.text, start, end)
    for item in obligations:
        item["width"] = width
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
        if "count" in item and len(found) != item["count"]:
            return "count"
        if kind in ("contains", "exact") and not expected <= found:
            return "missing"
        if kind == "exact" and found - expected:
            return "extra"
        if kind == "excludes" and found & expected:
            return "extra"


def _witness_matches(proof, witness, width):
    """Bind the complete pre-filter identity and membership receipts from TSE."""
    return (proof.get("complete") is True and isinstance(witness, dict) and bool(witness)
            and all(type(proof.get(k)) is int and proof[k] == len(witness) for k in ("expected", "observed"))
            and not any(proof.get("differences", {}).values())
            and all(isinstance(k, tuple) and len(k) == width + 1
                    and all(isinstance(v, str) and v.strip() for v in k) for k in witness)
            and proof.get("keys") == digest(sorted(witness))
            and proof.get("membership") == digest(sorted(witness.items())))


def check_coverage(basis, period, result, witness):
    """Extend a successful pre-filter proof. Preserve an earlier failure verbatim."""
    if not basis or "issue" in result:
        return result, witness
    proof = result.get("proof", {})
    window = Period.model_validate(period)
    days = [(window.start + timedelta(days=i)).isoformat() for i in range(window.days)]
    groups = defaultdict(set)
    verified = _witness_matches(proof, witness, basis[0].get("width", 0))
    if verified:
        for key in witness:
            groups[key[0]].add(key[1:])
    evidence = dict(basis=digest(basis), period=period, refs=[item["ref"] for item in basis])
    errors = []
    if (not verified or set(groups) != set(days)
            or "external" in proof and proof["external"] != dict(evidence, complete=True)):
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
