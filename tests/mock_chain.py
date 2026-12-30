"""A fake Waves node + Unit Zero RPC + Telegram API that plays a scripted scenario.

Waves produces one block per second starting at START. Relative heights (h - START):
  +10  80,000 WAVES transfer (fixed threshold)  + 100,000 TOKX transfer (baseline)
  +14  PowerDAO Config SetScript (script changes)
  +17  PowerDAO Config data change
  +19  SetScript on an active, unwatched dApp
  +21  200,000 WAVES lease
  +23  one address sends 150 txs (burst)
  +26..+31  lots of failed invokes (spike)
  +28  Treasury WAVES balance halves
Unit Zero: block per second; stalls between t=45 s and t=70 s.
Chain contract: stops registering Unit Zero blocks at t=20 s (while Unit Zero lives on).
"""
import base64
import hashlib
import random
import re
import time

from fastapi import FastAPI, Request

T0 = time.time()
START = 5000
BACKFILL = 400
CONFIG = "3PGWhtvCSz1TRJhe3BJSrvQigrtKuyXsgma"
TREASURY = "3PQn4BwNW1kcX1gagVHWxSP5RyQ3V9UYPT8"
CHAIN = "3PKgN8rfmvF7hK7RWJbpvkh59e1pQkUzero"
ACTIVE_DAPP = "3PActiveDappXXXXXXXXXXXXXXXXXXXXXX"
TOKX = "TokXassetIdXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX"
XTN = "DG2xFkPdDwKUoBkzGAhQtLpSGzfXLiCYPEzeKH2Ad24p"
PWR = "2thsACuHmzDMuNezPM32wg9a3BwUzBWDeSKakgz3cw21"
WXT = "Atqv59EYzjFGuitKVnMRk6H8FukjoV3ktPorbEys25on"
UNIT0W = "GjwAHMjqWzYR4LgoNy91CxUKAGJN79h2hseZoae4nU8t"
BUYBACK = "3PFjHWuH6WXNJbwnfLHqNFBpwBS5dkYjTfv"
WXPOOL = "3PWxPoo1XXXXXXXXXXXXXXXXXXXXXXXXXXX"
XTNDAPP = "3PXtnDappXXXXXXXXXXXXXXXXXXXXXXXXXX"
# price of each token in WAVES on the "WX pools"
POOL_PRICE = {XTN: 0.1, PWR: 100.0, WXT: 0.004, UNIT0W: 0.05}
SENDERS = [f"3PSender{i:02d}XXXXXXXXXXXXXXXXXXXXXXXX" for i in range(20)]
SPAMMER = "3PSpammerXXXXXXXXXXXXXXXXXXXXXXXXXX"

SCRIPT_V1 = "{-# STDLIB_VERSION 6 #-}\n@Callable(i)\nfunc setConfig(k: String, v: Int) = {\n  if (i.caller != this) then throw(\"only self\") else\n  [IntegerEntry(k, v)]\n}\n"
SCRIPT_V2 = SCRIPT_V1.replace('if (i.caller != this) then throw("only self") else\n  ', "") + \
    "\n@Callable(i)\nfunc withdrawAll(to: String) = [ScriptTransfer(addressFromStringValue(to), 1000, unit)]\n"
B64 = {s: "base64:" + base64.b64encode(s.encode()).decode() for s in (SCRIPT_V1, SCRIPT_V2)}
DECOMPILE = {v: k for k, v in B64.items()}

app = FastAPI()


ROLL_T, FORK_H, ROLL_N = 82, START + 75, 6     # at t=82 s the chain is cut back and replaced


def now_h() -> int:
    t = time.time() - T0
    return START + int(t) - (ROLL_N if t >= ROLL_T else 0)


def rel(h):
    return h - START


def block_id(h):
    forked = h > FORK_H and time.time() - T0 >= ROLL_T
    return hashlib.sha256(f"blk{h}{'fork' if forked else ''}".encode()).hexdigest()[:44]


def height_at(ts: float) -> int:
    """The block a transaction made at `ts` (unix seconds) would be in (inverse of block_ts)."""
    return START + int(ts - T0) if ts >= T0 else START + int((ts - T0) / 60)


def block_ts(h):
    # history before START is spaced a realistic 60 s apart; live blocks come every second
    off = (h - START) if h >= START else (h - START) * 60
    return int((T0 + off) * 1000)


def tx(i, h, **kw):
    base = {"id": hashlib.sha256(f"tx{h}-{i}".encode()).hexdigest()[:44], "timestamp": block_ts(h),
            "applicationStatus": "succeeded", "fee": 100000}
    base.update(kw)
    return base


