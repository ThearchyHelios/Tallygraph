"""Claim identity and the append-only part of the study ledger.

Positions describe where an assertion has an effect. Its identity comes from
the assertions at that position, their scope, or the alternatives actually
compared. An unresolved question with no such binding remains independent.
"""
from __future__ import annotations

import re
from copy import deepcopy

from ..contracts import digest, require
from .learn_review import INPUTS, anchors, atom_key, conflict_pairs, differing, exclusive_groups, slot_match
from .learn_sources import CHOICE, Sources, prose, roles, root


KINDS = ("test", "input", "unit", "day", "key", "axis", "connective")


def overlaps(left, right):
    return left[0] < right[1] and right[0] < left[1]


def signature(n):
    return digest([n.slot, n.kind, n.op, n.value, sorted(n.alternatives), n.period, n.disjunct])


def statements(text, book):
    if not text:
        return []
    local = Sources({"materials": text, "tables": book.tables})
    return [n for n in anchors(local) if n.kind in KINDS and not n.background]


def question_terms(text, book):
    """An interrogative following a column is not an equality operator."""
    visible = prose(text)
    for n in statements(text, book):
        if n.kind == "test" and n.span and re.match(CHOICE, visible[n.span[0]+len(n.field):].lstrip(), re.I):
            continue
        yield n


def alternative_key(options, paths):
    """Ignore order for deduplication, retain it separately for ordinal replies."""
    if not options:
        return ""
    projection = sorted({digest({path: plan.get(path) for path in paths}) for plan in options})
    return digest([sorted(paths), projection]) if len(projection) > 1 else ""


def endpoint_axis(question, assertions=()):
    """Which dimension of a cited interval is being asked about, not its value."""
    directions = {"下": "lower", "上": "upper"}
    axes = {directions[x] for x in re.findall(r"([上下])(?:限|界|端点)", prose(question))}
    for need in assertions:
        if need.kind == "test" and need.op in ("gt", "ge", "lt", "le"):
            axes.add("lower" if need.op in ("gt", "ge") else "upper")
    return sorted(axes)


def endpoint_question(question, refs, book, axes):
    """Link rewordings to an actual endpoint and its source, not a shared column."""
    if len(axes) != 1 or not refs:
        return ""
    if not re.search(r"包含|包括|计入|纳入|排除|算|含|保留", question):
        return ""
    if axes[0] not in {x for p in refs for x in endpoint_axis(book.read(p))}:
        return ""
    # Preserve independently named literal values or periods in the question.
    literals = re.findall(r"[+-]?[0-9]+(?:\.[0-9]+)?|[A-Za-z_]\w*", question, re.ASCII)
    return digest([axes, sorted(map(list, refs)), sorted(set(literals) - set(book.columns))])


