"""Push the two alarms only the watcher can see to the owner through ntfy.

- Funds leaving a wallet (urgent, once per transfer, as soon as it is seen).
- A wallet whose ledger does not match the chain (once, and once when it clears).

A stopped or failing watcher is caught from outside: the GitHub check in
scrollia-web fails when GET /donations/fund is stale. Messages carry no hashes
or addresses. The topic name is the secret, read from `ntfy-topic` beside the
code (deployed from infra/, never in git); without it alerts are off.
"""
from __future__ import annotations

import os
import sys
import urllib.request
from pathlib import Path

from . import store

TOPIC_FILE = Path(os.environ.get("SCROLLIA_NTFY_TOPIC_FILE")
                  or Path(__file__).resolve().parent.parent / "ntfy-topic")


def topic() -> str | None:
    try:
        return TOPIC_FILE.read_text().strip() or None
    except OSError:
        return None


def send(name: str, title: str, message: str, priority: str) -> None:
    request = urllib.request.Request(f"https://ntfy.sh/{name}", data=message.encode(), method="POST",
                                     headers={"Title": title, "Priority": priority})
    with urllib.request.urlopen(request, timeout=10):
        pass


def _active(conn, config: dict) -> dict[str, tuple[str, str, str]]:
    """Alarms that hold now: key → (title, message, priority)."""
    found = {}
    for r in conn.execute("SELECT id, asset FROM transfers WHERE direction='out' AND status != 'dropped'"):
        found[f"out:{r['id']}"] = ("Scrollia: funds LEFT a wallet",
                                   f"Outgoing transfer on {r['asset']}. If you did not move it, act now.", "urgent")
    for a in config["assets"]:
        check = conn.execute("SELECT ok FROM checks WHERE asset=? ORDER BY id DESC LIMIT 1", (a["id"],)).fetchone()
        if check and not check["ok"]:
            found[f"mismatch:{a['id']}"] = ("Scrollia: ledger mismatch",
                                            f"{a['id']}: the ledger does not match the chain.", "high")
    return found


def notify(conn, config: dict, post=send) -> int:
    """Send new alarms and clearances; returns how many went out."""
    name = topic()
    if not name:
        return 0
    first = conn.execute("SELECT 1 FROM sqlite_master WHERE name='alerts'").fetchone() is None
    conn.execute("CREATE TABLE IF NOT EXISTS alerts (key TEXT PRIMARY KEY)")
    active = _active(conn, config)
    if first:  # turning alerts on must not replay past outflows
        with store.Tx(conn):
            conn.executemany("INSERT INTO alerts VALUES (?)", [(k,) for k in active if k.startswith("out:")])
    sent = {r["key"] for r in conn.execute("SELECT key FROM alerts")}
    todo = [(k, *active[k]) for k in active if k not in sent]
    todo += [(k, "Scrollia: resolved", f"{k[len('mismatch:'):]}: matches the chain again.", "low")
             for k in sent if k.startswith("mismatch:") and k not in active]
    count = 0
    for key, title, message, priority in todo:
        try:
            post(name, title, message, priority)
        except (OSError, ValueError) as exc:  # retried on the next pass
            print(f"alerts: {key}: {exc}", file=sys.stderr)
            continue
        with store.Tx(conn):
            if key in active:
                conn.execute("INSERT INTO alerts VALUES (?)", (key,))
            else:
                conn.execute("DELETE FROM alerts WHERE key=?", (key,))
        count += 1
    return count
