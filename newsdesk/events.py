"""Events and claims: what happened in a story, and what each side says about it.

For each story that several outlets carry (most important first), the local model reads a
spread of its articles (different outlets, sides and languages; English where we have it) and
returns:

- events: who did what to whom, where and when, of what kind, with any numbers
  (dead, injured, money, votes ...), and which articles report each one;
- claims: statements that can be checked or disputed: numbers, who is to blame, facts,
  denials and forecasts, each with who said it and which articles carry it. Claims about the
  same thing share a `topic`, so differing versions (a death toll of 12 against 40, "Israel
  struck" against "a Hamas rocket misfired") show side by side with the outlets behind each.

A story is read again once it has grown by `events_again_growth` (new facts come in as it
develops); the old extraction is replaced. Everything is stored with the model and prompt
version. Runs as a heavy step (idle time, quiet hours) and waits while another program has the GPU.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from newsdesk import gpu, score, translate

log = logging.getLogger("newsdesk.events")
PROMPT_VERSION = 1
KINDS = ["attack", "fighting", "protest", "election", "vote", "decision", "agreement", "talks", "statement", "sanction",
         "disaster", "accident", "crime", "court", "economy", "other"]
CLAIM_KINDS = ["number", "blame", "fact", "denial", "forecast"]

SYSTEM = """You pull facts out of news reports about one story. You get numbered articles (outlet, its country, and headline and summary, mostly in English).

Return JSON only:
{"events": [{"summary": "<one line in English: who did what>", "actor": "<who acted>", "action": "<verb phrase>", "target": "<to whom or what, or null>",
  "place": "<place name, or null>", "countries": ["<ISO3 codes>"], "day": "<YYYY-MM-DD or null>", "kind": "<one of: KINDS>",
  "numbers": [{"what": "<e.g. dead, injured, arrested, USD, votes for>", "value": <number>, "unit": "<people, USD, % ... or null>"}],
  "items": [<article numbers that report it>]}],
 "claims": [{"topic": "<short name of what is claimed about, the same words for every version, e.g. 'death toll', 'who fired the missile'>",
  "kind": "<one of: CLAIMS>", "what": "<the claim in one line in English>", "value": <number or null>, "unit": "<or null>",
  "by": "<who says it: a named person, government, army, group, or 'the outlet' when the outlet says it itself>",
  "items": [<article numbers that carry it>]}]}

