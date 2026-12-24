"""从当前问题提取单个闭区间和时间分组。today 由调用方按本轮的业务时区固定。

窗口决定取哪些记录，粒度决定这些记录是否需要再按时间分组。total 表示整窗一行。
多维分组只提取窗口，多期比较交给分析流程。
"""
from __future__ import annotations

import calendar
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta


@dataclass(frozen=True)
class Period:
    start: date | None = None
    end: date | None = None
    grain: str | None = None
    reason: str = ""
    options: tuple[str, ...] = ()


_DAY = timedelta(days=1)
_WEEKDAYS = "一二三四五六日"
_DAY_OFFSETS = {"今天": 0, "今日": 0, "昨天": 1, "昨日": 1, "前天": 2, "前日": 2}
_YEAR_OFFSETS = {"今年": 0, "本年": 0, "去年": 1, "上年": 1, "前年": 2}
_GRAINS = {"小时": "hour", "天": "day", "日": "day", "周": "week", "星期": "week", "礼拜": "week",
           "月": "month", "季度": "quarter", "季": "quarter", "年": "year"}
_LABELS = {"hour": "按小时", "day": "按天", "week": "按周", "month": "按月",
           "quarter": "按季度", "year": "按年", "total": "整个区间合计"}
_UNIT = re.compile(r"小时|天|日(?!期)|周(?!期|[一二三四五六日天])|(?:星期|礼拜)(?![一二三四五六日天])|月|季度?|年")
_GROUP = re.compile(rf"(?:按|每[一1]?|逐|分|各)(?:个)?(?:自然)?({_UNIT.pattern})|({_UNIT.pattern})(?:度)?(?:粒度|维度|趋势|走势|为单位)")
_TOTAL = re.compile(r"合计|总计|汇总|总[\u4e00-\u9fff]{0,6}[数量额值]|累计|一共|总共|多少")
_COMPARISON = re.compile(r"同比|环比|同期|对比|相比|比较|比[去本昨今上前这]|较[去本昨今上前这]|涨跌|增幅|增长率")
_UNTIL = re.compile(r"截[至止]到?$")
_VAGUE = re.compile(r"最近(?!的?(?:(?:\d+|[一两三几])[次笔条个]|可用|有数|更新|日期))|近期|这段时间|这阵子|近几[天日周月]")
_COUNT = r"(?:\d+|[一二两三四五六七八九十]+)"
_NUMBER = r"(?:\d{1,2}|[一二三四五六七八九十]{1,3})"
# The day suffix is optional at a phrase boundary. Never consume a prefix of an object code.
_DAY_END = r"(?:[日号]|(?<=\d)(?=$|[的到至~?,。!、()\ufffc-]))"
_WITHOUT_YEAR = re.compile(
    r"(?<![\d一二三四五六七八九十])(?:(?:1[0-2]|0?[1-9]|十[一二]?|[一二三四五六七八九])月(?!\d)"
    r"|第?[1-4一二三四]季度?|[上下]半年)"
)
_OTHER_GROUP = re.compile(
    r"各(?!自|是|有|为|多少|占)|每(?:一|1)?(?:个|家|条|位|种|款|间)|按(?!时|期|约|需|揭)|"
    r"分(?:维度|门店|店铺|网点|地区|区域|大区|城市|省|市|渠道|商品|产品|品类|品牌|类别|行业|"
    r"业务|部门|团队|客户|用户|平台|仓库|站点|班次|公司|支行|工厂|车间|产线)"
)
_DERIVED = re.compile(
    r"平均|均值|(?:小时|[日天周月季年人店单客])均|中位数|分位数|"
    r"最[高低多少大小好差]|峰值|谷值|排名|排行|名次|排序|排第|哪(?:一|个)?(?:天|日|周|月|季|年|小时)|"
    rf"前{_COUNT}(?:名|位|家|款|个|种)|top\d+", re.I,
)

