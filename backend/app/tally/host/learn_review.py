"""Bidirectional checks between independent text anchors and executable occurrences.

No inferred rule is executed here. Ambiguous text is an obligation, never a
default. A catalog match proves a column exists, not what it means.
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, replace

from ..contracts import digest
from ..tsm.predicates import INVERSE
from .learn_sources import (
    CHOICE, HISTORICAL, LIMIT, MISSING, NEGATIVE, ROLES, Sources, mentions, related, roles, root,
)

SLOTS = frozenset((*ROLES, "goal", "name", "types", "condition"))
INPUTS = ("population", "left", "right")
SUM = r"求和|加总|合计|累加|累计(?!次数|个数|条数)|\bsum\b"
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
OP = re.compile(r"\s*(?:严格(?=[<>大高低小]))?(?:" + "|".join(f"(?P<{k}>{v})" for k, v in COMPARISONS.items()) + r")\s*", re.I)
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
    alternatives: tuple[str, ...] = ()
    disjunct: bool = False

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


_LABEL = re.compile(r"^(?:(?:编[码号]|代码|字面值|枚举值|code|value)(?:\s*[:：]\s*|\s+|(?=[“‘\"'])))", re.I)
_DECLARATION = re.compile(
    r"(?:本表的?|该表的?|独立的?|逐日的?|联合的?|组合的?|复合的?|唯一的?|共同的?|统计的?|对应的?)*"
    r"(?:应报(?:依据|表|清单|名册)|控制清单|业务键|标识(?:列|符)?|键(?:列)?|主键|身份|业务日|业务日期|日期列|分组列|分类列|分析轴|维度|分区)\s*$")


_DISJUNCTION = re.compile(r"或者?|以及其中之一|\bor\b", re.I)
_CONNECTOR = re.compile(r"同时|并且|且|以及|并|与|\band\b|或者?|\bor\b", re.I)
_LIST_SEP = re.compile(r"\s*(?:、|或者?|\bor\b)\s*", re.I)


def _raw_value(value):
    if value.group(1):
        return value.group(1), value.end()
    word = re.split(r"时|则|并且|且|才|或|以及|除外|的(?:记录|对象)|不计|计入", value.group(2))[0].removesuffix(".")
    # An unquoted adjectival value may qualify a noun. Preserve quoted
    # identifiers literally, including those containing the same particle.
    if "的" in word:
        head, _, noun = word.partition("的")
        if head and noun:
            word = head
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


def _enumerated(tail, start, columns):
    """A value list is scoped to one atom. Never treat the next predicate as another literal."""
    offset = start
    values = []
    while sep := _LIST_SEP.match(tail, offset):
        right = tail[sep.end():]
        if not (literal := VALUE.match(right)):
            break
        value, length = _raw_value(literal)
        if (not value or not literal.group(1) and
                (re.match(r"同时|还须|且|并且|以及", right) or value in columns or OP.match(right[length:]) or re.search(UNCERTAIN, value, re.I))):
            break
        values.append(value)
        offset = sep.end() + length
    return tuple(values), offset


def _joined(tests, spans, body):
    """Only conjunctions/disjunctions *between predicates* govern branch coverage."""
    operators = []
    for left, right in zip(spans, spans[1:]):
        words = _CONNECTOR.findall(body[left[1]:right[0]])
        operators.append(words[-1] if words else "")
    disjunction = any(_DISJUNCTION.fullmatch(op) for op in operators)
    if disjunction:
        tests = [replace(t, disjunct=True) for t in tests]
    return tests, ("any" if disjunction else "all") if any(operators) else ""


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
_CLAUSE = re.compile(r"[^，,。；;！？?\n]+")
_PREFIX = re.compile(
    r"^\s*(?:栏|列|字段)?(?:中|内)?\s*(?:以|前缀为)\s*"
    r'''(?:[“‘"'](?P<literal>[^”’"']{1,36})[”’"']|(?P<name>\S{1,36}?))'''
    r"\s*(?:开头|起始|打头)(?=.*(?:完整|唯一|那个|原值))")
_LABELLED = re.compile(r"^(?:其中|这里|所谓)?(?P<label>.{1,32}?)(?:指的是|对应|指|是|为|[：:])\s*(?:在|该)?$")


def code_references(book):
    """Index explicit prefix definitions, then join them to independent occurrences.

    Only a complete profile with one matching code may resolve an alias.
    A profile cannot invent a business predicate.
    """
    definitions = defaultdict(dict)
    clauses = []
    for part in book.parts:
        role = None
        for block in _CLAUSE.finditer(part.body):
            body = block.group()
            local = roles(body)
            if local:
                role = next((k for k in INPUTS if k in local), None)
            if (re.search(rf"{HISTORICAL}|{CHOICE}|可能|猜测|建议|认为|比如", body, re.I)
                    or part.background and not re.search("当前|现行|本次|现在", body)):
                continue
            for name in book.names.finditer(body):
                field = name.group()
                key = _LABELLED.fullmatch(body[:name.start()])
                spec = _PREFIX.match(body[name.end():]) if key else None
                if not spec:
                    clauses.append((part, role or "condition", block, name))
                    continue
                label = key["label"].strip(" “”“‘’\"'")
                if not label or label.endswith(("不", "并非", "不是", "不应", "不得")):
                    continue
                prefix = spec["literal"] or _PUNCTUATION.get(spec["name"], spec["name"])
                definitions[field].setdefault(label, []).append((part, prefix))
    for part, role, block, name in clauses:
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
    for part in book.parts:
        if part.background or part.choice:
            continue
        for clause in _CLAUSE.finditer(part.body):
            statement = _RECORD.fullmatch(clause.group())
            if not statement or re.search(rf"{HISTORICAL}|{UNCERTAIN}|建议|猜测|可能|不应", clause.group()):
                continue
            m = VALUE.fullmatch(statement["value"])
            if not m or not m[1] and re.search(r"且|或|的|才|则", m[2]):
                continue
            term = statement["term"].strip()
            fields = book.fields(term)
            if len(fields) == 1 and fields[0] != term:
                yield part, fields[0], term, m[1] or m[2]


def predicate_links(book):
    """Link explicit name → field/literal declarations to scoped conditions.

    Keep the name on each independent use. An unmapped negative
    qualification remains a gap, never an inferred boolean.
    """
    declarations = defaultdict(list)
    uses = []
    for part in book.parts:
        if part.background:
            continue
        role = None
        for block in _CLAUSE.finditer(part.body):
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
                                           value.group(1) or value.group(2)))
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
                yield (Need(role + "." + field, "test", part.start + block.start(),
                            part.start + block.end(), raw, op), source, use["name"])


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


def anchors(book: Sources):
    """Extract exact data constraints plus softer, unbound restrictions.

    Track headings over fragments. Never carry a local numerator condition
    into another input, or a historical example into the present domain.
    """
    for part in book.parts:
        role = None
        historical = False
        alternate = bool(_ALTERNATIVE.search(part.body))
        for block in re.finditer(r"[^，,。；;\n！？?]+", part.body):
            body = block.group()
            local = roles(body)
            explicit = next((k for k in INPUTS if k in local), None)
            if explicit or any(k in local for k in ("time", "roster", "identity", "unit", "scope")):
                role = explicit
            fields = book.fields(body)
            a, b = part.start + block.start(), part.start + block.end()
            choice = bool(re.search(UNCERTAIN, body, re.I) or _OPINION.search(body) or _ATTRIBUTION.search(body.strip())
                          or _ALTERNATIVE.search(body.strip()) or alternate and (explicit or fields))
            # Mutual exclusion constrains competing explanations, not individual data rows.
            if _EXCLUSIVE.fullmatch(body) and not fields:
                yield Need("goal", "exclusive", a, b, choice=choice, background=historical)
                continue
            assignment = _ASSIGNMENT.search(body) and not _KEY.search(body)
            axis = _AXIS.search(body) and not explicit and not re.search(r"[<>=≠]|等于|排除|计入", body)
            # A subsequent note cannot retroactively waive an earlier clause.
            if re.search(HISTORICAL, body, re.I):
                historical = True
            elif re.search(r"当前|现行|新规|本次|现在|应按|正式规定|\bcurrent\b", body, re.I):
                historical = False
            background = historical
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
            if (axis and fields and len(fields) == 1 and not _RECORD.fullmatch(body) and not re.search(r"不(?:作|用|按|是|需要)|可选", body)
                    and re.search(r"分组|分析轴|维度|切分|分层|按.+分类|分区|group by|dimension", body, re.I)):
                yield need("axes." + fields[0], "axis", fields[0])
            grain = bool(fields and _GRAIN.search(body) and not explicit and not axis and not
                         re.search(r"[<>=≠]|等于|且|或者|计入|满足|仅限|只计", body))
            key_declared = ("identity" in local or grain) and not assignment
            if key_declared and fields and not optional and not re.search(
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

            if not background and not choice:
                for use in _ACTION.finditer(body):
                    if not book.fields(use["name"]) and not re.search(UNCERTAIN, use["name"], re.I) and (
                            use.start() != use.start("name") or explicit or fields or re.search(LIMIT, body)):
                        yield need(role or "condition", "named", use["name"])
            matches = list(book.names.finditer(body))
            tests, spans = [], []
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
                if operator in ("present", "is_null"):
                    raw = ""
                elif value:
                    raw, used = _raw_value(value)
                    if operator in ("lt", "le", "gt", "ge") and not value.group(1):
                        raw = scalar(raw)
                    if not raw or (not value.group(1) and re.search(
                            rf"{UNCERTAIN}|{MEASURE}|{ROLES['identity']}|{ROLES['time']}", raw, re.I)):
                        continue
                else:
                    continue
                length = 0 if operator in ("present", "is_null") else used
                more = ()
                if operator in ("eq", "ne"):
                    more, length = _enumerated(tail, length, book.columns)
                # An explicit negation of a predicate applies to that
                # occurrence. It does not change the entire population.
                before = body[matches[i-1].end() if i else 0:match.start()]
                if re.search(NEGATIVE, before, re.I) or re.search(
                        r"^\s*(?:时|的记录)?(?:除外|不计|排除)", tail[length:]):
                    operator = INVERSE[operator]
                spans.append((match.start(), len(body) - len(tail) + length))
                tests.append(replace(need((role or "condition") + "." + field, "test", raw, operator),
                                     alternatives=more))
            tests, connective = _joined(tests, spans, body)
            yield from tests
            if connective:
                yield replace(need(role or "condition", "connective", connective),
                              alternatives=tuple(dict.fromkeys(t.field for t in tests)))
            if role != "population":
                for op, marker in [("sum", SUM), ("count", COUNT)]:
                    if re.search(marker, body, re.I):
                        used = [c for c in fields if c not in {t.field for t in tests}]
                        yield need(role or "goal", "input", used[0] if op == "sum" and len(used) == 1 else "", op)
            limited = re.search(LIMIT, body, re.I) or (
                explicit and (re.search(FILTER, body, re.I) or (role == "population" and fields)))
            if limited and not tests and not re.search(CLEAR, body, re.I):
                if not explicit and (assignment or axis) and not re.search(NEGATIVE, body, re.I):
                    continue
                if re.fullmatch(r"\s*(?:例外|限制|条件|exceptions?)\s*[:：]?\s*", body, re.I):
                    continue
                if not fields and not local and _PURPOSE.fullmatch(body):
                    continue
                # A schema declaration can explicitly say no ready-made
                # indicator column exists. This does not exempt a row exclusion.
                if (not explicit and not fields and re.fullmatch(r"\s*(?:不含|未含|没有|不提供)"
                        r"[^的且或，。]{1,18}(?:字段|列|标记|标志位)\s*", body)):
                    head = part.body[:block.start()]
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
    if need.kind == "named":
        return False
    if need.kind == "axis":
        return value in proposal.get("axes", {})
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
        disjoint = need.disjunct
        for path, expr in terms(rule):
            if not expr or not slot_match(need.slot, path):
                continue
            if need.alternatives:
                expected = {need.value, *need.alternatives}
                accepted = ("in", "eq") if need.op == "eq" else ("not_in", "ne")
                # An OR of branches may implement an enumeration. Within a
                # branch all positive predicates intersect, while exclusions
                # accumulate. A conjunction of distinct equalities is empty.
                subsets = []
                for branch in expr:
                    clauses = [{str(v) for v in t["values"]} for t in branch
                               if t["field"] == need.field and t["op"] in accepted]
                    combine = set.intersection if need.op == "eq" else set.union
                    subsets.append(combine(*clauses) if clauses else set())
                if (set.union(*subsets) == expected and (disjoint or all(subsets))
                        and (need.op == "eq" or all(values == expected for values in subsets))):
                    return True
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
        names = set(need.alternatives or book.fields(body))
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
        self.groups = list(exclusive_groups(self.needs))
        self.mapped = {}
        for target, declaration, name in predicate_links(book):
            link = book.reference(declaration)
            if memory.unusable(link) or memory.unusable(target.cite(book)) or memory.superseded(target):
                continue
            self.needs.append(target)
            self.mapped[target] = link
            for need in self.needs:
                if (need.kind == "named" and need.start == target.start and need.value == name):
                    self.exempt.add(need)

    def bind_code(self, use, source, actual):
        # Replace the symbolic operand, not other occurrences, conditions or operators.
        target = replace(use, value=actual)
        self.needs = [n for n in self.needs if not (
            n.start == use.start and n.field == use.field and n.kind == "test" and n.value == use.value
            and n.op == use.op and not n.alternatives)]
        self.needs.append(target)
        self.mapped[target] = self.book.reference(source)

    def discover(self, aside):
        # "Background" is a limited use of evidence, not deletion. Strong
        # current declarations cannot be waived by supplying a plausible reason.
        live = []
        # Descriptive measurements are not normative alternatives, even
        # when the sample lies exactly on a selected comparison boundary.
        grouped = {n.start: items[0].slot for _, items in self.groups for n in items}
        observations = []
        for answer in self.memory.answers:
            if answer["state"] not in ("fact", "lead", "reported"):
                continue
            pointer = answer["ref"]
            text = self.book.read(pointer)
            if (re.search(r"样本|抽样|实测|观测|观察|实际数据|单条记录|本批数据|\b(?:sample|observed|measured)\b", text, re.I)
                    and not re.search(r"应当|应按|必须|规范|约定|规定|条款|规则|口径|定义|\b(?:rule|policy|shall|must)\b", text, re.I)):
                observations.append(pointer)
        for need in self.needs:
            loc = need.cite(self.book)
            why = next((reason for span, reason in aside if span[0] <= need.start and need.end <= span[1]), "")
            if need.kind == "absent_column":
                self.exempt.add(need)
                self.restricted.append({"slot": need.slot, "ref": loc, "why": "列清单描述，不作为资格依据"})
                continue
            if need.kind == "exclusive":
                continue
            if self.memory.unusable(loc):
                self.exempt.add(need)
                self.restricted.append({"slot": need.slot, "ref": loc, "why": "答复未覆盖该项，不作为业务决定"})
            elif (need.kind in ("test", "input", "connective", "restriction")
                  and any(a < need.end and need.start < b for a, b, _ in observations)):
                self.exempt.add(need)
                self.restricted.append({"slot": need.slot, "ref": loc, "why": "样本观察，不作为业务规则"})
            elif self.memory.superseded(need):
                self.exempt.add(need)
                self.restricted.append({"slot": need.slot, "ref": loc, "why": "该位置有范围相同的修订，旧说法仅作历史依据"})
            elif need.background or (why and any(
                    span[0] <= need.start and need.end <= span[1] and re.search(HISTORICAL, self.book.read(span), re.I)
                    and not need.field and not need.op for span, _ in aside)):
                self.exempt.add(need)
                self.restricted.append({"slot": need.slot, "ref": loc, "why": why or "示例或历史说法，未用作当前规范"})
            elif need.kind == "unclear" or need.choice:
                self.memory.ambiguity(grouped.get(need.start, need.slot), loc)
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
        return definitions[0] if len(definitions) == 1 else None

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
            part.body) for part in self.book.parts)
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
                if need in self.exempt or need.kind in ("unclear", "exclusive"):
                    continue
                linked = self.memory.named_boundary(need) or self.defined_by(need)
                if linked and matches(linked, prop, rule, self.book, basis):
                    refs[linked.slot].extend((linked.cite(self.book), need.cite(self.book)))
                elif matches(need, prop, rule, self.book, basis):
                    refs[need.slot].append(need.cite(self.book))
                    if need in self.mapped:
                        refs[need.slot].append(self.mapped[need])
                elif need not in self.conflicts and not need.choice:
                    self.gap(i, need.slot, {
                        "scope": "当前表达式不能证明适用期，应明确限用或待定",
                        "axis": "分类、分组或维度列未纳入 axes",
                        "named": "限定条件未定位独立定义，需补充该称谓与实际条件的对应",
                        "key": "身份键未逐项对应", "day": "时间角色不同", "ratio": "遗漏分母",
                        "unit": "单位不同", "input": "聚合方式或输入列不同", "roster": "缺少独立应报依据",
                        "connective": "条件的合取或析取未保留",
                    }.get(need.kind, "限制、取值、否定或所在输入未对应"), need.cite(self.book), need.kind)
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
                if any(n.kind == "test" and n not in self.exempt and slot_match(n.slot, slot)
                       and n.value == str(value) and n.op in ("lt", "le", "gt", "ge") and n.op == test["op"]
                       and n.cite(self.book) in refs.get(n.slot, ()) for n in self.needs):
                    continue
                mapping = [n for n in self.mapped if slot_match(n.slot, slot) and covers(test, n)
                           and n.value == value and matches(n, prop, rule, self.book, basis)]
                if mapping:
                    refs[slot].extend(self.mapped[n] for n in mapping)
                    continue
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
                    if part.background and not any(
                            not n.background and n not in self.exempt and n.kind == "test" and
                            part.start <= n.start < part.end and slot_match(n.slot, slot) and covers(test, n)
                            for n in self.needs):
                        # A model's basis pointer cannot promote historical behavior.
                        continue
                    anchor = self.book.reference(part)
                    if self.memory.unusable(anchor):
                        continue
                    bindings = [n for n in self.needs if n.kind == "test" and str(value) in (n.value, *n.alternatives)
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
