"""The collector: fetches each due source politely and stores what is new.

Polite means: one request at a time, a pause between requests to the same site, the feed's
own ETag / Last-Modified honoured, and a site that refuses us (401, 403, 429, 451) is not
asked again until the refusal is cleared on the Desk. What a source sent is kept as a raw copy
under raw/<source>/<day>.jsonl.gz for `raw_keep_days`, so better methods can re-run: each fetch that
brought something new (or nothing readable); a resend of items already stored is not kept again.
Items whose link leads to another site than the outlet's own are left out and counted (feedcheck.py).
"""

from __future__ import annotations

import gzip
import hashlib
import html
import io
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from newsdesk import __version__, config, feedcheck, safe
from newsdesk.mend import mend

log = logging.getLogger("newsdesk.collect")

USER_AGENT = f"Newsdesk/{__version__} (personal news reader; low volume)"
REFUSALS = {401, 403, 429, 451}
SAME_SITE_GAP = 2.0  # seconds between two requests to the same site
_last_hit: dict[str, float] = {}

DROP_PARAMS = re.compile(r"^(utm_|fbclid|gclid|ocid|cmpid|at_|ns_|mc_|xtor|ref$|rss$|ito$|smid$|s_cid$)", re.I)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def client(transport: httpx.BaseTransport | None = None) -> httpx.Client:
    """For everything read from the internet: see safe.hooks for what it refuses."""
    return httpx.Client(timeout=25, follow_redirects=True, event_hooks=safe.hooks(), transport=transport,
                        headers={"User-Agent": USER_AGENT, "Accept-Language": "*"})


