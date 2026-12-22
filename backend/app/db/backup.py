"""Consistent SQLite Online Backup & Verified Isolated Restore Utilities (`backup.py`).

Uses SQLite's online backup API (`src_conn.backup(dst_conn)`) to capture a transactionally
consistent snapshot (including uncommitted WAL frames), records SHA-256 checksums, and
verifies checksums + `PRAGMA integrity_check` + `PRAGMA foreign_key_check` when restoring
into a brand-new target directory (NEVER overwriting an existing target file).
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from typing import Any


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def create_consistent_sqlite_backup(
    src_db_path: str | Path,
    backup_dir: str | Path,
    *,
    filename: str = "agentlab.db",
) -> dict[str, Any]:
    """Create a read-only consistent SQLite online backup + SHA256SUMS manifest in a fresh directory.

    Connects to `src_db_path` in read-only URI mode when possible, copies a transactionally
    consistent snapshot via SQLite's backup API (incorporating WAL frames without mutating
    the source files), writes `SHA256SUMS` and `manifest.json`, and locks backup files read-only.
    """
    src = Path(os.path.realpath(str(src_db_path)))
    if not src.is_file():
        raise FileNotFoundError(f"Source database not found: {src}")

    dst_dir = Path(backup_dir)
    if dst_dir.exists() and any(dst_dir.iterdir()):
        raise FileExistsError(f"Backup directory must be empty or new: {dst_dir}")
    dst_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(dst_dir, 0o700)
    except OSError:
        pass

    dst_db = dst_dir / filename
    # Open source in immutable/read-only mode (if WAL exists, normal ro mode reads WAL frames consistently)
    src_uri = f"file:{src}?mode=ro"
    src_conn = sqlite3.connect(src_uri, uri=True)
    dst_conn = sqlite3.connect(str(dst_db))
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()

    # Verify backup integrity before sealing
    chk_conn = sqlite3.connect(f"file:{dst_db}?mode=ro", uri=True)
    try:
        ic = [r[0] for r in chk_conn.execute("PRAGMA integrity_check").fetchall()]
        fks = chk_conn.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        chk_conn.close()
    if ic != ["ok"]:
        raise RuntimeError(f"Backup integrity check failed: {ic}")

    digest = _sha256_file(dst_db)
    sums_path = dst_dir / "SHA256SUMS"
    sums_path.write_text(f"{digest}  {filename}\n", encoding="utf-8")

    manifest = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "filename": filename,
        "size_bytes": dst_db.stat().st_size,
        "sha256": digest,
        "integrity_check": ic,
        "foreign_key_violations": len(fks),
    }
    (dst_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(dst_db, 0o400)
    except OSError:
        pass
    return {"backup_dir": str(dst_dir), "backup_file": str(dst_db), **manifest}


def restore_verified_sqlite_backup(
    backup_dir: str | Path,
    target_dir: str | Path,
    *,
    filename: str = "agentlab.db",
) -> dict[str, Any]:
    """Verify SHA256SUMS and restore a consistent backup into a brand-new isolated target directory."""
    bdir = Path(backup_dir)
    sums_path = bdir / "SHA256SUMS"
    src_file = bdir / filename
    if not sums_path.is_file() or not src_file.is_file():
        raise FileNotFoundError(f"Incomplete backup directory (missing SHA256SUMS or {filename}): {bdir}")

    expected_sha: str | None = None
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[-1] == filename:
            expected_sha = parts[0].lower()
            break
    if not expected_sha:
        raise ValueError(f"SHA256SUMS does not list {filename}")

    actual_sha = _sha256_file(src_file).lower()
    if actual_sha != expected_sha:
        raise ValueError(f"Backup checksum mismatch for {filename}: expected {expected_sha}, got {actual_sha}")

    tdir = Path(target_dir)
    target_db = tdir / filename
    if target_db.exists():
        raise FileExistsError(f"Refusing to overwrite existing target database: {target_db}")
    tdir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(tdir, 0o700)
    except OSError:
        pass

    # Copy via SQLite online backup API so restored file is fresh, writable, and verified
    src_conn = sqlite3.connect(f"file:{src_file}?mode=ro", uri=True)
    dst_conn = sqlite3.connect(str(target_db))
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()

    chk = sqlite3.connect(f"file:{target_db}?mode=ro", uri=True)
    try:
        ic = [r[0] for r in chk.execute("PRAGMA integrity_check").fetchall()]
        fks = chk.execute("PRAGMA foreign_key_check").fetchall()
        table_count = chk.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
    finally:
        chk.close()
    if ic != ["ok"]:
        raise RuntimeError(f"Restored database integrity check failed: {ic}")

    return {
        "ok": True,
        "restored_db": str(target_db),
        "sha256_verified": True,
        "integrity_check": ic,
        "foreign_key_violations": len(fks),
        "table_count": int(table_count),
    }
