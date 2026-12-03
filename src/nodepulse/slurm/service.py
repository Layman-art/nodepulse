"""Slurm instance lifecycle service and automatic NodePulse inventory bridge.

Preserves all ResearchCompute safety guarantees:
  * Intent is persisted to SQLite BEFORE calling sbatch; retries with the same request_id
    never double-submit, and uncertain submissions reconcile via squeue/sacct.
  * Destroy (scancel) is strictly explicit and verifies exact job identity (rc-<id>).
  * Closing NodePulse never cancels remote allocations.
  * Scheduler facts, SSH availability, and telemetry remain distinct.
  * Running instances with verified SSH endpoints are automatically synced into NodePulse's
    Inventory so they appear live on the Overview page with 1 Hz GPU/CPU/RAM telemetry and
    can run NodePulse jobs directly.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import shlex
import time
import uuid
from pathlib import Path

import asyncssh
from pydantic import BaseModel, Field, field_validator

from nodepulse import paths
from nodepulse.inventory import Inventory, Node
from nodepulse.slurm.cluster import (
    TERMINAL,
    is_active_instance,
    parse_nodes,
    parse_partitions,
    queue_rows,
)
from nodepulse.slurm.config import SlurmSettings
from nodepulse.slurm.store import SlurmStore, now
from nodepulse.slurm.transport import SlurmLoginTransport

ALLOCATION_SCRIPT = Path(__file__).parent / "allocation.sh"


class CreateInstance(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    partition: str = Field(pattern=r"^[A-Za-z0-9_.-]+$")
    cpus: int = Field(default=4, ge=1)
    memory: str = Field(default="8G", pattern=r"^[1-9][0-9]*[KMGTP]?$")
    gpus: int = Field(default=0, ge=0)
    walltime: str = Field(default="04:00:00", pattern=r"^(?:[0-9]+-)?[0-9]+:[0-5][0-9]:[0-5][0-9]$")
    node: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]+$")

    @field_validator("node", mode="before")
    @classmethod
    def empty_node_as_none(cls, value):
        if value is None:
            return None
        s = str(value).strip()
        return s or None

    @field_validator("name")
    @classmethod
    def no_control_characters(cls, value: str) -> str:
        if re.search(r"[\x00-\x1f\x7f]", value):
            raise ValueError("名称不能包含控制字符")
        return value.strip()


class NoteBody(BaseModel):
    note: str = Field(max_length=4000)


def render_script(settings: SlurmSettings, identifier: str, spec: CreateInstance) -> str:
    root = f"{settings.remote_root}/{identifier}"
    directives = [
        f"--job-name=rc-{identifier}",
        "--nodes=1",
        "--ntasks=1",
        f"--cpus-per-task={spec.cpus}",
        f"--mem={spec.memory}",
        f"--partition={spec.partition}",
        f"--time={spec.walltime}",
        "--no-requeue",
        f"--output={root}/allocation.log",
        f"--error={root}/allocation.err",
    ]
    if spec.gpus:
        directives.append(f"--gres=gpu:{spec.gpus}")
    if spec.node:
        directives.append(f"--nodelist={spec.node}")
    body = ALLOCATION_SCRIPT.read_text(encoding="utf-8").split("\n", 1)[1]
    body = body.replace("__JOB_ROOT__", shlex.quote(root)).replace("__INSTANCE_ID__", shlex.quote(identifier))
    return "#!/bin/bash\n" + "\n".join("#SBATCH " + x for x in directives) + "\n" + body


class SlurmRunner:
    def __init__(self, settings: SlurmSettings, transport: SlurmLoginTransport):
        self.settings = settings
        self.transport = transport

    async def command(self, name: str, *args: str, quiet: bool = False) -> str:
        return await self.transport.run([f"{self.settings.slurm_bin}/{name}", *args], quiet=quiet)

    async def queue(self) -> dict[str, dict]:
        return queue_rows(
            await self.command(
                "squeue",
                "-h",
                "-u",
                self.settings.username,
                "-o",
                "%i|%j|%T|%N|%M|%L|%R|%C|%m",
                quiet=True,
            )
        )

    async def accounting(self, identifier: str | None = None) -> list[dict]:
        args = [
            "-n",
            "-P",
            "-X",
            "-u",
            self.settings.username,
            "--starttime",
            "now-7days",
            "--format",
            "JobIDRaw,JobName%100,State,ExitCode",
        ]
        if identifier:
            args += ["-j", identifier]
        output = await self.command("sacct", *args, quiet=True)
        return [
            {"job_id": f[0], "job_name": f[1], "state": f[2].split()[0].split("+")[0], "exit_code": f[3]}
            for line in output.splitlines()
            if len(f := line.split("|")) >= 4
        ]

    async def submit(self, identifier: str, spec: CreateInstance) -> str:
        root = f"{self.settings.remote_root}/{identifier}"
        await self.transport.run(["mkdir", "-p", root])
        await self.transport.run(["chmod", "700", root])
        await self.transport.write(f"{root}/allocation.sh", render_script(self.settings, identifier, spec))
        output = await self.command("sbatch", "--parsable", f"{root}/allocation.sh")
        job = output.strip().split(";")[0]
        if not job.isdecimal():
            raise RuntimeError("无法确认 sbatch 返回的作业编号；请刷新核对，不要重新申请")
        return job

    async def destroy(self, job_id: str) -> None:
        # Caller MUST verify exact job identity before calling this method.
        await self.command("scancel", job_id)


def _sanitize_node_token(raw: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_.-]+", "-", raw.strip()).strip("-.")
    return clean or "node"


def _choose_node_name(item: dict, existing_nodes: dict[str, Node]) -> str:
    """Pick a stable, human-friendly NodePulse node ID for a running Slurm instance."""
    existing = item.get("nodepulse_node")
    if existing:
        owner = existing_nodes.get(existing)
        if owner is None or owner.slurm_instance == item["id"]:
            return existing
    host = (item.get("access", {}).get("endpoint") or {}).get("host") or (item.get("scheduler") or {}).get(
        "node"
    )
    short_host = _sanitize_node_token((host or "node").split(".")[0])
    job_id = _sanitize_node_token(str(item.get("job_id") or item["id"][:6]))
    candidates = [
        f"slurm-{short_host}"[:32],
        f"slurm-{short_host}-{job_id}"[:32],
        f"slurm-{job_id}-{item['id'][:4]}"[:32],
    ]
    for cand in candidates:
        owner = existing_nodes.get(cand)
        if owner is None or owner.slurm_instance == item["id"]:
            return cand
    return f"slurm-{item['id'][:12]}"


def _build_node_tags(item: dict) -> list[str]:
    req = item.get("request") or {}
    tags = ["slurm"]
    part = req.get("partition")
    if part:
        tags.append(str(part))
    gpus = req.get("gpus") or 0
    if gpus:
        tags.append(f"{gpus}GPU")
    return tags


class SlurmService:
    def __init__(self, settings: SlurmSettings, store: SlurmStore, transport: SlurmLoginTransport):
        self.settings = settings
        self.store = store
        self.transport = transport
        self.slurm = SlurmRunner(settings, transport)
        self.refresh_lock = asyncio.Lock()
        self.platform: dict = {"connection": "unknown", "updated_at": None, "error": None}
        self.cluster: dict = {"nodes": [], "partitions": [], "updated_at": None, "error": None}
        self.cluster_checked: float = 0.0

    def has_bootstrapping_instances(self) -> bool:
        """True when an active instance is still submitting, PENDING, or waiting for SSH endpoint."""
        for item in self.store.all():
            if not is_active_instance(item):
                continue
            if not item.get("job_id"):
                return True
            if item.get("destroy_requested_at"):
                return True
            st = (item.get("scheduler") or {}).get("state")
            if st != "RUNNING":
                return True
            if not (item.get("access") or {}).get("endpoint"):
                return True
        return False

    async def refresh_cluster(self) -> dict:
        try:
            nodes_text, partitions_text = await asyncio.gather(
                self.slurm.command("scontrol", "show", "nodes", "--oneliner", quiet=True),
                self.slurm.command("scontrol", "show", "partition", "--oneliner", quiet=True),
            )
            nodes = parse_nodes(nodes_text)
            self.cluster = {
                "nodes": nodes,
                "partitions": parse_partitions(partitions_text, nodes),
                "updated_at": now(),
                "error": None,
            }
            self.platform = {"connection": "connected", "updated_at": now(), "error": None}
        except Exception as exc:  # noqa: BLE001
            self.cluster["error"] = str(exc)
            if self.platform.get("connection") == "unknown":
                self.platform.update(connection="unavailable", error=str(exc))
        self.cluster_checked = time.monotonic()
        return self.cluster

    async def create(self, spec: CreateInstance, request_id: str | None = None) -> dict:
        identifier = str(uuid.UUID(request_id)) if request_id else str(uuid.uuid4())
        try:
            existing = self.store.get(identifier)
        except KeyError:
            existing = None
        if existing:
            if existing["request"] != spec.model_dump():
                raise ValueError("同一申请编号不能用于不同参数")
            return existing
        item = {
            "id": identifier,
            "name": spec.name,
            "request": spec.model_dump(),
            "created_at": now(),
            "job_id": None,
            "submission": "submitting",
            "scheduler": {},
            "access": {},
            "nodepulse_node": None,
            "note": "",
        }
        self.store.put(item)  # Intent survives timeout and app restart.
        try:
            job = await self.slurm.submit(identifier, spec)
            item = self.store.get(identifier)
            item.update(job_id=job, submission="accepted", error=None)
        except Exception as exc:  # noqa: BLE001
            item = self.store.get(identifier)
            item.update(submission="uncertain", error=str(exc))
        return self.store.put(item)

    async def refresh(
        self, inv_path: Path | None = None, *, force_cluster: bool = False, wait: bool = False
    ) -> bool:
        """Refresh queue, instances, endpoint metadata, and sync running instances to NodePulse Inventory.

        Returns True if NodePulse's nodes.toml changed.
        """
        if not wait and self.refresh_lock.locked():
            return False
        async with self.refresh_lock:
            try:
                queue = await self.slurm.queue()
                self.platform = {"connection": "connected", "updated_at": now(), "error": None}
            except Exception as exc:  # noqa: BLE001
                self.platform.update(connection="unavailable", error=str(exc))
                return False

            if force_cluster or time.monotonic() - self.cluster_checked >= 60:
                await self.refresh_cluster()

            all_items = self.store.all()
            unresolved = [i for i in all_items if not i.get("job_id")]
            accounting: list[dict] = []
            if unresolved:
                with contextlib.suppress(Exception):
                    accounting = await self.slurm.accounting()

            for old in all_items:
                identifier = old["id"]
                job = old.get("job_id")
                if not job:
                    matches = [
                        r for r in [*queue.values(), *accounting] if r["job_name"] == f"rc-{identifier}"
                    ]
                    ids = {r["job_id"] for r in matches}
                    if len(ids) == 1:
                        job = ids.pop()
                        item = self.store.get(identifier)
                        item.update(job_id=job, submission="accepted", error=None)
                        self.store.put(item)
                    else:
                        continue

                observed = queue.get(job)
                if observed and observed["job_name"] != f"rc-{identifier}":
                    observed = {"state": "IDENTITY_MISMATCH"}
                if not observed and old.get("scheduler", {}).get("state") not in TERMINAL:
                    with contextlib.suppress(Exception):
                        rows = await self.slurm.accounting(job)
                        observed = next(
                            (r for r in rows if r["job_id"] == job and r["job_name"] == f"rc-{identifier}"),
                            None,
                        )
                    observed = observed or {"state": "AWAITING_ACCOUNTING"}

                item = self.store.get(identifier)
                if observed:
                    item["scheduler"] = {**observed, "observed_at": now()}
                    self.store.put(item)

                if item.get("scheduler", {}).get("state") == "RUNNING":
                    access = item.get("access") or {}
                    if not access.get("endpoint") or access.get("state") != "connected":
                        await self.probe_access(identifier)

            return self.sync_inventory(inv_path)

    async def endpoint(self, item: dict) -> dict:
        base = f"{self.settings.remote_root}/{item['id']}"
        raw = (await self.transport.read(f"{base}/endpoint")).splitlines()
        if len(raw) != 4 or raw[0] != item["id"] or raw[1] != item["job_id"]:
            raise RuntimeError("实例接入信息与作业身份不一致")
        host, port = raw[2], int(raw[3])
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", host) or not 1 <= port <= 65535:
            raise RuntimeError("实例端点格式不正确")
        key = (await self.transport.read(f"{base}/host_key.pub")).strip()
        public_key = asyncssh.import_public_key(key)
        return {
            "host": host,
            "port": port,
            "public_key": key,
            "fingerprint": public_key.get_fingerprint(),
        }

    async def node_connection(self, endpoint: dict) -> asyncssh.SSHClientConnection:
        s = self.settings
        trust = asyncssh.import_known_hosts(
            f"[{endpoint['host']}]:{endpoint['port']} {endpoint['public_key']}\n"
        )
        return await asyncssh.connect(
            endpoint["host"],
            port=endpoint["port"],
            username=s.username,
            tunnel=await self.transport.connect(),
            config=None,
            agent_path=None,
            client_keys=[str(s.private_key)],
            passphrase=s.passphrase(),
            known_hosts=trust,
            connect_timeout=s.timeout,
            login_timeout=s.timeout,
        )

    async def probe_access(self, identifier: str) -> dict:
        """Read endpoint + host_key.pub from the login node and verify compute-node SSH handshake."""
        item = self.store.get(identifier)
        access = dict(item.get("access") or {})
        try:
            ep = await self.endpoint(item)
            access.update(endpoint=ep, metadata_at=now())
            conn = await self.node_connection(ep)
            try:
                access.update(state="connected", observed_at=now(), error=None)
            finally:
                conn.close()
                await conn.wait_closed()
        except Exception as exc:  # noqa: BLE001
            access.update(state="unavailable", error=str(exc), checked_at=now())
        item = self.store.get(identifier)
        item["access"] = access
        return self.store.put(item)

    async def wait_until_ready(
        self, identifier: str, inv_path: Path | None = None, *, timeout: float = 30.0
    ) -> dict:
        """Poll until the instance is RUNNING with SSH ready & synced to inventory, terminal, or timeout."""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            await self.refresh(inv_path, wait=True)
            item = self.store.get(identifier)
            st = (item.get("scheduler") or {}).get("state")
            ep = (item.get("access") or {}).get("endpoint")
            if st in TERMINAL:
                return item
            if st == "RUNNING" and ep and item.get("nodepulse_node"):
                return item
            if time.monotonic() >= deadline:
                return item
            await asyncio.sleep(min(2.0, max(0.2, deadline - time.monotonic())))

    def sync_inventory(self, inv_path: Path | None = None) -> bool:
        """Sync RUNNING instances with verified endpoints into NodePulse's nodes.toml.

        - Adds/updates a Node entry (`slurm_instance = <uuid>`) for each RUNNING instance with endpoint.
        - Removes `slurm_instance` Node entries ONLY when the instance is confirmed TERMINAL (or absent).
        - Never touches manually added nodes, and never drops nodes on temporary login-node disconnects.
        """
        fresh = Inventory(inv_path)
        changed = False

        items = self.store.all()
        by_id = {i["id"]: i for i in items}

        # 1. Add or update running instances that have verified SSH endpoints
        for item in items:
            st = (item.get("scheduler") or {}).get("state")
            ep = (item.get("access") or {}).get("endpoint")
            if st != "RUNNING" or not ep or not ep.get("host") or not ep.get("port"):
                continue

            node_name = _choose_node_name(item, fresh.nodes)
            if item.get("nodepulse_node") != node_name:
                item["nodepulse_node"] = node_name
                self.store.put(item)

            prev = fresh.nodes.get(node_name)
            tags = _build_node_tags(item)
            desired = Node(
                name=node_name,
                kind="ssh",
                host=ep["host"],
                port=int(ep["port"]),
                user=self.settings.username,
                tags=tags,
                env_setup=prev.env_setup if (prev and prev.slurm_instance == item["id"]) else "",
                workdir=prev.workdir if (prev and prev.slurm_instance == item["id"]) else "",
                os=prev.os if (prev and prev.slurm_instance == item["id"]) else "linux",
                enabled=prev.enabled if (prev and prev.slurm_instance == item["id"]) else True,
                note=item.get("name", ""),
                max_cpu_threads=prev.max_cpu_threads if (prev and prev.slurm_instance == item["id"]) else 0,
                min_free_ram_gb=prev.min_free_ram_gb if (prev and prev.slurm_instance == item["id"]) else 2.0,
                max_gpu_temp=prev.max_gpu_temp if (prev and prev.slurm_instance == item["id"]) else 90,
                slurm_instance=item["id"],
            )
            if prev is None or prev.to_toml() != desired.to_toml():
                fresh.nodes[node_name] = desired
                changed = True

        # 2. Remove ephemeral Slurm nodes whose instances are confirmed TERMINAL or gone
        for name, node in list(fresh.nodes.items()):
            if not node.slurm_instance:
                continue
            item = by_id.get(node.slurm_instance)
            if item is None or (item.get("scheduler") or {}).get("state") in TERMINAL:
                del fresh.nodes[name]
                changed = True

        if changed:
            fresh.save()
        return changed

    async def destroy(self, identifier: str, inv_path: Path | None = None) -> dict:
        item = self.store.find(identifier)
        real_id = item["id"]
        if not item.get("job_id"):
            raise ValueError("提交结果未确认，不能确定要销毁的作业；请先刷新核对")
        queue = await self.slurm.queue()
        row = queue.get(item["job_id"])
        if not row:
            raise ValueError("作业当前不在队列中，请刷新核对终态")
        if row["job_name"] != f"rc-{real_id}":
            raise ValueError("作业身份不匹配，已拒绝取消")
        await self.slurm.destroy(item["job_id"])
        item = self.store.get(real_id)
        item["destroy_requested_at"] = now()
        return self.store.put(item)

    async def diagnose(self, identifier: str, inv_path: Path | None = None) -> dict:
        item = self.store.find(identifier)
        real_id = item["id"]
        await self.refresh(inv_path, wait=True)
        item = self.store.get(real_id)
        if (item.get("scheduler") or {}).get("state") == "RUNNING":
            await self.probe_access(real_id)
            self.sync_inventory(inv_path)
            item = self.store.get(real_id)
        return {"platform": self.platform, "instance": item}

    def set_note(self, identifier: str, note: str) -> dict:
        item = self.store.find(identifier)
        item["note"] = note
        return self.store.put(item)

    def connection_info(self, identifier: str) -> dict:
        item = self.store.find(identifier)
        real_id = item["id"]
        if (item.get("scheduler") or {}).get("state") in TERMINAL:
            raise ValueError("实例已结束，连接信息已失效")
        endpoint = (item.get("access") or {}).get("endpoint")
        if not endpoint:
            raise ValueError("尚未取得可核验的实例连接信息")
        s = self.settings
        conf = s.base_dir

        def quote(p: Path) -> str:
            return '"' + Path(p).as_posix().replace('"', '\\"') + '"'

        keys: list[str] = []
        hosts: list[str] = []
        for instance in self.store.all():
            if (instance.get("scheduler") or {}).get("state") in TERMINAL:
                continue
            ep = (instance.get("access") or {}).get("endpoint")
            if not ep:
                continue
            keys.append(f"[{ep['host']}]:{ep['port']} {ep['public_key']}")
            hosts.append(
                f"Host rc-{instance['id']}\n"
                f"  HostName {ep['host']}\n"
                f"  Port {ep['port']}\n"
                "  ProxyJump rc-login\n"
                f"  UserKnownHostsFile {quote(conf / 'instance_known_hosts')}\n"
            )
        text = (
            f"Host *\n  User {s.username}\n  IdentityFile {quote(s.private_key)}\n"
            "  IdentitiesOnly yes\n  IdentityAgent none\n  StrictHostKeyChecking yes\n"
            "  GlobalKnownHostsFile none\n  ServerAliveInterval 15\n  ServerAliveCountMax 3\n"
            f"Host rc-login\n  HostName {s.host}\n  Port {s.port}\n"
            f"  UserKnownHostsFile {quote(s.known_hosts)}\n" + "\n".join(hosts)
        )
        for name, value in [("ssh_config", text), ("instance_known_hosts", "\n".join(keys) + "\n")]:
            temporary = conf / (name + ".tmp")
            temporary.write_text(value, encoding="utf-8")
            temporary.chmod(0o600)
            temporary.replace(conf / name)
        return {
            "id": real_id,
            "host": endpoint["host"],
            "port": endpoint["port"],
            "username": s.username,
            "identity_file": str(s.private_key),
            "fingerprint": endpoint["fingerprint"],
            "nodepulse_node": item.get("nodepulse_node"),
            "command": f'ssh -F "{conf / "ssh_config"}" rc-{real_id}',
            "note": "可直接使用此命令独立 SSH 登录（加密私钥会提示输入口令），或在 NodePulse 中直接运行任务。",
        }

    def overview(self) -> dict:
        return {
            "configured": True,
            "config": self.settings.to_public_dict(),
            "platform": self.platform,
            "instances": self.store.all(),
            "cluster": self.cluster,
        }

    def node_meta_map(self) -> dict[str, dict]:
        """Map instance_id -> concise metadata attached to NodePulse Overview node headers."""
        out: dict[str, dict] = {}
        for item in self.store.all():
            req = item.get("request") or {}
            sch = item.get("scheduler") or {}
            acc = item.get("access") or {}
            out[item["id"]] = {
                "id": item["id"],
                "name": item.get("name", ""),
                "job_id": item.get("job_id"),
                "partition": req.get("partition"),
                "cpus": req.get("cpus"),
                "gpus": req.get("gpus"),
                "memory": req.get("memory"),
                "walltime": req.get("walltime"),
                "state": sch.get("state"),
                "compute_node": sch.get("node"),
                "time_left": sch.get("time_left"),
                "elapsed": sch.get("elapsed"),
                "access_state": acc.get("state"),
                "destroy_requested_at": item.get("destroy_requested_at"),
                "nodepulse_node": item.get("nodepulse_node"),
            }
        return out


def unconfigured_overview() -> dict:
    return {
        "configured": False,
        "config": None,
        "platform": {"connection": "unconfigured", "updated_at": None, "error": None},
        "instances": [],
        "cluster": {"nodes": [], "partitions": [], "updated_at": None, "error": None},
        "default_import_path": str(Path.home() / "Documents" / "ResearchCompute"),
        "default_import_available": (
            Path.home() / "Documents" / "ResearchCompute" / "config" / "platform.toml"
        ).is_file(),
    }


def open_service(
    config_path: Path | None = None, db_path: Path | None = None
) -> SlurmService | None:
    """Create a SlurmService if ~/.nodepulse/slurm/platform.toml exists, else None."""
    settings = SlurmSettings.load(config_path)
    if settings is None:
        return None
    store = SlurmStore(db_path or paths.slurm_db())
    return SlurmService(settings, store, SlurmLoginTransport(settings))
