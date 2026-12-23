"""手写 SQL 的可证明时间边界与实际分组。"""
from __future__ import annotations

import sqlite3

import pytest

from app.chat.query_period import period_mismatch
from app.data.semantic_metrics import _date_bucket_expr


START, END = "2025-12-29", "2026-01-04"
WHERE = f"stat_date >= '{START}' AND stat_date < '2026-01-05'"


def check(sql, grain="total", *, column="stat_date", start=START, end=END, dialect="sqlite"):
    return period_mismatch(sql, dialect=dialect, date_column=column, start=start, end=end, grain=grain)


def summary(where):
    return f"SELECT SUM(amount) FROM sales WHERE {where}"


def series(key, group="1", where=WHERE):
    return f"SELECT {key} AS period, SUM(amount) AS revenue FROM sales WHERE {where} GROUP BY {group}"


@pytest.mark.parametrize("predicate", [
    WHERE, f"stat_date BETWEEN '{START}' AND '{END}'", f"'{START}' <= stat_date AND '{END}' >= stat_date",
    f"(date(stat_date) >= date('{START}')) AND (date(stat_date) <= '{END}')",
    f"({WHERE}) AND (zone = '东' OR zone = '西')", f"stat_date >= '{START} 00:00:00' AND stat_date < '2026-01-05 00:00:00'",
])
def test_explicit_window(predicate):
    assert check(summary(predicate)) == ""
    assert check(summary(predicate), column=None) == ""


@pytest.mark.parametrize("predicate", [
    "1 = 1", f"stat_date >= '{START}'", f"stat_date <= '{END}'",
    f"stat_date > '{START}' AND stat_date <= '{END}'", f"stat_date >= '{START}' AND stat_date < '{END}'",
    f"stat_date >= '{START}' AND stat_date <= '2026-01-05'",
    f"stat_date BETWEEN '{START}' AND '{END} 00:00:00'",
    f"stat_date >= '{START} 12:00:00' AND stat_date <= '{END}'",
    f"stat_date BETWEEN '2025-02-29' AND '{END}'",
    f"stat_date BETWEEN '{START}' AND '{END}' OR status = 1",
    f"stat_date >= '{START}' AND (stat_date <= '{END}' OR stat_date IS NULL)",
    f"NOT (stat_date BETWEEN '{START}' AND '{END}')",
    f"({WHERE}) AND (stat_date < '{END}' OR zone = '东')",
    f"({WHERE}) AND stat_date <> '2026-01-01'",
    f"({WHERE}) AND stat_date = '{END}'", f"({WHERE}) AND other_date <= '{END}'",
    f"stat_date >= '{START}' AND posted_date <= '{END}'",
    WHERE.replace("stat_date", "created_at"), WHERE.replace("stat_date", "date(stat_date, '+1 day')"),
    WHERE.replace("stat_date", "coalesce(stat_date, '2025-12-30')"),
    "stat_date = (SELECT MAX(stat_date) FROM sales)", "stat_date = date('now', '-1 day')",
    "stat_date >= '2025-12-29' AND stat_date < date('now')",
    "1=1 /* stat_date >= '2025-12-29' AND stat_date <= '2026-01-04' */",
])
def test_missing_inexact_or_bypassed_window(predicate):
    assert check(summary(predicate))


