"""Watched contracts: script versions (with readable diffs), data-storage diffs, balances."""
from __future__ import annotations

import asyncio
import difflib
import hashlib
import logging
import time

from ..alerts import esc, link
from ..explorer import address_url, tx_url

log = logging.getLogger("contracts")


def script_hash(script: str | None) -> str:
    return hashlib.sha256((script or "").encode()).hexdigest() if script else "none"


def diff_text(old: str, new: str, context: int = 2) -> str:
    return "\n".join(difflib.unified_diff(
        (old or "").splitlines(), (new or "").splitlines(),
        fromfile="previous", tofile="current", lineterm="", n=context))


def fmt_val(v) -> str:
    s = str(v)
    return s if len(s) <= 80 else s[:77] + "…"


class ContractMonitor:
    def __init__(self, cfg, db, alerter, waves):
        self.cfg, self.db, self.alert, self.waves = cfg, db, alerter, waves
        self.poll = cfg.contracts.get("poll_seconds", 120)
        self.pattern = cfg.contracts.get("default_key_pattern", ".*")
        self.max_keys = cfg.contracts.get("max_keys", 5000)
        self.pending: dict[str, str | None] = {}   # address -> tx id that triggered a re-check
        self.wake = asyncio.Event()
        self.last_check: dict[str, float] = {}
        self.wx = cfg.endpoints["waves_explorer"]

    def trigger(self, address: str, txid: str | None = None):
        """Called by the scanner when a tx touches a watched contract."""
        self.pending[address] = txid or self.pending.get(address)
        self.wake.set()

    async def run(self):
        while True:
            for w in self.cfg.watch:
                await self.safe_check(w)
            deadline = time.monotonic() + self.poll
            while time.monotonic() < deadline:
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=deadline - time.monotonic())
                except asyncio.TimeoutError:
                    break
                self.wake.clear()
                await asyncio.sleep(3)  # let the change settle / batch several txs
                for addr in list(self.pending):
                    w = self.cfg.watched_addresses.get(addr)
                    if w and time.time() - self.last_check.get(addr, 0) >= 20:
                        await self.safe_check(w)

    async def safe_check(self, w):
        txid = self.pending.pop(w["address"], None)
        try:
            await self.check(w, txid)
        except Exception:
            log.exception("contract check failed for %s", w["name"])
        self.last_check[w["address"]] = time.time()

    async def check(self, w: dict, txid: str | None = None):
        await self.check_script(w, txid)
        if w.get("mode", "patterns") in ("full", "patterns"):
            await self.check_data(w, txid)
        if w.get("balance_change_pct"):
            await self.check_balance(w)
        if w["address"] not in self.cfg.watched_addresses:
            return  # deleted from the dashboard while we were checking
        summary = self.db.get("contracts_status", {}) or {}
        summary.setdefault(w["address"], {})["checked"] = time.time()
        self.db.set("contracts_status", summary)

    def _status(self, addr: str, **kw):
        if addr not in self.cfg.watched_addresses:
            return
        summary = self.db.get("contracts_status", {}) or {}
        summary.setdefault(addr, {}).update(kw)
        self.db.set("contracts_status", summary)

    # ── script ─────────────────────────────────────────────
    async def check_script(self, w: dict, txid: str | None):
        addr, name = w["address"], w["name"]
        info = await self.waves.script_info(addr)
        script = info.get("script")
        h = script_hash(script)
        complexity = info.get("complexity", 0)
        prev = self.db.conn.execute(
            "SELECT hash, complexity, source FROM scripts WHERE address=? ORDER BY ts DESC LIMIT 1",
            (addr,)).fetchone()
        if prev and prev["hash"] == h:
            self._status(addr, script_hash=h[:12], complexity=complexity)
            return
        source = (await self.waves.decompile(script)) if script else ""
        source = source or (script or "")
        self.db.conn.execute("INSERT INTO scripts VALUES (?,?,?,?,?)",
                             (addr, time.time(), h, complexity, source))
        self._status(addr, script_hash=h[:12], complexity=complexity, script_changed=time.time())
        if prev is None:
            self.db.add_event("info", "contracts", f"Baseline recorded: {name} script",
                              f"hash {h[:12]}, complexity {complexity}", addr)
            return
        d = diff_text(prev["source"], source)
        added = sum(1 for l in d.splitlines() if l.startswith("+") and not l.startswith("+++"))
        removed = sum(1 for l in d.splitlines() if l.startswith("-") and not l.startswith("---"))
        preview = "\n".join(d.splitlines()[2:22])
        what = "removed" if not script else "changed"
        body = (f"{link(address_url(self.wx, addr), name)}\n"
                f"Complexity {prev['complexity']} → {complexity} · +{added} / −{removed} lines\n"
                + (f"{link(tx_url(self.wx, txid), 'SetScript transaction')}\n" if txid else "")
                + (f"<pre>{esc(preview)}</pre>" if preview else "")
                + "\nFull diff on the dashboard.")
        self.alert.emit("critical", "contracts", f"Contract script {what}: {name}", body,
                        key=f"script:{addr}:{h}", ref=addr)

    # ── data storage ───────────────────────────────────────
    async def check_data(self, w: dict, txid: str | None):
        addr, name = w["address"], w["name"]
        full = w.get("mode") == "full"
        pattern = None if full else w.get("pattern", self.pattern)
        entries = await self.waves.data(addr, matches=pattern)
        if len(entries) > self.max_keys:
            if not self.db.get(f"toolarge:{addr}"):
                self.db.add_event("info", "contracts", f"{name}: {len(entries)} keys — data diff skipped",
                                  "Narrow the key pattern for this contract in config.toml.", addr)
                self.db.set(f"toolarge:{addr}", True)
            return
        snap = {e["key"]: [e.get("type"), e.get("value")] for e in entries}
        self._status(addr, keys=len(snap))
        prev = self.db.get(f"data:{addr}")
        self.db.set(f"data:{addr}", snap)
        if prev is None:
            return
        added = [k for k in snap if k not in prev]
        removed = [k for k in prev if k not in snap]
        changed = [k for k in snap if k in prev and snap[k] != prev[k]]
        if not (added or removed or changed):
            return
        lines = []
        for k in changed:
            lines.append(f"~ {k}: {fmt_val(prev[k][1])} → {fmt_val(snap[k][1])}")
        for k in added:
            lines.append(f"+ {k} = {fmt_val(snap[k][1])}")
        for k in removed:
            lines.append(f"− {k} (was {fmt_val(prev[k][1])})")
        shown = "\n".join(lines[:15]) + (f"\n… and {len(lines) - 15} more" if len(lines) > 15 else "")
        body = (f"{link(address_url(self.wx, addr), name)} — "
                f"{len(changed)} changed, {len(added)} added, {len(removed)} removed\n"
                + (f"{link(tx_url(self.wx, txid), 'Triggering transaction')}\n" if txid else "")
                + f"<pre>{esc(shown)}</pre>")
        self.alert.emit("warning", "contracts", f"Contract settings changed: {name}", body,
                        key=f"data:{addr}:{hashlib.sha256(shown.encode()).hexdigest()[:16]}", ref=addr)

    # ── balances ───────────────────────────────────────────
    async def check_balance(self, w: dict):
        addr, name, pct = w["address"], w["name"], w["balance_change_pct"]
        assets = ["WAVES"] + [a for a in self.cfg.tracked_assets if a != "WAVES"]
        prev = self.db.get(f"bal:{addr}", {}) or {}
        cur = {}
        for a in assets:
            cur[a] = await (self.waves.waves_balance(addr) if a == "WAVES"
                            else self.waves.asset_balance(addr, a))
        self.db.set(f"bal:{addr}", cur)
        for a, v in cur.items():
            p = prev.get(a)
            if p and abs(v - p) / p * 100 >= pct:
                label = "WAVES" if a == "WAVES" else (self.db.conn.execute(
                    "SELECT name FROM assets WHERE id=?", (a,)).fetchone() or [a[:8]])[0]
                self.alert.emit("warning", "contracts",
                                f"{name}: {label} balance {'+' if v > p else '−'}{abs(v - p) / p:.0%}",
                                f"{link(address_url(self.wx, addr), name)} balance changed "
                                f"by ≥{pct}% since the last check.",
                                key=f"bal:{addr}:{a}:{v}", ref=addr)
