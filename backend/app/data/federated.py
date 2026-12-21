"""跨源列式联邦查询引擎（DuckDB 向量化 + 磁盘溢写 SQLite 双引擎自动切换）。

优先使用 DuckDB（支持窗口分析、GROUPING SETS / CUBE、Parquet 与 JSONL 扫描）；
当运行环境未安装 duckdb 时，自动回退至受限临时目录磁盘 SQLite，避免内存库撑爆进程，
支持单表最高 FEDERATED_MAX_ROWS（50,000）行的跨数据源关联分析。
"""
from __future__ import annotations

import asyncio
import importlib
import json
import sqlite3
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from app.data.engine import RowCollector, _DqsOffConnection
import re
from app.data.guard import QueryLimits, SqlRejected, check, first_verb

_ALIAS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_RESERVED_ALIAS = frozenset({
    "select", "from", "where", "join", "on", "group", "order", "by", "having", "limit",
    "union", "with", "as", "and", "or", "not", "null", "true", "false", "table", "into",
    "insert", "update", "delete", "drop", "create", "alter", "pragma", "attach", "detach",
})


def alias_problem(alias: Any) -> str | None:
    if not isinstance(alias, str) or not alias:
        return "别名不能为空"
    if not _ALIAS_RE.match(alias):
        return "别名只能使用英文字母、数字和下划线，且不能以数字开头（最长 64 字符）"
    if alias.lower() in _RESERVED_ALIAS or alias.lower().startswith("sqlite_"):
        return "别名不能使用 SQL 保留关键字或 sqlite_ 前缀"
    return None

FEDERATED_MAX_ROWS = 50_000
_BATCH_SIZE = 2_000
_PROGRESS_STEPS = 10_000

_SQLITE_ALLOWED_ACTIONS = frozenset({
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    getattr(sqlite3, "SQLITE_RECURSIVE", 33),
})


class FederatedError(ValueError):
    """跨源联邦查询的输入或执行契约错误。"""


def has_duckdb() -> bool:
    """检测当前 Python 环境是否已安装可用的 duckdb。"""
    try:
        mod = importlib.import_module("duckdb")
        return callable(getattr(mod, "connect", None))
    except Exception:  # noqa: BLE001
        return False


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _sqlite_authorizer(action: int, arg1: str | None, arg2: str | None,
                       db_name: str | None, trigger: str | None) -> int:
    if action in _SQLITE_ALLOWED_ACTIONS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


@dataclass
class FederatedTable:
    """装入联邦查询引擎的一路表数据或本地列式文件。"""

    alias: str
    columns: list[str] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)
    column_types: dict[str, str] | None = None
    source: str | None = None
    parquet_path: str | None = None
    jsonl_path: str | None = None


@dataclass
class FederatedResult:
    """跨源联邦查询结果。"""

    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    truncated: bool
    elapsed_ms: int
    sql: str
    backend: str
    column_types: dict[str, str] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "columns": self.columns,
            "rows": self.rows,
            "row_count": self.row_count,
            "truncated": self.truncated,
            "elapsed_ms": self.elapsed_ms,
            "sql": self.sql,
            "backend": self.backend,
        }
        if self.column_types:
            out["column_types"] = self.column_types
        return out


def _normalize_table(item: FederatedTable | Mapping[str, Any]) -> FederatedTable:
    if isinstance(item, FederatedTable):
        return item
    if isinstance(item, Mapping):
        return FederatedTable(
            alias=str(item.get("alias") or ""),
            columns=[str(c) for c in (item.get("columns") or [])],
            rows=[list(r) for r in (item.get("rows") or [])],
            column_types=dict(item["column_types"]) if isinstance(item.get("column_types"), Mapping) else None,
            source=str(item["source"]) if item.get("source") is not None else None,
            parquet_path=str(item["parquet_path"]) if item.get("parquet_path") else None,
            jsonl_path=str(item["jsonl_path"]) if item.get("jsonl_path") else None,
        )
    raise FederatedError("联邦查询输入项格式无效")


def _infer_sqlite_affinity(tbl: FederatedTable, col_idx: int, col_name: str) -> str:
    declared = (tbl.column_types or {}).get(col_name, "").lower()
    if declared in ("number", "numeric", "real", "float", "double", "decimal"):
        return "NUMERIC"
    if declared in ("integer", "int", "bigint", "smallint"):
        return "INTEGER"
    saw_int = False
    saw_float = False
    for row in tbl.rows[:1000]:
        if col_idx >= len(row):
            continue
        v = row[col_idx]
        if v is None:
            continue
        if isinstance(v, bool):
            return "TEXT"
        if isinstance(v, int):
            saw_int = True
        elif isinstance(v, (float, Decimal)):
            saw_float = True
        else:
            return "TEXT"
    if saw_float:
        return "NUMERIC"
    if saw_int:
        return "INTEGER"
    return "TEXT"


