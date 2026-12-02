"""MCP server: lets Claude (Claude Code / Claude Desktop) drive the fleet.

    claude mcp add rigdeck -- /path/to/rigdeck/.venv/bin/rigdeck mcp

Typical use: "connect the rented box at region-7.example.com:41022 as root" → Claude calls
add_node; if the key is not authorized yet, the tool returns the public key and exact
instructions. Passwords NEVER go through MCP — the human runs
`rigdeck node bootstrap <name>` in a terminal, or pastes the key into the provider console.
"""

from __future__ import annotations

import asyncio
import contextlib

from rigdeck.bootstrap import connect_and_describe, ensure_key
from rigdeck.inventory import Inventory, Node
from rigdeck.jobs import JobRunner, JobStore
from rigdeck.transport import AuthError, Pool, TransportError

try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server  # type: ignore[no-redef]

INSTRUCTIONS = """rigdeck controls a personal compute fleet over SSH from the user's Mac.
Workflow: list_nodes / fleet_status to see machines and live CPU/GPU/memory; add_node to
connect a new machine (cloud GPU boxes often use a custom port and user 'root'); run_job to
start a detached command (node='auto' picks the least-loaded NVIDIA GPU; sync uploads a
local folder first); job_status / job_log to follow; pull_results to copy outputs back.
Never ask the user for passwords in chat: if add_node reports the key is not authorized, show
the returned public key and tell the user to either paste it into the provider's SSH-key
settings or run `rigdeck node bootstrap <name>` in their own terminal."""

mcp = _Server("rigdeck", instructions=INSTRUCTIONS)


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
    """List configured nodes (name, address, os, tags, env_setup)."""
    inv = Inventory()
    return [{"name": n.name, "address": n.address, **n.to_toml()} for n in inv.nodes.values()]


@mcp.tool()
async def fleet_status(node: str = "") -> list[dict]:
    """One-shot live snapshot (CPU %, memory, per-GPU util/VRAM/temp/power) of one node or all."""
    from rigdeck.cli import sample_once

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
                f"Or the user runs in their own terminal: rigdeck node bootstrap {name}   (asks the password once, locally).",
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
    """rigdeck's dedicated SSH public key (for authorized_keys / cloud console)."""
    return ensure_key()[0]


@mcp.tool()
async def run_job(command: str, node: str = "auto", gpus: str = "auto", sync: str = "", workdir: str = "",
                  min_free_gb: float = 0.0) -> dict:  # fmt: skip
    """Start a detached job. node='auto' → least-loaded NVIDIA GPU fleet-wide. gpus: 'auto' | '0' | '0,1' | 'none'.
    sync: local folder on the Mac to upload first (job runs inside it). Returns the job record (id, node, gpus, pid)."""
    async with _ctx() as (_, _p, runner):
        job = await runner.submit(
            node, command, gpus=gpus, workdir=workdir, sync=sync or None, min_free_gb=min_free_gb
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


def main():
    mcp.run()
