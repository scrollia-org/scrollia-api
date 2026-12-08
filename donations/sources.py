"""Read-only chain sources for the donation watcher.

Every source answers four questions for one asset at one public address:
`tip()` (current height), `scan(cursor)` (transfers since the cursor and the
new cursor), `lookup(tx)` (is a pending transaction still there and in which
block) and `balance()` (what the chain says the address holds, to reconcile
against the ledger). Only public, keyless endpoints; requests are sequential
with a pause, like the content pipeline.
"""
from __future__ import annotations

import hashlib
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

USER_AGENT = "scrollia-donations-watch/1.0 (+https://scrollia.org/support/)"
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


@dataclass(frozen=True)
class Seen:
    tx_hash: str
    log_index: int
    direction: str  # "in" | "out"
    amount: int     # smallest unit, always positive
    block: int | None
    block_time: str | None
    final: bool | None = None  # source-level finality (TRON); None = count confirmations


@dataclass(frozen=True)
class Found:
    block: int | None  # None = still in the mempool
    final: bool | None = None


class SourceError(RuntimeError):
    pass


class Http:
    """Sequential JSON client with a pause between requests and URL failover."""

    def __init__(self, pause: float = 1.0, timeout: float = 20, retries: int = 2):
        self.pause, self.timeout, self.retries = pause, timeout, retries
        self._last = 0.0

    def _request(self, url: str, body: dict | None):
        wait = self.pause - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        headers = {"user-agent": USER_AGENT, "accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["content-type"] = "application/json"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=self.timeout) as res:
                raw = res.read()
        finally:
            self._last = time.monotonic()
        try:
            return json.loads(raw)
        except ValueError as exc:  # e.g. a Cloudflare challenge page
            raise SourceError(f"{url}: not JSON ({raw[:60]!r})") from exc

    def get(self, url: str, params: dict | None = None, missing_ok: bool = False):
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        return self._with_retries(url, None, missing_ok)

    def post(self, url: str, body: dict):
        return self._with_retries(url, body, False)

    def _with_retries(self, url, body, missing_ok):
        error = None
        for attempt in range(self.retries + 1):
            try:
                return self._request(url, body)
            except urllib.error.HTTPError as exc:
                if exc.code == 404 and missing_ok:
                    return None
                error = exc
                if exc.code == 429:
                    # Wait only for short limits; a long one (Blockscout: ~16 min) fails
                    # this pass and the next timer run retries from the same cursor.
                    retry = exc.headers.get("Retry-After", "")
                    if not retry.isdigit() or int(retry) > 30:
                        break
                    time.sleep(int(retry))
                    continue
                if exc.code < 500:
                    break
            except (urllib.error.URLError, TimeoutError, OSError, SourceError) as exc:
                error = exc
            time.sleep(2 ** attempt * self.pause)
        raise SourceError(f"{url.split('?')[0]}: {error}")

    def rpc(self, urls: list[str], method: str, params: list):
        """JSON-RPC with failover across `urls`."""
        errors = []
        for url in urls:
            try:
                reply = self.post(url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
            except SourceError as exc:
                errors.append(str(exc))
                continue
            if "error" in reply:
                errors.append(f"{url}: {reply['error']}")
                continue
            return reply["result"]
        raise SourceError(f"{method}: " + " | ".join(errors))


def iso(ts: int | float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def topic_address(address: str) -> str:
    return "0x" + "0" * 24 + address.lower().removeprefix("0x")


class Erc20Source:
    """ERC-20 transfers from/to the address via eth_getLogs over block ranges."""

    def __init__(self, asset: dict, http: Http):
        self.a, self.http = asset, http
        self.urls = asset["rpc"]
        self.me = topic_address(asset["address"])

    def _rpc(self, method, params):
        return self.http.rpc(self.urls, method, params)

    def tip(self) -> int:
        return int(self._rpc("eth_blockNumber", []), 16)

    def scan(self, cursor: int | None, tip: int) -> tuple[list[Seen], int]:
        start = self.a["start_block"] if cursor is None else max(self.a["start_block"], cursor + 1 - 2 * self.a["confirmations"])
        found: list[Seen] = []
        span = self.a.get("max_span", 10000)
        position = start - 1
        while position < tip:
            end = min(tip, position + span)
            for direction, topics in (("in", [TRANSFER_TOPIC, None, self.me]), ("out", [TRANSFER_TOPIC, self.me])):
                logs = self._rpc("eth_getLogs", [{"fromBlock": hex(position + 1), "toBlock": hex(end),
                                                  "address": self.a["contract"], "topics": topics}])
                for log in logs:
                    if log.get("removed"):
                        continue
                    ts = log.get("blockTimestamp")
                    found.append(Seen(log["transactionHash"].lower(), int(log["logIndex"], 16), direction,
                                      int(log["data"], 16), int(log["blockNumber"], 16),
                                      iso(int(ts, 16)) if ts else None))
            position = end
        return found, position

    def lookup(self, tx_hash: str) -> Found | None:
        receipt = self._rpc("eth_getTransactionReceipt", [tx_hash])
        if not receipt:
            return None
        if int(receipt.get("status", "0x1"), 16) != 1:
            return None
        return Found(int(receipt["blockNumber"], 16))

    def balance(self) -> int:
        data = "0x70a08231" + self.me[2:]
        return int(self._rpc("eth_call", [{"to": self.a["contract"], "data": data}, "latest"]), 16)


class EthSource:
    """Native ETH via Blockscout (normal + internal transactions); RPC for tip,
    receipts and balance. Outgoing transactions include their gas fee."""

    def __init__(self, asset: dict, http: Http):
        self.a, self.http = asset, http
        self.me = asset["address"].lower()

    def _rpc(self, method, params):
        return self.http.rpc(self.a["rpc"], method, params)

    def tip(self) -> int:
        return int(self._rpc("eth_blockNumber", []), 16)

    def _list(self, action: str, start: int) -> list[dict]:
        reply = self.http.get(self.a["api"], {"module": "account", "action": action, "address": self.a["address"],
                                              "startblock": start, "sort": "asc", "page": 1, "offset": 1000})
        result = reply.get("result")
        if not isinstance(result, list):
            # status "0" + "No transactions found" is an empty answer; anything else is an error.
            if "No " in str(reply.get("message", "")):
                return []
            raise SourceError(f"blockscout {action}: {reply.get('message')} {result}")
        if len(result) >= 1000:
            raise SourceError(f"blockscout {action}: page full, narrow the range")
        return result

    def scan(self, cursor: int | None, tip: int, ledger: int | None = None) -> tuple[list[Seen], int]:
        # Blockscout's keyless quota is tiny (~10 requests per 16 min). A native
        # transfer always changes the balance (outgoing ones also pay gas), so
        # when the RPC balance still equals the ledger there is nothing to list;
        # the cursor stays put and the next real scan still covers this range.
        if cursor is not None and ledger is not None and self.balance() == ledger:
            return [], cursor
        start = self.a["start_block"] if cursor is None else max(self.a["start_block"], cursor + 1 - self.a["rescan"])
        found: list[Seen] = []
        for tx in self._list("txlist", start):
            to, sender = (tx.get("to") or "").lower(), (tx.get("from") or "").lower()
            failed = tx.get("isError") == "1" or tx.get("txreceipt_status") == "0"
            block, when = int(tx["blockNumber"]), iso(int(tx["timeStamp"]))
            if sender == self.me:
                fee = int(tx["gasUsed"]) * int(tx["gasPrice"])
                amount = fee + (0 if failed else int(tx["value"]))
                found.append(Seen(tx["hash"].lower(), -1, "out", amount, block, when))
            if to == self.me and sender != self.me and not failed and int(tx["value"]) > 0:
                found.append(Seen(tx["hash"].lower(), -1, "in", int(tx["value"]), block, when))
        for tx in self._list("txlistinternal", start):
            if tx.get("isError") == "1" or (tx.get("to") or "").lower() != self.me or int(tx["value"]) == 0:
                continue
            found.append(Seen(tx["transactionHash"].lower(), int(tx.get("index") or 0), "in", int(tx["value"]),
                              int(tx["blockNumber"]), iso(int(tx["timeStamp"]))))
        return found, tip

    def lookup(self, tx_hash: str) -> Found | None:
        receipt = self._rpc("eth_getTransactionReceipt", [tx_hash])
        if not receipt:
            return None
        return Found(int(receipt["blockNumber"], 16))

    def balance(self) -> int:
        return int(self._rpc("eth_getBalance", [self.a["address"], "latest"]), 16)


class BtcSource:
    """Bitcoin via the Esplora API (mempool.space). One entry per transaction:
    the net effect on the address (outputs to it minus inputs spent from it)."""

    def __init__(self, asset: dict, http: Http):
        self.a, self.http = asset, http
        self.apis = [u.rstrip("/") for u in asset["api"]]

    def _get(self, path: str, missing_ok: bool = False):
        errors = []
        for api in self.apis:
            try:
                return self.http.get(f"{api}{path}", missing_ok=missing_ok)
            except SourceError as exc:
                errors.append(str(exc))
        raise SourceError(" | ".join(errors))

    def tip(self) -> int:
        return int(self._get("/blocks/tip/height"))

    def _net(self, tx: dict) -> Seen | None:
        me = self.a["address"]
        received = sum(o["value"] for o in tx["vout"] if o.get("scriptpubkey_address") == me)
        spent = sum(i["prevout"]["value"] for i in tx["vin"]
                    if i.get("prevout") and i["prevout"].get("scriptpubkey_address") == me)
        net = received - spent
        if net == 0:
            return None
        status = tx.get("status") or {}
        block = status.get("block_height") if status.get("confirmed") else None
        return Seen(tx["txid"], 0, "in" if net > 0 else "out", abs(net), block, iso(status.get("block_time")))

    def scan(self, cursor: int | None, tip: int, known: set[str] = frozenset(), max_pages: int = 20):
        base = f"/address/{self.a['address']}/txs"
        page = self._get(base)
        found = []
        for _ in range(max_pages):
            confirmed = [tx for tx in page if (tx.get("status") or {}).get("confirmed")]
            for tx in page:
                seen = self._net(tx)
                if seen:
                    found.append(seen)
            # Esplora pages confirmed history 25 at a time; stop at already-known history.
            if len(confirmed) < 25 or any(tx["txid"] in known for tx in confirmed):
                break
            page = self._get(f"{base}/chain/{confirmed[-1]['txid']}")
        return found, tip

    def lookup(self, tx_hash: str) -> Found | None:
        status = self._get(f"/tx/{tx_hash}/status", missing_ok=True)
        if status is None:
            return None
        return Found(status.get("block_height") if status.get("confirmed") else None)

    def balance(self) -> int:
        info = self._get(f"/address/{self.a['address']}")
        c, m = info["chain_stats"], info["mempool_stats"]
        return c["funded_txo_sum"] - c["spent_txo_sum"] + m["funded_txo_sum"] - m["spent_txo_sum"]


B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def tron_hex(address: str) -> str:
    """Base58Check TRON address → 21-byte hex (41…), checksum verified."""
    n = 0
    for ch in address:
        n = n * 58 + B58.index(ch)
    raw = n.to_bytes(25, "big")
    body, check = raw[:21], raw[21:]
    if hashlib.sha256(hashlib.sha256(body).digest()).digest()[:4] != check or body[0] != 0x41:
        raise ValueError(f"invalid TRON address {address}")
    return body.hex()


class Trc20Source:
    """TRC-20 via TronGrid. Finality is TronGrid's own (solidified blocks)."""

    def __init__(self, asset: dict, http: Http):
        self.a, self.http = asset, http
        self.api = asset["api"].rstrip("/")

    def tip(self) -> int:
        block = self.http.post(f"{self.api}/wallet/getnowblock", {})
        return int(block["block_header"]["raw_data"]["number"])

    def _pages(self, params: dict, max_pages: int = 10) -> list[dict]:
        url = f"{self.api}/v1/accounts/{self.a['address']}/transactions/trc20"
        rows: list[dict] = []
        for _ in range(max_pages):
            reply = self.http.get(url, params)
            if not reply.get("success", False):
                raise SourceError(f"trongrid: {reply}")
            rows.extend(reply.get("data") or [])
            fingerprint = (reply.get("meta") or {}).get("fingerprint")
            if not fingerprint:
                break
            params = {**params, "fingerprint": fingerprint}
        else:
            raise SourceError("trongrid: too many pages")
        return rows

    def scan(self, cursor: int | None, tip: int) -> tuple[list[Seen], int]:
        start_ms = int(datetime.fromisoformat(self.a["start_time"].replace("Z", "+00:00")).timestamp() * 1000)
        # The cursor is a block timestamp in ms; look back an hour for late solidification.
        since = start_ms if cursor is None else max(start_ms, cursor - 3_600_000)
        params = {"contract_address": self.a["contract"], "limit": 200, "min_timestamp": since,
                  "order_by": "block_timestamp,asc"}
        rows = self._pages(params)
        solid = {r["transaction_id"] for r in self._pages({**params, "only_confirmed": "true"})}
        found, index = [], {}
        newest = since
        for r in rows:
            if r.get("type") != "Transfer" or (r.get("token_info") or {}).get("address") != self.a["contract"]:
                continue
            me = self.a["address"]
            for direction, match in (("in", r.get("to") == me and r.get("from") != me), ("out", r.get("from") == me)):
                if not match:
                    continue
                key = (r["transaction_id"], direction)
                index[key] = index.get(key, -1) + 1
                ts = int(r["block_timestamp"])
                newest = max(newest, ts)
                found.append(Seen(r["transaction_id"], index[key], direction, int(r["value"]), None, iso(ts / 1000),
                                  final=r["transaction_id"] in solid))
        return found, newest

    def lookup(self, tx_hash: str) -> Found | None:
        info = self.http.post(f"{self.api}/wallet/gettransactioninfobyid", {"value": tx_hash})
        if info:
            failed = (info.get("receipt") or {}).get("result") not in (None, "SUCCESS")
            return None if failed else Found(info.get("blockNumber"), final=None)
        tx = self.http.post(f"{self.api}/wallet/gettransactionbyid", {"value": tx_hash})
        return Found(None) if tx else None

    def balance(self) -> int:
        param = tron_hex(self.a["address"])[2:].rjust(64, "0")
        reply = self.http.post(f"{self.api}/wallet/triggerconstantcontract", {
            "owner_address": self.a["address"], "contract_address": self.a["contract"],
            "function_selector": "balanceOf(address)", "parameter": param, "visible": True,
        })
        results = reply.get("constant_result") or []
        if not results:
            raise SourceError(f"trongrid balanceOf: {reply}")
        return int(results[0] or "0", 16)


class XmrSource:
    """Monero via a local view-only monero-wallet-rpc (account 0, every
    subaddress). A view key sees incoming payments only: spends need key
    images, so the ledger and the wallet both count everything received and
    the public figure is "received", not the current holdings."""

    def __init__(self, asset: dict, http: Http):
        self.a, self.http = asset, http
        self.urls = [asset["wallet_rpc"]]

    def _rpc(self, method: str, params: dict | None = None):
        return self.http.rpc(self.urls, method, params or {})

    def tip(self) -> int:
        return int(self._rpc("get_height")["height"])

    def _transfers(self, min_height: int, pool: bool = True) -> dict:
        return self._rpc("get_transfers", {"in": True, "pool": pool, "account_index": 0,
                                           "filter_by_height": True, "min_height": max(0, min_height - 1)})

    @staticmethod
    def _seen(t: dict) -> Seen | None:
        if t.get("double_spend_seen") or int(t.get("amount", 0)) <= 0:
            return None
        height = int(t.get("height") or 0) or None
        minor = int((t.get("subaddr_index") or {}).get("minor", 0))
        return Seen(t["txid"], minor, "in", int(t["amount"]), height, iso(t.get("timestamp")))

    def scan(self, cursor: int | None, tip: int) -> tuple[list[Seen], int]:
        start = self.a["restore_height"] if cursor is None else max(self.a["restore_height"],
                                                                    cursor + 1 - 2 * self.a["confirmations"])
        reply = self._transfers(start)
        found = [s for t in (reply.get("in") or []) + (reply.get("pool") or []) if (s := self._seen(t))]
        return found, tip

    def lookup(self, tx_hash: str) -> Found | None:
        reply = self.http.post(self.urls[0], {"jsonrpc": "2.0", "id": 1, "method": "get_transfer_by_txid",
                                              "params": {"txid": tx_hash, "account_index": 0}})
        if "error" in reply:
            if "not found" in str(reply["error"].get("message", "")).lower():
                return None
            raise SourceError(f"get_transfer_by_txid: {reply['error']}")
        transfer = (reply.get("result") or {}).get("transfer") or {}
        if transfer.get("double_spend_seen") or transfer.get("type") == "failed":
            return None
        return Found(int(transfer.get("height") or 0) or None)

    def balance(self) -> int:
        """Received total as the wallet sees it: confirmed balance plus the pool."""
        confirmed = int(self._rpc("get_balance", {"account_index": 0})["balance"])
        pool = self._rpc("get_transfers", {"pool": True, "account_index": 0}).get("pool") or []
        return confirmed + sum(int(t["amount"]) for t in pool if not t.get("double_spend_seen"))


SOURCES = {"erc20": Erc20Source, "eth": EthSource, "btc": BtcSource, "trc20": Trc20Source, "xmr": XmrSource}


def usd_rate(http: Http, symbol: str) -> tuple[Decimal, str]:
    """Spot USD price at the moment a transfer is confirmed. Coinbase no longer
    lists Monero, so XMR comes from Kraken."""
    if symbol == "XMR":
        reply = http.get("https://api.kraken.com/0/public/Ticker", {"pair": "XMRUSD"})
        if reply.get("error"):
            raise SourceError(f"kraken: {reply['error']}")
        return Decimal(next(iter(reply["result"].values()))["c"][0]), "kraken-last"
    reply = http.get(f"https://api.coinbase.com/v2/prices/{symbol}-USD/spot")
    return Decimal(reply["data"]["amount"]), "coinbase-spot"
