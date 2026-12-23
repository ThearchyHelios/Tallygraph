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


def _schema(dtype):
    return {"tables": {
        "other": {"columns": [{"name": "stat_date", "type": "DATE"}]},
        "sales": {"columns": [{"name": "stat_date", "type": dtype}]},
    }}


@pytest.mark.parametrize("dialect, dtype", [
    ("sqlite", "TEXT"), ("sqlite", "DATE"), ("sqlite", "DATETIME"), ("oracle", "DATE"),
    ("postgresql", "timestamp without time zone"), ("postgresql", "TEXT"), ("mysql", "DATETIME"),
    ("mysql", ""), ("doris", "DATETIMEV2"), ("starrocks", "VARCHAR"),
])
def test_unconfirmed_or_timestamp_columns_must_not_drop_the_last_day_or_split_a_day(dialect, dtype):
    def validate(sql, grain="total"):
        return period_mismatch(sql, dialect=dialect, date_column="stat_date", start=START,
                               end=END, grain=grain, schema_cache=_schema(dtype))

    assert validate(summary(f"stat_date BETWEEN '{START}' AND '{END}'"))
    assert validate(summary(f"'{START}' <= stat_date AND '{END}' >= stat_date"))
    assert validate(series("stat_date", "period"), "day")
    assert not validate(summary(WHERE))
    assert not validate(series(_date_bucket_expr("stat_date", "day", dialect)), "day")


def test_only_confirmed_date_of_the_actual_table_is_enough_for_closed_bounds_and_bare_grouping():
    sql = series("stat_date", "period", f"stat_date BETWEEN '{START}' AND '{END}'")
    kwargs = dict(dialect="postgresql", date_column=None, start=START, end=END, grain="day")
    assert not period_mismatch(sql, **kwargs, schema_cache=_schema("DATE"))
    assert period_mismatch(sql, **kwargs, schema_cache={})
    assert period_mismatch(sql, **kwargs, schema_cache=_schema("timestamp"))
    assert period_mismatch(sql.replace("sales", "archive.sales"), **kwargs, schema_cache=_schema("DATE"))
    ambiguous = {"tables": {"east.sales": _schema("DATE")["tables"]["sales"],
                            "west.sales": _schema("TEXT")["tables"]["sales"]}}
    assert period_mismatch(sql, **kwargs, schema_cache=ambiguous)
    assert not period_mismatch(sql.replace("sales", "east.sales"), **kwargs, schema_cache=ambiguous)


@pytest.mark.parametrize("group", ["1", "period", 's."STAT_DATE"'])
def test_sqlite_normalization_before_approval_matches_the_actual_days_and_preserves_other_conditions(group):
    from types import SimpleNamespace

    from app.chat import meaning

    source = SimpleNamespace(kind="sqlite", schema_cache=_schema("TEXT"))
    scope = dict(start=START, end=END, grain="day")
    sql = (f'SELECT s."STAT_DATE" AS period, SUM(amount) FROM sales AS s '
           f"WHERE s.stat_date BETWEEN '{START}' AND '{END}' AND zone = '东' GROUP BY {group} ORDER BY 1")
    tool = SimpleNamespace(metadata={"normalize_sql": lambda text: meaning.checked_sql(text, source, {}, scope)[0]})
    original = {"sql": sql, "limit": 50}
    assert meaning.sql_mismatch(sql, source, {}, scope)
    approved = meaning.normalize_query_args(tool, original)
    assert approved["limit"] == 50 and approved["sql"] != sql and original["sql"] == sql
    assert not meaning.sql_mismatch(approved["sql"], source, {}, scope)
    assert meaning.normalize_query_args(tool, approved) == approved
    assert meaning.normalize_query_args(None, original) == original
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE sales(stat_date TEXT, amount INT, zone TEXT)")
        conn.executemany("INSERT INTO sales VALUES (?,?,?)", [
            ("2025-12-28 23:59:59", 999, "东"), (START, 30, "东"), (START + " 13:15:00", 40, "东"),
            (END + "T23:59:59.999", 70, "东"), (END, 999, "西"), ("2026-01-05", 999, "东"),
        ])
        assert conn.execute(sql).fetchall() == [(START, 30), (START + " 13:15:00", 40)]
        result = conn.execute(approved["sql"])
        assert result.description[0][0] == "period"
        assert result.fetchall() == [(START, 70), (END, 70)]
    finally:
        conn.close()


