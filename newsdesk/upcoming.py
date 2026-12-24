"""Coming up, did it happen, and alerts on watched storylines.

Coming up. The events call (events.py) also pulls out what the articles say is due: scheduled days (votes,
summits, trials), deadlines, expiries, threats ("will close the port within two weeks") and predictions
("analysts expect a rate cut in the first quarter"), only when there is a date or a clear "within N days".
Items are kept per story with who says them and which outlets carry them; the same item said in several
stories of a storyline shows once, with the days as a range when outlets give different days.

After the date. A day after an item's date the local model reads the newest headlines of its storyline (or
story) from after the date and says whether it happened, did not, was put off, or is unclear. Items with no
news at all for CHECK_GIVE_UP_DAYS after the date are closed as "no news". Each outlet gets a record for the
threats and predictions it carried.

Alerts. For watched and pilot storylines: a day far above its usual size (JUMP_TIMES the median of the 14 days
before, at least JUMP_LEAST articles), news turning much worse (share of bad news in 7 days WORSE_POINTS above
the 30 days before), and an item due within DUE_HOURS. Shown on the Desk and Coming up pages and sent to
worldmodel in the summary's alerts list.
"""

from __future__ import annotations

import json
import logging
import re
import statistics
from datetime import date, datetime, timedelta, timezone

from newsdesk import gpu, translate

log = logging.getLogger("newsdesk.upcoming")
CHECK_VERSION = 1
CHECK_GIVE_UP_DAYS = 14
CHECK_HEADLINES = 20
RESULTS = ("happened", "did_not_happen", "postponed", "unclear")
KIND_GROUPS = {"scheduled": ("scheduled", "expiry"), "threats": ("threat", "deadline"), "predictions": ("prediction",)}
JUMP_TIMES = 3.0
JUMP_LEAST = 10
WORSE_POINTS = 25
WORSE_LEAST = 20
DUE_HOURS = 48
ALERT_DAYS = 3                   # alerts shown and sent for this many days


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


# ------------------------------------------------------------------------------------------- saving (from events.save)

def save(con, sid: int, arts: list[dict], ahead: list[dict], by: str, stamp: str) -> int:
    """Replace a story's open items with a new read (items already checked are kept)."""
    line = con.execute("SELECT storyline_id FROM storyline_stories WHERE story_id=?", (sid,)).fetchone()
    con.execute("DELETE FROM upcoming WHERE story_id=? AND status='open' AND made_by IS NOT NULL", (sid,))
    n = 0
    for a in ahead:
        ids = [arts[k]["id"] for k in a["items"]]
        outs = sorted({arts[k]["outlet_id"] for k in a["items"] if arts[k].get("outlet_id")})
        con.execute("INSERT INTO upcoming(storyline_id, story_id, day, what, article_id, kind, approx, by_who, articles, outlets, "
                    "made_by, made_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (line[0] if line else None, sid, a["day"], a["what"], ids[0] if ids else None, a["kind"], int(a["approx"]),
                     a["by"], json.dumps(ids), json.dumps(outs), by, stamp))
        n += 1
    return n


# ------------------------------------------------------------------------------------------- reading

WORD = re.compile(r"[^\W\d_]{4,}", re.UNICODE)


def _words(t: str) -> set[str]:
    return {w.lower() for w in WORD.findall(t or "")}


def _same(a: dict, b: dict) -> bool:
    """Two items are the same thing: same storyline (or story) and kind, within a week, half their words shared."""
    if (a["storyline_id"] or -a["story_id"]) != (b["storyline_id"] or -b["story_id"]) or a["kind"] != b["kind"]:
        return False
    if abs((date.fromisoformat(a["day"]) - date.fromisoformat(b["day"])).days) > 7:
        return False
    wa, wb = _words(a["what"]), _words(b["what"])
    return bool(wa and wb) and len(wa & wb) / min(len(wa), len(wb)) >= 0.5


def merged(rows: list[dict]) -> list[dict]:
    """Items said in several stories shown once: outlets added up, days kept as a range."""
    out: list[dict] = []
    for r in rows:
        r["outlets"] = json.loads(r["outlets"] or "[]") if not isinstance(r["outlets"], list) else r["outlets"]
        for m in out:
            if _same(m, r):
                m["outlets"] = sorted(set(m["outlets"]) | set(r["outlets"]))
                m["day_from"], m["day_to"] = min(m["day_from"], r["day"]), max(m["day_to"], r["day"])
                m["ids"].append(r["id"])
                break
        else:
            out.append({**r, "day_from": r["day"], "day_to": r["day"], "ids": [r["id"]]})
    return out