class Subjects:
    def __init__(self, book):
        self.book = book
        self.needs = [n for n in anchors(book) if not n.background]
        self.by_ref = {}
        for n in self.needs:
            self.by_ref.setdefault(tuple(n.cite(book)), []).append(n)
        self.groups = {}
        for _, options in exclusive_groups(self.needs):
            refs = [n.cite(book) for n in options]
            for n in options:
                self.groups[tuple(n.cite(book))] = (options[0].slot, refs)

    def at(self, reference):
        return self.by_ref.get(tuple(reference), ())

    def incidence(self, need, plans, paths):
        for path in paths:
            if not slot_match(path, need.slot):
                continue
            if need.kind == "test" and need.field and not need.alternatives:
                # Compare the simple assertion and each grounded pair of bounds.
                # A field facet contains the set of atoms, including common ones.
                own = source_keys(need)
                peers = {key for n in self.needs if n.kind == "test" and n.field == need.field
                         and slot_match(path, n.slot) and not n.alternatives for key in source_keys(n)}
                keys = {digest(sorted({x, y}))[:24] for x in own for y in peers}
            elif need.kind == "input":
                keys = {digest([need.op, need.value or None])[:24]}
            else:
                continue
            result = [v.get(path) in keys for v in plans]
            if any(result) and not all(result):
                return result
        return ()

    def choice_key(self, options, paths):
        # Factor out the predicates held constant across *all* alternatives.
        # Do this only when the source independently identifies each variant.
        if not options:
            return ""
        branches = [set() for _ in options]
        for n in self.needs:
            if n.choice:
                for group, included in zip(branches, self.incidence(n, options, paths)):
                    if included:
                        group.add(signature(n))
        alternatives = sorted({digest(sorted(g)) for g in branches})
        if all(branches) and len(alternatives) == len(options):
            return digest([paths, alternatives])
        return ""

    def dispute(self, slot, question, refs, paths, options, *, unusable=None):
        """Prove a bijection between a source conflict and the displayed effects.

        Unlike proposed alternatives, neither declaration is a choice. Derive
        the pair independently of registration order. Neither a shared quote
        nor an effect on the same field identifies the other side of a dispute.
        """
        if (len(options) != 2 or paths != [slot] or differing(options) != paths
                or not question or root(slot) not in INPUTS or "." not in slot
                or set(self.book.fields(question)) - {slot.partition(".")[2]}
                or set(roles(question)).intersection(INPUTS) - {root(slot)}):
            return
        # A withdrawn answer can repeat one of the two old operands verbatim.
        # It is not another declaration or a second possible source pair.
        needs = [n for n in self.needs if n.slot == slot and n.kind == "test"
                 and not (unusable and unusable(n.cite(self.book)))]
        pairs = list(conflict_pairs(needs))
        if not pairs:
            return
        cited = [n for n in question_terms(question, self.book) if n.kind == "test"]
        candidates = []
        for first, second in pairs:
            pair = [n.cite(self.book) for n in (first, second)]
            if first.period != second.period or any(
                    not slot_match(n.slot, slot) or n.alternatives
                    or not source_keys(n).intersection(source_keys(first) | source_keys(second)) for n in cited):
                continue
            if refs and (
                    not all(any(overlaps(p, r) for r in refs) for p in pair)
                    or not all(any(overlaps(p, r) for p in pair) for r in refs)):
                continue
            matches = []
            for n in (first, second):
                keys = {digest([k])[:24] for k in source_keys(n)}
                matches.append([i for i, plan in enumerate(options) if plan.get(slot) in keys])
            if matches not in ([[0], [1]], [[1], [0]]):
                continue
            ordered = [first, second] if matches[0] == [0] else [second, first]
            candidates.append(dict(pair=pair, claims=[signature(n) for n in ordered],
                                   order=[digest(v) for v in options]))
        if len(candidates) == 1:
            return candidates[0]

    def source(self, slot, pointer):
        """Collapse parser companions (ratio, unclear) of one source assertion."""
        if linked := self.groups.get(tuple(pointer)):
            return linked
        tests = {n.slot for n in self.at(pointer) if n.kind == "test" and n.choice
                 and (slot == "goal" or slot_match(n.slot, slot))}
        return (next(iter(tests)) if len(tests) == 1 else slot), [pointer]

    def focus(self, slot, question, paths):
        """A shared draft is not a joint decision. Keep explicit alternatives together."""
        if len(paths) < 2:
            return paths
        fields = self.book.fields(question)
        roles_asked = set(INPUTS).intersection(roles(question))
        for _, refs in self.groups.values():
            group = {n.slot for p in refs for n in self.at(p) if n.kind == "test"}
            if slot in group and group <= set(paths) and all(p.partition(".")[2] in fields for p in group):
                return sorted(group)
        specific = [p for p in paths if (not fields or p.partition(".")[2] in fields)
                    and (not roles_asked or root(p) in roles_asked)]
        if len(specific) == 1:
            return specific
        return [slot] if slot in paths else []

    def describe(self, slot, question, refs, paths, options):
        asked = [n for n in question_terms(question, self.book)
                 if any(slot_match(n.slot, p) for p in paths or (slot,))]
        claims = sorted({signature(n) for n in asked})
        axes = endpoint_axis(question, asked)
        if not refs and not claims and not options and len(axes) == 1:
            # A rephrasing may omit the quote and the plans. Reconnect only
            # to a complete inclusive/exclusive pair at one source occurrence.
            wanted = {"ge", "gt"} if axes[0] == "lower" else {"le", "lt"}
            pairs = {}
            for n in self.needs:
                if n.kind == "test" and n.choice and n.slot == slot and n.op in wanted:
                    key = tuple(n.cite(self.book)), n.value, n.period
                    pairs.setdefault(key, set()).add(n.op)
            eligible = [(p, v) for (p, v, _), ops in pairs.items() if ops == wanted]
            if len(eligible) == 1:
                pointer, bound = eligible[0]
                numbers = set(re.findall(r"(?<![a-zA-Z0-9_])[+-]?\d+(?:\.\d+)?", question))
                if numbers <= {bound}:
                    refs = [list(pointer)]
        cited = [n for n in self.needs if n.kind in KINDS and n.choice
                 and any(overlaps(n.cite(self.book), r) for r in refs)]
        if not refs and claims:
            cited = [n for n in self.needs if n.choice and signature(n) in claims]
            refs = [n.cite(self.book) for n in cited]
        terms = sorted({signature(n) for n in cited if slot_match(n.slot, slot)})
        alternatives = {(n.slot, n.kind, n.value, n.period) for n in cited if slot_match(n.slot, slot)}
        return {"assertions": claims, "premises": terms, "offer": alternative_key(options, paths),
                "axes": axes, "endpoint": endpoint_question(question, refs, self.book, axes),
                "boundary": len(terms) >= 2 and len(alternatives) == 1,
                "choice_key": self.choice_key(options, paths),
                "periods": sorted({n.period for n in [*asked, *cited] if n.period})}, refs


