"""Pair a stopped AgentLab file volume with its custom-format PostgreSQL dump.

This CLI runs without importing settings, even when /data is read-only. The
manifest detects accidental changes or mixing two backups. It is not a signature.
Only restore from a trusted backup directory.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import stat
import tarfile
import tempfile
from typing import BinaryIO

APP_UID = 10001
DATA = Path("/data")
BACKUP = Path("/backup")
MARKER = ".agentlab-data"
DUMP = "agentlab.dump"
ARCHIVE = "data.tar"
MANIFEST = "manifest.json"
PROFILE = "runtime.json"


def _regular(path: Path) -> None:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("expected a regular file")


def _new(path: Path) -> BinaryIO:
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")


def _fingerprint(path: Path) -> dict:
    _regular(path)
    with path.open("rb") as source:
        if path.name == DUMP:
            if source.read(5) != b"PGDMP" or path.stat().st_size <= 5:
                raise ValueError("expected pg_dump -Fc")
            source.seek(0)
        return {"size": path.stat().st_size, "sha256": hashlib.file_digest(source, "sha256").hexdigest()}


def _relative(name: str) -> Path:
    path = PurePosixPath(name)
    if (not path.parts or path.is_absolute() or path.parts[0] == ".postgres"
            or ".." in path.parts or path.as_posix() != name
            or "\\" in name or PureWindowsPath(name).drive):
        raise ValueError("invalid file path")
    return Path(path)


def _metadata(member: tarfile.TarInfo) -> dict:
    return {"path": member.name, "directory": member.isdir(), "size": member.size,
            "mode": member.mode, "mtime": member.mtime}


def _add_tree(archive: tarfile.TarFile, root: Path, folder: Path, files: list) -> None:
    for path in sorted(folder.iterdir()):
        if folder == root and path.name == ".postgres":
            continue
        name = path.relative_to(root).as_posix()
        _relative(name)
        info = path.lstat()
        member = tarfile.TarInfo(name)
        member.mtime = int(info.st_mtime)
        if stat.S_ISDIR(info.st_mode):
            member.type = tarfile.DIRTYPE
            member.mode = 0o700
            archive.addfile(member)
            files.append(_metadata(member))
            _add_tree(archive, root, path, files)
        elif stat.S_ISREG(info.st_mode):
            member.mode = 0o400 | (info.st_mode & 0o300)
            member.size = info.st_size
            with path.open("rb") as source:
                digest = hashlib.file_digest(source, "sha256").hexdigest()
                source.seek(0)
                archive.addfile(member, source)
            files.append({**_metadata(member), "sha256": digest})
        else:
            raise ValueError("links and special files are not supported")


def pack(data: Path, backup: Path) -> None:
    _regular(data / MARKER)
    if os.path.lexists(backup / MANIFEST):
        raise FileExistsError("backup already exists")
    manifest = {"version": 1, DUMP: _fingerprint(backup / DUMP), "files": []}
    if os.path.lexists(backup / PROFILE):
        manifest[PROFILE] = _fingerprint(backup / PROFILE)
    with _new(backup / ARCHIVE) as stream, tarfile.open(fileobj=stream, mode="w") as archive:
        _add_tree(archive, data, data, manifest["files"])
    manifest[ARCHIVE] = _fingerprint(backup / ARCHIVE)
    # Publish the manifest last. Never overwrite an earlier or interrupted backup.
    with _new(backup / MANIFEST) as output:
        output.write(json.dumps(manifest, separators=(",", ":")).encode("utf-8"))


def _owner(path: Path, mode: int) -> None:
    if os.geteuid() == 0:
        os.chown(path, APP_UID, APP_UID)
    path.chmod(mode)


def _read_files(backup: Path, files: list, target: Path | None = None) -> None:
    seen = set()
    directories = {Path("."): None}
    with tarfile.open(backup / ARCHIVE, mode="r:") as archive:
        for member, expected in zip(archive, files, strict=True):
            path = _relative(member.name)
            if path in seen or path.parent not in directories or member.size < 0:
                raise ValueError("duplicate path or missing parent")
            seen.add(path)
            record = _metadata(member)
            if member.isdir() and member.size == 0 and member.mode == 0o700:
                directories[path] = member.mtime
                if target:
                    (target / path).mkdir(mode=0o700)
            elif (member.type == tarfile.REGTYPE and member.sparse is None
                  and member.mode in (0o400, 0o500, 0o600, 0o700)):
                with archive.extractfile(member) as source:
                    if target:
                        digest = hashlib.sha256()
                        with _new(target / path) as out:
                            while chunk := source.read(1024 * 1024):
                                digest.update(chunk)
                                out.write(chunk)
                        _owner(target / path, member.mode)
                        os.utime(target / path, (member.mtime, member.mtime))
                    else:
                        digest = hashlib.file_digest(source, "sha256")
                record["sha256"] = digest.hexdigest()
            else:
                raise ValueError("invalid archive member")
            if record != expected:
                raise ValueError("manifest mismatch")
    if Path(MARKER) not in seen or Path(MARKER) in directories:
        raise ValueError("missing data marker")
    if target:
        for path, mtime in reversed(directories.items()):
            if mtime is not None:
                _owner(target / path, 0o700)
                os.utime(target / path, (mtime, mtime))


def verify(backup: Path) -> list:
    _regular(backup / MANIFEST)
    manifest = json.loads((backup / MANIFEST).read_bytes())
    fields = {"version", DUMP, ARCHIVE, "files"}
    if os.path.lexists(backup / PROFILE):
        fields.add(PROFILE)
        if manifest.get(PROFILE) != _fingerprint(backup / PROFILE):
            raise ValueError("deployment settings do not match this backup")
    if (set(manifest) != fields or manifest["version"] != 1
            or not isinstance(manifest["files"], list)
            or manifest[DUMP] != _fingerprint(backup / DUMP)
            or manifest[ARCHIVE] != _fingerprint(backup / ARCHIVE)):
        raise ValueError("invalid backup")
    _read_files(backup, manifest["files"])
    return manifest["files"]


def unpack(data: Path, backup: Path) -> None:
    if any(data.iterdir()):
        raise ValueError("expected an empty volume")
    files = verify(backup)
    # Recheck as we copy into private staging. Publish the marker last so an
    # interruption cannot leave an apparently restored installation.
    with tempfile.TemporaryDirectory(dir=data) as staging:
        root = Path(staging)
        _read_files(backup, files, root)
        if any(path.name != root.name for path in data.iterdir()):
            raise ValueError("target changed during restore")
        for item in sorted(root.iterdir()):
            if item.name != MARKER:
                item.rename(data / item.name)
        _owner(data, 0o700)
        (root / MARKER).rename(data / MARKER)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("pack", "verify", "unpack"))
    parser.add_argument("--data", type=Path, default=DATA)
    parser.add_argument("--backup", type=Path, default=BACKUP)
    args = parser.parse_args()
    data, backup = args.data, args.backup
    try:
        if backup.is_symlink() or not backup.is_dir() or (backup == BACKUP and not backup.is_mount()):
            raise ValueError("expected a backup volume")
        if args.action == "verify":
            verify(backup)
        else:
            if data.is_symlink() or not data.is_dir() or (data == DATA and not data.is_mount()):
                raise ValueError("expected an application volume")
            if data.resolve().is_relative_to(backup.resolve()) or backup.resolve().is_relative_to(data.resolve()):
                raise ValueError("overlapping volumes")
            if args.action == "pack":
                if data == DATA and not os.statvfs(data).f_flag & os.ST_RDONLY:
                    raise ValueError("expected a read-only application volume")
                pack(data, backup)
            else:
                unpack(data, backup)
    except Exception:
        # Do not expose filenames, metadata, or other installation details.
        print(json.dumps({"ok": False, "stage": args.action}, separators=(",", ":")))
        raise SystemExit(1) from None
    print('{"ok":true}')


if __name__ == "__main__":
    main()
