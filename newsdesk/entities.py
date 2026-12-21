"""Companies, sectors and other named things that other apps ask Newsdesk to watch.

Other apps put name files in in/ (see names.py); MarketMonitor's in/marketmonitor.json lists companies (with
stock tickers) and sectors. The fast path tags every new article with them, the same way as countries. When the
names change, articles from the last RETAG_DAYS days are tagged again, a batch at a time. This step then works out
which stories are about which entity (story_entities), when each story started and whether it is market-moving.

A story is about an entity when it is named in 2+ of its articles or in a quarter of them (1 is enough in a
story of 1-2 articles), the same rule as themes.

Full text: articles whose page text was kept (see fulltext.py) are also searched for the names (not tickers).
A name found only there is a weaker match (mentions role 'body'): it counts toward a story when the text names
it twice or more, so a passing mention ("CrowdStrike, which caused the 2024 outage") does not make a story about it.

Market-moving is a tag, not part of the score: the story has the markets theme, or the economy theme and names
a company, sector or market topic (index, currency, rate, commodity, crypto, central bank, key data).

Market topics (see names.py) add three things here:
- related: a story about bank:RBNZ also belongs to currency:NZDUSD=X when that entry lists it, marked `via`. Found
  only that way, the related id must be named in 2+ of the story's articles (weaker evidence).
- direction: up / down when the story's headlines that name the entity all say it rose or all say it fell
  ("kiwi slides" = down). A hint only; none for stories found via a related id.
- market wrap: a daily close report ("NZ sharemarket closes higher") is flagged on the story.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

from newsdesk import company, config, slant

RETAG_DAYS = 7
RETAG_BATCH = 20000
BODY_BATCH = 1500
BODY_LEAST = 2    # a name only in the full text counts toward a story when it is there this many times
MARKET_KINDS = ("company", "sector", "index", "currency", "rate", "commodity", "crypto", "bank", "data")
NO_DIRECTION = ("sector", "bank", "data")
UP = re.compile(r"(?<!\w)(rise[sn]?|rising|rose|gain(s|ed)?|climb(s|ed)?|jump(s|ed)?|rall(y|ies|ied)|surge[sd]?|soar(s|ed)?|"
                r"higher|firm(s|ed|er)|strengthen(s|ed)?|advance[sd]?|record high|rebound(s|ed)?|up \d)(?!\w)", re.I)
DOWN = re.compile(r"(?<!\w)(fall(s|en)?|fell|slide[sd]?|slid|drop(s|ped)?|dip(s|ped)?|slump(s|ed)?|sink(s)?|sank|"
                  r"tumble[sd]?|plunge[sd]?|weaken(s|ed)?|lower|ease[sd]?|sag(s|ged)?|retreat(s|ed)?|slip(s|ped)?|"
                  r"skid(s|ded)?|down \d)(?!\w)", re.I)
WRAP = re.compile(r"(share ?market|stocks?|shares|markets?|Wall St(reet)?|NZX|ASX|FTSE|Nikkei|Dow|S&P|Nasdaq|bourse|"
                  r"equities)\b[^.?!]{0,40}\b(close[sd]?|closing|end(s|ed)?|finish(es|ed)?|wrap)\b|market (close|wrap)|"
                  r"closing bell|at the close|market update:", re.I)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _state(name: str):
    return config.path("state", name)


def _read(name: str) -> dict | None:
    try:
        return json.loads(_state(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write(name: str, d: dict) -> None:
    _state(name).write_text(json.dumps(d), encoding="utf-8")


def names_loaded(con, others: list[dict], problems: list[str]) -> None:
    """Called when the name files were (re)read: note problems and ask for a re-tag when the names changed."""
    key = hashlib.sha1(json.dumps([[e["id"], e["names"], e.get("tickers") or [], e.get("rules") or {}] for e in
                                   sorted(others, key=lambda e: e["id"])], sort_keys=True).encode()).hexdigest()
    old = _read("entity_names.json") or {}
    _write("entity_names.json", {"key": key, "entities": len(others), "problems": problems,
                                 "at": _iso(datetime.now(timezone.utc))})
    if key != old.get("key") and (others or old.get("entities")):
        request_retag(con)
        _state("entity_bodies.json").unlink(missing_ok=True)   # read the kept full texts again too


def problems() -> list[str]:
    return (_read("entity_names.json") or {}).get("problems") or []


def request_retag(con, days: float = RETAG_DAYS) -> dict:
    since = _iso(datetime.now(timezone.utc) - timedelta(days=days))
    lo = con.execute("SELECT MIN(id) FROM articles WHERE seen_at>=?", (since,)).fetchone()[0]
    hi = con.execute("SELECT MAX(id) FROM articles").fetchone()[0]
    d = {"next": lo or 0, "upto": hi or 0, "asked": _iso(datetime.now(timezone.utc))}
    _write("entity_retag.json", d)
    return d


def retagging() -> dict | None:
    return _read("entity_retag.json")


def retag(con, batch: int = RETAG_BATCH) -> int:
    """Tag the next batch of recent articles again with the non-country names. Returns articles done."""
    from newsdesk import fastpath
    st = retagging()
    if not st:
        return 0
    f = fastpath.others_finder(con)
    rows = con.execute("SELECT id, headline, lead, language FROM articles WHERE id>=? AND id<=? AND cleaned=1 "
                       "ORDER BY id LIMIT ?", (st["next"], st["upto"], batch)).fetchall()
    with con:
        for r in rows:
            con.execute("DELETE FROM mentions WHERE article_id=? AND by='names' AND role<>'body' "
                        "AND entity_id NOT LIKE 'country:%'", (r["id"],))
            hits = f.find(f"{r['headline']}\n{r['lead'] or ''}", r["language"])
            con.executemany("INSERT OR REPLACE INTO mentions(article_id, entity_id, role, hits, by) VALUES (?,?,?,?,?)",
                            [(r["id"], e, "named", n, "names") for e, n in hits.items()])
    if len(rows) < batch:
        _state("entity_retag.json").unlink(missing_ok=True)
        _write("entity_stories_wide.json", {"days": RETAG_DAYS + 1})
    else:
        st["next"] = rows[-1]["id"] + 1
        _write("entity_retag.json", st)
    return len(rows)


def scan_bodies(con, batch: int = BODY_BATCH) -> int:
    """Look for the names in kept full texts not read yet (in the order they were fetched). Returns texts read."""
    from newsdesk import fastpath
    f = fastpath.body_finder(con)
    st = _read("entity_bodies.json") or {}
    after = st.get("after") or ""
    rows = con.execute("SELECT id, language, body, full_at FROM articles WHERE body IS NOT NULL AND full_at IS NOT NULL "
                       "AND (full_at>? OR (full_at=? AND id>?)) ORDER BY full_at, id LIMIT ?",
                       (after, after, st.get("id") or 0, batch)).fetchall()
    if not rows:
        return 0
    with con:
        for r in rows:
            con.execute("DELETE FROM mentions WHERE article_id=? AND role='body'", (r["id"],))
            named = {x[0] for x in con.execute("SELECT entity_id FROM mentions WHERE article_id=?", (r["id"],))}
            hits = {e: n for e, n in f.find(r["body"] or "", r["language"]).items() if e not in named}
            con.executemany("INSERT OR REPLACE INTO mentions(article_id, entity_id, role, hits, by) VALUES (?,?,?,?,?)",
                            [(r["id"], e, "body", n, "body") for e, n in hits.items()])
    _write("entity_bodies.json", {"after": rows[-1]["full_at"], "id": rows[-1]["id"]})
    if len(rows) == batch:
        _write("entity_stories_wide.json", {"days": RETAG_DAYS + 1})
    return len(rows)


def need(n: int) -> int:
    return 1 if n <= 2 else max(2, -(-n // 4))


def refresh_stories(con, days: float = 3, firms: bool = True) -> int:
    """story_entities, started_at and market_moving for stories seen in the last `days` days."""
    since = _iso(datetime.now(timezone.utc) - timedelta(days=days))
    stories = {r["id"]: dict(r) for r in con.execute(
        "SELECT id, articles, first_seen, themes FROM stories WHERE status<>'merged' AND last_seen>=?", (since,))}
    if not stories:
        return 0
    hits: dict[int, dict[str, int]] = {}
    for r in con.execute(
            "SELECT sa.story_id sid, m.entity_id e, COUNT(DISTINCT sa.article_id) n FROM stories st "
            "JOIN story_articles sa ON sa.story_id=st.id JOIN mentions m ON m.article_id=sa.article_id "
            "WHERE st.status<>'merged' AND st.last_seen>=? AND m.entity_id NOT LIKE 'country:%' "
            "AND (m.role<>'body' OR m.hits>=?) GROUP BY sa.story_id, m.entity_id",
            (since, BODY_LEAST)):
        hits.setdefault(r["sid"], {})[r["e"]] = r["n"]
    starts: dict[int, str] = {}
    for r in con.execute(
            "SELECT sa.story_id sid, a.published_at p, a.seen_at s FROM stories st JOIN story_articles sa ON sa.story_id=st.id "
            "JOIN articles a ON a.id=sa.article_id WHERE st.status<>'merged' AND st.last_seen>=?", (since,)):
        st = stories[r["sid"]]
        t = r["s"]
        # a publish time counts if it is not long before the story was first seen (old pieces sent again)
        if r["p"] and st["first_seen"] and r["p"] <= (r["s"] or r["p"]):
            first = datetime.fromisoformat(st["first_seen"])
            if datetime.fromisoformat(r["p"]) >= first - timedelta(days=2):
                t = r["p"]
        if t and (r["sid"] not in starts or t < starts[r["sid"]]):
            starts[r["sid"]] = t
    kinds, related = {}, {}
    for r in con.execute("SELECT id, kind, rules FROM entities WHERE kind<>'country'"):
        kinds[r[0]] = r[1]
        rel = (json.loads(r[2]) if r[2] else {}).get("related") or []
        if rel:
            related[r[0]] = rel
    heads: dict[int, list] = {}
    for r in con.execute(
            "SELECT sa.story_id sid, a.headline h, a.language l, (SELECT t.text FROM translations t WHERE t.article_id=a.id "
            "AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1) en FROM stories st JOIN story_articles sa ON sa.story_id=st.id "
            "JOIN articles a ON a.id=sa.article_id WHERE st.status<>'merged' AND st.last_seen>=?", (since,)):
        heads.setdefault(r["sid"], []).append((r["h"] or "", r["l"], r["en"]))
    finder = _headline_finder(con) if heads else None
    with con:
        con.execute("DELETE FROM story_entities WHERE story_id IN (SELECT id FROM stories WHERE status='merged')")
        for sid, st in stories.items():
            con.execute("DELETE FROM story_entities WHERE story_id=?", (sid,))
            h = hits.get(sid) or {}
            # companies: only main subjects count (company.py decides, passing mentions left out)
            got = {e: n for e, n in h.items() if n >= need(st["articles"] or 0) and e in kinds
                   and (kinds[e] != "company" or not firms)}
            if firms:
                got.update({e: max(1, h.get(e, 0)) for e in company.subjects(con, sid) if e in kinds})
            via = {}
            for e, rel in related.items():
                if e not in got:
                    for x in rel:
                        if x in got and got[x] >= 2:   # through a related id only: needs 2+ articles naming it
                            via[e] = x
                            break
            hs = heads.get(sid) or []
            dirs = {}
            for e in got:
                if kinds[e] in NO_DIRECTION or not hs:
                    continue
                dirs[e] = direction(finder, e, hs)
            con.executemany("INSERT INTO story_entities(story_id, entity_id, articles, via, direction) VALUES (?,?,?,?,?)",
                            [(sid, e, n, None, dirs.get(e)) for e, n in got.items()]
                            + [(sid, e, got[x], x, None) for e, x in via.items()])
            th = set((st["themes"] or "").split(","))
            moving = int("markets" in th or ("economy" in th and any(kinds.get(e) in MARKET_KINDS for e in got)))
            wrap = int(any(WRAP.search(en or hl) for hl, _, en in hs))
            con.execute("UPDATE stories SET started_at=?, market_moving=?, market_wrap=? WHERE id=?",
                        (starts.get(sid) or st["first_seen"], moving, wrap, sid))
    return len(stories)


def _headline_finder(con):
    from newsdesk import fastpath
    return fastpath.others_finder(con)


def direction(finder, eid: str, heads: list) -> str | None:
    """'up' / 'down' when the headlines that name the entity agree (2 to 1 or better) and each says one way only."""
    up = down = 0
    for h, lang, en in heads:
        for text, l in ((h, lang), (en, "en")):
            if text and eid in finder.find(text, l, rules=False):
                u, d = bool(UP.search(text)), bool(DOWN.search(text))
                if u != d:
                    up, down = up + u, down + d
                break
    if up >= 2 * down and up:
        return "up"
    if down >= 2 * up and down:
        return "down"
    return None


def run(con, s: dict | None = None) -> int:
    """The step: re-tag a batch if asked, then refresh which stories are about which entity."""
    from newsdesk import fastpath
    fastpath.finder(con)  # reads the name files again if they changed
    done = retag(con)
    done += scan_bodies(con)
    done += company.run(con, s)
    wide = _read("entity_stories_wide.json")
    n = refresh_stories(con, days=(wide or {}).get("days", 3), firms=(s or {}).get("company_news_on", True))
    if wide:
        _state("entity_stories_wide.json").unlink(missing_ok=True)
    return done + n


def listing(con, kind: str = "", days: float = 7) -> list[dict]:
    """Non-country entities with how many stories and articles name them lately."""
    since = _iso(datetime.now(timezone.utc) - timedelta(days=days))
    where, args = ["e.kind<>'country'"], [since, since]
    if kind:
        where.append("e.kind=?")
        args.append(kind)
    rows = con.execute(
        "SELECT e.id, e.kind, e.name, e.tickers, e.source, e.rules, "
        "(SELECT COUNT(*) FROM story_entities x JOIN stories st ON st.id=x.story_id WHERE x.entity_id=e.id AND st.last_seen>=?) stories, "
        "(SELECT COUNT(*) FROM mentions m JOIN articles a ON a.id=m.article_id WHERE m.entity_id=e.id AND a.seen_at>=?) articles "
        f"FROM entities e WHERE {' AND '.join(where)} ORDER BY stories DESC, articles DESC, e.name", args).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["tickers"] = json.loads(d["tickers"]) if d["tickers"] else []
        rules = json.loads(d.pop("rules")) if d.get("rules") else {}
        d["yahoo"] = rules.get("yahoo")
        d["related"] = rules.get("related") or []
        out.append(d)
    return out


def since_value(since: str, default_days: float = 7) -> str:
    """An ISO time from ?since= (a date or date-time; also '24h' or '7d'); the default is a week ago."""
    now = datetime.now(timezone.utc)
    v = (since or "").strip()
    try:
        if v[-1:] in "hd" and v[:-1].replace(".", "", 1).isdigit():
            return _iso(now - timedelta(hours=float(v[:-1]) * (24 if v[-1] == "d" else 1)))
        if v:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
            return _iso(dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc))
    except ValueError:
        pass
    return _iso(now - timedelta(days=default_days))


STORY_COLS = ("st.id, st.title, st.first_seen, st.started_at, st.last_seen, st.articles, st.outlets, st.languages, "
              "st.score, st.sides, st.themes, st.countries, st.market_moving, st.market_wrap")


def story_row(con, r, link_base: str = "") -> dict:
    """A compact story for other apps: headline, times, size, score, leaning by side, themes, entities, link."""
    d = dict(r)
    sides = json.loads(d.pop("sides")) if d.get("sides") else None
    d["leaning"] = sides
    d["themes"] = [t for t in (d.get("themes") or "").split(",") if t]
    d["countries"] = [c for c in (d.get("countries") or "").split(",") if c]
    d["market_moving"] = bool(d.get("market_moving"))
    d["entities"] = [x[0] for x in con.execute("SELECT entity_id FROM story_entities WHERE story_id=? ORDER BY articles DESC",
                                               (d["id"],))]
    d["outlet_names"] = [x[0] for x in con.execute(
        "SELECT o.name FROM story_articles sa JOIN articles a ON a.id=sa.article_id JOIN sources s ON s.id=a.source_id "
        "JOIN outlets o ON o.id=s.outlet_id WHERE sa.story_id=? GROUP BY o.id ORDER BY COUNT(*) DESC LIMIT 12", (d["id"],))]
    d["market_wrap"] = bool(d.get("market_wrap"))
    d["company_news"] = company.for_story(con, d["id"])
    d["tone"] = slant.story_tone(con, d["id"])
    d["link"] = d["url"] = f"{link_base}/story/{d['id']}"
    d["summary"] = story_summary(con, d["id"])
    return d


def story_summary(con, sid: int) -> str | None:
    """One line: the most reported event's summary, else the English lead of its first article."""
    r = con.execute("SELECT summary FROM events WHERE story_id=? AND summary IS NOT NULL "
                    "ORDER BY COALESCE(json_array_length(articles),0) DESC, id LIMIT 1", (sid,)).fetchone()
    if r:
        return r[0]
    r = con.execute("SELECT COALESCE((SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='lead' "
                    "ORDER BY t.made_at DESC LIMIT 1), a.lead) FROM story_articles sa JOIN articles a ON a.id=sa.article_id "
                    "WHERE sa.story_id=? AND COALESCE(a.lead,'')<>'' ORDER BY a.wire_of IS NOT NULL, a.id LIMIT 1",
                    (sid,)).fetchone()
    return (r[0][:400] if r and r[0] else None)