def test_normalizing_a_single_day_preserves_labels_and_never_fixes_wrong_bounds_or_a_different_metric():
    from types import SimpleNamespace

    from app.chat import meaning

    source = SimpleNamespace(kind="sqlite", schema_cache={})
    scope = dict(start=END, end=END, grain="day")
    sql = f"SELECT stat_date, SUM(amount) FROM sales WHERE stat_date = '{END}' GROUP BY 1"
    actual, issue = meaning.checked_sql(sql, source, {}, scope)
    assert not issue and " AS stat_date" in actual and not meaning.sql_mismatch(actual, source, {}, scope)
    for bad in [sql.replace(END, START), sql.replace("= ", "> "), sql.replace("GROUP BY 1", "GROUP BY 2"),
                sql.replace(END, END + " 00:00:00"), sql.replace(" GROUP", " OR zone='东' GROUP")]:
        candidate, issue = meaning.checked_sql(bad, source, {}, scope)
        assert candidate == bad and issue
    assert meaning.checked_sql(sql, source, {}, {**scope, "metric_id": "net"})[1]


def test_text_midnight_bounds_can_exclude_date_rows_or_include_tomorrow():
    sql = summary(f"stat_date >= '{START} 00:00:00' AND stat_date < '2026-01-05 00:00:00'")
    assert period_mismatch(sql, dialect="sqlite", date_column=None, start=START, end=END,
                           grain="total", schema_cache=_schema("TEXT"))


JOINED = (
    "WITH totals AS (SELECT stat_date, item, SUM(amount) AS qty FROM adjustments GROUP BY stat_date, item) "
    "SELECT DATE(f.stat_date) AS period, SUM(f.amount + COALESCE(t.qty, 0)) AS revenue "
    "FROM sales f LEFT JOIN totals t ON t.item = f.item AND t.stat_date = f.stat_date "
    "WHERE f.stat_date >= '2025-12-29' AND f.stat_date < '2026-01-05' GROUP BY DATE(f.stat_date)"
)


def template_issue(sql, column="f.stat_date"):
    return period_mismatch(sql, dialect="sqlite", date_column=column, start=START, end=END, grain="day",
                           schema_cache={}, registered_template=True)


def test_only_a_compiled_metric_can_join_adjustments_on_the_business_day():
    assert check(JOINED, "day", column="f.stat_date")
    assert template_issue(JOINED, column="stat_date")
    assert template_issue(JOINED, column="t.stat_date")
    assert not template_issue(JOINED)


@pytest.mark.parametrize(("original", "change"), [
    ("WHERE f.stat_date", "WHERE t.stat_date"),
    ("AND f.stat_date <", "AND t.stat_date <"),
    ("AND f.stat_date < '2026-01-05'", ""),
    ("GROUP BY DATE(f.stat_date)", "GROUP BY DATE(t.stat_date)"),
    ("SELECT DATE(f.stat_date)", "SELECT DATE(t.stat_date)"),
    ("GROUP BY DATE(f.stat_date)", "GROUP BY SUBSTR(f.stat_date, 1, 7)"),
    ("FROM adjustments", "FROM adjustments WHERE stat_date <= '2026-01-01'"),
    ("t.item = f.item", "t.item = f.item AND f.stat_date < '2026-01-03'"),
    ("WHERE f.stat_date", "WHERE EXISTS (SELECT 1 FROM holidays) AND f.stat_date"),
    ("GROUP BY DATE(f.stat_date)", "GROUP BY DATE(f.stat_date) LIMIT 3"),
])
def test_compiled_template_must_prove_the_same_range_and_grouping(original, change):
    assert template_issue(JOINED.replace(original, change))
