"""Fast unit tests (no network).  Run:  python -m unittest discover -s tests"""
import asyncio
import sqlite3
import sys
import tempfile
import time
import unittest
import warnings
from pathlib import Path

import logging

import httpx

logging.disable(logging.CRITICAL)
warnings.simplefilter("ignore", ResourceWarning)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from wavesmon.alerts import Alerter                      # noqa: E402
from wavesmon.clients import ApiError, WavesNode         # noqa: E402
from wavesmon.db import DB, MIGRATIONS                   # noqa: E402
from wavesmon.explorer import address_url                # noqa: E402
from wavesmon.monitors.health import HealthMonitor, parse_block_delay  # noqa: E402

A, B = "http://node-a", "http://node-b"


class FakeCfg:
    alerts = {"cooldown_minutes": 30}
    health = {"node_lag_blocks": 5, "node_fail_count": 2, "waves_stall_seconds": 300}
    endpoints = {"waves_explorer": "https://wavesexplorer.com"}


def tmp_db() -> DB:
    return DB(str(Path(tempfile.mkdtemp()) / "t.db"))


def node_with(handler, nodes=(A, B)) -> WavesNode:
    w = WavesNode(list(nodes))
    w.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return w


def run(coro):
    return asyncio.run(coro)


class NodeFailover(unittest.TestCase):
    def test_uses_first_node_when_healthy(self):
        seen = []
        def h(req):
            seen.append(req.url.host)
            return httpx.Response(200, json={"height": 7})
        w = node_with(h)
        self.assertEqual(run(w.height()), 7)
        self.assertEqual(seen, ["node-a"])

    def test_falls_back_and_skips_broken_node(self):
        seen = []
        def h(req):
            seen.append(req.url.host)
            return httpx.Response(502) if req.url.host == "node-a" else httpx.Response(200, json={"height": 9})
        w = node_with(h)
        w_sleep = asyncio.sleep
        async def no_sleep(_):  # keep the test fast
            await w_sleep(0)
        import wavesmon.clients as c
        c.asyncio.sleep, orig = no_sleep, c.asyncio.sleep
        try:
            self.assertEqual(run(w.height()), 9)
            self.assertEqual(seen, ["node-a", "node-a", "node-b"])
            seen.clear()
            self.assertEqual(run(w.height()), 9)       # node-a is skipped for a while
            self.assertEqual(seen, ["node-b"])
        finally:
            c.asyncio.sleep = orig

    def test_all_nodes_down_raises(self):
        w = node_with(lambda req: httpx.Response(503))
        import wavesmon.clients as c
        orig = c.asyncio.sleep
        async def no_sleep(_):
            await orig(0)
        c.asyncio.sleep = no_sleep
        try:
            with self.assertRaises(ApiError):
                run(w.height())
        finally:
            c.asyncio.sleep = orig

    def test_404_is_none_not_failover(self):
        seen = []
        def h(req):
            seen.append(req.url.host)
            return httpx.Response(404)
        self.assertIsNone(run(node_with(h).tx_info("nope")))
        self.assertEqual(seen, ["node-a"])


class NodeComparison(unittest.TestCase):
    def monitor(self, handler):
        db = tmp_db()
        alerter = Alerter(FakeCfg, db)
        return HealthMonitor(FakeCfg, db, alerter, node_with(handler), unit0=None), db, alerter

    def header(self, height, age=10):
        return {"height": height, "timestamp": int((time.time() - age) * 1000), "generator": "3Pgen",
                "transactionCount": 1}

    def test_lagging_node_warns_but_chain_ok(self):
        hm, db, al = self.monitor(lambda req: httpx.Response(
            200, json=self.header(100 if req.url.host == "node-a" else 90)))
        run(hm.check_waves())
        self.assertTrue(hm.status["waves"]["ok"])
        self.assertEqual(hm.status["waves"]["height"], 100)
        self.assertIn("node:node-b", al.active)
        self.assertEqual(al.severity["node:node-b"], "warning")
        self.assertNotIn("waves:stall", al.active)

    def test_stall_judged_on_best_node(self):
        # node-a is stuck 20 min in the past, node-b is fresh → chain is fine
        hm, db, al = self.monitor(lambda req: httpx.Response(
            200, json=self.header(100, age=1200) if req.url.host == "node-a" else self.header(150)))
        run(hm.check_waves())
        self.assertTrue(hm.status["waves"]["ok"])
        self.assertNotIn("waves:stall", al.active)
        self.assertIn("node:node-a", al.active)

    def test_unreachable_node_needs_repeated_failures(self):
        def h(req):
            if req.url.host == "node-b":
                raise httpx.ConnectError("refused")
            return httpx.Response(200, json=self.header(100))
        hm, db, al = self.monitor(h)
        run(hm.check_waves())
        self.assertNotIn("node:node-b", al.active)           # one failure: not yet
        run(hm.check_waves())
        self.assertIn("node:node-b", al.active)              # node_fail_count = 2
        self.assertEqual([n["ok"] for n in hm.status["nodes"]], [True, False])

    def test_all_nodes_down_raises(self):
        def h(req):
            raise httpx.ConnectError("refused")
        hm, db, al = self.monitor(h)
        with self.assertRaises(RuntimeError):
            run(hm.check_waves())


