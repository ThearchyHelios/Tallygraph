"""Check object mentions against just the dimensions of the selected metric."""
from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata

from app.data.entities import confirmed_bindings
from app.data.names import name_key
from app.semantics.metric_access import _normalize, _occurrences


@dataclass(frozen=True)
class Match:
    start: int
    end: int
    key: str
    value: str
    identity: str


@dataclass(frozen=True)
class Ambiguity:
    term: str
    options: tuple[str, ...]


def label(dim) -> str:
    from app.ledger.business_definition import safe_text

    return safe_text(dim.get("label"), raw=dim.get("column", ""))


def spoken_labels(dims):
    # Keep full names if two different dimensions would have the same short name.
    full = {d["key"]: label(d) for d in dims}
    short = {key: re.sub(r"(?<=.)(?:编号|编码|代码|名称)$", "", name) for key, name in full.items()}
    return {key: name if list(short.values()).count(name) == 1 else full[key] for key, name in short.items()}


def _entities(metric, dim, entities, source):
    for entity in entities:
        if dim.get("entity_key") and dim["entity_key"] != entity.key:
            continue
        bindings = confirmed_bindings(entity, source_id=metric.source_id, table_name=metric.table_name,
                                      source_name=source.name)
        if any(name_key(b.get("column_name", "")) == name_key(dim["column"].split(".")[-1]) for b in bindings):
            yield entity


def _members(entity, source):
    for member in entity.members or []:
        terms = [member.get("label"), member.get("value"), *(member.get("aliases") or ())]
        terms.extend(code for owner, code in (member.get("source_codes") or {}).items()
                     if _normalize(owner) == _normalize(source.name))
        for term in terms:
            if term:
                yield str(term), str(member["value"])


def mentions_member(phrase, metric, entities, source):
    text = _normalize(phrase)
    return any(_normalize(term) in text
               for dim in metric.dimensions or [] if not dim.get("contribution_only")
               for entity in _entities(metric, dim, entities, source)
               for term, _ in _members(entity, source) if _normalize(term))


# A code is an equality operand, never a range, arithmetic expression or a list.
_CODE = re.compile(r"(?<![a-z0-9_])(?:[a-z]+[-_]?)?\d+[a-z0-9]*(?![a-z0-9_])")


def _candidates(question, text, metric, dims, entities, source, proposed, labels):
    original = unicodedata.normalize("NFKC", question)
    for dim in dims:
        key = dim["key"]
        linked = list(_entities(metric, dim, entities, source))
        if len(linked) > 1 or (not linked and dim.get("entity_key")):
            continue
        if linked and linked[0].members:
            for term, identity in _members(linked[0], source):
                for hit in _occurrences(text, term):
                    yield Match(*hit.span(), key, hit[0], identity)
            continue

        # With an open code domain, the metric's own declared dimension accepts
        # the literal in the question. Preserve leading zeroes and letter case.
        for hit in _CODE.finditer(text):
            values = {m[0] for m in re.finditer(
                r"(?<![a-z0-9_])" + re.escape(hit[0]) + r"(?![a-z0-9_])", original, re.I | re.ASCII)}
            if len(values) == 1:
                value = values.pop()
                yield Match(*hit.span(), key, value, value)
        # The assistant may also identify a literal name on an open dimension.
        # Require the original value and an explicit label together in the question.
        if proposed and (value := proposed.get(key)) and labels[key] and not _CODE.search(_normalize(value)):
            for hit in _occurrences(text, value):
                if _qualified(text, hit.start(), hit.end(), _normalize(labels[key])):
                    yield Match(*hit.span(), key, value, value)


def _qualified(text, start, end, term):
    return bool(term and (text[:start].rstrip().endswith(term) or text[end:].lstrip().startswith(term)))


def resolve(question, text, metric, dims, entities, source, proposed=None):
    """Return exact operands and *all* unaccounted text for the final scope check."""
    labels = spoken_labels(dims)
    full = {d["key"]: label(d) for d in dims}
    spans = {}
    for match in _candidates(question, text, metric, dims, entities, source, proposed, labels):
        spans.setdefault((match.start, match.end), set()).add(match)

    selected = {}
    consumed = []
    for i, j in sorted(spans, key=lambda span: (span[0], -span[1])):
        if consumed and i < consumed[-1][1]:
            if j <= consumed[-1][1]:
                continue
            return {}, text, None
        matches = spans[i, j]
        explicit = {m for m in matches if any(_qualified(text, i, j, _normalize(word))
                                             for word in (full[m.key], labels[m.key]))}
        matches = explicit or matches
        if len(matches) != 1:
            options = tuple(dict.fromkeys(v for k, v in labels.items() if v and any(m.key == k for m in matches)))
            return {}, text, Ambiguity(text[i:j], options) if 1 < len(options) <= 8 else None
        m = matches.pop()
        if m.key in selected and selected[m.key] != m.value:
            return {}, text, None
        selected[m.key] = m.value
        consumed.append((i, j))

    for i, j in reversed(consumed):
        text = text[:i] + " " + text[j:]
    for key in selected:
        for term in (full[key], labels[key]):
            if term:
                text = text.replace(_normalize(term), " ")
    return selected, text, None


def display_names(scope):
    return list(filter_names(scope).values())


def filter_names(scope):
    """Use the business label and the original operand, never a translated code or a column."""
    names = {}
    for key, term in (scope.get("metric_filters") or {}).items():
        kind = (scope.get("metric_filter_labels") or {}).get(key, "")
        qualified = f"{kind} {term}" if kind and kind not in term else term
        if key in scope.get("metric_exclusions", ()):
            qualified = "排除" + qualified
        names[key] = re.sub(r"[^\w ·（）()-]", "", qualified)
    return names
