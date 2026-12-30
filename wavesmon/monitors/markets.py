"""Prices for the dashboard: WavesCap (Waves DEX prices, every minute), CoinGecko as fallback."""
from __future__ import annotations

import asyncio
import logging
import time

from ..alerts import esc

log = logging.getLogger("markets")


class MarketMonitor:
    def __init__(self, cfg, db, coingecko, wavescap=None, alerter=None):
        self.cfg, self.db, self.cg, self.wc = cfg, db, coingecko, wavescap
        self.alert = alerter
        self.m = cfg.raw.get("markets", {})
        m = cfg.raw.get("markets", {})
        self.poll = m.get("poll_seconds", 300)             # CoinGecko
        self.wc_poll = m.get("wavescap_poll_seconds", 60)
        self.coins: list[dict] = [dict(c) for c in m.get("coins", [])]
        self.wc_by_id: dict[str, dict] = {}
        self.wc_ts: float | None = None
        self.cg_prices: dict = {}

    async def run(self):
        last_cg = 0.0
        while True:
            if self.wc is not None:
                try:
                    await self.wavescap_update()
                except Exception as e:
                    log.warning("WavesCap update failed: %s", e)
            if time.time() - last_cg >= self.poll:
                last_cg = time.time()
                try:
                    await self.coingecko_update()
                except Exception:
                    log.exception("CoinGecko update failed")
            self.publish()
            await asyncio.sleep(self.wc_poll if self.wc is not None else self.poll)

    # ── sources ────────────────────────────────────────────
    async def wavescap_update(self):
        data = await self.wc.assets()
        self.wc_by_id = {a["id"]: a for a in data if a.get("id")}
        by_code = {}
        for a in data:  # first entry per shortcode wins (wrapped/LP tokens share prefixes, not codes)
            by_code.setdefault(str(a.get("shortcode", "")).upper(), a)
        for c in self.coins:
            if not c.get("asset_id") and c["symbol"].upper() in by_code:
                c["asset_id"] = by_code[c["symbol"].upper()]["id"]
        self.wc_ts = time.time()

    async def coingecko_update(self):
        await self.resolve()
        ids = [c["coingecko_id"] for c in self.coins if c.get("coingecko_id")]
        if ids:
            prices = await self.cg.get("/simple/price", params={
                "ids": ",".join(ids), "vs_currencies": "usd",
                "include_24hr_change": "true", "include_24hr_vol": "true"})
            if prices:
                self.cg_prices = prices

    async def resolve(self):
        """Fill in a missing CoinGecko id from the Waves asset id, or the other way round."""
        cached = self.db.get("cg_platform_map")
        if not cached or time.time() - cached.get("ts", 0) > 86400:
            try:
                lst = await self.cg.get("/coins/list", params={"include_platform": "true"})
                by_asset = {c["platforms"]["waves"]: c["id"] for c in lst
                            if (c.get("platforms") or {}).get("waves")}
                cached = {"ts": time.time(), "by_asset": by_asset,
                          "by_id": {v: k for k, v in by_asset.items()}}
                self.db.set("cg_platform_map", cached)
            except Exception as e:
                log.warning("CoinGecko coin list unavailable: %s", e)
                cached = cached or {"by_asset": {}, "by_id": {}}
        for c in self.coins:
            if not c.get("coingecko_id") and c.get("asset_id"):
                c["coingecko_id"] = cached["by_asset"].get(c["asset_id"])
            if not c.get("asset_id") and c.get("coingecko_id"):
                c["asset_id"] = cached["by_id"].get(c["coingecko_id"])

    # ── merge ──────────────────────────────────────────────
    def wc_entry(self, c: dict) -> dict | None:
        e = self.wc_by_id.get(c.get("asset_id") or "")
        if e is None and c["symbol"].upper() == "WAVES":
            e = next((a for a in self.wc_by_id.values() if a.get("shortcode") == "WAVES"), None)
        return e

    def publish(self):
        now = time.time()
        out = []
        for c in self.coins:
            row = {"symbol": c["symbol"], "asset_id": c.get("asset_id"), "coingecko_id": c.get("coingecko_id"),
                   "tile": c.get("tile", True), "usd": None, "change_24h": None, "volume_24h": None,
                   "source": None, "note": None}
            e = self.wc_entry(c)
            if e:
                d = e.get("data") or {}
                last, first = d.get("lastPrice_usd") or 0, d.get("firstPrice_usd") or 0
                if last:
                    row.update(usd=last, change_24h=(last / first - 1) * 100 if first else None,
                               volume_24h=e.get("24h_vol_usd"), source="WavesCap")
            if row["usd"] is None:
                p = self.cg_prices.get(c.get("coingecko_id") or "", {})
                if p.get("usd") is not None:
                    row.update(usd=p["usd"], change_24h=p.get("usd_24h_change"),
                               volume_24h=p.get("usd_24h_vol"), source="CoinGecko")
            if row["usd"] is None:
                row["note"] = "No price yet — not on WavesCap or CoinGecko (check asset_id / coingecko_id)"
            else:
                self.db.metric(f"price:{c['symbol']}", row["usd"], now)
            out.append(row)
        self.price_shocks(out)
        self.db.set("markets", {"coins": out, "ts": now, "wavescap_ts": self.wc_ts, "pegs": self.pegs()})
        self.share_prices(out)
        return out

    def price_shocks(self, rows: list[dict]) -> None:
        """A listed coin crashing (or shooting up) within minutes: often the first visible sign of an
        exploit, a pool being emptied or a price feed being tricked."""
        sh = self.m.get("shocks", {})
        if self.alert is None or not sh.get("enabled", True):
            return
        minutes, pct = sh.get("window_minutes", 30), sh.get("change_pct", 40)
        for r in rows:
            if not r["usd"] or (r["volume_24h"] or 0) < sh.get("min_volume_usd", 100):
                continue
            # only prices from the window itself: after a gap (monitor off) an old price proves nothing
            recent = [v for _, v in self.db.series(f"price:{r['symbol']}", time.time() - minutes * 60) if v]
            if not recent:
                continue
            down, up = (1 - r["usd"] / max(recent)) * 100, (r["usd"] / min(recent) - 1) * 100
            fell = down >= pct
            if fell or up >= pct:
                was = max(recent) if fell else min(recent)
                self.alert.emit(
                    "critical" if fell else "warning", "security",
                    f"{r['symbol']} price {'crashed' if fell else 'jumped'} {down if fell else up:.0f} % within {minutes} min",
                    f"${was:,.6g} → ${r['usd']:,.6g} ({esc(r['source'])}). Check whether a pool was attacked or "
                    "new tokens were minted.", key=f"shock:{r['symbol']}:{'down' if fell else 'up'}")

    @staticmethod
    def wc_price(e: dict):
        d = e.get("data") or {}
        last, first = d.get("lastPrice_usd") or 0, d.get("firstPrice_usd") or 0
        return (last or None), ((last / first - 1) * 100 if last and first else None), e.get("24h_vol_usd")

    def share_prices(self, rows: list[dict]):
        """USD price per Waves token id, for USD-based alert levels elsewhere. Only prices backed by
        some trading (or coins you listed) are shared: an untraded token's last price can be anything."""
        prices = {}
        for aid, e in self.wc_by_id.items():
            usd, _, vol = self.wc_price(e)
            if usd and (vol or 0) >= self.m.get("usd_price_min_volume", 1):
                prices[aid] = usd
        for r in rows:
            if r.get("asset_id") and r.get("usd"):
                prices[r["asset_id"]] = r["usd"]
        if prices:
            self.db.set("usd_prices", prices)

    def pegs(self) -> list[dict]:
        """Stablecoins on Waves: is each still worth about $1?"""
        pg = self.m.get("pegs", {})
        band = pg.get("band_pct", 3)
        out = []
        by_code = {str(e.get("shortcode", "")).upper(): e for e in self.wc_by_id.values()}
        for code in pg.get("codes", []):
            e = by_code.get(code.upper())
            if not e:
                continue
            usd, _, vol = self.wc_price(e)
            if not usd:
                continue
            dev = (usd - 1) * 100
            traded = (vol or 0) >= pg.get("min_volume_usd", 10)
            state = "no trading" if not traded else "on peg" if abs(dev) <= band else "off peg"
            out.append({"code": code, "name": e.get("name"), "asset_id": e.get("id"), "usd": usd, "dev_pct": dev,
                        "volume_24h": vol, "state": state})
            if self.alert is not None:
                self.alert.condition(f"peg:{code}", state == "off peg", pg.get("severity", "warning"), "defi",
                                     f"{code} off its $1 peg: ${usd:.4f} ({dev:+.1f}%)",
                                     f"{esc(e.get('name') or code)} trades at ${usd:.4f} on Waves DEXes "
                                     f"(${vol or 0:,.0f} traded in 24 h). Band: ±{band}%.",
                                     resolved_title=f"{code} back on its $1 peg")
        return out
