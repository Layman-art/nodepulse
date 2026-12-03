"""Jobs: run a command on a node, detached, with a durable on-node footprint and
built-in host crash-prevention safeguards.

On the node, every job is a small directory you can inspect by hand:

    ~/.nodepulse/jobs/<id>/run.sh | run.cmd   the exact script (safety guards, cd, env, CUDA_VISIBLE_DEVICES, command)
    ~/.nodepulse/jobs/<id>/log                stdout + stderr
    ~/.nodepulse/jobs/<id>/exit               exit code, written when it finishes
    ~/.nodepulse/jobs/<id>/pid                (unix) process-group leader

Host crash-prevention (enabled by default; GPUs are NEVER artificially util-capped and may run at 100%):
  * Low CPU scheduling priority (`renice -n 10` on Unix, `BelowNormal` via Win32_ProcessStartup on Windows)
    so the remote device's OS, desktop UI and SSH stay responsive even under full GPU load.
  * Linux `oom_score_adj=500` so if RAM runs dangerously low, the OOM killer cleanly terminates the
    remote job instead of crashing the system or desktop (100% CUDA-compatible, unlike `ulimit -v`).
  * Low best-effort I/O priority (`ionice -c 2 -n 7`) when available on Linux.
  * Safe default CPU thread cap (`OMP_NUM_THREADS`, `MKL_NUM_THREADS`, `OPENBLAS_NUM_THREADS`,
    `NUMEXPR_NUM_THREADS`, `TORCH_NUM_THREADS`) leaving cores free for the host OS.
  * Pre-flight host RAM & GPU thermal guard before dispatching jobs.

Jobs survive controller restarts and SSH drops:
  * unix    `set -m; nohup sh -c ... &`  → own process group, immune to SIGHUP
  * windows `Win32_Process.Create` (CIM) → outside the sshd job object, so it is not
            killed when the SSH session closes

The controller keeps a ledger in ~/.nodepulse/jobs.db (SQLite).
"""

from __future__ import annotations

import asyncio
import base64
import os
import secrets
import sqlite3
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from nodepulse import paths
from nodepulse.inventory import Inventory, Node
from nodepulse.probes import NV_QUERY, parse_nvidia
from nodepulse.transport import LocalTransport, Pool, Transport, TransportError, powershell, wire

GiB = 1024**3
DEFAULT_EXCLUDES = {".git", "__pycache__", ".venv", "venv", "node_modules", ".DS_Store", ".ipynb_checkpoints",
                    ".mypy_cache", ".pytest_cache", ".ruff_cache", "wandb"}  # fmt: skip
THREAD_ENV_VARS = (
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "TORCH_NUM_THREADS",
)


@dataclass
class Job:
    id: str
    node: str
    command: str
    os: str = ""
    workdir: str = ""
    gpus: str = ""  # CUDA_VISIBLE_DEVICES value, "" = not set (CPU / unified)
    pid: int | None = None
    status: str = "pending"  # pending | running | done | failed | killed | lost
    exit_code: int | None = None
    created: float = 0.0
    started: float | None = None
    finished: float | None = None
    note: str = ""

    @property
    def active(self) -> bool:
        return self.status in ("pending", "running")

    def to_json(self) -> dict:
        return asdict(self)


class JobStore:
    COLS = list(Job.__dataclass_fields__)

    def __init__(self, path: Path | None = None):
        self.db = sqlite3.connect(path or paths.jobs_db(), check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, node TEXT, command TEXT, os TEXT, workdir TEXT,"
            " gpus TEXT, pid INTEGER, status TEXT, exit_code INTEGER, created REAL, started REAL, finished REAL, note TEXT)"
        )
        self.db.commit()

    def save(self, job: Job) -> None:
        q = f"INSERT OR REPLACE INTO jobs ({','.join(self.COLS)}) VALUES ({','.join('?' * len(self.COLS))})"
        self.db.execute(q, [getattr(job, c) for c in self.COLS])
        self.db.commit()

    def get(self, job_id: str) -> Job:
        rows = self.db.execute(
            f"SELECT {','.join(self.COLS)} FROM jobs WHERE id LIKE ?", (job_id + "%",)
        ).fetchall()
        if not rows:
            raise KeyError(f"no job '{job_id}'")
        if len(rows) > 1:
            raise KeyError(f"job id prefix '{job_id}' is ambiguous")
        return Job(*rows[0])

    def list(self, limit: int = 50) -> list[Job]:
        rows = self.db.execute(
            f"SELECT {','.join(self.COLS)} FROM jobs ORDER BY created DESC LIMIT ?", (limit,)
        )
        return [Job(*r) for r in rows.fetchall()]


