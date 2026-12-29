"""Six scoped checks over the active learning turn. None is a vote, a grant or a saved read."""
from __future__ import annotations

from copy import deepcopy

from pydantic import TypeAdapter, ValidationError

from ..contracts import digest, require
from ..tsm.knowledge import Proposal, Relation
from . import learn_registration

VERSION = "tally.learning.tasks/1"
DEPENDENCIES = {
    "metadata": (),
    "relations": ("metadata",),
    "fields": ("relations",),
    "rules": ("fields",),
    "evidence": ("rules",),
    "draft": ("rules", "evidence"),
}
# Only the host chooses a repair scope. Operator prose and diagnostics are never parsed as commands.
FIELDS = {
    "relations": ("fact", "roster"),
    "fields": ("axes", "types"),
    "rules": ("name", "unit", "variants", "question", "unresolved", "grounding"),
    "draft": ("grounding", "issues", "basis", "aside"),
}
SCOPES = {"relations": "relation_keys", "fields": "fields_and_types",
          "rules": "rules_with_grounding", "draft": "draft_only"}
PROMPTS = {
    "metadata": "只核对本次授权目录与材料位置。未展示部分可分段读取。只有实际记载方式不明才剖析对应列。",
    "relations": "只核对明细和独立清单。用目录标识、业务日和有序业务键逐一对应。无独立清单时 roster 为空。",
    "fields": "只核对事实列的角色和语义。分组用 axes，类型用 types。身份、日期与分类分开，勿把整列解释改成逐行筛选。",
    "rules": """按获准原文建立可试算的规则候选。先提交一个完整候选包，缺事实时才按当前菜单查证。
各解释单独保留共同总体、局部限定、否定和例外。计数按身份，求和按列，比率保留分母。执行期间由试算指定。
严格使用原值和连续引文。示例、历史和数据现象不能决定业务意图。缺报不能作零，不能为通过试算删除条件。
只给真正不同的解释，多项须问一项能区分其后果的具体问题。已答或可查的事实不重复问。未决限制单列。
修正规则时同步核对并更新 grounding 中的原文、分支及候选引用，其他字段不变。不能确认登记、批准或发布。""",
    "evidence": "只从本次查证菜单选一项能区分解释的动作。仅提供动作的 action_id 和原 fingerprint。",
    "draft": "只整理原文主张、必要未决项和待核对的位置。逐项核对声明与执行条件的来源、变体和分支。不得替人选择或确认。",
}
_LINK = """fact 与 roster 为 {table:目录标识,keys:[不含日期的有序键列],day:日期列}，独立清单未知写 null。
axes 是列到分类角色的映射。types 是事实列到 number/text/code/identity/boolean/date 的映射。不需要映射时给空映射。"""
_RULE = """各 variants 项含 meaning、quote、population、left、right。总体无条件用 null。
left 和可选 right 含 op(sum/count)、field(计数时 null)、where(无限制时 null)。过滤用 all、any、not 组合。
原子含 field、op(eq/ne/gt/ge/lt/le/in/not_in/is_null/present)、values 数组。"""
_SOURCE = """grounding 的 version 为 1，claims 逐项给 kind、slot、quote 和适用的 table、field、op、values、start、variant、branch。
source 对应 fact/roster，identity 对应 identity/time，measure 对应 left/right，requirement 对应 goal/scope，
axis 对应 axes.列名，condition/exception 对应 population.列名、left.列名或 right.列名。引用重复时给字符起点。
每条条件按需注明从 1 起的候选和规范分支，省略候选表示全部解释。"""
_WIRE = ("候选含 name、unit、fact、roster、axes、types、variants、question、unresolved、grounding。"
         "无问题写空串，无未决项写空数组。可另给 issues、basis、aside。\n" + _LINK + "\n" + _RULE)


def prompt(stage, *, structured=False):
    """No operation includes a transcript of the other task prompts."""
    if stage == "amend":
        return ("仅根据本次已获查证结果修正受影响的规则。保留未受影响的身份、字段、限定和引文。"
                "查证不能覆盖业务决定。提交修订后的完整候选。" + ("" if structured else "\n" + _WIRE))
    if stage == "rules":
        return PROMPTS["rules"] + "\n" + _SOURCE + ("" if structured else "\n" + _WIRE)
    return PROMPTS[stage]