# 先认最长的说法。尤其「近一周」不是「上周」，「上周一共」也不是「上周一」。
_TOKEN = re.compile(
    rf"(?P<rolling>(?:最近|近|过去|前|(?<![\d一二两三四五六七八九十])(?={_COUNT}个?完整))(?P<count>{_COUNT})个?"
    r"(?P<complete>完整的?)?(?P<natural>自然)?(?P<unit>天|日|周(?!期)|星期|礼拜|月|季度))"
    r"|(?P<day>今天|今日|昨天|昨日|前天|前日)"
    r"|(?P<week>(?:上上|上|本|这)个?(?:自然)?(?:周|星期|礼拜))"
    r"(?!期)(?P<weekday>一(?!共|整周)|[二三四五六天末]|日(?!均|趋势|走势|活(?!动)))?"
    rf"|(?P<relative>上上|上|本|这)个?(?:自然)?(?P<kind>月|季度?)(?:(?P<relative_day>{_NUMBER}){_DAY_END})?"
    r"|(?P<year>(?<!\d)\d{4}年|今年|本年|去年|上年|前年)"
    rf"(?:(?P<month>{_NUMBER})月(?:(?P<dom>{_NUMBER}){_DAY_END})?|第?(?P<quarter>{_NUMBER})季度?|(?P<half>[上下])半年)?"
    r"|(?<!\d)(?P<iso>\d{4}[-/]\d{1,2}(?:[-/]\d{1,2})?)(?!\d)"
    rf"|(?<![\d一二三四五六七八九十至到~-])(?P<month_only>{_NUMBER})月(?P<day_only>{_NUMBER}){_DAY_END}"
    rf"|(?<=[至到~-])(?:(?P<short_month>{_NUMBER})月(?:(?P<short_day>{_NUMBER}){_DAY_END})?"
    rf"|第?(?P<short_quarter>{_NUMBER})季度?|(?P<short_half>[上下])半年"
    rf"|(?P<short_dom>{_NUMBER})[日号]|(?:周|星期|礼拜)(?P<short_weekday>[一二三四五六日天]))"
)


def _number(raw: str) -> int:
    if raw.isdigit():
        return int(raw)
    tens, sep, ones = raw.replace("两", "二").partition("十")
    digits = "零一二三四五六七八九"
    if len(tens) > 1 or len(ones) > 1:
        raise ValueError
    if not sep:
        return digits.index(tens)
    return digits.index(tens or "一") * 10 + digits.index(ones or "零")


def _month_start(day: date, offset: int = 0) -> date:
    year, month = divmod(day.year * 12 + day.month - 1 + offset, 12)
    return date(year, month + 1, 1)