# ───────────────────────────────────────────────────────────── host safety & placement
def safe_cpu_threads(total_threads: int | None, override: int = 0) -> int | None:
    """Choose a crash-safe CPU thread budget that leaves headroom cores for the host OS.

    GPU utilization is NOT limited — CUDA/Metal kernels can freely run at 100% while
    host CPU dataloaders/compute avoid freezing the remote desktop or SSH daemon.
    """
    if override and override > 0:
        return int(override)
    if not total_threads or total_threads <= 0:
        return None
    if total_threads <= 2:
        return 1
    if total_threads <= 4:
        return total_threads - 1
    return max(2, min(total_threads - 2, int(total_threads * 0.75)))


def check_host_health(
    snap: dict | None,
    node: Node,
    *,
    min_free_ram_gb: float | None = None,
    max_gpu_temp: int | None = None,
    gpus: str = "",
) -> str | None:
    """Return an error reason if launching a job risks crashing the host, else None.

    Allows GPUs up to 100% utilization; guards against host RAM exhaustion (OOM freeze)
    and critical GPU thermal runaway.
    """
    if not snap:
        return None
    req_ram_gb = node.min_free_ram_gb if min_free_ram_gb is None else min_free_ram_gb
    mem = snap.get("mem")
    if req_ram_gb > 0 and mem and mem.get("total"):
        total = mem["total"]
        used = mem.get("used", 0)
        free = max(0, total - used)
        used_pct = 100.0 * used / total
        # On small edge/mobile devices (e.g. 4 GB), cap the required headroom to 25% of total RAM
        req_bytes = min(int(req_ram_gb * GiB), int(total * 0.25))
        if free < req_bytes or used_pct >= 93.0:
            return (
                f"{node.name}: host memory too low to launch safely "
                f"({free / GiB:.1f} GB free, {used_pct:.0f}% used; requires >= {req_bytes / GiB:.1f} GB free)"
            )

    temp_limit = node.max_gpu_temp if max_gpu_temp is None else max_gpu_temp
    if temp_limit and temp_limit > 0 and gpus and gpus not in ("none", "-"):
        want = {int(x.strip()) for x in gpus.split(",") if x.strip().isdigit()}
        for g in snap.get("gpus") or []:
            if want and g.get("index") not in want:
                continue
            temp = g.get("temp")
            if temp is not None and temp >= temp_limit:
                return f"{node.name}: GPU {g.get('index', 0)} temperature {temp:.0f}°C >= {temp_limit}°C thermal guard"
    return None


def pick_gpu(
    gpus_by_node: dict[str, list[dict]],
    min_free: int = 0,
    only: str | None = None,
    busy: dict[tuple[str, int], int] | None = None,
    max_temp: float | None = 90.0,
    unhealthy: set[str] | None = None,
):
    """Least-loaded NVIDIA GPU: score = util% + memory-used% + 100 per active job already on it.

    Skips hosts in `unhealthy` (e.g. critically low host RAM) and critically overheating GPUs.
    Returns (node, index) or None.
    """
    best = None
    busy = busy or {}
    unhealthy = unhealthy or set()
    for node, gpus in gpus_by_node.items():
        if only and node != only:
            continue
        if node in unhealthy:
            continue
        for g in gpus:
            if g.get("unified") or not g.get("mem_total"):
                continue  # Apple GPU: not a CUDA target
            if max_temp and g.get("temp") is not None and g["temp"] >= max_temp:
                continue
            free = g["mem_total"] - g["mem_used"]
            if free < min_free:
                continue
            score = (
                (g.get("util") or 0)
                + 100 * g["mem_used"] / g["mem_total"]
                + 100 * busy.get((node, g["index"]), 0)
            )
            if best is None or score < best[0]:
                best = (score, node, g["index"])
    return None if best is None else (best[1], best[2])


