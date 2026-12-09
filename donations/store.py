"""donations.db: what arrived at (and left) Scrollia's public donation addresses.

Watch-only. Amounts are integers in the asset's smallest unit (satoshi, wei,
USDC/USDT micro-units), stored as text so 18-decimal values never pass through
floats. A transfer is unique per (asset, tx_hash, log_index, direction), so a
watcher that sees the same transaction twice never counts it twice.

`transfers` holds the current state of each transfer; every state change is
appended to `transfer_events`, which is never updated or deleted, so the
history of a dropped or re-mined transaction stays auditable. Sender addresses
are not stored: the record identifies the payment, not the person.
"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path

from . import expenses

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.environ.get("SCROLLIA_DONATIONS_DB", BASE_DIR / "donations.db"))
SCHEMA_VERSION = 1

PENDING, CONFIRMED, DROPPED = "pending", "confirmed", "dropped"

SCHEMA = """
CREATE TABLE IF NOT EXISTS transfers (
    id INTEGER PRIMARY KEY,
    asset TEXT NOT NULL,
    tx_hash TEXT NOT NULL,
    log_index INTEGER NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    amount TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'confirmed', 'dropped')),
    block INTEGER,
    block_time TEXT,
    first_seen TEXT NOT NULL,
    confirmed_at TEXT,
    usd_cents INTEGER,
    fx_rate TEXT,
    fx_source TEXT,
    fx_at TEXT,
    UNIQUE (asset, tx_hash, log_index, direction)
);
CREATE TABLE IF NOT EXISTS transfer_events (
    id INTEGER PRIMARY KEY,
    transfer_id INTEGER NOT NULL REFERENCES transfers (id),
    at TEXT NOT NULL,
    status TEXT NOT NULL,
    block INTEGER,
    note TEXT
);
CREATE TABLE IF NOT EXISTS cursors (
    asset TEXT PRIMARY KEY,
    position INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS checks (
    id INTEGER PRIMARY KEY,
    asset TEXT NOT NULL,
    at TEXT NOT NULL,
    chain_balance TEXT NOT NULL,
    ledger_balance TEXT NOT NULL,
    ok INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS strays (
    key TEXT PRIMARY KEY,
    network TEXT NOT NULL,
    symbol TEXT NOT NULL,
    decimals INTEGER NOT NULL,
    balance TEXT NOT NULL,
    first_seen TEXT,
    checked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    asset TEXT PRIMARY KEY,
    ok_at TEXT,
    error_at TEXT,
    error TEXT
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def connect(path: Path | None = None, readonly: bool = False) -> sqlite3.Connection:
    path = Path(path or DB_PATH)
    if readonly:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=10, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA)
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    conn.row_factory = sqlite3.Row
    return conn


class Tx:
    """BEGIN IMMEDIATE … COMMIT, rolled back on error."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, kind, *_):
        self.conn.execute("ROLLBACK" if kind else "COMMIT")
        return False


def _event(conn, transfer_id: int, status: str, block: int | None, note: str | None = None) -> None:
    conn.execute(
        "INSERT INTO transfer_events (transfer_id, at, status, block, note) VALUES (?, ?, ?, ?, ?)",
        (transfer_id, now(), status, block, note),
    )


def record_seen(conn, asset: str, seen) -> str:
    """Insert a newly seen transfer or refresh its block. Returns what changed."""
    row = conn.execute(
        "SELECT id, status, block, amount FROM transfers WHERE asset=? AND tx_hash=? AND log_index=? AND direction=?",
        (asset, seen.tx_hash, seen.log_index, seen.direction),
    ).fetchone()
    if row is None:
        cur = conn.execute(
            """INSERT INTO transfers (asset, tx_hash, log_index, direction, amount, status, block,
                                      block_time, first_seen)
               VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)""",
            (asset, seen.tx_hash, seen.log_index, seen.direction, str(seen.amount), seen.block,
             seen.block_time, now()),
        )
        _event(conn, cur.lastrowid, PENDING, seen.block, "detected")
        return "new"
    if int(row["amount"]) != seen.amount:
        # A transaction's amount cannot change; a different value means a parser bug.
        raise ValueError(f"{asset} {seen.tx_hash}: amount changed {row['amount']} → {seen.amount}")
    if row["status"] == DROPPED:
        conn.execute("UPDATE transfers SET status='pending', block=?, block_time=COALESCE(?, block_time) WHERE id=?",
                     (seen.block, seen.block_time, row["id"]))
        _event(conn, row["id"], PENDING, seen.block, "seen again after drop")
        return "revived"
    if row["status"] == PENDING and seen.block is not None and seen.block != row["block"]:
        conn.execute("UPDATE transfers SET block=?, block_time=COALESCE(?, block_time) WHERE id=?",
                     (seen.block, seen.block_time, row["id"]))
        _event(conn, row["id"], PENDING, seen.block, "block changed" if row["block"] else "mined")
        return "moved"
    return "known"


def pending(conn, asset: str) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM transfers WHERE asset=? AND status='pending' ORDER BY id", (asset,)).fetchall()


def confirm(conn, transfer_id: int, block: int | None, usd: tuple | None) -> None:
    cents = rate = source = at = None
    if usd:
        cents, rate, source, at = usd
    conn.execute(
        """UPDATE transfers SET status='confirmed', confirmed_at=?, block=COALESCE(?, block),
                  usd_cents=?, fx_rate=?, fx_source=?, fx_at=? WHERE id=?""",
        (now(), block, cents, rate, source, at, transfer_id),
    )
    _event(conn, transfer_id, CONFIRMED, block)


def set_usd(conn, transfer_id: int, usd: tuple) -> None:
    cents, rate, source, at = usd
    conn.execute("UPDATE transfers SET usd_cents=?, fx_rate=?, fx_source=?, fx_at=? WHERE id=?",
                 (cents, rate, source, at, transfer_id))


def drop(conn, transfer_id: int, note: str) -> None:
    conn.execute("UPDATE transfers SET status='dropped' WHERE id=?", (transfer_id,))
    _event(conn, transfer_id, DROPPED, None, note)


def move_block(conn, transfer_id: int, block: int | None) -> None:
    conn.execute("UPDATE transfers SET block=? WHERE id=?", (block, transfer_id))
    _event(conn, transfer_id, PENDING, block, "block changed")


def cursor(conn, asset: str) -> int | None:
    row = conn.execute("SELECT position FROM cursors WHERE asset=?", (asset,)).fetchone()
    return int(row[0]) if row else None


def set_cursor(conn, asset: str, position: int) -> None:
    conn.execute(
        "INSERT INTO cursors (asset, position, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT (asset) DO UPDATE SET position=excluded.position, updated_at=excluded.updated_at",
        (asset, position, now()),
    )


def balance(conn, asset: str, include_pending: bool = True) -> int:
    states = ("pending", "confirmed") if include_pending else ("confirmed",)
    total = 0
    for row in conn.execute(
        f"SELECT direction, amount FROM transfers WHERE asset=? AND status IN ({','.join('?' * len(states))})",
        (asset, *states),
    ):
        total += int(row["amount"]) * (1 if row["direction"] == "in" else -1)
    return total


def record_check(conn, asset: str, chain: int, ledger: int) -> bool:
    ok = chain == ledger
    conn.execute(
        "INSERT INTO checks (asset, at, chain_balance, ledger_balance, ok) VALUES (?, ?, ?, ?, ?)",
        (asset, now(), str(chain), str(ledger), int(ok)),
    )
    return ok


def record_run(conn, asset: str, error: str | None) -> None:
    if error is None:
        conn.execute("INSERT INTO runs (asset, ok_at) VALUES (?, ?) "
                     "ON CONFLICT (asset) DO UPDATE SET ok_at=excluded.ok_at", (asset, now()))
    else:
        conn.execute("INSERT INTO runs (asset, error_at, error) VALUES (?, ?, ?) "
                     "ON CONFLICT (asset) DO UPDATE SET error_at=excluded.error_at, error=excluded.error",
                     (asset, now(), error[:500]))


def record_stray(conn, key: str, network: str, symbol: str, decimals: int, amount: int) -> bool:
    """Store the latest balance on an unannounced network. True the first time it is non-zero."""
    row = conn.execute("SELECT first_seen FROM strays WHERE key=?", (key,)).fetchone()
    first = bool(amount) and not (row and row["first_seen"])
    conn.execute(
        "INSERT INTO strays (key, network, symbol, decimals, balance, first_seen, checked_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (key) DO UPDATE SET network=excluded.network, "
        "symbol=excluded.symbol, decimals=excluded.decimals, balance=excluded.balance, "
        "first_seen=COALESCE(strays.first_seen, excluded.first_seen), checked_at=excluded.checked_at",
        (key, network, symbol, decimals, str(amount), now() if amount else None, now()),
    )
    return first


def record_balance_change(conn, asset: str, delta: int, usd: tuple | None) -> None:
    """A balance change on an unannounced network, booked as a confirmed movement.
    There is no transaction hash: the key is the detection time."""
    at = now()
    cents = rate = source = fx_at = None
    if usd:
        cents, rate, source, fx_at = usd
    cur = conn.execute(
        """INSERT INTO transfers (asset, tx_hash, log_index, direction, amount, status, block, block_time,
                                  first_seen, confirmed_at, usd_cents, fx_rate, fx_source, fx_at)
           VALUES (?, ?, 0, ?, ?, 'confirmed', NULL, ?, ?, ?, ?, ?, ?, ?)""",
        (asset, f"balance@{at}", "in" if delta > 0 else "out", str(abs(delta)), at, at, at,
         cents, rate, source, fx_at),
    )
    _event(conn, cur.lastrowid, CONFIRMED, None, "balance change on an unannounced network")


def strays(conn) -> list[sqlite3.Row]:
    """Non-zero balances on unannounced networks (empty if the watcher never created the table)."""
    try:
        return conn.execute("SELECT * FROM strays WHERE balance != '0' ORDER BY network, symbol").fetchall()
    except sqlite3.OperationalError:
        return []


def units(amount: int, decimals: int) -> str:
    """Integer minimal units → plain decimal string without trailing zeros."""
    value = Decimal(amount).scaleb(-decimals)
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def usd_value(amount: int, decimals: int, rate: Decimal) -> int:
    """USD cents, banker's rounding."""
    return int((Decimal(amount).scaleb(-decimals) * rate * 100).quantize(Decimal(1), rounding=ROUND_HALF_EVEN))


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def fund_summary(conn, config: dict, stale_after: int = 900, today=None) -> dict | None:
    """Public aggregates only: balances per asset and monthly USD totals of what
    came in. No transaction hashes, dates or amounts of single donations."""
    runs = {r["asset"]: r for r in conn.execute("SELECT * FROM runs")}
    watched = config["assets"]
    ok_times = [runs[a["id"]]["ok_at"] for a in watched if a["id"] in runs and runs[a["id"]]["ok_at"]]
    assets = watched + _stray_assets(conn, config)
    if not ok_times:
        return None
    updated = min(ok_times)  # the oldest successful check among the watched assets
    months: dict[str, int] = {}
    received_cents = 0
    usd_complete = True
    out = []
    for asset in assets:
        aid, decimals = asset["id"], asset["decimals"]
        received = sent = pend = 0
        pend_count = 0
        for row in conn.execute("SELECT * FROM transfers WHERE asset=? AND status!='dropped'", (aid,)):
            amount = int(row["amount"])
            if row["status"] == PENDING:
                if row["direction"] == "in":
                    pend += amount
                    pend_count += 1
                continue
            if row["direction"] == "out":
                sent += amount
                continue
            received += amount
            if row["usd_cents"] is None:
                usd_complete = False
                continue
            received_cents += row["usd_cents"]
            month = (row["block_time"] or row["confirmed_at"])[:7]
            months[month] = months.get(month, 0) + row["usd_cents"]
        check = {"ok": True} if asset.get("stray") else \
            conn.execute("SELECT ok FROM checks WHERE asset=? ORDER BY id DESC LIMIT 1", (aid,)).fetchone()
        out.append({
            "id": aid,
            "symbol": asset["symbol"],
            "network": asset["network"],
            "balance": units(received - sent, decimals),
            "received": units(received, decimals),
            "pending": units(pend, decimals),
            "pending_count": pend_count,
            "reconciled": bool(check["ok"]) if check else None,
            "explorer": asset.get("explorer"),
            # Monero view keys see income only: balance is "received" there.
            "incoming_only": bool(asset.get("incoming_only")),
        })
    from . import kofi  # card and PayPal donations: gross, in USD (donations/kofi.py)
    kofi_row, kofi_months = kofi.summary(conn)
    if kofi_row:
        out.append(kofi_row)
        for m, c in kofi_months.items():
            months[m] = months.get(m, 0) + c
            received_cents += c
    stale = len(ok_times) < len(watched) or \
        (datetime.now(timezone.utc) - _parse_time(updated)).total_seconds() > stale_after
    summary = {
        "currency": "USD",
        "since": config.get("since", "")[:7],
        "updated": updated,
        "stale": stale,
        "usd_complete": usd_complete,
        "totals": {"received": received_cents / 100},
        "months": [{"month": m, "in": c / 100} for m, c in sorted(months.items())],
        "assets": out,
    }
    costs = expenses.summarize(config.get("expenses"), today)
    if costs:
        current = (today or datetime.now(timezone.utc).date()).isoformat()[:7]
        spent_by_month = costs["months"]
        start = min([m for m in (costs["chart_since"],) if m] + list(months) or [current])
        summary["totals"]["spent"] = costs["spent"] / 100
        summary["totals"]["paid_by_founder"] = costs["paid_by_founder"] / 100
        # Every month from the chart start, so a month without movements shows as empty, not skipped.
        summary["months"] = [{"month": m, "in": months.get(m, 0) / 100, "out": spent_by_month.get(m, 0) / 100}
                             for m in _month_range(start, current)]
        summary["costs_since"] = costs["since"]
        summary["movements"] = costs["movements"]
        summary["estimates"] = costs["estimates"]
        summary["unmeasured"] = costs["unmeasured"]
    return summary


def _month_range(start: str, end: str) -> list[str]:
    year, month = map(int, start.split("-"))
    out = []
    while f"{year:04d}-{month:02d}" <= end:
        out.append(f"{year:04d}-{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return out


def _stray_assets(conn, config: dict) -> list[dict]:
    """Unannounced networks that ever held funds, shaped like watched assets.
    Same address, still Scrollia's money: they count like any other wallet."""
    explorers = {n["id"]: n.get("explorer") for n in (config.get("strays") or {}).get("networks", [])}
    address = (config.get("strays") or {}).get("address", "")
    try:
        rows = conn.execute("SELECT * FROM strays WHERE first_seen IS NOT NULL ORDER BY network, symbol").fetchall()
    except sqlite3.OperationalError:
        return []
    out = []
    for r in rows:
        network_id = r["key"].split(":", 1)[0]
        template = explorers.get(network_id)
        out.append({"id": f"stray:{r['key']}", "symbol": r["symbol"], "network": r["network"],
                    "decimals": r["decimals"], "explorer": template.format(address=address) if template else None,
                    "stray": True})
    return out
