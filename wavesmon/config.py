"""Loads config.toml + environment (.env) into a plain dict-like object."""
from __future__ import annotations

import os
import tomllib
from pathlib import Path


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


class Config:
    def __init__(self, path: str | os.PathLike = "config.toml"):
        path = Path(path)
        _load_dotenv(path.parent / ".env")
        with open(path, "rb") as f:
            self.raw = tomllib.load(f)
        r = self.raw
        self.endpoints = r["endpoints"]
        self.storage = r.get("storage", {})
        self.dashboard = r.get("dashboard", {})
        self.alerts = r.get("alerts", {})
        self.health = r.get("health", {})
        self.scanner = r.get("scanner", {})
        # Tokens whose script / supply / balance changes matter (older configs: [thresholds] keys)
        self.tracked_assets: list[str] = list(r.get("assets", {}).get("tracked")
                                              or r.get("thresholds", {}).keys())
        self.contracts = r.get("contracts", {})
        # The live watch list lives in the database (editable from the dashboard).
        # Entries in config.toml are added once; deleting one in the UI keeps it deleted.
        self.seed_watch: list[dict] = self.contracts.get("watch", [])
        self._db = None
        self._watch_cache = None
        # Allow endpoint overrides from env (handy for tests / private nodes)
        for key in ("waves_node", "unit0_rpc"):
            env = os.environ.get(key.upper())
            if env:
                self.endpoints[key] = env
        # Waves nodes: the first one is used for everything, the rest are fallbacks and
        # are compared with it, so one broken node can't look like a chain outage.
        env_nodes = os.environ.get("WAVES_NODES")
        if env_nodes:
            nodes = [n.strip() for n in env_nodes.split(",") if n.strip()]
        elif os.environ.get("WAVES_NODE"):
            nodes = [os.environ["WAVES_NODE"]]
        else:
            nodes = self.endpoints.get("waves_nodes") or [self.endpoints["waves_node"]]
        extra = os.environ.get("EXTRA_WAVES_NODES")
        nodes = list(nodes) + ([x.strip() for x in extra.split(",") if x.strip()] if extra else
                               list(self.endpoints.get("extra_waves_nodes", [])))
        self.waves_nodes: list[str] = list(dict.fromkeys(n.rstrip("/") for n in nodes))
        db = os.environ.get("DB_PATH")
        if db:
            self.storage["db_path"] = db

    def attach_db(self, db) -> None:
        self._db = db
        seen = set(db.get("watch_seen", []) or [])
        current = {w["address"] for w in db.watch_list()}
        for w in self.seed_watch:
            if w["address"] not in seen and w["address"] not in current:   # never overwrite your own entry
                db.add_watch(w["address"], w.get("name") or w["address"], w.get("mode", "patterns"),
                             w.get("pattern"), w.get("balance_change_pct"))
            seen.add(w["address"])
        db.set("watch_seen", sorted(seen))
        # Same for sites: config.toml is the starting list, the dashboard edits it from then on.
        seen = set(db.get("resources_seen", []) or [])
        for r in self.raw.get("resources", []):
            if r["url"] not in seen:
                db.add_resource(r.get("name") or r["url"], r["url"], r.get("group", "Other"),
                                r.get("kind", "http"), r.get("expect"), r.get("ok_codes"), r.get("slow_ms"))
                seen.add(r["url"])
        db.set("resources_seen", sorted(seen))

    @property
    def watch(self) -> list[dict]:
        if self._db is None:
            return list(self.seed_watch)
        if self._watch_cache is None:  # cached: the scanner asks for this on every transaction
            self._watch_cache = self._db.watch_list()
        return self._watch_cache

    def add_watch(self, *args, **kw) -> None:
        self._db.add_watch(*args, **kw)
        self._watch_cache = None

    def remove_watch(self, address: str) -> bool:
        self._watch_cache = None
        return self._db.remove_watch(address)

    @property
    def watched_addresses(self) -> dict[str, dict]:
        return {w["address"]: w for w in self.watch}

    def name_of(self, address: str) -> str:
        w = self.watched_addresses.get(address)
        return w["name"] if w else address
