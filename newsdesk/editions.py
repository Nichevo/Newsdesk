"""News for the Reader: the worker step news_now decides when the news is worth sending, makes an edition, and keeps a log.

The Reader (a separate app, private to the user) has a helper on this PC that asks GET /api/v1/now every 15 minutes and passes
the page on only when there is a new edition. This step uses no model. Each run it checks the rules below, makes an edition when
one is due, and notes the time it looked (state/news_now.json).

Regular editions, at news_now_times (PC time, 7:00, 12:30 and 17:30 to start with):
- the first of the day (morning) is always made, also when the PC comes on late that day;
- the others only when news_now_changed (3) of the top 10 stories were not in the last edition's top 10, and not when an extra
  edition came in the news_now_gap_minutes (45) before; more than LATE_HOURS late (the PC was off) they are skipped.

Extra editions, between them:
- big: a story reaches news_now_outlets (25) outlets within a day of its start (push._big);
- surge: a running story has that many outlets in 6 hours, at least twice its busiest 6 hours of the 2 days before (push._surges);
- home: a story under a day old carried by news_now_home_outlets (3) outlets of the home country (highlights_home);
- jump: a storyline the user watches has a jump alert (as for phone alerts);
- for_you: a story under a day old with 10 or more outlets and a For you match of news_now_match (0.9) or more. Only when
  news_now_for_you is on: For you reasons name stories that were opened, which otherwise never leave this PC.
One owner family counts once. Stories with no topic (sport, show business) never trigger one. The same story triggers once (a surge
again after 2 days), a storyline at most once a day. Stories are compared by their first article, so a rebuild of the stories
(which gives them new numbers) does not look like news. An extra waits news_now_gap_minutes after the edition before it; none in
the quiet hours (news_now_quiet_from to news_now_quiet_to: the morning edition covers the night); at most news_now_per_day
editions a day, counting the regular ones still to come.

news_now_mode: off (nothing is made), trial (every decision is made and logged, and the call always answers send: false) or on.
The newest edition keeps its whole page (editions.page), so the call only reads it back.
"""

from __future__ import annotations

import json
import logging
import math
import statistics
from datetime import date, datetime, timedelta, timezone

from newsdesk import config, push, safe, score, themes, translate

log = logging.getLogger("newsdesk.editions")
MODES = ("off", "trial", "on")
LATE_HOURS = 4              # a regular edition more than this late (the PC was off) is skipped; the morning one never is
TOP_N, TOP_COMPARE, HOME_N, FOR_YOU_N = 15, 10, 5, 8
HELD_UNTRANSLATED = 25      # a story whose headline is not in English yet waits, unless this many outlets carry it
FOR_YOU_OUTLETS = 10
REASON_MAX = 60
NEW_HOURS = 6               # mark "new": first seen within this time
GROW_OUTLETS, GROW_TIMES = 5, 2   # mark "growing": this many new outlets in 6 hours, at least twice the 6 hours before
FLAG_LEAST = 5              # rated articles needed for a flag
COMING_OUTLETS = 4
MOOD_LEAST, MOOD_DAYS, MOOD_SAME = 50, 7, 5
LINE_DAYS = 14
EXTRA_KINDS = ("big", "surge", "home", "jump", "for_you")
WORDS = {"morning": "Morning edition", "midday": "Midday edition", "evening": "Evening edition", "big": "Big story",
         "surge": "Growing fast", "home": "News at home", "jump": "A storyline you watch", "for_you": "For you"}
BASE = f"http://127.0.0.1:{config.API_PORT}"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def _t(s: str) -> datetime:
    t = datetime.fromisoformat(s)
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def mode(s: dict) -> str:
    m = str(s.get("news_now_mode") or "off").lower()
    return m if m in MODES else "off"


def _state_file():
    return config.path("state", "news_now.json")


def checked_at() -> str | None:
    try:
        return json.loads(_state_file().read_text(encoding="utf-8")).get("checked_at")
    except (OSError, ValueError, AttributeError):
        return None


def _looked(now: datetime) -> None:
    p = _state_file()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"checked_at": _iso(now)}), encoding="utf-8")
    tmp.replace(p)


def reason(lead: str, title: str = "") -> str:
    """At most REASON_MAX characters, ready to show after the time: "Growing fast: port strike"."""
    text = f"{lead}: {title}" if title else lead
    return text if len(text) <= REASON_MAX else text[:REASON_MAX - 1].rstrip(" ,;:") + "…"


# ---------------------------------------------------------------------------------------------- times

def times(s: dict) -> list[tuple[int, int]]:
    """The regular editions as (hour, minute), in order. Bad entries are skipped."""
    out = []
    for x in s.get("news_now_times") or []:
        try:
            h, _, m = str(x).strip().partition(":")
            h, m = int(h), int(m or 0)
            if 0 <= h < 24 and 0 <= m < 60:
                out.append((h, m))
        except ValueError:
            continue
    return sorted(set(out))


def slot_kind(i: int, n: int) -> str:
    return "morning" if i == 0 else ("evening" if i == n - 1 else "midday")


def local_at(day: date, h: int, m: int) -> datetime:
    """That time on that day in the PC's time zone (daylight saving included), as UTC."""
    return datetime(day.year, day.month, day.day, h, m).astimezone().astimezone(timezone.utc)


def quiet(s: dict, t: datetime) -> bool:
    a, b = int(s.get("news_now_quiet_from", 22)), int(s.get("news_now_quiet_to", 7))
    h = t.astimezone().hour
    return a != b and ((a <= h < b) if a < b else (h >= a or h < b))


