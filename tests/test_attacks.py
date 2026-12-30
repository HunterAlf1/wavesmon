"""Attack alerts: what must ring and what must not.  Run:  python -m unittest discover -s tests"""
import asyncio
import tempfile
import time
import unittest
from pathlib import Path

from tests.test_units import FakeCfg, tmp_db               # sets up the import path too
from wavesmon.alerts import Alerter
from wavesmon.assets import AssetCache
from wavesmon.monitors.attacks import MAX_TRIES, AttackMonitor, TxSummary
from wavesmon.monitors.markets import MarketMonitor
from wavesmon.monitors.protocols import ProtocolMonitor

TOK = "Token111111111111111111111111111111111111111"
USER, DAPP, POOL, POOL2 = "3PUser", "3PHelper", "3PPool", "3PPool2"
E8 = 10**8


def call(dapp, pay=(), out=(), inner=(), **changes):
    return {"dApp": dapp, "call": {"function": "f"}, "payment": [{"assetId": a, "amount": n} for a, n in pay],
            "stateChanges": {"transfers": [{"address": to, "asset": a, "amount": n} for to, a, n in out],
                             "invokes": list(inner), **changes}}


def tx(i, c, sender=USER):
    return {"id": f"tx{i}", "type": 16, "sender": sender, "applicationStatus": "succeeded", **c}


def round_trip(pool, waves, gain, times):
    inner = []
    for n in range(times):
        inner += [call(pool, [(None, waves)], [(DAPP, TOK, 5 * E8)]),
                  call(pool, [(TOK, 5 * E8)], [(DAPP, None, waves + (gain if n == times - 1 else 0))])]
    return call(DAPP, [(None, waves)], [(USER, None, waves + gain)], inner)


class FakeWaves:
    def __init__(self):
        self.txs, self.waves, self.fail = {}, {}, False

    async def tx_infos(self, ids):
        if self.fail:
            raise RuntimeError("busy")
        return [self.txs[i] for i in ids]

    async def waves_balance(self, a):
        return self.waves.get(a, 0)

    async def asset_balances(self, a):
        return []

    async def asset(self, a):
        return {"name": "TOK", "decimals": 8, "quantity": 1500 * E8}


class Case(unittest.TestCase):
    def setUp(self):
        self.db, self.node = tmp_db(), FakeWaves()
        cfg = FakeCfg()
        cfg.raw, cfg.watched_addresses, cfg.name_of = {}, {}, lambda a: a
        self.cfg = cfg
        self.db.set("usd_prices", {"WAVES": 1.0, TOK: 2.0})
        self.mon = AttackMonitor(cfg, self.db, Alerter(cfg, self.db), self.node, AssetCache(self.db, self.node))
        self.h = 0

    def block(self, *txs, ts=None):
        """Runs one block the way the scanner does: the block itself lacks the calls' results."""
        self.h += 1
        self.node.txs.update({t["id"]: t for t in txs})
        bare = [{k: v for k, v in t.items() if k != "stateChanges"} for t in txs]
        asyncio.run(self.mon.on_block(self.h, ts or time.time(), bare))

    def events(self, severity=None):
        return [e["title"] for e in self.db.events(severity=severity)]


class Swaps(Case):
    def test_ordinary_swap_and_arbitrage_stay_silent(self):
        self.node.waves.update({POOL: 10_000 * E8, POOL2: 10_000 * E8})
        self.block(tx(1, call(POOL, [(None, 100 * E8)], [(USER, TOK, 50 * E8)])),
                   # buy in one pool, sell in another, at a profit
                   tx(2, call(DAPP, [(None, 500 * E8)], [(USER, None, 900 * E8)], [
                       call(POOL, [(None, 500 * E8)], [(DAPP, TOK, 250 * E8)]),
                       call(POOL2, [(TOK, 250 * E8)], [(DAPP, None, 900 * E8)])])))
        self.assertEqual(self.events(), [])

    def test_one_round_trip_is_not_enough(self):
        self.block(tx(1, round_trip(POOL, E8, 0, 1)))
        self.assertEqual(self.events(), [])

    def test_test_run_warns_then_theft_is_critical(self):
        self.block(tx(1, round_trip(POOL, E8, 0, 2)))
        self.assertEqual(len(self.events("warning")), 1)
        self.block(tx(2, round_trip(POOL, 1000 * E8, 400 * E8, 6)))
        self.assertTrue(any("Pool attack in progress: ≈ $400" in t for t in self.events("critical")))

    def test_reaching_many_pools_is_reported_once(self):
        for i in range(5):
            self.block(tx(i, round_trip(f"3PPool{i}", 100 * E8, 100 * E8, 2)))
        self.assertEqual(sum("Same wallet" in t for t in self.events()), 1)

    def test_ethereum_format_calls_count(self):
        c = round_trip(POOL, E8, 0, 2)
        s = TxSummary({"id": "e", "type": 18, "sender": USER, "payload": {"type": "invocation", **c}})
        self.assertEqual(s.round_trips(), {POOL: 2})

    def test_quiet_for_two_hours_clears_it(self):
        now = time.time()
        self.block(tx(1, round_trip(POOL, 1000 * E8, 400 * E8, 2)), ts=now - 8000)
        self.assertTrue(self.mon.alert.active)
        self.block(ts=now)
        self.assertFalse(self.mon.alert.active)


