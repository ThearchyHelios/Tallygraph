"""AgentLab offline trial. Python >=3.9, stdlib only. No shell or env-file expansion."""
from __future__ import annotations

import argparse
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import time

FILES = {"deploy.sh", "trial.py", "BUILD.json", "image.tar", "agentlab.env.example",
         "analyze-monitoring-snapshot.py", "README.md"}
LABEL = "io.agentlab.trial"
REQUIRED_SETTINGS = {"INSTANCE", "HOST_PORT", "DATA_CLASS", "NETWORK", "SCHEDULER"}
FEATURES = ("AGENTLAB_MONITORING_INVESTIGATIONS", "AGENTLAB_MONITORING_CASES",
            "AGENTLAB_CASE_RETRIEVAL", "AGENTLAB_MONITORING_SCENARIOS")
# Docker CLI may otherwise copy the host's proxy settings into a new container.
PROXY = [item for key in ("http_proxy", "https_proxy", "ftp_proxy", "all_proxy", "no_proxy")
         for name in (key, key.upper()) for item in ("-e", name + "=")]
# Docker's internal bridge cannot publish ports on some engines. The loopback
# forwarder has no data volume and the only upstream is the named app on that bridge.
RELAY = """
import asyncio, sys
async def pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except OSError:
        pass
    finally:
        writer.close()
async def handle(reader, writer):
    try:
        peer, target = await asyncio.open_connection(sys.argv[1], 8000)
        await asyncio.gather(pipe(reader, target), pipe(peer, writer))
    except OSError:
        writer.close()
async def main():
    server = await asyncio.start_server(handle, "0.0.0.0", 8000)
    async with server:
        await server.serve_forever()
asyncio.run(main())
"""
FEATURE_CHECK = """
import json, os, sys
from app.monitoring import case_search, cases, investigations, scenario_basis
expected = json.loads(sys.argv[5])
actual = {
    "AGENTLAB_MONITORING_INVESTIGATIONS": investigations.enabled(),
    "AGENTLAB_MONITORING_CASES": cases.enabled(),
    "AGENTLAB_CASE_RETRIEVAL": case_search.enabled(),
    "AGENTLAB_MONITORING_SCENARIOS": scenario_basis.enabled(),
}
assert {key: "1" if value else "0" for key, value in actual.items()} == expected
assert all(os.environ.get(key) == value for key, value in expected.items())
assert not any(os.getenv(key) == "1" for key in ("AGENTLAB_INVESTIGATION_MODEL", "AGENTLAB_CASE_SUGGESTION_MODEL"))
"""
CHECK = """
from pathlib import Path
import sqlite3, oracledb, psycopg, duckdb, pymysql, pandas, openpyxl, docx, os, sys
from app.cluster.version import source_fingerprint
from app.core.config import settings
from app.monitoring.notifications import notifications_enabled
assert Path('/app/web/index.html').is_file()
assert settings.data_dir == Path('/data') and os.access('/data', os.W_OK)
assert not notifications_enabled() and settings.scheduler == (sys.argv[1] == '1')
assert os.environ['AGENTLAB_BUILD'] == sys.argv[2] and source_fingerprint() == sys.argv[3]
assert not any(value for key, value in os.environ.items() if key.lower().endswith('_proxy'))
if sys.argv[4] == 'offline':
    assert not any(line.split()[1] == '00000000' for line in Path('/proc/net/route').read_text().splitlines())
""" + FEATURE_CHECK


def verify(folder: Path) -> dict:
    lines = (folder / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    entries = dict(line.split("  ", 1)[::-1] for line in lines)
    if len(lines) != len(FILES) or set(entries) != FILES:
        raise ValueError("包内文件清单不完整。")
    for name, digest in entries.items():
        path = folder / name
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"{name} 文件缺失或类型错误。")
        h = sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1048576), b""):
                h.update(block)
        if h.hexdigest() != digest:
            raise ValueError(f"{name} 摘要不符，请使用经过外部校验的原包。")
    build = json.loads((folder / "BUILD.json").read_text(encoding="utf-8"))
    if build["platform"] not in {"linux/amd64", "linux/arm64"} or not re.fullmatch(
            r"agentlab:[a-zA-Z0-9][a-zA-Z0-9._-]{0,126}", build["image"]):
        raise ValueError("镜像或平台无效。")
    return build