class Conditions(unittest.TestCase):
    def test_condition_lifecycle(self):
        db = tmp_db()
        al = Alerter(FakeCfg, db)
        al.condition("x", True, "critical", "health", "X broken")
        al.condition("x", True, "critical", "health", "X broken")   # within cooldown: one event
        self.assertEqual(db.get("active_severity"), {"x": "critical"})
        al.condition("x", False, "critical", "health", "X broken", resolved_title="X fixed")
        titles = [e["title"] for e in db.events()]
        self.assertEqual(titles, ["X fixed", "X broken"])
        self.assertEqual(db.get("active_conditions"), [])
        self.assertEqual(db.get("active_severity"), {})
        self.assertEqual(db.get("active_since"), {})

    def test_ongoing_problem_is_one_event_however_long_it_lasts(self):
        db = tmp_db()
        al = Alerter(FakeCfg, db)
        al.condition("x", True, "warning", "health", "X slow")
        al.last_sent.clear()                                        # the cooldown is long over
        al.condition("x", True, "warning", "health", "X slow")
        self.assertEqual(len(db.events()), 1)
        Alerter(FakeCfg, db).condition("x", True, "warning", "health", "X slow")   # nor after a restart
        self.assertEqual(len(db.events()), 1)
        al.condition("x", True, "critical", "health", "X down")     # getting worse is news
        self.assertEqual([e["title"] for e in db.events()], ["X down", "X slow"])


