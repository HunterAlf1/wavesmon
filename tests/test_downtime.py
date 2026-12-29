"""Monitor off-time, uptime coverage and scanner catch-up.  Run:  python -m unittest discover -s tests"""
import logging
import sys
import tempfile
import time
import unittest
import warnings
from pathlib import Path

logging.disable(logging.CRITICAL)
warnings.simplefilter("ignore", ResourceWarning)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from wavesmon.__main__ import note_downtime   # noqa: E402
from wavesmon.alerts import Alerter            # noqa: E402
from wavesmon.db import DB                      # noqa: E402


class Cfg:
    alerts = {"cooldown_minutes": 30}


def tmp_db() -> DB:
    return DB(str(Path(tempfile.mkdtemp()) / "t.db"))


class Downtime(unittest.TestCase):
    def test_gap_is_recorded_and_stale_problems_dropped(self):
        db = tmp_db()
        al = Alerter(Cfg, db)
        al.condition("site:1", True, "critical", "sites", "Example is down")
        db.set("sites_status", {"1": {"state": "down"}})
        db.set("heartbeat", time.time() - 17 * 86400)
        al = Alerter(Cfg, db)            # a fresh start reads the saved state
        note_downtime(db, al)
        self.assertEqual(db.get("active_conditions"), [])
        self.assertEqual(db.get("sites_status"), {})
        self.assertEqual(len(db.get("offline_periods")), 1)
        ev = db.events(5)
        self.assertTrue(ev[0]["title"].startswith("Monitor was off for 17 days"))
        self.assertIn("Example is down", ev[0]["body"])
        # no "resolved" event: nobody knows when it ended
        self.assertFalse(any(e["severity"] == "resolved" for e in ev))

    def test_short_restart_is_not_a_gap(self):
        db = tmp_db()
        al = Alerter(Cfg, db)
        al.condition("site:1", True, "critical", "sites", "Example is down")
        db.set("heartbeat", time.time() - 60)
        note_downtime(db, al)
        self.assertEqual(db.get("active_conditions"), ["site:1"])
        self.assertIsNone(db.get("offline_periods"))

    def test_clean_stop_is_named(self):
        db = tmp_db()
        db.set("heartbeat", time.time() - 3 * 3600)
        db.set("stopped_cleanly", True)
        note_downtime(db, Alerter(Cfg, db))
        self.assertTrue(db.events(1)[0]["body"].startswith("Stopped from"))
        self.assertFalse(db.get("stopped_cleanly"))


class Coverage(unittest.TestCase):
    def test_coverage_counts_hours_with_data(self):
        db = tmp_db()
        now = time.time()
        for h in range(3):                       # three of the last 24 hours have checks
            db.metric("site_up:1", 1, now - h * 3600 - 60)
        self.assertEqual(db.uptime("site_up:1", 86400), 100.0)
        self.assertAlmostEqual(db.coverage("site_up:1", 86400), 3 / 24, places=2)
        self.assertEqual(db.coverage("nothing", 86400), 0)


class CatchUp(unittest.IsolatedAsyncioTestCase):
    async def test_no_spike_check_while_far_behind(self):
        from wavesmon.monitors.scanner import ChainScanner

        class SCfg:
            scanner = {"catchup_blocks": 30, "warmup_hours": 0}
            health = {}
            tracked_assets, watched_addresses = [], {}
            raw = {}
            endpoints = {"waves_explorer": "https://wavesexplorer.com"}

        class Waves:
            async def height(self):
                return 1000

            async def block_at(self, h):
                return {"height": h, "timestamp": (time.time() - (1000 - h) * 60) * 1000,
                        "transactions": [], "id": f"b{h}", "reference": f"b{h - 1}"}

        db = tmp_db()
        db.set("scan_height", 100)
        sc = ChainScanner(SCfg, db, Alerter(Cfg, db), Waves(), None)
        called = []
        sc.check_failed_spike = lambda: called.append(1)
        await sc.scan_once(max_blocks=50)
        st = db.get("scan_status")
        self.assertTrue(st["catching_up"])
        self.assertEqual(st["behind"], 998 - 150)   # stays two blocks behind the top
        self.assertEqual(called, [])
        db.set("scan_height", 990)
        await sc.scan_once(max_blocks=50)
        self.assertFalse(db.get("scan_status")["catching_up"])
        self.assertEqual(called, [1])


