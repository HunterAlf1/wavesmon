"""SQLite storage. One connection, used from the asyncio thread only."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS metrics (ts REAL, name TEXT, value REAL);
CREATE INDEX IF NOT EXISTS metrics_name_ts ON metrics(name, ts);
CREATE TABLE IF NOT EXISTS blocks (
    height INTEGER PRIMARY KEY, id TEXT, ts REAL, generator TEXT,
    tx_count INTEGER, failed INTEGER
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, severity TEXT, category TEXT,
    title TEXT, body TEXT, ref TEXT, sent INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS activity (bucket INTEGER, kind TEXT, addr TEXT, n INTEGER,
    PRIMARY KEY (bucket, kind, addr));
CREATE TABLE IF NOT EXISTS scripts (
    address TEXT, ts REAL, hash TEXT, complexity INTEGER, source TEXT
);
CREATE INDEX IF NOT EXISTS scripts_addr ON scripts(address, ts);
CREATE TABLE IF NOT EXISTS assets (id TEXT PRIMARY KEY, name TEXT, decimals INTEGER, quantity REAL);
CREATE TABLE IF NOT EXISTS functions (dapp TEXT, fn TEXT, first_ts REAL, PRIMARY KEY (dapp, fn));
CREATE TABLE IF NOT EXISTS buyback_ops (id TEXT PRIMARY KEY, ts REAL, height INTEGER,
    caller TEXT, fn TEXT, waves_delta INTEGER, xtn_delta INTEGER, xtn_burned INTEGER, ok INTEGER);
CREATE TABLE IF NOT EXISTS xtn_contracts (addr TEXT PRIMARY KEY, n INTEGER, volume REAL,
    last_ts REAL, source TEXT);
CREATE TABLE IF NOT EXISTS resources (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, grp TEXT, kind TEXT, url TEXT UNIQUE,
    expect TEXT, ok_codes TEXT, slow_ms INTEGER, added_ts REAL
);
CREATE TABLE IF NOT EXISTS watch (
    address TEXT PRIMARY KEY, name TEXT, mode TEXT, pattern TEXT,
    balance_change_pct REAL, added_ts REAL
);
"""

# Schema changes for existing databases, applied in order once each (tracked in PRAGMA user_version).
MIGRATIONS: list[str] = [
    # 1: large-transfer baselines and Telegram alert state are gone
    """DROP TABLE IF EXISTS samples;
       DELETE FROM kv WHERE k IN ('arbitrage');
       DELETE FROM activity WHERE kind='send';""",
    # 2: buybacks send the XTN they buy to the Neutrino main contract instead of burning it
    "ALTER TABLE buyback_ops ADD COLUMN xtn_to_neutrino INTEGER;",
    # 3: what was found when a block didn't follow the stored one (fork / rollback reports)
    "CREATE TABLE IF NOT EXISTS forks (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, height INTEGER, "
    "verdict TEXT, report TEXT);",
    # 4: w8.io shut down: stop checking it, and point the links in recorded events at wavesexplorer.com
    """DELETE FROM metrics WHERE name IN (SELECT 'site_ms:' || id FROM resources WHERE url='https://w8.io/'
           UNION SELECT 'site_up:' || id FROM resources WHERE url='https://w8.io/');
       DELETE FROM resources WHERE url='https://w8.io/';
       UPDATE events SET body = replace(replace(replace(replace(body,
           'https://w8.io/tx/', 'https://wavesexplorer.com/tx/'),
           'https://w8.io/block/', 'https://wavesexplorer.com/blocks/'),
           'https://w8.io/alias:W:', 'https://wavesexplorer.com/aliases/'),
           'https://w8.io/3P', 'https://wavesexplorer.com/address/3P')
       WHERE body LIKE '%https://w8.io/%';""",
]