# ---------------------------------------------------------------------------------------------- stories compared by their first article

def key(con, sid: int | None) -> int | None:
    """A story's first article: it stays the same when the stories are made again with new numbers."""
    if not sid:
        return None
    r = con.execute("SELECT MIN(article_id) FROM story_articles WHERE story_id=?", (sid,)).fetchone()
    return r[0] if r and r[0] is not None else None


def top_ids(con, now: datetime, n: int = TOP_COMPARE) -> list[int]:
    return [r[0] for r in con.execute(
        "SELECT id FROM stories WHERE status<>'merged' AND outlets>=2 AND last_seen>=? ORDER BY COALESCE(score,0) DESC, last_seen DESC LIMIT ?",
        (_iso(now - timedelta(days=1)), n))]


def _has_topic(themes_text: str | None) -> bool:
    return any(t in themes.NAMES for t in (themes_text or "").split(","))


FAMILIES = ("SELECT MIN(a.seen_at) t FROM story_articles sa JOIN articles a ON a.id=sa.article_id JOIN sources src ON src.id=a.source_id "
            "JOIN outlets o ON o.id=src.outlet_id WHERE sa.story_id=? {extra} GROUP BY COALESCE(o.family, o.id) ORDER BY t")


def nth_outlet_at(con, sid: int, n: int, country: str = "") -> str | None:
    """When the n-th outlet family (of one country, if given) first carried the story."""
    rows = con.execute(FAMILIES.format(extra="AND o.country=?" if country else ""), (sid, country) if country else (sid,)).fetchall()
    return rows[n - 1]["t"] if len(rows) >= n else None


# ---------------------------------------------------------------------------------------------- what can trigger an extra

def moments(con, s: dict, since: datetime, now: datetime, for_you: bool | None = None) -> list[dict]:
    """Everything that could make an extra edition since a time, oldest first, before the limits."""
    need = int(s.get("news_now_outlets", 25))
    out = [m for m in push.moments(con, s, since, now, need=need)]
    home = (s.get("highlights_home") or "NZL").upper()[:3]
    least = int(s.get("news_now_home_outlets", 3))
    day_ago = _iso(now - timedelta(hours=24))
    for r in con.execute(
            "SELECT sa.story_id, st.title, st.themes, COUNT(DISTINCT COALESCE(o.family, o.id)) n FROM story_articles sa "
            "JOIN stories st ON st.id=sa.story_id JOIN articles a ON a.id=sa.article_id JOIN sources src ON src.id=a.source_id "
            "JOIN outlets o ON o.id=src.outlet_id WHERE st.status<>'merged' AND st.last_seen>=? AND st.first_seen>=? AND o.country=? AND a.seen_at<=? "
            "GROUP BY sa.story_id HAVING n>=?", (day_ago, day_ago, home, _iso(now), least)).fetchall():
        if not _has_topic(r["themes"]):
            continue
        at = nth_outlet_at(con, r["story_id"], least, home)
        if at and _iso(since) <= at <= _iso(now):
            out.append({"kind": "home", "at": at, "story_id": r["story_id"], "storyline_id": _line_of(con, r["story_id"]),
                        "title": translate.english_title(con, r["title"], story_id=r["story_id"]),
                        "why": f"{r['n']} outlets in {home} carry it"})
    if for_you if for_you is not None else s.get("news_now_for_you"):
        from newsdesk import interests
        match = float(s.get("news_now_match", 0.9))
        for d in interests.for_you(con, s, now, limit=50):
            st = con.execute("SELECT first_seen, themes FROM stories WHERE id=?", (d["id"],)).fetchone()
            if not st or d["match"] < match or (d["outlets"] or 0) < FOR_YOU_OUTLETS or st["first_seen"] < day_ago or not _has_topic(st["themes"]):
                continue
            at = nth_outlet_at(con, d["id"], FOR_YOU_OUTLETS)
            if at and _iso(since) <= at <= _iso(now):
                out.append({"kind": "for_you", "at": at, "story_id": d["id"], "storyline_id": _line_of(con, d["id"]),
                            "title": d["title"], "why": "; ".join(d["because"])})
    for m in out:
        m["key"] = key(con, m["story_id"])
    return sorted(out, key=lambda m: (m["at"], m["kind"] == "jump"))


def _line_of(con, sid: int) -> int | None:
    r = con.execute("SELECT storyline_id FROM storyline_stories WHERE story_id=? LIMIT 1", (sid,)).fetchone()
    return r[0] if r else None


def blocked(m: dict, before: list[dict], at: datetime) -> bool:
    """Said already: the same story (by its first article; a surge again after 2 days), or its storyline within a day."""
    for p in before:
        if p.get("kind") not in EXTRA_KINDS:
            continue
        ago = at - _t(p["at"])
        if m.get("key") and p.get("story_key") == m["key"] and (m["kind"] != "surge" or ago < timedelta(hours=push.SURGE_BACK)):
            return True
        if m.get("storyline_id") and p.get("storyline_id") == m["storyline_id"] and ago < timedelta(days=1):
            return True
    return False


def extra_reason(m: dict) -> str:
    if m["kind"] == "jump":
        line = m["why"].removeprefix("You watch ").split(":")[0]
        return reason(f"{line} jumps") if len(line) < REASON_MAX - 6 else reason(WORDS["jump"], line)
    return reason(WORDS[m["kind"]], m["title"])


