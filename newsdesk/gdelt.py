"""GDELT history: how much news there was about each country every day since 2015.

GDELT 1.0 publishes one events file per day (data.gdeltproject.org/events/YYYYMMDD.export.CSV.zip,
about 5-20 MB zipped). Each row is one event that news reported: who did what to whom, with a
cooperation/conflict class (QuadClass 1-4), the Goldstein scale (-10 conflict .. +10 cooperation),
how many articles mentioned it and their average tone. We keep only daily counts per country and
class (the file itself is read in memory and dropped), which gives the "normal level" for each
country, lets forecasts be back-tested against years of history, and shows quiet countries too.

A country counts when it is either actor (CAMEO actor country codes, ISO3 for countries).
Event root codes 14 (protest) and 18-20 (assault, fight, mass violence) are counted apart.

Polite and slow: one file every few seconds, a few files per run, as a heavy step (quiet hours or
an idle PC), newest missing days first so recent history fills in soonest.
"""

from __future__ import annotations

import csv
import io
import logging
import time
import zipfile
from datetime import date, datetime, timedelta, timezone

log = logging.getLogger("newsdesk.gdelt")

BASE = "http://data.gdeltproject.org/events/{day}.export.CSV.zip"
# columns in GDELT 1.0 event files (0-based)
A1, A2, ROOT, QUAD, GOLD, NART, TONE = 7, 17, 28, 29, 30, 33, 34
VIOLENT = {"18", "19", "20"}
QUADS = {1: "Talk, cooperation", 2: "Help, deals", 3: "Talk, conflict", 4: "Force, conflict"}


def aggregate(lines) -> dict[tuple[str, int], list]:
    """Count events per (country, quad): [events, articles, goldstein_sum, tone_sum, protest, violent]."""
    out: dict[tuple[str, int], list] = {}
    for row in csv.reader(lines, delimiter="\t"):
        if len(row) < 35:
            continue
        try:
            quad = int(row[QUAD])
            gold = float(row[GOLD] or 0)
            narts = int(row[NART] or 0)
            tone = float(row[TONE] or 0)
        except ValueError:
            continue
        root = row[ROOT]
        for c in {row[A1], row[A2]}:
            if len(c) != 3 or not c.isalpha():
                continue
            v = out.get((c, quad))
            if v is None:
                v = out[(c, quad)] = [0, 0, 0.0, 0.0, 0, 0]
            v[0] += 1
            v[1] += narts
            v[2] += gold
            v[3] += tone * narts
            v[4] += root == "14"
            v[5] += root in VIOLENT
    return out


MOST_UNPACKED = 3_000_000_000    # bytes; read line by line, never held whole


def read_zip(content: bytes):
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        name = z.namelist()[0]
        if z.getinfo(name).file_size > MOST_UNPACKED:
            raise zipfile.BadZipFile("far bigger unpacked than a day of events")
        with z.open(name) as f:
            yield from io.TextIOWrapper(f, encoding="utf-8", errors="replace", newline="")


def save_day(con, day: str, agg: dict, source: str) -> int:
    with con:
        con.execute("DELETE FROM gdelt_daily WHERE day=?", (day,))
        con.executemany(
            "INSERT INTO gdelt_daily(day, country, quad, events, articles, goldstein, tone, protest, violent) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            [(day, c, q, v[0], v[1], round(v[2], 2), round(v[3] / v[1], 3) if v[1] else 0, v[4], v[5])
             for (c, q), v in agg.items()])
        con.execute("INSERT OR REPLACE INTO gdelt_days(day, status, rows, fetched_at, source) VALUES (?,?,?,?,?)",
                    (day, "done", len(agg), datetime.now(timezone.utc).isoformat(timespec="seconds"), source))
    return len(agg)


# GDELT puts out a day's file some hours after the day ends (UTC), so a missing file is only taken as missing at the
# source once the day is this many days old; younger days are asked for again on later runs
SETTLE_DAYS = 3


