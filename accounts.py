"""Optional reader accounts: a key instead of e-mail and password, reading progress and comments.

Everything else in Scrollia works without an account. The tables live in
community.db beside the ratings. The key is the whole identity: 80 random bits
shown to the reader and stored only as a SHA-256 hash, so nobody can recover it.

Moderation, on the machine that holds the database:

    python3 accounts.py reports      reported and hidden comments
    python3 accounts.py hide ID      stop showing a comment
    python3 accounts.py restore ID   show it again
    python3 accounts.py clear NAME   forget the reports of a reader
    python3 accounts.py remove NAME  delete a reader's account with all its comments
"""
from __future__ import annotations

import hashlib
import itertools
import os
import re
import secrets
import sqlite3
import sys
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import names
import ratings

KEY_LETTERS = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # without I, L, O, U: easy to copy by hand
KEY_LENGTH = 16
ACCOUNTS_PER_HOUR = 300     # whole service; nginx limits each address
# A new account waits before commenting and voting, so a burst of them is of little use.
WAIT_HOURS = float(os.environ.get("SCROLLIA_ACCOUNT_WAIT_HOURS", "24"))
# Drawn by each client: assets/icons/avatars.svg in the web.
AVATARS = ("cat", "dog", "panda", "rabbit", "squirrel", "turtle", "snail", "bird",
           "fish", "bug", "ghost", "robot", "crown", "coffee", "croissant", "rocket")
