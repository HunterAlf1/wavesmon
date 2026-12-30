"""Dashboard API + static page. Async handlers → run on the same thread as the collector,
so the single SQLite connection is never shared across threads."""
from __future__ import annotations

import base64
import hmac
import os
import re
import time
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel

from .monitors.contracts import diff_text

STATIC = Path(__file__).parent / "static"


def build_version() -> str:
    """Short git commit of the running code, so the dashboard shows which version is live."""
    import os
    import subprocess
    if os.environ.get("WAVESMON_VERSION"):   # set in Docker builds, which have no .git
        return os.environ["WAVESMON_VERSION"]
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=Path(__file__).parent,
                              capture_output=True, text=True, timeout=5).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


VERSION = build_version()
# Waves mainnet address: base58, 35 chars, starts with 3P
ADDR_RE = re.compile(r"\b3P[1-9A-HJ-NP-Za-km-z]{33}\b")
TOKEN_RE = re.compile(r"[1-9A-Za-z]{20,}")


class ResourceIn(BaseModel):
    url: str
    name: str = ""
    group: str = "Other"
    expect: str = ""
    kind: str = "http"


class AckIn(BaseModel):
    id: str
    sig: str = ""          # empty = take back the acknowledgement


class WatchIn(BaseModel):
    addresses: str                 # one or many, pasted in any format
    name: str = ""
    mode: str = "patterns"
    balance_alerts: bool = False


