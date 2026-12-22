"""Stable monitoring connection identity, separate from data freshness and catalog metadata."""
from __future__ import annotations

from app.data.engine import _NON_DRIVER_OPTIONS
from app.monitoring.quality import _canonical_sha256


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
    return _canonical_sha256([
        "monitoring.connection.v1", source.id, origin, source.kind, source.readonly,
        source.host, source.port, source.username,
        None if origin == "upload" else source.database, destination,
    ])
