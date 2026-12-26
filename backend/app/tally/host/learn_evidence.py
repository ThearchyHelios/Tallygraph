"""Host-side joins between candidate obligations and narrowly scoped evidence.

Identifiers refer only to this authorised catalog. A physical match *eliminates*
incompatible bindings; it cannot attest a business role or name a policy.
"""
from __future__ import annotations

import re
from copy import deepcopy

from ..contracts import digest
from ..tsm.knowledge import Proposal
from .learn_authority_coverage import check_coverage as check_coverage, coverage_basis as coverage_basis
from .learn_sources import OPTIONAL, _PAST, mentions, prose, roles


def relation_key(table):
    return table.get("source_id"), table["table"]


def named(text, tables):
    return {tag for tag, meta in tables.items()
            if any(mentions(text, name) for name in (tag, meta.get("table"), meta.get("name")) if name)}


def identity(proposal):
    return {k: deepcopy(proposal.get(k)) for k in ("fact", "roster")}


_FACT_ROLE = re.compile(r"实际|事实|实收|实报|实到|实测|返回|已收|明细|\b(?:actual|observed|facts?|returns?)\b", re.I)
_CONTROL_ROLE = re.compile(r"独立|事前|预先|预定|应报|应有|应到|\b(?:independent|expected)\b", re.I)
_REGISTER = re.compile(r"登记|名单|清单|名册|注册|应报|计划|台账|底册|清册|日程|\b(?:roster|register|schedule)\b", re.I)
_INDEPENDENT = re.compile(r"独立|事前|预先|预定|预登记|\bindependent\b", re.I)
_DISCLAIMER = re.compile(r"未提供|无独立|暂无|缺少|不再|并非|不是|不独立|非独立|不可|无法|不得|待确认")
_DERIVATION = re.compile(r"镜像|副本|复印|复制|拷贝|派生|导出|翻制|汇总生成|\b(?:copy|mirror|derived|duplicate)\b", re.I)
# Match a positive designation at the relation boundary. Incidental mentions,
# predicate values and a field *about* a roster are not designations.
_LINK = re.compile(r"^\s*(?:表格?|文件|数据集)?\s*(?:另|也)?(?:为|是|系|作(?:为)?|负责|记录|提供|用作|"
                   r"用于|存放|记载|保存|承载|存储|来自|"
                   r"\b(?:is|as|contains|records|provides)\b)?\s*"
                   r"(?:(?:当前|现行|本次|本批|当期|正式|业务|另?一份|一张|当日|每日|逐日|一张表|"
                   r"\b(?:an?|the|current)\b)\s*)*", re.I)
_END = re.compile(r"(?:选用|使用|采用|取自|见|记在|记录在|来自|存放(?:在|于)|对应|依据|以|为|是|由|"
                  r"\b(?:in|from|is|use)\b|[：:=])?\s*(?:表|文件)?\s*$", re.I)


def _current(book, usable):
    for part in book.parts:
        if part.background:
            continue
        for section in book.statements(part):
            if (not section.background and not section.choice and usable(section)
                    and book.authority(section.start, section.end)["active"]):
                yield part, section


def _designation(text, tag, meta):
    """Classify the assertion about this named relation, independent of the projection."""
    name = next(label for label in (tag, meta.get("table"), meta.get("name")) if label and mentions(text, label))
    left, _, right = text.partition(name)
    # A preceding property name can be the subject ("roster comes from …").
    # Otherwise require an immediate role on the predicate side ("… supplies …").
    noun = _LINK.sub("", right).strip()
    subject = _END.sub("", left).strip()
    if _DERIVATION.search(text):
        return "derived"
    for phrase in (noun, subject):
        role = _LINK.sub("", phrase)
        if _CONTROL_ROLE.match(role) and _REGISTER.search(role):
            return "roster" if _INDEPENDENT.search(role) else "register"
        if _REGISTER.match(role) and _INDEPENDENT.search(role):
            return "roster"
        if _FACT_ROLE.match(role) and not _REGISTER.search(role):
            return "fact"
        if re.match(r"日程|计划表|\bschedule\b", role, re.I):
            return "schedule"
    if re.match(r"\s*(?:也|另)?(?:记录|记载|采集|收集|存储)\s*\w", right):
        return "record"
    if (re.match(r"\s*(?:表格?|文件)?\s*(?:为|是|系|作为|用作|提供)\s*", right)
            and re.fullmatch(r"[\w ]{1,40}(?:表|记录|簿|清单|名册|册|台账|档案|文件|明细)", noun)):
        # A named artifact has a purpose but does not yet establish direction.
        return "register" if _CONTROL_ROLE.search(noun) and _REGISTER.search(noun) else "designated"
    return None


