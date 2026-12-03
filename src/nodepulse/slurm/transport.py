"""Slurm login-node SSH transport with optional macOS physical-interface binding.

Shares one multiplexed SSH connection to the login node across Slurm control commands
(squeue/scontrol/sbatch/scancel) and ProxyJump tunnels to allocated compute instances.
Every command is recorded on NodePulse's wire log; secrets are never logged.
"""

from __future__ import annotations

import asyncio
import shlex
import socket
import sys
import time
import warnings

warnings.filterwarnings("ignore", message=".*DSA.*")
import asyncssh  # noqa: E402

from nodepulse.slurm.config import SlurmSettings  # noqa: E402
from nodepulse.transport import wire  # noqa: E402

WIRE_NODE = "slurm-login"


async def open_bound_socket(host: str, port: int, interface: str) -> socket.socket:
    """Scope only this SSH socket to a macOS physical interface, without editing routes."""
    if sys.platform != "darwin":
        raise RuntimeError("指定校园网卡连接仅支持 macOS，请移除 bind_interface 配置")
    try:
        index = socket.if_nametoindex(interface)
    except OSError:
        raise RuntimeError(f"校园网卡 {interface} 不存在，请检查本地 bind_interface 配置") from None
    loop = asyncio.get_running_loop()
    addresses = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    last_error: OSError | None = None
    for family, kind, protocol, _, address in addresses:
        sock = socket.socket(family, kind, protocol)
        try:
            # Darwin IP_BOUND_IF (25) / IPV6_BOUND_IF (125); binding source IP alone does not bypass TUN.
            level, option = (socket.IPPROTO_IP, 25) if family == socket.AF_INET else (socket.IPPROTO_IPV6, 125)
            sock.setsockopt(level, option, index)
            sock.setblocking(False)
            await loop.sock_connect(sock, address)
            return sock
        except OSError as exc:
            sock.close()
            last_error = exc
        except BaseException:
            sock.close()
            raise
    raise RuntimeError(f"校园网卡 {interface} 无法连接登录节点，请确认校园网已连接和认证") from last_error


class SlurmLoginTransport:
    """Multiplexed SSH transport to the Slurm login node."""

    def __init__(self, settings: SlurmSettings):
        self.settings = settings
        self.connection: asyncssh.SSHClientConnection | None = None
        self.lock = asyncio.Lock()
        self.slots = asyncio.Semaphore(4)

    async def connect(self) -> asyncssh.SSHClientConnection:
        async with self.lock:
            if self.connection is None or self.connection.is_closed():
                self.connection = None
                s = self.settings
                if not s.known_hosts.is_file():
                    raise RuntimeError("缺少集群主机信任记录（known_hosts），请先导入或核验登录节点公钥")
                if not s.private_key.is_file():
                    raise RuntimeError(f"缺少集群 SSH 私钥文件: {s.private_key}")
                bound_socket = None
                t0 = time.perf_counter()
                try:
                    if s.bind_interface:
                        bound_socket = await asyncio.wait_for(
                            open_bound_socket(s.host, s.port, s.bind_interface), s.timeout
                        )
                    self.connection = await asyncssh.connect(
                        s.host,
                        port=s.port,
                        sock=bound_socket,
                        username=s.username,
                        config=None,
                        agent_path=None,
                        client_keys=[str(s.private_key)],
                        passphrase=s.passphrase(),
                        known_hosts=str(s.known_hosts),
                        connect_timeout=s.timeout,
                        login_timeout=s.timeout,
                        keepalive_interval=15,
                        keepalive_count_max=3,
                    )
                except TimeoutError:
                    wire.log(WIRE_NODE, "error", f"connect {s.username}@{s.host}:{s.port} timeout")
                    raise RuntimeError(
                        "登录节点连接超时。请确认校园网认证或校园 VPN 已连接，再刷新重试。"
                    ) from None
                except Exception as exc:
                    wire.log(WIRE_NODE, "error", f"connect {s.username}@{s.host}:{s.port}: {exc}")
                    raise
                finally:
                    if bound_socket is not None and self.connection is None:
                        bound_socket.close()
                via = f" via {s.bind_interface}" if s.bind_interface else ""
                wire.log(
                    WIRE_NODE,
                    "auth",
                    f"connected {s.username}@{s.host}:{s.port}{via}",
                    (time.perf_counter() - t0) * 1000,
                )
            return self.connection

    async def run(self, argv: list[str], timeout: float = 20, quiet: bool = False) -> str:
        async with self.slots:
            connection = await self.connect()
            cmd = shlex.join(argv)
            t0 = time.perf_counter()
            result = await connection.run(cmd, timeout=timeout, check=False)
            ms = (time.perf_counter() - t0) * 1000
            if not quiet:
                wire.log(WIRE_NODE, "exec", cmd, ms, result.exit_status)
            if result.exit_status != 0:
                stderr = str(result.stderr or "").strip()[:1200]
                raise RuntimeError(f"{argv[0]} 退出码 {result.exit_status}: {stderr}")
            return str(result.stdout or "")

    async def read(self, path: str) -> str:
        async with self.slots:
            connection = await self.connect()
            t0 = time.perf_counter()
            async with connection.start_sftp_client() as sftp:
                async with sftp.open(path, "r") as stream:
                    content = await asyncio.wait_for(stream.read(), 15)
            wire.log(WIRE_NODE, "sftp", f"read {path}", (time.perf_counter() - t0) * 1000)
            return content

    async def write(self, path: str, content: str) -> None:
        async with self.slots:
            connection = await self.connect()
            t0 = time.perf_counter()
            async with connection.start_sftp_client() as sftp:
                temporary = path + ".upload"
                async with sftp.open(temporary, "w") as stream:
                    await asyncio.wait_for(stream.write(content), 20)
                await sftp.posix_rename(temporary, path)
            wire.log(WIRE_NODE, "sftp", f"write {path} ({len(content)} B)", (time.perf_counter() - t0) * 1000)

    async def reset_if_closed(self) -> None:
        async with self.lock:
            if self.connection is not None and self.connection.is_closed():
                self.connection = None

    async def close(self) -> None:
        async with self.lock:
            if self.connection is not None:
                self.connection.close()
                try:
                    await asyncio.wait_for(self.connection.wait_closed(), 3)
                except Exception:
                    pass
                self.connection = None
