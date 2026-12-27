"""Local, position-preserving index of *only* this study's authorized text and catalog."""
from __future__ import annotations

import json
import re
from bisect import bisect_right
from dataclasses import dataclass, replace

from app.ledger.docdraft import verify_quote
from app.memory.embeddings import BM25

from ..contracts import digest
from . import agent


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


QUOTED = re.compile(r"""“[^”\n]*”|‘[^’\n]*’|"[^"\n]*"|'[^'\n]*'|「[^」\n]*」""")


def prose(text):
    """Shield quoted values from punctuation, role and operator scanners."""
    return QUOTED.sub(lambda m: " " * len(m[0]), text)


def mentions(text, token):
    """Keep codes opaque. In particular 1 is not evidence of 11, nor A of AA."""
    word = str(token)
    if not word:
        return False
    edge = r"[A-Za-z0-9_]"
    start = rf"(?<!{edge})" if re.match(edge, word) else ""
    end = rf"(?!{edge})" if re.match(edge, word[-1]) else ""
    if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", word):
        start = r"(?<![A-Za-z0-9_.])"
        end += r"(?!\.\d)"
    return bool(re.search(start + re.escape(word) + end, text))


# Semantic roles of the existing Proposal. These are recall cues, not a source
# of business vocabulary, bindings, default values or approval.
ROLES = {
    "population": r"统计总体|总体|整体(?=只|仅|范围|限定|条件)|全局|适用对象|共同范围|统计范围|所有输入|两项均|\b(?:population|universe|both inputs)\b",
    "left": r"分子|第一项|第一输入|左(?:项|侧输入)|\b(?:numerator|left input)\b",
    "right": r"分母|第二项|第二输入|右(?:项|侧输入)|\b(?:denominator|right input)\b",
    "identity": r"唯一|标识|身份|主键|业务键|复合键|去重|粒度|每.+?一条|\b(?:unique|identity|key|grain)\b",
    "roster": r"应报|清单|覆盖依据|\b(?:roster|expected)\b",
    "time": r"业务日|日期|归期|时点|日历|时区|\b(?:time|day|date|calendar)\b",
    "unit": r"单位|百分|%|％|\b(?:unit|percent)\b",
    "axes": r"分组|分析轴|分类|维度|\b(?:group by|dimension)\b",
    "scope": r"适用范围|生效|失效|适用期|有效期|\b(?:effective|scope)\b",
}
OPTIONAL = re.compile(r"^(?:也可|可考虑|可供|可用|备选|\s*optional\b)", re.I)
CHOICE = r"是否|还是|哪(?:种|个|一|项)|二选一|未定|待(?:定|确认|裁决)|可选|有争议|\b(?:either|whether|versus|undecided)\b"
LIMIT = (r"仅(?!供|用于说明)|只(?:对|统计|算|计|取|纳入|含|保留|包括)|须满足|满足.+才|"
         r"必须|同时满足|符合.+才|除非|排除|禁止|不(?:计|算|含|得|应|纳入|包括|参与|适用)|剔除|除外|例外|"
         r"\b(?:only|must|exclude\w*|except|unless|without|not eligible)\b")
NEGATIVE = r"排除|剔除|禁止|不(?:计|算|含|得|应|纳入|包括|参与|适用)|除外|\b(?:not|exclud\w*|except|without|omit\w*)\b"
HISTORICAL = (r"举例|示例|例如|旧(?:版|算法|说明|备注|注释|标注|实现|口径|代码|脚本|作法|做法|规则|规定)|历史(?:实现|口径|版本|注释|做法|规则|记录)"
              r"|(?:原有|旧|原)[^，,。；;\n]{1,22}(?:批注|注解|注记|备注|的注|附注|遗留说明)\s*[:：]|已废止|仅供参考|不适用本|另一个指标|其他指标|不(?:是|作|作为|构成|代表)(?:正式|现行|业务|有效|当前)*(?:规范|规则|依据|口径|决定)"
              r"|\b(?:example|historical rule|obsolete|unrelated|legacy (?:implementation|note|comment))\b")
