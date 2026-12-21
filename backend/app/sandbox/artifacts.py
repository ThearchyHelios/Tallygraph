"""沙箱产出文件受控桥接（`sandbox/artifacts.py`）。

当代码沙箱（`python_exec` / `shell_exec` / `run_code`）执行结束后，扫描工作区目录中新增或更新的
`.png`、`.svg`、`.xlsx`、`.csv`、`.pdf`、`.html`、`.json` 文件（单文件不超过 20MB），通过 `files/store.py`
的内容寻址文件库自动转存为平台受控附件（绑定到当前 `run_id` 与发起人），并返回结构化下载元数据：
`{name, file_id, download_url, mime, size}`。
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path
from typing import Any

from app.cluster.mutex import lock
from app.data import raw_store
from app.db.base import SessionLocal
from app.db.models_blueprints import StoredFile
from app.files import store

logger = logging.getLogger(__name__)

MAX_ARTIFACT_BYTES = 20 * 1024 * 1024

BRIDGED_MIME_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".csv": "text/csv",
    ".pdf": "application/pdf",
    ".html": "text/html",
    ".json": "application/json",
}

BRIDGED_EXTENSIONS = frozenset(BRIDGED_MIME_TYPES.keys())


def _is_candidate_file(path: Path, root: Path) -> bool:
    try:
        rel = path.relative_to(root)
    except ValueError:
        return False
    if any(part.startswith(".") or part.startswith("__pycache__") for part in rel.parts):
        return False
    if path.name.startswith("__entry_"):
        return False
    if path.is_symlink() or not path.is_file():
        return False
    return path.suffix.lower() in BRIDGED_EXTENSIONS


def snapshot_workspace(workspace: Path | None) -> dict[str, tuple[int, int]]:
    """记录代码执行前工作区中候选文件的 `(mtime_ns, size)` 快照。"""
    if workspace is None or not workspace.is_dir():
        return {}
    state: dict[str, tuple[int, int]] = {}
    for p in workspace.rglob("*"):
        if not _is_candidate_file(p, workspace):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        rel_key = p.relative_to(workspace).as_posix()
        state[rel_key] = (st.st_mtime_ns, st.st_size)
    return state


async def persist_sandbox_file(
    raw: bytes,
    filename: str,
    *,
    mime: str,
    run_id: str | None = None,
    uploaded_by: str | None = None,
) -> dict[str, Any]:
    """将单个沙箱产出字节流通过 `files/store` 内容寻址落盘并登记为 `StoredFile`。"""
    clean_name = (Path(filename or "").name or "artifact").strip()[: store.NAME_MAX]
    bound_run = str(run_id).strip() if run_id and str(run_id).strip() else None
    actor = str(uploaded_by).strip() if uploaded_by and str(uploaded_by).strip() else None
    digest = hashlib.sha256(raw).hexdigest()

    async with SessionLocal() as session:
        # 若扩展名与文件头符合上传白名单，直接复用 store.save 的落盘机制并补充运行绑定
        ext = Path(clean_name).suffix.lower()
        row: StoredFile | None = None
        if ext in store.EXT_MIME:
            try:
                row = await store.save(session, raw, clean_name, uploaded_by=actor, context={})
                if bound_run and row.bound_run_id != bound_run:
                    row.bound_run_id = bound_run
                    await session.commit()
            except store.FileRefused:
                row = None

        if row is None:
            async with lock(f"file_bucket:{digest[:2]}"):
                sha, _ = await asyncio.to_thread(raw_store.put_addressed, raw, store.files_root())
                row = StoredFile(
                    sha256=sha,
                    name=clean_name,
                    size=len(raw),
                    mime=mime,
                    uploaded_by=actor,
                    bound_run_id=bound_run,
                    context={"source": "sandbox"},
                )
                session.add(row)
                await session.commit()

        return {
            "name": row.name,
            "file_id": row.id,
            "download_url": f"/api/files/{row.id}",
            "mime": row.mime,
            "size": row.size,
        }


async def collect_new_artifacts(
    workspace: Path | None,
    before: dict[str, tuple[int, int]],
    *,
    run_id: str | None = None,
    uploaded_by: str | None = None,
) -> list[dict[str, Any]]:
    """对比执行前后快照，将新增或更新的合规产出文件转存为受控附件并返回元数据列表。"""
    if workspace is None or not workspace.is_dir():
        return []

    changed: list[tuple[str, Path, str]] = []
    for p in sorted(workspace.rglob("*")):
        if not _is_candidate_file(p, workspace):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        if st.st_size <= 0 or st.st_size > MAX_ARTIFACT_BYTES:
            continue
        rel_key = p.relative_to(workspace).as_posix()
        prev = before.get(rel_key)
        if prev is not None and prev == (st.st_mtime_ns, st.st_size):
            continue
        mime = BRIDGED_MIME_TYPES.get(p.suffix.lower())
        if not mime:
            continue
        changed.append((rel_key, p, mime))

    saved: list[dict[str, Any]] = []
    for rel_key, path, mime in changed:
        try:
            raw = await asyncio.to_thread(path.read_bytes)
        except OSError:
            continue
        if not raw or len(raw) > MAX_ARTIFACT_BYTES:
            continue
        display_name = rel_key.replace("/", "_") if "/" in rel_key else path.name
        try:
            meta = await persist_sandbox_file(
                raw,
                display_name,
                mime=mime,
                run_id=run_id,
                uploaded_by=uploaded_by,
            )
            saved.append(meta)
        except Exception:  # noqa: BLE001
            logger.warning("转存沙箱产出文件 %s 失败", rel_key, exc_info=True)
    return saved
