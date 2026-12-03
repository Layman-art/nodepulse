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
from nodepulse.slurm import (
    CreateInstance,
    NoteBody,
    SlurmService,
    SlurmSettings,
    import_from_research_compute,
    open_service,
    unconfigured_overview,
)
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


class SlurmConfigRequest(BaseModel):
    host: str
    port: int = 22
    username: str
    private_key: str
    passphrase_file: str = ""
    known_hosts: str = "known_hosts"
    timeout: float = 15.0
    bind_interface: str = ""
    slurm_bin: str
    remote_root: str
    partitions: list[str] | str = []
    poll_seconds: float = 20.0


class SlurmImportRequest(BaseModel):
    source: str = ""
    include_history: bool = True


def create_app(inv: Inventory, port: int, interval: float = 1.0, demo: bool = False,
               allowed_hosts: set[str] | None = None) -> FastAPI:  # fmt: skip
    pool = Pool(inv)
    fleet = Fleet(inv, pool, interval=interval, demo=demo)
    store = JobStore()
    runner = JobRunner(inv, pool, store, fleet)
    token = load_token()
    hosts = allowed_hosts or {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
    tasks: list[asyncio.Task] = []
    slurm_ref: dict = {"svc": None, "mtime": 0.0}

    def slurm_payload() -> dict:
        svc = slurm_ref["svc"]
        return svc.overview() if svc is not None else unconfigured_overview()

    def publish_slurm() -> None:
        svc = slurm_ref["svc"]
        fleet.set_slurm_meta(svc.node_meta_map() if svc is not None else {})
        fleet._publish({"type": "slurm", "data": slurm_payload()})

    async def reload_slurm_service() -> SlurmService | None:
        old = slurm_ref["svc"]
        slurm_ref["svc"] = None
        pool.set_slurm_login(None)
        if old is not None:
            with contextlib.suppress(Exception):
                await old.transport.close()
            with contextlib.suppress(Exception):
                old.store.close()
        cfg_file = paths.slurm_config()
        slurm_ref["mtime"] = cfg_file.stat().st_mtime if cfg_file.is_file() else 0.0
        if demo:
            return None
        try:
            svc = open_service()
        except Exception:  # noqa: BLE001
            svc = None
        slurm_ref["svc"] = svc
        if svc is not None:
            pool.set_slurm_login(svc.transport)
            fleet.set_slurm_meta(svc.node_meta_map())
        else:
            fleet.set_slurm_meta({})
        return svc

    def require_slurm() -> SlurmService:
        svc = slurm_ref["svc"]
        if svc is None:
            raise HTTPException(400, "Slurm 集群尚未配置，请先在「集群算力」页面导入或配置登录节点")
        return svc

    async def slurm_watch():
        """Poll Slurm queue/cluster and pick up config or SQLite updates made via CLI/MCP."""
        cfg_file = paths.slurm_config()
        last_remote = 0.0
        last_sig: list[tuple] = []
        while True:
            if not demo:
                cur_mtime = cfg_file.stat().st_mtime if cfg_file.is_file() else 0.0
                if cur_mtime != slurm_ref["mtime"]:
                    await reload_slurm_service()
                    last_remote = 0.0
                    publish_slurm()

                svc = slurm_ref["svc"]
                if svc is not None:
                    sig = svc.store.signature()
                    sig_changed = sig != last_sig
                    if sig_changed:
                        last_sig = sig
                        if svc.sync_inventory(inv.path):
                            await reload_inventory()
                        publish_slurm()
                    due = 3.0 if svc.has_bootstrapping_instances() else svc.settings.poll_seconds
                    now_mono = time.monotonic()
                    if last_remote == 0.0 or sig_changed or (now_mono - last_remote) >= due:
                        last_remote = now_mono
                        with contextlib.suppress(Exception):
                            changed = await svc.refresh(inv.path)
                            if changed:
                                await reload_inventory()
                        last_sig = svc.store.signature()
                        publish_slurm()
            await asyncio.sleep(2)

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
        await reload_slurm_service()
        await fleet.start()
        tasks.extend([asyncio.create_task(job_watch()), asyncio.create_task(wire_pump()),
                      asyncio.create_task(inventory_watch()), asyncio.create_task(slurm_watch())])  # fmt: skip
        yield
        for t in tasks:
            t.cancel()
        await fleet.stop()
        await pool.close_all()
        svc = slurm_ref["svc"]
        if svc is not None:
            with contextlib.suppress(Exception):
                await svc.transport.close()
            with contextlib.suppress(Exception):
                svc.store.close()
            slurm_ref["svc"] = None

    app = FastAPI(title="NodePulse", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.fleet, app.state.runner, app.state.store, app.state.slurm_ref = fleet, runner, store, slurm_ref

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

    # ── Slurm cluster & persistent GPU instance API
    @app.get("/api/slurm/overview")
    async def slurm_overview():
        return slurm_payload()

    @app.post("/api/slurm/refresh")
    async def slurm_refresh():
        svc = require_slurm()
        changed = await svc.refresh(inv.path, wait=True)
        if changed:
            await reload_inventory()
        publish_slurm()
        return slurm_payload()

    @app.post("/api/slurm/cluster/refresh")
    async def slurm_cluster_refresh():
        svc = require_slurm()
        await svc.refresh_cluster()
        publish_slurm()
        return svc.cluster

    @app.post("/api/slurm/instances")
    async def slurm_create_instance(spec: CreateInstance, request: Request):
        if demo:
            raise HTTPException(400, "demo mode: start `nodepulse serve` without --demo to use Slurm")
        svc = require_slurm()
        req_id = request.headers.get("idempotency-key")
        if not req_id:
            raise HTTPException(400, "缺少申请编号 Idempotency-Key")
        try:
            item = await svc.create(spec, req_id)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        publish_slurm()
        return item

    @app.get("/api/slurm/instances/{identifier}")
    async def slurm_get_instance(identifier: str):
        svc = require_slurm()
        try:
            return svc.store.find(identifier)
        except KeyError as e:
            raise HTTPException(404, "实例不存在") from e

    @app.get("/api/slurm/instances/{identifier}/connection")
    async def slurm_instance_connection(identifier: str):
        svc = require_slurm()
        try:
            return svc.connection_info(identifier)
        except KeyError as e:
            raise HTTPException(404, "实例不存在") from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @app.post("/api/slurm/instances/{identifier}/diagnose")
    async def slurm_instance_diagnose(identifier: str):
        svc = require_slurm()
        try:
            res = await svc.diagnose(identifier, inv.path)
        except KeyError as e:
            raise HTTPException(404, "实例不存在") from e
        except RuntimeError as e:
            raise HTTPException(502, str(e)) from e
        if svc.sync_inventory(inv.path):
            await reload_inventory()
        publish_slurm()
        return res

    @app.patch("/api/slurm/instances/{identifier}/note")
    async def slurm_instance_note(identifier: str, body: NoteBody):
        svc = require_slurm()
        try:
            item = svc.set_note(identifier, body.note)
        except KeyError as e:
            raise HTTPException(404, "实例不存在") from e
        publish_slurm()
        return item

    @app.delete("/api/slurm/instances/{identifier}")
    async def slurm_destroy_instance(identifier: str):
        svc = require_slurm()
        try:
            item = await svc.destroy(identifier, inv.path)
        except KeyError as e:
            raise HTTPException(404, "实例不存在") from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except RuntimeError as e:
            raise HTTPException(502, str(e)) from e
        publish_slurm()
        return item

    @app.get("/api/slurm/config")
    async def slurm_get_config():
        svc = slurm_ref["svc"]
        if svc is None:
            return {"configured": False, "config": None}
        return {"configured": True, "config": svc.settings.to_public_dict()}

    @app.put("/api/slurm/config")
    async def slurm_put_config(req: SlurmConfigRequest):
        if demo:
            raise HTTPException(400, "demo mode: start `nodepulse serve` without --demo to configure Slurm")
        data = {
            "ssh": {
                "host": req.host,
                "port": req.port,
                "username": req.username,
                "private_key": req.private_key,
                "passphrase_file": req.passphrase_file or None,
                "known_hosts": req.known_hosts or "known_hosts",
                "timeout": req.timeout,
                "bind_interface": req.bind_interface or None,
            },
            "platform": {
                "slurm_bin": req.slurm_bin,
                "remote_root": req.remote_root,
                "partitions": req.partitions,
                "poll_seconds": req.poll_seconds,
            },
        }
        try:
            SlurmSettings.save_dict(data)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        svc = await reload_slurm_service()
        if svc is not None:
            with contextlib.suppress(Exception):
                if await svc.refresh(inv.path, force_cluster=True, wait=True):
                    await reload_inventory()
        publish_slurm()
        return slurm_payload()

    @app.post("/api/slurm/import")
    async def slurm_import(req: SlurmImportRequest):
        if demo:
            raise HTTPException(400, "demo mode: start `nodepulse serve` without --demo to import Slurm")
        src = Path(req.source.strip()) if req.source.strip() else (Path.home() / "Documents" / "ResearchCompute")
        try:
            result = import_from_research_compute(src, include_history=req.include_history)
        except (FileNotFoundError, ValueError) as e:
            raise HTTPException(400, str(e)) from e
        svc = await reload_slurm_service()
        if svc is not None:
            with contextlib.suppress(Exception):
                if await svc.refresh(inv.path, force_cluster=True, wait=True):
                    await reload_inventory()
        publish_slurm()
        return {**result, "overview": slurm_payload()}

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
                    "slurm": slurm_payload(),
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
