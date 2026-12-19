"""内部零外部依赖基础原语（数据目录、原子落盘、进程属主标识与独立 SSRF 校验）。

使 `packages/harness` 在不安装主平台 `agentlab-backend` 时也能 100% 独立导入、运行决策内核与落盘；
当运行在主平台进程内时自动优先复用 `app.core.config`、`app.core.atomic` 与 `app.cluster.identity`。
"""
from __future__ import annotations

import ipaddress
import os
from pathlib import Path
import secrets
import socket
import tempfile
from urllib.parse import urlparse


_LOCAL_OWNER: str | None = None
_LOCAL_PID: int = os.getpid()


def default_data_dir() -> Path:
    """解析数据持久化根目录：优先主平台 `settings.data_dir`，独立模式回落至 `AGENTLAB_DATA_DIR` 或 `~/.agentlab`。"""
    try:
        from app.core.config import settings

        return Path(settings.data_dir)
    except Exception:  # noqa: BLE001
        raw = os.environ.get("AGENTLAB_DATA_DIR")
        return Path(raw).expanduser() if raw else (Path.home() / ".agentlab")


def atomic_write_text(path: Path, text: str) -> None:
    """原子写文件（先写同目录临时文件、fsync 再 replace），兼容独立无平台依赖模式。"""
    try:
        from app.core import atomic

        atomic.write_text(path, text)
        return
    except Exception:  # noqa: BLE001
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def worker_owner() -> str:
    """返回当前工作进程唯一属主标识（多进程集群下用于区分 peer worker 存活状态）。"""
    try:
        from app.cluster import identity

        return identity.owner()
    except Exception:  # noqa: BLE001
        global _LOCAL_OWNER, _LOCAL_PID
        pid = os.getpid()
        if _LOCAL_OWNER is None or pid != _LOCAL_PID:
            _LOCAL_PID = pid
            host = (socket.gethostname() or "localhost")[:80]
            _LOCAL_OWNER = f"{host}:{pid}:{secrets.token_hex(4)}"
        return _LOCAL_OWNER


def file_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


_METADATA_HOSTS_STANDALONE = frozenset({"100.100.100.200", "fd00:ec2::254", "metadata.google.internal"})
_BLOCKED_PORTS_STANDALONE = frozenset({22, 23, 25, 135, 139, 445, 3389})
_NAT64_PREFIXES_STANDALONE = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
)


def _standalone_addrs(ip_str: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    clean = str(ip_str or "").split("%", 1)[0].strip()
    addr = ipaddress.ip_address(clean)
    addrs: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [addr]
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            addrs.append(addr.ipv4_mapped)
        if addr.sixtofour is not None:
            addrs.append(addr.sixtofour)
        if addr.teredo is not None:
            addrs.extend(addr.teredo)
        if any(addr in net for net in _NAT64_PREFIXES_STANDALONE):
            addrs.append(ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF))
        if int(addr) < (1 << 32) and int(addr) not in (0, 1):
            addrs.append(ipaddress.IPv4Address(int(addr)))
    return addrs


def resolve_safe_url_standalone(url: str, *, allow_private: bool = False) -> tuple[str, str]:
    """无主平台依赖时的强化 SSRF 校验并返回 `(safe_url, pinned_ip)`。"""
    clean_url = str(url or "").strip()
    parsed = urlparse(clean_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"不合法的 URL：`{url}`")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"URL 端口不合法：`{url}`") from exc
    if port in _BLOCKED_PORTS_STANDALONE:
        raise ValueError(f"安全策略禁止访问高危端口 `{port}`")
    host = parsed.hostname.split("%", 1)[0].strip()
    if host.lower() in _METADATA_HOSTS_STANDALONE:
        raise ValueError(f"安全策略禁止访问云元数据地址 `{host}`")
    if not allow_private and host.lower() in ("localhost", "localhost.localdomain"):
        raise ValueError("安全策略禁止访问本机回环地址")
    try:
        infos = socket.getaddrinfo(
            host,
            port or (443 if parsed.scheme == "https" else 80),
            type=socket.SOCK_STREAM,
        )
    except OSError as exc:
        raise ValueError(f"无法解析目标主机 `{host}`：{exc}") from exc
    if not infos:
        raise ValueError(f"无法解析目标主机 `{host}`")
    for info in infos:
        raw_ip = str(info[4][0]).split("%", 1)[0].strip()
        addrs = _standalone_addrs(raw_ip)
        for ip in addrs:
            if ip.is_link_local or str(ip).lower() in _METADATA_HOSTS_STANDALONE:
                raise ValueError(f"安全策略禁止访问元数据或链路本地地址 `{ip}`")
            if not allow_private and (
                not ip.is_global
                or ip.is_private
                or ip.is_loopback
                or ip.is_multicast
                or ip.is_reserved
                or ip.is_unspecified
            ):
                raise ValueError(f"安全策略禁止访问内网或保留地址 `{ip}`")
    pinned_ip = str(infos[0][4][0]).split("%", 1)[0].strip()
    return clean_url, pinned_ip


def assert_safe_url_standalone(url: str, *, allow_private: bool = False) -> None:
    """无主平台依赖时的强化 SSRF 校验（禁止非 http/https、元数据、高危端口与内网保留网段）。"""
    resolve_safe_url_standalone(url, allow_private=allow_private)


def pinned_transport_standalone(pins: dict[str, str]) -> Any:
    """无主平台依赖时的 DNS 固定传输层（阻断 DNS Rebinding TOCTOU）。"""
    import httpcore
    import httpx

    class _StandalonePinnedBackend(httpcore.AsyncNetworkBackend):
        def __init__(self, inner: httpcore.AsyncNetworkBackend, mapping: dict[str, str]) -> None:
            self._inner = inner
            self._pins = mapping

        async def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options: Any = None,
        ) -> httpcore.AsyncNetworkStream:
            target = self._pins.get(host.split("%", 1)[0].strip().lower(), host)
            return await self._inner.connect_tcp(
                target,
                port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )

        async def connect_unix_socket(
            self, path: str, timeout: float | None = None, socket_options: Any = None
        ) -> httpcore.AsyncNetworkStream:
            return await self._inner.connect_unix_socket(path, timeout=timeout, socket_options=socket_options)

        async def sleep(self, seconds: float) -> None:
            await self._inner.sleep(seconds)

    transport = httpx.AsyncHTTPTransport(verify=True, trust_env=False)
    pool = getattr(transport, "_pool", None)
    backend = getattr(pool, "_network_backend", None)
    if pool is not None and backend is not None:
        pool._network_backend = _StandalonePinnedBackend(backend, pins)
    return transport
