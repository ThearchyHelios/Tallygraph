"""Declarative roles and join paths must govern every SQL branch."""
import sqlite3

import pytest

from app.modeling.compiler import compile_executable_metric_from_rules


def bindings():
    return dict(
        fact_table="stats", date_column="d", dim_columns=["area", "item", "segment"],
        object_join_cols=["area", "item"], subgrain_col="segment",
        numerator_col="n", denominator_col="capacity", denominator_shift_col="wrong",
        denominator_is_capacity_ceiling=False,
    )


@pytest.mark.parametrize("repeat,expected", [(True, 60), (False, 30)])
def test_declared_role_beats_inferred_name_and_alternate_column(repeat, expected):
    result = compile_executable_metric_from_rules(
        dict(bindings(), denominator_is_capacity_ceiling=repeat), {"capacity_dedup_rule": "by_grain"}
    )
    stmt = result["sql_template"]
    for name in ["select_dims", "group_by", "and_where", "order_by"]:
        stmt = stmt.replace("{{" + name + "}}", "")
    with sqlite3.connect(":memory:") as conn:
        conn.execute("CREATE TABLE stats(d, area, item, segment, n, capacity, wrong)")
        conn.execute("INSERT INTO stats VALUES(1,1,1,1,10,50,4),(1,1,1,1,20,50,4)")
        assert conn.execute(stmt).fetchone()[0] == expected
    assert result["reconcile_spec"]["denominator_sql"] == ("MAX" if repeat else "SUM") + "(f.capacity)"


def test_missing_parent_or_unbound_daily_role_is_blocking():
    b = bindings()
    b["deduction"] = dict(table="offsets", amount_col="q", occurrence_date_col="d", join_pairs=[("item","item")])
    result = compile_executable_metric_from_rules(b, {"capacity_dedup_rule": "once_per_period"})
    assert not result["sql_template"]
    assert {i["code"] for i in result["issues"]} == {"JOIN_PATH_INCOMPLETE", "DENOMINATOR_BINDING_REQUIRED"}
    b["deduction"]["join_pairs"].append(("area", "area"))
    assert not compile_executable_metric_from_rules(b, {})["issues"]


@pytest.mark.parametrize("day", [True, False])
def test_never_allocate_coarse_values_to_slices(day):
    from app.data.semantic_metrics import MetricInvalid, compile_metric_sql, normalize_dimension
    from app.db.models import DataSource

    b = bindings()
    b["dimensions"] = [{"key": k, "column": k} for k in b["dim_columns"]]
    b["deduction"] = dict(table="offsets", amount_col="q", occurrence_date_col="d",
                          join_pairs=[("item", "item"), ("area", "area")])
    b["denominator_day_col"] = "wrong"
    result = compile_executable_metric_from_rules(b, {"capacity_dedup_rule": "once_per_period"} if day else {})
    assert not result["issues"]
    dims = [normalize_dimension(d) for d in result["dimensions"]]
    assert dims[-1]["contribution_only"] and not dims[0].get("contribution_only")
    source = DataSource(kind="sqlite", name="isolation")
    for kwargs in ({"group_by": ["segment"]}, {"filters": {"segment": "p"}}):
        with pytest.raises(MetricInvalid, match="同粒度"):
            compile_metric_sql(result, source=source, entities=[], **kwargs)
    query, _ = compile_metric_sql(result, source=source, entities=[], group_by=["area"])
    with sqlite3.connect(":memory:") as conn:
        conn.execute("CREATE TABLE stats(d, area, item, segment, n, capacity, wrong)")
        conn.execute("CREATE TABLE offsets(d, area, item, q)")
        conn.execute("INSERT INTO offsets VALUES(1,1,1,5)")
        conn.execute("INSERT INTO stats VALUES(1,1,1,1,10,50,80),(1,1,1,2,20,50,80)")
        assert conn.execute(query).fetchone() == (1, 31.25 if day else 25)
