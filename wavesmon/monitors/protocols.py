"""On-chain "is it actually working" checks per project (Vires, PepeBridge, Puzzle, WX, PowerDAO…).

Three kinds of check, set up in config.toml under [[protocols]]:
  activity — someone successfully called the contract recently (node history)
  failures — most recent calls to the contract are failing (counted by the block scanner)
  flag     — a switch in the contract's data (pause / shutdown) — shown, and an event when it flips
"""
from __future__ import annotations

import asyncio
import logging
import time

from ..alerts import esc, link
from ..explorer import address_url

log = logging.getLogger("protocols")
BUCKET = 600   # must match the scanner's activity buckets


def short(addr: str) -> str:
    return f"{addr[:6]}…{addr[-4:]}"


def fmt_hours(h: float) -> str:
    return f"{h * 60:.0f} min" if h < 1 else f"{h:.0f} h" if h < 48 else f"{h / 24:.0f} days"


class ProtocolMonitor:
    def __init__(self, cfg, db, alerter, waves):
        self.cfg, self.db, self.alert, self.waves = cfg, db, alerter, waves
        p = cfg.raw.get("protocol_checks", {})
        self.interval = p.get("interval_seconds", 300)
        self.fail_window = p.get("failure_window_minutes", 60)
        self.fail_min_calls = p.get("failure_min_calls", 5)
        self.fail_pct = p.get("failure_pct", 50)
        self.protocols = cfg.raw.get("protocols", [])
        self.wx = cfg.endpoints["waves_explorer"]

    async def run(self):
        while True:
            try:
                await self.check_all()
            except Exception:
                log.exception("protocol checks failed")
            await asyncio.sleep(self.interval)

    async def check_all(self):
        out = []
        for p in self.protocols:
            checks = []
            for i, c in enumerate(p.get("checks", [])):
                key = f"proto:{p['name']}:{i}"
                try:
                    res = await getattr(self, "check_" + c["type"])(p, c, key)
                except Exception as e:
                    log.warning("%s check %s failed: %s", p["name"], c, e)
                    res = {"state": "unknown", "detail": f"Couldn't check: {str(e)[:120]}"}
                checks.append({"type": c["type"], "label": c.get("label") or self.default_label(c),
                               "address": c.get("address"), **res})
            states = [c["state"] for c in checks]
            state = "problem" if "problem" in states else "restricted" if "restricted" in states else \
                "expected" if "expected" in states else "ok" if "ok" in states else "unknown"
            self.db.metric(f"ok:proto:{p['name']}", 0 if state == "problem" else 1)
            out.append({"name": p["name"], "site": p.get("site"), "note": p.get("note"),
                        "state": state, "checks": checks, "checked": time.time()})
        self.db.set("protocols_status", out)

    @staticmethod
    def default_label(c: dict) -> str:
        return {"activity": "Recent use", "failures": "Failed calls",
                "flag": c.get("key", "flag")}.get(c["type"], c["type"])

    # ── activity: last successful call to the contract ─────
    async def last_success(self, addr: str) -> tuple[float | None, float | None]:
        """(age in hours of the latest successful dApp call addr took part in, age of the oldest tx
        looked at). The node lists a call in addr's history whether addr was called directly or
        through another contract (e.g. WX Swap via an aggregator), so both count; plain transfers
        into addr don't, so spam can't make an abandoned contract look alive."""
        res = await self.waves.get(f"/transactions/address/{addr}/limit/100") or [[]]
        txs = res[0] if res and isinstance(res[0], list) else res
        now = time.time()
        for tx in txs:
            if tx.get("type") in (16, 18) and tx.get("applicationStatus", "succeeded") == "succeeded":
                # The signed timestamp can lag by up to 2 h (bots sign early): use its block's time.
                ts = tx["timestamp"] / 1000
                if tx.get("height"):
                    hdr = await self.waves.get(f"/blocks/headers/at/{tx['height']}") or {}
                    ts = hdr.get("timestamp", ts * 1000) / 1000
                return max(now - ts, 0) / 3600, None
        oldest = (now - txs[-1]["timestamp"] / 1000) / 3600 if txs else None
        return None, oldest

    async def check_activity(self, p: dict, c: dict, key: str) -> dict:
        addr, limit = c["address"], c.get("max_idle_hours", 24)
        age, oldest = await self.last_success(addr)
        idle = age is None or age > limit
        if age is not None:
            detail = f"last successful use {fmt_hours(age)} ago (limit {fmt_hours(limit)})"
        elif oldest is not None:
            detail = f"no successful contract call in its last 100 transactions (≥ {fmt_hours(oldest)})"
        else:
            detail = "no transactions at all"
        self.alert.condition(
            key, idle, "warning", "protocols", f"{p['name']}: no one has used it for a while",
            f"{link(address_url(self.wx, addr), short(addr))}: {esc(detail)}. Users may be unable to use it, "
            "or it may simply be quiet — check the site.",
            resolved_title=f"{p['name']}: in use again")
        return {"state": "problem" if idle else "ok", "detail": detail, "age_hours": age}

    # ── failures: share of failed calls in the last hour (from the scanner) ──
    async def check_failures(self, p: dict, c: dict, key: str) -> dict:
        addr = c["address"]
        since = int(time.time() // BUCKET) - max(1, self.fail_window * 60 // BUCKET)
        q = "SELECT COALESCE(SUM(n),0) FROM activity WHERE kind=? AND addr=? AND bucket>=?"
        total = self.db.conn.execute(q, ("invoke", addr, since)).fetchone()[0]
        failed = self.db.conn.execute(q, ("invoke_failed", addr, since)).fetchone()[0]
        pct = failed / total * 100 if total else 0
        bad = total >= c.get("min_calls", self.fail_min_calls) and pct >= c.get("max_failed_pct", self.fail_pct)
        detail = (f"{failed} of {total} calls failed in the last {self.fail_window} min" if total
                  else f"no calls in the last {self.fail_window} min")
        self.alert.condition(
            key, bad, "warning", "protocols", f"{p['name']}: most calls are failing",
            f"{link(address_url(self.wx, addr), short(addr))}: {esc(detail)} ({pct:.0f} %).",
            resolved_title=f"{p['name']}: calls succeeding again")
        return {"state": "problem" if bad else "ok", "detail": detail, "failed": failed, "total": total}

    # ── flag: a pause / shutdown switch in contract data ───
    async def check_flag(self, p: dict, c: dict, key: str) -> dict:
        addr, k = c["address"], c["key"]
        entries = await self.waves.data(addr, keys=[k])
        value = entries[0]["value"] if entries else c.get("default")
        normal = c.get("ok", False)
        label = c.get("label") or k
        seen = self.db.get("proto_flags", {}) or {}
        sk = f"{addr}:{k}"
        if sk in seen and seen[sk] != value:
            back = value == normal
            alarm = bool(c.get("alarm"))
            self.alert.emit("info" if back and not alarm else "warning" if back or not alarm else "critical",
                            "security" if alarm else "protocols",
                            f"{p['name']}: {label}" if alarm and not back else
                            f"{p['name']}: {label} {'back to normal' if back else 'changed'}",
                            f"{link(address_url(self.wx, addr), short(addr))}: <code>{esc(k)}</code> "
                            f"{esc(seen[sk])} → {esc(value)}", key=f"flag:{sk}:{value}", ref=addr)
        seen[sk] = value
        self.db.set("proto_flags", seen)
        off = value != normal
        return {"state": ("expected" if c.get("expected") else "restricted") if off else "ok", "value": value,
                "detail": f"{k} = {value}" + (f" (normal: {normal})" if off else "")}
