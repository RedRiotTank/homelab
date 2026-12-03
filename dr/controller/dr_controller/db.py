"""SQLite persistence for the DR controller."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS drills (
    id TEXT PRIMARY KEY,
    node TEXT NOT NULL,
    profile TEXT NOT NULL,
    target TEXT NOT NULL,
    status TEXT NOT NULL,
    requested_by INTEGER,
    created_at TEXT NOT NULL,
    approved_at TEXT,
    approved_by INTEGER,
    completed_at TEXT,
    result TEXT,
    reason TEXT,
    metadata TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_drills_status_created
    ON drills(status, created_at DESC);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    drill_id TEXT,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    actor INTEGER,
    data TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_drill_created
    ON events(drill_id, created_at DESC);

CREATE TABLE IF NOT EXISTS reminder_log (
    key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    payload TEXT,
    sent_at TEXT NOT NULL
);
"""


def _now_iso(value: datetime) -> str:
    return value.isoformat()


class Database:
    """Small thread-safe SQLite wrapper.

    The controller is a single process with a handful of threads (API, bot,
    scheduler). A shared connection plus an RLock is sufficient and keeps the
    Phase 1 deployment dependency-free.
    """

    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO settings(key, value) VALUES(?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )
            self._conn.commit()

    def all_settings(self) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM settings").fetchall()
        return {row["key"]: row["value"] for row in rows}

    # ------------------------------------------------------------------
    # Drills
    # ------------------------------------------------------------------
    def create_drill(
        self,
        *,
        drill_id: str,
        node: str,
        profile: str,
        target: str,
        requested_by: int | None,
        now: datetime,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO drills(
                    id, node, profile, target, status, requested_by,
                    created_at, metadata
                ) VALUES(?, ?, ?, ?, 'AWAITING_APPROVAL', ?, ?, ?)
                """,
                (
                    drill_id,
                    node,
                    profile,
                    target,
                    requested_by,
                    _now_iso(now),
                    json.dumps(metadata or {}, sort_keys=True),
                ),
            )
            self._conn.commit()
        return self.get_drill(drill_id)  # type: ignore[return-value]

    def get_drill(self, drill_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM drills WHERE id = ?", (drill_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_drills(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM drills ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def active_drill(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM drills
                WHERE status IN ('AWAITING_APPROVAL', 'APPROVED')
                ORDER BY created_at DESC LIMIT 1
                """
            ).fetchone()
        return dict(row) if row else None

    def update_drill(self, drill_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "status",
            "approved_at",
            "approved_by",
            "completed_at",
            "result",
            "reason",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"cannot update drill fields: {sorted(unknown)}")
        if not fields:
            return self.get_drill(drill_id)
        assignments = ", ".join(f"{key} = ?" for key in fields)
        values = list(fields.values()) + [drill_id]
        with self._lock:
            self._conn.execute(
                f"UPDATE drills SET {assignments} WHERE id = ?", values
            )
            self._conn.commit()
        return self.get_drill(drill_id)

    def count_drills_by_status(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS n FROM drills GROUP BY status"
            ).fetchall()
        return {row["status"].lower(): int(row["n"]) for row in rows}

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------
    def log_event(
        self,
        *,
        drill_id: str | None,
        kind: str,
        message: str,
        now: datetime,
        actor: int | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO events(drill_id, kind, message, actor, data, created_at)
                VALUES(?, ?, ?, ?, ?, ?)
                """,
                (
                    drill_id,
                    kind,
                    message,
                    actor,
                    json.dumps(data or {}, sort_keys=True),
                    _now_iso(now),
                ),
            )
            self._conn.commit()

    def list_events(
        self, drill_id: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        with self._lock:
            if drill_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM events ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM events WHERE drill_id = ?
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (drill_id, limit),
                ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Reminder idempotency
    # ------------------------------------------------------------------
    def has_reminder(self, key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM reminder_log WHERE key = ?", (key,)
            ).fetchone()
        return row is not None

    def record_reminder(
        self,
        *,
        key: str,
        kind: str,
        now: datetime,
        payload: dict[str, Any] | None = None,
    ) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT OR IGNORE INTO reminder_log(key, kind, payload, sent_at)
                VALUES(?, ?, ?, ?)
                """,
                (
                    key,
                    kind,
                    json.dumps(payload or {}, sort_keys=True),
                    _now_iso(now),
                ),
            )
            self._conn.commit()
        return cursor.rowcount > 0

    def count_reminders(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM reminder_log"
            ).fetchone()
        return int(row["n"]) if row else 0

    def last_reminder_at(self) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT sent_at FROM reminder_log ORDER BY sent_at DESC LIMIT 1"
            ).fetchone()
        return row["sent_at"] if row else ""
