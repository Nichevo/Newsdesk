"""Left-right lean and establishment stance, per article and per outlet.

Each article (not wire copies; English text, its own or translated) is read by the local
model with a fixed rubric and gets two numbers from -3 to +3, plus the cues it used:

- lean: -3 far left .. 0 centre or mixed .. +3 far right. Empty when the piece has no
  political angle (a quake, a match result), so plain news does not pull outlets to 0.
- establishment: -3 against the people in power and the official line in the outlet's own
  country .. 0 neutral .. +3 repeats the official line. Empty when no official line is in play.
- tone: how good or bad the news itself is, -3 very bad (deaths, disaster, war widens, collapse) .. 0 neutral
  or mixed .. +3 very good (peace deal, rescue, cure, recovery). The events, not the writing. Asked in the same
  call, so it costs almost nothing extra; articles rated before prompt v2 keep their numbers without a tone.
- piece: report, analysis, opinion, interview, explainer, live (blog / rolling updates), press_release, other.
- certainty: confirmed (stated as established, or confirmed by more than the side concerned), claimed (rests on
  what one side says: "Russia says", "police allege"), unverified (rumour, unverified video, "reports say").
- sensational: 0 plain headline .. 3 the headline promises far more than the summary supports.
Home or foreign news needs no model: the outlet's own country is among the countries the article names (see
leanings()).

The model's numbers are a measure with its own blind spots, so they are stored with the
model and prompt version, and hand fixes on the Desk win: an article fix replaces the
model's numbers and becomes a test case; an outlet fix sets the outlet's numbers and stops
them being measured. Outlet numbers are the average of the last 90 days (at least
`slant_min_articles` rated pieces), with the spread.

Runs as a heavy step (idle time, quiet hours) and waits while another program has the GPU.
Stories covered by several outlets go first, as they are the ones compared side by side.
"""

from __future__ import annotations

import json
import logging
import statistics
import uuid
from datetime import datetime, timedelta, timezone

from newsdesk import config, gpu, translate

log = logging.getLogger("newsdesk.slant")
PROMPT_VERSION = 3

SYSTEM = """You rate news articles for political slant. For each item you get the outlet, the country it is based in, and the headline and summary in English. Give two numbers for the slant, then code four more things.

lean: the political leaning of how the piece is written and framed, judged by the conventions of the outlet's own country.
 -3 far left (revolutionary, strongly anti-capitalist), -2 clearly left, -1 leans left, 0 centre, balanced or mixed,
 +1 leans right, +2 clearly right, +3 far right (strongly nationalist, anti-immigrant, authoritarian).
 A plain, balanced or factual report on a political subject (government, parties, elections, policy, law, courts, war,
 diplomacy, migration, protests, the economy) is 0, not null.
 Use null only when the piece has no political angle at all (weather, sport, accidents, plain prices, science, products).

establishment: how the piece treats the people in power and the official line in the outlet's own country.
 -3 hostile to them (opposition, dissident or protest voice), -1 critical, 0 neutral or not about them,
 +1 friendly, +3 repeats the official line without question (as state media often does).
 Use null when no government, ruling party or official position is involved.

Judge the wording, the choice of facts, who is quoted and what is left out, not the topic itself. Reporting on a left-wing or right-wing party is not itself left or right. When unsure, use a number closer to 0.

Then, separately from the slant (these never change lean or establishment):

tone: how good or bad the news itself is for the people, places or groups it is about (the events, not the wording).
 -3 very bad (many deaths, disaster, war widens, collapse), -2 bad (attack, crash, big job losses, crisis deepens), -1 somewhat bad (prices up, setback, warning),
 0 neutral, routine or mixed, +1 somewhat good (progress, small gain), +2 good (deal reached, rescue, recovery), +3 very good (peace agreed, cure, war ends).
 Use null only when there is nothing to judge (a list, a puzzle, a recipe).

piece: what kind of piece it is: report (news report), analysis, opinion (column, editorial, commentary), interview, explainer, live (live blog or rolling updates), press_release (a company or government release run as it came), other.

certainty: what the main point rests on: confirmed (stated as fact, or confirmed by more than the side concerned), claimed (what one side says or alleges and nobody else has confirmed), unverified (rumour, unverified footage, "reports say").

sensational: 0 plain, 1 a bit dramatic, 2 overstated, 3 the headline promises far more than the summary supports (clickbait).

Reply with JSON only: {"items": [{"i": <number>, "lean": <number or null>, "est": <number or null>, "why": "<at most 12 words: the cues you used>", "tone": <number or null>, "piece": "<label>", "certainty": "<label>", "sensational": <0-3>}]} with one entry per item."""

