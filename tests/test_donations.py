"""Donation watcher: idempotency, confirmations, reorgs, outflows and reconciliation.

Responses mirror the shape of real mempool.space, Blockscout, publicnode and
TronGrid replies (captured 2026-12-08). Run: python3 -m unittest discover tests
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from donations import store
from donations.sources import TRANSFER_TOPIC, SourceError, topic_address, tron_hex
from donations.watch import load_config, watch

ME_EVM = "0x80671F0056Bd35Af460DA0F1e92Cd84A02352439"
ME_BTC = "bc1qrdse3662q9ytkc3kll55a583my803yjg58wtn0"
ME_TRON = "TKgmav3N8gWpKvbEwhvJFSrjyKjsRdXAFk"
OTHER_EVM = "0x77acee25ecd1e71b02789645a0e7cffdfb01ae2d"
CONFIG = load_config(include_disabled=True)


def asset(aid: str) -> dict:
    return next(a for a in CONFIG["assets"] if a["id"] == aid)


def only(aid: str) -> dict:
    return {"since": CONFIG["since"], "assets": [asset(aid)]}


class FakeHttp:
    """Answers like the real services; `chain` holds the state a test mutates."""

    def __init__(self, chain: dict):
        self.chain = chain
        self.calls: list[str] = []

    # -- EVM JSON-RPC --
    def rpc(self, urls, method, params):
        self.calls.append(method)
        c = self.chain
        if c.get("rpc_down"):
            raise SourceError("rpc down")
        if any("18083" in u for u in urls):
            return self.wallet(method, params)
        if method == "eth_blockNumber":
            return hex(c["tip"])
        if method == "eth_getLogs":
            q = params[0]
            lo, hi = int(q["fromBlock"], 16), int(q["toBlock"], 16)
            me = topic_address(ME_EVM)
            out = []
            for log in c.get("logs", []):
                b = int(log["blockNumber"], 16)
                if not lo <= b <= hi or log["address"].lower() != q["address"].lower():
                    continue
                t = q["topics"]
                if len(t) == 3 and log["topics"][2] == me or len(t) == 2 and log["topics"][1] == me:
                    out.append(log)
            return out
        if method == "eth_getTransactionReceipt":
            return c.get("receipts", {}).get(params[0])
        if method == "eth_call":
            return hex(c["token_balance"])
        if method == "eth_getBalance":
            return hex(c["eth_balance"])
        raise AssertionError(method)

    # -- monero-wallet-rpc (view-only) --
    def wallet(self, method, params):
        c = self.chain
        if method == "get_height":
            return {"height": c["tip"]}
        if method == "get_transfers":
            mined = [t for t in c["xmr_in"] if t["height"]]
            pool = [t for t in c["xmr_in"] if not t["height"]]
            out = {}
            if params.get("in"):
                out["in"] = [t for t in mined if t["height"] >= params.get("min_height", 0)]
            if params.get("pool"):
                out["pool"] = pool
            return out
        if method == "get_balance":
            return {"balance": sum(t["amount"] for t in c["xmr_in"] if t["height"] and not t.get("double_spend_seen")),
                    "unlocked_balance": 0}
        raise AssertionError(method)

    # -- REST --
    def get(self, url, params=None, missing_ok=False):
        self.calls.append(url)
        c = self.chain
        if "kraken" in url:
            return {"error": [], "result": {"XXMRZUSD": {"c": [c["fx"]["XMR"], "0.1"]}}}
        if "coinbase" in url:
            return {"data": {"amount": c["fx"][url.split("/prices/")[1].split("-")[0]], "currency": "USD"}}
        if "mempool.space" in url and c.get("mempool_down"):
            raise SourceError("mempool.space: timed out")
        if "mempool.space" in url or "blockstream.info" in url:
            if url.endswith("/blocks/tip/height"):
                return c["tip"]
            if url.endswith(f"/address/{ME_BTC}/txs"):
                return c["btc_txs"]
            if url.endswith(f"/address/{ME_BTC}"):
                return c["btc_address"]
            if url.endswith("/status"):
                txid = url.split("/tx/")[1].split("/")[0]
                tx = next((t for t in c["btc_txs"] if t["txid"] == txid), None)
                if tx is None:
                    if missing_ok:
                        return None
                    raise SourceError("404")
                return tx["status"]
        if "blockscout" in url:
            rows = c.get(params["action"], [])
            rows = [r for r in rows if int(r["blockNumber"]) >= params["startblock"]]
            if not rows:
                return {"message": "No transactions found", "result": [], "status": "0"}
            return {"message": "OK", "result": rows, "status": "1"}
        if "trongrid" in url:
            rows = c["tron_rows"]
            if params.get("only_confirmed"):
                rows = [r for r in rows if r["transaction_id"] in c["tron_solid"]]
            return {"data": rows, "success": True, "meta": {"at": 0, "page_size": len(rows)}}
        raise AssertionError(url)

    def post(self, url, body):
        self.calls.append(url)
        c = self.chain
        if "18083" in url:
            tx = next((t for t in c["xmr_in"] if t["txid"] == body["params"]["txid"]), None)
            if tx is None:
                return {"id": 1, "jsonrpc": "2.0", "error": {"code": -8, "message": "Transaction not found."}}
            return {"id": 1, "jsonrpc": "2.0", "result": {"transfer": tx}}
        if url.endswith("/wallet/getnowblock"):
            return {"block_header": {"raw_data": {"number": c["tip"]}}}
        if url.endswith("/wallet/triggerconstantcontract"):
            return {"constant_result": [format(c["token_balance"], "064x")]}
        if url.endswith("/wallet/gettransactioninfobyid"):
            return c.get("tron_info", {}).get(body["value"], {})
        if url.endswith("/wallet/gettransactionbyid"):
            return {}
        raise AssertionError(url)


def erc20_log(block: int, tx: str, value: int, to: str = ME_EVM, sender: str = OTHER_EVM, index: int = 19,
              contract: str = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913") -> dict:
    return {
        "address": contract,
        "topics": [TRANSFER_TOPIC, topic_address(sender), topic_address(to)],
        "data": "0x" + format(value, "064x"),
        "blockHash": "0x6ff1e4cc8c96980b6a5fddfa482aaefad97275bf4b60b74ded356067e9870815",
        "blockNumber": hex(block),
        "blockTimestamp": hex(1796750006),
        "transactionHash": tx,
        "transactionIndex": "0x8",
        "logIndex": hex(index),
        "removed": False,
    }


def btc_tx(txid: str, outputs: list[tuple[str, int]], inputs: list[tuple[str, int]] = (), height: int | None = None):
    return {
        "txid": txid,
        "vin": [{"prevout": {"scriptpubkey_address": a, "value": v}} for a, v in inputs],
        "vout": [{"scriptpubkey_address": a, "value": v, "scriptpubkey_type": "v0_p2wpkh"} for a, v in outputs],
        "status": {"confirmed": height is not None, "block_height": height, "block_time": 1796750006}
        if height else {"confirmed": False},
        "fee": 5363,
    }


def quiet(*_):
    pass


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = store.connect(Path(self.tmp.name) / "donations.db")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def transfers(self):
        return self.conn.execute("SELECT * FROM transfers ORDER BY id").fetchall()


class Erc20Test(Base):
    TX = "0x81142b61aae46c3cf7bb2224736fc6e88a722acf2e13bd79651ceee18a09be9c"

    def chain(self, tip):
        start = asset("usdc-base")["start_block"]
        return {"tip": tip, "logs": [erc20_log(start + 100, self.TX, 1_500_000)], "token_balance": 1_500_000,
                "receipts": {self.TX: {"blockNumber": hex(start + 100), "status": "0x1"}}}

    def test_pending_then_confirmed_once(self):
        start = asset("usdc-base")["start_block"]
        chain = self.chain(start + 150)
        http = FakeHttp(chain)
        self.assertTrue(watch(self.conn, only("usdc-base"), http, log=quiet))
        [t] = self.transfers()
        self.assertEqual((t["status"], t["amount"], t["direction"]), ("pending", "1500000", "in"))
        summary = store.fund_summary(self.conn, only("usdc-base"))
        self.assertEqual(summary["assets"][0]["pending"], "1.5")
        self.assertEqual(summary["assets"][0]["balance"], "0")

        chain["tip"] = start + 100 + 300
        watch(self.conn, only("usdc-base"), http, log=quiet)
        watch(self.conn, only("usdc-base"), http, log=quiet)  # idempotent
        [t] = self.transfers()
        self.assertEqual((t["status"], t["usd_cents"], t["fx_source"]), ("confirmed", 150, "par"))
        summary = store.fund_summary(self.conn, only("usdc-base"))
        self.assertEqual(summary["assets"][0]["balance"], "1.5")
        self.assertEqual(summary["totals"]["received"], 1.5)
        self.assertEqual(summary["months"], [{"month": "2026-12", "in": 1.5}])
        self.assertTrue(summary["assets"][0]["reconciled"])
        events = [e["status"] for e in self.conn.execute("SELECT status FROM transfer_events")]
        self.assertEqual(events, ["pending", "confirmed"])

    def test_reorg_drops_and_revives(self):
        start = asset("usdc-base")["start_block"]
        chain = self.chain(start + 150)
        http = FakeHttp(chain)
        watch(self.conn, only("usdc-base"), http, log=quiet)
        chain["logs"], chain["receipts"], chain["token_balance"] = [], {}, 0
        watch(self.conn, only("usdc-base"), http, log=quiet)
        self.assertEqual(self.transfers()[0]["status"], "dropped")
        self.assertEqual(store.fund_summary(self.conn, only("usdc-base"))["assets"][0]["pending"], "0")
        # Re-mined two blocks later, inside the rescan window.
        chain["logs"] = [erc20_log(start + 102, self.TX, 1_500_000)]
        chain["receipts"] = {self.TX: {"blockNumber": hex(start + 102), "status": "0x1"}}
        chain["token_balance"], chain["tip"] = 1_500_000, start + 160
        watch(self.conn, only("usdc-base"), http, log=quiet)
        [t] = self.transfers()
        self.assertEqual((t["status"], t["block"]), ("pending", start + 102))

    def test_outflow_and_mismatch(self):
        start = asset("usdc-base")["start_block"]
        chain = self.chain(start + 1000)
        chain["logs"].append(erc20_log(start + 500, "0xout", 400_000, to=OTHER_EVM, sender=ME_EVM, index=3))
        chain["token_balance"] = 1_100_000
        http = FakeHttp(chain)
        self.assertTrue(watch(self.conn, only("usdc-base"), http, log=quiet))
        s = store.fund_summary(self.conn, only("usdc-base"))["assets"][0]
        self.assertEqual((s["received"], s["balance"]), ("1.5", "1.1"))
        chain["token_balance"] = 2_000_000  # something arrived that the logs missed
        self.assertFalse(watch(self.conn, only("usdc-base"), http, log=quiet))
        self.assertFalse(store.fund_summary(self.conn, only("usdc-base"))["assets"][0]["reconciled"])

    def test_other_tokens_ignored(self):
        start = asset("usdc-base")["start_block"]
        chain = self.chain(start + 1000)
        chain["logs"].append(erc20_log(start + 200, "0xspam", 9, contract="0x" + "ab" * 20))
        watch(self.conn, only("usdc-base"), FakeHttp(chain), log=quiet)
        self.assertEqual(len(self.transfers()), 1)

    def test_error_keeps_cursor_and_reports(self):
        start = asset("usdc-base")["start_block"]
        chain = self.chain(start + 1000)
        chain["rpc_down"] = True
        self.assertFalse(watch(self.conn, only("usdc-base"), FakeHttp(chain), log=quiet))
        self.assertIsNone(store.cursor(self.conn, "usdc-base"))
        run = self.conn.execute("SELECT * FROM runs").fetchone()
        self.assertIn("rpc down", run["error"])
        self.assertIsNone(store.fund_summary(self.conn, only("usdc-base")))

    def test_amount_change_is_refused(self):
        start = asset("usdc-base")["start_block"]
        chain = self.chain(start + 150)
        http = FakeHttp(chain)
        watch(self.conn, only("usdc-base"), http, log=quiet)
        chain["logs"] = [erc20_log(start + 100, self.TX, 9_999_999)]
        self.assertFalse(watch(self.conn, only("usdc-base"), http, log=quiet))
        self.assertEqual(self.transfers()[0]["amount"], "1500000")

    def test_long_initial_scan_is_chunked(self):
        a = asset("usdc-base")
        chain = self.chain(a["start_block"] + 3 * a["max_span"] + 5)
        http = FakeHttp(chain)
        watch(self.conn, only("usdc-base"), http, log=quiet)
        self.assertEqual(http.calls.count("eth_getLogs"), 2 * 4)
        self.assertEqual(store.cursor(self.conn, "usdc-base"), chain["tip"])


class BtcTest(Base):
    def test_mempool_then_confirmed_with_fx(self):
        chain = {"tip": 979306, "fx": {"BTC": "46355.585"},
                 "btc_txs": [btc_tx("aa" * 32, [(ME_BTC, 21_000), ("bc1qother", 5_000)])],
                 "btc_address": {"chain_stats": {"funded_txo_sum": 0, "spent_txo_sum": 0},
                                 "mempool_stats": {"funded_txo_sum": 21_000, "spent_txo_sum": 0}}}
        http = FakeHttp(chain)
        self.assertTrue(watch(self.conn, only("bitcoin"), http, log=quiet))
        [t] = self.transfers()
        self.assertEqual((t["status"], t["block"], t["amount"]), ("pending", None, "21000"))

        chain["btc_txs"] = [btc_tx("aa" * 32, [(ME_BTC, 21_000)], height=979307)]
        chain["btc_address"] = {"chain_stats": {"funded_txo_sum": 21_000, "spent_txo_sum": 0},
                                "mempool_stats": {"funded_txo_sum": 0, "spent_txo_sum": 0}}
        chain["tip"] = 979307
        watch(self.conn, only("bitcoin"), http, log=quiet)
        self.assertEqual(self.transfers()[0]["status"], "pending")  # 1 confirmation < 2
        chain["tip"] = 979308
        watch(self.conn, only("bitcoin"), http, log=quiet)
        [t] = self.transfers()
        # 0.00021 BTC × 46355.585 = 9.7346… USD
        self.assertEqual((t["status"], t["usd_cents"], t["fx_source"]), ("confirmed", 973, "coinbase-spot"))
        self.assertEqual(store.fund_summary(self.conn, only("bitcoin"))["assets"][0]["balance"], "0.00021")

    def test_spend_counts_net_including_fee(self):
        chain = {"tip": 979400, "fx": {"BTC": "46000"},
                 "btc_txs": [
                     btc_tx("bb" * 32, [("bc1qexchange", 15_000), (ME_BTC, 4_000)], [(ME_BTC, 21_000)], 979390),
                     btc_tx("aa" * 32, [(ME_BTC, 21_000)], height=979307),
                 ],
                 "btc_address": {"chain_stats": {"funded_txo_sum": 25_000, "spent_txo_sum": 21_000},
                                 "mempool_stats": {"funded_txo_sum": 0, "spent_txo_sum": 0}}}
        self.assertTrue(watch(self.conn, only("bitcoin"), FakeHttp(chain), log=quiet))
        out = [t for t in self.transfers() if t["direction"] == "out"]
        self.assertEqual(out[0]["amount"], "17000")  # 15000 sent + 2000 fee
        self.assertEqual(store.fund_summary(self.conn, only("bitcoin"))["assets"][0]["balance"], "0.00004")

    def test_falls_back_to_blockstream(self):
        chain = {"tip": 979306, "mempool_down": True, "btc_txs": [],
                 "btc_address": {"chain_stats": {"funded_txo_sum": 0, "spent_txo_sum": 0},
                                 "mempool_stats": {"funded_txo_sum": 0, "spent_txo_sum": 0}}}
        http = FakeHttp(chain)
        self.assertTrue(watch(self.conn, only("bitcoin"), http, log=quiet))
        self.assertTrue(any("blockstream.info" in u for u in http.calls))

    def test_evicted_from_mempool_is_dropped(self):
        chain = {"tip": 979306, "fx": {"BTC": "46000"}, "btc_txs": [btc_tx("cc" * 32, [(ME_BTC, 1_000)])],
                 "btc_address": {"chain_stats": {"funded_txo_sum": 0, "spent_txo_sum": 0},
                                 "mempool_stats": {"funded_txo_sum": 1_000, "spent_txo_sum": 0}}}
        http = FakeHttp(chain)
        watch(self.conn, only("bitcoin"), http, log=quiet)
        chain["btc_txs"] = []
        chain["btc_address"]["mempool_stats"]["funded_txo_sum"] = 0
        self.assertTrue(watch(self.conn, only("bitcoin"), http, log=quiet))
        self.assertEqual(self.transfers()[0]["status"], "dropped")


class EthTest(Base):
    def test_blockscout_only_when_balance_moves(self):
        a = asset("ethereum")
        b = a["start_block"] + 10
        chain = {"tip": b + 20, "fx": {"ETH": "1409.71"}, "eth_balance": 0, "txlist": [], "txlistinternal": []}
        http = FakeHttp(chain)
        watch(self.conn, only("ethereum"), http, log=quiet)  # first run always lists
        watch(self.conn, only("ethereum"), http, log=quiet)
        watch(self.conn, only("ethereum"), http, log=quiet)
        listings = [u for u in http.calls if "blockscout" in u]
        self.assertEqual(len(listings), 2)
        chain["eth_balance"] = 10**15
        chain["txlist"] = [{"blockNumber": str(b + 15), "timeStamp": "1796741387", "hash": "0xnew", "from": OTHER_EVM,
                            "to": ME_EVM.lower(), "value": str(10**15), "gasUsed": "1", "gasPrice": "1",
                            "isError": "0", "txreceipt_status": "1"}]
        self.assertTrue(watch(self.conn, only("ethereum"), http, log=quiet))
        self.assertEqual(len([u for u in http.calls if "blockscout" in u]), 4)
        self.assertEqual(self.transfers()[0]["tx_hash"], "0xnew")

    def test_incoming_outgoing_internal_and_failed(self):
        a = asset("ethereum")
        b = a["start_block"] + 10
        me = ME_EVM.lower()
        tx = lambda h, frm, to, value, err="0": {  # noqa: E731
            "blockNumber": str(b), "timeStamp": "1796741387", "hash": h, "from": frm, "to": to, "value": value,
            "gasUsed": "21062", "gasPrice": "995477468", "isError": err, "txreceipt_status": "1" if err == "0" else "0"}
        chain = {"tip": b + 20, "fx": {"ETH": "1409.71"}, "receipts": {},
                 "txlist": [tx("0xin", OTHER_EVM, me, "10000000000000"),
                            tx("0xfailed", OTHER_EVM, me, "5", err="1"),
                            tx("0xout", me, OTHER_EVM, "1000")],
                 "txlistinternal": [{"blockNumber": str(b), "timeStamp": "1796741387", "transactionHash": "0xint",
                                     "from": OTHER_EVM, "to": me, "value": "695432493640210", "index": "26",
                                     "isError": "0"}]}
        fee = 21062 * 995477468
        chain["eth_balance"] = 10000000000000 + 695432493640210 - 1000 - fee
        self.assertTrue(watch(self.conn, only("ethereum"), FakeHttp(chain), log=quiet))
        rows = {(t["tx_hash"], t["direction"]): t for t in self.transfers()}
        self.assertEqual(set(rows), {("0xin", "in"), ("0xout", "out"), ("0xint", "in")})
        self.assertEqual(rows[("0xout", "out")]["amount"], str(1000 + fee))
        self.assertTrue(all(t["status"] == "confirmed" for t in rows.values()))
        self.assertEqual(rows[("0xin", "in")]["usd_cents"], 1)  # 0.00001 ETH ≈ $0.014


class TronTest(Base):
    def test_solidified_confirms(self):
        row = {"block_timestamp": 1796749983000, "from": "TNJV4yNd3iQyvnPbpubH32QqymdmEgvizU", "to": ME_TRON,
               "token_info": {"address": "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t", "decimals": 6, "symbol": "USDT"},
               "transaction_id": "dd43965a6d405877a944c3bc2b72fd9a2049e56d57d1b322bf219ebafc616c3a",
               "type": "Transfer", "value": "2000000"}
        chain = {"tip": 88691821, "tron_rows": [row], "tron_solid": set(), "token_balance": 2_000_000}
        http = FakeHttp(chain)
        self.assertTrue(watch(self.conn, only("usdt-tron"), http, log=quiet))
        self.assertEqual(self.transfers()[0]["status"], "pending")
        chain["tron_solid"] = {row["transaction_id"]}
        watch(self.conn, only("usdt-tron"), http, log=quiet)
        [t] = self.transfers()
        self.assertEqual((t["status"], t["usd_cents"]), ("confirmed", 200))
        self.assertEqual(store.cursor(self.conn, "usdt-tron"), 1796749983000)

    def test_address_codec(self):
        self.assertEqual(tron_hex("TSLqYZgxB8VnAawWj2SizQ7heLNS3CyQaT"), "41b39940a1629dc7d5179836653ad297420e1be96c")
        self.assertTrue(tron_hex(ME_TRON).startswith("41"))
        with self.assertRaises(ValueError):
            tron_hex(ME_TRON[:-1] + ("A" if ME_TRON[-1] != "A" else "B"))


class MoneroTest(Base):
    def chain(self, tip, height=0, **extra):
        tx = {"txid": "ee" * 32, "amount": 50_000_000_000, "height": height, "timestamp": 1796750006,
              "subaddr_index": {"major": 0, "minor": 1}, "type": "pool" if not height else "in",
              "double_spend_seen": False, **extra}
        return {"tip": tip, "fx": {"XMR": "338.54"}, "xmr_in": [tx]}

    def config(self):
        a = dict(asset("monero"), enabled=True)
        return {"since": CONFIG["since"], "assets": [a]}

    def test_pool_then_confirmed(self):
        r = asset("monero")["restore_height"]
        chain = self.chain(r + 100)
        http = FakeHttp(chain)
        self.assertTrue(watch(self.conn, self.config(), http, log=quiet))
        [t] = self.transfers()
        self.assertEqual((t["status"], t["log_index"], t["amount"]), ("pending", 1, "50000000000"))
        chain["xmr_in"][0].update(height=r + 101, type="in")
        chain["tip"] = r + 105
        watch(self.conn, self.config(), http, log=quiet)
        self.assertEqual(self.transfers()[0]["status"], "pending")  # 5 < 10 confirmations
        chain["tip"] = r + 111
        self.assertTrue(watch(self.conn, self.config(), http, log=quiet))
        [t] = self.transfers()
        # 0.05 XMR × 338.54 = 16.927 USD
        self.assertEqual((t["status"], t["usd_cents"], t["fx_source"]), ("confirmed", 1693, "kraken-last"))
        summary = store.fund_summary(self.conn, self.config())["assets"][0]
        self.assertEqual((summary["received"], summary["incoming_only"]), ("0.05", True))

    def test_double_spend_ignored_and_vanished_dropped(self):
        r = asset("monero")["restore_height"]
        chain = self.chain(r + 100, double_spend_seen=True)
        http = FakeHttp(chain)
        watch(self.conn, self.config(), http, log=quiet)
        self.assertEqual(self.transfers(), [])
        chain["xmr_in"][0]["double_spend_seen"] = False
        watch(self.conn, self.config(), http, log=quiet)
        chain["xmr_in"] = []
        self.assertTrue(watch(self.conn, self.config(), http, log=quiet))
        self.assertEqual(self.transfers()[0]["status"], "dropped")

    def test_disabled_assets_are_skipped(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "assets.json"
            data = load_config(include_disabled=True)
            for a in data["assets"]:
                a["enabled"] = a["id"] != "monero"
            path.write_text(json.dumps(data))
            self.assertNotIn("monero", [a["id"] for a in load_config(path)["assets"]])
            self.assertIn("monero", [a["id"] for a in load_config(path, include_disabled=True)["assets"]])


class HttpTest(unittest.TestCase):
    def test_long_429_fails_fast(self):
        import io
        import urllib.error
        from unittest import mock

        from donations.sources import Http
        calls = []

        def fake_urlopen(req, timeout):
            calls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests",
                                         {"Retry-After": "990"}, io.BytesIO(b""))
        with mock.patch("urllib.request.urlopen", fake_urlopen), mock.patch("time.sleep"):
            with self.assertRaises(SourceError):
                Http(pause=0).get("https://eth.blockscout.com/api", {"module": "account"})
        self.assertEqual(len(calls), 1)


class PublicSummaryTest(Base):
    def test_no_individual_data(self):
        start = asset("usdc-base")["start_block"]
        chain = Erc20Test.chain(Erc20Test(), start + 1000)
        watch(self.conn, only("usdc-base"), FakeHttp(chain), log=quiet)
        summary = store.fund_summary(self.conn, only("usdc-base"))
        text = repr(summary)
        self.assertNotIn(Erc20Test.TX, text)
        self.assertNotIn(OTHER_EVM, text)
        self.assertEqual(set(summary["assets"][0]), {"id", "symbol", "network", "balance", "received", "pending",
                                                      "pending_count", "reconciled", "explorer", "incoming_only"})

    def test_units(self):
        self.assertEqual(store.units(1_500_000, 6), "1.5")
        self.assertEqual(store.units(10**18, 18), "1")
        self.assertEqual(store.units(1, 18), "0.000000000000000001")
        self.assertEqual(store.usd_value(21_000, 8, store.Decimal("46355.585")), 973)


class StrayHttp:
    """Balance-only JSON-RPC per network URL; `balances` maps (url, contract or None) → int."""

    def __init__(self, balances: dict, down: set = frozenset()):
        self.balances, self.down, self.calls = balances, down, []

    def rpc(self, urls, method, params):
        url = urls[0]
        self.calls.append((url, method))
        if url in self.down:
            raise SourceError("rpc down")
        if method == "eth_getBalance":
            self.assert_me(params[0])
            return hex(self.balances.get((url, None), 0))
        if method == "eth_call":
            self.assert_me("0x" + params[0]["data"][-40:])
            return "0x" + format(self.balances.get((url, params[0]["to"]), 0), "064x")
        raise AssertionError(method)

    def get(self, url, params=None, missing_ok=False):
        return {"data": {"amount": "1000"}}

    @staticmethod
    def assert_me(address):
        assert address.lower() == ME_EVM.lower(), address


class StraysTest(Base):
    ARB = "https://arbitrum-one-rpc.publicnode.com"
    BSC = "https://bsc-rpc.publicnode.com"
    BSC_USDT = "0x55d398326f99059fF775485246999027B3197955"

    def config(self):
        return {**only("usdc-base"), "strays": CONFIG["strays"]}

    def test_balance_changes_are_booked_and_counted(self):
        from donations import strays
        config = self.config()
        http = StrayHttp({(self.ARB, None): 691_579_570_109_968, (self.BSC, self.BSC_USDT): 2 * 10**18})
        http.get = lambda url, params=None, missing_ok=False: {"data": {"amount": "1413.15"}}
        logs = []
        self.assertTrue(strays.due(self.conn, config))
        self.assertEqual(strays.check(self.conn, config, http, logs.append), 2)
        self.assertEqual({m for _, m in http.calls}, {"eth_getBalance", "eth_call"})
        self.assertEqual(sum("first funds" in line for line in logs), 2)
        self.assertFalse(strays.due(self.conn, config))  # not again within the hour
        # Same balance again: nothing new booked.
        strays.check(self.conn, config, http, quiet)
        self.assertEqual(len(self.transfers()), 2)
        start = asset("usdc-base")["start_block"]
        watch(self.conn, only("usdc-base"), FakeHttp(Erc20Test.chain(Erc20Test(), start + 1000)), log=quiet)
        summary = store.fund_summary(self.conn, config)
        rows = {a["id"]: a for a in summary["assets"]}
        arb = rows["stray:arbitrum:ETH"]
        self.assertEqual((arb["network"], arb["balance"], arb["received"], arb["reconciled"]),
                         ("Arbitrum One", "0.000691579570109968", "0.000691579570109968", True))
        self.assertEqual(arb["explorer"], f"https://arbiscan.io/address/{ME_EVM}")
        self.assertEqual(rows["stray:bsc:USDT"]["balance"], "2")
        # 1.50 USDC on Base + 2 USDT (par) + 0.000691… ETH × 1413.15 = 0.98
        self.assertEqual(summary["totals"]["received"], 1.5 + 2 + 0.98)
        self.assertFalse(summary["stale"])  # unannounced networks do not need watcher runs
        # Moved away: an outflow, received stays.
        strays.check(self.conn, config, StrayHttp({(self.BSC, self.BSC_USDT): 2 * 10**18}), quiet)
        arb = {a["id"]: a for a in store.fund_summary(self.conn, config)["assets"]}["stray:arbitrum:ETH"]
        self.assertEqual((arb["balance"], arb["received"]), ("0", "0.000691579570109968"))

    def test_price_missing_then_filled(self):
        from donations import strays
        config = self.config()
        http = StrayHttp({(self.ARB, None): 10**15})
        def down(*_a, **_k):
            raise SourceError("coinbase down")
        http.get = down
        strays.check(self.conn, config, http, quiet)
        self.assertIsNone(self.transfers()[0]["usd_cents"])
        http.get = lambda url, params=None, missing_ok=False: {"data": {"amount": "2000"}}
        strays.check(self.conn, config, http, quiet)
        self.assertEqual([r["usd_cents"] for r in self.transfers()], [200])

    def test_failing_network_keeps_last_balance_and_pass_healthy(self):
        from donations import strays
        config = self.config()
        strays.check(self.conn, config, StrayHttp({(self.ARB, None): 5}), quiet)
        strays.check(self.conn, config, StrayHttp({}, down={self.ARB}), quiet)
        self.assertEqual([r["balance"] for r in store.strays(self.conn)], ["5"])
        self.assertFalse(strays.due(self.conn, config))

    def test_watch_runs_strays_only_when_due(self):
        start = asset("usdc-base")["start_block"]
        config = self.config()
        chain = Erc20Test.chain(Erc20Test(), start + 1000)
        http = FakeHttp(chain)
        http.chain["token_balance"] = 1_500_000
        # FakeHttp answers eth_getBalance/eth_call with the asset's balances: enough to see strays ran.
        chain["eth_balance"] = 0
        self.assertTrue(watch(self.conn, config, http, log=quiet))
        self.assertIn("eth_getBalance", http.calls)
        http.calls.clear()
        watch(self.conn, config, http, log=quiet)
        self.assertNotIn("eth_getBalance", http.calls)

    def test_older_db_without_table(self):
        import sqlite3
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        self.assertEqual(store.strays(conn), [])


class ExpensesTest(Base):
    DATA = {
        "chart_since": "2026-05",
        "invoices": [
            {"id": "play", "date": "2025-09-10", "kind": "platform", "amount": 25.0, "paid_by": "founder",
             "label": {"en": "Play"}, "receipts": []},
            {"id": "future", "date": "2027-05-18", "kind": "domain", "amount": 10.0, "paid_by": "founder",
             "label": {"en": "Renewal"}, "receipts": []},
        ],
        "estimates": [
            {"id": "energy", "kind": "server", "since": "2026-05-18", "paid_by": "founder",
             "watts": 10, "hours_per_month": 730, "usd_per_kwh": 0.182, "sources": ["https://eia.example"]},
            {"id": "internet", "kind": "server", "since": "2026-05-18", "paid_by": "fund",
             "server_gb_per_month": 37.3, "household_gb_per_month": 711.0, "plan_usd_per_month": 75.0},
        ],
        "unmeasured": ["ai"],
    }

    def test_monthly_from_published_parameters(self):
        from donations import expenses
        energy, internet = self.DATA["estimates"]
        self.assertEqual(round(expenses.monthly_usd(energy), 4), round(store.Decimal("1.3286"), 4))
        self.assertEqual(round(expenses.monthly_usd(internet), 2), store.Decimal("3.93"))

    def test_prorated_by_day_and_future_invoices_skipped(self):
        from datetime import date
        from donations import expenses
        costs = expenses.summarize(self.DATA, today=date(2026, 7, 31))
        # May: 14 of its 31 days; June and July: whole months at the monthly figure.
        self.assertEqual(list(costs["months"]), ["2025-09", "2026-05", "2026-06", "2026-07"])
        energy_may = round(1.3286 * 14 / 31 * 100)
        internet_may = round(37.3 / 711 * 75 * 14 / 31 * 100)
        self.assertEqual(costs["months"]["2026-05"], energy_may + internet_may)
        self.assertEqual(costs["months"]["2026-06"], costs["months"]["2026-07"])  # 30 or 31 days alike
        self.assertEqual(costs["months"]["2026-06"], round(1.3286 * 100) + round(37.3 / 711 * 75 * 100))
        self.assertEqual(costs["spent"], sum(costs["months"].values()))
        self.assertNotIn("Renewal", repr(costs))
        # Internet was paid by the fund here: the founder covered the rest.
        internet = [m for m in costs["movements"] if m.get("estimate") == "internet"]
        self.assertEqual(costs["paid_by_founder"], costs["spent"] - sum(round(m["amount"] * 100) for m in internet))
        self.assertEqual(costs["since"], "2025-09-10")
        # One row per month, newest first, each with the days it covers.
        self.assertEqual([(m["date"], m["until"]) for m in internet],
                         [("2026-07-01", "2026-07-31"), ("2026-06-01", "2026-06-30"), ("2026-05-18", "2026-05-31")])
        self.assertEqual(round(internet[-1]["amount"] * 100), internet_may)
        # The method is published once per estimate, not on every row.
        self.assertNotIn("params", internet[0])
        self.assertEqual([e["id"] for e in costs["estimates"]], ["energy", "internet"])
        self.assertEqual(costs["estimates"][1]["monthly"], 3.93)

    def test_grouped_estimates_share_one_row_per_month(self):
        from datetime import date
        from donations import expenses
        data = {"estimates": [{**e, "group": "hosting", "paid_by": "founder"} for e in self.DATA["estimates"]]}
        costs = expenses.summarize(data, today=date(2026, 7, 31))
        rows = costs["movements"]
        self.assertEqual([(m["estimate"], m["date"][:7]) for m in rows],
                         [("hosting", "2026-07"), ("hosting", "2026-06"), ("hosting", "2026-05")])
        self.assertEqual(sorted(rows[0]["parts"]), ["energy", "internet"])
        self.assertAlmostEqual(rows[0]["amount"], sum(rows[0]["parts"].values()))
        self.assertEqual(round(sum(m["amount"] for m in rows) * 100), costs["spent"])
        self.assertEqual([e["group"] for e in costs["estimates"]], ["hosting", "hosting"])

    def test_summary_merges_costs_with_live_months(self):
        from datetime import date
        start = asset("usdc-base")["start_block"]
        watch(self.conn, only("usdc-base"), FakeHttp(Erc20Test.chain(Erc20Test(), start + 1000)), log=quiet)
        config = {**only("usdc-base"), "expenses": self.DATA}
        today = date.today()
        summary = store.fund_summary(self.conn, config, today=today)
        months = [m["month"] for m in summary["months"]]
        self.assertEqual(months[0], "2026-05")
        self.assertEqual(months[-1], today.isoformat()[:7])
        self.assertEqual(len(months), len(set(months)))
        self.assertTrue(all("out" in m and "in" in m for m in summary["months"]))
        self.assertEqual(summary["totals"]["received"], 1.5)
        self.assertGreater(summary["totals"]["spent"], 25)
        self.assertEqual(summary["unmeasured"], ["ai"])
        self.assertEqual(summary["costs_since"], "2025-09-10")

    def test_published_file_is_complete_and_private(self):
        import re
        from donations import expenses
        data = expenses.load()
        for item in data["invoices"]:
            self.assertEqual(set(item["label"]), {"es", "en", "de", "fr", "it", "pt", "zh"}, item["id"])
            self.assertIn(item["paid_by"], {"founder", "fund"})
            for receipt in item["receipts"]:
                self.assertIn(receipt["kind"], {"invoice", "registry"})
                self.assertTrue(receipt["url"].startswith("https://"), receipt)
                # A redacted invoice copy must exist in the web checkout it is served from.
                web = Path(__file__).resolve().parents[2] / "scrollia-web"
                prefix = "https://scrollia.org/"
                if receipt["kind"] == "invoice" and web.exists():
                    self.assertTrue(receipt["url"].startswith(prefix), receipt)
                    self.assertTrue((web / receipt["url"][len(prefix):].split("?")[0]).is_file(), receipt)
        text = expenses.PATH.read_text()
        self.assertNotRegex(text, r"IN-\d{6,}|PDS\.|COS-|@|•{2,}|\d{4} ?\d{4} ?\d{4}")
        for estimate in data["estimates"]:
            self.assertTrue(estimate["sources"], estimate["id"])
            self.assertGreater(expenses.monthly_usd(estimate), 0)


class AlertsTest(Base):
    """ntfy alerts: off without a topic, no replay of history, each alarm once."""

    def setUp(self):
        super().setUp()
        from unittest import mock
        from donations import alerts
        self.alerts = alerts
        self.sent = []
        self.post = lambda name, title, message, priority: self.sent.append((title, priority))
        patcher = mock.patch.object(alerts, "topic", return_value="test-topic")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = only("usdc-base")

    def add(self, tx, direction):
        from donations.sources import Seen
        with store.Tx(self.conn):
            store.record_seen(self.conn, "usdc-base", Seen(tx, 0, direction, 2_500_000, 100, None))

    def notify(self, post=None):
        self.sent.clear()
        return self.alerts.notify(self.conn, self.config, post=post or self.post)

    def test_off_without_topic(self):
        from unittest import mock
        with mock.patch.object(self.alerts, "topic", return_value=None):
            self.assertEqual(self.notify(), 0)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM sqlite_master WHERE name='alerts'").fetchone())

    def test_outflow_alerts_once_and_history_is_not_replayed(self):
        self.add("0xold", "out")
        self.assertEqual(self.notify(), 0)
        self.add("0xdonation", "in")
        self.assertEqual(self.notify(), 0)  # donations are not alarms
        self.add("0xnew", "out")
        self.assertEqual(self.notify(), 1)
        self.assertEqual(self.sent, [("Scrollia: funds LEFT a wallet", "urgent")])
        self.assertEqual(self.notify(), 0)

    def test_mismatch_alerts_once_and_when_resolved(self):
        self.notify()
        with store.Tx(self.conn):
            store.record_check(self.conn, "usdc-base", 1, 0)
        self.assertEqual(self.notify(), 1)
        self.assertEqual(self.notify(), 0)
        with store.Tx(self.conn):
            store.record_check(self.conn, "usdc-base", 0, 0)
        self.assertEqual(self.notify(), 1)
        self.assertEqual(self.sent[0][0], "Scrollia: resolved")

    def test_failed_send_is_retried(self):
        self.notify()
        self.add("0xnew", "out")
        def broken(*args):
            raise OSError("offline")
        self.assertEqual(self.notify(broken), 0)
        self.assertEqual(self.notify(), 1)


class KofiTest(Base):
    """Ko-fi webhook: token, idempotency, no personal data, USD in the summary."""

    def setUp(self):
        super().setUp()
        import json
        from unittest import mock
        from donations import kofi
        self.kofi = kofi
        token = Path(self.tmp.name) / "kofi-token"
        token.write_text("a1b2c3d4-0000-0000-0000-000000000000\n")
        patcher = mock.patch.object(kofi, "TOKEN_FILE", token)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.payload = lambda **kw: json.dumps({
            "verification_token": "a1b2c3d4-0000-0000-0000-000000000000", "message_id": "m1",
            "timestamp": "2026-12-09T20:00:00Z", "type": "Donation", "from_name": "Ana",
            "message": "hola", "email": "ana@example.com", "amount": "1.00", "currency": "USD", **kw})

    def test_stores_once_without_personal_data(self):
        self.assertTrue(self.kofi.record(self.conn, self.payload()))
        self.assertFalse(self.kofi.record(self.conn, self.payload()))  # Ko-fi retry
        rows = [tuple(r) for r in self.conn.execute("SELECT * FROM kofi")]
        self.assertEqual(rows, [("m1", "2026-12-09T20:00:00Z", "Donation", 100, "USD")])

    def test_ko_fi_test_payments_are_not_counted(self):
        self.assertFalse(self.kofi.record(self.conn, self.payload(
            kofi_transaction_id="00000000-1111-2222-3333-444444444444")))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM sqlite_master WHERE name='kofi'").fetchone()[0], 0)

    def test_rejects_bad_token_amount_or_payload(self):
        for bad in (self.payload(verification_token="x"), self.payload(amount="0"), "{", ""):
            with self.assertRaises(self.kofi.Rejected):
                self.kofi.record(self.conn, bad)
        with mock_token(self.kofi, None):
            with self.assertRaises(self.kofi.Rejected):
                self.kofi.record(self.conn, self.payload())

    def test_usd_counts_in_the_fund_summary(self):
        self.kofi.record(self.conn, self.payload(amount="3.50"))
        self.kofi.record(self.conn, self.payload(message_id="m2", currency="EUR"))
        with store.Tx(self.conn):
            store.record_run(self.conn, "usdc-base", None)
        summary = store.fund_summary(self.conn, only("usdc-base"), today=None)
        row = next(a for a in summary["assets"] if a["id"] == "kofi")
        self.assertEqual((row["received"], row["network"], row["incoming_only"]), ("3.50", "Ko-fi", True))
        self.assertEqual(summary["totals"]["received"], 3.5)
        self.assertNotIn("Ana", str(summary))


def mock_token(kofi, value):
    from unittest import mock
    return mock.patch.object(kofi, "_token", return_value=value)


class ConfigTest(unittest.TestCase):
    def test_matches_web_config(self):
        web = Path(__file__).resolve().parents[2] / "scrollia-web" / "support" / "config.js"
        if not web.exists():
            self.skipTest("scrollia-web checkout not beside scrollia-api")
        text = web.read_text()
        for a in CONFIG["assets"]:
            self.assertIn(a["address"], text, a["id"])
            if "contract" in a:
                self.assertIn(a["contract"], text, a["id"])


if __name__ == "__main__":
    unittest.main()
