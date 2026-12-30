"""Thin async clients for the Waves node REST API and an EVM JSON-RPC endpoint."""
from __future__ import annotations

import asyncio
import logging
import time

import httpx

log = logging.getLogger("clients")


class ApiError(Exception):
    pass


class _Base:
    def __init__(self, base_url: str, timeout: float = 20):
        self.base = base_url.rstrip("/")
        self.http = httpx.AsyncClient(timeout=timeout, headers={"User-Agent": "wavesmon/1.0"})

    async def close(self):
        await self.http.aclose()


class WavesNode(_Base):
    """Waves node REST API with failover: the first node is preferred; if it fails, the next
    one is tried, and a failing node is skipped for a minute before it's tried again."""

    SKIP_SECONDS = 60

    def __init__(self, nodes: list[str] | str, timeout: float = 20):
        nodes = [nodes] if isinstance(nodes, str) else list(nodes)
        super().__init__(nodes[0], timeout)
        self.nodes = [n.rstrip("/") for n in nodes]
        self.skip_until: dict[str, float] = {}
        self.last_used: str = self.nodes[0]

    def _order(self) -> list[str]:
        now = time.monotonic()
        ok = [n for n in self.nodes if self.skip_until.get(n, 0) <= now]
        return ok + [n for n in self.nodes if n not in ok]   # all skipped → still try them

    async def _request(self, method: str, path: str, **kw):
        """Returns the httpx response from the first node that answers sensibly."""
        errors = []
        for node in self._order():
            for attempt in range(2):
                try:
                    r = await self.http.request(method, node + path, **kw)
                    if r.status_code == 429:
                        # rate-limited: retrying the same node only makes it worse; let the next
                        # node answer while this one cools down
                        errors.append(f"{node}: HTTP 429 (rate-limited)")
                        break
                    if r.status_code >= 500:
                        raise ApiError(f"HTTP {r.status_code}")
                    self.skip_until.pop(node, None)
                    self.last_used = node
                    return r
                except (httpx.HTTPError, ApiError) as e:
                    if attempt == 0:
                        await asyncio.sleep(1)
                        continue
                    errors.append(f"{node}: {e}")
            self.skip_until[node] = time.monotonic() + self.SKIP_SECONDS
        raise ApiError(f"{method} {path}: all nodes failed ({'; '.join(errors)})")

    async def get(self, path: str, params=None, retries: int | None = None):
        r = await self._request("GET", path, params=params)
        if r.status_code in (400, 404):  # unknown / malformed id
            return None
        r.raise_for_status()
        try:
            return r.json()
        except ValueError as e:
            raise ApiError(f"GET {path}: bad JSON") from e

    async def post_text(self, path: str, text: str):
        r = await self._request("POST", path, content=text, headers={"Content-Type": "text/plain"})
        r.raise_for_status()
        return r.json()

    async def probe(self, node: str, timeout: float = 8) -> dict:
        """Latest block header from one specific node, no failover (for node health checks)."""
        r = await self.http.get(node + "/blocks/headers/last", timeout=timeout)
        r.raise_for_status()
        return r.json()

    # convenience wrappers
    async def height(self) -> int:
        return (await self.get("/blocks/height"))["height"]

    async def last_header(self) -> dict:
        return await self.get("/blocks/headers/last")

    async def block_at(self, h: int) -> dict:
        return await self.get(f"/blocks/at/{h}")

    async def headers_seq(self, a: int, b: int) -> list[dict]:
        return await self.get(f"/blocks/headers/seq/{a}/{b}") or []

    async def data(self, address: str, keys: list[str] | None = None, matches: str | None = None):
        params = []
        for k in keys or []:
            params.append(("key", k))
        if matches:
            params.append(("matches", matches))
        return await self.get(f"/addresses/data/{address}", params=params or None) or []

    async def script_info(self, address: str) -> dict:
        return await self.get(f"/addresses/scriptInfo/{address}") or {}

    async def decompile(self, script_b64: str) -> str | None:
        try:
            res = await self.post_text("/utils/script/decompile", script_b64)
            return res.get("script")
        except Exception as e:  # decompile is best-effort
            log.debug("decompile failed: %s", e)
            return None

    async def asset(self, asset_id: str) -> dict | None:
        return await self.get(f"/assets/details/{asset_id}")

    async def tx_info(self, tx_id: str) -> dict | None:
        return await self.get(f"/transactions/info/{tx_id}")

    async def tx_infos(self, ids: list[str]) -> list[dict]:
        """Several transactions with everything their contract calls did (blocks don't include that)."""
        out: list[dict] = []
        for i in range(0, len(ids), 100):
            r = await self._request("POST", "/transactions/info", json={"ids": ids[i:i + 100]})
            r.raise_for_status()
            out += [t for t in r.json() if t.get("id")]
        return out

    async def asset_balances(self, address: str) -> list[dict]:
        """Every token an address holds: [{assetId, balance, ...}]"""
        return (await self.get(f"/assets/balance/{address}") or {}).get("balances", [])

    async def waves_balance(self, address: str) -> int:
        return (await self.get(f"/addresses/balance/{address}"))["balance"]

    async def asset_balance(self, address: str, asset_id: str) -> int:
        res = await self.get(f"/assets/balance/{address}/{asset_id}")
        return res["balance"] if res else 0

    async def evaluate(self, address: str, expr: str):
        """Run a read-only Ride expression against a dApp (e.g. a swap quote)."""
        r = await self._request("POST", f"/utils/script/evaluate/{address}", json={"expr": expr})
        r.raise_for_status()
        body = r.json()
        if "error" in body and "result" not in body:
            raise ApiError(f"evaluate: {body.get('message') or body['error']}")
        return body.get("result")

    async def resolve_alias(self, recipient: str | None) -> str | None:
        """'alias:W:name' → address. Plain addresses pass through."""
        if not recipient or not str(recipient).startswith("alias:"):
            return recipient
        name = recipient.split(":", 2)[-1]
        res = await self.get(f"/alias/by-alias/{name}")
        return (res or {}).get("address", recipient)