class DB:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.migrate()

    def migrate(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        for i, sql in enumerate(MIGRATIONS[version:], start=version + 1):
            self.conn.executescript(sql)
            self.conn.execute(f"PRAGMA user_version = {i}")

    # ── key/value state ────────────────────────────────────
    def get(self, k: str, default=None):
        row = self.conn.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(row["v"]) if row else default

    def set(self, k: str, v) -> None:
        self.conn.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (k, json.dumps(v)))

    # ── metrics ────────────────────────────────────────────
    def metric(self, name: str, value: float, ts: float | None = None) -> None:
        self.conn.execute("INSERT INTO metrics VALUES (?,?,?)", (ts or time.time(), name, value))

    def series(self, name: str, since: float) -> list[tuple[float, float]]:
        rows = self.conn.execute(
            "SELECT ts, value FROM metrics WHERE name=? AND ts>=? ORDER BY ts", (name, since)
        ).fetchall()
        return [(r[0], r[1]) for r in rows]

    def value_ago(self, name: str, seconds: float):
        """Latest value recorded at least `seconds` ago (None if history is shorter)."""
        row = self.conn.execute("SELECT value FROM metrics WHERE name=? AND ts<=? ORDER BY ts DESC LIMIT 1",
                                (name, time.time() - seconds)).fetchone()
        return row[0] if row else None

    def hourly(self, name: str, hours: int = 24) -> list[float | None]:
        """Average of a 0/1 series per hour, oldest first (None = no data that hour)."""
        now = time.time()
        start = now - hours * 3600
        sums = [[0.0, 0] for _ in range(hours)]
        for ts, v in self.conn.execute("SELECT ts, value FROM metrics WHERE name=? AND ts>=?", (name, start)):
            i = min(int((ts - start) // 3600), hours - 1)
            sums[i][0] += v
            sums[i][1] += 1
        return [round(a / n, 4) if n else None for a, n in sums]

    def uptime(self, name: str, seconds: float):
        """Share of checks that passed. Only covers time the monitor was running: see coverage()."""
        row = self.conn.execute("SELECT AVG(value), COUNT(*) FROM metrics WHERE name=? AND ts>=?",
                                (name, time.time() - seconds)).fetchone()
        return round(row[0] * 100, 2) if row[1] else None

    def coverage(self, name: str, seconds: float) -> float:
        """Fraction of the hours in the window that have at least one sample (0–1)."""
        hours = max(1, int(round(seconds / 3600)))
        start = time.time() - hours * 3600
        n = self.conn.execute("SELECT COUNT(DISTINCT CAST((ts - ?) / 3600 AS INTEGER)) FROM metrics "
                              "WHERE name=? AND ts>=?", (start, name, start)).fetchone()[0]
        return round(min(n, hours) / hours, 3)

    def latest(self, name: str):
        row = self.conn.execute("SELECT value FROM metrics WHERE name=? ORDER BY ts DESC LIMIT 1", (name,)).fetchone()
        return row[0] if row else None

    # ── events ─────────────────────────────────────────────
    def add_event(self, severity, category, title, body="", ref="") -> int:
        cur = self.conn.execute(
            "INSERT INTO events (ts,severity,category,title,body,ref) VALUES (?,?,?,?,?,?)",
            (time.time(), severity, category, title, body, ref),
        )
        return cur.lastrowid

    def mark_sent(self, event_id: int) -> None:
        self.conn.execute("UPDATE events SET sent=1 WHERE id=?", (event_id,))

    def events(self, limit=200, severity=None, category=None, since=0):
        q, a = "SELECT * FROM events WHERE ts>=?", [since]
        if severity:
            q += " AND severity=?"; a.append(severity)
        if category:
            q += " AND category=?"; a.append(category)
        q += " ORDER BY id DESC LIMIT ?"; a.append(limit)
        return [dict(r) for r in self.conn.execute(q, a).fetchall()]

    # ── watch list ─────────────────────────────────────────
    def watch_list(self) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM watch ORDER BY added_ts, rowid").fetchall()
        return [{k: v for k, v in dict(r).items() if v is not None} for r in rows]

    def add_watch(self, address, name, mode="patterns", pattern=None, balance_change_pct=None):
        self.conn.execute(
            "INSERT OR REPLACE INTO watch VALUES (?,?,?,?,?,?)",
            (address, name, mode, pattern, balance_change_pct, time.time()))

    def remove_watch(self, address) -> bool:
        cur = self.conn.execute("DELETE FROM watch WHERE address=?", (address,))
        # forget snapshots so a later re-add starts from a fresh baseline
        for prefix in ("data:", "bal:", "toolarge:"):
            self.conn.execute("DELETE FROM kv WHERE k=?", (prefix + address,))
        self.conn.execute("DELETE FROM scripts WHERE address=?", (address,))
        st = self.get("contracts_status", {}) or {}
        st.pop(address, None)
        self.set("contracts_status", st)
        return cur.rowcount > 0

    # ── ecosystem sites & services ─────────────────────────
    def resources(self) -> list[dict]:
        out = []
        for r in self.conn.execute("SELECT * FROM resources ORDER BY grp, id").fetchall():
            d = dict(r)
            d["group"] = d.pop("grp") or "Other"
            d["ok_codes"] = json.loads(d["ok_codes"]) if d["ok_codes"] else []
            out.append(d)
        return out

    def add_resource(self, name, url, group="Other", kind="http", expect=None, ok_codes=None,
                     slow_ms=None) -> int | None:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO resources (name,grp,kind,url,expect,ok_codes,slow_ms,added_ts) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (name, group, kind, url, expect or None, json.dumps(ok_codes) if ok_codes else None,
             slow_ms, time.time()))
        return cur.lastrowid if cur.rowcount else None

    def remove_resource(self, rid: int) -> bool:
        cur = self.conn.execute("DELETE FROM resources WHERE id=?", (rid,))
        self.conn.execute("DELETE FROM metrics WHERE name IN (?,?)", (f"site_ms:{rid}", f"site_up:{rid}"))
        st = self.get("sites_status", {}) or {}
        st.pop(str(rid), None)
        self.set("sites_status", st)
        return cur.rowcount > 0

    # ── retention ──────────────────────────────────────────
    def prune(self, days: int) -> None:
        cut = time.time() - days * 86400
        c = self.conn
        c.execute("DELETE FROM metrics WHERE ts<?", (cut,))
        c.execute("DELETE FROM events WHERE ts<?", (time.time() - max(days, 90) * 86400,))  # keep ≥ 90 days
        c.execute("DELETE FROM activity WHERE bucket<?", (int(cut // 600),))
        c.execute("DELETE FROM blocks WHERE ts<?", (cut,))