class BuybackTime(unittest.IsolatedAsyncioTestCase):
    async def test_block_time_beats_signed_timestamp(self):
        from wavesmon.monitors.xtn import XtnMonitor

        class XCfg:
            raw = {"xtn": {}}
            endpoints = {"waves_explorer": "https://wavesexplorer.com"}

        block_ms = 1_800_000_000_000

        class Waves:
            async def get(self, path):
                return {"timestamp": block_ms} if path == "/blocks/headers/at/42" else None

        x = XtnMonitor(XCfg, tmp_db(), None, Waves(), None, None)
        signed_two_hours_early = {"height": 42, "timestamp": block_ms - 2 * 3600 * 1000}
        self.assertEqual(await x.block_time(signed_two_hours_early), block_ms / 1000)
        # no block known (pending): fall back to the signed time
        self.assertEqual(await x.block_time({"timestamp": 5000}), 5)


class XtnSupply(unittest.IsolatedAsyncioTestCase):
    """Every XTN in exactly one group; the checks catch it when that isn't so."""

    def make(self, stake_amount=35_000_000):
        from wavesmon.monitors import xtn as X

        class XCfg:
            raw = {"xtn": {}}
            endpoints = {"waves_explorer": "https://wavesexplorer.com"}

        U = 10**6
        total = 289_000_000
        bal = {X.NEUTRINO_MAIN: 7_000_000, X.NEUTRINO_LIQUIDATION: 1_000, X.VIRES_OLD_VESTING: 186_000_000,
               X.XTN_STAKING: 40_000_000}
        others = {"3PwalletA" + "X" * 26: 50_000_000, "3PwalletB" + "X" * 26: total - sum(bal.values()) - 50_000_000}
        holders = {**bal, **others}
        key = f"%s%s%s__paramByUser__{X.VIRES_VESTING}__amount"

        class Resp:
            def __init__(s, j): s.j = j
            def json(s): return s.j

        class Waves:
            async def tx_info(s, _): return {"quantity": 1_000_000_000_000 * U}
            async def asset_balance(s, addr, _): return bal.get(addr, 0) * U
            async def asset(s, _): return {"quantity": total * U, "decimals": 6}
            async def height(s): return 100
            async def data(s, addr, keys=None, matches=None):
                if addr == X.XTN_STAKING:
                    return [{"key": "other", "value": 1}, {"key": key, "value": stake_amount * U}]
                return [{"key": "3Puser1" + "X" * 28 + "_USDN", "value": 30_000_000 * U},
                        {"key": "3Puser2" + "X" * 28 + "_USDN", "value": 8_000_000 * U},
                        {"key": "3Puser3" + "X" * 28 + "_USDN", "value": 0}]
            async def _request(s, *a, **k):
                return Resp({"result": {"value": {"_2": {"value": "markets_globallyAvailableToday: 190000000000"}}}})
            async def get(s, path):
                return {"items": {a: v * U for a, v in holders.items()}, "hasNext": False}

        db = tmp_db()
        db.metric("price:XTN", 0.02)
        return X.XtnMonitor(XCfg, db, None, Waves(), None, None), total

    async def test_groups_add_up_exactly(self):
        x, total = self.make()
        st = {}
        await x.supply_breakdown(st, {"quantity": total * 10**6, "decimals": 6}, time.time())
        b = st["breakdown"]
        self.assertEqual(b["burned"], 1_000_000_000_000 - total)
        self.assertEqual(b["locked_total"], 7_001_000)
        self.assertEqual(b["circulating"], total - 7_001_000)
        self.assertEqual(b["free"], total - 7_001_000 - 186_000_000 - 40_000_000)
        self.assertEqual(b["other_stakers"], 5_000_000)
        self.assertEqual(b["vires_vesting_total"], 186_000_000 + 35_000_000)
        self.assertEqual(b["locked_total"] + b["vires_old_vesting"] + b["staking"] + b["free"], total)
        self.assertTrue(b["all_ok"], b["checks"])
        vb = b["vesting_book"]
        self.assertEqual((vb["owed"], vb["accounts"], vb["gap"]), (38_000_000, 2, 3_000_000))
        self.assertEqual(vb["daily_cap"], 190_000)
        hc = b["holders_check"]
        self.assertTrue(hc["sum_ok"] and hc["free_ok"], hc)
        self.assertEqual(hc["free_by_holders"], b["free"])

    async def test_stake_larger_than_staking_is_flagged(self):
        x, total = self.make(stake_amount=45_000_000)       # books claim more than the contract holds
        st = {}
        await x.supply_breakdown(st, {"quantity": total * 10**6, "decimals": 6}, time.time())
        self.assertFalse(st["breakdown"]["all_ok"])
        bad = [c["name"] for c in st["breakdown"]["checks"] if not c["ok"]]
        self.assertIn("Vires vesting stake fits inside the staking contract's balance", bad)


