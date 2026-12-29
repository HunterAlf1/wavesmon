"""XTN: is the block-reward buyback working, supply changes, and contracts that move XTN."""
from __future__ import annotations

import asyncio
import logging
import time

from ..alerts import esc, link
from ..explorer import address_url, tx_url
from ..explain import Flows, Explainer
from ..known import KNOWN

log = logging.getLogger("xtn")
FEATURES = {19: "Block reward distribution (starts the buyback)",
            20: "Capped XTN buyback & DAO amounts",
            21: "Cease XTN buyback",
            23: "Boost block reward"}


NEUTRINO_MAIN = "3PC9BfRwJWWiw9AREE2B3eWzCks3CYtg4yo"      # issues XTN, holds its collateral
NEUTRINO_CONTROL = "3P5Bfd58PPfNvBM2Hy8QfbcDqMeNtzg7KfP"   # WAVES price oracle + system block switch
XTN_STAKING = "3PNikM6yp4NqcSU8guxQtmR5onr2D4e8yTJ"
NEUTRINO_LIQUIDATION = "3P4PCxsJqMzQBALo8zANHtBDZRRquobHQp7"
# XTN held here isn't in anyone's hands: WavesCap's excludedFromCirculating list for XTN
# (refreshed from WavesCap when available; these two are the fallback)
LOCKED_DEFAULT = [NEUTRINO_MAIN, NEUTRINO_LIQUIDATION]
# Vires Finance vesting (verified on-chain, Nov 2026; names from WavesCap's Vires listing):
VIRES_OLD_VESTING = "3P3VTtUiwJ91Ly7vwtRVKv5NkNNiPoWe7oP"   # holds XTN directly ("usdnVesting")
VIRES_VESTING = "3P4NYvSoZQxYUGdSLB1gb7P7sLxvAZKzyat"       # current vesting: its XTN is staked in XTN_STAKING
VIRES_VESTING_BOOK = "3PKZk5TdPCLP2GZviipLFfK46ExTnwkRCBd"  # per-user records ("usdnVestingAll"), no XTN itself


