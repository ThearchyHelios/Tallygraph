"""Dialect-aware quoting shared by metric SQL and the offline projection compiler."""
from __future__ import annotations

import re
from collections.abc import Mapping
from functools import lru_cache
from typing import Any

from sqlalchemy.dialects import oracle as oracle_dialect

from app.data import catalog
from app.data.names import name_key
from app.db.models import DataSource

_ORACLE_SIMPLE_IDENT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_$#]*$")


@lru_cache(maxsize=1)
def _oracle_reserved_words() -> frozenset[str]:
    try:
        return frozenset(str(w).lower() for w in oracle_dialect.dialect().identifier_preparer._reserved_words)
    except Exception:  # noqa: BLE001
        return frozenset({"date", "level", "number", "uid", "user", "comment", "group", "order", "size", "mode", "share"})


def _quote_single_part(part: str, kind: str | None, *, force_quote: bool = False, is_alias: bool = False) -> str:
    clean = str(part or "").strip()
    if not clean:
        return ""
    k = (kind or "").strip().lower()
    if k == "oracle":
        if force_quote:
            return '"' + clean.replace('"', '""') + '"'
        if _ORACLE_SIMPLE_IDENT_RE.match(clean):
            if clean.lower() in _oracle_reserved_words():
                val = clean if is_alias else clean.upper()
                return '"' + val.replace('"', '""') + '"'
            return clean
        return '"' + clean.replace('"', '""') + '"'
    q = "`" if k in ("mysql", "mariadb", "starrocks", "doris") else '"'
    return f"{q}{clean.replace(q, q + q)}{q}"


def _quote_ident(ident: str, kind: str | None, *, is_alias: bool = False) -> str:
    parts = [p.strip() for p in str(ident or "").split(".") if p.strip()]
    return ".".join(_quote_single_part(p, kind, is_alias=is_alias and idx == len(parts) - 1) for idx, p in enumerate(parts))


def _format_table_ref(source: DataSource, table_name: str) -> str:
    clean = str(table_name or "").strip()
    if not clean:
        return ""
    cache = source.schema_cache if isinstance(source.schema_cache, Mapping) else {}
    tables = cache.get("tables") if isinstance(cache, Mapping) else None
    if isinstance(tables, Mapping) and tables:
        resolved = catalog.resolve_table_name(cache, clean)
        if resolved and resolved in tables:
            meta = tables.get(resolved) or {}
            force_t = bool(meta.get("quote_name") is True)
            if "." in resolved:
                schema_part, tbl_part = resolved.split(".", 1)
            else:
                schema_part = str(meta.get("schema") or "").strip()
                tbl_part = resolved
            tbl_sql = _quote_single_part(tbl_part, source.kind, force_quote=force_t)
            if schema_part:
                return f"{_quote_single_part(schema_part, source.kind)}.{tbl_sql}"
            return tbl_sql
    return _quote_ident(clean, source.kind)


def _lookup_column_meta(source: DataSource, table_name: str, column_name: str) -> Mapping[str, Any] | None:
    cache = source.schema_cache if isinstance(source.schema_cache, Mapping) else {}
    tables = cache.get("tables") if isinstance(cache, Mapping) else None
    if not isinstance(tables, Mapping) or not tables:
        return None
    target = name_key(str(column_name or "").rsplit(".", 1)[-1])
    if not target:
        return None
    if table_name:
        resolved = catalog.resolve_table_name(cache, table_name) or table_name
        tinfo = tables.get(resolved) or {}
        for col in tinfo.get("columns") or []:
            if isinstance(col, Mapping) and name_key(str(col.get("name") or "")) == target:
                return col
    for tinfo in tables.values():
        if not isinstance(tinfo, Mapping):
            continue
        for col in tinfo.get("columns") or []:
            if isinstance(col, Mapping) and name_key(str(col.get("name") or "")) == target:
                return col
    return None


def _format_col_ref(source: DataSource, table_name: str, col_expr: str) -> str:
    parts = [p.strip() for p in str(col_expr or "").split(".") if p.strip()]
    if not parts:
        return ""
    col_meta = _lookup_column_meta(source, table_name, parts[-1])
    force_col = bool(col_meta and col_meta.get("quote_name") is True)
    col_name = str(col_meta["name"]) if (force_col and col_meta and col_meta.get("name")) else parts[-1]
    if len(parts) == 1:
        return _quote_single_part(col_name, source.kind, force_quote=force_col)
    prefix = ".".join(_quote_single_part(p, source.kind) for p in parts[:-1])
    return f"{prefix}.{_quote_single_part(col_name, source.kind, force_quote=force_col)}"
