"""Looks inside every contract call for signs of an exploit, whichever project it hits.

What it looks for (settings: [attacks] in config.toml):
  swaps:  one transaction swapping back and forth through the same pool. Ordinary users and
          arbitrage bots go through a pool once, in one direction; doing it over and over is how a
          pool's pricing gets tricked (Puzzle Swap, 30 Dec 2026). Test runs with tiny amounts count too.
  drain:  a contract losing a large part of its funds within minutes, however it was done.
  mint:   a priced token's supply suddenly inflated.
  wallet: a wallet that attacked (or one listed in `follow_wallets`) moving money.

The scanner hands over each finished block. Blocks don't say what a contract call did, so the
calls' results are fetched separately (one request per 100 calls).
"""
from __future__ import annotations

import logging
import time
from collections import Counter, defaultdict, deque

from ..alerts import link
from ..explorer import address_url, tx_url

log = logging.getLogger("attacks")
WAVES = "WAVES"
MAX_RETRY_BLOCKS = 200
MAX_TRIES = 10              # a block whose results can't be fetched this often is skipped


def call_of(tx: dict) -> dict:
    """The contract call inside a transaction (plain or Ethereum-format), or {}."""
    if tx.get("type") == 16:
        return tx
    pl = tx.get("payload") or {}
    if tx.get("type") == 18 and pl.get("type") == "invocation":
        return {**pl, "stateChanges": pl.get("stateChanges") or tx.get("stateChanges")}
    return {}


class TxSummary:
    """Who gained and lost what in one transaction, and which pools were swapped both ways."""

    def __init__(self, tx: dict):
        self.id, self.sender = tx.get("id"), tx.get("sender")
        self.flows: dict[str, Counter] = defaultdict(Counter)   # address -> {asset: net raw amount}
        self.contracts: set[str] = set()
        self.minted: Counter = Counter()                        # asset -> raw amount (burns subtracted)
        self.legs: Counter = Counter()                          # (caller, pool, asset in, asset out) -> times
        call = call_of(tx)
        if call.get("dApp"):
            self._walk(self.sender, call)
        elif tx.get("type") == 4:
            self._move(self.sender, tx.get("recipient"), tx.get("assetId"), tx.get("amount"))
        elif tx.get("type") == 11:
            for t in tx.get("transfers") or []:
                self._move(self.sender, t.get("recipient"), tx.get("assetId"), t.get("amount"))

    def _move(self, src, dst, asset, amount):
        asset, amount = asset or WAVES, amount or 0
        if src != dst:
            self.flows[src][asset] -= amount
            self.flows[dst][asset] += amount

    def _walk(self, caller: str, call: dict):
        dapp, ch = call["dApp"], call.get("stateChanges") or {}
        self.contracts.add(dapp)
        paid, got = [], []
        for p in call.get("payment") or []:
            self._move(caller, dapp, p.get("assetId"), p.get("amount"))
            paid.append(p.get("assetId") or WAVES)
        for inner in ch.get("invokes") or []:
            if inner.get("dApp"):
                self._walk(dapp, inner)
        for t in ch.get("transfers") or []:
            self._move(dapp, t.get("address"), t.get("asset"), t.get("amount"))
            if t.get("address") == caller:
                got.append(t.get("asset") or WAVES)
        for r in ch.get("reissues") or []:
            self.minted[r.get("assetId")] += r.get("quantity") or 0
            self.flows[dapp][r.get("assetId")] += r.get("quantity") or 0
        for b in ch.get("burns") or []:
            self.minted[b.get("assetId")] -= b.get("quantity") or b.get("amount") or 0
            self.flows[dapp][b.get("assetId")] -= b.get("quantity") or b.get("amount") or 0
        if len(paid) == 1 and len(set(got)) == 1 and got[0] != paid[0]:
            self.legs[(caller, dapp, paid[0], got[0])] += 1

    def round_trips(self) -> dict[str, int]:
        """pool -> how many times it was swapped there and back by the same caller"""
        out: Counter = Counter()
        for (caller, pool, a, b), n in self.legs.items():
            if a < b:
                out[pool] += min(n, self.legs.get((caller, pool, b, a), 0))
        return {p: n for p, n in out.items() if n}