COMMENTS_PER_HOUR = 10      # per account
COMMENT_LENGTH = 1000
PAGE_SIZE = 20
TOP_SCORE = 5               # votes for minus against that put a comment first
TOP_COMMENTS = 3
HIDE_SCORE = -20            # and those that hide it
MAX_BOOKS = 1000            # per account

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key_hash TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL UNIQUE,       -- public, random and fixed after the first day: nobody can imitate another reader
    avatar TEXT NOT NULL,            -- one of AVATARS
    created_at TEXT NOT NULL,
    rules_at TEXT,                   -- when the reader accepted the community rules; NULL: may not comment
    reports INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS account_blocks (
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    blocked_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    PRIMARY KEY (account_id, blocked_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS blocks_by_blocked ON account_blocks(blocked_id);
CREATE TABLE IF NOT EXISTS account_books (
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    edition_id INTEGER NOT NULL,
    block INTEGER NOT NULL,          -- position, as the web reader counts it; 0 from the app, which only knows the fraction
    fraction REAL NOT NULL,          -- of the text of the book, 0 to 1: the same measure in every client
    read_at INTEGER NOT NULL,        -- milliseconds, set by the reader's device
    PRIMARY KEY (account_id, edition_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_id INTEGER NOT NULL,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    reports INTEGER NOT NULL DEFAULT 0,
    hidden INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS comments_by_work ON comments(work_id, id);
CREATE TABLE IF NOT EXISTS comment_votes (
    comment_id INTEGER NOT NULL REFERENCES comments(id) ON DELETE CASCADE,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    value INTEGER NOT NULL CHECK (value IN (-1, 1)),
    PRIMARY KEY (comment_id, account_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS votes_by_account ON comment_votes(account_id);
CREATE INDEX IF NOT EXISTS comments_by_account ON comments(account_id, created_at);
"""


class Refused(Exception):
    """The request cannot be met; `status` is the HTTP answer and `reason` a stable word."""

    def __init__(self, status: int, reason: str):
        super().__init__(reason)
        self.status = status
        self.reason = reason


@contextmanager
def _db(mode: str = "IMMEDIATE"):
    """One transaction: committed on success, rolled back on any error.
    "DEFERRED" takes no write lock, for public reads."""
    conn = ratings._connect()
    conn.row_factory = sqlite3.Row
    conn.isolation_level = None
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(f"BEGIN {mode}")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def init() -> None:
    conn = ratings._connect()
    try:
        conn.executescript(SCHEMA)
        # Databases made before the community rules (2026-12-28).
        columns = {row[1] for row in conn.execute("PRAGMA table_info(accounts)")}
        for name, kind in (("rules_at", "TEXT"), ("reports", "INTEGER NOT NULL DEFAULT 0")):
            if name not in columns:
                conn.execute(f"ALTER TABLE accounts ADD COLUMN {name} {kind}")
        conn.commit()
    finally:
        conn.close()


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def _now() -> str:
    return _iso(datetime.now(timezone.utc))


def _hours_ago(hours: float) -> str:
    return _iso(datetime.fromtimestamp(time.time() - hours * 3600, timezone.utc))


def clean(text: str) -> str:
    """Plain text without control or invisible direction characters, which could
    reorder the page. Joiners stay: emoji and some scripts need them."""
    text = unicodedata.normalize("NFC", text.replace("\r\n", "\n"))
    kept = "".join(c for c in text
                   if c in "\n\u200c\u200d" or unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Co", "Cn"))
    return re.sub(r"\n{3,}", "\n\n", kept).strip()


# --- The key -------------------------------------------------------------------

def create_account() -> str:
    """A new account, with a random name and avatar, and its key, which is never shown or stored in full again."""
    key = "".join(secrets.choice(KEY_LETTERS) for _ in range(KEY_LENGTH))
    with _db() as conn:
        recent = conn.execute("SELECT COUNT(*) FROM accounts WHERE created_at > ?", (_hours_ago(1),)).fetchone()[0]
        if recent >= ACCOUNTS_PER_HOUR:
            raise Refused(429, "too-many-accounts")
        name = _free_name(conn)
        noun = name.split()[1].lower()  # a Smart Turtle gets the turtle
        avatar = noun if noun in AVATARS else secrets.choice(AVATARS)
        conn.execute("INSERT INTO accounts (key_hash, name, avatar, created_at) VALUES (?, ?, ?, ?)",
                     (_hash(key), name, avatar, _now()))
    return key


def account_for(key: str | None) -> dict | None:
    if not key:
        return None
    with _db("DEFERRED") as conn:
        row = conn.execute("SELECT * FROM accounts WHERE key_hash = ?", (_hash(key),)).fetchone()
        return dict(row) if row else None


def speaks_from(account) -> str | None:
    """When a new account may start to comment and vote; None once it can."""
    if account["created_at"] <= _hours_ago(WAIT_HOURS):
        return None
    return _iso(datetime.fromisoformat(account["created_at"]) + timedelta(hours=WAIT_HOURS))


def _speaker(conn: sqlite3.Connection, account_id: int) -> None:
    account = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if account is None or speaks_from(account):
        raise Refused(403, "account-new")


# --- The account ---------------------------------------------------------------

def _free_name(conn: sqlite3.Connection) -> str:
    for attempt in itertools.count():
        name = names.invent(crowded=attempt >= 10)
        if not conn.execute("SELECT 1 FROM accounts WHERE name = ?", (name,)).fetchone():
            return name


def reroll_name(account: dict) -> str:
    """Another random name, only while the account cannot comment yet: nobody has
    seen the first one, so changing it cannot mislead anyone."""
    if not speaks_from(account):
        raise Refused(403, "name-fixed")
    with _db() as conn:
        name = _free_name(conn)
        conn.execute("UPDATE accounts SET name = ? WHERE id = ?", (name, account["id"]))
    return name


def set_avatar(account_id: int, avatar: str) -> None:
    if avatar not in AVATARS:
        raise Refused(422, "avatar")
    with _db() as conn:
        conn.execute("UPDATE accounts SET avatar = ? WHERE id = ?", (avatar, account_id))


def accept_rules(account_id: int) -> None:
    """The reader accepts the community rules, once, before the first comment."""
    with _db() as conn:
        conn.execute("UPDATE accounts SET rules_at = COALESCE(rules_at, ?) WHERE id = ?", (_now(), account_id))


def delete_account(account_id: int) -> None:
    """Removes the account and, by cascade, its books, comments and votes."""
    with _db() as conn:
        conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))


def export(account_id: int) -> dict:
    """Everything stored about the account."""
    with _db() as conn:
        account = conn.execute("SELECT name, avatar, created_at, rules_at FROM accounts WHERE id = ?", (account_id,)).fetchone()
        comments = conn.execute("SELECT id, work_id, text, created_at, hidden FROM comments WHERE account_id = ? "
                                "ORDER BY id", (account_id,)).fetchall()
        return {**dict(account), "books": _books(conn, account_id),
                "blocked": [b["name"] for b in _blocked(conn, account_id)], "comments": [dict(c) for c in comments],
                "votes": [dict(v) for v in conn.execute(
                    "SELECT comment_id, value FROM comment_votes WHERE account_id = ?", (account_id,))]}


# --- Books ---------------------------------------------------------------------

def _books(conn: sqlite3.Connection, account_id: int) -> list[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT edition_id AS edition, block, fraction, read_at AS at FROM account_books "
        "WHERE account_id = ? ORDER BY read_at DESC", (account_id,))]


def sync_books(account_id: int, books: list[dict]) -> list[dict]:
    """Merge a device's positions and return them all; for each edition the latest reading wins."""
    now = int(time.time() * 1000)
    with _db() as conn:
        for book in books:
            conn.execute(
                "INSERT INTO account_books (account_id, edition_id, block, fraction, read_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (account_id, edition_id) DO UPDATE SET block = excluded.block, "
                "fraction = excluded.fraction, read_at = excluded.read_at WHERE excluded.read_at > read_at",
                # A clock running ahead must not win for ever.
                (account_id, book["edition"], book["block"], book["fraction"], min(book["at"], now)))
        conn.execute("DELETE FROM account_books WHERE account_id = ? AND edition_id NOT IN (SELECT edition_id "
                     "FROM account_books WHERE account_id = ? ORDER BY read_at DESC LIMIT ?)",
                     (account_id, account_id, MAX_BOOKS))
        return _books(conn, account_id)


# --- Blocked readers -------------------------------------------------------------

def _blocked(conn: sqlite3.Connection, account_id: int) -> list[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT a.name, a.avatar FROM account_blocks b JOIN accounts a ON a.id = b.blocked_id "
        "WHERE b.account_id = ? ORDER BY a.name", (account_id,))]


def blocked(account_id: int) -> list[dict]:
    with _db("DEFERRED") as conn:
        return _blocked(conn, account_id)


def block_author(comment_id: int, account_id: int) -> None:
    """Stop seeing the comments of whoever wrote this one. The other reader is not told."""
    with _db() as conn:
        author = _author(conn, comment_id)
        if author == account_id:
            raise Refused(403, "own-comment")
        conn.execute("INSERT OR IGNORE INTO account_blocks (account_id, blocked_id) VALUES (?, ?)", (account_id, author))


def unblock(name: str, account_id: int) -> None:
    with _db() as conn:
        conn.execute("DELETE FROM account_blocks WHERE account_id = ? "
                     "AND blocked_id = (SELECT id FROM accounts WHERE name = ?)", (account_id, name))


# --- Comments ------------------------------------------------------------------

def _author(conn: sqlite3.Connection, comment_id: int) -> int:
    row = conn.execute("SELECT account_id FROM comments WHERE id = ? AND hidden = 0", (comment_id,)).fetchone()
    if row is None:
        raise Refused(404, "comment")
    return row["account_id"]



# What a reader sees of a work: neither hidden comments nor those of blocked readers.
_VISIBLE = """c.work_id = :work AND c.hidden = 0
    AND c.account_id NOT IN (SELECT blocked_id FROM account_blocks WHERE account_id = :reader)"""
_COMMENT = f"""
SELECT * FROM (
    SELECT c.id, a.name, a.avatar, c.text, c.created_at, c.account_id = :reader AS mine,
           (SELECT COALESCE(SUM(value), 0) FROM comment_votes WHERE comment_id = c.id) AS score,
           (SELECT value FROM comment_votes WHERE comment_id = c.id AND account_id = :reader) AS my_vote
    FROM comments c JOIN accounts a ON a.id = c.account_id WHERE {_VISIBLE})
"""


def comments(work_id: int, account_id: int | None = None, before: int | None = None) -> dict:
    """The best-voted comments (`top`, first page only) and a page of the others,
    newest first. `next` continues it through `before`."""
    values = {"work": work_id, "reader": account_id, "before": before or 2**62,
              "score": TOP_SCORE, "top": TOP_COMMENTS, "size": PAGE_SIZE + 1}
    with _db("DEFERRED") as conn:
        top = conn.execute(f"{_COMMENT} WHERE score >= :score ORDER BY score DESC, id DESC LIMIT :top", values).fetchall()
        apart = ",".join(str(r["id"]) for r in top)
        rows = conn.execute(f"{_COMMENT} WHERE id < :before AND id NOT IN ({apart}) ORDER BY id DESC LIMIT :size",
                            values).fetchall()
        count = conn.execute(f"SELECT COUNT(*) FROM comments c WHERE {_VISIBLE}", values).fetchone()[0]
    page = rows[:PAGE_SIZE]

    def public(row: sqlite3.Row) -> dict:
        return {**dict(row), "mine": bool(row["mine"]), "my_vote": row["my_vote"] or 0}

    return {
        "count": count,
        "top": [] if before else [public(r) for r in top],
        "comments": [public(r) for r in page],
        "next": page[-1]["id"] if len(rows) > PAGE_SIZE else None,
    }


def comments_by(account_id: int) -> list[dict]:
    """The reader's own comments, newest first, also those no longer shown."""
    with _db("DEFERRED") as conn:
        return [{**dict(row), "hidden": bool(row["hidden"])} for row in conn.execute(
            "SELECT id, work_id AS work, text, created_at, hidden, (SELECT COALESCE(SUM(value), 0) "
            "FROM comment_votes WHERE comment_id = comments.id) AS score "
            "FROM comments WHERE account_id = ? ORDER BY id DESC", (account_id,))]


def add_comment(work_id: int, account_id: int, text: str) -> None:
    text = clean(text)
    if not 1 <= len(text) <= COMMENT_LENGTH:
        raise Refused(422, "comment")
    with _db() as conn:
        _speaker(conn, account_id)
        if conn.execute("SELECT rules_at FROM accounts WHERE id = ?", (account_id,)).fetchone()[0] is None:
            raise Refused(403, "rules")
        recent = conn.execute("SELECT COUNT(*) FROM comments WHERE account_id = ? AND created_at > ?",
                              (account_id, _hours_ago(1))).fetchone()[0]
        if recent >= COMMENTS_PER_HOUR:
            raise Refused(429, "too-many-comments")
        conn.execute("INSERT INTO comments (work_id, account_id, text, created_at) VALUES (?, ?, ?, ?)",
                     (work_id, account_id, text, _now()))


def delete_comment(comment_id: int, account_id: int) -> None:
    with _db() as conn:
        if not conn.execute("DELETE FROM comments WHERE id = ? AND account_id = ?",
                            (comment_id, account_id)).rowcount:
            raise Refused(404, "comment")


def vote_comment(comment_id: int, account_id: int, value: int) -> dict:
    """Vote for (1) or against (-1) a comment, or withdraw the vote (0). At
    HIDE_SCORE it stops showing; it is not deleted, so a moderator can restore it."""
    with _db() as conn:
        _speaker(conn, account_id)
        if _author(conn, comment_id) == account_id:
            raise Refused(403, "own-comment")
        if value:
            conn.execute("INSERT INTO comment_votes (comment_id, account_id, value) VALUES (?, ?, ?) "
                         "ON CONFLICT (comment_id, account_id) DO UPDATE SET value = excluded.value",
                         (comment_id, account_id, value))
        else:
            conn.execute("DELETE FROM comment_votes WHERE comment_id = ? AND account_id = ?", (comment_id, account_id))
        score = conn.execute("SELECT COALESCE(SUM(value), 0) FROM comment_votes WHERE comment_id = ?",
                             (comment_id,)).fetchone()[0]
        if score <= HIDE_SCORE:
            conn.execute("UPDATE comments SET hidden = 1 WHERE id = ?", (comment_id,))
        return {"score": score, "my_vote": value, "hidden": score <= HIDE_SCORE}


def report_comment(comment_id: int) -> None:
    """Anyone may report, with or without an account. It only counts: a person decides."""
    with _db() as conn:
        if not conn.execute("UPDATE comments SET reports = reports + 1 WHERE id = ? AND hidden = 0",
                            (comment_id,)).rowcount:
            raise Refused(404, "comment")


def report_author(comment_id: int) -> None:
    """Report the reader, not the comment: a name or a pattern across several of them."""
    with _db() as conn:
        conn.execute("UPDATE accounts SET reports = reports + 1 WHERE id = ?", (_author(conn, comment_id),))


# --- Moderation (command line) ---------------------------------------------------

def set_hidden(comment_id: int, hidden: bool) -> bool:
    """Restoring a comment settles its reports and the votes against it."""
    with _db() as conn:
        if not hidden:
            conn.execute("DELETE FROM comment_votes WHERE comment_id = ? AND value < 0", (comment_id,))
        return bool(conn.execute("UPDATE comments SET hidden = ?, reports = reports * ? WHERE id = ?",
                                 (hidden, hidden, comment_id)).rowcount)


def reported() -> list[dict]:
    with _db("DEFERRED") as conn:
        return [dict(row) for row in conn.execute(
            "SELECT c.id, c.work_id, c.hidden, c.text, c.reports, a.name, (SELECT COALESCE(SUM(value), 0) "
            "FROM comment_votes WHERE comment_id = c.id) AS score FROM comments c "
            "JOIN accounts a ON a.id = c.account_id WHERE c.reports > 0 OR c.hidden "
            "ORDER BY c.hidden, c.reports DESC, c.id")]


def reported_readers() -> list[dict]:
    with _db("DEFERRED") as conn:
        return [dict(row) for row in conn.execute(
            "SELECT name, reports, (SELECT COUNT(*) FROM comments WHERE account_id = accounts.id) AS comments "
            "FROM accounts WHERE reports > 0 ORDER BY reports DESC, name")]


def settle_reader(name: str, remove: bool) -> bool:
    with _db() as conn:
        return bool(conn.execute("DELETE FROM accounts WHERE name = ?" if remove
                                 else "UPDATE accounts SET reports = 0 WHERE name = ?", (name,)).rowcount)


def main(args: list[str]) -> int:
    init()
    if args == ["reports"]:
        for c in reported():
            print(f"#{c['id']}{' (hidden)' if c['hidden'] else ''} · work {c['work_id']} · {c['name']} · "
                  f"{c['reports']} report(s) · score {c['score']}\n    "
                  + c["text"].replace("\n", "\n    "))
        for r in reported_readers():
            print(f"reader {r['name']} · {r['reports']} report(s) · {r['comments']} comment(s)")
        return 0
    if len(args) == 2 and args[0] in ("clear", "remove"):
        if settle_reader(args[1], args[0] == "remove"):
            return 0
        print("no such reader", file=sys.stderr)
        return 1
    if len(args) == 2 and args[0] in ("hide", "restore") and args[1].isdigit():
        if set_hidden(int(args[1]), args[0] == "hide"):
            return 0
        print("no such comment", file=sys.stderr)
        return 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
