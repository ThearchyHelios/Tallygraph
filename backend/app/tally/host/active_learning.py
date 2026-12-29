"""Metered proposal generation and diagnostic trials. No business decisions here."""
from __future__ import annotations

import json
from copy import deepcopy
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal

from pydantic import Field, ValidationError

from ..contracts import Contract, Refusal, digest, require
from ..tsm.knowledge import Proposal
from ..v2_contracts.llm_protocol import ModelDecodeDiagnostic
from . import agent, trials
from .learn_protocol import Grounding
from .learning_checks import make_tools as tools_for
from . import learn_inquiry, learn_inventory


class Issue(Contract):
    slot: str
    quote: str = ""
    question: str = Field(default="", max_length=700)
    kind: Literal["fact", "decision", "material"] = "decision"
    impact: str = Field(default="", max_length=180)


class Aside(Contract):
    quote: str
    reason: str = Field(min_length=2, max_length=180)


class Notes(Contract):
    grounding: object | None = None
    issues: list[Issue] = Field(default_factory=list, max_length=16)
    basis: dict[str, str] = Field(default_factory=dict, max_length=40)
    aside: list[Aside] = Field(default_factory=list, max_length=24)


def proposal_diagnostic(error: ValidationError, item, *, recoverable=True) -> ModelDecodeDiagnostic:
    """Report protocol field names and constraints only. Data and dynamic keys stay private."""
    from ..tsm.knowledge import Fact, FormulaProposal, Input, Interpretation, Relation, RelationCandidate, Test
    from ..v2_contracts import JoinKeyPair, PredicateExpr, PredicateLeaf, RuleLayer
    from .learn_protocol import Claim

    known = {key for cls in (Proposal, Relation, Fact, RelationCandidate, JoinKeyPair, RuleLayer,
                              PredicateExpr, PredicateLeaf, Interpretation, Input, FormulaProposal, Test, Notes,
                              Issue, Aside, Grounding, Claim) for key in cls.model_fields}
    prefix = "grounding." if error.title == "Grounding" else ""
    issues = []
    for problem in error.errors(include_url=False)[:4]:
        location = problem["loc"]
        if "exposed_terms" in location:
            path = "relations.*.exposed_terms.*"
        elif len(location) > 1 and location[0] in {"axes", "types", "basis"}:
            path = f"{location[0]}.*"
        else:
            path = ".".join(str(x) if isinstance(x, int) or (
                x in known and not (problem["type"] == "extra_forbidden" and i == len(location)-1)
            ) else "*" for i, x in enumerate(location))
        reason = problem["type"]
        # Pydantic builds this enumeration from the declared Literal, never its input.
        if reason == "literal_error":
            reason += " " + problem["ctx"]["expected"][:130]
        if location[:1] in (("axes",), ("types",)) and location[-1:] == ("[key]",):
            reason += " 键只能是事实表所属列，不填控制表或名册字段。"
        if prefix and not problem["loc"]:
            reason += ' grounding 必须为 {"version":1,"claims":[...]}，不是声明数组'
        elif prefix and problem["loc"] == ("version",):
            reason += " grounding.version 必须为整数 1"
        elif reason == "extra_forbidden":
            parent = location[:-1]
            if parent in (("fact",), ("roster",)):
                model = Fact if parent == ("fact",) else Relation
                reason += " 只允许 " + ", ".join(model.model_fields) + "。axes、types、variants、grounding 放在顶层"
            elif len(parent) == 2 and parent[0] == "variants" and isinstance(parent[1], int):
                reason += " 每项只允许 " + ", ".join(Interpretation.model_fields)
            elif prefix and len(parent) == 2 and parent[0] == "claims" and isinstance(parent[1], int):
                reason += " 每条声明只允许 " + ", ".join(Claim.model_fields)
            else:
                reason += " 删除协议外字段"
        elif reason == "dict_type":
            reason += " 必须是 JSON 对象，空对象写 {}"
        elif reason == "value_error" and problem["loc"][-1:] in (("left",), ("right",)):
            reason += " count 的 field 为 null，sum 需原列名，非比率必须 right=null，条件用非空分支"
        elif reason == "value_error" and problem["loc"][-1:] == ("metric_ref",):
            reason += " 只填本次 published_metrics 中的 M 编号。"
        elif (reason == "value_error" and prefix and problem["loc"][:1] == ("claims",)
              and len(problem["loc"]) > 1 and isinstance(problem["loc"][1], int)):
            claim = problem.get("input")
            kind = claim.get("kind") if isinstance(claim, dict) else None
            choices = {"source": "fact 或 roster（按日控制改用 kind=requirement、slot=scope、table=null）",
                       "identity": "identity（唯一键）或 time（业务日）",
                       "measure": "left 或 right（无分母只填 left）",
                       "axis": "axes.列名（日期改用 kind=identity、slot=time）",
                       "requirement": "goal 或 scope"}
            hint = choices.get(kind) if isinstance(kind, str) else None
            reason += f" grounding.claims[{problem['loc'][1]}].slot 请填 "
            reason += hint or "population.列名、left.列名或 right.列名，核对 op 与 values"
        issues.append((prefix + (path or "object"), reason))
    hint = " | ".join(f"{path} {reason}" for path, reason in issues)
    return ModelDecodeDiagnostic.model_validate({
        **item["diagnostic"], "category": "schema_validation", "recoverable": recoverable,
        "field_path": issues[0][0], "detail": "请修正候选结构，保留全部业务约束。" + hint[:388],
    })


