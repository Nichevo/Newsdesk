"""How each side tells a story, and how that shifts over a storyline's life.

A "side" is a group of outlets: by where they are based (region or country), who owns them, their measured
left/right lean, or the language they write in. For each side: how many articles, the share of good and bad
news (the model's tone per article, see slant.py), how much rests on one side's claim (certainty claimed or
unverified), the words it uses far more than the other sides, words the others use that it never does, and
two of its headlines. Words come from English headlines (the translation where there is one): no model is
needed, so this works for every story at once. Wire copies count once.
"""

from __future__ import annotations

import math
import re
import statistics
from datetime import datetime, timedelta, timezone

from newsdesk import score

BYS = {"region": "Where outlets are based", "country": "Country", "owner": "Owner type", "lean": "Left / right",
       "language": "Language"}

# outlet country (ISO3) -> region; a country not listed shows as itself
REGIONS: dict[str, str] = {}
for _name, _codes in {
    "US / Canada": "USA CAN",
    "UK / Ireland": "GBR IRL",
    "Europe": "FRA DEU ITA ESP PRT NLD BEL LUX CHE AUT DNK SWE NOR FIN ISL POL CZE SVK HUN ROU BGR GRC HRV SVN SRB BIH MNE "
              "MKD ALB EST LVA LTU CYP MLT MDA UKR XKX",
    "Russia / Belarus": "RUS BLR",
    "China": "CHN HKG MAC",
    "Israel": "ISR",
    "Iran": "IRN",
    "Turkey": "TUR",
    "Arab world": "SAU ARE QAT KWT BHR OMN YEM IRQ SYR JOR LBN PSE EGY LBY TUN DZA MAR SDN MRT SOM DJI COM",
    "South Asia": "IND PAK BGD LKA NPL BTN MDV AFG",
    "East Asia": "JPN KOR PRK TWN MNG",
    "Southeast Asia": "IDN MYS SGP THA VNM PHL MMR KHM LAO BRN TLS",
    "Central Asia / Caucasus": "KAZ UZB KGZ TJK TKM GEO ARM AZE",
    "Africa": "NGA GHA KEN ETH ZAF TZA UGA RWA SEN CIV CMR COD COG AGO MOZ ZWE ZMB MWI BWA NAM MLI BFA NER TCD SSD ERI "
              "BEN TGO GIN SLE LBR GMB GNB CAF GAB GNQ BDI MDG MUS SYC CPV STP LSO SWZ",
    "Latin America": "MEX BRA ARG CHL COL PER VEN ECU BOL PRY URY CUB DOM HTI GTM HND SLV NIC CRI PAN JAM TTO BHS BRB GUY SUR BLZ",
    "Australia / NZ / Pacific": "AUS NZL FJI PNG WSM TON VUT SLB KIR TUV NRU FSM MHL PLW COK NIU",
}.items():
    for _c in _codes.split():
        REGIONS[_c] = _name

LEAN_NAMES = {"left": "Left", "centre": "Centre", "right": "Right", "unrated": "Lean not measured"}

STOP = set("""a about above after again against all also am an and any are as at be because been before being below between both
but by can could did do does doing down during each few for from further had has have having he her here hers him his how i if
in into is it its itself just me more most my no nor not now of off on once only or other our out over own same she should so
some such than that the their them then there these they this those through to too under until up very was we were what when
where which while who whom why will with would you your says said say saying new news live update updates latest report
reports amid over after year years day days week time first last two three one four five could would may might will just
still back make makes made take takes get gets told tells call calls video watch photos photo here's what's how's""".split())

WORD = re.compile(r"[^\W\d_][\w'’-]{2,}", re.UNICODE)


def side_of(by: str, r) -> str:
    """The side an article falls on, from its row (outlet country, ownership, lean, language)."""
    if by == "country":
        return r["country"] or "International"
    if by == "owner":
        return (r["ownership"] or "unknown").capitalize()
    if by == "lean":
        v = r["lean"] if r["lean"] is not None else r["outlet_lean"]
        return LEAN_NAMES[score.lean_side(v)]
    if by == "language":
        return r["language"] or "?"
    return REGIONS.get(r["country"] or "", r["country"] or "International")


def words(text: str | None) -> set[str]:
    return {w.strip("'’-").lower() for w in WORD.findall(text or "")} - STOP - {""}


# one row per article: outlet, where based, owner, lean, English headline, tone and certainty (newest model rating)
ROWS = ("SELECT a.id, a.headline, a.language, a.seen_at, o.id oid, o.name outlet, o.country, o.ownership, o.lean outlet_lean, "
        "(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1) en, "
        "(SELECT x.lean FROM article_slants x WHERE x.article_id=a.id AND x.lean IS NOT NULL ORDER BY (x.by='fix') DESC, x.made_at DESC LIMIT 1) lean, "
        "(SELECT x.tone FROM article_slants x WHERE x.article_id=a.id AND x.tone IS NOT NULL ORDER BY x.made_at DESC LIMIT 1) tone, "
        "(SELECT x.certainty FROM article_slants x WHERE x.article_id=a.id AND x.certainty IS NOT NULL ORDER BY x.made_at DESC LIMIT 1) certainty "
        "FROM articles a JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id ")


def english(r) -> str:
    return r["en"] or (r["headline"] if (r["language"] or "en") == "en" else "")