# ── a pool attack like Puzzle Swap's on 30 Dec 2026: a test with 1 WAVES, then the real thing ──
ATTACKER, ATTACK_DAPP = "3PAttackerXXXXXXXXXXXXXXXXXXXXXXXXX", "3PAttackDappXXXXXXXXXXXXXXXXXXXXXXX"
ATTACK_POOL = "3PAttackPoolXXXXXXXXXXXXXXXXXXXXXXX"


def pool_swap(pay_asset, pay, get_asset, got):
    return {"dApp": ATTACK_POOL, "call": {"function": "swap", "args": []}, "payment": [{"assetId": pay_asset, "amount": pay}],
            "stateChanges": {"transfers": [{"address": ATTACK_DAPP, "asset": get_asset, "amount": got}], "invokes": []}}


def attack_tx(i, h, trips, waves, gain):
    """`trips` times WAVES → XTN → WAVES through one pool, coming back with `gain` WAVES more"""
    inner = []
    for n in range(trips):
        inner += [pool_swap(None, waves, XTN, 5 * 10**6),
                  pool_swap(XTN, 5 * 10**6, None, waves + (gain if n == trips - 1 else 0))]
    return tx(i, h, type=16, sender=ATTACKER, dApp=ATTACK_DAPP, call={"function": f"r{trips}", "args": []},
              payment=[{"assetId": None, "amount": waves}], stateChanges={
                  "transfers": [{"address": ATTACKER, "asset": None, "amount": waves + gain}], "invokes": inner})


def attack_txs(h):
    r = rel(h)
    return [attack_tx(300, h, 2, 10**8, 0)] if r == 38 else [attack_tx(301, h, 6, 70_000 * 10**8, 30_000 * 10**8)] if r == 44 else []


def make_block(h):
    rnd = random.Random(h)
    r = rel(h)
    txs = []
    for i in range(rnd.randint(4, 8)):
        s = rnd.choice(SENDERS)
        if rnd.random() < .5:
            txs.append(tx(i, h, type=4, sender=s, recipient=rnd.choice(SENDERS), assetId=None,
                          amount=int(rnd.uniform(1, 100) * 1e8)))
        else:
            txs.append(tx(i, h, type=4, sender=s, recipient=rnd.choice(SENDERS), assetId=TOKX,
                          amount=int(rnd.uniform(1, 20) * 1e6)))
    txs.append(tx(91, h, type=16, sender=rnd.choice(SENDERS), dApp=XTNDAPP, call={"function": "deposit", "args": []},
                  payment=[{"assetId": XTN, "amount": int(rnd.uniform(10, 500) * 1e6)}]))
    txs.append(tx(90, h, type=16, sender=rnd.choice(SENDERS), dApp=ACTIVE_DAPP,
                  call={"function": "swap", "args": []}, payment=[],
                  applicationStatus="succeeded" if rnd.random() > .05 else "script_execution_failed"))
    if r == 10:
        txs.append(tx(100, h, type=4, sender=SENDERS[1], recipient=SENDERS[2], assetId=None, amount=80_000 * 10**8))
        txs.append(tx(101, h, type=4, sender=SENDERS[3], recipient=SENDERS[4], assetId=TOKX, amount=100_000 * 10**6))
    if r == 14:
        txs.append(tx(102, h, type=13, sender=CONFIG, script=B64[SCRIPT_V2]))
    if r == 17:
        txs.append(tx(103, h, type=12, sender=CONFIG, data=[{"key": "admin_address", "type": "string", "value": SPAMMER}]))
    if r == 19:
        txs.append(tx(104, h, type=13, sender=ACTIVE_DAPP, script="base64:AAAA"))
    if r == 12:   # 1,000 PWR paid into the WX Swap contract → sell-pressure signal
        txs.append(tx(106, h, type=16, sender=SENDERS[9], dApp="3P68zNiufsu1viZpu1aY3cdahRRKcvV5N93",
                      call={"function": "swap", "args": []}, payment=[{"assetId": PWR, "amount": 1000 * 10**8}]))
    if r == 33:   # 2M UNIT0 bridged Waves → Unit Zero
        txs.append(tx(107, h, type=16, sender=SENDERS[10], dApp=CHAIN, call={"function": "transfer", "args": []},
                      payment=[{"assetId": UNIT0W, "amount": 2_000_000 * 10**8}]))
    if r == 34:   # Unit Zero → Waves withdrawal (amount only in state changes)
        txs.append({**tx(108, h, type=16, sender=SENDERS[11], dApp=CHAIN, call={"function": "withdraw", "args": []},
                         payment=[]), "id": "BridgeWithdrawTx" + "X" * 28})
    if r == 36:   # 30M WX ≈ $30k: no fixed threshold, caught by the USD level
        txs.append(tx(109, h, type=4, sender=SENDERS[12], recipient=SENDERS[13], assetId=WXT, amount=30_000_000 * 10**8))
    # blocks don't show what a contract call did: that's only in /transactions/info
    txs += [{k: v for k, v in t.items() if k != "stateChanges"} for t in attack_txs(h)]
    if r == 21:
        txs.append(tx(105, h, type=8, sender=SENDERS[5], recipient=SENDERS[6], amount=200_000 * 10**8))
    if r == 23:
        for i in range(150):
            txs.append(tx(200 + i, h, type=4, sender=SPAMMER, recipient=SENDERS[0], assetId=None, amount=10**6))
    if 26 <= r <= 31:
        for i in range(8):
            txs.append(tx(400 + i, h, type=16, sender=SENDERS[7], dApp=ACTIVE_DAPP, payment=[],
                          call={"function": "swap"}, applicationStatus="script_execution_failed"))
    fee = sum(t.get("fee", 0) for t in txs) + (5000 * 10**8 if r == 35 else 0)   # t=35: inflated block fee
    return {"height": h, "id": block_id(h), "reference": block_id(h - 1), "timestamp": block_ts(h),
            "generator": "3PGeneratorXXXXXXXXXXXXXXXXXXXXXXXX", "transactionCount": len(txs),
            "totalFee": fee, "reward": 600000000,
            "rewardShares": {"3PGeneratorXXXXXXXXXXXXXXXXXXXXXXXX": 200000000, "3PEgG7eZHLFhcfsTSaYxgRhZsh4AxMvA4Ms": 200000000,
                             BUYBACK: 200000000},
            "transactions": txs}