# ---------------------------------------------------------------------------------------------- the step

def _rows(con, m: str, since: datetime) -> list[dict]:
    return [dict(r) for r in con.execute(
        "SELECT id, at, day, kind, slot, reason, story_id, story_key, storyline_id, mode, made, held FROM editions WHERE mode=? AND at>=? ORDER BY id",
        (m, _iso(since)))]


def last_made(con, m: str) -> dict | None:
    r = con.execute("SELECT id, at, kind, reason, top_keys FROM editions WHERE mode=? AND made=1 ORDER BY id DESC LIMIT 1", (m,)).fetchone()
    return dict(r) if r else None


def _log(con, now: datetime, m: str, kind: str, why: str, story_id=None, storyline_id=None, slot=None, held: str | None = None,
         top: list[int] | None = None, page: dict | None = None) -> int:
    with con:
        if page is not None:
            con.execute("UPDATE editions SET page=NULL WHERE page IS NOT NULL")         # only the newest keeps its page
        return con.execute(
            "INSERT INTO editions(at, day, kind, slot, reason, story_id, story_key, storyline_id, mode, made, held, top_keys, page) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (_iso(now), now.astimezone().date().isoformat(), kind, slot, why[:200], story_id, key(con, story_id), storyline_id, m,
             int(held is None), held, json.dumps(top) if top is not None else None,
             json.dumps(page, ensure_ascii=False, separators=(",", ":")) if page is not None else None)).lastrowid


def _make(con, s: dict, now: datetime, m: str, kind: str, why: str, story_id=None, storyline_id=None, slot=None) -> int:
    page = build_page(con, s, now)
    top = [key(con, i) for i in top_ids(con, now)]
    return _log(con, now, m, kind, why, story_id, storyline_id, slot, top=[k for k in top if k], page=page)


def run(con, s: dict, now: datetime | None = None) -> int:
    """Decide, make an edition if one is due, note the time. Returns editions made (0 or 1, at most 2 when the PC comes on)."""
    now = now or _now()
    m = mode(s)
    if m == "off":
        _looked(now)
        return 0
    local = now.astimezone()
    today = local.date()
    rows = _rows(con, m, now - timedelta(days=3))
    made_today = sum(1 for r in rows if r["made"] and r["day"] == today.isoformat())
    per_day = int(s.get("news_now_per_day", 8))
    gap = timedelta(minutes=float(s.get("news_now_gap_minutes", 45)))
    ts = times(s)
    slots = [(i, h, mi, local_at(today, h, mi)) for i, (h, mi) in enumerate(ts)]
    n = 0

    # regular editions
    done_slots = {r["slot"] for r in rows if r["slot"]}
    for i, h, mi, at in slots:
        slot = f"{today.isoformat()} {h:02d}:{mi:02d}"
        if now < at or slot in done_slots:
            continue
        kind = slot_kind(i, len(ts))
        held = None
        if made_today >= per_day:
            held = f"{per_day} editions today already"
        elif kind != "morning" and now - at > timedelta(hours=LATE_HOURS):
            held = f"the PC was off at {h}:{mi:02d}"
        elif kind != "morning":
            extra = next((r for r in reversed(rows) if r["made"] and r["kind"] in EXTRA_KINDS and _t(r["at"]) >= at - gap), None)
            last = last_made(con, m)
            if extra:
                held = f"an extra edition came at {_t(extra['at']).astimezone():%H:%M}"
            elif last:
                before = set(json.loads(last["top_keys"] or "[]"))
                new = sum(1 for k in (key(con, x) for x in top_ids(con, now)) if k and k not in before)
                need = int(s.get("news_now_changed", 3))
                if new < need:
                    held = f"only {new} of the top {TOP_COMPARE} {'is' if new == 1 else 'are'} new since the last edition"
        if held:
            _log(con, now, m, kind, reason(WORDS[kind]), slot=slot, held=held)
        else:
            top = top_ids(con, now, 1)
            title = translate.english_title(con, con.execute("SELECT title FROM stories WHERE id=?", top).fetchone()[0], story_id=top[0]) if top else ""
            _make(con, s, now, m, kind, reason(WORDS[kind], title), story_id=top[0] if top else None, slot=slot)
            made_today += 1
            n += 1
        rows = _rows(con, m, now - timedelta(days=3))

    # an extra edition
    if not quiet(s, now):
        last = last_made(con, m)
        since = max(_t(last["at"]) if last else now - timedelta(hours=1), now - timedelta(hours=24))
        to_come = sum(1 for i, h, mi, at in slots if at > now)
        for mo in moments(con, s, since, now):
            if blocked(mo, rows, now):
                continue
            if last and now - _t(last["at"]) < gap:
                break                                                  # waits for the gap after the edition before it
            if made_today + 1 + to_come > per_day:
                _log(con, now, m, mo["kind"], extra_reason(mo), mo["story_id"], mo["storyline_id"],
                     held=f"{per_day} a day, keeping room for the {to_come} regular edition{'' if to_come == 1 else 's'} still to come"
                     if to_come else f"{per_day} editions today already")
                rows = _rows(con, m, now - timedelta(days=3))
                continue
            _make(con, s, now, m, mo["kind"], extra_reason(mo), mo["story_id"], mo["storyline_id"])
            n += 1
            break
    _looked(now)
    return n


# ---------------------------------------------------------------------------------------------- the page

