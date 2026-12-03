"""Fleet: one sampler task per node + an in-memory history the dashboard reads.

    node ──ssh──▶ probe loop ──lines──▶ FrameAssembler ──▶ MetricsComputer ──▶ NodeState ──▶ subscribers (WebSocket)

A sampler never gives up: on any failure it marks the node DOWN, waits (2s → 30s
back-off) and reconnects. Link latency is measured separately with a trivial `echo`.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import deque

from nodepulse import probes
from nodepulse.inventory import Inventory, Node
from nodepulse.transport import Pool, Transport, TransportError, powershell, wire

HISTORY = 300  # samples kept per node (~5 min at 1 Hz)


async def detect_os(t: Transport) -> str:
    r = await t.run("uname -s", timeout=15, label="uname -s   # detect os")
    if r.ok:
        out = r.stdout.strip().lower()
        if out.startswith("linux"):
            return "linux"
        if out.startswith("darwin"):
            return "darwin"
        if out.startswith(("mingw", "msys", "cygwin")):
            return "windows"
    r = await t.run(
        powershell("[Environment]::OSVersion.Platform", "detect-os"),
        timeout=30,
        label="detect os (powershell)",
    )
    if "Win32NT" in r.stdout:
        return "windows"
    raise TransportError(f"{t.node.name}: could not detect OS (uname/powershell both failed)")


async def ensure_os(t: Transport, inv: Inventory) -> str:
    node = t.node
    if not node.os:
        os_name = await detect_os(t)
        node.os = os_name
        inv.update_fields(node.name, os=os_name)
    return node.os


async def gather_facts(t: Transport, os_name: str) -> dict:
    r = await t.run(probes.facts_command(os_name), timeout=40, label=f"facts:{os_name}")
    facts = probes.parse_facts(r.stdout)
    facts["os_family"] = os_name
    return facts


class NodeState:
    def __init__(self, node: Node, slurm_meta: dict | None = None):
        self.node = node
        self.status = "idle"  # idle | connecting | up | down | disabled
        self.error = ""
        self.facts: dict = {}
        self.latest: dict | None = None
        self.rtt_ms: float | None = None
        self.since = time.time()
        self.history: deque[dict] = deque(maxlen=HISTORY)
        self.frames = 0
        self.slurm_meta: dict | None = slurm_meta

    def set_status(self, status: str, error: str = ""):
        if status != self.status:
            self.since = time.time()
        self.status, self.error = status, error

    def header(self) -> dict:
        n = self.node
        d = {
            "name": n.name, "kind": n.kind, "address": n.address, "os": n.os, "tags": n.tags,
            "note": n.note, "slurm_instance": n.slurm_instance,
            "status": self.status, "error": self.error, "since": self.since, "facts": self.facts,
            "rtt_ms": self.rtt_ms, "frames": self.frames,
            "safety": {
                "max_cpu_threads": n.max_cpu_threads,
                "min_free_ram_gb": n.min_free_ram_gb,
                "max_gpu_temp": n.max_gpu_temp,
            },
        }  # fmt: skip
        if self.slurm_meta is not None:
            d["slurm"] = self.slurm_meta
        return d

    def to_json(self, with_history: bool = False) -> dict:
        d = self.header()
        d["latest"] = self.latest
        if with_history:
            d["history"] = list(self.history)
        return d


class Fleet:
    def __init__(self, inv: Inventory, pool: Pool, interval: float = 1.0, demo: bool = False):
        self.inv = inv
        self.pool = pool
        self.interval = interval
        self.demo = demo
        self.states: dict[str, NodeState] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._subs: set[asyncio.Queue] = set()
        self._slurm_meta: dict[str, dict] = {}

    def set_slurm_meta(self, meta_by_id: dict[str, dict]) -> None:
        self._slurm_meta = dict(meta_by_id)
        for st in list(self.states.values()):
            if not st.node.slurm_instance:
                continue
            new_meta = self._slurm_meta.get(st.node.slurm_instance)
            if new_meta != st.slurm_meta:
                st.slurm_meta = new_meta
                self._publish({"type": "node", "node": st.header()})

    # ── pub/sub
    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue):
        self._subs.discard(q)

    def _publish(self, msg: dict):
        for q in list(self._subs):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            q.put_nowait(msg)

    def _status(self, st: NodeState, status: str, error: str = ""):
        st.set_status(status, error)
        self._publish({"type": "node", "node": st.header()})

    # ── lifecycle
    async def start(self):
        for node in self.inv.nodes.values():
            self.watch(node)

    def watch(self, node: Node):
        old = self._tasks.pop(node.name, None)
        if old:
            old.cancel()
        meta = self._slurm_meta.get(node.slurm_instance) if node.slurm_instance else None
        st = NodeState(node, slurm_meta=meta)
        self.states[node.name] = st
        if not node.enabled:
            st.set_status("disabled")
            return
        if node.kind == "demo":
            from nodepulse.demo import run_demo_node

            self._tasks[node.name] = asyncio.create_task(run_demo_node(self, st))
        else:
            self._tasks[node.name] = asyncio.create_task(self._run_node(st))

    async def unwatch(self, name: str):
        t = self._tasks.pop(name, None)
        if t:
            t.cancel()
        self.states.pop(name, None)
        await self.pool.drop(name)
        self._publish({"type": "removed", "node": name})

    async def stop(self):
        for t in self._tasks.values():
            t.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        self._tasks.clear()

    def push(self, st: NodeState, snap: dict):
        snap["rt"] = time.time()  # controller receipt time: one clock for every node's history
        st.latest = snap
        st.frames += 1
        st.history.append(snap)
        self._publish({"type": "snap", "node": st.node.name, "data": snap, "rtt_ms": st.rtt_ms})

    # ── sampler
    async def _run_node(self, st: NodeState):
        backoff = 2.0
        while True:
            stream = None
            rtt_task = None
            self._status(st, "connecting")
            try:
                t = self.pool.transport(st.node.name)
                os_name = await ensure_os(t, self.inv)
                st.facts = await gather_facts(t, os_name)
                gpu_name = f"{st.facts.get('cpu', 'Apple')} GPU"
                if st.facts.get("agpu_cores"):
                    gpu_name += f", {st.facts['agpu_cores']} cores"
                mc = probes.MetricsComputer(os_name, agpu_name=gpu_name)
                fa = probes.FrameAssembler()
                stream = await t.stream(
                    probes.probe_command(os_name, self.interval),
                    label=f"probe:{os_name} v{probes.PROBE_VERSION} @ {self.interval:g}s",
                )
                rtt_task = asyncio.create_task(self._rtt_loop(t, st))
                self._status(st, "up")
                backoff = 2.0
                async for line in stream:
                    frame = fa.feed(line)
                    if frame is not None:
                        self.push(st, mc.compute(frame, time.monotonic()))
                raise TransportError("probe stream ended")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — a sampler must survive anything
                msg = str(e) or e.__class__.__name__
                wire.log(st.node.name, "error", msg)
                self._status(st, "down", msg)
                await self.pool.drop(st.node.name)
            finally:
                if rtt_task:
                    rtt_task.cancel()
                if stream:
                    await stream.close()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    async def _rtt_loop(self, t: Transport, st: NodeState):
        while True:
            with contextlib.suppress(Exception):
                r = await t.run("echo nodepulse", timeout=10, quiet=True)
                st.rtt_ms = r.ms
            await asyncio.sleep(5)

    # ── views
    def snapshot(self, with_history: bool = False) -> dict:
        return {
            "t": time.time(),
            "interval": self.interval,
            "demo": self.demo,
            "nodes": [s.to_json(with_history) for s in self.states.values()],
        }

    def latest_gpus(self) -> dict[str, list[dict]]:
        return {n: (s.latest or {}).get("gpus", []) for n, s in self.states.items() if s.status == "up"}

    def latest_nodes(self) -> dict[str, dict]:
        return {
            n: {"snap": s.latest, "facts": s.facts, "node": s.node}
            for n, s in self.states.items()
            if s.status == "up"
        }