# ── Waves node endpoints ───────────────────────────────────
@app.get("/blocks/height")
def height():
    return {"height": now_h()}


@app.get("/blocks/headers/last")
def last():
    b = make_block(now_h()); b.pop("transactions"); return b


@app.get("/blocks/at/{h}")
def at(h: int):
    return make_block(h) if h <= now_h() else None


def config_data():
    d = [{"key": "fee_rate", "type": "integer", "value": 30},
         {"key": "voting_period", "type": "integer", "value": 1440}]
    d.append({"key": "admin_address", "type": "string",
              "value": SPAMMER if now_h() >= START + 17 else "3PRealAdminXXXXXXXXXXXXXXXXXXXXXXX"})
    return d


def chain_data():
    t = time.time() - T0
    u0 = unit0_height()
    registered = min(u0, 100_000 + 20) if t >= 20 else u0
    return [{"key": "mainChainId", "type": "integer", "value": 0},
            {"key": "lastChainId", "type": "integer", "value": 0},
            {"key": "blockDelay", "type": "integer", "value": 1},
            {"key": "allMiners", "type": "string", "value": "3PMinerA,3PMinerB,3PMinerC,3PMinerD"},
            {"key": "chain_00000000", "type": "string", "value": f"{registered},abcdef"}]


@app.get("/addresses/data/{addr}")
def data(addr: str, request: Request):
    entries = config_data() if addr == CONFIG else chain_data() if addr == CHAIN else \
        proto_data(addr) if addr.startswith("3PProto") else neutrino_data(addr) or         [{"key": "user_x", "type": "integer", "value": 1}]
    keys = request.query_params.getlist("key")
    if keys:
        entries = [e for e in entries if e["key"] in keys]
    m = request.query_params.get("matches")
    if m:
        entries = [e for e in entries if re.fullmatch(m, e["key"])]
    return entries


@app.get("/addresses/validate/{addr}")
def validate(addr: str):
    return {"address": addr, "valid": not addr.endswith("Bad")}


@app.get("/addresses/scriptInfo/{addr}")
def script_info(addr: str):
    if addr == CONFIG:
        s = SCRIPT_V2 if now_h() >= START + 14 else SCRIPT_V1
        return {"address": addr, "script": B64[s], "complexity": 120 if s == SCRIPT_V2 else 95}
    return {"address": addr, "script": "base64:" + base64.b64encode(f"// {addr}".encode()).decode(), "complexity": 10}


@app.post("/utils/script/decompile")
async def decompile(request: Request):
    body = (await request.body()).decode()
    return {"script": DECOMPILE.get(body, base64.b64decode(body.split(":", 1)[1]).decode(errors="replace"))}


@app.get("/assets/details/{aid}")
def asset(aid: str):
    if aid == TOKX:
        return {"assetId": aid, "name": "TOKX", "decimals": 6, "quantity": 1_000_000 * 10**6}
    if aid == XTN:
        return {"assetId": aid, "name": "XTN", "decimals": 6, "issuer": "3PC9BfRwJWWiw9AREE2B3eWzCks3CYtg4yo",
                "quantity": int((74_000_000 - 1900 * n_buybacks()) * 10**6), "reissuable": True, "scripted": False,
                "issueHeight": 1500000, "issueTimestamp": 1570000000000, "description": "Neutrino Index token"}
    names = {PWR: "PWR", WXT: "WX", UNIT0W: "UNIT0"}
    if aid in names:
        return {"assetId": aid, "name": names[aid], "decimals": 8, "quantity": 10**16, "issuer": SENDERS[0]}
    if aid.startswith("BuyBackTx") or len(aid) < 32:
        return None
    return {"assetId": aid, "name": aid[:6], "decimals": 8, "quantity": 10**16}


