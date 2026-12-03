"""Transports: how a command reaches a node.

Two implementations share one tiny interface — `run()` for request/response and
`stream()` for long-lived commands (probe loops, log tails):

    LocalTransport   /bin/sh on the controller itself
    SSHTransport     asyncssh, one multiplexed connection per node, optional jump host

Every command that leaves this process is recorded on the WIRE (see `wire`), and the
dashboard shows it. Nothing is hidden: no agents, no daemons, no binaries uploaded.
"""

from __future__ import annotations

import asyncio
import base64
import os
import signal
import time
import warnings
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass

warnings.filterwarnings("ignore", message=".*DSA.*")  # noisy cryptography warning inside asyncssh
import asyncssh  # noqa: E402

from nodepulse import paths, providers  # noqa: E402
from nodepulse.inventory import Inventory, Node  # noqa: E402


# ───────────────────────────────────────────────────────────── wire log (transparency)
@dataclass
class WireEntry:
    seq: int
    ts: float
    node: str
    kind: str  # exec | stream | sftp | auth | hostkey | error
    text: str
    ms: float | None = None
    status: int | None = None


class Wire:
    def __init__(self, maxlen: int = 400):
        self.entries: deque[WireEntry] = deque(maxlen=maxlen)
        self.seq = 0

    def log(self, node: str, kind: str, text: str, ms: float | None = None, status: int | None = None):
        self.seq += 1
        self.entries.append(WireEntry(self.seq, time.time(), node, kind, _shorten(text), ms, status))

    def tail(self, n: int = 200, after: int = 0) -> list[dict]:
        return [e.__dict__ for e in list(self.entries)[-n:] if e.seq > after]


wire = Wire()


def _shorten(text: str, limit: int = 240) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ───────────────────────────────────────────────────────────── PowerShell helper
def powershell(script: str, label: str = "") -> str:
    """Wrap a PowerShell script as `powershell -EncodedCommand`.

    Works whether the Windows OpenSSH default shell is cmd.exe or PowerShell, and
    sidesteps every quoting problem. The wire log shows `label` instead of base64.
    """
    enc = base64.b64encode(script.encode("utf-16-le")).decode()
    cmd = f"powershell -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand {enc}"
    return cmd if not label else f"{cmd} #{label}"


def _display(cmd: str) -> str:
    if "-EncodedCommand" in cmd:
        label = cmd.split(" #", 1)[1] if " #" in cmd else "script"
        return f"powershell -EncodedCommand <{label}>"
    return cmd


def _strip_label(cmd: str) -> str:
    if "-EncodedCommand" in cmd and " #" in cmd:
        return cmd.split(" #", 1)[0]
    return cmd


# ───────────────────────────────────────────────────────────── results & streams
@dataclass
class Result:
    status: int | None
    stdout: str
    stderr: str
    ms: float

    @property
    def ok(self) -> bool:
        return self.status == 0


class Stream:
    """A running remote/local command whose stdout we consume line by line."""

    def __init__(self, lines: AsyncIterator[str], closer):
        self._lines = lines
        self._closer = closer

    def __aiter__(self):
        return self._lines

    async def close(self):
        try:
            await self._closer()
        except Exception:
            pass


class TransportError(RuntimeError):
    pass


class AuthError(TransportError):
    """The server is reachable but rejected our credentials."""


# ───────────────────────────────────────────────────────────── local
class LocalTransport:
    def __init__(self, node: Node):
        self.node = node

    async def run(self, cmd: str, timeout: float = 30, quiet: bool = False, label: str = "") -> Result:
        t0 = time.perf_counter()
        proc = await asyncio.create_subprocess_shell(
            cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except TimeoutError:
            _killpg(proc.pid)
            await proc.wait()
            raise TransportError(f"local command timed out after {timeout}s") from None
        except asyncio.CancelledError:
            _killpg(proc.pid)  # shutting down: reap the child before the loop goes away
            await asyncio.shield(proc.wait())
            raise
        ms = (time.perf_counter() - t0) * 1000
        if not quiet:
            wire.log(self.node.name, "exec", label or cmd, ms, proc.returncode)
        return Result(proc.returncode, out.decode(errors="replace"), err.decode(errors="replace"), ms)

    async def stream(self, cmd: str, label: str = "") -> Stream:
        proc = await asyncio.create_subprocess_shell(
            cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, start_new_session=True
        )
        wire.log(self.node.name, "stream", label or cmd)

        async def lines():
            assert proc.stdout
            async for raw in proc.stdout:
                yield raw.decode(errors="replace").rstrip("\r\n")

        async def closer():
            _killpg(proc.pid)
            await proc.wait()

        return Stream(lines(), closer)

    async def put_file(self, data: bytes, remote_path: str) -> None:
        p = os.path.expanduser(remote_path)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)

    async def close(self):
        pass


def _killpg(pid: int):
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass


# ───────────────────────────────────────────────────────────── host key pinning (TOFU)
def _known_pattern(host: str, port: int) -> str:
    return host if port == 22 else f"[{host}]:{port}"


