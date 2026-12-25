"""Ecosystem sites & services: is each one up, fast, showing the right page,
and are its SSL certificate and domain far from expiring?"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import ssl
import time
from datetime import datetime
from urllib.parse import urlparse

import httpx

from ..alerts import esc, link

log = logging.getLogger("sites")
USER_AGENT = "wavesmon/1.0 (personal uptime monitor)"
KINDS = ("http", "evm-rpc")


def hostname(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def is_public_host(host: str) -> bool:
    if not host or host == "localhost" or host.endswith((".localhost", ".test", ".local")):
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        return True


def registrable_domain(host: str) -> str:
    """'app.vires.finance' → 'vires.finance'. Good enough for the one-label TLDs Waves projects use."""
    parts = host.split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def rdap_expiry(data: dict) -> float | None:
    """Expiration timestamp from an RDAP domain response."""
    for ev in data.get("events", []) or []:
        if ev.get("eventAction") == "expiration" and ev.get("eventDate"):
            try:
                return datetime.fromisoformat(ev["eventDate"].replace("Z", "+00:00")).timestamp()
            except ValueError:
                return None
    return None


class SiteMonitor:
    def __init__(self, cfg, db, alerter):
        self.cfg, self.db, self.alert = cfg, db, alerter
        s = cfg.raw.get("sites", {})
        self.interval = s.get("interval_seconds", 60)
        self.timeout = s.get("timeout_seconds", 15)
        self.slow_ms = s.get("slow_ms", 3000)
        self.fail_count = s.get("fail_count", 2)
        self.ssl_warn_days = s.get("ssl_warn_days", 14)
        self.domain_warn_days = s.get("domain_warn_days", 30)
        self.cert_every = s.get("cert_check_hours", 6) * 3600
        self.domain_every = s.get("domain_check_hours", 24) * 3600
        self.rdap = s.get("rdap_url", "https://rdap.org/domain/")
        self.http = httpx.AsyncClient(timeout=self.timeout, follow_redirects=True,
                                      headers={"User-Agent": USER_AGENT})
        self.streak: dict[int, dict] = {}          # id → {"fail": n, "slow": n}
        self.cert_checked: dict[str, float] = {}
        self.domain_checked: dict[str, float] = {}
        self.wake = asyncio.Event()

    # ── loop ───────────────────────────────────────────────
    def trigger(self):
        self.wake.set()

    async def run(self):
        while True:
            try:
                await self.check_all()
            except Exception:
                log.exception("site checks failed")
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=self.interval)
            except asyncio.TimeoutError:
                pass
            self.wake.clear()

    async def check_all(self):
        resources = self.db.resources()
        sem = asyncio.Semaphore(8)

        async def one(r):
            async with sem:
                try:
                    await self.check(r)
                except Exception:
                    log.exception("check failed for %s", r["name"])
        await asyncio.gather(*(one(r) for r in resources))
        # forget status of resources removed meanwhile
        ids = {str(r["id"]) for r in self.db.resources()}
        st = self.db.get("sites_status", {}) or {}
        if set(st) - ids:
            self.db.set("sites_status", {k: v for k, v in st.items() if k in ids})

    # ── one resource ───────────────────────────────────────
    async def probe(self, r: dict) -> dict:
        """One request. Returns {ok, ms, code, error}."""
        t0 = time.monotonic()
        try:
            if r["kind"] == "evm-rpc":
                resp = await self.http.post(r["url"], json={"jsonrpc": "2.0", "id": 1,
                                                            "method": "eth_blockNumber", "params": []})
                ms = int((time.monotonic() - t0) * 1000)
                body = resp.json() if resp.status_code == 200 else {}
                if resp.status_code != 200 or "result" not in body:
                    return {"ok": False, "ms": ms, "code": resp.status_code,
                            "error": f"RPC answered HTTP {resp.status_code}"
                                     + (f": {body.get('error')}" if body.get("error") else "")}
                return {"ok": True, "ms": ms, "code": 200, "error": None}
            resp = await self.http.get(r["url"])
            ms = int((time.monotonic() - t0) * 1000)
            ok_codes = r.get("ok_codes") or []
            code_ok = resp.status_code in ok_codes if ok_codes else 200 <= resp.status_code < 400
            if not code_ok:
                return {"ok": False, "ms": ms, "code": resp.status_code,
                        "error": f"HTTP {resp.status_code}" + (f" — {resp.text.strip()[:80]}" if resp.text.strip() else "")}
            expect = (r.get("expect") or "").strip()
            if expect and expect.lower() not in resp.text.lower():
                return {"ok": False, "ms": ms, "code": resp.status_code,
                        "error": f'Page loads but doesn\'t contain "{expect}"'}
            return {"ok": True, "ms": ms, "code": resp.status_code, "error": None}
        except httpx.TimeoutException:
            return {"ok": False, "ms": None, "code": None, "error": f"No answer within {self.timeout} s"}
        except httpx.HTTPError as e:
            msg = str(e) or type(e).__name__
            if "CERTIFICATE_VERIFY_FAILED" in msg or "certificate" in msg.lower():
                msg = "SSL certificate problem: " + msg[-120:]
            return {"ok": False, "ms": None, "code": None, "error": msg[:200]}
        except ValueError:
            return {"ok": False, "ms": int((time.monotonic() - t0) * 1000), "code": None,
                    "error": "Answer isn't valid JSON"}

    async def check(self, r: dict):
        rid, name, now = r["id"], r["name"], time.time()
        res = await self.probe(r)
        sk = self.streak.setdefault(rid, {"fail": 0, "slow": 0})
        slow_ms = r.get("slow_ms") or self.slow_ms
        sk["fail"] = 0 if res["ok"] else sk["fail"] + 1
        sk["slow"] = sk["slow"] + 1 if res["ok"] and res["ms"] is not None and res["ms"] >= slow_ms else 0
        down = sk["fail"] >= self.fail_count
        slow = sk["slow"] >= self.fail_count

        all_st = self.db.get("sites_status", {}) or {}
        prev = all_st.get(str(rid), {})
        state = "down" if down else "slow" if slow else "up" if res["ok"] else prev.get("state", "up")
        if state != prev.get("state"):
            since = now
        else:
            since = prev.get("since", now)
        if res["ms"] is not None:
            self.db.metric(f"site_ms:{rid}", res["ms"], now)
        self.db.metric(f"site_up:{rid}", 0 if down else 1, now)

        where = link(r["url"], name)
        self.alert.condition(f"site:{rid}", down, "critical", "sites", f"{name} is down",
                             f"{where}: {esc(res['error'] or 'no answer')}",
                             resolved_title=f"{name} is back up")
        self.alert.condition(f"slow:{rid}", slow and not down, "warning", "sites", f"{name} is slow",
                             f"{where} took {res['ms']:,} ms to answer (limit {slow_ms:,} ms)." if res["ms"] else where,
                             resolved_title=f"{name} responds normally again")

        st = {**prev, "state": state, "since": since, "ms": res["ms"], "code": res["code"],
              "error": res["error"], "checked": now, "fails": sk["fail"],
              # one failed check isn't "down" yet (needs fail_count in a row), but say it happened
              "last_failed": not res["ok"] and not down}
        if r["kind"] == "http" and r["url"].startswith("https://"):
            await self.check_cert(r, st)
        await self.check_domain(r, st)
        if any(x["id"] == rid for x in self.db.resources()):   # not deleted while we were checking
            all_st = self.db.get("sites_status", {}) or {}
            all_st[str(rid)] = st
            self.db.set("sites_status", all_st)

    # ── SSL certificate ────────────────────────────────────
    async def cert_expiry(self, host: str, port: int = 443) -> float:
        ctx = ssl.create_default_context()
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=ctx, server_hostname=host), self.timeout)
        try:
            cert = writer.get_extra_info("peercert")
            return ssl.cert_time_to_seconds(cert["notAfter"])
        finally:
            writer.close()

    async def check_cert(self, r: dict, st: dict):
        host = hostname(r["url"])
        if not is_public_host(host):
            return
        cached = (self.db.get("cert_expiry", {}) or {}).get(host)
        if time.time() - self.cert_checked.get(host, 0) >= self.cert_every or cached is None:
            self.cert_checked[host] = time.time()
            try:
                exp = await self.cert_expiry(host, urlparse(r["url"]).port or 443)
                certs = self.db.get("cert_expiry", {}) or {}
                certs[host] = exp
                self.db.set("cert_expiry", certs)
                cached = exp
            except Exception as e:
                log.info("certificate check for %s failed: %s", host, e)
        if cached is None:
            return
        days = (cached - time.time()) / 86400
        st["ssl_days"] = round(days, 1)
        self.alert.condition(
            f"cert:{host}", days < self.ssl_warn_days, "critical" if days < 3 else "warning", "sites",
            f"SSL certificate for {host} {'has expired' if days < 0 else f'expires in {max(days, 0):.0f} days'}",
            f"Used by {link(r['url'], r['name'])}. Browsers will show a security warning once it expires.",
            resolved_title=f"SSL certificate for {host} renewed")

    # ── domain registration ────────────────────────────────
    async def check_domain(self, r: dict, st: dict):
        host = hostname(r["url"])
        if not is_public_host(host):
            return
        domain = registrable_domain(host)
        cache = self.db.get("domain_expiry", {}) or {}
        if time.time() - self.domain_checked.get(domain, 0) >= self.domain_every or domain not in cache:
            self.domain_checked[domain] = time.time()
            try:
                resp = await self.http.get(self.rdap + domain, headers={"Accept": "application/rdap+json"})
                if resp.status_code == 200:
                    cache = self.db.get("domain_expiry", {}) or {}
                    cache[domain] = rdap_expiry(resp.json())
                    self.db.set("domain_expiry", cache)
            except (httpx.HTTPError, json.JSONDecodeError, ValueError) as e:
                log.info("domain lookup for %s failed: %s", domain, e)
        exp = cache.get(domain)
        if not exp:
            return
        days = (exp - time.time()) / 86400
        st["domain_days"] = round(days, 1)
        st["domain"] = domain
        # Registries keep a lapsed domain working for a grace period, and some renew without RDAP
        # catching up: while the site still answers, it's a warning, not an outage.
        site_works = st.get("state") in ("up", "slow")
        st["domain_grace"] = days < 0 and site_works
        if days < 0:
            title = f"Domain {domain} is past its expiry date" + (" (site still works)" if site_works else "")
        else:
            title = f"Domain {domain} expires in {days:.0f} days"
        self.alert.condition(
            f"domain:{domain}", days < self.domain_warn_days,
            "critical" if days < 7 and not site_works else "warning", "sites", title,
            f"Used by {link(r['url'], r['name'])}. If it isn't renewed the site disappears "
            "(and someone else could register it)."
            + (" The registry still lists the old expiry date; it may be in its renewal grace period, "
               "or renewed without the public record updating yet." if st["domain_grace"] else ""),
            resolved_title=f"Domain {domain} renewed")