def make_app(cfg, db, waves=None, on_added=None, explainer=None, xtn=None, sites=None, on_stop=None,
             mapper=None, forks=None) -> FastAPI:
    app = FastAPI(title="Waves ecosystem monitor", docs_url=None, redoc_url=None)

    password = os.environ.get("DASHBOARD_PASSWORD", "")
    if password:
        @app.middleware("http")
        async def basic_auth(request: Request, call_next):
            """Browser password prompt for every page and API call (any user name)."""
            h = request.headers.get("authorization", "")
            ok = False
            if h.lower().startswith("basic "):
                try:
                    _, _, pw = base64.b64decode(h[6:]).decode().partition(":")
                    ok = hmac.compare_digest(pw, password)
                except Exception:
                    ok = False
            if not ok:
                return Response("Password required", status_code=401,
                                headers={"WWW-Authenticate": 'Basic realm="wavesmon"'})
            return await call_next(request)

    # A page on another site can point its own domain name at 127.0.0.1 (DNS rebinding) and then pass for
    # this dashboard. Requests must therefore name an address we expect. Added last, so it runs first.
    host = cfg.dashboard.get("host", "127.0.0.1")
    allowed = {"127.0.0.1", "localhost", "[::1]", *map(str.lower, cfg.dashboard.get("allowed_hosts", []))}
    if host not in ("0.0.0.0", "::"):
        allowed.add(f"[{host}]" if ":" in host else host.lower())

    @app.middleware("http")
    async def known_host(request: Request, call_next):
        name = re.sub(r":\d+$", "", request.headers.get("host", "").lower())
        if name not in allowed and "*" not in allowed:
            return Response("This address isn't in dashboard.allowed_hosts (config.toml)", status_code=403)
        return await call_next(request)

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/api/status")
    async def status():
        since = time.time() - 86400
        counts = {r[0]: r[1] for r in db.conn.execute(
            "SELECT severity, COUNT(*) FROM events WHERE ts>=? GROUP BY severity", (since,))}
        health = db.get("health_status", {}) or {}
        if health.get("waves"):
            health["waves"]["blocks_1h"] = change_over("waves_height", 3600)
        if health.get("unit0"):
            health["unit0"]["blocks_1h"] = change_over("unit0_height", 3600)
        if health.get("chain_contract"):
            health["chain_contract"]["blocks_1h"] = change_over("cc_height", 3600)
        return {
            "health": health,
            "scan": db.get("scan_status", {}),
            "active_conditions": db.get("active_conditions", []),
            "active_severity": db.get("active_severity", {}),
            "active_titles": db.get("active_titles", {}),
            "active_info": {k: [(db.get("active_titles", {}) or {}).get(k, k),
                                (db.get("active_severity", {}) or {}).get(k, "warning")]
                            for k in db.get("active_conditions", []) or []},
            "nodes": db.get("nodes_status", {}) or {},
            "last_rollback": db.get("last_rollback"),
            "events_24h": counts,
            "offline": last_offline(),
            "ages": data_ages(),
            "version": VERSION,
            "explorers": {"waves": cfg.endpoints["waves_explorer"],
                          "unit0": cfg.endpoints["unit0_explorer"]},
            "now": time.time(),
        }

    def last_offline():
        """The most recent time the monitor was off, if it ended within the last 7 days."""
        periods = db.get("offline_periods", []) or []
        if periods and periods[-1][1] > time.time() - 7 * 86400:
            return {"from": periods[-1][0], "to": periods[-1][1]}
        return None

    def data_ages():
        """Seconds since each collector last finished, so the page can flag a stalled one."""
        now = time.time()
        stamp = {
            "health": (db.get("health_status", {}) or {}).get("ts"),
            "sites": max([v.get("checked", 0) for v in (db.get("sites_status", {}) or {}).values()] or [0]) or None,
            "projects": ((db.get("protocols_status", []) or [{}])[0] or {}).get("checked"),
            "prices": (db.get("markets", {}) or {}).get("ts"),
            "xtn": (db.get("xtn_status", {}) or {}).get("checked"),
            "protocol": ((db.get("protocol_status", {}) or {}).get("rewards") or {}).get("checked"),
            "defi": (db.get("defi_status", {}) or {}).get("checked"),
            "unit0z": (db.get("unit0_status", {}) or {}).get("checked"),
            "scanner": (db.get("scan_status", {}) or {}).get("ts"),
        }
        return {k: (now - v if v else None) for k, v in stamp.items()}

    def change_over(metric: str, seconds: float):
        now_v = db.conn.execute("SELECT value FROM metrics WHERE name=? ORDER BY ts DESC LIMIT 1",
                                (metric,)).fetchone()
        then = db.conn.execute("SELECT value FROM metrics WHERE name=? AND ts>=? ORDER BY ts LIMIT 1",
                               (metric, time.time() - seconds)).fetchone()
        return (now_v[0] - then[0]) if now_v and then else None

    @app.get("/api/markets")
    async def markets():
        m = db.get("markets", {}) or {}
        since = time.time() - 86400
        for c in m.get("coins", []):
            pts = db.series(f"price:{c['symbol']}", since)
            step = max(1, len(pts) // 48)
            c["spark"] = [round(v, 10) for _, v in pts[::step]]
        return m

    @app.get("/api/protocol")
    async def protocol():
        st = dict(db.get("protocol_status", {}) or {})
        for k in ("releases_seen", "dao_seen", "dao_dests", "warned", "discover_ts", "versions_ts"):
            st.pop(k, None)
        st["nodes"] = db.get("nodes_status", {}) or {}
        feats = st.get("features") or {}
        h = (st.get("features_meta") or {}).get("height") or 0
        # only what's worth showing: votes in progress, approved, or activated in the last ~30 days
        st["features"] = sorted([f for f in feats.values() if f["status"] in ("VOTING", "APPROVED") or
                                 (f["status"] == "ACTIVATED" and (f.get("height") or 0) >= h - 43200)],
                                key=lambda f: -f["id"])
        from .known import label as _label
        for g in (st.get("generators") or {}).get("top", []):
            g["name"] = g.get("name") or _label(g["addr"], cfg)
        return st

    @app.get("/api/defi")
    async def defi():
        st = db.get("defi_status", {}) or {}
        return {**st, "pegs": (db.get("markets", {}) or {}).get("pegs", [])}

    @app.get("/api/unit0")
    async def unit0():
        return db.get("unit0_status", {}) or {}

    @app.get("/api/exchanges")
    async def exchanges():
        from .monitors.exchanges import EXCHANGES
        st = db.get("exchange_status", {}) or {}
        return {"symbols": cfg.raw.get("exchanges", {}).get("symbols", ["WAVES"]),
                "exchanges": [{"id": k, "name": EXCHANGES[k][1], "status": st.get(k, {})}
                              for k in EXCHANGES if k in st]}

    @app.get("/api/xtn")
    async def xtn_status():
        st = db.get("xtn_status", {}) or {}
        ops = [dict(r) for r in db.conn.execute(
            "SELECT * FROM buyback_ops WHERE ok=1 AND (waves_delta<0 OR xtn_burned>0 OR xtn_to_neutrino>0) "
            "ORDER BY ts DESC LIMIT 10")]
        return {"status": st, "ops": ops, "related": xtn.related() if xtn else [],
                "buyback_address": xtn.bb if xtn else None, "asset_id": xtn.asset if xtn else None}

    @app.get("/api/explain")
    async def explain(q: str = Query(..., min_length=1, max_length=300)):
        if explainer is None:
            raise HTTPException(503, "explainer unavailable")
        res = await explainer.explain(q)
        import json as _json
        from .known import label as _label
        addrs = set(re.findall(r"\[\[a:([^\]]+)\]\]", _json.dumps(res)))
        res["labels"] = {a: _label(a, cfg) for a in addrs if _label(a, cfg)}
        return res

    @app.get("/api/fork/{event_id}")
    async def fork_details(event_id: int):
        """Full comparison behind a fork / rollback event (worked out now for older events)."""
        row = db.conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
        if not row:
            raise HTTPException(404, "no such event")
        if forks is None:
            raise HTTPException(503, "fork reports unavailable")
        try:
            r = await forks.for_event(dict(row))
        except ValueError as e:
            raise HTTPException(400, str(e))
        except Exception as e:
            raise HTTPException(503, f"Couldn't check right now: {e}")
        r["explorer"] = cfg.endpoints["waves_explorer"]
        return r

    @app.get("/api/map")
    async def wallet_map(q: str = Query(..., min_length=3, max_length=120), limit: int = Query(400, ge=50, le=1000)):
        """Counterparties of an address (or alias) from its recent transactions, with names."""
        if mapper is None:
            raise HTTPException(503, "wallet map unavailable")
        try:
            return await mapper.build(q, limit)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.get("/api/spark")
    async def spark(names: str, hours: float = 6, points: int = 60):
        """Several small series at once, bucket-averaged, for the inline mini-charts."""
        out = {}
        since = time.time() - hours * 3600
        for name in names.split(",")[:20]:
            data = db.series(name.strip(), since)
            if len(data) > points:
                step = len(data) / points
                data = [(data[min(int((i + 1) * step) - 1, len(data) - 1)][0],
                         sum(v for _, v in data[int(i * step):int((i + 1) * step)] or [data[-1]])
                         / max(1, len(data[int(i * step):int((i + 1) * step)])))
                        for i in range(points)]
            out[name.strip()] = data
        return out

    @app.get("/api/series")
    async def series(name: str, hours: float = 24, points: int = 400):
        data = db.series(name, time.time() - hours * 3600)
        if len(data) > points:  # bucket-average downsampling
            step = len(data) / points
            out = []
            for i in range(points):
                chunk = data[int(i * step):int((i + 1) * step)] or [data[-1]]
                out.append((chunk[-1][0], sum(v for _, v in chunk) / len(chunk)))
            data = out
        return {"name": name, "points": data}

    @app.get("/api/events")
    async def events(limit: int = 200, severity: str | None = None,
                     category: str | None = None, hours: float = 168, group: bool = False):
        """group=1: the same title repeating is one line (its latest) with a count."""
        since = time.time() - hours * 3600
        if not group:
            return db.events(limit, severity or None, category or None, since)
        return group_repeats(db.events(5000, severity or None, category or None, since))[:limit]

    @app.get("/api/contracts")
    async def contracts():
        st = db.get("contracts_status", {}) or {}
        out = []
        for w in cfg.watch:
            versions = db.conn.execute("SELECT COUNT(*) FROM scripts WHERE address=?",
                                       (w["address"],)).fetchone()[0]
            out.append({**w, **st.get(w["address"], {}), "versions": versions})
        return out

    def same_origin(x_requested_with: str | None):
        # Browsers won't send a custom header cross-site without a CORS preflight we never
        # approve, so this stops other web pages from editing the list behind your back.
        if x_requested_with != "wavesmon":
            raise HTTPException(403, "missing X-Requested-With header")

    @app.post("/api/watch")
    async def add_watch(body: WatchIn, x_requested_with: str | None = Header(None)):
        same_origin(x_requested_with)
        if body.mode not in ("full", "patterns", "script"):
            raise HTTPException(400, "mode must be full, patterns or script")
        found = list(dict.fromkeys(ADDR_RE.findall(body.addresses)))
        rejected = [t for t in TOKEN_RE.findall(body.addresses)
                    if t not in found and not any(t in f for f in found)]
        existing = cfg.watched_addresses
        added, skipped = [], []
        for addr in found:
            if addr in existing:
                skipped.append({"address": addr, "reason": "already watched"})
                continue
            has_script = False
            if waves is not None:
                try:
                    v = await waves.get(f"/addresses/validate/{addr}")
                    if v is not None and not v.get("valid", True):
                        skipped.append({"address": addr, "reason": "not a valid Waves address"})
                        continue
                    has_script = bool((await waves.script_info(addr)).get("script"))
                except Exception:
                    pass  # node unreachable: accept on format alone
            name = body.name.strip() if body.name.strip() and len(found) == 1 else \
                f"{'dApp' if has_script else 'Address'} {addr[:6]}…{addr[-4:]}"
            cfg.add_watch(addr, name, body.mode, None, 10 if body.balance_alerts else None)
            db.add_event("info", "contracts", f"Added to watch list: {name}", addr, addr)
            added.append({"address": addr, "name": name, "dapp": has_script})
            if on_added:
                on_added(addr, None)
        return {"added": added, "skipped": skipped, "rejected": rejected}

    @app.delete("/api/watch/{address}")
    async def delete_watch(address: str, x_requested_with: str | None = Header(None)):
        same_origin(x_requested_with)
        name = cfg.name_of(address)
        if not cfg.remove_watch(address):
            raise HTTPException(404, "not in watch list")
        db.add_event("info", "contracts", f"Removed from watch list: {name}", address, address)
        return {"removed": address}

    # ── ecosystem sites & services ─────────────────────────
    def uptime(rid: int, seconds: float):
        return db.uptime(f"site_up:{rid}", seconds)

    # ── overview: one tile per chain / project / site ──────
    RANK = {"bad": 3, "warn": 2, "unknown": 1, "ok": 0}

    def worst(*states):
        return max(states, key=lambda x: RANK.get(x, 1))

    def site_view(r: dict, st: dict) -> tuple[str, str]:
        scfg = cfg.raw.get("sites", {})
        state = {"up": "ok", "slow": "warn", "down": "bad"}.get(st.get("state"), "unknown")
        if state == "bad":
            reason = f"Site down: {st.get('error') or 'no answer'}"
        elif state == "warn":
            reason = f"Site slow ({st.get('ms', 0):,} ms)"
        else:
            reason = ""
        for k, label, limit in (("ssl_days", "SSL certificate", scfg.get("ssl_warn_days", 14)),
                                ("domain_days", "Domain", scfg.get("domain_warn_days", 30))):
            d = st.get(k)
            if d is None or d >= limit:
                continue
            if k == "domain_days" and st.get("domain_grace"):
                # lapsed on paper but the site still answers: needs attention, isn't down
                state = worst(state, "warn")
                reason = reason or "Domain past its expiry date (site still works)"
                continue
            state = worst(state, "bad" if d < 3 else "warn")
            reason = reason or (f"{label} expired" if d < 0 else f"{label} expires in {d:.0f} days")
        if state == "ok" and st.get("last_failed"):
            reason = "Last check failed (one more and it counts as down)"
        return state, reason

    def tile(id_, name, group, state, reason, metric, panel, url=None, note=None):
        return {"id": id_, "name": name, "group": group, "state": state, "reason": reason, "note": note,
                "bars": db.hourly(metric, 24), "uptime_24h": db.uptime(metric, 86400),
                "uptime_7d": db.uptime(metric, 7 * 86400), "cov_24h": db.coverage(metric, 86400),
                "cov_7d": db.coverage(metric, 7 * 86400), "panel": panel, "url": url}

    @app.get("/api/overview")
    async def overview():
        health = db.get("health_status", {}) or {}
        active = set(db.get("active_conditions", []) or [])
        tiles = []

        w, nodes = health.get("waves") or {}, health.get("nodes") or []
        if not w:
            ws, wr = "unknown", "Waiting for the first check"
        elif not w.get("ok") or "waves:api" in active:
            ws, wr = "bad", "No new blocks" if not w.get("ok") else "All nodes unreachable"
        elif any(not n.get("ok") for n in nodes):
            bad = [n["node"] for n in nodes if not n.get("ok")]
            ws, wr = "warn", f"Node {', '.join(bad)} not OK"
        else:
            ws, wr = "ok", ""
        tiles.append(tile("chain:waves", "Waves L1", "Chains", ws, wr, "ok:waves", "health",
                          note=f"block {w['height']:,}" if w.get("height") else None))

        u, c = health.get("unit0") or {}, health.get("chain_contract") or {}
        if not u:
            us, ur = "unknown", "Waiting for the first check"
        elif not u.get("rpc_ok", True):
            us, ur = "bad", "RPC unreachable"
        elif not u.get("ok"):
            us, ur = "bad", "No new blocks"
        elif c.get("stopped"):
            us, ur = "bad", "Stop flag set on chain contract"
        elif c and not c.get("ok"):
            us, ur = "bad", "Blocks not registered on Waves"
        else:
            us, ur = "ok", ""
        tiles.append(tile("chain:unit0", "Unit Zero", "Chains", us, ur, "ok:unit0", "health",
                          note=f"block {u['height']:,}" if u.get("height") else None))

        resources = db.resources()
        sst = db.get("sites_status", {}) or {}
        by_name = {r["name"]: r for r in resources}
        used_sites = set()
        for p in db.get("protocols_status", []) or []:
            ps = {"ok": "ok", "restricted": "warn", "problem": "bad", "expected": "warn"}.get(p["state"], "unknown")
            bad_checks = [x for x in p["checks"] if x["state"] in ("problem", "restricted")] or                 [x for x in p["checks"] if x["state"] == "expected"]
            reason = ""
            if bad_checks:
                x = sorted(bad_checks, key=lambda x: x["state"] != "problem")[0]
                reason = x["label"] if x["type"] == "flag" else f"{x['label']}: {x.get('detail', '')}"
                if x["state"] == "expected":
                    reason = f"{reason} (on purpose)"
            r = by_name.get(p.get("site") or "")
            state = ps
            if r:
                used_sites.add(r["id"])
                ss, sr = site_view(r, sst.get(str(r["id"]), {}))
                state = worst(ps, ss)
                if RANK[ss] > RANK[ps] or (not reason and sr):
                    reason = sr
            tiles.append(tile(f"proj:{p['name']}", p["name"], "Projects", state, reason,
                              f"site_up:{r['id']}" if r else f"ok:proto:{p['name']}", "projects",
                              url=r["url"] if r else None))
            # only intentional states are off: known from the start
            if p["state"] == "expected" and state == "warn":
                tiles[-1]["expected"] = True

        for r in resources:
            if r["id"] in used_sites:
                continue
            ss, sr = site_view(r, sst.get(str(r["id"]), {}))
            tiles.append(tile(f"site:{r['id']}", r["name"], r["group"], ss, sr, f"site_up:{r['id']}",
                              "sites", url=r["url"]))

        cats = ("health", "unit0", "waves", "sites", "protocols")
        incidents = [dict(e) for e in db.conn.execute(
            f"SELECT id, ts, severity, category, title FROM events WHERE ts>=? AND severity IN "
            f"('critical','warning','resolved') AND category IN ({','.join('?' * len(cats))}) "
            f"ORDER BY id DESC LIMIT 60", (time.time() - 48 * 3600, *cats))]
        conds = ongoing()
        mark_known(tiles + conds)
        count = {k: sum(1 for t in tiles if t["state"] == k and not t.get("known")) for k in RANK}
        count["known"] = sum(1 for t in tiles if t.get("known"))
        return {"tiles": tiles, "incidents": group_repeats(incidents)[:12], "count": count,
                "attention": attention(tiles, conds), "upcoming": upcoming(), "ts": time.time()}

    # ── what needs attention: problem tiles + ongoing problems no tile shows ──
    ON_TILES = re.compile(r"^(site|slow|cert|domain|proto|cc|waves):|^unit0:(stall|rpc)$|^node:(?!outdated:)")
    COND_PANEL = {"ex": "exchanges", "peg": "defi", "xtn": "xtn", "unit0": "unit0z", "failed": "health", "attack": "events", "drain": "events"}

    def ongoing():
        """Ongoing problems as tile-like entries, so they can be marked as known the same way."""
        titles, sev = db.get("active_titles", {}) or {}, db.get("active_severity", {}) or {}
        since = db.get("active_since", {}) or {}
        return [{"id": f"cond:{k}", "name": titles.get(k, k), "reason": titles.get(k, k),
                 "state": "bad" if sev.get(k) == "critical" else "warn", "started": since.get(k),
                 "panel": COND_PANEL.get(k.split(":")[0], "protocol")}
                for k in db.get("active_conditions", []) or [] if not ON_TILES.match(k)]

    def attention(tiles, conds):
        rows = [{"id": t["id"], "state": t["state"], "sig": t["sig"], "known": t.get("known"), "panel": t["panel"],
                 "title": t["name"], "detail": t.get("reason") or "", "since": t["since"]}
                for t in tiles if t["state"] in ("bad", "warn")]
        rows += [{"id": c["id"], "state": c["state"], "sig": c["sig"], "known": c.get("known"), "panel": c["panel"],
                  "title": c["name"], "detail": "", "since": c["started"] or c["since"]} for c in conds]
        return sorted(rows, key=lambda r: (bool(r["known"]), -RANK[r["state"]], -r["since"]))

    # ── dates already known from the chain and from site certificates ──
    def upcoming():
        now, out = time.time(), []
        p = db.get("protocol_status", {}) or {}
        r, fm = p.get("rewards") or {}, p.get("features_meta") or {}

        def add(blocks, title, detail, panel="protocol"):     # Waves makes one block a minute
            if blocks is not None and blocks > 0:
                out.append({"ts": (r.get("checked") or now) + blocks * 60, "title": title, "detail": detail, "panel": panel})
        h, th = r.get("height") or 0, r.get("votingThreshold") or 0
        if r.get("in_vote"):
            pr, v = r.get("progress") or {}, r.get("votes") or {}
            passing = [k for k, x in (pr.get("sides") or {}).items() if x.get("will_pass")]
            side = passing[0] if passing else max(("increase", "decrease"), key=lambda k: v.get(k, 0))
            add(pr.get("blocks_left"), "Block reward vote ends",
                f"{'raise' if side == 'increase' else 'lower'}: {v.get(side, 0):,} of {th:,} votes needed"
                f"{', heading to pass' if passing else ', not on course to pass'}")
        elif r.get("votingIntervalStart"):
            add(r["votingIntervalStart"] - h, "Block reward vote opens", "generators vote to raise or lower it")
        for f in (p.get("features") or {}).values():
            if f.get("status") == "VOTING" and f.get("support") is not None and fm.get("nextCheck"):
                need = fm.get("votingThreshold") or 0
                ok = need and (f.get("projected") or 0) >= need
                add(fm["nextCheck"] - (fm.get("height") or h), f"Vote on #{f['id']} {f['name']}",
                    f"{f['support']:,} of {need:,} blocks needed, {'heading to pass' if ok else 'not on course to pass'}")
            elif f.get("status") == "APPROVED" and f.get("height"):
                add(f["height"] - h, f"#{f['id']} {f['name']} goes live", "approved by vote", "protocol")
        add(r.get("boost_left"), "×10 block reward boost ends", f"{r.get('boost_left') or 0:,} blocks left")
        sst = db.get("sites_status", {}) or {}
        seen = set()
        for site in db.resources():
            s = sst.get(str(site["id"]), {})
            for k, what in (("ssl_days", "certificate"), ("domain_days", "domain")):
                d = s.get(k)
                key = (k, s.get("domain") if k == "domain_days" and s.get("domain") else site["id"])
                if d is None or not 0 <= d <= 30 or key in seen:
                    continue
                seen.add(key)
                out.append({"ts": (s.get("checked") or now) + d * 86400, "title": f"{site['name']}: {what} expires",
                            "detail": "often renewed automatically" if k == "ssl_days" else "the owner has to renew it",
                            "panel": "sites"})
        return sorted(out, key=lambda x: x["ts"])

    # ── known issues: shown, but not counted as needing attention ──
    AUTO_KNOWN_HOURS = 24

    def signature(t) -> str:
        """What the problem is, without the numbers that change every check ("slow (6,731 ms)")."""
        return f"{t['state']}|" + re.sub(r"[\d,.]+", "#", t.get("reason") or "")

    def mark_known(tiles):
        """A tile's problem is 'known' when it's intentional (expected flag), you acknowledged this
        exact problem, or an amber problem has stayed the same for a day. It counts again as soon
        as the problem changes."""
        now = time.time()
        seen = db.get("tile_seen", {}) or {}
        acks = db.get("tile_acks", {}) or {}
        here = {t["id"] for t in tiles}
        for d in (seen, acks):                              # an ongoing problem that cleared
            for k in [k for k in d if k.startswith("cond:") and k not in here]:
                d.pop(k)
        for t in tiles:
            if t["state"] in ("ok", "unknown"):
                seen.pop(t["id"], None)
                acks.pop(t["id"], None)
                continue
            sig = signature(t)
            t["sig"] = sig
            if (seen.get(t["id"]) or {}).get("sig") != sig:
                seen[t["id"]] = {"sig": sig, "since": t.get("started") or now}
            if acks.get(t["id"]) not in (None, sig):
                acks.pop(t["id"])                       # the problem changed: acknowledgement lapses
            t["since"] = seen[t["id"]]["since"]
            if t.get("expected"):
                t["known"] = "expected"
            elif acks.get(t["id"]) == sig:
                t["known"] = "acknowledged"
            elif t["state"] == "warn" and now - t["since"] >= AUTO_KNOWN_HOURS * 3600:
                t["known"] = "unchanged"
        db.set("tile_seen", seen)
        db.set("tile_acks", acks)

    def group_repeats(rows):
        """Collapse the same title repeating (flapping site) into one line with a count."""
        out, by_title = [], {}
        for e in rows:                                  # newest first
            g = by_title.get(e["title"])
            if g:
                g["repeats"] += 1
                continue
            e["repeats"] = 1
            by_title[e["title"]] = e
            out.append(e)
        return out

    @app.post("/api/ack")
    async def ack(body: AckIn, x_requested_with: str | None = Header(None)):
        same_origin(x_requested_with)
        acks = db.get("tile_acks", {}) or {}
        if body.sig:
            acks[body.id] = body.sig
        else:
            acks.pop(body.id, None)
        db.set("tile_acks", acks)
        return {"ok": True}

    @app.get("/api/resources")
    async def resources():
        st = db.get("sites_status", {}) or {}
        since = time.time() - 86400
        out = []
        for r in db.resources():
            pts = db.series(f"site_ms:{r['id']}", since)
            step = max(1, len(pts) // 48)
            out.append({**r, **st.get(str(r["id"]), {"state": "pending"}),
                        "uptime_24h": uptime(r["id"], 86400), "uptime_7d": uptime(r["id"], 7 * 86400),
                        "cov_24h": db.coverage(f"site_up:{r['id']}", 86400),
                        "cov_7d": db.coverage(f"site_up:{r['id']}", 7 * 86400),
                        "bars": db.hourly(f"site_up:{r['id']}", 24), "spark": pts[::step]})
        return out

    @app.get("/api/protocols")
    async def protocols():
        return db.get("protocols_status", []) or []

    @app.post("/api/resources")
    async def add_resource(body: ResourceIn, x_requested_with: str | None = Header(None)):
        same_origin(x_requested_with)
        url = body.url.strip()
        if "://" not in url:
            url = "https://" + url
        if not re.match(r"^https?://[^\s/$.?#][^\s]*$", url):
            raise HTTPException(400, "That doesn't look like a web address")
        if body.kind not in ("http", "evm-rpc"):
            raise HTTPException(400, "kind must be http or evm-rpc")
        name = body.name.strip() or re.sub(r"^https?://(www\.)?", "", url).rstrip("/")
        rid = db.add_resource(name[:80], url, (body.group.strip() or "Other")[:40], body.kind,
                              body.expect.strip()[:100] or None)
        if rid is None:
            raise HTTPException(409, "That address is already being checked")
        db.add_event("info", "sites", f"Now checking: {name}", url, url)
        if sites:
            sites.trigger()
        return {"id": rid, "name": name, "url": url}

    @app.delete("/api/resources/{rid}")
    async def delete_resource(rid: int, x_requested_with: str | None = Header(None)):
        same_origin(x_requested_with)
        r = next((x for x in db.resources() if x["id"] == rid), None)
        if not r or not db.remove_resource(rid):
            raise HTTPException(404, "not in the list")
        db.add_event("info", "sites", f"Stopped checking: {r['name']}", r["url"], r["url"])
        return {"removed": rid}

    @app.post("/api/resources/check")
    async def check_now(x_requested_with: str | None = Header(None)):
        same_origin(x_requested_with)
        if sites:
            sites.trigger()
        return {"ok": True}

    @app.post("/api/stop")
    async def stop_monitor(x_requested_with: str | None = Header(None)):
        same_origin(x_requested_with)
        if on_stop is None:
            raise HTTPException(503, "can't stop from here")
        on_stop()
        return {"stopping": True}

    @app.get("/api/script_diff")
    async def script_diff(address: str = Query(...)):
        rows = db.conn.execute(
            "SELECT ts, hash, complexity, source FROM scripts WHERE address=? ORDER BY ts DESC LIMIT 2",
            (address,)).fetchall()
        if len(rows) < 2:
            return JSONResponse({"diff": None, "versions": len(rows),
                                 "source": rows[0]["source"] if rows else None})
        new, old = rows
        return {"diff": diff_text(old["source"], new["source"], context=3),
                "from": {"ts": old["ts"], "hash": old["hash"][:12], "complexity": old["complexity"]},
                "to": {"ts": new["ts"], "hash": new["hash"][:12], "complexity": new["complexity"]}}

    return app