def same_subject(row, slot, kind, question, subject, refs, paths):
    """Require an affirmative link. A path match can only reject a link."""
    if kind != row["kind"] and "unknown" not in (kind, row["kind"]):
        return False
    old = row.get("subject", {})
    shared = any(overlaps(r, p) for r in row["refs"] for p in refs)
    if old.get("axes") and subject.get("axes") and old["axes"] != subject["axes"]:
        return False
    if old.get("periods") and subject["periods"] and old["periods"] != subject["periods"]:
        return False
    if old.get("offer") and subject["offer"]:
        # A projection can recur at distinct source obligations. An omitted
        # citation can still be resolved by the offer, a disjoint one cannot.
        if row["refs"] and refs and not shared:
            return False
        return old["offer"] == subject["offer"] or bool(
            old.get("choice_key") and old["choice_key"] == subject["choice_key"])
    if not slot_match(slot, row["slot"]) and not (
            shared and "goal" in (slot, row["slot"]) or slot in row["paths"]):
        return False
    if paths and row["paths"] and set(paths) != set(row["paths"]):
        return False
    left, right = old.get("assertions"), subject["assertions"]
    if left and right:
        return left == right and (shared or not refs or not row["refs"])
    if shared:
        premises = old.get("premises") or subject["premises"]
        if premises and (left or right) and not set(left or right).intersection(premises):
            return False
        # A common quotation alone cannot identify two substantive questions.
        return (not question or not row["question"] or question == row["question"]
                or bool(old.get("endpoint") and old["endpoint"] == subject.get("endpoint"))
                or bool(premises and (left or right)) or row.get("needs_policy", False)
                or old.get("boundary") and subject["boundary"] and premises == subject["premises"])
    if question and question in (row["question"], *row.get("aliases", ())) and not (refs and row["refs"]):
        return True
    if not question and not refs and not row["question"] and not row["refs"]:
        return bool(subject["offer"] and subject["offer"] == old.get("offer"))
    return False


def distinguishable(plans, paths):
    return bool(paths and all(path in differing(plans) for path in paths) and alternative_key(plans, paths))


def append_event(ledger, kind, value, *, dependencies=()):
    events = ledger.setdefault("events", [])
    event = dict(kind=kind, revision=ledger["revision"], source=ledger["source"],
                 scope=ledger["scope"], previous=events[-1]["id"] if events else None,
                 dependencies=list(dependencies), value=deepcopy(value))
    event["id"] = digest(event)
    events.append(event)
    return event


def replay(ledger):
    """Validate history, then derive mutable views from immutable transitions."""
    current = {key: {} for key in ("issues", "answers", "excluded")}
    previous = None
    require(not ledger.get("events") or "head" in ledger, "knowledge_history", "学习记录缺少事件版本。")
    bindings = {}
    for event in ledger.get("events", []):
        key = event["kind"]
        require(event["previous"] == previous and event["scope"] == ledger["scope"]
                and event["id"] == digest({k: v for k, v in event.items() if k != "id"}),
                "knowledge_history", "学习事件或引用顺序不一致，请恢复原任务。")
        previous = event["id"]
        if key == "bindings":
            for uid in event["value"]["removed"]:
                bindings.pop(uid, None)
            bindings.update({b["id"]: b for b in event["value"]["added"]})
        if key == "restricted":
            ledger["restricted"] = deepcopy(event["value"])
        if key in current:
            record = event["value"]
            index = record["revision"] if key == "answers" else record["id"]
            current[key][index] = record
    if "head" in ledger:
        require(ledger["head"] == previous, "knowledge_history", "学习事件缺失，请恢复原任务。")
        ledger["bindings"] = deepcopy(bindings)
        for key, records in current.items():
            ledger[key] = deepcopy(list(records.values()))
    return current


def publish(ledger, before):
    """Only accepted work is published. Intermediate model attempts are disposable."""
    for key in ("answers", "issues", "excluded"):
        for index, row in enumerate(ledger[key]):
            if key == "excluded":
                row.setdefault("id", digest([row["revision"], index, row["effect"], row["ref"]]))
            uid = row["revision"] if key == "answers" else row["id"]
            if before[key].get(uid) != row:
                links = [row[k] for k in ("interview", "display", "issue_id", "answer", "withdraws", "replaces",
                                          "confirms", "concern") if row.get(k)]
                for part in row.get("parts", ()):
                    for link in (part["interview"], part["issue_id"]):
                        if link not in links:
                            links.append(link)
                append_event(ledger, key, row, dependencies=links)
    ledger["head"] = ledger["events"][-1]["id"] if ledger.get("events") else None


def source_keys(need):
    values = [need.value]
    if need.value.isascii() and need.value.isdigit() and len(need.value) <= 16:
        values.append(int(need.value))
    return {atom_key(dict(field=need.field, op=need.op, values=[v] if need.value else [])) for v in values}
