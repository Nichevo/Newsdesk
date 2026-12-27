"""What the Desk (front page) and the topic pages show: read-only summaries of what the worker made.

The Desk answers "what is happening": the top stories, each topic against a normal day, and short
panels pointing into the other pages. A topic page is the same for one theme in more detail.
Counts are of stories at least two outlet families carry (one outlet alone is not yet a story to
compare), by the day they were first seen.
"""

from __future__ import annotations

import json
import statistics
import time
from datetime import datetime, timedelta, timezone

from newsdesk import gdelt, stories, themes

MIN_OUTLETS = 2
NORMAL_DAYS = 14
_cache: dict[str, tuple[float, object]] = {}


def _since(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def _split(v) -> list[str]:
    return [x for x in (v or "").split(",") if x]


def cached(key: str, seconds: float, fn):
    """Small time cache for the heavier panels (the Desk is opened often, the numbers move slowly)."""
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < seconds:
        return hit[1]
    val = fn()
    _cache[key] = (time.monotonic(), val)
    return val


def forget() -> None:
    _cache.clear()


def daily_by_theme(con, days: int) -> tuple[list[str], dict[str, list[int]]]:
    """New stories a day per theme, the last `days` days (today last), from stories.first_seen."""
    today = datetime.now(timezone.utc).date()
    day_list = [(today - timedelta(days=k)).isoformat() for k in range(days - 1, -1, -1)]
    idx = {d: i for i, d in enumerate(day_list)}
    out = {k: [0] * days for k in themes.NAMES}
    for r in con.execute(
            "SELECT themes, substr(first_seen,1,10) d, COUNT(*) n FROM stories WHERE status<>'merged' AND outlets>=? "
            "AND first_seen>=? AND themes IS NOT NULL GROUP BY themes, d", (MIN_OUTLETS, day_list[0])):
        i = idx.get(r["d"])
        if i is None:
            continue
        for k in _split(r["themes"]):
            if k in out:
                out[k][i] += r["n"]
    return day_list, out


def _normal(values: list[int]) -> float | None:
    """The median of the days before today, once there are at least 3 of them with any stories."""
    past = values[:-1][-NORMAL_DAYS:]
    while past and not past[0]:            # days before collecting started do not count
        past = past[1:]
    if sum(1 for v in past if v) < 3:
        return None
    return float(statistics.median(past))


def _vs(now: int, normal: float | None) -> tuple[str, str]:
    """A short word for today against normal, and its tone (up, down, flat, new)."""
    if normal is None:
        return "new", "flat"
    if normal <= 0:
        return ("above normal", "up") if now else ("normal", "flat")
    r = now / normal
    if r >= 2:
        return f"{r:.1f}×", "up"
    if r >= 1.15:
        return f"+{round((r - 1) * 100)}%", "up"
    if r <= 0.85:
        return f"-{round((1 - r) * 100)}%", "down"
    return "normal", "flat"


def topics(con) -> list[dict]:
    """Each theme: new stories in the last 24 h, normal day, 14-day line and the two biggest stories now."""
    day_list, by = daily_by_theme(con, NORMAL_DAYS + 1)
    since = _since(1)
    top: dict[str, list[dict]] = {k: [] for k in themes.NAMES}
    for r in con.execute(
            "SELECT id, title, score, themes FROM stories WHERE status<>'merged' AND outlets>=? AND last_seen>=? "
            "AND themes IS NOT NULL ORDER BY COALESCE(score,0) DESC LIMIT 400", (MIN_OUTLETS, since)):
        for k in _split(r["themes"]):
            if k in top and len(top[k]) < 2:
                top[k].append({"id": r["id"], "title": r["title"], "score": r["score"]})
    new24 = {k: 0 for k in themes.NAMES}
    for r in con.execute("SELECT themes FROM stories WHERE status<>'merged' AND outlets>=? AND first_seen>=? "
                         "AND themes IS NOT NULL", (MIN_OUTLETS, since)):
        for k in _split(r["themes"]):
            if k in new24:
                new24[k] += 1
    out = []
    for k, name in themes.NAMES.items():
        normal = _normal(by[k])
        word, tone = _vs(new24[k], normal)
        out.append({"key": k, "name": name, "today": new24[k], "normal": normal, "vs": word, "tone": tone,
                    "line": by[k], "top": top[k]})
    return out


def top_stories(con, n: int = 5) -> list[dict]:
    rows = stories.list_stories(con, days=1, min_outlets=MIN_OUTLETS, limit=n)["rows"]
    for r in rows:
        r["facts"] = story_facts(con, r["id"])
    return rows


def story_facts(con, sid: int) -> dict:
    """What the slant ratings say about one story's articles, for its Desk card: average lean and stance
    (the article's own rating, else its outlet's average), tone, kinds of piece, claims and sensational
    headlines, home or foreign news, and a picture from one of its articles."""
    from newsdesk import slant
    ids = [r[0] for r in con.execute("SELECT article_id FROM story_articles WHERE story_id=? LIMIT 500", (sid,))]
    got = slant.leanings(con, ids) if ids else {}
    vals = list(got.values())

    def avg(k):
        xs = [v[k] for v in vals if v.get(k) is not None]
        return round(sum(xs) / len(xs), 2) if xs else None
    pieces: dict[str, int] = {}
    for v in vals:
        if v.get("piece"):
            pieces[v["piece"]] = pieces.get(v["piece"], 0) + 1
    img = con.execute(
        "SELECT a.image FROM story_articles sa JOIN articles a ON a.id=sa.article_id "
        "WHERE sa.story_id=? AND a.image LIKE 'http%' ORDER BY a.wire_of IS NOT NULL, a.seen_at DESC LIMIT 1", (sid,)).fetchone()
    tone = avg("tone")
    return {
        "lean": avg("lean"), "est": avg("est"), "tone": tone, "tone_label": slant.tone_label(tone),
        "pieces": dict(sorted(pieces.items(), key=lambda kv: -kv[1])),
        "claimed": sum(v.get("certainty") in ("claimed", "unverified") for v in vals),
        "sensational": sum((v.get("sensational") or 0) >= 2 for v in vals),
        "home": sum(v.get("home") is True for v in vals), "foreign": sum(v.get("home") is False for v in vals),
        "image": img[0] if img else None,
    }


def balance(con) -> dict:
    """State media share and the most under-heard countries (per person), last 24 h."""
    since = _since(1)
    r = con.execute(
        "SELECT COUNT(*) n, SUM(o.ownership IN ('state','party')) st, "
        "SUM(a.language<>'en' AND NOT EXISTS (SELECT 1 FROM translations t WHERE t.article_id=a.id AND t.field='headline')) wait "
        "FROM articles a JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id "
        "WHERE a.seen_at>=? AND a.wire_of IS NULL", (since,)).fetchone()
    n = r["n"] or 0
    under = []
    from newsdesk import figures
    f = figures.load() or {}
    pop = f.get("pop") or {}
    if n and pop:
        made = {x["c"]: x["n"] for x in con.execute(
            "SELECT COALESCE(o.country,'INT') c, COUNT(*) n FROM articles a JOIN sources s ON s.id=a.source_id "
            "LEFT JOIN outlets o ON o.id=s.outlet_id WHERE a.seen_at>=? AND a.wire_of IS NULL GROUP BY c", (since,))}
        world = sum(v for v in pop.values() if v) or 1
        big = [(c, p) for c, p in pop.items() if p and p / world >= 0.005]     # countries with 0.5%+ of people
        ratios = sorted(((made.get(c, 0) / n) / (p / world), c) for c, p in big)
        names = {x[0][8:]: x[1] for x in con.execute("SELECT id, name FROM entities WHERE kind='country'")}
        under = [{"country": c, "name": names.get(c, c), "times": round(v, 2)} for v, c in ratios[:3]]
    return {"articles": n, "state_share": (r["st"] or 0) / n if n else None, "untranslated": r["wait"] or 0,
            "under": under}


def panels(con) -> dict:
    """The short lists under the topics: storylines, rising and quiet, coming up, forecasts, war updates, most read."""
    from newsdesk import forecast, report, updates
    week = report.build(con, report.week_start(), found=False)
    fc = []
    for f in forecast.latest(con):
        c = f["chances"]
        for kind, word in (("escalate_30", "escalates"), ("calm_30", "calms"), ("end_30", "ends")):
            if c.get(kind) and c[kind]["chance"] is not None:
                fc.append({"id": f["id"], "title": f["title"], "word": word, "chance": c[kind]["chance"],
                           "base": c[kind].get("base")})
    fc.sort(key=lambda x: -abs((x["chance"] or 0) - (x["base"] or 0)))
    wiki = [dict(r) for r in con.execute(
        "SELECT w.page, w.views, w.story_id, st.title FROM wiki_top w JOIN stories st ON st.id=w.story_id "
        "WHERE w.day=(SELECT MAX(day) FROM wiki_top) AND w.lang='en' ORDER BY w.rank LIMIT 4")]
    return {
        "storylines": week["storylines"][:5], "rising": week["rising"][:3], "quiet": week["quiet"][:3],
        "ahead": week["ahead"][:5], "forecasts": fc[:4],
        "updates": updates.latest(con, hours=24, limit=4, english_only=True), "most_read": wiki,
    }


def desk(con) -> dict:
    where = con.execute("PRAGMA database_list").fetchone()[2]     # one cache per database file
    return {"top": top_stories(con), "topics": cached(f"{where}:topics", 120, lambda: topics(con)),
            "panels": cached(f"{where}:panels", 300, lambda: panels(con)),
            "balance": cached(f"{where}:balance", 300, lambda: balance(con))}


# ---------------------------------------------------------------------------------------------- one topic

def topic(con, key: str, days: int = 1) -> dict | None:
    if key not in themes.NAMES:
        return None
    since = _since(days)
    listed = stories.list_stories(con, days=days, min_outlets=MIN_OUTLETS, theme=key, limit=12)
    ids = [r[0] for r in con.execute(
        "SELECT id FROM stories WHERE status<>'merged' AND outlets>=? AND last_seen>=? AND (','||themes||',') LIKE ?",
        (MIN_OUTLETS, since, f"%,{key},%"))]
    day_list, by = daily_by_theme(con, 30)
    out = {"key": key, "name": themes.NAMES[key], "days": days, "stories": listed["rows"], "total": len(ids),
           "line_days": day_list, "line": by[key], "normal": _normal(by[key]),
           "gdelt": gdelt.topic_line(con, key, day_list)}
    if not ids:
        out.update({"articles": 0, "outlets": 0, "languages": 0, "not_english": 0, "countries": [], "who": {},
                    "lean": {}, "storylines": [], "names": [], "events": []})
        return out
    con.execute("CREATE TEMP TABLE IF NOT EXISTS _topic_ids(id INTEGER PRIMARY KEY)")
    con.execute("DELETE FROM _topic_ids")
    con.executemany("INSERT INTO _topic_ids VALUES (?)", [(i,) for i in ids])
    a = con.execute(
        "SELECT COUNT(*) n, COUNT(DISTINCT s.outlet_id) outlets, COUNT(DISTINCT a.language) langs, SUM(a.language<>'en') other "
        "FROM story_articles sa JOIN _topic_ids t ON t.id=sa.story_id JOIN articles a ON a.id=sa.article_id "
        "JOIN sources s ON s.id=a.source_id WHERE a.seen_at>=?", (since,)).fetchone()
    who = {r["k"]: r["n"] for r in con.execute(
        "SELECT COALESCE(o.ownership,'unknown') k, COUNT(*) n FROM story_articles sa JOIN _topic_ids t ON t.id=sa.story_id "
        "JOIN articles a ON a.id=sa.article_id JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id "
        "WHERE a.seen_at>=? GROUP BY k", (since,))}
    lean = {"left": 0, "centre": 0, "right": 0}
    count: dict[str, int] = {}
    for r in con.execute("SELECT countries, sides FROM stories st JOIN _topic_ids t ON t.id=st.id"):
        for c in _split(r["countries"]):
            count[c] = count.get(c, 0) + 1
        sides = json.loads(r["sides"]) if r["sides"] else {}
        for k in lean:
            lean[k] += (sides.get("lean") or {}).get(k, 0) or 0
    names = {x[0][8:]: x[1] for x in con.execute("SELECT id, name FROM entities WHERE kind='country'")}
    lines = [dict(r) for r in con.execute(
        "SELECT l.id, l.title, l.pilot, COUNT(*) n FROM storyline_stories ls JOIN _topic_ids t ON t.id=ls.story_id "
        "JOIN storylines l ON l.id=ls.storyline_id GROUP BY l.id ORDER BY n DESC LIMIT 6")]
    ents = [dict(r) for r in con.execute(
        "SELECT e.id, e.name, e.kind, SUM(x.articles) n FROM story_entities x JOIN _topic_ids t ON t.id=x.story_id "
        "JOIN entities e ON e.id=x.entity_id WHERE e.kind<>'country' GROUP BY e.id ORDER BY n DESC LIMIT 8")]
    evs = [dict(r) for r in con.execute(
        "SELECT e.summary, e.day, e.kind, e.story_id, st.title FROM events e JOIN _topic_ids t ON t.id=e.story_id "
        "JOIN stories st ON st.id=e.story_id WHERE e.summary IS NOT NULL ORDER BY COALESCE(st.score,0) DESC, e.id LIMIT 6")]
    out.update({
        "articles": a["n"] or 0, "outlets": a["outlets"] or 0, "languages": a["langs"] or 0, "not_english": a["other"] or 0,
        "countries": [{"country": c, "name": names.get(c, c), "stories": n}
                      for c, n in sorted(count.items(), key=lambda kv: -kv[1])[:8]],
        "who": who, "lean": lean, "storylines": lines, "names": ents, "events": evs,
    })
    return out
