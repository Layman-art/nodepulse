"""MCP server: lets AI agents (Claude Code, Antigravity, etc.) safely drive the compute fleet.

    claude mcp add nodepulse -- /path/to/nodepulse/.venv/bin/nodepulse mcp

Typical use: the user tells the agent "train this model on whichever GPU is free" or "run this
preprocessing job on a free CPU machine" → the agent checks `fleet_status` and calls `run_job`.
Host crash-prevention safeguards (low CPU priority, Linux oom_score_adj, safe CPU thread headroom,
pre-flight host RAM & thermal guard) are enabled by default while letting GPUs run up to 100%.
"""

from __future__ import annotations

import asyncio
import contextlib

from nodepulse.bootstrap import connect_and_describe, ensure_key
from nodepulse.inventory import Inventory, Node
from nodepulse.jobs import JobRunner, JobStore
from nodepulse.slurm import CreateInstance, is_active_instance, open_service, unconfigured_overview
from nodepulse.transport import AuthError, Pool, TransportError

try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server  # type: ignore[no-redef]

INSTRUCTIONS = """NodePulse controls a personal compute fleet over SSH (and integrated Slurm HPC clusters) from the user's Mac.
Workflow:
1. Call fleet_status first to inspect live GPU, VRAM, CPU, and free host RAM on every device.
2. Slurm cluster instances (integrated ResearchCompute capability):
   - Call slurm_cluster to inspect available partitions, GPU models, and free GPUs/CPUs on the Slurm cluster.
   - Call slurm_create_instance to request a persistent Slurm GPU/CPU placeholder instance (use walltime='00:00:00' for unlimited if the partition allows it). It persists intent first for idempotency; never blindly resubmit with a new request_id after a timeout — call slurm_instances to reconcile first.
   - Once RUNNING and SSH is ready, NodePulse automatically mounts the instance into the device inventory (`nodepulse_node`), so its live GPU metrics appear on the NodePulse home page AND you can immediately run jobs on it via `run_job(node=nodepulse_node, ...)` or fetch its SSH command via `slurm_connection`.
   - Call slurm_destroy_instance only when the user explicitly wants to release the Slurm allocation.
3. Call run_job to start a detached job:
   - GPU tasks: node='auto', gpus='auto' (picks the least-loaded healthy NVIDIA GPU; GPUs may run up to 100%).
   - CPU-only tasks: node='auto', gpus='none' (picks the healthiest device with low CPU load and free RAM).
   - sync uploads a local Mac folder incrementally before running inside it.
4. Host crash-prevention is ON by default (safe=True): jobs run with low CPU scheduling priority
   (nice/BelowNormal), Linux oom_score_adj=500, safe CPU thread headroom, and a pre-flight free-RAM
   check so remote desktops/laptops never freeze or crash, while GPUs still reach 100%.
5. Use job_status / job_log to follow progress, kill_job to stop a runaway job, and pull_results to copy outputs back.
6. Never ask the user for passwords in chat: if add_node reports the key is not authorized, show
   the returned public key and tell the user to either paste it into the provider's SSH-key
   settings or run `nodepulse node bootstrap <name>` in their own terminal."""

mcp = _Server("nodepulse", instructions=INSTRUCTIONS)


@contextlib.asynccontextmanager
async def _ctx():
    inv = Inventory()
    pool = Pool(inv)
    try:
        yield inv, pool, JobRunner(inv, pool, JobStore())
    finally:
        await pool.close_all()


@mcp.tool()
async def list_nodes() -> list[dict]:
    """List configured nodes (name, address, os, tags, env_setup, safety limits)."""
    inv = Inventory()
    return [{"name": n.name, "address": n.address, **n.to_toml()} for n in inv.nodes.values()]


@mcp.tool()
async def fleet_status(node: str = "") -> list[dict]:
    """One-shot live snapshot (CPU %, memory, per-GPU util/VRAM/temp/power) of one node or all."""
    from nodepulse.cli import sample_once

    async with _ctx() as (inv, pool, _):
        names = [node] if node else [n.name for n in inv.enabled()]

        async def one(n):
            try:
                r = await sample_once(pool, inv, n)
                r["facts"].pop("gpus", None)
                return r
            except (TransportError, TimeoutError, OSError) as e:
                return {"node": n, "error": str(e) or "timeout"}

        return list(await asyncio.gather(*(one(n) for n in names)))


