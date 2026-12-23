"""Initialize fresh Linux volumes for the Windows Docker deployment.

The source container is stopped and its /data is mounted read-only. No runtime
configuration, database credentials or application files pass through Windows.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile

from app import ops

APP_UID = 10001
DB_FILES = {base + suffix for base in ("agentlab.db", "checkpoints.db")
            for suffix in ("", "-wal", "-shm", "-journal")}


def _empty(path: Path) -> None:
    if not path.is_mount() or any(path.iterdir()):
        raise ValueError("expected empty volume")


def _as_app(*paths: Path) -> None:
    for path in paths:
        os.chown(path, APP_UID, APP_UID)
    os.setgroups([])
    os.setgid(APP_UID)
    os.setuid(APP_UID)
    # asyncpg and libpq resolve client certificate paths relative to HOME.
    os.environ["HOME"] = "/home/agentlab"


def _validate(source: Path, *, external_key: bool) -> None:
    db = source / "agentlab.db"
    if not db.is_file() or db.is_symlink() or not db.stat().st_size or os.path.lexists(source / ".postgres"):
        raise ValueError("source is not a plain SQLite installation")
    key = source / ".secret_key"
    if not external_key and (key.is_symlink() or not key.is_file() or not key.read_bytes().strip()):
        raise ValueError("missing source key")


def _stage(source: Path, target: Path, databases: Path, *, external_key: bool) -> None:
    _validate(source, external_key=external_key)
    # Copy the entire deployment, including attachments and uploaded databases.
    # Keep only the two application databases in disposable scratch space.
    for folder, dirs, files in os.walk(source, onerror=_raise):
        root = Path(folder)
        for name in dirs + files:
            item = root / name
            info = item.lstat()
            mode = info.st_mode
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                raise ValueError("unsupported link or special file")
            rel = item.relative_to(source)
            transient = rel.as_posix() in DB_FILES
            dest = (databases if transient else target) / rel
            if stat.S_ISDIR(mode):
                dest.mkdir(mode=0o700)
            else:
                digest = hashlib.sha256()
                with item.open("rb") as src, dest.open("xb") as out:
                    while chunk := src.read(1024 * 1024):
                        out.write(chunk)
                        digest.update(chunk)
                with dest.open("rb") as saved:
                    if digest.digest() != hashlib.file_digest(saved, "sha256").digest():
                        raise ValueError("copy mismatch")
                if item.stat().st_mtime_ns != info.st_mtime_ns or dest.stat().st_size != info.st_size:
                    raise ValueError("source changed during copy")
                dest.chmod(0o600 if transient else 0o400 | (mode & 0o300))
                os.utime(dest, ns=(info.st_atime_ns, info.st_mtime_ns))
            if os.geteuid() == 0:
                os.chown(dest, APP_UID, APP_UID)


def _raise(error: OSError) -> None:
    raise error


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("credentials", "install", "preflight", "migrate"))
    parser.add_argument("--host", required=True)
    args = parser.parse_args()
    if args.action == "credentials":
        auth = Path("/run/agentlab-db")
        _empty(auth)
        _as_app(auth)
        ops.postgres_secrets(auth, folder=".postgres", host=args.host, port=5432,
                             database="agentlab", user="agentlab")
        return
    target = Path("/target")
    if args.action in ("preflight", "migrate"):
        source = Path("/data")
        if not source.is_mount() or not os.statvfs(source).f_flag & os.ST_RDONLY:
            raise ValueError("source volume must be read-only")
        if args.action == "preflight":
            _validate(source, external_key=bool(os.getenv("AGENTLAB_SECRET_KEY")))
            return
    _empty(target)
    if args.action == "install":
        _as_app(target)
        return
    with tempfile.TemporaryDirectory() as folder:
        scratch = Path(folder)
        _stage(source, target, scratch, external_key=bool(os.getenv("AGENTLAB_SECRET_KEY")))
        _as_app(target, scratch)
        # Import only the stopped copy. --assume-stopped is never applied to
        # the original volume. The CLI checks both stores before reporting success.
        env = {**os.environ, "AGENTLAB_DATA_DIR": str(target), "AGENTLAB_DISABLE_DOTENV": "1"}
        run = subprocess.run(
            [sys.executable, "-m", "app.db", "copy-to-postgres", str(scratch),
             "--assume-stopped", "--strict", "--json"], env=env, stdout=subprocess.PIPE,
        )
        result = json.loads(run.stdout)
        print(json.dumps(result), flush=True)
        if run.returncode or not result["ok"] or not result["strict"] or result["dry_run"]:
            raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError) as exc:
        # Do not print paths or row values from an installation.
        print(f"Storage preparation failed ({type(exc).__name__}). Check the source volume, key, space and permissions.",
              file=sys.stderr)
        raise SystemExit(1)
