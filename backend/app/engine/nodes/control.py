from __future__ import annotations

import asyncio
import json
from typing import Any

from app.core.events import EventType
from app.db.base import SessionLocal
from app.engine.context import NodeContext, NodeError
from app.engine.expressions import (
    EXPRESSION_ROOTS,
    ExpressionError,
    eval_condition,
    eval_expression,
    render_deep,
)
from app.engine.state import GraphState, message_text, template_context
from app.providers.budget import MAX_OUTPUT_TOKENS, wrap_budget_fallback
from app.providers.factory import ModelSpec, get_chat_model

# 分支和循环的"决定"写在 nodes[node_id] 里，编译器的路由函数再读出来。
# 路由函数本身不能有副作用，所以判断必须发生在节点执行阶段。
DECISION_KEY = "__decision__"


async def run_branch(state: GraphState, ctx: NodeContext) -> dict[str, Any]:
    """条件分支。两种模式：表达式判断，或让模型做语义分类。"""
    cases = ctx.cfg("cases", []) or []
    if not cases:
        raise NodeError(ctx.node.id, "「条件分支」节点没有配置任何条件")

    mode = ctx.cfg("mode", "expression")
    tctx = template_context(state)
    chosen = "default"
    reason = ""

    if mode == "llm":
        chosen, reason = await _classify_with_llm(state, ctx, cases)
    else:
        for case in cases:
            expr = case.get("condition", "")
            key = case.get("key") or case.get("label") or "case"
            if not expr:
                continue
            try:
                if eval_condition(expr, tctx):
                    chosen, reason = key, f"命中条件：{expr}"
                    break
            except ExpressionError as e:
                raise NodeError(ctx.node.id, f"分支条件有误（{expr}）：{e}") from e
        else:
            reason = "所有条件都不满足，走「其他」出口"

    ctx.emit(EventType.EDGE_TAKEN, branch=chosen, reason=reason, mode=mode)
    return {
        "nodes": {ctx.node.id: {DECISION_KEY: chosen, "branch": chosen, "reason": reason}},
    }


async def _classify_with_llm(
    state: GraphState, ctx: NodeContext, cases: list[dict[str, Any]]
) -> tuple[str, str]:
    """让模型在给定选项里挑一个。用结构化输出保证它只会吐出合法的 key。"""
    options = [
        {"key": c.get("key") or f"case{i}", "描述": c.get("label") or c.get("condition") or ""}
        for i, c in enumerate(cases)
    ]
    keys = [o["key"] for o in options] + ["default"]
    subject = ctx.render_str(ctx.cfg("input", "{{ last_message }}"), state)
    instruction = ctx.render_str(ctx.cfg("instruction", ""), state)

    prompt = (
        f"{instruction}\n\n" if instruction else ""
    ) + (
        "请把下面的内容归入最合适的一类。\n\n"
        f"可选类别：\n{json.dumps(options, ensure_ascii=False, indent=2)}\n\n"
        f"内容：\n{subject}\n\n"
        "只返回 JSON：{\"key\": <类别key>, \"reason\": <一句话理由>}"
    )

    branch_spec = ModelSpec(
        provider=ctx.cfg("provider"),
        model=ctx.cfg("model"),
        max_tokens=int(ctx.cfg("max_tokens") or MAX_OUTPUT_TOKENS),
    )
    async with SessionLocal() as session:
        model, model_id = await get_chat_model(session, branch_spec)
    model = wrap_budget_fallback(model, branch_spec, model_id, fallback=4096, get_model=get_chat_model)

    schema = {
        "title": "classify",  # langchain 靠 title 识别 JSON Schema dict
        "type": "object",
        "properties": {
            "key": {"type": "string", "enum": keys},
            "reason": {"type": "string"},
        },
        "required": ["key"],
    }
    try:
        value = await model.with_structured_output(schema).ainvoke(prompt)
        if not isinstance(value, dict):
            value = json.loads(message_text(value))
    except Exception:  # noqa: BLE001 - 结构化不支持就退回自由文本再解析
        raw = message_text(await model.ainvoke(prompt))
        value = {}
        for key in keys:
            if key in raw:
                value = {"key": key, "reason": raw[:200]}
                break

    chosen = str(value.get("key") or "default")
    if chosen not in keys:
        chosen = "default"
    return chosen, str(value.get("reason", ""))


