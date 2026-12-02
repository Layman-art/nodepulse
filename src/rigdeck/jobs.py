"""Jobs: run a command on a node, detached, with a durable on-node footprint.

On the node, every job is a small directory you can inspect by hand:

    ~/.rigdeck/jobs/<id>/run.sh | run.cmd   the exact script (cd, env, CUDA_VISIBLE_DEVICES, your command)
    ~/.rigdeck/jobs/<id>/log                 stdout + stderr
    ~/.rigdeck/jobs/<id>/exit                exit code, written when it finishes
    ~/.rigdeck/jobs/<id>/pid                 (unix) process-group leader

Jobs survive controller restarts and SSH drops:
  * unix    `set -m; nohup sh -c ... &`  → own process group, immune to SIGHUP
  * windows `Win32_Process.Create` (CIM) → outside the sshd job object, so it is not
            killed when the SSH session closes

The controller keeps a ledger in ~/.rigdeck/jobs.db (SQLite).
"""

from __future__ import annotations

import base64
import os
import secrets
import sqlite3
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from rigdeck import paths
from rigdeck.inventory import Inventory, Node
from rigdeck.probes import NV_QUERY, parse_nvidia
from rigdeck.transport import LocalTransport, Pool, Transport, TransportError, powershell, wire

GiB = 1024**3
DEFAULT_EXCLUDES = {".git", "__pycache__", ".venv", "venv", "node_modules", ".DS_Store", ".ipynb_checkpoints",
                    ".mypy_cache", ".pytest_cache", ".ruff_cache", "wandb"}  # fmt: skip


@dataclass
class Job:
    id: str
    node: str
    command: str
    os: str = ""
    workdir: str = ""
    gpus: str = ""  # CUDA_VISIBLE_DEVICES value, "" = not set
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


# ───────────────────────────────────────────────────────────── GPU placement
def pick_gpu(gpus_by_node: dict[str, list[dict]], min_free: int = 0, only: str | None = None,
             busy: dict[tuple[str, int], int] | None = None):  # fmt: skip
    """Least-loaded NVIDIA GPU: score = util% + memory-used% + 100 per rigdeck job already on it.

    The job penalty matters: a job that just started may not have touched the GPU yet,
    so instantaneous utilisation alone would stack several jobs onto one card.
    Returns (node, index) or None.
    """
    best = None
    busy = busy or {}
    for node, gpus in gpus_by_node.items():
        if only and node != only:
            continue
        for g in gpus:
            if g.get("unified") or not g.get("mem_total"):
                continue  # Apple GPU: not a CUDA target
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


def unix_script(job: Job, node: Node) -> str:
    lines = [
        "#!/usr/bin/env bash",
        f"# rigdeck job {job.id} on {node.name} — created {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(job.created))}",
        f"cd {_unix_path(job.workdir or '~')} || exit 97",
        "export PYTHONUNBUFFERED=1",
        f"export RIGDECK_JOB={job.id}",
    ]
    if job.gpus:
        lines.append(f"export CUDA_VISIBLE_DEVICES={job.gpus}")
    if node.env_setup:
        lines.append(node.env_setup)
    lines.append(job.command)
    return "\n".join(lines) + "\n"


def windows_script(job: Job, node: Node) -> str:
    lines = [
        "@echo off",
        f"rem rigdeck job {job.id} on {node.name}",
        "chcp 65001 >nul",
        f'cd /d "{_win_path(job.workdir or "~")}" || exit /b 97',
        "set PYTHONUNBUFFERED=1",
        "set PYTHONIOENCODING=utf-8",
        f"set RIGDECK_JOB={job.id}",
    ]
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
    return f".rigdeck/jobs/{job_id}"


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

    def busy_gpus(self) -> dict[tuple[str, int], int]:
        """(node, gpu index) → number of rigdeck jobs currently running there."""
        busy: dict[tuple[str, int], int] = {}
        for j in self.store.list(500):
            if j.active and j.gpus:
                for idx in j.gpus.split(","):
                    if idx.strip().isdigit():
                        key = (j.node, int(idx))
                        busy[key] = busy.get(key, 0) + 1
        return busy

    async def submit(self, node: str, command: str, gpus: str = "auto", workdir: str = "",
                     sync: str | None = None, min_free_gb: float = 0.0, excludes: set[str] | None = None) -> Job:  # fmt: skip
        if not command.strip():
            raise ValueError("empty command")
        min_free = int(min_free_gb * GiB)
        if node == "auto":
            cands = [n.name for n in self.inv.enabled() if n.kind != "demo"]
            pick = pick_gpu(await self._gpu_view(cands), min_free, busy=self.busy_gpus())
            if pick is None:
                raise TransportError("no reachable NVIDIA GPU satisfies the request")
            node, idx = pick
            gpus = str(idx)
        n = self.inv.get(node)
        if n.kind == "demo":
            raise ValueError("demo nodes cannot run jobs")
        if gpus == "auto":
            pick = pick_gpu(await self._gpu_view([node]), min_free, only=node, busy=self.busy_gpus())
            gpus = str(pick[1]) if pick else ""
        elif gpus in ("none", "-"):
            gpus = ""

        job = Job(id=secrets.token_hex(4), node=node, command=command, workdir=workdir or n.workdir, gpus=gpus,
                  created=time.time())  # fmt: skip
        t = self.pool.transport(node)
        from rigdeck.fleet import ensure_os

        job.os = await ensure_os(t, self.inv)

        if sync:
            job.workdir = await self.sync(t, sync, excludes)

        self.store.save(job)
        try:
            job.pid = await self._launch(t, n, job)
            job.status, job.started = "running", time.time()
        except Exception as e:
            job.status, job.note = "failed", f"launch: {e}"
            self.store.save(job)
            raise
        self.store.save(job)
        wire.log(node, "job", f"job {job.id} started pid={job.pid} gpus={job.gpus or '-'}: {command}")
        return job

    async def _launch(self, t: Transport, node: Node, job: Job) -> int:
        rel = _jobdir_rel(job.id)
        if job.os == "windows":
            await t.put_file(windows_script(job, node).encode("utf-8"), f"~/{rel}/run.cmd")
            await t.put_file(WIN_GO.encode(), f"~/{rel}/go.cmd")
            ps = (
                f"$d=Join-Path $env:USERPROFILE '{rel.replace('/', chr(92))}';"
                "$r=Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments "
                "@{CommandLine=('cmd.exe /d /c \"'+(Join-Path $d 'go.cmd')+'\"');CurrentDirectory=$d};"
                "if($r.ReturnValue -ne 0){Write-Output ('ERR '+$r.ReturnValue);exit 1};"
                "Set-Content -Path (Join-Path $d 'pid') -Value $r.ProcessId;Write-Output $r.ProcessId"
            )
            r = await t.run(
                powershell(ps, f"launch job {job.id}"),
                timeout=60,
                label=f"launch job {job.id} (Win32_Process.Create)",
            )
        else:
            await t.put_file(unix_script(job, node).encode(), f"~/{rel}/run.sh")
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
        into `dest` (default ./rigdeck-results/<job id>/). Returns (dest, files, bytes)."""
        out = Path(dest or Path.cwd() / "rigdeck-results" / job.id).expanduser().resolve()
        out.mkdir(parents=True, exist_ok=True)
        log, off = b"", 0
        while True:
            chunk, off = await self.read_log(job, off, 1 << 20)
            if not chunk:
                break
            log += chunk
        (out / "rigdeck-job.log").write_bytes(log)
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
        remote_root = f".rigdeck/work/{src.name}"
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