_no_hints = ContextVar("learning_no_hints", default=False)


@contextmanager
def without_hints():
    """Host-controlled, isolated per request. No request or model field can set it."""
    token = _no_hints.set(True)
    try:
        yield
    finally:
        _no_hints.reset(token)


def hints_enabled() -> bool:
    return not _no_hints.get()


def hint_offset(text, query):
    """Optional search ranking, with no caller in the admission path."""
    return text.find(query) if query else -1


class Materials:
    def __init__(self, state):
        self.text = state["materials"]
        self.tables = state["tables"]
        self.metrics = learn_inventory.public_metrics(state) if state.get("published_metrics") else {}
        self.catalog = [[tag, field, kind] for tag, asset in self.tables.items()
                        for field, kind in asset["columns"].items()]
        self.calls = []
        self.hints = hints_enabled()
        self.ranked = self.tail = 0

    def columns(self, offset, budget):
        items = []
        for item in self.catalog[offset:]:
            budget -= len(json.dumps(item, ensure_ascii=False))
            if budget < 0:
                break
            items.append(item)
        end = offset + len(items)
        return {"条目": items, "下一列": end if end < len(self.catalog) else None}

    def context(self, turn):
        end = 6600 if turn.fresh else 3600
        page = [[0, self.text[:end]]]
        if self.hints and len(self.text) > end:
            self.tail += 1
            start = max(end, len(self.text) - 800)
            page.append([start, self.text[start:]])
        context = {"原文[位置，内容]": page, "未展示起点": end if len(self.text) > end else None,
                   "获准表": [[k, t["name"][:64], t["table"]] for k, t in self.tables.items()],
                   "列[表，名称，物理类型]": self.columns(0, 3500)}
        if self.metrics:
            context["published_metrics"] = self.metrics
        return context

    async def retrieve(self, query: str = "", offset: int = 0, catalog: bool = False) -> dict:
        """读取已授权材料。offset 为原文位置，catalog=true 时为列偏移。"""
        if offset < 0 or len(query) > 400:
            raise agent.Repair("位置不能为负，检索词最多 400 字。")
        if catalog:
            page = self.columns(offset, 1900)
        else:
            hit = -1
            if self.hints and query:
                hit = hint_offset(self.text[offset:], query)
                self.ranked += 1
            start = offset + max(0, hit - 100)
            page = {"段落": [[start, self.text[start:start+1900]]],
                    "未读起点": start+1900 if start+1900 < len(self.text) else None}
        self.calls.append(dict(catalog=catalog, offset=offset, query=digest(query), digest=digest(page)))
        return page


