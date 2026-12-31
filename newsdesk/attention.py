"""Attention: how much people read and share the news. Extra data, never part of the score.

Free sources only:
- Telegram: views and reactions of each post, read every time a channel's page is fetched
  (see collect.parse_telegram), so growth over time shows.
- Wikipedia: each day's most-read pages in several languages (Wikimedia's own counts),
  matched to our stories by meaning; and daily readers of the pages named for each pilot
  storyline (data/storylines.toml `wiki`).
- Most-read lists: the New York Times (viewed, shared, emailed) and the Guardian (most
  viewed), with their free keys (NYT_API_KEY, GUARDIAN_API_KEY in .env), matched to our
  articles by link.
- Hacker News (points, comments) and Bluesky (posts, likes, reposts) linking to articles in
  the biggest stories. Bluesky's public search refuses unsigned requests (checked Dec 2026),
  so it needs BSKY_HANDLE and BSKY_APP_PASSWORD (an app password, not the main one) in .env;
  without them Bluesky is skipped.

All of these lean to English-speaking, online audiences; pages say so.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

import httpx
import numpy as np

from newsdesk import collect, group, safe

log = logging.getLogger("newsdesk.attention")
WM = "https://wikimedia.org/api/rest_v1/metrics/pageviews"
# namespace words (pages that are not articles) in the languages we read; a colon alone is not enough
# ("Avengers:_Doomsday" is an article)
NAMESPACES = {"Special", "Wikipedia", "File", "Portal", "Help", "Category", "Template", "Talk", "User", "Draft", "Module",
              "Spécial", "Wikipédia", "Fichier", "Catégorie", "Aide", "Spezial", "Datei", "Kategorie", "Hilfe", "Benutzer",
              "Especial", "Archivo", "Categoría", "Ayuda", "Usuario", "Ficheiro", "Categoria", "Ajuda", "Служебная", "Википедия",
              "Файл", "Категория", "Справка", "Участник", "خاص", "ويكيبيديا", "ملف", "تصنيف", "مساعدة", "ویژه", "ویکی‌پدیا",
              "پرونده", "رده", "Özel", "Vikipedi", "Dosya", "Kategori", "विशेष", "विकिपीडिया", "चित्र", "श्रेणी", "特別", "ファイル",
              "カテゴリ", "ノート", "Special%3A", "维基百科", "Wikipedia_talk"}
SKIP_PAGES = {"Main_Page", "-", "Wikipedia", "Undefined", "Pagina_principale", "Hauptseite", "Заглавная_страница",
              "Wikipédia:Accueil_principal", "Página_principal", "メインページ", "الصفحة_الرئيسية", "Wikipedia:首页",
              "मुखपृष्ठ", "Anasayfa", "صفحهٔ_اصلی"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def run(con, s: dict, http: httpx.Client | None = None, ollama=None) -> int:
    if not s.get("attention_on", True):
        return 0
    own = http is None
    http = http or collect.client()
    n = 0
    try:
        for name, fn in (("wikipedia", lambda: wiki_top(con, s, http, ollama) + wiki_pilots(con, s, http)),
                         ("most read", lambda: most_read(con, s, http)),
                         ("shares", lambda: shares(con, s, http))):
            try:
                n += fn()
            except Exception as exc:          # one source failing does not stop the others
                log.warning("Attention, %s: %s", name, exc)
    finally:
        if own:
            http.close()
    return n


# ---------------------------------------------------------------------------------------------- Wikipedia

def top_day(http, lang: str, d: date) -> list[dict] | None:
    url = f"{WM}/top/{lang}.wikipedia/all-access/{d.year}/{d.month:02d}/{d.day:02d}"
    collect.polite_wait(url)
    r = http.get(url)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    items = (r.json().get("items") or [{}])[0].get("articles") or []
    out = []
    for a in items:
        page = a.get("article") or ""
        if page in SKIP_PAGES or (":" in page and page.split(":", 1)[0] in NAMESPACES):
            continue
        out.append({"page": page, "views": int(a.get("views") or 0), "rank": len(out) + 1})
    return out


def wiki_top(con, s: dict, http, ollama=None) -> int:
    """Yesterday's most-read pages (Wikimedia publishes a day once it is over) for each language."""
    d = datetime.now(timezone.utc).date() - timedelta(days=1)
    keep = int(s.get("attention_wiki_top", 200))
    n = 0
    for lang in s.get("attention_wiki_langs", ["en"]):
        if con.execute("SELECT 1 FROM wiki_top WHERE day=? AND lang=? LIMIT 1", (d.isoformat(), lang)).fetchone():
            continue
        rows = top_day(http, lang, d)
        if rows is None:
            continue
        with con:
            con.executemany("INSERT OR IGNORE INTO wiki_top(day, lang, rank, page, views) VALUES (?,?,?,?,?)",
                            [(d.isoformat(), lang, r["rank"], r["page"], r["views"]) for r in rows[:keep]])
        n += min(keep, len(rows))
    match_wiki(con, s, ollama)
    return n