def ahead(con, days: int = 30, group: str = "", now: datetime | None = None, storyline: int = 0) -> list[dict]:
    """Open items due from today on, soonest first, merged."""
    today = (now or _now()).date()
    kinds = KIND_GROUPS.get(group)
    q = ("SELECT u.*, l.title line_title, st.title story_title FROM upcoming u LEFT JOIN storylines l ON l.id=u.storyline_id "
         "LEFT JOIN stories st ON st.id=u.story_id WHERE u.status='open' AND u.day>=? AND u.day<=?")
    args: list = [today.isoformat(), (today + timedelta(days=days)).isoformat()]
    if kinds:
        q += f" AND u.kind IN ({','.join('?' * len(kinds))})"
        args += list(kinds)
    if storyline:
        q += " AND u.storyline_id=?"
        args.append(storyline)
    rows = [dict(r) for r in con.execute(q + " ORDER BY u.day, u.id", args)]
    return merged(rows)


def settled(con, days: int = 60, limit: int = 100, storyline: int = 0) -> list[dict]:
    since = (_now() - timedelta(days=days)).date().isoformat()
    q = ("SELECT u.*, l.title line_title FROM upcoming u LEFT JOIN storylines l ON l.id=u.storyline_id "
         "WHERE u.status<>'open' AND u.day>=?" + (" AND u.storyline_id=?" if storyline else "") + " ORDER BY u.day DESC LIMIT ?")
    rows = [dict(r) for r in con.execute(q, (since, storyline, limit) if storyline else (since, limit))]
    return merged(rows)


def track_record(con, least: int = 3) -> list[dict]:
    """Per outlet: threats and predictions it carried that have been checked, and how many happened."""
    per: dict[str, dict] = {}
    for r in con.execute("SELECT outlets, status FROM upcoming WHERE kind IN ('threat','prediction') "
                         "AND status IN ('happened','did_not_happen','postponed')"):
        for o in json.loads(r["outlets"] or "[]"):
            d = per.setdefault(o, {"outlet": o, "checked": 0, "happened": 0})
            d["checked"] += 1
            d["happened"] += r["status"] == "happened"
    names = {r[0]: r[1] for r in con.execute("SELECT id, name FROM outlets")}
    out = [{**d, "name": names.get(d["outlet"], d["outlet"]), "share": round(100 * d["happened"] / d["checked"])}
           for d in per.values() if d["checked"] >= least]
    return sorted(out, key=lambda d: (-d["checked"], -d["share"]))


# ------------------------------------------------------------------------------------------- did it happen

CHECK_SYSTEM = """You check whether something that was expected in the news happened. You get the expected item (what, the day it was due, who said it) and numbered headlines published on or after that day (outlet, date, headline), mostly in English.

Return JSON only: {"result": "<one of: happened, did_not_happen, postponed, unclear>", "why": "<one line in English, what the headlines say>", "items": [<headline numbers that show it>]}

Rules:
- Only what the headlines say. Use "unclear" when they do not say whether it happened.
- "postponed": it was put off to a later day or the deadline was extended.
- A threat or prediction "did_not_happen" only when the headlines show the day passed without it, or show the opposite."""


def due_checks(con, now: datetime, limit: int) -> list:
    """Open items whose day (and a day after) has passed."""
    return con.execute("SELECT * FROM upcoming WHERE status='open' AND day<? ORDER BY day DESC LIMIT ?",
                       ((now - timedelta(days=1)).date().isoformat(), limit)).fetchall()


def after_headlines(con, item, n: int = CHECK_HEADLINES) -> list[dict]:
    """English headlines from the item's day on: its storyline's, else its story's (newest first)."""
    if item["storyline_id"]:
        scope, arg = "sa.story_id IN (SELECT story_id FROM storyline_stories WHERE storyline_id=?)", item["storyline_id"]
    else:
        scope, arg = "sa.story_id=?", item["story_id"]
    rows = con.execute(
        f"SELECT a.id, a.headline, a.language, substr(COALESCE(a.published_at, a.seen_at),1,10) day, o.name outlet, "
        f"(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1) en "
        f"FROM story_articles sa JOIN articles a ON a.id=sa.article_id JOIN sources s ON s.id=a.source_id "
        f"LEFT JOIN outlets o ON o.id=s.outlet_id WHERE {scope} AND a.wire_of IS NULL AND a.seen_at>=? "
        f"GROUP BY a.id ORDER BY a.seen_at DESC LIMIT ?", (arg, item["day"], n)).fetchall()
    return [{"id": r["id"], "outlet": r["outlet"] or "?", "date": r["day"],
             "h": r["en"] or r["headline"]} for r in rows if r["en"] or (r["language"] or "en") == "en"]