def entity_stories(con, eid: str, since: str = "", min_outlets: int = 1, limit: int = 100,
                   link_base: str = "", until: str = "", order: str = "") -> list[dict]:
    """Stories about one entity. For a company these are the stories where it is a main subject (company_news),
    kept for years: since/until pick the time (by when the story started); order 'time' = oldest first."""
    kind = con.execute("SELECT kind FROM entities WHERE id=?", (eid,)).fetchone()
    if (kind and kind[0] == "company") or (not kind and eid.startswith("company:")):
        q = (f"SELECT {STORY_COLS}, NULL via, x.direction FROM company_news cn JOIN stories st ON st.id=cn.story_id "
             "LEFT JOIN story_entities x ON x.story_id=st.id AND x.entity_id=cn.entity_id "
             "WHERE cn.entity_id=? AND cn.role='subject' AND st.status<>'merged' AND COALESCE(st.started_at, st.first_seen)>=? "
             "AND st.outlets>=?")
        args: list = [eid, since_value(since), min_outlets]
        if until:
            q += " AND COALESCE(st.started_at, st.first_seen)<?"
            args.append(since_value(until))
        q += (" ORDER BY COALESCE(st.started_at, st.first_seen)" if order == "time"
              else " ORDER BY COALESCE(st.score,0) DESC, st.last_seen DESC") + " LIMIT ?"
        out = [story_row(con, r, link_base) for r in con.execute(q, (*args, limit)).fetchall()]
        if len(out) < limit:
            out += kept_rows(con, eid, args[1], until and args[-1], limit - len(out))
            if order == "time":
                out.sort(key=lambda d: d.get("started_at") or d.get("first_seen") or "")
        return out
    rows = con.execute(
        f"SELECT {STORY_COLS}, x.via, x.direction FROM story_entities x JOIN stories st ON st.id=x.story_id "
        "WHERE x.entity_id=? AND st.status<>'merged' AND st.last_seen>=? AND st.outlets>=? "
        "ORDER BY x.via IS NOT NULL, COALESCE(st.score,0) DESC, st.last_seen DESC LIMIT ?",
        (eid, since_value(since), min_outlets, limit)).fetchall()
    return [story_row(con, r, link_base) for r in rows]