def distinctive(mine: dict[str, int], n_mine: int, theirs: dict[str, int], n_theirs: int, top: int = 3,
                least: int = 2) -> list[str]:
    """Words a group uses far more than the rest (share of its headlines at least twice the others', smoothed)."""
    if n_mine == 0:
        return []
    out = []
    for w, c in mine.items():
        if c < least:
            continue
        p, q = (c + 0.5) / (n_mine + 1), (theirs.get(w, 0) + 0.5) / (n_theirs + 1)
        if p >= 2 * q:
            out.append((math.log(p / q) * math.sqrt(c), w))
    return [w for _, w in sorted(out, reverse=True)[:top]]


def _counts(rows) -> tuple[dict[str, int], int]:
    c: dict[str, int] = {}
    n = 0
    for r in rows:
        ws = words(english(r))
        if not ws:
            continue
        n += 1
        for w in ws:
            c[w] = c.get(w, 0) + 1
    return c, n


def _minus(a: dict[str, int], b: dict[str, int]) -> dict[str, int]:
    return {k: v - b.get(k, 0) for k, v in a.items() if v - b.get(k, 0) > 0}


def _tone(rows) -> dict:
    vals = [r["tone"] for r in rows if r["tone"] is not None]
    cert = [r["certainty"] for r in rows if r["certainty"]]
    d = {"rated": len(vals), "good": None, "bad": None, "neutral": None, "average": None, "claimed": None}
    if vals:
        d.update(good=round(100 * sum(v >= 1 for v in vals) / len(vals)), bad=round(100 * sum(v <= -1 for v in vals) / len(vals)),
                 average=round(statistics.fmean(vals), 2))
        d["neutral"] = 100 - d["good"] - d["bad"]
    if cert:
        d["claimed"] = round(100 * sum(c in ("claimed", "unverified") for c in cert) / len(cert))
    return d


def story_sides(con, sid: int, by: str = "region", top: int = 4, least: int = 3) -> dict:
    """The biggest sides of one story (at least `least` articles each), side by side."""
    by = by if by in BYS else "region"
    rows = con.execute(ROWS + "JOIN story_articles sa ON sa.article_id=a.id WHERE sa.story_id=? AND a.wire_of IS NULL "
                       "ORDER BY a.seen_at", (sid,)).fetchall()
    groups: dict[str, list] = {}
    for r in rows:
        groups.setdefault(side_of(by, r), []).append(r)
    order = sorted(groups, key=lambda k: -len(groups[k]))
    shown = [k for k in order if len(groups[k]) >= least][:top]
    allc, alln = _counts(rows)
    out = []
    for k in shown:
        g = groups[k]
        c, n = _counts(g)
        theirs = _minus(allc, c)
        others_n = alln - n
        # words most other headlines use that this side never does (only for sides with enough headlines)
        missing = [w for w, v in sorted(theirs.items(), key=lambda kv: -kv[1])
                   if n >= 5 and others_n and v / others_n >= 0.3 and w not in c][:2]
        seen, examples = set(), []
        for r in g:
            if r["oid"] in seen or not english(r):
                continue
            seen.add(r["oid"])
            examples.append({"id": r["id"], "headline": english(r), "outlet": r["outlet"] or "?", "ownership": r["ownership"]})
            if len(examples) == 2:
                break
        out.append({"side": k, "articles": len(g), "outlets": len({r["oid"] for r in g}), **_tone(g),
                    "words": distinctive(c, n, theirs, others_n), "missing": missing, "examples": examples})
    return {"by": by, "bys": BYS, "sides": out, "articles": len(rows), "groups": len(groups),
            "left_out": len(rows) - sum(s["articles"] for s in out)}


def storyline_lanes(con, lid: int, days: int = 30, by: str = "region", top: int = 5) -> dict:
    """One lane per side over a storyline's days: articles, average tone and the day's most distinctive word
    (against everything else said in the storyline in these days). Days are UTC days."""
    by = by if by in BYS else "region"
    days = max(7, min(int(days), 365))
    today = datetime.now(timezone.utc).date()
    days_list = [(today - timedelta(days=d)).isoformat() for d in range(days - 1, -1, -1)]
    rows = con.execute(ROWS + "JOIN story_articles sa ON sa.article_id=a.id JOIN storyline_stories ls ON ls.story_id=sa.story_id "
                       "WHERE ls.storyline_id=? AND a.wire_of IS NULL AND a.seen_at>=? GROUP BY a.id",
                       (lid, days_list[0])).fetchall()
    groups: dict[str, list] = {}
    for r in rows:
        groups.setdefault(side_of(by, r), []).append(r)
    lanes = sorted(groups, key=lambda k: -len(groups[k]))[:top]
    allc, alln = _counts(rows)
    out = []
    for k in lanes:
        per: dict[str, list] = {}
        for r in groups[k]:
            per.setdefault((r["seen_at"] or "")[:10], []).append(r)
        cells = []
        for d in days_list:
            g = per.get(d, [])
            vals = [r["tone"] for r in g if r["tone"] is not None]
            word = None
            if len(g) >= 3:
                c, n = _counts(g)
                ws = distinctive(c, n, _minus(allc, c), alln - n, top=1)
                word = ws[0] if ws else None
            cells.append({"n": len(g), "tone": round(statistics.fmean(vals), 2) if vals else None, "rated": len(vals),
                          "word": word})
        out.append({"side": k, "articles": len(groups[k]), "days": cells})
    return {"by": by, "bys": BYS, "days": days_list, "lanes": out}