def parse_check(text: str, n: int) -> dict | None:
    try:
        d = json.loads(text)
    except ValueError:
        return None
    if not isinstance(d, dict) or d.get("result") not in RESULTS:
        return None
    items = [int(i) for i in d.get("items") or [] if isinstance(i, (int, float)) and 0 <= int(i) < n]
    return {"result": d["result"], "why": str(d.get("why") or "")[:240], "items": items}


def check(con, s: dict, client=None, now: datetime | None = None) -> int:
    """Check items whose day has passed (heavy step: uses the local model). Returns items settled."""
    if not s.get("upcoming_check_on", True) or gpu.paused():
        return 0
    now = now or _now()
    import httpx
    url = s.get("ollama_url", "http://127.0.0.1:11434").rstrip("/")
    own = client is None
    client = client or httpx.Client()
    done = 0
    try:
        items = due_checks(con, now, int(s.get("upcoming_checks_per_run", 20)))
        model = None
        for it in items:
            heads = after_headlines(con, it)
            if not heads:
                if date.fromisoformat(it["day"]) + timedelta(days=CHECK_GIVE_UP_DAYS) < now.date():
                    with con:
                        con.execute("UPDATE upcoming SET status='no_news', checked_at=?, checked_by='rule' WHERE id=?",
                                    (_iso(now), it["id"]))
                    done += 1
                continue
            model = model or translate.pick_model(client, url, s.get("events_model", "") or s.get("translate_model", ""))
            if not model:
                log.info("No local model for checking what happened (is Ollama running?)")
                break
            user = json.dumps({"expected": {"what": it["what"], "kind": it["kind"], "due": it["day"], "by": it["by_who"]},
                               "headlines": [{"i": k, **{x: h[x] for x in ("outlet", "date", "h")}} for k, h in enumerate(heads)]},
                              ensure_ascii=False)
            try:
                with gpu.GUARD.using(client, model, "chat", url):
                    got = parse_check(translate.chat_json(client, url, model, CHECK_SYSTEM, user, think=False), len(heads))
            except gpu.Paused:
                break
            except Exception as exc:
                log.warning("Checking what happened stopped: %s", exc)
                break
            if not got or (got["result"] == "unclear"
                           and date.fromisoformat(it["day"]) + timedelta(days=CHECK_GIVE_UP_DAYS) >= now.date()):
                with con:                  # not clear yet: asked again on a later run, with newer headlines
                    con.execute("UPDATE upcoming SET checked_at=? WHERE id=?", (_iso(now), it["id"]))
                continue
            with con:
                con.execute("UPDATE upcoming SET status=?, outcome=?, outcome_articles=?, checked_by=?, checked_at=? WHERE id=?",
                            (got["result"], got["why"], json.dumps([heads[k]["id"] for k in got["items"]]),
                             f"ollama:{model}:check-v{CHECK_VERSION}", _iso(now), it["id"]))
            done += 1
    finally:
        if own:
            client.close()
    return done


# ------------------------------------------------------------------------------------------- alerts

def _day(d: str) -> str:
    """2026-12-26 as 26 Dec 2026."""
    x = date.fromisoformat(d[:10])
    return f"{x.day} {x:%b %Y}"


