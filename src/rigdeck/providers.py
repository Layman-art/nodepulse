"""Compute providers: the extension point for new kinds of compute.

A node's `kind` (in nodes.toml) selects a provider. A provider turns a Node into a
*transport* — the only thing the rest of rigdeck talks to. Monitoring, jobs, sweep,
the deck and the MCP tools all work on any kind that implements this contract.

Built in
    local   the controller itself (/bin/sh)
    ssh     anything you can SSH into: Linux, WSL2, Windows OpenSSH, macOS, rented GPU boxes

Reserved (planned; register them here or from a plugin)
    slurm       a cluster login node; jobs become `sbatch`, telemetry via `squeue`/`sinfo`
    docker      a container on any node (`docker exec`), for isolated environments
    kubernetes  a pod (`kubectl exec`) on a GPU node pool
    cloud       on-demand instances from a provider API (create → ssh → destroy)

Transport contract (see LocalTransport / SSHTransport in transport.py)

    node: Node
    async run(cmd: str, timeout=30, quiet=False, label="") -> Result   # request/response
    async stream(cmd: str, label="") -> Stream                         # long-lived stdout lines
    async put_file(data: bytes, remote_path: str) -> None              # "~/..." relative to home
    async close() -> None

  Optional (enables code sync / result pull over SFTP):
    async connection() -> asyncssh.SSHClientConnection

  The node's `os` decides which probe/launcher scripts are sent through run()/stream():
  "linux" | "darwin" (POSIX sh) or "windows" (PowerShell). A provider that is not a
  shell at all can still fit by interpreting those scripts, or by returning frames in
  the probe format (see probes.py) from stream().

Writing a plugin package

    # pyproject.toml of your package
    [project.entry-points."rigdeck.providers"]
    mycloud = "my_pkg.rigdeck_plugin:setup"

    # my_pkg/rigdeck_plugin.py
    def setup(register):
        register("mycloud", lambda node, pool, password: MyTransport(node), "My GPU cloud")

    # nodes.toml
    [nodes.big]
    kind = "mycloud"
    host = "instance-id-or-api-target"
"""

from __future__ import annotations

from collections.abc import Callable
from importlib.metadata import entry_points
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from rigdeck.inventory import Node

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
    for ep in entry_points(group="rigdeck.providers"):
        try:
            ep.load()(register)
        except Exception as e:  # noqa: BLE001 — a broken plugin must not take the fleet down
            import sys

            print(f"rigdeck: provider plugin '{ep.name}' failed to load: {e}", file=sys.stderr)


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
