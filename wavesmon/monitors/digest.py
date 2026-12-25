"""Daily summary in the dashboard feed, and an optional "still alive" ping to a heartbeat URL.
(Downtime notices come from note_downtime() in __main__.)"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import datetime, timedelta, timezone

import httpx

from ..alerts import esc

log = logging.getLogger("digest")


def fmt_dur(s: float) -> str:
    h, m = divmod(int(s // 60), 60)
    return f"{h} h {m} min" if h else f"{m} min"


class Digest:
    def __init__(self, cfg, db, alerter):
        self.cfg, self.db, self.alert = cfg, db, alerter
        d = cfg.raw.get("digest", {})
        self.d = d
        self.tz = timezone(timedelta(hours=d.get("utc_offset_hours", 3)))
        self.heartbeat_url = os.environ.get("HEARTBEAT_URL", d.get("heartbeat_url", ""))

    def check_downtime(self):
        """Run once at start: was the monitor off for a while?"""
        last = self.db.get("last_alive")
        if last and time.time() - last >= self.d.get("downtime_alert_minutes", 10) * 60:
            start = datetime.fromtimestamp(last, self.tz).strftime("%d %b %H:%M")
            self.alert.emit("warning", "system", f"Monitor was offline for {fmt_dur(time.time() - last)}",
                            f"No checks ran from {start} until now. The block scanner catches up on the blocks it "
                            "missed; prices, node checks and Unit Zero for that time are not recovered.",
                            key="downtime")
        self.db.set("last_alive", time.time())

    async def run(self):
        last_ping = 0.0
        async with httpx.AsyncClient(timeout=15) as http:
            while True:
                now = time.time()
                self.db.set("last_alive", now)
                if self.heartbeat_url and now - last_ping >= self.d.get("heartbeat_seconds", 300):
                    try:
                        await http.get(self.heartbeat_url)
                    except Exception as e:
                        log.info("heartbeat ping failed: %s", e)
                    last_ping = now
                local = datetime.fromtimestamp(now, self.tz)
                day = local.strftime("%Y-%m-%d")
                due = self.d.get("enabled", True) and local.hour == self.d.get("hour", 9) and self.db.get("digest_day") != day
                if due or (self.d.get("send_on_start") and not self.db.get("digest_sent_once")):
                    try:
                        self.send()
                    except Exception:
                        log.exception("digest failed")
                    self.db.set("digest_day", day)
                    self.db.set("digest_sent_once", True)
                await asyncio.sleep(60)

    def send(self):
        title, body = self.build()
        self.alert.emit("info", "system", title, body, key=f"digest:{time.time():.0f}", force=True)

    def build(self) -> tuple[str, str]:
        db = self.db
        lines = []
        h = db.get("health_status", {}) or {}
        w, u, c = h.get("waves") or {}, h.get("unit0") or {}, h.get("chain_contract") or {}
        ok = lambda x: "✅" if x.get("ok") else "❌"
        num = lambda v: f"{v:,}" if isinstance(v, (int, float)) else "—"
        lines.append(f"<b>Chains</b>  Waves {ok(w)} {num(w.get('height'))} · Unit Zero {ok(u)} "
                     f"{num(u.get('height'))} · registration {ok(c)}" if w and u else "<b>Chains</b>  no data yet")
        n = db.get("nodes_status") or {}
        if n.get("agree") is not None:
            lines.append(f"Nodes: {'agree' if n['agree'] else '⚠️ DISAGREE'} at block {n.get('at')}")
        p = db.get("protocol_status", {}) or {}
        r = p.get("rewards") or {}
        if r:
            v = r.get("votes") or {}
            lines.append(f"<b>Block reward</b> {r.get('currentReward', 0) / 1e8:g} WAVES · votes ↑{v.get('increase', 0):,} "
                         f"↓{v.get('decrease', 0):,} of {r.get('votingThreshold', 0):,} · supply "
                         f"{(r.get('totalWavesAmount') or 0) / 1e8:,.0f} WAVES")
        voting = [f for f in (p.get("features") or {}).values() if f.get("status") in ("VOTING", "APPROVED")]
        if voting:
            lines.append("<b>Feature votes</b> " + "; ".join(
                f"#{f['id']} {esc(f['name'])}: {f['status'].lower()}" + (f" ({f['support']:,} blocks)" if f.get("support") else "")
                for f in voting))
        g = (p.get("generators") or {}).get("top") or []
        if g:
            lines.append(f"<b>Generators</b> top share {g[0]['share']:.0f}% · {(p.get('generators') or {}).get('count')} active in 24 h")
        m = db.get("markets", {}) or {}
        px = [f"{x['symbol']} {self.money(x['usd'])}" + (f" ({x['change_24h']:+.1f}%)" if x.get("change_24h") is not None else "")
              for x in m.get("coins", []) if x.get("usd") and x.get("tile", True)]
        if px:
            lines.append("<b>Prices</b> " + " · ".join(px))
        dfi = db.get("defi_status", {}) or {}
        ch = dfi.get("chains") or {}
        if ch:
            lines.append("<b>TVL</b> " + " · ".join(
                f"{k} ${v['tvl']:,.0f}" + (f" ({v['chg_24h']:+.0f}%)" if v.get("chg_24h") is not None else "") for k, v in ch.items()))
        x = db.get("xtn_status", {}) or {}
        if x:
            lines.append(f"<b>XTN buyback</b> {esc(x.get('state_text', '—'))} · {x.get('ops_24h', 0)} buybacks, "
                         f"{x.get('waves_spent_24h') or 0:,.0f} WAVES in 24 h")
        since = time.time() - 86400
        cnt = {r[0]: r[1] for r in db.conn.execute(
            "SELECT severity, COUNT(*) FROM events WHERE ts>=? GROUP BY severity", (since,))}
        lines.append(f"<b>Last 24 h</b> {cnt.get('critical', 0)} critical · {cnt.get('warning', 0)} warnings · "
                     f"{cnt.get('info', 0)} info")
        top = db.conn.execute("SELECT title FROM events WHERE ts>=? AND severity IN ('critical','warning') "
                              "AND title NOT LIKE 'Daily summary%' ORDER BY severity='critical' DESC, id DESC LIMIT 6",
                              (since,)).fetchall()
        lines += [f"• {esc(t[0])}" for t in top]
        titles = db.get("active_titles", {}) or {}
        active = [titles.get(k, k) for k in db.get("active_conditions", []) or []]
        if active:
            lines.append("<b>Still ongoing</b> " + "; ".join(esc(t) for t in active[:6]))
        day = datetime.now(self.tz).strftime("%d %b")
        return f"Daily summary, {day}", "\n".join(lines)

    @staticmethod
    def money(v):
        return f"${v:,.2f}" if v >= 1 else f"${v:.4g}"