_BASIS_PATHS = {"fact", "roster", "goal", "scope", "left", "right", "time", "identity", "population",
                "name", "unit", "measure", "metric", "axes", "types", "denominator", "numerator", "variants"}
_BASIS_PATHS.update(f"{role}.{key}" for role in ("fact", "roster") for key in ("table", "day", "keys"))
_BASIS_PATHS.update(f"{role}.{key}" for role in ("left", "right") for key in ("op", "field", "where"))


def _locate(text, quote, path, start=None):
    at = text.find(quote) if start is None else start
    if not quote or at < 0 or not text.startswith(quote, at):
        raise agent.Repair(f"{path} 必须逐字复制一段连续原文，不得用列名、公式或概述替代。"
                           + ("核对 start，唯一引文用 null。" if start is not None else ""))
    return [at, at + len(quote)]


class _SourceMismatch(agent.Repair):
    """The declared source role does not address the proposed table."""


def candidate(state, obj, *, compile_rule=None):
    """Parse only typed fields and literal locations. No model-supplied approval fields."""
    from . import learn_tasks

    if not isinstance(obj, dict):
        raise agent.Repair("$ 必须是单个 JSON 候选对象。")
    raw = {k: v for k, v in obj.items() if k not in Notes.model_fields}
    text = state["materials"]
    question = set(raw) == {"question"} and isinstance(raw["question"], str) and 0 < len(raw["question"].strip()) <= 700
    # Check a proposed rule in dependency order before focusing a notes-only repair.
    if not question:
        answer = compile_rule(raw) if compile_rule else learn_tasks.validate_candidate(
            raw, state["tables"], text, state=state)
        if state.get("observed_only") and answer["proposal"].get("roster"):
            raise agent.Repair("roster 必须为 null，本任务仅允许探索实收记录。")
    notes = Notes.model_validate({k: v for k, v in obj.items() if k in Notes.model_fields})
    for i, (key, quote) in enumerate(notes.basis.items()):
        # Never echo a model-supplied value or free-form key into the repair log.
        path = f"basis.{key}" if key in _BASIS_PATHS else f"basis[{i}].value"
        _locate(text, quote, path)
    for i, issue in enumerate(notes.issues):
        if issue.quote:
            _locate(text, issue.quote, f"issues[{i}].quote")
    for i, aside in enumerate(notes.aside):
        _locate(text, aside.quote, f"aside[{i}].quote")
    if question:
        return dict(question=raw["question"], notices=[i.wire() for i in notes.issues])
    variants = answer["proposal"]["variants"]
    if notes.grounding is not None:
        grounding = Grounding.model_validate(notes.grounding)
        for ordinal, claim in enumerate(grounding.claims):
            path = f"grounding.claims[{ordinal}]"
            _locate(text, claim.quote, path + ".quote", claim.start)
            indexes = [claim.variant - 1] if claim.variant else range(len(variants))
            for i in indexes:
                if i >= len(variants):
                    raise agent.Repair(f"{path}.variant 应为 1 至 {len(variants)}，适用于全部候选时填 null。")
                slot, _, field = claim.slot.partition(".")
                rule = variants[i]
                if claim.kind == "requirement":
                    if slot not in ("scope", "goal"):
                        raise agent.Repair(f"{path}.slot 仅限 goal 或 scope，按日控制用 scope，table、field 填 null。")
                    if not answer["proposal"]["fact"] and (claim.table or claim.field):
                        raise agent.Repair(f"{path} 纯组合的 table 和 field 必须为空。")
                    if claim.table and not any(link and claim.table == link["table"] for link in
                                               (answer["proposal"]["fact"], answer["proposal"]["roster"])):
                        raise agent.Repair(f"{path}.table 必须绑定实际来源。按日控制用 slot=scope，table、field 填 null。")
                if claim.kind in ("condition", "exception"):
                    expr = rule[slot] if slot == "population" else (rule[slot] or {}).get("where", [])
                    atom = dict(field=field, op=claim.op, values=claim.values)
                    if not any(digest(t) == digest(atom) for n, terms in enumerate(expr, 1)
                               if not claim.branch or n == claim.branch for t in terms):
                        raise agent.Repair(f"{path}.slot 请用 population.列名、left.列名或 right.列名，"
                                           f"op、values 和 branch 必须对应 variants[{i}] 的实际条件。")
                if claim.kind == "measure" and (slot not in ("left", "right") or not rule[slot]
                        or (claim.field and claim.field != rule[slot]["field"])
                        or (claim.op and claim.op != rule[slot]["op"])):
                    raise agent.Repair(f"{path}.slot 只能用 left 或 right，field、op 对应 variants[{i}] 的计算项，无分母不写 right 声明。")
                if claim.kind == "source" and (slot not in ("fact", "roster")
                        or not answer["proposal"][slot] or claim.table != answer["proposal"][slot]["table"]):
                    # Only the host-issued T ordinals may appear in feedback.
                    tags = {f"T{i+1}" for i in range(len(state["tables"]))}
                    choices = [{"slot": role, "table": link["table"]}
                               for role in ("fact", "roster") if (link := answer["proposal"].get(role))
                               and link["table"] in tags]
                    raise _SourceMismatch(
                        f"grounding.claims.{ordinal} 的来源绑定与提议不符。"
                        f"kind=source 必须同时写 slot 和 table，当前映射仅有 {json.dumps(choices)}。"
                        "仅有按日控制表时 roster=null，控制要求用 kind=requirement、slot=scope，table、field=null。")
                if claim.kind == "axis" and (field not in answer["proposal"]["axes"]
                                             or (claim.field and claim.field != field)):
                    raise agent.Repair(f"{path}.slot 应为 axes.列名，field 须与实际分组列一致，日期用 kind=identity、slot=time。")
                if claim.kind == "identity":
                    links = [answer["proposal"][r] for r in ("fact", "roster")]
                    if claim.table:
                        links.extend(answer["proposal"].get("extra_facts", []))
                    bound = [link for link in links if link and (not claim.table or claim.table == link["table"])]
                    if (slot not in ("identity", "time") or not claim.field or not bound
                            or not all(claim.field in (x["keys"] if slot == "identity" else [x["day"]])
                                       for x in bound)):
                        raise agent.Repair(f"{path}.slot 日期填 time、键填 identity，table 和 field 对应实际来源的 day 或 keys。")
                if claim.kind in ("condition", "exception", "measure", "axis") and claim.table:
                    parent = answer["proposal"]["fact"]
                    if slot in ("left", "right") and (fid := rule[slot].get("fact_id")):
                        parent = next((f for f in answer["proposal"].get("extra_facts", [])
                                       if (f.get("fact_id") or f["table"]) == fid), parent)
                    if not parent or claim.table != parent["table"]:
                        raise agent.Repair(f"{path}.table 执行分量须绑定实际计算项所属的事实表。")
        answer["grounding"] = grounding.wire()
    # A repeated literal may be located by an explicit proposal interval.
    # It cannot be projected onto all matching sources or resolve a business choice.
    for index, v in enumerate(variants):
        quote = v["quote"]
        if text.find(quote, answer["locations"][index][0] + 1) >= 0:
            starts = {c["start"] for c in answer.get("grounding", {}).get("claims", [])
                      if c["quote"] == quote and c["start"] is not None and c["variant"] in (None, index+1)}
            if len(starts) != 1:
                raise agent.Repair(f"variants[{index}].quote 出现多次，grounding.claims 中对应引文须标明唯一的 start。")
            answer["locations"][index] = _locate(text, quote, f"variants[{index}].quote", starts.pop())
    answer["notices"] = [i.wire() for i in notes.issues]
    answer["suggestions"] = {"basis": notes.basis, "aside": [a.wire() for a in notes.aside]}
    return answer