PIECES = ("report", "analysis", "opinion", "interview", "explainer", "live", "press_release", "other")
CERTAINTY = ("confirmed", "claimed", "unverified")


def _label(x, allowed: tuple) -> str | None:
    v = str(x or "").strip().lower().replace(" ", "_").replace("-", "_")
    return v if v in allowed else None


def _sens(x) -> int | None:
    try:
        return max(0, min(3, int(round(float(x)))))
    except (TypeError, ValueError):
        return None


def by_tag(model: str, version: int = PROMPT_VERSION) -> str:
    return f"ollama:{model}:v{version}"


def _num(x):
    if x is None or isinstance(x, bool):
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return max(-3.0, min(3.0, round(v, 1)))


def ask(client, url: str, model: str, items: list[dict], think: bool | None = None) -> dict[int, tuple]:
    """items: [{i, outlet, country, h, l}] -> {i: (lean, establishment, why, tone, piece, certainty, sensational)}"""
    text = translate.chat_json(client, url, model, SYSTEM, json.dumps({"items": items}, ensure_ascii=False), think=think)
    try:
        data = json.loads(text)
    except ValueError:
        translate.note("bad_json")
        return {}
    rows = data.get("items", data) if isinstance(data, dict) else data
    out = {}
    for x in rows if isinstance(rows, list) else []:
        try:
            i = int(x.get("i"))
        except (TypeError, ValueError, AttributeError):
            continue
        out[i] = (_num(x.get("lean")), _num(x.get("est")), str(x.get("why") or "").strip()[:200], _num(x.get("tone")),
                  _label(x.get("piece"), PIECES), _label(x.get("certainty"), CERTAINTY), _sens(x.get("sensational")))
    return out


def waiting(con, by: str, limit: int, days: int = 14) -> list:
    """Articles not rated by this model yet. A rating by the same model with prompt v1 (no tone) counts as done, so
    the new prompt does not send two weeks of articles through the model again. Prompt v2 ratings are read again:
    v2 left the lean empty where v1 and v3 say centre (lean on 22% of 192 test articles; v1 45%, v3 53%)."""
    v1 = by.rsplit(":v", 1)[0] + ":v1"
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    return con.execute(
        "SELECT * FROM (SELECT a.id, a.language, a.headline, COALESCE(a.lead,'') lead, a.seen_at, o.name outlet, o.country, "
        "(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1) en_h, "
        "(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='lead' ORDER BY t.made_at DESC LIMIT 1) en_l, "
        "(SELECT MAX(st.outlets) FROM story_articles sa JOIN stories st ON st.id=sa.story_id WHERE sa.article_id=a.id) spread "
        "FROM articles a JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id "
        "WHERE a.wire_of IS NULL AND a.unchecked=0 AND a.seen_at>=? "
        "AND NOT EXISTS (SELECT 1 FROM article_slants x WHERE x.article_id=a.id AND (x.by IN (?,?) OR x.by='fix'))) q "
        "WHERE q.language='en' OR q.en_h IS NOT NULL "
        "ORDER BY COALESCE(q.spread,1)>=2 DESC, q.seen_at DESC LIMIT ?", (since, by, v1, limit)).fetchall()


def run(con, s: dict, client=None) -> int:
    n = import_fixes(con)
    if s.get("slant_on", True) and not gpu.paused():
        n += rate(con, s, client)
        from newsdesk import slantcheck
        slantcheck.run(con, s, client)           # the hand-scored set, with this model and prompt (once)
    outlet_averages(con, s)
    return n


def rate(con, s: dict, client=None) -> int:
    import httpx

    url = s.get("ollama_url", "http://127.0.0.1:11434").rstrip("/")
    own = client is None
    client = client or httpx.Client()
    done = 0
    try:
        model = translate.pick_model(client, url, s.get("slant_model", "") or s.get("translate_model", ""))
        if not model:
            log.info("No local model for slant (is Ollama running?)")
            return 0
        by = by_tag(model)
        todo = waiting(con, by, int(s.get("slant_per_run", 1000)))
        size = max(1, int(s.get("slant_batch", 16)))
        for k in range(0, len(todo), size):
            batch = todo[k:k + size]
            items = [{"i": n, "outlet": a["outlet"] or "?", "country": a["country"] or "?",
                      "h": a["en_h"] or a["headline"], "l": ((a["en_l"] if a["en_h"] else a["lead"]) or "")[:500]}
                     for n, a in enumerate(batch)]
            try:
                with gpu.GUARD.using(client, model, "chat", url):
                    think = translate.think_setting(s, "slant_think", None)
                    got = translate.split_retry(lambda xs: ask(client, url, model, xs, think), items, "Slant")
            except gpu.Paused:
                log.info("Slant paused: another program has the GPU")
                break
            except Exception as exc:
                log.warning("Slant stopped: %s", exc)
                break
            stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
            with con:
                for n, a in enumerate(batch):
                    if n in got:
                        lean, est, why, tone, piece, cert, sens = got[n]
                        con.execute("INSERT OR REPLACE INTO article_slants(article_id, lean, establishment, reasons, by, made_at, "
                                    "tone, piece, certainty, sensational) VALUES (?,?,?,?,?,?,?,?,?,?)",
                                    (a["id"], lean, est, why, by, stamp, tone, piece, cert, sens))
                        done += 1
    finally:
        if own:
            client.close()
    return done


