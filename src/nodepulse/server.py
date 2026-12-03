"""Local HTTP/WebSocket server for NodePulse.

Security model (NodePulse can manage and run commands on every node, so this matters):
  * binds 127.0.0.1 only
  * Host header must be localhost/127.0.0.1 (blocks DNS-rebinding)
  * every mutating request needs X-NodePulse-Token; the token is injected into the page
    served by this process, so other websites cannot read it (same-origin policy)
  * WebSocket checks Origin + token
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from nodepulse import __version__, paths, probes, providers
from nodepulse.bootstrap import connect_and_describe, ensure_key
from nodepulse.fleet import Fleet
from nodepulse.inventory import Inventory, Node
from nodepulse.jobs import JobRunner, JobStore
from nodepulse.transport import AuthError, Pool, TransportError, wire

WEB = Path(__file__).parent / "web"


def load_token() -> str:
    f = paths.token_file()
    if not f.exists():
        f.write_text(secrets.token_urlsafe(24))
        f.chmod(0o600)
    return f.read_text().strip()


class NodeRequest(BaseModel):
    name: str
    host: str
    port: int = 22
    user: str = ""
    kind: str = "ssh"
    jump: str = ""
    env_setup: str = ""
    workdir: str = ""
    tags: list[str] = []
    note: str = ""
    max_cpu_threads: int = 0
    min_free_ram_gb: float = 2.0
    max_gpu_temp: int = 90


class JobRequest(BaseModel):
    node: str = "auto"
    command: str
    gpus: str = "auto"
    workdir: str = ""
    sync: str = ""  # a folder on this Mac, uploaded before the job starts
    min_free_gb: float = 0.0
    min_free_ram_gb: float | None = None
    cpu_threads: int = 0
    safe: bool = True
    force: bool = False


def create_app(inv: Inventory, port: int, interval: float = 1.0, demo: bool = False,
               allowed_hosts: set[str] | None = None) -> FastAPI:  # fmt: skip
    pool = Pool(inv)
    fleet = Fleet(inv, pool, interval=interval, demo=demo)
    store = JobStore()
    runner = JobRunner(inv, pool, store, fleet)
    token = load_token()
    hosts = allowed_hosts or {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
    tasks: list[asyncio.Task] = []

    async def job_watch():
        """Poll SQLite + remote nodes so jobs started by AI agents (MCP/CLI) appear live in the UI."""
        seen: dict[str, tuple] = {
            j.id: (j.status, j.exit_code, j.finished, j.pid) for j in store.list(200)
        }
        while True:
            await asyncio.sleep(2)
            for job in store.list(200):
                if job.active and job.node in inv.nodes:
                    with contextlib.suppress(Exception):
                        job = await runner.refresh(job)
                sig = (job.status, job.exit_code, job.finished, job.pid)
                if seen.get(job.id) != sig:
                    seen[job.id] = sig
                    fleet._publish({"type": "job", "job": job.to_json()})

    async def wire_pump():
        last = wire.seq
        while True:
            await asyncio.sleep(0.5)
            if wire.seq != last:
                fleet._publish({"type": "wire", "entries": wire.tail(100, after=last)})
                last = wire.seq

    async def inventory_watch():
        """Pick up nodes added/changed/removed from the CLI, MCP or by hand-editing nodes.toml."""
        seen = inv.mtime()
        while True:
            await asyncio.sleep(2)
            if demo or inv.mtime() == seen:
                continue
            seen = inv.mtime()
            await reload_inventory()

    async def reload_inventory():
        old = dict(inv.nodes)
        inv.load()
        for name, node in list(inv.nodes.items()):
            prev = old.get(name)
            if prev is not None and prev.to_toml() == node.to_toml():
                inv.nodes[name] = prev  # unchanged: keep the live object, its sampler and SSH session
            else:
                await pool.drop(name)
                fleet.watch(node)
                fleet._publish({"type": "node", "node": fleet.states[name].header()})
        for name in old:
            if name not in inv.nodes:
                await fleet.unwatch(name)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        await fleet.start()
        tasks.extend([asyncio.create_task(job_watch()), asyncio.create_task(wire_pump()),
                      asyncio.create_task(inventory_watch())])  # fmt: skip
        yield
        for t in tasks:
            t.cancel()
        await fleet.stop()
        await pool.close_all()

    app = FastAPI(title="NodePulse", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.fleet, app.state.runner, app.state.store = fleet, runner, store

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.headers.get("host", "") not in hosts:
            return PlainTextResponse("bad host", status_code=421)
        req_token = request.headers.get("x-nodepulse-token") or request.headers.get("x-rigdeck-token")
        if request.method not in ("GET", "HEAD") and req_token != token:
            return PlainTextResponse("missing/invalid token", status_code=403)
        return await call_next(request)

    @app.get("/", response_class=HTMLResponse)
    async def index():
        html = (WEB / "index.html").read_text()
        return html.replace("__NODEPULSE_TOKEN__", token).replace("__NODEPULSE_VERSION__", __version__)

    app.mount("/static", StaticFiles(directory=WEB), name="static")

    @app.get("/api/state")
    async def state(history: int = 0):
        return fleet.snapshot(with_history=bool(history))

    @app.get("/api/wire")
    async def get_wire(after: int = 0):
        return wire.tail(400, after=after)

    @app.get("/api/probe/{os_name}", response_class=PlainTextResponse)
    async def probe(os_name: str):
        if os_name not in ("linux", "darwin", "windows"):
            raise HTTPException(404)
        return probes.probe_script(os_name, interval)

    @app.get("/api/jobs")
    async def list_jobs():
        return [j.to_json() for j in store.list(100)]

    @app.post("/api/jobs")
    async def submit(req: JobRequest):
        try:
            job = await runner.submit(
                req.node,
                req.command,
                gpus=req.gpus,
                workdir=req.workdir,
                sync=req.sync or None,
                min_free_gb=req.min_free_gb,
                min_free_ram_gb=req.min_free_ram_gb,
                cpu_threads=req.cpu_threads,
                safe=req.safe,
                force=req.force,
            )
        except (TransportError, ValueError, KeyError) as e:
            raise HTTPException(400, str(e)) from e
        fleet._publish({"type": "job", "job": job.to_json()})
        return job.to_json()

    @app.get("/api/jobs/{job_id}/log")
    async def job_log(job_id: str, offset: int = 0):
        try:
            job = store.get(job_id)
            data, nxt = await runner.read_log(job, offset)
        except KeyError as e:
            raise HTTPException(404, str(e)) from e
        except TransportError as e:
            raise HTTPException(502, str(e)) from e
        return JSONResponse(
            {"offset": nxt, "text": data.decode("utf-8", errors="replace"), "status": job.status}
        )

    @app.post("/api/jobs/{job_id}/kill")
    async def kill(job_id: str):
        try:
            job = await runner.kill(store.get(job_id))
        except KeyError as e:
            raise HTTPException(404, str(e)) from e
        except TransportError as e:
            raise HTTPException(502, str(e)) from e
        fleet._publish({"type": "job", "job": job.to_json()})
        return job.to_json()

    @app.get("/api/providers")
    async def list_providers():
        return providers.kinds()

    @app.get("/api/nodes")
    async def list_nodes():
        return [{"name": n.name, "address": n.address, **n.to_toml()} for n in inv.nodes.values()]

    @app.post("/api/nodes")
    async def add_node(req: NodeRequest):
        """Add a node and try key login. Passwords are never accepted here: if the key is not
        authorized yet, the response carries the public key and the bootstrap command."""
        if demo:
            raise HTTPException(400, "demo mode: start `nodepulse serve` without --demo to add real nodes")
        try:
            providers.factory_for(req.kind)
            node = Node(
                name=req.name,
                kind=req.kind,
                host=req.host,
                port=req.port,
                user=req.user,
                jump=req.jump,
                env_setup=req.env_setup,
                workdir=req.workdir,
                tags=req.tags,
                note=req.note,
                max_cpu_threads=req.max_cpu_threads,
                min_free_ram_gb=req.min_free_ram_gb,
                max_gpu_temp=req.max_gpu_temp,
            )
            fresh = Inventory(inv.path)
            fresh.add(node)
        except (ValueError, KeyError) as e:
            raise HTTPException(400, e.args[0] if e.args else str(e)) from e
        await reload_inventory()
        try:
            info = await connect_and_describe(pool, inv, req.name)
            return {"added": True, "connected": True, **info}
        except AuthError:
            return {
                "added": True,
                "connected": False,
                "needs_key": True,
                "public_key": ensure_key()[0],
                "bootstrap": f"nodepulse node bootstrap {req.name}",
            }
        except TransportError as e:
            return {"added": True, "connected": False, "error": str(e)}

    @app.delete("/api/nodes/{name}")
    async def remove_node(name: str):
        try:
            fresh = Inventory(inv.path)
            fresh.remove(name)
        except (ValueError, KeyError) as e:
            raise HTTPException(400, e.args[0] if e.args else str(e)) from e
        await reload_inventory()
        return {"removed": name}

    @app.post("/api/nodes/{name}/reconnect")
    async def reconnect(name: str):
        if name not in fleet.states:
            raise HTTPException(404)
        await pool.drop(name)
        fleet.watch(inv.get(name))
        return {"ok": True}

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        origin = sock.headers.get("origin", "")
        if sock.query_params.get("token") != token or (origin and origin.split("://", 1)[-1] not in hosts):
            await sock.close(code=4403)
            return
        await sock.accept()
        q = fleet.subscribe()
        try:
            await sock.send_json(
                {
                    "type": "hello",
                    "version": __version__,
                    "t": time.time(),
                    "state": fleet.snapshot(with_history=True),
                    "wire": wire.tail(150),
                    "jobs": [j.to_json() for j in store.list(50)],
                }
            )
            while True:
                msg = await q.get()
                await sock.send_json(msg)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            fleet.unsubscribe(q)

    return app
