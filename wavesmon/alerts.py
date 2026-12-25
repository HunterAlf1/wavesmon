"""Records every finding as an event in the dashboard's feed (no outside messaging)."""
from __future__ import annotations

import html
import logging
import time

from .db import DB

log = logging.getLogger("alerts")


class Alerter:
    def __init__(self, cfg, db: DB):
        self.cfg, self.db = cfg, db
        self.cooldown = cfg.alerts.get("cooldown_minutes", 30) * 60
        self.last_sent: dict[str, float] = db.get("alert_cooldowns", {}) or {}
        self.active: set[str] = set(db.get("active_conditions", []) or [])
        self.severity: dict[str, str] = db.get("active_severity", {}) or {}
        self.titles: dict[str, str] = db.get("active_titles", {}) or {}
        self.since: dict[str, float] = db.get("active_since", {}) or {}

    def emit(self, severity: str, category: str, title: str, body: str = "",
             key: str | None = None, ref: str = "", force: bool = False) -> None:
        """Record an event. The same key is not recorded again within the cooldown window
        (unless force=True, e.g. the daily summary)."""
        key = key or f"{category}:{title}"
        now = time.time()
        if now - self.last_sent.get(key, 0) < self.cooldown and not force:
            return
        self.last_sent[key] = now
        self.db.set("alert_cooldowns", {k: v for k, v in self.last_sent.items()
                                         if now - v < max(self.cooldown, 3600)})
        self.db.add_event(severity, category, title, body, ref)
        log.log(logging.WARNING if severity != "info" else logging.INFO,
                "[%s/%s] %s %s", severity, category, title, body[:200].replace("\n", " "))

    def condition(self, key: str, failing: bool, severity: str, category: str,
                  title: str, body: str = "", resolved_title: str | None = None) -> None:
        """Ongoing problem: one event when it starts (another only if it gets more serious), listed
        under 'Needs attention' while it lasts, and a 'resolved' event once it clears."""
        if failing:
            started = key not in self.active
            worse = severity == "critical" and self.severity.get(key) == "warning"
            self.active.add(key)
            self.severity[key] = severity
            self.titles[key] = title
            if started:
                self.since[key] = time.time()
            if started or worse:
                self.emit(severity, category, title, body, key=key, force=worse)
        elif key in self.active:
            self.active.discard(key)
            self.severity.pop(key, None)
            self.titles.pop(key, None)
            self.since.pop(key, None)
            self.last_sent.pop(key, None)
            self.db.add_event("resolved", category, resolved_title or f"Resolved: {title}")
            log.info("[resolved/%s] %s", category, resolved_title or title)
        self.db.set("active_conditions", sorted(self.active))
        self.db.set("active_severity", {k: v for k, v in self.severity.items() if k in self.active})
        self.db.set("active_titles", {k: v for k, v in self.titles.items() if k in self.active})
        self.db.set("active_since", {k: v for k, v in self.since.items() if k in self.active})

    def forget_active(self) -> list[str]:
        """Drop every ongoing condition without 'resolved' events (used after the monitor was off:
        nobody knows when they ended). Fresh checks raise them again if they still hold."""
        titles = [self.titles.get(k, k) for k in sorted(self.active)]
        self.active.clear(); self.severity.clear(); self.titles.clear(); self.since.clear(); self.last_sent.clear()
        self.db.set("active_conditions", [])
        self.db.set("active_severity", {})
        self.db.set("active_titles", {})
        self.db.set("active_since", {})
        self.db.set("alert_cooldowns", {})
        return titles


def esc(s) -> str:
    return html.escape(str(s))


def link(url: str, label: str) -> str:
    return f'<a href="{html.escape(url, quote=True)}">{html.escape(label)}</a>'