def match_wiki(con, s: dict, client=None) -> int:
    """Link most-read pages to the closest story of that day (vectors from the embedding model)."""
    group.attach(con)
    model = group.meta(con, "model")
    if not model:
        return 0
    rows = con.execute("SELECT day, lang, page FROM wiki_top WHERE sim IS NULL AND day>=? ORDER BY day DESC, rank LIMIT 3000",
                       ((datetime.now(timezone.utc).date() - timedelta(days=7)).isoformat(),)).fetchall()
    if not rows:
        return 0
    keys = [f"wtop:{r['lang']}:{r['page']}" for r in rows]
    have = {r[0]: group.unpack16(r[1]) for r in con.execute(
        f"SELECT key, v FROM vec.tvec WHERE model=? AND key IN ({','.join('?' * len(keys))})", (model, *keys))}
    need = [(k, r) for k, r in zip(keys, rows) if k not in have]
    if need:
        from newsdesk import gpu
        if gpu.paused():
            return 0
        own = client is None
        client = client or httpx.Client()
        url = s.get("ollama_url", "http://127.0.0.1:11434").rstrip("/")
        try:
            for i in range(0, len(need), group.EMBED_BATCH):
                part = need[i:i + group.EMBED_BATCH]
                vs = group.embed_texts(client, url, model, [r["page"].replace("_", " ") for _, r in part])
                with con:
                    con.executemany("INSERT OR REPLACE INTO vec.tvec(key, model, v) VALUES (?,?,?)",
                                    [(k, model, group.pack16(v)) for (k, _), v in zip(part, vs)])
                have.update({k: v for (k, _), v in zip(part, vs)})
        except Exception as exc:
            log.info("Wikipedia matching waits: %s", exc)
            return 0
        finally:
            if own:
                client.close()
    at = float(s.get("attention_wiki_match", 0.62))
    n = 0
    by_day: dict[str, list] = {}
    for k, r in zip(keys, rows):
        if k in have:
            by_day.setdefault(r["day"], []).append((k, r))
    with con:
        for day, items in by_day.items():
            d = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
            st = con.execute("SELECT st.id, sv.v FROM stories st JOIN vec.svec sv ON sv.story_id=st.id WHERE st.status<>'merged' "
                             "AND st.outlets>=2 AND st.last_seen>=? AND st.first_seen<?",
                             ((d - timedelta(days=1)).isoformat(), (d + timedelta(days=2)).isoformat())).fetchall()
            M = np.stack([group.unit(group.unpack32(x["v"])) for x in st]) if st else None
            for k, r in items:
                sid, sim = None, 0.0
                if M is not None:
                    sims = M @ have[k]
                    j = int(np.argmax(sims))
                    sim = float(sims[j])
                    sid = st[j]["id"] if sim >= at else None
                con.execute("UPDATE wiki_top SET story_id=?, sim=? WHERE day=? AND lang=? AND page=?",
                            (sid, round(sim, 4), r["day"], r["lang"], r["page"]))
                n += sid is not None
    return n


