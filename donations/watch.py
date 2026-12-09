"""One watcher pass per asset: scan → record → confirm or drop → reconcile.

A failing asset is recorded and skipped; the others still run. The cursor only
advances after the whole pass for that asset is committed, so a network error
delays detection but never skips blocks.
"""
from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

from . import alerts, store, strays
from .sources import SOURCES, BtcSource, EthSource, Http, SourceError, usd_rate

import os

# SCROLLIA_DONATIONS_CONFIG points to another assets file (e.g. a local test with Monero enabled).
CONFIG_PATH = Path(os.environ.get("SCROLLIA_DONATIONS_CONFIG") or Path(__file__).with_name("assets.json"))


def load_config(path: Path | None = None, include_disabled: bool = False) -> dict:
    """Assets with "enabled": false (Monero until its view-only wallet runs on
    the server) are neither watched nor published."""
    config = json.loads(Path(path or CONFIG_PATH).read_text())
    # Costs live beside the assets (donations/expenses.json); only GET /donations/fund uses them.
    expenses_path = Path(path or CONFIG_PATH).with_name("expenses.json")
    if expenses_path.exists():
        config["expenses"] = json.loads(expenses_path.read_text())
    if not include_disabled:
        config["assets"] = [a for a in config["assets"] if a.get("enabled", True)]
    return config


def _usd(http: Http, asset: dict, amount: int, rates: dict) -> tuple | None:
    if asset["usd"] == "par":
        rate, source = Decimal(1), "par"
    else:
        symbol = asset["usd"]
        if symbol not in rates:
            try:
                rates[symbol] = usd_rate(http, symbol)
            except (SourceError, KeyError, ValueError) as exc:
                print(f"  fx {symbol}: {exc}", file=sys.stderr)
                rates[symbol] = None
        if rates[symbol] is None:
            return None
        rate, source = rates[symbol]
    return store.usd_value(amount, asset["decimals"], rate), str(rate), source, store.now()


def watch_asset(conn, asset: dict, http: Http, rates: dict, log=print) -> dict:
    aid = asset["id"]
    source = SOURCES[asset["kind"]](asset, http)
    tip = source.tip()
    position = store.cursor(conn, aid)
    if isinstance(source, BtcSource):
        known = {r[0] for r in conn.execute(
            "SELECT tx_hash FROM transfers WHERE asset=? AND status='confirmed'", (aid,))}
        seen, new_position = source.scan(position, tip, known)
    elif isinstance(source, EthSource):
        seen, new_position = source.scan(position, tip, store.balance(conn, aid, include_pending=True))
    else:
        seen, new_position = source.scan(position, tip)
    final = {(s.tx_hash, s.log_index, s.direction): s.final for s in seen}
    report = {"new": 0, "confirmed": 0, "dropped": 0}

    # Lookups and prices are network calls: do them before taking the write lock.
    with store.Tx(conn):
        for s in seen:
            change = store.record_seen(conn, aid, s)
            if change in ("new", "revived"):
                report["new"] += 1
                log(f"  {aid}: {change} {s.direction} {store.units(s.amount, asset['decimals'])} {asset['symbol']} "
                    f"tx {s.tx_hash[:16]}… block {s.block}")
    seen_keys = set(final)
    decisions = []
    for row in store.pending(conn, aid):
        key = (row["tx_hash"], row["log_index"], row["direction"])
        block = row["block"]
        is_final = final.get(key)
        if key not in seen_keys:
            found = source.lookup(row["tx_hash"])
            if found is None:
                decisions.append(("drop", row, None, None))
                continue
            if found.block != block:
                decisions.append(("move", row, found.block, None))
                block = found.block
            is_final = found.final
        if is_final is None and block is not None:
            is_final = tip - block + 1 >= asset["confirmations"]
        if is_final:
            decisions.append(("confirm", row, block, _usd(http, asset, int(row["amount"]), rates)))
    for row in conn.execute("SELECT id, amount FROM transfers WHERE asset=? AND status='confirmed' "
                            "AND usd_cents IS NULL", (aid,)).fetchall():
        usd = _usd(http, asset, int(row["amount"]), rates)
        if usd:
            decisions.append(("usd", row, None, usd))

    with store.Tx(conn):
        for action, row, block, usd in decisions:
            if action == "drop":
                store.drop(conn, row["id"], "not found on chain")
                report["dropped"] += 1
                log(f"  {aid}: dropped tx {row['tx_hash'][:16]}…")
            elif action == "move":
                store.move_block(conn, row["id"], block)
            elif action == "confirm":
                store.confirm(conn, row["id"], block, usd)
                report["confirmed"] += 1
                log(f"  {aid}: confirmed {row['direction']} {store.units(int(row['amount']), asset['decimals'])} "
                    f"{asset['symbol']} tx {row['tx_hash'][:16]}…")
            elif action == "usd":
                store.set_usd(conn, row["id"], usd)
        store.set_cursor(conn, aid, new_position)

    chain = source.balance()
    with store.Tx(conn):
        ledger = store.balance(conn, aid, include_pending=True)
        ok = store.record_check(conn, aid, chain, ledger)
        store.record_run(conn, aid, None)
    report["reconciled"] = ok
    if not ok:
        log(f"  {aid}: MISMATCH chain {store.units(chain, asset['decimals'])} ≠ ledger "
            f"{store.units(ledger, asset['decimals'])} {asset['symbol']}")
    return report


def watch(conn, config: dict, http: Http | None = None, only: set[str] | None = None, log=print) -> bool:
    http = http or Http()
    rates: dict = {}
    healthy = True
    for asset in config["assets"]:
        if only and asset["id"] not in only:
            continue
        try:
            report = watch_asset(conn, asset, http, rates, log)
            log(f"{asset['id']}: ok new={report['new']} confirmed={report['confirmed']} "
                f"dropped={report['dropped']} reconciled={report['reconciled']}")
            healthy &= report["reconciled"]
        except (SourceError, KeyError, ValueError, TypeError) as exc:
            healthy = False
            with store.Tx(conn):
                store.record_run(conn, asset["id"], f"{type(exc).__name__}: {exc}")
            log(f"{asset['id']}: ERROR {type(exc).__name__}: {exc}")
    # Unannounced networks: hourly, balance only. Never makes the pass unhealthy.
    if (not only and strays.due(conn, config)) or (only and "strays" in only and config.get("strays")):
        strays.check(conn, config, http, log)
    if not only:
        alerts.notify(conn, config, log=log)
    return healthy
