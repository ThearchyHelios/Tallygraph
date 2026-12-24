"""询问日期、窗口聚合和分组分别验证，全部使用固定运行日。"""
from datetime import date, timedelta

import pytest

from app.chat.period import Period, grouping_conflict, period_reply, resolve_period


TODAY = date(2027, 1, 6)  # 周三，上一整周跨年。


@pytest.mark.parametrize(("question", "first", "last", "grain"), [
    ("上周总计", "2026-12-28", "2027-01-03", "total"),
    ("上周一共有多少订单？", "2026-12-28", "2027-01-03", "total"),
    ("上周转化率是多少", "2026-12-28", "2027-01-03", "total"),
    ("上周线上订单占比是多少", "2026-12-28", "2027-01-03", "total"),
    ("上个自然周合计，不要按日拆分", "2026-12-28", "2027-01-03", "total"),
    ("上周按天统计订单总数", "2026-12-28", "2027-01-03", "day"),
    ("上周每一天的销售额是多少", "2026-12-28", "2027-01-03", "day"),
    ("上个星期逐日统计", "2026-12-28", "2027-01-03", "day"),
    ("上周每天的实收金额各是多少？只看有效记录。", "2026-12-28", "2027-01-03", "day"),
    ("上周每天各有多少人？", "2026-12-28", "2027-01-03", "day"),
    ("上周各门店销售额合计", "2026-12-28", "2027-01-03", None),
    ("上周按渠道汇总", "2026-12-28", "2027-01-03", None),
    ("上周各组每天有多少", "2026-12-28", "2027-01-03", None),
    ("上周一的销售额", "2026-12-28", "2026-12-28", None),
    ("上周日按小时统计", "2027-01-03", "2027-01-03", "hour"),
    ("上周日活用户数每天有多少？", "2026-12-28", "2027-01-03", "day"),
    ("上周日活是多少？", "2026-12-28", "2027-01-03", "total"),
    ("上周日活动收入按小时统计", "2027-01-03", "2027-01-03", "hour"),
    ("门店123 2026年12月28日销售额多少", "2026-12-28", "2026-12-28", "total"),
    ("区域7 2026-12-28至2027-01-03按天统计", "2026-12-28", "2027-01-03", "day"),
    ("上周日均客流", "2026-12-28", "2027-01-03", None),
    ("上周末合计", "2027-01-02", "2027-01-03", "total"),
    ("上周一至五总销售额", "2026-12-28", "2027-01-01", "total"),
    ("上周一到周五总共多少", "2026-12-28", "2027-01-01", "total"),
    ("上上周至上周按自然周分组", "2026-12-21", "2027-01-03", "week"),
    ("本周截至今日逐天", "2027-01-04", "2027-01-06", "day"),
    ("截至昨天，这周的订单总量", "2027-01-04", "2027-01-05", "total"),
    ("这个月截至目前", "2027-01-01", "2027-01-06", None),
    ("本月1日到5日合计", "2027-01-01", "2027-01-05", "total"),
    ("去年12月逐周", "2026-12-01", "2026-12-31", "week"),
    ("上个月每周的总销量", "2026-12-01", "2026-12-31", "week"),
    ("上个月每天的销售总额", "2026-12-01", "2026-12-31", "day"),
    ("上季度按月", "2026-10-01", "2026-12-31", "month"),
    ("今年至今", "2027-01-01", "2027-01-06", None),
    ("去年按季度统计", "2026-01-01", "2026-12-31", "quarter"),
    ("昨天总数", "2027-01-05", "2027-01-05", "total"),
    ("近 ７ 天（含今天）", "2026-12-31", "2027-01-06", None),
    ("过去 7 个完整日，逐日列出", "2026-12-30", "2027-01-05", "day"),
    ("最近7个完整日（不含今天）的销售额是多少", "2026-12-30", "2027-01-05", "total"),
    ("截至昨日最近七个完整自然日总计", "2026-12-30", "2027-01-05", "total"),
    ("前七天，不包括今日", "2026-12-30", "2027-01-05", None),
    ("近七个完整日截至今天", "2026-12-30", "2027-01-05", None),
    ("截至2027年1月3日的两个完整周", "2026-12-21", "2027-01-03", None),
    ("两个完整月截至2026年12月31日", "2026-11-01", "2026-12-31", None),
    ("近一周不含今日", "2026-12-30", "2027-01-05", None),
    ("截至昨日的最近七天总计", "2026-12-30", "2027-01-05", "total"),
    ("过去两周按周统计", "2026-12-24", "2027-01-06", "week"),
    ("最近两个自然周按周汇总", "2026-12-21", "2027-01-03", "week"),
    ("两个完整自然周按周分组统计", "2026-12-21", "2027-01-03", "week"),
    ("过去两个完整自然周每天销售额", "2026-12-21", "2027-01-03", "day"),
    ("近两个月按周分组", "2026-11-07", "2027-01-06", "week"),
    ("过去3个完整自然月按月汇总", "2026-10-01", "2026-12-31", "month"),
    ("2024年2月", "2024-02-01", "2024-02-29", None),
    ("2024年二月份总计", "2024-02-01", "2024-02-29", "total"),
    ("2026年一月销售额是多少", "2026-01-01", "2026-01-31", "total"),
    ("去年十一月至十二月", "2026-11-01", "2026-12-31", None),
    ("去年十二月三十一日到一月二日", "2026-12-31", "2027-01-02", None),
    ("去年上半年销售额合计", "2026-01-01", "2026-06-30", "total"),
    ("2024年下半年按月", "2024-07-01", "2024-12-31", "month"),
    ("2026H1", "2026-01-01", "2026-06-30", None),
    ("去年h2", "2026-07-01", "2026-12-31", None),
    ("2026年Q1销售额合计", "2026-01-01", "2026-03-31", "total"),
    ("2026Q2 按月", "2026-04-01", "2026-06-30", "month"),
    ("2026 Q2 GMV 是多少", "2026-04-01", "2026-06-30", "total"),
    ("2026-q3", "2026-07-01", "2026-09-30", None),
    ("去年Q4到Q1按季度", "2026-10-01", "2027-03-31", "quarter"),
    ("2026年第一季度至第三季度", "2026-01-01", "2026-09-30", None),
    ("2026-12", "2026-12-01", "2026-12-31", None),
    ("2026年12月至1月按周", "2026-12-01", "2027-01-31", "week"),
    ("2026 年 4–5 月按周", "2026-04-01", "2026-05-31", "week"),
    ("从2026年12月起至今", "2026-12-01", "2027-01-06", None),
    ("2026年12月31日到1月2日", "2026-12-31", "2027-01-02", None),
    ("2026年第四季度", "2026-10-01", "2026-12-31", None),
    ("2026-12-24 至 2027-01-06，每日合计", "2026-12-24", "2027-01-06", "day"),
    ("2026/12/31～2027/1/4", "2026-12-31", "2027-01-04", None),
    ("2026年到2027年按年", "2026-01-01", "2027-12-31", "year"),
])
def test_question_window_and_grouping_are_independent(question, first, last, grain):
    assert resolve_period(question, TODAY) == Period(date.fromisoformat(first), date.fromisoformat(last), grain)


