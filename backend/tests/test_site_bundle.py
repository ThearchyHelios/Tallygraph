"""Exercise the same CLI as the recovery container, using disposable volumes."""
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tarfile

import pytest

from app.db import site_bundle as bundle


def _run(action, data, backup, *, ok=True):
    result = subprocess.run(
        [sys.executable, "-m", "app.db.site_bundle", action,
         "--data", str(data), "--backup", str(backup)],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == (0 if ok else 1), result.stdout + result.stderr
    assert result.stderr == ""
    assert json.loads(result.stdout) == ({"ok": True} if ok else {"ok": False, "stage": action})


@pytest.fixture
def volumes(tmp_path):
    source, backup, target = (tmp_path / name for name in ("old", "backup", "new"))
    for path in (source, backup, target):
        path.mkdir()
    (backup / "agentlab.dump").write_bytes(b"PGDMP\x01\x00fixture")
    (source / ".agentlab-data").write_text("AgentLab")
    (source / ".secret_key").write_bytes(b"fixture-private-key")
    (source / ".postgres").mkdir()
    (source / ".postgres/state").write_text("old deployment state")
    (source / "uploads").mkdir()
    (source / "uploads/销售.db").write_bytes(b"\x00\xff" * 600000)
    (source / "uploads/销售.db").chmod(0o444)
    (source / "workspace/empty").mkdir(parents=True)
    (source / "workspace/.postgres").write_bytes(b"nested user file")
    return source, backup, target


def test_stopped_volume_round_trip(volumes):
    source, backup, target = volumes
    _run("pack", source, backup)
    assert set(p.name for p in backup.iterdir()) == {"agentlab.dump", "data.tar", "manifest.json"}
    assert not stat.S_IMODE((backup / "data.tar").stat().st_mode) & 0o077
    _run("verify", source, backup)
    _run("unpack", target, backup)
    assert (target / "workspace/empty").is_dir()
    assert not (target / ".postgres").exists()
    for name in (".agentlab-data", ".secret_key", "uploads/销售.db", "workspace/.postgres"):
        assert (target / name).read_bytes() == (source / name).read_bytes()
    assert stat.S_IMODE((target / "uploads/销售.db").stat().st_mode) == 0o400
    assert stat.S_IMODE((target / ".secret_key").stat().st_mode) == 0o600
    if os.geteuid() == 0:
        for path in [target, *target.rglob("*")]:
            assert (path.stat().st_uid, path.stat().st_gid) == (10001, 10001)
    before = {file: file.read_bytes() for file in backup.iterdir()}
    _run("pack", source, backup, ok=False)
    assert all(path.read_bytes() == content for path, content in before.items())
    (target / ".secret_key").write_bytes(b"new deployment key")
    _run("unpack", target, backup, ok=False)
    assert (target / ".secret_key").read_bytes() == b"new deployment key"


def test_external_key_does_not_create_a_local_key(volumes):
    source, backup, target = volumes
    (source / ".secret_key").unlink()
    _run("pack", source, backup)
    _run("unpack", target, backup)
    assert (target / ".agentlab-data").is_file()
    assert not (target / ".secret_key").exists()


def test_target_populated_during_restore_is_preserved(volumes, monkeypatch):
    source, backup, target = volumes
    bundle.pack(source, backup)
    read_files = bundle._read_files

    def concurrent_change(*args):
        read_files(*args)
        if len(args) == 3:
            (target / ".secret_key").write_bytes(b"concurrent write")

    monkeypatch.setattr(bundle, "_read_files", concurrent_change)
    with pytest.raises(ValueError, match="target changed"):
        bundle.unpack(target, backup)
    assert list(target.iterdir()) == [target / ".secret_key"]
    assert (target / ".secret_key").read_bytes() == b"concurrent write"


@pytest.mark.parametrize("problem", ["marker", "link", "special", "dump", "existing_archive", "nested_backup"])
def test_pack_refuses_invalid_source_or_destination(volumes, problem):
    source, backup, _ = volumes
    if problem == "marker":
        (source / ".agentlab-data").unlink()
    elif problem == "link":
        (source / "private-name").symlink_to(backup)
    elif problem == "special":
        os.mkfifo(source / "pipe")
    elif problem == "dump":
        (backup / "agentlab.dump").write_bytes(b"wrong format")
    elif problem == "existing_archive":
        (backup / "data.tar").write_bytes(b"preserve me")
    else:
        backup = backup.rename(source / "backup")
    _run("pack", source, backup, ok=False)
    assert not (backup / "manifest.json").exists()
    if problem == "existing_archive":
        assert (backup / "data.tar").read_bytes() == b"preserve me"


@pytest.mark.parametrize("problem", ["dump", "archive", "manifest", "file_digest", "extra_record", "missing_record"])
def test_validation_precedes_any_writes(volumes, problem, monkeypatch):
    source, backup, target = volumes
    bundle.pack(source, backup)
    path = backup / "manifest.json"
    manifest = json.loads(path.read_bytes())
    if problem == "dump":
        (backup / "agentlab.dump").write_bytes(b"PGDMP\x01\x00changed")
    elif problem == "archive":
        with (backup / "data.tar").open("ab") as archive:
            archive.write(b"extra")
    elif problem == "manifest":
        path.write_bytes(b"private-corrupted-manifest")
    else:
        if problem == "file_digest":
            manifest["files"][-1]["sha256"] = "0" * 64
        elif problem == "extra_record":
            manifest["files"].append(manifest["files"][0])
        else:
            manifest["files"].pop()
        path.write_text(json.dumps(manifest))
    _run("verify", source, backup, ok=False)
    _run("unpack", target, backup, ok=False)
    assert not list(target.iterdir())
    monkeypatch.setattr(bundle.tempfile, "TemporaryDirectory", lambda **kw: pytest.fail("started extraction"))
    with pytest.raises(ValueError):
        bundle.unpack(target, backup)


@pytest.mark.parametrize("name,kind", [
    ("../escape", tarfile.REGTYPE), ("/absolute", tarfile.REGTYPE),
    (".postgres", tarfile.REGTYPE), ("hidden", tarfile.SYMTYPE),
    ("hardlink", tarfile.LNKTYPE), (".secret_key", tarfile.REGTYPE),
    ("orphan/data", tarfile.REGTYPE), ("pipe", tarfile.FIFOTYPE),
])
def test_unexpected_members_rejected_even_with_matching_checksums(volumes, name, kind):
    source, backup, target = volumes
    bundle.pack(source, backup)
    archive = backup / "data.tar"
    member = tarfile.TarInfo(name)
    member.type = kind
    member.mode = 0o600
    if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
        member.linkname = "../outside"
    with tarfile.open(archive, mode="a") as out:
        out.addfile(member, io.BytesIO())
    path = backup / "manifest.json"
    manifest = json.loads(path.read_bytes())
    manifest["files"].append({**bundle._metadata(member), "sha256": hashlib.sha256(b"").hexdigest()})
    manifest["data.tar"] = bundle._fingerprint(archive)
    path.write_text(json.dumps(manifest))
    _run("unpack", target, backup, ok=False)
    assert not list(target.iterdir())
    assert not (target.parent / "escape").exists()


@pytest.mark.parametrize("problem", ["missing", "changed", "added"])
def test_runtime_settings_are_bound_to_backup(volumes, problem):
    source, backup, target = volumes
    profile = backup / "runtime.json"
    if problem != "added":
        profile.write_bytes(b'{"auth":"local"}')
    _run("pack", source, backup)
    _run("verify", source, backup)
    if problem == "missing":
        profile.unlink()
    else:
        profile.write_bytes(b'{"auth":"off"}')
    _run("unpack", target, backup, ok=False)
    assert not list(target.iterdir())