def _coerce_loop_items(raw_items: Any) -> list[Any]:
    if isinstance(raw_items, str):
        try:
            raw_items = json.loads(raw_items)
        except json.JSONDecodeError:
            raw_items = [line for line in raw_items.splitlines() if line.strip()]
    if not isinstance(raw_items, list):
        raw_items = [raw_items] if raw_items not in (None, "") else []
    return raw_items


async def _run_parallel_map(state: GraphState, ctx: NodeContext) -> dict[str, Any]:
    """并发批处理映射模式（`mode == "parallel_map"`）：按 `concurrency`（1..16）并发映射数组元素并汇总至 `vars[results_var]`。"""
    node_id = ctx.node.id
    items = _coerce_loop_items(ctx.render(ctx.cfg("items", ""), state))
    max_items_cfg = ctx.cfg("max_items", None)
    if isinstance(max_items_cfg, int) and max_items_cfg > 0:
        items = items[:max_items_cfg]

    try:
        raw_conc = int(ctx.cfg("concurrency", 4) or 4)
    except (TypeError, ValueError):
        raw_conc = 4
    concurrency = min(max(raw_conc, 1), 16)

    on_item_error = str(ctx.cfg("on_item_error", "fail") or "fail").strip().lower()
    if on_item_error not in ("fail", "skip", "null"):
        raise NodeError(node_id, f"并发批处理错误策略无效（{on_item_error}），仅支持 fail、skip 或 null")

    item_var = str(ctx.cfg("item_var", "item") or "item").strip() or "item"
    results_var = str(ctx.cfg("results_var", "map_results") or "map_results").strip() or "map_results"
    map_expr = ctx.cfg("expression", ctx.cfg("map_expression", None))
    map_template = ctx.cfg("template", ctx.cfg("map_template", None))
    mapper_fn = ctx.cfg("mapper", None)

    tctx = template_context(state)
    allowed_roots = EXPRESSION_ROOTS | frozenset({item_var, f"{item_var}_index", "item", "index"})
    sem = asyncio.Semaphore(concurrency)
    sentinel_skip = object()
    error_count = 0

    async def _eval_one(idx: int, elem: Any) -> Any:
        nonlocal error_count
        async with sem:
            local_vars = dict(tctx.get("vars") or {})
            local_vars[item_var] = elem
            local_vars[f"{item_var}_index"] = idx
            item_ctx: dict[str, Any] = {
                **tctx,
                "vars": local_vars,
                item_var: elem,
                f"{item_var}_index": idx,
                "item": elem,
                "index": idx,
            }
            try:
                if callable(mapper_fn):
                    res = mapper_fn(elem, idx) if getattr(mapper_fn, "__code__", None) and mapper_fn.__code__.co_argcount >= 2 else mapper_fn(elem)
                    if asyncio.iscoroutine(res):
                        res = await res
                    return res
                if isinstance(map_expr, str) and map_expr.strip():
                    # 让协程调度器在并发任务间公平让步
                    await asyncio.sleep(0)
                    return eval_expression(map_expr, item_ctx, roots=allowed_roots, arithmetic=True)
                if map_template is not None and map_template != "":
                    await asyncio.sleep(0)
                    return render_deep(map_template, item_ctx)
                await asyncio.sleep(0)
                return elem
            except Exception as exc:  # noqa: BLE001
                error_count += 1
                if on_item_error == "fail":
                    raise NodeError(node_id, f"并发批处理第 {idx} 项执行失败：{exc}") from exc
                if on_item_error == "null":
                    return None
                return sentinel_skip

    raw_outputs = await asyncio.gather(*(_eval_one(i, item) for i, item in enumerate(items)))
    results = [val for val in raw_outputs if val is not sentinel_skip]
    total = len(items)

    ctx.emit(
        EventType.EDGE_TAKEN,
        branch="done",
        iteration=total,
        total=total,
        mode="parallel_map",
        concurrency=concurrency,
        errors=error_count,
    )
    result_node = {
        DECISION_KEY: "done",
        "mode": "parallel_map",
        "iteration": total,
        "total": total,
        "count": len(results),
        "results": results,
        "concurrency": concurrency,
        "errors": error_count,
        "finished": True,
    }
    return {
        "nodes": {node_id: result_node},
        "loops": {node_id: {"index": total, "finished": True}},
        "vars": {results_var: results},
    }


