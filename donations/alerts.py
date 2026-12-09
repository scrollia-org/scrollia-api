"""Push alerts to the owner through ntfy after each full watcher pass.

Reads the ledger, so it never changes what the watcher records. Each problem
(a wallet that does not reconcile, an asset failing for a while) alerts once
when it starts and once when it clears. Each transfer alerts once: outgoing
funds urgently, as soon as they are seen, and donations once confirmed.
Messages carry no hashes or addresses; the topic name is the secret, kept in
the `ntfy-topic` file beside the code (deployed from infra/, never in git).
Without that file, alerts are off. A stopped watcher cannot report itself;
the GitHub check of GET /donations/fund covers that.
"""
from __future__ import annotations

import os
import sys
import urllib.request
from datetime import timedelta
from pathlib import Path

from . import store

TOPIC_FILE = Path(os.environ.get("SCROLLIA_NTFY_TOPIC_FILE")
                  or Path(__file__).resolve().parent.parent / "ntfy-topic")
SERVER = os.environ.get("SCROLLIA_NTFY_URL", "https://ntfy.sh").rstrip("/")
FAILING_AFTER = timedelta(minutes=15)


def topic() -> str | None:
    try:
        value = TOPIC_FILE.read_text().strip()
    except OSError:
        return None
    return value or None


def send(name: str, title: str, message: str, priority: str = "default", tags: str = "") -> None:
    request = urllib.request.Request(f"{SERVER}/{name}", data=message.encode(), method="POST",
                                     headers={"Title": title, "Priority": priority, "Tags": tags})
    with urllib.request.urlopen(request, timeout=10):
        pass


def _problems(conn, config: dict) -> dict[str, str]:
    """Active problems now: key → description."""
    found = {}
    limit = store._parse_time(store.now()) - FAILING_AFTER
    for asset in config["assets"]:
        aid = asset["id"]
        check = conn.execute("SELECT ok FROM checks WHERE asset=? ORDER BY id DESC LIMIT 1", (aid,)).fetchone()
        if check and not check["ok"]:
            found[f"mismatch:{aid}"] = f"{aid}: the ledger does not match the chain balance"
        run = conn.execute("SELECT ok_at, error_at, error FROM runs WHERE asset=?", (aid,)).fetchone()
        # runs keeps the last error after later passes succeed: only the latest outcome counts.
        if run and run["error"] and (not run["ok_at"] or (run["error_at"] > run["ok_at"]
                                                          and store._parse_time(run["ok_at"]) < limit)):
            found[f"failing:{aid}"] = f"{aid}: failing for over 15 min ({run['error'][:120]})"
    return found


def _transfers(conn, config: dict):
    """(key, title, message, priority, tags) for every transfer worth one alert."""
    assets = {a["id"]: a for a in config["assets"]}
    assets.update({f"stray:{r['key']}": {"decimals": r["decimals"], "symbol": r["symbol"], "network": r["network"]}
                   for r in conn.execute("SELECT * FROM strays")})
    for r in conn.execute("SELECT * FROM transfers WHERE status != 'dropped' ORDER BY id"):
        a = assets.get(r["asset"], {"decimals": 0, "symbol": "?", "network": r["asset"]})
        amount = f"{store.units(int(r['amount']), a['decimals'])} {a['symbol']}"
        usd = f" (${r['usd_cents'] / 100:.2f})" if r["usd_cents"] is not None else ""
        where = a.get("network", r["asset"])
        if r["direction"] == "out":
            yield (f"out:{r['id']}", "Scrollia: funds LEFT a wallet", f"{amount}{usd} out on {where}. "
                   "If you did not move them, treat the wallet as compromised.", "urgent", "rotating_light")
        elif r["status"] == "confirmed":
            stray = r["asset"].startswith("stray:")
            yield (f"in:{r['id']}", "Scrollia: funds on an unannounced network" if stray else "Scrollia: donation",
                   f"{amount}{usd} on {where}.", "high" if stray else "default", "warning" if stray else "tada")


def notify(conn, config: dict, post=send, log=print) -> int:
    """Send what is new since the last pass; returns how many alerts went out."""
    name = topic()
    if not name:
        return 0
    first = conn.execute("SELECT 1 FROM sqlite_master WHERE name='alerts'").fetchone() is None
    conn.execute("CREATE TABLE IF NOT EXISTS alerts (key TEXT PRIMARY KEY, at TEXT NOT NULL)")
    sent = {r["key"] for r in conn.execute("SELECT key FROM alerts")}
    events = list(_transfers(conn, config))
    if first:  # enabling alerts must not replay the whole history
        with store.Tx(conn):
            conn.executemany("INSERT OR IGNORE INTO alerts VALUES (?, ?)", [(e[0], store.now()) for e in events])
        sent |= {e[0] for e in events}
    problems = _problems(conn, config)
    outgoing = [e for e in events if e[0] not in sent]
    outgoing += [(f"problem:{k}", "Scrollia: watcher problem", text, "high", "warning")
                 for k, text in problems.items() if f"problem:{k}" not in sent]
    cleared = [k for k in sent if k.startswith("problem:") and k[len("problem:"):] not in problems]
    outgoing += [(k, "Scrollia: resolved", f"{k[len('problem:'):]}: back to normal", "low", "white_check_mark")
                 for k in cleared]
    count = 0
    for key, title, message, priority, tags in outgoing:
        try:
            post(name, title, message, priority, tags)
        except (OSError, ValueError) as exc:  # retried on the next pass
            print(f"alerts: {key}: {exc}", file=sys.stderr)
            continue
        with store.Tx(conn):
            if key in cleared:
                conn.execute("DELETE FROM alerts WHERE key=?", (key,))
            else:
                conn.execute("INSERT OR IGNORE INTO alerts VALUES (?, ?)", (key, store.now()))
        count += 1
    if count:
        log(f"alerts: {count} sent")
    return count