def _declarations(book, sections):
    """Bind one current table declaration to its original subject and location."""
    from .learn_review import SUM

    artifacts, independent, duties, measurements = [], [], {}, []
    for sentence, part in sections:
        text = prose(part.body)
        if _DISCLAIMER.search(text):
            continue
        names = named(text, book.tables)
        if not names:
            if _INDEPENDENT.search(text) and _REGISTER.search(text):
                independent.append(part)
            if _CONTROL_ROLE.search(text) and _REGISTER.search(text):
                duties.setdefault(sentence, []).append(part)
        if len(part.fields) == 1 and re.search(rf"{SUM}|总和", text, re.I):
            owners = {k for k, t in book.tables.items() if part.fields[0] in t["columns"]}
            if len(owners) == 1 and (not names or names == owners):
                measurements.append((next(iter(owners)), part))
        if len(names) > 1 and _DERIVATION.search(text):
            for name in names:
                yield name, "derived", book.reference(part)
        if len(names) != 1:
            continue
        name, = names
        role = _designation(text, name, book.tables[name])
        if role:
            if role in ("register", "designated", "roster"):
                artifacts.append((name, role, sentence, part))
            yield name, role, book.reference(part)
    # Join two independently located premises. A measurement does not
    # confer a role on an unnamed table, nor can a generic registry mention
    # choose between multiple declarations. Never use observed values here.
    registers = {k for k, role, _, _ in artifacts if role in ("register", "roster")}
    for name, role, sentence, part in artifacts:
        if role == "register" and registers == {name} and independent:
            yield name, "roster", book.reference(part)
            for support in independent:
                yield name, "independence", book.reference(support)
        if role != "designated":
            continue
        if (_INDEPENDENT.search(prose(part.body)) and sentence in duties
                and named(prose(sentence.body), book.tables) == {name}):
            yield name, "roster", book.reference(part)
            for support in duties[sentence]:
                yield name, "obligation", book.reference(support)
        else:
            for owner, measure in measurements:
                if owner == name:
                    yield name, "fact", book.reference(part)
                    yield name, "measure", book.reference(measure)


def _roles(declarations):
    actual, controls, references, cited = set(), set(), [], {}
    for table, role, pointer in declarations:
        if role == "derived":
            continue
        if pointer not in cited.setdefault(table, []):
            cited[table].append(pointer)
        if role == "roster":
            controls.add(table)
        elif role == "fact":
            actual.add(table)
        else:
            continue
        if pointer not in references:
            references.append(pointer)
    return actual, controls, references, cited


def source_roles(book, usable):
    """Locate named role and independence assertions before any physical comparison."""
    return _roles(_declarations(book, _current(book, usable)))


def control_hypotheses(book, fact, usable):
    """Hypotheses only, bounded by the existing same-snapshot correspondence tool."""
    sections = list(_current(book, usable))
    declarations = list(_declarations(book, sections))
    actual, controls, _, cited = _roles(declarations)
    source = book.tables[fact["table"]]
    if actual and actual != {fact["table"]}:
        return
    columns = [fact["day"], *fact["keys"]]
    derived = {name for name, kind, _ in declarations if kind == "derived"}
    for name, table in book.tables.items():
        if (name == fact["table"] or not table.get("snapshot_id") or controls and name not in controls
                or name in derived or len(cited) >= 2 and name not in cited
                or any(table.get(k) != source.get(k) for k in ("source_id", "snapshot_id"))
                or not all(table["columns"].get(col) == source["columns"][col] for col in columns)):
            continue
        for _, part in sections:
            text = prose(part.body)
            if (not _DISCLAIMER.search(text) and _INDEPENDENT.search(text) and _REGISTER.search(text)
                    and (name in controls and name in named(text, book.tables) or _FACT_ROLE.search(text))):
                yield name, part
                break


def _supplement(book, usable, proposal, fixed, exclusions):
    """Permit a proposed extension only for a refuted, physically identical prefix.

    The source of the new key must separately allow it. It has no observation
    of its own until the ordinary two-sided trial runs on this exact new pair.
    """
    pair = identity(proposal)
    extra = set(pair["fact"]["keys"]) - fixed
    if not extra or pair["roster"]["keys"] != pair["fact"]["keys"]:
        return
    evidence = [p for p in book.parts if usable(p) and OPTIONAL.match(p.body) and "identity" in p.roles
                and not p.limit and set(p.fields) == extra and not _DISCLAIMER.search(p.body)]
    if len(evidence) != 1:
        return
    for item in reversed(exclusions):
        before = item.get("pair")
        if item.get("kind") != "counterexample" or not item.get("current") or not before:
            continue
        if all(before[k] and set(before[k]["keys"]) == fixed
               and before[k] == {**pair[k], "keys": pair[k]["keys"][:len(fixed)]}
               for k in pair):
            return {"failed": item["effect"], "vector": item["ref"], "option": book.reference(evidence[0]),
                    "period": item.get("period")}