def resolve_titles(http, titles: list[str]) -> dict[str, str]:
    """English Wikipedia titles after redirects (pages get renamed as wars go on)."""
    if not titles:
        return {}
    url = "https://en.wikipedia.org/w/api.php"
    collect.polite_wait(url)
    r = http.get(url, params={"action": "query", "titles": "|".join(titles), "redirects": 1, "format": "json",
                              "formatversion": 2})
    r.raise_for_status()
    q = r.json().get("query", {})
    out = {t: t for t in titles}
    for m in q.get("normalized", []) + q.get("redirects", []):
        for t, v in out.items():
            if v == m.get("from"):
                out[t] = m.get("to")
    missing = {p.get("title") for p in q.get("pages", []) if p.get("missing")}
    return {t: v for t, v in out.items() if v not in missing}


def wiki_pilots(con, s: dict, http, days: int = 30) -> int:
    """Daily readers of each pilot storyline's Wikipedia pages (once a day, last 30 days)."""
    end = datetime.now(timezone.utc).date() - timedelta(days=1)
    last = con.execute("SELECT MAX(at) FROM attention WHERE kind='storyline' AND source='wikipedia'").fetchone()[0]
    if last and last[:10] >= end.isoformat():
        return 0                                  # yesterday is in already
    lines = {r["key"]: r["id"] for r in con.execute("SELECT key, id FROM storylines WHERE key IS NOT NULL")}
    start = end - timedelta(days=days - 1)
    n = 0
    for key, p in group.pilots().items():
        if key not in lines or not p.get("wiki"):
            continue
        for asked, title in resolve_titles(http, p["wiki"]).items():
            url = (f"{WM}/per-article/en.wikipedia/all-access/user/{quote(title.replace(' ', '_'), safe='')}/daily/"
                   f"{start:%Y%m%d}00/{end:%Y%m%d}00")
            collect.polite_wait(url)
            r = http.get(url)
            if r.status_code == 404:
                continue
            r.raise_for_status()
            metric = f"views:en:{title}"
            with con:
                con.execute("DELETE FROM attention WHERE kind='storyline' AND target=? AND source='wikipedia' AND metric=? "
                            "AND at>=?", (str(lines[key]), metric, start.isoformat()))
                for it in r.json().get("items", []):
                    ts = it.get("timestamp", "")
                    day = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}"
                    con.execute("INSERT INTO attention(kind, target, source, metric, value, at) VALUES ('storyline',?,?,?,?,?)",
                                (str(lines[key]), "wikipedia", metric, it.get("views", 0), day))
                    n += 1
    return n


# ---------------------------------------------------------------------------------------------- most-read lists

def most_read(con, s: dict, http) -> int:
    stamp = now()
    day = stamp[:10]
    rows = []
    nyt = os.environ.get("NYT_API_KEY")
    if nyt and _due_list(con, "nyt", 3):
        for lst in ("viewed", "shared", "emailed"):
            url = f"https://api.nytimes.com/svc/mostpopular/v2/{lst}/1.json"
            collect.polite_wait(url)
            r = http.get(url, params={"api-key": nyt})
            if r.status_code != 200:
                log.info("NYT most %s: HTTP %s", lst, r.status_code)
                continue
            for i, a in enumerate(r.json().get("results", [])[:20]):
                rows.append((day, "nyt", lst, i + 1, safe.web_url(a.get("url")), collect.plain(a.get("title"), 500)))
    guardian = os.environ.get("GUARDIAN_API_KEY")
    if guardian and _due_list(con, "guardian", 3):
        url = "https://content.guardianapis.com/international"
        collect.polite_wait(url)
        r = http.get(url, params={"api-key": guardian, "show-most-viewed": "true"})
        if r.status_code == 200:
            for i, a in enumerate((r.json().get("response") or {}).get("mostViewed", [])[:20]):
                rows.append((day, "guardian", "viewed", i + 1, safe.web_url(a.get("webUrl")), collect.plain(a.get("webTitle"), 500)))
        else:
            log.info("Guardian most viewed: HTTP %s", r.status_code)
    with con:
        for d, outlet, lst, rank, url, title in rows:
            if not url:
                continue
            key = collect.url_key(url)
            a = con.execute("SELECT id FROM articles WHERE url_key=?", (key,)).fetchone()
            con.execute("INSERT INTO most_read(day, outlet, list, rank, url, url_key, title, article_id, seen_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(day, outlet, list, url) DO UPDATE SET "
                        "rank=MIN(rank, excluded.rank), article_id=COALESCE(excluded.article_id, article_id), seen_at=excluded.seen_at",
                        (d, outlet, lst, rank, url, key, title, a[0] if a else None, stamp))
    return len(rows)