def _relations(raw, tables, observed_only):
    from .agent import Repair

    links = {}
    for name in FIELDS["relations"]:
        value = raw.get(name)
        if name == "roster" and value is None:
            links[name] = None
            continue
        link = Relation.model_validate(value)
        visible = tables.get(link.table, {}).get("columns", {})
        if not {link.day, *link.keys} <= visible.keys():
            raise Repair("来源和身份必须引用本次可见目录。")
        keys = [key for key in link.keys if key != link.day]
        if not keys or len(keys) != len(set(keys)):
            raise Repair("业务日以外需要不重复的身份列。")
        links[name] = dict(link.wire(), keys=keys)
    a, b = links.values()
    if observed_only and b:
        raise Repair("本任务只允许探索实收记录，不能指定独立清单。")
    if b and (a["table"] == b["table"] or len(a["keys"]) != len(b["keys"])):
        raise Repair("独立清单须使用另一张表，业务键与明细逐项对应。")
    return links


def _fields(raw, columns):
    from .agent import Repair

    fields = {name: TypeAdapter(Proposal.model_fields[name].annotation).validate_python(raw.get(name, {}))
              for name in FIELDS["fields"]}
    axes = fields["axes"]
    if (not (axes.keys() | fields["types"].keys()) <= columns.keys()
            or len(set(axes.values())) != len(axes) or len(axes) > 24):
        raise Repair("角色和类型只指向事实目录中的不同列，分类角色必须可区分。")
    return fields


def _probes(state, usage, names):
    measured = {r["digest"] for r in usage["reads"] if r["kind"] == "probe" and r.get("adopted")
                and r.get("complete") and r["status"] in ("received", "reused")}
    observed = []
    for probe in state.get("probes", []):
        if probe["tool"] in names and probe["status"] == "observed":
            ref = digest({k: probe[k] for k in ("summary", "receipts", "vector")})
            require(ref in measured, "invalid_evidence", "本次查证没有对应的读取回执。")
            observed.append([probe["tool"], digest(probe["args"]), ref])
    return observed


def _metadata(state, profiles):
    catalog = {}
    for tag, table in state["tables"].items():
        columns = table["column_order"]
        require(len(columns) == len(set(columns)) and set(columns) == table["columns"].keys(),
                "coverage_missing", "可见列的名称和位置不一致。")
        catalog[tag] = [table["table"], [[c, table["columns"][c]] for c in columns]]
    return dict(catalog=catalog, profiles=profiles)


def _evidence(state, report, usage):
    checks = report.get("checks", [])
    trial = state.get("trial")
    receipts = []
    for read in usage["reads"]:
        if read.get("complete") and read.get("adopted") and read["status"] in ("received", "reused"):
            receipts.append([read["kind"], read["status"], read["digest"]])
    if checks:
        seal = digest({k: trial[k] for k in ("feedback", "receipts", "vector")})
        require(any(r[0] == "trial" and r[2] == seal for r in receipts)
                and all(c["receipts"] == digest(trial["receipts"]) and c["scope"] == usage["scope"] for c in checks),
                "invalid_evidence", "查证摘要缺少同版派发或读取回执。")
    return dict(receipts=receipts, checks=[digest(c) for c in checks], gaps=[g["id"] for g in report.get("gaps", [])])


def _draft(state, review, evidence):
    proposal = Proposal.model_validate(state["proposal"]).wire()
    options = []
    for i, variant in enumerate(proposal["variants"]):
        start, end = state["locations"][i]
        require(0 <= start < end <= len(state["materials"]) and state["materials"][start:end] == variant["quote"],
                "invalid_evidence", "登记草案的原文位置不一致。")
        rule = learn_registration.execution(proposal, i)
        paths = [key for key, _ in learn_registration.atoms(rule)]
        require(len(paths) == len(set(paths)), "invalid_evidence", "登记草案存在无法区分的位置。")
        options.append(dict(index=i, rule=digest(rule), positions=paths))
    return dict(options=options, pending=[p["id"] for p in review["pending"]],
                contrasts=evidence["gaps"], issues=len(state.get("notices", [])) + len(proposal["unresolved"]))