_MAP = re.compile(r"(?:分别|依次|逐项|一一)?(?:对应(?:于|到)?|映射(?:到|至|为)?|等同于)|"
                  r"↔|→|->|\b(?:maps? to|corresponds? to)\b", re.I)


def _mapping(book, sections, a, b, fk, rk):
    """Join explicit column pairs or two declarations of the same semantic labels.

    One-to-one labels are directional. Equal counts, a sentence mentioning
    two key columns, or physical column order cannot supply the missing link.
    """
    links, labeled, definitions, spans = [], [], [], set()
    for part, section in sections:
        text = prose(section.body)
        if _DISCLAIMER.search(text):
            continue
        tables = named(text, book.tables) or named(prose(part.body), book.tables)
        if tables - {a, b}:
            continue
        fields = list(section.fields)
        if (not tables or tables == {a}) and set(fields) == set(fk) and "identity" in section.roles:
            definitions.append((text, section))
        join = _MAP.search(text)
        if not join or not fields:
            continue
        left, right = text[:join.start()], text[join.end():]
        x, y = book.fields(left), book.fields(right)
        if not x:
            continue
        if (not y and not right.strip() and set(x) == set(fk) == set(rk)
                and re.search(r"两(?:张)?表|双方|两侧|二者|两份|\bboth\b", left, re.I)
                and re.search(r"按|依据|基于|以|\bby\b", left, re.I)
                and not re.search(r"[不未无]\s*$", left)):
            dates = {field for field in x if re.search(
                rf"(?:业务日|日期|归期)\s*{re.escape(field)}|{re.escape(field)}\s*(?:业务日|日期|日)", left)}
            if dates == {fk[0]} and fk == rk:
                links.extend((field, field, section) for field in x)
            continue
        if not y and tables == {b} and set(x) == set(rk):
            labels = [label.strip() for label in re.split(r"、|及|和|\band\b", right)]
            if len(labels) == len(set(labels)) == len(x) and all(labels):
                labeled.append((dict(zip(labels, x)), section))
                spans.add((section.start, section.end))
            continue
        if not y or not (set(x) | set(y)) & (set(fk) | set(rk)):
            continue
        # Require the correspondence operator to belong to the fields.
        # An intervening assertion (or a negation) is not a positive link.
        if not re.fullmatch(r"\s*(?:列|字段)?\s*", left.rpartition(x[-1])[2]):
            continue
        if len(x) != len(y) or len(x) > 1 and not re.search(r"分别|依次|逐项|一一|\brespectively\b", text, re.I):
            return None
        if named(left, book.tables) == {b} or (not set(x) <= set(fk) and set(y) <= set(fk)):
            x, y = y, x
        if not (set(x) & set(fk) or set(y) & set(rk)):
            continue
        links.extend((col, other, section) for col, other in zip(x, y))
        spans.add((section.start, section.end))
    for assignment, statement in labeled:
        for sentence, definition in definitions:
            positions = [(m[0], sentence[:m.start()].rstrip()) for m in book.names.finditer(sentence)]
            pairs = [(name, target) for name, prefix in positions for label, target in assignment.items()
                     if prefix.endswith(label)]
            if len(pairs) == len(fk) and {name for name, _ in pairs} == set(fk):
                for name, target in pairs:
                    links.extend(((name, target, definition), (name, target, statement)))
    if labeled and not links:
        return None
    expected = set(zip(fk, rk))
    supplied = {(x, y) for x, y, _ in links}
    if supplied - expected or any(x != y and (x, y) not in supplied for x, y in expected):
        return None
    return [book.reference(s) for s in dict.fromkeys(section for _, _, section in links)], spans