class Drains(Case):
    def test_contract_emptied_in_steps(self):
        self.node.waves[POOL] = 900 * E8
        self.block(tx(1, call(POOL, [], [(USER, None, 250 * E8)])))          # 22 %
        self.assertEqual(self.events(), [])
        self.node.waves[POOL] = 500 * E8
        self.block(tx(2, call(POOL, [], [(USER, None, 400 * E8)])))          # 57 % together
        self.assertTrue(self.events("critical")[0].startswith("Contract lost 57 %"))

    def test_owner_key_sending_it_out(self):
        self.node.waves[POOL] = 1000 * E8
        self.block(tx(1, call(POOL, [(None, 10 * E8)], [])))
        self.node.waves[POOL] = 0
        self.block({"id": "t4", "type": 4, "sender": POOL, "recipient": USER, "assetId": None, "amount": 1000 * E8})
        self.assertTrue(any(t.startswith("Contract lost") for t in self.events()))

    def test_unpriced_and_small_losses_are_ignored(self):
        self.block(tx(1, call(POOL, [], [(USER, "Unpriced", 10**15), (USER, None, 50 * E8)])))
        self.assertEqual(self.events(), [])


class MintsAndWallets(Case):
    def test_inflated_supply(self):
        self.node.waves[POOL] = 10**12
        self.block(tx(1, call(POOL, [], [], reissues=[{"assetId": TOK, "quantity": 1000 * E8}])))   # 500 → 1,500
        self.assertTrue(any(t.startswith("TOK supply jumped 200 %") for t in self.events("critical")))

    def test_attackers_wallet_is_followed(self):
        self.block(tx(1, round_trip(POOL, 1000 * E8, 400 * E8, 2)))
        self.block({"id": "a", "type": 4, "sender": USER, "recipient": "3PX", "assetId": None, "amount": E8},
                   {"id": "b", "type": 4, "sender": USER, "recipient": "3PX", "assetId": None, "amount": 1400 * E8})
        self.assertEqual([t for t in self.events("warning")], ["Attacker's wallet is moving money: 1,400 WAVES"])


class NodeTrouble(Case):
    def test_block_is_kept_until_the_nodes_answer(self):
        self.node.fail = True
        self.block(tx(1, round_trip(POOL, 1000 * E8, 400 * E8, 2)))
        self.assertEqual(self.events(), [])
        self.node.fail = False
        self.block()
        self.assertTrue(self.events("critical"))

    def test_a_block_that_never_answers_doesnt_block_the_rest(self):
        self.node.fail = True
        for i in range(MAX_TRIES):
            self.block(tx(i, call(POOL)))
        self.assertTrue(any("wasn't checked for attacks" in t for t in self.events()))
        self.node.fail = False
        self.block(tx(99, round_trip(POOL, 1000 * E8, 400 * E8, 2)))
        self.assertTrue(self.events("critical"))


class SwitchesAndPrices(Case):
    def test_stop_switch_rings_both_ways(self):
        self.cfg.raw = {"protocols": []}
        val = [False]
        class W:
            async def data(self, a, keys=None): return [{"key": "s", "value": val[0]}]
        m = ProtocolMonitor(self.cfg, self.db, Alerter(self.cfg, self.db), W())
        c = {"address": "3PStop", "key": "s", "label": "All pools stopped", "ok": False, "alarm": True}
        for v in (False, True, False):
            val[0] = v
            asyncio.run(m.check_flag({"name": "Puzzle Swap"}, c, "k"))
        ev = [(e["severity"], e["category"], e["title"]) for e in self.db.events()]
        self.assertEqual(ev, [("warning", "security", "Puzzle Swap: All pools stopped back to normal"),
                              ("critical", "security", "Puzzle Swap: All pools stopped")])

    def shocks(self, before, now, vol=5000):
        m = MarketMonitor.__new__(MarketMonitor)
        m.m, m.db, m.alert = {}, self.db, Alerter(self.cfg, self.db)
        for ago, v in before:
            self.db.metric("price:X", v, time.time() - ago)
        self.db.metric("price:X", now)
        m.price_shocks([{"symbol": "X", "usd": now, "volume_24h": vol, "source": "WavesCap"}])
        return self.events()

    def test_crash_within_minutes(self):
        self.assertEqual(self.shocks([(600, 1.0)], 0.5), ["X price crashed 50 % within 30 min"])

    def test_slow_fall_old_price_and_untraded_coin_are_ignored(self):
        self.assertEqual(self.shocks([(7200, 1.0), (600, 0.55)], 0.5), [])
        self.assertEqual(self.shocks([(600, 1.0)], 0.4, vol=3), [])


if __name__ == "__main__":
    unittest.main()
