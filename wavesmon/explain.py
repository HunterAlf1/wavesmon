"""Turn a TX ID, address, asset ID, alias or block height into a plain-language explanation.

Output is JSON for the dashboard. Text may contain references like [[a:3P…]] (address) and
[[t:TXID]] (transaction) which the page renders as explorer links with friendly names."""
from __future__ import annotations

import base64
import re
import time
from collections import defaultdict
from datetime import datetime, timezone

from .assets import WAVES, AssetCache
from .known import KNOWN, label

B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
ADDR_RE = re.compile(r"^3P[1-9A-HJ-NP-Za-km-z]{33}$")
ID_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
ALIAS_RE = re.compile(r"^[a-z0-9\-.@_]{4,30}$")

TYPES = {1: "Genesis", 2: "Payment", 3: "Issue token", 4: "Transfer", 5: "Reissue token",
         6: "Burn token", 7: "Exchange (DEX trade)", 8: "Lease", 9: "Lease cancel",
         10: "Create alias", 11: "Mass transfer", 12: "Data", 13: "Set script",
         14: "Sponsor fee", 15: "Set asset script", 16: "Invoke script (dApp call)",
         17: "Update asset info", 18: "Ethereum-format transaction"}


def A(addr) -> str:
    return f"[[a:{addr}]]" if addr else "?"


def T(txid) -> str:
    return f"[[t:{txid}]]"


def when(ms) -> str:
    if not ms:
        return "—"
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def b58decode(s: str) -> bytes:
    n = 0
    for c in s:
        n = n * 58 + B58.index(c)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\0" * (len(s) - len(s.lstrip("1"))) + raw


def attachment_text(att: str | None) -> str | None:
    if not att:
        return None
    try:
        txt = b58decode(att).decode("utf-8")
        return txt if txt.isprintable() else None
    except Exception:
        return None


def fmt_arg(a: dict) -> str:
    t, v = a.get("type"), a.get("value")
    if t == "list":
        return "[" + ", ".join(fmt_arg(x) for x in v or []) + "]"
    if t == "string":
        return f'"{v}"' if len(str(v)) <= 80 else f'"{str(v)[:77]}…"'
    if t == "binary":
        return str(v)[:20] + ("…" if len(str(v)) > 20 else "")
    return str(v).lower() if t == "boolean" else str(v)


class Flows:
    """Net balance change per (address, asset) across a transaction and its nested calls."""

    def __init__(self):
        self.delta = defaultdict(lambda: defaultdict(int))
        self.burned = defaultdict(int)
        self.minted = defaultdict(int)

    def move(self, frm, to, asset, amount):
        asset = asset or WAVES
        if frm:
            self.delta[frm][asset] -= amount
        if to:
            self.delta[to][asset] += amount

    def rows(self):
        for addr, assets in self.delta.items():
            for asset, v in assets.items():
                if v:
                    yield addr, asset, v