def kept_rows(con, eid: str, since: str, until: str | None, limit: int) -> list[dict]:
    """Company news whose story is not there right now: while stories are made again (group rebuild) the rows wait
    without a story until they are linked to the new one, and a story can be gone for good. These are served from
    what the row kept (title, start, type, tone) so other apps keep seeing them; id and link are null."""
    q = ("SELECT entity_id, role, type, tone, confidence, by, title, started_at FROM company_news WHERE entity_id=? "
         "AND role='subject' AND story_id IS NULL AND started_at>=?")
    args: list = [eid, since]
    if until:
        q += " AND started_at<?"
        args.append(until)
    out = []
    for r in con.execute(q + " ORDER BY started_at DESC LIMIT ?", (*args, limit)):
        tone, conf, by = company.shown(r["by"], r["tone"], r["confidence"])
        out.append({"id": None, "title": r["title"], "first_seen": r["started_at"], "started_at": r["started_at"],
                    "last_seen": None, "articles": None, "outlets": None, "languages": None, "score": None,
                    "leaning": None, "themes": [], "countries": [], "market_moving": False, "market_wrap": False,
                    "via": None, "direction": None, "entities": [eid], "outlet_names": [], "summary": None,
                    "link": None, "url": None, "kept_only": True, "tone": None,
                    "company_news": [{"entity": eid, "role": r["role"], "type": r["type"], "tone": tone,
                                      "confidence": conf, "by": by}]})
    return out