def missing_days(con, since: str, until: date | None = None) -> list[str]:
    until = until or (datetime.now(timezone.utc) - timedelta(days=1)).date()
    # a 'none' noted before the day had settled was asked too early (before this fix, the day after): ask again
    have = {r[0] for r in con.execute(
        "SELECT day FROM gdelt_days WHERE status='done' OR (status='none' AND "
        "(fetched_at IS NULL OR julianday(substr(fetched_at,1,19)) - julianday(day) >= ?))", (SETTLE_DAYS,))}
    d, out = until, []
    start = date.fromisoformat(since)
    while d >= start:
        k = d.isoformat()
        if k not in have:
            out.append(k)
        d -= timedelta(days=1)
    return out  # newest first


def run(con, s: dict, client=None) -> int:
    """Fetch a few missing days. Returns days loaded."""
    if not s.get("gdelt_on", True):
        return 0
    import httpx

    from newsdesk import safe
    from newsdesk.collect import USER_AGENT

    todo = missing_days(con, s.get("gdelt_from", "2015-01-01"))[: int(s.get("gdelt_days_per_run", 8))]
    if not todo:
        return 0
    own = client is None
    client = client or httpx.Client(timeout=120, follow_redirects=True, event_hooks=safe.hooks(200_000_000, 900), headers={"User-Agent": USER_AGENT})
    done = 0
    try:
        for i, day in enumerate(todo):
            if i:
                time.sleep(float(s.get("gdelt_gap_seconds", 5)))
            url = BASE.format(day=day.replace("-", ""))
            try:
                r = client.get(url)
            except Exception as exc:  # network trouble: stop for now, try again next run
                log.warning("GDELT %s: %s", day, exc)
                break
            if r.status_code == 404:
                if (datetime.now(timezone.utc).date() - date.fromisoformat(day)).days < SETTLE_DAYS:
                    continue          # not out yet: asked again next run
                with con:
                    con.execute("INSERT OR REPLACE INTO gdelt_days(day, status, rows, fetched_at, source) VALUES (?,?,?,?,?)",
                                (day, "none", 0, datetime.now(timezone.utc).isoformat(timespec="seconds"), url))
                continue
            if r.status_code in (401, 403, 429, 451) or r.status_code >= 500:
                log.warning("GDELT refused or failed (%s); stopping until next run", r.status_code)
                break
            try:
                agg = aggregate(read_zip(r.content))
            except (zipfile.BadZipFile, OSError) as exc:
                log.warning("GDELT %s unreadable: %s", day, exc)
                continue
            save_day(con, day, agg, url)
            done += 1
    finally:
        if own:
            client.close()
    return done


# ---------------- reading ----------------

def progress(con, since: str = "2015-01-01") -> dict:
    total = (datetime.now(timezone.utc).date() - date.fromisoformat(since)).days
    r = con.execute("SELECT COUNT(*), MIN(day), MAX(day), SUM(status='none') FROM gdelt_days").fetchone()
    return {"days_done": r[0] or 0, "days_total": total, "first": r[1], "last": r[2], "missing_at_source": r[3] or 0}


def country_series(con, country: str, per: str = "week") -> dict:
    """Events by class over time for one country (by week or month), plus articles and tone."""
    # weeks start on Monday (no short weeks at the turn of the year)
    key = "date(day, '-6 days', 'weekday 1')" if per == "week" else "substr(day,1,7)"
    rows = con.execute(
        f"SELECT {key} k, MIN(day) d, quad, SUM(events) e, SUM(articles) a, SUM(violent) v, SUM(protest) p, "
        f"SUM(tone*articles)/MAX(SUM(articles),1) t FROM gdelt_daily WHERE country=? GROUP BY k, quad ORDER BY k",
        (country.upper(),)).fetchall()
    periods, by = [], {}
    for r in rows:
        if not periods or periods[-1][0] != r["k"]:
            periods.append((r["k"], r["d"]))
        by.setdefault(r["k"], {})[r["quad"]] = dict(r)
    ks = [p[0] for p in periods]
    get = lambda k, q, f: (by[k].get(q) or {}).get(f) or 0  # noqa: E731
    return {
        "periods": [p[1] for p in periods],
        "quads": {q: [get(k, q, "e") for k in ks] for q in QUADS},
        "articles": [sum(get(k, q, "a") for q in QUADS) for k in ks],
        "violent": [sum(get(k, q, "v") for q in QUADS) for k in ks],
        "protest": [sum(get(k, q, "p") for q in QUADS) for k in ks],
        "tone": [round(sum(get(k, q, "t") * get(k, q, "a") for q in QUADS) / max(1, sum(get(k, q, "a") for q in QUADS)), 2)
                 for k in ks],
    }


