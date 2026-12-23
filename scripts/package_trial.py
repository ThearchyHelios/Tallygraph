"""Build a new, single-platform trial bundle. Never load, publish or prune images."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

from trial_context import stage
from trial_image import audit

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = {
    "deploy.sh": "deploy/trial/deploy.sh",
    "trial.py": "deploy/trial/trial.py",
    "agentlab.env.example": "deploy/trial/agentlab.env.example",
    "README.md": "deploy/trial/README.md",
    "analyze-monitoring-snapshot.py": "scripts/analyze-monitoring-snapshot.py",
}


def digest(stream) -> str:
    h = sha256()
    for block in iter(lambda: stream.read(1048576), b""):
        h.update(block)
    return h.hexdigest()


def checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return digest(stream)


def archive(bundle: Path, target: Path) -> str:
    expected = set(RUNTIME) | {"BUILD.json", "image.tar"}
    if {p.name for p in bundle.iterdir()} != expected or any(
            not p.is_file() or p.is_symlink() for p in bundle.iterdir()):
        raise ValueError("交付目录含未知文件、链接或缺失项。")
    sums = {name: checksum(bundle / name) for name in sorted(expected)}
    (bundle / "SHA256SUMS").write_text(
        "".join(f"{value}  {key}\n" for key, value in sums.items()), encoding="utf-8")
    sums["SHA256SUMS"] = checksum(bundle / "SHA256SUMS")
    with tarfile.open(target, "x", format=tarfile.USTAR_FORMAT) as output:
        for name in sums:
            path = bundle / name
            member = tarfile.TarInfo(f"{target.stem}/{name}")
            member.size = path.stat().st_size
            member.mode = 0o755 if name == "deploy.sh" else 0o644
            with path.open("rb") as stream:
                output.addfile(member, stream)
    with tarfile.open(target, "r|") as outer:
        for member in outer:
            name = member.name.removeprefix(target.stem + "/")
            if (not member.isfile() or member.name != f"{target.stem}/{name}" or name not in sums
                    or digest(outer.extractfile(member)) != sums.pop(name)):
                raise ValueError("交付归档复核失败。")
        if sums:
            raise ValueError("交付归档缺项。")
    value = checksum(target)
    with target.with_suffix(".tar.sha256").open("x", encoding="utf-8") as sidecar:
        sidecar.write(f"{value}  {target.name}\n")
    return value


def build(version: str, platform: str, out: Path):
    if not re.fullmatch("[A-Za-z0-9][A-Za-z0-9._-]{0,100}", version):
        raise ValueError("请使用全新 Docker 版本号。")
    subprocess.run([sys.executable, str(ROOT / "scripts/check-engineering.py"),
                    "--version-name", version], check=True)
    tag = "agentlab:" + version
    target = out / f"agentlab-{version}-{platform.replace('/', '-')}.tar"
    if out.exists() or out.is_symlink():
        raise FileExistsError("必须指定全新输出目录。")
    if subprocess.check_output(["docker", "image", "ls", "--quiet", "--no-trunc", tag]).strip():
        raise FileExistsError("镜像标签已存在，拒绝复用。")
    out.mkdir(parents=True, mode=0o700)
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        work = Path(tmp)
        source = work / "source"
        stage(ROOT, source)
        context = source / "context"
        manifest = json.loads((source / "BUILD.json").read_text(encoding="utf-8"))
        bundle = work / "bundle"
        bundle.mkdir()
        for name, relative in RUNTIME.items():
            path = ROOT / relative
            if not path.is_file() or path.resolve() != path:
                raise ValueError("缺少交付入口或存在符号链接。")
            shutil.copy(path, bundle / name)
        manifest["delivery_dirty"] = bool(subprocess.check_output([
            "git", "--no-optional-locks", "-C", str(ROOT), "diff", "--name-only", manifest["git_commit"],
            "--", *RUNTIME.values(), "scripts/package-docker.sh", "scripts/package_trial.py",
            "scripts/trial_context.py", "scripts/trial_image.py",
        ]))
        image = bundle / "image.tar"
        subprocess.run([
            "docker", "buildx", "build", "--platform", platform, "--pull=false",
            "--build-arg", "WITH_MICROVM=0", "--build-arg", "VERSION=" + version,
            "--provenance=false", "--sbom=false", "--output", f"type=docker,dest={image}",
            "--tag", tag, str(context),
        ], check=True)
        manifest.update(audit(image, context, version, platform.split("/")[1]))
        (bundle / "BUILD.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        value = archive(bundle, target)
    print(json.dumps(manifest, indent=2))
    print(f"{value}  {target}")


def main():
    parser = argparse.ArgumentParser(description="单架构隔离试用包")
    parser.add_argument("--trial", action="store_true", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--platform", choices=["linux/amd64", "linux/arm64"], required=True)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--keep", required=True, choices=["0"], help="必须填写 0，禁止清理历史包")
    args = parser.parse_args()
    build(args.version, args.platform, args.out.absolute())


if __name__ == "__main__":
    main()
