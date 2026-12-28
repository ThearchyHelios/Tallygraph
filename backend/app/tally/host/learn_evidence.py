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
from .learn_sources import OPTIONAL, QUOTED, _PAST, mentions, prose, roles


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
_ASSIGN = re.compile(r"^\s*(?:表格?|文件|数据集)?\s*(?:另|也)?(?:为|是|系|作为|用作|记录|提供|记载|"
                     r"存放|保存|承载|存储|[：:=]|\b(?:is|as|contains|records|provides)\b)\s*", re.I)
_SUBJECT = re.compile(r"(?:\s|表格?|文件|数据集|当前|现行|本次|本批|当期|正式|业务)*")
_FACT_HEAD = re.compile(r"[\w ()（）-]*?(?:" + _FACT_ROLE.pattern +
                        r")(?:数据|记录|来源|文件|明细|表|集|源)*", re.I)
_INDIRECT = re.compile(r"建议|可能|假如|如果|考虑|拟议|关于|用于|提及|对照|核对|比较|替代|参考|说明|标签|字段|不|非")


def projection_subject(book, text, field):
    """Recognize a complete relation -> projection binding after a focus modifier.

    An actual column in a catalog relation is required on the right of a
    binding operator. An operand, qualification or unknown tail cannot be
    discarded as part of the binding.
    """
    owners = named(text, book.tables)
    if len(owners) != 1 or not text.endswith(field):
        return False
    tag, = owners
    meta = book.tables[tag]
    if field not in meta["columns"]:
        return False
    subject = text[:-len(field)].strip()
    for name in (tag, meta.get("table"), meta.get("name")):
        if name and subject.startswith(name):
            link = subject[len(name):].strip()
            if link and (_END.fullmatch(link) or _ASSIGN.fullmatch(link)):
                return True
    return False