class XtnMonitor:
    def __init__(self, cfg, db, alerter, waves, assets, explainer: Explainer, wavescap=None):
        self.cfg, self.db, self.alert, self.waves = cfg, db, alerter, waves
        self.assets, self.explainer, self.wc = assets, explainer, wavescap
        self.wc_checked = 0.0
        self.oracle_checked = 0.0
        x = cfg.raw.get("xtn", {})
        self.x = x
        self.asset = x.get("asset_id", "DG2xFkPdDwKUoBkzGAhQtLpSGzfXLiCYPEzeKH2Ad24p")
        self.bb = x.get("buyback_address", "3PFjHWuH6WXNJbwnfLHqNFBpwBS5dkYjTfv")
        self.poll = x.get("poll_seconds", 120)
        self.wx = cfg.endpoints["waves_explorer"]
        self.block_ts: dict[int, float] = {}

    async def block_time(self, tx: dict) -> float:
        """When the transaction actually happened: its block's time. The transaction's own timestamp
        is chosen by whoever signs it and may lag by up to 2 hours (the buyback bots' do)."""
        h = tx.get("height")
        if h and h not in self.block_ts:
            try:
                hdr = await self.waves.get(f"/blocks/headers/at/{h}") or {}
            except Exception:
                hdr = {}
            if hdr.get("timestamp"):
                self.block_ts[h] = hdr["timestamp"] / 1000
                if len(self.block_ts) > 2000:
                    self.block_ts.pop(next(iter(self.block_ts)))
        return self.block_ts.get(h) or tx.get("timestamp", 0) / 1000

    async def fix_old_times(self):
        """Buybacks recorded with the signer's timestamp: move them to their block's time (once)."""
        if self.db.get("xtn_block_times_fixed"):
            return
        rows = self.db.conn.execute("SELECT MIN(height), MAX(height) FROM buyback_ops WHERE height IS NOT NULL "
                                    "AND ts>=?", (time.time() - 8 * 86400,)).fetchone()
        if rows[0]:
            for a in range(rows[0], rows[1] + 1, 100):
                for hdr in await self.waves.headers_seq(a, min(a + 99, rows[1])):
                    self.db.conn.execute("UPDATE buyback_ops SET ts=? WHERE height=?",
                                         (hdr["timestamp"] / 1000, hdr["height"]))
        self.db.set("xtn_block_times_fixed", True)

    async def run(self):
        tick = 0
        while True:
            try:
                await self.cycle(features=(tick % 8 == 0))
            except Exception:
                log.exception("xtn cycle failed")
            tick += 1
            await asyncio.sleep(self.poll)

    async def cycle(self, features: bool = True):
        now = time.time()
        st = self.db.get("xtn_status", {}) or {}
        # 1. supply
        d = await self.waves.asset(self.asset)
        if d:
            supply = d["quantity"] / 10 ** d["decimals"]
            self.db.metric("xtn_supply", supply, now)
            prev_day = self.db.value_ago("xtn_supply", 86400)
            st["supply"] = supply
            st["supply_change_24h"] = supply - prev_day if prev_day is not None else None
            prev_week = self.db.value_ago("xtn_supply", 7 * 86400)
            st["supply_change_7d"] = supply - prev_week if prev_week is not None else None
            if prev_day and supply > prev_day * (1 + self.x.get("supply_increase_alert_pct", 0.1) / 100):
                self.alert.emit("warning", "xtn", "XTN supply increased",
                                f"Supply grew {supply - prev_day:+,.0f} XTN in 24h "
                                f"(now {supply:,.0f}). New XTN is being minted.", key="xtn:supply-up")
        # 1b. where the supply is: burned, locked in Neutrino, staked, free
        if d:
            try:
                await self.supply_breakdown(st, d, now)
            except Exception as e:
                log.warning("XTN supply breakdown failed: %s", e)
        # 2. buyback wallet
        bal = await self.waves.waves_balance(self.bb)
        self.db.metric("xtn_buyback_balance", bal / 1e8, now)
        st["buyback_balance"] = bal / 1e8
        # 3. reward split and protocol features
        rw = await self.waves.get("/blockchain/rewards") or {}
        st["reward_wave"] = rw.get("currentReward", 0) / 1e8 if rw else None
        st["receiving"] = rw.get("xtnBuybackAddress") == self.bb
        if features:
            act = await self.waves.get("/activation/status") or {}
            feats = {f["id"]: f for f in act.get("features", []) if f.get("id") in FEATURES}
            prev = st.get("features", {})
            st["features"] = {}
            for fid, name in FEATURES.items():
                f = feats.get(fid, {})
                status = f.get("blockchainStatus", "UNDEFINED")
                st["features"][str(fid)] = {"name": name, "status": status,
                                            "height": f.get("activationHeight")}
                old = (prev.get(str(fid)) or {}).get("status")
                if old and old != status and fid in (19, 20, 21):
                    sev = "critical" if fid == 21 and status == "ACTIVATED" else "warning"
                    self.alert.emit(sev, "xtn", f"Feature #{fid} ({name}): {old} → {status}",
                                    "This changes how block rewards fund the XTN buyback.",
                                    key=f"feature:{fid}:{status}")
        # 4. Neutrino (the protocol behind XTN)
        try:
            await self.neutrino(st, now)
        except Exception as e:
            log.warning("neutrino check failed: %s", e)
        # 5. buyback operations
        await self.scan_ops(first_run=not st.get("ops_seeded"))
        st["ops_seeded"] = True
        try:
            await self.fix_old_times()
        except Exception as e:
            log.warning("couldn't fix buyback times yet: %s", e)
        await self.backfill_delivered()
        last = self.db.conn.execute("SELECT MAX(ts) FROM buyback_ops WHERE ok=1 AND waves_delta<0").fetchone()[0]
        day = now - 86400
        agg = self.db.conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(-waves_delta),0), COALESCE(SUM(xtn_burned),0), COALESCE(SUM(xtn_delta),0), "
            "COALESCE(SUM(xtn_to_neutrino),0), SUM(xtn_to_neutrino IS NULL) "
            "FROM buyback_ops WHERE ok=1 AND waves_delta<0 AND ts>=?", (day,)).fetchone()
        dec = d["decimals"] if d else 6
        st.update(last_buyback=last, ops_24h=agg[0], waves_spent_24h=agg[1] / 1e8,
                  xtn_burned_24h=agg[2] / 10 ** dec, xtn_bought_24h=max(agg[3], 0) / 10 ** dec,
                  xtn_to_neutrino_24h=agg[4] / 10 ** dec)
        # spending WAVES while no XTN is burned or delivered means the buyback route broke
        known = agg[0] and not agg[5]
        leaking = bool(known and agg[1] > 0 and agg[2] == 0 and agg[4] == 0)
        st["leaking"] = leaking
        self.alert.condition(
            "xtn:leak", leaking, "warning", "xtn", "XTN buyback spends WAVES but no XTN reaches Neutrino",
            f"{agg[0]} buybacks spent {agg[1] / 1e8:,.0f} WAVES in 24h, yet no XTN was burned or sent to "
            f"{link(address_url(self.wx, NEUTRINO_MAIN), 'the Neutrino main contract')}.",
            resolved_title="XTN buyback delivers XTN to Neutrino again")
        bal_day = self.db.value_ago("xtn_buyback_balance", 86400)
        st["balance_change_24h"] = (bal / 1e8 - bal_day) if bal_day is not None else None

        ceased = (st.get("features", {}).get("21") or {}).get("status") == "ACTIVATED"
        idle_h = self.x.get("idle_alert_hours", 24)
        idle = last is None or now - last > idle_h * 3600
        if ceased:
            st["state"], st["state_text"] = "stopped", "Ceased by protocol (feature #21)"
        elif not idle and leaking:
            st["state"], st["state_text"] = "idle", "Spending, but no XTN delivered"
        elif not idle:
            st["state"], st["state_text"] = "working", "Working"
        elif st.get("receiving"):
            st["state"], st["state_text"] = "idle", f"Funded, but no buyback in {idle_h}h+"
        else:
            st["state"], st["state_text"] = "idle", "No buyback activity"
        self.alert.condition(
            "xtn:idle", st["state"] == "idle" and st.get("ops_seeded_at", now) < now - idle_h * 3600,
            "warning", "xtn", "XTN buyback looks stalled",
            f"No buyback swap from {link(address_url(self.wx, self.bb), 'the buyback contract')} "
            f"in over {idle_h}h. Wallet holds {bal / 1e8:,.2f} WAVES.",
            resolved_title="XTN buyback active again")
        st.setdefault("ops_seeded_at", now)
        st["checked"] = now
        self.db.set("xtn_status", st)

    async def supply_breakdown(self, st: dict, asset: dict, now: float):
        """Where every XTN is. Each address is in exactly one group and "free" is the remainder,
        so the groups always add up to the total; the checks below make sure no group is
        double-counted or negative, and once a day the remainder is compared with the sum of every
        other holder's balance.

          total = locked in Neutrino + Vires older vesting + XTN staking contract + free
          XTN staking contract = Vires current vesting's stake + other stakers
          circulating = total − locked in Neutrino      (WavesCap's definition)
          burned = issued − total                        (XTN isn't reissuable)"""
        dec = asset["decimals"]
        u = 10 ** dec
        issued = self.db.get("xtn_issued")
        if issued is None:
            tx = await self.waves.tx_info(self.asset) or {}       # the asset id is its issue tx
            if tx.get("quantity"):
                issued = tx["quantity"] / u
                self.db.set("xtn_issued", issued)
        total = asset["quantity"] / u
        locked_addrs = list(dict.fromkeys(self.db.get("xtn_locked_addrs") or LOCKED_DEFAULT))
        locked = {a: await self.waves.asset_balance(a, self.asset) / u for a in locked_addrs}
        old_vesting = await self.waves.asset_balance(VIRES_OLD_VESTING, self.asset) / u
        staking = await self.waves.asset_balance(XTN_STAKING, self.asset) / u
        key = f"%s%s%s__paramByUser__{VIRES_VESTING}__amount"
        stake = {e["key"]: e["value"] for e in await self.waves.data(XTN_STAKING, keys=[key]) or []}
        vesting_stake = (stake.get(key) or 0) / u
        locked_total = sum(locked.values())
        circulating = total - locked_total
        free = circulating - old_vesting - staking

        groups = {"locked": set(locked_addrs), "vires_old_vesting": {VIRES_OLD_VESTING}, "staking": {XTN_STAKING}}
        seen, overlap = set(), []
        for addrs in groups.values():
            overlap += sorted(addrs & seen)
            seen |= addrs
        parts = locked_total + old_vesting + staking + free
        checks = [
            {"name": "Groups add up to the total supply", "ok": abs(parts - total) < 1 / u,
             "detail": f"{parts:,.{dec}f} vs {total:,.{dec}f}"},
            {"name": "No address counted in two groups", "ok": not overlap,
             "detail": ", ".join(overlap) or "each address is in one group only"},
            {"name": "Vires vesting stake fits inside the staking contract's balance",
             "ok": 0 <= vesting_stake <= staking, "detail": f"{vesting_stake:,.2f} of {staking:,.2f}"},
            {"name": "Nothing negative", "ok": min(free, staking - vesting_stake, old_vesting, locked_total) >= 0,
             "detail": f"free {free:,.2f}"},
        ]
        self.db.metric("xtn_locked", locked_total, now)
        self.db.metric("xtn_circulating", circulating, now)
        self.db.metric("xtn_vires_vesting", old_vesting + vesting_stake, now)
        ago = lambda m, s: self.db.value_ago(m, s)
        chg = lambda m, v, s: (v - ago(m, s)) if ago(m, s) is not None else None
        price = self.db.latest("price:XTN")
        prev = st.get("breakdown") or {}
        st["breakdown"] = {
            "issued": issued, "burned": issued - total if issued else None, "total": total,
            "locked": [{"address": a, "amount": v} for a, v in locked.items()], "locked_total": locked_total,
            "circulating": circulating,
            "vires_old_vesting": old_vesting, "staking": staking, "vires_vesting_stake": vesting_stake,
            "other_stakers": staking - vesting_stake, "vires_vesting_total": old_vesting + vesting_stake,
            "free": free, "checks": checks, "all_ok": all(c["ok"] for c in checks),
            "locked_change_24h": chg("xtn_locked", locked_total, 86400),
            "locked_change_7d": chg("xtn_locked", locked_total, 7 * 86400),
            "vesting_change_24h": chg("xtn_vires_vesting", old_vesting + vesting_stake, 86400),
            "market_cap_usd": circulating * price if price else None,
            "free_cap_usd": free * price if price else None, "checked": now,
            "addresses": {"vires_old_vesting": VIRES_OLD_VESTING, "vires_vesting": VIRES_VESTING,
                          "vires_vesting_book": VIRES_VESTING_BOOK, "staking": XTN_STAKING},
            # slower lookups, refreshed on their own schedule
            "vesting_book": prev.get("vesting_book"), "holders_check": prev.get("holders_check"),
        }
        b = st["breakdown"]
        if not b["vesting_book"] or now - b["vesting_book"].get("checked", 0) > 3600:
            try:
                b["vesting_book"] = await self.vesting_book(u, vesting_stake, now)
            except Exception as e:
                log.info("Vires vesting book unavailable: %s", e)
        if not b["holders_check"] or now - b["holders_check"].get("checked", 0) > 86400:
            try:
                b["holders_check"] = await self.check_holders(b, u, now)
            except Exception as e:
                log.info("XTN holder check unavailable: %s", e)

    async def vesting_book(self, u: int, held: float, now: float) -> dict:
        """What Vires' current vesting owes its users (its own records), and today's withdrawal cap.
        Information only: it's a claim on the staked XTN above, never added to the supply."""
        rows = await self.waves.data(VIRES_VESTING_BOOK, matches=r"3P\w{33}_USDN")
        owed = [e for e in rows if isinstance(e.get("value"), int) and e["value"] > 0]
        total_owed = sum(e["value"] for e in owed) / u
        top = max(owed, key=lambda e: e["value"])["key"][:35] if owed else None
        cap = None
        if top:   # the contract's own status call reports the global daily withdrawal cap
            r = await self.waves._request("POST", f"/utils/script/evaluate/{VIRES_VESTING_BOOK}",
                                          json={"expr": f'adviseU("{top}")'})
            text = str(((r.json().get("result") or {}).get("value") or {}).get("_2", {}).get("value", ""))
            import re as _re
            m = _re.search(r"markets_globallyAvailableToday: (\d+)", text)
            cap = int(m.group(1)) / u if m else None
        return {"owed": total_owed, "accounts": len(owed), "held": held, "gap": total_owed - held,
                "daily_cap": cap, "days_at_cap": (total_owed / cap) if cap else None, "checked": now}

    async def check_holders(self, b: dict, u: int, now: float) -> dict:
        """Independent check, once a day: add up every holder's balance and compare with the total,
        and the balances outside the named groups with the computed 'free'."""
        h = await self.waves.height() - 2
        named = {a["address"] for a in b["locked"]} | {VIRES_OLD_VESTING, XTN_STAKING}
        total_sum = named_sum = 0
        holders, after = 0, None
        for _ in range(500):
            d = await self.waves.get(f"/assets/{self.asset}/distribution/{h}/limit/1000"
                                     + (f"?after={after}" if after else "")) or {}
            for a, v in (d.get("items") or {}).items():
                total_sum += v
                holders += 1
                if a in named:
                    named_sum += v
            if not d.get("hasNext"):
                break
            after = d.get("lastItem")
        q = (await self.waves.asset(self.asset) or {}).get("quantity")
        free_by_holders = (total_sum - named_sum) / u
        return {"height": h, "holders": holders, "sum": total_sum / u,
                "sum_ok": q is not None and total_sum == q,
                "free_by_holders": free_by_holders, "free_computed": b["free"],
                "free_ok": abs(free_by_holders - b["free"]) < 1000,   # balances move between the two reads
                "checked": now}

    async def neutrino(self, st: dict, now: float):
        """State of the Neutrino protocol: block switch, oracle, basket, staking, collateral value."""
        n = st.get("neutrino") or {}
        main = {e["key"]: e["value"] for e in await self.waves.data(
            NEUTRINO_MAIN, keys=["is_blocked", "is_pending_price", "is_rebalance", "%s%s__common__basketAssets"])}
        ctrl = {e["key"]: e["value"] for e in await self.waves.data(
            NEUTRINO_CONTROL, keys=["price", "is_blocked", "is_blocked_reason", "is_blocked_caller"])}
        weights = {e["key"].rsplit("__", 1)[-1]: e["value"] for e in await self.waves.data(
            NEUTRINO_MAIN, matches=r"%s%s%s__common__weightByAsset__.*")}
        stake = {e["key"]: e["value"] for e in await self.waves.data(
            XTN_STAKING, keys=["%s%s__stats__activeTotalLocked", "%s%s__stats__activeUsersCount"])}
        dec = (await self.assets.get(self.asset))["decimals"]
        basket = []
        total_w = sum(v for v in weights.values() if isinstance(v, int)) or 1
        for aid in [a for a in str(main.get("%s%s__common__basketAssets", "")).split("__") if a]:
            info = await self.assets.get(aid)
            raw = await (self.waves.waves_balance(NEUTRINO_MAIN) if aid == "WAVES"
                         else self.waves.asset_balance(NEUTRINO_MAIN, aid))
            basket.append({"asset": aid, "name": info["name"], "weight_pct": weights.get(aid, 0) / total_w * 100,
                           "balance": raw / 10 ** info["decimals"]})
        n.update(
            swaps_blocked=bool(main.get("is_blocked")), pending_price=bool(main.get("is_pending_price")),
            rebalance=bool(main.get("is_rebalance")), control_blocked=bool(ctrl.get("is_blocked")),
            blocked_reason=ctrl.get("is_blocked_reason"), blocked_by=ctrl.get("is_blocked_caller"),
            oracle_price=ctrl["price"] / 1e6 if isinstance(ctrl.get("price"), int) else None,
            basket=basket, staked=(stake.get("%s%s__stats__activeTotalLocked") or 0) / 10 ** dec,
            stakers=stake.get("%s%s__stats__activeUsersCount"), checked=now)
        # when did the oracle last publish a price? (its history is long, so look rarely)
        if now - self.oracle_checked > 6 * 3600 or "oracle_updated" not in n:
            self.oracle_checked = now
            res = await self.waves.get(f"/transactions/address/{NEUTRINO_CONTROL}/limit/50") or [[]]
            txs = res[0] if res and isinstance(res[0], list) else res
            upd = next((t for t in txs if t.get("type") == 16 and t.get("dApp") == NEUTRINO_CONTROL and
                        (t.get("call") or {}).get("function") in ("finalizeCurrentPrice", "setCurrentPrice")), None)
            n["oracle_updated"] = upd["timestamp"] / 1000 if upd else None
        # collateral value as WavesCap sees it, against XTN's market value
        if self.wc is not None and now - self.wc_checked > 1800:
            self.wc_checked = now
            try:
                dapp = next((d for d in await self.wc.dapps() if d.get("name") == "Neutrino"), None)
                if dapp:
                    main_c = (dapp.get("contract_addresses") or {}).get(NEUTRINO_MAIN) or {}
                    n["collateral_usd"] = (main_c.get("totals") or {}).get("usd")
                    n["dapp_value_usd"] = (dapp.get("last_totals") or {}).get("usd")
                    n["users_7d"] = dapp.get("unique_interacting_addresses_7d")
                assets = {a.get("id"): a for a in await self.wc.assets()}
                xa = assets.get(self.asset) or {}
                if xa.get("excludedFromCirculating"):
                    self.db.set("xtn_locked_addrs", list(dict.fromkeys(xa["excludedFromCirculating"])))
                if xa.get("circulating") is not None:
                    n["circulating"] = xa["circulating"] / 10 ** dec
                n["wavescap_warning"] = xa.get("warning_info")
            except Exception as e:
                log.info("WavesCap Neutrino data unavailable: %s", e)
        n["waves_market_price"] = self.db.latest("price:WAVES")
        price = self.db.latest("price:XTN")
        if price and n.get("circulating"):
            n["market_value_usd"] = n["circulating"] * price
            if n.get("collateral_usd") is not None:
                n["coverage_pct"] = n["collateral_usd"] / n["market_value_usd"] * 100
        st["neutrino"] = n

    async def scan_ops(self, first_run: bool):
        res = await self.waves.get(f"/transactions/address/{self.bb}/limit/{self.x.get('scan_limit', 50)}") or [[]]
        txs = res[0] if res and isinstance(res[0], list) else res
        for tx in reversed(txs):  # oldest first
            if self.db.conn.execute("SELECT 1 FROM buyback_ops WHERE id=?", (tx["id"],)).fetchone():
                continue
            if tx.get("type") == 16:
                full = await self.waves.tx_info(tx["id"]) or tx
                await self.record_op(full, alert=not first_run)
            else:
                ok = tx.get("applicationStatus", "succeeded") == "succeeded"
                self.db.conn.execute("INSERT OR IGNORE INTO buyback_ops (id, ts, height, caller, fn, waves_delta, "
                                     "xtn_delta, xtn_burned, ok, xtn_to_neutrino) VALUES (?,?,?,?,?,?,?,?,?,0)",
                                     (tx["id"], await self.block_time(tx), tx.get("height"),
                                      tx.get("sender"), f"type {tx.get('type')}", 0, 0, 0, int(ok)))

    async def record_op(self, tx: dict, alert: bool):
        flows = Flows()
        ok = tx.get("applicationStatus", "succeeded") == "succeeded"
        if ok:
            effects = []
            dapp = await self.waves.resolve_alias(tx.get("dApp"))
            await self.explainer.walk(dapp, tx.get("sender"), tx.get("payment") or [],
                                      tx.get("stateChanges") or {}, flows, effects, 0)
        mine = flows.delta.get(self.bb, {})
        waves_d, xtn_d = mine.get("WAVES", 0), mine.get(self.asset, 0)
        burned = flows.burned.get(self.asset, 0)
        delivered = max(flows.delta.get(NEUTRINO_MAIN, {}).get(self.asset, 0), 0)
        ts = await self.block_time(tx)
        self.db.conn.execute("INSERT OR IGNORE INTO buyback_ops (id, ts, height, caller, fn, waves_delta, "
                             "xtn_delta, xtn_burned, ok, xtn_to_neutrino) VALUES (?,?,?,?,?,?,?,?,?,?)",
                             (tx["id"], ts, tx.get("height"), tx.get("sender"),
                              (tx.get("call") or {}).get("function", "default"), waves_d, xtn_d, burned, int(ok),
                              delivered if ok else 0))
        # every contract on the buyback route is XTN-related: remember it for suggestions
        for addr, assets in flows.delta.items():
            if addr in (self.bb, tx.get("sender")):
                continue
            if assets.get(self.asset) or assets.get("WAVES"):
                xv = abs(assets.get(self.asset, 0)) / 10 ** (await self.assets.get(self.asset))["decimals"]
                record_xtn_contract(self.db, addr, xv, ts, "buyback route")
        if alert and ok and (burned or delivered):
            amt = await self.assets.fmt(self.asset, burned or delivered)
            self.db.add_event("info", "xtn", f"XTN buyback: {amt} {'burned' if burned else 'sent to Neutrino'}",
                              f"{await self.assets.fmt('WAVES', -waves_d)} spent · "
                              f"{link(tx_url(self.wx, tx['id']), 'transaction')}", tx["id"])
        elif alert and not ok:
            self.alert.emit("warning", "xtn", "XTN buyback call failed",
                            f"{link(tx_url(self.wx, tx['id']), 'Failed transaction')} by "
                            f"{esc(tx.get('sender', '?')[:10])}…", key=f"xtn:fail:{tx['id']}")

    async def backfill_delivered(self, limit: int = 15):
        """Buybacks recorded before XTN delivery was tracked: work it out from the transaction."""
        rows = self.db.conn.execute(
            "SELECT id FROM buyback_ops WHERE xtn_to_neutrino IS NULL AND ok=1 AND fn NOT LIKE 'type %' "
            "AND ts>=? ORDER BY ts DESC LIMIT ?", (time.time() - 7 * 86400, limit)).fetchall()
        for (txid,) in rows:
            tx = await self.waves.tx_info(txid)
            if not tx:
                continue
            flows = Flows()
            await self.explainer.walk(await self.waves.resolve_alias(tx.get("dApp")), tx.get("sender"),
                                      tx.get("payment") or [], tx.get("stateChanges") or {}, flows, [], 0)
            delivered = max(flows.delta.get(NEUTRINO_MAIN, {}).get(self.asset, 0), 0)
            self.db.conn.execute("UPDATE buyback_ops SET xtn_to_neutrino=? WHERE id=?", (delivered, txid))
        # non-invoke rows and failures carry no delivery
        self.db.conn.execute("UPDATE buyback_ops SET xtn_to_neutrino=0 WHERE xtn_to_neutrino IS NULL "
                             "AND (ok=0 OR fn LIKE 'type %')")

    def related(self, limit: int = 12) -> list[dict]:
        rows = [dict(r) for r in self.db.conn.execute(
            "SELECT * FROM xtn_contracts WHERE last_ts>=? ORDER BY volume DESC LIMIT ?",
            (time.time() - 30 * 86400, limit))]
        seen = {r["addr"] for r in rows}
        for addr, k in KNOWN.items():  # verified ones always listed
            if "xtn" in k["tags"] and addr not in seen and addr != self.bb:
                rows.append({"addr": addr, "n": 0, "volume": 0, "last_ts": None, "source": "verified"})
        watched = self.cfg.watched_addresses
        for r in rows:
            k = KNOWN.get(r["addr"])
            r["name"] = watched.get(r["addr"], {}).get("name") or (k["name"] if k else None)
            r["note"] = k["note"] if k else None
            r["watched"] = r["addr"] in watched
        return rows


def record_xtn_contract(db, addr: str, volume: float, ts: float, source: str):
    db.conn.execute(
        "INSERT INTO xtn_contracts VALUES (?,1,?,?,?) ON CONFLICT(addr) DO UPDATE SET "
        "n=n+1, volume=volume+excluded.volume, last_ts=MAX(last_ts, excluded.last_ts), "
        "source=CASE WHEN source LIKE '%'||excluded.source||'%' THEN source ELSE source||', '||excluded.source END",
        (addr, volume, ts, source))
