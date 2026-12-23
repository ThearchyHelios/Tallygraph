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
_GRAINS = {"小时": "hour", "天": "day", "日": "day", "周": "week", "星期": "week",
           "月": "month", "季度": "quarter", "季": "quarter", "年": "year"}
_LABELS = {"hour": "按小时", "day": "按天", "week": "按周", "month": "按月",
           "quarter": "按季度", "year": "按年", "total": "整个区间合计"}
_UNIT = r"小时|天|日(?!期)|周(?!期|[一二三四五六日天])|星期(?![一二三四五六日天])|月|季度?|年"
_GROUP = re.compile(rf"(?:按|每|逐|分|各)(?:个)?(?:自然)?({_UNIT})|({_UNIT})(?:度)?(?:粒度|维度|趋势|走势|为单位)")
_TOTAL = re.compile(r"合计|总计|汇总|总[\u4e00-\u9fff]{0,6}[数量额值]|累计|一共|总共|多少")
_COMPARISON = re.compile(r"同比|环比|同期|对比|相比|比较|比[去本昨今上前这]|较[去本昨今上前这]|涨跌|增幅|增长率")
_UNTIL = re.compile(r"截[至止]到?$")
_VAGUE = re.compile(r"最近(?!的?(?:(?:\d+|[一两三几])[次笔条个]|可用|有数|更新|日期))|近期|这段时间|这阵子|近几[天日周月]")
_COUNT = r"(?:\d+|[一二两三四五六七八九十]+)"