def _span(m: re.Match[str], today: date, first: date | None = None, *, through: date | None = None) -> tuple[date, date]:
    """一个时间词的起止日。区间右侧省略的年、月或周从左端取得。"""
    if m["day"]:
        day = today - _DAY * _DAY_OFFSETS[m["day"]]
        return day, day
    if m["rolling"]:
        n = _number(m["count"])
        if n <= 0:
            raise ValueError
        complete = m["complete"] or m["rolling"].startswith("前") or (m["natural"] and m["unit"] not in ("天", "日"))
        if through is not None:
            # 「截至昨天的七个完整日」包含昨天。按完整周、月回退时同理，周日和月末可计入。
            today = through + _DAY if complete and through < today else through
        if m["unit"] in ("天", "日"):
            end = today - _DAY if complete else today
            return end - _DAY * (n - 1), end
        if m["unit"] in ("月", "季度"):
            size = 1 if m["unit"] == "月" else 3
            if complete:
                current = _month_start(today, -((today.month - 1) % size))
                return _month_start(current, -n * size), current - _DAY
            prev = _month_start(today, -n * size)
            return prev.replace(day=min(today.day, calendar.monthrange(prev.year, prev.month)[1])) + _DAY, today
        if complete:
            monday = today - timedelta(days=today.weekday())
            return monday - timedelta(weeks=n), monday - _DAY
        return today - _DAY * (7 * n - 1), today
    if m["week"] or m["short_weekday"]:
        anchor = first if first and m["short_weekday"] else today
        monday = anchor - _DAY * anchor.weekday()
        start = monday - timedelta(weeks=(m["week"] or "").count("上"))
        weekday = m["weekday"] or m["short_weekday"]
        if weekday == "末":
            return start + _DAY * 5, start + _DAY * 6
        if weekday:
            day = start + _DAY * _WEEKDAYS.index(weekday.replace("天", "日"))
            return day, day
        return start, min(start + _DAY * 6, today)
    if m["relative"]:
        size = 1 if m["kind"] == "月" else 3
        start = _month_start(today, -((today.month - 1) % size) - size * m["relative"].count("上"))
        if m["relative_day"]:
            day = start.replace(day=_number(m["relative_day"]))
            return day, day
        return start, min(_month_start(start, size) - _DAY, today)
    if m["month_only"] or (not first and m["short_month"] and m["short_day"]):
        # An isolated month/day is the most recent occurrence as of the business day.
        # A month or quarter alone still requires an explicit choice of year.
        month = _number(m["month_only"] or m["short_month"])
        dom = _number(m["day_only"] or m["short_day"])
        year = today.year - ((month, dom) > (today.month, today.day))
        day = date(year, month, dom)
        return day, day
    if m["iso"]:
        year, month, *days = map(int, re.split("[-/]", m["iso"]))
        day = days[0] if days else None
    elif m["year"] or m["short_quarter"] or m["short_half"]:
        term = m["year"]
        if term:
            year = today.year - _YEAR_OFFSETS[term] if term in _YEAR_OFFSETS else int(term[:-1])
        elif first:
            year = first.year
        else:
            raise ValueError
        quarter, half = m["quarter"] or m["short_quarter"], m["half"] or m["short_half"]
        if quarter or half:
            size, index = (3, _number(quarter)) if quarter else (6, 1 if half == "上" else 2)
            month = 1 + (index - 1) * size
            if not term and first and month < first.month:
                year += 1
            start = date(year, month, 1)
            return start, _month_start(start, size) - _DAY
        if not m["month"]:
            return date(year, 1, 1), today if term in ("本年", "今年") else date(year, 12, 31)
        month, day = _number(m["month"]), _number(m["dom"]) if m["dom"] else None
    else:
        if first is None:
            raise ValueError
        month = _number(m["short_month"]) if m["short_month"] else first.month
        year = first.year + (month < first.month)
        day = _number(m["short_day"] or m["short_dom"]) if m["short_day"] or m["short_dom"] else None
    start = date(year, month, day if day is not None else 1)
    return start, start if day is not None else start.replace(day=calendar.monthrange(year, month)[1])


def _label(start: date, end: date) -> str:
    return start.isoformat() if start == end else f"{start.isoformat()}至{end.isoformat()}"