def config(path: Path) -> dict[str, str]:
    values = {}
    for row in path.read_text(encoding="utf-8").splitlines():
        if not row.strip() or row.lstrip().startswith("#"):
            continue
        key, _, value = row.strip().partition("=")
        if key in values:
            raise ValueError("配置项重复。")
        values[key] = value
    if not REQUIRED_SETTINGS <= values.keys() <= REQUIRED_SETTINGS.union(FEATURES):
        raise ValueError("缺少必要配置或包含未知项。请按随包模板填写。")
    if any(values.get(key, "0") not in {"0", "1"} for key in FEATURES):
        raise ValueError("监控功能开关只能填写 0 或 1。")
    if values.get("AGENTLAB_CASE_RETRIEVAL") == "1" and values.get("AGENTLAB_MONITORING_CASES") != "1":
        raise ValueError("案例检索需要先开启案例功能 AGENTLAB_MONITORING_CASES=1。")
    if (not re.fullmatch(r"[a-z][a-z0-9-]{1,30}", values["INSTANCE"])
            or not re.fullmatch("[0-9]{4,5}", values["HOST_PORT"])
            or not 1024 <= int(values["HOST_PORT"]) <= 65535
            or values["NETWORK"] not in {"offline", "approved"}
            or values["SCHEDULER"] not in {"0", "1"}
            or values["DATA_CLASS"] not in {"site", "demo"}
            or (values["DATA_CLASS"] == "demo" and
                (values["NETWORK"] != "offline" or values["SCHEDULER"] != "0"))):
        raise ValueError("配置不符合模板。演练必须保持 offline 且调度关闭。")
    return values


def docker(*args: str, optional=False) -> str:
    result = subprocess.run(["docker", *args], text=True, capture_output=True)
    if result.returncode:
        if optional and ("no such" in result.stderr.lower() or "not found" in result.stderr.lower()):
            return ""
        raise RuntimeError(f"Docker {args[0]} 失败，请核对本机 Docker 状态、架构和权限。")
    return result.stdout.strip()


def local_engine() -> str:
    endpoint = os.getenv("DOCKER_HOST") if not os.getenv("DOCKER_CONTEXT") else None
    endpoint = endpoint or docker("context", "inspect", "-f", "{{.Endpoints.docker.Host}}")
    if not endpoint.startswith("unix://"):
        raise ValueError("仅支持本机 Docker Unix 套接字。")
    return docker("version", "-f", "{{.Server.Os}}/{{.Server.Arch}}")


def resource(kind: str, name: str, field: str) -> str:
    return docker(kind, "inspect", "--format", "{{" + field + "}}", name, optional=True)


