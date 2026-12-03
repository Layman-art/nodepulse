"""NodePulse command line. Every listing command takes --json (stable, for scripts and AI agents)."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import shlex
import sys
import time

from nodepulse import __version__, paths, probes
from nodepulse.inventory import Inventory, Node
from nodepulse.transport import AuthError, Pool, TransportError

# ───────────────────────────────────────────────────────────── output helpers
_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def c(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _COLOR else text


def dim(t):
    return c(t, "2")


def ok(t):
    return c(t, "32")


def warn(t):
    return c(t, "33")


def bad(t):
    return c(t, "31")


def acc(t):
    return c(t, "36")


def human_bytes(n: float | None) -> str:
    if n is None:
        return "-"
    for unit in ("B", "K", "M", "G", "T"):
        if abs(n) < 1024 or unit == "T":
            return f"{n:.1f}{unit}" if unit not in ("B",) else f"{int(n)}B"
        n /= 1024
    return "-"


def bar(pct: float | None, width: int = 10) -> str:
    if pct is None:
        return dim("·" * width)
    filled = int(round(pct / 100 * width))
    color = "32" if pct < 60 else "33" if pct < 85 else "31"
    return c("█" * filled, color) + dim("░" * (width - filled))


def emit_json(obj) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


def table(rows: list[list[str]], header: list[str]) -> None:
    import re

    strip = re.compile(r"\033\[[0-9;]*m")
    widths = [max(len(strip.sub("", str(r[i]))) for r in [header, *rows]) for i in range(len(header))]
    print("  ".join(dim(h.ljust(w)) for h, w in zip(header, widths, strict=True)))
    for r in rows:
        print(
            "  ".join(str(v) + " " * (w - len(strip.sub("", str(v)))) for v, w in zip(r, widths, strict=True))
        )


def ask_password(target: str) -> str | None:
    if not sys.stdin.isatty():
        return None
    return getpass.getpass(f"  password for {target} (used once to install the key, never stored): ") or None


# ───────────────────────────────────────────────────────────── commands
async def cmd_init(a, inv: Inventory):
    from nodepulse.bootstrap import ensure_key

    pub, created = ensure_key()
    if not inv.path.exists():
        inv.save()
    print(f"{ok('●')} home        {paths.home()}")
    print(f"{ok('●')} inventory   {inv.path}  ({len(inv.nodes)} nodes)")
    print(f"{ok('●')} ssh key     {paths.private_key()}  {'(new)' if created else '(existing)'}")
    print(f"\n  public key — paste into cloud consoles / authorized_keys if needed:\n  {acc(pub)}\n")
    print(f"  next: {acc('nodepulse node add desk --host 192.168.1.20 --user you')}")


async def cmd_key_show(a, inv):
    from nodepulse.bootstrap import ensure_key

    pub, _ = ensure_key()
    if a.json:
        emit_json({"public_key": pub, "private_key_path": str(paths.private_key())})
    else:
        print(pub)


async def _describe(pool, inv, name, bootstrap: bool):
    from nodepulse.bootstrap import bootstrap as do_bootstrap
    from nodepulse.bootstrap import connect_and_describe

    if bootstrap:
        return await do_bootstrap(pool, inv, name, ask_password)
    return await connect_and_describe(pool, inv, name)


def _print_desc(info: dict):
    f = info["facts"]
    print(
        f"{ok('●')} {acc(info['node'])}  {f.get('hostname', '?')}  ·  {f.get('os', info['os'])}  ·  rtt {info['rtt_ms']:.1f} ms"
    )
    print(f"    cpu  {f.get('cpu', '?')}  ({f.get('threads', '?')} threads)")
    print(f"    mem  {human_bytes(f.get('mem_total'))}")
    for g in f.get("gpus", []):
        print(f"    gpu{g['index']} {g['name']}  {human_bytes(g['mem_total'])}  driver {g.get('driver', '')}")
    if f.get("agpu_cores"):
        print(f"    gpu  Apple GPU {f['agpu_cores']}-core (unified memory)")
    if f.get("wsl"):
        print(f"    {dim('running inside WSL2')}")
    if "key" in info:
        print(f"    key  {info['key']}")


async def cmd_node_add(a, inv: Inventory):
    if a.name in inv.nodes and not a.force:
        raise SystemExit(f"node '{a.name}' exists (use --force to overwrite)")
    node = Node(name=a.name, host=a.host, port=a.port, user=a.user or "", jump=a.jump or "", tags=a.tag or [],
                env_setup=a.env_setup or "", workdir=a.workdir or "", note=a.note or "")  # fmt: skip
    inv.add(node)
    if not a.json:
        print(f"{ok('+')} added {acc(a.name)} → {node.address}   ({inv.path})")
    if a.no_connect:
        if a.json:
            emit_json({"node": a.name, "added": True, "connected": False})
        return
    pool = Pool(inv)
    try:
        info = await _describe(pool, inv, a.name, bootstrap=True)
        if a.json:
            emit_json(info)
        else:
            _print_desc(info)
    except TransportError as e:
        if a.json:
            emit_json({"node": a.name, "added": True, "connected": False, "error": str(e)})
        else:
            print(f"{warn('!')} saved, but not reachable yet: {e}")
        return 2
    finally:
        await pool.close_all()


async def cmd_node_bootstrap(a, inv):
    pool = Pool(inv)
    try:
        info = await _describe(pool, inv, a.name, bootstrap=True)
        emit_json(info) if a.json else _print_desc(info)
    finally:
        await pool.close_all()


async def cmd_node_test(a, inv):
    pool = Pool(inv)
    names = [a.name] if a.name else [n.name for n in inv.enabled()]

    async def one(name):
        try:
            return await asyncio.wait_for(_describe(pool, inv, name, bootstrap=False), 45)
        except (TransportError, TimeoutError) as e:
            return {"node": name, "error": str(e) or "timeout"}

    try:
        results = await asyncio.gather(*(one(n) for n in names))
    finally:
        await pool.close_all()
    if a.json:
        emit_json(results)
        return
    for r in results:
        if "error" in r:
            print(f"{bad('●')} {acc(r['node'])}  {r['error']}")
        else:
            _print_desc(r)
    return 0 if all("error" not in r for r in results) else 2


async def cmd_node_ls(a, inv: Inventory):
    if a.json:
        emit_json([{"name": n.name, **n.to_toml(), "address": n.address} for n in inv.nodes.values()])
        return
    rows = [[acc(n.name), n.kind, n.address, n.os or dim("?"), ",".join(n.tags), "" if n.enabled else warn("disabled")]
            for n in inv.nodes.values()]  # fmt: skip
    table(rows, ["NODE", "KIND", "ADDRESS", "OS", "TAGS", ""])


async def cmd_node_rm(a, inv: Inventory):
    inv.remove(a.name)
    print(f"{ok('-')} removed {a.name}")


async def cmd_node_set(a, inv: Inventory):
    node = inv.get(a.name)
    for kv in a.pairs:
        k, _, v = kv.partition("=")
        if k not in Node.__dataclass_fields__ or k == "name":
            raise SystemExit(
                f"unknown field '{k}'. fields: {', '.join(f for f in Node.__dataclass_fields__ if f != 'name')}"
            )
        cur = getattr(node, k)
        if isinstance(cur, bool):
            val = v.lower() in ("1", "true", "yes", "on")
        elif isinstance(cur, int):
            val = int(v)
        elif isinstance(cur, float):
            val = float(v)
        elif isinstance(cur, list):
            val = [x for x in v.split(",") if x]
        else:
            val = v
        setattr(node, k, val)
    inv.save()
    print(f"{ok('●')} {a.name}: " + ", ".join(a.pairs))


async def sample_once(pool: Pool, inv: Inventory, name: str, timeout: float = 25) -> dict:
    """Connect, run the probe until a complete frame with CPU numbers arrives, disconnect."""
    from nodepulse.fleet import ensure_os, gather_facts

    t = pool.transport(name)
    os_name = await ensure_os(t, inv)
    facts = await gather_facts(t, os_name)
    mc, fa = (
        probes.MetricsComputer(os_name, agpu_name=f"{facts.get('cpu', 'Apple')} GPU"),
        probes.FrameAssembler(),
    )
    stream = await t.stream(probes.probe_command(os_name, 0.5), label=f"probe:{os_name} (one-shot)")
    snap = None
    try:
        async with asyncio.timeout(timeout):
            async for line in stream:
                fr = fa.feed(line)
                if fr is not None:
                    snap = mc.compute(fr, time.monotonic())
                    if snap.get("cpu") is not None:
                        break
    finally:
        await stream.close()
    rtt = (await t.run("echo nodepulse", quiet=True)).ms
    return {"node": name, "os": os_name, "facts": facts, "metrics": snap, "rtt_ms": round(rtt, 2)}


async def cmd_status(a, inv: Inventory):
    pool = Pool(inv)
    names = [a.node] if a.node else [n.name for n in inv.enabled()]

    async def one(n):
        try:
            return await sample_once(pool, inv, n)
        except (TransportError, TimeoutError, OSError) as e:
            return {"node": n, "error": str(e) or "timeout"}

    try:
        res = await asyncio.gather(*(one(n) for n in names))
    finally:
        await pool.close_all()
    if a.json:
        emit_json(res)
        return
    rows = []
    for r in res:
        if "error" in r:
            rows.append([bad("●") + " " + acc(r["node"]), dim("down"), "", "", r["error"][:60], ""])
            continue
        m = r["metrics"] or {}
        cpu = (m.get("cpu") or {}).get("total")
        mem = m.get("mem") or {}
        mem_pct = 100 * mem["used"] / mem["total"] if mem.get("total") else None
        gpus = m.get("gpus") or []
        gtxt = " ".join(
            f"{bar(g.get('util'), 6)} {g.get('util') or 0:>3.0f}%"
            + (f" {human_bytes(g['mem_used'])}/{human_bytes(g['mem_total'])}" if g.get("mem_total") else "")
            + (f" {g['temp']:.0f}°C" if g.get("temp") is not None else "")
            for g in gpus
        ) or dim("no gpu")
        rows.append([
            ok("●") + " " + acc(r["node"]), r["os"],
            f"{bar(cpu)} {cpu or 0:5.1f}%", f"{bar(mem_pct)} {human_bytes(mem.get('used'))}/{human_bytes(mem.get('total'))}",
            gtxt, f"{r['rtt_ms']:.1f}ms",
        ])  # fmt: skip
    table(rows, ["NODE", "OS", "CPU", "MEM", "GPU", "RTT"])


def _runner(inv):
    from nodepulse.jobs import JobRunner, JobStore

    pool = Pool(inv)
    return pool, JobRunner(inv, pool, JobStore())


async def cmd_run(a, inv: Inventory):
    cmd = a.cmd[1:] if a.cmd and a.cmd[0] == "--" else a.cmd
    if not cmd:
        raise SystemExit("usage: nodepulse run [--node N|auto] [--gpus auto|0,1|none] -- <command>")
    command = cmd[0] if len(cmd) == 1 else shlex.join(cmd)
    pool, runner = _runner(inv)
    try:
        job = await runner.submit(
            a.node,
            command,
            gpus=a.gpus,
            workdir=a.workdir or "",
            sync=a.sync,
            min_free_gb=a.min_free_gb,
            excludes=set(a.exclude or []),
            min_free_ram_gb=a.min_free_ram_gb,
            cpu_threads=a.cpu_threads,
            safe=not a.unsafe,
            force=a.force,
        )
        if a.json and not a.follow:
            emit_json(job.to_json())
            return
        print(
            f"{ok('▶')} job {acc(job.id)} on {acc(job.node)}  pid {job.pid}  gpus {job.gpus or 'cpu'}  cwd {job.workdir or '~'}"
        )
        if a.follow:
            return await _follow(runner, job)
    finally:
        await pool.close_all()


async def _follow(runner, job) -> int:
    offset = 0
    while True:
        data, offset = await runner.read_log(job, offset)
        if data:
            sys.stdout.write(data.decode("utf-8", errors="replace"))
            sys.stdout.flush()
        if not job.active and not data:
            break
        if not data:
            job = await runner.refresh(job)
            await asyncio.sleep(1)
    color = ok if job.status == "done" else bad
    print(f"\n{color('■')} job {job.id} {job.status} (exit {job.exit_code})")
    return 0 if job.status == "done" else 1


async def cmd_jobs(a, inv):
    pool, runner = _runner(inv)
    try:
        jobs = runner.store.list(a.limit)
        for j in jobs:
            if j.active and j.node in inv.nodes:
                try:
                    await runner.refresh(j)
                except TransportError:
                    pass
    finally:
        await pool.close_all()
    if a.json:
        emit_json([j.to_json() for j in jobs])
        return
    colors = {"running": acc, "done": ok, "failed": bad, "killed": warn, "lost": warn, "pending": dim}
    rows = [[acc(j.id), j.node, colors.get(j.status, str)(j.status), "" if j.exit_code is None else str(j.exit_code),
             j.gpus or "cpu", time.strftime("%m-%d %H:%M", time.localtime(j.created)), j.command[:60]] for j in jobs]  # fmt: skip
    table(rows, ["JOB", "NODE", "STATUS", "EXIT", "RES", "CREATED", "COMMAND"])


async def cmd_pull(a, inv):
    pool, runner = _runner(inv)
    try:
        job = runner.store.get(a.job)
        out, files, nbytes = await runner.pull(job, a.path or "", a.to)
    finally:
        await pool.close_all()
    if a.json:
        emit_json({"job": job.id, "dest": str(out), "files": files, "bytes": nbytes})
    else:
        print(f"{ok('⇩')} job {acc(job.id)} → {out}  ({files} files, {human_bytes(nbytes)})")


async def cmd_sweep(a, inv):
    from nodepulse.sweep import read_commands, run_sweep

    text = sys.stdin.read() if a.file == "-" else open(os.path.expanduser(a.file), encoding="utf-8").read()
    commands = read_commands(text)
    if not commands:
        raise SystemExit("no commands in the file (one per line, '#' for comments)")
    pool, runner = _runner(inv)
    events = []

    def on_event(kind, info):
        events.append({"event": kind, **info})
        if a.json:
            print(json.dumps({"event": kind, **info}, ensure_ascii=False), flush=True)
            return
        if kind == "slots":
            print(
                f"{ok('●')} {len(info['slots'])} slots: {', '.join(info['slots'])}   {len(commands)} commands"
            )
        elif kind == "start":
            print(
                f"{acc('▶')} [{info['index']:>3}] {info['slot']:<12} job {info['job']}  {dim(info['command'][:70])}"
            )
        elif kind == "end":
            color = ok if info["status"] == "done" else bad
            print(
                f"{color('■')} {info['slot']:<12} job {info['job']} {info['status']}   {info['finished']}/{info['total']}"
            )
        elif kind in ("slot-dead", "warn"):
            print(f"{warn('!')} {info['slot']}: {info['error']}")
        elif kind == "summary":
            print(f"{ok('Σ')} {info['ok']}/{info['total']} succeeded in {info['seconds']} s.  "
                  f"Pull results: {acc('nodepulse pull <job> [path]')}")  # fmt: skip

    try:
        done = await run_sweep(runner, commands, sync=a.sync, nodes=a.nodes.split(",") if a.nodes else None,
                               min_free_gb=a.min_free_gb, use_mac=a.use_mac, on_event=on_event)  # fmt: skip
    finally:
        await pool.close_all()
    return 0 if all(j.status == "done" for j in done) else 1


async def cmd_logs(a, inv):
    pool, runner = _runner(inv)
    try:
        job = runner.store.get(a.job)
        if a.follow:
            return await _follow(runner, job)
        offset = 0
        while True:
            data, offset = await runner.read_log(job, offset)
            if not data:
                break
            sys.stdout.write(data.decode("utf-8", errors="replace"))
    finally:
        await pool.close_all()


async def cmd_kill(a, inv):
    pool, runner = _runner(inv)
    try:
        job = await runner.kill(runner.store.get(a.job))
        print(f"{warn('■')} job {job.id} killed")
    finally:
        await pool.close_all()


async def cmd_probe_show(a, inv):
    print(probes.probe_script(a.os, a.interval))


# ───────────────────────────────────────────────────────────── slurm commands
def _require_slurm_service():
    from nodepulse.slurm import open_service

    svc = open_service()
    if svc is None:
        raise SystemExit(
            "Slurm 集群尚未配置。运行 `nodepulse slurm import /Users/apple/Documents/ResearchCompute` 导入配置。"
        )
    return svc


async def cmd_slurm_import(a, inv):
    from pathlib import Path

    from nodepulse.slurm import import_from_research_compute

    src = Path(a.source).expanduser() if a.source else (Path.home() / "Documents" / "ResearchCompute")
    res = import_from_research_compute(src, include_history=not a.no_history)
    if a.json:
        emit_json(res)
        return
    cfg = res["config"]
    print(f"{ok('●')} imported Slurm config → {res['dest']}")
    print(f"    login      {cfg['username']}@{cfg['host']}:{cfg['port']}" + (f" via {cfg['bind_interface']}" if cfg.get("bind_interface") else ""))
    print(f"    partitions {', '.join(cfg.get('partitions') or []) or '-'}")
    print(f"    history    {res['instances_imported']} instances imported")


async def cmd_slurm_status(a, inv):
    from nodepulse.slurm import is_active_instance, open_service, unconfigured_overview

    svc = open_service()
    if svc is None:
        if a.json:
            emit_json(unconfigured_overview())
        else:
            print(f"{warn('!')} Slurm 尚未配置。运行 `nodepulse slurm import` 导入 ResearchCompute 配置。")
        return
    try:
        await svc.refresh(wait=True)
        items = svc.store.all()
        active = [i for i in items if is_active_instance(i)]
        out = {
            "configured": True,
            "config": svc.settings.to_public_dict(),
            "platform": svc.platform,
            "active_count": len(active),
            "total_count": len(items),
            "mounted_nodes": [i["nodepulse_node"] for i in active if i.get("nodepulse_node")],
        }
        if a.json:
            emit_json(out)
            return
        conn_st = svc.platform.get("connection")
        dot = ok("●") if conn_st == "connected" else bad("●")
        cfg = out["config"]
        print(f"{dot} slurm login  {cfg['username']}@{cfg['host']}:{cfg['port']}  ({conn_st})")
        if svc.platform.get("error"):
            print(f"    error      {bad(svc.platform['error'])}")
        print(f"    instances  {len(active)} active / {len(items)} total")
        if out["mounted_nodes"]:
            print(f"    mounted    {', '.join(acc(n) for n in out['mounted_nodes'])}")
    finally:
        await svc.transport.close()
        svc.store.close()


async def cmd_slurm_cluster(a, inv):
    svc = _require_slurm_service()
    try:
        data = await svc.refresh_cluster()
        if a.json:
            emit_json(data)
            return
        if data.get("error"):
            print(f"{bad('✖')} {data['error']}", file=sys.stderr)
            return 2
        prows = [
            [
                acc(p["name"]),
                ", ".join(p.get("gpu_models") or ["—"]),
                f"{p['healthy_nodes']}/{p['nodes']}",
                str(p["idle_nodes"]),
                f"{int(p['gpu_remaining'])}/{int(p['gpu_total'])}",
                f"{int(p['cpu_remaining'])}/{int(p['cpu_total'])}",
                p.get("state") or "-",
            ]
            for p in data.get("partitions") or []
        ]
        if prows:
            table(prows, ["PARTITION", "GPU MODEL", "HEALTHY", "IDLE", "GPU FREE", "CPU FREE", "STATE"])
    finally:
        await svc.transport.close()
        svc.store.close()


async def cmd_slurm_ls(a, inv):
    from nodepulse.slurm import is_active_instance

    svc = _require_slurm_service()
    try:
        if not a.no_refresh:
            await svc.refresh(wait=True)
        items = svc.store.all()
        if not a.all:
            items = [i for i in items if is_active_instance(i)]
        if a.json:
            emit_json(items)
            return
        if not items:
            print(dim("没有 Slurm 实例（使用 --all 查看历史记录）"))
            return
        rows = []
        for i in items:
            req = i.get("request") or {}
            sch = i.get("scheduler") or {}
            acc_st = (i.get("access") or {}).get("state") or "-"
            st = sch.get("state") or i.get("submission") or "-"
            st_c = ok(st) if st == "RUNNING" else warn(st) if st == "PENDING" else dim(st)
            rows.append(
                [
                    acc(i["id"][:8]),
                    i.get("job_id") or "-",
                    i.get("name", ""),
                    st_c,
                    sch.get("node") or "-",
                    f"{req.get('cpus', 0)}C/{req.get('gpus', 0)}G/{req.get('memory', '')}",
                    sch.get("time_left") or "-",
                    acc_st,
                    i.get("nodepulse_node") or "-",
                ]
            )
        table(rows, ["ID", "JOB", "NAME", "STATE", "NODE", "SPEC", "LEFT", "SSH", "DEVICE"])
    finally:
        await svc.transport.close()
        svc.store.close()


async def cmd_slurm_create(a, inv):
    import uuid

    from nodepulse.slurm import CreateInstance

    svc = _require_slurm_service()
    try:
        req_id = a.request_id or str(uuid.uuid4())
        spec = CreateInstance(
            name=a.name,
            partition=a.partition,
            cpus=a.cpus,
            memory=a.memory,
            gpus=a.gpus,
            walltime=a.walltime,
            node=a.node or None,
        )
        if not a.json:
            print(f"{dim('request_id')} {req_id}", flush=True)
        item = await svc.create(spec, req_id)
        if a.wait > 0 and item.get("job_id"):
            item = await svc.wait_until_ready(item["id"], timeout=float(a.wait))
        else:
            await svc.refresh(wait=True)
            item = svc.store.get(item["id"])
        if a.json:
            emit_json(item)
            return
        st = (item.get("scheduler") or {}).get("state") or item.get("submission")
        print(f"{ok('●')} instance {acc(item['id'][:8])}  job {item.get('job_id') or '-'}  state {st}")
        if item.get("nodepulse_node"):
            print(f"    device   {acc(item['nodepulse_node'])}  (已同步至 NodePulse 设备总览)")
        if item.get("error"):
            print(f"    error    {bad(item['error'])}")
    finally:
        await svc.transport.close()
        svc.store.close()


async def cmd_slurm_connection(a, inv):
    svc = _require_slurm_service()
    try:
        info = svc.connection_info(a.id)
        if a.json:
            emit_json(info)
            return
        print(f"{ok('●')} {info['command']}")
        print(f"    host        {info['host']}:{info['port']}")
        print(f"    fingerprint {info['fingerprint']}")
        if info.get("nodepulse_node"):
            print(f"    device      {acc(info['nodepulse_node'])}")
    finally:
        await svc.transport.close()
        svc.store.close()


async def cmd_slurm_diagnose(a, inv):
    svc = _require_slurm_service()
    try:
        res = await svc.diagnose(a.id)
        emit_json(res)
    finally:
        await svc.transport.close()
        svc.store.close()


async def cmd_slurm_destroy(a, inv):
    svc = _require_slurm_service()
    try:
        item = await svc.destroy(a.id)
        if a.json:
            emit_json(item)
            return
        print(f"{warn('■')} destroy requested for {acc(item['id'][:8])} (job {item.get('job_id')})")
    finally:
        await svc.transport.close()
        svc.store.close()


async def cmd_slurm_note(a, inv):
    svc = _require_slurm_service()
    try:
        item = svc.set_note(a.id, a.text)
        if a.json:
            emit_json(item)
            return
        print(f"{ok('●')} updated note for {acc(item['id'][:8])}")
    finally:
        await svc.transport.close()
        svc.store.close()


def cmd_serve(a, inv: Inventory):
    import tempfile

    import uvicorn

    from nodepulse.server import create_app

    if a.demo:
        from nodepulse.demo import demo_nodes

        inv = Inventory(path=__import__("pathlib").Path(tempfile.mkdtemp()) / "demo-nodes.toml")
        for n in demo_nodes():
            inv.nodes[n.name] = n
    app = create_app(inv, a.port, interval=a.interval, demo=a.demo)
    url = f"http://127.0.0.1:{a.port}/"
    print(f"{ok('●')} NodePulse {__version__} → {acc(url)}{'   ' + warn('[DEMO DATA]') if a.demo else ''}")
    if a.open:
        import webbrowser

        webbrowser.open(url)
    uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")


def cmd_app(a, inv):
    from nodepulse.desktop import run_app

    return run_app(a.port, a.interval)


def cmd_mcp(a, inv):
    from nodepulse.mcp_server import main as mcp_main

    mcp_main()


# ───────────────────────────────────────────────────────────── parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="nodepulse", description="Agentless SSH compute fleet + real-time overview.")
    p.add_argument("--version", action="version", version=f"nodepulse {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    def jflag(sp):
        sp.add_argument("--json", action="store_true", help="machine-readable output")
        return sp

    sub.add_parser("init", help="create ~/.nodepulse and the dedicated SSH key").set_defaults(fn=cmd_init)

    k = sub.add_parser("key", help="ssh key").add_subparsers(dest="sub", required=True)
    jflag(k.add_parser("show", help="print the public key")).set_defaults(fn=cmd_key_show)

    n = sub.add_parser("node", help="manage nodes").add_subparsers(dest="sub", required=True)
    na = jflag(n.add_parser("add", help="add a node and set up key login (asks password once)"))
    na.add_argument("name")
    na.add_argument("--host", required=True)
    na.add_argument("--port", type=int, default=22)
    na.add_argument("--user")
    na.add_argument("--jump", help="hop through another node (ProxyJump)")
    na.add_argument("--tag", action="append")
    na.add_argument("--env-setup", help='shell line run before each job, e.g. "conda activate torch"')
    na.add_argument("--workdir", help="default job directory on the node")
    na.add_argument("--note")
    na.add_argument("--no-connect", action="store_true", help="only write the inventory entry")
    na.add_argument("--force", action="store_true")
    na.set_defaults(fn=cmd_node_add)
    nb = jflag(n.add_parser("bootstrap", help="(re)install the key on an existing node"))
    nb.add_argument("name")
    nb.set_defaults(fn=cmd_node_bootstrap)
    nt = jflag(n.add_parser("test", help="connect and describe (all nodes if no name)"))
    nt.add_argument("name", nargs="?")
    nt.set_defaults(fn=cmd_node_test)
    jflag(n.add_parser("ls", help="list nodes")).set_defaults(fn=cmd_node_ls)
    nr = n.add_parser("rm", help="remove a node")
    nr.add_argument("name")
    nr.set_defaults(fn=cmd_node_rm)
    ns = n.add_parser("set", help="edit fields: nodepulse node set desk max_cpu_threads=16 min_free_ram_gb=4")
    ns.add_argument("name")
    ns.add_argument("pairs", nargs="+")
    ns.set_defaults(fn=cmd_node_set)

    st = jflag(sub.add_parser("status", help="one-shot CPU/GPU/MEM snapshot of every node"))
    st.add_argument("--node")
    st.set_defaults(fn=cmd_status)

    r = jflag(sub.add_parser("run", help="run a command on a node (detached; host crash-safe by default)"))
    r.add_argument(
        "--node", default="auto",
        help="node name, or 'auto' = least-loaded GPU (or healthiest idle CPU node when --gpus none)",
    )
    r.add_argument("--gpus", default="auto", help="'auto' | '0' | '0,1' | 'none' → CUDA_VISIBLE_DEVICES")
    r.add_argument("--sync", help="upload this local directory first and run inside it")
    r.add_argument("--exclude", action="append", help="extra names to skip when syncing")
    r.add_argument("--workdir")
    r.add_argument("--min-free-gb", type=float, default=0.0, help="only GPUs with this much free VRAM")
    r.add_argument("--min-free-ram-gb", type=float, default=None, help="override host free-RAM safety guard (GB)")
    r.add_argument("--cpu-threads", type=int, default=0, help="explicit CPU thread cap (0 = auto safe headroom)")
    r.add_argument("--unsafe", action="store_true", help="disable nice/oom_score_adj/thread headroom guards")
    r.add_argument("--force", action="store_true", help="skip pre-flight host RAM and thermal safety checks")
    r.add_argument("-f", "--follow", action="store_true", help="stream the log until the job ends")
    r.add_argument("cmd", nargs=argparse.REMAINDER)
    r.set_defaults(fn=cmd_run)

    j = jflag(sub.add_parser("jobs", help="list jobs"))
    j.add_argument("--limit", type=int, default=20)
    j.set_defaults(fn=cmd_jobs)
    sw = jflag(sub.add_parser("sweep", help="fan a list of commands out over every GPU in the fleet"))
    sw.add_argument("file", help="text file, one command per line ('-' = stdin). {i} → line index")
    sw.add_argument("--sync", help="upload this local directory to each node once, run inside it")
    sw.add_argument("--nodes", help="comma-separated subset of nodes (default: all)")
    sw.add_argument("--use-mac", action="store_true", help="also use this Mac (MPS / CPU) as a slot")
    sw.add_argument("--min-free-gb", type=float, default=0.0, help="skip GPUs with less free VRAM")
    sw.set_defaults(fn=cmd_sweep)
    pl = jflag(sub.add_parser("pull", help="copy a job's results (and log) back to this Mac"))
    pl.add_argument("job")
    pl.add_argument("path", nargs="?", help="file/dir relative to the job's working dir (default: all of it)")
    pl.add_argument("--to", help="destination (default: ./nodepulse-results/<job>)")
    pl.set_defaults(fn=cmd_pull)

    lg = sub.add_parser("logs", help="print a job log")
    lg.add_argument("job")
    lg.add_argument("-f", "--follow", action="store_true")
    lg.set_defaults(fn=cmd_logs)
    kl = sub.add_parser("kill", help="kill a job (whole process tree)")
    kl.add_argument("job")
    kl.set_defaults(fn=cmd_kill)

    pr = sub.add_parser("probe", help="inspect the probe scripts").add_subparsers(dest="sub", required=True)
    ps = pr.add_parser("show", help="print exactly what runs on a node")
    ps.add_argument("os", choices=["linux", "darwin", "windows"])
    ps.add_argument("--interval", type=float, default=1.0)
    ps.set_defaults(fn=cmd_probe_show)

    sl = sub.add_parser("slurm", help="manage Slurm cluster & persistent GPU instances").add_subparsers(
        dest="sub", required=True
    )
    s_imp = jflag(sl.add_parser("import", help="import config, keys & history from ResearchCompute"))
    s_imp.add_argument("source", nargs="?", help="ResearchCompute directory (default: ~/Documents/ResearchCompute)")
    s_imp.add_argument("--no-history", action="store_true", help="skip importing historical instance records")
    s_imp.set_defaults(fn=cmd_slurm_import)
    jflag(sl.add_parser("status", help="check Slurm login connection and active instances")).set_defaults(
        fn=cmd_slurm_status
    )
    jflag(sl.add_parser("cluster", help="inspect Slurm partitions and free GPUs/CPUs")).set_defaults(
        fn=cmd_slurm_cluster
    )
    s_ls = jflag(sl.add_parser("ls", help="list Slurm instances and sync running ones to Overview"))
    s_ls.add_argument("--all", action="store_true", help="include finished/cancelled historical instances")
    s_ls.add_argument("--no-refresh", action="store_true", help="read local DB without querying squeue")
    s_ls.set_defaults(fn=cmd_slurm_ls)
    s_cr = jflag(sl.add_parser("create", help="request a persistent Slurm GPU/CPU instance"))
    s_cr.add_argument("--name", required=True)
    s_cr.add_argument("--partition", required=True)
    s_cr.add_argument("--cpus", type=int, default=4)
    s_cr.add_argument("--memory", default="8G")
    s_cr.add_argument("--gpus", type=int, default=1)
    s_cr.add_argument("--walltime", default="04:00:00", help="HH:MM:SS or D-HH:MM:SS (00:00:00 = unlimited)")
    s_cr.add_argument("--node", help="optional target compute node")
    s_cr.add_argument("--request-id", help="reuse UUID when reconciling/retrying an uncertain submission")
    s_cr.add_argument("--wait", type=int, default=30, help="seconds to wait for RUNNING + SSH ready (0 = return immediately)")
    s_cr.set_defaults(fn=cmd_slurm_create)
    s_cn = jflag(sl.add_parser("connection", help="print SSH connection command for a running instance"))
    s_cn.add_argument("id", help="instance ID (or prefix), job ID, or mounted device name")
    s_cn.set_defaults(fn=cmd_slurm_connection)
    s_dg = jflag(sl.add_parser("diagnose", help="refresh scheduler & SSH access status for an instance"))
    s_dg.add_argument("id")
    s_dg.set_defaults(fn=cmd_slurm_diagnose)
    s_rm = jflag(sl.add_parser("destroy", help="explicitly cancel (scancel) a Slurm instance"))
    s_rm.add_argument("id")
    s_rm.set_defaults(fn=cmd_slurm_destroy)
    s_nt = jflag(sl.add_parser("note", help="update an instance's note"))
    s_nt.add_argument("id")
    s_nt.add_argument("text")
    s_nt.set_defaults(fn=cmd_slurm_note)

    sv = sub.add_parser("serve", help="start the NodePulse dashboard on 127.0.0.1")
    sv.add_argument("--port", type=int, default=7310)
    sv.add_argument("--interval", type=float, default=1.0, help="sampling period in seconds")
    sv.add_argument("--demo", action="store_true", help="synthetic nodes, for previewing the dashboard")
    sv.add_argument("--open", action="store_true", help="open the browser")
    sv.set_defaults(fn=cmd_serve)

    ap = sub.add_parser("app", help="open NodePulse in a native Mac window (starts the server if needed)")
    ap.add_argument("--port", type=int, default=7310)
    ap.add_argument("--interval", type=float, default=1.0)
    ap.set_defaults(fn=cmd_app)

    sub.add_parser("mcp", help="run as an MCP server (stdio) so AI agents can drive the fleet").set_defaults(
        fn=cmd_mcp
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    inv = Inventory()
    fn = args.fn
    try:
        if asyncio.iscoroutinefunction(fn):
            rc = asyncio.run(fn(args, inv))
        else:
            rc = fn(args, inv)
    except KeyboardInterrupt:
        return 130
    except (KeyError, ValueError, FileNotFoundError, RuntimeError, AuthError, TransportError) as e:
        msg = e.args[0] if isinstance(e, KeyError) and e.args else str(e)
        if getattr(args, "json", False):
            emit_json({"error": msg})
        else:
            print(f"{bad('✖')} {msg}", file=sys.stderr)
        return 2
    return rc or 0
