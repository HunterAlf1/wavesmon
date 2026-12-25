"""Shared token metadata cache (name, decimals, supply) backed by SQLite."""
from __future__ import annotations

WAVES = "WAVES"


class AssetCache:
    def __init__(self, db, waves):
        self.db, self.waves = db, waves
        self.mem: dict[str, dict] = {}

    async def get(self, asset_id: str | None) -> dict:
        if not asset_id or asset_id == WAVES:
            return {"id": WAVES, "name": "WAVES", "decimals": 8, "quantity": 0}
        if asset_id in self.mem:
            return self.mem[asset_id]
        row = self.db.conn.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()
        if row:
            info = dict(row)
        else:
            d = await self.waves.asset(asset_id) or {}
            info = {"id": asset_id, "name": d.get("name", asset_id[:8] + "…"),
                    "decimals": d.get("decimals", 8), "quantity": d.get("quantity", 0)}
            if d:  # don't cache lookups that failed
                self.db.conn.execute("INSERT OR REPLACE INTO assets VALUES (?,?,?,?)",
                                     (asset_id, info["name"], info["decimals"], info["quantity"]))
        self.mem[asset_id] = info
        return info

    async def units(self, asset_id: str | None, raw: int | float) -> float:
        return (raw or 0) / 10 ** (await self.get(asset_id))["decimals"]

    async def fmt(self, asset_id: str | None, raw: int | float, signed: bool = False) -> str:
        info = await self.get(asset_id)
        v = (raw or 0) / 10 ** info["decimals"]
        dec = min(info["decimals"], 8)
        s = f"{v:+,.{dec}f}" if signed else f"{v:,.{dec}f}"
        if "." in s:
            s = s.rstrip("0").rstrip(".")
        return f"{s} {info['name']}"
