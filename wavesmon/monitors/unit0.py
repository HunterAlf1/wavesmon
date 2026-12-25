"""Unit Zero beyond block height: transactions, gas, bridge transfers, miners, UNIT0 supply on Waves."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter, deque

log = logging.getLogger("unit0")


def hx(v, default=0) -> int:
    try:
        return int(v, 16) if isinstance(v, str) else int(v)
    except (TypeError, ValueError):
        return default


class Unit0Monitor:
    def __init__(self, cfg, db, alerter, waves, rpc, assets):
        self.cfg, self.db, self.alert, self.waves, self.rpc, self.assets = cfg, db, alerter, waves, rpc, assets
        u = cfg.raw.get("unit0", {})
        self.u = u
        self.poll = u.get("poll_seconds", 30)
        self.asset = u.get("waves_asset_id", "GjwAHMjqWzYR4LgoNy91CxUKAGJN79h2hseZoae4nU8t")
        self.last = None
        self.full_run = 0
        self.recent: deque = deque(maxlen=2000)   # (ts, miner, txs, gas_pct, withdrawals)
        self.st = db.get("unit0_status", {}) or {}

    async def run(self):
        tick = 0
        while True:
            try:
                await self.blocks()
            except Exception as e:
                log.warning("Unit Zero activity check failed: %s", e)
            if tick % max(1, int(self.u.get("supply_every_s", 300) / self.poll)) == 0:
                try:
                    await self.supply()
                except Exception as e:
                    log.warning("UNIT0 supply check failed: %s", e)
            self.publish()
            tick += 1
            await asyncio.sleep(self.poll)

    async def blocks(self):
        latest = hx((await self.rpc.latest_block())["number"])
        start = latest - self.u.get("max_blocks_per_poll", 30) + 1
        if self.last is not None:
            start = max(start, self.last + 1)
        nums = list(range(start, latest + 1))
        for i in range(0, len(nums), 10):
            for b in await self.rpc.blocks(nums[i:i + 10]):
                self.record(b)
        self.last = latest

    def record(self, b: dict):
        ts = hx(b.get("timestamp"))
        txs = len(b.get("transactions") or [])
        limit, used = hx(b.get("gasLimit")), hx(b.get("gasUsed"))
        gas_pct = used / limit * 100 if limit else 0
        wd = len(b.get("withdrawals") or [])
        base = hx(b.get("baseFeePerGas")) / 1e9
        self.recent.append((ts, (b.get("miner") or "").lower(), txs, gas_pct, wd))
        self.db.metric("unit0_gas_pct", gas_pct, ts)
        self.db.metric("unit0_base_fee_gwei", base, ts)
        if wd:
            self.db.metric("unit0_bridge_in_count", wd, ts)
        # congestion: many full blocks in a row
        full = gas_pct >= self.u.get("full_block_pct", 90)
        self.full_run = self.full_run + 1 if full else 0
        self.alert.condition("unit0:full", self.full_run >= self.u.get("full_blocks_alert", 10), "warning", "unit0",
                             "Unit Zero blocks are full",
                             f"{self.full_run} blocks in a row used ≥ {self.u.get('full_block_pct', 90)}% of their gas limit. "
                             "Transactions will be slow and expensive.",
                             resolved_title="Unit Zero blocks no longer full")

    async def supply(self):
        d = await self.waves.asset(self.asset)
        if d:
            q = d["quantity"] / 10 ** d["decimals"]
            self.db.metric("unit0_waves_supply", q)
            prev = self.db.value_ago("unit0_waves_supply", 3600)
            lim = self.u.get("supply_change_alert", 1_000_000)
            if prev is not None and abs(q - prev) >= lim:
                way = "moved from Unit Zero to Waves" if q > prev else "moved from Waves to Unit Zero"
                self.alert.emit("warning", "bridge", f"UNIT0 on Waves {q - prev:+,.0f} in 1 h",
                                f"The UNIT0 token on Waves is minted/burned by the bridge, so about "
                                f"{abs(q - prev):,.0f} UNIT0 {way}. Supply on Waves is now {q:,.0f}.",
                                key="unit0:supply")

    def publish(self):
        now = time.time()
        hour = [r for r in self.recent if r[0] >= now - 3600]
        miners = Counter(r[1] for r in hour)
        def total(metric, sec=86400):
            row = self.db.conn.execute("SELECT COALESCE(SUM(value),0) FROM metrics WHERE name=? AND ts>=?",
                                       (metric, now - sec)).fetchone()
            return row[0]
        flows = {}
        for r in self.db.conn.execute("SELECT DISTINCT name FROM metrics WHERE name LIKE 'bridge\\_%:%' ESCAPE '\\' AND ts>=?",
                                      (now - 86400,)):
            direction, token = r[0].split(":", 1)
            flows.setdefault(token, {})[direction.replace("bridge_", "")] = total(r[0])
        self.st = {
            "blocks_1h": len(hour), "txs_1h": sum(r[2] for r in hour),
            "txs_per_block": (sum(r[2] for r in hour) / len(hour)) if hour else None,
            "gas_pct": (sum(r[3] for r in hour) / len(hour)) if hour else None,
            "base_fee_gwei": self.db.latest("unit0_base_fee_gwei"),
            "bridge_in_1h": sum(r[4] for r in hour),
            "miners_1h": len(miners), "top_miner_share": (miners.most_common(1)[0][1] / len(hour) * 100) if hour else None,
            "waves_supply": self.db.latest("unit0_waves_supply"),
            "waves_supply_24h": (lambda a, b: a - b if a is not None and b is not None else None)(
                self.db.latest("unit0_waves_supply"), self.db.value_ago("unit0_waves_supply", 86400)),
            "flows_24h": flows, "to_usd_24h": total("bridge_to_usd"), "from_usd_24h": total("bridge_from_usd"),
            "checked": now}
        self.db.set("unit0_status", self.st)