def _normalize(question: str) -> str:
    # 保留相邻数字的词界，避免业务对象编号被拼进日期。
    text = unicodedata.normalize("NFKC", question)
    text = re.sub(r"(?<![〇零一二三四五六七八九])([一二][〇零一二三四五六七八九]{3})(?=年)",
                  lambda m: m[1].translate(str.maketrans("〇零一二三四五六七八九", "00123456789")), text)
    text = re.sub(rf"(?<=\d)\s+(?=\d|{_NUMBER}月)", ",", text)
    text = re.sub(r"\s+", "", text)
    # 先处理口语分组，避免将「上周一天一天看」误读成只查周一。
    text = re.sub(r"一(天|周|个月|个季度|年)一\1(?=看|列|统计|算|查|分|展|汇|地|$)", r"按\1", text)
    text = text.replace("合起来", "合计")
    text = re.sub(rf"(最近|近|过去|前)完整的?({_COUNT})个?(?=(?:自然)?(?:周|星期|礼拜|日|天|月|季度))",
                  r"\1\2个完整", text)
    text = re.sub("[—–]+", "-", text)
    text = re.sub(r"(?<!\d)(\d{4})年?[-/]?(?=[QqHh]\d)", r"\1年", text)
    text = re.sub(r"(?<![\da-zA-Z_])[Qq](\d+)(?:季度?)?", r"第\1季度", text)
    text = re.sub(r"(?<![\da-zA-Z_])[Hh]([12])(?!\d)", lambda m: "上半年" if m[1] == "1" else "下半年", text)
    text = re.sub(rf"(\d{{4}}年{_NUMBER})(?=[-~到至]{_NUMBER}月)", r"\1月", text)
    text = re.sub(r"(周[一二三四五六日天][至到~-])(?=[一二三四五六日天])", r"\1周", text)
    text = re.sub(r"至今(?!天|日|年)|到现在|截至目前(?:为止)?", "至今天", text)
    text = re.sub(r"不(?:包含|含|包括|算)今[天日]", "截至昨天", text)
    text = re.sub(r"(?:包含|含|包括)今[天日]", "", text)
    return re.sub(r"(?:不要|无需|不用|不需要|不|别)(?:再)?(?:按|分|逐)(?:自然)?(?:天|日|周|月|季|年|小时)", "", text)


def _groups(text: str) -> list[str]:
    groups = list(dict.fromkeys(_GRAINS[m[1] or m[2]] for m in _GROUP.finditer(text)))
    if len(groups) == 1 and _TOTAL.search(text) and re.search(r"还是|或者|只要(?:一个)?总|只看总", text):
        groups.append("total")
    return groups


def _multi_period(text: str) -> bool:
    if _COMPARISON.search(text):
        return True
    # 「占 Q1 总额的比重」只给出了分母的期间，分子可能还在上一问。
    # 「上周线上订单占比」则可直接用这个指标的单一窗口。
    for match in re.finditer(r"占(?:了|到)?|在(?=.+(?:占比|比重))", text):
        if _TOKEN.match(text, match.end()) or _WITHOUT_YEAR.match(text, match.end()):
            return True
    return False


def _ask_grain(groups: list[str], start: date | None, end: date | None) -> Period:
    return Period(start, end, reason="你希望按什么时间粒度统计？", options=tuple(_LABELS[g] for g in groups))


def grouping_conflict(question: str, start: date | None = None, end: date | None = None) -> Period | None:
    """确认日期后补问原问题里仍未确定的粒度，保留用户刚选好的起止日。"""
    text = _normalize(question)
    groups = _groups(text)
    if len(groups) < 2 or _multi_period(text):
        return None
    return _ask_grain(groups, start, end)


