"""Donation watcher CLI.

    python3 -m donations watch [--only usdc-base,bitcoin,strays] [--loop SECONDS]
    python3 -m donations status [--all]   # private record: every transfer, its tx and state
    python3 -m donations fund             # the public JSON served at GET /donations/fund
"""
from __future__ import annotations

import argparse
import fcntl
import json
import sys
import time
from pathlib import Path

from . import store
from .watch import load_config, watch


def _status(conn, config: dict, show_all: bool) -> None:
    decimals = {a["id"]: a for a in config["assets"]}
    decimals.update({f"stray:{r['key']}": {"decimals": r["decimals"], "symbol": r["symbol"]}
                     for r in conn.execute("SELECT * FROM strays")})
    print("Balances (ledger vs chain at last check)")
    for asset in config["assets"]:
        aid = asset["id"]
        check = conn.execute("SELECT * FROM checks WHERE asset=? ORDER BY id DESC LIMIT 1", (aid,)).fetchone()
        run = conn.execute("SELECT * FROM runs WHERE asset=?", (aid,)).fetchone()
        confirmed = store.units(store.balance(conn, aid, include_pending=False), asset["decimals"])
        chain = store.units(int(check["chain_balance"]), asset["decimals"]) if check else "?"
        state = "ok" if check and check["ok"] else ("MISMATCH" if check else "never checked")
        last = run["ok_at"] if run and run["ok_at"] else "never"
        error = f"  last error {run['error_at']}: {run['error']}" if run and run["error"] else ""
        print(f"  {aid:<13} confirmed {confirmed:>14} {asset['symbol']:<4} chain {chain:>14}  {state:<8} "
              f"last ok {last}{error}")
    others = store.strays(conn)
    run = conn.execute("SELECT * FROM runs WHERE asset='strays'").fetchone()
    checked = run["ok_at"] if run and run["ok_at"] else "never"
    print(f"\nUnannounced networks (balance only, last check {checked})")
    if not others:
        print("  nothing")
    for r in others:
        print(f"  {r['network']:<16} {store.units(int(r['balance']), r['decimals']):>14} {r['symbol']:<5} "
              f"first seen {r['first_seen']}")
    limit = "" if show_all else " LIMIT 20"
    rows = conn.execute(f"SELECT * FROM transfers ORDER BY id DESC{limit}").fetchall()
    print(f"\nTransfers ({'all' if show_all else 'latest 20'})")
    if not rows:
        print("  none yet")
    for r in rows:
        a = decimals[r["asset"]] if r["asset"] in decimals else {"decimals": 0, "symbol": "?"}
        usd = f"${r['usd_cents'] / 100:.2f}" if r["usd_cents"] is not None else "-"
        print(f"  {r['first_seen']}  {r['asset']:<13} {r['direction']:<3} "
              f"{store.units(int(r['amount']), a['decimals']):>14} {a['symbol']:<4} {usd:>9}  {r['status']:<9} "
              f"block {r['block'] or '-'}  {r['tx_hash']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m donations")
    parser.add_argument("--config", type=Path, help="assets JSON (default: donations/assets.json)")
    parser.add_argument("--db", type=Path, help="donations.db (default: SCROLLIA_DONATIONS_DB)")
    sub = parser.add_subparsers(dest="command", required=True)
    w = sub.add_parser("watch")
    w.add_argument("--only", help="comma-separated asset ids")
    w.add_argument("--loop", type=int, metavar="SECONDS", help="repeat every SECONDS until interrupted")
    s = sub.add_parser("status")
    s.add_argument("--all", action="store_true")
    sub.add_parser("fund")
    args = parser.parse_args(argv)

    config = load_config(args.config)
    db = args.db or store.DB_PATH
    conn = store.connect(db)
    if args.command == "status":
        _status(conn, config, args.all)
        return 0
    if args.command == "fund":
        print(json.dumps(store.fund_summary(conn, config), indent=2, ensure_ascii=False))
        return 0

    lock = open(Path(db).with_suffix(".lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another watcher is running", file=sys.stderr)
        return 1
    only = set(args.only.split(",")) if args.only else None
    while True:
        print(f"== {store.now()}")
        healthy = watch(conn, config, only=only)
        if not args.loop:
            return 0 if healthy else 2
        time.sleep(args.loop)


if __name__ == "__main__":
    sys.exit(main())
