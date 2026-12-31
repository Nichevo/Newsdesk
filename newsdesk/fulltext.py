"""Full article text for stories worth a second look.

Articles in stories whose interest score reaches `keep_full_score` are marked keep_full; this
step then fetches each page once, politely (robots.txt honoured, a gap between pages from the
same site, a daily cap, a site that refuses is left alone for the day), pulls out the article
text and keeps it for good. Kept articles are never slimmed, so later scans can reread them.
"""

from __future__ import annotations

import time
import urllib.robotparser
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx

from newsdesk import collect, safe

_robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
_refused_today: dict[str, str] = {}
_site_last: dict[str, float] = {}


def mark(con, s: dict) -> int:
    """Mark articles in stories at or above the interest level (each story's latest score)."""
    with con:
        cur = con.execute(
            "UPDATE articles SET keep_full=1 WHERE keep_full=0 AND id IN ("
            " SELECT sa.article_id FROM story_articles sa JOIN stories st ON st.id=sa.story_id WHERE st.score>=?)",
            (s["keep_full_score"],))
    return cur.rowcount


def allowed(http: httpx.Client, url: str) -> bool:
    p = urlsplit(url)
    host = p.hostname or ""
    if host not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        try:
            r = http.get(f"{p.scheme}://{host}/robots.txt", timeout=15)
            rp.parse(r.text.splitlines() if r.status_code == 200 else [])
            _robots[host] = rp
        except httpx.HTTPError:
            _robots[host] = None
    rp = _robots[host]
    return True if rp is None else rp.can_fetch(collect.USER_AGENT, url)


def extract(page: str, url: str) -> str | None:
    import trafilatura

    try:
        got = trafilatura.extract(page, url=url, include_comments=False, include_tables=False, favor_precision=True)
    except Exception:  # noqa: BLE001 - a page it cannot read is a page without text, not the end of the run
        return None
    return safe.clean(got) if got else None


def run(con, s: dict, http: httpx.Client | None = None, limit_seconds: float = 300) -> int:
    mark(con, s)
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    done_today = con.execute("SELECT COUNT(*) FROM articles WHERE full_at>=?", (day,)).fetchone()[0]
    room = int(s["full_text_per_day"]) - done_today
    if room <= 0:
        return 0
    rows = con.execute("SELECT id, url FROM articles WHERE keep_full=1 AND full_at IS NULL AND unchecked=0 "
                       "ORDER BY id DESC LIMIT ?", (room * 3,)).fetchall()
    own = http is None
    http = http or collect.client()
    start, n = time.monotonic(), 0
    try:
        for r in rows:
            if n >= room or time.monotonic() - start > limit_seconds:
                break
            host = urlsplit(r["url"]).hostname or ""
            if _refused_today.get(host) == day:
                continue
            gap = float(s["full_text_gap_seconds"]) - (time.monotonic() - _site_last.get(host, -1e9))
            if gap > 0:
                continue  # come back to it on a later pass instead of waiting
            _site_last[host] = time.monotonic()
            stamp = collect.now()
            try:
                if not allowed(http, r["url"]):
                    err, body = "robots.txt says no", None
                else:
                    resp = http.get(r["url"])
                    if resp.status_code in collect.REFUSALS:
                        _refused_today[host] = day
                        err, body = f"refused ({resp.status_code})", None
                    elif resp.status_code >= 400:
                        err, body = f"HTTP {resp.status_code}", None
                    else:
                        body = extract(resp.text, str(resp.url))
                        err = None if body else "no article text found"
            except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
                err, body = f"{type(exc).__name__}", None
            with con:
                con.execute("UPDATE articles SET full_at=?, full_error=?, body=COALESCE(?, body) WHERE id=?",
                            (stamp, err, body, r["id"]))
            n += 1
    finally:
        if own:
            http.close()
    return n