def pinned_key(host: str, port: int) -> str | None:
    pat = _known_pattern(host, port)
    for line in paths.known_hosts().read_text().splitlines():
        parts = line.split()
        if len(parts) >= 3 and pat in parts[0].split(","):
            return f"{parts[1]} {parts[2]}"
    return None


async def pin_host_key(node: Node, tunnel=None) -> tuple[str, bool]:
    """accept-new semantics: pin unknown hosts, never silently accept a CHANGED key.

    Returns (fingerprint, newly_pinned).
    """
    try:
        key = await asyncio.wait_for(
            asyncssh.get_server_host_key(node.host, node.port, tunnel=tunnel, config=None), 15
        )
    except (OSError, asyncssh.Error, TimeoutError) as e:
        wire.log(node.name, "error", f"connect {node.address}: {e or 'timeout'}")
        raise TransportError(f"{node.name}: cannot reach {node.address}: {e or 'timeout'}") from e
    if key is None:
        raise TransportError(f"{node.name}: server did not present a host key")
    line = key.export_public_key("openssh").decode().split()
    current = f"{line[0]} {line[1]}"
    fp = key.get_fingerprint("sha256")
    existing = pinned_key(node.host, node.port)
    if existing is None:
        with paths.known_hosts().open("a") as f:
            f.write(f"{_known_pattern(node.host, node.port)} {current}\n")
        wire.log(node.name, "hostkey", f"pinned {line[0]} {fp}")
        return fp, True
    if existing != current:
        raise TransportError(
            f"{node.name}: HOST KEY CHANGED for {node.host}:{node.port} (now {fp}). "
            f"If you reinstalled that machine, delete its line from {paths.known_hosts()} and retry."
        )
    return fp, False


# ───────────────────────────────────────────────────────────── ssh
class SSHTransport:
    def __init__(self, node: Node, pool: Pool, password: str | None = None):
        self.node = node
        self.pool = pool
        self.password = password
        self._conn: asyncssh.SSHClientConnection | None = None
        self._lock = asyncio.Lock()

    async def _connect_slurm_instance(self) -> asyncssh.SSHClientConnection:
        from nodepulse.slurm.store import SlurmStore

        login_t = self.pool.slurm_login()
        s = login_t.settings
        store = SlurmStore()
        try:
            item = store.get(self.node.slurm_instance)
        except KeyError as e:
            raise TransportError(f"{self.node.name}: Slurm 实例记录不存在") from e
        finally:
            store.close()
        ep = (item.get("access") or {}).get("endpoint") or {}
        pub = ep.get("public_key")
        if not pub:
            raise TransportError(f"{self.node.name}: 尚未取得 Slurm 实例主机公钥")
        trust = asyncssh.import_known_hosts(f"[{self.node.host}]:{self.node.port} {pub}\n")
        t0 = time.perf_counter()
        try:
            tunnel = await login_t.connect()
            self._conn = await asyncssh.connect(
                self.node.host,
                self.node.port,
                username=s.username,
                client_keys=[str(s.private_key)],
                passphrase=s.passphrase(),
                known_hosts=trust,
                tunnel=tunnel,
                config=None,
                agent_path=None,
                keepalive_interval=15,
                keepalive_count_max=3,
                connect_timeout=s.timeout,
                login_timeout=s.timeout,
            )
        except (OSError, asyncssh.Error, RuntimeError) as e:
            await login_t.reset_if_closed()
            wire.log(self.node.name, "error", f"connect {self.node.address}: {e}")
            raise TransportError(f"{self.node.name}: cannot connect to {self.node.address}: {e}") from e
        wire.log(
            self.node.name,
            "auth",
            f"connected {self.node.address} [slurm]",
            (time.perf_counter() - t0) * 1000,
        )
        return self._conn

    async def connection(self) -> asyncssh.SSHClientConnection:
        async with self._lock:
            if self._conn is not None and not self._conn.is_closed():
                return self._conn
            if self.node.slurm_instance:
                return await self._connect_slurm_instance()
            tunnel = None
            if self.node.jump:
                jump_t = self.pool.transport(self.node.jump)
                if not isinstance(jump_t, SSHTransport):
                    raise TransportError("jump host must be an ssh node")
                tunnel = await jump_t.connection()
            if pinned_key(self.node.host, self.node.port) is None:
                await pin_host_key(self.node, tunnel)
            key_path = paths.private_key()
            t0 = time.perf_counter()
            try:
                self._conn = await asyncssh.connect(
                    self.node.host,
                    self.node.port,
                    username=self.node.user or None,
                    client_keys=[str(key_path)] if key_path.exists() else None,
                    password=self.password,
                    known_hosts=str(paths.known_hosts()),
                    tunnel=tunnel,
                    config=None,  # deterministic: ignore ~/.ssh/config
                    agent_path=None,  # deterministic: ignore ssh-agent
                    keepalive_interval=15,
                    keepalive_count_max=3,
                    connect_timeout=10,
                )
            except asyncssh.PermissionDenied as e:
                wire.log(self.node.name, "auth", f"permission denied ({self.node.address})")
                raise AuthError(
                    f"{self.node.name}: key rejected. Run `nodepulse node bootstrap {self.node.name}` "
                    f"(asks the password once) or paste `nodepulse key show` into the server's authorized_keys."
                ) from e
            except (OSError, asyncssh.Error) as e:
                wire.log(self.node.name, "error", f"connect {self.node.address}: {e}")
                raise TransportError(f"{self.node.name}: cannot connect to {self.node.address}: {e}") from e
            how = "password" if self.password else "key"
            wire.log(
                self.node.name,
                "auth",
                f"connected {self.node.address} [{how}]",
                (time.perf_counter() - t0) * 1000,
            )
            return self._conn

    async def run(self, cmd: str, timeout: float = 30, quiet: bool = False, label: str = "") -> Result:
        conn = await self.connection()
        t0 = time.perf_counter()
        try:
            r = await conn.run(
                _strip_label(cmd), check=False, timeout=timeout, encoding="utf-8", errors="replace"
            )
        except asyncssh.TimeoutError:
            raise TransportError(f"{self.node.name}: command timed out after {timeout}s") from None
        except (OSError, asyncssh.Error) as e:
            raise TransportError(f"{self.node.name}: {e}") from e
        ms = (time.perf_counter() - t0) * 1000
        if not quiet:
            wire.log(self.node.name, "exec", label or _display(cmd), ms, r.exit_status)
        return Result(r.exit_status, str(r.stdout or ""), str(r.stderr or ""), ms)

    async def stream(self, cmd: str, label: str = "") -> Stream:
        conn = await self.connection()
        proc = await conn.create_process(
            _strip_label(cmd), encoding="utf-8", errors="replace", stderr=asyncssh.DEVNULL
        )
        wire.log(self.node.name, "stream", label or _display(cmd))

        async def lines():
            async for line in proc.stdout:
                yield line.rstrip("\r\n")

        async def closer():
            proc.close()  # closing the channel: the remote loop dies on its next write (SIGPIPE / IOException)

        return Stream(lines(), closer)

    async def put_file(self, data: bytes, remote_path: str) -> None:
        conn = await self.connection()
        async with conn.start_sftp_client() as sftp:
            rel = remote_path[2:] if remote_path.startswith("~/") else remote_path
            parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
            if parent:
                await sftp.makedirs(parent, exist_ok=True)
            async with sftp.open(rel, "wb") as f:
                await f.write(data)
        wire.log(self.node.name, "sftp", f"put {remote_path} ({len(data)} B)")

    async def close(self):
        if self._conn is not None:
            self._conn.close()
            try:
                await asyncio.wait_for(self._conn.wait_closed(), 3)
            except Exception:
                pass
            self._conn = None