@pytest.mark.parametrize("sql", [
    "SELECT", "SELECT 'not a query'", summary(WHERE) + "; SELECT SUM(amount) FROM sales",
    summary(WHERE) + " UNION ALL SELECT SUM(amount) FROM sales",
    f"WITH ignored AS ({summary(WHERE)}) SELECT SUM(amount) FROM sales",
    summary(WHERE) + " HAVING MAX(stat_date) > '2026-01-03'",
    f"SELECT SUM(CASE WHEN stat_date = '{END}' THEN amount END) FROM sales WHERE {WHERE}",
    f"SELECT SUM(amount) FILTER (WHERE stat_date = '{END}') FROM sales WHERE {WHERE}",
    f"SELECT amount FROM sales WHERE {WHERE} ORDER BY stat_date DESC LIMIT 1",
    f"SELECT MAX(stat_date) AS latest FROM sales WHERE {WHERE}",
    f"SELECT MAX(date(stat_date)) AS latest FROM sales WHERE {WHERE}",
    f"SELECT SUM(amount), stat_date FROM sales WHERE {WHERE}",
    f"SELECT SUM(amount) + stat_date FROM sales WHERE {WHERE}",
    f"SELECT date('now') AS period, SUM(amount) FROM sales WHERE {WHERE}",
    f"SELECT SUM(amount) OVER () FROM sales WHERE {WHERE}",
    f"SELECT SUM(amount) FROM sales a JOIN sales b ON a.id=b.id WHERE {WHERE.replace('stat_date','a.stat_date')}",
])
def test_complex_or_latest_only(sql):
    assert check(sql)


def test_date_inference_requires_one_time_column_and_honors_explicit_binding():
    assert check(summary(WHERE.replace("stat_date", "交易日期")), column=None) == ""
    assert check(summary(WHERE.replace("stat_date", "amount")), column=None)
    assert check(summary(WHERE + " AND sign_date = '2026-01-02'"), column=None)
    assert check(summary(WHERE.replace("stat_date", "region")), column="stat_date")
    assert check(summary(WHERE), column="biz_date")
    assert check(summary(WHERE), column="sales.stat_date") == ""
    assert check(summary(WHERE), column="another.stat_date")
    assert check(summary(WHERE.replace("stat_date", "posted_at")), column="posted_at") == ""
    assert check(summary("posted_at = '2026-01-04'"), column="posted_at", start=END)
    assert check(summary("date(posted_at) = '2026-01-04'"), column="posted_at", start=END) == ""


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql", "mariadb", "oracle", "doris", "starrocks"])
@pytest.mark.parametrize("grain", ["day", "week", "month", "quarter", "year", "hour"])
def test_metric_compiler_buckets_are_accepted(dialect, grain):
    key = _date_bucket_expr("stat_date", grain, dialect)
    assert check(series(key, group=key), grain, dialect=dialect) == ""


@pytest.mark.parametrize("dialect, key, grain", [
    ("sqlite", "stat_date", "day"), ("sqlite", "strftime('%Y-%m', stat_date)", "month"),
    ("sqlite", "strftime('%Y-%m-%d %H:00:00', stat_date)", "hour"),
    ("postgresql", "DATE_TRUNC('week', stat_date)::date", "week"),
    ("postgres", "date_trunc('quarter', stat_date)", "quarter"),
    ("mysql", "YEARWEEK(stat_date, 3)", "week"), ("mariadb", "DATE_FORMAT(stat_date, '%x-%v')", "week"),
    ("oracle", "TRUNC(stat_date, 'IW')", "week"),
])
def test_projection_alias_ordinal_and_qualified_column(dialect, key, grain):
    assert check(series(key, group="period"), grain, dialect=dialect, column=None) == ""
    assert check(series(key), grain, dialect=dialect) == ""
    qualified = series(key).replace("stat_date", 's."STAT_DATE"' if dialect == "sqlite" else "s.stat_date")
    assert check(qualified.replace("FROM sales ", "FROM sales s "), grain, dialect=dialect) == ""


def test_cross_year_week_is_one_monday_bucket():
    key = "date(stat_date, 'weekday 0', '-6 days')"
    sql = series(key)
    assert check(sql, "week") == ""
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE sales (stat_date TEXT, amount INT)")
        conn.executemany("INSERT INTO sales VALUES (?, ?)", [
            ("2025-12-28", 50), (START, 2), ("2025-12-31", 3), ("2026-01-01", 5), (END, 7), ("2026-01-05", 60),
        ])
        assert conn.execute(sql).fetchall() == [(START, 17)]
        split = series("strftime('%Y-%W', stat_date)")
        assert len(conn.execute(split).fetchall()) == 2
        assert "跨年" in check(split, "week")
    finally:
        conn.close()