HYPOTHETICAL = (r"假设|假定|假如|草案|设想|拟议|猜测|推测|仅(?:供|作|用于)(?:讨论|模拟|演示|假设|测试)|"
                r"\b(?:hypothetical|hypothesis|suppose|assuming|draft|illustration)\b")
RETIRED = (r"(?<![未没不])(?:已(?:经)?(?:被)?(?:作废|撤回|撤销|否决|失效|废止)|不再适用|未经授权)|"
           r"\b(?:withdrawn|revoked|superseded)\b")
OBSERVED = r"样本|抽样|实测|观测|观察到|实际数据|单条记录|\b(?:sample|observed|measured)\b"
CURRENT = r"当前|现行|新规|本次|现在|应按|正式(?:规定|生效|采用)|\bcurrent\b"
NON_RULE = rf"{HISTORICAL}|{HYPOTHETICAL}|{RETIRED}"
MISSING = r"未知|尚无|不清楚|不确定|待补|未提供|缺少|缺失|暂无|无法确定|\b(?:missing|unknown|unsure)\b"


def roles(text):
    return [key for key, pattern in ROLES.items() if re.search(pattern, text, re.I)]


def clauses(text):
    """Offset-preserving clauses. A separator inside a group is data/syntax."""
    visible = prose(text)
    start = depth = 0
    for match in re.finditer(r"[()（）\[\]{}，,。；;！？?\n]", visible):
        mark = match[0]
        if mark in "(（[{":
            depth += 1
        elif mark in ")）]}":
            depth = max(0, depth-1)
        elif not depth and not (mark in "，," and re.match(
                r"\s*(?:或者?|\bor\b)", visible[match.end():], re.I)):
            if start < match.start():
                yield _BLOCK.match(text, start, match.start())
            start = match.end()
    if start < len(text):
        yield _BLOCK.match(text, start)


_BLOCK = re.compile(r".+", re.S)


def root(slot):
    return slot.partition(".")[0]


def related(one, other):
    return one == other or one.startswith(other + ".") or other.startswith(one + ".")


def ref(text, start, end):
    return [start, end, digest(text[start:end])[:16]]


@dataclass(frozen=True)
class Part:
    start: int
    end: int
    body: str
    fields: tuple[str, ...]
    roles: tuple[str, ...]
    choice: bool
    limit: bool
    background: bool
    context: str = ""

    def wire(self):
        return [self.start, self.body]


# Currency and force are different dimensions. In particular, "current"
# may date an observation just as easily as it dates a binding rule.
_PAST = re.compile(r"上(?:一)?(?:批|期|版)|往期|过往|以往|先前版本|旧系统|曾经|原先|此前|历史|"
                   r"\b(?:previous|formerly|past|historical|legacy)\b", re.I)
_SAMPLE = re.compile(rf"{OBSERVED}|观察(?!员)|样例|(?:数据|记录)(?:显示|表明|中仅见)|"
                     r"(?:本批|本期|当前|现有|本次|目前)的?(?:数据|记录|快照)(?:中|里|[：:]|$)|"
                     r"(?:本批|本次|当期|目前|当前|现有).{0,12}(?:只见|仅见|所见|查见|发现|测得)|"
                     r"\b(?:observation|observations|sampling)\b", re.I)
_DEFAULT = re.compile(r"默认|缺省|\bdefault\b", re.I)
_GOVERNING = re.compile(r"现行(?:规定|要求|口径|规则)|正式(?:规定|要求|采用|规则)|应按|必须|规定|"
                        r"\b(?:shall|must|policy|rule)\b", re.I)
