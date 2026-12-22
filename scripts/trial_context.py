"""Prepare an immutable, allowlisted Docker context for an offline trial."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

ENTRY_FILES = {
    "Dockerfile", ".dockerignore", "agentlab", "LICENSE", "COMMERCIAL-LICENSE.md",
    "pnpm-lock.yaml", "pnpm-workspace.yaml", "backend/requirements.lock",
    "backend/app/bundle/template.html", "backend/app/bundle/verifier.js",
    "backend/app/report_export/runtime.js", "backend/app/report_export/template.html",
    "frontend/index.html", "frontend/vite.config.ts", "frontend/package.json",
    "frontend/public/favicon.svg", "frontend/tsconfig.json",
    "frontend/src/pages/monitoring/snapshotAdvice.json",
    "packages/sdk-ts/package.json", "packages/sdk-ts/tsconfig.json",
    "packages/sdk-ts/tsconfig.build.json",
}
PYTHON = ("backend/app/", "packages/harness/src/", "packages/sdk-py/src/", "packages/tui/src/")


def included(path: str) -> bool:
    if path in ENTRY_FILES:
        return True
    if any(part.startswith(".") or part in ("__tests__", "tests", "fixtures", "node_modules", "backups")
           for part in Path(path).parts):
        return False
    if path.startswith(PYTHON):
        return path.endswith(".py")
    return (path.startswith(("frontend/src/", "packages/sdk-ts/src/"))
            and not path.startswith("frontend/src/dev/") and path.endswith((".css", ".tsx", ".ts")))


def _git(root: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", "--no-optional-locks", "-C", str(root), *args])


def stage(root: Path, target: Path) -> None:
    root = root.resolve()
    target.mkdir(mode=0o700)
    context = target / "context"
    def files(*args: str) -> set[str]:
        return {name for name in _git(root, "ls-files", "-z", *args).decode().split("\0") if included(name)}

    commit = _git(root, "rev-parse", "HEAD").decode().strip()
    paths = files("--cached")
    if files("--others", "--exclude-standard"):
        raise ValueError("检测到未纳入版本管理的应用源码，请先核对并加入索引，再构建。")
    if not ENTRY_FILES <= paths:
        raise ValueError("缺少构建入口文件。")
    dirty = _git(root, "diff", "--name-only", "-z", "HEAD").decode().split("\0")
    digest = hashlib.sha256()
    backend = hashlib.sha256()
    for name in sorted(paths):
        src = root / name
        if not src.is_file() or src.is_symlink() or src.resolve() != src.absolute():
            raise ValueError("构建入口包含缺失文件或符号链接。")
        dest = context / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(src, dest)
        data = dest.read_bytes()
        digest.update(name.encode() + b"\0" + hashlib.sha256(data).digest())
        if name.startswith("backend/app/") and name.endswith(".py"):
            backend.update(name[len("backend/app/"):].encode() + data)
    backend.update(b"\0deps\0lock:" + (context / "backend/requirements.lock").read_bytes())
    if commit != _git(root, "rev-parse", "HEAD").decode().strip():
        raise ValueError("打包期间基线发生变化，请重试。")
    summary = {
        "git_commit": commit, "source_dirty": any(included(p) for p in dirty),
        "context_sha256": digest.hexdigest(), "files": len(paths),
        "backend_fingerprint": backend.hexdigest()[:12],
    }
    (target / "BUILD.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    stage(Path(__file__).resolve().parents[1], Path(sys.argv[1]))
