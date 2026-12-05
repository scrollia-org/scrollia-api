"""Public work ratings identified by a pseudonymous browser token.

Separate from the read-only catalog and aggregate reading statistics. The raw
reader token never reaches this module; only its SHA-256 hash is stored.
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).parent
COMMUNITY_PATH = Path(os.environ.get("SCROLLIA_COMMUNITY_DB", BASE_DIR / "community.db"))
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")

_lock = threading.Lock()
_ready = False


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(COMMUNITY_PATH, timeout=10, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init() -> None:
    global _ready
    with _lock:
        if _ready and COMMUNITY_PATH.exists():
            return
        COMMUNITY_PATH.parent.mkdir(parents=True, exist_ok=True)
        conn = _connect()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ratings (
                    work_id INTEGER NOT NULL,
                    reader_hash TEXT NOT NULL,
                    stars INTEGER NOT NULL CHECK (stars BETWEEN 1 AND 5),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (work_id, reader_hash)
                ) WITHOUT ROWID
                """
            )
            conn.commit()
        finally:
            conn.close()
        _ready = True


def reader_hash(token: str) -> str:
    if not TOKEN.fullmatch(token):
        raise ValueError("invalid rating token")
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _snapshot(conn: sqlite3.Connection, work_id: int, hashed: str | None) -> dict:
    row = conn.execute(
        "SELECT COUNT(*) AS count, AVG(stars) AS average FROM ratings WHERE work_id = ?",
        (work_id,),
    ).fetchone()
    own = None
    if hashed is not None:
        own_row = conn.execute(
            "SELECT stars FROM ratings WHERE work_id = ? AND reader_hash = ?",
            (work_id, hashed),
        ).fetchone()
        own = int(own_row[0]) if own_row else None
    average = row[1]
    return {
        "work_id": work_id,
        "average": round(float(average), 2) if average is not None else None,
        "count": int(row[0]),
        "my_rating": own,
    }


def get_rating(work_id: int, token: str | None = None) -> dict:
    init()
    hashed = reader_hash(token) if token is not None else None
    with _lock:
        conn = _connect()
        try:
            return _snapshot(conn, work_id, hashed)
        finally:
            conn.close()


def set_rating(work_id: int, token: str, stars: int) -> dict:
    if not 1 <= stars <= 5:
        raise ValueError("rating must be between 1 and 5")
    init()
    hashed = reader_hash(token)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    with _lock:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO ratings (work_id, reader_hash, stars, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (work_id, reader_hash) DO UPDATE SET
                    stars = excluded.stars,
                    updated_at = excluded.updated_at
                """,
                (work_id, hashed, stars, now, now),
            )
            result = _snapshot(conn, work_id, hashed)
            conn.commit()
            return result
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def delete_rating(work_id: int, token: str) -> dict:
    init()
    hashed = reader_hash(token)
    with _lock:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "DELETE FROM ratings WHERE work_id = ? AND reader_hash = ?",
                (work_id, hashed),
            )
            result = _snapshot(conn, work_id, hashed)
            conn.commit()
            return result
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
