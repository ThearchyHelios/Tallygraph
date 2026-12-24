"""Stable identities for a metric definition, its dependencies and its authorized connection."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.core.artifact_store import canonical_json, content_hash
from app.data.engine import _NON_DRIVER_OPTIONS
from app.data.semantic_metrics import confirmed_metric_links
from app.db.models_metrics import SemanticMetric


def fingerprint(value: Any) -> str:
    return content_hash(canonical_json(value))


def source_revision(source) -> str:
    """Pin the authorized destination without persisting a URL, password or driver options.

    Uploads switch immutable data snapshots as part of normal delivery. Their display
    path is not a user-selectable connection. Row and column guards are checked for
    each principal separately.
    """
    origin = source.origin or "manual"
    destination = {
        key: value for key, value in (source.options or {}).items()
        if key not in _NON_DRIVER_OPTIONS or key in {"schema", "schemas", "parquet_table", "api_sync"}
    }
    return fingerprint([
        "monitoring.connection.v1", source.id, origin, source.kind, source.readonly,
        source.host, source.port, source.username,
        None if origin == "upload" else source.database, destination,
    ])


@dataclass(frozen=True)
class MetricDefinitionSnapshot:
    """Frozen version & dependency fingerprint of a SemanticMetric at check time."""

    metric_id: str
    metric_key: str
    metric_name: str
    metric_version: int
    calc_mode: str
    source_id: str
    table_name: str
    unit: str
    default_time_grain: str
    date_column: str
    timezone: str
    definition_hash: str
    dependency_hash: str
    captured_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric_id": self.metric_id,
            "metric_key": self.metric_key,
            "metric_name": self.metric_name,
            "metric_version": self.metric_version,
            "calc_mode": self.calc_mode,
            "source_id": self.source_id,
            "table_name": self.table_name,
            "unit": self.unit,
            "default_time_grain": self.default_time_grain,
            "date_column": self.date_column,
            "timezone": self.timezone,
            "definition_hash": self.definition_hash,
            "dependency_hash": self.dependency_hash,
            "captured_at": self.captured_at,
        }


def snapshot_metric_definition(
    metric: SemanticMetric | Mapping[str, Any],
    *,
    dependency_metrics: Sequence[SemanticMetric | Mapping[str, Any]] = (),
    entities: Sequence[Any] = (),
    timezone_name: str = "Asia/Shanghai",
) -> MetricDefinitionSnapshot:
    """Compute a deterministic SHA-256 fingerprint of a SemanticMetric and its confirmed dependencies."""

    def _get(obj: Any, attr: str, default: Any = "") -> Any:
        if isinstance(obj, Mapping):
            return obj.get(attr, default)
        return getattr(obj, attr, default)

    dims_raw = _get(metric, "dimensions", []) or []
    norm_dims = sorted(
        [
            {
                "key": str(d.get("key") or "").strip(),
                "column": str(d.get("column") or "").strip(),
                "entity_key": str(d.get("entity_key") or "").strip(),
            }
            for d in dims_raw
            if isinstance(d, Mapping)
        ],
        key=lambda x: x["key"],
    )
    confirmed_links = (
        confirmed_metric_links(metric)
        if not isinstance(metric, Mapping)
        else [
            dict(lk)
            for lk in (_get(metric, "links", []) or [])
            if isinstance(lk, Mapping) and str(lk.get("status") or "confirmed") == "confirmed"
        ]
    )
    norm_links = sorted(
        [
            {
                "kind": str(lk.get("kind") or ""),
                "target_metric_key": str(lk.get("target_metric_key") or ""),
                "role": str(lk.get("role") or ""),
                "entity_key": str(lk.get("entity_key") or ""),
                "status": str(lk.get("status") or "confirmed"),
            }
            for lk in confirmed_links
        ],
        key=lambda x: (x["kind"], x["target_metric_key"], x["role"]),
    )

    def_payload = {
        "key": str(_get(metric, "key", "")),
        "version": int(_get(metric, "version", 1) or 1),
        "calc_mode": str(_get(metric, "calc_mode", "expression") or "expression"),
        "source_id": str(_get(metric, "source_id", "")),
        "table_name": str(_get(metric, "table_name", "")),
        "sql_expression": str(_get(metric, "sql_expression", "") or "").strip(),
        "sql_template": str(_get(metric, "sql_template", "") or "").strip(),
        "date_column": str(_get(metric, "date_column", "") or "").strip(),
        "filter_sql": str(_get(metric, "filter_sql", "") or "").strip(),
        "unit": str(_get(metric, "unit", "") or "").strip(),
        "default_time_grain": str(_get(metric, "default_time_grain", "day") or "day").strip(),
        "dimensions": norm_dims,
        "timezone": timezone_name,
    }

    dep_metrics_payload = sorted(
        [
            {
                "key": str(_get(dm, "key", "")),
                "version": int(_get(dm, "version", 1) or 1),
                "source_id": str(_get(dm, "source_id", "")),
                "sql_expression": str(_get(dm, "sql_expression", "") or "").strip(),
                "sql_template": str(_get(dm, "sql_template", "") or "").strip(),
            }
            for dm in dependency_metrics
        ],
        key=lambda x: x["key"],
    )
    referenced_ekeys = {d["entity_key"] for d in norm_dims if d["entity_key"]}
    dep_entities_payload = sorted(
        [
            {
                "key": str(_get(ent, "key", "")),
                "relations": [
                    r
                    for r in (_get(ent, "relations", []) or [])
                    if isinstance(r, Mapping) and str(r.get("status") or "confirmed") == "confirmed"
                ],
                "event_bindings": [
                    eb
                    for eb in (_get(ent, "event_bindings", []) or [])
                    if isinstance(eb, Mapping) and str(eb.get("status") or "confirmed") == "confirmed"
                ],
            }
            for ent in entities
            if not referenced_ekeys or str(_get(ent, "key", "")) in referenced_ekeys
        ],
        key=lambda x: x["key"],
    )
    dep_payload = {
        "confirmed_links": norm_links,
        "dependency_metrics": dep_metrics_payload,
        "entities": dep_entities_payload,
    }

    return MetricDefinitionSnapshot(
        metric_id=str(_get(metric, "id", "")),
        metric_key=def_payload["key"],
        metric_name=str(_get(metric, "name", "") or def_payload["key"]),
        metric_version=def_payload["version"],
        calc_mode=def_payload["calc_mode"],
        source_id=def_payload["source_id"],
        table_name=def_payload["table_name"],
        unit=def_payload["unit"],
        default_time_grain=def_payload["default_time_grain"],
        date_column=def_payload["date_column"],
        timezone=timezone_name,
        definition_hash=fingerprint(def_payload),
        dependency_hash=fingerprint(dep_payload),
        captured_at=datetime.now(timezone.utc).isoformat(),
    )