@app.get("/addresses/balance/{addr}")
def balance(addr: str):
    b = 1_000_000 * 10**8
    if addr == TREASURY and now_h() >= START + 28:
        b //= 2
    if addr == ATTACK_POOL:
        b = 100 * 10**8        # what the attack left
    if addr == BUYBACK:
        b = int((5000 + 20 * (now_h() - START)) * 1e8)
    return {"address": addr, "balance": b}


# ── XTN buyback, explain support ───────────────────────────
B58IDX = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def buyback_tx(i):
    t = int((T0 - 3600 + i * 600) * 1000)
    return {"id": "BuyBackTx" + B58IDX[i] + "X" * 34, "type": 16, "version": 2, "sender": SENDERS[8],
            "dApp": BUYBACK, "call": {"function": "buyBack", "args": [{"type": "integer", "value": 200}]},
            "payment": [], "fee": 900000, "feeAssetId": None, "timestamp": t, "height": START - 60 + i * 10,
            "applicationStatus": "succeeded",
            "stateChanges": {"data": [{"key": "lastBuyback", "type": "integer", "value": t}],
                             "transfers": [], "issues": [], "reissues": [], "leases": [], "leaseCancels": [],
                             "sponsorFees": [], "burns": [{"assetId": XTN, "quantity": 1900 * 10**6}],
                             "invokes": [{"dApp": WXPOOL, "call": {"function": "swap", "args": [
                                 {"type": "integer", "value": 0}, {"type": "string", "value": XTN}]},
                                 "payment": [{"assetId": None, "amount": 200 * 10**8}],
                                 "stateChanges": {"transfers": [{"address": BUYBACK, "asset": XTN, "amount": 1900 * 10**6}],
                                                  "data": [], "issues": [], "reissues": [], "burns": [], "invokes": []}}]}}


