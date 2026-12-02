"""Every piece of rigdeck state lives in ONE directory: ~/.rigdeck (override with RIGDECK_HOME).

~/.rigdeck/
    nodes.toml          inventory (human-editable)
    keys/id_ed25519     dedicated SSH key (your ~/.ssh is never touched)
    known_hosts         host keys pinned on first contact (TOFU)
    jobs.db             job ledger (SQLite)
    token               local API token for the dashboard
"""

from __future__ import annotations

import os
from pathlib import Path


def home() -> Path:
    p = Path(os.environ.get("RIGDECK_HOME", Path.home() / ".rigdeck")).expanduser()
    p.mkdir(mode=0o700, parents=True, exist_ok=True)
    if p.stat().st_mode & 0o077:
        p.chmod(0o700)  # may have been created by a job dir with the default umask
    return p


def nodes_file() -> Path:
    return home() / "nodes.toml"


def keys_dir() -> Path:
    p = home() / "keys"
    p.mkdir(mode=0o700, exist_ok=True)
    return p


def private_key() -> Path:
    return keys_dir() / "id_ed25519"


def public_key() -> Path:
    return keys_dir() / "id_ed25519.pub"


def known_hosts() -> Path:
    p = home() / "known_hosts"
    if not p.exists():
        p.touch(mode=0o600)
    return p


def jobs_db() -> Path:
    return home() / "jobs.db"


def token_file() -> Path:
    return home() / "token"