# 先认最长的说法。尤其「近一周」不是「上周」，「上周一共」也不是「上周一」。
_TOKEN = re.compile(
    rf"(?P<rolling>(?:最近|近|过去|前|(?<![\d一二两三四五六七八九十])(?={_COUNT}个?完整))(?P<count>{_COUNT})个?"
    r"(?P<complete>完整的?)?(?P<natural>自然)?(?P<unit>天|日|周(?!期)|星期|月))"
    r"|(?P<day>今天|今日|昨天|昨日|前天|前日)"
    r"|(?P<week>(?:上上|上|本|这)个?(?:自然)?(?:周|星期))"
    r"(?!期)(?P<weekday>一(?!共|整周)|[二三四五六天末]|日(?!均|趋势|走势))?"
    r"|(?P<relative>上上|上|本|这)个?(?:自然)?(?P<kind>月|季度?)(?:(?P<relative_day>\d{1,2})[日号])?"
    r"|(?P<year>(?<!\d)\d{4}年|今年|本年|去年|上年|前年)"
    r"(?:(?P<month>\d{1,2})月(?:(?P<dom>\d{1,2})[日号])?|第?(?P<quarter>[1-4一二三四])季度?)?"
    r"|(?<!\d)(?P<iso>\d{4}[-/]\d{1,2}(?:[-/]\d{1,2})?)(?!\d)"
    r"|(?<=[至到~-])(?:(?P<short_month>\d{1,2})月(?:(?P<short_day>\d{1,2})[日号])?"
    r"|(?P<short_dom>\d{1,2})[日号]|周(?P<short_weekday>[一二三四五六日天]))"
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


def _span(m: re.Match[str], today: date, first: date | None = None) -> tuple[date, date]:
    """一个时间词的起止日。区间右侧省略的年、月或周从左端取得。"""
    monday = today - timedelta(days=today.weekday())
    if m["day"]:
        day = today - _DAY * _DAY_OFFSETS[m["day"]]
        return day, day
    if m["rolling"]:
        n = _number(m["count"])
        if n <= 0:
            raise ValueError
        complete = m["complete"] or m["rolling"].startswith("前")
        if m["unit"] in ("天", "日"):
            end = today - _DAY if complete else today
            return end - _DAY * (n - 1), end
        if m["unit"] == "月":
            if complete or m["natural"]:
                return _month_start(today, -n), _month_start(today) - _DAY
            prev = _month_start(today, -n)
            return prev.replace(day=min(today.day, calendar.monthrange(prev.year, prev.month)[1])) + _DAY, today
        if complete or m["natural"]:
            return monday - timedelta(weeks=n), monday - _DAY
        return today - _DAY * (7 * n - 1), today
    if m["week"] or m["short_weekday"]:
        if first and m["short_weekday"]:
            monday = first - _DAY * first.weekday()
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
            day = start.replace(day=int(m["relative_day"]))
            return day, day
        return start, min(_month_start(start, size) - _DAY, today)
    if m["iso"]:
        year, month, *days = map(int, re.split("[-/]", m["iso"]))
        day = days[0] if days else None
    elif m["year"]:
        term = m["year"]
        year = today.year - _YEAR_OFFSETS[term] if term in _YEAR_OFFSETS else int(term[:-1])
        if m["quarter"]:
            start = date(year, 3 * _number(m["quarter"]) - 2, 1)
            return start, _month_start(start, 3) - _DAY
        if not m["month"]:
            return date(year, 1, 1), today if term in ("本年", "今年") else date(year, 12, 31)
        month, day = int(m["month"]), int(m["dom"]) if m["dom"] else None
    else:
        if first is None:
            raise ValueError
        month = int(m["short_month"] or first.month)
        year = first.year + (month < first.month)
        day = int(m["short_day"] or m["short_dom"]) if m["short_day"] or m["short_dom"] else None
    start = date(year, month, day if day is not None else 1)
    return start, start if day is not None else start.replace(day=calendar.monthrange(year, month)[1])


def _label(start: date, end: date) -> str:
    return start.isoformat() if start == end else f"{start.isoformat()}至{end.isoformat()}"


def resolve_period(question: str, today: date) -> Period:
    """识别明确的时间约束。未表达时间或单一窗口不足以表示时，保留原问题。"""
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", question))
    if _COMPARISON.search(text):
        return Period()
    text = re.sub("[—–]+", "-", text)
    text = re.sub(r"(\d{4}年\d{1,2})(?=[-~到至]\d{1,2}月)", r"\1月", text)
    text = re.sub(r"(周[一二三四五六日天][至到~-])(?=[一二三四五六日天])", r"\1周", text)
    text = re.sub(r"至今(?!天|日|年)|到现在|截至目前(?:为止)?", "至今天", text)
    text = re.sub(r"不(?:包含|含|包括)今[天日]", "截至昨天", text)
    text = re.sub(r"(?:包含|含|包括)今[天日]", "", text)
    text = re.sub(r"(?:不要|无需|不用|不需要|不|别)(?:再)?(?:按|分|逐)(?:自然)?(?:天|日|周|月|季|年|小时)", "", text)
    groups = list(dict.fromkeys(_GRAINS[m[1] or m[2]] for m in _GROUP.finditer(text)))
    if len(groups) == 1 and _TOTAL.search(text) and re.search(r"还是|或者|只要(?:一个)?总|只看总", text):
        groups.append("total")
    # 「各门店合计」「按地区统计总额」也会有合计字样，不能要求只有一行。
    rest_text = re.sub(r"按(?:我有权限的|已授权的|确认的|已发布的)?(?:标准指标|标准口径|指标口径)", "", _GROUP.sub("", text))
    other_groups = re.search(r"各(?!自)|每个|每家|每条|按(?!时|期|约|需|揭)|分维度", rest_text)
    grain = groups[0] if len(groups) == 1 and not other_groups else None

    def resolved(start: date | None = None, end: date | None = None) -> Period:
        if len(groups) > 1:
            return Period(start, end, reason="你希望按什么时间粒度统计？", options=tuple(_LABELS[g] for g in groups))
        return Period(start, end, grain)

    if text in ("合计", "总计", _LABELS["total"]):
        return Period(grain="total")
    matches = list(_TOKEN.finditer(text))
    if not matches:
        if _VAGUE.search(text) and not re.search(r"为什么|如何|怎么|能否|是否|无法", text):
            return Period(grain=grain, reason="你想看哪段时间的数据？", options=("近7天", "上周", "本月至今"))
        if month := re.search(r"(?<!\d)(1[0-2]|0?[1-9])月(?!\d)", text):
            return Period(grain=grain, reason="请确认要统计哪一年的数据。",
                          options=tuple(f"{y}年{month[0]}" for y in (today.year, today.year - 1)))
        return resolved()
    if not groups and not other_groups and _TOTAL.search(text) and not re.search(r"趋势|走势|明细|分布", text):
        grain = "total"
    try:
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
                start, end = _span(first, other[1])
            elif until:
                if last["rolling"]:
                    start, end = _span(last, end)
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