class AttackMonitor:
    def __init__(self, cfg, db, alerter, waves, assets):
        self.cfg, self.db, self.alert, self.waves, self.assets = cfg, db, alerter, waves, assets
        a = cfg.raw.get("attacks", {})
        self.enabled = a.get("enabled", True)
        self.min_trips = a.get("min_round_trips", 2)
        self.min_loss = a.get("min_loss_usd", 200)
        self.many_pools = a.get("many_pools", 3)
        self.drain_pct = a.get("drain_pct", 30)
        self.window = a.get("window_minutes", 30) * 60
        self.mint_pct = a.get("mint_pct", 25)
        self.mint_usd = a.get("mint_usd", 1000)
        self.quiet = a.get("quiet_minutes", 120) * 60
        self.follow_usd = a.get("follow_min_usd", 50)
        self.follow_seconds = a.get("follow_days", 30) * 86400
        self.follow_wallets = {w["address"]: w.get("name") or "Listed wallet" for w in a.get("follow_wallets", [])}
        self.ignore = set(a.get("ignore_addresses", []))
        self.wx = cfg.endpoints["waves_explorer"]
        self.losses: deque = deque()     # (ts, contract, net USD, tx id)
        self.mints: deque = deque()      # (ts, asset, raw amount, tx id)
        self.retry: deque = deque(maxlen=MAX_RETRY_BLOCKS)
        self.tries = 0
        self.prices: dict = {}

    # ── helpers ────────────────────────────────────────────
    def who(self, addr: str) -> str:
        name = self.cfg.name_of(addr)
        return link(address_url(self.wx, addr), name if name != addr else f"{addr[:8]}…{addr[-4:]}")

    def tx(self, txid: str) -> str:
        return link(tx_url(self.wx, txid), "View transaction")

    async def usd(self, flow: dict) -> float:
        """USD value of net amounts; tokens without a trusted price count as 0."""
        total = 0.0
        for asset, raw in flow.items():
            price = self.prices.get(asset)
            if price and raw:
                total += await self.assets.units(asset, raw) * price
        return total

    # ── called by the scanner for every finished block ─────
    async def on_block(self, height: int, ts: float, txs: list[dict]) -> None:
        if not self.enabled:
            return
        self.retry.append((height, ts, txs))
        while self.retry:
            h, t, block_txs = self.retry[0]
            try:
                full = await self.with_results(block_txs)
            except Exception as e:      # nodes busy: this block is looked at together with the next one
                self.tries += 1
                log.warning("couldn't fetch the call results of block %s (try %s): %s", h, self.tries, e)
                if self.tries < MAX_TRIES:
                    break
                self.retry.popleft()    # e.g. rolled back: its transactions no longer exist
                self.tries = 0
                self.db.add_event("warning", "system", f"Block {h} wasn't checked for attacks",
                                  "The nodes didn't return what its contract calls did.")
                continue
            self.tries = 0
            self.retry.popleft()
            await self.check_block(h, t, full)
        self.db.set("attacks_status", {"height": height, "waiting": len(self.retry), "ts": time.time()})

    async def with_results(self, txs: list[dict]) -> list[dict]:
        ids = [t["id"] for t in txs if t.get("type") in (16, 18)
               and t.get("applicationStatus", "succeeded") == "succeeded"]
        info = {t["id"]: t for t in await self.waves.tx_infos(ids)} if ids else {}
        return [info[t["id"]] if t.get("id") in info else t for t in txs
                if t.get("applicationStatus", "succeeded") == "succeeded"
                and (t.get("id") in info or t.get("type") in (4, 5, 11))]

    async def check_block(self, h: int, ts: float, txs: list[dict]) -> None:
        self.prices = self.db.get("usd_prices", {}) or {}
        late = ""
        if time.time() - ts > 1800:
            late = f"\n(Happened {time.strftime('%b %d %H:%M', time.localtime(ts))}, block {h}; found later.)"
        losers: set[str] = set()
        for tx in txs:
            if tx.get("sender") in self.ignore:
                continue
            s = TxSummary(tx)
            await self.check_swaps(s, ts, late)
            await self.check_wallet(s, tx, ts, late)
            if tx.get("type") == 5:
                s.minted[tx.get("assetId")] += tx.get("quantity") or 0
            for asset, raw in s.minted.items():
                if raw and asset in self.prices:
                    self.mints.append((ts, asset, raw, s.id))
            for addr in s.contracts if s.contracts else ({s.sender} & self.known_contracts()):
                usd = await self.usd(s.flows.get(addr, {}))
                if usd:
                    self.losses.append((ts, addr, usd, s.id))
                if usd < 0:
                    losers.add(addr)
        for q in (self.losses, self.mints):
            while q and q[0][0] < ts - self.window:
                q.popleft()
        await self.check_drains(losers - self.ignore, late)
        await self.check_mints(ts, late)
        self.clear_quiet(ts)

    def known_contracts(self) -> set[str]:
        """Contracts seen lately, so a contract's own key simply sending the money out counts too."""
        return {x[1] for x in self.losses} | set(self.cfg.watched_addresses)

    # ── back-and-forth swaps ───────────────────────────────
    async def check_swaps(self, s: TxSummary, ts: float, late: str) -> None:
        trips = {p: n for p, n in s.round_trips().items() if n >= self.min_trips and p not in self.ignore}
        if not trips:
            return
        loss = max(0.0, -sum([await self.usd(s.flows[p]) for p in trips]))
        all_ = self.db.get("attackers", {}) or {}
        a = all_.setdefault(s.sender, {"first": ts, "pools": [], "loss_usd": 0.0, "txs": 0, "spread": False})
        a["pools"] = sorted(set(a["pools"]) | set(trips))
        a["loss_usd"] += loss
        a["txs"] += 1
        a["last"], a["tx"] = ts, s.id
        real = a["loss_usd"] >= self.min_loss
        spread = len(a["pools"]) >= self.many_pools and not a["spread"]
        a["spread"] = a["spread"] or spread
        self.db.set("attackers", all_)
        pools = ", ".join(self.who(p) for p in a["pools"][:5]) + \
            (f" and {len(a['pools']) - 5} more" if len(a["pools"]) > 5 else "")
        body = (f"{self.who(s.sender)} swapped back and forth {max(trips.values())} times in one transaction "
                f"through {pools}. Lost by the pools so far: ≈ ${a['loss_usd']:,.0f} in {a['txs']} "
                f"transactions.\n{self.tx(s.id)}{late}")
        self.alert.condition(
            f"attack:{s.sender}", True, "critical" if real else "warning", "security",
            f"Pool attack in progress: ≈ ${a['loss_usd']:,.0f} taken" if real else
            "Possible pool attack: someone is testing back-and-forth swaps",
            body if real else body + "\nTests like this came minutes before the Puzzle Swap attack.")
        if spread:
            self.alert.emit("critical", "security", f"Same wallet is now hitting {len(a['pools'])} pools", body,
                            key=f"attackspread:{s.sender}", ref=s.id)

    # ── money leaving a contract ───────────────────────────
    async def value_of(self, addr: str) -> float:
        held = Counter({WAVES: await self.waves.waves_balance(addr)})
        for b in await self.waves.asset_balances(addr):
            held[b["assetId"]] += b.get("balance", 0)
        return await self.usd(held)

    async def check_drains(self, addrs: set[str], late: str) -> None:
        for addr in addrs:
            net = -sum(x[2] for x in self.losses if x[1] == addr)
            if net < self.min_loss:
                continue
            try:
                left = max(0.0, await self.value_of(addr))
            except Exception as e:
                log.warning("couldn't read the balances of %s: %s", addr, e)
                continue
            pct = net / (net + left) * 100
            if pct < self.drain_pct:
                continue
            last = [x for x in self.losses if x[1] == addr and x[2] < 0][-1]
            state = self.db.get("drains", {}) or {}
            state[addr] = last[0]
            self.db.set("drains", state)
            self.alert.condition(
                f"drain:{addr}", True, "critical", "security",
                f"Contract lost {pct:.0f} % of its funds (≈ ${net:,.0f}) in {self.window // 60} min",
                f"{self.who(addr)} now holds ≈ ${left:,.0f}. It can be an exploit, a big withdrawal or the "
                f"owner moving funds: check the transaction.\n{self.tx(last[3])}{late}")

    # ── supply suddenly inflated ───────────────────────────
    async def check_mints(self, ts: float, late: str) -> None:
        total: Counter = Counter()
        for x in self.mints:
            total[x[1]] += x[2]
        for asset in {x[1] for x in self.mints if x[0] == ts}:
            raw = total[asset]
            usd = await self.usd({asset: raw})
            if usd < self.mint_usd:
                continue
            supply = (await self.waves.asset(asset) or {}).get("quantity") or 0
            pct = raw / max(supply - raw, 1) * 100
            if pct < self.mint_pct:
                continue
            last = [x for x in self.mints if x[1] == asset and x[2] > 0][-1]
            info = await self.assets.get(asset)
            self.alert.emit(
                "critical", "security", f"{info['name']} supply jumped {min(pct, 9999):,.0f} % (≈ ${usd:,.0f} minted)",
                f"{await self.assets.fmt(asset, raw)} created within {self.window // 60} min.\n{self.tx(last[3])}{late}",
                key=f"mint:{asset}", ref=last[3])

    # ── wallets worth following ────────────────────────────
    async def check_wallet(self, s: TxSummary, tx: dict, ts: float, late: str) -> None:
        name = self.follow_wallets.get(s.sender)
        a = (self.db.get("attackers", {}) or {}).get(s.sender)
        if not name and a and a["loss_usd"] >= self.min_loss and ts - a["last"] < self.follow_seconds:
            name = "Attacker's wallet"
        if not name or (a and a.get("tx") == s.id):      # the attack itself has its own alert
            return
        sent = {k: -v for k, v in s.flows.get(s.sender, {}).items() if v < 0}
        if await self.usd(sent) < self.follow_usd:
            return
        to = [r for r in ([tx.get("recipient")] if tx.get("type") == 4 else
                          [t.get("recipient") for t in tx.get("transfers") or []] if tx.get("type") == 11 else
                          [call_of(tx).get("dApp")]) if r]
        amounts = ", ".join([await self.assets.fmt(asset, raw) for asset, raw in sent.items()][:3])
        self.alert.emit("warning", "security", f"{name} is moving money: {amounts}",
                        f"{self.who(s.sender)} → {', '.join(self.who(r) for r in to[:5])}\n{self.tx(s.id)}{late}",
                        key=f"follow:{s.sender}:{s.id}", ref=s.id)

    # ── end of an incident ─────────────────────────────────
    def clear_quiet(self, ts: float) -> None:
        """Nothing new for a while: take it off 'Needs attention' (the events stay in the feed)."""
        for key in [k for k in self.alert.active if k.startswith(("attack:", "drain:"))]:
            kind, addr = key.split(":", 1)
            last = ((self.db.get("attackers", {}) or {}).get(addr) or {}).get("last", 0) if kind == "attack" \
                else (self.db.get("drains", {}) or {}).get(addr, 0)
            if ts - last > self.quiet:
                self.alert.condition(key, False, "critical", "security", "",
                                     resolved_title=f"No new suspicious transactions for {self.quiet // 60} min: "
                                                    f"{self.cfg.name_of(addr)}")
