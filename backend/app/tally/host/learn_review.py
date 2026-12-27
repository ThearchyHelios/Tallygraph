"""Bidirectional checks between independent text anchors and executable occurrences.

No inferred rule is executed here. Ambiguous text is an obligation, never a
default. A catalog match proves a column exists, not what it means.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, replace

from ..contracts import Refusal, digest
from ..tsm import predicates
from ..tsm.predicates import INVERSE
from . import agent
from .learn_logic import equivalent as equivalent, relation, unsupported
from .learn_logic_text import ADMIT, OP, Formula, _GLUE, assemble, before_connector, continuation, operand, quantified
from .learn_sources import (
    CHOICE, CURRENT, HISTORICAL, HYPOTHETICAL, LIMIT, MISSING, NEGATIVE, NON_RULE, OBSERVED, OPTIONAL,
    QUOTED, RETIRED, ROLES, Sources, clauses, mentions, prose, ref, related, roles, root,
)

SLOTS = frozenset((*ROLES, "goal", "name", "types", "condition"))
INPUTS = ("population", "left", "right")
SUM = r"(?:求|总|之)和|加总|合计|累加|累计(?!次数|个数|条数)|\bsum\b"
COUNT = r"计数|条数|个数|次数|按.+?计次|\bcount\b"
RATIO = r"比率|比例|占比|百分比|(?<!排)除以(?![上前下后])|\b(?:ratio|divided by|percentage)\b"
FILTER = rf"条件|资格|限定|{ADMIT}|筛选|排除|限制|\b(?:filter|eligible)\w*\b"
MEASURE = rf"{SUM}|{COUNT}|{RATIO}|计算|业务量|指标|定义|含义|统计|\b(?:metric|calculate|measure)\b"
CLEAR = r"不(?:受限|限制|限|设条件)|无(?:限制|条件|需筛选)|全量|全部计|一律计|\bunrestricted\b"
_REVERSED = re.compile(r"(?<![A-Za-z0-9_.+/-])([+-]?(?:\d{4}-\d\d-\d\d|\d+(?:\.\d+)?(?:[Ee][+-]?\d+)?))"
                       r"\s*(<=|>=|<|>|≥|≤)\s*$")
_DIRECTION = {"<=": "ge", "≥": "le", ">=": "le", "≤": "ge", ">": "lt", "<": "gt"}
# A change of script, a symbol inside a code or the old scanner's length
# limit is not an operand boundary. Leave grouping and operators to TSE.
VALUE = re.compile(r"(" + QUOTED.pattern +
                   r""")|((?:(?!&&|\|\|)[^\s,，、;；。!！?？≠＝=<>≥≤∧∨()（）\[\]{}"'“”‘’「」])+)""")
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
    alternatives: tuple[str, ...] = ()
    disjunct: bool = False
    span: tuple[int, ...] = ()  # exact operand, separate from clause citation
    branch: tuple[int, ...] = ()
    path: tuple[str | int, ...] = ()
    negated: bool = False
    logic: Formula | None = None
    index: int = -1
    force: str = "rule"
    axis_label: str = ""

    def cite(self, book):
        return ref(book.text, self.start, self.end)

    def text(self, book):
        return book.text[self.start:self.end]

    def occurrence(self, book, slot=None):
        """Both the clause and the operand are sealed, never a copy of the raw value."""
        clause = self.cite(book)
        return dict(slot=slot or self.slot, ref=ref(book.text, *self.span) if self.span else clause,
                    clause=clause, path=list(self.path), branch=list(self.branch or (0,)), op=self.op,
                    negated=self.negated, force=self.force)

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


_LABEL = re.compile(r"^(?:(?:编[码号]|代码|字面值|枚举值|code|value)(?:\s*[:：]\s*|\s+|(?=[“‘\"'])))", re.I)
_DECLARATION_PREFIX = (
    r"(?:本表的?|该表的?|独立的?|逐日的?|联合的?|组合的?|复合的?|唯一的?|共同的?|统计的?|对应的?)*")
_ROLE_HEAD = (
    r"(?:应报(?:依据|表|清单|名册)|控制清单|业务键|标识(?:列|符)?|键(?:列)?|主键|身份|业务日期|业务日|日期列|分组列|分类列|分析轴|维度|分区)")
_DECLARATION = re.compile(_DECLARATION_PREFIX + _ROLE_HEAD + r"\s*$")


_LIST_SEP = re.compile(r"\s*(?:、|或者?|\bor\b)\s*", re.I)


_VALUE_END = re.compile(rf"或|的(?:记录|对象)|不计|计入|除外|{CHOICE}|"
                        rf"(?:时|则|才)+(?={ADMIT}|{COUNT}|{SUM})|{COUNT}|{SUM}", re.I)


def _raw_value(value, book=None, *, verbal=False):
    if value.group(1):
        return value.group(1)[1:-1], value.end()
    word = value.group(2)
    if book:
        word = before_connector(value.string, word, book.names)
    word = _VALUE_END.split(word, 1)[0].removesuffix(".")
    # In a verbal comparison the unquoted complement can modify a noun
    # or introduce a consequent. Keep quoted values and symbolic codes opaque.
    if verbal:
        word = re.split(r"(?<=.)[的才则](?=.)", word, 1)[0]
    return word, len(word)


_NUMERAL = re.compile(r"([一二两三四五六七八九]?十[一二三四五六七八九]?|[零〇一二两三四五六七八九])"
                      r"(?!(?:[第点零〇一二两三四五六七八九十百千万亿]|分之|成|倍))")
_DIGITS = {c: i for i, c in enumerate("零一二三四五六七八九")} | {"两": 2, "〇": 0}


def scalar(word):
    """Small, exact comparison numerals only. No scale, currency or unit conversion."""
    match = _NUMERAL.match(word)
    if not match:
        return word
    span = match.group()
    if "十" in span:
        tens, ones = span.split("十")
        return str(_DIGITS.get(tens, 1)*10 + _DIGITS.get(ones, 0))
    return str(_DIGITS[span])


def _enumerated(tail, start, book, *, verbal):
    """A value list is scoped to one atom. Never treat the next predicate as another literal."""
    offset = start
    values = []
    while sep := _LIST_SEP.match(tail, offset):
        right = tail[sep.end():]
        if not (literal := VALUE.match(right)):
            break
        value, length = _raw_value(literal, book, verbal=verbal)
        if not literal[1] and (not value or re.match(r"同时|还须|且|并且|以及|非\s*[(（]|\bnot\b", right, re.I)
                               or value in book.columns or OP.match(right[length:]) or re.search(UNCERTAIN, value, re.I)
                               or any(not right[length:m.start()].strip() and OP.match(right[m.end():])
                                      for m in book.names.finditer(prose(right)))):
            break
        values.append(value)
        offset = sep.end() + length
    return tuple(values), offset


_ASSIGNMENT = re.compile(
    r"(?:归属|所属|隶属|归入|归在|归到|分到|划入|划分|被分配|分配给|对应)(?:于|到|至|给|有)?\s*(?:单一|唯一|同一|一个|一类|一项|一组)"
    r"|(?:开头|前缀|打头|起始).{0,9}(?:唯一|单一).{0,9}(?:代码|编码|取值|原值)"
    r"|(?:归属|所属|类别|分类|分组|维度|角色|属性|标签|分区|取值).{0,10}(?:唯一|单一)"
    r"|(?:唯一|单一).{0,12}(?:归属|所属|分类|分组|维度|角色|类别|属性|标签|分区|取值)"
    r"|\b(?:belongs to|assigned to)\s+(?:one|a single)\b", re.I)
_AXIS = re.compile(r"分组|分析轴|维度|切分|分层|分类|分段|分区|\b(?:axis|dimension|group by)\b", re.I)
_ALTERNATIVE = re.compile(r"^(?:(?:备选)?(?:方案|提议|主张|口径|解释|意见|选项|定义|方式|版本|建议|说法|分支)"
                          r"\s*(?:[甲乙丙丁戊一二三四五\dA-E]|[（(].{1,4}[)）])[\s:：、.]"
                          r"|(?:另)?一(?:种|方|派|说|项)(?:认为|要求|建议|主张|做法|意见|观点|口径|定义)|"
                          r"(?:alternative|option|proposal)\s+[\da-z]\b)", re.I)
_OPINION = re.compile(r"个人意见|个人建议|有人(?:提出|主张|建议|认为)|仅是建议|未经(?:批准|认可|确认)|"
                      r"尚未(?:定案|授权|批准|认可|确认)|未获(?:批|认可|确认)|待拍板|尚无定论|未决")
_ATTRIBUTION = re.compile(
    r"^(?!.*(?:已(?:经)?批准|正式(?:决定|规定)|采用了|采纳了|不建议|现行规定))"
    r"(?:[^，,。；;！？?]{1,20}?(?:建议|提议|主张|认为|声称)|(?:另)?一(?:方|人|派)(?:称|说|提出))")
_EXCLUSIVE = re.compile(r"^\s*(?:(?:两|二|三)者|各(?:项|方案)|方案|选项)?(?:只可|仅可|必须)?"
                        r"(?:择一|选一|互斥|不(?:得|可|能)(?:同时采用|合取|混合|并用|合并)(?:或混合|或合取)?)\s*$")
_GRAIN = re.compile(r"(?:每|同一?|相同|逐)[^,，。;；]{1,46}(?:为|是|算作?|视为|计作|只记|记为)\s*一(?:个|条|件|次|笔|份|项|行|组)?[^，,。；;]{1,12}$")
_KEY = re.compile(r"主键|业务键|唯一键|身份|标识|去重|联合键|(?:唯一|联合)确定|\b(?:key|identity)\b", re.I)


# Language-level punctuation in prose is not a code normalization rule.
# Only an explicit unquoted prefix description can invoke this vocabulary.
_PUNCTUATION = {
    "井号": "#", "井字": "#", "星号": "*", "问号": "?", "叹号": "!", "感叹号": "!",
    "等号": "=", "加号": "+", "正号": "+", "减号": "-", "负号": "-", "短横": "-", "连字符": "-",
    "句点": ".", "冒号": ":", "斜线": "/", "斜杠": "/", "反斜杠": "\\", "竖线": "|",
    "美元符": "$", "美元号": "$", "百分号": "%", "波浪号": "~", "下划线": "_", "艾特": "@",
    "小于号": "<", "大于号": ">", "脱字符": "^", "插入号": "^", "与号": "&",
}
_PREFIX = re.compile(
    r"^\s*(?:栏|列|字段)?(?:中|内)?\s*(?:以|前缀为)\s*"
    r'''(?:[“‘"'](?P<literal>[^”’"']{1,36})[”’"']|(?P<name>\S{1,36}?))'''
    r"\s*(?:开头|起始|打头)(?=.*(?:完整|唯一|那个|原值))")
_LABELLED = re.compile(r"^(?:其中|这里|所谓)?(?P<label>.{1,32}?)(?:指的是|对应|指|是|为|[：:])\s*(?:在|该)?$")


def _statements(book, part):
    """Split mixed paragraphs, preserving a single declaration's original citation."""
    statements = tuple(book.statements(part)) if hasattr(book, "statements") else ()
    return statements if len(statements) > 1 else (part,)


def _active(book, part):
    if hasattr(book, "authority"):
        return book.authority(part.start, part.end)["active"]
    return not part.background


def _definitions(book, paragraph):
    for part in _statements(book, paragraph):
        if _active(book, part):
            for block in clauses(part.body):
                yield part, block


def code_references(book):
    """Index explicit prefix definitions, then join them to independent occurrences.

    Only a complete profile with one matching code may resolve an alias.
    A profile cannot invent a business predicate.
    """
    definitions = defaultdict(dict)
    uses = []
    for paragraph in book.parts:
        role = None
        for part, block in _definitions(book, paragraph):
            body = block.group()
            local = roles(body)
            if local:
                role = next((k for k in INPUTS if k in local), None)
            if re.search(rf"{NON_RULE}|{CHOICE}|可能|猜测|建议|认为|比如", prose(body), re.I):
                continue
            for name in book.names.finditer(body):
                field = name.group()
                key = _LABELLED.fullmatch(body[:name.start()])
                spec = _PREFIX.match(body[name.end():]) if key else None
                if not spec:
                    uses.append((part, role or "condition", block, name))
                    continue
                label = key["label"].strip(" “”“‘’\"'")
                if not label or label.endswith(("不", "并非", "不是", "不应", "不得")):
                    continue
                prefix = spec["literal"] or _PUNCTUATION.get(spec["name"], spec["name"])
                definitions[field].setdefault(label, []).append((part, prefix))
    for part, role, block, name in uses:
        field = name.group()
        if field not in definitions:
            continue
        body = block.group()
        tail = re.sub(r"^\s*(?:列|栏)?\s*(?:为|是|等于|=)?\s*[“‘\"']?", "", body[name.end():])
        for label in sorted(definitions[field], key=len, reverse=True):
            if not tail.startswith(label) or not re.match(
                    r'''^[”’"']?\s*(?:$|且|并|与|才|时|的|、|或者?|者|则|计入|计数|均|条件)''', tail[len(label):]):
                continue
            negative = re.search(NEGATIVE, body[:name.start()], re.I)
            use = Need(role + "." + field, "test", part.start + block.start(), part.start + block.end(),
                       label, "ne" if negative else "eq")
            for declaration, prefix in definitions[field][label]:
                yield use, declaration, prefix
            break



# Index definitions separately from uses. In "not ready means mode=hold"
# the negation is part of the *name*. Inverting eq here would reverse it.
_ACTION = re.compile(r"(?:且|并且|同时|须|只计|只含|只看|仅计|只纳入|仅纳入|限于|限定|满足|要求|计入|其中|^)"
                     r"\s*(?P<name>未(?!知|定|决|明|提供|获得|确认|说明)[\u4e00-\u9fff]{1,14}?)"
                     r"(?=的|才|时|且|并且|则|$)")
_FIELD_DESCRIPTION = re.compile(
    r"(?:字段|表中|目录|列出|列有|只有|仅有|有.+和|表含|有.+、|"
    r"(?:列|栏|项)(?:分别|依次)?(?:是|为|记|记录|含|载|表示|存放))")

_ELIGIBILITY = re.compile(r"(?:只|仅)(?:纳入|统计|计入|计|保留|包括)([^的且或，。]{1,20})的")

_RECORD = re.compile(
    r"^\s*(?:其中|当)?[“‘\"']?(?P<term>[^，,。；;！？?]{1,32}?)[”’\"']?\s*"
    r"(?:记为|标为|标作|编码为|代码为|原值为|存为|记录为)\s*(?P<value>.+?)\s*$")


def declared_codes(book):
    """Documented label-to-value pairs are hints, never additional row filters."""
    for paragraph in book.parts:
        for part, clause in _definitions(book, paragraph):
            if part.choice:
                continue
            statement = _RECORD.fullmatch(clause.group())
            if not statement or re.search(rf"{HISTORICAL}|{UNCERTAIN}|建议|猜测|可能|不应", clause.group()):
                continue
            m = VALUE.fullmatch(statement["value"])
            if not m or not m[1] and re.search(r"且|或|的|才|则", m[2]):
                continue
            term = statement["term"].strip()
            fields = book.fields(term)
            if len(fields) == 1 and fields[0] != term:
                yield part, fields[0], term, _raw_value(m)[0]


def predicate_links(book):
    """Link explicit name → field/literal declarations to scoped conditions.

    Keep the name on each independent use. An unmapped negative
    qualification remains a gap, never an inferred boolean.
    """
    declarations = defaultdict(list)
    uses = []
    for paragraph in book.parts:
        role = None
        for part, block in _definitions(book, paragraph):
            body = block.group().strip()
            local = roles(body)
            if local:
                role = next((k for k in INPUTS if k in local), None)
            if re.search(rf"{HISTORICAL}|{UNCERTAIN}|可能|猜测|比如", body, re.I) or _ATTRIBUTION.match(body):
                continue
            declared = False
            for column in book.names.finditer(body):
                head = _LABELLED.fullmatch(body[:column.start()])
                if not head:
                    continue
                name = head["label"].strip(" “”‘’\"'")
                rhs = re.sub(r"^\s*(?:栏|列|字段)?\s*", "", body[column.end():])
                comparison = OP.match(rhs)
                literal = rhs[comparison.end():] if comparison else rhs
                if (not name or len(name) > 24 or not (value := VALUE.fullmatch(literal)) or
                        not value.group(1) and re.search(r"且|同时|或者|的|才|时|包含|开头|取值|只有", literal)):
                    continue
                declarations[name].append((part, column.group(), comparison.lastgroup if comparison else "eq",
                                           _raw_value(value)[0]))
                declared = True
            if not declared:
                uses.append((part, role or "condition", block))
    if not declarations:
        return
    labels = "|".join(re.escape(label) for label in sorted(declarations, key=len, reverse=True))
    pattern = re.compile(r"(?:且|并且|同时|须|只计|只含|只看|仅计|只纳入|仅纳入|限于|限定|满足|要求|计入|其中|^)"
                         r"\s*(?P<name>" + labels + r")(?=的|才|时|且|并且|则|$)")
    for part, role, block in uses:
        for use in pattern.finditer(block.group()):
            for source, field, op, raw in declarations[use["name"]]:
                offset = part.start + block.start()
                yield (Need(role + "." + field, "test", offset, part.start + block.end(), raw, op,
                            span=(offset+use.start("name"), offset+use.end("name"))), source, use["name"])


def exclusive_groups(needs):
    """Only bind a local, explicit choice between single-predicate alternatives."""
    options = {}
    for n in needs:
        if n.background or n.kind == "unclear" or (n.choice and n.kind == "ratio"):
            continue
        if n.kind == "exclusive":
            if len(options) in (2, 3) and all(len(items) == 1 for items in options.values()):
                items = [row[0] for row in options.values()]
                if n.start - items[0].start <= 540:
                    yield n, items
            options = {}
        elif n.choice and n.kind == "test":
            options.setdefault(n.start, []).append(n)
        else:
            options = {}


_HEAD = re.compile("|".join(f"(?P<{key}>{ROLES[key]})" for key in INPUTS), re.I)
_ROW_NOUN = re.compile(r"记录|对象|明细行|数据行|(?<=的)行|\b(?:rows?|records?)\b", re.I)
_ADMISSION = re.compile(rf"{FILTER}|{LIMIT}|保留|列入", re.I)
_QUALIFICATION = re.compile(r"资格|范围|纳入条件|筛选条件|\beligibility\b", re.I)
_REDUCTION = re.compile(SUM, re.I)
_MEMBERS = re.compile(r"\s*[、,，]\s*")
_OPEN = {"(": ")", "（": "）", "[": "]", "{": "}"}
# A declaration prefix can introduce an entire list. Only the role head
# itself is an adjacency anchor for a single column.
_COLUMN_ROLE = re.compile(rf"{_ROLE_HEAD}|{_KEY.pattern}|{ROLES['time']}|{_AXIS.pattern}", re.I)
_AXIS_BINDING = re.compile(r"分组|分析轴|维度|切分|分层|按.+分类|分区|group by|dimension", re.I)
_COLUMN_LABEL = re.compile(r"^\s*(?:\([^()（）<>=≠≥≤]+\)|（[^()（）<>=≠≥≤]+）)")
_COLUMN_META = re.compile(r"^\s*(?:列|字段)|(?:列|字段)\s*$")
_COPULA = ("为", "是", "is", "：", ":")


def _after_column(gap):
    # A parenthetical label belongs to its own operand. Consume it only
    # while testing adjacency, never in the literal or predicate scanner.
    return _COLUMN_LABEL.sub("", gap, count=1).strip()


def _role_gap(gap):
    # Strip only metadata adjoining a column/role. Never normalize an
    # operand or remove a comparison, negation or connector in the gap.
    return _COLUMN_META.sub("", gap).strip()


def _members(gap):
    gap = _role_gap(gap)
    join = _GLUE.fullmatch(gap)
    return _MEMBERS.fullmatch(gap) or join and join.lastgroup == "all"


def _role_markers(visible, fields):
    for marker in _COLUMN_ROLE.finditer(visible):
        if any(f.start() < marker.end() and marker.start() < f.end() for f in fields):
            continue
        if _AXIS.search(marker[0]):
            yield "axis", marker
        elif "time" in roles(marker[0]):
            yield "day", marker
        elif _KEY.search(marker[0]) or "identity" in roles(marker[0]):
            yield "key", marker


def _runs(body, items):
    run = []
    for label, match in items:
        if run and not _members(_after_column(body[run[-1][1].end():match.start()])):
            yield run
            run = []
        run.append((label, match))
    if run:
        yield run


def _ordered_uses(body, fields, markers):
    """Zip adjacent lists in source order, never in catalog or proposal order."""
    from . import learn_evidence

    uses, labels = {}, {}
    runs = [(run, True) for run in _runs(body, enumerate(fields))]
    runs.extend((run, False) for run in _runs(body, markers))
    runs.sort(key=lambda pair: pair[0][0][1].start())
    for (left, columns_first), (right, columns_last) in zip(runs, runs[1:]):
        if columns_first == columns_last or len(left) == len(right) == 1:
            continue
        gap = _role_gap(_after_column(body[left[-1][1].end():right[0][1].start()]))
        suffix = _role_gap(body[right[-1][1].end():])
        ordered = learn_evidence.ORDERED.search(gap) or learn_evidence.ORDERED.fullmatch(suffix)
        parallel = min(len(left), len(right)) > 1 and (
            learn_evidence._MAP.fullmatch(gap) or len(runs) == 2 and gap.lower() in _COPULA)
        if not ordered and not parallel:
            continue
        prefix = body[:left[0][1].start()].rstrip()
        denied = re.search(rf"(?:{learn_evidence._DENY_ROLE.pattern}|{learn_evidence._DISCLAIMER.pattern}"
                           rf"|{NEGATIVE})$", prefix, re.I)
        link = learn_evidence.ORDERED.sub("", gap, count=1).strip()
        # A single purpose may name a list of distinct labels. Pair actual
        # labels, never duplicate a lone purpose to fill a missing operand.
        if columns_first and len(right) == 1 and right[0][0] == "axis" and len(left) > 1:
            names = learn_evidence.ordered_labels(body[right[0][1].end():])
            if len(names) == len(set(names)) == len(left) and all(names):
                labels.update((i, name) for (i, _), name in zip(left, names))
                right = right * len(names)
        if (denied or not ordered or len(left) != len(right) or
                not (link.lower() in _COPULA or learn_evidence._MAP.fullmatch(link)
                     or learn_evidence._LINK.fullmatch(link))):
            raise ValueError("列与用途缺少可核验的逐项对应")
        columns, purposes = (left, right) if columns_first else (right, left)
        for (i, _), (kind, _) in zip(columns, purposes):
            if i in uses:
                raise ValueError("同一列位置有多组用途对应")
            # The entire declaration proves the order. A substring from one
            # field to its role can omit the other members of either list.
            uses[i] = kind, None
    return uses, labels


def _column_uses(body, visible, fields):
    """Attach explicit role nouns to occurrences, including genuine lists.

    A column already consumed by a predicate is unavailable here. A second
    occurrence of the same column remains available, even in this clause.
    """
    markers = list(_role_markers(visible, fields))
    direct = {}
    for kind, marker in markers:
        attached = []
        for i, field in enumerate(fields):
            if field.end() <= marker.start():
                gap = _after_column(body[field.end():marker.start()])
            elif marker.end() <= field.start():
                gap = body[marker.end():field.start()].strip()
            else:
                continue
            gap = _role_gap(gap)
            if not gap or gap.lower() in _COPULA:
                attached.append(i)
        if len(attached) == 1:
            direct[attached[0]] = kind, marker
    ordered, labels = _ordered_uses(body, fields, markers)
    direct.update(ordered)
    uses = dict(direct)
    for i, (kind, marker) in direct.items():
        if kind == "day" or marker is None:
            continue
        step = 1 if marker.end() <= fields[i].start() else -1
        j = i + step
        while 0 <= j < len(fields) and j not in direct:
            left, right = sorted((j, j-step))
            gap = _after_column(body[fields[left].end():fields[right].start()])
            if not _members(gap):
                break
            uses[j] = kind, marker
            j += step
    return uses, labels


def _listed(text):
    """Delimited literal list, requiring the matching end and every operand."""
    close = _OPEN[text[0]]
    values, offset = [], 1
    while True:
        offset += len(text[offset:]) - len(text[offset:].lstrip())
        value = VALUE.match(text[offset:])
        if not value:
            raise ValueError
        values.append(value[1][1:-1] if value[1] else value[2])
        offset += value.end()
        if sep := _MEMBERS.match(text, offset):
            offset = sep.end()
        elif end := re.match(r"\s*" + re.escape(close), text[offset:]):
            return values[0], tuple(values[1:]), offset+end.end()
        else:
            raise ValueError


def _record_heading(head):
    return _ROW_NOUN.search(head) and _QUALIFICATION.search(head)


def _record_scope(body, start, tests, dependent):
    """Attach a relative clause to its row subject before inspecting any plan.

    The noun alone is insufficient. Bind either an admission heading or an
    action and its record argument on the two sides of a located predicate.
    An aggregate's own qualified summand has a different subject.
    """
    left = body[:min(t.span[0] for t in tests)-start]
    right = body[max(t.span[1] for t in tests)-start:]
    if _record_heading(left) or _record_heading(right):
        return True
    if _ROW_NOUN.search(left) and (_ADMISSION.search(right) or _ADMISSION.search(left)):
        return True
    # A record *object* of the preceding reduction's action does not
    # introduce a new subject. A record heading or subject above still does.
    return bool(_ROW_NOUN.search(right) and (_ADMISSION.search(left) or _ADMISSION.search(right))
                and not (dependent or _REDUCTION.search(left + right)))


def _predicate_text(visible, explicit):
    """Shield reduction operators and the assignment of a term. Retain every
    original offset, including any dangling connector next to a summand.
    """
    text = _REDUCTION.sub(lambda m: " " * len(m[0]), visible)
    if explicit and (head := _HEAD.match(text)):
        end = head.end()
        text = text[:end] + re.sub(r"^(\s*)[=＝](?!=)", r"\1 ", text[end:])
    return text


def _sections(part, book):
    """A new input heading after an operand starts an independent obligation."""
    blocks = list(clauses(part.body))
    sequence = 0
    while sequence < len(blocks):
        block = blocks[sequence]
        sequence += 1
        # Commas in a quantified list are connectors. Never extend the list
        # into another heading, assertion or a different source authority.
        first = book.names.search(prose(block.group()))
        if first:
            listing = quantified(prose(block.group())[:first.start()])
            while sequence < len(blocks):
                next_block = blocks[sequence]
                more = prose(next_block.group()).lstrip(" \t(（")
                connected = continuation(prose(blocks[sequence-1].group()), more)
                if _HEAD.search(more) or not (connected or listing and book.names.match(more)):
                    break
                if (hasattr(book, "authority") and
                        book.authority(part.start+block.start(), part.start+next_block.end())["kind"] == "unknown"):
                    break
                sequence += 1
        body = part.body[block.start():blocks[sequence-1].end()]
        visible = prose(body)
        start = 0
        last = None
        for heading in _HEAD.finditer(visible):
            before = visible[start:heading.start()]
            if (last in ("left", "right") and heading.lastgroup == "population"
                    and _REDUCTION.search(before) and not book.fields(before)):
                # A sum still needs its operand. The population can name
                # its source without opening a new predicate.
                continue
            if last and last != heading.lastgroup and (
                    book.fields(before) or re.search(rf"{COUNT}|{SUM}|{CLEAR}", before, re.I)):
                end = re.sub(r"(?:且|同时|并且|以及|而|\band\b)\s*$", "", before, flags=re.I)
                yield block.start()+start, body[start:start+len(end)], ""
                start = heading.start()
            last = heading.lastgroup
        following = blocks[sequence][0] if sequence < len(blocks) else ""
        yield block.start()+start, body[start:], prose(following)


def _force(visible, following, previous, book=None, start=0):
    if hasattr(book, "authority"):
        status = book.authority(start, start + len(visible))
        if status["active"]:
            return "rule"
        # A binding requirement may govern documentation or column checks
        # without defining membership. Preserve that use in the audit.
        if status["kind"] == "rule" or status.get("purpose") == "domain":
            return status.get("purpose") or "reference"
        return status["kind"]
    # A bare trailing qualification applies to the preceding assertion. A
    # new historical example with its own operands never waives that assertion.
    if re.fullmatch(rf"\s*(?:以上|上述|此项|该条|这)?(?:仅|只)?(?:为|是|属)?(?:{NON_RULE})\s*", following, re.I):
        visible += following
    for key, pattern in (("retired", RETIRED), ("hypothesis", HYPOTHETICAL), ("history", HISTORICAL)):
        if re.search(pattern, visible, re.I):
            return key
    if re.search(CURRENT, visible, re.I):
        return "rule"
    if re.search(OBSERVED, visible, re.I) and not re.search(r"规定|必须|规则|\bmust\b", visible, re.I):
        return "observation"
    return previous


def anchors(book: Sources, *, links=None):
    """Extract exact data constraints plus softer, unbound restrictions.

    Track headings over fragments. Never carry a local numerator condition
    into another input, or a historical example into the present domain.
    """
    yield from _anchors(book, links, book.text)


def _anchors(book, links, narrative):
    # Source declarations may depend on review helpers. Resolve at use time,
    # retaining the legacy role cues when there is no declared owner.
    from . import learn_evidence
    declared_side = getattr(learn_evidence, "declared_side", None)

    uses = defaultdict(list)
    declarations = set()
    for target, source, name in predicate_links(book) if links is None else links:
        uses[target.start].append(target)
        declarations.add((source.start, name, target.field))
    heading, introduced = None, False
    for part in book.parts:
        if narrative is not book.text:
            part = replace(part, body=narrative[part.start:part.end])
        # A standalone input heading can introduce the immediately following
        # qualification. Do not carry the role across another assertion.
        role = heading if introduced or re.match(rf"\s*(?:{LIMIT}|{FILTER})", part.body, re.I) else None
        heading, introduced = None, False
        if not part.background and not part.choice and (head := _HEAD.match(part.body)):
            tail = part.body[head.end():].strip(" 　\t\r\n：:。；;.")
            if not tail or re.fullmatch(COUNT, tail, re.I):
                heading = head.lastgroup
                introduced = part.body.endswith(("：", ":"))
        elif (_active(book, part) and part.body.endswith(("：", ":")) and not part.fields
              and _record_heading(prose(part.body))):
            heading, introduced = "population", True
            continue
        force = _force(part.context, "", "rule") if part.context else "rule"
        alternate = bool(_ALTERNATIVE.search(part.body))
        summand = None
        for offset, body, following in _sections(part, book):
            visible = prose(body)
            a, b = part.start + offset, part.start + offset + len(body)
            previous = force
            force = _force(visible, following, previous, book, a)
            dependent = (summand is not None and previous == force
                         and re.fullmatch(r"\s*[,，]\s*", narrative[summand.end:a]))
            owner = summand.slot if dependent else None
            summand = None
            background = force not in ("rule", "unresolved")
            if background != (previous not in ("rule", "unresolved")):
                role = None  # An inactive heading cannot scope a new rule.
            local = roles(visible)
            explicit = next((k for k in INPUTS if k in local), None)
            if explicit or any(k in local for k in ("time", "roster", "identity", "unit", "scope")):
                role = explicit
            elif role == "population" and re.search(rf"{SUM}|{COUNT}", visible, re.I):
                # A new reduction is a component, not a continuation of the
                # population heading. Resolve only a unique input later.
                role = None
            fields = book.fields(visible)
            choice = bool(re.search(UNCERTAIN, visible, re.I) or _OPINION.search(visible) or _ATTRIBUTION.search(visible.strip())
                          or _ALTERNATIVE.search(visible.strip()) or alternate and (explicit or fields))
            choice |= force == "unresolved"
            # Mutual exclusion constrains competing explanations, not individual data rows.
            if _EXCLUSIVE.fullmatch(body) and not fields:
                yield Need("goal", "exclusive", a, b, choice=choice, background=background, force=force)
                continue
            assignment = _ASSIGNMENT.search(visible) and not _KEY.search(visible)
            axis = _AXIS.search(visible) and not explicit and not re.search(r"[<>=≠]|等于|排除|计入", visible)
            optional = not choice and OPTIONAL.match(body)
            period = re.search(r"(?<!\d)(?:19|20)\d{2}年", visible)

            def need(slot, kind, value="", op=""):
                return Need(slot, kind, a, b, value, op, choice, background, period.group() if period else "",
                            force="option" if choice and not background else force)

            if choice and (local or fields or re.search(rf"{MEASURE}|{FILTER}|{LIMIT}", body, re.I)):
                yield need(guess(body, book, role or "goal"), "unclear")
            if "unit" in local and (unit := UNIT.search(body)):
                raw = unit.group(1).removesuffix(".")
                if not re.search(UNCERTAIN, raw, re.I):
                    yield need("unit", "unit", normalized_unit(raw))
            elif re.search(r"百分(?:数|比)|以\s*[%％]\s*(?:表示|计)|\bpercent(?:age)?\b", visible, re.I):
                yield need("unit", "unit", "%")
            if re.search(RATIO, visible, re.I) or role == "right" or "right" in local:
                yield need("right", "ratio")
            if (period and explicit) or ("scope" in local and re.search(
                    r"\d{4}|开始|以前|之后|截至|仅限|\b(?:from|until)\b", body, re.I)):
                yield need("scope", "scope")
            if "roster" in local and not re.search(r"无需|没有|缺少|暂无", body):
                yield need("roster", "roster")
            grain = bool(fields and _GRAIN.search(body) and not explicit and not axis and not
                         re.search(r"[<>=≠]|等于|且|或者|计入|满足|仅限|只计", body))
            key_declared = ("identity" in local or grain) and not assignment
            side = declared_side(book, a, b) if declared_side and fields and (key_declared or "time" in local) else None
            roster = side == "roster" if side is not None else "roster" in local

            if not background and not choice:
                for use in _ACTION.finditer(visible):
                    if not book.fields(use["name"]) and not re.search(UNCERTAIN, use["name"], re.I) and (
                            use.start() != use.start("name") or explicit or fields or re.search(LIMIT, body)):
                        yield need(role or "condition", "named", use["name"])
            tests = [replace(n, slot=role+"."+n.field if role else n.slot, choice=choice,
                             background=background, force="option" if choice and not background else force)
                     for n in uses[a]]
            last_end = 0
            for match in book.names.finditer(visible):
                if match.start() < last_end:
                    continue
                field = match.group()
                suffix = body[match.end():]
                if not explicit and (head := _LABELLED.fullmatch(body[:match.start()])):
                    label = head["label"].strip(" “”‘’\"'")
                    if (a, label, field) in declarations or (part.start, label, field) in declarations:
                        # This operand was already indexed at its independent
                        # use. Retain its definition as a second citation.
                        continue
                if not explicit and not body[:match.start()].strip() and _TYPE.fullmatch(suffix):
                    continue
                if prior := _REVERSED.search(visible, last_end, match.start()):
                    tests.append(replace(need((role or "condition") + "." + field, "test", prior[1],
                                              _DIRECTION[prior[2]]), span=(a+prior.start(), a+match.end())))
                    last_end = match.end()
                op = OP.match(suffix)
                if not op:
                    continue
                operator = op.lastgroup
                tail = suffix[op.end():]
                # A copula linking columns to a semantic role is a binding
                # declaration. An explicit comparison or quoted value is not.
                if (op.group().strip().lower() in ("是", "为", "is") and _DECLARATION.fullmatch(tail)
                        and not re.search(LIMIT, body, re.I)):
                    continue
                if (assignment or axis or grain) and not explicit and op.group().strip() in ("属于", "是", "为"):
                    continue
                labelled = _LABEL.sub("", tail, count=1)
                if labelled and VALUE.match(labelled):
                    tail = labelled
                value = VALUE.match(tail)
                more = ()
                if operator in ("present", "is_null"):
                    raw, length = "", 0
                elif operator in ("eq", "ne") and tail[:1] in _OPEN:
                    try:
                        raw, more, length = _listed(tail)
                    except ValueError:
                        yield need((role or "condition") + "." + field, "structure", "枚举原值或括号不完整")
                        continue
                elif value:
                    verbal = op[0].strip().isalpha()
                    raw, length = _raw_value(value, book, verbal=verbal)
                    if operator in ("lt", "le", "gt", "ge") and not value.group(1):
                        raw = scalar(raw)
                    if not value[1] and (not raw or re.search(
                            rf"{UNCERTAIN}|{MEASURE}|{ROLES['identity']}|{ROLES['time']}", raw, re.I)):
                        continue
                    if re.match(r"""[#+@$'”’"「」]""", tail[length:]):
                        yield need((role or "condition") + "." + field, "structure", "比较值未能完整定位")
                        continue
                    if operator in ("eq", "ne"):
                        more, length = _enumerated(tail, length, book, verbal=verbal)
                else:
                    if explicit or re.search(r"[<>=≠≥≤]", op[0]):
                        yield need((role or "condition") + "." + field, "structure", "缺少可核验的完整比较值")
                    continue
                last_end = len(body) - len(tail) + length
                # A retrieval window may end in the middle of a bare code.
                # A prefix ending at that offset is not a verified literal.
                if a + last_end == part.end and VALUE.match(narrative, part.end):
                    yield need((role or "condition") + "." + field, "structure", "原值跨越了原文片段边界，未能完整定位")
                    continue
                tests.append(replace(need((role or "condition") + "." + field, "test", raw, operator),
                                     alternatives=more, span=(a+match.start(), a+last_end)))
            # Keep the complete occurrence list until predicate positions
            # and the separate column declarations have both been consumed.
            free = [m for m in book.names.finditer(visible)
                    if not any(t.span[0] <= a+m.start() < t.span[1] for t in tests)]
            try:
                attached, labels = _column_uses(body, visible, free)
                remaining = [i for i in range(len(free)) if i not in attached]
            except ValueError as error:
                yield need("roster" if roster else "identity", "structure", str(error))
                attached, remaining, labels = {}, [], {}
            kinds = {k for k, _ in attached.values()}
            if axis and "axis" not in kinds and len(remaining) == 1 and not key_declared:
                attached[remaining[0]] = "axis", None
            if key_declared and "key" not in kinds:
                for i in remaining:
                    attached[i] = "key", None
            if "time" in local and "identity" not in local and "day" not in kinds:
                candidates = [i for i in remaining if any(
                    "DATE" in str(t["columns"].get(free[i][0], "")).upper() for t in book.tables.values())]
                if len(candidates or remaining) == 1 and not re.search(r"[<>]=?", body):
                    attached[(candidates or remaining)[0]] = "day", None
            for i, (kind, marker) in sorted(attached.items()):
                col = free[i]
                if kind == "axis":
                    if (_RECORD.fullmatch(body) or re.search(r"不(?:作|用|按|是|需要)|可选", body)
                            or (i not in labels and not _AXIS_BINDING.search(visible))):
                        continue
                    slot = "axes." + col[0]
                elif kind == "key":
                    if not key_declared or optional or re.search(r"重复|不唯一|冲突|\bduplicate", body, re.I):
                        continue
                    slot = "roster" if roster else "identity"
                else:
                    slot = "roster" if roster else "time"
                item = replace(need(slot, kind, col[0]), span=(a+col.start(), a+col.end()))
                if i in labels:
                    item = replace(item, axis_label=labels[i])
                if marker and (tests or len(kinds) > 1 or _REDUCTION.search(visible)):
                    item = replace(item, start=a+min(marker.start(), col.start()),
                                   end=a+max(marker.end(), col.end()))
                yield item
            syntax = _predicate_text(visible, explicit)
            comparison = syntax if _REDUCTION.search(visible) and len(fields) == 1 else visible
            if not tests and re.search(r"[<>=≠≥≤]", comparison) and (role or re.search(LIMIT, visible, re.I)):
                yield need(role or "condition", "structure", "比较条件没有可唯一定位的列与原值")
            if tests and {"left", "right"} <= set(local) and "population" not in local:
                yield need("condition", "structure", "同时指向两个输入，须明确按共同总体还是分别限定输入")
            # The same clause can restrict the records and name the quantity
            # to sum. No reduction belongs to the population itself.
            reduction = next((side for side in ("left", "right") if side in local),
                             role if role in ("left", "right") else "goal")
            # A population mentioned as the source of a component's summand
            # does not own a dependent qualification. An independent row
            # subject or an explicit new heading still sets its own scope.
            inherited = role == "population" and not explicit and owner in ("left", "right")
            if tests and (not role or inherited):
                if _record_scope(visible, a, tests, dependent):
                    role = "population"
                elif inherited:
                    role = owner
                if role:
                    tests = [replace(t, slot=role + "." + t.field) for t in tests]
            tests, connective, error = assemble(sorted(tests, key=lambda n: n.span), syntax, a)
            if error:
                yield need(role or "condition", "structure", error)
            yield from tests
            if connective:
                yield replace(need(role or "condition", "connective", connective),
                              alternatives=tuple(dict.fromkeys(t.field for t in tests)), logic=tests[0].logic)
            projected = None
            for op, marker in [("sum", SUM), ("count", COUNT)]:
                if re.search(marker, visible, re.I):
                    used = [m for i, m in enumerate(free) if i not in attached]
                    if op == "sum" and len(used) == 1:
                        projected = used[0][0]
                    item = need(reduction, "input", projected if op == "sum" and projected else "", op)
                    if op == "sum" and projected:
                        item = replace(item, span=(a+used[0].start(), a+used[0].end()))
                        if not (choice or background or tests or {"left", "right"} <= set(local)):
                            summand = item
                    yield item
            limited = re.search(LIMIT, visible, re.I) or (
                explicit and (re.search(FILTER, visible, re.I)
                              or (role == "population" and any(f != projected for f in fields))))
            if limited and not tests and not re.search(CLEAR, body, re.I):
                if not explicit and not re.search(NEGATIVE, body, re.I):
                    if assignment or axis:
                        continue
                    # Scope the focus to a named projection only for a complete
                    # binding. A row predicate, value or extra condition remains.
                    if (not role and len(fields) == 1 and limited.start() == 0 and
                            not QUOTED.search(body) and not re.search(FILTER, visible, re.I)
                            and learn_evidence.projection_subject(book, visible[limited.end():].strip(), fields[0])):
                        continue
                if re.fullmatch(r"\s*(?:例外|限制|条件|exceptions?)\s*[:：]?\s*", body, re.I):
                    continue
                if not fields and not local and _PURPOSE.fullmatch(body):
                    continue
                # A schema declaration can explicitly say no ready-made
                # indicator column exists. This does not exempt a row exclusion.
                if (not explicit and not fields and re.fullmatch(r"\s*(?:不含|未含|没有|不提供)"
                        r"[^的且或，。]{1,18}(?:字段|列|标记|标志位)\s*", body)):
                    head = part.body[:offset]
                    if (book.fields(head) and _FIELD_DESCRIPTION.search(head)
                            and not re.search(r"记录|仅计|只计|计入|纳入|排除|筛选", head)):
                        yield need("types", "absent_column")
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
        str(v) in (need.value, *need.alternatives) or (type(v) is bool and literal_in(v, need.value)) for v in test["values"])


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
                if (item.start == prior.start or item.disjunct or prior.disjunct
                        or item.alternatives or prior.alternatives):
                    continue
                distinct = item.op == prior.op == "eq"
                inverted = item.value == prior.value and item.op == INVERSE.get(prior.op)
                if not (distinct or inverted):
                    continue
            elif item.kind == "input" and item.slot == "goal":
                continue
            yield prior, item
            break
        if not any((item.value, item.op, item.period) == (p.value, p.op, p.period) for p in group):
            group.append(item)


def _single(need):
    field, op, values = operand(need)
    return [[dict(field=field, op=op, values=list(values))]]


def _formula(need):
    return need.logic.groups() if need.logic else _single(need)


def _domain(name, book, proposal):
    fact = proposal.get("fact", {})
    schema = book.tables.get(fact.get("table"), {}).get("columns", {})
    if name in schema:
        kind = ("date" if name == fact.get("day") else "identity" if name in fact.get("keys", ())
                else proposal.get("types", {}).get(name))
        return predicates.domain(schema[name], kind)


def _compare(expected, actual, book, proposal):
    names = {a["field"] for expr in (expected, actual) for row in expr for a in row}
    try:
        domains = {name: _domain(name, book, proposal) for name in names}
    except Refusal:
        return "unproved"
    return relation(expected, actual, domains)


def _conjoin(expressions):
    """Compose independent statements. Never materialize an unbounded DNF."""
    rows = [[]]
    seen = set()
    for groups in expressions:
        if not groups:
            continue
        key = digest(groups)
        if key in seen:
            continue
        seen.add(key)
        if len(rows)*len(groups) > 32:
            return None
        rows = [a+b for a in rows for b in groups]
        if any(len(row) > 32 for row in rows):
            return None
    return rows if seen else []


def _same_calculation(one, other, book, proposal):
    for role in ("left", "right"):
        def reduction(rule):
            term = rule.get(role)
            return term and (term["op"], term.get("field"))
        if reduction(one) != reduction(other):
            return False
    return all(_compare(a, b, book, proposal) == "equal"
               for (_, a), (_, b) in zip(terms(one), terms(other)))


_DIFFERENCE = {
    "narrower": "候选收紧了计入条件，请核对多加的限制、合取和端点",
    "wider": "候选放宽了计入条件，请核对遗漏的限制、析取和例外",
    "different": "候选既多计又漏计，请核对原值、否定及各分支配对",
    "unknown": "计入集相同，但空值上的未知与否不一致",
    "unproved": "列类型、原值或组合规模使条件无法在三值语义下核验",
}


def matches(need, proposal, rule, book, basis):
    role, value = root(need.slot), need.value
    if need.kind == "named":
        return False
    if need.kind == "axis":
        axes = proposal.get("axes", {})
        return value in axes and (not need.axis_label or axes[value] == need.axis_label)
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
    if need.kind == "structure" or need.background:
        return False
    if need.kind in ("test", "connective"):
        expected = _formula(need)
        names = {a["field"] for branch in expected for a in branch}
        # A single clause can have independent siblings in this role. Compare
        # its projection here. Review.check also proves the whole role, with
        # no projection and no independent per-atom coverage shortcut.
        for path, expr in terms(rule):
            if not expr or not slot_match(need.slot, path):
                continue
            projected = [[a for a in branch if a["field"] in names] for branch in expr]
            if all(projected) and _compare(expected, projected, book, proposal) == "equal":
                return True
        return False
    # An unresolved restriction needs a separately located definition.
    # A field name, literal occurrence or basis pointer cannot supply one.
    return False


def report_matches(need, proposal, rule, book):
    """Can a *specific* reported fact be located in the independently checked rule?

    A conjunct with a sibling on the same field must occur in every branch.
    This is only an answer-to-claim link. It never proves the complete rule.
    """
    if matches(need, proposal, rule, book, {}):
        return True
    if need.kind != "test" or need.background or need.choice or need.period:
        return False
    expected = _formula(need)
    if len(expected) != 1 or len(expected[0]) != 1:
        return False
    return any(expr and slot_match(need.slot, role) and all(
        any(atom["field"] == need.field and _compare(expected, [[atom]], book, proposal) == "equal"
            for atom in branch) for branch in expr) for role, expr in terms(rule))


class Review:
    """Recoverable source conflicts and a per-variant audit of grounded claims."""

    def __init__(self, book, memory):
        self.book = book
        self.memory = memory
        links = [(use, source, name) for use, source, name in predicate_links(book)
                 if not memory.unusable(book.reference(source)) and not memory.unusable(use.cite(book))
                 and not memory.superseded(use)]
        # An ordinal may also be a name for an input. The decision ledger
        # locates the exact selector used against the original display.
        # Shield only those characters, retaining any attached qualification.
        narrative = book.text
        for answer in memory.answer_parts():
            selector = answer.get("selector")
            if answer["state"] == "decision" and selector and book.read(selector):
                a, b, _ = selector
                narrative = narrative[:a] + " " * (b-a) + narrative[b:]
        self.needs = list(_anchors(book, links, narrative))
        # Reverse checks must not re-introduce an inactive role by searching
        # the unfiltered document after its predicates have been excluded.
        active = [part for paragraph in book.parts for part in _statements(book, paragraph)
                  if _active(book, part) and not memory.unusable(book.reference(part))]
        self.support_text = "\n".join(narrative[p.start:p.end] for p in active)
        # A column may be both a filter and a measure, but a filter's operand
        # alone does not identify a separate value to sum.
        covered = {n.span[0] for n in self.needs if n.kind == "test" and n.span}
        self.filter_only = {n.field for n in self.needs if n.kind == "test" and not n.background}
        for p in active:
            for occurrence in book.names.finditer(prose(narrative[p.start:p.end])):
                if p.start + occurrence.start() not in covered:
                    self.filter_only.discard(occurrence[0])
        self.gaps = []
        self.claims = []
        self.restricted = []
        self.exempt = set()
        self.conflicts = []
        self.lookups = []
        self.groups = list(exclusive_groups(self.needs))
        self.mapped = {}
        for target, declaration, name in links:
            for need in self.needs:
                if need.kind == "test" and need.span == target.span:
                    self.mapped[need] = book.reference(declaration)
                if need.kind == "named" and need.start == target.start and need.value == name:
                    self.exempt.add(need)
        # A label must be both required here and defined for this field.
        codes = defaultdict(dict)
        for part, field, name, raw in declared_codes(book):
            if not memory.unusable(book.reference(part)):
                codes[field, name][raw] = part
        for n in list(self.needs):
            if n.kind != "restriction" or n.background or n.choice or not n.field:
                continue
            body = n.text(book)
            for (field, name), values in codes.items():
                if field == n.field and len(values) == 1 and name in body:
                    raw, source = next(iter(values.items()))
                    start = n.start+body.index(name)
                    use = replace(n, kind="test", value=name, op="ne" if n.op else "eq",
                                  span=(start, start+len(name)), negated=bool(n.op))
                    self.bind_code(use, source, raw)

    def bind_code(self, use, source, actual):
        # Replace the symbolic operand, not other occurrences, conditions or operators.
        for i, n in enumerate(self.needs):
            if n.start != use.start or n.slot != use.slot:
                continue
            if n.kind == "restriction":
                self.exempt.add(n)
            if n.kind == "test" and n.value == use.value and n.op == use.op and not n.alternatives:
                target = replace(n, value=actual)
                self.needs[i] = target
                break
        else:
            target = replace(use, value=actual)
            self.needs.append(target)
        self.mapped[target] = self.book.reference(source)

    @property
    def operative(self):
        """Occurrence set for this attempt, after decisions, exclusions and corrections."""
        return tuple(need for need in self.needs if need not in self.exempt)

    def supports_rule(self, need, rule):
        # A resolved question stops being an obligation. Its original
        # occurrence can still justify precisely the selected execution.
        return need not in self.exempt or (need.choice and self.memory.selected(need.slot, rule))

    def _source_disputes(self, live, questions):
        """Intersect document links with the occurrences still operative this turn.

        A conflict persists on the original after an interview. Only its
        remaining endpoints participate here, never the superseded option.
        An ambiguous edit, by contrast, has one unresolved target with
        several possible antecedents, not a vote per pair of sentences.
        """
        if not hasattr(self.book, "disposition"):
            return set()
        current = {tuple(n.cite(self.book)): n for n in (*live, *questions)
                   if n.kind == "test" and n.span and n.logic and len(n.logic.atoms) == 1}
        grouped = set()
        for pointer, need in current.items():
            if pointer in grouped:
                continue
            info = self.book.disposition(*pointer[:2])
            peers = [tuple(p) for p in info["conflicts"] if tuple(p) in current
                     and current[tuple(p)].slot == need.slot]
            if not peers:
                continue
            if info["kind"] == "unresolved":
                members = sorted({pointer, *peers})
                grouped.update(members)
                self.memory.issue(need.slot, "decision", refs=members,
                                  reason="修订与原条件无法唯一对应，请核对原件位置及适用范围。")
                self.conflicts.extend(current[p] for p in members)
            elif info["active"]:
                for other in peers:
                    if pointer < other and not current[other].choice:
                        self._conflict(need, current[other])
        return grouped

    def _conflict(self, first, second):
        pair = first.slot, first.start, first.end, second.start, second.end
        if pair not in self._reported:
            self._reported.add(pair)
            self.conflicts.extend((first, second))
            self.memory.conflict(first.slot, first.cite(self.book), second.cite(self.book))

    def discover(self, aside):
        # "Background" is a limited use of evidence, not deletion. Strong
        # current declarations cannot be waived by supplying a plausible reason.
        live, questions = [], []
        self._reported = set()
        # Descriptive measurements are not normative alternatives, even
        # when the sample lies exactly on a selected comparison boundary.
        grouped = {n.start: items[0].slot for _, items in self.groups for n in items}
        observations = []
        for answer in self.memory.answer_parts():
            if answer["state"] not in ("fact", "lead", "reported"):
                continue
            pointer = answer["ref"]
            text = self.book.read(pointer)
            if (re.search(rf"{OBSERVED}|观察|本批数据", text, re.I)
                    and not re.search(r"应当|应按|必须|规范|约定|规定|条款|规则|口径|定义|\b(?:rule|policy|shall|must)\b", text, re.I)):
                observations.append(pointer)
        for need in self.needs:
            loc = need.cite(self.book)
            if need.kind == "exclusive":
                continue
            if need.kind == "absent_column":
                force, why = "schema", "列清单描述，不作为资格依据"
            elif self.memory.unusable(loc):
                force, why = "unusable", "答复未覆盖该项，不作为业务决定"
            elif (need.kind in ("test", "input", "connective", "restriction", "structure")
                  and any(a < need.end and need.start < b for a, b, _ in observations)):
                force, why = "observation", "样本观察，不作为业务规则"
            elif self.memory.superseded(need):
                force, why = "superseded", "该位置有范围相同的修订，旧说法仅作历史依据"
            elif need.background:
                force = need.force
                why = next((reason for span, reason in aside if span[0] <= need.start and need.end <= span[1]),
                           "非现行规范，仅保留原文依据")
            else:
                if need.kind == "unclear" or need.choice:
                    questions.append(need)
                else:
                    live.append(need)
                continue
            self.exempt.add(need)
            record = {"slot": need.slot, "ref": loc, "force": force, "why": why}
            if need.kind == "test":
                record["condition"] = need.occurrence(self.book)
            self.restricted.append(record)
        ambiguous = self._source_disputes(live, questions)
        for need in questions:
            loc = need.cite(self.book)
            if tuple(loc) not in ambiguous:
                self.memory.ambiguity(grouped.get(need.start, need.slot), loc)
        # Keep the original checks for units, days, reductions and predicates
        # outside the set of independently located document links.
        for x, y in conflict_pairs(live):
            self._conflict(x, y)
        self.conflicts = list(dict.fromkeys(self.conflicts))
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
                        prior = self.memory.answer_for(issue)
                        self.conflicts.append(need)
                        if prior:
                            self.memory.conflict(need.slot, prior["ref"], need.cite(self.book))
                        else:
                            self.gap(0, need.slot, "原决定与答复事项无法对应", need.cite(self.book))

    def gap(self, index, slot, message, loc, kind="support"):
        item = {"variant": index, "slot": slot, "problem": message, "ref": loc, "kind": kind}
        if item not in self.gaps:
            self.gaps.append(item)

    def class_name(self, need):
        if match := _ELIGIBILITY.search(need.text(self.book)):
            return match[1].strip()

    def defined_by(self, need):
        """Find an independently located definition of a named eligibility class."""
        if need.kind != "restriction" or need.field or need.op:
            return None
        name = self.class_name(need)
        if not name:
            return None
        name = re.escape(name)
        definitions = [n for n in self.needs if n.kind == "test" and not n.choice and n not in self.exempt
                       and not n.background and slot_match(need.slot, n.slot) and re.search(
                           rf"(?:才(?:是|算作|算|视作|视为)?\s*{name}(?:$|的|[。；])|^{name}(?:要求|定义为|指))",
                           n.text(self.book))]
        return definitions[0] if len({n.start for n in definitions}) == 1 else None

    def unresolved_class(self, question, *, proposed=True):
        """Link a business question to a required class with no authoritative criterion."""
        missing = [g for g in self.gaps if g["kind"] == "restriction" and "." not in g["slot"]]
        if not proposed:
            # Without a proposed rule the question alone is not a gap.
            # Anchor it to a required but undefined category in the source.
            missing = [{"slot": n.slot, "ref": n.cite(self.book)} for n in self.needs
                       if n.kind == "restriction" and not n.field and not n.op
                       and n not in self.exempt and not n.background and not n.choice
                       and self.class_name(n) and self.class_name(n) in question
                       and not self.defined_by(n)]
        if not missing:
            return
        slot = missing[0]["slot"]
        if any(g not in missing and not (g["kind"] == "support" and slot_match(g["slot"], slot))
               for g in self.gaps):
            return
        refs = {tuple(g["ref"]) for g in missing}
        if len(refs) != 1:
            return
        loc = next(iter(refs))
        text = self.book.read(loc)
        category = _ELIGIBILITY.search(text)
        if not category:
            return
        name = category[1].strip()
        choices = [n for n in self.needs if n not in self.exempt and n.choice and n.kind == "test"
                   and slot_match(n.slot, slot)]
        if any(n.kind == "test" and not n.choice and n not in self.exempt
               and slot_match(n.slot, slot) and name in n.text(self.book) for n in self.needs):
            return
        # Both relevance and the need for a policy decision must be supported
        # by independent sources. A mere column mention is not a question.
        policy = any(not part.background and re.search(
            r"有权|无权|须由|需由|决定权|裁定|裁决|签发|尚无|未定|尚未|未给出|未附|无正式|没有正式|待确认",
            part.body) for paragraph in self.book.parts for part in _statements(self.book, paragraph))
        fields = {n.field for n in choices}
        cue = guess(question, self.book, "")
        if cue and not slot_match(slot, cue) and root(cue) in INPUTS:
            return
        if not policy or not (name in question or fields.intersection(self.book.fields(question)) or
                              len(choices) >= 2 and re.search(r"选择|采用|选哪|还是|依据哪", question)):
            return
        if any(g not in missing for g in self.gaps) and (
                name not in question or self.book.fields(question) or re.search(r"[0-9<>≥≤=]", question)):
            return
        if not re.search(r"哪|还是|如何|怎样|标准|准则|依据|界定|定义|认定|选择|采用|判定|是否|应按|应取|判据|什么|为何|何者", question):
            return
        return (choices[0].slot if len(fields) == 1 else slot), list(loc)

    def pending_policy(self, question):
        """Do not infer interview eligibility from a syntactically valid question.

        A statement with no executable criterion can name a required class
        while explicitly leaving its definition undecided. This is distinct
        from dropping a binding, operator, exception, or an available value.
        """
        slot = guess(question, self.book, "")
        if not slot or not self.gaps or not re.search(r"资格|口径|定义|裁决|认定|应否|规范|规则|policy", question, re.I):
            return False
        if any(g["kind"] != "restriction" or "." in g["slot"] or not slot_match(g["slot"], slot)
               for g in self.gaps):
            return False
        current = [n for n in self.needs if n not in self.exempt and slot_match(n.slot, slot)]
        if any(n.kind in ("test", "connective") or n.kind == "restriction" and n.field for n in current):
            return False
        return any(n.choice and re.search(r"未定|尚未|未决|待确认|待裁决|尚无定论|未明确|待定|undecided",
                                         n.text(self.book), re.I) for n in current)

    def _quote_at(self, i, quote, position):
        if (not isinstance(position, (list, tuple)) or len(position) != 2
                or any(type(x) is not int for x in position)
                or not 0 <= position[0] < position[1] <= len(self.book.text)):
            raise agent.Repair(f"候选 {i+1} 的原文区间无效。")
        lo, hi = position
        loc = ref(self.book.text, lo, hi)
        actual = self.book.text[lo:hi]
        if actual != quote:
            # The legacy validator can supply a whitespace-normalized first
            # match. It never certified another occurrence of that spelling.
            if " ".join(actual.split()) != " ".join(quote.split()) or self.book.cite(quote)[:2] != [lo, hi]:
                self.gap(i, "goal", "原文位置已失效", loc)
        return loc

    def check(self, answer, basis):
        prop, locations = answer["proposal"], answer.get("locations")
        if locations is not None and len(locations) != len(prop["variants"]):
            raise agent.Repair("候选与原文区间未逐一对应。")
        seen = []
        for i, rule in enumerate(prop["variants"]):
            loc = (self.book.cite(rule["quote"]) if locations is None
                   else self._quote_at(i, rule["quote"], locations[i]))
            impact = facets(prop, rule)
            # Name, meaning and quote cannot create distinct alternatives.
            if any(_same_calculation(rule, earlier, self.book, prop) for earlier in seen):
                self.gap(i, "goal", "调整措辞或次序没有形成新的计算解释", loc)
            seen.append(rule)
            refs = defaultdict(list)
            uses = defaultdict(list)
            for need in self.needs:
                if need.background or need in self.exempt or need.kind in ("unclear", "exclusive", "test", "connective"):
                    continue
                if linked := self.defined_by(need):
                    uses[linked.start].append(need)
                    continue
                linked = self.memory.named_boundary(need)
                if linked and matches(linked, prop, rule, self.book, basis):
                    refs[linked.slot].extend((linked.cite(self.book), need.cite(self.book)))
                elif matches(need, prop, rule, self.book, basis):
                    refs[need.slot].append(need.cite(self.book))
                elif need not in self.conflicts and (not need.choice or need.kind == "structure"):
                    self.gap(i, need.slot, {
                        "scope": "当前表达式不能证明适用期，应明确限用或待定",
                        "axis": "分类、分组或维度列未纳入 axes",
                        "named": "限定条件未定位独立定义，需补充该称谓与实际条件的对应",
                        "key": "身份键未逐项对应", "day": "时间角色不同", "ratio": "遗漏分母",
                        "unit": "单位不同", "input": "聚合方式或输入列不同", "roster": "缺少独立应报依据",
                        "structure": need.value,
                    }.get(need.kind, "限制、取值、否定或所在输入未对应"), need.cite(self.book), need.kind)
            corrections = []
            occurrences = self.conditions(i, prop, rule, loc, basis, refs, uses, corrections)
            for marker, options in self.groups:
                if any(n in self.exempt for n in options):
                    continue
                matches_option = [n for n in options if matches(n, prop, rule, self.book, basis)]
                if len(matches_option) != 1:
                    self.gap(i, options[0].slot, "互斥提议须恰好符合一项。按原句核对各列与原值，不得合并或用释义替换原值",
                             marker.cite(self.book), "exclusive")
            for slot in {n.slot for n in self.conflicts}:
                if slot not in refs and not any(k == slot for k, _ in candidates(rule)):
                    self.gap(i, slot, "存在冲突，不能从所有解释中略去该位置", loc)
            self.forward(i, prop, rule, loc, basis, refs)
            self.claims.append({"effect": digest(impact), "quote": loc, "conditions": occurrences,
                                "support": {k: v[:6] for k, v in refs.items()}})
            if corrections:
                self.claims[-1]["corrections"] = corrections
        return self.gaps

    def forward(self, i, prop, rule, loc, basis, refs):
        body = self.book.read(loc)
        informative = (self.book.fields(body) or re.search(rf"{MEASURE}|{LIMIT}|{FILTER}", body, re.I)
                       or roles(body) or mentions(body, prop["name"]) or self.memory.decision_at(loc))
        in_scope = [n for n in self.needs if n.start < loc[1] and n.end > loc[0]]
        stale = bool(in_scope) and all(n.background for n in in_scope)
        if hasattr(self.book, "authority"):
            status = self.book.authority(*loc[:2])
            stale |= not status["active"] and status["kind"] not in ("unresolved", "unknown")
        elif not in_scope:
            stale = bool(re.search(NON_RULE, prose(body), re.I))
        if not informative or self.memory.unusable(loc) or stale:
            self.gap(i, "goal", "引文不能支持本次业务主张", loc)
        if prop["unit"] and not refs.get("unit") and not mentions(self.support_text, prop["unit"]) and not (
                prop["unit"] == "%" and re.search(RATIO, self.support_text, re.I)):
            self.gap(i, "unit", "单位缺乏业务依据", loc)
        if rule.get("right") and not any(r == "right" for r in refs) and not re.search(
                rf"{RATIO}|{ROLES['right']}|[%％/]", prose(self.support_text), re.I):
            self.gap(i, "right", "原文未定位分母或比率依据", loc)
        for side in ("left", "right"):
            term = rule.get(side)
            if not term or not term.get("field"):
                continue
            field = term["field"]
            if field in self.filter_only:
                self.gap(i, side, "筛选列缺少独立的求和对象依据。", loc)
            elif not mentions(self.support_text, field) and side not in basis and not re.search(SUM, body, re.I):
                self.gap(i, side, "求和列未与原文对应，请用 basis 补充原句", loc)
            elif side in basis:
                refs[side].append(basis[side])

    def selections(self, alternatives, actual, prop):
        """Resolve independent alternatives locally, then prove their conjunction as a whole.

        One input may have several questions. Disjoint decisions have independent
        source spans and field sets; explicit mutual exclusions remain a single
        choice. No search over combinations, no authority from trial populations.
        """
        grouped = defaultdict(list)
        exclusive = {n.start: marker.start for marker, options in self.groups for n in options}
        for part in alternatives:
            _, needs = part
            start = needs[0].start
            grouped[exclusive.get(start, start)].append(part)
        legacy = [[part] for part in alternatives]
        if len(legacy) <= 1:
            legacy.append([])
        if len(grouped) < 2 or any(n in self.conflicts for _, ns in alternatives for n in ns):
            return legacy
        # The edit guard's operator families distinguish a lower from an
        # upper bound without splitting two alternatives for the same bound.
        from .learn_claim_guard import family
        fields = Counter(f for group in grouped.values() for f in {n.field for _, ns in group for n in ns})

        def coordinate(name, op):
            return name, family(op) if fields[name] > 1 else ""

        sets = [{coordinate(n.field, n.op) for _, ns in group for n in ns} for group in grouped.values()]
        if sum(map(len, sets)) != len(set.union(*sets)):
            # A shared operand could be a contrast between two explanations.
            # Do not grant a conjunction merely from co-occurrence.
            return legacy
        selected = []
        for group, names in zip(grouped.values(), sets):
            projection = [[a for a in row if coordinate(a["field"], a["op"]) in names] for row in actual]
            if not any(projection) and len(group) == 1:
                continue
            compatible = [part for part in group if projection and all(projection)
                          and _compare(part[0], projection, self.book, prop) == "equal"]
            if len(compatible) != 1:
                return []
            selected.extend(compatible)
        return [selected]

    def revised_occurrences(self, i):
        """Join an authorized edit to one original operand, before DNF expansion.

        The old citation determines where, the answer determines what. Neither
        a model's replacement nor a matching column can choose the target.
        """
        from .learn_claim_guard import exact_atom
        origins, replacements = {}, {}
        for answer in self.memory.answer_parts():
            edit = answer.get("edit") or {}
            if answer["state"] != "correction" or not edit.get("prior"):
                continue
            slot, pointer = edit["path"], answer.get("basis", answer["ref"])
            tests = [n for n in self.needs if n.kind == "test" and n.span and not n.background
                     and slot_match(n.slot, slot) and n.field == slot.partition(".")[2]]
            old = [n for n in tests if n.end <= pointer[0] and n in self.exempt and n not in replacements
                   and any(exact_atom(t, n) for t in edit["prior"]) and self.memory.superseded(n)]
            new = [n for n in tests if pointer[0] <= n.span[0] and n.span[1] <= pointer[1]]
            if not old:
                continue  # An inherited version may have no new textual occurrence.
            if len(old) != 1 or len(new) != 1 or new[0].choice:
                self.gap(i, slot, "局部修订无法唯一定位原条件与替代条件", pointer, "structure")
                continue
            original = origins.get(old[0], old[0])
            origins[new[0]] = original
            replacements[original] = new[0]
        return replacements, origins

    def inherited_expression(self, i, role, mandatory):
        """A published quote can be shorter than its approved expression.

        Only a recorded substitution with a unique old position may rely on
        that expression. Never fill a missing argument from the new proposal.
        """
        base = self.memory.base
        if not base or not mandatory:
            return
        groups = [row.copy() for row in dict(terms(base["rule"]))[role]]
        for _, needs in mandatory:
            if len(needs) != 1:
                return
            need, = needs
            edits = []
            for answer in self.memory.answer_parts():
                edit = answer.get("edit") or {}
                a, b, _ = answer.get("basis", answer["ref"])
                if (answer["state"] == "correction" and edit.get("path") == role + "." + need.field
                        and len(edit.get("prior", ())) == 1 and need.span and a <= need.span[0] and need.span[1] <= b):
                    edits.append(edit)
            if len(edits) != 1:
                return
            key = atom_key(edits[0]["prior"][0])
            targets = [(row, j) for row in groups for j, atom in enumerate(row) if atom_key(atom) == key]
            if len(targets) != 1:
                self.gap(i, need.slot, "无法在已批准版本唯一定位修订条件", need.cite(self.book), "structure")
                return
            (row, j), = targets
            row[j] = _single(need)[0][0]
        return groups

    def decided_occurrences(self):
        """Join a scoped assertion to a single original operand and its reply.

        Two affirmations of different operands can both be mandatory. The
        binding comes from the interview, not their shared column or operator.
        An explicit predicate in the corresponding reply is supporting evidence
        for the original, not another free-standing predicate on a new input.
        """
        from .learn_claims import signature
        decisions, echoed = {}, set()
        for item in self.memory.issues:
            if item["state"] != "decided" or len(item.get("support") or ()) != 1:
                continue
            answer = self.memory.answer_for(item)
            if not answer or answer["state"] != "decision" or not answer.get("assertion"):
                continue
            if not self.memory.interview(item) or item["interview"] != answer.get("interview"):
                continue
            source = self.memory.locate(item["support"][0])
            basis = answer.get("basis")
            if (not source or source not in self.needs or source.background or not source.choice
                    or source.kind != "test" or source in self.exempt or source in self.conflicts
                    or root(source.slot) not in INPUTS or answer["applies"] != [source.slot]
                    or signature(source) != answer["assertion"] or not basis or not self.book.read(basis)
                    or not (source.end <= answer["ref"][0] <= basis[0] < basis[1] <= answer["ref"][1])):
                continue
            located = [n for n in self.needs if n.kind == "test" and n.span
                       and basis[0] <= n.span[0] and n.span[1] <= basis[1]]
            if len(located) != 1:
                continue
            reply, = located
            if (reply.choice or reply.background or reply in self.exempt or reply in echoed
                    or reply.field != source.field or root(reply.slot) not in ("condition", root(source.slot))
                    or signature(replace(reply, slot=source.slot)) != answer["assertion"]
                    or any(n.logic and len(n.logic.atoms) > 1 for n in (reply, source))):
                continue
            decisions[source] = basis
            echoed.add(reply)
        return decisions, echoed

    def conditions(self, i, prop, rule, loc, basis, refs, uses, corrections):
        """A proof per role, once for each variant, on the entire expression."""
        per_role = defaultdict(lambda: defaultdict(list))
        replacements, consumed = self.revised_occurrences(i)
        decisions, echoed = self.decided_occurrences()
        consumed = set(consumed) | echoed
        applied = {}
        for source in self.needs:
            if source.kind != "test" or source.background or source in consumed:
                continue
            n = replacements.get(source, source)
            # Selected, now superseded alternatives retain their documentary
            # support only for the decision which actually picked them.
            if not self.supports_rule(n, rule):
                continue
            if source in replacements:
                new = n
                n = replace(n, index=source.index, path=source.path, branch=source.branch, disjunct=source.disjunct)
                applied[n] = source, new
            roles_here = {root(u.slot) for u in uses[source.start]} or {root(source.slot)}
            for role in sorted(roles_here):
                if role == "condition":
                    if rule.get("right"):
                        if not n.choice:
                            self.gap(i, n.slot, "未能定位条件属于总体、分子还是分母", n.cite(self.book), "role")
                        continue
                    role = "left"
                # Several alternatives in one question are distinct proposals.
                optional = (n.choice or n in self.conflicts) and source not in decisions
                key = (source.start, source.logic or source.span, optional)
                per_role[role][key].append(n)

        occurrences = []
        for role, actual in terms(rule):
            mandatory, alternatives = [], []
            for (_, logic, optional), needs in per_role[role].items():
                if isinstance(logic, Formula):
                    indexed = {n.index: operand(n) for n in needs}
                    if len(indexed) != len(logic.atoms) and len(logic.branches) > 1:
                        self.gap(i, needs[0].slot, "分支中的部分依据失效，需核对剩余条件范围",
                                 needs[0].cite(self.book), "structure")
                        continue
                    rows = logic.groups(indexed)
                else:
                    rows = _formula(needs[0])
                (alternatives if optional else mandatory).append((rows, needs))

            if not (mandatory or alternatives):
                base = getattr(self.memory, "base", None)
                if base:
                    prior = dict(terms(base["rule"]))[role]
                    if prior:
                        if _compare(prior, actual, self.book, prop) != "equal":
                            self.gap(i, role, "本次没有该输入的新依据，须保留已核准的条件结构", loc, "logic")
                        else:
                            self.ground(i, role, actual, prop, [], uses, loc, basis, prior)
                        continue
                for group in actual:
                    for test in group:
                        slot = role + "." + test["field"]
                        if self.memory.inherited(slot, test):
                            continue
                        self.gap(i, slot, "此位置没有现行条件依据，不能从别处借用原值或运算", loc)
                        if (test["values"] and any(n.kind == "restriction" and n not in self.exempt
                                                  and slot_match(n.slot, slot) for n in self.needs)
                                and not any(n.kind == "test" and slot_match(n.slot, slot) for n in self.needs)):
                            self.lookups.append((slot, loc))
                continue

            inherited = None
            if not alternatives and not any(n in applied for _, ns in mandatory for n in ns):
                inherited = self.inherited_expression(i, role, mandatory)
            change = "unproved"
            for option in self.selections(alternatives, actual, prop):
                parts = mandatory + option
                expected = inherited or _conjoin(groups for groups, _ in parts)
                change = "unproved" if expected is None else _compare(expected, actual, self.book, prop)
                if change == "equal":
                    break
            else:
                needed = [n for _, needs in mandatory or alternatives for n in needs]
                present = {a["field"] for branch in actual for a in branch}
                n = next((n for n in needed if n.field not in present), needed[0])
                slot = role + "." + n.field
                message = _DIFFERENCE[change]
                extra = sorted(present - {n.field for _, ns in mandatory+alternatives for n in ns})
                if extra:
                    slot = role + "." + extra[0]
                    message += "，新增列在该位置没有依据"
                elif n.field not in present:
                    message += "，缺少此列的原文限制"
                self.gap(i, slot, message, n.cite(self.book), "support" if not mandatory else "logic")
                continue

            required = [n for _, needs in parts for n in needs]
            for n in required:
                slot = role + "." + n.field
                citation = n.cite(self.book)
                refs[n.slot].append(citation)
                if n in decisions:
                    refs[n.slot].append(decisions[n])
                if slot != n.slot:
                    refs[slot].append(citation)
                if n in self.mapped:
                    refs[slot].append(self.mapped[n])
                refs[slot].extend(u.cite(self.book) for u in uses[n.start] if root(u.slot) == role)
                occurrences.append(n.occurrence(self.book, slot))
                if n in applied:
                    prior, updated = applied[n]
                    corrections.append(dict(prior=prior.occurrence(self.book, slot),
                                            source=updated.occurrence(self.book, slot)))
            self.ground(i, role, actual, prop, required, uses, loc, basis, expected)
        return occurrences

    def ground(self, i, role, actual, prop, required, uses, loc, basis, expected):
        """Keep provenance separate from equality. Absorption is not a license
        to insert unsupported columns or constants into the executable rule.
        """
        by_field = defaultdict(list)
        for n in required:
            by_field[n.field].append(n)
        for key, linked in basis.items():
            if root(key) != role:
                continue
            name = key.partition(".")[2]
            evidence = []
            for n in by_field[name] if name else required:
                evidence.append(n.span or (n.start, n.end))
                if n in self.mapped:
                    evidence.append(self.mapped[n][:2])
                evidence.extend((u.start, u.end) for u in uses[n.start] if root(u.slot) == role)
            if not name:
                evidence.extend((n.start, n.end) for n in self.needs if n.kind == "input" and n not in self.exempt
                                and n.slot in (role, "goal"))
                if not evidence:
                    continue  # a reduction may cite a source even without a condition
            # An optional field citation must contain the located operand.
            # Mere overlap could endorse a prefix, even on a different code.
            cited = (any(linked[0] <= a and b <= linked[1] for a, b in evidence) if name
                     else any(a < linked[1] and linked[0] < b for a, b in evidence))
            if name and hasattr(self.book, "authority"):
                status = self.book.authority(*linked[:2])
                cited &= bool(status["basis"]) and all(
                    self.book.authority(*pointer[:2])["kind"] in ("rule", "unresolved")
                    for pointer in status["basis"])
            if self.memory.unusable(linked) or not cited:
                self.gap(i, key, "补充引文没有指向本位置的适用依据", linked)
        source = defaultdict(list)
        for row in expected:
            for test in row:
                source[test["field"]].append(test)
        domains = {name: _domain(name, self.book, prop) for name in source}
        rewrites = []

        def values(field, literals):
            spec = domains[field]
            return {spec.read(v, literal=True) if spec else str(v) for v in literals}

        # Pair each value with its own operator before considering rewrites.
        # Merely finding the same scalar somewhere on this field is not proof.
        known = defaultdict(set)
        for field, tests in source.items():
            for test in tests:
                op = {"in": "eq", "not_in": "ne"}.get(test["op"], test["op"])
                known[field, op].update(values(field, test["values"]))
        for branch in actual:
            for atom in branch:
                field = atom["field"]
                slot = role + "." + field
                if not source[field]:
                    self.gap(i, slot, "候选使用了没有独立依据的列", loc)
                    continue
                op = {"in": "eq", "not_in": "ne"}.get(atom["op"], atom["op"])
                wanted = values(field, atom["values"])
                if (field, op) in known and wanted <= known[field, op]:
                    continue
                spec = domains[field]
                if spec and spec.kind in ("date", "boolean") and any(
                        relation([[t]], [[atom]], domains) == "equal" for t in source[field]):
                    continue
                if wanted <= set().union(*(v for (f, _), v in known.items() if f == field)):
                    rewrites.append(atom)
                else:
                    self.gap(i, slot, "原值与该位置列出的比较值不符", loc)
        if rewrites and (extra := unsupported(actual, rewrites, domains)):
            self.gap(i, role + "." + extra["field"], "该运算既无逐项依据，也未证明是等义改写所需", loc)
