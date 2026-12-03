"""Slurm scontrol & squeue parsers.

Scheduler inventory (allocated vs total GPUs/CPUs) is kept separate from measured
live utilization streamed by NodePulse probes on owned compute instances.
"""

from __future__ import annotations

import re

TERMINAL = frozenset(
    {
        "COMPLETED",
        "CANCELLED",
        "FAILED",
        "TIMEOUT",
        "NODE_FAIL",
        "OUT_OF_MEMORY",
        "PREEMPTED",
        "BOOT_FAIL",
    }
)


def is_active_instance(item: dict) -> bool:
    return item.get("scheduler", {}).get("state") not in TERMINAL


def fields(line: str) -> dict[str, str]:
    matches = list(re.finditer(r"(?:^|\s)([A-Za-z][A-Za-z0-9_]*)=", line))
    return {
        m.group(1): line[m.end() : matches[i + 1].start() if i + 1 < len(matches) else len(line)].strip()
        for i, m in enumerate(matches)
    }


def number(value) -> float | None:
    try:
        result = float(value)
        return result if 0 <= result < 1e15 else None
    except (TypeError, ValueError):
        return None


def tres(text: str) -> dict[str, str]:
    return dict(part.split("=", 1) for part in text.split(",") if "=" in part)


def parse_nodes(text: str) -> list[dict]:
    nodes: list[dict] = []
    for line in text.splitlines():
        f = fields(line)
        if not f.get("NodeName"):
            continue
        configured, allocated = tres(f.get("CfgTRES", "")), tres(f.get("AllocTRES", ""))
        cpu_total = number(f.get("CPUEfctv", f.get("CPUTot")))
        cpu_used = number(f.get("CPUAlloc"))
        gpu_total = number(configured.get("gres/gpu", "0"))
        gpu_used = number(allocated.get("gres/gpu", "0"))
        state = f.get("State", "UNKNOWN")
        unavailable = any(
            flag in state for flag in ("DOWN", "DRAIN", "FAIL", "UNKNOWN", "NOT_RESPONDING", "POWERED_DOWN")
        )
        gpu_models = re.findall(r"(?:^|,)gpu:([^:,()]+):\d+", f.get("Gres", ""))
        nodes.append(
            {
                "name": f["NodeName"],
                "partitions": [p for p in f.get("Partitions", "").split(",") if p],
                "state": state,
                "unavailable": unavailable,
                "cpu_total": cpu_total,
                "cpu_allocated": cpu_used,
                "cpu_remaining": max(0.0, cpu_total - cpu_used)
                if cpu_total is not None and cpu_used is not None
                else None,
                "cpu_load": number(f.get("CPULoad")),
                "memory_total_mib": number(f.get("RealMemory")),
                "memory_allocated_mib": number(f.get("AllocMem")),
                "memory_free_mib": number(f.get("FreeMem")),
                "gpu_total": gpu_total,
                "gpu_allocated": gpu_used,
                "gpu_remaining": max(0.0, gpu_total - gpu_used)
                if gpu_total is not None and gpu_used is not None
                else None,
                "gpu_model": ", ".join(gpu_models) or "—",
                "reason": f.get("Reason", ""),
            }
        )
    return nodes


def parse_partitions(text: str, nodes: list[dict]) -> list[dict]:
    result: list[dict] = []
    for line in text.splitlines():
        f = fields(line)
        if not f.get("PartitionName"):
            continue
        members = [n for n in nodes if f["PartitionName"] in n["partitions"]]
        usable = [n for n in members if not n["unavailable"]]
        result.append(
            {
                "name": f["PartitionName"],
                "state": f.get("State"),
                "max_time": f.get("MaxTime"),
                "accounts": f.get("AllowAccounts"),
                "groups": f.get("AllowGroups"),
                "qos": f.get("AllowQos"),
                "nodes": len(members),
                "healthy_nodes": len(usable),
                "idle_nodes": sum(n["state"].split("+")[0] == "IDLE" for n in members),
                "cpu_total": sum(n["cpu_total"] or 0 for n in members),
                "cpu_remaining": sum(n["cpu_remaining"] or 0 for n in usable),
                "gpu_total": sum(n["gpu_total"] or 0 for n in members),
                "gpu_remaining": sum(n["gpu_remaining"] or 0 for n in usable),
                "gpu_models": sorted({n["gpu_model"] for n in members}),
            }
        )
    return result


def queue_rows(output: str) -> dict[str, dict]:
    rows: dict[str, dict] = {}
    for line in output.splitlines():
        parts = line.split("|")
        if len(parts) == 9:
            job, name, state, node, elapsed, left, reason, cpus, memory = parts
            rows[job] = {
                "job_id": job,
                "job_name": name,
                "state": state,
                "node": node,
                "elapsed": elapsed,
                "time_left": left,
                "reason": reason,
                "allocated_cpus": cpus,
                "allocated_memory": memory,
            }
    return rows
