"""Decide whether two independently sealed records answer the same question."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass
from itertools import product
from typing import NamedTuple

from sqlalchemy import JSON, select, type_coerce
from sqlalchemy.types import TypeDecorator

from app.db.base import utcnow
from app.db.models_tally import TallyAction, TallyMaterial, TallyRecord

from .. import editions
from ..contracts import AnalysisOptions, Refusal, digest, require
from ..tse import planning
from ..tse.request import Request, member_scope, scope, tree
from ..tsm import identity, predicates
from ..tsm.binding import Definition, Tables
from ..tsm.capabilities import restriction
from ..tsm.graph import Scoped
from ..tsm.knowledge import Test
from . import records
from .access import Release, authorize, current_sources, identity as actor_id, validate_actor


def _check(ok, message="更正前后的业务范围、目标或操作不同。"):
    require(ok, "different_coordinate", message)


@dataclass
class _Budget:
    """One allowance for the entire correction, including every panel and release."""
    remaining: int = 1_000_000

    def spend(self, steps):
        self.remaining -= steps
        _check(self.remaining >= 0, "条件组合超出等价核验上限，无法确认范围一致。请简化条件。")


class _Atom(NamedTuple):
    field: tuple
    op: str
    values: tuple


def _atom(slot, test, domain):
    op = {"eq": "in", "ne": "not_in"}.get(test.op, test.op)
    return _Atom((slot, domain.kind), op, tuple(sorted(set(predicates.literals(test, domain)))))


def _query(d, q):
    if isinstance(d, Scoped):
        program = d.program
        slots = identity.slots(program)
        atoms = []
        for f in q.filters:
            field = program.roles[f.dimension]
            test = Test(field=field, op="in" if f.op == "in" else "not_in", values=f.members)
            atoms.append(_atom((f.dimension, slots[field]), test, program.domains[field]))
        return tree(q), atoms
    # The original table and workflow formats consume opaque member strings.
    _check(q.logic is None)
    return predicates.conjunction(list(range(len(q.filters)))), [
        _Atom((f.dimension, "text"), "in" if f.op == "in" else "not_in", tuple(sorted(set(f.members))))
        for f in q.filters]


def _rule(program, branches):
    slots = identity.slots(program)
    root, tests = predicates.expression(branches)
    return root, [_atom(slots[t.field], t, program.domains[t.field]) for t in tests]


def _normal(node, atoms, negate=False):
    """Fast proof for identical, associative, commutative and De Morgan forms."""
    if node is None:
        return True
    if type(node) is int:
        atom = atoms[node]
        return atom._replace(op=predicates.INVERSE[atom.op]) if negate else atom
    if "not" in node:
        return _normal(node["not"], atoms, not negate)
    op, children = next(iter(node.items()))
    if negate:
        op = "any" if op == "all" else "all"
    terms = set()
    for child in children:
        term = _normal(child, atoms, negate)
        if type(term) is tuple and term[0] == op:
            terms.update(term[1])
        else:
            terms.add(term)
    return next(iter(terms)) if len(terms) == 1 else (op, frozenset(terms))


def _cases(atoms, budget):
    """One slot is shared by all its occurrences, including overlapping member sets.

    Use even ranks for typed literals. Odd ranks cover every open interval
    and the tails. Extra intervals in discrete domains can only prevent a
    proof. For equality alone one outside representative suffices. NULL is
    always separate, even when all non-null values give the same result.
    """
    values = {v for atom in atoms for v in atom.values}
    if atoms[0].field[1] == "boolean":
        values.update((False, True))
    ranks = {value: 2 * i for i, value in enumerate(sorted(values))}
    if atoms[0].field[1] == "boolean":
        points = [None, *ranks.values()]
    elif any(a.op in {"lt", "le", "gt", "ge"} for a in atoms):
        points = [None, *range(-1, 2 * len(ranks))]
    else:
        points = [None, -1, *ranks.values()]
    budget.spend(len(points) * len(atoms))
    # Comparisons in rank space preserve the typed order above. Index large
    # IN lists once instead of re-parsing every literal for every point.
    order = predicates.domain("INTEGER")
    columns = []
    for atom in atoms:
        members = {ranks[v] for v in atom.values}
        if atom.op in {"in", "not_in"}:
            columns.append([None if r is None else (r in members) == (atom.op == "in") for r in points])
        else:
            ranked = atom._replace(values=tuple(members))
            columns.append([predicates.compare(ranked, r, order) for r in points])
    return set(zip(*columns))


def _same_truth(left, right, budget):
    """Only an actual counterexample returns False. Inconclusive proofs raise."""
    a, b = left[1], right[1]
    budget.spend(sum(1 + len(t.values) for t in a + b))
    if _normal(*left) == _normal(*right):
        return True
    # Finite counterfactuals over the full typed domains, never the rows
    # observed in this batch. Budget the product before enumerating it.
    by_field = defaultdict(list)
    for atom in dict.fromkeys(a + b):
        by_field[atom.field].append(atom)
    size, choices = 1, []
    for atoms in by_field.values():
        cases = _cases(atoms, budget)
        size *= len(cases)
        choices.append(cases)
    budget.spend(size * (len(a) + len(b) + 1))
    order = [t for group in by_field.values() for t in group]
    positions = {atom: i for i, atom in enumerate(order)}
    ia, ib = [positions[t] for t in a], [positions[t] for t in b]
    for case in product(*choices):
        assignment = [x for part in case for x in part]
        if (predicates.evaluate(left[0], lambda i: assignment[ia[i]]) is not
                predicates.evaluate(right[0], lambda i: assignment[ib[i]])):
            return False
    return True


def _equivalent(left, right, budget):
    _check(_same_truth(left, right, budget), "筛选、总体或计入条件存在不同的真值，不能确认为同一范围。")


def _model(d: Definition):
    # Learned definitions carry executable population and input conditions.
    # Their model.population is explanatory text. In the original format
    # model.population itself is part of the approved business definition.
    labels = {"__all__": {"label"}}
    return d.model.model_dump(exclude={
        "name": True, "aliases": True, "digits": True, "description": True, "basis": True,
        "owner": True, "hypotheses": True, **({"population": True} if isinstance(d, Scoped) else {}),
        "dimensions": labels, "measures": labels, "facts": labels, "formulas": labels,
        "policy": {"allowed"}})


def _path(d, key):
    path = next((p for p in d.binding.implementations if p.key == key), None)
    _check(path, "无法核对原件的执行路径。")
    if isinstance(path, Tables):
        return path.model_dump(exclude={"consistency_basis": True, "facts": {"__all__": {
            "snapshot_id": True, "proof": True, "roles": {"__all__": {"mapping": {"__all__": {"label"}}}}}}})
    return path.model_dump(exclude={"equivalence"})


def _approvals(d, root, graph):
    """Only approvals used by this question must survive every revision."""
    if root.kind == "report":
        _check(all(graph[k].kind in {"analysis", "investigation", "version"} for k in root.parents))
        return [_approvals(d, graph[k], graph) for k in root.parents]
    q = root.body["request"]
    if root.kind == "investigation":
        h = q["hypothesis"]
        _check("investigation" in d.binding.uses and "C09" in d.model.policy.allowed
               and h in d.model.hypotheses and h in d.binding.evidence
               and (not q.get("scope_id") or q["scope_id"] in d.binding.inquiry_scopes)
               and (not q.get("anchor") or graph[q["anchor"]].kind in {"analysis", "observation"}),
               "调查授权在发布链上曾中断。")
        case = d.binding.inquiry_scopes[q["scope_id"]] if q.get("scope_id") else None
        anchor = _approvals(d, graph[q["anchor"]], graph) if q.get("anchor") else None
        links = [link.model_dump(exclude={"snapshot_id"}) for link in d.binding.evidence[h]]
        return case, d.model.hypotheses[h], links, anchor
    ref = q.get("reference")
    if ref and ref["kind"] != "actual":
        _check(root.purpose in d.binding.uses and ref["approved_id"] in d.binding.references,
               "所用参照的批准在发布链上曾中断。")
        return d.binding.references[ref["approved_id"]]


def _revision(before: Release, after: Release, paths, budget, root, graph):
    a, b = before.d, after.d
    _check(type(a) is type(b) and before.row.family == after.row.family
           and a.binding.space_id == b.binding.space_id and a.binding.key == b.binding.key
           and a.binding.calendar == b.binding.calendar and a.binding.valid == b.binding.valid
           and _model(a) == _model(b), "发布间的指标、总体、角色、输出或时间定义不一致。")
    _check(_approvals(a, root, graph) == _approvals(b, root, graph),
           "所用批准参照、调查授权或取证依据在发布链上不连续。")
    if not isinstance(a, Scoped):
        for path in paths:
            _check(_path(a, path) == _path(b, path), "发布间的事实、角色映射或实施范围不一致。")
        return

    old, new = a.program, b.program
    _check(a.model.population == old.rule.meaning and b.model.population == new.rule.meaning,
           "发布总体说明与执行定义不符。")
    if old != new:
        _check(new.evidence.get("previous") == before.row.id, "缺少原发布的业务身份沿用记录。")
        inherited = identity.inherit(old, new.domains, new.evidence.get("continuity"))
        _check(all(new.slots.get(k) == v for k, v in inherited.items())
               and set(new.slots.values()) & set(identity.slots(old).values()) == set(inherited.values()),
               "跨版业务角色没有连续、唯一的身份。")
    # Reuse the approved restatement checks for clock, grain, types and roles.
    # Restatement may change populations. Corrections additionally require
    # equivalent global and local membership and the very same input slots.
    identity.restatement(a, b, a.program.roles.keys())
    _check(old.roster and new.roster and old.roster == new.roster and old.control == new.control
           and old.sources[old.roster.table].model_dump(exclude={"snapshot_id"}) ==
           new.sources[new.roster.table].model_dump(exclude={"snapshot_id"}),
           "跨版应报总体的身份或类型不同。")
    _equivalent(_rule(old, old.rule.population), _rule(new, new.rule.population), budget)
    for name, term in old.rule.inputs().items():
        other = new.rule.inputs()[name]
        _check(term.op == other.op and identity.slots(old).get(term.field) == identity.slots(new).get(other.field),
               "跨版计入量或计入方式不同。")
        _equivalent(_rule(old, term.where), _rule(new, other.where), budget)


def _options(q):
    return q.groups, set(q.operations), set(q.preferred), q.method, q.players, q.search


def _visibility(row):
    # Slot continuity carries types across learned revisions. Original paths
    # instead need the source schema contract, independent of batch identity.
    return {k: (v["domain"], None if row.body.get("scoped") else v.get("schemas"))
            for k, v in row.body["vector"].items()}


def _origin(row):
    origin = row.body.get("origin", {})
    if row.purpose == "monitor":
        return origin["watch"], origin["position"]
    if row.purpose == "workflow":
        return origin["node"]
    if row.purpose == "restate":
        return origin["original"]


@dataclass
class _Comparison:
    releases: dict[str, Release]
    left: dict[str, TallyRecord]
    right: dict[str, TallyRecord]
    budget: _Budget

    def _request(self, row):
        d = self.releases[row.release_id].d
        q = Request.model_validate(row.body["request"])
        _check(q.release_id == row.release_id, "问题与实际发布不一致。")
        return planning.bind(d, q, row.purpose)

    def _point(self, obs, bound, side):
        ep = obs.body["endpoint"]
        coord = ep["coordinate"]
        _check(obs.kind == "observation" and obs.release_id == bound.request.release_id
               and ep["id"] == obs.id and ep["kind"] == "actual" and ep["release"] == obs.release_id
               and coord["side"] == ep["side"] and coord["output"] == bound.definition.model.output
               and coord["cell"] == "parent" and coord["path"] == obs.body["path"]
               and ep["window"] == bound.windows[side], "观测的发布、端点、目标或期间不符。")
        # A reused observation can play a different role in this analysis.
        # Bind its own sealed question as well as the role it plays here.
        actual = self._request(obs)
        _check(ep["window"] == actual.windows[ep["side"]], "复用观测的原始期间不符。")
        if actual.request.filters != bound.request.filters or actual.request.logic != bound.request.logic:
            _equivalent(_query(actual.definition, actual.request),
                        _query(bound.definition, bound.request), self.budget)
        return (obs.purpose, _origin(obs), obs.body["path"], _visibility(obs),
                actual.request.as_of, ep["window"], ep["groups"])

    def _measurement(self, old, new, operation):
        a, b = self._request(old), self._request(new)
        q, r = a.request, b.request
        _check(_options(q) == _options(r) and q.as_of == r.as_of and _origin(old) == _origin(new)
               and a.windows == b.windows and a.approval == b.approval,
               "期间、参照、知识时点、分组或分析目标不同。")
        if q.filters != r.filters or q.logic != r.logic:
            _equivalent(_query(a.definition, q), _query(b.definition, r), self.budget)
        if old.kind == "observation":
            side = old.body["endpoint"]["side"]
            _check(side == new.body["endpoint"]["side"]
                   and self._point(old, a, side) == self._point(new, b, side),
                   "观测的端点角色、可见范围或实际分组不同。")
            return

        x, y = old.body, new.body
        left, right = x["analysis"], y["analysis"]
        # A degraded result may lack a claim or one of its observation sides.
        provided = {c["kind"]: records.claim_sides(new, c) for c in right["claims"] if c["status"] == "verified"}
        if operation:
            require(operation in provided, "missing_claim", "更正版本缺少指定声明。")
        for claim in left["claims"]:
            if operation is None or claim["kind"] == operation:
                sides = records.claim_sides(old, claim)
                _check("target" in sides and sides <= provided.get(claim["kind"], set()),
                       "更正版本未覆盖原声明实际引用的观测端点。")
        _check(x["endpoints"].keys() == y["endpoints"].keys() and "target" in x["endpoints"]
               and x["approval"] == a.approval and y["approval"] == b.approval
               and _options(AnalysisOptions.model_validate(left["options"])) ==
               _options(AnalysisOptions.model_validate(right["options"])),
               "实际用于分析的目标、参照或操作不同。")
        for side, key in x["endpoints"].items():
            other = y["endpoints"][side]
            _check(key in old.parents and other in new.parents and
                   self._point(self.left[key], a, side) == self._point(self.right[other], b, side),
                   "分析实际采用的观测范围、时点、用途或分组不同。")

    def _inquiry(self, row, graph):
        from .investigation import Inquiry

        d = self.releases[row.release_id].d
        q = Inquiry.model_validate(row.body["request"])
        rule = d.model.hypotheses[q.hypothesis]
        case = d.binding.inquiry_scopes[q.scope_id] if q.scope_id else None
        links = [link.model_dump(exclude={"snapshot_id", "proof"}) for link in d.binding.evidence[q.hypothesis]]
        context = row.body["investigation"]["context"]
        point = None
        if q.anchor:
            anchor = graph[q.anchor]
            _check(row.parents == [anchor.id] and anchor.release_id == row.release_id
                   and anchor.kind in {"observation", "analysis"})
            point = anchor.id if anchor.kind == "observation" else anchor.body["endpoints"]["target"]
        else:
            _check(q.release_id == row.release_id and case and not row.parents)
        _check(point == context["anchor_point"] and context["asset"] == (case.asset if case else None))
        return (q.subject, q.hypothesis, q.scope_id, q.start, q.end, q.known_at,
                rule, case, links, _visibility(row))

    def compare(self, old, new, operation=None):
        _check(old.kind == new.kind and old.purpose == new.purpose and old.actor_id == new.actor_id,
               "原件类型、用途或出具人不同。")
        if old.kind in {"observation", "analysis"}:
            self._measurement(old, new, operation)
            return
        _check(len(old.parents) == len(new.parents), "报告点集或所引用的原件不同。")
        if old.kind == "investigation":
            _check(self._inquiry(old, self.left) == self._inquiry(new, self.right),
                   "调查对象、假设、取证范围或知识时点不同。")
        elif old.kind == "version":
            for row, graph in ((old, self.left), (new, self.right)):
                q = row.body["request"]
                result = row.body["version_analysis"]
                _check(row.parents == [q["old"], q["new"]] and q["mode"] == result["mode"]
                       and graph[q["new"]].release_id == row.release_id
                       and all(graph[k].kind == "observation" for k in row.parents))
                for cell, point in result["cells"].items():
                    i, j = map(int, cell)
                    _check(point["rules"] == graph[row.parents[i]].release_id and point["input"] == row.parents[j],
                           "跨版对照实际使用的规则版本或输入不符。")
            _check(old.body["request"]["mode"] == new.body["request"]["mode"]
                   and all(self.left[u].release_id == self.right[v].release_id
                           for u, v in zip(old.parents, new.parents)), "跨版对照的规则版本或分配方式不同。")
        else:
            _check(old.kind == "report" and old.parents == old.body["report"]["points"]
                   and new.parents == new.body["report"]["points"])
            _check(all(self.left[u].kind in {"analysis", "investigation", "version"}
                       and self.left[u].release_id == old.release_id and self.right[v].release_id == new.release_id
                       for u, v in zip(old.parents, new.parents)), "报告引用的实际发布不一致。")
        for u, v in zip(old.parents, new.parents):
            self.compare(self.left[u], self.right[v])


def _permissions(chain, root, graph, operation):
    """Check the original claims being replaced and the points they actually cite."""
    purposes, operations, points = {root.purpose}, set(), set()
    panels = root.parents if root.kind == "report" else [root.id]
    for key in panels:
        row = graph[key]
        purposes.add(row.purpose)
        if row.kind == "analysis":
            for claim in row.body["analysis"]["claims"]:
                if claim["status"] == "verified" and (operation is None or operation == claim["kind"]):
                    operations.add(claim["kind"])
                    points.update(row.body["endpoints"][side] for side in records.claim_sides(row, claim))
        elif row.kind == "investigation":
            operations.add("C09")
            # An inquiry cites the subject on the target, not all anchor claims.
            if row.parents:
                anchor = graph[row.parents[0]]
                purposes.add(anchor.purpose)
                context = row.body["investigation"]["context"]
                points.add(context["anchor_point"])
                groups = (anchor.body["analysis"]["options"]["groups"] if anchor.kind == "analysis"
                          else anchor.body["endpoint"]["groups"])
                if context["role"] in groups:
                    operations.add("C02")
        elif row.kind == "version":
            operations.add("C10")
        elif row.kind == "observation":
            point = row.body["endpoint"]
            operations.add("C04" if point["side"] == "reference" else "C01")
            if point["groups"]:
                operations.add("C02")
            points.add(row.id)

    # Reused and supplemented observations can carry their own approved use.
    seen = set()
    while points:
        uid = points.pop()
        seen.add(uid)
        purposes.add(graph[uid].purpose)
        points.update(set(graph[uid].parents) - seen)

    for d in chain:
        _check(purposes.issubset(d.binding.uses), "更正所需的用途授权在发布链上曾中断。")
        for op in sorted(operations):
            # Only immutable publication policy, never the temporary head switches.
            if reason := restriction(d.model, op):
                raise Refusal("different_coordinate", f"更正所需的操作许可在发布链上曾中断。{reason}")


async def check(s, p, old, new, graph, other, operation):
    """Both DAGs have already passed records.load. Follow actual approved
    predecessors, never infer continuity from a family or version number.
    """
    releases = {}
    for uid in {r.release_id for g in (graph, other) for r in g.values()}:
        releases[uid] = await authorize(s, p, uid, historical=True)
    before, after = releases[old.release_id], releases[new.release_id]
    require(before.row.family == after.row.family, "wrong_release", "更正不能改变指标身份。")
    budget = _Budget()
    try:
        paths = {r.body["path"] for g in (graph, other) for r in g.values() if r.kind == "observation"}
        chain = [after.d]
        while after.row.id != before.row.id:
            previous = after.row.manifest.get("previous")
            _check(previous and after.row.version > before.row.version and len(chain) <= 64,
                   "无法确认同一发布链上的连续修订。")
            if previous not in releases:
                releases[previous] = await authorize(s, p, previous, historical=True)
            parent = releases[previous]
            _check(parent.row.version < after.row.version, "发布修订顺序不符。")
            await asyncio.to_thread(_revision, parent, after, paths, budget, old, graph)
            after = parent
            chain.append(parent.d)
        comparison = _Comparison(releases, graph, other, budget)
        await asyncio.to_thread(comparison.compare, old, new, operation)
        if len(chain) > 1:
            _permissions(chain, old, graph, operation)
    except Refusal as exc:
        if exc.code in {"different_coordinate", "missing_claim"}:
            raise
        raise Refusal("different_coordinate", "无法核对发布连续性、业务身份或原始条件。") from None
    except (KeyError, IndexError, TypeError, ValueError):
        raise Refusal("different_coordinate", "原件缺少可确认同题更正的范围或类型依据。") from None


class _Scope(NamedTuple):
    fingerprint: str
    header: tuple
    shape: str
    logic: object
    endpoints: dict
    claims: set
    material_hash: str | None
    point_proof: str | None


def _scope(data):
    """The seal covers one JSON document. Only its digest and structural
    witnesses leave the integrity check, never values, text or receipts.
    """
    _check(data.get("scoped") and editions.available(data) and data["run_id"] is None
           and not data.get("workflow") and data.get("tier") != "withheld")
    q = data["request"]
    _check(q["release_id"] == data["release"])
    shape = [data["manifest"], {k: v for k, v in q.items()
                               if k not in {"logic", "question", "timeout_s", "query_budget", "row_budget"}}]
    endpoints, claims, proof = {}, set(), None
    if data["kind"] == "observation":
        point = data["endpoint"]
        _check(not data["parents"] and point["id"] == data["id"] and point["release"] == data["release"]
               and point["kind"] == "actual" and point["side"] == point["coordinate"]["side"]
               and data["path"] == point["coordinate"]["path"])
        proof = digest([data["binding"]["obligations"]["query"], point["scope"]])
        shape.extend([data["path"], point["side"], point["window"], point["groups"],
                      {k: v["domain"] for k, v in data["vector"].items()}])
    else:
        endpoints = data["endpoints"]
        _check(data["kind"] == "analysis" and set(endpoints) in ({"target"}, {"target", "reference"})
               and list(endpoints.values()) == data["parents"]
               and (not data.get("plan") or data["plan"]["request"] == q))
        claims = {c["kind"] for c in data["analysis"]["claims"] if c["status"] == "verified"}
        _check("C01" in claims and any(c["kind"] == "C01" and c["basis"] == [endpoints["target"]]
                                       for c in data["analysis"]["claims"]))
        shape.append(data["analysis"]["options"])
    header = tuple(data[k] for k in ("id", "release", "kind", "actor_id", "purpose", "action", "attempt",
                                     "expires_at", "parents"))
    return _Scope(digest(data), header, digest(shape), q.get("logic"), endpoints, claims, data.get("material_hash"), proof)


class _SealedScope(TypeDecorator):
    """Validate the monolithic seal at the result boundary. Do not load a
    replacement ORM object into the reader's session or read material contents.
    """
    impl = JSON
    cache_ok = True

    def process_result_value(self, value, dialect):
        return _scope(value)


async def _scope_pair(s, p, old, uid, *, event=None):
    # The old side has already passed records.load. Restrict the candidate
    # before examining its seal, then require identical source domains.
    if old.kind == "observation":
        await current_sources(s, p, old.body["vector"])
    r, a = TallyRecord, TallyAction
    stmt = select(type_coerce(r.body, _SealedScope()), r.fingerprint, r.action_id, a.attempt,
                  r.expires_at, r.parents).join(a, a.id == r.action_id).where(
        r.id == uid, r.actor_id == old.actor_id, r.release_id == old.release_id,
        r.kind == old.kind, r.purpose == old.purpose, r.run_id.is_(None), r.expires_at > utcnow(),
        a.actor_id == r.actor_id, a.release_id == r.release_id, a.purpose == r.purpose, a.state == "committed")
    if event is not None:
        stmt = stmt.where(r.created_at > old.created_at, r.created_at <= event.created_at)
        # Most links have identical logic. Only inspect the sealed envelope
        # for integrity if the minimal projection can distinguish the trees.
        logic = await s.scalar(stmt.with_only_columns(r.body["request"]["logic"]))
        if logic == old.body["request"].get("logic"):
            return None
    result = (await s.execute(stmt)).one_or_none()
    _check(result)
    peer, fingerprint, action, attempt, expires, parents = result
    _check(peer.fingerprint == fingerprint and peer.header == (
        uid, old.release_id, old.kind, old.actor_id, old.purpose, action, attempt, expires.isoformat(), parents))
    original = _scope(old.body)
    _check(old.expires_at > utcnow() and original.fingerprint == old.fingerprint and original.shape == peer.shape)
    if old.kind == "observation":
        # Retention and commitment metadata only. Never select the facts.
        expected = {old.id: original.material_hash, uid: peer.material_hash}
        _check(all(expected.values()))
        materials = await s.execute(select(TallyMaterial.record_id, TallyMaterial.content_hash).where(
            TallyMaterial.record_id.in_(expected), TallyMaterial.expires_at > utcnow()))
        _check(dict(materials.all()) == expected)
    return original, peer


def _check_point(rel, obs, seal, query):
    # Compare the sealed binding and actual membership identity separately
    # with each side's question. A stale or partial seal is not a witness.
    domains = {k: v["domain"] for k, v in obs.body["vector"].items()}
    expected = digest([rel.row.id, obs.body["path"], member_scope(query, rel.d.program), domains])
    _check(seal.logic == query.logic and seal.point_proof == digest([scope(query), expected]))


async def disproved(s, p, graph, event, budget):
    """A historical notice is effective unless there is a positive proof of
    different logic on the same authorized, intact, directly comparable pair.
    """
    old = graph[event.subject_id]
    if event.kind != "corrected" or old.kind not in {"analysis", "observation"} or not old.body.get("scoped"):
        return False
    try:
        q = Request.model_validate(old.body["request"])
        if not q.filters:
            return False
        budget.spend(1)
        _check(event.actor_id == old.actor_id == actor_id(p) == next(iter(graph.values())).actor_id)
        await validate_actor(s, p)
        rel = await authorize(s, p, old.release_id, historical=True)
        _check(isinstance(rel.d, Scoped) and rel.row.fingerprint == old.body["manifest"])
        uid = event.details["replacement"]
        _check(isinstance(uid, str) and uid != old.id)
        pair = await _scope_pair(s, p, old, uid, event=event)
        if not pair:
            return False
        original, peer = pair
        ops = event.details["operations"]
        _check(isinstance(ops, list) and ops == sorted(set(ops)) and set(ops) <= original.claims
               and peer.endpoints.keys() == original.endpoints.keys())
        if ops:
            from ..tsm.capabilities import dependencies
            _check(any(set(ops) == {k for k in original.claims if op in dependencies(rel.d.model, k)}
                       for op in peer.claims.intersection(ops)))
        other = q.model_copy(update={"logic": peer.logic})
        if old.kind == "observation":
            _check_point(rel, old, original, q)
            _check_point(rel, old, peer, other)
        for side, key in original.endpoints.items():
            obs = graph[key]
            _check(obs.kind == "observation" and obs.actor_id == old.actor_id and obs.release_id == old.release_id)
            a, b = await _scope_pair(s, p, obs, peer.endpoints[side])
            _check_point(rel, obs, a, q)
            _check_point(rel, obs, b, other)
        return not await asyncio.to_thread(_same_truth, _query(rel.d, q), _query(rel.d, other), budget)
    except (Refusal, AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
        # Neither an integrity/authorization error nor an exhausted proof
        # budget is a counterexample. Leave the notice and conflict intact.
        return False
