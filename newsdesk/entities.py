"""Companies, sectors and other named things that other apps ask Newsdesk to watch.

Other apps put name files in in/ (see names.py); MarketMonitor's in/marketmonitor.json lists companies (with
stock tickers) and sectors. The fast path tags every new article with them, the same way as countries. When the
names change, articles from the last RETAG_DAYS days are tagged again, a batch at a time. This step then works out
which stories are about which entity (story_entities), when each story started and whether it is market-moving.

A story is about an entity when it is named in 2+ of its articles or in a quarter of them (1 is enough in a
story of 1-2 articles), the same rule as themes.

Market-moving is a tag, not part of the score: the story has the markets theme, or the economy theme and names
a company or sector.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

from newsdesk import config

RETAG_DAYS = 7
RETAG_BATCH = 20000
MARKET_KINDS = ("company", "sector")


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
    key = hashlib.sha1(json.dumps([[e["id"], e["names"], e.get("tickers") or []] for e in
                                   sorted(others, key=lambda e: e["id"])], sort_keys=True).encode()).hexdigest()
    old = _read("entity_names.json") or {}
    _write("entity_names.json", {"key": key, "entities": len(others), "problems": problems,
                                 "at": _iso(datetime.now(timezone.utc))})
    if key != old.get("key") and (others or old.get("entities")):
        request_retag(con)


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
            con.execute("DELETE FROM mentions WHERE article_id=? AND by='names' AND entity_id NOT LIKE 'country:%'",
                        (r["id"],))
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


def need(n: int) -> int:
    return 1 if n <= 2 else max(2, -(-n // 4))


def refresh_stories(con, days: float = 3) -> int:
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
            "WHERE st.status<>'merged' AND st.last_seen>=? AND m.entity_id NOT LIKE 'country:%' GROUP BY sa.story_id, m.entity_id",
            (since,)):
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
    kinds = {r[0]: r[1] for r in con.execute("SELECT id, kind FROM entities WHERE kind<>'country'")}
    with con:
        con.execute("DELETE FROM story_entities WHERE story_id IN (SELECT id FROM stories WHERE status='merged')")
        for sid, st in stories.items():
            con.execute("DELETE FROM story_entities WHERE story_id=?", (sid,))
            got = {e: n for e, n in (hits.get(sid) or {}).items() if n >= need(st["articles"] or 0) and e in kinds}
            con.executemany("INSERT INTO story_entities(story_id, entity_id, articles) VALUES (?,?,?)",
                            [(sid, e, n) for e, n in got.items()])
            th = set((st["themes"] or "").split(","))
            moving = int("markets" in th or ("economy" in th and any(kinds.get(e) in MARKET_KINDS for e in got)))
            con.execute("UPDATE stories SET started_at=?, market_moving=? WHERE id=?",
                        (starts.get(sid) or st["first_seen"], moving, sid))
    return len(stories)


def run(con, s: dict | None = None) -> int:
    """The step: re-tag a batch if asked, then refresh which stories are about which entity."""
    from newsdesk import fastpath
    fastpath.finder(con)  # reads the name files again if they changed
    done = retag(con)
    wide = _read("entity_stories_wide.json")
    n = refresh_stories(con, days=(wide or {}).get("days", 3))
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
        "SELECT e.id, e.kind, e.name, e.tickers, e.source, "
        "(SELECT COUNT(*) FROM story_entities x JOIN stories st ON st.id=x.story_id WHERE x.entity_id=e.id AND st.last_seen>=?) stories, "
        "(SELECT COUNT(*) FROM mentions m JOIN articles a ON a.id=m.article_id WHERE m.entity_id=e.id AND a.seen_at>=?) articles "
        f"FROM entities e WHERE {' AND '.join(where)} ORDER BY stories DESC, articles DESC, e.name", args).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["tickers"] = json.loads(d["tickers"]) if d["tickers"] else []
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
              "st.score, st.sides, st.themes, st.countries, st.market_moving")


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
    d["link"] = f"{link_base}/story/{d['id']}"
    return d


def entity_stories(con, eid: str, since: str = "", min_outlets: int = 1, limit: int = 100,
                   link_base: str = "") -> list[dict]:
    rows = con.execute(
        f"SELECT {STORY_COLS} FROM story_entities x JOIN stories st ON st.id=x.story_id "
        "WHERE x.entity_id=? AND st.status<>'merged' AND st.last_seen>=? AND st.outlets>=? "
        "ORDER BY COALESCE(st.score,0) DESC, st.last_seen DESC LIMIT ?",
        (eid, since_value(since), min_outlets, limit)).fetchall()
    return [story_row(con, r, link_base) for r in rows]


def entity_articles(con, eid: str, since: str = "", limit: int = 200, link_base: str = "") -> list[dict]:
    from newsdesk import slant
    rows = [dict(r) for r in con.execute(
        "SELECT a.id, a.headline, a.url, a.language, a.published_at, a.seen_at, a.wire_of, m.hits, "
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