Transport = LocalTransport | SSHTransport


class Pool:
    """One transport (and so one SSH connection) per node, shared by sampler, jobs and CLI."""

    def __init__(self, inventory: Inventory, slurm_login=None):
        self.inv = inventory
        self._t: dict[str, Transport] = {}
        self._slurm_login = slurm_login
        self._owns_slurm_login = False

    def set_slurm_login(self, slurm_login) -> None:
        self._slurm_login = slurm_login
        self._owns_slurm_login = False

    def slurm_login(self):
        if self._slurm_login is None:
            from nodepulse.slurm.config import SlurmSettings
            from nodepulse.slurm.transport import SlurmLoginTransport

            settings = SlurmSettings.load()
            if settings is None:
                raise TransportError("Slurm 集群尚未配置，无法连接 Slurm 实例")
            self._slurm_login = SlurmLoginTransport(settings)
            self._owns_slurm_login = True
        return self._slurm_login

    def transport(self, name: str, password: str | None = None) -> Transport:
        node = self.inv.get(name)
        t = self._t.get(name)
        if t is None or t.node is not node or password:
            if t is not None:
                asyncio.ensure_future(t.close())
            try:
                t = providers.factory_for(node.kind)(node, self, password)
            except KeyError as e:
                raise TransportError(str(e.args[0])) from None
            self._t[name] = t
        return t

    async def drop(self, name: str):
        t = self._t.pop(name, None)
        if t:
            await t.close()

    async def close_all(self):
        # close dependents first so jump hosts outlive the tunnels running through them
        order = sorted(self._t.values(), key=lambda t: 0 if (t.node.jump or t.node.slurm_instance) else 1)
        for t in order:
            await t.close()
        self._t.clear()
        if self._owns_slurm_login and self._slurm_login is not None:
            await self._slurm_login.close()
            self._slurm_login = None
            self._owns_slurm_login = False


# ───────────────────────────────────────────────────────────── built-in providers
providers.register("local", lambda node, pool, password: LocalTransport(node), "This Mac (the controller)")
providers.register("ssh", lambda node, pool, password: SSHTransport(node, pool, password),
                   "Any SSH host: Linux, WSL2, Windows OpenSSH, macOS, rented GPU boxes")  # fmt: skip