_OPEN = re.compile(rf"{CHOICE}|待核|待查|待审|尚未确认|\bpending\b", re.I)
_AFTER = re.compile(rf"\s*(?:以上|上述|此项|该条|这)?(?:仅|只)?(?:为|是|属)?"
                    rf"(?:{NON_RULE}|{OBSERVED}|{_DEFAULT.pattern})\s*", re.I)
# Only a complete, affirmative predicate can retire an antecedent.
# A named subject, a question and an intervening assertion break the link.
_RETIRE = re.compile(
    r"\s*(?:上述|以上|该|此|这|前述|前一|上一|原)(?:一)?(?:条|项)?(?:的)?"
    r"(?:规定|规则|限制|要求|条件|口径|条款|决定|约束|做法|说明|政策)?\s*"
    r"(?:现(?:在)?|目前)?(?:已(?:经)?(?:被)?(?:撤回|撤销|废止|失效|作废|废弃|取消)|不再(?:适用|生效|执行|有效))\s*")
_MEMBERSHIP = re.compile(r"计入|只计|仅计|纳入|排除|剔除|才(?:计|算|统计)|只(?:算|统计)|\b(?:include|exclude)\b", re.I)
_INPUT = re.compile(rf"{ROLES['left']}|{ROLES['right']}|{ROLES['population']}|{_MEMBERSHIP.pattern}", re.I)
_REFERENCE = re.compile(
    r"(?:仅|只)(?:供|用(?:于|作|来)|作为?|做)?(?:备查|查考|留档|留存|存档|追溯|核对|核查|备注|参考|审计)(?:使用|用)?\s*$")
_CHECK = re.compile(r"(?:单独|独立|另行)(?:核查|核对|验证|核验|检查)")
_QUALITY = re.compile(r"数据质量|(?:数据|字段|代码|编码)?字典|码域|值域|枚举值|允许值|合法(?:值|码)|"
                      rf"{_CHECK.pattern}|\b(?:data quality|allowed values)\b", re.I)
_PRESENCE = re.compile(r"(?:(?:不(?:得|能|可|允许)|禁止)(?:为|是|留)?空|必填|(?:必须|务必|须|要求|应)(?:为)?(?:非空|有值)|"
                       r"\b(?:not null|required)\b)", re.I)
_SET = re.compile(
    r"(?:(?:取值(?:范围)?|编码|代码|值域|码域|允许值|合法(?:码|值)|枚举值|可选值|字典值)\s*"
    r"(?:(?:只(?:能|允许)|仅允许|须|必须|允许)?(?:取值|取|为|是|有|在|包含|包括|[：:=])|仅?限(?:定)?于?|只允许)"
    r"|(?:只(?:能|允许)|仅允许)(?:取值|取|为|是|有)|\ballowed values(?: are)?\b)[ \t]*", re.I)
_CONSTRAINT = re.compile(r"取值(?:范围|只|仅|限定|限于|必须|须)|(?:只(?:能|允许)|仅允许)(?:取值|取|为|是|有)")
_CONTAINS = re.compile(r"(?:必须|须|应当|需要|要求)(?:同时)?(?:包含|含有|出现)")
_JOIN = re.compile(r"\s*(?:并且|且|并|同时|还|也|以及|和|及)\s*")


def _codes(raw):
    """A finite list of opaque codes. Quotes protect code-internal separators."""
    raw = raw.strip().lstrip("：:=").strip()
    if raw and {"[": "]", "(": ")", "{": "}", "（": "）"}.get(raw[0]) == raw[-1]:
        raw = raw[1:-1]
    values, pos = [], 0
    for sep in re.finditer(r"、|[,，]|或者?|以及|和|与|及|\b(?:or|and)\b|$", prose(raw), re.I):
        token = raw[pos:sep.start()].strip()
        pos = sep.end()
        if QUOTED.fullmatch(token):
            token = token[1:-1]
        elif not re.fullmatch(r"[-\w.+/%]{1,64}", token) or re.search(r"等$|之[内中]|之外|且|以外", token):
            return []
        if not token or token in values:
            return []
        values.append(token)
    return values