def unusual(con, days: int = 7, base_days: int = 365, top: int = 25, min_events: int = 50) -> list[dict]:
    """Countries whose last `days` stand out against their own usual level (median week of the past year)."""
    last = con.execute("SELECT MAX(day) FROM gdelt_days WHERE status='done'").fetchone()[0]
    if not last:
        return []
    end = date.fromisoformat(last)
    start = (end - timedelta(days=days - 1)).isoformat()
    base_from = (end - timedelta(days=base_days)).isoformat()
    now = {r[0]: (r[1], r[2], r[3]) for r in con.execute(
        "SELECT country, SUM(events), SUM(CASE WHEN quad=4 THEN events ELSE 0 END), SUM(violent) FROM gdelt_daily "
        "WHERE day>=? GROUP BY country", (start,))}
    weeks: dict[str, list] = {}
    for r in con.execute(
            "SELECT country, date(day, '-6 days', 'weekday 1') w, SUM(events), SUM(CASE WHEN quad=4 THEN events ELSE 0 END) "
            "FROM gdelt_daily WHERE day>=? AND day<? GROUP BY country, w", (base_from, start)):
        weeks.setdefault(r[0], []).append((r[2], r[3]))
    out = []
    for c, (ev, force, violent) in now.items():
        hist = weeks.get(c) or []
        if ev < min_events or len(hist) < 8:
            continue
        scale = days / 7
        med = sorted(h[0] for h in hist)[len(hist) // 2] * scale
        medf = sorted(h[1] for h in hist)[len(hist) // 2] * scale
        out.append({"country": c, "events": ev, "usual": round(med), "ratio": round(ev / med, 2) if med else None,
                    "force": force, "force_usual": round(medf), "force_ratio": round(force / medf, 2) if medf else None,
                    "violent": violent})
    out.sort(key=lambda r: -(r["force_ratio"] or 0) * min(1, r["force"] / 100))
    return out[:top]


# Which GDELT counts sit beside each Newsdesk topic. GDELT classes events, not subjects, so only
# topics with a fair match get a line: (label, quads to add up, or "protest"/"violent" for those columns).
FOR_TOPIC = {
    "conflict": ("GDELT force and conflict events", (4,)),
    "politics": ("GDELT statements, meetings and disputes", (1, 3)),
    "economy": ("GDELT aid, deals and other help", (2,)),
    "society": ("GDELT protests", "protest"),
}


def topic_line(con, key: str, days: list[str]) -> dict | None:
    """GDELT events worldwide per day for the topic's match, on the given days (None where not loaded yet).

    Counted once per country involved, so an event between two countries counts twice. Also gives the usual
    day: the median over the 365 days before the first of `days`."""
    spec = FOR_TOPIC.get(key)
    if not spec or not days:
        return None
    label, what = spec
    if isinstance(what, str):
        expr, where, args = f"SUM({what})", "", ()
    else:
        expr, where, args = "SUM(events)", f" AND quad IN ({','.join('?' * len(what))})", tuple(what)
    first = days[0]
    base_from = (date.fromisoformat(first) - timedelta(days=365)).isoformat()
    loaded = {r[0] for r in con.execute(
        "SELECT day FROM gdelt_days WHERE status='done' AND day>=? AND day<=?", (base_from, days[-1]))}
    got = {r[0]: r[1] for r in con.execute(
        f"SELECT day, {expr} FROM gdelt_daily WHERE day>=? AND day<=?{where} GROUP BY day",
        (base_from, days[-1]) + args)}
    values = [(got.get(d) or 0) if d in loaded else None for d in days]
    base = sorted((got.get(d) or 0) for d in loaded if d < first)
    usual = base[len(base) // 2] if len(base) >= 30 else None
    if all(v is None for v in values) and usual is None:
        return {"label": label, "values": values, "usual": None, "empty": True}
    return {"label": label, "values": values, "usual": usual, "empty": False}