def pick_cpu_node(
    nodes_info: dict[str, dict],
    *,
    min_free_ram_gb: float | None = None,
    max_cpu_pct: float = 85.0,
    busy_cpu: dict[str, int] | None = None,
) -> str | None:
    """Pick the healthiest reachable node for a CPU-only task (`--gpus none --node auto`).

    Avoids nodes with critically low RAM or saturated CPU, prefers more free CPU headroom
    and higher thread count. Returns node name or None.
    """
    best = None
    busy_cpu = busy_cpu or {}
    for name, info in nodes_info.items():
        node = info.get("node") or Node(name=name)
        snap = info.get("snap")
        facts = info.get("facts") or {}
        if check_host_health(snap, node, min_free_ram_gb=min_free_ram_gb, gpus="none"):
            continue
        cpu_pct = ((snap or {}).get("cpu") or {}).get("total")
        if cpu_pct is not None and cpu_pct >= max_cpu_pct:
            continue
        mem = (snap or {}).get("mem") or {}
        mem_pct = (100.0 * mem["used"] / mem["total"]) if mem.get("total") else 50.0
        threads = facts.get("threads") or len(((snap or {}).get("cpu") or {}).get("cores") or []) or 4
        score = (cpu_pct if cpu_pct is not None else 50.0) + 0.35 * mem_pct + 45 * busy_cpu.get(name, 0)
        score -= 0.5 * min(threads, 32)
        if best is None or score < best[0]:
            best = (score, name)
    return None if best is None else best[1]


# ───────────────────────────────────────────────────────────── scripts
def _unix_path(p: str) -> str:
    if p == "~":
        return '"$HOME"'
    if p.startswith("~/"):
        return f'"$HOME/{p[2:]}"'
    return '"' + p.replace('"', '\\"') + '"'


def _win_path(p: str) -> str:
    if p == "~":
        return "%USERPROFILE%"
    if p.startswith("~/"):
        p = "%USERPROFILE%\\" + p[2:]
    return p.replace("/", "\\")


def unix_script(job: Job, node: Node, *, cpu_threads: int | None = None, safe: bool = True) -> str:
    lines = [
        "#!/usr/bin/env bash",
        f"# NodePulse job {job.id} on {node.name} — created {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(job.created))}",
    ]
    if safe:
        lines.extend([
            "# Host crash-prevention guards (GPUs may still run at 100%)",
            "renice -n 10 $$ >/dev/null 2>&1 || true",
            "[ -w /proc/self/oom_score_adj ] && echo 500 > /proc/self/oom_score_adj 2>/dev/null || true",
            "command -v ionice >/dev/null 2>&1 && ionice -c 2 -n 7 -p $$ >/dev/null 2>&1 || true",
        ])
        if cpu_threads and cpu_threads > 0:
            for var in THREAD_ENV_VARS:
                lines.append(f'export {var}="${{{var}:-{cpu_threads}}}"')
    lines.extend([
        f"cd {_unix_path(job.workdir or '~')} || exit 97",
        "export PYTHONUNBUFFERED=1",
        f"export NODEPULSE_JOB={job.id}",
    ])
    if job.gpus:
        lines.append(f"export CUDA_VISIBLE_DEVICES={job.gpus}")
    if node.env_setup:
        lines.append(node.env_setup)
    lines.append(job.command)
    return "\n".join(lines) + "\n"


def windows_script(job: Job, node: Node, *, cpu_threads: int | None = None, safe: bool = True) -> str:
    lines = [
        "@echo off",
        f"rem NodePulse job {job.id} on {node.name}",
        "chcp 65001 >nul",
        f'cd /d "{_win_path(job.workdir or "~")}" || exit /b 97',
        "set PYTHONUNBUFFERED=1",
        "set PYTHONIOENCODING=utf-8",
        f"set NODEPULSE_JOB={job.id}",
    ]
    if safe and cpu_threads and cpu_threads > 0:
        for var in THREAD_ENV_VARS:
            lines.append(f"if not defined {var} set {var}={cpu_threads}")
    if job.gpus:
        lines.append(f"set CUDA_VISIBLE_DEVICES={job.gpus}")
    if node.env_setup:
        # `conda activate`, activate.bat … are batch files: without `call` control never comes back
        setup = node.env_setup.strip()
        lines.append(setup if setup.lower().startswith("call ") else f"call {setup}")
    lines.append(job.command)
    return "\r\n".join(lines) + "\r\n"