@dataclass(frozen=True)
class _Statement:
    start: int
    end: int
    kind: str
    currency: str
    basis: tuple[tuple[int, int], ...]
    opposition: tuple[tuple[int, int], ...] = ()
    conflicts: tuple[tuple[int, int], ...] = ()

    def retired_by(self, *spans):
        return replace(self, kind="history", currency="retired", basis=self.basis + spans,
                       opposition=self.opposition + spans)


def _retirement(raw):
    # Match the whole original assertion. Masking a quoted subject here
    # would turn its own retirement into a waiver of the previous rule.
    return _RETIRE.fullmatch(raw) or _AFTER.fullmatch(raw) and re.search(RETIRED, raw, re.I)


def _check_subject(text):
    """An independent check naming an object but still lacking its predicate."""
    head = _CHECK.match(text.lstrip())
    return head and not (_QUALITY.search(head.string, head.end()) or _CONSTRAINT.search(text)
                         or _SET.search(text) or _PRESENCE.search(text) or _CONTAINS.search(text))


def _antecedents(book, index):
    """Trace only coordinated dependents of the immediately preceding subject."""
    from .learn_logic_text import OP, continuation

    def predicate(clause):
        return any(OP.match(clause, name.end()) for name in book.names.finditer(clause))

    text, sequence = book.text, book._statements
    if not index or not re.fullmatch(r"[，,。；;\s]+", text[sequence[index-1].end:sequence[index].start]):
        return
    i = index - 1
    while True:
        old = sequence[i]
        if old.kind not in ("rule", "domain"):
            break
        yield i
        if not i:
            break
        parent = sequence[i-1]
        if old.kind != parent.kind or not re.fullmatch(r"\s*[,，]\s*", text[parent.end:old.start]):
            break
        before = prose(text[parent.start:parent.end])
        current = prose(text[old.start:old.end])
        if old.kind == "domain":
            if (parent.start, parent.end) not in old.basis or not _check_subject(before):
                break
        elif (old.kind != "rule" or roles(current) or re.search(CURRENT, current, re.I)
              or not (continuation(before, current)
                      or _JOIN.match(current) and predicate(before) and predicate(current))):
            break
        i -= 1


def _statement(text, start, end, prior, qualifier):
    """Apply a heading to its body and a bare qualification to its own assertion."""
    visible = prose(text[start:end])
    basis = ((start, end),)
    if qualifier:
        visible += prose(text[slice(*qualifier)])
        basis += (qualifier,)
    current = re.search(CURRENT + r"|本批|本期|本版", visible, re.I)
    governing = _GOVERNING.search(visible)
    sample = _SAMPLE.search(visible)
    default = _DEFAULT.search(visible)
    currency = "current" if current else "unspecified"
    if re.search(RETIRED, visible, re.I):
        kind, currency = "history", "retired"
    elif _PAST.search(visible) or re.search(HISTORICAL, visible, re.I):
        kind, currency = "history", "historical"
    elif re.search(HYPOTHETICAL, visible, re.I):
        kind = "hypothesis"
    elif _OPEN.search(visible):
        kind = "unresolved"
    elif sample and (not governing or sample.start() < governing.start()):
        kind = "observation"
    elif default and (not governing or default.start() < governing.start()):
        kind = "default"
    elif (prior and not (current or governing) and prior.kind not in ("rule", "unresolved", "domain", "reference")
          and prior.currency != "retired"):
        kind, currency = prior.kind, prior.currency
        basis += (prior.basis[-1],)
    else:
        kind = "rule"
    return _Statement(start, end, kind, currency, basis)