class Migrations(unittest.TestCase):
    def test_old_database_is_migrated(self):
        path = str(Path(tempfile.mkdtemp()) / "old.db")
        c = sqlite3.connect(path)
        c.executescript("CREATE TABLE samples (asset TEXT, amount REAL, ts REAL);"
                        "CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT); INSERT INTO kv VALUES ('arbitrage','{}');")
        c.commit(); c.close()
        db = DB(path)
        tables = {r[0] for r in db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("samples", tables)
        self.assertIsNone(db.get("arbitrage"))
        self.assertEqual(db.conn.execute("PRAGMA user_version").fetchone()[0], len(MIGRATIONS))
        DB(path)  # reopening doesn't re-run anything

    def test_w8_links_move_to_wavesexplorer(self):
        path = str(Path(tempfile.mkdtemp()) / "old.db")
        db = DB(path)
        db.add_resource("w8.io", "https://w8.io/", ok_codes=[200, 403])
        db.add_resource("Other", "https://example.com/")
        db.add_event("info", "waves", "t", '<a href="https://w8.io/tx/Ab1">x</a> <a href="https://w8.io/block/42">b</a> '
                                           '<a href="https://w8.io/3PAbc">a</a> <a href="https://w8.io/alias:W:bob">n</a>')
        db.conn.execute("PRAGMA user_version = 3")
        db = DB(path)
        self.assertEqual([r["name"] for r in db.resources()], ["Other"])
        self.assertEqual(db.events()[0]["body"],
                         '<a href="https://wavesexplorer.com/tx/Ab1">x</a> '
                         '<a href="https://wavesexplorer.com/blocks/42">b</a> '
                         '<a href="https://wavesexplorer.com/address/3PAbc">a</a> '
                         '<a href="https://wavesexplorer.com/aliases/bob">n</a>')
        self.assertEqual(address_url("https://e", "alias:W:bob"), "https://e/aliases/bob")
        self.assertEqual(address_url("https://e", "3PAbc"), "https://e/address/3PAbc")


class Sites(unittest.TestCase):
    def setUp(self):
        from wavesmon.monitors import sites as S
        self.S = S

        class Cfg(FakeCfg):
            raw = {"sites": {"fail_count": 2, "slow_ms": 500, "timeout_seconds": 2,
                             "rdap_url": "https://rdap.test/domain/"}}
        self.db = tmp_db()
        self.al = Alerter(Cfg, self.db)
        self.sm = S.SiteMonitor(Cfg, self.db, self.al)
        self.page = {"code": 200, "text": "<title>Vires</title>"}
        self.rdap_days = 400

        def handler(req):
            if req.url.host == "rdap.test":
                exp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + self.rdap_days * 86400))
                return httpx.Response(200, json={"events": [{"eventAction": "registration", "eventDate": "2020-01-01T00:00:00Z"},
                                                            {"eventAction": "expiration", "eventDate": exp}]})
            return httpx.Response(self.page["code"], text=self.page["text"])
        self.sm.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.cert_days = 90

        async def fake_cert(host, port=443):
            return time.time() + self.cert_days * 86400
        self.sm.cert_expiry = fake_cert
        rid = self.db.add_resource("Vires", "https://app.vires.finance/", "DeFi", expect="vires")
        self.r = next(x for x in self.db.resources() if x["id"] == rid)

    def status(self):
        return self.db.get("sites_status")[str(self.r["id"])]

    def test_helpers(self):
        S = self.S
        self.assertEqual(S.registrable_domain("app.vires.finance"), "vires.finance")
        self.assertFalse(S.is_public_host("127.0.0.1"))
        self.assertFalse(S.is_public_host("localhost"))
        self.assertTrue(S.is_public_host("bridge.pepe.team"))
        self.assertIsNone(S.rdap_expiry({"events": []}))

    def test_down_needs_consecutive_failures_and_recovers(self):
        run(self.sm.check(self.r))
        self.assertEqual(self.status()["state"], "up")
        self.page = {"code": 200, "text": "DEPLOYMENT_DISABLED"}          # wrong page
        run(self.sm.check(self.r))
        self.assertEqual(self.status()["state"], "up")                     # one blip isn't down
        run(self.sm.check(self.r))
        self.assertEqual(self.status()["state"], "down")
        self.assertIn("contain", self.status()["error"])
        self.assertIn(f"site:{self.r['id']}", self.al.active)
        self.page = {"code": 200, "text": "VIRES app"}
        run(self.sm.check(self.r))
        self.assertEqual(self.status()["state"], "up")
        self.assertNotIn(f"site:{self.r['id']}", self.al.active)
        titles = [e["title"] for e in self.db.events()]
        self.assertIn("Vires is down", titles)
        self.assertIn("Vires is back up", titles)

    def test_http_error_code_is_failure(self):
        self.page = {"code": 402, "text": "Payment required"}
        run(self.sm.check(self.r)); run(self.sm.check(self.r))
        self.assertEqual(self.status()["state"], "down")
        self.assertTrue(self.status()["error"].startswith("HTTP 402"))

    def test_ssl_and_domain_expiry(self):
        run(self.sm.check(self.r))
        self.assertAlmostEqual(self.status()["ssl_days"], 90, delta=1)
        self.assertAlmostEqual(self.status()["domain_days"], 400, delta=1)
        self.assertEqual(self.status()["domain"], "vires.finance")
        self.assertFalse(any(k.startswith(("cert:", "domain:")) for k in self.al.active))
        self.cert_days, self.rdap_days = 5, 10
        self.sm.cert_checked.clear(); self.sm.domain_checked.clear()
        run(self.sm.check(self.r))
        self.assertEqual(self.al.severity["cert:app.vires.finance"], "warning")
        self.assertEqual(self.al.severity["domain:vires.finance"], "warning")
        self.cert_days = 1
        self.sm.cert_checked.clear()
        run(self.sm.check(self.r))
        self.assertEqual(self.al.severity["cert:app.vires.finance"], "critical")

    def test_cert_lookup_cached(self):
        calls = []
        orig = self.sm.cert_expiry
        async def counting(host, port=443):
            calls.append(host)
            return await orig(host, port)
        self.sm.cert_expiry = counting
        run(self.sm.check(self.r)); run(self.sm.check(self.r))
        self.assertEqual(len(calls), 1)

    def test_resource_removal_clears_status(self):
        run(self.sm.check(self.r))
        self.db.remove_resource(self.r["id"])
        self.assertNotIn(str(self.r["id"]), self.db.get("sites_status"))