def _infer_duckdb_type(tbl: FederatedTable, col_idx: int, col_name: str) -> str:
    aff = _infer_sqlite_affinity(tbl, col_idx, col_name)
    if aff == "INTEGER":
        return "BIGINT"
    if aff == "NUMERIC":
        return "DOUBLE"
    return "VARCHAR"


def _coerce_value(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float, str)):
        return v
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, (bytes, bytearray, memoryview)):
        return bytes(v).hex()
    return json.dumps(v, ensure_ascii=False, default=str)


def _infer_result_column_types(columns: list[str], rows: list[list[Any]]) -> dict[str, str]:
    types: dict[str, str] = {}
    for idx, col in enumerate(columns):
        kind: str | None = None
        for row in rows:
            if idx >= len(row):
                continue
            val = row[idx]
            if val is None:
                continue
            if isinstance(val, bool):
                kind = "boolean"
                break
            if isinstance(val, (int, float, Decimal)):
                kind = "number"
            else:
                kind = "text"
                break
        if kind:
            types[col] = kind
    return types


def _validate_inputs(tables: Sequence[FederatedTable], max_rows: int) -> None:
    if not tables:
        raise FederatedError("跨源联邦查询至少需要一个输入表")
    seen_aliases: set[str] = set()
    for tbl in tables:
        if reason := alias_problem(tbl.alias):
            raise FederatedError(f"输入别名「{tbl.alias}」无效：{reason}")
        lower = tbl.alias.lower()
        if lower in seen_aliases:
            raise FederatedError(f"输入别名「{tbl.alias}」重复")
        seen_aliases.add(lower)

        if tbl.parquet_path or tbl.jsonl_path:
            continue

        if not tbl.columns:
            raise FederatedError(f"输入「{tbl.alias}」没有任何列")
        seen_cols: set[str] = set()
        for col in tbl.columns:
            if not col or not str(col).strip():
                raise FederatedError(f"输入「{tbl.alias}」包含空列名")
            ckey = col.lower()
            if ckey in seen_cols:
                raise FederatedError(f"输入「{tbl.alias}」存在重复列名「{col}」，请在输入查询中用 AS 区分别名")
            seen_cols.add(ckey)

        if len(tbl.rows) > max_rows:
            raise FederatedError(
                f"输入「{tbl.alias}」返回超过 {max_rows:,} 行上限，请先在源端 SQL 中聚合或过滤"
            )


def _load_jsonl_into_table(path: str, max_rows: int) -> tuple[list[str], list[list[Any]]]:
    p = Path(path)
    if not p.is_file():
        raise FederatedError(f"找不到 JSONL 数据文件：{path}")
    records: list[dict[str, Any]] = []
    columns: list[str] = []
    seen_cols: set[str] = set()
    with p.open("r", encoding="utf-8") as fh:
        for line in fh:
            s = line.strip()
            if not s:
                continue
            if len(records) >= max_rows:
                raise FederatedError(f"JSONL 文件超过单表 {max_rows:,} 行上限")
            obj = json.loads(s)
            if not isinstance(obj, dict):
                raise FederatedError("JSONL 每行必须是 JSON 对象")
            for k in obj:
                if k not in seen_cols:
                    seen_cols.add(k)
                    columns.append(k)
            records.append(obj)
    if not columns:
        raise FederatedError("JSONL 数据文件为空或没有列")
    rows = [[rec.get(c) for c in columns] for rec in records]
    return columns, rows