class Forks(unittest.IsolatedAsyncioTestCase):
    """A stored block the chain disagrees with: growing block vs real rollback."""

    def setUp(self):
        from wavesmon.forks import ForkInspector

        class FCfg:
            watched_addresses = {}

        self.chain = {}

        class Waves:
            async def block_at(_, h):
                return self.chain.get(h)

            async def get(_, path):
                return []

            async def tx_info(_, txid):
                return {"height": 12} if txid == "moved" else None

        self.db = tmp_db()
        self.f = ForkInspector(FCfg, self.db, Waves())

    def store(self, h, bid, gen, txids):
        self.db.conn.execute("INSERT OR REPLACE INTO blocks VALUES (?,?,?,?,?,?)", (h, bid, 0, gen, len(txids), 0))
        self.f.remember(h, {"transactions": [{"id": t} for t in txids]})

    def chain_block(self, h, bid, gen, txids):
        self.chain[h] = {"height": h, "id": bid, "generator": gen, "timestamp": 0,
                         "transactions": [{"id": t} for t in txids]}

    async def test_growing_block_is_not_a_fork(self):
        self.store(9, "p", "G1", ["a"]); self.chain_block(9, "p", "G1", ["a"])
        self.store(10, "early", "G2", ["x", "y"]); self.chain_block(10, "final", "G2", ["x", "y", "z"])
        r = await self.f.investigate(10)
        self.assertEqual((r["verdict"], r["depth"]), ("microblock", 1))
        self.assertEqual(r["blocks"][0]["only_canonical"], ["z"])

    async def test_real_rollback(self):
        self.store(8, "q", "G1", []); self.chain_block(8, "q", "G1", [])
        self.store(9, "a9", "G1", ["moved"]); self.chain_block(9, "b9", "G3", [])
        self.store(10, "a10", "G2", ["gone"]); self.chain_block(10, "b10", "G3", [])
        r = await self.f.investigate(10)
        self.assertEqual((r["verdict"], r["depth"]), ("fork", 2))
        status = {m["id"]: m["status"] for m in r["moved_txs"]}
        self.assertEqual(status["moved"], "included in block 12")
        self.assertTrue(status["gone"].startswith("dropped"))

    async def test_no_answer_is_not_all_clear(self):
        self.store(10, "a", "G1", [])
        with self.assertRaises(RuntimeError):
            await self.f.investigate(10)


class RateLimit(unittest.IsolatedAsyncioTestCase):
    async def test_429_moves_to_next_node_at_once(self):
        import httpx
        from wavesmon.clients import WavesNode
        hits = []

        def handler(req):
            hits.append(req.url.host)
            if req.url.host == "a":
                return httpx.Response(429, json={"error": "too many requests"})
            return httpx.Response(200, json={"height": 7})

        w = WavesNode(["http://a", "http://b"])
        w.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.assertEqual(await w.height(), 7)
        self.assertEqual(hits, ["a", "b"])            # no second try on the rate-limited node
        self.assertEqual(await w.height(), 7)
        self.assertEqual(hits, ["a", "b", "b"])       # and it's skipped while it cools down