def test_previous_week_stays_fixed_through_sunday():
    for offset in range(7):
        today = date(2027, 1, 4) + timedelta(days=offset)
        assert resolve_period("上周合计", today) == Period(date(2026, 12, 28), date(2027, 1, 3), "total")
        assert resolve_period("本周逐日", today) == Period(date(2027, 1, 4), today, "day")
        window = resolve_period("近7天", today)
        assert window.start == today - timedelta(days=6) and window.end == today


def test_calendar_starts_and_leap_year():
    today = date(2028, 3, 1)
    assert resolve_period("上月", today) == Period(date(2028, 2, 1), date(2028, 2, 29))
    assert resolve_period("本季度", today) == Period(date(2028, 1, 1), today)
    assert resolve_period("上个季度", today) == Period(date(2027, 10, 1), date(2027, 12, 31))
    assert resolve_period("昨天", today) == Period(date(2028, 2, 29), date(2028, 2, 29))


@pytest.mark.parametrize("question", [
    "上周按日还是按周汇总", "上周总计还是逐天统计", "上周还是近7天", "截至今日累计多少",
    "从2026-12-25开始", "12月份合计", "最近", "近期", "近期总量是多少", "2026年2月29日", "近0天", "近99999999999999999天",
    "2027-01-09 至 2027-01-01", "2026-13", "2027年2月30日至3月1日", "自2026-12-24", "9999-12-31总计",
    "上半年销售额多少", "Q1销售额合计", "今年Q5销售额合计", "2026H3总额", "二月销售额多少", "去年十三月销售额多少",
])
def test_ambiguous_or_invalid_window_prompts_for_a_usable_choice(question):
    p = resolve_period(question, TODAY)
    assert p.reason and p.options
    assert len(set(p.options)) == len(p.options)
    for option in p.options:
        answered = resolve_period(option, TODAY)
        assert not answered.reason and (answered.start or answered.grain)