# ---------------------------------------------------------------------------------------------- outlets

def best_rows(con, since: str) -> list:
    """One score per article: a hand fix wins, else the newest model score."""
    return con.execute(
        "SELECT s.outlet_id, x.lean, x.establishment FROM article_slants x JOIN articles a ON a.id=x.article_id "
        "JOIN sources s ON s.id=a.source_id WHERE a.seen_at>=? AND x.rowid=(SELECT y.rowid FROM article_slants y "
        "WHERE y.article_id=x.article_id ORDER BY (y.by='fix') DESC, y.made_at DESC LIMIT 1)", (since,)).fetchall()


def outlet_averages(con, s: dict, days: int = 90) -> int:
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    need = int(s.get("slant_min_articles", 10))
    lean: dict[str, list] = {}
    est: dict[str, list] = {}
    for r in best_rows(con, since):
        if r["lean"] is not None:
            lean.setdefault(r["outlet_id"], []).append(r["lean"])
        if r["establishment"] is not None:
            est.setdefault(r["outlet_id"], []).append(r["establishment"])
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")

    def avg(xs):
        return (round(statistics.fmean(xs), 2), round(statistics.pstdev(xs), 2)) if len(xs) >= need else (None, None)

    n = 0
    with con:
        for oid in set(lean) | set(est):
            (l, ls), (e, es) = avg(lean.get(oid, [])), avg(est.get(oid, []))
            cur = con.execute("UPDATE outlets SET lean=?, lean_spread=?, establishment=?, establishment_spread=?, "
                              "slant_by='measured', slant_at=? WHERE id=? AND COALESCE(slant_by,'')<>'fix'",
                              (l, ls, e, es, stamp, oid))
            n += cur.rowcount
    return n


# ---------------------------------------------------------------------------------------------- hand fixes

def fixes_path():
    return config.path("state", "slant_fixes.json")


def load_fixes() -> list[dict]:
    p = fixes_path()
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except ValueError:
        return []