def build_page(con, s: dict, now: datetime | None = None, base: str = BASE) -> dict:
    """The whole page: top stories, home, For you (only when allowed), the alert, mood, topics, storylines, searches, finds, dates.
    A part that cannot be worked out is empty (or null); it never stops the rest."""
    now = now or _now()
    home = (s.get("highlights_home") or "NZL").upper()[:3]
    seen: set[int] = set()
    page: dict = {"made_at": _iso(now), "home_country": home, "top": [], "home": [], "for_you": [], "alert": None, "mood": None,
                  "topics": [], "storylines": [], "searches": [], "worth": [], "coming": []}

    def part(name, fn):
        try:
            got = fn()
            if got is not None:
                page[name] = got
        except Exception:  # noqa: BLE001 - a missing table or an empty part leaves that part empty
            log.exception("news page part %s", name)

    part("top", lambda: _top(con, s, now, base, seen))
    part("home", lambda: _home(con, s, now, base, seen, home))
    if s.get("news_now_for_you"):
        part("for_you", lambda: _for_you(con, s, now, base, seen))
    part("alert", lambda: _alert(con, now, base))
    part("mood", lambda: _mood(con, now))
    part("topics", lambda: _topics(con))
    part("storylines", lambda: _storylines(con, now))
    part("searches", lambda: _searches(con, home, now))
    part("worth", lambda: _worth(con, s, now, base))
    part("coming", lambda: _coming(con, now, base))
    return page


def untranslated(con, sid: int, title: str) -> bool:
    if translate.english_title(con, title, story_id=sid) != title:
        return False
    r = con.execute("SELECT COALESCE(a.language,'en') l FROM story_articles sa JOIN articles a ON a.id=sa.article_id "
                    "WHERE sa.story_id=? AND a.headline=? LIMIT 1", (sid, title)).fetchone()
    return bool(r) and r[0] != "en"


def _top(con, s, now, base, seen) -> list[dict]:
    rows = con.execute("SELECT id, title, outlets FROM stories WHERE status<>'merged' AND outlets>=2 AND last_seen>=? "
                       "ORDER BY COALESCE(score,0) DESC, last_seen DESC LIMIT 60", (_iso(now - timedelta(days=1)),)).fetchall()
    ids = [r["id"] for r in rows if (r["outlets"] or 0) >= HELD_UNTRANSLATED or not untranslated(con, r["id"], r["title"])][:TOP_N]
    seen.update(ids)
    return cards(con, ids, base, now)


def home_score(home_outlets: int, home_articles_24h: int, days: float) -> float:
    """Importance at home, 0-100: home outlets carrying it (60, full at 5, log scale), their articles in 24 hours (25, full at 15)
    and the days it has run (15, full at 4). The world score is left as it is."""
    return round(60 * min(1.0, math.log1p(home_outlets) / math.log1p(5)) + 25 * min(1.0, math.log1p(home_articles_24h) / math.log1p(15))
                 + 15 * min(1.0, max(0.0, days) / 4), 1)


def _home(con, s, now, base, seen, home) -> list[dict]:
    day_ago = _iso(now - timedelta(days=1))
    got = []
    for r in con.execute(
            "SELECT st.id, st.title, st.themes, st.countries, st.first_seen, st.last_seen, "
            "COUNT(DISTINCT CASE WHEN o.country=? THEN COALESCE(o.family, o.id) END) home, COUNT(DISTINCT COALESCE(o.family, o.id)) alln, "
            "SUM(o.country=? AND a.seen_at>=?) home24 FROM story_articles sa JOIN stories st ON st.id=sa.story_id "
            "JOIN articles a ON a.id=sa.article_id JOIN sources src ON src.id=a.source_id JOIN outlets o ON o.id=src.outlet_id "
            "WHERE st.status<>'merged' AND st.last_seen>=? AND st.id IN (SELECT sa2.story_id FROM story_articles sa2 JOIN articles a2 ON a2.id=sa2.article_id "
            "JOIN sources s2 ON s2.id=a2.source_id JOIN outlets o2 ON o2.id=s2.outlet_id WHERE o2.country=? AND a2.seen_at>=?) "
            "GROUP BY st.id", (home, home, day_ago, day_ago, home, _iso(now - timedelta(days=14)))):
        if r["id"] in seen or not _has_topic(r["themes"]):
            continue
        about = home in (r["countries"] or "").split(",")
        if not (about or 2 * r["home"] >= r["alln"]):
            continue
        if untranslated(con, r["id"], r["title"]):
            continue
        days = (_t(r["last_seen"]) - _t(r["first_seen"])).total_seconds() / 86400
        got.append((home_score(r["home"], r["home24"] or 0, days), r["id"]))
    got.sort(key=lambda x: -x[0])
    pick = got[:HOME_N]
    seen.update(i for _, i in pick)
    out = cards(con, [i for _, i in pick], base, now)
    for c, (hs, _) in zip(out, pick):
        c["home_score"] = hs
    return out


def _for_you(con, s, now, base, seen) -> list[dict]:
    from newsdesk import interests
    rows = [d for d in interests.for_you(con, s, now, limit=FOR_YOU_N * 2) if d["id"] not in seen][:FOR_YOU_N]
    seen.update(d["id"] for d in rows)
    out = cards(con, [d["id"] for d in rows], base, now)
    why = {d["id"]: d["because"] for d in rows}
    for c in out:
        c["because"] = why.get(c["id"], [])
    return out