def _due_list(con, outlet: str, hours: float) -> bool:
    r = con.execute("SELECT MAX(seen_at) FROM most_read WHERE outlet=?", (outlet,)).fetchone()[0]
    return not r or datetime.fromisoformat(r) < datetime.now(timezone.utc) - timedelta(hours=hours)


# ---------------------------------------------------------------------------------------------- shares

def big_story_links(con, s: dict) -> list:
    since = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(timespec="seconds")
    recent = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat(timespec="seconds")
    return con.execute(
        "SELECT a.id, a.url FROM stories st JOIN story_articles sa ON sa.story_id=st.id JOIN articles a ON a.id=sa.article_id "
        "WHERE st.status<>'merged' AND st.outlets>=? AND st.last_seen>=? AND a.unchecked=0 AND a.url LIKE 'http%' "
        "AND NOT EXISTS (SELECT 1 FROM attention x WHERE x.kind='article' AND x.target=CAST(a.id AS TEXT) "
        "AND x.source='hn' AND x.at>=?) "
        # Hacker News rarely links news pieces (19 of 6,000 lookups found one, Dec 2026): two empty lookups end it
        "AND (SELECT COUNT(*) FROM attention z WHERE z.kind='article' AND z.target=CAST(a.id AS TEXT) AND z.source='hn' "
        "AND z.metric='posts' AND z.value=0) < 2 ORDER BY st.outlets DESC, a.seen_at DESC LIMIT ?",
        (int(s.get("attention_social_min_outlets", 5)), since, recent, int(s.get("attention_social_per_run", 60)))).fetchall()


def shares(con, s: dict, http, limit_seconds: float = 90) -> int:
    """Hacker News and Bluesky counts for links in the biggest stories, for at most `limit_seconds` a run (the
    worker does one thing at a time, so this must not hold it for minutes)."""
    links = big_story_links(con, s)
    if not links:
        return 0
    stamp = now()
    bsky = Bluesky(http)
    n, start = 0, time.monotonic()
    for a in links:
        if time.monotonic() - start > limit_seconds:
            break
        rows = []
        try:
            hn = hacker_news(http, a["url"])
            rows += [("hn", "posts", hn["posts"]), ("hn", "points", hn["points"]), ("hn", "comments", hn["comments"])]
        except httpx.HTTPError as exc:
            log.info("Hacker News: %s", exc)
        b = bsky.counts(a["url"])
        if b is not None:
            rows += [("bluesky", k, v) for k, v in b.items()]
        with con:
            con.executemany("INSERT INTO attention(kind, target, source, metric, value, at) VALUES ('article',?,?,?,?,?)",
                            [(str(a["id"]), src, m, v, stamp) for src, m, v in rows])
        n += 1
    return n


def hacker_news(http, url: str) -> dict:
    api = "https://hn.algolia.com/api/v1/search"
    collect.polite_wait(api)
    r = http.get(api, params={"query": url, "restrictSearchableAttributes": "url", "hitsPerPage": 50})
    r.raise_for_status()
    key = collect.url_key(url)
    hits = [h for h in r.json().get("hits", []) if collect.url_key(h.get("url") or "") == key]
    return {"posts": len(hits), "points": sum(h.get("points") or 0 for h in hits),
            "comments": sum(h.get("num_comments") or 0 for h in hits)}