class Sources:
    """Cursor is a character offset. Unread ranges remain addressable across turns."""

    def __init__(self, state):
        self.text, self.tables = state["materials"], state["tables"]
        self.columns = list(dict.fromkeys(col for t in self.tables.values() for col in t["columns"]))
        # Scan a union of quoted identifiers once, in longest-name order. Only
        # visible metadata may participate in either retrieval or grounding.
        def escaped(name):
            edge = r"[A-Za-z0-9_]"
            return ((rf"(?<!{edge})" if re.match(edge, name) else "") + re.escape(name)
                    + (rf"(?!{edge})" if re.match(edge, name[-1]) else ""))

        self.names = re.compile("|".join(escaped(c) for c in sorted(self.columns, key=len, reverse=True) if c)
                                or r"(?!)")
        self.parts: list[Part] = []
        self._statements: list[_Statement] = []
        self.shown = set()
        self.calls = []
        # Punctuation is a candidate boundary, not an obligation. Do not split
        # decimal constants, identifiers or quoted codes on ASCII dots.
        boundary = r".{1,539}?(?:[。；;！？?\n]+|!(?!=|\s*[(（])|\.(?=\s)|$)|.{1,540}"
        heading, notices = None, []
        for hit in re.finditer(boundary, prose(self.text), re.S):
            raw = self.text[hit.start():hit.end()]
            body = raw.strip()
            if not body:
                continue
            start = hit.start() + raw.index(body)
            spans = [(start + m.start(), start + m.end()) for m in clauses(body) if m[0].strip()]
            prior, group = heading, []
            question = body.endswith(("?", "？"))
            for i, (lo, hi) in enumerate(spans):
                after = spans[i + 1] if i + 1 < len(spans) else None
                raw_tail = self.text[slice(*after)] if after and not question else ""
                tail = after if _AFTER.fullmatch(raw_tail) and not _retirement(raw_tail) else None
                item = _statement(self.text, lo, hi, prior, tail)
                if not question and _retirement(self.text[lo:hi]):
                    item = replace(item, kind="history", currency="retired")
                    notices.append(len(self._statements) + len(group))
                prior = self._purpose(item, prior) if item.kind == "rule" and not question else item
                group.append(prior)
            self._statements.extend(group)
            context = (self.text[heading.start:heading.end] if heading and group
                       and (heading.start, heading.end) in group[0].basis else "")
            background = bool(group) and all(s.kind not in ("rule", "unresolved") for s in group)
            part = self._part(start, start + len(body), background, context)
            self.parts.append(part)
            # Bind an explicit non-rule heading only to the next statement.
            # A note in running text cannot weaken the following paragraph.
            heading = prior if body.endswith(("：", ":")) and not part.fields and background else None
        self._ends = [s.end for s in self._statements]
        # Resolve against a complete snapshot. No earlier citation, heading or
        # clause boundary is changed while another declaration is being read.
        resolved = self._statements.copy()
        for index in notices:
            notice = self._statements[index]
            for target in _antecedents(self, index):
                resolved[target] = resolved[target].retired_by((notice.start, notice.end))
        self._statements = resolved
        # A report or an objection has no affirmative force even when it
        # is the only occurrence. Only catalog predicates need this pass.
        if any(part.fields for part in self.parts):
            from .learn_effectivity import resolve

            self._statements = resolve(self)
        self.parts = [self._project(part, list(self._overlapping(part.start, part.end))) for part in self.parts]
        self.rank = BM25([part.body for part in self.parts])
        self.catalog = [[key, col, kind] for key, t in self.tables.items() for col, kind in t["columns"].items()]

    def fields(self, text):
        return tuple(dict.fromkeys(self.names.findall(text)))

    def _purpose(self, item, prior):
        """Separate a rule about the stored data from a rule selecting records."""
        text = prose(self.text[item.start:item.end])
        target = _INPUT.search(text)
        check = _CHECK.search(text)
        if target and not (check and check.start() < target.start() and not _MEMBERSHIP.search(text)):
            return item
        fields = self.fields(text)
        if fields and _REFERENCE.search(text):
            return replace(item, kind="reference")
        quality = _QUALITY.search(text)
        if not (quality or _PRESENCE.search(text) or _CONSTRAINT.search(text) or _CONTAINS.search(text)):
            return item
        before = prose(self.text[prior.start:prior.end]) if prior else ""
        if prior and prior.kind == "rule" and _INPUT.search(before) and _JOIN.match(text) and not quality:
            return item
        if prior and prior.kind == "domain" and (
                not fields or not quality and _check_subject(before) and self.fields(before) == fields):
            from .learn_evidence import named

            # A new owner is a new obligation, even on a homonymous key.
            owners = named(text, self.tables)
            if not owners or owners == named(before, self.tables):
                return replace(item, kind="domain", basis=item.basis + prior.basis)
        if not fields and not (quality or re.search(r"字段|栏位|列", text)):
            return item
        return replace(item, kind="domain")

    def domain_checks(self):
        """Column obligations, independent of candidate row conditions and profile data."""
        from .learn_evidence import named

        checks = []
        subjects = {span for item in self._statements if item.kind == "domain" for span in item.basis[1:]}
        for item in self._statements:
            if item.kind != "domain":
                continue
            body = self.text[item.start:item.end]
            text = prose(body)
            if (item.start, item.end) in subjects and _check_subject(text):
                # The dependent check carries this exact object in its basis.
                continue
            source = " ".join(prose(self.text[lo:hi]) for lo, hi in item.basis)
            fields = self.fields(source)
            tables = sorted(named(source, self.tables))
            info = self.authority(item.start, item.end)
            field = fields[0] if len(fields) == 1 else None
            obligations = []
            if _PRESENCE.search(text):
                obligations.append(("required", []))
            if _CONTAINS.search(text):
                values = column_targets(self._part(item.start, item.end, True))
                obligations.append(("contains" if values else "unresolved", values))
            elif match := _SET.search(text):
                tail = body[match.end():]
                if required := _PRESENCE.search(prose(tail)):
                    tail = re.sub(r"(?:并且|且|并|同时|以及|和|及)\s*$", "", tail[:required.start()])
                values = _codes(tail)
                obligations.append(("allowed" if values else "unresolved", values))
            if not obligations or not field or len(tables) > 1:
                obligations = [("unresolved", [])]
            for kind, values in obligations:
                checks.append(dict(kind=kind, field=field, values=values, tables=tables,
                                   ref=info["ref"], basis=info["basis"]))
        return checks

    def _part(self, start, end, background, context=""):
        body = self.text[start:end]
        visible = prose(body)
        return Part(start, end, body, self.fields(visible), tuple(roles(visible)),
                    bool(re.search(CHOICE, visible, re.I)), bool(re.search(LIMIT, visible, re.I)),
                    background, context)

    def _overlapping(self, start, end):
        for i in range(bisect_right(self._ends, start), len(self._statements)):
            item = self._statements[i]
            if item.start >= end:
                break
            yield item

    def disposition(self, start, end):
        """Return traceable authority for an absolute half-open original span.

        Keep the requested location and the governing text distinct. A short
        quote cannot strip off its context. A mixed quote cannot confer a
        blanket permission on any of its children.
        """
        valid = type(start) is int and type(end) is int and 0 <= start < end <= len(self.text)
        rows = list(self._overlapping(start, end)) if valid else []
        kinds, times = {s.kind for s in rows}, {s.currency for s in rows}
        kind = next(iter(kinds)) if len(kinds) == 1 else "unknown"
        def pointers(spans):
            return [ref(self.text, *span) for span in dict.fromkeys(spans)]

        return dict(kind=kind, active=kind == "rule",
                    purpose=kind, ref=ref(self.text, start, end) if valid else None,
                    currency=next(iter(times)) if len(times) == 1 else "unspecified",
                    scope=roles(prose(self.text[rows[0].start:rows[-1].end])) if rows else [],
                    basis=pointers(span for s in rows for span in s.basis),
                    opposition=pointers(span for s in rows for span in s.opposition),
                    conflicts=pointers(span for s in rows for span in s.conflicts))

    def authority(self, start, end):
        """The original seven-field projection of the same resolved statements."""
        status = self.disposition(start, end)
        del status["opposition"], status["conflicts"]
        return status

    @staticmethod
    def _project(part, rows):
        # A pure observed window remains available as a fact, never a rule.
        factual = (not (part.fields or part.roles or part.limit) and not part.body.endswith(("：", ":"))
                   and all(s.kind == "observation" for s in rows))
        background = bool(rows) and not factual and all(s.kind not in ("rule", "unresolved") for s in rows)
        return replace(part, background=background)

    def statements(self, part):
        """Apply the same span tests to a source declaration as to a condition."""
        for item in self._overlapping(part.start, part.end):
            yield self._project(self._part(item.start, item.end, False), [item])

    def restore_line_breaks(self, quote):
        """Reinsert a missing line ending, never a word, separator or assertion.

        Only a single line boundary following sentence punctuation is a
        presentation detail. Keep paragraph boundaries, field tokens and
        incoming-answer boundaries. Return the exact unique original span.
        """
        if (not isinstance(quote, str) or not 0 < len(quote) <= 180 or "\n" not in self.text
                or verify_quote(self.text, quote)):
            return None
        if not hasattr(self, "_joined_lines"):
            breaks = re.finditer(r"(?<=[。！？；!?;])[ \t　]*\r?\n[ \t　]*(?![ \t　\r\n]|业务方补充或纠正（最新）：)",
                                 self.text)
            skip = {i for match in breaks for i in range(match.start(), match.end())}
            offsets = [i for i in range(len(self.text)) if i not in skip]
            self._joined_lines = "".join(self.text[i] for i in offsets), offsets
        joined, offsets = self._joined_lines
        start = joined.find(quote)
        if start < 0 or joined.find(quote, start+1) >= 0:
            return None
        lo, hi = offsets[start], offsets[start+len(quote)-1]+1
        actual = self.text[lo:hi]
        if (hi-lo <= 180 and "\n业务方补充或纠正（最新）：" not in actual
                and verify_quote(self.text, actual) == (lo, hi)):
            return actual
        return None

    def cite(self, quote):
        loc = verify_quote(self.text, quote)
        if not loc:
            raise agent.Repair("补充依据也须逐字引用已给资料中的连续原文。")
        return ref(self.text, *loc)

    def read(self, pointer):
        a, b, seal = pointer
        return self.text[a:b] if 0 <= a < b <= len(self.text) and seal == digest(self.text[a:b])[:16] else ""

    def reference(self, part):
        return ref(self.text, part.start, part.end)

    def ranked(self, query):
        scores = self.rank.score(query[:240])
        return sorted(range(len(scores)), key=lambda i: (
            -scores[i], -int(self.parts[i].choice or self.parts[i].limit), i))

    def page(self, order, limit, count=50):
        page = []
        for i in dict.fromkeys(order):
            part = self.parts[i]
            size = len(encode(part.wire()))
            if size > limit:
                break
            self.shown.add(i)
            page.append(part.wire())
            limit -= size
            if len(page) == count:
                break
        return sorted(page)

    def context(self, query, prior):
        # Include the goal, the latest changes and high-risk clauses, then
        # rank the remaining material. The coverage scan always sees it all.
        n = len(self.parts)
        first = [0, n-1] if n else []
        critical = [i for i, t in enumerate(self.parts) if t.choice or t.limit or t.roles]
        order = [*first, *self.ranked(query)[:5], *(i for i in critical if i not in self.shown),
                 *(i for i in range(n) if i not in self.shown), *critical, *range(n)]
        page = self.page(order, 3600 if prior else 6600, count=64)
        return {"原文[位置,内容]": page, "未展示段数": n-len(page), "未展示起点": self.unread(),
                "获准表": [[k, str(t.get("name", ""))[:64], t["table"]] for k, t in self.tables.items()],
                "列[表,名称,物理类型]": self.columns_page(0, 3500)}

    def columns_page(self, offset, budget=1900):
        result = []
        for item in self.catalog[offset:]:
            budget -= len(encode(item))
            if budget < 0:
                break
            result.append(item)
        end = offset + len(result)
        return {"条目": result, "下一列": end if end < len(self.catalog) else None}

    def unread(self):
        return next((part.start for i, part in enumerate(self.parts) if i not in self.shown), None)

    def seen_ranges(self):
        result = []
        for i in sorted(self.shown):
            part = self.parts[i]
            if result and i-1 in self.shown:
                result[-1][1] = part.end
            else:
                result.append([part.start, part.end])
        return result

    async def retrieve(self, query: str = "", offset: int = 0, catalog: bool = False) -> dict:
        """检索当前资料。query 为空从 offset 位置顺读，catalog=true 时从第 offset 列读目录。"""
        if offset < 0 or len(query) > 400:
            raise agent.Repair("请输入非负位置，检索词不超过400字。")
        if catalog:
            page = self.columns_page(offset)
            self.calls.append({"type": "catalog", "offset": offset, "count": len(page["条目"]), "digest": digest(page)})
            return page
        order = self.ranked(query) if query else range(len(self.parts))
        page = self.page([i for i in order if self.parts[i].end > offset], 1900, count=10)
        self.calls.append({"type": "material", "query": digest(query), "offset": offset,
                           "hits": [p[0] for p in page], "digest": digest(page)})
        return {"段落": page, "未读起点": self.unread(),
                "顺读下一位置": page[-1][0] + len(page[-1][1]) if page else None}


