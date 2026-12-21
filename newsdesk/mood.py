"""Good or bad news over time: the model's tone for each article (-3 very bad .. +3 very good, see slant.py),
by day, for any country named, outlet country or topic, and which countries' news is turning better or worse.

Wire copies are left out (one piece counts once). Only articles the model has read with the tone question
(slant prompt v2 and later) count, so the history starts when that was switched on."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

# one tone per article: the newest reading that has one
TONE = ("(SELECT x.article_id, x.tone FROM article_slants x WHERE x.tone IS NOT NULL AND x.rowid=(SELECT y.rowid "
        "FROM article_slants y WHERE y.article_id=x.article_id AND y.tone IS NOT NULL ORDER BY y.made_at DESC LIMIT 1))")
GOOD, BAD = 1, -1          # tone >= 1 is good news, <= -1 bad, in between neutral


def _day(days_back: int) -> str:
    return (datetime.now(timezone.utc).date() - timedelta(days=days_back)).isoformat()


def _filters(country: str, based: str, theme: str) -> tuple[list[str], list]:
    where, args = ["a.wire_of IS NULL"], []
    if country:
        where.append("a.id IN (SELECT article_id FROM mentions WHERE entity_id=?)")
        args.append(f"country:{country.upper()}")
    if based:
        where.append("o.country=?")
        args.append(based.upper())
    if theme:
        where.append("a.id IN (SELECT sa.article_id FROM story_articles sa JOIN stories st ON st.id=sa.story_id "
                     "WHERE (','||st.themes||',') LIKE ?)")
        args.append(f"%,{theme},%")
    return where, args


def trend(con, days: int = 30, country: str = "", based: str = "", theme: str = "") -> dict:
    """Articles a day that were good, neutral or bad news, and the day's average tone."""
    where, args = _filters(country, based, theme)
    first = _day(days - 1)
    day_list = [_day(k) for k in range(days - 1, -1, -1)]
    rows = {r["d"]: r for r in con.execute(
        f"SELECT substr(a.seen_at,1,10) d, SUM(t.tone>={GOOD}) good, SUM(t.tone<={BAD}) bad, COUNT(*) n, AVG(t.tone) avg "
        f"FROM {TONE} t JOIN articles a ON a.id=t.article_id JOIN sources s ON s.id=a.source_id "
        f"LEFT JOIN outlets o ON o.id=s.outlet_id WHERE a.seen_at>=? AND " + " AND ".join(where) + " GROUP BY d",
        (first, *args))}
    get = lambda d, k: (rows[d][k] if d in rows else 0) or 0  # noqa: E731
    out = {"days": day_list, "good": [get(d, "good") for d in day_list], "bad": [get(d, "bad") for d in day_list],
           "neutral": [get(d, "n") - get(d, "good") - get(d, "bad") for d in day_list],
           "average": [round(rows[d]["avg"], 2) if d in rows and rows[d]["n"] >= 5 else None for d in day_list],
           "rated": sum(get(d, "n") for d in day_list)}
    out["good_share"] = [round(100 * g / n) if n else None for g, n in
                         zip(out["good"], (get(d, "n") for d in day_list))]
    out["bad_share"] = [round(100 * b / n) if n else None for b, n in
                        zip(out["bad"], (get(d, "n") for d in day_list))]
    return out


def countries(con, recent: int = 7, base: int = 30, least: int = 20, based: str = "", theme: str = "") -> list[dict]:
    """Per country named in the news: average tone in the last `recent` days against the `base` days before,
    with the share of good and bad news now. Countries with fewer than `least` rated articles now are left out."""
    where, args = _filters("", based, theme)
    cut, start = _day(recent - 1), _day(recent + base - 1)
    per: dict[str, dict] = {}
    for r in con.execute(
            f"SELECT m.entity_id c, a.seen_at>=? now, COUNT(*) n, AVG(t.tone) avg, SUM(t.tone>={GOOD}) good, "
            f"SUM(t.tone<={BAD}) bad FROM {TONE} t JOIN articles a ON a.id=t.article_id "
            f"JOIN mentions m ON m.article_id=a.id AND m.entity_id LIKE 'country:%' JOIN sources s ON s.id=a.source_id "
            f"LEFT JOIN outlets o ON o.id=s.outlet_id WHERE a.seen_at>=? AND " + " AND ".join(where) + " GROUP BY c, now",
            (cut, start, *args)):
        d = per.setdefault(r["c"], {})
        d["now" if r["now"] else "before"] = dict(r)
    names = {r[0]: r[1] for r in con.execute("SELECT id, name FROM entities WHERE kind='country'")}
    out = []
    for c, d in per.items():
        now, before = d.get("now"), d.get("before")
        if not now or now["n"] < least:
            continue
        out.append({"country": c.split(":", 1)[1], "name": names.get(c, c), "articles": now["n"],
                    "average": round(now["avg"], 2), "before": round(before["avg"], 2) if before and before["n"] >= least else None,
                    "good_pct": round(100 * now["good"] / now["n"]), "bad_pct": round(100 * now["bad"] / now["n"])})
    for x in out:
        x["change"] = round(x["average"] - x["before"], 2) if x["before"] is not None else None
    out.sort(key=lambda x: (x["change"] is None, -(abs(x["change"]) if x["change"] is not None else 0), -x["articles"]))
    return out


def first_day(con) -> str | None:
    r = con.execute("SELECT MIN(a.seen_at) FROM article_slants x JOIN articles a ON a.id=x.article_id "
                    "WHERE x.tone IS NOT NULL").fetchone()
    return r[0][:10] if r and r[0] else None
