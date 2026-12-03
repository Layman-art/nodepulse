"""Compute providers: the extension point for new kinds of compute.

A node's `kind` (in nodes.toml) selects a provider. A provider turns a Node into a
*transport* — the only thing the rest of NodePulse talks to. Monitoring, jobs, sweep,
the dashboard and the MCP tools all work on any kind that implements this contract.

Built in
    local   the controller itself (/bin/sh)
    ssh     anything you can SSH into: Linux, WSL2, Windows OpenSSH, macOS, rented GPU boxes

Reserved (planned; register them here or from a plugin)
    slurm       a cluster login node; jobs become `sbatch`, telemetry via `squeue`/`sinfo`
    docker      a container on any node (`docker exec`), for isolated environments
    kubernetes  a pod (`kubectl exec`) on a GPU node pool
    cloud       on-demand instances from a provider API (create → ssh → destroy)

Writing a plugin package

    # pyproject.toml of your package
    [project.entry-points."nodepulse.providers"]
    mycloud = "my_pkg.nodepulse_plugin:setup"

    # my_pkg/nodepulse_plugin.py
    def setup(register):
        register("mycloud", lambda node, pool, password: MyTransport(node), "My GPU cloud")
"""

from __future__ import annotations

from collections.abc import Callable
from importlib.metadata import entry_points
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from nodepulse.inventory import Node

Factory = Callable[["Node", Any, "str | None"], Any]  # (node, pool, password) -> transport

RESERVED = {
    "slurm": "Slurm cluster via its login node (sbatch / squeue / sinfo)",
    "docker": "Container on a node (docker exec)",
    "kubernetes": "Pod on a GPU node pool (kubectl exec)",
    "cloud": "On-demand instance from a provider API (create → ssh → destroy)",
}

_registry: dict[str, tuple[Factory, str]] = {}
_plugins_loaded = False


def register(kind: str, factory: Factory, description: str = "") -> None:
    """Register (or replace) the provider for `kind`."""
    _registry[kind] = (factory, description)


def _load_plugins() -> None:
    global _plugins_loaded
    if _plugins_loaded:
        return
    _plugins_loaded = True
    for group in ("nodepulse.providers", "rigdeck.providers"):
        for ep in entry_points(group=group):
            try:
                ep.load()(register)
            except Exception as e:  # noqa: BLE001 — a broken plugin must not take the fleet down
                import sys

                print(f"nodepulse: provider plugin '{ep.name}' failed to load: {e}", file=sys.stderr)


def factory_for(kind: str) -> Factory:
    _load_plugins()
    if kind in _registry:
        return _registry[kind][0]
    hint = f" ({RESERVED[kind]}: reserved, not implemented yet)" if kind in RESERVED else ""
    raise KeyError(f"no provider for node kind '{kind}'{hint}. Known: {', '.join(sorted(_registry))}")


def kinds() -> list[dict]:
    _load_plugins()
    out = [{"kind": k, "description": d, "available": True} for k, (_, d) in sorted(_registry.items())]
    out += [
        {"kind": k, "description": d, "available": False} for k, d in RESERVED.items() if k not in _registry
    ]
    return out