@mcp.tool()
async def add_node(name: str, host: str, port: int = 22, user: str = "", jump: str = "", env_setup: str = "",
                   workdir: str = "", tags: list[str] | None = None, note: str = "") -> dict:  # fmt: skip
    """Add (or update) a node and try key login. `jump` = name of another node to hop through.
    `env_setup` = shell line run before each job (e.g. 'source /root/miniconda3/bin/activate').
    If the key is not yet authorized, returns needs_key=True with the public key to install."""
    inv = Inventory()
    inv.add(Node(name=name, host=host, port=port, user=user, jump=jump, env_setup=env_setup, workdir=workdir,
                 tags=tags or [], note=note))  # fmt: skip
    pub, _ = ensure_key()
    pool = Pool(inv)
    try:
        info = await connect_and_describe(pool, inv, name)
        return {"added": True, "connected": True, **info}
    except AuthError:
        return {
            "added": True, "connected": False, "needs_key": True, "public_key": pub,
            "next_steps": [
                "Paste public_key into the provider's SSH key settings (or the server's ~/.ssh/authorized_keys), then call test_node.",
                f"Or the user runs in their own terminal: nodepulse node bootstrap {name}   (asks the password once, locally).",
            ],
        }  # fmt: skip
    except TransportError as e:
        return {"added": True, "connected": False, "error": str(e)}
    finally:
        await pool.close_all()


@mcp.tool()
async def test_node(name: str) -> dict:
    """Connect to a node and describe it (OS, CPU, RAM, GPUs, round-trip time)."""
    async with _ctx() as (inv, pool, _):
        try:
            return await connect_and_describe(pool, inv, name)
        except TransportError as e:
            return {"node": name, "error": str(e)}


@mcp.tool()
async def remove_node(name: str) -> dict:
    """Remove a node from the inventory (does not touch the machine)."""
    Inventory().remove(name)
    return {"removed": name}


@mcp.tool()
async def public_key() -> str:
    """NodePulse's dedicated SSH public key (for authorized_keys / cloud console)."""
    return ensure_key()[0]


@mcp.tool()
async def run_job(
    command: str,
    node: str = "auto",
    gpus: str = "auto",
    sync: str = "",
    workdir: str = "",
    min_free_gb: float = 0.0,
    min_free_ram_gb: float | None = None,
    cpu_threads: int = 0,
    safe: bool = True,
) -> dict:
    """Start a detached job with host crash-prevention enabled by default (GPU may run up to 100%).
    node='auto' + gpus='auto' → least-loaded healthy NVIDIA GPU fleet-wide.
    node='auto' + gpus='none' → healthiest idle CPU node fleet-wide.
    sync: local folder on the Mac to upload first (job runs inside it). Returns job record."""
    async with _ctx() as (_, _p, runner):
        job = await runner.submit(
            node,
            command,
            gpus=gpus,
            workdir=workdir,
            sync=sync or None,
            min_free_gb=min_free_gb,
            min_free_ram_gb=min_free_ram_gb,
            cpu_threads=cpu_threads,
            safe=safe,
        )
        return job.to_json()


@mcp.tool()
async def list_jobs(limit: int = 20) -> list[dict]:
    """Recent jobs with refreshed status."""
    async with _ctx() as (inv, _, runner):
        jobs = runner.store.list(limit)
        for j in jobs:
            if j.active and j.node in inv.nodes:
                with contextlib.suppress(TransportError):
                    await runner.refresh(j)
        return [j.to_json() for j in jobs]


@mcp.tool()
async def job_status(job_id: str) -> dict:
    """Refresh and return one job (status: running | done | failed | killed | lost)."""
    async with _ctx() as (_, _p, runner):
        return (await runner.refresh(runner.store.get(job_id))).to_json()


@mcp.tool()
async def job_log(job_id: str, tail_bytes: int = 8000) -> str:
    """Last `tail_bytes` of a job's combined stdout/stderr."""
    async with _ctx() as (_, _p, runner):
        job = runner.store.get(job_id)
        data, off = b"", 0
        while True:
            chunk, off = await runner.read_log(job, off, 1 << 20)
            if not chunk:
                break
            data = (data + chunk)[-max(tail_bytes, 1) :]
        return data.decode("utf-8", errors="replace")


@mcp.tool()
async def kill_job(job_id: str) -> dict:
    """Terminate a job's whole process tree."""
    async with _ctx() as (_, _p, runner):
        return (await runner.kill(runner.store.get(job_id))).to_json()


