"""DeFi on Waves and Unit Zero: TVL per protocol and per chain, from DefiLlama's free API."""
from __future__ import annotations

import asyncio
import logging
import time

from ..alerts import esc, link

log = logging.getLogger("defi")
CHAINS = ("Waves", "UNIT0", "Unit Zero")


def chain_tvl(p: dict) -> float:
    """TVL of a protocol on Waves + Unit Zero only (no borrowed/staking/pool2 extras)."""
    return sum(v for k, v in (p.get("chainTvls") or {}).items()
               if k in CHAINS and isinstance(v, (int, float)))


class DefiMonitor:
    def __init__(self, cfg, db, alerter, llama):
        self.cfg, self.db, self.alert, self.api = cfg, db, alerter, llama
        d = cfg.raw.get("defi", {})
        self.d = d
        self.poll = d.get("poll_seconds", 900)
        self.discover_every = d.get("discover_seconds", 86400)
        self.st = db.get("defi_status", {}) or {}

    async def run(self):
        while True:
            try:
                await self.cycle()
            except Exception:
                log.exception("defi cycle failed")
            await asyncio.sleep(self.poll)

    async def cycle(self):
        now = time.time()
        protos = self.st.get("protocols") or []
        if not protos or now - (self.st.get("discovered") or 0) >= self.discover_every:
            allp = await self.api.get("/protocols") or []
            protos = []
            for p in allp:
                chains = [c for c in (p.get("chains") or []) if c in CHAINS]
                if not chains:
                    continue
                protos.append({"slug": p.get("slug"), "name": p.get("name"), "category": p.get("category"),
                               "chains": p.get("chains"), "only_ours": len(chains) == len(p.get("chains") or []),
                               "tvl": chain_tvl(p), "url": p.get("url")})
            protos.sort(key=lambda x: -x["tvl"])
            self.st["discovered"] = now
        min_tvl = self.d.get("min_tvl_usd", 10000)
        # Protocols only on Waves / Unit Zero: refresh their TVL every cycle (one small request each)
        for p in protos:
            if p["only_ours"] and p["tvl"] >= min_tvl * 0.5:
                try:
                    v = await self.api.get(f"/tvl/{p['slug']}")
                    if isinstance(v, (int, float)):
                        p["tvl"] = float(v)
                except Exception as e:
                    log.info("TVL for %s unavailable: %s", p["slug"], e)
                await asyncio.sleep(self.d.get("pause_seconds", 1))
            self.db.metric(f"tvl:{p['slug']}", p["tvl"], now)
        chains = {}
        try:
            for c in await self.api.get("/v2/chains") or []:
                if c.get("name") in CHAINS:
                    chains[c["name"]] = c.get("tvl") or 0
                    self.db.metric(f"tvl_chain:{c['name']}", chains[c["name"]], now)
        except Exception as e:
            log.info("chain TVL unavailable: %s", e)
        waves_move = {w: self.price_change("WAVES", sec) for w, sec in (("1h", 3600), ("24h", 86400))}
        for p in protos:
            p["chg_1h"] = self.pct_change(f"tvl:{p['slug']}", 3600)
            p["chg_24h"] = self.pct_change(f"tvl:{p['slug']}", 86400)
            if p["tvl"] < self.d.get("alert_min_tvl_usd", 50000) and \
                    (self.db.value_ago(f"tvl:{p['slug']}", 86400) or 0) < self.d.get("alert_min_tvl_usd", 50000):
                continue
            for win, sec, lim in (("1h", self.d.get("drop_window_short_s", 3600), self.d.get("drop_pct_1h", 20)),
                                  ("24h", 86400, self.d.get("drop_pct_24h", 35))):
                chg = self.pct_change(f"tvl:{p['slug']}", sec)
                if chg is None:
                    continue
                market = min(0.0, waves_move.get(win) or 0.0)   # part of the drop explained by WAVES' price
                if -chg - (-market) >= lim:
                    self.alert.emit("critical" if -chg >= 2 * lim else "warning", "defi",
                                    f"{p['name']} TVL down {-chg:.0f}% in {win}",
                                    f"Now ${p['tvl']:,.0f} on {esc(', '.join(c for c in p['chains'] if c in CHAINS))}"
                                    + (f" (WAVES price {waves_move[win]:+.0f}% in the same time)" if waves_move.get(win) else "")
                                    + ". A sudden drop can mean an exploit, a rug or a big withdrawal. "
                                    + link(f"https://defillama.com/protocol/{p['slug']}", "DefiLlama"),
                                    key=f"tvl:{p['slug']}:{win}")
                    break
        self.st.update(protocols=protos, chains={k: {"tvl": v, "chg_24h": self.pct_change(f"tvl_chain:{k}", 86400)}
                                                 for k, v in chains.items()}, checked=now)
        self.db.set("defi_status", self.st)

    def pct_change(self, metric: str, seconds: float):
        then, now_v = self.db.value_ago(metric, seconds), self.db.latest(metric)
        return (now_v / then - 1) * 100 if then and now_v is not None else None

    def price_change(self, symbol: str, seconds: float):
        return self.pct_change(f"price:{symbol}", seconds)