def _alert(con, now, base) -> dict | None:
    r = con.execute("SELECT a.storyline_id, l.title, a.kind, a.what, a.at FROM alerts a JOIN storylines l ON l.id=a.storyline_id "
                    "WHERE l.watched=1 AND COALESCE(l.pilot,0)=0 AND a.at>=? ORDER BY a.at DESC LIMIT 1", (_iso(now - timedelta(days=1)),)).fetchone()
    if not r:
        return None
    return {**dict(r), "title": translate.english_title(con, r["title"], storyline_id=r["storyline_id"]), "link": f"{base}/storyline/{r['storyline_id']}"}


def _mood(con, now) -> dict | None:
    from newsdesk import mood
    r = con.execute(f"SELECT SUM(t.tone>={mood.GOOD}) good, SUM(t.tone<={mood.BAD}) bad, COUNT(*) n FROM {mood.TONE} t "
                    "JOIN articles a ON a.id=t.article_id WHERE a.seen_at>=? AND a.seen_at<=? AND a.wire_of IS NULL",
                    (_iso(now - timedelta(days=1)), _iso(now))).fetchone()
    n = r["n"] or 0
    if n < MOOD_LEAST:
        return None
    tr = mood.trend(con, 15)
    before = [(g, b) for g, b in zip(tr["good_share"][:-1], tr["bad_share"][:-1]) if g is not None][-14:]
    if len(before) < MOOD_DAYS:
        return None
    good, bad = round(100 * (r["good"] or 0) / n), round(100 * (r["bad"] or 0) / n)
    ug, ub = round(statistics.median(x[0] for x in before)), round(statistics.median(x[1] for x in before))
    d = bad - ub
    vs = "about usual" if abs(d) <= MOOD_SAME and abs(good - ug) <= MOOD_SAME else (
        f"more bad news than usual ({bad}% against {ub}%)" if d > MOOD_SAME else
        f"less bad news than usual ({bad}% against {ub}%)" if d < -MOOD_SAME else
        f"{'more' if good > ug else 'less'} good news than usual ({good}% against {ug}%)")
    return {"good": good, "bad": bad, "usual_good": ug, "usual_bad": ub, "vs": vs, "rated": n}


def _topics(con) -> list[dict]:
    from newsdesk import desk
    rows = [t for t in desk.topics(con) if t["normal"] is not None and t["vs"] not in ("normal", "new")]
    rows.sort(key=lambda t: -abs(t["today"] - t["normal"]) / max(t["normal"], 1))
    return [{"key": t["key"], "name": t["name"], "today": t["today"], "normal": t["normal"], "vs": t["vs"], "line": t["line"][-LINE_DAYS:]}
            for t in rows[:3]]


def _storylines(con, now) -> list[dict]:
    from newsdesk import report, stories
    week = report.build(con, report.week_start(now), now, found=False)

    def line(lid):
        d = stories.storyline(con, lid, LINE_DAYS)
        return d["articles"] if d else []
    out = [{"id": r["id"], "title": translate.english_title(con, r["title"], storyline_id=r["id"]), "state": "rising",
            "this_week": r["this_week"], "last_week": r["last_week"], "last_seen": None, "line": line(r["id"])} for r in week["rising"][:2]]
    out += [{"id": r["id"], "title": translate.english_title(con, r["title"], storyline_id=r["id"]), "state": "quiet",
             "this_week": 0, "last_week": r["before"], "last_seen": r["last_seen"], "line": line(r["id"])} for r in week["quiet"][:1]]
    return out


def _searches(con, home, now) -> list[dict]:
    from newsdesk import trending
    rows = [r for r in trending.latest(con, home, "", 24, False, "", 100, now=now) if trending.on_topic(r)]
    return [{"term": r["term"], "english": r["english"], "searches": r["traffic"], "coverage": r["cover"],
             "story_id": r["story_id"] if r["cover"] in ("story", "one") else None} for r in rows[:3]]


def _worth(con, s, now, base) -> list[dict]:
    from newsdesk import highlights
    got = highlights.latest(con, 24, s, top=3, now=now)
    out = [{"kind": k["kind"], "name": k["name"], "what": highlights.line(k, it), "link": highlights.link_of(k, it, base)}
           for k in got["kinds"] for it in k["items"]]
    return out[:3]


def _coming(con, now, base) -> list[dict]:
    from newsdesk import upcoming
    rows = [r for r in upcoming.ahead(con, 7, now=now) if len(r["outlets"]) >= COMING_OUTLETS][:3]
    cs = {}
    ids = sorted({r["story_id"] for r in rows if r.get("story_id")})
    if ids:
        cs = {r[0]: [c for c in (r[1] or "").split(",") if c] for r in con.execute(
            f"SELECT id, countries FROM stories WHERE id IN ({','.join('?' * len(ids))})", ids)}
    return [{"day": r["day_from"], "day_to": r["day_to"], "approx": bool(r["approx"]), "what": r["what"], "kind": r["kind"], "said_by": r["by_who"],
             "outlets": len(r["outlets"]), "countries": cs.get(r["story_id"], []),
             "storyline": {"id": r["storyline_id"], "title": r["line_title"]} if r["storyline_id"] and r["line_title"] else None,
             "story_id": r["story_id"], "story": r["story_title"], "link": f"{base}/story/{r['story_id']}" if r["story_id"] else None} for r in rows]


# ---------------------------------------------------------------------------------------------- one story card

def cards(con, ids: list[int], base: str, now: datetime) -> list[dict]:
    from newsdesk import v1
    return [card(con, d, now) for d in v1.stories_by_id(con, ids, base)]