# redirect placed first: `echo 1> f` would be parsed as "redirect handle 1"
WIN_GO = '@echo off\r\ncall "%~dp0run.cmd" > "%~dp0log" 2>&1\r\n> "%~dp0exit" echo %errorlevel%\r\n'


def _jobdir_rel(job_id: str) -> str:
    return f".nodepulse/jobs/{job_id}"


def _join_remote(workdir: str, path: str, os_name: str) -> str:
    if not path:
        return workdir
    if path.startswith(("/", "~")) or (len(path) > 1 and path[1] == ":"):
        return path  # absolute on the node
    return workdir.rstrip("/\\") + "/" + path


def _sftp_path(p: str) -> str:
    """SFTP paths: relative = home directory (Linux and Windows OpenSSH alike)."""
    if p == "~":
        return "."
    if p.startswith("~/"):
        return p[2:]
    if len(p) > 1 and p[1] == ":":  # C:\data\x → /C:/data/x  (Windows OpenSSH SFTP)
        return "/" + p.replace("\\", "/")
    return p


# ───────────────────────────────────────────────────────────── runner
class JobRunner:
    def __init__(self, inv: Inventory, pool: Pool, store: JobStore, fleet=None):
        self.inv, self.pool, self.store, self.fleet = inv, pool, store, fleet

    async def _gpu_view(self, candidates: list[str]) -> dict[str, list[dict]]:
        if self.fleet is not None:
            live = self.fleet.latest_gpus()
            if all(c in live for c in candidates):
                return {c: live[c] for c in candidates}
        out = {}
        for name in candidates:
            try:
                r = await self.pool.transport(name).run(
                    NV_QUERY, timeout=20, label="nvidia-smi --query-gpu  # placement"
                )
                out[name] = parse_nvidia(r.stdout.splitlines()) if r.ok else []
            except TransportError:
                out[name] = []
        return out

    async def _node_view(self, candidates: list[str]) -> dict[str, dict]:
        if self.fleet is not None:
            live = self.fleet.latest_nodes()
            if all(c in live for c in candidates):
                return {c: live[c] for c in candidates}
        from nodepulse.cli import sample_once

        async def one(name: str):
            try:
                r = await sample_once(self.pool, self.inv, name, timeout=20)
                return name, {"snap": r.get("metrics"), "facts": r.get("facts") or {}, "node": self.inv.get(name)}
            except (TransportError, TimeoutError, OSError):
                return name, None

        results = await asyncio.gather(*(one(c) for c in candidates))
        return {name: info for name, info in results if info is not None}

    def busy_gpus(self) -> dict[tuple[str, int], int]:
        """(node, gpu index) → number of active jobs currently running there."""
        busy: dict[tuple[str, int], int] = {}
        for j in self.store.list(500):
            if j.active and j.gpus:
                for idx in j.gpus.split(","):
                    if idx.strip().isdigit():
                        key = (j.node, int(idx))
                        busy[key] = busy.get(key, 0) + 1
        return busy

    def busy_cpu_nodes(self) -> dict[str, int]:
        """node → number of active CPU-only jobs running there."""
        busy: dict[str, int] = {}
        for j in self.store.list(500):
            if j.active and not j.gpus:
                busy[j.node] = busy.get(j.node, 0) + 1
        return busy

    async def submit(
        self,
        node: str,
        command: str,
        gpus: str = "auto",
        workdir: str = "",
        sync: str | None = None,
        min_free_gb: float = 0.0,
        excludes: set[str] | None = None,
        *,
        min_free_ram_gb: float | None = None,
        cpu_threads: int = 0,
        safe: bool = True,
        force: bool = False,
    ) -> Job:
        if not command.strip():
            raise ValueError("empty command")
        min_free = int(min_free_gb * GiB)
        live_nodes = self.fleet.latest_nodes() if self.fleet is not None else {}

        if node == "auto":
            cands = [n.name for n in self.inv.enabled() if n.kind != "demo"]
            if gpus in ("none", "-"):
                nodes_info = await self._node_view(cands)
                picked = pick_cpu_node(
                    nodes_info,
                    min_free_ram_gb=min_free_ram_gb,
                    busy_cpu=self.busy_cpu_nodes(),
                )
                if picked is None:
                    raise TransportError("no healthy CPU node with sufficient headroom satisfies the request")
                node = picked
                gpus = ""
                live_nodes = nodes_info
            else:
                unhealthy: set[str] = set()
                if not force:
                    for c in cands:
                        info = live_nodes.get(c)
                        if info and check_host_health(
                            info.get("snap"),
                            self.inv.get(c),
                            min_free_ram_gb=min_free_ram_gb,
                            gpus="none",
                        ):
                            unhealthy.add(c)
                pick = pick_gpu(
                    await self._gpu_view(cands),
                    min_free,
                    busy=self.busy_gpus(),
                    unhealthy=unhealthy,
                )
                if pick is None:
                    raise TransportError("no healthy reachable NVIDIA GPU satisfies the request")
                node, idx = pick
                gpus = str(idx)

        n = self.inv.get(node)
        if n.kind == "demo":
            raise ValueError("demo nodes cannot run jobs")
        if gpus == "auto":
            pick = pick_gpu(
                await self._gpu_view([node]),
                min_free,
                only=node,
                busy=self.busy_gpus(),
                max_temp=None if force else n.max_gpu_temp,
            )
            gpus = str(pick[1]) if pick else ""
        elif gpus in ("none", "-"):
            gpus = ""

        # Pre-flight host crash-prevention check when live metrics are available
        info = live_nodes.get(node)
        if safe and not force and info and info.get("snap"):
            err = check_host_health(
                info.get("snap"),
                n,
                min_free_ram_gb=min_free_ram_gb,
                gpus=gpus,
            )
            if err:
                raise TransportError(err)

        total_threads = ((info or {}).get("facts") or {}).get("threads")
        eff_threads = safe_cpu_threads(total_threads, cpu_threads or n.max_cpu_threads) if safe else None

        job = Job(
            id=secrets.token_hex(4),
            node=node,
            command=command,
            workdir=workdir or n.workdir,
            gpus=gpus,
            created=time.time(),
        )
        t = self.pool.transport(node)
        from nodepulse.fleet import ensure_os

        job.os = await ensure_os(t, self.inv)

        if sync:
            job.workdir = await self.sync(t, sync, excludes)

        self.store.save(job)
        try:
            job.pid = await self._launch(t, n, job, cpu_threads=eff_threads, safe=safe)
            job.status, job.started = "running", time.time()
        except Exception as e:
            job.status, job.note = "failed", f"launch: {e}"
            self.store.save(job)
            raise
        self.store.save(job)
        wire.log(node, "job", f"job {job.id} started pid={job.pid} gpus={job.gpus or 'cpu'}: {command}")
        return job

    async def _launch(
        self, t: Transport, node: Node, job: Job, *, cpu_threads: int | None = None, safe: bool = True
    ) -> int:
        rel = _jobdir_rel(job.id)
        if job.os == "windows":
            await t.put_file(
                windows_script(job, node, cpu_threads=cpu_threads, safe=safe).encode("utf-8"),
                f"~/{rel}/run.cmd",
            )
            await t.put_file(WIN_GO.encode(), f"~/{rel}/go.cmd")
            # PriorityClass 16384 = BELOW_NORMAL_PRIORITY_CLASS: keeps Windows responsive while GPU hits 100%
            startup = (
                "$si=New-CimInstance -ClassName Win32_ProcessStartup -Property @{PriorityClass=[uint32]16384} -ClientOnly;"
                if safe
                else "$si=$null;"
            )
            args = (
                "@{CommandLine=('cmd.exe /d /c \"'+(Join-Path $d 'go.cmd')+'\"');CurrentDirectory=$d;ProcessStartupInformation=$si}"
                if safe
                else "@{CommandLine=('cmd.exe /d /c \"'+(Join-Path $d 'go.cmd')+'\"');CurrentDirectory=$d}"
            )
            ps = (
                f"$d=Join-Path $env:USERPROFILE '{rel.replace('/', chr(92))}';"
                f"{startup}"
                f"$r=Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments {args};"
                "if($r.ReturnValue -ne 0){Write-Output ('ERR '+$r.ReturnValue);exit 1};"
                "Set-Content -Path (Join-Path $d 'pid') -Value $r.ProcessId;Write-Output $r.ProcessId"
            )
            r = await t.run(
                powershell(ps, f"launch job {job.id}"),
                timeout=60,
                label=f"launch job {job.id} (Win32_Process.Create)",
            )
        else:
            await t.put_file(
                unix_script(job, node, cpu_threads=cpu_threads, safe=safe).encode(),
                f"~/{rel}/run.sh",
            )
            launcher = (
                f'cd "$HOME/{rel}" || exit 1; set -m; '
                # bash when available so `source …/activate` in env_setup works; plain sh otherwise
                "nohup sh -c 'B=$(command -v bash || echo sh); $B ./run.sh > ./log 2>&1; echo $? > ./exit' "
                "> /dev/null 2>&1 < /dev/null & "
                "echo $! > ./pid; cat ./pid"
            )
            r = await t.run(launcher, timeout=30, label=f"launch job {job.id}: nohup sh run.sh &")
        out = r.stdout.strip().splitlines()
        if not r.ok or not out or not out[-1].strip().isdigit():
            raise TransportError(f"launch failed: {(r.stdout + r.stderr).strip()[:300]}")
        return int(out[-1].strip())

    async def refresh(self, job: Job) -> Job:
        if not job.active:
            return job
        t = self.pool.transport(job.node)
        rel = _jobdir_rel(job.id)
        if job.os == "windows":
            ps = (
                f"$d=Join-Path $env:USERPROFILE '{rel.replace('/', chr(92))}';"
                f"if(Get-Process -Id {job.pid} -ErrorAction SilentlyContinue){{'running'}}"
                "elseif(Test-Path (Join-Path $d 'exit')){'exit '+(Get-Content (Join-Path $d 'exit') -Raw).Trim()}else{'lost'}"
            )
            r = await t.run(powershell(ps, f"status job {job.id}"), timeout=30, quiet=True)
        else:
            sh = (
                f'cd "$HOME/{rel}" 2>/dev/null || {{ echo lost; exit 0; }}; '
                f"if kill -0 {job.pid} 2>/dev/null; then echo running; "
                'elif [ -f exit ]; then echo "exit $(cat exit)"; else echo lost; fi'
            )
            r = await t.run(sh, timeout=20, quiet=True)
        state = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else "lost"
        if state.startswith("exit"):
            code = state.split()[-1]
            job.exit_code = int(code) if code.lstrip("-").isdigit() else None
            job.status = "done" if job.exit_code == 0 else "failed"
            job.finished = time.time()
        elif state == "lost":
            job.status, job.finished = "lost", time.time()
        self.store.save(job)
        return job

    async def read_log(self, job: Job, offset: int = 0, limit: int = 65536) -> tuple[bytes, int]:
        t = self.pool.transport(job.node)
        rel = _jobdir_rel(job.id)
        if job.os == "windows":
            ps = (
                f"$f=Join-Path $env:USERPROFILE '{rel.replace('/', chr(92))}\\log';"
                f"if(Test-Path $f){{$s=[IO.File]::Open($f,'Open','Read','ReadWrite');[void]$s.Seek({offset},'Begin');"
                f"$b=New-Object byte[] {limit};$n=$s.Read($b,0,{limit});$s.Close();[Convert]::ToBase64String($b,0,$n)}}"
            )
            r = await t.run(powershell(ps, f"read log {job.id}"), timeout=30, quiet=True)
        else:
            r = await t.run(
                f'tail -c +{offset + 1} "$HOME/{rel}/log" 2>/dev/null | head -c {limit} | base64',
                timeout=30,
                quiet=True,
            )
        data = base64.b64decode(r.stdout.strip() or b"")
        return data, offset + len(data)

    async def kill(self, job: Job) -> Job:
        t = self.pool.transport(job.node)
        if job.os == "windows":
            await t.run(f"taskkill /PID {job.pid} /T /F", timeout=30, label=f"taskkill job {job.id}")
        else:
            await t.run(
                f"kill -TERM -- -{job.pid} 2>/dev/null || kill -TERM {job.pid}",
                timeout=20,
                label=f"kill job {job.id}",
            )
        job.status, job.finished = "killed", time.time()
        self.store.save(job)
        return job

    # ── results back to the Mac
    async def pull(self, job: Job, path: str = "", dest: str | None = None) -> tuple[Path, int, int]:
        """Copy `path` (relative to the job's working dir; default: the whole dir) plus the job log
        into `dest` (default ./nodepulse-results/<job id>/). Returns (dest, files, bytes)."""
        out = Path(dest or Path.cwd() / "nodepulse-results" / job.id).expanduser().resolve()
        out.mkdir(parents=True, exist_ok=True)
        log, off = b"", 0
        while True:
            chunk, off = await self.read_log(job, off, 1 << 20)
            if not chunk:
                break
            log += chunk
        (out / "nodepulse-job.log").write_bytes(log)
        t = self.pool.transport(job.node)
        src = _join_remote(job.workdir or "~", path, job.os)
        t0 = time.perf_counter()
        if isinstance(t, LocalTransport):
            import shutil

            sp = Path(os.path.expanduser(src))
            if sp.is_dir():
                shutil.copytree(
                    sp, out / sp.name, dirs_exist_ok=True, ignore=shutil.ignore_patterns(*DEFAULT_EXCLUDES)
                )
            elif sp.exists():
                shutil.copy2(sp, out / sp.name)
            else:
                raise ValueError(f"{src} does not exist on {job.node}")
        else:
            if not hasattr(t, "connection"):
                raise ValueError(f"nodes of kind '{t.node.kind}' do not support pull yet")
            conn = await t.connection()
            async with conn.start_sftp_client() as sftp:
                rpath = _sftp_path(src)
                if not await sftp.exists(rpath):
                    raise ValueError(f"{src} does not exist on {job.node}")
                await sftp.get(rpath, str(out), recurse=True, preserve=True)
        files = nbytes = 0
        for p in out.rglob("*"):
            if p.is_file():
                files += 1
                nbytes += p.stat().st_size
        ms = (time.perf_counter() - t0) * 1000
        wire.log(job.node, "sftp", f"pull {src} → {out}: {files} files ({nbytes / 1e6:.1f} MB)", ms)
        return out, files, nbytes

    # ── code sync (SFTP mirror; skips files whose size+mtime already match)
    async def sync(self, t: Transport, local_dir: str, excludes: set[str] | None = None) -> str:
        src = Path(local_dir).expanduser().resolve()
        if not src.is_dir():
            raise ValueError(f"--sync: {src} is not a directory")
        if isinstance(t, LocalTransport):
            return str(src)  # local node: run in place
        if not hasattr(t, "connection"):
            raise ValueError(f"nodes of kind '{t.node.kind}' do not support --sync yet")
        ex = DEFAULT_EXCLUDES | (excludes or set())
        remote_root = f".nodepulse/work/{src.name}"
        conn = await t.connection()
        sent = skipped = nbytes = 0
        t0 = time.perf_counter()
        async with conn.start_sftp_client() as sftp:
            await sftp.makedirs(remote_root, exist_ok=True)
            for root, dirs, files in os.walk(src):
                dirs[:] = sorted(d for d in dirs if d not in ex)
                rel = Path(root).relative_to(src).as_posix()
                rdir = remote_root if rel == "." else f"{remote_root}/{rel}"
                existing = {}
                try:
                    for e in await sftp.readdir(rdir):
                        existing[e.filename] = e.attrs
                except Exception:
                    await sftp.makedirs(rdir, exist_ok=True)
                for f in sorted(files):
                    if f in ex:
                        continue
                    lp = Path(root) / f
                    st = lp.stat()
                    a = existing.get(f)
                    if (
                        a is not None
                        and a.size == st.st_size
                        and a.mtime is not None
                        and int(a.mtime) == int(st.st_mtime)
                    ):
                        skipped += 1
                        continue
                    await sftp.put(str(lp), f"{rdir}/{f}", preserve=True)
                    sent += 1
                    nbytes += st.st_size
        ms = (time.perf_counter() - t0) * 1000
        wire.log(
            t.node.name,
            "sftp",
            f"sync {src} → ~/{remote_root}: {sent} sent ({nbytes / 1e6:.1f} MB), {skipped} unchanged",
            ms,
        )
        return f"~/{remote_root}"