@pytest.mark.parametrize("question", [
    "本周和上周相比销售额为什么下降？", "上周同比增长率", "昨天和今天相差多少", "去年同期",
    "占 Q1 总额的比重是多少？", "3 月在 Q1 的占比是多少？", "2026年3月营收占2026年Q1多少？",
    "上周销售额占了上月总额的多少？", "占去年上半年的比例多少？",
    "业务周期怎么设置", "按周期结算", "最近为什么无法登录", "每周一提醒一次", "今天比昨天多多少",
    "最近一次交易是什么", "最近三笔订单", "数据最近更新到哪天", "有数的最近日期",
    "字段的粒度和结构", "每条记录按时间戳排序", "订单编号 20261015", "按日期字段筛选", "",
])
def test_does_not_rewrite_comparisons_or_unrelated_questions(question):
    assert resolve_period(question, TODAY) == Period()


def test_grouping_alone_does_not_invent_a_range():
    assert resolve_period("那按周呢", TODAY) == Period(grain="week")
    assert resolve_period("按天和逐日是一回事", TODAY) == Period(grain="day")


@pytest.mark.parametrize(("question", "options"), [
    ("上周每天还是整周合计", ("按天", "整个区间合计")),
    ("上周订单按天还是按周汇总", ("按天", "按周")),
    ("按月还是按季度", ("按月", "按季度")),
])
def test_a_grouping_conflict_preserves_the_unambiguous_window(question, options):
    p = resolve_period(question, TODAY)
    assert p.reason and p.grain is None and p.options == options
    expected = (date(2026, 12, 28), date(2027, 1, 3)) if "上周" in question else (None, None)
    assert (p.start, p.end) == expected


@pytest.mark.parametrize("question", [
    "上周日均销售额是多少", "上周平均每天有多少订单", "上周销售额的均值是多少",
    "上周哪天销售额最高，是多少", "上周销售额最低的是多少", "上周销售额排名前五的门店总计多少",
    "上周销售额 Top 3 门店一共多少", "上周分地区销售额总计是多少", "上周分门店统计销售额是多少",
    "上周分渠道每天的销售额是多少", "上周每一家的销售总额是多少", "上周订单金额中位数是多少",
])
def test_derived_values_and_business_groups_do_not_force_one_total(question):
    p = resolve_period(question, TODAY)
    assert p == Period(date(2026, 12, 28), date(2027, 1, 3))


def test_window_choice_does_not_drop_a_second_question_about_grouping():
    question = "最近销售额按天还是按周汇总？"
    first = resolve_period(question, TODAY)
    assert "上周" in first.options and not first.grain
    chosen = resolve_period("上周", TODAY)
    next_choice = grouping_conflict(question, chosen.start, chosen.end)
    assert next_choice == resolve_period("上周销售额按天还是按周汇总", TODAY)
    assert next_choice.options == ("按天", "按周")
    assert grouping_conflict("最近销售额按天统计", chosen.start, chosen.end) is None
    assert grouping_conflict("最近平均销售额是多少", chosen.start, chosen.end) is None


@pytest.mark.parametrize("edit", ["2026Q1", "2026年Q1", "本月至今", "那去年下半年呢？", "改成最近七个完整日（不含今天）", "去年十二月按周"])
def test_calendar_edits_use_the_same_normalization_as_the_initial_question(edit):
    assert period_reply(edit)
    assert not period_reply(edit + "的订单数")


@pytest.mark.parametrize("question, day", [
    ("1050 12月22的teep是多少？", "2026-12-22"),
    ("1050工厂 12月22的teep是多少？", "2026-12-22"),
    ("１０５０ 门店 １２ 月 ２２ 号的实收金额", "2026-12-22"),
    ("1050 十二月二十二日的签收件数", "2026-12-22"),
    ("12月22日1050门店实收金额", "2026-12-22"),
    ("2025年12月22的1050门店实收金额", "2025-12-22"),
    ("去年12月22的1050门店实收金额", "2026-12-22"),
    ("1050 1月6的签收件数", "2027-01-06"),
])
def test_month_day_uses_business_calendar_without_eating_member(question, day):
    from app.chat.period import without_period
    period = resolve_period(question, TODAY)
    assert period.start == period.end == date.fromisoformat(day)
    assert not period.reason
    rest = without_period(question)
    assert "1050" in rest and "月" not in rest and "22" not in rest


def test_month_day_guards_and_replies():
    from app.chat.period import without_period
    assert period_reply("改成12月22日")
    assert not period_reply("1050 12月22的teep是多少？")
    assert "1050" in without_period("2026年12月 1050门店实收多少")
    assert resolve_period("12月的实收金额是多少", TODAY).reason
    assert resolve_period("2月30的实收金额是多少", TODAY).reason
    assert resolve_period("12月31到1月2日实收多少", TODAY) == Period(date(2026, 12, 31), date(2027, 1, 2), "total")
