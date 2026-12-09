"""Balances on networks the support page does not announce.

The EVM donation address is the same on every EVM chain, so a donor (or a
bridge) can land funds on Arbitrum, BNB Chain… where the per-transfer watcher
does not look. Once an hour (`strays.interval`) this reads only the balance of
the address on each listed network, the native coin and a few verified
stablecoins: one eth_getBalance or eth_call each, sequential, with the same
pauses as the rest of the watcher.

No transfer detail: each change of balance is booked as one movement (a rise
is money received, valued when detected), so these funds count in the public
totals and appear as wallet rows like the announced networks. What is lost is
only the transaction hash of each single payment.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from . import store
from .sources import Http, SourceError, usd_rate

BALANCE_OF = "0x70a08231"
RUN_KEY = "strays"


def _holdings(network: dict) -> list[dict]:
    items = []
    if network.get("native"):
        items.append({**network["native"], "contract": None})
    items.extend(network.get("tokens", []))
    return items


def _balance(http: Http, rpc: list[str], address: str, contract: str | None) -> int:
    if contract is None:
        return int(http.rpc(rpc, "eth_getBalance", [address, "latest"]), 16)
    data = BALANCE_OF + address[2:].lower().rjust(64, "0")
    result = http.rpc(rpc, "eth_call", [{"to": contract, "data": data}, "latest"])
    return int(result, 16) if result and result != "0x" else 0


def due(conn, config: dict) -> bool:
    strays = config.get("strays")
    if not strays or not strays.get("networks"):
        return False
    row = conn.execute("SELECT ok_at FROM runs WHERE asset=?", (RUN_KEY,)).fetchone()
    if not row or not row["ok_at"]:
        return True
    last = datetime.fromisoformat(row["ok_at"].replace("Z", "+00:00"))
    return (datetime.now(timezone.utc) - last).total_seconds() >= strays.get("interval", 3600)


def asset_id(network: dict, item: dict) -> str:
    return f"stray:{network['id']}:{item['symbol']}"


def _usd(http: Http, item: dict, amount: int, rates: dict) -> tuple | None:
    symbol = item.get("usd", "par" if item["contract"] else item["symbol"])
    if symbol == "par":
        rate, source = Decimal(1), "par"
    else:
        if symbol not in rates:
            try:
                rates[symbol] = usd_rate(http, symbol)
            except (SourceError, KeyError, ValueError) as exc:
                rates[symbol] = None
        if rates[symbol] is None:
            return None
        rate, source = rates[symbol]
    return store.usd_value(amount, item["decimals"], rate), str(rate), source, store.now()


def check(conn, config: dict, http: Http, log=print) -> int:
    """Refresh every stray balance and book each change as a movement.

    A rise is booked as money received, valued at the price when it is detected
    (at most `interval` late), so it counts in the totals like any donation and
    does not drift with the market later. A fall is an outflow. The ledger thus
    always equals the balance. Returns how many holdings are non-zero. A failing
    network keeps its previous state and is retried next time."""
    strays = config["strays"]
    address = strays["address"]
    found = failed = 0
    rates: dict = {}
    for network in strays["networks"]:
        for item in _holdings(network):
            key = f"{network['id']}:{item['symbol']}"
            aid = asset_id(network, item)
            try:
                amount = _balance(http, network["rpc"], address, item["contract"])
            except (SourceError, KeyError, ValueError, TypeError) as exc:
                failed += 1
                log(f"  strays {key}: ERROR {exc}")
                continue
            delta = amount - store.balance(conn, aid, include_pending=False)
            usd = _usd(http, item, delta, rates) if delta > 0 else None
            # Earlier rises whose price was unavailable get one now.
            missing = [(r["id"], _usd(http, item, int(r["amount"]), rates)) for r in conn.execute(
                "SELECT id, amount FROM transfers WHERE asset=? AND direction='in' AND usd_cents IS NULL",
                (aid,)).fetchall()]
            with store.Tx(conn):
                first = store.record_stray(conn, key, network["network"], item["symbol"], item["decimals"], amount)
                if delta:
                    store.record_balance_change(conn, aid, delta, usd)
                for transfer_id, value in missing:
                    if value:
                        store.set_usd(conn, transfer_id, value)
            if delta:
                log(f"  strays: {'+' if delta > 0 else ''}{store.units(delta, item['decimals'])} {item['symbol']} "
                    f"on {network['network']}{' (first funds there)' if first else ''}")
            if amount:
                found += 1
    with store.Tx(conn):
        # ok_at moves even when a network failed, so a dead RPC is retried hourly, not every pass.
        store.record_run(conn, RUN_KEY, None)
        if failed:
            store.record_run(conn, RUN_KEY, f"{failed} balance checks failed")
    log(f"strays: ok non_zero={found} failed={failed}")
    return found
