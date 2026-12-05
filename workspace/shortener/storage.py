"""SQLite persistence with forward-only, versioned migrations."""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from typing import Optional

from .errors import DuplicateCodeError
from .models import Link

MIGRATIONS: list[str] = [
    # 1: initial schema
    """
    CREATE TABLE links (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        code        TEXT    NOT NULL UNIQUE,
        target_url  TEXT    NOT NULL,
        created_at  TEXT    NOT NULL,
        click_count INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE clicks (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        link_id     INTEGER NOT NULL REFERENCES links(id) ON DELETE CASCADE,
        clicked_at  TEXT    NOT NULL,
        referrer    TEXT,
        user_agent  TEXT,
        ip_hash     TEXT
    );
    CREATE INDEX idx_clicks_link_time ON clicks(link_id, clicked_at);
    """,
    # 2: optional link expiry (additive and nullable: online, backward compatible)
    """
    ALTER TABLE links ADD COLUMN expires_at TEXT;
    """,
]


def _parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value)


class LinkRepository:
    """Thread-safe repository. One connection guarded by a lock keeps it simple;
    swap for a pooled Postgres repository behind the same interface to scale."""

    def __init__(self, db_path: str = ":memory:") -> None:
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self.migrate()

    # -- schema -------------------------------------------------------------
    def schema_version(self) -> int:
        return self._conn.execute("PRAGMA user_version").fetchone()[0]

    def migrate(self) -> None:
        with self._lock:
            current = self.schema_version()
            for version, script in enumerate(MIGRATIONS, start=1):
                if version <= current:
                    continue
                self._conn.executescript("BEGIN;" + script + f"PRAGMA user_version = {version};COMMIT;")

    # -- links --------------------------------------------------------------
    def _row_to_link(self, row: sqlite3.Row) -> Link:
        return Link(
            id=row["id"],
            code=row["code"],
            target_url=row["target_url"],
            created_at=_parse_ts(row["created_at"]),
            click_count=row["click_count"],
            expires_at=_parse_ts(row["expires_at"]) if row["expires_at"] else None,
        )

    def insert_link(self, code: str, target_url: str, created_at: datetime,
                    expires_at: Optional[datetime] = None) -> Link:
        try:
            with self._lock, self._conn:
                cur = self._conn.execute(
                    "INSERT INTO links (code, target_url, created_at, expires_at) VALUES (?, ?, ?, ?)",
                    (code, target_url, created_at.isoformat(), expires_at.isoformat() if expires_at else None),
                )
        except sqlite3.IntegrityError as exc:
            raise DuplicateCodeError(code) from exc
        return Link(id=cur.lastrowid, code=code, target_url=target_url, created_at=created_at,
                    expires_at=expires_at)

    def get_by_code(self, code: str) -> Optional[Link]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM links WHERE code = ?", (code,)).fetchone()
        return self._row_to_link(row) if row else None

    def delete(self, code: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM links WHERE code = ?", (code,))
        return cur.rowcount > 0

    # -- analytics ----------------------------------------------------------
    def record_click(self, link_id: int, referrer: Optional[str], user_agent: Optional[str],
                     ip_hash: Optional[str], clicked_at: Optional[datetime] = None) -> None:
        ts = (clicked_at or datetime.now(timezone.utc)).isoformat()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO clicks (link_id, clicked_at, referrer, user_agent, ip_hash) VALUES (?, ?, ?, ?, ?)",
                (link_id, ts, referrer, user_agent, ip_hash),
            )
            self._conn.execute("UPDATE links SET click_count = click_count + 1 WHERE id = ?", (link_id,))

    def click_stats(self, link_id: int, top_n: int = 5) -> dict:
        with self._lock:
            by_day = self._conn.execute(
                "SELECT substr(clicked_at, 1, 10) AS day, COUNT(*) AS n FROM clicks "
                "WHERE link_id = ? GROUP BY day ORDER BY day",
                (link_id,),
            ).fetchall()
            referrers = self._conn.execute(
                "SELECT COALESCE(referrer, '(direct)') AS ref, COUNT(*) AS n FROM clicks "
                "WHERE link_id = ? GROUP BY ref ORDER BY n DESC, ref LIMIT ?",
                (link_id, top_n),
            ).fetchall()
            uniques = self._conn.execute(
                "SELECT COUNT(DISTINCT ip_hash) FROM clicks WHERE link_id = ?", (link_id,)
            ).fetchone()[0]
        return {
            "clicks_by_day": {r["day"]: r["n"] for r in by_day},
            "top_referrers": [{"referrer": r["ref"], "clicks": r["n"]} for r in referrers],
            "unique_visitors": uniques,
        }

    def close(self) -> None:
        with self._lock:
            self._conn.close()