class Flow:
    """Revalidate changed inputs only within this reservation. No previous status is imported."""

    def __init__(self, state, turn):
        self.state, self.turn = state, turn
        self.scope = digest([VERSION, turn.uid, turn.vector, turn.actor, turn.usage["method"],
                             turn.usage["destination"], turn.share_values, turn.share_trial])
        self.nodes = {name: dict(status="not_run", runs=0) for name in DEPENDENCIES}
        self.values = {}
        self.current = "metadata"
        self.packet = None

    def _invalidate(self, name):
        self.values.pop(name, None)
        if self.nodes[name]["runs"]:
            self.nodes[name] = dict(status="stale", runs=self.nodes[name]["runs"])
        for child, parents in DEPENDENCIES.items():
            if name in parents and self.nodes[child]["status"] not in ("not_run", "stale"):
                self._invalidate(child)

    def _run(self, name, inputs, check):
        self.current = name
        parents = {k: self.nodes[k]["fingerprint"] for k in DEPENDENCIES[name]}
        key = digest([self.scope, name, parents, inputs])
        previous = self.nodes[name]
        if name in self.values and previous["input"] == key:
            return deepcopy(self.values[name])
        self._invalidate(name)
        row = self.nodes[name] = dict(status="rejected", runs=previous["runs"] + 1, input=key, parents=parents)
        value = check()
        row.update(status="checked", output=digest(value), fingerprint=digest([key, value]))
        self.values[name] = deepcopy(value)
        return value

    def metadata(self):
        profiles = _probes(self.state, self.turn.usage, {"profile"})
        result = self._run("metadata", [self.state["tables"], profiles], lambda: _metadata(self.state, profiles))
        self.nodes["metadata"]["profiles"] = len(profiles)
        return result

    def relations(self, raw):
        observed = self.state.get("observed_only", False)
        probes = _probes(self.state, self.turn.usage, {"check_identity", "check_correspondence"})
        return self._run("relations", [observed, probes, {k: raw.get(k) for k in FIELDS["relations"]}],
                         lambda: _relations(raw, self.state["tables"], observed))

    def fields(self, raw):
        columns = self.state["tables"][self.values["relations"]["fact"]["table"]]["columns"]
        probes = _probes(self.state, self.turn.usage, {"check_distribution"})
        return self._run("fields", [probes, {k: raw.get(k) for k in FIELDS["fields"]}],
                         lambda: _fields(raw, columns))

    def compile(self, raw):
        from .agent import Repair
        from .learning import validate_proposal

        def validate():
            return validate_proposal(raw, self.state["tables"], self.state["materials"])

        self.metadata()
        try:
            self.relations(raw)
            self.fields(raw)
        except ValidationError as component:
            # Component validators lose the parent key (e.g. "axes"). Reuse
            # the full validator to recover paths without accepting any rule.
            try:
                validate()
            except ValidationError as full:
                raise full from component
            except Repair:
                pass
            raise
        result = self._run("rules", [raw, self.turn.input_hash, self.turn.answers_hash], validate)
        self.current = "draft"
        return result

    def correct(self, obj, *, ambiguous=False):
        """Restrict the next native menu to an independently replaceable part of this same packet."""
        task = self.current
        if task not in FIELDS or type(obj) is not dict:
            return
        if task == "draft":
            self._invalidate("draft")
            self.nodes[task] = dict(status="rejected", runs=self.nodes[task]["runs"] + 1)
        if self.turn.usage["models"]:
            self.turn.usage["models"][-1]["repair_task"] = task
        menu = self.turn.binding.native
        if menu and menu.stage == "proposal":
            if ambiguous:
                menu.task = menu.original = None
            else:
                menu.focus(task, obj)

    def amendment(self, action):
        """Use only a server-selected read and the already validated packet from this same turn."""
        if not self.turn.binding.native or not self.packet:
            return None
        if action["kind"] != "trial" and not self.packet.get("roster"):
            # Establishing a missing source can change links, rules and citations together.
            return None
        target = {"check_identity": "relations", "check_correspondence": "relations",
                  "profile": "fields", "trial": "rules"}.get(action["kind"])
        return (target, self.packet) if target else None

    def conclude(self, report):
        from .learn_reextract import review

        state = self.state
        if not state.get("proposal") or "rules" not in self.values:
            return
        compiled = self.values["rules"]
        if digest(compiled["proposal"]) != digest(state["proposal"]):
            self._invalidate("rules")
            return
        evidence = self._run("evidence", [report, self.turn.usage["reads"], state.get("trial")],
                             lambda: _evidence(state, report, self.turn.usage))
        self.nodes["evidence"].update(status="observed" if evidence["checks"] else "unmeasured",
                                      measured_checks=len(evidence["checks"]), gaps=len(evidence["gaps"]))
        comparison = review(state)
        self._run("draft", [state["proposal"], state["locations"], state.get("grounding"), state.get("notices"),
                            comparison["version"]], lambda: _draft(state, comparison, evidence))
        self.nodes["draft"]["status"] = "draft"

    def record(self):
        result = dict(protocol=VERSION, scope=self.scope, action=self.turn.action_id, nodes=deepcopy(self.nodes),
                      draft=deepcopy(self.values.get("draft")))
        result["version"] = digest(result)
        self.state["learning_tasks"] = result
        self.turn.usage["learning_tasks"] = result["version"]