def entity_articles(con, eid: str, since: str = "", limit: int = 200, link_base: str = "") -> list[dict]:
    from newsdesk import slant
    rows = [dict(r) for r in con.execute(
        "SELECT a.id, a.headline, a.url, a.language, a.published_at, a.seen_at, a.wire_of, m.hits, "
        "CASE m.role WHEN 'body' THEN 'text' ELSE 'headline' END named_in, "
        "(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1) en_headline, "
        "o.id outlet_id, o.name outlet, o.country outlet_country, COALESCE(o.ownership,'unknown') ownership, "
        "(SELECT sa.story_id FROM story_articles sa WHERE sa.article_id=a.id LIMIT 1) story_id "
        "FROM mentions m JOIN articles a ON a.id=m.article_id JOIN sources s ON s.id=a.source_id "
        "LEFT JOIN outlets o ON o.id=s.outlet_id WHERE m.entity_id=? AND a.seen_at>=? ORDER BY a.seen_at DESC LIMIT ?",
        (eid, since_value(since), limit))]
    lean = slant.leanings(con, [r["id"] for r in rows]) if rows else {}
    for r in rows:
        ln = lean.get(r["id"]) or {}
        r["score"] = ln.get("score")
        r["lean"], r["lean_from"] = ln.get("lean"), ln.get("lean_from")
        r["establishment"], r["establishment_from"] = ln.get("est"), ln.get("est_from")
        r["read"] = f"{link_base}/read/{r['id']}"
    return rows


