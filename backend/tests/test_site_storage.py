from pathlib import Path

import pytest

from app.db.site_storage import _stage


@pytest.fixture
def folders(tmp_path: Path):
    source, target, scratch = (tmp_path / n for n in ("old", "new", "tmp"))
    for folder in (source, target, scratch):
        folder.mkdir()
    (source / "uploads").mkdir()
    for name in ("agentlab.db", "checkpoints.db", "agentlab.db-wal", ".secret_key", "uploads/sales.db"):
        (source / name).write_text("fixture-" + name)
    return source, target, scratch


def test_only_application_files_are_staged_temporarily(folders):
    source, target, scratch = folders
    _stage(*folders, external_key=False)
    assert sorted(p.name for p in scratch.iterdir()) == ["agentlab.db", "agentlab.db-wal", "checkpoints.db"]
    for name in (".secret_key", "uploads/sales.db"):
        assert (target / name).read_bytes() == (source / name).read_bytes()
    assert not (target / "agentlab.db").exists()
    assert (source / "agentlab.db").read_text() == "fixture-agentlab.db"


def test_wrong_source_is_refused(folders):
    source, _, _ = folders
    (source / ".secret_key").rename(source / "other")
    with pytest.raises(ValueError, match="key"):
        _stage(*folders, external_key=False)
    (source / ".postgres").mkdir()
    with pytest.raises(ValueError, match="SQLite"):
        _stage(*folders, external_key=True)


def test_copier_does_not_follow_links(folders):
    source, _, _ = folders
    (source / "link").symlink_to(source / "agentlab.db")
    with pytest.raises(ValueError, match="link"):
        _stage(*folders, external_key=False)


def test_preserve_immutable_sources_and_timestamp(folders):
    source, target, scratch = folders
    original = source / "uploads/sales.db"
    original.chmod(0o444)
    (source / "agentlab.db").chmod(0o444)
    _stage(*folders, external_key=False)
    restored = target / "uploads/sales.db"
    assert restored.stat().st_mode & 0o777 == 0o400
    assert restored.stat().st_mtime_ns == original.stat().st_mtime_ns
    assert (scratch / "agentlab.db").stat().st_mode & 0o777 == 0o600


def test_empty_secret_cannot_be_migrated(folders):
    (folders[0] / ".secret_key").write_text("")
    with pytest.raises(ValueError, match="key"):
        _stage(*folders, external_key=False)