def card(con, d: dict, now: datetime) -> dict:
    """A version 1 Story plus what the Reader's card shows. Missing ratings, events or pictures give null or an empty list."""
    sid = d["id"]
    out = {**d, "picture": None, "mark": None, "score_why": [], "home_score": None, "unusual": None, "flag": None, "claimed_share": None,
           "outlets_by_day": [], "read": [], "happened": [], "disputed": [], "because": []}
    for name, fn in (("picture", _picture), ("mark", _mark), ("score_why", _score_why), ("outlets_by_day", _by_day), ("read", _read),
                     ("happened", _happened), ("disputed", _disputed)):
        try:
            out[name] = fn(con, sid, now)
        except Exception:  # noqa: BLE001
            log.exception("story card %s for %s", name, sid)
    try:
        out["flag"], out["claimed_share"] = _flag(con, sid)
    except Exception:  # noqa: BLE001
        log.exception("story flag for %s", sid)
    return out


def _picture(con, sid, now) -> str | None:
    r = con.execute("SELECT a.image FROM story_articles sa JOIN articles a ON a.id=sa.article_id WHERE sa.story_id=? AND a.image LIKE 'https://%' "
                    "ORDER BY a.wire_of IS NOT NULL, a.seen_at DESC LIMIT 1", (sid,)).fetchone()
    return r[0] if r else None


def new_outlets(con, sid: int, a: datetime, b: datetime) -> int:
    """Outlet families whose first article in the story came between a and b."""
    return sum(1 for r in con.execute(FAMILIES.format(extra=""), (sid,)) if _iso(a) < r["t"] <= _iso(b))


def _mark(con, sid, now) -> str | None:
    st = con.execute("SELECT first_seen FROM stories WHERE id=?", (sid,)).fetchone()
    if st and st[0] >= _iso(now - timedelta(hours=NEW_HOURS)):
        return "new"
    w = timedelta(hours=NEW_HOURS)
    got, before = new_outlets(con, sid, now - w, now), new_outlets(con, sid, now - 2 * w, now - w)
    return "growing" if got >= GROW_OUTLETS and got >= GROW_TIMES * before else None


def _score_why(con, sid, now) -> list[dict]:
    p = score.latest_parts(con, sid)
    return [{"part": k, "points": v.get("points"), "why": v.get("why")} for k, v in (p["parts"] if p else {}).items()]


def _by_day(con, sid, now) -> list[dict]:
    first = con.execute("SELECT first_seen FROM stories WHERE id=?", (sid,)).fetchone()
    today = now.date()
    start = max(today - timedelta(days=LINE_DAYS - 1), _t(first[0]).date() if first and first[0] else today)
    got = {r[0]: r[1] for r in con.execute(
        "SELECT substr(a.seen_at,1,10) d, COUNT(DISTINCT COALESCE(o.family, o.id)) FROM story_articles sa JOIN articles a ON a.id=sa.article_id "
        "JOIN sources src ON src.id=a.source_id JOIN outlets o ON o.id=src.outlet_id WHERE sa.story_id=? AND a.seen_at>=? GROUP BY d",
        (sid, start.isoformat()))}
    return [{"day": (start + timedelta(days=k)).isoformat(), "outlets": got.get((start + timedelta(days=k)).isoformat(), 0)}
            for k in range((today - start).days + 1)]


def _read(con, sid, now, most: int = 5) -> list[dict]:
    """3 to 5 articles to open: outlets' own pages (no Telegram posts), one per owner family; English or translated first, then
    independent and public outlets, then original reports over agency copies, then newest; one from the left and one from the right
    when there are any."""
    rows = con.execute(
        "SELECT a.id, a.headline, a.url, COALESCE(a.language,'en') language, a.seen_at, a.wire_of, o.name outlet, o.country, o.ownership, o.lean, "
        "COALESCE(o.family, o.id) fam, (SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1) en "
        "FROM story_articles sa JOIN articles a ON a.id=sa.article_id JOIN sources src ON src.id=a.source_id JOIN outlets o ON o.id=src.outlet_id "
        "WHERE sa.story_id=? AND src.kind<>'telegram' AND a.url LIKE 'http%' ORDER BY a.seen_at DESC LIMIT 2000", (sid,)).fetchall()
    rows = sorted(rows, key=lambda r: (not (r["language"] == "en" or r["en"]), (r["ownership"] or "") not in ("independent", "public"),
                                       r["wire_of"] is not None, -_t(r["seen_at"]).timestamp()))
    best: dict[str, object] = {}
    for r in rows:
        best.setdefault(r["fam"], r)
    order = list(best.values())
    pick = order[:most]
    for side in ("left", "right"):
        if not any(score.lean_side(r["lean"]) == side for r in pick):
            alt = next((r for r in order if score.lean_side(r["lean"]) == side), None)
            if alt is not None:
                # put it in place of the last one that is not the only one of its own side
                for k in range(len(pick) - 1, -1, -1):
                    s_k = score.lean_side(pick[k]["lean"])
                    if s_k not in ("left", "right") or sum(score.lean_side(x["lean"]) == s_k for x in pick) > 1:
                        pick[k] = alt
                        break
                else:
                    pick.append(alt)
    pick = sorted(pick, key=lambda r: order.index(r))[:most]
    return [{"headline": r["en"] or r["headline"] or "", "url": safe.web_url(r["url"]) or "", "outlet": r["outlet"], "country": r["country"],
             "lean": score.lean_side(r["lean"])} for r in pick]