class Protocols(unittest.TestCase):
    ADDR = "3PProtoXXXXXXXXXXXXXXXXXXXXXXXXXXXX"

    def setUp(self):
        from wavesmon.monitors.protocols import ProtocolMonitor
        test = self

        class FakeWaves:
            async def get(self, path, params=None):
                return [test.txs]

            async def data(self, address, keys=None, matches=None):
                return [{"key": k, "value": test.flags[k]} for k in keys or [] if k in test.flags]

        class Cfg(FakeCfg):
            raw = {"protocols": [{"name": "Lend", "checks": [
                {"type": "activity", "address": self.ADDR, "max_idle_hours": 24},
                {"type": "flag", "address": self.ADDR, "key": "paused", "ok": False, "default": False},
                {"type": "failures", "address": self.ADDR}]}]}
        self.db = tmp_db()
        self.al = Alerter(Cfg, self.db)
        self.pm = ProtocolMonitor(Cfg, self.db, self.al, FakeWaves())
        self.txs, self.flags = [], {}

    def invoke(self, hours_ago, ok=True, dapp=None):
        return {"type": 16, "dApp": dapp or self.ADDR, "timestamp": (time.time() - hours_ago * 3600) * 1000,
                "applicationStatus": "succeeded" if ok else "script_execution_failed"}

    def result(self):
        run(self.pm.check_all())
        return self.db.get("protocols_status")[0]

    def test_recent_success_is_ok_and_failed_calls_ignored(self):
        self.txs = [self.invoke(0.1, ok=False), self.invoke(3)]
        p = self.result()
        self.assertEqual(p["state"], "ok")
        self.assertIn("3 h ago", p["checks"][0]["detail"])

    def test_idle_is_problem(self):
        self.txs = [self.invoke(30), {"type": 4, "timestamp": time.time() * 1000}]
        p = self.result()
        self.assertEqual(p["state"], "problem")
        self.assertIn("proto:Lend:0", self.al.active)

    def test_nested_calls_count_but_transfers_dont(self):
        self.txs = [self.invoke(0.1, dapp="3POtherXXXXXXXXXXXXXXXXXXXXXXXXXXXX")]   # called via an aggregator
        self.assertEqual(self.result()["checks"][0]["state"], "ok")
        self.txs = [{"type": 4, "timestamp": time.time() * 1000}, self.invoke(40)]  # only spam is recent
        self.assertEqual(self.result()["checks"][0]["state"], "problem")

    def test_flag_change_is_reported_and_shown(self):
        self.txs = [self.invoke(1)]
        self.assertEqual(self.result()["state"], "ok")             # key missing → default False
        self.flags = {"paused": True}
        p = self.result()
        self.assertEqual(p["state"], "restricted")
        self.flags = {"paused": False}
        self.result()
        titles = [e["title"] for e in self.db.events()]
        self.assertIn("Lend: paused changed", titles)
        self.assertIn("Lend: paused back to normal", titles)

    def test_failure_ratio_from_scanner_counts(self):
        self.txs = [self.invoke(1)]
        bucket = int(time.time() // 600)
        for kind, n in (("invoke", 10), ("invoke_failed", 8)):
            self.db.conn.execute("INSERT INTO activity VALUES (?,?,?,?)", (bucket, kind, self.ADDR, n))
        p = self.result()
        self.assertEqual(p["checks"][2]["state"], "problem")
        self.assertIn("8 of 10", p["checks"][2]["detail"])


class Misc(unittest.TestCase):
    def test_hourly_bars_and_uptime(self):
        db = tmp_db()
        now = time.time()
        for ts, v in ((now - 3.5 * 3600, 1), (now - 3.4 * 3600, 0), (now - 600, 1)):
            db.metric("ok:x", v, ts)
        bars = db.hourly("ok:x", 24)
        self.assertEqual(len(bars), 24)
        self.assertEqual(bars[-1], 1)          # last hour: up
        self.assertEqual(bars[-4], 0.5)        # 3–4 h ago: one up, one down
        self.assertIsNone(bars[0])             # no data
        self.assertAlmostEqual(db.uptime("ok:x", 86400), 66.67, places=1)
        self.assertIsNone(db.uptime("ok:none", 86400))

    def test_block_delay(self):
        self.assertEqual(parse_block_delay(None, 10), 6)
        self.assertEqual(parse_block_delay(5, 10), 5)
        self.assertEqual(parse_block_delay("6,2,100", 99), 6)
        self.assertEqual(parse_block_delay("6,2,100", 100), 2)


class KnownHost(unittest.TestCase):
    """Another site's page can point its own name at 127.0.0.1; only expected names may reach the dashboard."""

    def client(self, base, **dashboard):
        from types import SimpleNamespace
        from fastapi.testclient import TestClient
        from wavesmon.web import make_app
        return TestClient(make_app(SimpleNamespace(dashboard=dashboard), None), base_url=base)

    def test_hosts(self):
        for base, conf, code in (
                ("http://127.0.0.1:8080", {}, 200), ("http://localhost:8080", {}, 200),
                ("http://evil.example:8080", {}, 403),
                ("http://evil.example", {"host": "0.0.0.0"}, 403),
                ("http://monitor.example.com", {"allowed_hosts": ["Monitor.example.com"]}, 200)):
            self.assertEqual(self.client(base, **conf).get("/").status_code, code, (base, conf))

    def test_writes_refused_even_with_the_header(self):
        r = self.client("http://evil.example").post("/api/stop", headers={"X-Requested-With": "wavesmon"})
        self.assertEqual(r.status_code, 403)


if __name__ == "__main__":
    unittest.main()