_CONTAINMENT = re.compile(
    r"(?:同时(?:含有|包含|出现)|均(?:有|出现)|\bcontains? all\b)\s*"
    r"(?P<list>[^，。；;！？?\n]{1,160}?)(?=的(?:那|该|一|[^\s,，]{0,4}列)|才是|[，。；;！？?\n]|$)", re.I)


def column_targets(part):
    """Only the original, completely enumerated premise of a column lookup."""
    match = _CONTAINMENT.search(part.body)
    if not match:
        return []
    tokens = [v.strip(" \t“”‘’\"'") for v in re.split(r"、|,|以及|并且|和|与|及|\band\b", match["list"], flags=re.I)]
    if not 2 <= len(tokens) <= 8 or len(set(tokens)) != len(tokens) or not all(
            re.fullmatch(r"[-\w.+/%]{1,45}", v) for v in tokens):
        return []
    return tokens


def column_evidence(part, summary):
    """Check a stated list against each entire column, independently of row-level tests.

    Never reconstruct the expected set from what happened to be observed.
    A positive witness may be present in a short profile. A negative witness
    requires a fully enumerated domain. No inference from an ambiguous list.
    """
    if any(f not in summary for f in part.fields):
        return None
    tokens = column_targets(part)
    if not tokens:
        if not _CONTAINMENT.search(part.body):
            return None
        return {"状态": "列选择依据未能逐项定位", "可定位": None}
    rows = []
    for field in part.fields:
        stats = summary[field]
        seen = {v for v, n in stats["common"] if v is not None and n > 0}
        full = stats["distinct"] == len(stats["common"])
        present = [v for v in tokens if v in seen]
        rows.append([field, present, full, "满足" if len(present) == len(tokens) else "不满足" if full else "未知"])
    proven = [name for name, _, _, state in rows if state == "满足"]
    unique = len(proven) == 1 and all(row[-1] != "未知" for row in rows)
    return {"条件": tokens, "列/已见/完整/判断": rows, "可定位": proven[0] if unique else None,
            "用途": "这是按材料逐列核实的映射依据。使用唯一定位列建模，不把列之间的选择写成逐行条件。"
            if unique else "当前证据不能唯一定位。缺席不能代替反证。"}