def _direction(book, sections, declarations, a, b, cols, fk, rk, cross_source):
    actual, controls, references, cited = _roles(declarations)
    if any(role == "derived" and name in {a, b} for name, role, _ in declarations):
        return
    if actual - {a} or controls - {b}:
        return
    if cross_source and (actual != {a} or controls != {b}):
        return
    # A directed record/schedule declaration can be corroborated by an
    # independently cited measurement. A count over shared keys cannot.
    records = {name for name, role, _ in declarations if role == "record"}
    schedules = {name for name, role, _ in declarations if role == "schedule"}
    measures = cols - set(fk)
    located = {field for _, s in sections for field in s.fields if field in measures}
    owners = {k for k, t in book.tables.items() if (set(fk) | located) <= t["columns"].keys()}
    projected = bool(located) and (owners & cited.keys() if len(cited) >= 2 else owners) == {a}
    pending = ""
    if not actual and not (projected and (not records or records == {a})):
        # A fixed, named control can still be used for a trial of the
        # sole possible direction. Preserve the missing assertion as a gap.
        if controls != {b} or owners - {b} != {a} or records - {a}:
            return
        pending = "待核实事实来源，独立清单本身不能证明另一张表的用途。"
    if not controls and not (schedules == {b} and records == {a} and projected):
        # For an unnamed role, require the original measurement and a
        # separately described registry. A matching shape alone is insufficient.
        independence = [book.reference(s) for _, s in sections if _INDEPENDENT.search(s.body)
                        and _REGISTER.search(s.body) and not _DISCLAIMER.search(s.body)
                        and not named(prose(s.body), book.tables)]
        choices = {key for key, t in book.tables.items() if key != a and set(rk) <= t["columns"].keys()}
        if not projected or choices != {b} or any(role == "register" and name != b
                                                    for name, role, _ in declarations):
            return
        if not independence:
            # An explicitly typed grain may be published with role-labelled
            # tables. Require both labels and independent documentary operands.
            labels = [str(book.tables[name].get("table", "")).replace("_", " ") for name in (a, b)]
            grain = {field for _, s in sections if {"time", "identity"} & set(s.roles) for field in s.fields}
            if not (_FACT_ROLE.search(labels[0]) and "roster" in roles(labels[1]) and set(fk) <= grain):
                return
        references.extend(independence)
    for name in (a, b):
        references.extend(p for p in cited.get(name, ()) if p not in references)
    return references, pending


def source_binding(book, proposal, usable, *, needs=(), exclusions=()):
    """Check source purposes, ordered roles and the full required projection."""
    catalog = book.tables
    fact, control = proposal["fact"], proposal.get("roster")
    if not control:
        return None, {}
    a, b = fact["table"], control["table"]
    fk, rk = [fact["day"], *fact["keys"]], [control["day"], *control["keys"]]
    if a not in catalog or b not in catalog or relation_key(catalog[a]) == relation_key(catalog[b]):
        return "事实与清单未能定位为两个不同的获准来源。", {}
    if len(fk) != len(rk) or len(set(fk)) != len(fk) or len(set(rk)) != len(rk):
        return "双方日期与身份位置未一一对应。", {}
    cols = set(fk) | set(proposal.get("axes", {}))
    for variant in Proposal.model_validate(proposal).variants:
        cols |= variant.columns()
    if not (cols <= catalog[a]["columns"].keys() and set(rk) <= catalog[b]["columns"].keys()):
        return "试算投影超出当前指定来源的可见列。", {}
    cross = catalog[a].get("source_id") != catalog[b].get("source_id")
    snapshots = [catalog[k].get("snapshot_id") for k in (a, b)]
    if (cross and not all(snapshots)) or (not cross and catalog[a].get("source_id") and snapshots[0] != snapshots[1]):
        return "事实与清单缺少可核对的同版快照，不能借用其他批次的证据。", {}
    sections = list(_current(book, usable))
    declarations = list(_declarations(book, sections))
    direction = _direction(book, sections, declarations, a, b, cols, fk, rk, cross)
    if not direction:
        return "原件与目录未能唯一支持当前事实和独立清单的方向。请核对来源角色、独立性与字段对应。", {}
    references, pending = direction
    mapping = _mapping(book, sections, a, b, fk, rk)
    if not mapping:
        return "当前键序、日期或角色配对缺少独立对应依据，须核对异名列间的关系。", {}
    links, mapping_spans = mapping
    references.extend(p for p in links if p not in references)
    # A bijection on some columns is not a declaration of the grain.
    # Check both sides against the original, excluding explicit alignment
    # clauses that name columns from both relations.
    requirements = [n for n in needs if n.kind in ("key", "day") and not (n.background or n.choice)
                    and (n.start, n.end) not in mapping_spans and book.authority(n.start, n.end)["active"]]
    supplement = None
    sides = {name: [] for name in (a, b)}
    for n in requirements:
        source = named(prose(n.text(book)), catalog)
        if source and not source & {a, b}:
            continue
        side = b if source == {b} or (not source and n.slot == "roster") else a
        sides[side].append(n)
    for name, link in ((a, fact), (b, control)):
        here = sides[name]
        keys = {n.value for n in here if n.kind == "key"} - {link["day"]}
        dates = {n.value for n in here if n.kind == "day"}
        if keys and keys != set(link["keys"]):
            supplement = _supplement(book, usable, proposal, keys, exclusions)
        if (keys and keys != set(link["keys"]) and not supplement) or (dates and dates != {link["day"]}):
            return "当前日期或联合身份与原件声明的粒度不一致，不能以两侧同时改键证明对应。", {}
        for n in here:
            where = n.cite(book)
            if where not in references:
                references.append(where)
    supported = {n.value for n in sides[a]} | {field for p in links for field in book.fields(book.read(p))}
    if supplement:
        supported.update(book.fields(book.read(supplement["option"])))
    if cross and not set(fk) <= supported:
        return "不同来源须分别指明日期、身份与逐项对应依据，再按本版完整向量试算。", {}
    if not pending and not set(fk) <= supported and references:
        pending = "需定位业务日期和各身份字段的原件依据，物理列相同不能独立证明键义。"
    return None, dict(pair=identity(proposal), sources={k: digest(catalog[k]) for k in (a, b)},
                      references=references, projection=sorted(cols), supplement=supplement,
                      control_projection=rk, pending=pending,
                      roles=[dict(table=k, role=role, ref=loc) for k, role, loc in declarations if k in (a, b)])