class Explainer:
    def __init__(self, cfg, waves, assets: AssetCache):
        self.cfg, self.waves, self.assets = cfg, waves, assets

    # ── entry point ────────────────────────────────────────
    async def explain(self, q: str) -> dict:
        q = (q or "").strip()
        # accept explorer links: take the last path segment
        if "/" in q:
            q = [p for p in q.split("?")[0].split("/") if p][-1]
        if q.startswith("alias:"):
            q = q.split(":", 2)[-1]
        try:
            if ADDR_RE.match(q):
                return await self.address(q)
            if q.isdigit():
                return await self.block(int(q))
            if ID_RE.match(q):
                info = await self.waves.tx_info(q)
                if info:
                    return await self.transaction(info)
                asset = await self.waves.asset(q)
                if asset:
                    return await self.asset(asset)
                pending = await self.waves.get(f"/transactions/unconfirmed/info/{q}")
                if pending:
                    out = await self.transaction(pending)
                    out["summary"].insert(0, "⏳ Not in a block yet — this transaction is still pending.")
                    return out
            if ALIAS_RE.match(q):
                res = await self.waves.get(f"/alias/by-alias/{q}")
                if res and res.get("address"):
                    out = await self.address(res["address"])
                    out["summary"].insert(0, f'"{q}" is an alias of {A(res["address"])}.')
                    return out
        except Exception as e:
            return {"kind": "error", "query": q, "title": "Couldn't look that up",
                    "summary": [f"The Waves node returned an error: {e}"], "sections": []}
        return {"kind": "not_found", "query": q, "title": "Nothing found",
                "summary": ["That isn't a Waves mainnet address, transaction, asset, alias or block "
                            "height the node knows about. Addresses start with 3P; transaction "
                            "and asset IDs are 32–44 characters."], "sections": []}

    # ── transactions ───────────────────────────────────────
    async def transaction(self, tx: dict) -> dict:
        t = tx.get("type")
        sender = tx.get("sender")
        fee_s = await self.assets.fmt(tx.get("feeAssetId"), tx.get("fee", 0))
        status = tx.get("applicationStatus", "succeeded")
        flows = Flows()
        flows.move(sender, None, tx.get("feeAssetId"), tx.get("fee", 0))
        summary, sections, effects = [], [], []

        head = await self.headline(tx, flows, effects, sections)
        summary.append(head)
        if status == "script_execution_failed":
            err = (tx.get("stateChanges") or {}).get("error") or {}
            summary.append("❌ The dApp call FAILED"
                           + (f": {err.get('text')}" if err.get("text") else "")
                           + f". Nothing changed except the {fee_s} fee, which was still charged.")
            flows = Flows()
            flows.move(sender, None, tx.get("feeAssetId"), tx.get("fee", 0))
            effects = []
        elif status == "elided":
            summary.append("This transaction was elided (skipped by the network); only the fee was taken.")

        for addr in {tx.get("dApp"), tx.get("recipient"), sender}:
            k = KNOWN.get(addr or "")
            if k:
                summary.append(f"ℹ️ {A(addr)} is {k['name']}: {k['note']}")

        # A transaction's own timestamp is set by the sender and may lag the block by up to 2 hours.
        block_ms = None
        if tx.get("height"):
            try:
                block_ms = (await self.waves.get(f"/blocks/headers/at/{tx['height']}") or {}).get("timestamp")
            except Exception:
                pass   # fall back to the signed time
        when_s = when(block_ms or tx.get("timestamp"))
        if block_ms and tx.get("timestamp") and abs(block_ms - tx["timestamp"]) > 120_000:
            when_s += f" (signed with {when(tx['timestamp'])})"
        basics = [("Type", f"{TYPES.get(t, t)} (type {t}, version {tx.get('version', '—')})"),
                  ("When", when_s),
                  ("Block", str(tx.get("height", "pending"))),
                  ("Status", {"succeeded": "✅ Succeeded", "script_execution_failed": "❌ Failed",
                              "elided": "Elided"}.get(status, status)),
                  ("Sender", A(sender)), ("Fee", fee_s), ("Transaction ID", T(tx["id"]))]
        sections.insert(0, {"title": "Basics", "rows": basics})
        if effects:
            sections.append({"title": "What the contract did", "lines": effects[:200]
                             + ([f"… {len(effects) - 200} more effects not shown"] if len(effects) > 200 else [])})
        per_addr: dict[str, list[str]] = {}
        for addr, asset, v in flows.rows():
            per_addr.setdefault(addr, []).append(await self.assets.fmt(asset, v, signed=True))
        rows = [[A(addr), " · ".join(ch)]
                for addr, ch in sorted(per_addr.items(), key=lambda kv: (kv[0] != sender, kv[0]))]
        if rows:
            sections.append({"title": "Net balance changes (who gained / lost what)",
                             "table": {"cols": ["Address", "Change"], "rows": rows[:100]}})
        burned = [await self.assets.fmt(a, q) for a, q in flows.burned.items() if q]
        if burned:
            summary.append("🔥 Burned (destroyed for good): " + ", ".join(burned) + ".")
        return {"kind": "transaction", "query": tx["id"], "title": TYPES.get(t, f"Type {t}"),
                "summary": summary, "sections": sections, "flows": rows, "status": status}

    async def headline(self, tx: dict, flows: Flows, effects: list, sections: list) -> str:
        t, s = tx.get("type"), tx.get("sender")
        F = self.assets.fmt
        if t == 4:
            to = await self.waves.resolve_alias(tx.get("recipient"))
            flows.move(s, to, tx.get("assetId"), tx.get("amount", 0))
            msg = f"{A(s)} sent {await F(tx.get('assetId'), tx.get('amount'))} to {A(to)}."
            att = attachment_text(tx.get("attachment"))
            return msg + (f' Attached note: "{att}".' if att else "")
        if t == 11:
            asset = tx.get("assetId")
            rows = []
            for tr in tx.get("transfers", []):
                to = await self.waves.resolve_alias(tr.get("recipient"))
                flows.move(s, to, asset, tr.get("amount", 0))
                if len(rows) < 50:
                    rows.append([A(to), await F(asset, tr.get("amount", 0))])
            sections.append({"title": "Recipients", "table": {"cols": ["To", "Amount"], "rows": rows}})
            return (f"{A(s)} sent {await F(asset, tx.get('totalAmount', 0))} in total to "
                    f"{tx.get('transferCount', len(tx.get('transfers', [])))} recipients in one go.")
        if t == 3:
            q = tx.get("quantity", 0)
            aid = tx.get("assetId") or tx.get("id")
            flows.move(None, s, aid, q)
            d = tx.get("decimals", 0)
            kind = "an NFT" if q == 1 and d == 0 and not tx.get("reissuable") else "a new token"
            return (f'{A(s)} created {kind} "{tx.get("name")}": supply {q / 10 ** d:,.{d}f}, '
                    f"{d} decimals, {'can' if tx.get('reissuable') else 'cannot'} be minted further"
                    f"{', with an asset script' if tx.get('script') else ''}.")
        if t == 5:
            flows.move(None, s, tx.get("assetId"), tx.get("quantity", 0))
            flows.minted[tx.get("assetId")] += tx.get("quantity", 0)
            return (f"{A(s)} minted {await F(tx.get('assetId'), tx.get('quantity'))} more"
                    f"{'' if tx.get('reissuable') else ' and locked the token against any further minting'}.")
        if t == 6:
            amt = tx.get("amount", tx.get("quantity", 0))
            flows.move(s, None, tx.get("assetId"), amt)
            flows.burned[tx.get("assetId")] += amt
            return f"{A(s)} burned (destroyed) {await F(tx.get('assetId'), amt)}."
        if t == 7:
            return await self.exchange(tx, flows)
        if t == 8:
            to = await self.waves.resolve_alias(tx.get("recipient"))
            return (f"{A(s)} leased {await F(None, tx.get('amount'))} to node {A(to)}. The WAVES stay "
                    "in the sender's wallet but count towards that node's mining power.")
        if t == 9:
            lease = tx.get("lease") or {}
            amt = await F(None, lease["amount"]) if lease.get("amount") else "a lease"
            to = await self.waves.resolve_alias(lease.get("recipient"))
            return f"{A(s)} cancelled {amt} leased to {A(to) if to else 'a node'}."
        if t == 10:
            return f'{A(s)} registered the alias "{tx.get("alias")}" for its address.'
        if t == 12:
            rows = []
            for e in tx.get("data", []):
                rows.append([e.get("key"), e.get("type") or "—",
                             "🗑 deleted" if e.get("value") is None else str(e.get("value"))[:120]])
            sections.append({"title": "Data entries written",
                             "table": {"cols": ["Key", "Type", "Value"], "rows": rows[:200]}})
            return f"{A(s)} wrote {len(rows)} entr{'y' if len(rows) == 1 else 'ies'} to its own data storage."
        if t == 13:
            if not tx.get("script"):
                return f"{A(s)} REMOVED its account script; it's now a plain wallet."
            return (f"{A(s)} installed or replaced its account script "
                    f"({len(tx['script']) * 3 // 4:,} bytes). Smart contracts change behaviour this way — "
                    "add the address to Watched contracts to get the code diff.")
        if t == 14:
            asset = tx.get("assetId")
            if tx.get("minSponsoredAssetFee"):
                return (f"{A(s)} turned on fee sponsorship for {(await self.assets.get(asset))['name']}: "
                        f"users can pay fees in it ({await F(asset, tx['minSponsoredAssetFee'])} per 0.001 WAVES), "
                        "and the sponsor pays WAVES on their behalf.")
            return f"{A(s)} turned off fee sponsorship for {(await self.assets.get(asset))['name']}."
        if t == 15:
            return (f"{A(s)} changed the asset script of {(await self.assets.get(tx.get('assetId')))['name']}, "
                    "which controls what can be done with that token.")
        if t == 17:
            return (f"{A(s)} renamed a token to \"{tx.get('name')}\""
                    f" and updated its description.")
        if t == 16:
            return await self.invoke(tx, flows, effects)
        if t == 18:
            pl = tx.get("payload") or {}
            if pl.get("type") == "transfer":
                flows.move(s, pl.get("recipient"), pl.get("asset"), pl.get("amount", 0))
                return (f"{A(s)} (via MetaMask/Ethereum format) sent "
                        f"{await F(pl.get('asset'), pl.get('amount'))} to {A(pl.get('recipient'))}.")
            if pl.get("type") == "invocation":
                fake = {**tx, "dApp": pl.get("dApp"), "call": pl.get("call"),
                        "payment": pl.get("payment", []), "stateChanges": pl.get("stateChanges")}
                return "(Ethereum format) " + await self.invoke(fake, flows, effects)
            return f"{A(s)} sent an Ethereum-format transaction."
        if t in (1, 2):
            flows.move(s, tx.get("recipient"), None, tx.get("amount", 0))
            return f"{'Genesis allocation' if t == 1 else 'Payment'} of {await F(None, tx.get('amount'))} to {A(tx.get('recipient'))}."
        return f"{A(s)} sent a type-{t} transaction."

    async def exchange(self, tx: dict, flows: Flows) -> str:
        o1, o2 = tx.get("order1", {}), tx.get("order2", {})
        buy, sell = (o1, o2) if o1.get("orderType") == "buy" else (o2, o1)
        pair = o1.get("assetPair", {})
        amount_a, price_a = pair.get("amountAsset"), pair.get("priceAsset")
        ad = (await self.assets.get(amount_a))["decimals"]
        pd = (await self.assets.get(price_a))["decimals"]
        amt = tx.get("amount", 0)
        raw_price = tx.get("price", 0)
        price = raw_price / 1e8 if tx.get("version", 1) >= 3 else raw_price / 10 ** (8 + pd - ad)
        total_raw = round(amt / 10 ** ad * price * 10 ** pd)
        buyer, seller = buy.get("sender"), sell.get("sender")
        flows.move(seller, buyer, amount_a, amt)
        flows.move(buyer, seller, price_a, total_raw)
        for o, k in ((buy, "buyMatcherFee"), (sell, "sellMatcherFee")):
            flows.move(o.get("sender"), tx.get("sender"), o.get("matcherFeeAssetId"), tx.get(k, 0))
        pname = (await self.assets.get(price_a))["name"]
        return (f"DEX trade settled by the matcher {A(tx.get('sender'))}: {A(buyer)} bought "
                f"{await self.assets.fmt(amount_a, amt)} from {A(seller)} at {price:,.8g} {pname} each "
                f"({await self.assets.fmt(price_a, total_raw)} in total).")

    async def invoke(self, tx: dict, flows: Flows, effects: list) -> str:
        s = tx.get("sender")
        dapp = await self.waves.resolve_alias(tx.get("dApp"))
        call = tx.get("call") or {"function": "default", "args": []}
        args = ", ".join(fmt_arg(a) for a in call.get("args", []))
        pays = [await self.assets.fmt(p.get("assetId"), p.get("amount")) for p in tx.get("payment") or []]
        msg = (f"{A(s)} called {call.get('function')}({args}) on the smart contract {A(dapp)}"
               + (f", paying {', '.join(pays)}" if pays else "") + ".")
        await self.walk(dapp, s, tx.get("payment") or [], tx.get("stateChanges") or {}, flows, effects, 0)
        # one-line outcome for the caller
        got = [await self.assets.fmt(a, v, signed=True) for a, v in flows.delta.get(s, {}).items()
               if v and not (a == (tx.get("feeAssetId") or WAVES) and v == -tx.get("fee", 0))]
        if got:
            msg += f" Net result for the caller: {', '.join(got)} (fee included)."
        return msg

    async def walk(self, dapp, caller, payments, sc, flows: Flows, effects: list, depth: int):
        pad = "    " * depth
        for p in payments:
            flows.move(caller, dapp, p.get("assetId"), p.get("amount", 0))
        for tr in sc.get("transfers", []):
            to = await self.waves.resolve_alias(tr.get("address"))
            flows.move(dapp, to, tr.get("asset"), tr.get("amount", 0))
            effects.append(f"{pad}• {A(dapp)} sent {await self.assets.fmt(tr.get('asset'), tr.get('amount'))} to {A(to)}")
        for i in sc.get("issues", []):
            flows.move(None, dapp, i.get("assetId"), i.get("quantity", 0))
            d = i.get("decimals", 0)
            effects.append(f'{pad}• {A(dapp)} issued a new token "{i.get("name")}" '
                           f"({i.get('quantity', 0) / 10 ** d:,.{d}f})")
        for r in sc.get("reissues", []):
            flows.move(None, dapp, r.get("assetId"), r.get("quantity", 0))
            flows.minted[r.get("assetId")] += r.get("quantity", 0)
            effects.append(f"{pad}• {A(dapp)} minted {await self.assets.fmt(r.get('assetId'), r.get('quantity'))}")
        for b in sc.get("burns", []):
            flows.move(dapp, None, b.get("assetId"), b.get("quantity", 0))
            flows.burned[b.get("assetId")] += b.get("quantity", 0)
            effects.append(f"{pad}• 🔥 {A(dapp)} burned {await self.assets.fmt(b.get('assetId'), b.get('quantity'))}")
        for l in sc.get("leases", []):
            effects.append(f"{pad}• {A(dapp)} leased {await self.assets.fmt(None, l.get('amount'))} to {A(l.get('recipient'))}")
        for lc in sc.get("leaseCancels", []):
            effects.append(f"{pad}• {A(dapp)} cancelled lease {str(lc.get('id', ''))[:10]}…")
        for sp in sc.get("sponsorFees", []):
            effects.append(f"{pad}• {A(dapp)} changed fee sponsorship of {(await self.assets.get(sp.get('assetId')))['name']}")
        data = sc.get("data", [])
        for e in data[:25]:
            v = "🗑 deleted" if e.get("value") is None else str(e.get("value"))[:100]
            effects.append(f"{pad}• {A(dapp)} set {e.get('key')} = {v}")
        if len(data) > 25:
            effects.append(f"{pad}• … and {len(data) - 25} more data entries")
        for inv in sc.get("invokes", []):
            sub = await self.waves.resolve_alias(inv.get("dApp"))
            call = inv.get("call") or {}
            pays = [await self.assets.fmt(p.get("assetId"), p.get("amount")) for p in inv.get("payment") or []]
            effects.append(f"{pad}↳ {A(dapp)} called {call.get('function', 'default')}"
                           f"({', '.join(fmt_arg(a) for a in call.get('args', []))}) on {A(sub)}"
                           + (f" paying {', '.join(pays)}" if pays else ""))
            await self.walk(sub, dapp, inv.get("payment") or [], inv.get("stateChanges") or {},
                            flows, effects, depth + 1)
        if sc.get("error"):
            effects.append(f"{pad}❌ error: {sc['error'].get('text')}")

    # ── addresses ──────────────────────────────────────────
    async def address(self, addr: str) -> dict:
        w = self.waves
        bal = await w.get(f"/addresses/balance/details/{addr}") or {}
        info = await w.script_info(addr)
        meta = (await w.get(f"/addresses/scriptInfo/{addr}/meta") or {}).get("meta", {}) if info.get("script") else {}
        aliases = await w.get(f"/alias/by-address/{addr}") or []
        txs = await w.get(f"/transactions/address/{addr}/limit/20") or [[]]
        txs = txs[0] if txs and isinstance(txs[0], list) else txs
        leases = await w.get(f"/leasing/active/{addr}") or []
        ab = (await w.get(f"/assets/balance/{addr}") or {}).get("balances", [])

        fmt = self.assets.fmt
        is_dapp = bool(info.get("script"))
        callables = sorted((meta.get("callableFuncTypes") or {}).keys())
        name = label(addr, self.cfg)
        summary = []
        kind = ("a smart contract (dApp)" if callables else "a smart account (scripted wallet)") if is_dapp \
            else "a regular wallet"
        summary.append(f"{A(addr)} is {kind}"
                       + (f' known here as "{name}"' if name else "")
                       + f", holding {await fmt(None, bal.get('regular', 0))}.")
        if KNOWN.get(addr):
            summary.append(f"ℹ️ {KNOWN[addr]['note']}")
        leased_in = bal.get("effective", 0) - (bal.get("regular", 0) - sum(
            l.get("amount", 0) for l in leases if l.get("sender") == addr))
        if leased_in > 0:
            summary.append(f"⛏ {await fmt(None, leased_in)} is leased to it by others — "
                           "it's most likely a mining node.")
        out_l = [l for l in leases if l.get("sender") == addr]
        in_l = [l for l in leases if l.get("recipient") == addr]
        if out_l:
            summary.append(f"It leases {await fmt(None, sum(l.get('amount', 0) for l in out_l))} "
                           f"to {len({l.get('recipient') for l in out_l})} node(s).")
        if in_l:
            summary.append(f"{len(in_l)} active leases point to it, worth "
                           f"{await fmt(None, sum(l.get('amount', 0) for l in in_l))}.")
        if txs:
            summary.append(f"Last activity: {when(txs[0].get('timestamp'))}.")
        if is_dapp:
            summary.append("Add it to Watched contracts to be alerted when its code or settings change."
                           if addr not in self.cfg.watched_addresses else "✅ It's on your watch list.")

        sections = [{"title": "Balances", "rows": [
            ("WAVES (total)", await fmt(None, bal.get("regular", 0))),
            ("Available to spend", await fmt(None, bal.get("available", 0))),
            ("Effective (incl. leases in)", await fmt(None, bal.get("effective", 0))),
            ("Generating", await fmt(None, bal.get("generating", 0))),
            ("Aliases", ", ".join(a.split(":")[-1] for a in aliases) or "—"),
            ("Script", f"yes — complexity {info.get('complexity', 0)}" if is_dapp else "none")]}]
        held = [b for b in ab if b.get("balance")][:20]
        rows = [[(await self.assets.get(b["assetId"]))["name"], await fmt(b["assetId"], b["balance"]),
                 f"[[s:{b['assetId']}]]"] for b in held]
        if rows:
            sections.append({"title": f"Tokens held ({len([b for b in ab if b.get('balance')])} total, first 20)",
                             "table": {"cols": ["Token", "Balance", "Asset ID"], "rows": rows}})
        if callables:
            sections.append({"title": f"Callable functions ({len(callables)})",
                             "lines": [f"• {fn}({', '.join(a.get('name', '') for a in meta['callableFuncTypes'][fn])})"
                                       for fn in callables]})
        recent = []
        for tx in txs[:20]:
            recent.append([when(tx.get("timestamp"))[:16], TYPES.get(tx.get("type"), tx.get("type")),
                           await self.one_liner(tx, addr), T(tx["id"])])
        if recent:
            sections.append({"title": "Recent transactions",
                             "table": {"cols": ["When", "Type", "What", "TX"], "rows": recent}})
        return {"kind": "address", "query": addr, "title": name or "Address",
                "summary": summary, "sections": sections, "watchable": not addr in self.cfg.watched_addresses}

    async def one_liner(self, tx: dict, me: str) -> str:
        t, s = tx.get("type"), tx.get("sender")
        F = self.assets.fmt
        failed = " ❌ failed" if tx.get("applicationStatus") == "script_execution_failed" else ""
        if t == 4:
            to = tx.get("recipient")
            return (f"sent {await F(tx.get('assetId'), tx.get('amount'))} to {A(to)}" if s == me
                    else f"received {await F(tx.get('assetId'), tx.get('amount'))} from {A(s)}")
        if t == 16:
            fn = (tx.get("call") or {}).get("function", "default")
            pays = ", ".join([await F(p.get("assetId"), p.get("amount")) for p in tx.get("payment") or []])
            if s == me:
                return f"called {fn}() on {A(tx.get('dApp'))}" + (f" paying {pays}" if pays else "") + failed
            return f"{A(s)} called {fn}()" + (f" paying {pays}" if pays else "") + failed
        if t == 11:
            return f"mass transfer of {await F(tx.get('assetId'), tx.get('totalAmount', 0))} by {A(s)}"
        if t == 7:
            return "DEX trade"
        if t == 8:
            return f"lease of {await F(None, tx.get('amount'))} → {A(tx.get('recipient'))}"
        if t == 9:
            return "lease cancelled"
        if t == 13:
            return "script removed" if not tx.get("script") else "script set / changed"
        if t in (5, 6):
            amt = tx.get("quantity") if t == 5 else tx.get("amount", tx.get("quantity"))
            return f"{'minted' if t == 5 else 'burned'} {await F(tx.get('assetId'), amt)}"
        if t == 12:
            return f"wrote {len(tx.get('data', []))} data entries"
        return TYPES.get(t, f"type {t}")

    # ── assets & blocks ────────────────────────────────────
    async def asset(self, d: dict) -> dict:
        dec = d.get("decimals", 0)
        q = d.get("quantity", 0) / 10 ** dec
        summary = [f'"{d.get("name")}" is a token issued by {A(d.get("issuer"))} on {when(d.get("issueTimestamp"))} '
                   f"(block {d.get('issueHeight')}). Supply: {q:,.{min(dec, 8)}f}, {dec} decimals; "
                   f"{'more can be minted' if d.get('reissuable') else 'supply is fixed (not reissuable)'}"
                   f"{'; it has an asset script controlling transfers' if d.get('scripted') else ''}"
                   f"{'; fees can be paid in it (sponsored)' if d.get('minSponsoredAssetFee') else ''}."]
        if d.get("description"):
            summary.append(f"Description: {d['description'][:400]}")
        rows = [("Asset ID", f"[[s:{d.get('assetId')}]]"), ("Issuer", A(d.get("issuer"))),
                ("Supply", f"{q:,.{min(dec, 8)}f}"), ("Decimals", str(dec)),
                ("Reissuable", "yes" if d.get("reissuable") else "no"),
                ("Scripted", "yes" if d.get("scripted") else "no")]
        return {"kind": "asset", "query": d.get("assetId"), "title": d.get("name", "Token"),
                "summary": summary, "sections": [{"title": "Token details", "rows": rows}]}

    async def block(self, h: int) -> dict:
        b = await self.waves.get(f"/blocks/headers/at/{h}")
        if not b:
            return {"kind": "not_found", "query": str(h), "title": "No such block",
                    "summary": [f"Block {h} doesn't exist yet."], "sections": []}
        summary = [f"Block {h} was generated by {A(b.get('generator'))} on {when(b.get('timestamp'))} "
                   f"with {b.get('transactionCount', 0)} transactions; reward "
                   f"{await self.assets.fmt(None, b.get('reward', 0))}, fees "
                   f"{await self.assets.fmt(None, b.get('totalFee', 0))}."]
        return {"kind": "block", "query": str(h), "title": f"Block {h}", "summary": summary,
                "sections": [{"title": "Block", "rows": [("Height", str(h)), ("Generator", A(b.get("generator"))),
                                                          ("Time", when(b.get("timestamp"))),
                                                          ("Transactions", str(b.get("transactionCount", 0))),
                                                          ("ID", str(b.get("id")))]}]}