async def run_loop(state: GraphState, ctx: NodeContext) -> dict[str, Any]:
    """循环控制。

    画布上的接法：loop 节点的 `body` 出口连向循环体，循环体最后一个节点再连回 loop 节点；
    `done` 出口连向循环结束后要走的分支。每进一次这个节点就推进一次计数。
    当 `mode == "parallel_map"` 时启用按 `concurrency`（1..16）受控并发的批处理映射模式。
    """
    mode = ctx.cfg("mode", "foreach")
    if mode == "parallel_map":
        return await _run_parallel_map(state, ctx)
    node_id = ctx.node.id
    loops = dict(state.get("loops") or {})
    prev = loops.get(node_id) if isinstance(loops.get(node_id), dict) else {}
    # 上次已经走过 done 出口还又进来：是外层循环的下一轮把它重新带进来，从头数。
    # 以前计数原样留着接着往上加，内层的 max_iterations 于是成了整次运行合计的
    # 上限——运行 87daca70 的内层每拍该跑两个子拍，第四拍起一进来就撞上限直接
    # 退出；嵌套的 foreach 更糟，外层第二轮起内层一项都不跑，也不报错
    cursor = 0 if prev.get("finished") else int(prev.get("index", 0))
    max_iter = int(ctx.cfg("max_iterations", 10) or 10)

    tctx = template_context(state)
    item_var = ctx.cfg("item_var", "item")
    updates_vars: dict[str, Any] = {}
    keep_going = False
    current_item: Any = None
    total = None

    if mode == "foreach":
        items = ctx.render(ctx.cfg("items", ""), state)
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except json.JSONDecodeError:
                items = [line for line in items.splitlines() if line.strip()]
        if not isinstance(items, list):
            items = [items] if items not in (None, "") else []
        total = len(items)
        keep_going = cursor < len(items) and cursor < max_iter
        if keep_going:
            current_item = items[cursor]
            updates_vars = {item_var: current_item, f"{item_var}_index": cursor}
    else:  # while
        condition = ctx.cfg("condition", "")
        if cursor >= max_iter:
            keep_going = False
        elif not condition:
            keep_going = False
        else:
            try:
                keep_going = eval_condition(condition, tctx)
            except ExpressionError as e:
                raise NodeError(ctx.node.id, f"循环条件有误：{e}") from e

    hit_limit = cursor >= max_iter
    if hit_limit:
        ctx.emit(
            EventType.LOG, level="warn",
            message=f"循环已达上限 {max_iter} 次，已强制结束", code="loop_limit",
        )

    decision = "body" if keep_going else "done"
    ctx.emit(
        EventType.EDGE_TAKEN,
        branch=decision,
        iteration=cursor,
        total=total,
        mode=mode,
    )

    result = {
        DECISION_KEY: decision,
        "iteration": cursor,
        "total": total,
        "item": current_item,
        "finished": not keep_going,
    }
    updates: dict[str, Any] = {
        "nodes": {node_id: result},
        # 走完了 index 留在最后一轮，读 loops.x.index 的照旧拿到轮数；finished 让下次进来重数
        "loops": {node_id: {"index": cursor + 1 if keep_going else cursor, "finished": not keep_going}},
    }
    if updates_vars:
        updates["vars"] = updates_vars
    return updates
