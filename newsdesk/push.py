"""Phone messages through ntfy, a trial: only the very biggest news. Off until switched on at System > Phone alerts.

Two things send a message:
- big: a story carried by LEVELS[level] or more different outlets within a day of its start. Stories with no topic
  (sport, show business, deaths of stars) never count, however big. Tried on eight real days in December 2026, 50 outlets
  meant about one message a day and 40 about two.
- jump: a storyline you pressed Watch on that is far above its usual day (the Desk's alert), when a story of the last day
  behind it has JUMP_OUTLETS or more outlets. Pilot storylines do not count: nobody chose those.

At most ntfy_per_day messages a day and one per storyline a day; none in the quiet hours (a story from the night is sent when
they end). ntfy needs no account: the phone app follows a topic, and anyone who knows the topic's name can read it, so the name
is long and random (state/ntfy.json). A message holds only the headline, the numbers and a link to an outlet's article.
"""

from __future__ import annotations

import json
import logging
import secrets
from datetime import datetime, timedelta, timezone

import httpx

from newsdesk import config, group, themes, translate

log = logging.getLogger("newsdesk.push")
LEVELS = {"biggest": 50, "big": 40}         # different outlets within WITHIN_HOURS of the start
LEVEL_WORDS = {"biggest": "Only the very biggest", "big": "Big stories too"}
WITHIN_HOURS = 24
JUMP_OUTLETS = 25
RETRY_MINUTES = 60
FRESH_HOURS = 18                            # older than this is no news any more (it covers a night's quiet hours)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def _file():
    return config.path("state", "ntfy.json")


def load() -> dict:
    try:
        d = json.loads(_file().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(d: dict) -> dict:
    p = _file()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1), encoding="utf-8")
    tmp.replace(p)
    return d


def topic(new: bool = False) -> str:
    """The topic's name, made on first use. A new one cuts off whoever followed the old one."""
    d = load()
    if new or not d.get("topic"):
        d["topic"] = "newsdesk-" + secrets.token_urlsafe(18).replace("_", "x").replace("-", "y")
        _save(d)
    return d["topic"]


def switched_on() -> None:
    """Called when it is turned on: what was already big by then is old news."""
    topic()
    _save({**load(), "on_at": _iso(_now())})


# ---------------------------------------------------------------------------------------------- what counts

def moments(con, s: dict, since: datetime, now: datetime | None = None) -> list[dict]:
    """Everything that earned a message since a time, oldest first, before the caps."""
    now = now or _now()
    need = LEVELS.get(s.get("ntfy_level"), LEVELS["biggest"])
    out = []
    for st in con.execute("SELECT id, title, first_seen, themes, countries FROM stories WHERE status<>'merged' AND outlets>=? AND first_seen>=?",
                          (need, _iso(since - timedelta(hours=WITHIN_HOURS)))).fetchall():
        if not [t for t in (st["themes"] or "").split(",") if t in themes.NAMES]:
            continue
        end = _iso(datetime.fromisoformat(st["first_seen"]) + timedelta(hours=WITHIN_HOURS))
        firsts = con.execute("SELECT MIN(a.seen_at) t, o.country FROM story_articles sa JOIN articles a ON a.id=sa.article_id JOIN sources src ON src.id=a.source_id "
                             "JOIN outlets o ON o.id=src.outlet_id WHERE sa.story_id=? AND a.seen_at<=? GROUP BY o.id ORDER BY t", (st["id"], end)).fetchall()
        if len(firsts) < need or not (_iso(since) <= firsts[need - 1]["t"] <= _iso(now)):
            continue
        at = firsts[need - 1]["t"]
        by = [f for f in firsts if f["t"] <= _iso(now)]
        hours = max(1, round((datetime.fromisoformat(at) - datetime.fromisoformat(st["first_seen"])).total_seconds() / 3600))
        line = con.execute("SELECT storyline_id FROM storyline_stories WHERE story_id=? LIMIT 1", (st["id"],)).fetchone()
        out.append({"kind": "big", "at": at, "story_id": st["id"], "storyline_id": line[0] if line else None,
                    "title": translate.english_title(con, st["title"], story_id=st["id"]),
                    "why": f"{len(by)} outlets in {len({f['country'] for f in by if f['country']})} countries; "
                           f"it reached {need} outlets {hours} hour{'' if hours == 1 else 's'} after it started"})
    for a in con.execute("SELECT a.at, a.what, a.storyline_id, l.title FROM alerts a JOIN storylines l ON l.id=a.storyline_id "
                         "WHERE a.kind='jump' AND l.watched=1 AND l.pilot=0 AND a.at>=? AND a.at<=?", (_iso(since), _iso(now))).fetchall():
        st = con.execute("SELECT st.id, st.title, st.outlets FROM storyline_stories ls JOIN stories st ON st.id=ls.story_id WHERE ls.storyline_id=? "
                         "AND st.status<>'merged' AND st.outlets>=? AND st.last_seen>=? AND st.first_seen<=? ORDER BY st.outlets DESC LIMIT 1",
                         (a["storyline_id"], JUMP_OUTLETS, _iso(datetime.fromisoformat(a["at"]) - timedelta(days=1)), a["at"])).fetchone()
        if st:
            line = translate.english_title(con, a["title"], storyline_id=a["storyline_id"])
            out.append({"kind": "jump", "at": a["at"], "story_id": st["id"], "storyline_id": a["storyline_id"],
                        "title": translate.english_title(con, st["title"], story_id=st["id"]), "why": f"You watch {line}: {a['what']}"})
    return sorted(out, key=lambda d: (d["at"], d["kind"] != "big"))


