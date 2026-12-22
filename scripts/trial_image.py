"""Check every exported Linux image layer against the sterile Docker context."""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
import tarfile

SENSITIVE = re.compile(
    r"(^|/)(\.env(\..*)?|\.secret_key|\.netrc|\.aws|\.npmrc|\.kube|\.ssh|backups|\.git|"
    r"codex-session-.*|[^/]*\.(?:db(?:-.*)?|sqlite(?:3)?(?:-.*)?|key|pem|p12|ovpn))(/|$)", re.I)
PUBLIC_CA = ("etc/ssl/certs/", "usr/lib/ssl/cert.pem")
APP_COPY = ("backend/app/", "packages/harness/src/", "packages/sdk-py/src/", "packages/tui/src/")
REQUIRED = {"agentlab", "LICENSE", "COMMERCIAL-LICENSE.md", "backend/requirements.lock"}


def _member(path: str) -> None:
    if PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts:
        raise ValueError("镜像含越界路径。")
    ca = path.endswith(".pem") and (path.startswith(PUBLIC_CA) or path.endswith("/certifi/cacert.pem"))
    if (not ca and SENSITIVE.search(path)) or path.startswith(("data/", "Users/", "outputs/")):
        raise ValueError("镜像含运行期、归档或敏感材料。")


def audit(archive: Path, context: Path, version: str, arch: str) -> dict:
    inputs = {}
    for source in context.rglob("*"):
        name = source.relative_to(context).as_posix()
        if source.is_file() and (name.startswith(APP_COPY) or name in REQUIRED):
            inputs["app/" + name] = sha256(source.read_bytes()).digest()

    tag = "agentlab:" + version
    seen = set()
    members = 0
    with tarfile.open(archive) as image:
        def read(name: str):
            return json.load(image.extractfile(name))

        manifest, = read("manifest.json")
        item, = read("index.json")["manifests"]
        if manifest["RepoTags"] != [tag] or item["annotations"]["io.containerd.image.name"] != "docker.io/library/" + tag:
            raise ValueError("导出镜像标签与构建输入不符。")
        config = read(manifest["Config"])
        if config["os"] != "linux" or config["architecture"] != arch:
            raise ValueError("平台不匹配。")
        runtime = config["config"]
        if runtime["User"] != "10001:10001" or runtime["Labels"]["org.opencontainers.image.version"] != version:
            raise ValueError("镜像身份或版本不匹配。")
        env = dict(pair.split("=", 1) for pair in runtime["Env"])
        if env.get("AGENTLAB_BUILD") != version or any(
                re.search(r"PROXY|AUTH_TOKEN|PASSWORD|API_KEY|SECRET|DATABASE_URL|VPN", key, re.I) for key in env):
            raise ValueError("镜像启动配置含外部连接设置或版本不符。")
        layers = manifest["Layers"]
        expected = {"index.json", "manifest.json", "oci-layout", manifest["Config"], *layers,
                    "blobs/" + item["digest"].replace(":", "/")}
        files = [p.name for p in image if not p.isdir()]
        if set(files) != expected or len(files) != len(expected):
            raise ValueError("镜像外层清单存在未知文件。")
        for member in expected:
            if member.startswith("blobs/"):
                stream = image.extractfile(member)
                digest = sha256()
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
                if member != "blobs/sha256/" + digest.hexdigest():
                    raise ValueError("镜像分层摘要不匹配。")
        for layer in layers:
            with tarfile.open(fileobj=image.extractfile(layer), mode="r|*") as contents:
                for entry in contents:
                    members += 1
                    name = entry.name.removeprefix("./")
                    if name == "var/backups" and entry.isdir():
                        continue
                    _member(name)
                    if not name.startswith("app/") or entry.isdir():
                        continue
                    if name in seen or not entry.isfile():
                        raise ValueError("应用文件重复或类型异常。")
                    seen.add(name)
                    if name.startswith("app/web/"):
                        if not name.endswith((".js", ".css", ".html", ".svg", ".woff2", ".woff", ".ttf")):
                            raise ValueError("前端构建包含未批准的资源类型。")
                    elif name not in inputs or sha256(contents.extractfile(entry).read()).digest() != inputs[name]:
                        raise ValueError("镜像内应用文件与源码清单不匹配。")
        if not (set(inputs) | {"app/web/index.html"}) <= seen:
            raise ValueError("镜像缺少必要源码或前端。")
        return {"platform": "linux/" + arch, "version": version, "image": tag,
                "manifest_id": item["digest"], "image_id": "sha256:" + manifest["Config"].split("/")[-1], "layers": len(layers),
                "layer_entries": members, "app_files": len(seen)}
