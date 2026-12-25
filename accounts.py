"""Optional reader accounts: sign-in by e-mail code, reading progress and comments.

Everything else in Scrollia works without an account. The tables live in
community.db beside the ratings. Codes and session tokens are stored only as
SHA-256 hashes; an e-mail address is never published.

Moderation, on the machine that holds the database:

    python3 accounts.py reports      reported and hidden comments
    python3 accounts.py hide ID      stop showing a comment
    python3 accounts.py restore ID   show it again
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import sys
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone
from email.message import EmailMessage

import ratings

CODE_MINUTES = 10
CODE_ATTEMPTS = 5
CODES_PER_HOUR = 5          # per address
CODES_PER_HOUR_ALL = 300    # whole service: caps what an attacker can make us send
SESSION_DAYS = 90           # since the session was last used
COMMENTS_PER_HOUR = 10      # per account
NAME_LENGTH = (2, 40)
COMMENT_LENGTH = 1000
PAGE_SIZE = 20
TOP_SCORE = 5               # votes for minus against that put a comment first
TOP_COMMENTS = 3
HIDE_SCORE = -5             # and those that hide it
MAX_BOOKS = 1000            # per account

EMAIL = re.compile(r"[^@\s]{1,64}@[^@\s.]+(\.[^@\s.]+)+")

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    name TEXT,
    name_key TEXT UNIQUE,            -- folded name: no two readers look the same
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS login_codes (
    challenge_hash TEXT PRIMARY KEY, -- secret kept by the browser that asked
    email TEXT NOT NULL,
    code_hash TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    used_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS account_books (
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    edition_id INTEGER NOT NULL,
    block INTEGER NOT NULL,          -- position, as the web reader counts it
    fraction REAL NOT NULL,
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

# The code goes first in the subject so it can be read in the notification.
MAIL = {
    "es": ("{code} es tu código de Scrollia",
           "Tu código para entrar en Scrollia es {code}\n\nCaduca en {minutes} minutos. "
           "Si no lo has pedido, ignora este correo: nadie puede entrar sin el código."),
    "en": ("{code} is your Scrollia code",
           "Your code to sign in to Scrollia is {code}\n\nIt expires in {minutes} minutes. "
           "If you did not ask for it, ignore this message: nobody can sign in without the code."),
    "fr": ("{code} est votre code Scrollia",
           "Votre code pour vous connecter à Scrollia est {code}\n\nIl expire dans {minutes} minutes. "
           "Si vous ne l’avez pas demandé, ignorez ce message : personne ne peut se connecter sans le code."),
    "de": ("{code} ist dein Scrollia-Code",
           "Dein Code für die Anmeldung bei Scrollia lautet {code}\n\nEr läuft in {minutes} Minuten ab. "
           "Falls du ihn nicht angefordert hast, ignoriere diese Nachricht: Ohne den Code kann sich niemand anmelden."),
    "pt": ("{code} é o teu código do Scrollia",
           "O teu código para entrar no Scrollia é {code}\n\nExpira em {minutes} minutos. "
           "Se não o pediste, ignora esta mensagem: ninguém pode entrar sem o código."),
    "it": ("{code} è il tuo codice Scrollia",
           "Il tuo codice per accedere a Scrollia è {code}\n\nScade tra {minutes} minuti. "
           "Se non l’hai chiesto, ignora questo messaggio: nessuno può accedere senza il codice."),
    "zh": ("{code} 是你的 Scrollia 验证码",
           "你的 Scrollia 登录验证码是 {code}\n\n验证码将在 {minutes} 分钟后失效。"
           "如果不是你本人请求的，请忽略此邮件：没有验证码，任何人都无法登录。"),
}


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
    finally:
        conn.close()


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _code_hash(challenge: str, code: str) -> str:
    """Six digits are guessable from a bare hash; the challenge, which only the browser has, is the salt."""
    return _hash(f"{challenge}:{code}")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _hour_ago() -> str:
    return datetime.fromtimestamp(time.time() - 3600, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def clean(text: str) -> str:
    """Plain text without control or invisible direction characters, which could
    disguise a name or reorder the page. Joiners stay: emoji and some scripts need them."""
    text = unicodedata.normalize("NFC", text.replace("\r\n", "\n"))
    kept = "".join(c for c in text
                   if c in "\n\u200c\u200d" or unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Co", "Cn"))
    return re.sub(r"\n{3,}", "\n\n", kept).strip()


# --- Sign-in -------------------------------------------------------------------

def mail_mode() -> str | None:
    """How codes are delivered: "smtp", "console" (local testing only) or None (accounts are off)."""
    if os.environ.get("SCROLLIA_SMTP_HOST"):
        return "smtp"
    return "console" if os.environ.get("SCROLLIA_ACCOUNTS_CONSOLE") == "1" else None


def send_code(email: str, code: str, lang: str) -> None:
    subject, body = (part.format(code=code, minutes=CODE_MINUTES) for part in MAIL.get(lang, MAIL["en"]))
    if mail_mode() == "console":
        print(f"\n*** Scrollia: code for {email}: {code} ***\n", flush=True)
        return
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = os.environ.get("SCROLLIA_SMTP_FROM", "Scrollia <contact@scrollia.org>")
    message["To"] = email
    message.set_content(body)
    host, port = os.environ["SCROLLIA_SMTP_HOST"], int(os.environ.get("SCROLLIA_SMTP_PORT", "465"))
    # Always encrypted: TLS from the start on 465, STARTTLS on any other port.
    tls = ssl.create_default_context()
    with (smtplib.SMTP_SSL(host, port, timeout=10, context=tls) if port == 465
          else smtplib.SMTP(host, port, timeout=10)) as smtp:
        if port != 465:
            smtp.starttls(context=tls)
        if user := os.environ.get("SCROLLIA_SMTP_USER"):
            smtp.login(user, os.environ.get("SCROLLIA_SMTP_PASSWORD", ""))
        smtp.send_message(message)


def request_code(email: str, lang: str = "en") -> str:
    """Send a code and return the challenge the browser must present with it.
    The answer is the same whether or not the address has an account."""
    if mail_mode() is None:
        raise Refused(503, "accounts-off")
    email = email.strip().lower()
    if len(email) > 254 or not email.isascii() or not email.isprintable() or not EMAIL.fullmatch(email):
        raise Refused(422, "email")
    challenge, code = secrets.token_urlsafe(32), f"{secrets.randbelow(10**6):06d}"
    now = int(time.time())
    with _db() as conn:
        conn.execute("DELETE FROM login_codes WHERE created_at < ?", (now - 3600,))
        conn.execute("DELETE FROM sessions WHERE used_at < ?", (now - SESSION_DAYS * 86400,))
        mine, everyone = conn.execute(
            "SELECT COALESCE(SUM(email = ?), 0), COUNT(*) FROM login_codes", (email,)).fetchone()
        if mine >= CODES_PER_HOUR or everyone >= CODES_PER_HOUR_ALL:
            raise Refused(429, "too-many-codes")
        conn.execute("INSERT INTO login_codes (challenge_hash, email, code_hash, created_at) VALUES (?, ?, ?, ?)",
                     (_hash(challenge), email, _code_hash(challenge, code), now))
    try:
        send_code(email, code, lang)
    except (OSError, smtplib.SMTPException) as error:
        print(f"accounts: could not send a code: {type(error).__name__}", file=sys.stderr, flush=True)
        raise Refused(503, "mail") from None
    return challenge


def open_session(challenge: str, code: str) -> str:
    """Exchange a code for a session token, creating the account the first time."""
    now = int(time.time())
    token = secrets.token_urlsafe(32)
    with _db() as conn:
        row = conn.execute("SELECT * FROM login_codes WHERE challenge_hash = ?", (_hash(challenge),)).fetchone()
        valid = (row is not None and row["attempts"] < CODE_ATTEMPTS
                 and now - row["created_at"] < CODE_MINUTES * 60)
        matches = valid and hmac.compare_digest(row["code_hash"], _code_hash(challenge, code))
        if valid:
            # A used code is spent, and keeps counting towards the hourly limit.
            conn.execute("UPDATE login_codes SET attempts = ? WHERE challenge_hash = ?",
                         (CODE_ATTEMPTS if matches else row["attempts"] + 1, _hash(challenge)))
        if matches:
            conn.execute("INSERT INTO accounts (email, created_at) VALUES (?, ?) ON CONFLICT (email) DO NOTHING",
                         (row["email"], _now()))
            account_id = conn.execute("SELECT id FROM accounts WHERE email = ?", (row["email"],)).fetchone()[0]
            conn.execute("INSERT INTO sessions (token_hash, account_id, used_at) VALUES (?, ?, ?)",
                         (_hash(token), account_id, now))
    # Raised outside the transaction, so a failed attempt is still counted.
    if not matches:
        raise Refused(401, "code")
    return token


def account_for(token: str | None) -> dict | None:
    """The signed-in account, or None. Using a session keeps it alive."""
    if not token:
        return None
    now = int(time.time())
    with _db() as conn:
        row = conn.execute(
            "SELECT a.*, s.used_at FROM sessions s JOIN accounts a ON a.id = s.account_id "
            "WHERE s.token_hash = ? AND s.used_at >= ?", (_hash(token), now - SESSION_DAYS * 86400)).fetchone()
        if row is None:
            return None
        if now - row["used_at"] > 86400:
            conn.execute("UPDATE sessions SET used_at = ? WHERE token_hash = ?", (now, _hash(token)))
        return dict(row)


def close_session(token: str) -> None:
    with _db() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash(token),))


# --- The account ---------------------------------------------------------------

def set_name(account_id: int, name: str) -> str:
    name = " ".join(clean(name).split())
    key = unicodedata.normalize("NFKC", name).casefold()
    if not NAME_LENGTH[0] <= len(name) <= NAME_LENGTH[1] or "@" in key:
        raise Refused(422, "name")
    if "scrollia" in key:  # nobody speaks for the project
        raise Refused(409, "name-taken")
    with _db() as conn:
        try:
            conn.execute("UPDATE accounts SET name = ?, name_key = ? WHERE id = ?", (name, key, account_id))
        except sqlite3.IntegrityError:
            raise Refused(409, "name-taken") from None
    return name


def delete_account(account_id: int) -> None:
    """Removes the account and, by cascade, its sessions, books and comments."""
    with _db() as conn:
        conn.execute("DELETE FROM login_codes WHERE email = (SELECT email FROM accounts WHERE id = ?)", (account_id,))
        conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))


def export(account_id: int) -> dict:
    """Everything stored about the account."""
    with _db() as conn:
        account = conn.execute("SELECT email, name, created_at FROM accounts WHERE id = ?", (account_id,)).fetchone()
        comments = conn.execute("SELECT id, work_id, text, created_at, hidden FROM comments WHERE account_id = ? "
                                "ORDER BY id", (account_id,)).fetchall()
        return {**dict(account), "books": _books(conn, account_id), "comments": [dict(c) for c in comments],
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


# --- Comments ------------------------------------------------------------------

_COMMENT = """
SELECT * FROM (
    SELECT c.id, a.name, c.text, c.created_at, c.account_id = :reader AS mine,
           (SELECT COALESCE(SUM(value), 0) FROM comment_votes WHERE comment_id = c.id) AS score,
           (SELECT value FROM comment_votes WHERE comment_id = c.id AND account_id = :reader) AS my_vote
    FROM comments c JOIN accounts a ON a.id = c.account_id WHERE c.work_id = :work AND c.hidden = 0)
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
        count = conn.execute("SELECT COUNT(*) FROM comments WHERE work_id = ? AND hidden = 0", (work_id,)).fetchone()[0]
    page = rows[:PAGE_SIZE]

    def public(row: sqlite3.Row) -> dict:
        return {**dict(row), "mine": bool(row["mine"]), "my_vote": row["my_vote"] or 0}

    return {
        "count": count,
        "top": [] if before else [public(r) for r in top],
        "comments": [public(r) for r in page],
        "next": page[-1]["id"] if len(rows) > PAGE_SIZE else None,
    }