_DATE = re.compile(r"(?<!\d)\d{4}-\d\d-\d\d(?!\d)")
_IDENTIFIER = re.compile(r"[A-Za-z0-9_]+(?:[-./][A-Za-z0-9_]+)*|[「“‘\x22]\s*([^」”’\x22]+)[」”’\x22]")


def literals(text):
    return {hit[1] or hit[0] for hit in _IDENTIFIER.finditer(_DATE.sub(" ", text))}


def matches_notice(claim, notice, observations, moves, ordinal, negated):
    """Bind specified keys (including their action and local day), not merely the notice as a whole.

    A reference without any key can apply to one complete amendment, never a sample of
    its moves. A reference with a key must select a unique witnessed operation.
    """
    operations = [(tuple(r["key"]), r["present"]) for r in observations]
    if (not operations or _PAST.search(prose(claim)) or len({key for key, _ in operations}) != len(operations)
            or any(len(key) < 2 or type(present) is not bool for key, present in operations)):
        return False
    keys = {k for key, _ in operations for k in key[1:]}
    dates = {key[0] for key, _ in operations}
    requested = list(moves.finditer(claim))
    if not set(_DATE.findall(claim)) <= dates or not literals(claim) <= keys | literals(notice):
        return False
    positions = [m[0] for m in ordinal.finditer(claim)]
    if positions and positions != [m[0] for m in ordinal.finditer(notice)]:
        return False
    if not requested:
        # No direction named: the claim must cover the whole amendment or
        # name an unambiguous member. Without a day ambiguous matches stay open.
        if not (literals(claim) or any(mentions(claim, k) for k in keys)):
            return True
        requested = [None]
    # A key can also precede its verb. Never let a leading object be
    # discarded or interpreted as the target of an unrelated operation.
    prefix = claim[:requested[0].start()] if requested[0] else ""
    leading = {k for k in keys if mentions(_DATE.sub(" ", prefix), k)}
    if leading and len(requested) != 1:
        return False
    matched = set()
    for i, move in enumerate(requested):
        if move and negated.search(claim[:move.start()]):
            return False
        end = requested[i+1].start() if i+1 < len(requested) else None
        clause = claim[move.end() if move else 0:end]
        body = _DATE.sub(" ", prefix + clause)
        observed = leading | {k for k in keys if mentions(body, k)}
        tokens = literals(clause)
        if tokens - observed:
            return False
        specific = set(_DATE.findall(clause))
        if not specific and len(set(_DATE.findall(claim))) == 1:
            specific = set(_DATE.findall(claim))
        eligible = [key for key, present in operations if (not move or bool(move["add"]) == present)
                    and (not specific or specific == {key[0]}) and observed <= set(key[1:])]
        if not eligible or (observed and len(eligible) != 1):
            return False
        if observed:
            key, = eligible
            if key in matched:
                return False
            matched.add(key)
            # A composite identity is ordered. Every referenced component
            # must occur in its own relative position, including repeats.
            for token in key[1:]:
                if token in observed:
                    if not mentions(body, token):
                        return False
                    body = body.partition(token)[2]
    return True