def _model_proposal(state):
    """Amendments use tags too. Neither a read handle nor a previous draft exports a pin."""
    proposal = deepcopy(state.get("proposal"))
    for variant in (proposal or {}).get("variants", []):
        for node in variant.get("formulas", []):
            if ref := node.get("metric_ref"):
                node["metric_ref"] = ref["metric_tag"]
    return proposal


async def _investigate(state, turn, context, tools, finish, audit, flow=None):
    """Spend only this turn's remaining allowance and use its verified model and transport."""
    from . import learn_tasks

    reserve = turn.policy.reserve_reextract_steps

    async def next_step(stage, prompt, data, validate, *, revision=None):
        from agentlab_harness.agent import AgentProfile
        from agentlab_harness.agent.structured import run_structured

        await turn.check()
        binding = turn.binding
        binding.verify(binding.client)
        system = turn.prepare(stage, prompt, revision=revision)
        # Selecting evidence must still leave an amendment and its first repair.
        spare = turn.available_steps - reserve - (2 if stage == "inquiry" else 0)
        if spare < 1:
            raise agent.Repair("保留剩余额度用于独立抽取。")
        profile = AgentProfile("semantic", system_prompt=system,
                               max_steps=min(spare, 1 + turn.policy.max_repair_attempts))
        return await run_structured(profile, binding.client, data, [], validate, audit["steps"],
                                    dispatch=agent.dispatch(turn))

    report = await learn_inquiry.inspect(state, turn)
    # A read with no budget for its follow-up cannot inform the proposal.
    while report["actions"] and turn.available_steps >= reserve + 3:
        visible = learn_inquiry.menu(report)

        async def choose(choice):
            return await learn_inquiry.select(state, turn, choice)

        previous = _model_proposal(state)
        action = await next_step("inquiry", learn_tasks.prompt("evidence"),
                                 {"menu": visible, "proposal": previous}, choose)
        if action["kind"] == "trial":
            state["trial"] = await trials.evaluate(turn.s, turn.p, state, turn)
            response = await learn_inquiry.trial_summary(state, turn, prior=False) or {"status": "local_only"}
        else:
            selected = next(t for t in tools if t.name == action["kind"])
            response = await selected.ainvoke(action["args"])
        trace = dict(action_id=action["action_id"], purpose=action["binding"]["purpose"],
                     before=digest(state.get("proposal")), evidence=digest(response))
        state.setdefault("investigations", []).append(trace)
        revision = flow.amendment(action) if flow else None
        instruction = (learn_tasks.PROMPTS[revision[0]] if revision else
                       learn_tasks.prompt("amend", structured=turn.binding.output["status"] == "declared",
                                          composite=bool(state.get("published_metrics"))))
        amended = await next_step("amend", instruction, {**context, "先前解释": previous,
                                                        "本次查证": response}, finish, revision=revision)
        trace["after"] = digest(amended.get("proposal"))
        if not amended.get("proposal"):
            if amended.get("question"):
                state["question"] = amended["question"]
            report = await learn_inquiry.inspect(state, turn)
            break
        if trace["before"] == trace["after"]:
            # A corrected citation or question need not change the executable rule.
            state.update(amended)
            report = await learn_inquiry.inspect(state, turn)
            break
        for key in ("trial", "proposal", "locations", "grounding", "suggestions", "notices",
                    "question", "factored_day"):
            state.pop(key, None)
        state.update(amended)
        if _automatic_trial(state["proposal"], turn):
            state["trial"] = await trials.evaluate(turn.s, turn.p, state, turn)
        report = await learn_inquiry.inspect(state, turn)
    return report