Rules:
- Only what the articles say. Do not add outside knowledge. Leave a field null when the articles do not give it.
- One event per real happening; most stories have 1-3. Do not list background from the past as a new event.
- Put a number in claims too when outlets or speakers give it (tolls, amounts), so different versions can be compared. Give each version its own claim with the same topic.
- Claims of blame and denials matter most where sides disagree. Keep each "what" short and neutral.
- Use the article numbers you were given."""


def by_tag(model: str) -> str:
    return f"ollama:{model}:events-v{PROMPT_VERSION}"


def waiting(con, s: dict, limit: int) -> list:
    """Stories to read: carried by several outlets, never read or grown since, most important first."""
    grow = float(s.get("events_again_growth", 0.5))
    return con.execute(
        "SELECT id, title, articles, outlets FROM stories WHERE status<>'merged' AND outlets>=? "
        "AND (events_at IS NULL OR articles >= COALESCE(events_articles,0) * (1+?) + 1) "
        "ORDER BY COALESCE(score,0) DESC, outlets DESC, last_seen DESC LIMIT ?",
        (int(s.get("events_min_outlets", 2)), grow, limit)).fetchall()


def pick_articles(con, sid: int, n: int) -> list[dict]:
    """A spread of a story's articles: round-robin over left/centre/right/unrated outlets, one article per
    outlet at a time (newest first within an outlet), so every side and language gets a say."""
    rows = [dict(r) for r in con.execute(
        "SELECT a.id, a.headline, COALESCE(a.lead,'') lead, a.language, a.seen_at, o.id outlet_id, o.name outlet, "
        "o.country, o.lean, o.establishment, "
        "(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1) en_h, "
        "(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='lead' ORDER BY t.made_at DESC LIMIT 1) en_l "
        "FROM story_articles sa JOIN articles a ON a.id=sa.article_id JOIN sources s ON s.id=a.source_id "
        "LEFT JOIN outlets o ON o.id=s.outlet_id WHERE sa.story_id=? AND a.wire_of IS NULL ORDER BY a.seen_at DESC", (sid,))]
    by_outlet: dict[str, list[dict]] = {}
    for r in rows:
        by_outlet.setdefault(r["outlet_id"] or "?", []).append(r)
    lanes: dict[str, list[list[dict]]] = {}
    for arts in by_outlet.values():
        lanes.setdefault(score.lean_side(arts[0]["lean"]), []).append(arts)
    out: list[dict] = []
    while len(out) < n and any(lanes.values()):
        for side in ("left", "centre", "right", "unrated"):
            outs = lanes.get(side) or []
            if not outs:
                continue
            arts = outs.pop(0)
            out.append(arts.pop(0))
            if arts:
                outs.append(arts)          # this outlet again later, after the others
            if len(out) >= n:
                break
    return out


def _num(x):
    try:
        v = float(x)
        return v if v == v else None
    except (TypeError, ValueError):
        return None


def _items(x, n: int) -> list[int]:
    out = []
    for i in x if isinstance(x, list) else []:
        try:
            k = int(i)
        except (TypeError, ValueError):
            continue
        if 0 <= k < n and k not in out:
            out.append(k)
    return out


def _txt(x, most: int = 200) -> str | None:
    if x is None:
        return None
    t = str(x).strip()
    return t[:most] if t and t.lower() not in ("null", "none", "unknown", "n/a") else None


def parse(text: str, n: int) -> dict:
    """The model's JSON, checked: unknown kinds become 'other', bad numbers and item numbers are dropped."""
    try:
        data = json.loads(text)
    except ValueError:
        return {"events": [], "claims": []}
    if not isinstance(data, dict):
        return {"events": [], "claims": []}
    events, claims = [], []
    for e in data.get("events") or []:
        if not isinstance(e, dict) or not _txt(e.get("summary") or e.get("action")):
            continue
        nums = [{"what": _txt(x.get("what"), 60), "value": _num(x.get("value")), "unit": _txt(x.get("unit"), 30)}
                for x in e.get("numbers") or [] if isinstance(x, dict) and _num(x.get("value")) is not None]
        day = _txt(e.get("day"), 10)
        events.append({
            "summary": _txt(e.get("summary") or e.get("action"), 240), "actor": _txt(e.get("actor"), 120),
            "action": _txt(e.get("action"), 160) or _txt(e.get("summary"), 160), "target": _txt(e.get("target"), 120),
            "place": _txt(e.get("place"), 120),
            "countries": [c.upper() for c in e.get("countries") or [] if isinstance(c, str) and len(c) == 3 and c.isalpha()],
            "day": day if day and len(day) == 10 and day[4] == "-" and day[7] == "-" else None,
            "kind": e.get("kind") if e.get("kind") in KINDS else "other",
            "numbers": nums, "items": _items(e.get("items"), n)})
    for c in data.get("claims") or []:
        if not isinstance(c, dict) or not _txt(c.get("what")):
            continue
        claims.append({
            "topic": (_txt(c.get("topic"), 80) or _txt(c.get("what"), 80)).lower(),
            "kind": c.get("kind") if c.get("kind") in CLAIM_KINDS else "fact",
            "what": _txt(c.get("what"), 240), "value": _num(c.get("value")), "unit": _txt(c.get("unit"), 30),
            "by": _txt(c.get("by"), 120), "items": _items(c.get("items"), n)})
    return {"events": events, "claims": claims}


