"""A clarification can adjust one part without silently replacing the rest."""
from datetime import date
import json

import pytest

from app.chat.clarification import Subject, reply, require_period
from app.chat.period import Period, resolve_period

TODAY = date(2027, 1, 6)


def start(question):
    return Subject(question, resolve_period(question, TODAY))


def answer(subject, text):
    return reply(json.loads(json.dumps(subject.dump())), text, TODAY)


def test_only_explicit_edits_inherit_an_earlier_selection():
    current = start("最近订单一共多少？")
    last = answer(current, "第二个")
    assert last.period == Period(date(2026, 12, 28), date(2027, 1, 3), "total")
    daily = answer(last, "改为每天呢？")
    assert daily.period == Period(last.period.start, last.period.end, "day")
    assert answer(daily, "那本周呢？").period == Period(date(2027, 1, 4), TODAY, "day")
    for question in ["那本周的退款呢？", "上周还有哪些产品？", "今天按天看收入", "为什么减少？", "谢谢"]:
        assert answer(current, question) is None
        assert answer(daily, question) is None


@pytest.mark.parametrize("text", ["随便", "你决定", "不知道", "第八个", "选0"])
def test_invalid_or_undecided_choice_stays_unanswered(text):
    question = start("近期新会员合计多少？")
    assert answer(question, text) == question


def test_open_ended_date_asks_preserve_the_supplied_endpoint():
    assert answer(start("截至昨日，销售额合计多少？"), "2026-12-20").period == Period(
        date(2026, 12, 20), date(2027, 1, 5), "total")
    assert answer(start("从2026-12-30开始每天多少单？"), "今天").period == Period(
        date(2026, 12, 30), TODAY, "day")
    assert answer(start("截至昨日，销售额合计多少？"), "今天").period.reason


def test_explicit_dates_replace_both_endpoints_and_preserve_the_grain():
    current = require_period(start("每天开通会员的总数"))
    assert current.period.reason
    revised = answer(current, "2026-11-09 至 2026-11-12")
    assert revised.period == Period(date(2026, 11, 9), date(2026, 11, 12), "day")
    assert answer(revised, "整个区间合计").period.grain == "total"


def test_changing_the_metric_while_clarifying_does_not_inherit_the_old_request():
    question = Subject("上月业务量多少？", Period(date(2026, 12, 1), date(2026, 12, 31), "total"),
                       options=("成交额（直营，元）", "成交额（分销，元）"), candidates=(("x", 2), ("y", 1)))
    assert answer(question, "成交额（分销，元）").selected == ("y", 1)
    assert answer(question, "选第一个").selected == ("x", 2)
    assert answer(question, "第三个") == question
    assert answer(question, "本月的退款是多少？") is None
    assert reply(None, "第二个", TODAY).period.reason


def test_time_and_grain_can_be_resolved_separately_or_together():
    pending = start("最近活跃会员数按天还是按周？")
    assert pending.period.reason and "上周" in pending.period.options
    weekly = answer(pending, "上周")
    assert weekly.period.options == ("按天", "按周") and weekly.period.reason
    assert answer(weekly, "按天").period == answer(pending, "上周按天").period == Period(
        date(2026, 12, 28), date(2027, 1, 3), "day")