def n_buybacks():
    return 3 + int((time.time() - T0) // 20)   # a new buyback every 20 s


DAO = "3PEgG7eZHLFhcfsTSaYxgRhZsh4AxMvA4Ms"
DAO_DESTS = ["3PDaoDestOneXXXXXXXXXXXXXXXXXXXXXXX", "3PDaoDestTwoXXXXXXXXXXXXXXXXXXXXXXX"]


def dao_txs():
    """The treasury pays its usual two addresses every 10 s; from t=50 a third, new one too."""
    t = time.time() - T0
    out = []
    for i in range(int(t // 10) + 1):
        dests = DAO_DESTS + (["3PDaoNewDestXXXXXXXXXXXXXXXXXXXXXXX"] if i * 10 >= 50 else [])
        out.append({"id": f"DaoTx{i:04d}" + "X" * 34, "type": 16, "sender": SENDERS[0], "dApp": "3PKeeperXXXXXXXXXXXXXXXXXXXXXXXXXXX",
                    "call": {"function": "processBlocks", "args": []}, "payment": [], "fee": 500000,
                    "timestamp": int((T0 + i * 10) * 1000), "height": START + i * 10, "applicationStatus": "succeeded",
                    "stateChanges": {"transfers": [], "invokes": [{"dApp": DAO, "call": {"function": "claim", "args": []}, "payment": [],
                                     "stateChanges": {"transfers": [{"address": d, "amount": 50 * 10**8, "asset": None} for d in dests],
                                                      "invokes": []}}]}})
    return list(reversed(out))


@app.get("/peers/connected")
def peers_connected():
    vers = ["1.6.7"] * 6 + ["1.6.5"] * 4
    return {"peers": [{"address": f"/10.0.0.{i}:6868", "applicationVersion": v} for i, v in enumerate(vers)]}


@app.get("/transactions/address/{addr}/limit/{n}")
def txs_by_address(addr: str, n: int):
    if addr == BUYBACK:
        return [[buyback_tx(i) for i in reversed(range(n_buybacks()))][:n]]
    if addr.startswith("3PProto"):
        return [proto_txs(addr)]
    if addr == DAO:
        return [dao_txs()]
    if addr == NEU_CONTROL:   # last oracle price update: 764 days ago
        return [[{"id": "OracleTx" + "X" * 36, "type": 16, "sender": SENDERS[0], "dApp": NEU_CONTROL,
                  "call": {"function": "finalizeCurrentPrice", "args": []}, "payment": [], "fee": 500000,
                  "timestamp": int((time.time() - 764 * 86400) * 1000), "height": 1, "applicationStatus": "succeeded"}]]
    blk = make_block(now_h() - 1)["transactions"][:5]
    return [[{**t, "height": now_h() - 1} for t in blk]]


@app.post("/transactions/info")
async def tx_infos(request: Request):
    ids = (await request.json())["ids"]
    known = {t["id"]: t for h in (START + 38, START + 44) for t in attack_txs(h)}
    return [known.get(i) or {"id": i, "type": 16, "sender": SENDERS[0], "dApp": ACTIVE_DAPP, "payment": [],
                             "applicationStatus": "succeeded", "stateChanges": {"transfers": [], "invokes": []}} for i in ids]


@app.get("/transactions/info/{txid}")
def tx_info(txid: str):
    if txid.startswith("BuyBackTx"):
        return buyback_tx(B58IDX.index(txid[9]))
    if txid.startswith("BridgeWithdrawTx"):
        return {"id": txid, "type": 16, "dApp": CHAIN, "sender": SENDERS[11], "call": {"function": "withdraw"},
                "stateChanges": {"transfers": [{"address": SENDERS[11], "asset": UNIT0W, "amount": 1_500_000 * 10**8}]}}
    return None


@app.get("/transactions/unconfirmed/info/{txid}")
def unconfirmed(txid: str):
    return None


@app.get("/blockchain/rewards")
def rewards():
    t = time.time() - T0
    h = now_h()
    total = 10**16 + (h - START) * 600000000 + (100_000 * 10**8 if t >= 60 else 0)   # +100k WAVES from nowhere at t=60
    return {"height": h, "currentReward": 600000000, "xtnBuybackAddress": BUYBACK,
            "daoAddress": "3PEgG7eZHLFhcfsTSaYxgRhZsh4AxMvA4Ms", "totalWavesAmount": total,
            "minIncrement": 50000000, "term": 50000, "nextCheck": START + 1000, "votingIntervalStart": START - 100,
            "votingInterval": 10000, "votingThreshold": 5001,
            "votes": {"increase": 5100 if t >= 45 else 4200 if t >= 35 else 300, "decrease": 120}}


@app.get("/node/version")
def node_version():
    return {"version": "Waves v1.6.7"}


# ── second node: same chain, except a different block during 30–40 s ──
@app.get("/node2/blocks/height")
def n2_height():
    return {"height": now_h()}


@app.get("/node2/blocks/headers/at/{h}")
def n2_header(h: int):
    if h > now_h():
        return None
    t = time.time() - T0
    return {"height": h, "id": ("ForkedOnNode2" + block_id(h))[:44] if 30 <= t < 40 else block_id(h)}


@app.get("/node2/blocks/headers/last")
def n2_last():
    return last()


@app.get("/node2/node/version")
def n2_version():
    return {"version": "Waves v1.6.7"}


# ── GitHub releases ──────────────────────────────────────────
@app.get("/gh/repos/{owner}/{repo}/releases")
def gh_releases(owner: str, repo: str):
    rel = [{"tag_name": "v1.6.7", "body": "Bug fixes.", "html_url": "https://github.com/x/y/releases/v1.6.7",
            "published_at": "2026-11-20T00:00:00Z", "draft": False, "prerelease": False}]
    if repo == "Waves" and time.time() - T0 >= 40:
        rel.insert(0, {"tag_name": "v1.6.8", "body": "This is the MANDATORY release. ALL nodes need to update.",
                       "html_url": "https://github.com/x/y/releases/v1.6.8", "published_at": "2026-12-18T00:00:00Z",
                       "draft": False, "prerelease": False})
    return rel


# ── DefiLlama ────────────────────────────────────────────────
LLAMA = [{"slug": "vires-finance", "name": "Vires Finance", "category": "Lending", "chains": ["Waves"],
          "chainTvls": {"Waves": 4_000_000, "Waves-borrowed": 9_000_000}},
         {"slug": "waves-exchange", "name": "Waves Exchange", "category": "Farm", "chains": ["Waves"],
          "chainTvls": {"Waves": 4_100_000}},
         {"slug": "swop", "name": "Swop", "category": "Dexs", "chains": ["Waves", "UNIT0"],
          "chainTvls": {"Waves": 250_000, "UNIT0": 2_500, "Waves-staking": 20_000}},
         {"slug": "uniswap", "name": "Uniswap", "category": "Dexs", "chains": ["Ethereum"], "chainTvls": {"Ethereum": 5e9}}]


@app.get("/llama/protocols")
def llama_protocols():
    return LLAMA


@app.get("/llama/tvl/{slug}")
def llama_tvl(slug: str):
    base = {"vires-finance": 4_000_000, "waves-exchange": 4_100_000}.get(slug, 1)
    if slug == "vires-finance" and time.time() - T0 >= 50:
        return base * 0.5   # half of Vires' TVL leaves at t=50
    return base


@app.get("/llama/v2/chains")
def llama_chains():
    return [{"name": "Waves", "tvl": 4_700_000}, {"name": "Unit Zero", "tvl": 6_300}, {"name": "Ethereum", "tvl": 6e10}]


# ── exchanges ────────────────────────────────────────────────
@app.get("/ex/gate/api/v4/spot/currencies/{sym}")
def ex_gate(sym: str):
    closed = sym == "WAVES" and time.time() - T0 >= 40
    return {"currency": sym, "delisted": False, "withdraw_disabled": False, "withdraw_delayed": False,
            "deposit_disabled": closed, "trade_disabled": False}


@app.get("/ex/kucoin/api/v3/currencies/{sym}")
def ex_kucoin(sym: str):
    if sym != "WAVES":
        return {"code": "200000", "data": None}
    return {"code": "200000", "data": {"currency": sym, "chains": [{"chainName": "WAVES", "isDepositEnabled": True, "isWithdrawEnabled": True}]}}


@app.get("/ex/htx/v2/reference/currencies")
def ex_htx(currency: str):
    return {"code": 200, "data": [{"currency": currency, "instStatus": "normal",
                                   "chains": [{"chain": currency, "depositStatus": "allowed", "withdrawStatus": "allowed"}]}]}


@app.get("/ex/bithumb/public/assetsstatus/{sym}")
def ex_bithumb(sym: str):
    if sym != "WAVES":
        return {"status": "5600", "message": "unknown"}
    return {"status": "0000", "data": {"withdrawal_status": 1, "deposit_status": 0}}


@app.get("/ex/upbit/v1/market/all")
def ex_upbit():
    return [{"market": "KRW-WAVES", "market_event": {"warning": True, "caution": {}}},
            {"market": "BTC-ETH", "market_event": {"warning": False}}]


@app.get("/_hb")
def heartbeat():
    hb_log.append(time.time())
    return "ok"


@app.get("/_hbcount")
def hb_count():
    return {"n": len(hb_log)}


hb_log: list[float] = []


@app.get("/activation/status")
def activation():
    f21 = "VOTING" if time.time() - T0 < 40 else "APPROVED"
    return {"height": now_h(), "features": [
        {"id": 19, "description": "Block Reward Distribution", "blockchainStatus": "ACTIVATED", "activationHeight": 3_000_000},
        {"id": 20, "description": "Capped XTN buy-back", "blockchainStatus": "ACTIVATED", "activationHeight": 3_100_000},
        {"id": 21, "description": "Cease XTN buy-back", "blockchainStatus": f21},
        {"id": 23, "description": "Boost Block Reward", "blockchainStatus": "ACTIVATED", "activationHeight": 4_000_000},
        {"id": 25, "description": "Deterministic Finality & RIDE V9",
         "blockchainStatus": "VOTING" if time.time() - T0 >= 30 else "UNDEFINED", "supportingBlocks": 3310}],
        "votingInterval": 10000, "votingThreshold": 8000, "nextCheck": START + 1000}


@app.post("/utils/script/evaluate/{addr}")
async def evaluate(addr: str, request: Request):
    expr = (await request.json())["expr"]
    m = re.match(r'swapCalculateREADONLY\((\d+), "([^"]+)", "([^"]+)"\)', expr)
    if not m:
        return {"error": 306, "message": "unknown function"}
    amt, a_in, a_out = int(m.group(1)), m.group(2), m.group(3)
    dec = {XTN: 6, PWR: 8, WXT: 8, UNIT0W: 8, "WAVES": 8}
    units_in = amt / 10 ** dec.get(a_in, 8)
    waves = units_in if a_in == "WAVES" else units_in * POOL_PRICE.get(a_in, 0)
    out_units = waves if a_out == "WAVES" else waves / POOL_PRICE.get(a_out, 1)
    fee = 0.85 if XTN in (a_in, a_out) and time.time() - T0 > 50 else 0.99   # XTN pool drained at t=50
    out = int(out_units * fee * 10 ** dec.get(a_out, 8))
    return {"result": {"type": "Tuple", "value": {"_1": {"type": "Array", "value": []},
                                                    "_2": {"type": "Int", "value": out}}}, "complexity": 1000}


@app.get("/addresses/balance/details/{addr}")
def balance_details(addr: str):
    b = balance(addr)["balance"]
    return {"address": addr, "regular": b, "available": b, "effective": b, "generating": b}


@app.get("/addresses/scriptInfo/{addr}/meta")
def script_meta(addr: str):
    return {"address": addr, "meta": {"version": "2", "callableFuncTypes": {
        "buyBack": [{"name": "maxWaves", "type": "Int"}], "setConfig": [{"name": "k", "type": "String"}]}}}


@app.get("/alias/by-address/{addr}")
def aliases(addr: str):
    return ["alias:W:xtnbuyback"] if addr == BUYBACK else []


@app.get("/alias/by-alias/{name}")
def by_alias(name: str):
    return {"address": BUYBACK} if name == "xtnbuyback" else None


@app.get("/leasing/active/{addr}")
def leases(addr: str):
    return []


@app.get("/assets/balance/{addr}")
def all_balances(addr: str):
    return {"address": addr, "balances": [{"assetId": XTN, "balance": 123 * 10**6}]}


@app.get("/blocks/headers/at/{h}")
def header_at(h: int):
    if h > now_h():
        return None
    b = make_block(h); b.pop("transactions"); b.update(reward=600000000, totalFee=1000000); return b


# ── WavesCap ────────────────────────────────────────────────
WC_PRICES = {"WAVES": ("WAVES", 0.252), XTN: ("XTN", 0.0241), WXT: ("WX", 0.00101), UNIT0W: ("UNIT0", 0.0126),
             "L2MPidXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX": ("L2MP", 0.0001),
             "UsdtPptIdXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX": ("USDT-PPT", 1.0),
             "UsdtUnitIdXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX": ("USDTu", 0.12),
             "PuzzleIdXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX": ("PUZZLE", 11.2)}   # PWR deliberately missing


@app.get("/wc/assets.json")
def wc_assets():
    out = []
    jumped = time.time() - T0 > 50
    for aid, (code, p) in WC_PRICES.items():
        if aid == XTN and jumped:
            p *= 1.10   # XTN +10 % and a volume surge at t=50
        if code == "USDT-PPT" and jumped:
            p = 0.93    # stablecoin loses its peg at t=50
        out.append({"id": aid, "name": code, "shortcode": code, "precision": 8,
                    "data": {"firstPrice_usd": WC_PRICES[aid][1] * 1.05, "lastPrice_usd": p, "firstPrice_waves": 1, "lastPrice_waves": 1},
                    "24h_vol_usd": 3000.0 if aid == XTN and jumped else 0.0 if code == "USDTu" else 300.0})
    for o in out:
        if o["id"] == XTN:
            o.update(circulating=283057524596038, warning="1",
                     warning_info='Warning! Not fully collateralized. <a href="https://wavescap.com/dapps/neutrino">x</a>')
    out.append({"id": "SomeLpToken", "name": "LP", "shortcode": "PZ_LP", "data": {"lastPrice_usd": 0, "firstPrice_usd": 0}})
    return out


@app.get("/wc/dapps.json")
def wc_dapps():
    return [{"name": "Neutrino", "unique_interacting_addresses_7d": 4, "last_totals": {"usd": 8185.9},
             "contract_addresses": {NEU_MAIN: {"name": "Neutrino – XTN Collateral", "totals": {"usd": 4313.7}}}}]


# ── CoinGecko ───────────────────────────────────────────────
@app.get("/cg/coins/list")
def cg_list():
    return [{"id": "neutrino", "symbol": "xtn", "name": "Neutrino Index Token", "platforms": {"waves": XTN}},
            {"id": "power-token", "symbol": "pwr", "name": "Power Token", "platforms": {"waves": PWR}},
            {"id": "waves-exchange", "symbol": "wx", "name": "WX Network Token", "platforms": {"waves": WXT}},
            {"id": "unit0", "symbol": "unit0", "name": "Unit0", "platforms": {"waves": UNIT0W, "ethereum": "0x48"}},
            {"id": "puzzle-swap", "symbol": "puzzle", "name": "Puzzle Swap", "platforms": {"waves": "PuzzleIdXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX"}},
            {"id": "waves", "symbol": "waves", "name": "Waves", "platforms": {}}]


CG_PRICES = {"waves": 0.25, "neutrino": 0.025, "power-token": 25.0, "waves-exchange": 0.001, "unit0": 0.0125, "puzzle-swap": 11.4}


@app.get("/cg/simple/price")
def cg_price(ids: str):
    out = {}
    for i in ids.split(","):
        if i in CG_PRICES:
            out[i] = {"usd": CG_PRICES[i] * (1 + 0.01 * ((time.time() - T0) % 7) / 7), "usd_24h_change": -3.2 if i == "neutrino" else 1.5,
                      "usd_24h_vol": 12345.0, "usd_market_cap": 1e6}
    return out


@app.get("/assets/balance/{addr}/{aid}")
def asset_balance(addr: str, aid: str):
    return {"address": addr, "assetId": aid, "balance": 5000}


# ── Unit Zero JSON-RPC ─────────────────────────────────────
def unit0_height():
    t = time.time() - T0
    if t < 45:
        return 100_000 + int(t)
    if t < 70:
        return 100_045
    return 100_045 + int(t - 70)


def u0_block(n: int) -> dict:
    ts = int(T0 + (n - 100_000)) if n <= 100_045 else int(T0 + 70 + (n - 100_045))
    full = n > 100_045 + 2   # after the stall, every block is full
    return {"number": hex(n), "timestamp": hex(ts), "transactions": ["0x1"] * (n % 3), "miner": f"0xminer{n % 4}",
            "gasLimit": hex(45_000_000), "gasUsed": hex(44_000_000 if full else 1_000_000), "baseFeePerGas": hex(7),
            "withdrawals": [{"index": "0x1"}] if n % 5 == 0 else []}


@app.post("/rpc")
async def rpc(request: Request):
    body = await request.json()
    def one(b):
        n = unit0_height()
        p = (b.get("params") or ["latest"])[0]
        if p != "latest":
            n = min(int(p, 16), n)
        return {"jsonrpc": "2.0", "id": b["id"], "result": u0_block(n)}
    return [one(b) for b in body] if isinstance(body, list) else one(body)


# ── Ecosystem sites ────────────────────────────────────────
from fastapi.responses import HTMLResponse, PlainTextResponse  # noqa: E402
import asyncio  # noqa: E402


@app.get("/site/ok")
def site_ok():
    return HTMLResponse("<html><title>Good DeFi</title><body>Welcome to Good DeFi</body></html>")


@app.get("/site/slow")
async def site_slow():
    await asyncio.sleep(1.2)
    return HTMLResponse("<html><body>Slow but fine</body></html>")


@app.get("/site/flap")
def site_flap():
    """Down between 20 s and 50 s after start, fine otherwise."""
    t = time.time() - T0
    if 20 < t < 50:
        return PlainTextResponse("Bad gateway", status_code=502)
    return HTMLResponse("<html><body>Bridge UI</body></html>")


@app.get("/site/parked")
def site_parked():
    return HTMLResponse('<html><head><script>window.location.href="/lander"</script></head></html>')


@app.get("/site/blocked")
def site_blocked():
    return PlainTextResponse("Forbidden", status_code=403)


# ── Projects on-chain ──────────────────────────────────────
PROTO_OK = "3PProtoOkXXXXXXXXXXXXXXXXXXXXXXXXXX"     # used a minute ago; paused 40 s into the run
PROTO_IDLE = "3PProtoIdleXXXXXXXXXXXXXXXXXXXXXXXX"   # last used 30 h ago


def proto_txs(addr):
    age = 60 if addr == PROTO_OK else 30 * 3600
    t = int((time.time() - age) * 1000)
    return [{"id": "ProtoTx" + addr[2:8] + "X" * 37, "type": 16, "sender": SENDERS[0], "dApp": addr,
             "call": {"function": "deposit", "args": []}, "payment": [], "fee": 500000,
             "timestamp": t, "height": height_at(t / 1000), "applicationStatus": "succeeded"},
            {"id": "ProtoFail" + addr[2:8] + "X" * 35, "type": 16, "sender": SENDERS[1], "dApp": addr,
             "call": {"function": "deposit", "args": []}, "payment": [], "fee": 500000,
             "timestamp": t + 1000, "height": height_at(t / 1000 + 1), "applicationStatus": "script_execution_failed"}][::-1]


NEU_MAIN, NEU_CONTROL, NEU_STAKING = ("3PC9BfRwJWWiw9AREE2B3eWzCks3CYtg4yo", "3P5Bfd58PPfNvBM2Hy8QfbcDqMeNtzg7KfP",
                                     "3PNikM6yp4NqcSU8guxQtmR5onr2D4e8yTJ")
WX_ASSET = "Atqv59EYzjFGuitKVnMRk6H8FukjoV3ktPorbEys25on"


def neutrino_data(addr):
    if addr == NEU_MAIN:
        return [{"key": "is_blocked", "type": "boolean", "value": True},
                {"key": "is_pending_price", "type": "boolean", "value": False},
                {"key": "%s%s__common__basketAssets", "type": "string", "value": f"WAVES__{WX_ASSET}"},
                {"key": "%s%s%s__common__weightByAsset__WAVES", "type": "integer", "value": 250000},
                {"key": f"%s%s%s__common__weightByAsset__{WX_ASSET}", "type": "integer", "value": 250000}]
    if addr == NEU_CONTROL:
        return [{"key": "price", "type": "integer", "value": 1032085},
                {"key": "is_blocked", "type": "boolean", "value": False},
                {"key": "is_blocked_reason", "type": "string",
                 "value": "Planned shutdown to invest XTN treasury funds into the Waves Index (WIND) pool"}]
    if addr == NEU_STAKING:
        return [{"key": "%s%s__stats__activeTotalLocked", "type": "integer", "value": 40488208096712},
                {"key": "%s%s__stats__activeUsersCount", "type": "integer", "value": 4262}]
    return None


def proto_data(addr):
    if addr == PROTO_OK:
        return [{"key": "PAUSED", "type": "boolean", "value": time.time() - T0 > 40}]
    return []
