"""Balances on networks the support page does not announce.

The EVM donation address is the same on every EVM chain, so a donor (or a
bridge) can land funds on Arbitrum, BNB Chain… where the per-transfer watcher
does not look. Once an hour (`strays.interval`) this reads only the balance of
the address on each listed network, the native coin and a few verified
stablecoins: one eth_getBalance or eth_call each, sequential, with the same
pauses as the rest of the watcher.

No transfer detail: what matters is that nothing arrives unseen. Non-zero
balances are recorded in donations.db (`strays`), shown by
`python3 -m donations status`, and published as one aggregate line.
"""
from __future__ import annotations

from datetime import datetime, timezone

from . import store
from .sources import Http, SourceError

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


def check(conn, config: dict, http: Http, log=print) -> int:
    """Refresh every stray balance. Returns how many holdings are non-zero.
    A failing network keeps its previous row and is retried next time."""
    strays = config["strays"]
    address = strays["address"]
    found = failed = 0
    for network in strays["networks"]:
        for item in _holdings(network):
            key = f"{network['id']}:{item['symbol']}"
            try:
                amount = _balance(http, network["rpc"], address, item["contract"])
            except (SourceError, KeyError, ValueError, TypeError) as exc:
                failed += 1
                log(f"  strays {key}: ERROR {exc}")
                continue
            with store.Tx(conn):
                first = store.record_stray(conn, key, network["network"], item["symbol"], item["decimals"], amount)
            if amount:
                found += 1
                if first:
                    log(f"  strays: FUNDS on an unannounced network: {store.units(amount, item['decimals'])} "
                        f"{item['symbol']} on {network['network']}")
    with store.Tx(conn):
        # ok_at moves even when a network failed, so a dead RPC is retried hourly, not every pass.
        store.record_run(conn, RUN_KEY, None)
        if failed:
            store.record_run(conn, RUN_KEY, f"{failed} balance checks failed")
    log(f"strays: ok non_zero={found} failed={failed}")
    return found
