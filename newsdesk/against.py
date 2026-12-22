"""News against the figures: who gets less news than their share of the harm, and does news move first.

Under-covered. For each country: its share of the world's deaths in fighting (UCDP/ACLED) and of internally
displaced people (UNHCR), both from worldmodel (figures.py), against its share of our news (articles naming
it, wire copies once, last UNDER_DAYS; optionally only outlets based in one country). Harm share is the
average of the two shares it has figures for. Ratio = news share / harm share: below 1 it gets less news than
its share of the harm. Countries with HARM_LEAST of the harm or more.

News before figures. For pairs of a news topic and a monthly figure (PAIRS), per country: months when the
figure moved a lot (change at least MOVE_SD standard deviations of its monthly changes), whether news on that
topic about the country had risen (RISE times its usual month) in the LEAD_MONTHS before, and how often news
rose with no move following (false alarms). Needs MIN_MONTHS of news first; until then it says when.
Story pages show "Figures that moved here" for a story's countries in its month.
"""

from __future__ import annotations

import statistics
from datetime import date, datetime, timedelta, timezone

from newsdesk import figures

UNDER_DAYS = 90
HARM_LEAST = 0.5          # percent of the harm
PAIRS = [("food", "m_food_cpi_yoy", "Food news", "food prices (yearly change)"),
         ("economy", "m_cpi_yoy", "Economy news", "consumer prices (yearly change)"),
         ("economy", "m_unemployment", "Economy news", "unemployment rate")]
MOVE_SD = 1.5
RISE = 1.5
LEAD_MONTHS = 3
MIN_MONTHS = 6
MIN_HISTORY = 24          # months of a figure needed to know what a big move is