def resolve_period(question: str, today: date) -> Period:
    """识别明确的时间约束。未表达时间或单一窗口不足以表示时，保留原问题。"""
    text = _normalize(question)
    if _multi_period(text):
        return Period()
    groups = _groups(text)
    # 「各门店合计」「按地区统计总额」也会有合计字样，不能要求只有一行。
    rest_text = re.sub(r"按(?:我有权限的|已授权的|确认的|已发布的)?(?:标准指标|标准口径|指标口径)", "", _GROUP.sub("", text))
    # 「平均每天有多少」需要先按天取数再求均值，逐日结果本身不能替代最终答案。
    simple = not _OTHER_GROUP.search(rest_text) and not _DERIVED.search(text)
    grain = groups[0] if len(groups) == 1 and simple else None

    def resolved(start: date | None = None, end: date | None = None) -> Period:
        if len(groups) > 1:
            return _ask_grain(groups, start, end)
        return Period(start, end, grain)

    if text in ("合计", "总计", _LABELS["total"]):
        return Period(grain="total")
    if not groups and simple and _TOTAL.search(text) and not re.search(r"趋势|走势|明细|分布", text):
        grain = "total"
    matches = list(_TOKEN.finditer(text))
    if not matches:
        if _VAGUE.search(text) and not re.search(r"为什么|如何|怎么|能否|是否|无法", text):
            return Period(grain=grain, reason="你想看哪段时间的数据？", options=("近7天", "上周", "本月至今"))
        if part := _WITHOUT_YEAR.search(text):
            return Period(grain=grain, reason="请确认要统计哪一年的数据。",
                          options=tuple(f"{y}年{part[0]}" for y in (today.year, today.year - 1)))
        return resolved()
    try:
        if re.search(r"年[QqHh]\d", text):
            raise ValueError
        first, *rest = matches
        start, end = _span(first, today)
        until = _UNTIL.search(text[:first.start()]) or text[:first.start()].endswith("至")
        if not rest:
            if until:
                starts = dict.fromkeys((_month_start(end), date(end.year, 1, 1), end - _DAY * 6))
                return Period(end=end, grain=grain, reason="从哪一天开始统计？",
                              options=tuple(_label(day, end) for day in starts))
            if text[:first.start()].endswith(("从", "自")) or re.match(
                r"开始|以来|起(?:算)?|[至到](?:$|[,。?])", text[first.end():]
            ):
                return Period(start=start, grain=grain, reason="统计到哪一天？",
                              options=(_label(start, today),) if start <= today else ())
        elif len(rest) == 1:
            last = rest[0]
            join = text[first.end():last.start()]
            other = _span(last, today, start)
            if first["rolling"] and (_UNTIL.search(join) or join.endswith(("至", "到"))):
                start, end = _span(first, today, through=other[1])
            elif until:
                if last["rolling"]:
                    start, end = _span(last, today, through=end)
                else:
                    start, end = other[0], min(end, other[1])
            elif re.fullmatch(r"(?:开始|起)?(?:至|到|~|-|直到)", join):
                end = other[1]
            elif _UNTIL.search(join):
                end = min(end, other[1])
            elif (start, end) != other:
                if re.search(r"分别|差异|相差|哪个|比|较", text):
                    return Period()
                return Period(grain=grain, reason="问题中有两个时间范围，请确认要统计哪一段。",
                              options=(_label(start, end), _label(*other)))
        else:
            return Period()
        if end < start:
            return Period(grain=grain, reason="结束日期早于开始日期，请确认起止日期。",
                          options=(_label(end, start),))
        if end == date.max:  # 时间戳过滤还需要结束日的次日。
            raise ValueError
        return resolved(start, end)
    except (OverflowError, ValueError):
        return Period(grain=grain, reason="日期或时长无效，请重新指定统计范围。", options=("上周", "本月至今"))


def period_reply(question: str) -> bool:
    """Only inherit a subject for a time edit. A new subject starts a new question."""
    text = re.sub(r"[,。?!()]", "", _normalize(question))
    text = _GROUP.sub("", _TOKEN.sub("", text))
    return not re.sub(r"那就|那|请|帮我|改为|改成|换成|换到|只看|看看|看|还是|重新|"
                      r"统计|算一下|整个区间合计|合计|总计|汇总|截[至止]到?|从|到|至|呢|吧|的|按|[~—–-]", "", text)


def without_period(question: str) -> str:
    """Keep potential business qualifiers, removing dates and grouping expressions."""
    text = _normalize(question).replace("月份", "月")
    if not _TOKEN.search(text):
        # 澄清得到年份后，仍要从最初的问题中识别并保留其他业务限定。
        text = _WITHOUT_YEAR.sub(" ", text, count=1)
    # A spoken day can include its preposition and demonstrative. Remove them
    # only next to a real day token, never from the remaining business names.
    for token in reversed(list(_TOKEN.finditer(text))):
        i, j = token.span()
        if (token["day"] or token["day_only"] or token["dom"] or token["relative_day"]
                or token["weekday"] or token["iso"] and len(re.split("[-/]", token[0])) == 3):
            if text[:i].endswith("在") and not text[:i].endswith(("不在", "现在", "所在")):
                i -= 1
            if text.startswith(("那天", "当天"), j):
                j += 2
        text = text[:i] + " " + text[j:]
    return _GROUP.sub(" ", text)
