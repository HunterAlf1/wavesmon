"""Deposit / withdrawal status of Waves-ecosystem coins on centralized exchanges (public APIs only)."""
from __future__ import annotations

import asyncio
import logging
import os
import time

import httpx

log = logging.getLogger("exchanges")

# exchange -> (CoinGecko market identifier, display name, public base URL)
EXCHANGES = {
    "gate": ("gate", "Gate", "https://api.gateio.ws"),
    "kucoin": ("kucoin", "KuCoin", "https://api.kucoin.com"),
    "htx": ("huobi", "HTX", "https://api.huobi.pro"),
    "bithumb": ("bithumb", "Bithumb", "https://api.bithumb.com"),
    "upbit": ("upbit", "Upbit", "https://api.upbit.com"),
}


class ExchangeMonitor:
    def __init__(self, cfg, db, alerter):
        self.cfg, self.db, self.alert = cfg, db, alerter
        e = cfg.raw.get("exchanges", {})
        self.e = e
        self.poll = e.get("poll_seconds", 600)
        self.symbols = e.get("symbols", ["WAVES"])
        self.enabled = [x for x in e.get("enabled", list(EXCHANGES)) if x in EXCHANGES]
        mock = os.environ.get("EXCHANGES_API")   # tests: one fake server for all exchanges
        self.base = {k: (f"{mock}/{k}" if mock else v[2]) for k, v in EXCHANGES.items()}
        self.http = httpx.AsyncClient(timeout=20, headers={"User-Agent": "wavesmon/1.0"})

    async def run(self):
        while True:
            try:
                await self.cycle()
            except Exception:
                log.exception("exchange cycle failed")
            await asyncio.sleep(self.poll)

    async def get(self, ex: str, path: str, params=None):
        r = await self.http.get(self.base[ex] + path, params=params)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    # Each returns {"listed", "deposit", "withdraw", "warning"} (True = open / flagged), or None if unknown.
    async def gate(self, sym):
        d = await self.get("gate", f"/api/v4/spot/currencies/{sym}")
        if not d:
            return {"listed": False}
        return {"listed": not d.get("delisted") and not d.get("trade_disabled"),
                "deposit": not d.get("deposit_disabled"), "withdraw": not (d.get("withdraw_disabled") or d.get("withdraw_delayed"))}

    async def kucoin(self, sym):
        d = ((await self.get("kucoin", f"/api/v3/currencies/{sym}")) or {}).get("data")
        if not d:
            return {"listed": False}
        chains = d.get("chains") or []
        return {"listed": True, "deposit": any(c.get("isDepositEnabled") for c in chains),
                "withdraw": any(c.get("isWithdrawEnabled") for c in chains)}

    async def htx(self, sym):
        d = ((await self.get("htx", "/v2/reference/currencies", {"currency": sym.lower()})) or {}).get("data") or []
        if not d:
            return {"listed": False}
        chains = d[0].get("chains") or []
        return {"listed": d[0].get("instStatus", "normal") == "normal",
                "deposit": any(c.get("depositStatus") == "allowed" for c in chains),
                "withdraw": any(c.get("withdrawStatus") == "allowed" for c in chains)}

    async def bithumb(self, sym):
        d = await self.get("bithumb", f"/public/assetsstatus/{sym}") or {}
        if d.get("status") != "0000":
            return {"listed": False}
        x = d.get("data") or {}
        return {"listed": True, "deposit": x.get("deposit_status") == 1, "withdraw": x.get("withdrawal_status") == 1}

    async def upbit_all(self):
        """Upbit publishes trading warnings for every market in one call (no deposit status without a key)."""
        d = await self.get("upbit", "/v1/market/all", {"isDetails": "true"})
        out = {}
        for m in d if isinstance(d, list) else []:
            base = str(m.get("market", "")).split("-")[-1]
            if base in self.symbols:
                ev = m.get("market_event") or {}
                warn = bool(ev.get("warning")) or m.get("market_warning") == "CAUTION"
                out.setdefault(base, {"listed": True, "warning": False})
                out[base]["warning"] |= warn
        return out

    async def cycle(self):
        st = self.db.get("exchange_status", {}) or {}
        # forget coins no longer monitored (e.g. UNIT0, which hardly any exchange lists)
        st = {ex: {s: r for s, r in v.items() if s in self.symbols} for ex, v in st.items()}
        for ex in self.enabled:
            name = EXCHANGES[ex][1]
            try:
                if ex == "upbit":
                    res = await self.upbit_all()
                    res = {s: res.get(s, {"listed": False}) for s in self.symbols}
                else:
                    res = {}
                    for s in self.symbols:
                        res[s] = await getattr(self, ex)(s)
                        await asyncio.sleep(0.5)
            except Exception as e:
                log.info("%s status unavailable: %s", name, e)
                continue
            for s, r in res.items():
                r["checked"] = time.time()
                st.setdefault(ex, {})[s] = r
                if not r.get("listed"):
                    continue
                for what in ("deposit", "withdraw"):
                    if what in r:
                        self.alert.condition(
                            f"ex:{ex}:{s}:{what}", r[what] is False, "warning", "exchanges",
                            f"{name}: {s} {'deposits' if what == 'deposit' else 'withdrawals'} closed",
                            f"{name} has suspended {s} {'deposits' if what == 'deposit' else 'withdrawals'}. "
                            f"Moving {s} {'to' if what == 'deposit' else 'out of'} {name} isn't possible until it reopens.",
                            resolved_title=f"{name}: {s} {'deposits' if what == 'deposit' else 'withdrawals'} open again")
                if "warning" in r:
                    self.alert.condition(f"ex:{ex}:{s}:warning", bool(r["warning"]), "warning", "exchanges",
                                         f"{name}: {s} flagged with a trading warning",
                                         f"{name} marks {s} with an investment warning, which can lead to delisting.",
                                         resolved_title=f"{name}: {s} warning lifted")
        self.db.set("exchange_status", st)


def venue_status(db) -> dict:
    """CoinGecko market identifier -> {symbol: status} for the arbitrage panel."""
    st = db.get("exchange_status", {}) or {}
    return {EXCHANGES[k][0]: v for k, v in st.items() if k in EXCHANGES}