class Bluesky:
    """Posts linking to a page. Public search first; a login (app password) only if that is refused."""

    PUBLIC = "https://public.api.bsky.app/xrpc/app.bsky.feed.searchPosts"

    def __init__(self, http):
        self.http = http
        self.token: str | None = None
        self.off = False

    def counts(self, url: str) -> dict | None:
        if self.off:
            return None
        host = (url.split("/")[2] if "//" in url else url).removeprefix("www.")
        params = {"q": host, "url": url, "limit": 100}
        try:
            collect.polite_wait(self.PUBLIC)
            if self.token:
                r = self.http.get("https://bsky.social/xrpc/app.bsky.feed.searchPosts", params=params,
                                  headers={"Authorization": f"Bearer {self.token}"})
            else:
                r = self.http.get(self.PUBLIC, params=params)
                if r.status_code in (401, 403) and self.login():
                    return self.counts(url)
            if r.status_code != 200:
                log.info("Bluesky search: HTTP %s; skipped for this run", r.status_code)
                self.off = True
                return None
        except httpx.HTTPError as exc:
            log.info("Bluesky: %s", exc)
            self.off = True
            return None
        posts = r.json().get("posts", [])
        return {"posts": len(posts), "likes": sum(p.get("likeCount") or 0 for p in posts),
                "reposts": sum((p.get("repostCount") or 0) + (p.get("quoteCount") or 0) for p in posts),
                "replies": sum(p.get("replyCount") or 0 for p in posts)}

    def login(self) -> bool:
        who, pw = os.environ.get("BSKY_HANDLE"), os.environ.get("BSKY_APP_PASSWORD")
        if not who or not pw:
            log.info("Bluesky search needs a login: set BSKY_HANDLE and BSKY_APP_PASSWORD in .env")
            return False
        r = self.http.post("https://bsky.social/xrpc/com.atproto.server.createSession",
                           json={"identifier": who, "password": pw})
        if r.status_code != 200:
            log.info("Bluesky login refused (HTTP %s)", r.status_code)
            return False
        self.token = r.json().get("accessJwt")
        return bool(self.token)


# ---------------------------------------------------------------------------------------------- reading

def _latest(con, kind: str, ids: list[str], source: str) -> dict[str, dict[str, float]]:
    """Latest reading of each metric for these targets."""
    out: dict[str, dict[str, float]] = {}
    for i in range(0, len(ids), 800):
        part = ids[i:i + 800]
        q = ",".join("?" * len(part))
        for r in con.execute(
                f"SELECT target, metric, value FROM attention x WHERE kind=? AND source=? AND target IN ({q}) "
                f"AND at=(SELECT MAX(at) FROM attention y WHERE y.kind=x.kind AND y.target=x.target AND y.source=x.source "
                f"AND y.metric=x.metric)", (kind, source, *part)):
            out.setdefault(r["target"], {})[r["metric"]] = r["value"]
    return out


def story(con, sid: int) -> dict:
    ids = [str(r[0]) for r in con.execute("SELECT article_id FROM story_articles WHERE story_id=?", (sid,))]
    tot = {}
    for src in ("telegram", "hn", "bluesky"):
        for _, m in _latest(con, "article", ids, src).items():
            for k, v in m.items():
                tot[f"{src}_{k}"] = tot.get(f"{src}_{k}", 0) + v
    wiki = [dict(r) for r in con.execute("SELECT day, lang, page, views, rank FROM wiki_top WHERE story_id=? "
                                         "ORDER BY views DESC LIMIT 12", (sid,))]
    lists = [dict(r) for r in con.execute(
        "SELECT m.outlet, m.list, MIN(m.rank) rank, m.title, m.url FROM most_read m JOIN story_articles sa ON sa.article_id=m.article_id "
        "WHERE sa.story_id=? GROUP BY m.outlet, m.list, m.url ORDER BY rank", (sid,))]
    return {"totals": tot, "wiki": wiki, "lists": lists}


def storyline(con, lid: int, days_list: list[str]) -> dict:
    series: dict[str, dict[str, float]] = {}
    for r in con.execute("SELECT metric, at, value FROM attention WHERE kind='storyline' AND target=? AND source='wikipedia' "
                         "AND at>=?", (str(lid), days_list[0] if days_list else "0")):
        series.setdefault(r["metric"].split(":", 2)[-1], {})[r["at"][:10]] = r["value"]
    tg: dict[str, float] = {}
    for r in con.execute(
            "SELECT substr(a.seen_at,1,10) d, MAX(x.value) v, a.id FROM storyline_stories ls "
            "JOIN story_articles sa ON sa.story_id=ls.story_id JOIN articles a ON a.id=sa.article_id "
            "JOIN attention x ON x.kind='article' AND x.target=CAST(a.id AS TEXT) AND x.source='telegram' AND x.metric='views' "
            "WHERE ls.storyline_id=? AND a.seen_at>=? GROUP BY a.id", (lid, days_list[0] if days_list else "0")):
        tg[r["d"]] = tg.get(r["d"], 0) + r["v"]
    return {"wiki": {k: [v.get(d) for d in days_list] for k, v in series.items()},
            "telegram": [tg.get(d, 0) for d in days_list]}


