"""Sweep: fan a list of commands out over every GPU in the fleet.

    nodepulse sweep runs.txt --sync .            # one command per line, '#' comments allowed

Each NVIDIA GPU (and optionally the Mac's own GPU via --use-mac) is a *slot*. A slot
runs one command at a time; the moment it frees up, the next command goes there.
So a 4060 + 5070 + rented boxes are all kept busy from one terminal on the Mac.

Code is synced once per node (incremental), then every job on that node reuses it.
`{i}` in a command is replaced by its 0-based line index, `{slot}` by "node:gpu".

The dispatcher lives in this process: launched jobs keep running on their nodes if
you Ctrl-C, but nothing new is dispatched after that.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from nodepulse.jobs import GiB, Job, JobRunner
from nodepulse.transport import TransportError


@dataclass(frozen=True)
class Slot:
    node: str
    gpu: int | None  # None = run without CUDA_VISIBLE_DEVICES (Mac / MPS, CPU-only)

    def __str__(self) -> str:
        return f"{self.node}:{'mps' if self.gpu is None else self.gpu}"


def read_commands(text: str) -> list[str]:
    return [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]


async def discover_slots(
    runner: JobRunner, nodes: list[str] | None, min_free_gb: float, use_mac: bool
) -> list[Slot]:
    cands = [
        n.name for n in runner.inv.enabled() if n.kind not in ("demo",) and (not nodes or n.name in nodes)
    ]
    view = await runner._gpu_view([c for c in cands if not runner.inv.get(c).is_local])
    slots = []
    for node, gpus in view.items():
        n_cfg = runner.inv.get(node)
        for g in gpus:
            if (
                g.get("mem_total")
                and not g.get("unified")
                and g["mem_total"] - g["mem_used"] >= min_free_gb * GiB
                and (g.get("temp") is None or g["temp"] < n_cfg.max_gpu_temp)
            ):
                slots.append(Slot(node, g["index"]))
    if use_mac:
        slots += [Slot(n, None) for n in cands if runner.inv.get(n).is_local]
    return slots


async def run_sweep(
    runner: JobRunner,
    commands: list[str],
    *,
    sync: str | None = None,
    nodes: list[str] | None = None,
    min_free_gb: float = 0.0,
    use_mac: bool = False,
    poll: float = 3.0,
    on_event: Callable[[str, dict], None] = lambda kind, info: None,
) -> list[Job]:
    slots = await discover_slots(runner, nodes, min_free_gb, use_mac)
    if not slots:
        raise TransportError("no usable GPU slots (are the nodes up? try `nodepulse status`)")
    on_event("slots", {"slots": [str(s) for s in slots]})
    queue = deque(enumerate(commands))
    workdirs: dict[str, str] = {}
    running: dict[Slot, Job] = {}
    dead: set[Slot] = set()
    done: list[Job] = []
    t0 = time.time()

    while queue or running:
        for slot in slots:
            if not queue or slot in running or slot in dead:
                continue
            i, cmd = queue.popleft()
            cmd = cmd.replace("{i}", str(i)).replace("{slot}", str(slot))
            try:
                job = await runner.submit(
                    slot.node,
                    cmd,
                    gpus="none" if slot.gpu is None else str(slot.gpu),
                    workdir=workdirs.get(slot.node, ""),
                    sync=sync if slot.node not in workdirs else None,
                )
            except Exception as e:  # noqa: BLE001 — a broken node must not stop the sweep
                queue.appendleft((i, cmd))
                dead.add(slot)
                on_event("slot-dead", {"slot": str(slot), "error": str(e)})
                if len(dead) == len(slots):
                    raise TransportError("every slot failed; stopping the sweep") from e
                continue
            workdirs.setdefault(slot.node, job.workdir)
            running[slot] = job
            on_event(
                "start",
                {
                    "slot": str(slot),
                    "job": job.id,
                    "index": i,
                    "command": cmd,
                    "left": len(queue),
                    "running": len(running),
                },
            )
        await asyncio.sleep(poll)
        for slot, job in list(running.items()):
            try:
                job = await runner.refresh(job)
            except TransportError as e:
                on_event("warn", {"slot": str(slot), "error": str(e)})
                continue
            if not job.active:
                del running[slot]
                done.append(job)
                on_event(
                    "end",
                    {
                        "slot": str(slot),
                        "job": job.id,
                        "status": job.status,
                        "exit": job.exit_code,
                        "finished": len(done),
                        "total": len(commands),
                    },
                )
    on_event(
        "summary",
        {"total": len(done), "ok": sum(j.status == "done" for j in done), "seconds": round(time.time() - t0)},
    )
    return done