def _events(con, sid):
    from newsdesk import events
    return events.for_story(con, sid)


def _happened(con, sid, now) -> list[dict]:
    evs = [e for e in _events(con, sid)["events"] if e.get("summary")]
    evs.sort(key=lambda e: (e.get("day") or "", e["id"]), reverse=True)
    return [{"day": e["day"], "what": e["summary"], "kind": e["kind"], "place": e["place"]} for e in evs[:4]]


def _disputed(con, sid, now) -> list[dict]:
    ev = _events(con, sid)
    return [{"topic": t, "versions": [{"what": c["what"], "value": None if c["value"] is None else str(c["value"]), "unit": c["unit"],
                                       "said_by": c["claimed_by"], "outlets": [o["name"] for o in c["outlet_info"]]} for c in ev["topics"][t]]}
            for t in ev["disputed"][:2]]


def _flag(con, sid) -> tuple[str | None, float | None]:
    """mostly_claims: half or more of at least 5 rated articles rest on one side's claim or are unverified. good_news: the average tone
    is 1 or more across at least 5 rated articles. mostly_claims wins when both fit."""
    from newsdesk import slant
    ids = [r[0] for r in con.execute("SELECT article_id FROM story_articles WHERE story_id=? LIMIT 500", (sid,))]
    vals = list(slant.leanings(con, ids).values()) if ids else []
    rated = [v for v in vals if v.get("certainty")]
    claimed = sum(v["certainty"] in ("claimed", "unverified") for v in rated)
    share = round(claimed / len(rated), 2) if rated else None
    tones = [v["tone"] for v in vals if v.get("tone") is not None]
    if len(rated) >= FLAG_LEAST and claimed * 2 >= len(rated):
        return "mostly_claims", share
    if len(tones) >= FLAG_LEAST and sum(tones) / len(tones) >= 1:
        return "good_news", share
    return None, share


# ---------------------------------------------------------------------------------------------- what the call and the page read

def newest(con, m: str) -> dict | None:
    """The newest edition made in this mode, with its page when it still has one."""
    r = con.execute("SELECT id, at, kind, reason, page FROM editions WHERE mode=? AND made=1 ORDER BY id DESC LIMIT 1", (m,)).fetchone()
    if not r:
        return None
    return {"id": r["id"], "made_at": r["at"], "kind": r["kind"], "reason": r["reason"], "page": json.loads(r["page"]) if r["page"] else None}


def log_rows(con, days: int = 14) -> list[dict]:
    return [dict(r) for r in con.execute(
        "SELECT id, at, kind, reason, story_id, mode, made, held FROM editions WHERE at>=? ORDER BY id DESC", (_iso(_now() - timedelta(days=days)),))]


def preview(con, s: dict, days: int = 7, now: datetime | None = None, seen: dict | None = None) -> list[dict]:
    """The extra editions the last days would have had with these settings, counting every regular edition as made (For you left
    out: what was opened then cannot be replayed). Oldest last. `seen` keeps the moments between calls that differ only in limits."""
    now = now or _now()
    start = now - timedelta(days=days)
    k = (int(s.get("news_now_outlets", 25)), int(s.get("news_now_home_outlets", 3)), (s.get("highlights_home") or "").upper())
    if seen is None or k not in seen:
        got = moments(con, s, start, now, for_you=False)
        if seen is not None:
            seen[k] = got
    else:
        got = seen[k]
    ts = times(s)
    regular = sorted(at for k in range(days + 2) for h, mi in ts
                     if start <= (at := local_at((start + timedelta(days=k)).astimezone().date(), h, mi)) <= now)
    gap = timedelta(minutes=float(s.get("news_now_gap_minutes", 45)))
    per_day = int(s.get("news_now_per_day", 8))
    made: list[dict] = []
    for mo in got:
        at0 = _t(mo["at"])
        eds = regular + [_t(x["at"]) for x in made]
        if any(_t(x["at"]) >= at0 for x in made):
            continue                                                   # an edition made after it already carries it
        prev = max((e for e in eds if e <= at0), default=None)
        at = prev + gap if prev and at0 - prev < gap else at0
        if any(at0 <= e < at for e in eds):
            continue
        if at > now or quiet(s, at) or blocked(mo, made, at):
            continue
        day = at.astimezone().date()
        count = sum(1 for x in made if _t(x["at"]).astimezone().date() == day) + sum(1 for r in regular if r.astimezone().date() == day)
        if count >= per_day:
            continue
        made.append({**mo, "at": _iso(at), "story_key": mo["key"], "reason": extra_reason(mo)})
    return made[::-1]


# ---------------------------------------------------------------------------------------------- the one-day check

CHECK_STEPS = ("collect", "group", "score")


def _runs(con, step: str, a: str, b: str) -> list[dict]:
    return [dict(r) for r in con.execute(
        "SELECT started_at, finished_at, error FROM runs WHERE step=? AND started_at>=? AND started_at<? AND finished_at IS NOT NULL", (step, a, b))]


def _secs(r: dict) -> float:
    return (_t(r["finished_at"]) - _t(r["started_at"])).total_seconds()


