"""Turn-local function menus and conversion from validated arguments to host actions."""
from __future__ import annotations

import json
from copy import deepcopy

from ..contracts import digest, require
from . import learn_inquiry, learn_output, learn_tasks

CONSENT = "实际函数菜单、上下文或模型授权与本步不一致。"
_META = {"retrieve", "profile", "check_distribution", *learn_tasks.RELATION_PROBES}
_TASK = {"retrieve": "metadata", "profile": "metadata", "check_identity": "relations",
         "check_correspondence": "relations", "check_distribution": "fields",
         "check_relation_cardinality": "relations", "check_temporal_coverage": "relations",
         "select_evidence": "evidence", "report_gap": "draft", "submit_proposal": "rules"}


def _compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _closed(parameters, defs):
    """Only include definitions reachable from this function's own parameters."""
    refs = {}

    def visit(node):
        if type(node) is list:
            for child in node:
                visit(child)
        elif type(node) is dict:
            if "$ref" in node:
                key = node["$ref"].removeprefix("#/$defs/")
                if key not in refs:
                    refs[key] = defs[key]
                    visit(refs[key])
            for child in node.values():
                visit(child)

    visit(parameters)
    return {**parameters, "$defs": refs} if refs else parameters


def _function(name, description, parameters):
    return dict(type="function", function=dict(name=name, strict=True, description=description, parameters=parameters))


def _functions(stage, tools, allow_question, strict, *, table_tags=(), metric_tags=()):
    contract = learn_output.schema(stage, tools, strict=strict, table_tags=table_tags, metric_tags=metric_tags)
    if stage == "inquiry":
        yield _function("select_evidence", "只选择本轮已给出的查证动作。", contract)
        return
    root = contract["properties"]["action"]
    descriptions = {tool.name: tool.description for tool in tools}
    for action in root.get("anyOf", [root]):
        properties = action["properties"]
        if "question" in properties:
            if allow_question:
                yield _function("report_gap", "完整解释仍缺必要依据时，提供一项明确问题。",
                                _closed(action, contract["$defs"]))
            continue
        name, = properties
        params = _closed(properties[name], contract["$defs"])
        if name == "proposal":
            yield _function("submit_proposal", "提出完整候选，逐项保留原文引用。映射 exposed_terms 也用 key、value 数组。", params)
        else:
            yield _function(name, learn_tasks.prompt(_TASK[name]) + descriptions[name], params)


def _revision(task, strict, *, table_tags=(), metric_tags=(), original=None):
    contract = learn_output.schema("independent", (), strict=strict, table_tags=table_tags, metric_tags=metric_tags)
    proposal = contract["properties"]["action"]["properties"]["proposal"]
    fields = {key: proposal["properties"][key] for key in learn_tasks.revision_fields(task, original)}
    params = learn_output._object(**fields)
    if not strict:
        params["required"] = [key for key in fields if key in proposal["required"]]
    description = f"只提交 {', '.join(fields)}。禁止其他参数、外层包装或重发完整候选。" + learn_tasks.PROMPTS[task]
    return _function("revise_" + task, description,
                     _closed(params, contract["$defs"]))