def url_key(url: str) -> str:
    """The link without tracking bits, www, scheme or trailing slash, so repeats match."""
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return url.strip()
    host = (p.hostname or "").lower().removeprefix("www.").removeprefix("amp.").removeprefix("m.")
    q = urlencode(sorted((k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not DROP_PARAMS.match(k)))
    path = re.sub(r"/amp/?$|/+$", "", p.path) or "/"
    return urlunsplit(("", host, path, q, ""))[2:]


_SECOND = {"co", "com", "org", "net", "gov", "govt", "gob", "gouv", "go", "ac", "edu", "or", "ne", "nom", "mil", "info", "in"}


def site(url: str) -> str:
    """The site a link belongs to: news.bbc.co.uk -> bbc.co.uk, edition.cnn.com -> cnn.com."""
    try:
        host = (urlsplit(url if "//" in url else "//" + url).hostname or "").lower().strip(".")
    except ValueError:
        return ""
    parts = host.split(".")
    keep = 3 if len(parts) > 2 and len(parts[-1]) == 2 and parts[-2] in _SECOND else 2
    return ".".join(parts[-keep:])


_BLOCK = re.compile(r"<(script|style)\b", re.I)


def _drop_blocks(text: str) -> str:
    """Without scripts and styles. One pass, so a feed full of unfinished tags costs no time."""
    out, at, low = [], 0, None
    while m := _BLOCK.search(text, at):
        low = low if low is not None else text.lower() if len(text.lower()) == len(text) else text
        tag = m[1].lower()
        end = low.find(f"</{tag}", m.end())
        out.append(text[at:m.start()])
        if end < 0:                              # never closed: the rest is script
            return " ".join(out)
        close = text.find(">", end)
        at = close + 1 if close >= 0 else len(text)
    return " ".join(out + [text[at:]])


def plain(text: str | None, limit: int = 2000) -> str:
    """HTML to plain text, spaces tidied."""
    if not text:
        return ""
    t = _drop_blocks(text)
    t = re.sub(r"<br\s{0,9}/?>|</p>", "\n", t, flags=re.I)
    end = t.rfind(">") + 1                       # past the last ">" there is no tag to look for
    t = html.unescape(re.sub(r"<[^>]+>", " ", t[:end]) + t[end:])
    if re.search(r"&(#\d+|#x[0-9a-fA-F]+|[a-zA-Z]+);", t):  # some feeds escape twice
        t = html.unescape(t)
    t = safe.clean(mend(t))
    t = re.sub(r"[^\S\n]+", " ", t)
    t = re.sub(r"\s*\n\s*", "\n", t).strip()
    return t[:limit]


def polite_wait(url: str) -> None:
    host = urlsplit(url).hostname or ""
    gap = SAME_SITE_GAP - (time.monotonic() - _last_hit.get(host, -1e9))
    if gap > 0:
        time.sleep(gap)
    _last_hit[host] = time.monotonic()


def save_raw(source_id: str, record: dict) -> str:
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    p = config.path("raw", source_id.replace("/", "_"), f"{day}.jsonl.gz")
    with gzip.open(p, "at", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return str(p.relative_to(config.home()))


def iso(t) -> str | None:
    """feedparser's time tuple (UTC) to ISO text; None if missing or in the far future."""
    if not t:
        return None
    try:
        d = datetime(*t[:6], tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    if d > datetime.now(timezone.utc) + timedelta(hours=2):
        return None
    return d.isoformat(timespec="seconds")


# feeds that print local time with no zone, by host
LOCAL_TZ = {"www.interest.co.nz": "Pacific/Auckland", "interest.co.nz": "Pacific/Auckland"}
_LOOSE = re.compile(r"(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3})[a-z]*\.?\s+(\d{2,4}),?\s+(\d{1,2}):(\d{2})\s*([ap]m)?", re.I)
_MON = {m: k for k, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def loose_date(text: str | None, link: str = "") -> str | None:
    """Dates feedparser cannot read, like '20th Dec 26, 6:00am' (local time of the feed's site)."""
    m = _LOOSE.search(text or "")
    if not m or m.group(2).lower()[:3] not in _MON:
        return None
    from urllib.parse import urlparse
    from zoneinfo import ZoneInfo

    day, mon, year, hh, mm, ap = m.groups()
    y = int(year) + (2000 if len(year) == 2 else 0)
    h = int(hh) % 12 + (12 if (ap or "").lower() == "pm" else 0) if ap else int(hh)
    tz = LOCAL_TZ.get(urlparse(link).hostname or "")
    try:
        d = datetime(y, _MON[mon.lower()[:3]], int(day), h, int(mm), tzinfo=ZoneInfo(tz) if tz else timezone.utc)
    except (ValueError, KeyError):
        return None
    d = d.astimezone(timezone.utc)
    return None if d > datetime.now(timezone.utc) + timedelta(hours=2) else d.isoformat(timespec="seconds")


def parse_feed(content: bytes) -> list[dict]:
    import feedparser

    feed = feedparser.parse(io.BytesIO(content))   # never bare bytes: feedparser first tries those as a file name
    items = []
    for e in feed.entries:
        link = e.get("link") or ""
        title = plain(e.get("title"), 500)
        if not link or not title:
            continue
        image = None
        for m in (e.get("media_content") or []) + (e.get("media_thumbnail") or []):
            if m.get("url"):
                image = m["url"]
                break
        if not image:
            for l in e.get("links") or []:
                if l.get("rel") == "enclosure" and str(l.get("type", "")).startswith("image"):
                    image = l.get("href")
                    break
        body = ""
        if e.get("content"):
            body = plain(e["content"][0].get("value"), 20000)
        items.append({
            "url": link, "headline": title, "lead": plain(e.get("summary"), 1500), "_html": e.get("summary") or "",
            "body": body if len(body) > 600 else "", "image": image,
            "published_at": iso(e.get("published_parsed") or e.get("updated_parsed"))
            or loose_date(e.get("published") or e.get("updated"), link),
        })
    return items


HREF = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.I)
CREDIT = re.compile(r"\s*\(([^()]{2,80})\)\s*$")


def unwrap(address: str, items: list[dict]) -> list[dict]:
    """Aggregators. Hacker News (hnrss.org) links to the article already; only its summary (links, points) is
    dropped. Techmeme links to its own page and add a credit to the headline. Each item is stored under
    the original article's address with the plain headline, so when Newsdesk also reads that outlet the item is
    the same article (stored once), and a copy with another address is found as a copy by its headline."""
    host = (urlsplit(address).hostname or "").removeprefix("www.")
    for it in items:
        html_ = it.pop("_html", "")
        if host == "hnrss.org":   # Hacker News: the link is the article; the summary is only links and counts
            it["lead"] = None
            continue
        if host != "techmeme.com":
            continue
        for h in HREF.findall(html_ or ""):
            hh = (urlsplit(h).hostname or "").removeprefix("www.")
            if h.startswith("http") and hh and hh != "techmeme.com":
                it["url"] = h
                break
        m = CREDIT.search(it["headline"])
        if m and ("/" in m.group(1) or len(m.group(1).split()) <= 4):
            it["via"] = m.group(1)
            it["headline"] = it["headline"][:m.start()].strip()
        if it.get("lead") and it["lead"].startswith(it["headline"]):
            it["lead"] = None
    return items


def parse_telegram(page: str, handle: str) -> list[dict]:
    """Posts from the public preview page t.me/s/<handle>."""
    from lxml import html as lh

    doc = lh.fromstring(page)
    items = []
    for m in doc.xpath('//div[contains(@class,"tgme_widget_message ") and @data-post]'):
        post = m.get("data-post")
        texts = m.xpath('.//div[contains(@class,"tgme_widget_message_text")]')
        if not texts:
            continue
        for br in texts[0].xpath(".//br"):
            br.tail = "\n" + (br.tail or "")
        text = re.sub(r"[ \t]+", " ", safe.clean(texts[0].text_content())).strip()
        if not text:
            continue
        when = m.xpath(".//time/@datetime")
        first = text.split("\n", 1)[0]
        views = count(" ".join(m.xpath('.//span[contains(@class,"tgme_widget_message_views")]/text()')))
        reactions = sum(count(x) or 0 for x in m.xpath('.//*[contains(@class,"tgme_reaction")]/text()[normalize-space()]'))
        items.append({
            "url": f"https://t.me/{post}", "headline": first[:200] + ("..." if len(first) > 200 else ""),
            "lead": text[:3000], "body": "", "image": None,
            "published_at": datetime.fromisoformat(when[0]).astimezone(timezone.utc).isoformat(timespec="seconds")
            if when else None,
            "views": views, "reactions": reactions or None,
        })
    return items


def count(text: str | None) -> int | None:
    """Telegram's short counts: 950, 12.3K, 1.2M."""
    m = re.search(r"([\d.,]+)\s*([KkMm]?)", text or "")
    if not m:
        return None
    try:
        v = float(m.group(1).replace(",", "."))
    except ValueError:
        return None
    return int(v * {"k": 1e3, "m": 1e6}.get(m.group(2).lower(), 1))


def room(con, source: dict, s: dict, at: datetime | None = None) -> int | None:
    """How many more new articles this source may add now under the daily caps (None: no cap).

    The caps are per UTC day and spread over it: by hour h a capped outlet may have taken (h+1)/24 of
    its cap, so a busy feed does not use the whole day's room in the morning."""
    caps = []
    at = at or datetime.now(timezone.utc)
    day = at.strftime("%Y-%m-%dT00:00:00")
    share = (at.hour + 1) / 24
    o = con.execute("SELECT o.id, o.family, o.ownership FROM sources s JOIN outlets o ON o.id=s.outlet_id WHERE s.id=?",
                    (source["id"],)).fetchone()
    if o is None:
        return None
    cap = int(s.get("outlet_daily_cap", 0) or 0)
    if cap > 0:
        n = con.execute("SELECT COUNT(*) FROM articles a JOIN sources s ON s.id=a.source_id WHERE s.outlet_id=? AND a.seen_at>=?",
                        (o["id"], day)).fetchone()[0]
        caps.append(int(cap * share) + 1 - n)
    cap = int(s.get("state_family_daily_cap", 0) or 0)
    if cap > 0 and o["ownership"] in ("state", "party"):
        n = con.execute("SELECT COUNT(*) FROM articles a JOIN sources s ON s.id=a.source_id JOIN outlets o ON o.id=s.outlet_id "
                        "WHERE o.family=? AND a.seen_at>=?", (o["family"] or o["id"], day)).fetchone()[0]
        caps.append(int(cap * share) + 1 - n)
    return max(0, min(caps)) if caps else None


def store(con, source: dict, items: list[dict], max_age_days: float = 14, limit: int | None = None) -> int:
    """Add new articles; returns how many were new. Items dated older than max_age_days are left out, and
    with `limit` no more than that many are added (the rest are counted in `store.capped`)."""
    new = 0
    store.capped = 0
    unchecked = 1 if source["kind"] == "telegram" else 0
    seen = now()
    oldest = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat(timespec="seconds") if max_age_days else ""
    with con:
        for it in items:
            url = safe.web_url(it["url"])
            if not url:
                continue
            it = {**it, "url": url, "image": safe.web_url(it.get("image"))}
            if oldest and it.get("published_at") and it["published_at"] < oldest:
                continue
            if limit is not None and new >= limit:
                if not con.execute("SELECT 1 FROM articles WHERE url_key=?", (url_key(it["url"]),)).fetchone():
                    store.capped += 1
                continue
            cur = con.execute(
                "INSERT OR IGNORE INTO articles(source_id, url, url_key, language, published_at, seen_at, headline, lead, "
                "body, image, unchecked) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (source["id"], it["url"], url_key(it["url"]), source["language"], it.get("published_at") or seen, seen,
                 it["headline"], it.get("lead") or None, it.get("body") or None, it.get("image"), unchecked))
            if cur.rowcount:
                new += 1
                con.execute("INSERT INTO articles_fts(rowid, headline, lead, english) VALUES (?,?,?,'')",
                            (cur.lastrowid, it["headline"], it.get("lead") or ""))
            if it.get("views") is not None:      # Telegram: views (and reactions) each time the page is read
                aid = cur.lastrowid if cur.rowcount else (con.execute(
                    "SELECT id FROM articles WHERE url_key=?", (url_key(it["url"]),)).fetchone() or [None])[0]
                if aid:
                    con.execute("INSERT INTO attention(kind, target, source, metric, value, at) VALUES ('article',?,?,?,?,?)",
                                (str(aid), "telegram", "views", it["views"], seen))
                    if it.get("reactions"):
                        con.execute("INSERT INTO attention(kind, target, source, metric, value, at) VALUES ('article',?,?,?,?,?)",
                                    (str(aid), "telegram", "reactions", it["reactions"], seen))
    return new


def fetch_source(con, http: httpx.Client, source: dict, max_age_days: float = 14, s: dict | None = None) -> dict:
    """Fetch one source and store what is new. Returns a small report."""
    started = now()
    fid = con.execute("INSERT INTO fetches(source_id, started_at) VALUES (?,?)", (source["id"], started)).lastrowid
    con.commit()
    status, items, new, error, capped, other = None, [], 0, None, 0, {}
    try:
        if source["kind"] == "telegram":
            url = f"https://t.me/s/{source['address']}"
            headers = {}
        else:
            url = source["address"]
            headers = {k: v for k, v in (("If-None-Match", source.get("etag")),
                                         ("If-Modified-Since", source.get("modified"))) if v}
        polite_wait(url)
        r = http.get(url, headers=headers)
        status = r.status_code
        if status == 304:
            pass
        elif status in REFUSALS:
            error = f"refused ({status})"
        elif status >= 400:
            error = f"HTTP {status}"
        else:
            items = parse_telegram(r.text, source["address"]) if source["kind"] == "telegram" else parse_feed(r.content)
            items = unwrap(source["address"], items)
            if not items:
                error = "no items found (layout changed or not a feed?)"
            good = items
            if (s or {}).get("feed_link_check", True):
                good, other = feedcheck.check(con, source, items)
            new = store(con, source, good, max_age_days, room(con, source, s or {}))
            capped = store.capped
            if new or not items:  # a copy of what was sent when it brought something new (or nothing readable)
                save_raw(source["id"], {"at": started, "status": status, "url": str(r.url), "items": items})
        with con:
            if status in REFUSALS:
                con.execute("UPDATE sources SET last_try=?, refused_at=?, refused_why=? WHERE id=?",
                            (started, started, error, source["id"]))
            else:
                ok = error is None
                con.execute(
                    "UPDATE sources SET last_try=?, last_ok=CASE WHEN ? THEN ? ELSE last_ok END, "
                    "last_new=CASE WHEN ?>0 THEN ? ELSE last_new END, etag=COALESCE(?, etag), modified=COALESCE(?, modified) "
                    "WHERE id=?",
                    (started, ok, started, new, started, r.headers.get("ETag") if ok else None,
                     r.headers.get("Last-Modified") if ok else None, source["id"]))
    except Exception as exc:  # noqa: BLE001 - whatever one source sends, the others are still read
        error = f"{type(exc).__name__}: {exc}"[:300]
        with con:
            con.execute("UPDATE sources SET last_try=? WHERE id=?", (started, source["id"]))
    with con:
        con.execute("UPDATE fetches SET finished_at=?, status=?, items=?, new_items=?, error=?, capped=?, elsewhere=?, elsewhere_sites=? WHERE id=?",
                    (now(), status, len(items), new, error, capped or None, sum(other.values()) or None,
                     json.dumps(dict(other.most_common(10))) if other else None, fid))
    newest = max((i["published_at"] for i in items if i.get("published_at")), default=None)
    return {"source": source["id"], "status": status, "items": len(items), "new": new, "error": error, "newest": newest,
            "capped": capped, "elsewhere": sum(other.values())}


def due_sources(con, s: dict, at: datetime | None = None) -> list[dict]:
    at = at or datetime.now(timezone.utc)
    kinds = ["rss"] + (["telegram"] if s.get("telegram_on", True) else [])
    rows = con.execute(
        f"SELECT * FROM sources WHERE on_=1 AND refused_at IS NULL AND kind IN ({','.join('?' * len(kinds))}) "
        "ORDER BY COALESCE(last_try, '')", kinds).fetchall()
    out = []
    for r in rows:
        last = datetime.fromisoformat(r["last_try"]) if r["last_try"] else None
        if last is None or (at - last).total_seconds() >= r["every_minutes"] * 60 - 30:
            out.append(dict(r))
    return out


def run(con, s: dict, limit_seconds: float = 240, http: httpx.Client | None = None) -> int:
    """Fetch due sources until done or the time limit; returns new articles."""
    from newsdesk import sources

    sources.sync(con)
    start, total = time.monotonic(), 0
    own = http is None
    http = http or client()
    try:
        for src in due_sources(con, s):
            if time.monotonic() - start > limit_seconds:
                break
            rep = fetch_source(con, http, src, float(s.get("collect_max_age_days", 14)), s)
            total += rep["new"]
            if rep["error"]:
                log.info("%s: %s", src["id"], rep["error"])
    finally:
        if own:
            http.close()
    return total


def clean_raw(s: dict) -> int:
    """Delete raw copies older than raw_keep_days. Returns files deleted."""
    root = config.home() / "raw"
    if not root.exists():
        return 0
    cut = (datetime.now(timezone.utc) - timedelta(days=int(s["raw_keep_days"]))).strftime("%Y-%m-%d")
    n = 0
    for p in root.glob("*/*.jsonl.gz"):
        if p.name[:10] < cut:
            p.unlink(missing_ok=True)
            n += 1
    return n


def sig(headline: str) -> str:
    words = re.findall(r"\w{3,}", headline.lower())
    return hashlib.sha1(" ".join(words).encode("utf-8")).hexdigest()[:16] if words else ""
