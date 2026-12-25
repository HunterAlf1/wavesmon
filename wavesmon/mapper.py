"""Wallet map: who an address deals with, from its recent transactions, with names where known.

Names come from (in order) your watch list, the built-in list (known.py), WavesCap's dApp
listings, and the counterparty's own aliases. Addresses that generated blocks recently are
marked as nodes (their aliases usually carry the node's name, e.g. "blackturtlenode")."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import Counter, defaultdict

from .known import KNOWN

log = logging.getLogger("mapper")

ADDR_RE = re.compile(r"^3P[1-9A-HJ-NP-Za-km-z]{33}$")
WAVES = "WAVES"
KIND_WORDS = {"transfer": "transfers", "call": "calls", "called": "called by", "via": "touched via",
              "lease": "leases", "trade": "trades", "mass": "mass transfers"}


class Mapper:
    def __init__(self, cfg, db, waves, assets, wavescap=None):
        self.cfg, self.db, self.waves, self.assets, self.wc = cfg, db, waves, assets, wavescap
        self.wc_labels: dict[str, dict] = {}
        self.wc_ts = 0.0
        self.info: dict[str, tuple[float, dict]] = {}      # address → (fetched at, {aliases, dapp})
        self.cache: dict[tuple, tuple[float, dict]] = {}   # (address, limit) → (made at, map)

    # ── names ──────────────────────────────────────────────
    async def wavescap_labels(self) -> dict[str, dict]:
        """Every contract WavesCap lists, with its dApp's name and description (refreshed every 6 h)."""
        if self.wc is None or time.time() - self.wc_ts < 6 * 3600:
            return self.wc_labels
        self.wc_ts = time.time()
        try:
            out = {}
            for d in await self.wc.dapps():
                contracts = d.get("contract_addresses") or {}
                if isinstance(contracts, str):          # some fields arrive as Python-literal strings
                    contracts = {a: {"name": n} for a, n in
                                 re.findall(r"'(3P[1-9A-HJ-NP-Za-km-z]{33})': \{.*?'name': '([^']*)'", contracts)}
                desc = re.sub(r"<[^>]+>", "", d.get("description") or "").strip()
                for addr, c in contracts.items():
                    out[addr] = {"name": (c or {}).get("name") or d.get("name"), "dapp": d.get("name"),
                                 "desc": desc[:220], "url": d.get("url")}
            self.wc_labels = out
        except Exception as e:
            log.info("WavesCap dApp names unavailable: %s", e)
        return self.wc_labels

    async def address_info(self, addr: str) -> dict:
        """Aliases and whether it runs a script (cached 6 h)."""
        hit = self.info.get(addr)
        if hit and time.time() - hit[0] < 6 * 3600:
            return hit[1]
        aliases, dapp = [], False
        try:
            aliases = [a.split(":", 2)[-1] for a in (await self.waves.get(f"/alias/by-address/{addr}") or [])]
            dapp = bool((await self.waves.script_info(addr)).get("script"))
        except Exception as e:
            log.info("lookup for %s failed: %s", addr, e)
        info = {"aliases": aliases, "dapp": dapp}
        self.info[addr] = (time.time(), info)
        if len(self.info) > 3000:
            self.info.pop(next(iter(self.info)))
        return info

    def generated_blocks(self, addresses: list[str]) -> dict[str, int]:
        """Blocks each address generated in the scanner's history (≈ the last 30 days)."""
        if not addresses:
            return {}
        q = f"SELECT generator, COUNT(*) FROM blocks WHERE generator IN ({','.join('?' * len(addresses))}) GROUP BY generator"
        return dict(self.db.conn.execute(q, addresses).fetchall())

    async def describe(self, addr: str, wc: dict, blocks: int) -> dict:
        info = await self.address_info(addr)
        watched = self.cfg.watched_addresses.get(addr)
        k, w = KNOWN.get(addr), wc.get(addr)
        name = (watched or {}).get("name") or (k or {}).get("name") or (w or {}).get("name")
        source = "your watch list" if watched else "built-in list" if k else "WavesCap" if w else None
        alias = info["aliases"][0] if info["aliases"] else None
        if not name and alias:
            name, source = alias, "alias"
        desc = []
        if k:
            desc.append(k["note"])
        if w:
            desc.append(f"{w['dapp']} (WavesCap): {w['desc']}" if w.get("desc") else f"Part of {w['dapp']} (WavesCap).")
        if blocks:
            desc.append(f"Waves node: generated {blocks:,} blocks in the last 30 days.")
        if len(info["aliases"]) > 1:
            desc.append("Aliases: " + ", ".join(info["aliases"][:6]) + ("…" if len(info["aliases"]) > 6 else ""))
        kind = "node" if blocks else "dapp" if info["dapp"] else "wallet"
        return {"address": addr, "name": name, "source": source, "kind": kind, "desc": " ".join(desc),
                "url": (w or {}).get("url")}

    def walk(self, addr, current, sc: dict, touch, h, R, depth=0) -> bool:
        """Follow a call's state changes; record every transfer / nested call addr took part in."""
        found = False
        for tr in sc.get("transfers") or []:
            to = R(tr.get("address") or tr.get("recipient"))
            if current == addr and to != addr:
                touch(to, "transfer", tr.get("asset"), tr.get("amount", 0), False, h); found = True
            elif to == addr and current != addr:
                touch(current, "transfer", tr.get("asset"), tr.get("amount", 0), True, h); found = True
        for inv in sc.get("invokes") or []:
            callee = R(inv.get("dApp"))
            fn = (inv.get("call") or {}).get("function", "")
            pays = inv.get("payment") or []
            if current == addr and callee != addr and not fn.endswith("READONLY"):
                touch(callee, "call", None, 0, None, h); found = True
                for p in pays:
                    touch(callee, "call", p.get("assetId"), p.get("amount", 0), False, h, count=False)
            elif callee == addr and current != addr:
                touch(current, "called", None, 0, None, h); found = True
                for p in pays:
                    touch(current, "called", p.get("assetId"), p.get("amount", 0), True, h, count=False)
            if depth < 8:
                found = self.walk(addr, callee, inv.get("stateChanges") or {}, touch, h, R, depth + 1) or found
        return found

    # ── the map ────────────────────────────────────────────
    async def build(self, query: str, limit: int = 400, max_nodes: int = 30) -> dict:
        query = query.strip()
        addr = await self.waves.resolve_alias(query if query.startswith("alias:") or ADDR_RE.match(query)
                                              else f"alias:W:{query}")
        if not addr or not ADDR_RE.match(addr):
            raise ValueError("Not a Waves address or alias")
        key = (addr, limit)
        hit = self.cache.get(key)
        if hit and time.time() - hit[0] < 60:
            return hit[1]

        res = await self.waves.get(f"/transactions/address/{addr}/limit/{limit}") or [[]]
        txs = res[0] if res and isinstance(res[0], list) else res
        edges: dict[str, dict] = defaultdict(lambda: {"n": 0, "kinds": Counter(), "in": Counter(), "out": Counter(),
                                                      "last": 0})

        def touch(other, kind, asset=None, amount=0, incoming=None, height=0, count=True):
            if not other or other == addr:
                return
            e = edges[other]
            if count:
                if other not in in_this_tx:          # n = transactions, not individual steps
                    in_this_tx.add(other)
                    e["n"] += 1
                e["kinds"][kind] += 1
            if amount and incoming is not None:
                e["in" if incoming else "out"][asset or WAVES] += amount
            e["last"] = max(e["last"], height or 0)

        aliases_to_resolve = set()
        for tx in txs:
            for f in ("recipient", "dApp"):
                if str(tx.get(f, "")).startswith("alias:"):
                    aliases_to_resolve.add(tx[f])
            for t in tx.get("transfers") or []:
                if str(t.get("recipient", "")).startswith("alias:"):
                    aliases_to_resolve.add(t["recipient"])
        resolved = dict(zip(aliases_to_resolve, await asyncio.gather(
            *(self.waves.resolve_alias(a) for a in aliases_to_resolve), return_exceptions=True)))
        R = lambda r: resolved.get(r, r) if not isinstance(resolved.get(r), Exception) else r

        in_this_tx: set[str] = set()
        for tx in txs:
            in_this_tx.clear()
            t, s, h = tx.get("type"), tx.get("sender"), tx.get("height", 0)
            if t == 4:
                rcp = R(tx.get("recipient"))
                if s == addr:
                    touch(rcp, "transfer", tx.get("assetId"), tx.get("amount", 0), False, h)
                else:
                    touch(s, "transfer", tx.get("assetId"), tx.get("amount", 0), True, h)
            elif t == 11:
                if s == addr:
                    for x in tx.get("transfers") or []:
                        touch(R(x.get("recipient")), "mass", tx.get("assetId"), x.get("amount", 0), False, h)
                else:
                    got = sum(x.get("amount", 0) for x in tx.get("transfers") or [] if R(x.get("recipient")) == addr)
                    touch(s, "mass", tx.get("assetId"), got, True, h)
            elif t == 16:
                dapp = R(tx.get("dApp"))
                pays = tx.get("payment") or []
                if s == addr:
                    touch(dapp, "call", None, 0, None, h)
                    for p in pays:
                        edges[dapp]["out"][p.get("assetId") or WAVES] += p.get("amount", 0)
                elif dapp == addr:
                    touch(s, "called", None, 0, None, h)
                    for p in pays:
                        edges[s]["in"][p.get("assetId") or WAVES] += p.get("amount", 0)
                # nested calls and transfers inside the call: who addr really dealt with
                found = self.walk(addr, dapp, tx.get("stateChanges") or {}, touch, h, R)
                if not found and addr not in (s, dapp):
                    touch(dapp, "via", None, 0, None, h)   # someone called dapp, which touched addr
            elif t == 8:
                rcp = R(tx.get("recipient"))
                if s == addr:
                    touch(rcp, "lease", None, tx.get("amount", 0), False, h)
                else:
                    touch(s, "lease", None, tx.get("amount", 0), True, h)
            elif t == 7:
                o1, o2 = (tx.get("order1") or {}), (tx.get("order2") or {})
                other = o2.get("sender") if o1.get("sender") == addr else o1.get("sender") if o2.get("sender") == addr else None
                touch(other or s, "trade", None, 0, None, h)
            elif t == 18:
                pl = tx.get("payload") or {}
                if pl.get("type") == "invocation":
                    touch(R(pl.get("dApp")), "call" if s == addr else "via", None, 0, None, h)
                elif pl.get("type") == "transfer":
                    rcp = R(pl.get("recipient"))
                    if s == addr:
                        touch(rcp, "transfer", pl.get("asset"), pl.get("amount", 0), False, h)
                    else:
                        touch(s, "transfer", pl.get("asset"), pl.get("amount", 0), True, h)

        top = sorted(edges.items(), key=lambda kv: (-kv[1]["n"], -kv[1]["last"]))[:max_nodes]
        wc = await self.wavescap_labels()
        blocks = self.generated_blocks([a for a, _ in top] + [addr])
        height = await self.waves.height()

        async def amounts(c: Counter) -> list[str]:
            items = sorted(c.items(), key=lambda kv: -kv[1])[:2]
            return [await self.assets.fmt(a if a != WAVES else None, v) for a, v in items if v]

        sem = asyncio.Semaphore(6)

        async def node(a, e):
            async with sem:
                d = await self.describe(a, wc, blocks.get(a, 0))
            d.update(n=e["n"], kinds={KIND_WORDS.get(k, k): v for k, v in e["kinds"].most_common()},
                     received=await amounts(e["in"]), sent=await amounts(e["out"]),
                     last_hours=round(max(height - e["last"], 0) / 60, 1) if e["last"] else None,
                     direction="both" if e["in"] and e["out"] else "in" if e["in"] else "out" if e["out"] else "none")
            return d

        nodes = await asyncio.gather(*(node(a, e) for a, e in top))
        center = await self.describe(addr, wc, blocks.get(addr, 0))
        try:
            center["balance"] = await self.assets.fmt(None, await self.waves.waves_balance(addr))
        except Exception:
            center["balance"] = None
        heights = [tx.get("height") for tx in txs if tx.get("height")]
        out = {"center": center, "nodes": nodes, "scanned": len(txs), "counterparties": len(edges),
               "span_hours": round((height - min(heights)) / 60, 1) if heights else None, "limit": limit}
        self.cache[key] = (time.time(), out)
        if len(self.cache) > 50:
            self.cache.pop(next(iter(self.cache)))
        return out