def check(con, s: dict, hours: float = 24, now: datetime | None = None) -> dict:
    """The check a day after the trial starts (and a day after the mode goes to on): is news_now running well, does it slow the other
    steps, are the editions within the limits, are phone alerts as before, how much room it takes, and does the page look right.
    Each row: name, ok (True, False, or None when there is too little to tell), what."""
    now = now or _now()
    first = con.execute("SELECT MIN(started_at) FROM runs WHERE step='news_now'").fetchone()[0]
    rows: list[dict] = []
    if not first:
        return {"from": None, "to": _iso(now), "hours": 0, "mode": mode(s), "rows": [
            {"name": "news_now runs", "ok": None, "what": "It has not run yet: run update.bat, then start.bat."}]}
    a = max(_t(first), now - timedelta(hours=hours))
    span = (now - a).total_seconds() / 3600
    runs = _runs(con, "news_now", _iso(a), _iso(now))
    errs = [r["error"] for r in runs if r["error"]]
    longest = max((_secs(r) for r in runs), default=0)
    want = span * 60 / 15
    rows.append({"name": "news_now runs", "ok": None if span < 2 else (not errs and longest < 10 and len(runs) >= 0.8 * want),
                 "what": f"{len(runs)} runs in {span:.0f} hours (about {want:.0f} expected), {len(errs)} with errors"
                         f"{': ' + errs[-1][:120] if errs else ''}, the longest {longest:.1f} s"})
    b0, b1 = _iso(_t(first) - timedelta(hours=span)), first
    parts, slow = [], False
    for st in CHECK_STEPS:
        now_r, before = _runs(con, st, _iso(a), _iso(now)), _runs(con, st, b0, b1)
        m_now = statistics.median([_secs(r) for r in now_r]) if now_r else None
        m_before = statistics.median([_secs(r) for r in before]) if before else None
        if m_now is not None and m_before is not None and (m_now > 1.5 * m_before + 5 or len(now_r) < 0.8 * len(before)):
            slow = True
        parts.append(f"{st} {len(now_r)} runs, median {m_now or 0:.0f} s (before: {len(before)} runs, {m_before or 0:.0f} s)")
    rows.append({"name": "Other steps", "ok": None if not any(_runs(con, st, b0, b1) for st in CHECK_STEPS) else not slow,
                 "what": "; ".join(parts) + ". Before = the same length of time before news_now first ran."})
    eds = [dict(r) for r in con.execute("SELECT at, day, kind, reason, made, held, mode FROM editions WHERE at>=? ORDER BY id", (_iso(a),))]
    made = [e for e in eds if e["made"]]
    per: dict[str, int] = {}
    for e in made:
        per[e["day"]] = per.get(e["day"], 0) + 1
    night = [e for e in made if e["kind"] in EXTRA_KINDS and quiet(s, _t(e["at"]))]
    bad_reason = [e for e in eds if not e["reason"] or len(e["reason"]) > REASON_MAX]
    kinds = {}
    for e in made:
        kinds[e["kind"]] = kinds.get(e["kind"], 0) + 1
    rows.append({"name": "Editions", "ok": (max(per.values(), default=0) <= int(s.get("news_now_per_day", 8)) and not night and not bad_reason),
                 "what": f"{len(made)} made ({', '.join(f'{k} {n}' for k, n in kinds.items()) or 'none'}), {len(eds) - len(made)} held back; "
                         f"most in one day {max(per.values(), default=0)}; {len(night)} extras in quiet hours. Reasons: "
                         + "; ".join(e["reason"] for e in made[-8:])})
    phone = push.preview(con, s, now=now)
    level = push.LEVELS.get(s.get("ntfy_level"), push.LEVELS["biggest"])
    rows.append({"name": "Phone alerts", "ok": all(m["kind"] == "jump" or "outlets" in m["why"] for m in phone),
                 "what": f"the 7-day preview has {len(phone)} message{'' if len(phone) == 1 else 's'} at the phone level ({level}+ outlets): "
                         + ("; ".join(m["title"] for m in phone[:5]) or "none") + ". Compare with the Phone alerts page from before the update if you noted it."})
    try:
        size = con.execute("SELECT SUM(pgsize) FROM dbstat WHERE name LIKE 'editions%'").fetchone()[0] or 0
    except Exception:  # noqa: BLE001 - sqlite without dbstat
        size = con.execute("SELECT COALESCE(SUM(LENGTH(page)),0) + COUNT(*) * 300 FROM editions").fetchone()[0]
    rows.append({"name": "Database size", "ok": size < 1_000_000, "what": f"the editions table takes {size / 1e6:.2f} MB in all"})
    ed = newest(con, mode(s)) if mode(s) != "off" else None
    page = ed["page"] if ed else None
    if not page:
        rows.append({"name": "The page", "ok": None, "what": "no edition with a page yet"})
    else:
        n = len(json.dumps(page, ensure_ascii=False).encode())
        ids = [x["id"] for k in ("top", "home", "for_you") for x in page.get(k) or []]
        twice = len(ids) - len(set(ids))
        no_pic = sum(1 for k in ("top", "home", "for_you") for x in page.get(k) or [] if not x.get("picture"))
        rows.append({"name": "The page", "ok": n < 300_000 and not twice and (not ids or no_pic <= 0.3 * len(ids)),
                     "what": f"{n / 1000:.0f} KB, {len(ids)} stories ({len(page.get('top') or [])} top, {len(page.get('home') or [])} home, "
                             f"{len(page.get('for_you') or [])} for you), {twice} shown twice, {no_pic} without a picture"})
    return {"from": _iso(a), "to": _iso(now), "hours": round(span, 1), "mode": mode(s), "rows": rows}