def quiet(s: dict, local: datetime) -> bool:
    a, b = int(s.get("ntfy_quiet_from", 22)), int(s.get("ntfy_quiet_to", 7))
    h = local.hour
    return a != b and ((a <= h < b) if a < b else (h >= a or h < b))


def _blocked(m: dict, sent: list[dict], at: datetime) -> bool:
    """Said already: the same story, or its storyline within a day."""
    for p in sent:
        if m["story_id"] and p["story_id"] == m["story_id"]:
            return True
        if m["storyline_id"] and p["storyline_id"] == m["storyline_id"] and at - datetime.fromisoformat(p["at"]) < timedelta(days=1):
            return True
    return False


def preview(con, s: dict, days: int = 7, now: datetime | None = None) -> list[dict]:
    """What the last days would have sent with these settings (whether or not it was on)."""
    now = now or _now()
    out: list[dict] = []
    per: dict[str, int] = {}
    for m in moments(con, s, now - timedelta(days=days), now):
        at = datetime.fromisoformat(m["at"])
        while quiet(s, at.astimezone()):                                   # the night's news waits for the morning
            at = (at + timedelta(hours=1)).replace(minute=0, second=0)
        day = at.astimezone().date().isoformat()
        if at > now or at - datetime.fromisoformat(m["at"]) > timedelta(hours=FRESH_HOURS) or _blocked(m, out, at) \
                or per.get(day, 0) >= int(s.get("ntfy_per_day", 3)):
            continue
        per[day] = per.get(day, 0) + 1
        out.append({**m, "at": _iso(at)})
    return out[::-1]


# ---------------------------------------------------------------------------------------------- sending

def article_link(con, sid: int | None) -> str | None:
    """An outlet's own page: a localhost link does not open on a phone. English and independent first."""
    r = con.execute("SELECT a.url FROM story_articles sa JOIN articles a ON a.id=sa.article_id JOIN sources s ON s.id=a.source_id "
                    "LEFT JOIN outlets o ON o.id=s.outlet_id WHERE sa.story_id=? AND a.url LIKE 'http%' AND s.kind='rss' "
                    "ORDER BY a.language<>'en', COALESCE(o.ownership,'') NOT IN ('independent','public'), a.wire_of IS NOT NULL, a.seen_at DESC LIMIT 1",
                    (sid,)).fetchone() if sid else None
    return r[0] if r else None


def send(s: dict, title: str, text: str, click: str | None = None, priority: int = 3, http: httpx.Client | None = None) -> str | None:
    """Send one message. Returns None when ntfy took it, else what went wrong."""
    msg = {"topic": topic(), "title": title[:200], "message": text[:1500], "priority": priority, "tags": ["newspaper"]}
    if click:
        msg["click"] = click
    own = http is None
    http = http or httpx.Client(timeout=20)
    server = (s.get("ntfy_server") or config.DEFAULTS["ntfy_server"]).rstrip("/")
    try:
        r = http.post(server, json=msg)                                    # as JSON, so any language's letters arrive whole
        if r.status_code == 200:
            return None
        return ("ntfy says too many messages were sent; it will take more later" if r.status_code == 429
                else f"ntfy answered HTTP {r.status_code}")
    except httpx.HTTPError as exc:
        return f"no answer from {server} ({type(exc).__name__})"
    finally:
        if own:
            http.close()


def run(con, s: dict, http: httpx.Client | None = None, now: datetime | None = None) -> int:
    """Send what is due. Returns messages sent."""
    if not s.get("ntfy_on"):
        return 0
    now = now or _now()
    local = now.astimezone()
    if quiet(s, local):
        return 0
    last = con.execute("SELECT ok, at FROM pushes ORDER BY id DESC LIMIT 1").fetchone()
    if last and not last["ok"] and last["at"] > _iso(now - timedelta(minutes=RETRY_MINUTES)):
        return 0                                   # ntfy is not taking messages: no hammering
    day = local.date().isoformat()
    n_today = con.execute("SELECT COUNT(*) FROM pushes WHERE day=? AND ok=1", (day,)).fetchone()[0]
    since = max(now - timedelta(hours=FRESH_HOURS), datetime.fromtimestamp(group.ts(load().get("on_at")), timezone.utc))
    sent = [dict(r) for r in con.execute("SELECT story_id, storyline_id, at FROM pushes WHERE ok=1 AND at>=?", (_iso(now - timedelta(days=30)),))]
    n = 0
    for m in moments(con, s, since, now):
        if n_today + n >= int(s.get("ntfy_per_day", 3)):
            break
        if _blocked(m, sent, now):
            continue
        err = send(s, m["title"], m["why"] + ".", article_link(con, m["story_id"]), 4 if m["kind"] == "big" else 3, http)
        with con:
            con.execute("INSERT INTO pushes(at, day, kind, story_id, storyline_id, title, why, ok, error) VALUES (?,?,?,?,?,?,?,?,?)",
                        (_iso(now), day, m["kind"], m["story_id"], m["storyline_id"], m["title"], m["why"], int(not err), err))
        if err:                                    # tried again after RETRY_MINUTES
            log.info("Phone message not sent: %s", err)
            break
        sent.append({**m, "at": _iso(now)})
        n += 1
    return n


def sent_lately(con, limit: int = 20) -> list[dict]:
    return [dict(r) for r in con.execute("SELECT * FROM pushes ORDER BY id DESC LIMIT ?", (limit,))]