class WavesCap(_Base):
    """wavescap.com free JSON API — Waves DEX prices, refreshed every minute."""

    async def assets(self) -> list[dict]:
        r = await self.http.get(f"{self.base}/assets.json")
        r.raise_for_status()
        return r.json()

    async def dapps(self) -> list[dict]:
        r = await self.http.get(f"{self.base}/dapps.json")
        r.raise_for_status()
        return r.json()


class CoinGecko(_Base):
    """Public CoinGecko API (an optional free demo key raises the rate limit)."""

    def __init__(self, base_url: str, api_key: str = "", timeout: float = 20):
        super().__init__(base_url, timeout)
        if api_key:
            self.http.headers["x-cg-demo-api-key"] = api_key

    async def get(self, path: str, params=None):
        for attempt in range(3):
            r = await self.http.get(self.base + path, params=params)
            if r.status_code == 429:
                await asyncio.sleep(20 * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json()
        raise ApiError(f"CoinGecko rate-limited on {path}")


class EvmRpc(_Base):
    _id = 0

    async def call(self, method: str, params: list | None = None):
        EvmRpc._id += 1
        r = await self.http.post(self.base, json={
            "jsonrpc": "2.0", "id": EvmRpc._id, "method": method, "params": params or []})
        r.raise_for_status()
        body = r.json()
        if "error" in body:
            raise ApiError(f"{method}: {body['error']}")
        return body["result"]

    async def latest_block(self) -> dict:
        return await self.call("eth_getBlockByNumber", ["latest", False])

    async def blocks(self, numbers: list[int]) -> list[dict]:
        """Several blocks in one batched JSON-RPC request."""
        if not numbers:
            return []
        body = [{"jsonrpc": "2.0", "id": i, "method": "eth_getBlockByNumber", "params": [hex(n), False]}
                for i, n in enumerate(numbers)]
        r = await self.http.post(self.base, json=body)
        r.raise_for_status()
        res = r.json()
        if isinstance(res, dict):
            res = [res]
        by_id = {x.get("id"): x.get("result") for x in res}
        return [by_id.get(i) for i in range(len(numbers)) if by_id.get(i)]


class JsonApi(_Base):
    """Plain GET-JSON client for public APIs (DefiLlama, GitHub, exchanges)."""

    async def get(self, path: str = "", params=None, ok404: bool = True):
        r = await self.http.get(self.base + path, params=params)
        if r.status_code == 404 and ok404:
            return None
        r.raise_for_status()
        return r.json()