def overview(con, day: str | None = None) -> dict:
    day = day or (con.execute("SELECT MAX(day) FROM wiki_top").fetchone()[0] or "")
    wiki: dict[str, list] = {}
    for r in con.execute("SELECT w.lang, w.rank, w.page, w.views, w.story_id, w.sim, st.title FROM wiki_top w "
                         "LEFT JOIN stories st ON st.id=w.story_id WHERE w.day=? AND w.rank<=40 ORDER BY w.lang, w.rank", (day,)):
        wiki.setdefault(r["lang"], []).append(dict(r))
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")
    tg = [dict(r) for r in con.execute(
        "SELECT a.id, a.headline, a.url, a.language, o.name outlet, MAX(x.value) views, "
        "(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1) en, "
        "(SELECT sa.story_id FROM story_articles sa WHERE sa.article_id=a.id) story_id "
        "FROM attention x JOIN articles a ON a.id=CAST(x.target AS INTEGER) JOIN sources s ON s.id=a.source_id "
        "LEFT JOIN outlets o ON o.id=s.outlet_id WHERE x.kind='article' AND x.source='telegram' AND x.metric='views' "
        "AND a.seen_at>=? GROUP BY a.id ORDER BY views DESC LIMIT 30", (since,))]
    lists = [dict(r) for r in con.execute(
        "SELECT m.outlet, m.list, m.rank, m.title, m.url, m.article_id, "
        "(SELECT sa.story_id FROM story_articles sa WHERE sa.article_id=m.article_id) story_id FROM most_read m "
        "WHERE m.day=(SELECT MAX(day) FROM most_read) ORDER BY m.outlet, m.list, m.rank")]
    shared = [dict(r) for r in con.execute(
        "SELECT st.id, st.title, st.outlets, "
        "SUM(CASE WHEN x.source='hn' AND x.metric='points' THEN x.value ELSE 0 END) hn_points, "
        "SUM(CASE WHEN x.source='hn' AND x.metric='comments' THEN x.value ELSE 0 END) hn_comments, "
        "SUM(CASE WHEN x.source='bluesky' AND x.metric='posts' THEN x.value ELSE 0 END) bsky_posts, "
        "SUM(CASE WHEN x.source='bluesky' AND x.metric='likes' THEN x.value ELSE 0 END) bsky_likes "
        # the latest reading per article, source and metric first, then join to stories (fast whatever the plan)
        "FROM (SELECT y.target, y.source, y.metric, y.value FROM attention y "
        "      JOIN (SELECT target, source, metric, MAX(at) at FROM attention WHERE kind='article' "
        "            AND source IN ('hn','bluesky') GROUP BY target, source, metric) l "
        "      ON l.target=y.target AND l.source=y.source AND l.metric=y.metric AND l.at=y.at WHERE y.kind='article') x "
        "JOIN story_articles sa ON CAST(sa.article_id AS TEXT)=x.target JOIN stories st ON st.id=sa.story_id "
        "WHERE st.last_seen>=? GROUP BY st.id ORDER BY (hn_points + bsky_likes) DESC LIMIT 30",
        ((datetime.now(timezone.utc) - timedelta(days=3)).isoformat(timespec="seconds"),))]
    keys = {"nyt": bool(os.environ.get("NYT_API_KEY")), "guardian": bool(os.environ.get("GUARDIAN_API_KEY")),
            "bluesky_login": bool(os.environ.get("BSKY_HANDLE") and os.environ.get("BSKY_APP_PASSWORD"))}
    return {"day": day, "wiki": wiki, "telegram": tg, "lists": lists, "shared": shared, "keys": keys}