def find_alerts(con, now: datetime | None = None) -> list[dict]:
    """Alerts due now for watched and pilot storylines (not saved)."""
    now = now or _now()
    out = []
    lines = con.execute("SELECT id, title FROM storylines WHERE watched=1 OR pilot=1").fetchall()
    day = now.date().isoformat()
    for l in lines:
        per = {r[0]: r[1] for r in con.execute(
            "SELECT CAST((julianday(?) - julianday(a.seen_at)) AS INTEGER) k, COUNT(DISTINCT a.id) FROM storyline_stories ls "
            "JOIN story_articles sa ON sa.story_id=ls.story_id JOIN articles a ON a.id=sa.article_id "
            "WHERE ls.storyline_id=? AND a.seen_at>=? AND a.wire_of IS NULL GROUP BY k", (_iso(now), l["id"], _iso(now - timedelta(days=15))))}
        today = per.get(0, 0)
        usual = statistics.median([per.get(k, 0) for k in range(1, 15)])
        if today >= JUMP_LEAST and today >= JUMP_TIMES * max(usual, 1):
            out.append({"storyline_id": l["id"], "title": l["title"], "kind": "jump", "day": day,
                        "what": f"about {today / max(usual, 1):.0f} times as many articles as on a usual day ({today} in the last 24 hours)"})
        tones = con.execute(
            "SELECT a.seen_at>=? recent, (SELECT x.tone FROM article_slants x WHERE x.article_id=a.id AND x.tone IS NOT NULL "
            "ORDER BY x.made_at DESC LIMIT 1) t FROM storyline_stories ls JOIN story_articles sa ON sa.story_id=ls.story_id "
            "JOIN articles a ON a.id=sa.article_id WHERE ls.storyline_id=? AND a.seen_at>=? AND a.wire_of IS NULL GROUP BY a.id",
            (_iso(now - timedelta(days=7)), l["id"], _iso(now - timedelta(days=37)))).fetchall()
        new = [r["t"] for r in tones if r["recent"] and r["t"] is not None]
        old = [r["t"] for r in tones if not r["recent"] and r["t"] is not None]
        if len(new) >= WORSE_LEAST and len(old) >= WORSE_LEAST:
            a, b = 100 * sum(v <= -1 for v in old) / len(old), 100 * sum(v <= -1 for v in new) / len(new)
            if b - a >= WORSE_POINTS:
                out.append({"storyline_id": l["id"], "title": l["title"], "kind": "worse", "day": day,
                            "what": f"the news has turned worse: {b:.0f}% of this week's articles are bad news, up from {a:.0f}% before"})
        for u in con.execute("SELECT id, day, what FROM upcoming WHERE storyline_id=? AND status='open' AND day>=? AND day<=?",
                             (l["id"], day, (now + timedelta(hours=DUE_HOURS)).date().isoformat())):
            out.append({"storyline_id": l["id"], "title": l["title"], "kind": "due", "day": day, "ref": u["id"],
                        "what": f"{u['what']}, expected {_day(u['day'])}"})
    return out


def run_alerts(con, s: dict, now: datetime | None = None) -> int:
    """Save new alerts (one of a kind per storyline per day). Returns alerts added."""
    if not s.get("alerts_on", True):
        return 0
    now = now or _now()
    n = 0
    with con:
        for a in find_alerts(con, now):
            cur = con.execute("INSERT OR IGNORE INTO alerts(storyline_id, kind, day, what, at, ref) VALUES (?,?,?,?,?,?)",
                              (a["storyline_id"], a["kind"], a["day"], a["what"], _iso(now), a.get("ref")))
            n += cur.rowcount
    return n


def recent_alerts(con, days: int = ALERT_DAYS, base: str = "") -> list[dict]:
    since = _iso(_now() - timedelta(days=days))
    return [{**dict(r), "title": translate.english_title(con, r["title"], storyline_id=r["storyline_id"]),
             "link": f"{base}/storyline/{r['storyline_id']}"} for r in con.execute(
        "SELECT a.id, a.storyline_id, l.title, a.kind, a.what, a.at FROM alerts a JOIN storylines l ON l.id=a.storyline_id "
        "WHERE a.at>=? ORDER BY a.at DESC LIMIT 50", (since,))]


def for_summary(con, base: str) -> list[dict]:
    """Next 30 days, for worldmodel's calendar (with the countries of the story each item came from)."""
    rows = ahead(con, 30)[:100]
    ids = sorted({r["story_id"] for r in rows if r.get("story_id")})
    cs = {}
    if ids:
        cs = {r[0]: [c for c in (r[1] or "").split(",") if c] for r in con.execute(
            f"SELECT id, countries FROM stories WHERE id IN ({','.join('?' * len(ids))})", ids)}
    return [{"day": r["day_from"], "countries": cs.get(r["story_id"], []), "day_to": r["day_to"], "what": r["what"], "kind": r["kind"], "approx": bool(r["approx"]),
             "by": r["by_who"], "outlets": len(r["outlets"]), "storyline": r["storyline_id"], "story": r["story_id"],
             "link": f"{base}/story/{r['story_id']}"} for r in rows]