class Menu:
    def __init__(self, turn, stage, tools):
        require(stage in ("proposal", "amend", "inquiry", "independent")
                and (not tools or stage == "proposal") and all(t.name in _META for t in tools)
                and len(tools) == len({t.name for t in tools}), "consent", CONSENT)
        self.turn, self.stage, self.tools = turn, stage, tuple(tools)
        self.strict = turn.usage["learning_output"]["format"] != "native_tools_tolerant"
        self.require_keys = self.strict or turn.policy.require_optional_nullable_keys
        self.seen = set()
        self.task = self.original = None

    def focus(self, task, proposal):
        require(self.stage in ("proposal", "amend") and task in learn_tasks.FIELDS, "consent", CONSENT)
        self.task, self.original = task, deepcopy(proposal)

    @property
    def repair_scope(self):
        return learn_tasks.SCOPES[self.task] if self.task else "full_proposal"

    def options(self):
        functions = self._menu()
        for tool in functions:
            tool["function"]["strict"] = self.strict
        return dict(tools=functions, tool_choice="required", parallel_tool_calls=False)

    def _menu(self):
        turn = self.turn
        tags = tuple(turn.state["tables"])
        metrics = tuple(turn.state.get("published_metrics", ()))
        if self.task:
            return [_revision(self.task, self.require_keys, table_tags=tags, metric_tags=metrics, original=self.original)]
        left = turn.resources["remaining"]
        # This attempt is already reserved. Only offer reads if another
        # primary step remains after the independent extraction allowance.
        follow_up = turn.available_steps > turn.policy.reserve_reextract_steps
        probes = sum(r["kind"] == "probe" and r["status"] != "reused" for r in turn.usage["reads"])
        may_read = turn.share_values and left["reads"] and probes < 3
        tools = [tool for tool in self.tools if follow_up and (tool.name == "retrieve" or may_read)
                 and (turn.usage["learning_output"]["format"] != learn_output.TOOLS
                      or tool.name not in learn_tasks.PHASE2_PROBES)
                 and (tool.name != "check_correspondence" or len(turn.state["tables"]) > 1)]
        allow_question = not follow_up or learn_inquiry.exploratory(turn.state, turn)
        return list(_functions(self.stage, tools, allow_question, self.require_keys, table_tags=tags, metric_tags=metrics))

    def prepare(self, item, messages):
        options = self.options()
        # A scoped repair changes the permitted function. Bind the wire hint
        # to this exact menu before budgeting and sealing the serialized call.
        if self.stage != "independent" and messages and messages[0]["role"] == "system":
            functions = options["tools"]
            name = functions[0]["function"]["name"] if len(functions) == 1 else None
            hint = learn_tasks.native_hint(self.turn.usage["model"], self.turn.binding.mode, name)
            if hint:
                messages[0]["content"] += hint
                item["input"] = digest([m["content"] for m in messages])
        require(len(_compact(options)) + len(_compact(messages)) <= 42000,
                "agent_incomplete", "材料和函数菜单超过上下文预算，请缩小本次材料范围。")
        item.update(schema=digest(options), native_messages=digest(messages),
                    menu=[f["function"]["name"] for f in options["tools"]])
        return options["tools"]

    def adapt(self, envelope, item):
        """Only the client decodes the wire. Host-specific mappings remain local."""
        uid, name, args = envelope.tool_call_id, envelope.tool_name, envelope.arguments
        require(name in item["menu"] and uid and isinstance(args, dict), "consent", CONSENT)
        if self.task or name == "submit_proposal":
            obj = learn_output.proposal_maps(args)
            if self.task:
                obj = {**self.original, **obj}
        elif name in ("report_gap", "select_evidence"):
            obj = args
        else:
            adapted = dict(args)
            if name == "check_distribution" and "types" in args:
                adapted["types"] = learn_output._mapping(args["types"])
            if name == "profile":
                adapted["columns"] = sorted(args["columns"])
            obj = dict(tool=name, args=adapted)
        state = self.turn.state
        # A materialized observation can change a candidate's basis. It cannot make
        # the same physical lookup fresh within the immutable authorized catalog.
        observations = ([] if name in _META else
                        [read["digest"] for read in self.turn.usage["reads"] if read.get("adopted")])
        key = digest([self.stage, self.turn.vector, self.turn.input_hash, self.turn.answers_hash,
                      state.get("proposal"), state.get("trial"), observations, name, obj])
        repeated = key in self.seen
        self.seen.add(key)
        item.update(format_status="tool_checked", function=name, native_call=digest([uid, name, args]),
                    task=self.task or ("independent" if self.stage == "independent" else _TASK[name]),
                    call_key=key, repeated=repeated)
        return obj