def add_comment(work_id: int, account_id: int, text: str) -> None:
    text = clean(text)
    if not 1 <= len(text) <= COMMENT_LENGTH:
        raise Refused(422, "comment")
    with _db() as conn:
        name = conn.execute("SELECT name FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if name is None or not name[0]:
            raise Refused(409, "name-missing")
        recent = conn.execute("SELECT COUNT(*) FROM comments WHERE account_id = ? AND created_at > ?",
                              (account_id, _hour_ago())).fetchone()[0]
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
        row = conn.execute("SELECT account_id FROM comments WHERE id = ? AND hidden = 0", (comment_id,)).fetchone()
        if row is None:
            raise Refused(404, "comment")
        if row["account_id"] == account_id:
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


def main(args: list[str]) -> int:
    init()
    if args == ["reports"]:
        for c in reported():
            print(f"#{c['id']}{' (hidden)' if c['hidden'] else ''} · work {c['work_id']} · {c['name']} · "
                  f"{c['reports']} report(s) · score {c['score']}\n    "
                  + c["text"].replace("\n", "\n    "))
        return 0
    if len(args) == 2 and args[0] in ("hide", "restore") and args[1].isdigit():
        if set_hidden(int(args[1]), args[0] == "hide"):
            return 0
        print("no such comment", file=sys.stderr)
        return 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
