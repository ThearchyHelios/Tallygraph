"""分页 REST / 多维表 API 连接器与本地 SQLite 增量幂等落表同步。

所有出站 HTTP 请求强制经 app.tools.net.safe_request 执行，内置 DNS 重绑定与内网地址 SSRF 防护；
支持 page / offset / cursor 三种翻页模式，兼容飞书多维表（data.items + record_id/fields）与通用 JSON 数组，
按 pk_column 主键与可选 watermark_column 水位线幂等 Upsert 到本地 SQLite 数据源文件中。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx

from app.data.engine import open_checked_sqlite
from app.tools.net import UnsafeUrlError, safe_request

API_SYNC_OPTION = "api_sync"
_DEFAULT_MAX_PAGES = 50
_HARD_MAX_PAGES = 500
_DEFAULT_PAGE_SIZE = 100
_IDENT_RE = re.compile(r"^[A-Za-z_\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff]{0,63}$")


class ApiSyncError(ValueError):
    """分页 API 同步配置或上游响应结构错误。"""


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _validate_ident(name: str, what: str) -> str:
    cleaned = (name or "").strip()
    if not cleaned or not _IDENT_RE.match(cleaned) or cleaned.lower().startswith("sqlite_"):
        raise ApiSyncError(f"{what}「{name}」不合法：请使用字母、汉字、数字或下划线，且不能以数字或 sqlite_ 开头")
    return cleaned


def _extract_by_pointer(data: Any, pointer: str | None) -> tuple[bool, Any]:
    """按 RFC 6901 JSON Pointer（如 /data/items）或点号路径（如 data.items）提取字段。"""
    if not pointer:
        return False, None
    p = pointer.strip()
    if not p or p == "/":
        return True, data
    if p.startswith("/"):
        parts = [seg.replace("~1", "/").replace("~0", "~") for seg in p.lstrip("/").split("/")]
    else:
        parts = [seg for seg in p.split(".") if seg]

    cur = data
    for part in parts:
        if isinstance(cur, dict):
            if part not in cur:
                return False, None
            cur = cur[part]
        elif isinstance(cur, list):
            try:
                idx = int(part)
            except ValueError:
                return False, None
            if idx < 0 or idx >= len(cur):
                return False, None
            cur = cur[idx]
        else:
            return False, None
    return True, cur


def _extract_items(body: Any, items_pointer: str | None) -> list[dict[str, Any]]:
    if items_pointer:
        found, val = _extract_by_pointer(body, items_pointer)
        if not found or val is None:
            return []
        if not isinstance(val, list):
            raise ApiSyncError(f"路径「{items_pointer}」指向的值不是 JSON 数组")
        return [r for r in val if isinstance(r, dict)]

    if isinstance(body, list):
        return [r for r in body if isinstance(r, dict)]

    if isinstance(body, dict):
        data_node = body.get("data")
        if isinstance(data_node, list):
            return [r for r in data_node if isinstance(r, dict)]
        if isinstance(data_node, dict):
            for key in ("items", "records", "list", "rows", "results"):
                sub = data_node.get(key)
                if isinstance(sub, list):
                    return [r for r in sub if isinstance(r, dict)]
                if sub is None and key in data_node:
                    return []
        for key in ("items", "records", "results", "rows", "list"):
            top = body.get(key)
            if isinstance(top, list):
                return [r for r in top if isinstance(r, dict)]
            if top is None and key in body:
                return []

    raise ApiSyncError("无法从接口响应中识别记录数组，请检查响应格式或指定 items_pointer")


def _normalize_record(raw: dict[str, Any], *, unwrap_feishu: bool) -> dict[str, Any]:
    """展平飞书多维表 {record_id, fields: {...}} 结构并保持通用字典兼容。"""
    if unwrap_feishu and isinstance(raw.get("fields"), dict):
        outer = {k: v for k, v in raw.items() if k != "fields"}
        return {**outer, **raw["fields"]}
    return dict(raw)


def _extract_has_more(body: Any, has_more_pointer: str | None) -> bool | None:
    if has_more_pointer:
        found, val = _extract_by_pointer(body, has_more_pointer)
        return bool(val) if found and val is not None else None
    if isinstance(body, dict):
        if isinstance(body.get("has_more"), bool):
            return body["has_more"]
        data_node = body.get("data")
        if isinstance(data_node, dict) and isinstance(data_node.get("has_more"), bool):
            return data_node["has_more"]
    return None


def _extract_cursor(body: Any, cursor_pointer: str | None) -> str | None:
    if cursor_pointer:
        found, val = _extract_by_pointer(body, cursor_pointer)
        if not found or val is None or val == "":
            return None
        return str(val)
    if isinstance(body, dict):
        data_node = body.get("data")
        if isinstance(data_node, dict):
            for key in ("page_token", "next_cursor", "cursor", "next_page_token"):
                val = data_node.get(key)
                if val is not None and str(val) != "":
                    return str(val)
        for key in ("next_cursor", "page_token", "cursor", "next_page_token"):
            val = body.get(key)
            if val is not None and str(val) != "":
                return str(val)
    return None


def _coerce_sqlite_cell(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, bool):
        return 1 if val else 0
    if isinstance(val, (int, float, str)):
        return val
    return json.dumps(val, ensure_ascii=False, default=str)


def _infer_col_type(values: list[Any]) -> str:
    saw_int = False
    saw_float = False
    for v in values:
        if v is None:
            continue
        if isinstance(v, bool):
            saw_int = True
        elif isinstance(v, int):
            saw_int = True
        elif isinstance(v, float):
            saw_float = True
        else:
            return "TEXT"
    if saw_float:
        return "REAL"
    if saw_int:
        return "INTEGER"
    return "TEXT"


def _wm_compare(a: Any, b: Any) -> int:
    """比较两个水位线值：a > b 返回 1，a == b 返回 0，a < b 返回 -1。"""
    if isinstance(a, (int, float)) and not isinstance(a, bool) and isinstance(b, (int, float)) and not isinstance(b, bool):
        return 1 if a > b else (-1 if a < b else 0)
    sa, sb = str(a), str(b)
    return 1 if sa > sb else (-1 if sa < sb else 0)


def _read_existing_watermark(db_path: str, table_name: str, watermark_column: str | None) -> Any:
    if not watermark_column or not os.path.isfile(db_path):
        return None
    conn = open_checked_sqlite(db_path, readonly=True)
    try:
        tbl_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        ).fetchone()
        if not tbl_exists:
            return None
        existing_cols = {
            str(r[1]).lower(): str(r[1])
            for r in conn.execute(f"PRAGMA table_info({_quote_ident(table_name)})").fetchall()
        }
        actual_wm = existing_cols.get(watermark_column.lower())
        if not actual_wm:
            return None
        row = conn.execute(
            f"SELECT MAX({_quote_ident(actual_wm)}) FROM {_quote_ident(table_name)}"
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def _upsert_records_sync(
    db_path: str,
    table_name: str,
    pk_column: str,
    watermark_column: str | None,
    records: list[dict[str, Any]],
) -> tuple[int, int, Any]:
    """在本地 SQLite 中建表/自动加列并按主键与水位线幂等 Upsert。返回 (upserted_rows, total_rows, max_watermark)。"""
    parent = Path(db_path).parent
    parent.mkdir(parents=True, exist_ok=True)

    conn = open_checked_sqlite(db_path, readonly=False)
    try:
        q_table = _quote_ident(table_name)
        tbl_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        ).fetchone()

        if not records and not tbl_exists:
            conn.execute(f"CREATE TABLE {q_table} ({_quote_ident(pk_column)} TEXT PRIMARY KEY)")
            conn.commit()
            return 0, 0, None

        col_order: list[str] = [pk_column]
        seen_lower: set[str] = {pk_column.lower()}
        for rec in records:
            for k in rec:
                ck = _validate_ident(str(k), "列名")
                if ck.lower() not in seen_lower:
                    seen_lower.add(ck.lower())
                    col_order.append(ck)

        if watermark_column and watermark_column.lower() not in seen_lower:
            seen_lower.add(watermark_column.lower())
            col_order.append(watermark_column)

        if not tbl_exists:
            col_defs = []
            for col in col_order:
                vals = [rec.get(col) for rec in records]
                ctype = _infer_col_type(vals)
                if col.lower() == pk_column.lower():
                    col_defs.append(f"{_quote_ident(col)} {ctype} PRIMARY KEY")
                else:
                    col_defs.append(f"{_quote_ident(col)} {ctype}")
            conn.execute(f"CREATE TABLE {q_table} ({', '.join(col_defs)})")
        else:
            existing_info = conn.execute(f"PRAGMA table_info({q_table})").fetchall()
            existing_map = {str(r[1]).lower(): str(r[1]) for r in existing_info}
            # 对齐已有列名的大小写
            aligned_order: list[str] = []
            for col in col_order:
                if col.lower() in existing_map:
                    aligned_order.append(existing_map[col.lower()])
                else:
                    vals = [rec.get(col) for rec in records]
                    ctype = _infer_col_type(vals)
                    conn.execute(f"ALTER TABLE {q_table} ADD COLUMN {_quote_ident(col)} {ctype}")
                    existing_map[col.lower()] = col
                    aligned_order.append(col)
            col_order = aligned_order
            pk_column = existing_map.get(pk_column.lower(), pk_column)
            if watermark_column:
                watermark_column = existing_map.get(watermark_column.lower(), watermark_column)

        upserted = 0
        if records:
            q_cols = ", ".join(_quote_ident(c) for c in col_order)
            placeholders = ", ".join(["?"] * len(col_order))
            non_pk_cols = [c for c in col_order if c.lower() != pk_column.lower()]
            if non_pk_cols:
                set_clause = ", ".join(
                    f"{_quote_ident(c)} = excluded.{_quote_ident(c)}" for c in non_pk_cols
                )
                where_guard = ""
                if watermark_column:
                    q_wm = _quote_ident(watermark_column)
                    where_guard = (
                        f" WHERE {q_table}.{q_wm} IS NULL"
                        f" OR excluded.{q_wm} IS NULL"
                        f" OR excluded.{q_wm} >= {q_table}.{q_wm}"
                    )
                upsert_sql = (
                    f"INSERT INTO {q_table} ({q_cols}) VALUES ({placeholders}) "
                    f"ON CONFLICT({_quote_ident(pk_column)}) DO UPDATE SET {set_clause}{where_guard}"
                )
            else:
                upsert_sql = (
                    f"INSERT INTO {q_table} ({q_cols}) VALUES ({placeholders}) "
                    f"ON CONFLICT({_quote_ident(pk_column)}) DO NOTHING"
                )

            rows_to_write: list[tuple[Any, ...]] = []
            for rec in records:
                # 大小写不敏感提取字段
                rec_ci = {str(k).lower(): v for k, v in rec.items()}
                pk_val = rec_ci.get(pk_column.lower())
                if pk_val is None or str(pk_val) == "":
                    raise ApiSyncError(f"同步记录缺少主键字段「{pk_column}」")
                rows_to_write.append(
                    tuple(_coerce_sqlite_cell(rec_ci.get(c.lower())) for c in col_order)
                )

            before_changes = conn.total_changes
            conn.executemany(upsert_sql, rows_to_write)
            upserted = conn.total_changes - before_changes

        conn.commit()
        total_row = conn.execute(f"SELECT COUNT(*) FROM {q_table}").fetchone()
        total_count = int(total_row[0]) if total_row else 0
        max_wm = None
        if watermark_column:
            wm_row = conn.execute(
                f"SELECT MAX({_quote_ident(watermark_column)}) FROM {q_table}"
            ).fetchone()
            max_wm = wm_row[0] if wm_row else None
        return upserted, total_count, max_wm
    finally:
        conn.close()


async def sync_paginated_api_to_sqlite(
    db_path: str,
    url: str,
    *,
    table_name: str = "api_records",
    method: str = "GET",
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    json_body: Any = None,
    pagination: dict[str, Any] | None = None,
    pk_column: str = "id",
    watermark_column: str | None = None,
    watermark_param: str | None = None,
    initial_watermark: Any = None,
    items_pointer: str | None = None,
    unwrap_feishu_fields: bool = True,
    client: httpx.AsyncClient | None = None,
    timeout: int | None = None,
) -> dict[str, Any]:
    """经 safe_request 分页拉取外部 JSON 接口并幂等增量同步到本地 SQLite 表。"""
    if not db_path or db_path == ":memory:":
        raise ApiSyncError("目标 SQLite 数据源路径不能为空")
    table_name = _validate_ident(table_name, "目标表名")
    pk_column = _validate_ident(pk_column, "主键列名")
    if watermark_column:
        watermark_column = _validate_ident(watermark_column, "水位线列名")

    method_upper = (method or "GET").strip().upper()
    if method_upper not in ("GET", "POST"):
        raise ApiSyncError(f"分页同步仅支持 GET 或 POST 请求，当前为：{method}")

    pag = dict(pagination or {})
    mode = str(pag.get("mode") or ("page" if pag else "none")).strip().lower()
    if mode not in ("none", "page", "offset", "cursor"):
        raise ApiSyncError(f"不支持的分页模式：{mode}（支持 page、offset、cursor）")

    max_pages = min(max(1, int(pag.get("max_pages", _DEFAULT_MAX_PAGES))), _HARD_MAX_PAGES)
    explicit_size = pag.get("page_size") or pag.get("limit")
    page_size = int(explicit_size) if explicit_size is not None else _DEFAULT_PAGE_SIZE
    eff_items_pointer = items_pointer or pag.get("items_pointer")
    has_more_pointer = pag.get("has_more_pointer")
    cursor_pointer = pag.get("cursor_pointer")

    prev_watermark = await asyncio.to_thread(
        _read_existing_watermark, db_path, table_name, watermark_column
    )
    effective_wm = prev_watermark if prev_watermark is not None else initial_watermark

    base_params: dict[str, Any] = dict(params or {})
    if watermark_param and effective_wm is not None:
        base_params.setdefault(watermark_param, effective_wm)

    collected: list[dict[str, Any]] = []
    pages_fetched = 0
    fetched_rows = 0

    current_page = int(pag.get("start_page", 1))
    current_offset = int(pag.get("start_offset", 0))
    current_cursor: str | None = str(pag["initial_cursor"]) if pag.get("initial_cursor") else None
    last_page_signature: str | None = None

    for page_idx in range(max_pages if mode != "none" else 1):
        req_params = dict(base_params)
        req_json = json.loads(json.dumps(json_body)) if json_body is not None else None

        if mode == "page":
            page_param = str(pag.get("page_param") or "page")
            size_param = pag.get("size_param", "page_size")
            target_dict = req_json if (pag.get("in_body") and isinstance(req_json, dict)) else req_params
            target_dict[page_param] = current_page
            if size_param:
                target_dict[str(size_param)] = page_size
        elif mode == "offset":
            offset_param = str(pag.get("offset_param") or "offset")
            limit_param = pag.get("limit_param", "limit")
            target_dict = req_json if (pag.get("in_body") and isinstance(req_json, dict)) else req_params
            target_dict[offset_param] = current_offset
            if limit_param:
                target_dict[str(limit_param)] = page_size
        elif mode == "cursor":
            cursor_param = str(pag.get("cursor_param") or "page_token")
            size_param = pag.get("size_param")
            target_dict = req_json if (pag.get("in_body") and isinstance(req_json, dict)) else req_params
            if current_cursor:
                target_dict[cursor_param] = current_cursor
            if size_param:
                target_dict[str(size_param)] = page_size

        str_params = {str(k): str(v) for k, v in req_params.items() if v is not None}
        raw_resp = await safe_request(
            method_upper,
            url,
            headers=headers,
            params=str_params if str_params else None,
            json_body=req_json,
            client=client,
            timeout=timeout,
        )
        if isinstance(raw_resp, Mapping):
            status_code = int(raw_resp.get("status") or 0)
            raw_text = str(raw_resp.get("body") or "")
            if raw_resp.get("truncated"):
                raise ApiSyncError("上游接口单页响应体超过安全大小上限，已中止解析")
            if status_code >= 400:
                raise ApiSyncError(f"上游接口返回 HTTP {status_code}：{raw_text[:200]}")
            try:
                body = json.loads(raw_text)
            except Exception as exc:  # noqa: BLE001
                raise ApiSyncError("上游接口返回的不是合法 JSON") from exc
        else:
            if raw_resp.status_code >= 400:
                raise ApiSyncError(f"上游接口返回 HTTP {raw_resp.status_code}：{raw_resp.text[:200]}")
            try:
                body = raw_resp.json()
            except Exception as exc:  # noqa: BLE001
                raise ApiSyncError("上游接口返回的不是合法 JSON") from exc

        raw_items = _extract_items(body, eff_items_pointer)
        pages_fetched += 1
        if not raw_items:
            break

        # 防止不支持分页的静态接口在 page/offset 模式下重复返回同一页导致死循环翻满 max_pages
        sig = json.dumps(raw_items, ensure_ascii=False, sort_keys=True, default=str)
        if mode in ("page", "offset") and page_idx > 0 and sig == last_page_signature:
            break
        last_page_signature = sig

        fetched_rows += len(raw_items)
        for raw_item in raw_items:
            norm = _normalize_record(raw_item, unwrap_feishu=unwrap_feishu_fields)
            if watermark_column and effective_wm is not None:
                norm_ci = {str(k).lower(): v for k, v in norm.items()}
                rec_wm = norm_ci.get(watermark_column.lower())
                if rec_wm is not None and _wm_compare(rec_wm, effective_wm) < 0:
                    continue
            collected.append(norm)

        has_more = _extract_has_more(body, has_more_pointer)
        if has_more is False:
            break

        if mode == "none":
            break
        if mode == "page":
            if explicit_size is not None and len(raw_items) < page_size and has_more is not True:
                break
            current_page += 1
        elif mode == "offset":
            if explicit_size is not None and len(raw_items) < page_size and has_more is not True:
                break
            current_offset += len(raw_items)
        elif mode == "cursor":
            next_cursor = _extract_cursor(body, cursor_pointer)
            if not next_cursor or next_cursor == current_cursor:
                break
            current_cursor = next_cursor

    upserted_rows, total_rows, new_watermark = await asyncio.to_thread(
        _upsert_records_sync,
        db_path,
        table_name,
        pk_column,
        watermark_column,
        collected,
    )

    return {
        "ok": True,
        "table": table_name,
        "pages_fetched": pages_fetched,
        "fetched_rows": fetched_rows,
        "upserted_rows": upserted_rows,
        "total_rows": total_rows,
        "pk_column": pk_column,
        "watermark_column": watermark_column,
        "previous_watermark": prev_watermark,
        "watermark": new_watermark if new_watermark is not None else effective_wm,
    }


__all__ = [
    "API_SYNC_OPTION",
    "ApiSyncError",
    "UnsafeUrlError",
    "sync_paginated_api_to_sqlite",
]
