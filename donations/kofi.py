"""Ko-fi donations, from its webhook (https://ko-fi.com/manage/webhooks).

Ko-fi POSTs form data with a `data` field holding JSON. We keep only the id,
time, amount and currency: never names, emails or messages. Amounts are gross
(before PayPal or Stripe fees), shown as "Ko-fi · total received". The
verification token is read from `kofi-token` beside the code (deployed from
infra/, never in git); without it every call is refused.
"""
from __future__ import annotations

import hmac
import json
import os
import sqlite3
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import store

# Ko-fi's "Send test" buttons on its webhooks page send this transaction id.
TEST_TRANSACTION = "00000000-1111-2222-3333-444444444444"
TOKEN_FILE = Path(os.environ.get("SCROLLIA_KOFI_TOKEN_FILE")
                  or Path(__file__).resolve().parent.parent / "kofi-token")
SCHEMA = """CREATE TABLE IF NOT EXISTS kofi (
    message_id TEXT PRIMARY KEY,
    at TEXT NOT NULL,
    type TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    currency TEXT NOT NULL
)"""


class Rejected(Exception):
    pass


def _token() -> str | None:
    try:
        return TOKEN_FILE.read_text().strip() or None
    except OSError:
        return None


def record(conn, raw: str) -> bool:
    """Store one webhook `data` payload; False if it was already stored."""
    try:
        data = json.loads(raw)
        cents = int(Decimal(str(data["amount"])) * 100)
        message_id, at = str(data["message_id"]), str(data["timestamp"])[:19] + "Z"
        store._parse_time(at)
    except (ValueError, KeyError, TypeError, InvalidOperation) as exc:
        raise Rejected(f"bad payload: {type(exc).__name__}") from exc
    token = _token()
    if not token or not hmac.compare_digest(str(data.get("verification_token", "")), token):
        raise Rejected("bad token")
    if data.get("kofi_transaction_id") == TEST_TRANSACTION:
        return False  # acknowledged so Ko-fi does not retry, never counted
    if cents <= 0:
        raise Rejected("bad amount")
    conn.execute(SCHEMA)
    with store.Tx(conn):
        cur = conn.execute("INSERT OR IGNORE INTO kofi VALUES (?, ?, ?, ?, ?)",
                           (message_id, at, str(data.get("type", ""))[:40], cents,
                            str(data.get("currency", "")).upper()[:3]))
    return cur.rowcount == 1


def summary(conn) -> tuple[dict | None, dict[str, int]]:
    """The Ko-fi row for GET /donations/fund (USD only) and its USD cents per month."""
    try:
        rows = conn.execute("SELECT at, amount_cents FROM kofi WHERE currency='USD'").fetchall()
    except sqlite3.OperationalError:  # no table until the first donation
        return None, {}
    if not rows:
        return None, {}
    months: dict[str, int] = {}
    for r in rows:
        months[r["at"][:7]] = months.get(r["at"][:7], 0) + r["amount_cents"]
    total = f"{sum(months.values()) / 100:.2f}"
    return {"id": "kofi", "symbol": "USD", "network": "Ko-fi", "balance": total, "received": total,
            "pending": "0", "pending_count": 0, "reconciled": None, "explorer": None,
            "incoming_only": True}, months