class Trial:
    def __init__(self, folder: Path):
        self.build = verify(folder)
        self.folder = folder
        self.state = folder / ".trial-state.json"
        self.cfg = config(folder / "agentlab.env")
        # Older .trial-state.json files store exactly five keys. Compare them
        # unchanged during upgrade and apply defaults only to the new container.
        self.features = {key: self.cfg.get(key, "0") for key in FEATURES}
        self.app = "agentlab-trial-" + self.cfg["INSTANCE"]
        self.relay = self.app + "-local"
        self.volume = self.app + "-data"
        self.network = self.app + "-net"
        self.offline = self.cfg["NETWORK"] == "offline"
        self.port = int(self.cfg["HOST_PORT"])
        self.image = self.build["image"]
        self.platform = self.build["platform"]
        self.resources = [("volume", self.volume), ("network", self.network), ("container", self.app)]
        if self.offline:
            self.resources.append(("container", self.relay))

    def load(self):
        def image_id():
            return resource("image", self.image, ".Id")

        if not image_id():
            docker("load", "-i", str(self.folder / "image.tar"))
        if image_id() not in {self.build["image_id"], self.build["manifest_id"]}:
            raise ValueError("同名镜像内容不符，拒绝替换。请改用全新版本。")

    def owned(self):
        state = json.loads(self.state.read_text(encoding="utf-8"))
        if (state["config"] != self.cfg or state["image"] != self.build["image_id"]
                or not re.fullmatch("[0-9a-f]{32}", state["owner"])):
            raise ValueError("实例配置或版本已改变，恢复原包及原配置后再操作。")
        for kind, name in self.resources:
            labels = ".Config.Labels" if kind == "container" else ".Labels"
            owner = resource(kind, name, f'index {labels} "{LABEL}"')
            if owner != state["owner"]:
                raise ValueError("实例资源缺失或归属不符，已停止操作。")

    def assert_data_class(self, owner: str | None = None):
        if owner and resource("volume", self.volume, f'index .Labels "{LABEL}"') != owner:
            raise ValueError("卷名已被其他实例占用，拒绝写入。")
        if resource("volume", self.volume, f'index .Labels "{LABEL}.class"') != self.cfg["DATA_CLASS"]:
            raise ValueError("卷标与数据用途不一致，拒绝操作。")

    def allow_copy(self, old: Trial):
        old.owned()
        old.assert_data_class()
        if self.cfg["DATA_CLASS"] != old.cfg["DATA_CLASS"] or self.app == old.app:
            raise ValueError("升级必须使用新实例名并保持原数据用途。")
        if resource("container", old.app, ".State.Status") != "exited" or docker(
                "container", "ls", "-q", "--filter", "volume=" + old.volume):
            raise ValueError("请先从原目录执行 stop，确认原卷无人写入。")

    def install(self, host: str, emulate: bool, old: Trial | None = None):
        if self.state.exists() or any(resource(kind, name, ".Name") for kind, name in self.resources):
            raise ValueError("实例已存在。请换用新的解包目录、名称和端口。")
        if host != self.platform and not emulate:
            raise ValueError("平台不匹配。请换用匹配包，或确认具备模拟器后加 --emulate。")
        if old:
            self.allow_copy(old)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", self.port))
        self.load()
        owner = secrets.token_hex(16)
        with self.state.open("x", encoding="utf-8") as stream:
            json.dump({"owner": owner, "config": self.cfg, "image": self.build["image_id"]}, stream)
        label = ["--label", f"{LABEL}={owner}"]
        docker("volume", "create", *label, "--label", f'{LABEL}.class={self.cfg["DATA_CLASS"]}', self.volume)
        self.assert_data_class(owner)
        if old:
            self.allow_copy(old)
            docker("run", "--rm", "--pull=never", "--platform", self.platform, "--network", "none", *PROXY,
                   "--mount", f"type=volume,src={old.volume},dst=/previous,readonly",
                   "--mount", f"type=volume,src={self.volume},dst=/data", self.image,
                   "python", "-I", "-S", "-c",
                   "import shutil; shutil.copytree('/previous', '/data', symlinks=True, dirs_exist_ok=True)")
        docker("network", "create", *label, *(["--internal"] if self.offline else []), self.network)
        run = ["run", "--pull=never", "--platform", self.platform, "-d", *label, *PROXY,
               "--cap-drop=ALL", "--security-opt", "no-new-privileges"]
        publish = ["-p", f"127.0.0.1:{self.port}:8000"]
        docker(*run, "--name", self.app, "--network", self.network, *([] if self.offline else publish),
               "--mount", f"type=volume,src={self.volume},dst=/data",
               "-e", "AGENTLAB_DISABLE_DOTENV=1", "-e", "AGENTLAB_WORKERS=1",
               "-e", "AGENTLAB_SCHEDULER=" + self.cfg["SCHEDULER"],
               *(arg for key, value in self.features.items() for arg in ("-e", f"{key}={value}")), self.image)
        if self.offline:
            docker(*run, "--name", self.relay, "--network", "bridge", *publish,
                   "--read-only", "--init", "--tmpfs", "/data", "--no-healthcheck",
                   self.image, "python", "-I", "-S", "-c", RELAY, self.app)
            docker("network", "connect", self.network, self.relay)
        self.check()

    def check(self):
        self.owned()
        self.assert_data_class()
        mounts = json.loads(resource("container", self.app, "json .Mounts"))
        if (len(mounts) != 1 or mounts[0]["Destination"] != "/data" or not mounts[0]["RW"]
                or mounts[0]["Type"] != "volume" or mounts[0].get("Name") != self.volume):
            raise ValueError("数据卷挂载与实例不匹配。")
        entry = self.relay if self.offline else self.app
        if docker("port", entry, "8000/tcp") != f"127.0.0.1:{self.port}":
            raise ValueError("端口未限制为本机访问。")
        networks = json.loads(resource("container", self.app, "json .NetworkSettings.Networks"))
        if resource("network", self.network, ".Internal") != str(self.offline).lower() or set(networks) != {self.network}:
            raise ValueError("应用网络配置已改变。")
        for _ in range(90):
            http = HTTPConnection("127.0.0.1", self.port, timeout=2)
            try:
                http.request("GET", "/api/health")
                response = http.getresponse()
                if response.status == 200 and json.loads(response.read()) == {"status": "ok", "service": "agentlab"}:
                    break
            except (HTTPException, OSError, ValueError):
                pass
            finally:
                http.close()
            time.sleep(1)
        else:
            raise RuntimeError("服务尚未就绪，请核对 Docker 资源和架构后重试 check。")
        docker("exec", self.app, "python", "-c", CHECK, self.cfg["SCHEDULER"],
               self.build["version"], self.build["backend_fingerprint"], self.cfg["NETWORK"], json.dumps(self.features))
        print(self.image, self.platform, f"http://127.0.0.1:{self.port}/")
        print("健康检查、前端、源码指纹、持久卷、数据库与文件驱动检查通过。")
        print("网络", self.cfg["NETWORK"], "调度", self.cfg["SCHEDULER"], "通知默认关闭。")
        print("已启用监控功能", "、".join(key for key, value in self.features.items() if value == "1") or "无")
        print("驱动加载不能证明容器可访问现场数据库。请在数据源页另做获准的只读连接测试。")

    def stop(self):
        self.owned()
        docker("stop", "-t", "30", *([self.relay] if self.offline else []), self.app)

    def start(self):
        self.owned()
        docker("start", self.app, *([self.relay] if self.offline else []))
        self.check()

    def purge_demo(self, confirm: str):
        if self.cfg["DATA_CLASS"] != "demo" or confirm != self.cfg["INSTANCE"]:
            raise ValueError("仅可清除 demo 演练数据，须用 --confirm 指定当前实例名。")
        self.owned()
        self.assert_data_class()
        self.stop()
        docker("container", "rm", self.relay, self.app)
        docker("network", "rm", self.network)
        docker("volume", "rm", self.volume)
        self.state.unlink()
        print("已清除指定演练实例及其数据卷。保留镜像、安装包与本机下载文件。")


