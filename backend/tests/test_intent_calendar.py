"""A model can point at calendar words. The metric calendar decides their meaning."""
from datetime import date

import pytest

from app.chat.clarification import Subject
from app.chat.intent_calendar import verify_calendar
from app.chat.period import Period, resolve_period, without_period


TODAY = date(2027, 1, 6)  # Wednesday, the last complete week crosses the year boundary.


@pytest.mark.parametrize(("question", "window", "group", "start", "end", "grain"), [
    ("上个礼拜实收金额合起来多少", "上个礼拜", "合起来", "2026-12-28", "2027-01-03", "total"),
    ("最近一个完整周签收件数一天一天看", "最近一个完整周", "一天一天看", "2026-12-28", "2027-01-03", "day"),
    ("上周一天一天看客服接通量", "上周", "一天一天看", "2026-12-28", "2027-01-03", "day"),
    ("截至昨天的最近三天按天看成交额", "截至昨天的最近三天", "按天", "2027-01-03", "2027-01-05", "day"),
    ("截止到昨天的三个完整日总计签收多少件", "截止到昨天的三个完整日", "总计", "2027-01-03", "2027-01-05", "total"),
    ("上个礼拜二到礼拜四每天有多少人", "上个礼拜二到礼拜四", "每天", "2026-12-29", "2026-12-31", "day"),
    ("最近完整的两个礼拜每周签收件数", "最近完整的两个礼拜", "每周", "2026-12-21", "2027-01-03", "week"),
    ("过去七天不算今天的门店收入合计", "过去七天不算今天", "合计", "2026-12-30", "2027-01-05", "total"),
    ("最近两个完整季度按月看退款金额", "最近两个完整季度", "按月", "2026-07-01", "2026-12-31", "month"),
    ("二〇二五年十二月二十二号签收件数多少", "二〇二五年十二月二十二号", "多少", "2025-12-22", "2025-12-22", "total"),
    ("0015门店 12月22的实收金额是多少", "12月22", "", "2026-12-22", "2026-12-22", "total"),
    ("按月看过去两个完整自然月的订阅收入", "", "按月", "2026-11-01", "2026-12-31", "month"),
    ("本周每天签收件数", "本周", "", "2027-01-04", "2027-01-06", "day"),
])
def test_review_original_quotes_in_the_metric_calendar(question, window, group, start, end, grain):
    actual = verify_calendar(question, TODAY, date_text=window, grain_text=group)
    assert actual == Period(date.fromisoformat(start), date.fromisoformat(end), grain)
    assert resolve_period(question, TODAY) == actual


@pytest.mark.parametrize(("question", "window", "group"), [
    ("上周还是这周的会员数", "上周", ""),
    ("前天、昨天和今天各有多少", "昨天", ""),
    ("本周和上周相比销售额为什么下降", "本周", ""),
    ("上周同比订单总数", "上周", ""),
    ("上周会员数按月还是按天", "上周", "按天"),
    ("截至昨天的最近三天有多少", "昨天", "多少"),
    ("近七天不含今天的签收件数", "近七天", ""),
    ("截至昨天签收件数", "昨天", ""),
    ("从昨天开始的签收件数", "昨天", ""),
    ("去年十二月二十二日实收金额", "十二月二十二日", ""),
    ("上周按天看退款金额是多少", "上周", "多少"),
    ("本周订单数不要按天统计", "本周", "按天"),
    ("上周各门店的实收金额合计", "上周", "合计"),
    ("上周平均每天签收件数", "上周", "每天"),
    ("上周华东门店成交金额", "上周华东门店", ""),
    ("上周按天看华东门店成交金额", "上周", "按天看华东门店"),
    ("2027年2月29日新增会员数", "2027年2月29日", ""),
    ("最近一个完整周新订单", "上周", ""),
    ("上周门店销售额", "", "合计"),
    ("上周上周门店销售额", "上周", ""),
    ("上周按天看门店销售额", "上周按天", "按天"),
    ("105012月22日成交金额", "12月22日", ""),
    ("本月12日成交金额", "本月", ""),
    ("上周销售额", "", ""),
])
def test_unverifiable_partial_or_invented_quotes_cannot_replace_the_request(question, window, group):
    assert verify_calendar(question, TODAY, date_text=window, grain_text=group) is None


def test_locked_dates_grain_and_pending_choices_take_precedence():
    question = "昨天有多少人"
    point = Period(date(2027, 1, 5), date(2027, 1, 5), "total")
    assert verify_calendar(question, TODAY, date_text="昨天", existing=point) == point
    for previous in (
        Period(TODAY, TODAY, "total"), Period(point.start, point.end, "day"),
        Period(end=TODAY, reason="请补充开始日期"), Period(reason="确认口径的时区"),
    ):
        assert verify_calendar(question, TODAY, date_text="昨天", existing=previous) is None


def test_spoken_calendar_edits_keep_the_original_object_and_business_day():
    question = "0015门店上个礼拜一天一天看实收金额"
    original = Subject(question, resolve_period(question, TODAY), calendar_day=TODAY.isoformat())
    assert without_period(question).split() == ["0015门店", "看实收金额"]
    later = date(2027, 1, 12)
    daily = original.amend("截止到昨天的最近三天呢", later)
    assert daily.period == Period(date(2027, 1, 3), date(2027, 1, 5), "day")
    total = daily.amend("合起来呢", later)
    assert total.question == question
    assert total.period == Period(daily.period.start, daily.period.end, "total")
    assert total.amend("那上个礼拜别的门店呢", later) is None


@pytest.mark.parametrize("quote", ["十二月二十二号", "在十二月二十二号", "十二月二十二号那天",
                                   "在十二月二十二号那天", "十二月二十二号当天"])
def test_spoken_day_particles_are_optional_inside_the_quote(quote):
    question = "1050 在十二月二十二号" + ("当天" if quote.endswith("当天") else "那天") + "的实收金额"
    assert verify_calendar(question, TODAY, date_text=quote) == Period(date(2026, 12, 22), date(2026, 12, 22))
    assert without_period(question).split() == ["1050", "的实收金额"]


def test_day_particles_cannot_swallow_another_business_condition():
    question = "1050 在十二月二十二号那天只算夜班的实收金额"
    assert "夜班" in without_period(question)
    assert verify_calendar(question, TODAY, date_text="在十二月二十二号那天只算夜班") is None
    assert "不在" in without_period("不在十二月二十二号的记录")
    assert "在途" in without_period("在途订单十二月二十二号那天有多少")
