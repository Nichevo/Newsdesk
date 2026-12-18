"""Statistics for the Desk's Stats page: what we collect over time and what shows up.

Everything is counted from the database on request (read-only), over a chosen number of days.
Days are UTC calendar days by when we first saw an article (seen_at); the very first day
includes the backlog each feed still held, so it is marked.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta, timezone

OWNERSHIP = ["independent", "public", "state", "party", "unknown"]

# Common words left out of "rising words" (English headlines only for now; other languages
# join once headlines are translated in the overnight path).
STOP = set("""a an the and or but if of to in on at by for with from into onto over under after before about as is are was
were be been being has have had do does did not no nor so than too very can could will would shall should may might must
it its this that these those he she they them his her their we our you your i me my mine who whom whose which what when
where why how all any both each few more most other some such only own same just also up down out off again further then
once here there new says said say amid after over vs via per year years day days week weeks time first last us one two three
four five six seven eight nine ten s t live news latest update updates report reports video watch photos what's how's it's
""".split())


def _since(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()


def _first_day(con) -> str | None:
    r = con.execute("SELECT MIN(seen_at) FROM articles").fetchone()
    return r[0][:10] if r and r[0] else None


def by_day(con, days: int) -> dict:
    """Articles a day: total, wire copies, Telegram posts, by language, by ownership."""
    since = _since(days)
    rows = con.execute(
        "SELECT substr(a.seen_at,1,10) d, COALESCE(a.language,'?') lang, COALESCE(o.ownership,'unknown') own, "
        "COUNT(*) n, SUM(a.wire_of IS NOT NULL) copies, SUM(a.unchecked) tg "
        "FROM articles a JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id "
        "WHERE a.seen_at>=? GROUP BY d, lang, own", (since,)).fetchall()
    out: dict = {"days": [], "total": {}, "copies": {}, "telegram": {}, "language": {}, "ownership": {}}
    for r in rows:
        d = r["d"]
        out["total"][d] = out["total"].get(d, 0) + r["n"]
        out["copies"][d] = out["copies"].get(d, 0) + (r["copies"] or 0)
        out["telegram"][d] = out["telegram"].get(d, 0) + (r["tg"] or 0)
        out["language"].setdefault(r["lang"], {})[d] = out["language"].get(r["lang"], {}).get(d, 0) + r["n"]
        out["ownership"].setdefault(r["own"], {})[d] = out["ownership"].get(r["own"], {}).get(d, 0) + r["n"]
    out["days"] = sorted(out["total"])
    out["first_day"] = _first_day(con)
    return out


def by_hour(con, hours: int = 72) -> list[dict]:
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    return [dict(r) for r in con.execute(
        "SELECT substr(seen_at,1,13) hour, COUNT(*) n FROM articles WHERE seen_at>=? GROUP BY hour ORDER BY hour",
        (since,))]


def countries(con, days: int, top: int = 25) -> list[dict]:
    """Countries named most, with articles and outlets, and how the last day compares with before."""
    since = _since(days)
    day_ago = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")
    rows = con.execute(
        "SELECT m.entity_id e, e.name, COUNT(*) n, COUNT(DISTINCT s.outlet_id) outlets, "
        "COUNT(DISTINCT a.language) langs, SUM(a.seen_at>=?) last24 "
        "FROM mentions m JOIN articles a ON a.id=m.article_id JOIN sources s ON s.id=a.source_id "
        "JOIN entities e ON e.id=m.entity_id "
        "WHERE e.kind='country' AND a.seen_at>=? AND a.wire_of IS NULL GROUP BY m.entity_id ORDER BY n DESC LIMIT ?",
        (day_ago, since, top)).fetchall()
    out = []
    for r in rows:
        before = r["n"] - (r["last24"] or 0)
        per_day_before = before / max(days - 1, 1)
        out.append({"id": r["e"][8:], "name": r["name"], "articles": r["n"], "outlets": r["outlets"],
                    "languages": r["langs"], "last24": r["last24"] or 0,
                    "ratio": round((r["last24"] or 0) / per_day_before, 2) if per_day_before >= 1 else None})
    return out


def country_days(con, days: int, ids: list[str]) -> dict:
    """Daily articles naming each of the given countries (ISO3)."""
    if not ids:
        return {}
    since = _since(days)
    q = ",".join("?" * len(ids))
    out: dict = {i: {} for i in ids}
    for r in con.execute(
            f"SELECT substr(m.entity_id,9) c, substr(a.seen_at,1,10) d, COUNT(*) n FROM mentions m "
            f"JOIN articles a ON a.id=m.article_id WHERE m.entity_id IN ({q}) AND a.seen_at>=? AND a.wire_of IS NULL "
            f"GROUP BY c, d", (*[f"country:{i}" for i in ids], since)):
        out[r["c"]][r["d"]] = r["n"]
    return out


def rising_countries(con, min_last24: int = 10, top: int = 12) -> list[dict]:
    """Countries named much more in the last 24 hours than their daily average over the 7 days before."""
    now = datetime.now(timezone.utc)
    day_ago = (now - timedelta(hours=24)).isoformat(timespec="seconds")
    week = (now - timedelta(days=8)).isoformat(timespec="seconds")
    rows = con.execute(
        "SELECT substr(m.entity_id,9) c, e.name, SUM(a.seen_at>=?) last24, SUM(a.seen_at<?) before "
        "FROM mentions m JOIN articles a ON a.id=m.article_id JOIN entities e ON e.id=m.entity_id "
        "WHERE e.kind='country' AND a.seen_at>=? AND a.wire_of IS NULL GROUP BY c", (day_ago, day_ago, week)).fetchall()
    out = []
    for r in rows:
        last, avg = r["last24"] or 0, (r["before"] or 0) / 7
        if last >= min_last24:
            out.append({"id": r["c"], "name": r["name"], "last24": last, "usual": round(avg, 1),
                        "ratio": round(last / avg, 1) if avg >= 1 else None})
    out.sort(key=lambda x: (x["ratio"] is None, -(x["ratio"] or 0), -x["last24"]))
    return out[:top]


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z][a-z'\-]{2,}", text.lower()) if w not in STOP and not w.endswith("'s")}


def rising_words(con, top: int = 25, min_last24: int = 5) -> list[dict]:
    """Words in English headlines (and English versions of others) from many outlets in the last 24 hours,
    compared with the 7 days before."""
    now = datetime.now(timezone.utc)
    day_ago = (now - timedelta(hours=24)).isoformat(timespec="seconds")
    week = (now - timedelta(days=8)).isoformat(timespec="seconds")
    last, before, outlets = Counter(), Counter(), {}
    for r in con.execute(
            "SELECT CASE WHEN a.language='en' THEN a.headline ELSE (SELECT t.text FROM translations t WHERE "
            "t.article_id=a.id AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1) END headline, a.seen_at, s.outlet_id "
            "FROM articles a JOIN sources s ON s.id=a.source_id WHERE a.seen_at>=? AND a.wire_of IS NULL "
            "AND (a.language='en' OR EXISTS (SELECT 1 FROM translations t WHERE t.article_id=a.id))", (week,)):
        ws = _words(r["headline"])
        if r["seen_at"] >= day_ago:
            last.update(ws)
            for w in ws:
                outlets.setdefault(w, set()).add(r["outlet_id"])
        else:
            before.update(ws)
    out = []
    for w, n in last.items():
        if n < min_last24 or len(outlets[w]) < 3:
            continue
        avg = before[w] / 7
        out.append({"word": w, "last24": n, "outlets": len(outlets[w]), "usual": round(avg, 1),
                    "ratio": round(n / avg, 1) if avg >= 0.5 else None})
    out.sort(key=lambda x: (-(x["ratio"] if x["ratio"] is not None else 99), -x["last24"]))
    return out[:top]


def sources_daily(con, days: int) -> list[dict]:
    """New articles a day for each source that is on, for the small charts in the sources table."""
    since = _since(days)
    per: dict = {}
    for r in con.execute(
            "SELECT source_id, substr(started_at,1,10) d, SUM(new_items) n, SUM(error IS NOT NULL) bad, COUNT(*) tries "
            "FROM fetches WHERE started_at>=? GROUP BY source_id, d", (since,)):
        per.setdefault(r["source_id"], {})[r["d"]] = {"n": r["n"] or 0, "bad": r["bad"] or 0, "tries": r["tries"]}
    rows = con.execute("SELECT s.id, s.language, o.name outlet, o.ownership FROM sources s "
                       "LEFT JOIN outlets o ON o.id=s.outlet_id WHERE s.on_=1 AND s.kind IN ('rss','telegram') "
                       "ORDER BY s.language, o.name").fetchall()
    return [{"id": r["id"], "language": r["language"], "outlet": r["outlet"], "ownership": r["ownership"],
             "days": per.get(r["id"], {})} for r in rows]


def health_daily(con, days: int) -> dict:
    """Per day: sources that worked at least once, fetch errors, Wikipedia events gathered."""
    since = _since(days)
    ok = {r[0]: r[1] for r in con.execute(
        "SELECT substr(started_at,1,10) d, COUNT(DISTINCT source_id) FROM fetches WHERE started_at>=? AND error IS NULL "
        "GROUP BY d", (since,))}
    bad = {r[0]: r[1] for r in con.execute(
        "SELECT substr(started_at,1,10) d, COUNT(*) FROM fetches WHERE started_at>=? AND error IS NOT NULL GROUP BY d",
        (since,))}
    wiki = {r[0]: r[1] for r in con.execute(
        "SELECT day, COUNT(*) FROM testset WHERE kind='wiki_current_events' AND day>=? GROUP BY day", (since,))}
    return {"sources_ok": ok, "fetch_errors": bad, "wikipedia": wiki}


def totals(con) -> dict:
    one = lambda sql, *a: con.execute(sql, a).fetchone()[0] or 0  # noqa: E731
    return {
        "articles": one("SELECT COUNT(*) FROM articles"),
        "outlets": one("SELECT COUNT(DISTINCT s.outlet_id) FROM articles a JOIN sources s ON s.id=a.source_id"),
        "languages": one("SELECT COUNT(DISTINCT language) FROM articles"),
        "countries": one("SELECT COUNT(DISTINCT entity_id) FROM mentions WHERE entity_id LIKE 'country:%'"),
        "copies": one("SELECT COUNT(*) FROM articles WHERE wire_of IS NOT NULL"),
        "full_text": one("SELECT COUNT(*) FROM articles WHERE full_at IS NOT NULL AND full_error IS NULL"),
        "since": _first_day(con),
    }


def all_stats(con, days: int) -> dict:
    top = countries(con, days)
    return {"days": days, "totals": totals(con), "by_day": by_day(con, days), "by_hour": by_hour(con),
            "countries": top, "country_days": country_days(con, days, [c["id"] for c in top[:8]]),
            "rising_countries": rising_countries(con), "rising_words": rising_words(con),
            "sources": sources_daily(con, days), "health": health_daily(con, days)}
