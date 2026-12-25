"""Anonymous open/download counts for ranking the catalog.

Separate from scrollia.db (read-only catalog). Stores only edition_id + UTC day
+ aggregate count — no IP, cookies, or reader ids. Used for sort=popular and
GET /site featured once any Scrollia reads exist; until then the API keeps
Gutenberg's download_count as the popularity signal.
"""
from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).parent
STATS_PATH = Path(os.environ.get("SCROLLIA_STATS_DB", BASE_DIR / "stats.db"))
# Rolling windows for "most read" (featured shelf and sort=popular / popular7).
POPULAR_DAYS = 30
POPULAR_DAYS_WEEK = 7

_lock = threading.Lock()
_ready = False


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(STATS_PATH, timeout=10, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init() -> None:
    """Create the stats database if needed. Safe to call more than once."""
    global _ready
    with _lock:
        if _ready and STATS_PATH.exists():
            return
        STATS_PATH.parent.mkdir(parents=True, exist_ok=True)
        conn = _connect()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_reads (
                    edition_id INTEGER NOT NULL,
                    day TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (edition_id, day)
                )
                """
            )
            conn.commit()
        finally:
            conn.close()
        _ready = True


def record_read(edition_id: int) -> None:
    """Increment today's open/download counter for an edition (UTC day)."""
    if edition_id <= 0:
        return
    init()
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO daily_reads (edition_id, day, count) VALUES (?, ?, 1)
                ON CONFLICT (edition_id, day) DO UPDATE SET count = count + 1
                """,
                (edition_id, day),
            )
            conn.commit()
        finally:
            conn.close()


def reads_since(days: int = POPULAR_DAYS) -> dict[int, int]:
    """edition_id → opens/downloads in the last `days` (UTC), inclusive of today."""
    init()
    if days < 1:
        return {}
    start = (datetime.now(timezone.utc).date() - timedelta(days=days - 1)).isoformat()
    with _lock:
        conn = _connect()
        try:
            rows = conn.execute(
                """
                SELECT edition_id, SUM(count) AS total
                FROM daily_reads
                WHERE day >= ?
                GROUP BY edition_id
                """,
                (start,),
            ).fetchall()
        finally:
            conn.close()
    return {int(edition_id): int(total) for edition_id, total in rows if total}
