"""Slurm cluster configuration, validation, and migration from ResearchCompute.

All configuration, private keys, passphrases and known_hosts stay strictly under
~/.nodepulse/slurm/ (never inside the repository).
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import tomllib
from dataclasses import dataclass
from pathlib import Path

import tomli_w

from nodepulse import paths


def _resolve_path(base: Path, value: str) -> Path:
    p = Path(value).expanduser()
    return p if p.is_absolute() else (base / p)


@dataclass(frozen=True)
class SlurmSettings:
    base_dir: Path
    host: str
    port: int
    username: str
    private_key: Path
    passphrase_file: Path | None
    known_hosts: Path
    timeout: float
    slurm_bin: str
    remote_root: str
    partitions: tuple[str, ...]
    poll_seconds: float
    bind_interface: str | None = None

    @classmethod
    def from_dict(cls, data: dict, base_dir: Path) -> SlurmSettings:
        ssh = data.get("ssh") or {}
        platform = data.get("platform") or {}
        for field_name in ("slurm_bin", "remote_root"):
            val = str(platform.get(field_name, "")).strip()
            if not re.fullmatch(r"/[A-Za-z0-9_./-]+", val):
                raise ValueError(f"{field_name} 必须是无空格的远端绝对路径")
        username = str(ssh.get("username", "")).strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", username):
            raise ValueError("用户名格式不正确")
        host = str(ssh.get("host", "")).strip()
        if not re.fullmatch(r"[A-Za-z0-9_.:-]+", host):
            raise ValueError("登录节点地址格式不正确")
        port = int(ssh.get("port", 22))
        if not 1 <= port <= 65535:
            raise ValueError("SSH 端口必须在 1-65535 之间")
        interface = ssh.get("bind_interface")
        if interface is not None:
            interface = str(interface).strip() or None
        if interface is not None and not re.fullmatch(r"en[0-9]+", interface):
            raise ValueError("bind_interface 必须为 Mac 物理网卡名称，例如 en0")
        private_key_raw = str(ssh.get("private_key", "")).strip()
        if not private_key_raw:
            raise ValueError("必须配置私钥文件路径 private_key")
        passphrase_raw = str(ssh.get("passphrase_file") or "").strip()
        known_hosts_raw = str(ssh.get("known_hosts") or "known_hosts").strip()
        partitions_raw = platform.get("partitions") or []
        if isinstance(partitions_raw, str):
            partitions_list = [p.strip() for p in re.split(r"[,，\s]+", partitions_raw) if p.strip()]
        else:
            partitions_list = [str(p).strip() for p in partitions_raw if str(p).strip()]
        for part in partitions_list:
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", part):
                raise ValueError(f"分区名称格式不正确: {part}")

        return cls(
            base_dir=base_dir.resolve(),
            host=host,
            port=port,
            username=username,
            private_key=_resolve_path(base_dir, private_key_raw),
            passphrase_file=_resolve_path(base_dir, passphrase_raw) if passphrase_raw else None,
            known_hosts=_resolve_path(base_dir, known_hosts_raw),
            timeout=max(3.0, float(ssh.get("timeout", 15))),
            slurm_bin=str(platform["slurm_bin"]).strip().rstrip("/"),
            remote_root=str(platform["remote_root"]).strip().rstrip("/"),
            partitions=tuple(partitions_list),
            poll_seconds=max(5.0, float(platform.get("poll_seconds", 20))),
            bind_interface=interface,
        )

    @classmethod
    def load(cls, config_path: Path | None = None) -> SlurmSettings | None:
        cfg = config_path or paths.slurm_config()
        if not cfg.is_file():
            return None
        with cfg.open("rb") as stream:
            data = tomllib.load(stream)
        return cls.from_dict(data, cfg.parent)

    @classmethod
    def save_dict(cls, data: dict, config_path: Path | None = None) -> SlurmSettings:
        cfg = config_path or paths.slurm_config()
        cfg.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        settings = cls.from_dict(data, cfg.parent)
        doc: dict = {
            "ssh": {
                "host": settings.host,
                "port": settings.port,
                "username": settings.username,
                "private_key": _rel_or_abs(cfg.parent, settings.private_key),
                "known_hosts": _rel_or_abs(cfg.parent, settings.known_hosts),
                "timeout": settings.timeout,
            },
            "platform": {
                "slurm_bin": settings.slurm_bin,
                "remote_root": settings.remote_root,
                "partitions": list(settings.partitions),
                "poll_seconds": settings.poll_seconds,
            },
        }
        if settings.passphrase_file is not None:
            doc["ssh"]["passphrase_file"] = _rel_or_abs(cfg.parent, settings.passphrase_file)
        if settings.bind_interface is not None:
            doc["ssh"]["bind_interface"] = settings.bind_interface
        tmp = cfg.with_suffix(".tmp")
        tmp.write_text(
            "# NodePulse Slurm cluster config — credentials stay in ~/.nodepulse/slurm/.\n\n"
            + tomli_w.dumps(doc),
            encoding="utf-8",
        )
        tmp.chmod(0o600)
        tmp.replace(cfg)
        return settings

    def passphrase(self) -> str | None:
        return self.passphrase_file.read_text(encoding="utf-8") if self.passphrase_file else None

    def to_public_dict(self) -> dict:
        """Non-secret configuration summary safe for API/CLI/UI."""
        return {
            "host": self.host,
            "port": self.port,
            "username": self.username,
            "private_key": _rel_or_abs(self.base_dir, self.private_key),
            "private_key_exists": self.private_key.is_file(),
            "passphrase_file": _rel_or_abs(self.base_dir, self.passphrase_file)
            if self.passphrase_file
            else "",
            "has_passphrase": bool(self.passphrase_file and self.passphrase_file.is_file()),
            "known_hosts": _rel_or_abs(self.base_dir, self.known_hosts),
            "known_hosts_exists": self.known_hosts.is_file(),
            "timeout": self.timeout,
            "bind_interface": self.bind_interface or "",
            "slurm_bin": self.slurm_bin,
            "remote_root": self.remote_root,
            "partitions": list(self.partitions),
            "poll_seconds": self.poll_seconds,
            "config_path": str(self.base_dir / "platform.toml"),
        }


def _rel_or_abs(base: Path, target: Path) -> str:
    try:
        return str(target.resolve().relative_to(base.resolve()))
    except ValueError:
        return str(target)


def _copy_secret(src: Path, dst: Path) -> None:
    dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    dst.chmod(0o600)


def import_from_research_compute(
    source_dir: Path,
    *,
    include_history: bool = True,
    dest_dir: Path | None = None,
    db_path: Path | None = None,
) -> dict:
    """Import platform.toml, SSH credentials, known_hosts, and optional history from ResearchCompute.

    Reads from `source_dir` without modifying it; copies files into ~/.nodepulse/slurm/ with 0600 perms.
    """
    src_root = Path(source_dir).expanduser().resolve()
    if (src_root / "config" / "platform.toml").is_file():
        src_cfg_dir = src_root / "config"
        src_project = src_root
    elif (src_root / "platform.toml").is_file():
        src_cfg_dir = src_root
        src_project = src_root.parent
    else:
        raise FileNotFoundError(f"在 {src_root} 下未找到 config/platform.toml 或 platform.toml")

    with (src_cfg_dir / "platform.toml").open("rb") as stream:
        raw = tomllib.load(stream)
    src_settings = SlurmSettings.from_dict(raw, src_cfg_dir)

    target_dir = (dest_dir or paths.slurm_dir()).resolve()
    target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    secrets_dir = target_dir / "secrets"
    secrets_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    if not src_settings.private_key.is_file():
        raise FileNotFoundError(f"私钥文件不存在: {src_settings.private_key}")
    dst_key = secrets_dir / src_settings.private_key.name
    _copy_secret(src_settings.private_key, dst_key)

    dst_pass: Path | None = None
    if src_settings.passphrase_file and src_settings.passphrase_file.is_file():
        dst_pass = secrets_dir / src_settings.passphrase_file.name
        _copy_secret(src_settings.passphrase_file, dst_pass)

    dst_kh = target_dir / "known_hosts"
    if src_settings.known_hosts.is_file():
        _copy_secret(src_settings.known_hosts, dst_kh)

    new_data = {
        "ssh": {
            "host": src_settings.host,
            "port": src_settings.port,
            "username": src_settings.username,
            "private_key": f"secrets/{dst_key.name}",
            "known_hosts": "known_hosts",
            "timeout": src_settings.timeout,
        },
        "platform": {
            "slurm_bin": src_settings.slurm_bin,
            "remote_root": src_settings.remote_root,
            "partitions": list(src_settings.partitions),
            "poll_seconds": src_settings.poll_seconds,
        },
    }
    if dst_pass is not None:
        new_data["ssh"]["passphrase_file"] = f"secrets/{dst_pass.name}"
    if src_settings.bind_interface:
        new_data["ssh"]["bind_interface"] = src_settings.bind_interface

    settings = SlurmSettings.save_dict(new_data, target_dir / "platform.toml")

    imported_instances = 0
    src_db = src_project / "runtime" / "console.db"
    if include_history and src_db.is_file():
        from nodepulse.slurm.store import SlurmStore

        target_store = SlurmStore(db_path or (target_dir / "instances.db"))
        try:
            existing_ids = {i["id"] for i in target_store.all()}
            src_conn = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True)
            try:
                rows = src_conn.execute("SELECT document FROM instances ORDER BY rowid ASC").fetchall()
                for (doc,) in rows:
                    item = json.loads(doc)
                    if item.get("id") and item["id"] not in existing_ids:
                        target_store.put(item)
                        existing_ids.add(item["id"])
                        imported_instances += 1
            finally:
                src_conn.close()
        finally:
            target_store.close()

    return {
        "imported": True,
        "source": str(src_project),
        "dest": str(target_dir),
        "instances_imported": imported_instances,
        "config": settings.to_public_dict(),
    }
