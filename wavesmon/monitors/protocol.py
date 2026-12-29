"""Waves protocol: block reward & votes, WAVES supply, feature votes, generator concentration,
where the DAO treasury's money goes, the whole node network (versions, which nodes agree),
node software releases."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import Counter

import httpx

from ..alerts import esc, link
from ..explorer import address_url, tx_url
from ..clients import JsonApi, WavesNode
from ..known import KNOWN, label

log = logging.getLogger("protocol")
XTN_FEATURES = {19, 20, 21}          # the XTN monitor already alerts on these
BOOST_FEATURE, BOOST_BLOCKS = 23, 300_000


def version_tuple(v: str | None) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v or "")[:4])


class ProtocolMonitor:
    def __init__(self, cfg, db, alerter, waves: WavesNode, github: JsonApi | None = None):
        self.cfg, self.db, self.alert, self.waves, self.gh = cfg, db, alerter, waves, github
        p = cfg.raw.get("protocol", {})
        self.p = p
        self.poll = p.get("poll_seconds", 60)
        self.wx = cfg.endpoints["waves_explorer"]
        # one client per node with no failover, so each answer really comes from that node
        self.nodes = list(cfg.waves_nodes)
        self.clients = {u: WavesNode([u], timeout=15) for u in self.nodes}
        self.node_fail: dict[str, int] = {}
        self.st = db.get("protocol_status", {}) or {}
        self.names: dict[str, str | None] = db.get("addr_names", {}) or {}
        self.warn_pct = p.get("vote_warn_pct", 80)

    async def name_of(self, addr: str | None) -> str | None:
        """A readable name: watch list / built-in list, else the address's first alias."""
        if not addr:
            return None
        n = label(addr, self.cfg) or (KNOWN.get(addr) or {}).get("name")
        if n:
            return n
        if addr not in self.names:
            try:
                aliases = await self.waves.get(f"/alias/by-address/{addr}") or []
                self.names[addr] = aliases[0].split(":", 2)[-1] if aliases else None
            except Exception:
                return None
            self.db.set("addr_names", self.names)
        return self.names[addr]

    def warn_once(self, key: str, severity: str, title: str, body: str):
        """An alert that is sent once (e.g. once per voting period), not repeated while it holds."""
        warned = self.st.setdefault("warned", [])
        if key in warned:
            return
        warned.append(key)
        del warned[:-200]
        self.alert.emit(severity, "protocol", title, body, key=key)

    def save(self):
        self.db.set("protocol_status", self.st)

    async def run(self):
        tick = 0
        while True:
            jobs = [("rewards", self.check_rewards, 1), ("nodes", self.check_nodes, 1),
                    ("features", self.check_features, max(1, int(p_or(self.p, "features_every_s", 600) / self.poll))),
                    ("generators", self.check_generators, max(1, int(p_or(self.p, "generators_every_s", 600) / self.poll))),
                    ("dao", self.check_dao, max(1, int(p_or(self.p, "dao_every_s", 600) / self.poll))),
                    ("network", self.check_network, max(1, int(p_or(self.p, "network_every_s", 600) / self.poll))),
                    ("releases", self.check_releases, max(1, int(p_or(self.p, "releases_every_s", 10800) / self.poll)))]
            for name, fn, every in jobs:
                if tick % every == 0:
                    try:
                        await fn()
                    except Exception:
                        log.exception("%s check failed", name)
            self.save()
            tick += 1
            await asyncio.sleep(self.poll)

    # ── block reward, votes, total supply ──────────────────
    async def check_rewards(self):
        rw = await self.waves.get("/blockchain/rewards")
        if not rw:
            return
        hdr = await self.waves.last_header() or {}
        now = time.time()
        h, total, cur = rw["height"], rw.get("totalWavesAmount"), rw.get("currentReward", 0)
        prev = self.st.get("rewards") or {}
        # supply must grow by exactly the block rewards (fees just move WAVES around)
        if total is not None:
            self.db.metric("waves_total_supply", total / 1e8, now)
            ph, pt = prev.get("height"), prev.get("totalWavesAmount")
            if ph and pt is not None and h > ph:
                per_block = max(cur, prev.get("currentReward", 0))
                expected = (h - ph) * per_block
                extra = (total - pt) - expected
                tol = max(1e8, expected * self.p.get("supply_tolerance_pct", 2) / 100)
                if extra > tol:
                    self.alert.emit("critical", "protocol", f"WAVES supply grew {extra / 1e8:,.2f} more than block rewards",
                                    f"Total WAVES went {pt / 1e8:,.2f} → {total / 1e8:,.2f} between blocks {ph} and {h}; "
                                    f"rewards account for only {expected / 1e8:,.2f}. New WAVES appeared from somewhere else.",
                                    key=f"supply:{h}")
        if prev.get("currentReward") and cur != prev["currentReward"]:
            self.alert.emit("warning", "protocol", f"Block reward changed: {prev['currentReward'] / 1e8:g} → {cur / 1e8:g} WAVES",
                            f"At block {h}.", key=f"reward-change:{h}")
        votes = rw.get("votes") or {}
        th = rw.get("votingThreshold") or 0
        in_vote = h >= rw.get("votingIntervalStart", 1e18)
        step = (rw.get("minIncrement") or 50_000_000) / 1e8
        for side, word in (("increase", "rise"), ("decrease", "fall")):
            self.alert.condition(
                f"reward:vote:{side}", bool(in_vote and th and votes.get(side, 0) >= th), "warning", "protocol",
                f"Block reward vote passed: reward will {word} by {step:g} WAVES",
                f"{votes.get(side, 0):,} of {th:,} needed votes to {side}; it changes at block {rw.get('nextCheck')}.",
                resolved_title=f"Block reward {side} vote period ended")
        progress = self.reward_vote_progress(rw, h, step)
        boost = (self.st.get("features") or {}).get(str(BOOST_FEATURE)) or {}
        boost_left = None
        if boost.get("status") == "ACTIVATED" and boost.get("height"):
            boost_left = max(0, boost["height"] + self.p.get("boost_blocks", BOOST_BLOCKS) - h)
        self.st["rewards"] = {
            "height": h, "totalWavesAmount": total, "currentReward": cur, "votes": votes,
            "votingThreshold": th, "votingInterval": rw.get("votingInterval"), "in_vote": in_vote,
            "votingIntervalStart": rw.get("votingIntervalStart"), "nextCheck": rw.get("nextCheck"),
            "term": rw.get("term"), "minIncrement": rw.get("minIncrement"),
            "dao": rw.get("daoAddress"), "xtn": rw.get("xtnBuybackAddress"),
            "shares": hdr.get("rewardShares") or {}, "generator": hdr.get("generator"),
            "boost_left": boost_left, "supply_24h": self.change_over("waves_total_supply", 86400),
            "progress": progress,
            "checked": now}
        dao = rw.get("daoAddress")
        if dao:
            try:
                bal = await self.waves.waves_balance(dao) / 1e8
                self.db.metric("dao_balance", bal, now)
                self.st["rewards"].update(dao_balance=bal, dao_change_24h=self.change_over("dao_balance", 86400))
            except Exception as e:
                log.info("DAO balance unavailable: %s", e)

    def reward_vote_progress(self, rw: dict, h: int, step: float) -> dict | None:
        """Votes so far, where they're heading if the pace holds, and a warning at warn_pct of the votes needed."""
        start, end, th = rw.get("votingIntervalStart"), rw.get("nextCheck"), rw.get("votingThreshold") or 0
        if not (start and end and th) or h < start:
            return None
        total = end - start + 1
        done = max(1, min(h, end) - start + 1)
        votes = rw.get("votes") or {}
        out = {"blocks_left": max(0, end - h), "end": end, "sides": {}}
        for side, word in (("increase", "rise"), ("decrease", "fall")):
            v = votes.get(side, 0)
            proj = round(v * total / done)
            out["sides"][side] = {"votes": v, "pct": v / th * 100, "projected": proj, "will_pass": proj >= th}
            if v >= th * self.warn_pct / 100 and v < th:
                self.warn_once(f"reward-near:{side}:{end}", "warning",
                               f"Block reward vote near passing: {v / th * 100:.0f}% of the votes to {side}",
                               f"{v:,} of {th:,} votes needed for the reward to {word} by {step:g} WAVES, "
                               f"{max(0, end - h):,} blocks (~{max(0, end - h) / 60:.0f} h) before the period ends "
                               f"at block {end:,}.")
        return out

    def change_over(self, metric: str, seconds: float):
        then = self.db.value_ago(metric, seconds)
        now_v = self.db.latest(metric)
        return (now_v - then) if then is not None and now_v is not None else None

    # ── feature votes (all of them) ────────────────────────
    async def check_features(self):
        act = await self.waves.get("/activation/status")
        if not act:
            return
        prev = self.st.get("features") or {}
        first = not prev
        cur = {}
        for f in act.get("features", []):
            fid, status = f.get("id"), f.get("blockchainStatus", "UNDEFINED")
            cur[str(fid)] = {"id": fid, "name": f.get("description", f"Feature {fid}"), "status": status,
                             "height": f.get("activationHeight"), "support": f.get("supportingBlocks"),
                             "node": f.get("nodeStatus")}
            old = (prev.get(str(fid)) or {}).get("status")
            if first or fid in XTN_FEATURES or old == status:
                continue
            name = esc(cur[str(fid)]["name"])
            if status == "VOTING" and old in (None, "UNDEFINED"):
                title, body = f"Feature #{fid} vote started: {cur[str(fid)]['name']}", \
                    f"Generators are voting on <b>{name}</b>. It needs {act.get('votingThreshold', '?'):,} of " \
                    f"{act.get('votingInterval', '?'):,} blocks in one voting period."
            elif status == "APPROVED":
                title, body = f"Feature #{fid} approved: {cur[str(fid)]['name']}", \
                    f"<b>{name}</b> passed the vote and activates at block {f.get('activationHeight', '?')}. " \
                    "Node operators must run a version that supports it."
            elif status == "ACTIVATED":
                title, body = f"Feature #{fid} activated: {cur[str(fid)]['name']}", f"<b>{name}</b> is now live."
            else:
                title, body = f"Feature #{fid} ({cur[str(fid)]['name']}): {old} → {status}", ""
            self.alert.emit("warning", "protocol", title, body, key=f"feature:{fid}:{status}")
        h, nxt = act.get("height") or 0, act.get("nextCheck")
        interval, th = act.get("votingInterval") or 0, act.get("votingThreshold") or 0
        if nxt and interval and th:
            done = max(1, min(h, nxt) - (nxt - interval))
            for f in cur.values():
                if f["status"] != "VOTING" or f.get("support") is None:
                    continue
                v = f["support"]
                f["pct"] = v / th * 100
                f["projected"] = round(v * interval / done)
                if v >= th * self.warn_pct / 100 and v < th:
                    self.warn_once(f"feature-near:{f['id']}:{nxt}", "warning",
                                   f"Feature #{f['id']} vote near passing: {f['pct']:.0f}% ({f['name']})",
                                   f"<b>{esc(f['name'])}</b> has {v:,} of {th:,} supporting blocks needed; the voting "
                                   f"period ends at block {nxt:,} (~{max(0, nxt - h) / 60:.0f} h). If it passes it is "
                                   "approved, then activates after the next period.")
        self.st["features"] = cur
        self.st["features_meta"] = {"height": h, "votingInterval": interval,
                                    "votingThreshold": th, "nextCheck": nxt}

    # ── generator concentration ────────────────────────────
    async def check_generators(self):
        since = time.time() - 86400
        rows = self.db.conn.execute(
            "SELECT generator, COUNT(*) n FROM blocks WHERE ts>=? AND generator IS NOT NULL "
            "GROUP BY generator ORDER BY n DESC", (since,)).fetchall()
        total = sum(r["n"] for r in rows)
        if total < self.p.get("generators_min_blocks", 100):
            self.st["generators"] = {"total": total, "top": [], "count": len(rows)}
            return
        top = [{"addr": r["generator"], "blocks": r["n"], "share": r["n"] / total * 100,
                "name": await self.name_of(r["generator"])} for r in rows[:10]]
        lim = self.p.get("generator_share_alert_pct", 40)
        lead = top[0]
        lead_link = link(address_url(self.wx, lead['addr']), lead["name"] or lead["addr"])
        self.alert.condition(
            "gen:concentration", lead["share"] >= lim, "warning", "protocol",
            f"One generator made {lead['share']:.0f}% of Waves blocks in 24 h",
            f"{lead_link} produced {lead['blocks']} of {total} "
            f"blocks (alert level {lim}%). A few generators with most of the generating balance can steer the chain.",
            resolved_title="Waves block production spread out again")
        # A big generator that wasn't producing blocks before (needs a few days of history)
        history_days = (time.time() - (self.db.get("first_scan_ts") or time.time())) / 86400
        if history_days >= self.p.get("new_generator_history_days", 3):
            for g in top:
                if g["share"] < self.p.get("new_generator_share_pct", 5):
                    break
                seen = self.db.conn.execute("SELECT 1 FROM blocks WHERE generator=? AND ts<? LIMIT 1",
                                            (g["addr"], since)).fetchone()
                if not seen:
                    g_link = link(address_url(self.wx, g['addr']), g["addr"])
                    self.alert.emit("warning", "protocol", f"New large generator: {g['share']:.0f}% of blocks",
                                    f"{g_link} produced {g['blocks']} blocks in 24 h "
                                    "and none before that. Someone just started generating with a big balance.",
                                    key=f"newgen:{g['addr']}")
        self.st["generators"] = {"total": total, "top": top, "count": len(rows)}

    # ── several nodes must agree ───────────────────────────
    def client(self, u: str) -> WavesNode:
        if u not in self.clients:
            self.clients[u] = WavesNode([u], timeout=6)
        return self.clients[u]

    async def check_nodes(self):
        """Your configured nodes, plus publicly answering nodes found among their peers, must all be on
        the same chain. The majority shows which side is right when two disagree."""
        found = [u for u in (self.st.get("discovered") or []) if u not in self.nodes]
        urls = self.nodes + found[:self.p.get("max_discovered_nodes", 30)]

        async def height(u):
            try:
                r = await self.client(u).get("/blocks/height", retries=1)
                self.node_fail[u] = 0
                return r["height"]
            except Exception:
                self.node_fail[u] = self.node_fail.get(u, 0) + 1
                return None
        heights = dict(zip(urls, await asyncio.gather(*(height(u) for u in urls))))
        alive = {u: h for u, h in heights.items() if h}
        info = {u: {"height": h, "ok": h is not None, "mine": u in self.nodes} for u, h in heights.items()}
        # unreachable / lagging nodes of your own are reported by the health monitor; here we check
        # that the nodes agree on the chain itself
        agree, at, majority = None, None, None
        mine_alive = [u for u in self.nodes if u in alive]
        if mine_alive and len(alive) >= 2:
            at = min(alive[u] for u in mine_alive) - 1
            cmp = [u for u, h in alive.items() if h >= at]

            async def block_id(u):
                try:
                    return (await self.client(u).get(f"/blocks/headers/at/{at}", retries=1) or {}).get("id")
                except Exception:
                    return None
            ids = {u: i for u, i in zip(cmp, await asyncio.gather(*(block_id(u) for u in cmp))) if i}
            for u, i in ids.items():
                info[u]["id"] = i
            counts = Counter(ids.values())
            if counts:
                top_id, top_n = counts.most_common(1)[0]
                clear = top_n > len(ids) / 2
                majority = {"id": top_id if clear else None, "n": top_n, "of": len(ids)}
                for u, i in ids.items():
                    info[u]["agrees"] = (i == top_id) if clear else None
            mine_ids = {u: ids[u] for u in self.nodes if u in ids}
            agree = len(set(mine_ids.values())) <= 1
            if len(mine_ids) >= 2:
                def side(u):
                    if not majority or majority["id"] is None:
                        return ""
                    return " (with the majority)" if ids[u] == majority["id"] else " <b>(minority: wrong chain)</b>"
                self.alert.condition(
                    "nodes:disagree", not agree, "critical", "nodes", f"Waves nodes disagree on block {at}",
                    "<br>".join(f"{esc(u)}: <code>{esc(i[:16])}…</code>{side(u)}" for u, i in mine_ids.items()) +
                    (f"\n{majority['n']} of {majority['of']} nodes checked are on the same block."
                     if majority and majority["id"] else
                     "\nNo clear majority among the nodes checked.") +
                    " Different blocks at the same height mean a fork, or a node on a wrong chain.",
                    resolved_title=f"Waves nodes agree again (block {at})")
            # many nodes on different blocks = the network itself is split
            if len(ids) >= self.p.get("split_min_nodes", 5):
                share = (majority or {}).get("n", 0) / len(ids) * 100
                self.alert.condition(
                    "network:split", share < self.p.get("split_alert_pct", 80), "critical", "nodes",
                    f"Waves network split: only {share:.0f}% of nodes on the same block",
                    f"At block {at}, {len(ids)} nodes answered with {len(counts)} different blocks "
                    f"(largest group: {(majority or {}).get('n', 0)}). A real fork may be going on.",
                    resolved_title="Waves nodes back on one chain")
        # node software versions of your own nodes (every ~30 min)
        versions = {u: v for u, v in (self.st.get("node_versions") or {}).items() if u in self.nodes}
        if time.time() - (self.st.get("versions_ts") or 0) > self.p.get("versions_every_s", 1800):
            for u in mine_alive:
                try:
                    v = await self.client(u).get("/node/version", retries=1)
                    versions[u] = (v or {}).get("version")
                except Exception:
                    pass
            self.st["versions_ts"] = time.time()
        for u in info:
            info[u]["version"] = versions.get(u)
        self.st["node_versions"] = versions
        self.st["nodes"] = {"list": info, "agree": agree, "at": at, "majority": majority, "checked": time.time()}
        # the dashboard's health table shows this next to the chains
        self.db.set("nodes_status", self.st["nodes"])

    # ── the whole network: every connected node, and which ones answer publicly ──
    async def check_network(self):
        peers: dict[str, str | None] = {}           # ip -> version
        for u in self.nodes:
            try:
                res = await self.client(u).get("/peers/connected", retries=1) or {}
            except Exception:
                continue
            for pr in res.get("peers", []):
                ip = str(pr.get("address", "")).strip("/").rsplit(":", 1)[0]
                if ip:
                    peers[ip] = pr.get("applicationVersion") or peers.get(ip)
        if not peers:
            return
        versions = Counter(v or "?" for v in peers.values())
        latest = ((self.st.get("releases") or {}).get("wavesplatform/Waves") or {}).get("tag")
        lt = version_tuple(latest) if latest else None
        updated = sum(n for v, n in versions.items() if lt and version_tuple(v) >= lt)
        self.st["network"] = {"peers": len(peers), "versions": dict(versions.most_common()),
                              "latest": latest, "updated": updated if lt else None,
                              "discovered": len(self.st.get("discovered") or []), "checked": time.time()}
        if self.p.get("discover_nodes", True) and \
                time.time() - (self.st.get("discover_ts") or 0) > self.p.get("discover_every_s", 21600):
            self.st["discover_ts"] = time.time()
            self.st["discovered"] = await self.discover(list(peers))
            self.st["network"]["discovered"] = len(self.st["discovered"])

    async def discover(self, ips: list[str]) -> list[str]:
        """Peers that answer on the standard public API port, on the same chain height as ours."""
        ours = (self.st.get("rewards") or {}).get("height") or 0
        sem = asyncio.Semaphore(30)
        found = []
        async with httpx.AsyncClient(timeout=3) as http:
            async def probe(ip):
                url = f"http://{ip}:{self.p.get('node_api_port', 6869)}"
                async with sem:
                    try:
                        r = await http.get(url + "/blocks/height")
                        h = r.json().get("height") if r.status_code == 200 else None
                    except Exception:
                        return
                if h and (not ours or abs(h - ours) <= 20):
                    found.append(url)
            await asyncio.gather(*(probe(ip) for ip in ips))
        log.info("found %d publicly answering Waves nodes among %d peers", len(found), len(ips))
        return sorted(found)[:self.p.get("max_discovered_nodes", 30)]

    # ── where the DAO treasury's money goes ────────────────
    async def check_dao(self):
        dao = (self.st.get("rewards") or {}).get("dao")
        if not dao:
            return
        res = await self.waves.get(f"/transactions/address/{dao}/limit/{self.p.get('dao_tx_limit', 100)}") or [[]]
        seen = self.st.setdefault("dao_seen", [])
        seen_set = set(seen)
        dests = self.st.setdefault("dao_dests", {})       # address -> first seen
        first = not dests
        for tx in reversed(res[0] if res else []):
            if tx.get("id") in seen_set or tx.get("applicationStatus", "succeeded") != "succeeded":
                continue
            seen.append(tx["id"]); seen_set.add(tx["id"])
            outs: list[tuple] = []

            def walk(sc, dapp):
                for tr in (sc or {}).get("transfers", []):
                    if dapp == dao:
                        outs.append((tr.get("address"), tr.get("amount", 0), tr.get("asset")))
                for inv in (sc or {}).get("invokes", []):
                    if dapp == dao:
                        for pm in inv.get("payment") or []:
                            outs.append((inv.get("dApp"), pm.get("amount", 0), pm.get("assetId")))
                    walk(inv.get("stateChanges"), inv.get("dApp"))
            walk(tx.get("stateChanges"), tx.get("dApp"))
            if tx.get("type") == 4 and tx.get("sender") == dao:
                outs.append((tx.get("recipient"), tx.get("amount", 0), tx.get("assetId")))
            ts = (tx.get("timestamp") or time.time() * 1000) / 1000
            for addr, amount, asset in outs:
                if not addr:
                    continue
                if asset is None:
                    self.db.metric(f"dao_out:{addr}", amount / 1e8, ts)
                if addr not in dests:
                    dests[addr] = time.time()
                    if not first:
                        name = await self.name_of(addr)
                        self.alert.emit("warning", "protocol", "Waves DAO treasury pays a new address",
                                        f"{link(address_url(self.wx, addr), name or addr)} received "
                                        f"{amount / 1e8:,.4f} {'WAVES' if asset is None else 'of ' + esc(asset[:10]) + '…'} "
                                        f"from the DAO treasury ({link(tx_url(self.wx, tx['id']), 'transaction')}). "
                                        "Until now its money only went to the usual addresses.",
                                        key=f"dao:newdest:{addr}")
        del seen[:-1000]
        since = time.time() - 86400
        flows = []
        for addr, first_ts in dests.items():
            row = self.db.conn.execute("SELECT COALESCE(SUM(value),0), COUNT(*), MAX(ts) FROM metrics WHERE name=? AND ts>=?",
                                       (f"dao_out:{addr}", since)).fetchone()
            last = self.db.conn.execute("SELECT MAX(ts) FROM metrics WHERE name=?", (f"dao_out:{addr}",)).fetchone()[0]
            flows.append({"addr": addr, "name": await self.name_of(addr), "waves_24h": row[0], "payments_24h": row[1],
                          "last": last, "first_seen": first_ts})
        flows.sort(key=lambda f: -(f["waves_24h"] or 0))
        self.st["dao_flows"] = {"list": flows, "checked": time.time()}

    # ── new node / consensus-client releases on GitHub ─────
    async def check_releases(self):
        if self.gh is None:
            return
        seen = self.st.get("releases_seen") or {}
        latest = self.st.get("releases") or {}
        for repo in self.p.get("release_repos", ["wavesplatform/Waves", "UnitsNetwork/consensus-client"]):
            try:
                rels = await self.gh.get(f"/repos/{repo}/releases", params={"per_page": 5}) or []
            except Exception as e:
                log.info("releases for %s unavailable: %s", repo, e)
                continue
            rels = [r for r in rels if not r.get("draft") and not r.get("prerelease")]
            if not rels:
                continue
            known = set(seen.get(repo, []))
            first = repo not in seen
            for r in reversed(rels):
                tag = r.get("tag_name")
                if not tag or tag in known:
                    continue
                known.add(tag)
                if first:
                    continue
                mandatory = "mandatory" in (r.get("body") or "").lower()
                self.alert.emit("critical" if mandatory else "warning", "nodes",
                                f"New {repo.split('/')[-1]} release {tag}" + (" — MANDATORY" if mandatory else ""),
                                f"{esc((r.get('body') or '').strip()[:500])}\n" + link(r.get("html_url", ""), "Release notes"),
                                key=f"release:{repo}:{tag}")
            seen[repo] = sorted(known)
            r0 = rels[0]
            latest[repo] = {"tag": r0.get("tag_name"), "published": r0.get("published_at"), "url": r0.get("html_url"),
                            "mandatory": "mandatory" in (r0.get("body") or "").lower()}
        self.st["releases_seen"], self.st["releases"] = seen, latest
        # a node still running an older version than a mandatory Waves release
        w = latest.get("wavesplatform/Waves")
        if w and w.get("mandatory"):
            for u, v in (self.st.get("node_versions") or {}).items():
                old = bool(v) and version_tuple(v) < version_tuple(w["tag"])
                self.alert.condition(f"node:outdated:{u}", old, "warning", "nodes",
                                     f"Waves node {u} runs {v}; mandatory {w['tag']} is out",
                                     "Nodes on old versions may follow the wrong chain.",
                                     resolved_title=f"Waves node {u} updated")


def p_or(d: dict, k: str, default):
    return d.get(k, default)
