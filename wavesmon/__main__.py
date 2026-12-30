"""Entry point:  python -m wavesmon [config.toml]"""
from __future__ import annotations

import asyncio
import logging
import sys
import time

import uvicorn

import os

from .alerts import Alerter
from .assets import AssetCache
from .clients import CoinGecko, EvmRpc, JsonApi, WavesCap, WavesNode
from .explain import Explainer
from .mapper import Mapper
from .forks import ForkInspector
from .config import Config
from .db import DB
from .monitors.attacks import AttackMonitor
from .monitors.contracts import ContractMonitor
from .monitors.defi import DefiMonitor
from .monitors.digest import Digest
from .monitors.exchanges import ExchangeMonitor
from .monitors.protocol import ProtocolMonitor as ChainProtocolMonitor
from .monitors.unit0 import Unit0Monitor
from .monitors.health import HealthMonitor
from .monitors.markets import MarketMonitor
from .monitors.xtn import XtnMonitor
from .monitors.protocols import ProtocolMonitor
from .monitors.scanner import ChainScanner
from .monitors.sites import SiteMonitor
from .web import make_app


HEARTBEAT_SECONDS = 30
GAP_SECONDS = 600   # silent for longer than this → the monitor was off


async def housekeeping(db, days):
    while True:
        try:
            db.prune(days)
        except Exception:
            logging.exception("prune failed")
        await asyncio.sleep(3600)


async def heartbeat(db):
    """Remember that the monitor is running, so the next start can tell how long it was off."""
    while True:
        db.set("heartbeat", time.time())
        await asyncio.sleep(HEARTBEAT_SECONDS)


def note_downtime(db, alerter) -> None:
    """If the monitor was off, record the gap and drop problems we can no longer vouch for."""
    last, now = db.get("heartbeat"), time.time()
    stopped = db.get("stopped_cleanly", False)
    db.set("stopped_cleanly", False)
    if not last or now - last < GAP_SECONDS:
        return
    periods = [p for p in (db.get("offline_periods", []) or []) if p[1] > now - 90 * 86400]
    periods.append([last, now])
    db.set("offline_periods", periods)
    # statuses saved before the gap are stale: let the monitors fill them in fresh
    for k in ("sites_status", "protocols_status", "health_status"):
        db.set(k, {} if k != "protocols_status" else [])
    dropped = alerter.forget_active()
    gap = now - last
    span = f"{gap / 86400:.0f} days" if gap >= 2 * 86400 else f"{gap / 3600:.0f} hours" if gap >= 7200 \
        else f"{gap / 60:.0f} minutes"
    fmt = lambda t: time.strftime("%b %d %H:%M", time.localtime(t))
    body = (f"{'Stopped' if stopped else 'Not running (computer off, asleep or crashed)'} "
            f"from {fmt(last)} to {fmt(now)}. Nothing was checked meanwhile, so charts and uptime have a gap.")
    if dropped:
        body += "\nProblems that were ongoing before (checked again now): " + "; ".join(dropped)
    db.add_event("warning", "system", f"Monitor was off for {span}", body)
    logging.warning("monitor was off for %s", span)


async def main(cfg_path: str):
    cfg = Config(cfg_path)
    db = DB(cfg.storage.get("db_path", "data/wavesmon.db"))
    cfg.attach_db(db)
    alerter = Alerter(cfg, db)
    note_downtime(db, alerter)
    db.set("heartbeat", time.time())
    waves = WavesNode(cfg.waves_nodes)
    unit0 = EvmRpc(cfg.endpoints["unit0_rpc"])

    assets = AssetCache(db, waves)
    explainer = Explainer(cfg, waves, assets)
    cg = CoinGecko(os.environ.get("COINGECKO_API", cfg.raw.get("markets", {}).get(
        "coingecko_api", "https://api.coingecko.com/api/v3")), os.environ.get("COINGECKO_API_KEY", ""))
    mcfg = cfg.raw.get("markets", {})
    wc = WavesCap(os.environ.get("WAVESCAP_API", mcfg.get("wavescap_api", "https://wavescap.com/api"))) \
        if mcfg.get("wavescap", True) else None
    markets = MarketMonitor(cfg, db, cg, wc, alerter)
    xtn = XtnMonitor(cfg, db, alerter, waves, assets, explainer, wc)
    contracts = ContractMonitor(cfg, db, alerter, waves)
    forks = ForkInspector(cfg, db, waves)
    scanner = ChainScanner(cfg, db, alerter, waves, assets, on_watched_change=contracts.trigger, forks=forks,
                           attacks=AttackMonitor(cfg, db, alerter, waves, assets))
    health = HealthMonitor(cfg, db, alerter, waves, unit0)
    sites = SiteMonitor(cfg, db, alerter)
    protocols = ProtocolMonitor(cfg, db, alerter, waves)
    github = JsonApi(os.environ.get("GITHUB_API", "https://api.github.com"))
    chain_protocol = ChainProtocolMonitor(cfg, db, alerter, waves, github)
    llama = JsonApi(os.environ.get("DEFILLAMA_API", cfg.raw.get("defi", {}).get("api", "https://api.llama.fi")), timeout=60)
    defi = DefiMonitor(cfg, db, alerter, llama)
    u0 = Unit0Monitor(cfg, db, alerter, waves, unit0, assets)
    exchanges = ExchangeMonitor(cfg, db, alerter)
    digest = Digest(cfg, db, alerter)

    server = None

    def stop():
        """Stop button on the dashboard: finish cleanly and say so in the next start's note."""
        db.set("stopped_cleanly", True)
        db.set("heartbeat", time.time())
        db.add_event("info", "system", "Monitor stopped", "Stopped from the dashboard.")
        server.should_exit = True

    app = make_app(cfg, db, waves, on_added=contracts.trigger, explainer=explainer, xtn=xtn, sites=sites,
                   on_stop=stop, mapper=Mapper(cfg, db, waves, assets, wc), forks=forks)
    server = uvicorn.Server(uvicorn.Config(
        app, host=cfg.dashboard.get("host", "127.0.0.1"), port=cfg.dashboard.get("port", 8080),
        log_level="warning"))

    alerter.emit("info", "system", "Monitor started",
                 f"Watching {len(cfg.watch)} contracts and {len(db.resources())} sites/services "
                 f"via {len(cfg.waves_nodes)} Waves node(s).")
    logging.info("Dashboard on http://%s:%s", cfg.dashboard.get("host", "127.0.0.1"),
                 cfg.dashboard.get("port", 8080))
    workers = [asyncio.create_task(c) for c in (
        health.run(), sites.run(), protocols.run(), scanner.run(), contracts.run(), markets.run(), xtn.run(),
        chain_protocol.run(), defi.run(), u0.run(), exchanges.run(), digest.run(),
        housekeeping(db, cfg.storage.get("retention_days", 30)), heartbeat(db))]
    try:
        await server.serve()      # returns when stopped (dashboard button, Ctrl+C or the stop script)
    finally:
        db.set("heartbeat", time.time())
        for w in workers:
            w.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


def cli():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "config.toml"))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    cli()
