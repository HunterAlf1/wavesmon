"""End-to-end test: run the monitor against the mock chain and check every alert fires.
Usage:  python tests/run_e2e.py      (takes ~100 s)"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MOCK, DASH, DEAD = 9100, 9101, 9199
N_WATCH = len(__import__("tomllib").load(open(ROOT / "config.toml", "rb"))["contracts"]["watch"])


def get(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read())


def send(method, url, body=None, csrf=True):
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body else None,
                                 headers={"Content-Type": "application/json",
                                          **({"X-Requested-With": "wavesmon"} if csrf else {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def main():
    tmp = Path(tempfile.mkdtemp())
    cfg = (ROOT / "config.toml").read_text()
    subs = {
        r"port = 8080": f"port = {DASH}",
        r"poll_seconds             = 15": "poll_seconds = 2",
        r"unit0_stall_min_seconds  = 300": "unit0_stall_min_seconds = 10",
        r"poll_seconds          = 300": "poll_seconds = 8",
        r"wavescap_poll_seconds = 60": "wavescap_poll_seconds = 3",
        r"poll_seconds     = 120": "poll_seconds = 2",
        r"chain_contract_lag_seconds = 300": "chain_contract_lag_seconds = 10",
        r"backfill_blocks      = 60": "backfill_blocks = 400",
        r"warmup_hours         = 6": "warmup_hours = 0",
        r"cooldown_minutes = 30": "cooldown_minutes = 1",
    }
    for a, b in subs.items():
        assert a in cfg, a
        cfg = cfg.replace(a, b)
    # real sites → simulated ones on the mock server
    site = f"http://127.0.0.1:{MOCK}/site"
    mock_sites = f"""
[[resources]]
group = "DeFi"
name = "Good DeFi"
url = "{site}/ok"
expect = "Good DeFi"

[[resources]]
group = "DeFi"
name = "Slow DEX"
url = "{site}/slow"

[[resources]]
group = "Bridges"
name = "Flappy Bridge"
url = "{site}/flap"

[[resources]]
group = "Bridges"
name = "Parked Bridge"
url = "{site}/parked"
expect = "Bridge"

[[resources]]
group = "Explorers"
name = "Blocked explorer"
url = "{site}/blocked"
ok_codes = [200, 403]

[[resources]]
group = "Unit Zero"
name = "Mock RPC"
url = "http://127.0.0.1:{MOCK}/rpc"
kind = "evm-rpc"

"""
    mock_projects = """
[protocol_checks]
interval_seconds = 3

[[protocols]]
name = "Healthy Lend"
site = "Good DeFi"
  [[protocols.checks]]
  type = "activity"
  address = "3PProtoOkXXXXXXXXXXXXXXXXXXXXXXXXXX"
  max_idle_hours = 1
  [[protocols.checks]]
  type = "flag"
  label = "Lending paused"
  address = "3PProtoOkXXXXXXXXXXXXXXXXXXXXXXXXXX"
  key = "PAUSED"
  ok = false
  default = false

[[protocols]]
name = "Sleepy Bridge"
  [[protocols.checks]]
  type = "activity"
  address = "3PProtoIdleXXXXXXXXXXXXXXXXXXXXXXXX"
  max_idle_hours = 24
  [[protocols.checks]]
  type = "flag"
  label = "Missing key uses default"
  address = "3PProtoIdleXXXXXXXXXXXXXXXXXXXXXXXX"
  key = "PAUSED"
  ok = false
  default = false

[[protocols]]
name = "Failing DEX"
  [[protocols.checks]]
  type = "failures"
  address = "3PActiveDappXXXXXXXXXXXXXXXXXXXXXX"
  max_failed_pct = 20

