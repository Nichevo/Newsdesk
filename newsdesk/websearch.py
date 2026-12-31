"""A few web searches a day (Brave) for what our own outlets miss. Off until `brave_on` is switched on.

What is searched, in this order, each at most once in SAME_HOURS:
1. watched and pilot storylines with news in the last day;
2. big searches no story of ours covers (trending.uncovered);
3. big stories only one part of the world's outlets carry.
Only the headline or the search itself is sent, nothing about the person using Newsdesk.

Kept: links from sites outside our outlet list, once each. They show on the storyline, story and Trending pages as
"Found outside our outlets"; sites that keep turning up are listed on Sources as outlets to think about adding.

Brave gives a monthly credit and charges beyond it, so every search is counted here first: brave_per_day and
brave_per_month are hard stops, and a refusal (bad key, over the limit) ends the searching for the day.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone

import httpx

from newsdesk import collect, config, group, perspectives, safe, signs, translate, trending

log = logging.getLogger("newsdesk.websearch")
URL = "https://api.search.brave.com/res/v1/news/search"
PER_RUN = 5              # so one busy morning does not use up the day
SAME_HOURS = 20
RESULTS = 20
BLIND_A_DAY = 3
ADD_LEAST = 3            # links from a site before it is listed as an outlet to add
# not news outlets of their own: portals that copy, video and social sites, reference
SKIP = {"youtube.com", "facebook.com", "x.com", "twitter.com", "instagram.com", "tiktok.com", "reddit.com", "linkedin.com", "t.me",
        "telegram.org", "threads.net", "bsky.app", "msn.com", "yahoo.com", "yahoo.co.jp", "aol.com", "google.com", "bing.com", "wikipedia.org",
        "newsbreak.com", "smartnews.com", "flipboard.com", "pinterest.com", "medium.com", "substack.com"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


def today() -> str:
    """The PC's date: a person counts days by their own clock."""
    return datetime.now().date().isoformat()


def key() -> str:
    return os.environ.get("BRAVE_API_KEY", "").strip()


def usage(con, s: dict) -> dict:
    d = today()
    day = con.execute("SELECT COUNT(*) FROM web_searches WHERE day=?", (d,)).fetchone()[0]
    month = con.execute("SELECT COUNT(*) FROM web_searches WHERE day>=?", (d[:7] + "-01",)).fetchone()[0]
    bad = con.execute("SELECT status, at FROM web_searches WHERE day=? AND status IS NOT NULL AND status<>200 ORDER BY id DESC LIMIT 1", (d,)).fetchone()
    return {"on": bool(s.get("brave_on")), "key": bool(key()), "today": day, "per_day": int(s.get("brave_per_day", 15)), "month": month,
            "per_month": int(s.get("brave_per_month", 450)), "stopped": bad["status"] if bad else None}


def left(u: dict) -> int:
    if not (u["on"] and u["key"]) or u["stopped"]:
        return 0
    return max(0, min(u["per_day"] - u["today"], u["per_month"] - u["month"]))


def our_sites(con) -> set[str]:
    """Sites of our outlets: where their feeds are and where their newest articles link to."""
    out = {collect.site(r[0]) for r in con.execute("SELECT address FROM sources WHERE kind='rss'")}
    for r in con.execute("SELECT (SELECT a.url FROM articles a WHERE a.source_id=s.id ORDER BY a.seen_at DESC LIMIT 1) u FROM sources s WHERE s.kind='rss'"):
        if r["u"]:
            out.add(collect.site(r["u"]))
    return out - {"", "google.com"}


def targets(con, now: datetime | None = None) -> list[tuple[str, str, str]]:
    """(kind, target id, words to search) in the order they are worth a search."""
    now = now or _now()
    day_ago = _iso(now - timedelta(days=1))
    done = {(r["kind"], r["target"]) for r in con.execute("SELECT kind, target FROM web_searches WHERE at>=?", (_iso(now - timedelta(hours=SAME_HOURS)),))}
    out = []
    for r in con.execute("SELECT l.id, l.title FROM storylines l JOIN storyline_stories ls ON ls.storyline_id=l.id JOIN stories st ON st.id=ls.story_id "
                         "WHERE (l.watched=1 OR l.pilot=1) AND st.status<>'merged' AND st.last_seen>=? GROUP BY l.id ORDER BY l.watched DESC, MAX(st.score) DESC",
                         (day_ago,)):
        out.append(("storyline", str(r["id"]), translate.english_title(con, r["title"], storyline_id=r["id"])))
    out += [("trend", str(t["id"]), t["term"]) for t in trending.uncovered(con, day_ago, _iso(now), top=5) if t["list"] == "google"]
    out += [("story", str(i), t) for i, t in one_region(con, now)[:BLIND_A_DAY]]
    return [t for t in out if (t[0], t[1]) not in done and t[2]]


