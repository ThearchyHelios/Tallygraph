"""A revision describes the configured destination, not daily refresh state."""
from app.db.models import DataSource
from app.monitoring.source_identity import source_revision


def test_connection_identity_is_stable_for_health_and_catalog_refresh():
    source = DataSource(id="sample", name="primary", kind="postgres", host="private-host", username="private-user",
                        database="private-db", password="private-password", options={"schema": "private-schema"})
    first = source_revision(source)
    assert len(first) == 64 and "private" not in first
    source.last_check = {"ok": True}
    source.schema_cache = {"tables": ["t"]}
    source.options = {**source.options, "query_timeout_s": 10, "catalog_draft_guidance": "example"}
    assert source_revision(source) == first
    for attr, replacement in (("host", "changed-host"), ("database", "other-db"), ("username", "other-user"),
                              ("port", 5433), ("options", {"schema": "second-schema"}),
                              ("options", {"schema": "private-schema", "service_name": "another-service"})):
        old = getattr(source, attr)
        setattr(source, attr, replacement)
        assert source_revision(source) != first
        setattr(source, attr, old)


def test_upload_snapshot_refresh_does_not_reassign_connection():
    source = DataSource(id="uploaded", origin="upload", kind="sqlite", database="snapshot-a.db",
                        current_snapshot_id="a", readonly=True)
    first = source_revision(source)
    source.current_snapshot_id, source.database = "b", "snapshot-b.db"
    assert source_revision(source) == first
    source.origin = "manual"
    assert source_revision(source) != first
