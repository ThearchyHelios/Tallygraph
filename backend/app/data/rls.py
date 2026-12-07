"""外部数据源声明式行级安全引擎（AST 级 RLS / ABAC）。

基于 sqlglot 将命中的物理表引用安全改写为带过滤谓词的派生子查询：
- 当数据源未配置 rls_policies 或当前身份命中豁免角色（默认 admin、builder）时原样放行；
- 准确识别 WITH / CTE 作用域，防止通过 CTE、JOIN、子查询、逗号连接或窗口函数绕过行级隔离；
- 当策略解析结果无任何允许值时自动注入 1 = 0，确保默认拒绝泄露。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from app.data.guard import SqlRejected

RLS_POLICIES_OPTION = "rls_policies"

_DEFAULT_BYPASS_ROLES: tuple[str, ...] = ("admin", "builder")

_DIALECT_MAP: dict[str, str] = {
    "sqlite": "sqlite",
    "parquet": "sqlite",
    "postgres": "postgres",
    "postgresql": "postgres",
    "mysql": "mysql",
    "mariadb": "mysql",
    "starrocks": "mysql",
    "doris": "mysql",
    "oracle": "oracle",
}


@dataclass(frozen=True)
class _ActivePolicy:
    table: str
    column: str
    allowed_values: tuple[Any, ...]


def has_rls_policies(source: Any) -> bool:
    """判断数据源是否声明了非空的 rls_policies。"""
    opts = getattr(source, "options", None)
    if not isinstance(opts, dict):
        return False
    policies = opts.get(RLS_POLICIES_OPTION)
    return isinstance(policies, list) and len(policies) > 0


def _resolve_principal(principal: Any | None) -> tuple[str, str, tuple[str, ...]]:
    """提取 (username, role, groups)，兼容 Principal 对象、SimpleNamespace 与字典。"""
    if principal is None:
        from app.api.deps import current_principal

        principal = current_principal()
    if isinstance(principal, dict):
        username = str(principal.get("username") or "").strip()
        role = str(principal.get("role") or "user").strip()
        raw_groups = principal.get("groups") or ()
    else:
        username = str(getattr(principal, "username", "") or "").strip()
        role = str(getattr(principal, "role", "user") or "user").strip()
        raw_groups = getattr(principal, "groups", ()) or ()
    groups = tuple(str(g).strip() for g in raw_groups if str(g).strip())
    return username, role, groups


def _dedupe_values(items: list[Any]) -> tuple[Any, ...]:
    out: list[Any] = []
    seen: set[tuple[type, Any]] = set()
    for item in items:
        if item is None:
            continue
        key = (type(item), item)
        if key not in seen:
            seen.add(key)
            out.append(item)
    return tuple(out)


def _as_list(val: Any) -> list[Any]:
    if val is None:
        return []
    if isinstance(val, (list, tuple, set)):
        return list(val)
    return [val]


def _active_policies(source: Any, principal: Any | None = None) -> list[_ActivePolicy]:
    """根据当前用户身份求值生效的行级策略列表。"""
    opts = getattr(source, "options", None)
    if not isinstance(opts, dict):
        return []
    raw_policies = opts.get(RLS_POLICIES_OPTION)
    if not isinstance(raw_policies, list) or not raw_policies:
        return []

    username, role, groups = _resolve_principal(principal)
    active: list[_ActivePolicy] = []

    for raw in raw_policies:
        if not isinstance(raw, dict):
            continue
        column = str(raw.get("column") or "").strip()
        if not column:
            continue
        table = str(raw.get("table") or "*").strip() or "*"
        enforce_all = bool(raw.get("enforce_all", False))
        raw_bypass = raw.get("bypass_roles")
        if raw_bypass is None:
            bypass_roles = _DEFAULT_BYPASS_ROLES
        elif isinstance(raw_bypass, (list, tuple, set)):
            bypass_roles = tuple(str(r).strip() for r in raw_bypass if str(r).strip())
        else:
            bypass_roles = ()

        if not enforce_all and role in bypass_roles:
            continue

        values: list[Any] = []
        if "allow_values" in raw:
            values.extend(_as_list(raw.get("allow_values")))

        user_map = raw.get("user_map")
        if isinstance(user_map, dict):
            if username and username in user_map:
                values.extend(_as_list(user_map[username]))
            elif "*" in user_map:
                values.extend(_as_list(user_map["*"]))

        group_map = raw.get("group_map")
        if isinstance(group_map, dict) and groups:
            for grp in groups:
                if grp in group_map:
                    values.extend(_as_list(group_map[grp]))

        if bool(raw.get("match_username", False)) and username:
            values.append(username)

        active.append(_ActivePolicy(
            table=table,
            column=column,
            allowed_values=_dedupe_values(values),
        ))

    return active


def rls_cache_tag(source: Any, principal: Any | None = None) -> str:
    """生成当前身份在该数据源上的行级策略缓存隔离标签；无生效策略时返回空串。"""
    active = _active_policies(source, principal)
    if not active:
        return ""
    payload = [
        {
            "table": p.table.lower(),
            "column": p.column.lower(),
            "values": [v if isinstance(v, (int, float, bool, str)) else str(v) for v in p.allowed_values],
        }
        for p in active
    ]
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    return f"rls:{digest}"


def _visible_cte_names(node: exp.Expression) -> set[str]:
    """计算 AST 中指定节点处可见的 CTE 名称集合（小写），严格遵循非递归与递归作用域。"""
    visible: set[str] = set()
    cur: exp.Expression | None = node
    child_cte: exp.CTE | None = None
    while cur is not None:
        if isinstance(cur, exp.CTE):
            child_cte = cur
        with_clause = cur.args.get("with_")
        if isinstance(with_clause, exp.With):
            is_recursive = bool(with_clause.args.get("recursive"))
            for cte in with_clause.expressions:
                if not isinstance(cte, exp.CTE):
                    continue
                cte_name = cte.alias_or_name.lower()
                if child_cte is not None and cte is child_cte:
                    if is_recursive and cte_name:
                        visible.add(cte_name)
                    break
                if cte_name:
                    visible.add(cte_name)
            child_cte = None
        cur = cur.parent
    return visible


def _policy_matches_table(policy: _ActivePolicy, table_node: exp.Table) -> bool:
    target = policy.table.strip().lower()
    if target == "*":
        return True
    tbl_name = (table_node.name or "").strip().lower()
    tbl_db = (table_node.db or "").strip().lower()
    if "." in target:
        return f"{tbl_db}.{tbl_name}" == target if tbl_db else False
    return tbl_name == target


def _to_literal(val: Any) -> exp.Expression:
    if isinstance(val, bool):
        return exp.Boolean(this=val)
    if isinstance(val, (int, float)):
        return exp.Literal.number(val)
    return exp.Literal.string(str(val))


def _build_predicate(policies: list[_ActivePolicy]) -> exp.Expression:
    clauses: list[exp.Expression] = []
    for pol in policies:
        if not pol.allowed_values:
            clauses.append(exp.EQ(this=exp.Literal.number(1), expression=exp.Literal.number(0)))
        else:
            col_expr = exp.column(pol.column)
            literals = [_to_literal(v) for v in pol.allowed_values]
            clauses.append(exp.In(this=col_expr, expressions=literals))
    result = clauses[0]
    for extra in clauses[1:]:
        result = exp.and_(result, extra)
    return result


def _dialect_for(source: Any) -> str | None:
    kind = (getattr(source, "kind", None) or "sqlite").strip().lower()
    return _DIALECT_MAP.get(kind)


def apply_rls(sql: str, source: Any, principal: Any | None = None) -> str:
    """按数据源声明的 rls_policies 对 SQL AST 进行行级权限改写。"""
    if not has_rls_policies(source):
        return sql
    active = _active_policies(source, principal)
    if not active:
        return sql

    dialect = _dialect_for(source)
    try:
        parsed = sqlglot.parse_one(sql, read=dialect)
    except ParseError as exc:
        raise SqlRejected("行级安全策略无法解析该 SQL 语句，已拒绝执行") from exc
    except Exception as exc:  # noqa: BLE001
        raise SqlRejected("行级安全策略校验异常，已拒绝执行") from exc

    # 防御通过 WITH RECURSIVE 同名遮蔽受保护物理表
    protected_names = {p.table.split(".")[-1].lower() for p in active if p.table != "*"}
    for with_node in parsed.find_all(exp.With):
        if bool(with_node.args.get("recursive")):
            for cte in with_node.expressions:
                if isinstance(cte, exp.CTE) and cte.alias_or_name.lower() in protected_names:
                    raise SqlRejected(f"行级安全策略禁止递归 CTE 与受保护表「{cte.alias_or_name}」同名")

    targets: list[tuple[exp.Table, list[_ActivePolicy]]] = []
    for tbl in parsed.find_all(exp.Table):
        if not tbl.name:
            continue
        # 无库名前缀且在当前作用域可见的 CTE 引用属于虚拟表，其底层物理表已在 CTE 定义内改写
        if not tbl.db and not tbl.catalog:
            if tbl.name.lower() in _visible_cte_names(tbl):
                continue
        matched = [p for p in active if _policy_matches_table(p, tbl)]
        if matched:
            targets.append((tbl, matched))

    if not targets:
        return sql

    rewritten_qualified: set[tuple[str, str]] = set()
    for tbl, matched in targets:
        orig_db = (tbl.db or "").strip()
        orig_name = tbl.name
        alias_ident = tbl.args.get("alias")
        if isinstance(alias_ident, exp.TableAlias) and alias_ident.this is not None:
            effective_alias = alias_ident.copy()
        else:
            quoted = bool(tbl.this.args.get("quoted")) if isinstance(tbl.this, exp.Identifier) else False
            effective_alias = exp.TableAlias(this=exp.Identifier(this=orig_name, quoted=quoted))
            if orig_db:
                rewritten_qualified.add((orig_db.lower(), orig_name.lower()))

        base_table = tbl.copy()
        base_table.set("alias", None)
        predicate = _build_predicate(matched)
        inner_select = exp.select(exp.Star()).from_(base_table).where(predicate)

        # 若为顶层或集合分支中的裸 TABLE orders 语法，直接替换为 SELECT 子句；否则包装为带别名的派生子查询
        if isinstance(tbl.parent, (exp.From, exp.Join)):
            replacement: exp.Expression = exp.Subquery(this=inner_select, alias=effective_alias)
        elif tbl is parsed:
            parsed = inner_select
            continue
        else:
            replacement = exp.Subquery(this=inner_select, alias=effective_alias)
        tbl.replace(replacement)

    # 若原查询写了 schema.table.col 且没有显式表别名，派生表别名为 table，去掉多余的 schema 前缀保持列引用合法
    if rewritten_qualified:
        for col in parsed.find_all(exp.Column):
            if col.db and col.table and (col.db.lower(), col.table.lower()) in rewritten_qualified:
                col.set("db", None)

    return parsed.sql(dialect=dialect)


__all__ = [
    "RLS_POLICIES_OPTION",
    "apply_rls",
    "has_rls_policies",
    "rls_cache_tag",
]