"""
    cfg = cfg[:cfg.index("[[resources]]")] + mock_sites + mock_projects + cfg[cfg.index("# ── Prices"):]
    cfg = cfg.replace("interval_seconds = 60", "interval_seconds = 2").replace("slow_ms          = 3000", "slow_ms = 800")
    cfg = re.sub(r"\[scanner\]\npoll_seconds\s*=\s*10", "[scanner]\npoll_seconds = 1", cfg)
    cfg = re.sub(r"\[contracts\]\npoll_seconds = 120", "[contracts]\npoll_seconds = 5", cfg)
    for sec, val in (("protocol", 2), ("defi", 3), ("unit0", 3), ("exchanges", 5)):
        cfg, n = re.subn(rf"\[{sec}\]\npoll_seconds\s*=\s*\d+", f"[{sec}]\npoll_seconds = {val}", cfg)
        assert n == 1, sec
    for a, b in ((r"features_every_s\s*=\s*600", "features_every_s = 2"), (r"generators_every_s\s*=\s*600", "generators_every_s = 4"),
                 (r"releases_every_s\s*=\s*10800", "releases_every_s = 4"), (r"drop_window_short_s = 3600", "drop_window_short_s = 10"),
                 (r"pause_seconds      = 1", "pause_seconds = 0"), (r"send_on_start    = false", "send_on_start = true"),
                 (r"min_volume_usd = 500 ", "min_volume_usd = 100 "), (r"dao_every_s\s*=\s*600", "dao_every_s = 4"),
                 (r"network_every_s\s*=\s*600", "network_every_s = 4")):
        cfg, n = re.subn(a, b, cfg)
        assert n == 1, a
    (tmp / "config.toml").write_text(cfg)
    # The second node is a dead port: the monitor must keep working and report only that node.
    env = {**os.environ, "WAVES_NODES": f"http://127.0.0.1:{MOCK},http://127.0.0.1:{DEAD},http://127.0.0.1:{MOCK}/node2",
           "UNIT0_RPC": f"http://127.0.0.1:{MOCK}/rpc", "COINGECKO_API": f"http://127.0.0.1:{MOCK}/cg", "WAVESCAP_API": f"http://127.0.0.1:{MOCK}/wc", "DB_PATH": str(tmp / "test.db"), "PYTHONPATH": str(ROOT),
           "GITHUB_API": f"http://127.0.0.1:{MOCK}/gh", "DEFILLAMA_API": f"http://127.0.0.1:{MOCK}/llama",
           "EXCHANGES_API": f"http://127.0.0.1:{MOCK}/ex", "HEARTBEAT_URL": f"http://127.0.0.1:{MOCK}/_hb"}
    mock = subprocess.Popen([sys.executable, "-m", "uvicorn", "tests.mock_chain:app", "--port", str(MOCK),
                             "--log-level", "warning"], cwd=ROOT, env=env)
    time.sleep(2)
    mon = subprocess.Popen([sys.executable, "-m", "wavesmon", str(tmp / "config.toml")], cwd=ROOT, env=env,
                           stdout=open(tmp / "monitor.log", "w"), stderr=subprocess.STDOUT)
    try:
        time.sleep(105)
        status = get(f"http://127.0.0.1:{DASH}/api/status")
        events = get(f"http://127.0.0.1:{DASH}/api/events?limit=500")
        contracts = get(f"http://127.0.0.1:{DASH}/api/contracts")
        diff = get(f"http://127.0.0.1:{DASH}/api/script_diff?address=3PGWhtvCSz1TRJhe3BJSrvQigrtKuyXsgma")
        series = get(f"http://127.0.0.1:{DASH}/api/series?name=waves_txs&hours=1")
        html = urllib.request.urlopen(f"http://127.0.0.1:{DASH}/").read().decode()
        D = f"http://127.0.0.1:{DASH}"
        markets = get(f"{D}/api/markets")
        sites = {r["name"]: r for r in get(f"{D}/api/resources")}
        projects = {p["name"]: p for p in get(f"{D}/api/protocols")}
        overview = get(f"{D}/api/overview")
        tiles = {t["name"]: t for t in overview["tiles"]}
        xtn = get(f"{D}/api/xtn")
        q = urllib.parse.quote
        ex_tx = get(f"{D}/api/explain?q=BuyBackTx2" + "X" * 34)
        ex_addr = get(f"{D}/api/explain?q=3PFjHWuH6WXNJbwnfLHqNFBpwBS5dkYjTfv")
        ex_alias = get(f"{D}/api/explain?q=" + q("alias:W:xtnbuyback"))
        ex_asset = get(f"{D}/api/explain?q=DG2xFkPdDwKUoBkzGAhQtLpSGzfXLiCYPEzeKH2Ad24p")
        ex_block = get(f"{D}/api/explain?q=5001")
        ex_link = get(f"{D}/api/explain?q=" + q("https://wavesexplorer.com/address/3PFjHWuH6WXNJbwnfLHqNFBpwBS5dkYjTfv"))
        ex_junk = get(f"{D}/api/explain?q=" + q("hello world!!"))
        new1, new2 = "3PNewWatchAaaXXXXXXXXXXXXXXXXXXXXXX", "3PNewWatchBbbXXXXXXXXXXXXXXXXXXXXXX"
        bad = "3PNewWatchXXXXXXXXXXXXXXXXXXXXXXBad"
        csrf_code, _ = send("POST", f"{D}/api/watch", {"addresses": new1}, csrf=False)
        add_code, added = send("POST", f"{D}/api/watch", {
            "addresses": f"{new1},\n {new2}  hello 0xdeadbeefdeadbeefdeadbeef {bad} "
                         "3PGWhtvCSz1TRJhe3BJSrvQigrtKuyXsgma", "balance_alerts": True})
        s_add_code, s_added = send("POST", f"{D}/api/resources", {"url": f"http://127.0.0.1:{MOCK}/site/ok?x=1",
                                                                  "name": "Added site", "group": "Test"})
        s_dup_code, _ = send("POST", f"{D}/api/resources", {"url": f"http://127.0.0.1:{MOCK}/site/ok"})
        s_bad_code, _ = send("POST", f"{D}/api/resources", {"url": "not a url"})
        s_csrf_code, _ = send("POST", f"{D}/api/resources", {"url": "https://example.org"}, csrf=False)
        time.sleep(8)
        sites_after_add = get(f"{D}/api/resources")
        s_del_code, _ = send("DELETE", f"{D}/api/resources/{s_added.get('id')}")
        sites_after_del = get(f"{D}/api/resources")
        after_add = get(f"{D}/api/contracts")
        del_code, _ = send("DELETE", f"{D}/api/watch/{new2}")
        del_missing, _ = send("DELETE", f"{D}/api/watch/{new2}")
        after_del = get(f"{D}/api/contracts")
        protocol = get(f"{D}/api/protocol")
        defi = get(f"{D}/api/defi")
        u0 = get(f"{D}/api/unit0")
        exch = get(f"{D}/api/exchanges")
        hb = get(f"http://127.0.0.1:{MOCK}/_hbcount")
    finally:
        mon.terminate(); mock.terminate()
    titles = [e["title"] for e in events]
    print("\n── Events ──")
    for t in reversed(titles):
        print(" ", t)
    expect = {
        "watched script change": r"Contract script changed: PowerDAO · Config",
        "watched data change": r"Contract settings changed: PowerDAO · Config",
        "active dApp script": r"Active dApp updated its script",
        "failed spike": r"Spike in failed transactions",
        "treasury balance": r"Treasury: WAVES balance −50%",
        "cc stuck": r"Unit Zero blocks not being registered on Waves",
        "unit0 stall": r"Unit Zero stalled",
        "unit0 recovered": r"Unit Zero producing blocks again",
        "feature 21 vote alert": r"Feature #21 .*VOTING → APPROVED",
        "dead node reported": rf"Waves node 127\.0\.0\.1:{DEAD} unreachable",
        "site down": r"^Flappy Bridge is down$",
        "site back up": r"^Flappy Bridge is back up$",
        "site slow": r"^Slow DEX is slow$",
        "wrong page = down": r"^Parked Bridge is down$",
        "project idle": r"^Sleepy Bridge: no one has used it for a while$",
        "project flag flipped": r"^Healthy Lend: Lending paused changed$",
        "project failing calls": r"^Failing DEX: most calls are failing$",
        "block fee mismatch": r"Block fee does not match its transactions \(\+5,000",
        "abnormal block fee": r"Abnormally large block fee: 5,000",
        "supply grew beyond rewards": r"WAVES supply grew 100,000\.00 more than block rewards",
        "nodes disagree": r"Waves nodes disagree on block",
        "nodes agree again": r"Waves nodes agree again",
        "rollback": r"Waves fork / rollback detected at height",
        "mandatory release": r"New Waves release v1\.6\.8 — MANDATORY",
        "node outdated": r"runs Waves v1\.6\.7; mandatory v1\.6\.8 is out",
        "reward vote near passing": r"Block reward vote near passing: 8\d% of the votes to increase",
        "DAO pays a new address": r"Waves DAO treasury pays a new address",
        "reward vote passed": r"Block reward vote passed: reward will rise by 0\.5 WAVES",
        "new feature vote": r"Feature #25 vote started: Deterministic Finality",
        "generator concentration": r"One generator made 100% of Waves blocks",
        "TVL drop": r"Vires Finance TVL down 50% in 1h",
        "exchange deposits closed": r"Gate: WAVES deposits closed",
        "bithumb deposits closed": r"Bithumb: WAVES deposits closed",
        "upbit warning": r"Upbit: WAVES flagged with a trading warning",
        "stablecoin off peg": r"USDT-PPT off its \$1 peg",
        "bridge to Unit Zero": r"Bridge Waves → Unit Zero: 2,000,000\.00 UNIT0",
        "bridge from Unit Zero": r"Bridge Unit Zero → Waves: 1,500,000\.00 UNIT0",
        "Unit Zero full blocks": r"Unit Zero blocks are full",
        "daily summary": r"Daily summary",
        "attack: test run noticed": r"Possible pool attack: someone is testing",
        "attack: real one": r"Pool attack in progress: ≈ \$7,\d{3} taken",
        "attack: pool drained": r"Contract lost 100 % of its funds",
    }
    failed = [k for k, rx in expect.items() if not any(re.search(rx, t) for t in titles)]
    removed = [t for t in titles if re.search(r"Large (transfer|mass-transfer)|Activity burst|Lease:|price gap|"
                                              r"sell pressure|volume surge|liquidity thinning|buyback pending", t)]
    print("\n── Checks ──")
    for k in expect:
        print(f"  {'FAIL' if k in failed else 'ok  '} {k}")
    ok_extra = [
        ("status has waves tile", bool(status["health"].get("waves"))),
        ("waves blocks in last hour counted", (status["health"]["waves"].get("blocks_1h") or 0) > 20),
        ("default Unit Zero stall = 5 min", "unit0_stall_min_seconds  = 300" in (ROOT / "config.toml").read_text()),
        ("prices: WAVES/XTN/PWR/WX/UNIT0/L2MP", all(c.get("usd") for c in markets["coins"] if c["symbol"] != "PUZZLE")
                                           and len([c for c in markets["coins"] if c.get("tile", True)]) == 6),
        ("protocol: reward + votes", (protocol.get("rewards") or {}).get("currentReward") == 600000000
                                     and protocol["rewards"]["votes"]["increase"] == 5100),
        ("protocol: reward split shown", len((protocol.get("rewards") or {}).get("shares") or {}) == 3),
        ("protocol: feature 25 listed", any(f["id"] == 25 and f["status"] == "VOTING" for f in protocol.get("features", []))),
        ("protocol: generators", (protocol.get("generators") or {}).get("top", [{}])[0].get("share") == 100),
        ("protocol: releases", (protocol.get("releases") or {}).get("wavesplatform/Waves", {}).get("tag") == "v1.6.8"),
        ("node cross-check status", len((status.get("nodes") or {}).get("list", {})) == 3 and status["nodes"]["agree"] is True),
        ("rollback has a fork report", any(e["title"].startswith("Waves fork / rollback") and (e.get("ref") or "").startswith("fork:")
                                           for e in events)),
        ("defi: protocols + chains", {p["slug"] for p in defi.get("protocols", [])} == {"vires-finance", "waves-exchange", "swop"}
                                     and "Waves" in defi.get("chains", {})),
        ("defi: Waves-only TVL refreshed", any(p["slug"] == "vires-finance" and p["tvl"] == 2_000_000 for p in defi.get("protocols", []))),
        ("defi: pegs", any(x["code"] == "USDT-PPT" and x["state"] == "off peg" for x in defi.get("pegs", []))
                       and not any(x["code"] == "USDTu" for x in defi.get("pegs", []))),
        ("protocol: DAO payees listed with names", len((protocol.get("dao_flows") or {}).get("list", [])) == 3),
        ("protocol: network versions", (protocol.get("network") or {}).get("peers") == 10
                                       and (protocol.get("network") or {}).get("versions", {}).get("1.6.7") == 6),
        ("protocol: reward vote progress", ((protocol.get("rewards") or {}).get("progress") or {}).get("blocks_left") is not None),
        ("unit0 activity", (u0.get("blocks_1h") or 0) > 20 and u0.get("gas_pct") is not None and (u0.get("miners_1h") or 0) == 4),
        ("unit0 bridge flows", (u0.get("flows_24h", {}).get("UNIT0", {}).get("to") or 0) >= 2e6),
        ("exchanges table", any(e["id"] == "gate" and e["status"]["WAVES"]["deposit"] is False for e in exch.get("exchanges", []))),
        ("heartbeat pinged", hb["n"] >= 1),
        ("ongoing badges have titles", any(v[0].startswith("Gate: WAVES") for v in status.get("active_info", {}).values())),
        ("prices resolve ids from asset ids", any(c["symbol"] == "XTN" and c["coingecko_id"] == "neutrino" for c in markets["coins"])),
        ("WavesCap is main price source", all(c["source"] == "WavesCap" for c in markets["coins"] if c["symbol"] in ("WAVES", "XTN", "WX", "UNIT0", "PUZZLE"))),
        ("WavesCap price + 24h change used", any(c["symbol"] == "XTN" and abs(c["usd"] - 0.0241 * 1.1) < 1e-9 and round(c["change_24h"], 2) == 4.76 for c in markets["coins"])),
        ("CoinGecko fallback when WavesCap lacks a coin", any(c["symbol"] == "PWR" and c["source"] == "CoinGecko" for c in markets["coins"])),
        ("dashboard reports running version", len(status.get("version", "")) >= 7),
        ("Neutrino contracts suggested", {"3PC9BfRwJWWiw9AREE2B3eWzCks3CYtg4yo", "3P4PCxsJqMzQBALo8zANHtBDZRRquobHQp7", "3PNikM6yp4NqcSU8guxQtmR5onr2D4e8yTJ"} <= {r["addr"] for r in xtn["related"]}),
        ("price sparkline", any(len(c.get("spark") or []) > 1 for c in markets["coins"])),
        ("xtn buyback working", xtn["status"].get("state") == "working"),
        ("xtn ops recorded", len(xtn["ops"]) >= 3 and xtn["ops"][0]["xtn_burned"] == 1900 * 10**6
                             and xtn["ops"][0]["waves_delta"] == -200 * 10**8),
        ("xtn supply tracked", (xtn["status"].get("supply") or 0) > 7e7),
        ("xtn related: pool on buyback route", any(r["addr"] == "3PWxPoo1XXXXXXXXXXXXXXXXXXXXXXXXXXX" for r in xtn["related"])),
        ("xtn related: dApp receiving XTN", any(r["addr"] == "3PXtnDappXXXXXXXXXXXXXXXXXXXXXXXXXX" for r in xtn["related"])),
        ("xtn related: verified OTC listed", any(r["addr"] == "3P2K8CWUGqJU9mP147xnjWpSQn1q1zFX3GA" for r in xtn["related"])),
        ("explain tx: burn + nested swap", ex_tx["kind"] == "transaction" and any("Burned" in p for p in ex_tx["summary"])
                                           and any("swap" in l for sct in ex_tx["sections"] for l in sct.get("lines", []))),
        ("explain tx: net flows", any("−200 WAVES" in str(r) or "-200 WAVES" in str(r) for r in ex_tx.get("flows", []))),
        ("explain tx: labels", "3PFjHWuH6WXNJbwnfLHqNFBpwBS5dkYjTfv" in ex_tx.get("labels", {})),
        ("explain address", ex_addr["kind"] == "address" and "smart contract" in ex_addr["summary"][0]),
        ("explain alias", ex_alias["kind"] == "address"),
        ("explain asset", ex_asset["kind"] == "asset" and "XTN" in ex_asset["summary"][0]),
        ("explain block", ex_block["kind"] == "block"),
        ("explain explorer link", ex_link["kind"] == "address"),
        ("explain junk", ex_junk["kind"] == "not_found"),
        ("status has unit0 tile", bool(status["health"].get("unit0"))),
        ("status has chain contract tile", bool(status["health"].get("chain_contract"))),
        ("diff shows withdrawAll", bool(diff.get("diff")) and "withdrawAll" in diff["diff"]),
        ("contracts listed", len(contracts) == N_WATCH),
        ("add requires X-Requested-With", csrf_code == 403),
        ("add parses pasted list", add_code == 200 and [a["address"] for a in added["added"]] == [new1, new2]),
        ("add skips duplicate + invalid", {x["reason"] for x in added["skipped"]} == {"already watched", "not a valid Waves address"}),
        ("add reports junk", any("deadbeef" in t for t in added["rejected"])),
        ("added contract gets checked", any(c["address"] == new1 and c.get("checked") for c in after_add)),
        ("added with balance alerts", any(c["address"] == new1 and c.get("balance_change_pct") == 10 for c in after_add)),
        ("delete works", del_code == 200 and len(after_del) == N_WATCH + 1 and new2 not in [c["address"] for c in after_del]),
        ("delete missing → 404", del_missing == 404),
        ("events link to wavesexplorer.com",
         any("https://wavesexplorer.com/tx/" in (e["body"] or "") for e in events) and
         not any("w8.io" in (e["body"] or "") for e in events)),
        ("removed rules stay silent", not removed),
        ("paused project = partly paused, still used", projects["Healthy Lend"]["state"] == "restricted"
         and projects["Healthy Lend"]["checks"][0]["state"] == "ok"
         and projects["Healthy Lend"]["checks"][1]["value"] is True),
        ("idle project = problem", projects["Sleepy Bridge"]["state"] == "problem"
         and "30 h" in projects["Sleepy Bridge"]["checks"][0]["detail"]),
        ("missing flag key → default", projects["Sleepy Bridge"]["checks"][1]["state"] == "ok"),
        ("failing project = problem", projects["Failing DEX"]["state"] == "problem"),
        ("overview: chains", tiles["Waves L1"]["state"] == "warn"          # dead node → attention, not down
         and "not OK" in tiles["Waves L1"]["reason"] and tiles["Unit Zero"]["state"] == "bad"     # registration stuck
         and tiles["Unit Zero"]["reason"] == "Blocks not registered on Waves"),
        ("overview: project merges its site", tiles["Healthy Lend"]["state"] == "warn"
         and tiles["Healthy Lend"]["reason"] == "Lending paused" and "Good DeFi" not in tiles),
        ("overview: idle project down", tiles["Sleepy Bridge"]["state"] == "bad"),
        ("overview: parked site down", tiles["Parked Bridge"]["state"] == "bad"
         and tiles["Parked Bridge"]["reason"].startswith("Site down")),
        ("overview: 24 hourly bars + uptime", len(tiles["Slow DEX"]["bars"]) == 24
         and tiles["Slow DEX"]["bars"][-1] == 1 and tiles["Flappy Bridge"]["uptime_24h"] < 100),
        ("overview: groups in order", [t["group"] for t in overview["tiles"]][:2] == ["Chains", "Chains"]),
        ("overview: incidents listed", any(e["title"] == "Flappy Bridge is back up" for e in overview["incidents"])),
        ("attention: ongoing problems without a tile", {"Gate: WAVES deposits closed", "Unit Zero blocks are full"} <=
         {r["title"] for r in overview["attention"]} and "Parked Bridge" in {r["title"] for r in overview["attention"]}),
        ("attack under Needs attention", any(r["title"].startswith("Pool attack in progress") and r["panel"] == "events"
                                             and r["state"] == "bad" for r in overview["attention"])),
        ("attack alerts are in the security category", all(e["category"] == "security" for e in events
                                                           if "ool attack" in e["title"])),
        ("coming up: reward vote", any(u["title"] == "Block reward vote ends" for u in overview["upcoming"])),
        ("ongoing problem recorded once", titles.count("Parked Bridge is down") == 1),
        ("overview: counts", overview["count"]["bad"] >= 3),
        ("neutrino: swaps blocked + reason", xtn["status"]["neutrino"]["swaps_blocked"] is True
         and "WIND" in xtn["status"]["neutrino"]["blocked_reason"]),
        ("neutrino: oracle price and last update", xtn["status"]["neutrino"]["oracle_price"] == 1.032085
         and xtn["status"]["neutrino"]["oracle_updated"] is not None),
        ("neutrino: basket with weights", [(b["name"], round(b["weight_pct"])) for b in xtn["status"]["neutrino"]["basket"]]
         == [("WAVES", 50), ("WX", 50)]),
        ("neutrino: staking stats", xtn["status"]["neutrino"]["staked"] == 40488208.096712
         and xtn["status"]["neutrino"]["stakers"] == 4262),
        ("neutrino: collateral vs market value (WavesCap)", xtn["status"]["neutrino"]["collateral_usd"] == 4313.7
         and 0 < xtn["status"]["neutrino"]["coverage_pct"] < 1),
        ("neutrino contracts watched", any(c["name"] == "Neutrino · XTN Staking" for c in contracts)),
        ("healthy site up", sites["Good DeFi"]["state"] == "up" and sites["Good DeFi"]["uptime_24h"] == 100),
        ("flapping site recovered, uptime < 100", sites["Flappy Bridge"]["state"] == "up"
         and 0 < sites["Flappy Bridge"]["uptime_24h"] < 100),
        ("slow site flagged", sites["Slow DEX"]["state"] == "slow"),
        ("parked page is down", sites["Parked Bridge"]["state"] == "down"
         and "contain" in (sites["Parked Bridge"]["error"] or "")),
        ("allowed 403 counts as up", sites["Blocked explorer"]["state"] == "up"),
        ("rpc check", sites["Mock RPC"]["state"] == "up"),
        ("response-time chart", len(sites["Good DeFi"]["spark"]) > 3),
        ("site down shown as ongoing", "Parked Bridge is down" in status.get("active_titles", {}).values()),
        ("add site", s_add_code == 200 and any(r["name"] == "Added site" and r.get("state") == "up"
                                               for r in sites_after_add)),
        ("add site: duplicate / bad / no header", (s_dup_code, s_bad_code, s_csrf_code) == (409, 400, 403)),
        ("delete site", s_del_code == 200 and not any(r["name"] == "Added site" for r in sites_after_del)),
        ("one dead node isn't a chain outage", status["health"]["waves"]["ok"]
         and "waves:api" not in status["active_conditions"] and "Waves L1 stalled" not in titles),
        ("all nodes listed", [n["ok"] for n in status["health"].get("nodes", [])] == [True, False, True]),
        ("ongoing conditions carry severity",
         status.get("active_severity", {}).get(f"node:127.0.0.1:{DEAD}") == "warning"),
        ("series has points", len(series["points"]) > 10),
        ("dashboard html served", "Waves ecosystem monitor" in html),
        ("events recorded", len(events) > 10),
        ("no tracebacks", "Traceback" not in (tmp / "monitor.log").read_text()),
    ]
    for k, v in ok_extra:
        print(f"  {'ok  ' if v else 'FAIL'} {k}")
        if not v:
            failed.append(k)
    if failed:
        print("\nmonitor log tail:\n", (tmp / "monitor.log").read_text()[-4000:])
        sys.exit(1)
    shutil.copy(tmp / "test.db", ROOT / "tests" / "last_run.db")
    print("\nAll checks passed.")


if __name__ == "__main__":
    main()