@pytest.mark.parametrize("sql, grain", [
    (summary(WHERE), "day"), (series("stat_date"), "total"), (series("stat_date"), "month"),
    (series("stat_date", "2"), "day"), (series("stat_date", "3"), "day"),
    (series("stat_date", "posted_date"), "day"), (series("posted_date", "stat_date"), "day"),
    (series("stat_date", "stat_date, strftime('%H',stat_date)"), "day"),
    (series("strftime('%m', stat_date)"), "month"), (series("strftime('%H', stat_date)"), "hour"),
    (series("strftime('%Y-%m', stat_date)", "stat_date"), "month"),
    (series("DATE(stat_date, '+1 day')"), "day"), (series("CAST(stat_date AS DATE)"), "day"),
    (series("stat_date") + " ORDER BY stat_date DESC LIMIT 1", "day"),
    (series("stat_date") + " ORDER BY stat_date DESC LIMIT 5", "day"),
    (series("stat_date") + " LIMIT 100 OFFSET 3", "day"),
    (summary(WHERE) + " GROUP BY stat_date", "day"),
])
def test_wrong_group_or_truncated_output(sql, grain):
    assert check(sql, grain)


def test_only_check_range_if_business_dimensions_are_requested():
    by_store = f"SELECT store, SUM(amount) FROM sales WHERE {WHERE} GROUP BY store"
    by_store_day = f"SELECT store, stat_date, SUM(amount) FROM sales WHERE {WHERE} GROUP BY 1, 2"
    assert check(by_store, None) == ""
    assert check(by_store_day, None) == ""
    assert check(by_store.replace(START, END), None)
    assert check(by_store)
    assert check(by_store_day, "day")
    assert check(by_store_day)
    assert check(f"SELECT paid_at, SUM(amount) FROM sales WHERE {WHERE} GROUP BY paid_at")


def test_optional_constraints_and_date_literals():
    assert check("SELECT * FROM sales", None, start=None, end=None) == ""
    assert check("SELECT stat_date, SUM(amount) FROM sales GROUP BY 1", "day", start=None, end=None) == ""
    assert check(summary(WHERE), None) == ""
    assert check(summary(WHERE), "unknown")
    assert check(summary(WHERE), dialect="not-a-dialect")
    assert check(summary(WHERE), start=END, end=START)
    assert check(summary(WHERE), start="2025-02-29")
    assert check(summary(f"stat_date = '{END}'"), start=END) == ""
    for dialect in ("postgresql", "oracle", "mysql"):
        assert check(summary(f"stat_date BETWEEN DATE '{START}' AND DATE '{END}'"), dialect=dialect) == ""


@pytest.mark.parametrize("measure", ["COUNT(*)", "COUNT(DISTINCT user_id)", "COALESCE(SUM(amount),0)",
                                     "SUM(CASE WHEN status = 1 THEN amount ELSE 0 END)", "MAX(amount)"])
def test_measures_do_not_change_the_time_grain(measure):
    assert check(f"SELECT {measure} FROM sales WHERE {WHERE}") == ""
    assert check(f"SELECT stat_date, {measure} FROM sales WHERE {WHERE} GROUP BY 1", "day") == ""


@pytest.mark.parametrize("key, grain, count", [
    ("stat_date", "day", 7), ("strftime('%Y-%m',stat_date)", "month", 2),
    ("strftime('%Y',stat_date)", "year", 2), ("date(stat_date,'weekday 0','-6 days')", "week", 1),
    ("substr(stat_date,1,13)", "hour", 168), (_date_bucket_expr("stat_date", "quarter", "sqlite"), "quarter", 2),
])
def test_bucket_count_includes_partial_periods_without_inventing_a_new_week(key, grain, count):
    assert check(series(key) + f" LIMIT {count}", grain) == ""
    assert check(series(key) + f" LIMIT {count - 1}", grain)
