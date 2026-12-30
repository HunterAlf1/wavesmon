"""Scans every Waves block for things that affect whether the ecosystem works:
forks, failed-transaction spikes, script changes, and activity on watched contracts."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter

from ..alerts import esc, link
from ..explorer import address_url, block_url, tx_url
from ..forks import ForkInspector
from .xtn import record_xtn_contract

log = logging.getLogger("scanner")

BUCKET = 600          # activity buckets: 10 minutes
DAY_BUCKETS = 144
WAVES = "WAVES"
MAX_EVENTS_PER_BLOCK = 5


def percentile(sorted_vals: list, q: float):
    if not sorted_vals:
        return None
    return sorted_vals[min(len(sorted_vals) - 1, int(q * len(sorted_vals)))]


def succeeded(tx: dict) -> bool:
    return tx.get("applicationStatus", "succeeded") == "succeeded"


def invoke_payments(tx: dict):
    """Yield (asset, raw_amount, dApp) for payments attached to a dApp call (plain or Ethereum-format)."""
    if tx.get("type") == 16:
        for p in tx.get("payment", []) or []:
            yield p.get("assetId") or WAVES, p.get("amount", 0), tx.get("dApp")
    elif tx.get("type") == 18:
        pl = tx.get("payload") or {}
        if pl.get("type") == "invocation":
            for p in pl.get("payment", []) or []:
                yield p.get("assetId") or WAVES, p.get("amount", 0), pl.get("dApp")


class ChainScanner:
    def __init__(self, cfg, db, alerter, waves, assets, on_watched_change=None, forks=None,
                 attacks=None):
        self.cfg, self.db, self.alert, self.waves, self.assets = cfg, db, alerter, waves, assets
        self.forks = forks or ForkInspector(cfg, db, waves)
        self.attacks = attacks
        s = cfg.scanner
        self.s = s
        self.poll = s.get("poll_seconds", 10)
        self.ignore = set(s.get("ignore_addresses", []))
        self.on_watched_change = on_watched_change
        self.tracked = set(cfg.tracked_assets)
        self.xtn = cfg.raw.get("xtn", {}).get("asset_id", "DG2xFkPdDwKUoBkzGAhQtLpSGzfXLiCYPEzeKH2Ad24p")
        self.wx = cfg.endpoints["waves_explorer"]
        self.catchup_blocks = s.get("catchup_blocks", 30)   # further behind than this → catching up
        self.behind = 0
        self.chain_contract = cfg.health.get("chain_contract")
        self.unit0_asset = cfg.raw.get("unit0", {}).get("waves_asset_id", "GjwAHMjqWzYR4LgoNy91CxUKAGJN79h2hseZoae4nU8t")
        self.sponsor_fee: dict[str, int | None] = {}   # asset -> minSponsoredAssetFee
        self.fee_hist: list[int] = []                  # recent block fees, for the "abnormal" rule
        if db.get("first_scan_ts") is None:
            db.set("first_scan_ts", time.time())

    # ── helpers ────────────────────────────────────────────
    @property
    def warmed(self) -> bool:
        return time.time() - self.db.get("first_scan_ts", time.time()) >= \
            self.s.get("warmup_hours", 6) * 3600

    def tx_link(self, txid, label=None):
        return link(tx_url(self.wx, txid), label or (txid[:10] + "…"))

    def addr_link(self, addr):
        return link(address_url(self.wx, addr), self.cfg.name_of(addr) if addr in
                    self.cfg.watched_addresses else (addr[:8] + "…" + addr[-4:]))

    def dapp_invokes_24h(self, addr: str) -> int:
        cur = int(time.time() // BUCKET)
        row = self.db.conn.execute(
            "SELECT COALESCE(SUM(n),0) FROM activity WHERE kind='invoke' AND addr=? AND bucket>=?",
            (addr, cur - DAY_BUCKETS)).fetchone()
        return row[0]

    def usd(self, asset: str) -> float | None:
        """Trusted USD price of a Waves token (WavesCap, refreshed by the markets monitor)."""
        p = self._prices
        if p is None or time.time() - self._prices_ts > 60:
            p = self._prices = self.db.get("usd_prices", {}) or {}
            self._prices_ts = time.time()
        return p.get(asset)

    _prices: dict | None = None
    _prices_ts = 0.0

    # ── main loop ──────────────────────────────────────────
    @property
    def catching_up(self) -> bool:
        return self.behind > self.catchup_blocks

    async def run(self):
        while True:
            try:
                await self.scan_once()
            except Exception:
                log.exception("scan failed")
            # far behind (e.g. after the monitor was off): keep going instead of waiting
            await asyncio.sleep(0.5 if self.catching_up else self.poll)

    async def scan_once(self, max_blocks: int = 50):
        height = await self.waves.height()
        # The top block is still growing (microblocks), and when one node is rate-limited the other
        # may be a block behind, so stay two blocks back: those are finished.
        target = height - 2
        last = self.db.get("scan_height")
        if last is None:
            last = target - self.s.get("backfill_blocks", 60)
        processed = 0
        self.behind = target - last
        for h in range(last + 1, target + 1):
            block = await self.waves.block_at(h)
            if not block:
                break
            await self.process_block(block)
            if self.attacks:
                try:
                    await self.attacks.on_block(h, block["timestamp"] / 1000, block.get("transactions", []))
                except Exception:
                    log.exception("attack checks failed at %s", h)
            self.db.set("scan_height", h)
            self.behind = target - h
            processed += 1
            if processed >= max_blocks:
                break
        if processed and not self.catching_up:
            # the failure-rate baseline only means something for blocks happening now
            self.check_failed_spike()
        self.db.set("scan_status", {"height": self.db.get("scan_height"), "chain_height": height,
                                    "behind": self.behind, "catching_up": self.catching_up,
                                    "warmed": self.warmed, "ts": time.time()})

    # ── block-level rules (fees, reward) ───────────────────
    async def min_sponsored_fee(self, asset: str) -> int | None:
        if asset not in self.sponsor_fee:
            try:
                d = await self.waves.asset(asset) or {}
                self.sponsor_fee[asset] = d.get("minSponsoredAssetFee") or None
            except Exception:
                return None
        return self.sponsor_fee[asset]

    async def block_rules(self, block: dict, txs: list[dict]) -> None:
        h = block["height"]
        total = block.get("totalFee")
        if total is None:
            return
        self.db.metric("waves_block_fee", total / 1e8, block["timestamp"] / 1000)
        expected, exact = 0, True
        for t in txs:
            fee = t.get("fee", 0) or 0
            if not t.get("feeAssetId"):
                expected += fee
                continue
            mn = await self.min_sponsored_fee(t["feeAssetId"])
            if not mn:
                exact = False
                continue
            expected += fee * 100_000 // mn          # sponsored fee, converted to WAVES
        excess = (total - expected) / 1e8
        hard = self.s.get("block_fee_alert_waves", 100)
        blk = link(block_url(self.wx, h), f"block {h}")
        gen = self.addr_link(block.get("generator")) if block.get("generator") else "?"
        if exact and excess > 0.01:
            self.alert.emit("critical" if excess >= 10 else "warning", "waves",
                            f"Block fee does not match its transactions ({excess:+,.2f} WAVES)",
                            f"{blk} by {gen} claims {total / 1e8:,.4f} WAVES in fees, but its {len(txs)} "
                            f"transactions only paid {expected / 1e8:,.4f}. This is how the November 2026 "
                            "incident credited WAVES that never existed.", key=f"feemismatch:{h}")
        hist = sorted(self.fee_hist)
        p99 = percentile(hist, 0.99) if len(hist) >= 200 else None
        factor = self.s.get("block_fee_factor", 50)
        if total / 1e8 >= hard or (p99 and total > factor * max(p99, 1e6)):
            why = f"≥ {hard:,.0f} WAVES" if total / 1e8 >= hard else f"{total / max(p99, 1):,.0f}× the usual large block fee"
            self.alert.emit("critical", "waves", f"Abnormally large block fee: {total / 1e8:,.2f} WAVES",
                            f"{blk} by {gen} — {why}.", key=f"bigfee:{h}")
        self.fee_hist.append(total)
        if len(self.fee_hist) > 3000:
            self.fee_hist = self.fee_hist[-2000:]
        shares, reward = block.get("rewardShares"), block.get("reward")
        if shares and reward is not None and sum(shares.values()) != reward:
            self.alert.emit("critical", "waves", "Block reward shares don't add up",
                            f"{blk}: shares total {sum(shares.values()) / 1e8:,.4f} WAVES, reward is "
                            f"{reward / 1e8:,.4f}.", key=f"rewardsum:{h}")

    async def process_block(self, block: dict) -> bool:
        h, ts = block["height"], block["timestamp"] / 1000
        txs = block.get("transactions", [])
        failed = sum(1 for t in txs if not succeeded(t))

        # Fork / rollback detection: this block must reference what we stored for h-1
        prev = self.db.conn.execute("SELECT id FROM blocks WHERE height=?", (h - 1,)).fetchone()
        if prev and block.get("reference") and prev["id"] != block["reference"]:
            await self.on_mismatch(h - 1, block, prev["id"])
        try:
            await self.block_rules(block, txs)
        except Exception:
            log.exception("block rules failed at %s", h)
        self.db.conn.execute("INSERT OR REPLACE INTO blocks VALUES (?,?,?,?,?,?)",
                             (h, block.get("id"), ts, block.get("generator"), len(txs), failed))
        self.forks.remember(h, block)
        self.db.metric("waves_txs", len(txs), ts)
        self.db.metric("waves_failed", failed, ts)

        invokes, failed_invokes = Counter(), Counter()
        left = MAX_EVENTS_PER_BLOCK
        for tx in txs:
            if tx.get("sender") in self.ignore:
                continue
            if tx.get("type") == 16 and tx.get("dApp"):
                invokes[tx["dApp"]] += 1
                if not succeeded(tx):
                    failed_invokes[tx["dApp"]] += 1
            if not succeeded(tx):
                continue
            try:
                for msg in await self.rules_for_tx(tx, ts):
                    age = time.time() - ts
                    if age > 1800:   # found while catching up: say when it actually happened
                        when = time.strftime("%b %d %H:%M", time.localtime(ts))
                        msg = (msg[0], msg[1], msg[2], f"{msg[3]}\n(Happened {when}, block {h}; "
                               f"found later while catching up.)", msg[4], msg[5])
                    if left > 0:
                        self.alert.emit(*msg)
                        left -= 1
                    else:  # busy block: still record it, just don't let it crowd the cooldowns
                        self.db.add_event(msg[0], msg[1], msg[2], msg[3], msg[5])
            except Exception:
                log.exception("rule failure on tx %s", tx.get("id"))

        bucket = int(ts // BUCKET)
        for kind, ctr in (("invoke", invokes), ("invoke_failed", failed_invokes)):
            for addr, n in ctr.items():
                self.db.conn.execute(
                    "INSERT INTO activity VALUES (?,?,?,?) ON CONFLICT(bucket,kind,addr) "
                    "DO UPDATE SET n=n+excluded.n", (bucket, kind, addr, n))
        return True

    async def on_mismatch(self, h0: int, block: dict, stored_id: str):
        """The new block doesn't build on what we stored for h0: find out whether the chain really
        rolled back, save the full report, and only alert for a real fork."""
        try:
            report = await self.forks.investigate(h0, trigger=block)
        except Exception as e:
            log.warning("fork check at %s failed: %s", h0, e)
            report = {"height": h0, "detected": time.time(), "verdict": "unknown", "depth": None, "blocks": [],
                      "moved_txs": [], "summary": f"Couldn't investigate: {e}"}
        fid = self.forks.save(report)
        # bring the stored blocks in line with the chain, so the next block's check is clean
        for p in report.get("blocks", []):
            c = p["canonical"]
            self.db.conn.execute("UPDATE blocks SET id=?, generator=?, tx_count=? WHERE height=?",
                                 (c["id"], c["generator"], c["tx_count"], p["height"]))
        if report["verdict"] == "microblock":
            log.info("block %s was read before it was finished (not a fork); report %s", h0, fid)
            return
        depth = report.get("depth")
        self.alert.emit("critical" if (depth or 0) > 1 else "warning", "waves",
                        f"Waves fork / rollback detected at height {h0}",
                        f"{esc(report['summary'])}\nStored block {esc(stored_id[:12])}… was replaced by "
                        f"{esc(block['reference'][:12])}…. Open Details for the full comparison.",
                        key=f"reorg:{h0}", ref=f"fork:{fid}")

    # ── per-transaction rules ──────────────────────────────
    async def rules_for_tx(self, tx: dict, ts: float) -> list[tuple]:
        """Returns (severity, category, title, body, key, ref) tuples."""
        out: list[tuple] = []
        t, txid, sender = tx.get("type"), tx.get("id"), tx.get("sender")
        watched = self.cfg.watched_addresses

        # Unit Zero bridge (the chain contract on Waves)
        dapp = tx.get("dApp") if t == 16 else None
        if dapp and dapp == self.chain_contract:
            out += await self.bridge_rule(tx, ts)

        # contracts that receive XTN (suggestions for the XTN panel)
        for asset, raw, dapp in invoke_payments(tx):
            if asset == self.xtn and dapp and raw:
                record_xtn_contract(self.db, dapp, await self.assets.units(asset, raw), ts, "receives XTN payments")

        # 1. Script changes anywhere on the chain
        if t == 13:
            if sender in watched:
                if self.on_watched_change:
                    self.on_watched_change(sender, txid)
            else:
                n24 = self.dapp_invokes_24h(sender)
                removed = not tx.get("script")
                active = n24 >= self.s.get("active_dapp_invokes", 50)
                what = "removed its script" if removed else "updated its script"
                out.append(("warning" if active else "info", "contracts",
                            f"{'Active dApp' if active else 'Account'} {what}",
                            f"{self.addr_link(sender)} — {n24} invokes in last 24h\n"
                            f"{self.tx_link(txid, 'SetScript transaction')}",
                            f"setscript:{sender}", txid))
        elif t == 15:
            asset = tx.get("assetId")
            info = await self.assets.get(asset)
            out.append(("critical" if asset in self.tracked else "info", "contracts",
                        f"Asset script changed: {info['name']}",
                        f"Asset {esc(asset)}\n{self.tx_link(txid, 'SetAssetScript transaction')}",
                        f"assetscript:{asset}", txid))

        # 2. Supply changes: tracked tokens, and any priced token above the USD level
        elif t in (5, 6) and tx.get("assetId") and await self.supply_worth_alerting(tx):
            info = await self.assets.get(tx["assetId"])
            raw = tx.get("quantity") if t == 5 else tx.get("amount", tx.get("quantity", 0))
            units = (raw or 0) / 10 ** info["decimals"]
            price = self.usd(tx["assetId"])
            verb = "Reissued" if t == 5 else "Burned"
            price = self.usd(tx["assetId"])
            big = price and units * price >= self.s.get("supply_change_usd", 10000)
            out.append(("warning" if big else "info", "activity", f"{verb} {units:,.2f} {info['name']}",
                        f"By {self.addr_link(sender)}" + (f" · ≈ ${units * price:,.0f}" if price else "") +
                        f"\n{self.tx_link(txid, 'View transaction')}", f"supply:{txid}", txid))
        elif t in (14, 17) and tx.get("assetId") in self.tracked:
            info = await self.assets.get(tx["assetId"])
            out.append(("info", "activity",
                        f"{'Sponsorship' if t == 14 else 'Asset info'} updated: {info['name']}",
                        self.tx_link(txid, "View transaction"), f"assetupd:{txid}", txid))

        # 3. Data / invocations touching watched contracts → trigger a fresh diff
        elif t == 12 and sender in watched and self.on_watched_change:
            self.on_watched_change(sender, txid)
        elif t == 16 and tx.get("dApp") in watched:
            dapp = tx["dApp"]
            fn = (tx.get("call") or {}).get("function", "default")
            cur = self.db.conn.execute("INSERT OR IGNORE INTO functions VALUES (?,?,?)", (dapp, fn, ts))
            # a function nobody called before (once some history exists) is worth a look
            if cur.rowcount and self.warmed:
                out.append(("info", "contracts",
                            f"First call of {fn}() on {self.cfg.name_of(dapp)}",
                            f"Caller {self.addr_link(sender)}\n{self.tx_link(txid, 'View transaction')}",
                            f"fn:{dapp}:{fn}", txid))
            w = watched[dapp]
            # an invocation can change data or balances, never the script itself
            if self.on_watched_change and (w.get("mode") != "script" or w.get("balance_change_pct")):
                self.on_watched_change(dapp, txid)
        return out

    async def supply_worth_alerting(self, tx: dict) -> bool:
        aid = tx["assetId"]
        if aid in self.tracked or aid in self.s.get("supply_watch_assets", []):
            return True
        price = self.usd(aid)
        if not price:
            return False
        info = await self.assets.get(aid)
        raw = tx.get("quantity") if tx.get("type") == 5 else tx.get("amount", tx.get("quantity", 0))
        return (raw or 0) / 10 ** info["decimals"] * price >= self.s.get("supply_change_usd", 10000)

    async def bridge_rule(self, tx: dict, ts: float) -> list[tuple]:
        """Transfers between Waves and Unit Zero go through the chain contract:
        transfer() with a payment = Waves → Unit Zero; withdraw()/withdrawAsset() = Unit Zero → Waves."""
        fn = (tx.get("call") or {}).get("function", "")
        legs = []
        if fn == "transfer":
            for p in tx.get("payment") or []:
                legs.append(("to", p.get("assetId") or WAVES, p.get("amount", 0)))
        elif fn in ("withdraw", "withdrawAsset", "refundFailedC2ETransfer"):
            full = await self.waves.tx_info(tx["id"]) or {}
            for tr in (full.get("stateChanges") or {}).get("transfers", []):
                legs.append(("from", tr.get("asset") or WAVES, tr.get("amount", 0)))
        out = []
        for direction, asset, raw in legs:
            info = await self.assets.get(asset)
            units = raw / 10 ** info["decimals"]
            name = info["name"] if asset != self.unit0_asset else "UNIT0"
            self.db.metric(f"bridge_{direction}:{name}", units, ts)
            price = self.usd(asset)
            value = units * price if price else None
            if value is not None:
                self.db.metric(f"bridge_{direction}_usd", value, ts)
            min_usd = self.cfg.raw.get("unit0", {}).get("bridge_alert_usd", 10000)
            if value is not None and value >= min_usd:
                where = "Waves → Unit Zero" if direction == "to" else "Unit Zero → Waves"
                out.append(("warning", "bridge", f"Bridge {where}: {units:,.2f} {name}",
                            f"{self.addr_link(tx.get('sender'))} · " + (f"≈ ${value:,.0f} · " if value else "") +
                            self.tx_link(tx["id"], "View transaction"), f"bridge:{tx['id']}:{asset}", tx["id"]))
        return out

    # ── aggregate rules ────────────────────────────────────
    def check_failed_spike(self):
        if not self.warmed:
            return
        rows = self.db.conn.execute(
            "SELECT failed FROM blocks ORDER BY height DESC LIMIT 1470").fetchall()
        if len(rows) < 300:
            return
        recent = sum(r[0] for r in rows[:30])
        older = rows[30:]
        base = sum(r[0] for r in older) / len(older) * 30
        mn, factor = self.s.get("failed_spike_min", 20), self.s.get("failed_spike_factor", 5)
        self.alert.condition(
            "failed:spike", recent >= mn and recent >= factor * max(base, 1), "warning", "activity",
            "Spike in failed transactions",
            f"{recent} failed transactions in the last 30 blocks (normal ≈ {base:.1f}).",
            resolved_title="Failed-transaction rate back to normal")