@mcp.tool()
async def pull_results(job_id: str, path: str = "", dest: str = "") -> dict:
    """Copy `path` (relative to the job's working dir; default all of it) + the log back to the Mac."""
    async with _ctx() as (_, _p, runner):
        out, files, nbytes = await runner.pull(runner.store.get(job_id), path, dest or None)
        return {"dest": str(out), "files": files, "bytes": nbytes}


@contextlib.asynccontextmanager
async def _slurm_ctx():
    svc = open_service()
    if svc is None:
        raise RuntimeError(
            "Slurm 集群尚未配置。请在终端运行 `nodepulse slurm import /path/to/ResearchCompute` 或在 NodePulse「集群算力」页面配置。"
        )
    try:
        yield svc
    finally:
        await svc.transport.close()
        svc.store.close()


@mcp.tool()
async def slurm_status() -> dict:
    """Inspect Slurm cluster configuration, login-node connectivity, and active instances summary."""
    svc = open_service()
    if svc is None:
        return unconfigured_overview()
    try:
        await svc.refresh(wait=True)
        items = svc.store.all()
        active = [i for i in items if is_active_instance(i)]
        return {
            "configured": True,
            "config": svc.settings.to_public_dict(),
            "platform": svc.platform,
            "active_count": len(active),
            "total_count": len(items),
            "mounted_nodes": [i["nodepulse_node"] for i in active if i.get("nodepulse_node")],
        }
    finally:
        await svc.transport.close()
        svc.store.close()


@mcp.tool()
async def slurm_cluster() -> dict:
    """Query live Slurm partitions and compute nodes (GPU models, free/total GPUs, CPUs, RAM, node states)."""
    async with _slurm_ctx() as svc:
        return await svc.refresh_cluster()


@mcp.tool()
async def slurm_instances(active_only: bool = True, refresh: bool = True) -> list[dict]:
    """List Slurm placeholder instances (and sync any RUNNING instances into NodePulse's Overview inventory)."""
    async with _slurm_ctx() as svc:
        if refresh:
            await svc.refresh(wait=True)
        items = svc.store.all()
        return [i for i in items if is_active_instance(i)] if active_only else items


@mcp.tool()
async def slurm_create_instance(
    name: str,
    partition: str,
    cpus: int = 4,
    memory: str = "8G",
    gpus: int = 1,
    walltime: str = "04:00:00",
    node: str = "",
    request_id: str = "",
    wait_seconds: int = 30,
) -> dict:
    """Request a persistent Slurm GPU/CPU instance (walltime='00:00:00' for unlimited if allowed).

    Persists intent before sbatch for idempotency. If wait_seconds > 0, waits up to that many seconds for
    the allocation to enter RUNNING, start its private sshd, and auto-mount into NodePulse's device overview
    (returning `nodepulse_node` ready for `run_job` and `fleet_status`)."""
    spec = CreateInstance(
        name=name,
        partition=partition,
        cpus=cpus,
        memory=memory,
        gpus=gpus,
        walltime=walltime,
        node=node or None,
    )
    async with _slurm_ctx() as svc:
        item = await svc.create(spec, request_id or None)
        if wait_seconds > 0 and item.get("job_id"):
            item = await svc.wait_until_ready(item["id"], timeout=float(wait_seconds))
        else:
            with contextlib.suppress(Exception):
                await svc.refresh(wait=True)
                item = svc.store.get(item["id"])
        return item


@mcp.tool()
async def slurm_connection(instance_id: str) -> dict:
    """Get standalone SSH command (`ssh -F ...`), compute host/port/fingerprint, and linked `nodepulse_node`."""
    async with _slurm_ctx() as svc:
        return svc.connection_info(instance_id)


@mcp.tool()
async def slurm_diagnose(instance_id: str) -> dict:
    """Force refresh scheduler state, endpoint metadata, and SSH connectivity for a Slurm instance."""
    async with _slurm_ctx() as svc:
        return await svc.diagnose(instance_id)


@mcp.tool()
async def slurm_destroy_instance(instance_id: str) -> dict:
    """Explicitly cancel (`scancel`) a Slurm instance after verifying exact job identity."""
    async with _slurm_ctx() as svc:
        item = await svc.destroy(instance_id)
        with contextlib.suppress(Exception):
            await asyncio.sleep(1.0)
            await svc.refresh(wait=True)
            item = svc.store.get(item["id"])
        return item


@mcp.tool()
async def slurm_set_note(instance_id: str, note: str) -> dict:
    """Update the free-form note attached to a Slurm instance."""
    async with _slurm_ctx() as svc:
        return svc.set_note(instance_id, note)


def main():
    mcp.run()