class FederatedEngine:
    """跨源列式联邦查询引擎（自动选择 DuckDB 或磁盘溢写临时 SQLite）。"""

    def __init__(
        self,
        *,
        backend: Literal["auto", "duckdb", "sqlite"] = "auto",
        prefer_duckdb: bool | None = None,
        max_rows_per_table: int = FEDERATED_MAX_ROWS,
    ) -> None:
        if prefer_duckdb is False and backend == "auto":
            backend = "sqlite"
        elif prefer_duckdb is True and backend == "auto":
            backend = "duckdb" if has_duckdb() else "sqlite"
        if backend not in ("auto", "duckdb", "sqlite"):
            raise ValueError(f"未知联邦执行引擎类型：{backend}")
        self._requested_backend = backend
        self.max_rows_per_table = max_rows_per_table

    @property
    def active_backend(self) -> Literal["duckdb", "sqlite"]:
        if self._requested_backend == "duckdb":
            if not has_duckdb():
                raise FederatedError("当前环境未安装 duckdb，无法强制使用 DuckDB 引擎")
            return "duckdb"
        if self._requested_backend == "sqlite":
            return "sqlite"
        return "duckdb" if has_duckdb() else "sqlite"

    def execute(
        self,
        tables: Sequence[FederatedTable | Mapping[str, Any]],
        join_sql: str,
        *,
        limits: QueryLimits = QueryLimits(),
    ) -> FederatedResult:
        normalized = [_normalize_table(t) for t in tables]
        _validate_inputs(normalized, self.max_rows_per_table)

        chosen = self.active_backend
        dialect = "postgres" if chosen == "duckdb" else "sqlite"
        statement = check(join_sql, readonly=True, source_name="跨源联邦查询", dialect=dialect)
        if first_verb(statement, dialect=dialect) not in ("select", "with"):
            raise SqlRejected("跨源联邦查询只允许 SELECT 查询")

        if chosen == "duckdb":
            return self._execute_duckdb(normalized, statement, limits=limits)
        return self._execute_sqlite(normalized, statement, limits=limits)

    async def run(
        self,
        tables: Sequence[FederatedTable | Mapping[str, Any]],
        join_sql: str,
        *,
        limits: QueryLimits = QueryLimits(),
    ) -> FederatedResult:
        return await asyncio.to_thread(self.execute, tables, join_sql, limits=limits)

    def _execute_duckdb(
        self,
        tables: list[FederatedTable],
        statement: str,
        *,
        limits: QueryLimits,
    ) -> FederatedResult:
        duckdb = importlib.import_module("duckdb")
        started = time.perf_counter()
        with tempfile.TemporaryDirectory(prefix="agentlab_fed_duck_") as tmpdir:
            conn = duckdb.connect(database=":memory:")
            try:
                escaped_tmp = tmpdir.replace("'", "''")
                try:
                    conn.execute(f"SET temp_directory = '{escaped_tmp}'")
                    conn.execute("SET memory_limit = '512MB'")
                    conn.execute("SET threads = 2")
                except Exception:  # noqa: BLE001 - 兼容测试替身连接
                    pass

                for tbl in tables:
                    q_alias = _quote_ident(tbl.alias)
                    if tbl.parquet_path:
                        p = str(Path(tbl.parquet_path).resolve()).replace("'", "''")
                        cnt_row = conn.execute(f"SELECT COUNT(*) FROM read_parquet('{p}')").fetchone()
                        if cnt_row and int(cnt_row[0]) > self.max_rows_per_table:
                            raise FederatedError(
                                f"Parquet 输入「{tbl.alias}」超过 {self.max_rows_per_table:,} 行上限"
                            )
                        conn.execute(f"CREATE VIEW {q_alias} AS SELECT * FROM read_parquet('{p}')")
                        continue
                    if tbl.jsonl_path:
                        p = str(Path(tbl.jsonl_path).resolve()).replace("'", "''")
                        cnt_row = conn.execute(f"SELECT COUNT(*) FROM read_json_auto('{p}')").fetchone()
                        if cnt_row and int(cnt_row[0]) > self.max_rows_per_table:
                            raise FederatedError(
                                f"JSONL 输入「{tbl.alias}」超过 {self.max_rows_per_table:,} 行上限"
                            )
                        conn.execute(f"CREATE VIEW {q_alias} AS SELECT * FROM read_json_auto('{p}')")
                        continue

                    col_defs = ", ".join(
                        f"{_quote_ident(col)} {_infer_duckdb_type(tbl, idx, col)}"
                        for idx, col in enumerate(tbl.columns)
                    )
                    conn.execute(f"CREATE TABLE {q_alias} ({col_defs})")
                    if tbl.rows:
                        placeholders = ", ".join(["?"] * len(tbl.columns))
                        ins_sql = f"INSERT INTO {q_alias} VALUES ({placeholders})"
                        width = len(tbl.columns)
                        for offset in range(0, len(tbl.rows), _BATCH_SIZE):
                            batch = [
                                [
                                    _coerce_value(row[i]) if i < len(row) else None
                                    for i in range(width)
                                ]
                                for row in tbl.rows[offset:offset + _BATCH_SIZE]
                            ]
                            conn.executemany(ins_sql, batch)

                # 数据装载完毕后关闭外部文件访问，阻止查询语句直接读取宿主机任意路径或发起外部请求
                try:
                    conn.execute("SET enable_external_access = false")
                except Exception:  # noqa: BLE001
                    pass

                cur = conn.execute(statement)
                columns = [str(desc[0]) for desc in (cur.description or [])]
                collector = RowCollector(limits)
                deadline = time.monotonic() + limits.timeout_seconds
                while True:
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"跨源联邦查询超过 {limits.timeout_seconds}s 上限，已中止")
                    chunk = cur.fetchmany(256)
                    if not chunk:
                        break
                    if not collector.push_many(chunk):
                        break
            finally:
                conn.close()

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        col_types = _infer_result_column_types(columns, collector.rows)
        return FederatedResult(
            columns=columns,
            rows=collector.rows,
            row_count=len(collector.rows),
            truncated=collector.truncated,
            elapsed_ms=elapsed_ms,
            sql=statement,
            backend="duckdb",
            column_types=col_types,
        )

    def _execute_sqlite(
        self,
        tables: list[FederatedTable],
        statement: str,
        *,
        limits: QueryLimits,
    ) -> FederatedResult:
        started = time.perf_counter()
        with tempfile.TemporaryDirectory(prefix="agentlab_fed_sqlite_") as tmpdir:
            db_file = Path(tmpdir) / "federated.db"
            conn = sqlite3.connect(str(db_file), factory=_DqsOffConnection, isolation_level=None)
            try:
                conn.execute("PRAGMA journal_mode = OFF")
                conn.execute("PRAGMA synchronous = OFF")
                conn.execute("PRAGMA temp_store = FILE")

                for tbl in tables:
                    cols = tbl.columns
                    rows = tbl.rows
                    if tbl.parquet_path:
                        from app.data.engine import read_parquet_table

                        cols, rows = read_parquet_table(tbl.parquet_path, max_rows=self.max_rows_per_table)
                        tbl = FederatedTable(alias=tbl.alias, columns=cols, rows=rows)
                    elif tbl.jsonl_path:
                        cols, rows = _load_jsonl_into_table(tbl.jsonl_path, self.max_rows_per_table)
                        tbl = FederatedTable(alias=tbl.alias, columns=cols, rows=rows)

                    q_alias = _quote_ident(tbl.alias)
                    col_defs = ", ".join(
                        f"{_quote_ident(col)} {_infer_sqlite_affinity(tbl, idx, col)}"
                        for idx, col in enumerate(cols)
                    )
                    conn.execute("BEGIN")
                    conn.execute(f"CREATE TABLE {q_alias} ({col_defs})")
                    if rows:
                        placeholders = ", ".join(["?"] * len(cols))
                        ins_sql = f"INSERT INTO {q_alias} VALUES ({placeholders})"
                        width = len(cols)
                        for offset in range(0, len(rows), _BATCH_SIZE):
                            batch = [
                                tuple(
                                    _coerce_value(row[i]) if i < len(row) else None
                                    for i in range(width)
                                )
                                for row in rows[offset:offset + _BATCH_SIZE]
                            ]
                            conn.executemany(ins_sql, batch)
                    conn.execute("COMMIT")

                conn.execute("PRAGMA query_only = 1")
                conn.set_authorizer(_sqlite_authorizer)
                deadline = time.monotonic() + limits.timeout_seconds
                timed_out = False

                def _check_deadline() -> int:
                    nonlocal timed_out
                    if time.monotonic() > deadline:
                        timed_out = True
                        return 1
                    return 0

                conn.set_progress_handler(_check_deadline, _PROGRESS_STEPS)
                try:
                    cur = conn.execute(statement)
                    columns = [str(desc[0]) for desc in (cur.description or [])]
                    collector = RowCollector(limits)
                    while True:
                        chunk = cur.fetchmany(256)
                        if not chunk:
                            break
                        if not collector.push_many(chunk):
                            break
                except sqlite3.OperationalError as exc:
                    if timed_out:
                        raise TimeoutError(f"跨源联邦查询超过 {limits.timeout_seconds}s 上限，已中止") from exc
                    raise
                finally:
                    conn.set_progress_handler(None, 0)
            finally:
                conn.close()

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        col_types = _infer_result_column_types(columns, collector.rows)
        return FederatedResult(
            columns=columns,
            rows=collector.rows,
            row_count=len(collector.rows),
            truncated=collector.truncated,
            elapsed_ms=elapsed_ms,
            sql=statement,
            backend="sqlite",
            column_types=col_types,
        )


__all__ = [
    "FEDERATED_MAX_ROWS",
    "FederatedEngine",
    "FederatedError",
    "FederatedResult",
    "FederatedTable",
    "has_duckdb",
]
