"""Chain health: Waves L1 block production, Unit Zero block production,
and whether Unit Zero blocks are still being registered in its chain contract on Waves."""
from __future__ import annotations

import asyncio
import logging
import time
from urllib.parse import urlparse

from ..alerts import esc, link
from ..explorer import address_url

log = logging.getLogger("health")


def host(url: str) -> str:
    return urlparse(url).netloc or url


def pad8(i: int) -> str:
    return str(i).zfill(8)


def parse_block_delay(entry, waves_height: int, default: int = 6) -> int:
    """blockDelay is either an int or 'old,new,changeEpoch' (epoch = Waves height)."""
    if entry is None:
        return default
    if isinstance(entry, int):
        return entry
    try:
        old, new, epoch = (int(x) for x in str(entry).split(","))
        return new if waves_height >= epoch else old
    except ValueError:
        return default


class HealthMonitor:
    def __init__(self, cfg, db, alerter, waves, unit0):
        self.cfg, self.db, self.alert = cfg, db, alerter
        self.waves, self.unit0 = waves, unit0
        h = cfg.health
        self.poll = h.get("poll_seconds", 15)
        self.cc = h.get("chain_contract")
        self.state = db.get("health_state", {}) or {}
        self.u0_failures = 0
        self.node_failures: dict[str, int] = {}
        self.block_delay = self.state.get("block_delay", 6)
        self.status: dict = {}  # live snapshot for the dashboard

    def save(self):
        self.db.set("health_state", self.state)
        self.status["ts"] = time.time()
        self.db.set("health_status", self.status)

    async def run(self):
        tick = 0
        while True:
            try:
                await self.check_waves()
            except Exception as e:
                log.warning("waves check failed: %s", e)
                self.alert.condition("waves:api", True, "critical", "health",
                                     "All Waves nodes unreachable", esc(e))
            try:
                await self.check_unit0()
            except Exception as e:
                log.warning("unit0 check failed: %s", e)
            if tick % 4 == 0 and self.cc:
                try:
                    await self.check_chain_contract()
                except Exception:
                    log.exception("chain contract check failed")
            tick += 1
            self.record_ok()
            self.save()
            await asyncio.sleep(self.poll)

    def record_ok(self):
        """1/0 per check, so the overview can draw uptime bars for the chains."""
        now = time.time()
        w, u, c = (self.status.get(k) or {} for k in ("waves", "unit0", "chain_contract"))
        waves_ok = bool(w.get("ok")) and "waves:api" not in self.alert.active
        self.db.metric("ok:waves", 1 if waves_ok else 0, now)
        if u:
            self.db.metric("ok:unit0", 1 if u.get("ok") and u.get("rpc_ok", True) and c.get("ok", True) else 0, now)

    # ── Waves L1 (compared across all configured nodes) ────
    async def probe_nodes(self) -> list[dict]:
        async def one(node):
            t0 = time.monotonic()
            try:
                hdr = await self.waves.probe(node)
                return {"node": node, "ok": True, "header": hdr, "ms": int((time.monotonic() - t0) * 1000)}
            except Exception as e:
                return {"node": node, "ok": False, "error": str(e) or type(e).__name__}
        return list(await asyncio.gather(*(one(n) for n in self.waves.nodes)))

    async def check_waves(self):
        results = await self.probe_nodes()
        alive = [r for r in results if r["ok"]]
        if not alive:
            self.status["nodes"] = [{"node": host(r["node"]), "ok": False, "error": r["error"][:160]}
                                    for r in results]
            raise RuntimeError("; ".join(f"{host(r['node'])}: {r['error']}" for r in results))
        self.alert.condition("waves:api", False, "critical", "health", "All Waves nodes unreachable",
                             resolved_title="Waves nodes reachable again")
        # The chain is only "stalled" if even the most up-to-date node has no new block.
        hdr = max((r["header"] for r in alive), key=lambda h: (h["height"], h["timestamp"]))
        best = hdr["height"]
        self.check_node_lag(results, best)

        height, ts = hdr["height"], hdr["timestamp"] / 1000
        now = time.time()
        prev_h, prev_ts = self.state.get("waves_height"), self.state.get("waves_ts")
        if prev_h is not None and height > prev_h and prev_ts:
            interval = (ts - prev_ts) / (height - prev_h)
            self.db.metric("waves_block_interval", interval, ts)
        if height != prev_h:
            self.db.metric("waves_height", height, ts)
        self.state.update(waves_height=height, waves_ts=ts)
        age = now - ts
        limit = self.cfg.health.get("waves_stall_seconds", 300)
        self.status["waves"] = {"height": height, "age": age, "generator": hdr.get("generator"),
                                "tx_count": hdr.get("transactionCount"), "ok": age < limit,
                                "nodes_ok": sum(1 for r in self.status["nodes"] if r["ok"]),
                                "nodes_total": len(results), "checked": now}
        self.alert.condition(
            "waves:stall", age >= limit, "critical", "health",
            "Waves L1 stalled",
            f"No new block for <b>{int(age // 60)} min</b> on any of {len(alive)} reachable node(s) "
            f"(last height {height}).",
            resolved_title=f"Waves L1 producing blocks again (height {height})")

    def check_node_lag(self, results: list[dict], best: int):
        """One node down or falling behind is worth knowing, but it isn't a chain outage."""
        max_lag = self.cfg.health.get("node_lag_blocks", 5)
        fails_needed = self.cfg.health.get("node_fail_count", 3)
        rows = []
        for r in results:
            node, name = r["node"], host(r["node"])
            key = f"node:{name}"
            if r["ok"]:
                self.node_failures[node] = 0
                lag = best - r["header"]["height"]
                bad = lag >= max_lag
                rows.append({"node": name, "ok": not bad, "height": r["header"]["height"], "lag": lag, "ms": r["ms"]})
                self.alert.condition(key, bad, "warning", "health", f"Waves node {name} is behind",
                                     f"{name} is {lag} blocks behind the other nodes (at {r['header']['height']}, "
                                     f"best {best}).", resolved_title=f"Waves node {name} back in sync")
            else:
                self.node_failures[node] = self.node_failures.get(node, 0) + 1
                rows.append({"node": name, "ok": False, "error": r["error"][:160],
                             "fails": self.node_failures[node]})
                self.alert.condition(key, self.node_failures[node] >= fails_needed, "warning", "health",
                                     f"Waves node {name} unreachable", esc(r["error"][:300]),
                                     resolved_title=f"Waves node {name} reachable again")
        self.status["nodes"] = rows

    # ── Unit Zero ──────────────────────────────────────────
    async def check_unit0(self):
        now = time.time()
        try:
            blk = await self.unit0.latest_block()
        except Exception as e:
            self.u0_failures += 1
            self.status.setdefault("unit0", {})["rpc_ok"] = False
            self.alert.condition(
                "unit0:rpc", self.u0_failures >= self.cfg.health.get("unit0_rpc_fail_count", 4),
                "warning", "health", "Unit Zero RPC unreachable", esc(e))
            raise
        self.u0_failures = 0
        self.alert.condition("unit0:rpc", False, "warning", "health", "Unit Zero RPC unreachable",
                             resolved_title="Unit Zero RPC reachable again")
        number, ts = int(blk["number"], 16), int(blk["timestamp"], 16)
        prev_n, prev_ts = self.state.get("u0_height"), self.state.get("u0_ts")
        if prev_n is not None and number > prev_n and prev_ts:
            self.db.metric("unit0_block_interval", (ts - prev_ts) / (number - prev_n), ts)
        if number != prev_n:
            self.db.metric("unit0_height", number, ts)
            self.db.metric("unit0_txs", len(blk.get("transactions", [])), ts)
        self.state.update(u0_height=number, u0_ts=ts)
        age = now - ts
        limit = max(self.cfg.health.get("unit0_stall_min_seconds", 60), 10 * self.block_delay)
        self.status["unit0"] = {"height": number, "age": age, "rpc_ok": True, "ok": age < limit,
                                "block_delay": self.block_delay, "limit": limit,
                                "miner": blk.get("miner"), "checked": now}
        self.alert.condition(
            "unit0:stall", age >= limit, "critical", "health", "Unit Zero stalled",
            f"No new Unit Zero block for <b>{int(age)} s</b> (expected every ~{self.block_delay} s; "
            f"last block {number}).",
            resolved_title=f"Unit Zero producing blocks again (block {number})")

    # ── Chain contract on Waves ────────────────────────────
    async def check_chain_contract(self):
        now = time.time()
        keys = ["mainChainId", "lastChainId", "stopped", "blockDelay", "allMiners", "finalizedBlock"]
        entries = {e["key"]: e["value"] for e in await self.waves.data(self.cc, keys=keys)}
        main_id = int(entries.get("mainChainId", 0))
        meta = await self.waves.data(self.cc, keys=[f"chain_{pad8(main_id)}"])
        if not meta:
            log.warning("chain meta key missing for chain %s", main_id)
            return
        cc_height_s, cc_last_hash = str(meta[0]["value"]).split(",")[:2]
        cc_height = int(cc_height_s)
        miners = [m for m in str(entries.get("allMiners", "")).split(",") if m]
        self.block_delay = parse_block_delay(entries.get("blockDelay"),
                                             self.state.get("waves_height", 0))
        self.state["block_delay"] = self.block_delay

        st = self.state
        if cc_height != st.get("cc_height"):
            st["cc_height"], st["cc_changed"] = cc_height, now
            self.db.metric("cc_height", cc_height, now)
        u0h = st.get("u0_height")
        if u0h is not None:
            self.db.metric("cc_lag_blocks", u0h - cc_height, now)

        explorer = self.cfg.endpoints["waves_explorer"]
        addr_link = link(address_url(explorer, self.cc), "chain contract")

        # Registration stalled while Unit Zero is alive?
        u0_alive = self.status.get("unit0", {}).get("ok", False)
        stuck_for = now - st.get("cc_changed", now)
        limit = self.cfg.health.get("chain_contract_lag_seconds", 300)
        if u0_alive:  # if Unit Zero itself is down, that alert covers it; keep this one as is
            self.alert.condition(
                "cc:stuck", stuck_for >= limit, "critical", "unit0",
                "Unit Zero blocks not being registered on Waves",
                f"The {addr_link} height has been stuck at {cc_height} for "
                f"{int(stuck_for // 60)} min while Unit Zero is at block {u0h}.",
                resolved_title="Unit Zero block registration on Waves resumed")

        # Emergency stop flag
        self.alert.condition(
            "cc:stopped", bool(entries.get("stopped")), "critical", "unit0",
            "Unit Zero network STOPPED flag set on chain contract",
            f"The <code>stopped</code> key on the {addr_link} is true.",
            resolved_title="Unit Zero stop flag cleared")

        # Fork / main chain switch
        prev_main = st.get("cc_main_chain")
        if prev_main is not None and prev_main != main_id:
            self.alert.emit("warning", "unit0", "Unit Zero main chain switched",
                            f"mainChainId changed {prev_main} → {main_id} on the {addr_link} "
                            "(a fork was resolved).")
        st["cc_main_chain"] = main_id

        prev_delay = st.get("cc_block_delay_raw")
        raw_delay = entries.get("blockDelay")
        if prev_delay is not None and prev_delay != raw_delay:
            self.alert.emit("warning", "unit0", "Unit Zero block delay changed",
                            f"blockDelay: <code>{esc(prev_delay)}</code> → <code>{esc(raw_delay)}</code>")
        st["cc_block_delay_raw"] = raw_delay

        prev_miners = set(st.get("cc_miners", []))
        if prev_miners and set(miners) != prev_miners:
            joined, left = set(miners) - prev_miners, prev_miners - set(miners)
            sev = "warning" if len(left) >= 3 or len(miners) <= 3 else "info"
            self.alert.emit(sev, "unit0", f"Unit Zero miner set changed ({len(miners)} miners)",
                            (f"Joined: {esc(', '.join(sorted(joined)))}\n" if joined else "") +
                            (f"Left: {esc(', '.join(sorted(left)))}" if left else ""))
        st["cc_miners"] = miners
        self.db.metric("unit0_miners", len(miners), now)

        self.status["chain_contract"] = {
            "height": cc_height, "last_hash": cc_last_hash, "main_chain": main_id,
            "miners": len(miners), "stopped": bool(entries.get("stopped")),
            "block_delay": self.block_delay, "stuck_for": stuck_for,
            "lag_blocks": (u0h - cc_height) if u0h is not None else None,
            "ok": not (u0_alive and stuck_for >= limit) and not entries.get("stopped"),
            "checked": now}