def one_region(con, now: datetime) -> list[tuple[int, str]]:
    """Big stories of the last two days that only one part of the world's outlets carry."""
    stories, per = signs._big_carriers(con, _iso(now - timedelta(days=2)))
    out = []
    for st in stories:
        if len({perspectives.REGIONS.get(c, c) for c in per.get(st["id"], {}) if c != "INT"}) == 1:
            out.append((st["id"], translate.english_title(con, st["title"], story_id=st["id"])))
    return out


def ask(http: httpx.Client, words: str) -> httpx.Response:
    collect.polite_wait(URL)
    return http.get(URL, params={"q": " ".join(words.split()[:50])[:400], "freshness": "pd", "count": RESULTS, "country": "ALL", "spellcheck": "false"},
                    headers={"X-Subscription-Token": key(), "Accept": "application/json"})


def run(con, s: dict, http: httpx.Client | None = None, now: datetime | None = None) -> int:
    """Search for what is due, within the caps. Returns new links kept."""
    if not s.get("brave_on"):
        return 0
    if not key():
        log.info("Web searches are on, but BRAVE_API_KEY is empty in .env")
        return 0
    todo = targets(con, now)[:min(PER_RUN, left(usage(con, s)))]
    if not todo:
        return 0
    ours = our_sites(con)
    own = http is None
    http = http or collect.client()
    n = 0
    try:
        for kind, target, words in todo:
            status, rows = None, []
            try:
                r = ask(http, words)
                status = r.status_code
                if status == 200:
                    rows = [x for x in (r.json().get("results") or []) if isinstance(x, dict)]
            except (httpx.HTTPError, ValueError) as exc:
                log.info("Web search: no answer (%s)", type(exc).__name__)
            with con:
                sid = con.execute("INSERT INTO web_searches(at, day, kind, target, query, status, results) VALUES (?,?,?,?,?,?,?)",
                                  (_iso(_now()), today(), kind, target, words[:400], status, len(rows))).lastrowid
                new = sum(keep(con, sid, kind, target, x, ours) for x in rows)
                con.execute("UPDATE web_searches SET new=? WHERE id=?", (new, sid))
            n += new
            if status != 200:
                log.info("Web searches stop for today: Brave answered %s", status or "nothing")
                break
    finally:
        if own:
            http.close()
    return n


def keep(con, search: int, kind: str, target: str, x: dict, ours: set[str]) -> bool:
    """Save one result when it is from outside our outlets and new to us."""
    url = safe.web_url(x.get("url")) or ""
    title = collect.plain(str(x.get("title") or ""), 300)
    home = collect.site(url)
    if not url.startswith("http") or not title or not home or home in ours or home in SKIP:
        return False
    k = collect.url_key(url)
    if con.execute("SELECT 1 FROM articles WHERE url_key=? LIMIT 1", (k,)).fetchone():
        return False
    at = _day_time(x.get("page_age"))
    return con.execute("INSERT OR IGNORE INTO web_finds(url, url_key, site, title, published_at, found_at, search_id, kind, target) "
                       "VALUES (?,?,?,?,?,?,?,?,?)", (url, k, home, title, at, _iso(_now()), search, kind, target)).rowcount > 0


def _day_time(v) -> str | None:
    """Brave's page_age (2026-12-27T10:15:00, UTC) as our times are written."""
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return _iso(d if d.tzinfo else d.replace(tzinfo=timezone.utc))


def finds(con, kind: str, target, limit: int = 20) -> list[dict]:
    return [dict(r) for r in con.execute("SELECT site, title, url, published_at, found_at FROM web_finds WHERE kind=? AND target=? "
                                         "ORDER BY COALESCE(published_at, found_at) DESC LIMIT ?", (kind, str(target), limit))]


def for_story(con, sid: int, limit: int = 20) -> list[dict]:
    """Links found for a story itself, or for a big search that has since been matched to it."""
    ids = [str(r[0]) for r in con.execute("SELECT id FROM trends WHERE story_id=?", (sid,))]
    rows = finds(con, "story", sid, limit)
    for i in ids[:20]:
        rows += finds(con, "trend", i, limit)
    return sorted(rows, key=lambda r: r["published_at"] or r["found_at"], reverse=True)[:limit]


def to_add(con, days: int = 30, limit: int = 15) -> list[dict]:
    """Sites outside our list that keep turning up, for two or more different subjects."""
    ours = our_sites(con)
    rows = con.execute("SELECT site, COUNT(*) n, COUNT(DISTINCT kind || target) subjects, MAX(found_at) last, "
                       "(SELECT title FROM web_finds y WHERE y.site=x.site ORDER BY y.id DESC LIMIT 1) example, "
                       "(SELECT url FROM web_finds y WHERE y.site=x.site ORDER BY y.id DESC LIMIT 1) url "
                       "FROM web_finds x WHERE found_at>=? GROUP BY site HAVING n>=? AND subjects>=2 ORDER BY n DESC, site LIMIT 60",
                       (_iso(_now() - timedelta(days=days)), ADD_LEAST))
    return [dict(r) for r in rows if r["site"] not in ours][:limit]
