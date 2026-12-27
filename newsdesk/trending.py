"""Trending: what people in a country search for or talk about, beside what outlets cover. Never part of the score.

Lists, each read every `trending_every_minutes`:
- Google Trends "trending now", one RSS feed per country (no key): the search, about how many searches, and up to three
  news links Google ties to it. The feed is not in rank order, so the place is worked out from the search counts.
- China's hot lists (Weibo, Baidu, Zhihu, Douyin, Toutiao, The Paper) through newsnow, a free service somebody runs
  on goodwill: few requests, and `trending_china_url` can point to a copy of your own.

A site that says no (401, 403, 429, 451) is left alone for a day. An item keeps one row for as long as it stays on its
list (a gap of up to GAP_HOURS counts as the same spell): first and last seen, best place and the way it moved.

Each item is matched to our stories: first through Google's news links (when we hold that article), else by meaning
with the grouping vectors. An item with no story from 2+ outlets is "searched, not covered"; it is only said once the
match has really been tried. When the PC is idle the local model sorts the items (most searches are sport and stars, hidden
unless asked for) and puts other languages into English.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timedelta, timezone

import httpx
import numpy as np

from newsdesk import collect, config, gpu, group, themes, translate

log = logging.getLogger("newsdesk.trending")
GOOGLE = "https://trends.google.com/trending/rss"
HT = "{https://trends.google.com/trending/rss}"
CHINA = {"weibo": "Weibo", "baidu": "Baidu", "zhihu": "Zhihu", "douyin": "Douyin", "toutiao": "Toutiao", "thepaper": "The Paper"}
CHINA_TOP = 30           # places kept per hot list
GAP_HOURS = 24           # off the list for longer than this: a new spell
REST_HOURS = 24          # a site that refused is left alone this long
STORY_DAYS = 3
RUN_SECONDS = 90         # the worker does one thing at a time: a run stops here and goes on next time
WORDS_PER_RUN = 120
# ISO3 -> (Google's two-letter code, name, main language of its searches)
PLACES = {
    "NZL": ("NZ", "New Zealand", "en"), "AUS": ("AU", "Australia", "en"), "USA": ("US", "United States", "en"),
    "GBR": ("GB", "United Kingdom", "en"), "CAN": ("CA", "Canada", "en"), "IRL": ("IE", "Ireland", "en"),
    "IND": ("IN", "India", "en"), "JPN": ("JP", "Japan", "ja"), "KOR": ("KR", "South Korea", "ko"),
    "DEU": ("DE", "Germany", "de"), "FRA": ("FR", "France", "fr"), "ITA": ("IT", "Italy", "it"),
    "ESP": ("ES", "Spain", "es"), "BRA": ("BR", "Brazil", "pt"), "MEX": ("MX", "Mexico", "es"),
    "ARG": ("AR", "Argentina", "es"), "ZAF": ("ZA", "South Africa", "en"), "NGA": ("NG", "Nigeria", "en"),
    "KEN": ("KE", "Kenya", "en"), "EGY": ("EG", "Egypt", "ar"), "TUR": ("TR", "Türkiye", "tr"),
    "SAU": ("SA", "Saudi Arabia", "ar"), "IDN": ("ID", "Indonesia", "id"), "PHL": ("PH", "Philippines", "en"),
    "UKR": ("UA", "Ukraine", "uk"), "SGP": ("SG", "Singapore", "en"), "MYS": ("MY", "Malaysia", "en"),
    "ISR": ("IL", "Israel", "he"), "POL": ("PL", "Poland", "pl"), "NLD": ("NL", "Netherlands", "nl"),
    "SWE": ("SE", "Sweden", "sv"), "NOR": ("NO", "Norway", "no"), "CHL": ("CL", "Chile", "es"),
    "COL": ("CO", "Colombia", "es"), "PER": ("PE", "Peru", "es"), "VNM": ("VN", "Vietnam", "vi"),
    "TWN": ("TW", "Taiwan", "zh"), "HKG": ("HK", "Hong Kong", "zh"),
}
NAMES = {**{k: v[1] for k, v in PLACES.items()}, "CHN": "China"}
# sport and show business, hidden unless asked for
FUN = re.compile(themes.SPORT.pattern + r"|\b(?:nascar|ufc|wwe|boxing|lineups?|kick-?off|odds|injury update|"
                 r"box office|celebrit|actor|actress|singer|rapper|album|movie|film|trailer|netflix|disney|reality tv|tv show|"
                 r"episode|season \d|k-?pop|concert|grammy|oscars?|golden globes?|lottery|lotto|powerball|horoscope|wordle)", re.I)
VERSUS = re.compile(r"\bvs?\b", re.I)            # "rockets vs thunder": counts in the search itself, not in a headline


def is_fun(term: str, about: str = "") -> bool:
    return bool(VERSUS.search(term) or FUN.search(f"{term} {about}"))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


# ---------------------------------------------------------------------------------------------- the lists

def lists(s: dict) -> list[tuple[str, str]]:
    """(place, list) pairs to read."""
    out = [(p, "google") for p in s.get("trending_countries") or [] if p in PLACES]
    if s.get("trending_china_on", True):
        out += [("CHN", k) for k in CHINA]
    return out


def traffic(text: str | None) -> int | None:
    """'2,000+', '20K+' or '1M+' as a number."""
    m = re.match(r"\s*([\d.,]+)\s*([KkMm]?)", text or "")
    if not m:
        return None
    try:
        return int(float(m.group(1).replace(",", "")) * {"": 1, "k": 1000, "m": 1_000_000}[m.group(2).lower()])
    except ValueError:
        return None


def parse_google(content: bytes) -> list[dict]:
    from lxml import etree

    try:
        root = etree.fromstring(content, etree.XMLParser(resolve_entities=False, no_network=True, recover=True))
    except etree.XMLSyntaxError:          # nothing in it at all
        return []
    out = []
    for it in root.iter("item") if root is not None else []:
        term = collect.plain(it.findtext("title"), 200)
        if not term:
            continue
        links = [{"title": collect.plain(n.findtext(HT + "news_item_title"), 300), "url": n.findtext(HT + "news_item_url") or "",
                  "source": collect.plain(n.findtext(HT + "news_item_source"), 80)} for n in it.findall(HT + "news_item")]
        out.append({"term": term, "traffic": traffic(it.findtext(HT + "approx_traffic")),
                    "links": [x for x in links if x["url"].startswith("http")][:3], "url": None})
    out.sort(key=lambda d: -(d["traffic"] or 0))       # the feed is newest first; most searched gets place 1
    return out


def parse_china(data: dict) -> list[dict]:
    out = []
    for it in (data.get("items") or [])[:CHINA_TOP]:
        term = collect.plain(str(it.get("title") or ""), 200)
        url = str(it.get("url") or "")
        if term:
            out.append({"term": term, "traffic": None, "links": [], "url": url if url.startswith("http") else None})
    return out


def fetch(http, s: dict, place: str, lst: str) -> list[dict]:
    if lst == "google":
        url, params = GOOGLE, {"geo": PLACES[place][0]}
    else:
        url, params = s.get("trending_china_url") or config.DEFAULTS["trending_china_url"], {"id": lst}
    collect.polite_wait(url)
    r = http.get(url, params=params)
    r.raise_for_status()
    return parse_google(r.content) if lst == "google" else parse_china(r.json())


def store(con, place: str, lst: str, items: list[dict], now: datetime) -> int:
    """Add a reading of one list: known items move on, new ones start a spell. Returns how many are new."""
    stamp, since = _iso(now), _iso(now - timedelta(hours=GAP_HOURS))
    open_ = {r["term"].casefold(): r for r in con.execute(
        "SELECT id, term, best_rank, traffic, path, links FROM trends WHERE place=? AND list=? AND last_at>=? ORDER BY last_at",
        (place, lst, since))}
    con.execute("UPDATE trends SET on_now=0 WHERE place=? AND list=? AND on_now=1", (place, lst))
    new, seen = 0, set()
    for rank, it in enumerate(items, 1):
        key = it["term"].casefold()
        if key in seen:
            continue
        seen.add(key)
        r = open_.get(key)
        if r:
            path = json.loads(r["path"])
            if path[-1][1] != rank:            # the way it moved: only the changes
                path.append([stamp, rank])
            links = it["links"] or json.loads(r["links"] or "[]")
            con.execute("UPDATE trends SET last_at=?, on_now=1, rank=?, best_rank=?, traffic=?, path=?, links=? WHERE id=?",
                        (stamp, rank, min(rank, r["best_rank"]), max(it["traffic"] or 0, r["traffic"] or 0) or None,
                         json.dumps(path), json.dumps(links, ensure_ascii=False), r["id"]))
        else:
            fun = is_fun(it["term"], " ".join(x["title"] for x in it["links"]))
            con.execute("INSERT INTO trends(place, list, term, traffic, url, links, first_at, last_at, on_now, rank, best_rank, path, fun) "
                        "VALUES (?,?,?,?,?,?,?,?,1,?,?,?,?)",
                        (place, lst, it["term"], it["traffic"], it["url"], json.dumps(it["links"], ensure_ascii=False), stamp, stamp,
                         rank, rank, json.dumps([[stamp, rank]]), int(fun)))
            new += 1
    return new


def run(con, s: dict, http: httpx.Client | None = None, ollama=None) -> int:
    """Read the lists that are due, then match. Returns new items."""
    if not s.get("trending_on", True):
        return 0
    now, start = _now(), _now()
    state = {(r["place"], r["list"]): r for r in con.execute("SELECT * FROM trend_lists")}
    every = timedelta(minutes=max(30, int(s.get("trending_every_minutes", 120))) - 5)
    rest = _iso(now - timedelta(hours=REST_HOURS))
    resting = {"google" if l == "google" else "china" for (_, l), r in state.items() if (r["refused_at"] or "") > rest}
    own = http is None
    http = http or collect.client()
    n = 0
    try:
        for place, lst in lists(s):
            site = "google" if lst == "google" else "china"
            r = state.get((place, lst))
            if site in resting or (r and r["tried_at"] > _iso(now - every)):
                continue
            if (_now() - start).total_seconds() > RUN_SECONDS:
                break
            stamp, items, error, refused = _iso(_now()), [], None, None
            try:
                items = fetch(http, s, place, lst)
                error = None if items else "the list came back empty"
            except httpx.HTTPStatusError as exc:
                error = f"HTTP {exc.response.status_code}"
                if exc.response.status_code in collect.REFUSALS:
                    refused = stamp
                    resting.add(site)
                    log.info("Trending: %s said no (%s); left alone for a day", site, error)
            except Exception as exc:  # noqa: BLE001 - one list failing does not stop the others
                error = str(exc)[:200] or type(exc).__name__
            with con:
                if items:
                    n += store(con, place, lst, items, _now())
                con.execute("INSERT INTO trend_lists(place, list, tried_at, ok_at, items, error, refused_at) VALUES (?,?,?,?,?,?,?) "
                            "ON CONFLICT(place, list) DO UPDATE SET tried_at=excluded.tried_at, ok_at=COALESCE(excluded.ok_at, ok_at), "
                            "items=excluded.items, error=excluded.error, refused_at=excluded.refused_at",
                            (place, lst, stamp, stamp if items else None, len(items), error, refused))
    finally:
        if own:
            http.close()
    match(con, s, ollama)
    return n


# ---------------------------------------------------------------------------------------------- English

def language(place: str, lst: str, term: str) -> str:
    lang = "zh" if lst != "google" else PLACES[place][2] if place in PLACES else "en"
    if lang == "en" and not term.isascii() and re.search(r"[^\W\d_]", re.sub(r"[A-Za-zÀ-ɏ]", "", term)):
        return "the language it is written in"      # a Hindi search in India, an Arabic one in the UK
    return lang


def words(con, s: dict, client=None) -> int:
    """Let the local model sort waiting items (news, sport, show business, daily life) and put them into English
    (heavy step: idle time and quiet hours). Until then the words of an item decide whether it is sport."""
    if not (s.get("trending_on", True) and s.get("translate_on", True)) or gpu.paused():
        return 0
    todo = con.execute("SELECT id, place, list, term, links FROM trends WHERE kind IS NULL AND last_at>=? ORDER BY last_at DESC, rank LIMIT ?",
                       (_iso(_now() - timedelta(days=2)), WORDS_PER_RUN)).fetchall()
    if not todo:
        return 0
    url = s.get("ollama_url", "http://127.0.0.1:11434").rstrip("/")
    own = client is None
    client = client or httpx.Client()
    n = 0
    try:
        model = translate.pick_model(client, url, s.get("translate_model", ""))
        if not model:
            return 0
        size = max(1, int(s.get("translate_batch", 10)))
        for k in range(0, len(todo), size):
            part = todo[k:k + size]
            items = [{"i": i, "language": translate.LANG_NAMES.get(lang := language(r["place"], r["list"], r["term"]), lang), "h": r["term"],
                      "l": next((x["title"] for x in json.loads(r["links"] or "[]")), "")} for i, r in enumerate(part)]
            try:
                with gpu.GUARD.using(client, model, "chat", url):
                    got = translate.split_retry(lambda xs: _ask(client, url, model, xs, translate.think_setting(s, "translate_think", False)),
                                                items, "Trending words")
            except gpu.Paused:
                break
            except Exception as exc:  # noqa: BLE001
                log.warning("Trending words stopped: %s", exc)
                break
            with con:
                for i, r in enumerate(part):
                    if i in got:
                        en, about, kind = got[i]
                        # matched again on the English, as an English-only embedding model could not before
                        con.execute("UPDATE trends SET en=?, about=?, kind=?, fun=?, how=CASE WHEN how='link' THEN how END, "
                                    "sim=CASE WHEN how='link' THEN sim END, story_id=CASE WHEN how='link' THEN story_id END WHERE id=?",
                                    (en[:200], about[:300] or None, kind, int(kind in ("sport", "show")), r["id"]))
                        n += 1
    finally:
        if own:
            client.close()
    if n:
        match(con, s)
    return n


KINDS = ("news", "sport", "show", "daily")
SYSTEM = ("You sort and translate things people search for online. Each item has the search (h), its language, and a headline "
          "found beside it (l), which can be empty or about something else. For each item give: h, the search in plain English "
          "(keep names); l, the headline in plain English, empty when there is none; k, one of: news (politics, war, economy, "
          "companies, disasters, crime, health, science, technology, society), sport (teams, players, matches, darts, racing), "
          "show (celebrities, royals, films, TV, music, games, lotteries), daily (weather forecasts, timetables, jobs, exam "
          "results, shopping, public holidays, how to do something). Go by what most people searching it that day want. Reply with "
          "JSON only: {\"items\": [{\"i\": <number>, \"h\": <search>, \"l\": <headline>, \"k\": <kind>}]} with one entry for "
          "every item you were given.")


def _ask(client, url: str, model: str, items: list[dict], think) -> dict[int, tuple[str, str, str]]:
    text = translate.chat_json(client, url, model, SYSTEM, json.dumps({"items": items}, ensure_ascii=False), think=think)
    try:
        data = json.loads(text)
    except ValueError:
        translate.note("bad_json")
        return {}
    rows = data.get("items", data) if isinstance(data, dict) else data
    known = {it["i"]: it for it in items}
    out = {}
    for x in rows if isinstance(rows, list) else []:
        i = x.get("i") if isinstance(x, dict) else None
        if i in known and x.get("k") in KINDS:
            out[i] = (str(x.get("h") or "").strip() or known[i]["h"], str(x.get("l") or "").strip(), x["k"])
    return out


# ---------------------------------------------------------------------------------------------- matching

MATCH = {"bge-m3": 0.70}   # tried on a day's real searches and stories, December 2026: right pairs were 0.72-0.94, wrong ones up to 0.66
MATCH_OTHER = 0.86


def texts_of(r, multilingual: bool) -> list[str]:
    """What is compared with the stories: the headlines Google gives beside the search. The search itself is often a bare name, which
    matches poorly even mixed in, so it counts only when it has no headline (China's lists, whose items are headlines)."""
    heads = [x["title"] for x in json.loads(r["links"] or "[]") if x["title"]]
    if not multilingual and language(r["place"], r["list"], r["term"]) != "en":
        return [t for t in [r["about"] or ("" if heads else r["en"])] if t]       # an English-only model waits for the English
    if heads:
        return heads
    return [r["en"] or r["term"]]


def match(con, s: dict, client=None) -> int:
    """Tie the items of the last two days to our stories. Items without a story are tried again, as stories come later."""
    now = _now()
    rows = con.execute("SELECT id, place, list, term, en, about, links FROM trends WHERE last_at>=? AND (how IS NULL OR how<>'link') "
                       "ORDER BY last_at DESC, rank LIMIT 3000", (_iso(now - timedelta(days=2)),)).fetchall()
    n, left = 0, []
    with con:
        for r in rows:
            sid = None
            for x in json.loads(r["links"] or "[]"):
                got = con.execute("SELECT sa.story_id FROM articles a JOIN story_articles sa ON sa.article_id IN (a.id, a.wire_of) "
                                  "JOIN stories st ON st.id=sa.story_id WHERE a.url_key=? AND st.status<>'merged' LIMIT 1",
                                  (collect.url_key(x["url"]),)).fetchone()
                if got:
                    sid = got[0]
                    break
            if sid:
                con.execute("UPDATE trends SET story_id=?, how='link', sim=1 WHERE id=?", (sid, r["id"]))
                n += 1
            else:
                left.append(r)
    group.attach(con)
    model = group.meta(con, "model")
    if not left or not model:
        return n
    base = model.split("/")[-1].split(":")[0]
    multi = any(base.startswith(m) for m in group.MULTILINGUAL)
    vecs = _vectors(con, s, model, {(r["id"], k): t for r in left for k, t in enumerate(texts_of(r, multi))}, client)
    st = con.execute("SELECT st.id, sv.v FROM stories st JOIN vec.svec sv ON sv.story_id=st.id WHERE st.status<>'merged' AND st.last_seen>=?",
                     (_iso(now - timedelta(days=STORY_DAYS)),)).fetchall()
    if not vecs or not st:
        return n
    M = np.stack([group.unit(group.unpack32(x["v"])) for x in st])
    at = float(s.get("trending_match") or MATCH.get(base, MATCH_OTHER))
    keys = list(vecs)
    S = np.stack([vecs[k] for k in keys]) @ M.T
    best: dict[int, tuple[float, int]] = {}
    for k, (tid, _) in enumerate(keys):                 # the closest story to any of its headlines
        j = int(np.argmax(S[k]))
        best[tid] = max(best.get(tid, (-1.0, 0)), (float(S[k, j]), j))
    with con:
        for tid, (sim, j) in best.items():
            con.execute("UPDATE trends SET story_id=?, how='meaning', sim=? WHERE id=?", (st[j]["id"] if sim >= at else None, round(sim, 4), tid))
            n += sim >= at
    return n


def _vectors(con, s: dict, model: str, texts: dict[tuple, str], client=None) -> dict[tuple, np.ndarray]:
    keys = {i: "trend:" + hashlib.sha1(t.encode()).hexdigest()[:20] for i, t in texts.items()}
    have: dict[str, np.ndarray] = {}
    wanted = set(keys.values())
    old = [r[0] for r in con.execute("SELECT key FROM vec.tvec WHERE key>='trend:' AND key<'trend;'") if r[0] not in wanted]
    with con:                                # searches come and go: only the vectors of the last two days are kept
        con.executemany("DELETE FROM vec.tvec WHERE key=?", [(k,) for k in old])
    for part in group.chunks(sorted(wanted)):
        have.update({r[0]: group.unpack16(r[1]).astype(np.float32) for r in con.execute(
            f"SELECT key, v FROM vec.tvec WHERE model=? AND key IN ({','.join('?' * len(part))})", (model, *part))})
    need = {}
    for i, k in keys.items():
        if k not in have:
            need[k] = texts[i]
    if need and not gpu.paused():
        own = client is None
        client = client or httpx.Client()
        url = s.get("ollama_url", "http://127.0.0.1:11434").rstrip("/")
        todo = list(need.items())
        try:
            for i in range(0, len(todo), group.EMBED_BATCH):
                part = todo[i:i + group.EMBED_BATCH]
                vs = group.embed_texts(client, url, model, [t for _, t in part])
                with con:
                    con.executemany("INSERT OR REPLACE INTO vec.tvec(key, model, v) VALUES (?,?,?)",
                                    [(k, model, group.pack16(v)) for (k, _), v in zip(part, vs)])
                have.update({k: v for (k, _), v in zip(part, vs)})
        except Exception as exc:  # noqa: BLE001 - the vectors made so far still count
            log.info("Trending matching waits: %s", exc)
        finally:
            if own:
                client.close()
    return {i: have[k] for i, k in keys.items() if k in have}


# ---------------------------------------------------------------------------------------------- reading

def _row(r, now: datetime) -> dict:
    d = {k: r[k] for k in ("id", "place", "list", "term", "traffic", "url", "about", "kind", "first_at", "last_at", "rank", "best_rank", "story_id", "how", "sim")}
    d["place_name"] = NAMES.get(r["place"], r["place"])
    d["list_name"] = "Google searches" if r["list"] == "google" else CHINA.get(r["list"], r["list"])
    d["english"] = r["en"] or (r["term"] if language(r["place"], r["list"], r["term"]) == "en" else None)
    d["on_now"], d["fun"] = bool(r["on_now"]), bool(r["fun"])
    d["hours"] = round((group.ts(r["last_at"]) - group.ts(r["first_at"])) / 3600, 1)
    d["path"] = json.loads(r["path"])
    d["links"] = json.loads(r["links"] or "[]")
    d["story"], d["outlets"] = r["story_title"], r["story_outlets"]
    if r["story_id"] and r["story_outlets"] is not None:
        d["cover"] = "story" if r["story_outlets"] >= 2 else "one"
    else:
        d["cover"] = "none" if r["how"] else "waiting"
    return d


SELECT = ("SELECT t.*, st.title story_title, st.outlets story_outlets FROM trends t "
          "LEFT JOIN stories st ON st.id=t.story_id AND st.status<>'merged' ")


def latest(con, place: str = "", lst: str = "", hours: float = 24, fun: bool = False, cover: str = "", limit: int = 100,
           now: datetime | None = None) -> list[dict]:
    """Items on a list in the last `hours`, the ones on it now first, then by best place."""
    now = now or _now()
    where, args = ["t.last_at>=?"], [_iso(now - timedelta(hours=hours))]
    for col, v in (("t.place", place), ("t.list", lst)):
        if v:
            where.append(f"{col}=?")
            args.append(v)
    if not fun:
        where.append("t.fun=0")
    order = "t.on_now DESC, t.traffic IS NULL, t.traffic DESC, t.best_rank, t.last_at DESC"
    rows = [_row(r, now) for r in con.execute(f"{SELECT} WHERE {' AND '.join(where)} ORDER BY {order} LIMIT 3000", args)]
    if cover:
        rows = [r for r in rows if r["cover"] == cover]
    rows = rows[:limit]
    for r in rows:
        if r["story"]:
            r["story"] = translate.english_title(con, r["story"], story_id=r["story_id"])
    return rows


def on_topic(r: dict) -> bool:
    """News, as the model sorted it; before it has, about one of Newsdesk's topics by its words and the headlines beside it."""
    if r["kind"]:
        return r["kind"] == "news"
    return bool(themes.themes_of([" ".join([r["english"] or "", *(x["title"] for x in r["links"])])]))


def uncovered(con, a: str, b: str, top: int = 5, least: int = 200) -> list[dict]:
    """Searches for news, first seen in the window, with no story from 2+ outlets: `least`+ searches, or a top-5 place in China.
    The biggest of each country come before any country's second, or the largest countries would fill the list. An item still
    waiting for its English is left out: nobody could tell what it is."""
    rows = [_row(r, _now()) for r in con.execute(
        SELECT + "WHERE t.first_at>=? AND t.first_at<? AND t.fun=0 AND t.how IS NOT NULL AND (t.traffic>=? OR (t.list<>'google' AND t.best_rank<=5)) "
        "ORDER BY COALESCE(t.traffic, 0) DESC, t.best_rank LIMIT 2000", (a, b, least))]
    out, seen, nth = [], set(), {}
    for r in rows:
        key = (r["english"] or "").casefold()
        if r["cover"] in ("none", "one") and r["english"] and key not in seen and on_topic(r):
            seen.add(key)
            nth[r["place"]] = nth.get(r["place"], 0) + 1
            out.append((nth[r["place"]], -(r["traffic"] or 0), r["best_rank"], r))
    return [x[3] for x in sorted(out, key=lambda x: x[:3])][:top]


def for_story(con, sid: int) -> list[dict]:
    return [_row(r, _now()) for r in con.execute(SELECT + "WHERE t.story_id=? ORDER BY COALESCE(t.traffic,0) DESC, t.best_rank LIMIT 20", (sid,))]


def state(con) -> list[dict]:
    return [{**dict(r), "place_name": NAMES.get(r["place"], r["place"]), "list_name": CHINA.get(r["list"], "Google searches")}
            for r in con.execute("SELECT * FROM trend_lists ORDER BY list<>'google', place, list")]