def by_symbol(con, symbol: str) -> str | None:
    """The entity for a Yahoo symbol, whatever its kind: its `yahoo` field first, then an id ending in :SYMBOL whose
    prefix is its kind (index:^NZ50 before an old company:^NZ50 stand-in), then a stock ticker."""
    sym = symbol.strip()
    rows = con.execute("SELECT id, kind, rules, tickers FROM entities WHERE kind<>'country' AND "
                       "(id LIKE ? ESCAPE '\\' OR rules LIKE ? ESCAPE '\\' OR tickers LIKE ? ESCAPE '\\')",
                       ("%:" + _esc(sym), "%" + _esc(json.dumps(sym)) + "%", "%" + _esc(json.dumps(sym)) + "%")).fetchall()
    best = None
    for r in rows:
        rules = json.loads(r["rules"]) if r["rules"] else {}
        rank = (0 if rules.get("yahoo") == sym else 1 if r["id"].split(":", 1)[1] == sym else 2 if sym in json.loads(
            r["tickers"] or "[]") else 9, 0 if r["id"].split(":", 1)[0] == r["kind"] else 1, r["id"])
        if rank[0] < 9 and (best is None or rank < best[0]):
            best = (rank, r["id"])
    return best[1] if best else None


def _esc(v: str) -> str:
    return v.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
