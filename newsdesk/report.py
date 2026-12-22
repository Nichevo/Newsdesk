"""The weekly report: what the week's news was about, written up once the week is over.

A week runs Monday to Monday in the PC's own time zone. Once a week is over, the `report` step
writes it up from the database and keeps it in `reports` (week label like 2026-W51 -> JSON body), so
a past week reads the same later even after small stories are slimmed. "This week so far" is the
same report worked out live.

What it holds:
* totals: articles, outlets, languages, stories carried by 2+ outlets, storylines that moved
* top: the week's biggest stories (score, then outlets), with what happened (events) and storyline
* storylines: the storylines with the most articles this week, against the week before
* rising: storylines several times bigger than the week before but still small (or new)
* quiet: storylines that were busy in the three weeks before and had nothing in the last 5 days
* themes: the biggest story in each theme; countries: the countries in the most stories
* ahead: things the news says will happen in the next two weeks (events dated after the week)
* gdelt: countries whose GDELT event counts stood out against their own usual week
* found: "What we found", the week's best finds of the analysis pages (early signs, blind spots, likely
  campaigns, new links, under-covered countries, first to report) and a scorecard (highlights.py)
* ai: a short write-up of the week from the local model, added later by the `report_ai` step
  (heavy, honours the GPU pause), marked as AI (local). Without it the report is still complete.

summary.week carries the short version to worldmodel.
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone

from newsdesk import gpu, themes, translate

log = logging.getLogger(__name__)

TOP_N = 15
STORYLINES_N = 12
RISING_TIMES = 3.0      # this week at least this many times last week ...
RISING_MOST = 150       # ... and still at most this many articles (bigger ones are in Storylines)
RISING_LEAST = 8
QUIET_BEFORE = 20       # articles in the three weeks before ...
QUIET_DAYS = 5          # ... and none in the last days of the week
AHEAD_DAYS = 14
AI_VERSION = 1


def _local_tz():
    return datetime.now().astimezone().tzinfo


def week_start(when: datetime | None = None) -> datetime:
    """The Monday 00:00 (PC time) that starts the week holding `when`."""
    t = (when or datetime.now(timezone.utc)).astimezone(_local_tz())
    d = t.date() - timedelta(days=t.weekday())
    return datetime(d.year, d.month, d.day, tzinfo=t.tzinfo)


def label(start: datetime) -> str:
    y, w, _ = start.date().isocalendar()
    return f"{y}-W{w:02d}"


def start_of(lbl: str) -> datetime:
    """The Monday 00:00 (PC time) of a week label like 2026-W51."""
    y, w = lbl.split("-W")
    d = date.fromisocalendar(int(y), int(w), 1)
    return datetime(d.year, d.month, d.day).astimezone(_local_tz())


def _u(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def _week_articles(con, a: str, b: str) -> dict[int, int]:
    return {r[0]: r[1] for r in con.execute(
        "SELECT sa.story_id, COUNT(*) FROM articles a JOIN story_articles sa ON sa.article_id=a.id "
        "WHERE a.seen_at>=? AND a.seen_at<? GROUP BY sa.story_id", (a, b))}


def _line_articles(con, a: str, b: str) -> dict[int, int]:
    return {r[0]: r[1] for r in con.execute(
        "SELECT ls.storyline_id, COUNT(*) FROM articles a JOIN story_articles sa ON sa.article_id=a.id "
        "JOIN storyline_stories ls ON ls.story_id=sa.story_id WHERE a.seen_at>=? AND a.seen_at<? "
        "GROUP BY ls.storyline_id", (a, b))}


def _split(v) -> list[str]:
    return [x for x in (v or "").split(",") if x]


def build(con, start: datetime, now: datetime | None = None, found: bool = True) -> dict:
    """The report for the week starting `start` (as it stands at `now`, for a week still running).

    found=False leaves out "What we found" (the Desk's panels only need the storylines and are opened often)."""
    now = now or datetime.now(timezone.utc)
    end = start + timedelta(days=7)
    a, b = _u(start), _u(min(end, now) if now < end else end)
    prev = _u(start - timedelta(days=7))
    names = {r[0][8:]: r[1] for r in con.execute("SELECT id, name FROM entities WHERE kind='country'")}

    tot = con.execute(
        "SELECT COUNT(*), COUNT(DISTINCT s.outlet_id), COUNT(DISTINCT a.language) FROM articles a "
        "JOIN sources s ON s.id=a.source_id WHERE a.seen_at>=? AND a.seen_at<? AND a.wire_of IS NULL", (a, b)).fetchone()
    week_n = _week_articles(con, a, b)
    ids = list(week_n)
    stories: dict[int, dict] = {}
    for i in range(0, len(ids), 900):
        part = ids[i:i + 900]
        for r in con.execute(
                f"SELECT st.id, st.title, st.score, st.outlets, st.languages, st.articles, st.countries, st.themes, st.sides, "
                f"st.first_seen, st.last_seen, st.market_moving, "
                f"(SELECT ls.storyline_id FROM storyline_stories ls WHERE ls.story_id=st.id LIMIT 1) line "
                f"FROM stories st WHERE st.status<>'merged' AND st.id IN ({','.join('?' * len(part))})", part):
            stories[r["id"]] = dict(r)
    big = [s for s in stories.values() if (s["outlets"] or 0) >= 2]
    lines = {r["id"]: dict(r) for r in con.execute("SELECT id, title, countries, pilot, watched FROM storylines")}

    def story_out(s: dict) -> dict:
        sides = json.loads(s["sides"]) if s.get("sides") else {}
        lean = sides.get("lean") or {}
        line = lines.get(s["line"]) if s.get("line") else None
        return {"id": s["id"], "title": s["title"], "score": s["score"], "outlets": s["outlets"],
                "languages": s["languages"], "articles": s["articles"], "this_week": week_n.get(s["id"], 0),
                "countries": _split(s["countries"]), "themes": _split(s["themes"]),
                "sides": {k: lean.get(k, 0) for k in ("left", "centre", "right")} if lean else None,
                "market_moving": bool(s["market_moving"]), "first_seen": s["first_seen"],
                "storyline": {"id": line["id"], "title": line["title"]} if line else None}

    top = sorted(big, key=lambda s: (-(s["score"] or 0), -(s["outlets"] or 0)))[:TOP_N]
    top_out = [story_out(s) for s in top]
    for t in top_out:
        t["happened"] = [r[0] for r in con.execute(
            "SELECT summary FROM events WHERE story_id=? AND summary IS NOT NULL "
            "ORDER BY COALESCE(confidence,0) DESC, id LIMIT 3", (t["id"],))]

    this_l = _line_articles(con, a, b)
    last_l = _line_articles(con, prev, a)
    before_l = _line_articles(con, _u(start - timedelta(days=21)), a)
    late_from = (end if now >= end else now) - timedelta(days=QUIET_DAYS)
    late_l = _line_articles(con, _u(late_from), b)

    def line_out(lid: int) -> dict:
        ln = lines[lid]
        best = max((s for s in big if s.get("line") == lid), key=lambda s: s["score"] or 0, default=None)
        n, p = this_l.get(lid, 0), last_l.get(lid, 0)
        return {"id": lid, "title": ln["title"], "countries": _split(ln["countries"]), "pilot": bool(ln["pilot"]),
                "this_week": n, "last_week": p, "times": round(n / p, 1) if p else None, "new": p == 0,
                "top_story": {"id": best["id"], "title": best["title"]} if best else None}

    known = [lid for lid in this_l if lid in lines]
    line_rows = [line_out(lid) for lid in sorted(known, key=lambda x: -this_l[x])[:STORYLINES_N]]
    rising = [line_out(lid) for lid in known
              if RISING_LEAST <= this_l[lid] <= RISING_MOST and this_l[lid] >= RISING_TIMES * last_l.get(lid, 0)]
    rising.sort(key=lambda r: -(r["this_week"] / max(1, r["last_week"])))
    quiet = []
    for lid, n in before_l.items():
        if lid in lines and n >= QUIET_BEFORE and not late_l.get(lid):
            last = con.execute(
                "SELECT MAX(a.seen_at) FROM articles a JOIN story_articles sa ON sa.article_id=a.id "
                "JOIN storyline_stories ls ON ls.story_id=sa.story_id WHERE ls.storyline_id=? AND a.seen_at<?",
                (lid, b)).fetchone()[0]
            quiet.append({"id": lid, "title": lines[lid]["title"], "before": n, "last_seen": last})
    quiet.sort(key=lambda r: -r["before"])

    by_theme = []
    for key, name in themes.NAMES.items():
        got = [s for s in big if key in _split(s["themes"])]
        if got:
            best = max(got, key=lambda s: s["score"] or 0)
            by_theme.append({"theme": key, "name": name, "stories": len(got), "top": story_out(best)})
    by_theme.sort(key=lambda r: -r["stories"])

    count: dict[str, list] = {}
    for s in big:
        for c in _split(s["countries"]):
            count.setdefault(c, []).append(s)
    by_country = []
    for c, got in sorted(count.items(), key=lambda kv: -len(kv[1]))[:20]:
        best = max(got, key=lambda s: s["score"] or 0)
        by_country.append({"country": c, "name": names.get(c, c), "stories": len(got),
                           "top": {"id": best["id"], "title": best["title"]}})

    after = end.date().isoformat() if now >= end else now.date().isoformat()
    ahead = [dict(r) for r in con.execute(
        "SELECT e.day, e.summary, e.kind, e.countries, e.story_id, st.title FROM events e JOIN stories st ON st.id=e.story_id "
        "WHERE e.day>? AND e.day<=? AND e.summary IS NOT NULL ORDER BY e.day, COALESCE(st.score,0) DESC LIMIT 40",
        (after, (date.fromisoformat(after) + timedelta(days=AHEAD_DAYS)).isoformat()))]
    try:
        from newsdesk import gdelt
        stand_out = [r for r in gdelt.unusual(con, top=10) if (r.get("force_ratio") or 0) >= 1.5]
    except Exception:  # no GDELT counts yet
        stand_out = []
    both = sum(1 for t in top_out if t["sides"] and t["sides"]["left"] and t["sides"]["right"])
    return {
        "version": 1, "week": label(start), "from": start.date().isoformat(), "to": (end - timedelta(days=1)).date().isoformat(),
        "finished": now >= end, "made_at": _u(now),
        "totals": {"articles": tot[0], "outlets": tot[1], "languages": tot[2], "stories": len(big),
                   "storylines": len(known)},
        "top": top_out, "storylines": line_rows, "rising": rising[:8], "quiet": quiet[:8],
        "themes": by_theme, "countries": by_country, "ahead": ahead, "gdelt": stand_out,
        "both_sides": {"top": len(top_out), "left_and_right": both},
        "found": found_part(con, start, min(end, now)) if found else None,
        "ai": None,
    }


def found_part(con, start: datetime, end: datetime) -> dict | None:
    """What we found: the week's finds of the analysis pages, and a small scorecard."""
    from newsdesk import config, highlights
    s = config.load_settings()
    if not s.get("highlights_on", True):
        return None
    got = highlights.collect(con, start, end, s, top=3)
    a, b = _u(start), _u(end)
    card: dict = {"big": got["counts"].get("big", 0), "with_signs": got["counts"].get("signs", 0)}
    try:
        r = con.execute("SELECT COUNT(*) n, SUM(status='happened') yes FROM upcoming WHERE status IN "
                        "('happened','did_not_happen','postponed') AND checked_at>=? AND checked_at<?", (a, b)).fetchone()
        card.update({"settled": r["n"] or 0, "happened": r["yes"] or 0})
        card["alerts"] = con.execute("SELECT COUNT(*) FROM alerts WHERE at>=? AND at<?", (a, b)).fetchone()[0]
        from newsdesk import upcoming
        card["coming"] = len(upcoming.ahead(con, 7, now=end))
    except Exception:  # an older database without the coming-up tables
        pass
    for k in got["kinds"]:
        k["lines"] = [highlights.line(k, it) for it in k["items"]]
    return {"kinds": got["kinds"], "counts": got["counts"], "home": got["home"], "card": card}


def save(con, body: dict) -> None:
    con.execute("INSERT OR REPLACE INTO reports(week, made_at, body) VALUES (?,?,?)",
                (body["week"], body["made_at"], json.dumps(body, ensure_ascii=False)))


def load(con, week: str) -> dict | None:
    r = con.execute("SELECT body FROM reports WHERE week=?", (week,)).fetchone()
    return json.loads(r[0]) if r else None


def weeks(con) -> list[dict]:
    out = []
    for r in con.execute("SELECT week, made_at, body FROM reports ORDER BY week DESC"):
        b = json.loads(r["body"])
        out.append({"week": r["week"], "made_at": r["made_at"], "from": b.get("from"), "to": b.get("to"),
                    "stories": (b.get("totals") or {}).get("stories"), "ai": bool(b.get("ai"))})
    return out


def run(con, s: dict, now: datetime | None = None) -> int:
    """Write up last week once it is over (and any missed week since articles began). Returns weeks written."""
    if not s.get("report_on", True):
        return 0
    now = now or datetime.now(timezone.utc)
    first = con.execute("SELECT MIN(seen_at) FROM articles").fetchone()[0]
    if not first:
        return 0
    start = week_start(datetime.fromisoformat(first))
    this = week_start(now)
    done = 0
    while start < this:
        if not con.execute("SELECT 1 FROM reports WHERE week=?", (label(start),)).fetchone():
            save(con, build(con, start, now))
            done += 1
        start = (start + timedelta(days=8)).replace(hour=0)  # past a clock change, then back to Monday
        start = week_start(start)
    return done


# ---------------------------------------------------------------------------------------------- AI write-up
SYSTEM = ("You write a short weekly news briefing for one reader, from a list of the week's biggest stories, the "
          "storylines that grew or went quiet, and what is coming next. Use only what the list says. Plain English, "
          "no hype, no opinions of your own, no claims not in the list. Answer in JSON: "
          '{"overview": "4 to 6 sentences on the week as a whole", '
          '"points": ["up to 6 one-line points, most important first"], '
          '"watch": ["up to 4 things to watch next week, from the list"]}')


def prompt(body: dict) -> str:
    lines = [f"Week {body['from']} to {body['to']}: {body['totals']['articles']} articles from "
             f"{body['totals']['outlets']} outlets in {body['totals']['languages']} languages."]
    lines.append("Biggest stories (outlets, languages, countries; what happened):")
    for t in body["top"][:12]:
        what = "; ".join(t.get("happened") or [])
        lines.append(f"- {t['title']} ({t['outlets']} outlets, {t['languages']} languages, {', '.join(t['countries'][:5])})"
                     + (f": {what}" if what else ""))
    if body["rising"]:
        lines.append("Grew fast from small: " + "; ".join(f"{r['title']} ({r['last_week']} to {r['this_week']} articles)"
                                                         for r in body["rising"][:5]))
    if body["quiet"]:
        lines.append("Went quiet: " + "; ".join(r["title"] for r in body["quiet"][:5]))
    for k in ((body.get("found") or {}).get("kinds") or []):
        lines.append(f"{k['name']} (found by Newsdesk's own checks): " + "; ".join(k.get("lines") or []))
    if body["ahead"]:
        lines.append("Coming up: " + "; ".join(f"{r['day']}: {r['summary']}" for r in body["ahead"][:8]))
    return "\n".join(lines)


def parse_ai(text: str) -> dict | None:
    try:
        d = json.loads(text)
    except ValueError:
        return None
    if not isinstance(d, dict) or not isinstance(d.get("overview"), str) or not d["overview"].strip():
        return None
    lst = lambda v, n: [str(x).strip()[:300] for x in (v if isinstance(v, list) else []) if str(x).strip()][:n]
    return {"overview": d["overview"].strip()[:2000], "points": lst(d.get("points"), 6), "watch": lst(d.get("watch"), 4)}


def run_ai(con, s: dict, client=None) -> int:
    """Add the local model's write-up to finished weeks that have none (newest first, one per run)."""
    if not s.get("report_on", True) or not s.get("report_ai", True) or gpu.paused():
        return 0
    row = None
    for r in con.execute("SELECT week, body FROM reports ORDER BY week DESC LIMIT 8"):
        b = json.loads(r["body"])
        if not b.get("ai") and b.get("top") and not b.get("ai_failed"):
            row = b
            break
    if row is None:
        return 0
    import httpx

    url = s.get("ollama_url", "http://127.0.0.1:11434").rstrip("/")
    own = client is None
    client = client or httpx.Client()
    try:
        model = translate.pick_model(client, url, s.get("report_model", "") or s.get("events_model", "")
                                     or s.get("translate_model", ""))
        if not model:
            return 0
        try:
            with gpu.GUARD.using(client, model, "chat", url):
                text = translate.chat_json(client, url, model, SYSTEM, prompt(row), ctx=translate.CTX,
                                           think=translate.think_setting(s, "report_think", False))
        except gpu.Paused:
            return 0
        except Exception as exc:
            log.warning("Weekly write-up stopped: %s", exc)
            return 0
        got = parse_ai(text)
        if got is None:
            row["ai_failed"] = f"{model}: answer could not be read"
        else:
            row["ai"] = {**got, "model": model, "version": AI_VERSION,
                         "made_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        save(con, row)
        return 1
    finally:
        if own:
            client.close()


def short(body: dict | None, base: str = "") -> dict | None:
    """The short version for summary.json (worldmodel's Week digest)."""
    if not body:
        return None
    return {"week": body["week"], "from": body["from"], "to": body["to"], "made_at": body["made_at"],
            "totals": body["totals"],
            "top": [{"id": t["id"], "title": t["title"], "outlets": t["outlets"], "countries": t["countries"],
                     "link": f"{base}/story/{t['id']}"} for t in body["top"][:8]],
            "rising": [{"id": r["id"], "title": r["title"], "this_week": r["this_week"], "last_week": r["last_week"]}
                       for r in body["rising"][:5]],
            "quiet": [{"id": r["id"], "title": r["title"]} for r in body["quiet"][:5]],
            "found": [{"kind": k["kind"], "name": k["name"], "count": k["count"], "lines": k.get("lines") or []}
                      for k in ((body.get("found") or {}).get("kinds") or [])],
            "ai": ({"overview": body["ai"]["overview"], "points": body["ai"]["points"], "model": body["ai"]["model"]}
                   if body.get("ai") else None),
            "link": f"{base}/week/{body['week']}"}