def main():
    parser = argparse.ArgumentParser(description="AgentLab 独立试用包")
    parser.add_argument("action", choices=["verify", "install", "upgrade", "check", "start", "stop", "restart", "purge-demo"])
    parser.add_argument("--from-package", type=Path, help="升级时提供已停止的原试用包目录")
    parser.add_argument("--confirm", help="清理演练数据时输入演练实例名")
    parser.add_argument("--emulate", action="store_true", help="允许使用已安装的跨架构模拟器")
    args = parser.parse_args()
    folder = Path(__file__).resolve().parent
    if args.action == "verify":
        print(verify(folder)["image"], "包内校验通过。")
        return
    trial = Trial(folder)
    host = local_engine()
    if args.action in {"install", "upgrade"}:
        if (args.action == "upgrade") != bool(args.from_package):
            parser.error("仅 upgrade 必须提供 --from-package 原试用包目录。")
        trial.install(host, args.emulate, Trial(args.from_package.resolve()) if args.from_package else None)
    elif args.action == "purge-demo":
        trial.purge_demo(args.confirm)
    elif args.action == "check":
        trial.check()
    else:
        if args.action in {"stop", "restart"}:
            trial.stop()
        if args.action in {"start", "restart"}:
            trial.start()


if __name__ == "__main__":
    try:
        main()
    except (KeyError, ValueError, RuntimeError, OSError) as exc:
        sys.exit(f"试用操作中止。{exc}")