def ask(client, url: str, model: str, arts: list[dict]) -> dict:
    items = [{"i": k, "outlet": a["outlet"] or "?", "country": a["country"] or "?",
              "h": a["en_h"] or a["headline"], "l": ((a["en_l"] if a["en_h"] else a["lead"]) or "")[:600]}
             for k, a in enumerate(arts)]
    system = SYSTEM.replace("KINDS", ", ".join(KINDS)).replace("CLAIMS", ", ".join(CLAIM_KINDS))
    text = translate.chat_json(client, url, model, system, json.dumps({"articles": items}, ensure_ascii=False), ctx=16384)
    return parse(text, len(arts))


def save(con, st, arts: list[dict], got: dict, by: str) -> None:
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    ids = lambda xs: [arts[k]["id"] for k in xs]  # noqa: E731
    outs = lambda xs: sorted({arts[k]["outlet_id"] for k in xs if arts[k]["outlet_id"]})  # noqa: E731
    with con:
        con.execute("DELETE FROM claims WHERE story_id=?", (st["id"],))
        con.execute("DELETE FROM events WHERE story_id=?", (st["id"],))
        for e in got["events"]:
            con.execute(
                "INSERT INTO events(story_id, actor, action, target, place, day, numbers, kind, summary, countries, articles, "
                "made_by, made_at, method_version) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (st["id"], e["actor"], e["action"], e["target"], e["place"], e["day"], json.dumps(e["numbers"]), e["kind"],
                 e["summary"], ",".join(e["countries"]), json.dumps(ids(e["items"])), by, stamp, PROMPT_VERSION))
        for c in got["claims"]:
            first = min((arts[k]["seen_at"] for k in c["items"]), default=None)
            con.execute(
                "INSERT INTO claims(story_id, what, value, unit, claimed_by, first_said, article_id, kind, topic, articles, outlets, made_by) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (st["id"], c["what"], c["value"], c["unit"], c["by"], first, ids(c["items"][:1])[0] if c["items"] else None,
                 c["kind"], c["topic"], json.dumps(ids(c["items"])), json.dumps(outs(c["items"])), by))
        con.execute("UPDATE stories SET events_at=?, events_articles=? WHERE id=?", (stamp, st["articles"], st["id"]))


def run(con, s: dict, client=None) -> int:
    """Read the waiting stories. Returns how many were read."""
    if not s.get("events_on", True) or gpu.paused():
        return 0
    import httpx

    url = s.get("ollama_url", "http://127.0.0.1:11434").rstrip("/")
    own = client is None
    client = client or httpx.Client()
    done = 0
    try:
        model = translate.pick_model(client, url, s.get("events_model", "") or s.get("translate_model", ""))
        if not model:
            log.info("No local model for events (is Ollama running?)")
            return 0
        by = by_tag(model)
        for st in waiting(con, s, int(s.get("events_per_run", 12))):
            arts = pick_articles(con, st["id"], int(s.get("events_articles", 14)))
            if not arts:
                continue
            try:
                with gpu.GUARD.using(client, model, "chat", url):
                    got = ask(client, url, model, arts)
            except gpu.Paused:
                log.info("Events paused: another program has the GPU")
                break
            except Exception as exc:
                log.warning("Events stopped: %s", exc)
                break
            save(con, st, arts, got, by)
            done += 1
    finally:
        if own:
            client.close()
    return done


# ---------------------------------------------------------------------------------------------- reading

def _outlets(con, ids: set[str]) -> dict[str, dict]:
    if not ids:
        return {}
    q = ",".join("?" * len(ids))
    return {r["id"]: dict(r) for r in con.execute(
        f"SELECT id, name, country, ownership, lean, establishment FROM outlets WHERE id IN ({q})", list(ids))}


