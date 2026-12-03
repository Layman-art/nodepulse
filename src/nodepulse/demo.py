"""Demo mode (`nodepulse serve --demo`): synthetic nodes shaped like the real fleet,
so the dashboard can be previewed before any SSH host is wired up. Clearly flagged in the UI.
"""

from __future__ import annotations

import asyncio
import math
import random
import time

from nodepulse.inventory import Node

GiB = 1024**3
MiB = 1024**2

DEMO_NODES = [
    dict(
        node=Node(name="desk", kind="demo", host="192.168.1.20", user="lab", os="windows", tags=["rtx5070"]),
        facts={"hostname": "DESK-5070", "os": "Windows 11 Pro 10.0.26100", "cpu": "Intel Core Ultra 7 270K Plus",
               "threads": 24, "cores": 24, "mem_total": 48 * GiB, "admin": 1,
               "gpus": [{"index": 0, "name": "NVIDIA GeForce RTX 5070", "mem_total": 12227 * MiB, "driver": "581.57"}]},
        gpus=[("NVIDIA GeForce RTX 5070", 12227, 250, "train")],
        load="train",
    ),
    dict(
        node=Node(name="laptop", kind="demo", host="192.168.1.31", user="lab", os="linux", tags=["rtx4060", "wsl"]),
        facts={"hostname": "LAPTOP-4060", "os": "Ubuntu 24.04.3 LTS (6.6.87.2-microsoft-standard-WSL2)",
               "cpu": "Intel Core i7-13650HX", "threads": 20, "cores": 14, "mem_total": 16 * GiB, "wsl": 1,
               "gpus": [{"index": 0, "name": "NVIDIA GeForce RTX 4060 Laptop GPU", "mem_total": 8188 * MiB, "driver": "581.57"}]},
        gpus=[("NVIDIA GeForce RTX 4060 Laptop GPU", 8188, 115, "infer")],
        load="infer",
    ),
    dict(
        node=Node(name="cloud-a", kind="demo", host="connect.example-gpu.cloud", port=41022, user="root", os="linux",
                  tags=["rented", "4090x2"]),
        facts={"hostname": "c-41022", "os": "Ubuntu 22.04.5 LTS (5.15.0-125-generic)", "cpu": "AMD EPYC 7T83 64-Core",
               "threads": 32, "cores": 16, "mem_total": 120 * GiB,
               "gpus": [{"index": i, "name": "NVIDIA GeForce RTX 4090", "mem_total": 24564 * MiB, "driver": "570.133"}
                        for i in range(2)]},
        gpus=[("NVIDIA GeForce RTX 4090", 24564, 450, "train"), ("NVIDIA GeForce RTX 4090", 24564, 450, "idle")],
        load="train",
    ),
]  # fmt: skip


def demo_nodes() -> list[Node]:
    return [d["node"] for d in DEMO_NODES]


def _spec(name: str) -> dict:
    return next(d for d in DEMO_NODES if d["node"].name == name)


async def run_demo_node(fleet, st) -> None:
    spec = _spec(st.node.name)
    rng = random.Random(hash(st.node.name) & 0xFFFF)
    st.facts = dict(spec["facts"], os_family=st.node.os)
    fleet._status(st, "up")
    threads = spec["facts"]["threads"]
    core_bias = [rng.random() for _ in range(threads)]
    temps = [45.0 for _ in spec["gpus"]]
    mem_now = [0.0 for _ in spec["gpus"]]
    rx_phase = rng.random() * 10
    t0 = time.time()
    while True:
        t = time.time() - t0
        snap_gpus = []
        busy_mean = 0.0
        for i, (name, mem_mib, tdp, mode) in enumerate(spec["gpus"]):
            if mode == "train":
                eval_dip = (t % 75) > 66  # periodic evaluation phase
                util = (38 if eval_dip else 96) + rng.gauss(0, 2.5)
                target_mem = mem_mib * (0.83 if not eval_dip else 0.86)
            elif mode == "infer":
                burst = 0.5 + 0.5 * math.sin(t / 9.0)
                util = 22 + 60 * burst * (1 if rng.random() > 0.15 else 0.2) + rng.gauss(0, 4)
                target_mem = mem_mib * 0.58
            else:
                util = max(0.0, rng.gauss(1, 1))
                target_mem = 410
            util = max(0.0, min(100.0, util))
            mem_now[i] += (target_mem - mem_now[i]) * 0.25
            power = tdp * (0.12 + 0.86 * util / 100) + rng.gauss(0, tdp * 0.01)
            temps[i] += ((34 + 0.48 * util) - temps[i]) * 0.08
            busy_mean += util
            snap_gpus.append({
                "index": i, "uuid": f"GPU-demo-{st.node.name}-{i}", "name": name, "util": round(util),
                "mem_util": round(util * 0.6), "mem_used": int(mem_now[i] * MiB), "mem_total": mem_mib * MiB,
                "temp": round(temps[i]), "power": round(power, 1), "power_limit": float(tdp),
                "fan": round(max(30, min(100, temps[i] * 1.2 - 20))), "clock": round(2100 + util * 6 + rng.gauss(0, 15)),
                "clock_max": 3105, "pstate": "P2" if util > 5 else "P8",
                "procs": [{"pid": 4242 + i, "name": "python.exe" if st.node.os == "windows" else "python",
                           "mem": int(mem_now[i] * MiB * 0.97)}] if mode != "idle" else [],
            })  # fmt: skip
        busy_mean /= max(1, len(spec["gpus"]))
        cores = []
        for b in core_bias:
            base = 8 + 70 * b * (busy_mean / 100) + (25 if b > 0.82 else 0)
            cores.append(max(0.0, min(100.0, base + rng.gauss(0, 7))))
        total = sum(cores) / len(cores)
        mem_total = spec["facts"]["mem_total"]
        mem_used = mem_total * (0.38 + 0.25 * busy_mean / 100) + rng.gauss(0, mem_total * 0.004)
        rx = max(0.0, 2.2e6 * (1 + math.sin(t / 6 + rx_phase)) + rng.gauss(0, 2e5))
        tx = max(0.0, 3.1e5 * (1 + math.sin(t / 11)) + rng.gauss(0, 4e4))
        snap = {
            "t": int(time.time()),
            "cpu": {"total": total, "cores": cores},
            "mem": {
                "total": mem_total,
                "used": int(mem_used),
                "swap_total": 8 * GiB,
                "swap_used": int(0.3 * GiB),
            },
            "gpus": snap_gpus,
            "net": {"rx": rx, "tx": tx},
            "load": [round(total / 100 * threads * f, 2) for f in (1.0, 0.92, 0.85)],
        }
        st.rtt_ms = abs(rng.gauss(2.1 if st.node.port == 22 else 31.0, 0.4))
        fleet.push(st, snap)
        await asyncio.sleep(fleet.interval)