def add_fix(kind: str, target: str, lean, est, note: str = "") -> dict:
    """Written by the Desk (the API never writes the database); the worker imports it."""
    f = {"kind": "outlet" if kind == "outlet" else "article", "id": str(target)[:80],
         "lean": _num(lean) if lean not in ("", None) else None,
         "est": _num(est) if est not in ("", None) else None,
         "clear": lean == "clear", "note": str(note)[:300],
         "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "uid": uuid.uuid4().hex[:12]}
    xs = load_fixes() + [f]
    p = fixes_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(xs, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)
    return f


def import_fixes(con) -> int:
    n = 0
    with con:
        for f in load_fixes():
            key = f"slantfix:{f['kind']}:{f['id']}:{f.get('uid') or f['at']}"
            if con.execute("SELECT 1 FROM testset WHERE key=?", (key,)).fetchone():
                continue
            if f["kind"] == "article":
                a = con.execute("SELECT id, headline, lead FROM articles WHERE id=?", (int(f["id"]),)).fetchone()
                if not a:
                    continue
                before = con.execute("SELECT lean, establishment, by FROM article_slants WHERE article_id=? AND by<>'fix' "
                                     "ORDER BY made_at DESC LIMIT 1", (a["id"],)).fetchone()
                con.execute("INSERT OR REPLACE INTO article_slants(article_id, lean, establishment, reasons, by, made_at) "
                            "VALUES (?,?,?,?,'fix',?)", (a["id"], f["lean"], f["est"], f["note"] or "set by hand", f["at"]))
                cur = con.execute("INSERT INTO fixes(kind, target_kind, target_id, before, after, made_at) VALUES "
                                  "('slant','article',?,?,?,?)", (str(a["id"]), json.dumps(dict(before) if before else None),
                                                                  json.dumps({"lean": f["lean"], "est": f["est"]}), f["at"]))
                con.execute("INSERT INTO testset(kind, day, input, expected, from_fix, key) VALUES ('slant_fix',?,?,?,?,?)",
                            (f["at"][:10], f"{a['headline']}\n{a['lead'] or ''}", json.dumps({"lean": f["lean"], "est": f["est"]}),
                             cur.lastrowid, key))
            else:
                o = con.execute("SELECT id, lean, establishment, slant_by FROM outlets WHERE id=?", (f["id"],)).fetchone()
                if not o:
                    continue
                if f.get("clear"):
                    con.execute("UPDATE outlets SET slant_by='measured' WHERE id=?", (o["id"],))
                else:
                    con.execute("UPDATE outlets SET lean=?, establishment=?, lean_spread=NULL, establishment_spread=NULL, "
                                "slant_by='fix', slant_at=? WHERE id=?", (f["lean"], f["est"], f["at"], o["id"]))
                cur = con.execute("INSERT INTO fixes(kind, target_kind, target_id, before, after, made_at) VALUES "
                                  "('slant','outlet',?,?,?,?)", (o["id"], json.dumps({"lean": o["lean"], "est": o["establishment"]}),
                                                                 json.dumps({"lean": f["lean"], "est": f["est"], "clear": f.get("clear")}),
                                                                 f["at"]))
                con.execute("INSERT INTO testset(kind, day, input, expected, from_fix, key) VALUES ('slant_outlet_fix',?,?,?,?,?)",
                            (f["at"][:10], o["id"], json.dumps({"lean": f["lean"], "est": f["est"]}), cur.lastrowid, key))
            n += 1
    return n


# ---------------------------------------------------------------------------------------------- reading

SIDES = [("left", -9, -0.75), ("centre", -0.75, 0.75), ("right", 0.75, 9)]


def side(v) -> str:
    if v is None:
        return "none"
    return "left" if v <= -0.75 else ("right" if v >= 0.75 else "centre")


def outlets_table(con, country: str = "") -> list[dict]:
    since = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat(timespec="seconds")
    counts = {}
    for r in best_rows(con, since):
        c = counts.setdefault(r["outlet_id"], [0, 0])
        c[0] += 1
        c[1] += r["lean"] is not None
    q = "SELECT id, name, country, languages, ownership, lean, lean_spread, establishment, establishment_spread, slant_by, slant_at FROM outlets"
    rows = con.execute(q + (" WHERE country=?" if country else "") + " ORDER BY country, name", ((country,) if country else ())).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["rated"], d["political"] = counts.get(r["id"], [0, 0])
        out.append(d)
    return out


def outlet_articles(con, oid: str, limit: int = 120) -> list[dict]:
    return [dict(r) for r in con.execute(
        "SELECT a.id, a.headline, a.url, a.language, a.seen_at, x.lean, x.establishment, x.reasons, x.by, "
        "(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1) en "
        "FROM article_slants x JOIN articles a ON a.id=x.article_id JOIN sources s ON s.id=a.source_id "
        "WHERE s.outlet_id=? AND x.rowid=(SELECT y.rowid FROM article_slants y WHERE y.article_id=x.article_id "
        "ORDER BY (y.by='fix') DESC, y.made_at DESC LIMIT 1) ORDER BY a.seen_at DESC LIMIT ?", (oid, limit))]


def article_scores(con, ids: list[int]) -> dict[int, dict]:
    out = {}
    for part in [ids[i:i + 900] for i in range(0, len(ids), 900)]:
        q = ",".join("?" * len(part))
        for r in con.execute(f"SELECT x.article_id, x.lean, x.establishment, x.reasons, x.by, x.tone, x.piece, x.certainty, "
                             f"x.sensational FROM article_slants x WHERE x.article_id IN ({q}) ORDER BY (x.by='fix'), x.made_at", part):
            d = dict(r)
            for k in CODES:                                       # a hand fix sets lean only: keep the model's codes
                if d[k] is None and r["article_id"] in out:
                    d[k] = out[r["article_id"]].get(k)
            out[r["article_id"]] = d       # the last one wins: fixes come last
    return out


CODES = ("tone", "piece", "certainty", "sensational")


def tone_label(v) -> str | None:
    """good / bad / neutral from a tone number (None when not rated)."""
    if v is None:
        return None
    return "good" if v >= 1 else "bad" if v <= -1 else "neutral"


def story_tone(con, sid: int) -> dict | None:
    """Good and bad news in one story: articles rated each way and the average (None when none are rated)."""
    vals = [r[0] for r in con.execute(
        "SELECT (SELECT x.tone FROM article_slants x WHERE x.article_id=sa.article_id AND x.tone IS NOT NULL "
        "ORDER BY x.made_at DESC LIMIT 1) FROM story_articles sa WHERE sa.story_id=?", (sid,)) if r[0] is not None]
    if not vals:
        return None
    avg = round(statistics.fmean(vals), 2)
    return {"good": sum(v >= 1 for v in vals), "bad": sum(v <= -1 for v in vals),
            "neutral": sum(-1 < v < 1 for v in vals), "rated": len(vals), "average": avg, "label": tone_label(avg)}


def storyline_sides(con, lid: int, days_list: list[str]) -> dict:
    """Articles a day in a storyline by the lean of the article (or its outlet's average when the article is not rated)."""
    since = days_list[0] if days_list else "0000"
    per: dict[str, dict[str, int]] = {}
    est: dict[str, list] = {}
    for r in con.execute(
            "SELECT substr(a.seen_at,1,10) d, "
            "(SELECT x.lean FROM article_slants x WHERE x.article_id=a.id ORDER BY (x.by='fix') DESC, x.made_at DESC LIMIT 1) al, "
            "(SELECT x.establishment FROM article_slants x WHERE x.article_id=a.id ORDER BY (x.by='fix') DESC, x.made_at DESC LIMIT 1) ae, "
            "o.lean ol FROM storyline_stories ls JOIN story_articles sa ON sa.story_id=ls.story_id "
            "JOIN articles a ON a.id=sa.article_id JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id "
            "WHERE ls.storyline_id=? AND a.seen_at>=?", (lid, since)):
        v = r["al"] if r["al"] is not None else r["ol"]
        per.setdefault(side(v), {}).setdefault(r["d"], 0)
        per[side(v)][r["d"]] += 1
        if r["ae"] is not None:
            est.setdefault(r["d"], []).append(r["ae"])
    return {"sides": {k: [per.get(k, {}).get(d, 0) for d in days_list] for k in ("left", "centre", "right", "none")},
            "establishment": [round(statistics.fmean(est[d]), 2) if d in est else None for d in days_list]}


def leanings(con, ids: list[int]) -> dict[int, dict]:
    """For a list of articles: its own leaning if measured, else its outlet's average (marked as such),
    and the importance score of the story it is in."""
    own = article_scores(con, ids)
    out: dict[int, dict] = {}
    for part in [ids[i:i + 900] for i in range(0, len(ids), 900)]:
        q = ",".join("?" * len(part))
        for r in con.execute(
                f"SELECT a.id, o.lean, o.establishment, "
                f"(SELECT st.score FROM story_articles sa JOIN stories st ON st.id=sa.story_id WHERE sa.article_id=a.id "
                f" ORDER BY st.score DESC LIMIT 1) score, "
                f"(SELECT sa.story_id FROM story_articles sa WHERE sa.article_id=a.id LIMIT 1) story_id, "
                # home news: the outlet's own country is among the countries the article names (NULL: names none)
                f"CASE WHEN o.country IS NULL OR NOT EXISTS (SELECT 1 FROM mentions m WHERE m.article_id=a.id "
                f" AND m.entity_id LIKE 'country:%') THEN NULL WHEN EXISTS (SELECT 1 FROM mentions m WHERE m.article_id=a.id "
                f" AND m.entity_id='country:'||o.country) THEN 1 ELSE 0 END home "
                f"FROM articles a JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id "
                f"WHERE a.id IN ({q})", part):
            mine = own.get(r["id"]) or {}
            d = {"score": r["score"], "story_id": r["story_id"], "lean": None, "lean_from": None,
                 "est": None, "est_from": None, "why": mine.get("reasons") or "", "fixed": mine.get("by") == "fix",
                 "tone": mine.get("tone"), "tone_label": tone_label(mine.get("tone")), "piece": mine.get("piece"),
                 "certainty": mine.get("certainty"), "sensational": mine.get("sensational"),
                 "home": None if r["home"] is None else bool(r["home"])}
            if mine.get("lean") is not None:
                d["lean"], d["lean_from"] = mine["lean"], "article"
            elif r["lean"] is not None:
                d["lean"], d["lean_from"] = r["lean"], "outlet"
            if mine.get("establishment") is not None:
                d["est"], d["est_from"] = mine["establishment"], "article"
            elif r["establishment"] is not None:
                d["est"], d["est_from"] = r["establishment"], "outlet"
            out[r["id"]] = d
    return out