def for_story(con, sid: int) -> dict:
    """Events, and claims grouped by topic with the outlets (and their sides) behind each version."""
    evs = [dict(r) for r in con.execute(
        "SELECT id, summary, actor, action, target, place, day, kind, numbers, countries, articles, made_by, made_at "
        "FROM events WHERE story_id=? ORDER BY COALESCE(day,'9999'), id", (sid,))]
    for e in evs:
        e["numbers"] = json.loads(e["numbers"] or "[]")
        e["articles"] = json.loads(e["articles"] or "[]")
    cls = [dict(r) for r in con.execute(
        "SELECT id, topic, kind, what, value, unit, claimed_by, first_said, articles, outlets FROM claims WHERE story_id=? "
        "ORDER BY topic, first_said", (sid,))]
    oids: set[str] = set()
    for c in cls:
        c["articles"] = json.loads(c["articles"] or "[]")
        c["outlets"] = json.loads(c["outlets"] or "[]")
        oids |= set(c["outlets"])
    outs = _outlets(con, oids)
    topics: dict[str, list[dict]] = {}
    for c in cls:
        c["outlet_info"] = [outs[o] for o in c["outlets"] if o in outs]
        c["sides"] = sorted({score.lean_side(o["lean"]) for o in c["outlet_info"]})
        topics.setdefault(c["topic"], []).append(c)
    disputed = [t for t, vs in topics.items() if differ(vs)]
    return {"events": evs, "topics": topics, "disputed": disputed}


def differ(versions: list[dict]) -> bool:
    """Do these claims on one topic disagree? Numbers more than 10% apart, or a blame claim beside a denial
    or another blame naming someone else."""
    vals = [v["value"] for v in versions if v["value"] is not None]
    if len(vals) >= 2 and max(vals) > 0 and (max(vals) - min(vals)) / max(vals) > 0.10:
        return True
    kinds = {v["kind"] for v in versions}
    if "denial" in kinds and kinds - {"denial"}:
        return True
    blames = {(v["what"] or "").lower() for v in versions if v["kind"] == "blame"}
    return len(blames) >= 2


def latest(con, days: int = 7, kind: str = "", country: str = "", limit: int = 200) -> list[dict]:
    where, args = ["COALESCE(e.day, substr(e.made_at,1,10))>=date('now', ?)"], [f"-{int(days)} days"]
    if kind:
        where.append("e.kind=?")
        args.append(kind)
    if country:
        where.append("(','||e.countries||',') LIKE ?")
        args.append(f"%,{country.upper()},%")
    rows = [dict(r) for r in con.execute(
        f"SELECT e.id, e.story_id, e.summary, e.kind, e.place, e.day, e.numbers, e.countries, st.title, st.score, st.outlets, "
        f"(SELECT COUNT(DISTINCT c.topic) FROM claims c WHERE c.story_id=e.story_id) topics "
        f"FROM events e JOIN stories st ON st.id=e.story_id WHERE {' AND '.join(where)} "
        f"ORDER BY COALESCE(e.day, substr(e.made_at,1,10)) DESC, COALESCE(st.score,0) DESC LIMIT ?", (*args, limit))]
    for r in rows:
        r["numbers"] = json.loads(r["numbers"] or "[]")
    return rows


def storyline_timeline(con, lid: int, days: int = 90) -> list[dict]:
    rows = [dict(r) for r in con.execute(
        "SELECT e.id, e.story_id, e.summary, e.kind, e.place, e.day, e.numbers, st.title, st.score, st.outlets "
        "FROM storyline_stories ls JOIN events e ON e.story_id=ls.story_id JOIN stories st ON st.id=e.story_id "
        "WHERE ls.storyline_id=? AND COALESCE(e.day, substr(e.made_at,1,10))>=date('now', ?) "
        "ORDER BY COALESCE(e.day, substr(e.made_at,1,10)), COALESCE(st.score,0) DESC", (lid, f"-{int(days)} days"))]
    for r in rows:
        r["numbers"] = json.loads(r["numbers"] or "[]")
    return rows
