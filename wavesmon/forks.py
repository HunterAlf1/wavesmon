"""Investigates a "this block doesn't follow the one we stored" mismatch and writes a report.

On Waves the newest block keeps growing (microblocks) and gets a new id each time, so reading it
too early and then seeing the finished version looks like a fork but isn't. A real fork (rollback)
means the chain dropped blocks: a different generator, or more than one block replaced.

The report compares what we had stored with what the chain says now, block by block, and says
what happened to every transaction that was in one version and not the other."""
from __future__ import annotations

import json
import logging
import time

from .known import label

log = logging.getLogger("forks")

MAX_DEPTH = 100          # Waves can roll back at most 100 blocks


class ForkInspector:
    def __init__(self, cfg, db, waves):
        self.cfg, self.db, self.waves = cfg, db, waves
        self.recent_txids: dict[int, list[str]] = {}     # height → tx ids as we stored the block
        self.names: dict[str, str | None] = {}

    def remember(self, height: int, block: dict) -> None:
        """Keep the tx ids of recent blocks, so a later mismatch can say which transactions moved."""
        self.recent_txids[height] = [t.get("id") for t in block.get("transactions", [])]
        for h in [h for h in self.recent_txids if h < height - 300]:
            del self.recent_txids[h]

    async def name(self, addr: str | None) -> str | None:
        """A readable name for a block generator: watch list / known list, else its first alias."""
        if not addr:
            return None
        if addr not in self.names:
            n = label(addr, self.cfg)
            if not n:
                try:
                    aliases = await self.waves.get(f"/alias/by-address/{addr}") or []
                    n = aliases[0].split(":", 2)[-1] if aliases else None
                except Exception:
                    n = None
            self.names[addr] = n
        return self.names[addr]

    async def side(self, b: dict | None, txids: list[str] | None) -> dict | None:
        if not b:
            return None
        return {"id": b.get("id"), "generator": b.get("generator"), "generator_name": await self.name(b.get("generator")),
                "ts": b.get("ts") or (b.get("timestamp", 0) / 1000),
                "tx_count": next((v for v in (b.get("tx_count"), b.get("transactionCount"),
                                              len(b["transactions"]) if "transactions" in b else None) if v is not None), None),
                "reference": b.get("reference"), "txids": txids}

    async def investigate(self, h0: int, trigger: dict | None = None, stored_hint: str | None = None) -> dict:
        """h0: the height whose stored block the chain no longer agrees with.
        trigger: the new block at h0+1 that pointed elsewhere (None when re-checking an old event)."""
        now = time.time()
        pairs = []
        for h in range(h0, max(h0 - MAX_DEPTH, 0), -1):
            row = self.db.conn.execute("SELECT * FROM blocks WHERE height=?", (h,)).fetchone()
            stored = dict(row) if row else None
            canon = await self.waves.block_at(h)
            if not canon:
                if h == h0:   # no answer is not "all fine": say we couldn't check
                    raise RuntimeError(f"the node didn't return block {h:,}; try again in a minute")
                break
            hint_differs = h == h0 and stored_hint and not canon["id"].startswith(stored_hint)
            if hint_differs and (not stored or stored["id"] == canon["id"]):
                # our copy was overwritten since; only the event's text remembers which block we had
                stored = {"id": stored_hint + "…", "generator": None, "ts": None, "tx_count": None}
            elif not stored or stored["id"] == canon["id"]:
                break
            canon_ids = [t.get("id") for t in canon.get("transactions", [])]
            pairs.append({"height": h,
                          "stored": await self.side(stored, self.recent_txids.get(h)),
                          "canonical": await self.side(canon, canon_ids)})

        depth = len(pairs)
        if depth == 0:
            verdict, summary = "resolved", ("The chain and the stored block agree again; nothing to compare. "
                                            "Most likely the block was re-read while it was still growing.")
        else:
            top = pairs[0]
            same_gen = all(p["stored"]["generator"] in (None, p["canonical"]["generator"]) for p in pairs)
            grew = all((p["stored"]["tx_count"] or 0) <= (p["canonical"]["tx_count"] or 0) for p in pairs)
            ids_kept = all(not p["stored"]["txids"] or set(p["stored"]["txids"]) <= set(p["canonical"]["txids"] or [])
                           for p in pairs)
            limited = any(p["stored"]["generator"] is None for p in pairs)
            if depth == 1 and limited:
                verdict = "likely_microblock"
                summary = (f"Probably not a fork. Only block {top['height']:,} differed, and the chain is continuous "
                           f"around it. This event is from before the monitor kept full details, so the version it had "
                           f"read (id {top['stored']['id']}) can't be compared transaction by transaction any more. "
                           f"Every such mismatch since then was either a block read while still growing "
                           f"(microblocks) or would show here as a real rollback.")
            elif depth == 1 and same_gen and grew and ids_kept:
                verdict = "microblock"
                summary = (f"Not a fork. Block {top['height']:,} was read while it was still the newest block and "
                           f"still growing: on Waves the block generator keeps adding transactions (microblocks) "
                           f"for about a minute, and every addition gives the block a new id. The finished block has "
                           f"the same generator and parent and {top['canonical']['tx_count']} transactions "
                           f"(we had read {top['stored']['tx_count'] if top['stored']['tx_count'] is not None else 'fewer'}). "
                           f"No transaction was lost.")
            else:
                verdict = "fork"
                why = []
                if not same_gen:
                    why.append("a different node produced the block")
                if depth > 1:
                    why.append(f"{depth} blocks were replaced")
                if not ids_kept:
                    why.append("transactions disappeared from the block")
                summary = (f"Real rollback: the chain switched to another branch at height {pairs[-1]['height']:,} "
                           f"({', '.join(why) or 'the block was replaced'}). {depth} block{'s' if depth > 1 else ''} "
                           f"deep. Transactions that were in the dropped version are listed below with where they are now.")
        # what happened to transactions that were only in the stored version
        moved = []
        for p in pairs:
            gone = set(p["stored"]["txids"] or []) - set(p["canonical"]["txids"] or [])
            for txid in list(gone)[:40]:
                info = await self.waves.tx_info(txid)
                moved.append({"id": txid, "from_height": p["height"],
                              "now_height": (info or {}).get("height"),
                              "status": "included in block " + f"{info['height']:,}" if info and info.get("height")
                              else "dropped (not on the chain now)"})
            p["only_stored"] = sorted(gone)
            p["only_canonical"] = (sorted(set(p["canonical"]["txids"] or []) - set(p["stored"]["txids"] or []))
                                   if p["stored"]["txids"] else [])
        node = getattr(self.waves, "last_used", None)
        report = {"height": h0, "detected": now, "verdict": verdict, "summary": summary, "depth": depth,
                  "blocks": pairs, "moved_txs": moved, "node": node,
                  "trigger": {"height": trigger.get("height"), "id": trigger.get("id"),
                              "reference": trigger.get("reference")} if trigger else None,
                  "tx_ids_known": any(p["stored"]["txids"] for p in pairs)}
        return report

    def save(self, report: dict) -> int:
        cur = self.db.conn.execute("INSERT INTO forks (ts, height, verdict, report) VALUES (?,?,?,?)",
                                   (report["detected"], report["height"], report["verdict"], json.dumps(report)))
        return cur.lastrowid

    def get(self, fork_id: int) -> dict | None:
        row = self.db.conn.execute("SELECT report FROM forks WHERE id=?", (fork_id,)).fetchone()
        return json.loads(row[0]) if row else None

    async def for_event(self, event: dict) -> dict:
        """Report behind a fork event: the saved one, or worked out now for events from before reports."""
        ref = event.get("ref") or ""
        if ref.startswith("fork:"):
            r = self.get(int(ref[5:]))
            if r:
                return r
        import re
        m = re.search(r"height (\d+)", event.get("title", ""))
        if not m:
            raise ValueError("not a fork event")
        hint = re.search(r"Stored block (\w+)", event.get("body") or "")
        r = await self.investigate(int(m.group(1)), stored_hint=hint.group(1) if hint else None)
        r["detected"] = event["ts"]
        r["rechecked"] = time.time()
        return r