def _current(book, usable):
    from .learn_review import _ATTRIBUTION, _OPINION

    for part in book.parts:
        if part.background:
            continue
        for section in book.statements(part):
            text = prose(section.body).strip()
            if (not section.background and not section.choice
                    and book.text[section.end:section.end+1] not in ("?", "？")
                    and not _ATTRIBUTION.match(text) and not _OPINION.search(text) and usable(section)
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
    # A qualifier can occur inside a nominal designation. Match the entire
    # directed relation, including its head. A column about the artifact or
    # an operation on another artifact does not confer the artifact's role.
    if _SUBJECT.fullmatch(_CORRECTION.sub("", left.strip())):
        # A catalog heading may directly name a qualified nominal role.
        # Consume a linking verb when present, then check the same full head.
        phrase = _ASSIGN.sub("", right).strip()
    elif not right.strip() and _END.search(left)[0].strip():
        phrase = subject
    else:
        phrase = ""
    if (phrase and _FACT_HEAD.fullmatch(phrase) and not _REGISTER.search(phrase)
            and not _INDIRECT.search(phrase) and not _CONTROL_ROLE.search(phrase)):
        return "fact"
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
        if (_REGISTER.search(noun) and _INDEPENDENT.search(noun) and not _FACT_ROLE.search(noun)
                and not _DISCLAIMER.search(noun)):
            return "roster"
        # A named artifact has a purpose but does not yet establish direction.
        return "register" if _CONTROL_ROLE.search(noun) and _REGISTER.search(noun) else "designated"
    return None


def _declarations_in(book, part):
    """Separate complete, affirmative subjects without splitting provenance."""
    from .active_learning import _CONTINGENT
    from .learn_knowledge import NONBINDING
    from .learn_sources import _JOIN

    text = prose(part.body)
    names = named(text, book.tables)
    if (len(names) >= 2 and not part.background and not part.choice
            and not (_DERIVATION.search(text) or _DISCLAIMER.search(text) or _INDIRECT.search(text)
                     or _CONTINGENT.search(text) or NONBINDING.search(text))):
        for join in _JOIN.finditer(text):
            left, right = text[:join.start()], text[join.end():]
            if part.fields:
                # Keep a shared grain intact. Only detach an independent
                # conjunct whose two complete role heads resolve on their
                # own, under the original statement's authority.
                if not BOTH.search(text):
                    break
                for lo, hi, grain in ((part.start, part.start + join.start(), right),
                                      (part.start + join.end(), part.end, left)):
                    if not (BOTH.search(grain) and book.fields(grain) and not named(grain, book.tables)
                            and {"time", "identity"}.intersection(roles(grain))):
                        continue
                    heads = book._part(lo, hi, False)
                    if not heads.fields and len(found := list(_declarations_in(book, heads))) == 2:
                        yield from found
                        return
                continue
            if _MAP.search(text):
                break
            first, second = _role_names(book, left), _role_names(book, right)
            if len(first) != 1 or len(second) != 1 or first == second:
                continue
            a, = first
            b, = second
            pair = {_designation(left, a, book.tables[a]), _designation(right, b, book.tables[b])}
            if pair == {"fact", "roster"}:
                yield book._part(part.start, part.start + join.start(), False)
                yield book._part(part.start + join.end(), part.end, False)
                return
    yield part


def _role_excerpt(book, item, start, end):
    """A located excerpt may omit the subject, but must include its predicate."""
    a, b, _ = item["ref"]
    text = prose(book.text[a:b])
    table = item["table"]
    if start <= a and end >= b:
        # The occurrence can also be the whole second premise of a
        # uniquely attributed register. Only a named head can be shortened.
        return True
    if _role_names(book, text) != {table}:
        return False
    i, width, _ = _operands(book, {table}, text)[0]
    left, right = text[:i], text[i+width:]
    if right.strip():
        predicate = _ASSIGN.sub("", right).strip()
        offset = i + width + right.index(predicate)
    else:
        predicate = _END.sub("", left).strip()
        offset = left.index(predicate)
    return bool(predicate and start <= a + offset and end >= a + offset + len(predicate))


def _field_excerpt(book, item, start, end):
    """Intersect original column tokens, without lexing a truncated identifier."""
    a, b, _ = item["ref"]
    text = prose(book.text[a:b])
    join = _MAP.search(text)
    for hit in book.names.finditer(text):
        if hit[0] != item["field"] or start > a + hit.start() or end < a + hit.end():
            continue
        if join:
            owner = named(text[:join.start()] if hit.end() <= join.start() else text[join.end():], book.tables)
            if owner and item["table"] not in owner:
                continue
        return True
    return False


def _assertions(book, sections):
    """Bind one current table declaration to its original subject and location."""
    from .learn_review import SUM

    artifacts, independent, duties, measurements = [], [], {}, []
    for sentence, part in ((s, p) for s, original in sections for p in _declarations_in(book, original)):
        text = prose(part.body)
        if _DISCLAIMER.search(text):
            continue
        names = _role_names(book, text)
        if not names:
            if _INDEPENDENT.search(text) and _REGISTER.search(text):
                independent.append(part)
            if _CONTROL_ROLE.search(text) and _REGISTER.search(text):
                duties.setdefault(sentence, []).append(part)
        if len(part.fields) == 1 and re.search(rf"{SUM}|总和", text, re.I):
            owners = {k for k, t in book.tables.items() if part.fields[0] in t["columns"]}
            if len(owners) == 1 and (not names or names == owners):
                measurements.append((next(iter(owners)), part))
        # Multi-relation provenance is resolved once, in _source_events.
        # Its origin must not be labelled a derivative of its own copy.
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


# A withdrawal is an assertion about an existing designation. It need not
# itself be usable as a new positive premise (in particular a withdrawn
# sentence is deliberately absent from _current). Resolve the speech act,
# its object, and the table separately, retaining original offsets.
_CORRECTION = re.compile(r"^(?:(?:业务方补充或纠正（最新）|更正|补充|纠正|修正|经核实|经复核)[：:]\s*)+")
_END_ACT = re.compile(r"(?:现(?:予|已)?|已(?:经)?(?:被)?|予以)?(?:撤回|撤销|收回|取消|作废|失效|废止|不成立|有误)$")
_DENY_ROLE = re.compile(r"(?:并非|不是|不再|并不|不具备|不属于|非|不)(?:是|作为|作|用作|具有|具备|属于|能作为)?")
_OBJECT = re.compile(
    r"(?:¤|原(?:来|先|有)?|上次|前次|此前|先前|之前|我方|我|对|关于|所称|所作|所作出|前述|以上|上述|"
    r"该|此|那份|本次|当前|的|是|为|系|来自|作为|用作|作|充当|提供|用于|作出|"
    r"独立性?|应报|应有|登记|清单|名册|实报|事实|实收|实际|明细|记录|表|数据|来源|源|"
    r"依据|说明|声明|结论|判断|认定|说法|假设|确认|保证|承诺|证明|资格|身份|角色|有效性|信息|意见|决定|"
    r"断言|表述|描述|申明|主张|前提|了|\s)")
_REINSTATE = re.compile(r"^(?:经(?:过)?(?:核实|复核|核对|查证)(?:后)?|现(?:已)?|正式|再次|重新|"
                        r"恢复|确认|核实|查明|证明|[：:\s])+")


def _object_role(text):
    """Consume a role noun, not a quotation, third-party report or conditional."""
    rest = text
    while token := _OBJECT.match(rest):
        rest = rest[token.end():]
    if rest:
        return
    control = bool(_INDEPENDENT.search(text) or _REGISTER.search(text))
    fact = bool(_FACT_ROLE.search(text))
    if control != fact:
        return "roster" if control else "fact"


def _role_names(book, text):
    """An alias inside a fully consumed role noun is not a second subject.

    Require a separately unambiguous identifier. Keep any competing
    identifier, unconsumed operand or provenance relation unresolved.
    """
    found = named(text, book.tables)
    if len(found) > 1:
        tags = {tag for tag in found if mentions(text, tag)}
        if len(tags) == 1:
            tag, = tags
            obj = _END_ACT.sub("", text.replace(tag, "¤").strip())
            if named(tag, book.tables) == tags and _object_role(_DENY_ROLE.sub("", obj)):
                return tags
    return found


def _operands(book, names, text):
    operands = []
    for name in names:
        meta = book.tables[name]
        places = [(text.index(label), len(label)) for label in (name, meta.get("table"), meta.get("name"))
                  if label and mentions(text, label)]
        if places:
            operands.append((*min(places), name))
    return sorted(operands)


def _dependency(book, names, piece):
    """Return the dependent and the polarity of the provenance assertion."""
    from .active_learning import _CONTINGENT, _NEGATED_ACTION
    from .learn_authority_coverage import _LIST
    from .learn_knowledge import NONBINDING
    from .learn_review import _ATTRIBUTION

    text = prose(piece.payload)
    predicate = _DERIVATION.search(text)
    if (len(names) != 2 or not predicate or piece.act not in ("statement", "choose", "change")
            or _CONTINGENT.search(text) or _ATTRIBUTION.match(text) or NONBINDING.search(text)
            or book.fields(text)):
        return
    operands = _operands(book, names, text)
    if len(operands) != 2:
        return
    (i, width, first), (j, size, second) = operands
    if i + width >= j or _LIST.search(text[i+width:j]):
        return
    prefix = _REINSTATE.sub("", text[:i].strip())
    if not (_SUBJECT.fullmatch(prefix) or _object_role(prefix)):
        return
    # A denial must account for the full clause. The action guard is
    # intentionally broader for rejecting an assertion than for proving one.
    polarity = text[i+width:min(j, predicate.start())].strip()
    if _NEGATED_ACTION.fullmatch(polarity) or _DENY_ROLE.fullmatch(polarity):
        if predicate.end() <= j:
            residue = text[predicate.end():j].strip() or text[j+size:].strip()
        else:
            article = text[j+size:predicate.start()].strip()
            residue = text[predicate.end():].strip() or (article and not _OBJECT.fullmatch(article))
        if not residue:
            return first, False
        return
    if _DISCLAIMER.search(text) or _INDIRECT.search(text) or _NEGATED_ACTION.search(text[:predicate.start()]):
        return
    # In an inverted copular assertion the predicate is the subject complement
    # and the named dependent follows it. Otherwise it is the head relation.
    if predicate.end() <= j and _ASSIGN.fullmatch(text[predicate.end():j]):
        return second, True
    if predicate.start() >= i + width:
        return first, True


def _source_events(book):
    """Project current, scoped objections and their explicit positive replacements."""
    from .learn_decision import parse

    withdrawn, restored = {}, {}
    if not (_DERIVATION.search(book.text) or re.search(r"撤|回收|收回|取消|作废|失效|废止|有误|[不非]", book.text)):
        return withdrawn, restored
    declared = {"fact": set(), "roster": set()}

    def revoke(table, role, pointer):
        reason = ("应报清单的独立性或来源依据已撤回。" if role == "roster"
                  else "事实来源的原件声明已撤回。")
        withdrawn[table, role] = dict(table=table, role=role, reason=reason, ref=pointer)
        restored.pop((table, role), None)

    for sentence in book.parts:
        if sentence.body.endswith(("?", "？")):
            continue
        focus = None
        for part in (p for original in book.statements(sentence) for p in _declarations_in(book, original)):
            raw = _CORRECTION.sub("", part.body.strip())
            if not raw:
                continue
            scope = book.authority(part.start, part.end)
            pieces = parse(raw)
            if len(pieces) != 1:
                continue
            piece, = pieces
            direct = piece.act == "withdraw"
            # A present withdrawal may refer to a past assertion. Only
            # temporal language inside its object has that interpretation;
            # a historical heading or a report cannot withdraw anything.
            past_object = (direct and scope["currency"] == "historical"
                           and _PAST.search(prose(piece.payload)) and len(scope["basis"]) == 1)
            if not (scope["active"] or scope["currency"] == "retired" or past_object):
                continue
            text = (QUOTED.sub(lambda m: m[0][1:-1], piece.payload) if direct else prose(raw))
            names = _role_names(book, text)
            if len(names) > 1:
                # A following unqualified objection belongs to this subject
                # within this sentence. Never transfer it to a different
                # register simply because that was the only named one earlier.
                focus = set()
                if scope["active"] and (edge := _dependency(book, names, piece)):
                    child, asserted = edge
                    focus.add(child)
                    if asserted:
                        # Provenance constrains the dependent table, even
                        # when its proposed use is declared later. Only the
                        # selected role is projected by _objections.
                        for role in ("fact", "roster"):
                            revoke(child, role, book.reference(part))
                continue
            name = next(iter(names), None)
            obj = text
            if name:
                focus = {name}
                meta = book.tables[name]
                for alias in (name, meta.get("table"), meta.get("name")):
                    if alias and mentions(obj, alias):
                        obj = obj.replace(alias, "¤")
            obj = re.sub(r"\s+", "", obj)
            objection = None
            if direct:
                objection = _object_role(obj)
            elif end := _END_ACT.search(obj):
                objection = _object_role(obj[:end.start()])
            elif denied := _DENY_ROLE.search(obj):
                objection = _object_role(obj[:denied.start()] + obj[denied.end():])
            if objection:
                # A role-only reference needs a uniquely designated earlier
                # subject. Never resolve one by physical elimination.
                targets = focus if focus is not None else declared[objection]
                if len(targets) == 1:
                    table, = targets
                    if name or (table, objection) not in withdrawn:
                        revoke(table, objection, book.reference(part))
                continue
            if not name or not scope["active"] or _DISCLAIMER.search(text):
                continue
            role = _designation(text, name, book.tables[name])
            if role in declared:
                declared[role].add(name)
            # Repeating a proposal or negating a withdrawal does not provide
            # new evidence. Require a fresh, positive role assertion or a
            # concrete account of the origin of the independent register.
            frame = _REINSTATE.match(obj)
            positive = _object_role(obj[frame.end():]) if frame else None
            if (re.match(r"^¤(?:由|系由)", obj) and _INDEPENDENT.search(obj) and _REGISTER.search(obj)
                    and not _DERIVATION.search(obj)):
                positive = "roster"
            key = name, positive
            if key in withdrawn and (positive == "fact" or _INDEPENDENT.search(obj)):
                withdrawn.pop(key)
                restored[key] = book.reference(part)
    return withdrawn, restored


def _objections(proposal, withdrawn):
    return [withdrawn[link["table"], role] for role in ("fact", "roster")
            if (link := proposal.get(role)) and (link.get("table"), role) in withdrawn]


def source_revocations(state):
    """Current proposal only. Recompute from authorized text, including on manual replay."""
    if not state.get("materials") or not state.get("tables") or not state.get("proposal"):
        return []
    from .learn_sources import Sources
    book, prop = Sources(state), state["proposal"]
    issues = _objections(prop, _source_events(book)[0])
    if all(prop.get(side) and prop[side].get("keys") and prop[side].get("day")
           for side in ("fact", "roster")):
        fact, control = prop["fact"], prop["roster"]
        events = _pair_events(book, fact["table"], control["table"])
        for pair in zip([fact["day"], *fact["keys"]], [control["day"], *control["keys"]]):
            if pair in events and not events[pair]["active"]:
                issues.append(dict(role="identity", table=control["table"], ref=events[pair]["ref"],
                                   reason="该日期或身份对应的原件依据已撤回。"))
    return issues


def _affirmed_role(book, names, text):
    """A positive, fully consumed role predicate on a single catalog subject."""
    from .active_learning import _NEGATED_ACTION
    from .learn_decision import _GOVERNOR

    operands = _operands(book, names, text)
    if len(operands) != 1 or _INDIRECT.search(text) or _DISCLAIMER.search(text):
        return
    (start, width, table), = operands
    if not _SUBJECT.fullmatch(text[:start]):
        return
    predicate = text[start+width:].strip()
    link = _ASSIGN.match(predicate)
    if not link:
        # A monosyllabic modifier can qualify the copula. It must not
        # introduce a second predicate, negation or governing action.
        modifier, predicate = predicate[:1], predicate[1:]
        if (not re.fullmatch(r"[\u4e00-\u9fff]", modifier) or _NEGATED_ACTION.fullmatch(modifier)
                or _GOVERNOR.fullmatch(modifier)):
            return
        link = _ASSIGN.match(predicate)
    if not link:
        return
    noun = predicate[link.end():].strip()
    role = _object_role(noun)
    if role == "roster" and _INDEPENDENT.search(noun) and _REGISTER.search(noun):
        return table, role
    if role == "fact" and _FACT_ROLE.match(noun):
        return table, role


def source_confirmation(book, proposal, ref):
    """A whole latest reply may confirm an existing pair, never create or replace it."""
    from .active_learning import _CONTINGENT
    from .learn_decision import _CHOOSE, parse
    from .learn_knowledge import NONBINDING, UNDECIDED
    from .learn_sources import Sources

    if not proposal or not proposal.get("fact") or not proposal.get("roster"):
        return False
    if not isinstance(ref, (list, tuple)) or len(ref) != 3 or ref[1] != len(book.text):
        return False
    body = book.read(ref)
    prefix, _, heading = book.text[:ref[0]].rpartition("\n")
    if (not body or not _CORRECTION.fullmatch(heading) or QUOTED.search(body) or _CONTINGENT.search(body)
            or NONBINDING.search(body) or re.search(UNDECIDED, body, re.I) or book.fields(body)):
        return False
    fact, roster = (proposal[key].get("table") for key in ("fact", "roster"))
    if fact == roster or not {fact, roster} <= book.tables.keys():
        return False
    denied = confirmed = False
    for piece in parse(body):
        if not book.authority(ref[0]+piece.start, ref[0]+piece.end)["active"]:
            return False
        if piece.act == "context" and _REINSTATE.fullmatch(piece.body):
            continue
        if (piece.side or piece.act not in ("statement", "choose") or _CHOOSE.search(piece.payload)
                or piece.act == "choose" and not _REINSTATE.fullmatch(
                    piece.body[:len(piece.body)-len(piece.payload)])):
            return False
        names = named(piece.payload, book.tables)
        if names == {fact, roster} and _dependency(book, names, piece) == (roster, False):
            denied = True
            continue
        affirmation = _affirmed_role(book, names, piece.payload)
        if affirmation not in ((roster, "roster"), (fact, "fact")):
            return False
        confirmed |= affirmation == (roster, "roster")
    if not (denied and confirmed) or _objections(proposal, _source_events(book)[0]):
        return False
    prior = Sources({"materials": prefix, "tables": book.tables})
    return source_roles(prior, lambda p: not NONBINDING.search(p.body))[:2] == ({fact}, {roster})


def _declarations(book, sections, events):
    withdrawn, restored = events
    if restored:
        sections = tuple(sections)
    for name, role, pointer in _assertions(book, sections):
        side = "roster" if role in ("register", "roster", "schedule", "independence", "obligation") else "fact"
        # A new affirmative premise restores only its own authority. The
        # older, revoked occurrence stays readable but cannot be cited again.
        renewed = restored.get((name, side))
        if (name, side) not in withdrawn and (not renewed or pointer[0] > renewed[0]):
            yield name, role, pointer
    for (name, role), pointer in restored.items():
        if any(part.start <= pointer[0] and part.end >= pointer[1] for _, part in sections):
            yield name, role, pointer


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
    return _roles(_declarations(book, _current(book, usable), _source_events(book)))


def _subjects(book):
    """Scope a named relation to contiguous, active clauses in its own sentence."""
    from .learn_knowledge import NONBINDING

    if not hasattr(book, "_relation_subjects"):
        subjects = {}
        sections = list(_current(book, lambda p: not NONBINDING.search(prose(p.body))))
        previous, subject = None, None
        for sentence, part in sections:
            text = prose(part.body)
            owners = _role_names(book, text)
            if previous is None or not (sentence.start <= previous.start
                                        and re.fullmatch(r"\s*[,，]\s*", book.text[previous.end:part.start])):
                subject = None
            if owners or BOTH.search(text):
                subject = next(iter(owners)) if len(owners) == 1 and not BOTH.search(text) else None
            subjects[part.start] = subject
            previous = part
        actual, controls, _, _ = _roles(_declarations(book, sections, _source_events(book)))
        book._relation_subjects = subjects, actual, controls
    return book._relation_subjects


def _owner(book, start, end):
    subjects = _subjects(book)[0]
    names = {subjects.get(p.start) for p in book._overlapping(start, end)}
    return next(iter(names)) if len(names) == 1 else None


def declared_side(book, start, end):
    """Resolve a grain declaration before a proposal exists. Ambiguity stays open."""
    _, actual, controls = _subjects(book)
    table = _owner(book, start, end)
    if table in actual - controls:
        return "fact"
    if table in controls - actual:
        return "roster"


def documented_control(book, prop, usable, *, needs=()):
    """Resolve each position independently, then verify the full cross-upload relation."""
    fact = prop["fact"]
    a = fact["table"]
    actual, controls, _, _ = source_roles(book, usable)
    if prop.get("roster") or actual != {a} or len(controls) != 1:
        return
    b, = controls
    if (not all(book.tables[k].get("source_id") and book.tables[k].get("snapshot_id") for k in (a, b))
            or book.tables[a]["source_id"] == book.tables[b]["source_id"]):
        return
    fk = [fact["day"], *fact["keys"]]
    mapping = _mapping(book, list(_current(book, usable)), a, b, fk, None, prop.get("axes", ()))
    if not mapping:
        return
    pairs, _ = mapping
    # A matching name is only a candidate. The cross-source check below
    # also needs an applicable occurrence on each endpoint, including
    # for mixed vectors of common and explicitly mapped operands.
    candidates = [{y for x, y, _ in pairs if x == field} or {field} for field in fk]
    if any(len(targets) != 1 for targets in candidates):
        return
    rk = [next(iter(targets)) for targets in candidates]
    if len(set(rk)) != len(rk):
        return
    candidate = dict(table=b, day=rk[0], keys=rk[1:])
    gap, relation = source_binding(book, {**prop, "roster": candidate}, usable, needs=needs)
    if not gap and not relation.get("pending"):
        return candidate, relation["references"]


def control_hypotheses(book, fact, usable):
    """Hypotheses only, bounded by the existing same-snapshot correspondence tool."""
    sections = list(_current(book, usable))
    events = _source_events(book)
    declarations = list(_declarations(book, sections, events))
    actual, controls, _, cited = _roles(declarations)
    source = book.tables[fact["table"]]
    if (fact["table"], "fact") in events[0] or actual and actual != {fact["table"]}:
        return
    columns = [fact["day"], *fact["keys"]]
    derived = {name for name, kind, _ in declarations if kind == "derived"}
    for name, table in book.tables.items():
        if (name == fact["table"] or not table.get("snapshot_id") or controls and name not in controls
                or (name, "roster") in events[0] or name in derived or len(cited) >= 2 and name not in cited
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


BOTH = re.compile(r"两(?:张)?表|双方|两侧|二者|两份|\bboth\b", re.I)
_BY = re.compile(r"按|依据|基于|以|\bby\b", re.I)
ORDERED = re.compile(r"分别|依次|逐项|一一|\brespectively\b", re.I)
_MAP = re.compile(r"(?:分别|依次|逐项|一一)?(?:对应(?:于|到)?|映射(?:到|至|为)?|等同于)|"
                  r"↔|→|->|\b(?:maps? to|corresponds? to)\b", re.I)


def ordered_labels(text):
    """Use one list boundary for explicit business labels on either side."""
    return [item.strip() for item in re.split(r"、|及|和|\band\b", text)]


def _denied_grain(book, text):
    """Check the governing position before each role, column or join.

    An anchor can start *after* its governor. Keep codes opaque and do not
    transfer a denial through another operand or an unrelated predicate.
    """
    from .active_learning import _NEGATED_ACTION
    from .learn_sources import ROLES

    columns = list(book.names.finditer(text))
    masked = book.names.sub(lambda m: " " * len(m[0]), text)
    markers = [*columns, *_MAP.finditer(masked)]
    for role in ("time", "identity"):
        markers.extend(re.finditer(ROLES[role], masked, re.I))
    end = 0
    for marker in sorted(markers, key=lambda m: m.start()):
        before = text[end:marker.start()].strip()
        end = marker.end()
        if _NEGATED_ACTION.search(before):
            return True
        for neg in _DENY_ROLE.finditer(before):
            action = before[neg.end():].strip()
            if not action or _BY.fullmatch(action) or _END.fullmatch(action) or _LINK.fullmatch(action):
                return True
    return False


def _pair_events(book, a, b):
    """Track only explicit acts on a named pair, separately from source roles."""
    from .active_learning import _CONTINGENT
    from .learn_decision import parse

    events = {}
    if not _MAP.search(book.text):
        return events
    for sentence in book.parts:
        if sentence.body.endswith(("?", "？")):
            continue
        for section in book.statements(sentence):
            raw = _CORRECTION.sub("", section.body.strip())
            if not _MAP.search(raw) or _CONTINGENT.search(prose(raw)):
                continue
            pieces = parse(raw)
            if len(pieces) != 1:
                continue
            piece, = pieces
            force = book.authority(section.start, section.end)
            retiring = piece.act == "withdraw" or bool(_END_ACT.search(raw))
            if not (force["active"] or retiring and force["currency"] == "retired"):
                continue
            if not retiring and not _REINSTATE.match(raw):
                continue
            text = (QUOTED.sub(lambda m: m[0][1:-1], piece.payload)
                    if piece.act == "withdraw" else prose(raw))
            link = _MAP.search(text)
            if not link or _DENY_ROLE.search(text):
                continue
            left, right = text[:link.start()], text[link.end():]
            first, second = named(left, book.tables), named(right, book.tables)
            if first == {b} and second == {a}:
                left, right = right, left
            elif first != {a} or second != {b}:
                continue
            x, y = book.fields(left), book.fields(right)
            if len(x) == len(y) == 1:
                key = x[0], y[0]
                if retiring or key in events:
                    events[key] = dict(active=not retiring, ref=book.reference(section))
    return events


def _labeled_columns(book, sections, a, b):
    """Index explicit business labels on each side, without using column order."""
    from .learn_review import _DECLARATION, _LABELLED, _TYPE

    labels = {a: {}, b: {}}
    for _, section in sections:
        if not section.fields or not {"time", "identity"}.intersection(section.roles):
            continue
        text = prose(section.body)
        name = _owner(book, section.start, section.end)
        if name not in labels or _MAP.search(text) or _DISCLAIMER.search(text):
            continue
        positions = _operands(book, {name}, text)
        start = sum(positions[0][:2]) if positions else 0
        for hit in book.names.finditer(text, start):
            field = hit[0]
            prefix = text[start:hit.start()].strip()
            start = hit.end()
            if field not in book.tables[name]["columns"]:
                continue
            if suffix := re.match(r"\s*[(（]([^()（）]+)[)）]", text[start:]):
                label = suffix[1].strip()
            elif assignment := _LABELLED.fullmatch(prefix):
                label = re.split(r"[：:、]", assignment["label"])[-1].strip()
            else:
                continue
            if (not label or label in book.columns or _TYPE.fullmatch("为" + label)
                    or "identity" in roles(label) and _DECLARATION.fullmatch(label)):
                continue
            labels[name].setdefault(label, {}).setdefault(field, []).append(section)
    return labels[a], labels[b]


def _denied_pairs(book, a, b, left, right):
    """Orient an objection only when both endpoints are independently named."""
    first, second = named(left, book.tables), named(right, book.tables)
    x, y = book.fields(left), book.fields(right)
    if first == {b} and second == {a}:
        first, second = second, first
        x, y = y, x
    pairs = {(p, q) for p in x for q in y}
    # A proposal cannot decide the direction of an ambiguous objection.
    if (first != {a} or second != {b} or not set(x) <= book.tables[a]["columns"].keys()
            or not set(y) <= book.tables[b]["columns"].keys()):
        pairs.update((q, p) for p in x for q in y)
    return pairs


def _mapping(book, sections, a, b, fk, rk, axes=()):
    """Join explicit column pairs or two declarations of the same semantic labels.

    One-to-one labels are directional. Equal counts, a sentence mentioning
    two key columns, or physical column order cannot supply the missing link.
    """
    from .active_learning import _NEGATED_ACTION

    links, labeled, definitions, spans = [], [], [], set()
    expected = set(zip(fk, rk)) if rk else set()
    targets = set(rk) if rk else set(book.tables[b]["columns"])
    grouping = set(axes) - set(fk)
    projected = set(fk) | grouping
    denied, opposed = set(), set()
    for part, section in sections:
        text = prose(section.body)
        owners = named(text, book.tables)
        tables = owners or named(prose(part.body), book.tables)
        if tables - {a, b}:
            continue
        fields = list(section.fields)
        join = _MAP.search(text)
        roles_here = frozenset(section.roles).intersection(("time", "identity"))
        if fields and (roles_here or join):
            owner = _owner(book, section.start, section.end)
            subjects = frozenset(owners or ({owner} if owner else {a, b}))
            scope = (subjects, frozenset(fields), roles_here, bool(join))
            if _denied_grain(book, text):
                spans.add((section.start, section.end))
                if not join or not book.fields(text[join.end():]):
                    for name, columns in ((a, fk), (b, rk)):
                        if name not in subjects or not columns:
                            continue
                        relevant = columns if join else (
                            (columns[:1] if "time" in roles_here else []) +
                            (columns[1:] if "identity" in roles_here else []))
                        if set(fields).intersection(relevant):
                            opposed.add(scope)
                    continue
                objections = _denied_pairs(book, a, b, text[:join.start()], text[join.end():])
                if expected & objections:
                    opposed.add(scope)
                denied.update(objections)
                continue
            if _REINSTATE.match(_CORRECTION.sub("", text.strip())):
                opposed.discard(scope)
        if (not _DISCLAIMER.search(text) and (not tables or tables == {a})
                and set(fields) == set(fk) and "identity" in section.roles):
            definitions.append((text, section))
        if not join or not fields:
            continue
        left, right = text[:join.start()], text[join.end():]
        x, y = book.fields(left), book.fields(right)
        if not x:
            continue
        suffix = left.rpartition(x[-1])[2]
        if _DISCLAIMER.search(text) or _NEGATED_ACTION.search(suffix) or _DENY_ROLE.search(suffix):
            objections = _denied_pairs(book, a, b, left, right)
            if expected & objections or not y and BOTH.search(left) and set(x).intersection(fk, targets):
                return None
            denied.update(objections)
            continue
        if (not y and not right.strip() and set(x) == set(fk) == targets
                and BOTH.search(left)
                and _BY.search(left)
                and not re.search(r"[不未无]\s*$", left)):
            dates = {field for field in x if re.search(
                rf"(?:业务日|日期|归期)\s*{re.escape(field)}|{re.escape(field)}\s*(?:业务日|日期|日)", left)}
            if dates == {fk[0]} and fk == rk:
                links.extend((field, field, section) for field in x)
                spans.add((section.start, section.end))
            continue
        if not y and tables == {b} and (set(x) == targets or not rk and len(x) == len(fk)):
            labels = ordered_labels(right)
            if len(labels) == len(set(labels)) == len(x) and all(labels):
                labeled.append((dict(zip(labels, x)), section))
                spans.add((section.start, section.end))
            continue
        if not y and grouping.intersection(x) and named(right, book.tables) == {b}:
            # A named counterpart with no visible operand cannot be
            # replaced by a matching spelling elsewhere in the catalog.
            return None
        if not y or not (set(x) | set(y)) & (projected | targets):
            continue
        # Require the correspondence operator to belong to the fields.
        # An intervening assertion (or a negation) is not a positive link.
        if not re.fullmatch(r"\s*(?:列|字段)?\s*", suffix):
            continue
        if len(x) != len(y) or len(x) > 1 and not ORDERED.search(text):
            return None
        # An explicit owner cannot be overridden by an apparently unique
        # catalog match. Resolve direction before comparing ordered pairs.
        first, second = named(left, book.tables), named(right, book.tables)
        if (first == second and len(first) == 1) or len(first) > 1 or len(second) > 1:
            return None
        if first == {b} or second == {a} or (
                not (first or second) and not set(x) <= projected and set(y) <= projected):
            x, y = y, x
        links.extend((col, other, section) for col, other in zip(x, y))
        spans.add((section.start, section.end))
    if opposed:
        return None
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
    left, right = _labeled_columns(book, ((p, s) for p, s in sections if (s.start, s.end) not in spans), a, b)
    for label in sorted(left.keys() & right.keys()):
        if len(left[label]) != 1 or len(right[label]) != 1:
            return None
        x, = left[label]
        y, = right[label]
        for section in left[label][x] + right[label][y]:
            links.append((x, y, section))
    events = _pair_events(book, a, b)
    if any((pair in expected or pair[0] in grouping) and not item["active"] for pair, item in events.items()):
        return None
    links = [(x, y, part) for x, y, part in links if (x, y) not in events
             or events[x, y]["active"] and part.start >= events[x, y]["ref"][0]]
    supplied = {(x, y) for x, y, _ in links}
    assignments = {(x, y) for x, y in supplied if x in grouping}
    # A mixed vector is a single directed assertion. Resolve every operand
    # before projecting its identity and assignment checks separately.
    if (assignments & denied or len({x for x, _ in assignments}) != len(assignments)
            or len({y for _, y in assignments}) != len(assignments)
            or any(y not in book.tables[b]["columns"] or rk and y in targets for _, y in assignments)):
        return None
    if rk and (supplied - expected - assignments or any(x != y and (x, y) not in supplied for x, y in expected)):
        return None
    return links, spans


def axis_links(book, prop):
    """Recompute the verified alignment on replay using the same original operands."""
    from .learn_knowledge import NONBINDING

    fact, control = prop["fact"], prop["roster"]
    if not all(link.get("day") and link.get("keys") for link in (fact, control)):
        return []
    sections = list(_current(book, lambda p: not NONBINDING.search(prose(p.body))))
    mapping = _mapping(book, sections, fact["table"], control["table"],
                       [fact["day"], *fact["keys"]], [control["day"], *control["keys"]], prop["axes"])
    if mapping is None:
        return None
    return [(x, y, section) for x, y, section in mapping[0] if x in prop["axes"]]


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
    independence = []
    if controls == {b}:
        for name, role, pointer in declarations:
            if name == b and role in ("roster", "independence", "obligation") and pointer not in independence:
                independence.append(pointer)
    else:
        # For an unnamed role, require the original measurement and a
        # separately described registry. A matching shape alone is insufficient.
        independence = [book.reference(s) for _, s in sections if _INDEPENDENT.search(prose(s.body))
                        and _REGISTER.search(prose(s.body)) and not _DISCLAIMER.search(prose(s.body))
                        and not named(prose(s.body), book.tables)]
        if not (schedules == {b} and records == {a} and projected):
            choices = {key for key, t in book.tables.items() if key != a and set(rk) <= t["columns"].keys()}
            if not projected or choices != {b} or any(role == "register" and name != b
                                                       for name, role, _ in declarations):
                return
            if not independence:
                # Preserve the original structural trial boundary. Neither
                # catalog labels nor a successful trial supply independence.
                labels = [str(book.tables[name].get("table", "")).replace("_", " ") for name in (a, b)]
                grain = {field for _, s in sections if {"time", "identity"} & set(s.roles) for field in s.fields}
                if not (_FACT_ROLE.search(labels[0]) and "roster" in roles(labels[1]) and set(fk) <= grain):
                    return
        references.extend(independence)
    for name in (a, b):
        references.extend(p for p in cited.get(name, ()) if p not in references)
    return references, pending, independence


class _Endpoints:
    """A local index of located occurrences. Building it does not approve a relation."""

    def __init__(self, book, proposal, usable, needs):
        self.sections = list(_current(book, usable))
        events = _source_events(book)
        self.declarations = list(_declarations(book, self.sections, events))
        self.withdrawn = events[0]
        self.needs = [n for n in needs if n.kind in ("key", "day", "axis")
                      and not (n.background or n.choice) and book.authority(n.start, n.end)["active"]]
        fact, control = proposal["fact"], proposal.get("roster")
        a, b = fact["table"], control and control["table"]
        self.sides = {link["table"]: [] for link in (fact, control) if link}
        self.mapping = None
        if b and a != b and self.sides.keys() <= book.tables.keys():
            self.mapping = _mapping(book, self.sections, a, b, [fact["day"], *fact["keys"]],
                                    [control["day"], *control["keys"]], proposal.get("axes", ()))
        self.pairs, spans = self.mapping or ([], set())
        # A local Need may inherit the roster slot of the full statement.
        # Shared fields still belong to both endpoints when that very
        # statement contains their two separately proven role heads.
        heads = {}
        for name, role, pointer in self.declarations:
            if (name, role) in ((a, "fact"), (b, "roster")):
                for statement in book._overlapping(*pointer[:2]):
                    heads.setdefault(statement.start, set()).add(role)
        for n in self.needs:
            statements = list(book._overlapping(n.start, n.end))
            if n.kind == "axis" or any((s.start, s.end) in spans for s in statements):
                continue
            owner = _owner(book, n.start, n.end)
            names = named(prose(n.text(book)), book.tables)
            joint = (len(statements) == 1 and heads.get(statements[0].start) == {"fact", "roster"}
                     and BOTH.search(prose(book.text[statements[0].start:statements[0].end])))
            if owner or len(names) == 1:
                targets = {owner} if owner else names
            elif not names and n.slot == "roster" and not joint:
                targets = {b}
            elif not names or names == self.sides.keys():
                # A shared declaration governs the same operand on both sides.
                # An alias requires its own directed link. Retain the very same
                # occurrence on both endpoints; never mint a second citation.
                targets = {a}
                if b and n.value in book.tables.get(b, {}).get("columns", {}) and (
                        not any(x == n.value and y != x for x, y, _ in self.pairs)):
                    targets.add(b)
            else:
                continue
            for name in targets & self.sides.keys():
                self.sides[name].append(n)


def _projection(proposal, fk):
    cols = set(fk) | set(proposal.get("axes", {}))
    for variant in Proposal.model_validate(proposal).variants:
        cols |= variant.columns()
    return cols


def independence(book, prop, usable):
    """Replay just the source-direction evidence, without anchors or a stored relation."""
    if not prop or not prop.get("fact") or not prop.get("roster"):
        return []
    fact, control = prop["fact"], prop["roster"]
    a, b = fact.get("table"), control.get("table")
    if (a not in book.tables or b not in book.tables
            or relation_key(book.tables[a]) == relation_key(book.tables[b])):
        return []
    events = _source_events(book)
    if _objections(prop, events[0]):
        return []
    sections = list(_current(book, usable))
    declarations = list(_declarations(book, sections, events))
    try:
        fk, rk = [fact["day"], *fact["keys"]], [control["day"], *control["keys"]]
        cols = _projection(prop, fk)
    except (KeyError, TypeError, ValueError):
        return []
    cross = book.tables[a].get("source_id") != book.tables[b].get("source_id")
    direction = _direction(book, sections, declarations, a, b, cols, fk, rk, cross)
    return direction[2] if direction else []


def source_binding(book, proposal, usable, *, needs=(), exclusions=()):
    """Check source purposes, ordered roles and the full required projection."""
    if not proposal.get("roster"):
        return None, {}
    return _relation(book, proposal, usable, _Endpoints(book, proposal, usable, needs), exclusions)


def _relation(book, proposal, usable, located, exclusions):
    """Check an already enumerated pair without creating or altering any of its premises."""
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
    cols = _projection(proposal, fk)
    if not (cols <= catalog[a]["columns"].keys() and set(rk) <= catalog[b]["columns"].keys()):
        return "试算投影超出当前指定来源的可见列。", {}
    cross = catalog[a].get("source_id") != catalog[b].get("source_id")
    snapshots = [catalog[k].get("snapshot_id") for k in (a, b)]
    if (cross and not all(snapshots)) or (not cross and catalog[a].get("source_id") and snapshots[0] != snapshots[1]):
        return "事实与清单缺少可核对的同版快照，不能借用其他批次的证据。", {}
    if issues := _objections(proposal, located.withdrawn):
        return " ".join(f'{i["table"]} {i["reason"]} 原件区间 {i["ref"][:2]}。' for i in issues), {}
    declarations = located.declarations
    direction = _direction(book, located.sections, declarations, a, b, cols, fk, rk, cross)
    if not direction:
        actual, controls, _, _ = _roles(declarations)
        missing = [label for label, supported, name in ((f"{a} 事实", actual, a), (f"{b} 独立清单", controls, b))
                   if supported != {name}]
        return f"{'、'.join(missing) or a + ' 与 ' + b} 的来源角色或独立性缺少唯一有效依据。", {}
    references, pending, independence = direction
    if not located.mapping:
        return f"{a} 与 {b} 的日期、键序或归属配对有冲突或缺少对应依据。", {}
    pairs, sides = located.pairs, located.sides
    links = [book.reference(s) for s in dict.fromkeys(section for _, _, section in pairs)]
    references.extend(p for p in links if p not in references)
    # A bijection on some columns is not a declaration of the grain.
    # Check both sides against the original, excluding explicit alignment
    # clauses that name columns from both relations.
    supplement = None
    for index, (name, link) in enumerate(((a, fact), (b, control))):
        here = sides[name]
        keys = {n.value for n in here if n.kind == "key"} - {link["day"]}
        dates = {n.value for n in here if n.kind == "day"}
        if keys:
            # A field alignment can carry an existing key role across
            # endpoints. It cannot extend an already declared key vector.
            opposite = {n.value for n in sides[a if index else b] if n.kind == "key"}
            keys.update(pair[index] for pair in pairs if pair[0] in fk[1:] and pair[1-index] in opposite)
        # One ordered joint identity governs the fact key. Separately
        # issued statements do not impose their document order. A registry
        # may list its own columns in a different order via explicit links.
        if not index:
            groups = {}
            for n in here:
                if n.value in keys and n.kind == "key" and n.span:
                    for statement in book._overlapping(*n.span):
                        groups.setdefault((statement.start, statement.end), []).append((n.span, n.value))
            for (lo, hi), operands in groups.items():
                order = list(dict.fromkeys(col for _, col in sorted(operands)))
                if len(order) > 1 and order != [col for col in link["keys"] if col in order]:
                    return f"{name} 联合身份顺序与原件区间 {[lo, hi]} 不一致。", {}
        if keys and keys != set(link["keys"]):
            supplement = _supplement(book, usable, proposal, keys, exclusions)
        if (keys and keys != set(link["keys"]) and not supplement) or (dates and dates != {link["day"]}):
            return f"{name} 日期或联合身份与原件声明的粒度不一致，请核对原件区间 {here[0].cite(book)[:2]}。", {}
        for n in here:
            where = n.cite(book)
            if where not in references:
                references.append(where)
    for index, (name, vector) in enumerate(((a, fk), (b, rk))):
        supported = {n.value for n in sides[name] if (n.kind == "day") == (n.value == vector[0])}
        supported.update(p[index] for p in pairs if p[0] in fk)
        if supplement:
            supported.update(book.fields(book.read(supplement["option"])))
        missing = [("日期" if i == 0 else f"身份第{i}列") + " " + col
                   for i, col in enumerate(vector) if col not in supported]
        if missing:
            reason = f"{name} 缺少{'、'.join(missing)}的原件依据，须核对对应关系。"
            if cross:
                return reason, {}
            if not pending and references:
                pending = reason
    return None, dict(pair=identity(proposal), sources={k: digest(catalog[k]) for k in (a, b)},
                      references=references, projection=sorted(cols), supplement=supplement,
                      control_projection=rk, pending=pending, independence=independence,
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
