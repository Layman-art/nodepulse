"""Node inventory: a plain TOML file you can read and edit by hand.

[nodes.mac]
kind = "local"

[nodes.desk]
host = "192.168.1.20"
user = "me"
tags = ["rtx5070"]

[nodes.cloud1]                  # rented GPU box behind a custom port
host = "region-7.example.com"
port = 41022
user = "root"
env_setup = "source /root/miniconda3/bin/activate"

[nodes.inner]                   # reachable only through another node
host = "10.0.0.5"
user = "me"
jump = "cloud1"
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path

import tomli_w

from nodepulse import paths

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")


@dataclass
class Node:
    name: str
    kind: str = "ssh"  # "ssh" | "local"
    host: str = ""
    port: int = 22
    user: str = ""
    jump: str = ""  # name of another node to hop through (ProxyJump)
    tags: list[str] = field(default_factory=list)
    env_setup: str = ""  # prepended to every job, e.g. "conda activate torch"
    workdir: str = ""  # default job directory on the node (empty: ~/.nodepulse/work)
    os: str = ""  # detected on first contact: linux | darwin | windows
    enabled: bool = True
    note: str = ""
    # Host crash-prevention guardrails (GPU may still run at 100%)
    max_cpu_threads: int = 0  # 0 = auto safe headroom (~75%, reserving >=2 cores for OS)
    min_free_ram_gb: float = 2.0  # minimum host free RAM required before accepting a new job
    max_gpu_temp: int = 90  # thermal guard (°C); GPUs are NOT util-capped
    slurm_instance: str = ""  # non-empty when auto-synced from a running Slurm instance

    @property
    def is_local(self) -> bool:
        return self.kind == "local"

    @property
    def address(self) -> str:
        if self.is_local:
            return "localhost (controller)"
        u = f"{self.user}@" if self.user else ""
        p = f":{self.port}" if self.port != 22 else ""
        if self.slurm_instance:
            return f"{u}{self.host}{p} (Slurm)"
        j = f" via {self.jump}" if self.jump else ""
        return f"{u}{self.host}{p}{j}"

    def to_toml(self) -> dict:
        d = asdict(self)
        d.pop("name")
        default = Node(name=self.name)
        # Only write fields that differ from defaults: keeps nodes.toml short and readable.
        return {k: v for k, v in d.items() if v != getattr(default, k) or k == "kind"}


class Inventory:
    def __init__(self, path: Path | None = None):
        self.path = path or paths.nodes_file()
        self.nodes: dict[str, Node] = {}
        self.load()

    def load(self) -> None:
        self.nodes = {}
        if not self.path.exists():
            self.nodes["mac"] = Node(name="mac", kind="local")
            return
        data = tomllib.loads(self.path.read_text())
        for name, raw in data.get("nodes", {}).items():
            known = {k: v for k, v in raw.items() if k in Node.__dataclass_fields__}
            self.nodes[name] = Node(name=name, **known)

    def save(self) -> None:
        doc = {"nodes": {n.name: n.to_toml() for n in self.nodes.values()}}
        header = "# NodePulse inventory — safe to edit by hand. Keys/passwords never go here.\n\n"
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(header + tomli_w.dumps(doc))
        tmp.chmod(0o600)
        tmp.replace(self.path)

    def update_fields(self, name: str, **fields) -> None:
        """Persist a few fields of ONE node without clobbering concurrent edits.

        The dashboard server and the CLI can both hold an Inventory; a blind save() from a
        long-running process would drop nodes the CLI added meanwhile. So: re-read the
        file, patch just this node, write back, and mirror the change in memory.
        """
        node = self.nodes.get(name)
        if node is not None:
            for k, v in fields.items():
                setattr(node, k, v)
        if node is None or node.kind == "demo":
            return
        fresh = Inventory(self.path)
        if name in fresh.nodes:
            for k, v in fields.items():
                setattr(fresh.nodes[name], k, v)
            fresh.save()

    def mtime(self) -> float:
        return self.path.stat().st_mtime if self.path.exists() else 0.0

    def get(self, name: str) -> Node:
        if name not in self.nodes:
            raise KeyError(f"unknown node '{name}'. Known: {', '.join(self.nodes) or '(none)'}")
        return self.nodes[name]

    def add(self, node: Node) -> None:
        if not NAME_RE.match(node.name):
            raise ValueError("node name: letters/digits/._- , max 32 chars")
        if node.jump and node.jump not in self.nodes:
            raise ValueError(f"jump node '{node.jump}' is not in the inventory")
        self.nodes[node.name] = node
        self.save()

    def remove(self, name: str) -> None:
        self.get(name)
        dependents = [n.name for n in self.nodes.values() if n.jump == name]
        if dependents:
            raise ValueError(f"'{name}' is used as jump host by: {', '.join(dependents)}")
        del self.nodes[name]
        self.save()

    def enabled(self) -> list[Node]:
        return [n for n in self.nodes.values() if n.enabled]