def _automatic_trial(proposal, turn):
    # Preserve the scoped-2 automatic trial only where it covers the entire proposal.
    return (proposal.get("roster") and turn.resources["remaining"]["reads"]
            and not Proposal.model_validate(proposal).extended())


async def run(s, p, state, consent, turn):
    from langchain_core.tools import tool
    from . import learn_tasks
    from .learning_turn import Turn

    # Never ask the provider or attempt a diagnostic read on an unreserved caller's behalf.
    require(isinstance(turn, Turn) and turn.record is not None and turn.binding is not None
            and turn.s is s and turn.p is p and turn.state is state and turn.consent == consent
            and turn.binding.turn is turn and not turn.binding.closed,
            "unreserved_turn", "未绑定本次学习的授权和用量记录，无法派发。", status=409)
    # Begin has no pre-existing source or supplement events. Its first source
    # entry is created by Turn.finish, from the same authorized materials.
    require(digest(state["materials"]) == turn.input_hash and digest(state.get("answers", [])) == turn.answers_hash
            and (not turn.fresh or (turn.kind == "begin" and state["materials"] == turn.body.materials
                                    and not state.get("answers") and not state.get("source_log"))),
            "unreserved_turn", "本轮材料或答复与已登记的输入不一致。", status=409)
    await turn.check()
    book = Materials(state)
    reserve = turn.policy.reserve_reextract_steps
    steps = max(0, turn.available_steps - reserve)
    context = book.context(turn)
    if state.get("answers"):
        # A supplement guides another proposal. It cannot independently establish
        # a literal in the original, sign the registration, or reinstate a vote.
        context["历次补充线索（不属于原文或签认）"] = [
            {key: entry[key] for key in ("revision", "issue_id", "answer_kind", "scope", "response")}
            for entry in state["answers"]
        ]
    context.update(步数上限=steps, 剩余访谈=turn.interviews_left, 时区=state["zone"],
                   允许模型读取探查值=turn.share_values, 允许模型读取试算摘要=turn.share_trial)
    # Distinguish parameters supplied by the execution API from unsettled business policy.
    context["执行契约"] = {
        "period": "试算期间按业务日指定，起日含、止日不含。试算窗口本身不是定义的筛选条件。",
        "observation": "缺少独立应报依据时，只能由操作人逐项核对并指定期间后进行探索，禁止据此宣称完整。",
        "unresolved": "列出会改变业务定义的未决定事项。执行时填入的参数和系统已有的限制不属于待定口径。"
    }
    if state.get("retry_of") and not book.metrics:
        from ..tsm.knowledge import Input, Interpretation, Relation
        from .learn_protocol import Claim
        context["按原材料重新组织一次候选"] = {
            "说明": "检查每层必填字段。每个 variants 元素均须有 left 对象，分母另填 right。保留全部约束。",
            "来源声明格式": {"kind": "source", "slot": "fact", "table": "对应获准表标识", "quote": "原文依据"},
            "无来源时": "缺口保留为 requirement（slot 为 goal），不生成虚构的来源引用。",
            "必填字段": {name: [key for key, v in model.model_fields.items() if v.is_required()]
                       for name, model in (("顶层", Proposal), ("fact", Relation),
                                           ("variants[]", Interpretation), ("left 或 right", Input),
                                           ("grounding.claims[]", Claim))}
        }
    if state.get("observed_only"):
        context["本次任务的授权目的"] = {
            "mode": "observed_only",
            "roster": None,
            "period": "操作人在试算时提供。",
            "限制": "本次仅描述可见数据。系统始终标记缺少完整性证明，不要求推断应报范围。",
            "unresolved": "只列仍影响本次可见数据计算的未决问题，没有则写 []。"
        }
    if previous := await learn_inquiry.trial_summary(state, turn, prior=True):
        context["原候选试算差异"] = previous
    if state.get("base") and len(json.dumps(state["base"], ensure_ascii=False)) <= 5200:
        context["已批准版本"] = state["base"]
    # Preserve event history. New information never silently reinstates an earlier vote.
    for key in ("proposal", "locations", "grounding", "suggestions", "notices", "mandate", "trial",
                "question", "progress", "probes", "factored_day", "review_basis", "observation", "inquiry",
                "interview_open", "proposal_failed", "investigations", "independent_extraction", "learning_tasks"):
        state.pop(key, None)

    state["probes"] = []
    tools = tools_for(s, p, state, turn)
    flow = learn_tasks.Flow(state, turn)
    flow.metadata()

    rejected = set()

    async def finish(obj):
        flow.current = "draft"
        try:
            parsed = candidate(state, obj, compile_rule=flow.compile)
            if "proposal" not in parsed and turn.available_steps > reserve and not learn_inquiry.exploratory(state, turn):
                raise agent.Repair("question 缺少可核对的候选。请先查阅未读材料或核对获准来源，列出可试算的具体解释。")
            if parsed.get("proposal"):
                flow.packet = obj
            return parsed
        except _SourceMismatch:
            # Either side of a contradictory citation may be wrong. Do not choose which one to replace.
            flow.correct(obj, ambiguous=True)
            if trace:
                trace[-1]["repair_kind"] = "source_binding"
            raise
        except ValidationError as error:
            flow.correct(obj)
            diagnostic = proposal_diagnostic(error, turn.usage["models"][-1])
            hint = diagnostic.detail[:turn.policy.max_repair_feedback_chars]
            if trace:
                trace[-1].update(repair_kind="proposal_schema", diagnostic=diagnostic.wire())
            key = json.dumps(obj, sort_keys=True, ensure_ascii=True)
            if key in rejected:
                if trace:
                    trace[-1].update(action="repair", reason=hint, repeated=True)
                raise Refusal("agent_incomplete", "同一无效结构已重复提交，停止本轮修订。") from error
            rejected.add(key)
            raise agent.Repair(hint, diagnostic=diagnostic.wire()) from error
        except agent.Repair:
            flow.correct(obj, ambiguous=not isinstance(obj, dict) or "variants" not in obj)
            raise

    trace = []
    native = turn.binding.mode.startswith("native_tools_")
    try:
        if steps <= 0:
            raise Refusal("agent_incomplete", "本任务模型步骤已用尽。")
        available = [tool(book.retrieve), *tools]
        if native and not context["未展示起点"] and context["列[表，名称，物理类型]"]["下一列"] is None:
            available = available[1:]
        if turn.binding.output["format"] == "json_schema" and not turn.share_values:
            available = available[:1]
        instruction = learn_tasks.prompt("rules", structured=turn.binding.output["status"] == "declared",
                                         composite=bool(book.metrics), metrics_only=bool(book.metrics and not book.tables))
        prompt = turn.prepare("proposal", instruction, available)
        answer, audit = await agent.ask(s, p, consent, prompt, context, finish, tools=available, steps=steps,
                                        turn=turn, trace=trace)
        state.update(answer, audit=audit)
        proposal = state.get("proposal") or {}
        if _automatic_trial(proposal, turn):
            # Let a consented native contrast use the existing select_evidence
            # menu. Eager evaluation otherwise consumes its handle before inquiry.
            contrast = (native and turn.share_values and turn.share_trial and len(proposal["variants"]) > 1
                        and turn.available_steps >= reserve + 3)
            if not contrast or not any(a["kind"] == "trial" for a in (await learn_inquiry.inspect(state, turn))["actions"]):
                state["trial"] = await trials.evaluate(s, p, state, turn)
        try:
            report = await _investigate(state, turn, context, tools, finish, audit, flow)
        except agent.Repair:
            report = await learn_inquiry.inspect(state, turn)
            report["stop"] = "inquiry_incomplete"
        state["inquiry"] = {k: v for k, v in report.items() if k != "actions"}
        state["question"] = report["question"]
        if state.get("proposal"):
            from .learn_reextract import collect
            await collect(state, turn)
            flow.conclude(report)
    except Refusal as exc:
        if exc.code not in ("agent_incomplete", "model_timeout", "model_error"):
            raise
        state.update(audit={"error": exc.code, "steps": trace or exc.details.get("diagnostics", [])},
                     question="", progress=dict(status="error", reason="未取得完整的结构化提议。",
                                                resume="核实剩余额度和接入后补充材料。"))
    state["retrievals"] = book.calls
    flow.record()
    state["hint_receipt"] = dict(version=1, enabled=book.hints, search_ranking=book.ranked,
                                tail_preview=book.tail, available=["search_ranking", "tail_preview"])
    if "progress" not in state:
        asking = bool(state.get("question") and turn.interviews_left)
        state["progress"] = dict(status="interview" if asking else "material",
                                 reason="候选或比较试算尚未取得独立登记。",
                                 resume="核对候选和每项适用范围，有未决事实时先补充原件。")
    state["interview_open"] = state["progress"]["status"] == "interview"
    state["proposal_failed"] = state["progress"]["status"] == "error"
    return state