def _since(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def news_shares(con, days: int, based: str = "") -> tuple[dict[str, int], int]:
    args: list = [_since(days)]
    w = ""
    if based:
        w = " AND o.country=?"
        args.append(based)
    per = {r[0][8:]: r[1] for r in con.execute(
        "SELECT m.entity_id, COUNT(DISTINCT a.id) FROM mentions m JOIN articles a ON a.id=m.article_id "
        "JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id "
        f"WHERE m.entity_id LIKE 'country:%' AND a.seen_at>=? AND a.wire_of IS NULL{w} GROUP BY m.entity_id", args)}
    return per, sum(per.values())


def under_covered(con, days: int = UNDER_DAYS, based: str = "", fig: dict | None = None) -> dict:
    fig = fig if fig is not None else (figures.load() or {})
    deaths, disp = fig.get("deaths") or {}, fig.get("displaced") or {}
    if not deaths and not disp:
        return {"rows": [], "ready": False, "days": days, "based": based}
    td, tp = sum(deaths.values()) or 1, sum(disp.values()) or 1
    news, total = news_shares(con, days, based)
    total = total or 1
    rows = []
    for c in set(deaths) | set(disp):
        shares = [x for x in ((100 * deaths[c] / td) if c in deaths else None, (100 * disp[c] / tp) if c in disp else None)
                  if x is not None]
        harm = sum(shares) / len(shares)
        if harm < HARM_LEAST:
            continue
        ns = 100 * news.get(c, 0) / total
        rows.append({"country": c, "harm": round(harm, 1), "deaths": deaths.get(c), "displaced": disp.get(c),
                     "news": round(ns, 2), "articles": news.get(c, 0), "ratio": round(ns / harm, 2)})
    rows.sort(key=lambda r: r["ratio"])
    return {"rows": rows, "ready": True, "days": days, "based": based, "made_at": fig.get("made_at"), "year": fig.get("year")}


def _month(d: date) -> str:
    return d.isoformat()[:7]


def _add(m: str, k: int) -> str:
    y, mo = int(m[:4]), int(m[5:7]) + k
    while mo > 12:
        y, mo = y + 1, mo - 12
    while mo < 1:
        y, mo = y - 1, mo + 12
    return f"{y:04d}-{mo:02d}"


def news_months(con, theme: str) -> dict[str, dict[str, int]]:
    """country -> {YYYY-MM: articles in stories on this topic naming it}."""
    out: dict[str, dict[str, int]] = {}
    for r in con.execute(
            "SELECT substr(m.entity_id,9) c, substr(a.seen_at,1,7) mo, COUNT(DISTINCT a.id) n FROM stories st "
            "JOIN story_articles sa ON sa.story_id=st.id JOIN articles a ON a.id=sa.article_id "
            "JOIN mentions m ON m.article_id=a.id AND m.entity_id LIKE 'country:%' "
            "WHERE (','||COALESCE(st.themes,'')||',') LIKE ? AND a.wire_of IS NULL GROUP BY 1,2", (f"%,{theme},%",)):
        out.setdefault(r["c"], {})[r["mo"]] = r["n"]
    return out


def moves(series: dict[str, float]) -> list[tuple[str, float]]:
    """Months a figure moved a lot: (month, change)."""
    ms = sorted(series)
    ch = [(ms[i], series[ms[i]] - series[ms[i - 1]]) for i in range(1, len(ms)) if _add(ms[i - 1], 1) == ms[i]]
    if len(ch) < MIN_HISTORY:
        return []
    sd = statistics.pstdev([c for _, c in ch])
    return [(m, c) for m, c in ch if sd > 0 and abs(c) >= MOVE_SD * sd]


def news_before(con, fig: dict | None = None, today: date | None = None) -> list[dict]:
    fig = fig if fig is not None else (figures.load() or {})
    series = fig.get("series") or {}
    today = today or datetime.now(timezone.utc).date()
    first = con.execute("SELECT MIN(seen_at) FROM articles").fetchone()[0]
    start = first[:7] if first else _month(today)
    have = (today.year - int(start[:4])) * 12 + today.month - int(start[5:7])
    out = []
    for theme, ind, news_name, fig_name in PAIRS:
        row = {"theme": theme, "indicator": ind, "name": f"{news_name} -> {fig_name}", "months": have,
               "moves": 0, "first": 0, "lead_months": None, "rises": 0, "false_alarms": 0, "verdict": None}
        if have < MIN_MONTHS:
            row["verdict"] = f"not enough history: from about {_add(start, MIN_MONTHS)}"
            out.append(row)
            continue
        per = news_months(con, theme)
        leads = []
        for c, s in (series.get(ind) or {}).items():
            news = per.get(c, {})
            if sum(news.values()) < 20:
                continue
            mv = [(m, ch) for m, ch in moves(s) if m >= _add(start, LEAD_MONTHS)]
            row["moves"] += len(mv)
            usual = statistics.median(list(news.values())) or 1
            for m, _ in mv:
                ahead = [k for k in range(1, LEAD_MONTHS + 1) if news.get(_add(m, -k), 0) >= RISE * usual]
                if ahead:
                    row["first"] += 1
                    leads.append(max(ahead))
            moved = {m for m, _ in mv}
            for m, n in news.items():
                if n >= RISE * usual and m <= _add(max(s) if s else m, -LEAD_MONTHS):
                    row["rises"] += 1
                    if not any(_add(m, k) in moved for k in range(1, LEAD_MONTHS + 1)):
                        row["false_alarms"] += 1
        row["lead_months"] = round(statistics.mean(leads), 1) if leads else None
        row["verdict"] = ("no big moves yet" if not row["moves"] else
                          f"news first {row['first']} of {row['moves']} moves")
        out.append(row)
    return out


def moved_here(con, sid: int, fig: dict | None = None) -> list[dict]:
    """Figures that moved a lot in a story's countries in its month or the month after."""
    fig = fig if fig is not None else (figures.load() or {})
    st = con.execute("SELECT countries, first_seen FROM stories WHERE id=?", (sid,)).fetchone()
    if not st or not st["countries"] or not st["first_seen"]:
        return []
    m0 = st["first_seen"][:7]
    out = []
    for _, ind, _, fig_name in PAIRS:
        for c in st["countries"].split(","):
            s = (fig.get("series") or {}).get(ind, {}).get(c)
            if not s:
                continue
            for m, ch in moves(s):
                if m in (m0, _add(m0, 1)) and not any(o["indicator"] == ind and o["country"] == c for o in out):
                    out.append({"country": c, "indicator": ind, "name": fig_name, "month": m, "change": round(ch, 2),
                                "value": s[m]})
    return out