class Known(unittest.TestCase):
    """Intentional and acknowledged problems are shown but not counted."""

    def setUp(self):
        from fastapi.testclient import TestClient
        from wavesmon.web import make_app

        class WCfg:
            raw, watch, watched_addresses, dashboard = {}, [], {}, {}
            endpoints = {"waves_explorer": "https://wavesexplorer.com", "unit0_explorer": "https://x"}

        self.db = tmp_db()
        self.db.set("protocols_status", [
            {"name": "Paused on purpose", "state": "expected", "checks": [
                {"type": "flag", "label": "System paused", "state": "expected"}]},
            {"name": "Broken", "state": "restricted", "checks": [
                {"type": "flag", "label": "Swaps paused", "state": "restricted"}]}])
        self.api = TestClient(make_app(WCfg, self.db), base_url="http://127.0.0.1")
        self.h = {"X-Requested-With": "wavesmon"}

    def tiles(self):
        o = self.api.get("/api/overview").json()
        return o["count"], {t["name"]: t for t in o["tiles"]}

    def test_expected_is_known_and_ack_stops_counting(self):
        count, t = self.tiles()
        self.assertEqual(t["Paused on purpose"]["known"], "expected")
        self.assertEqual(count["warn"], 1)                    # only "Broken" counts
        self.assertEqual(count["known"], 1)
        b = t["Broken"]
        self.api.post("/api/ack", json={"id": b["id"], "sig": b["sig"]}, headers=self.h)
        count, t = self.tiles()
        self.assertEqual(t["Broken"]["known"], "acknowledged")
        self.assertEqual(count["warn"], 0)
        # the problem changes: it counts again
        st = self.db.get("protocols_status")
        st[1]["checks"][0]["label"] = "Everything paused"
        self.db.set("protocols_status", st)
        count, t = self.tiles()
        self.assertNotIn("known", t["Broken"])
        self.assertEqual(count["warn"], 1)

    def test_unchanged_amber_becomes_known_after_a_day(self):
        _, t = self.tiles()
        seen = self.db.get("tile_seen")
        seen[t["Broken"]["id"]]["since"] -= 25 * 3600
        self.db.set("tile_seen", seen)
        count, t = self.tiles()
        self.assertEqual(t["Broken"]["known"], "unchanged")
        self.assertEqual(count["warn"], 0)

    def test_attention_lists_ongoing_problems_without_a_tile(self):
        now = time.time()
        self.db.set("active_conditions", ["ex:gate:WAVES:deposit", "ex:htx:WAVES:deposit", "node:outdated:http://a",
                                          "node:a", "site:4"])
        self.db.set("active_titles", {"ex:gate:WAVES:deposit": "Gate closed", "ex:htx:WAVES:deposit": "HTX closed",
                                      "node:outdated:http://a": "Node a is old", "node:a": "Node a down", "site:4": "S down"})
        self.db.set("active_since", {"ex:htx:WAVES:deposit": now - 2 * 86400, "ex:gate:WAVES:deposit": now - 60})
        rows = {r["title"]: r for r in self.api.get("/api/overview").json()["attention"]}
        self.assertEqual(set(rows), {"Paused on purpose", "Broken", "Gate closed", "HTX closed", "Node a is old"})
        self.assertEqual(rows["HTX closed"]["known"], "unchanged")          # closed for two days: not news
        self.assertIsNone(rows["Gate closed"]["known"])
        self.assertEqual(rows["Gate closed"]["panel"], "exchanges")
        self.api.post("/api/ack", json={"id": rows["Gate closed"]["id"], "sig": rows["Gate closed"]["sig"]}, headers=self.h)
        rows = {r["title"]: r for r in self.api.get("/api/overview").json()["attention"]}
        self.assertEqual(rows["Gate closed"]["known"], "acknowledged")
        self.db.set("active_conditions", [])                                # reopened: the acknowledgement is gone
        self.api.get("/api/overview")
        self.assertEqual([k for k in self.db.get("tile_acks") if k.startswith("cond:")], [])

    def test_coming_up_is_sorted_by_date(self):
        self.db.set("protocol_status", {
            "rewards": {"height": 1000, "checked": time.time(), "votingThreshold": 5001, "in_vote": True, "boost_left": 90,
                        "votes": {"increase": 10, "decrease": 4000},
                        "progress": {"blocks_left": 60, "sides": {"decrease": {"will_pass": True}}}},
            "features": {"30": {"id": 30, "name": "F", "status": "APPROVED", "height": 1030},
                         "19": {"id": 19, "name": "Old", "status": "ACTIVATED", "height": 5}}})
        up = self.api.get("/api/overview").json()["upcoming"]
        self.assertEqual([u["title"] for u in up], ["#30 F goes live", "Block reward vote ends", "×10 block reward boost ends"])
        self.assertIn("lower: 4,000 of 5,001 votes needed, heading to pass", up[1]["detail"])

    def test_events_can_be_grouped(self):
        for t in ("A", "B", "A"):
            self.db.add_event("warning", "sites", t)
        self.assertEqual([(e["title"], e["repeats"]) for e in self.api.get("/api/events?group=1").json()], [("A", 2), ("B", 1)])
        self.assertEqual(len(self.api.get("/api/events").json()), 3)


if __name__ == "__main__":
    unittest.main()
