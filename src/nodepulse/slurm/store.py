"""SQLite ledger for Slurm placeholder instances (~/.nodepulse/slurm/instances.db)."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from nodepulse import paths


def now() -> str:
    return datetime.now(UTC).isoformat()


class SlurmStore:
    def __init__(self, path: Path | None = None):
        self.path = path or paths.slurm_db()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS instances(id TEXT PRIMARY KEY, document TEXT NOT NULL)")
        self.db.commit()

    def put(self, item: dict) -> dict:
        self.db.execute("INSERT OR REPLACE INTO instances VALUES (?, ?)", (item["id"], json.dumps(item)))
        self.db.commit()
        return item

    def get(self, identifier: str) -> dict:
        row = self.db.execute("SELECT document FROM instances WHERE id=?", (identifier,)).fetchone()
        if not row:
            raise KeyError(identifier)
        return json.loads(row[0])

    def find(self, key: str) -> dict:
        """Look up an instance by exact UUID, unique UUID prefix, Slurm job_id, or synced node name."""
        key = key.strip()
        try:
            return self.get(key)
        except KeyError:
            pass
        all_items = self.all()
        exact = [
            i
            for i in all_items
            if i.get("job_id") == key or i.get("nodepulse_node") == key
        ]
        if len(exact) == 1:
            return exact[0]
        pref = [i for i in all_items if i["id"].startswith(key)]
        if len(pref) == 1:
            return pref[0]
        if len(exact) > 1 or len(pref) > 1:
            raise KeyError(f"实例标识 '{key}' 不唯一，请提供完整 ID")
        raise KeyError(key)

    def all(self) -> list[dict]:
        return [
            json.loads(row[0])
            for row in self.db.execute("SELECT document FROM instances ORDER BY rowid DESC")
        ]

    def signature(self) -> list[tuple]:
        """Lightweight change signature across all stored instances (for cross-process UI sync)."""
        return [
            (
                i["id"],
                i.get("job_id"),
                i.get("submission"),
                (i.get("scheduler") or {}).get("state"),
                (i.get("scheduler") or {}).get("node"),
                (i.get("scheduler") or {}).get("time_left"),
                (i.get("access") or {}).get("state"),
                i.get("nodepulse_node"),
                i.get("destroy_requested_at"),
                i.get("note"),
            )
            for i in self.all()
        ]

    def close(self) -> None:
        self.db.close()
