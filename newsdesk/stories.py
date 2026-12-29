"""Reading stories and storylines for the Desk pages (the worker makes them, see group.py).

Marks: on the Check page a story can be marked "good" (one event) or "mixed" (more than one
event lumped together). Marks go to state/story_marks.json (the worker is the only writer of
the database); they give the purity number and become test cases for later methods.
"""

from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone

from newsdesk import company, config, slant


def _since(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def marks_path():
    return config.path("state", "story_marks.json")


def load_marks() -> dict[str, dict]:
    p = marks_path()
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        return {}


def set_mark(sid: int, mark: str, title: str = "") -> None:
    m = load_marks()
    if mark == "clear":
        m.pop(str(sid), None)
    elif mark in ("good", "mixed"):
        m[str(sid)] = {"mark": mark, "title": title[:200], "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    p = marks_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(m, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


COVERED = {  # who carries it: conditions on the outlets counted in stories.sides (see score.py)
    "": "",
    "both": "json_extract(st.sides,'$.lean.left')>0 AND json_extract(st.sides,'$.lean.right')>0",
    "left": "json_extract(st.sides,'$.lean.left')>0 AND json_extract(st.sides,'$.lean.right')=0",
    "right": "json_extract(st.sides,'$.lean.right')>0 AND json_extract(st.sides,'$.lean.left')=0",
    "est_both": "json_extract(st.sides,'$.est.against')>0 AND json_extract(st.sides,'$.est.official')>0",
    "official": "json_extract(st.sides,'$.est.official')>0 AND json_extract(st.sides,'$.est.against')=0",
    "against": "json_extract(st.sides,'$.est.against')>0 AND json_extract(st.sides,'$.est.official')=0",
}
COVERED_NAMES = [("", "Carried by anyone"), ("both", "Both left and right outlets"), ("left", "Left outlets, no right"),
                 ("right", "Right outlets, no left"), ("est_both", "Both establishment and non-establishment"),
                 ("official", "Establishment only"), ("against", "Non-establishment only")]
SORTS = {"score": "COALESCE(st.score,0) DESC, st.outlets DESC", "outlets": "st.outlets DESC, st.articles DESC",
         "newest": "st.last_seen DESC"}


def list_stories(con, days: float = 2, min_outlets: int = 2, country: str = "", line: int = 0, q: str = "",
                 limit: int = 150, covered: str = "", sort: str = "score", min_score: float = 0, theme: str = "",
                 entity: str = "", moving: bool = False) -> dict:
    where = ["st.status<>'merged'", "st.last_seen>=?", "st.outlets>=?"]
    args: list = [_since(days), min_outlets]
    if entity:
        where.append("EXISTS (SELECT 1 FROM story_entities x WHERE x.story_id=st.id AND x.entity_id=?)")
        args.append(entity)
    if moving:
        where.append("st.market_moving=1")
    if theme:
        where.append("(','||st.themes||',') LIKE ?")
        args.append(f"%,{theme},%")
    if COVERED.get(covered):
        where.append(COVERED[covered])
    if min_score:
        where.append("st.score>=?")
        args.append(min_score)
    if country:
        where.append("(','||st.countries||',') LIKE ?")
        args.append(f"%,{country},%")
    if line:
        where.append("EXISTS (SELECT 1 FROM storyline_stories x WHERE x.story_id=st.id AND x.storyline_id=?)")
        args.append(line)
    if q:
        where.append("st.title LIKE ?")
        args.append(f"%{q}%")
    w = " AND ".join(where)
    rows = con.execute(
        f"SELECT st.id, st.title, st.status, st.countries, st.first_seen, st.last_seen, st.articles, st.outlets, st.languages, "
        f"st.score, st.sides, st.themes, st.market_moving, st.started_at, "
        f"(SELECT group_concat(e.name, '|') FROM story_entities x JOIN entities e ON e.id=x.entity_id WHERE x.story_id=st.id) entity_names, "
        f"l.id line_id, l.title line_title, l.pilot FROM stories st "
        # one storyline per story (a story can sit in two), so a story is never listed twice
        f"LEFT JOIN storylines l ON l.id=(SELECT ls.storyline_id FROM storyline_stories ls JOIN storylines l2 "
        f"ON l2.id=ls.storyline_id WHERE ls.story_id=st.id ORDER BY l2.pilot DESC, ls.storyline_id LIMIT 1) "
        f"WHERE {w} ORDER BY {SORTS.get(sort, SORTS['score'])}, st.last_seen DESC LIMIT ?", (*args, limit)).fetchall()
    t = con.execute(f"SELECT COUNT(*) n, SUM(st.articles) a FROM stories st WHERE {w}", args).fetchone()
    allt = con.execute("SELECT COUNT(*) n, SUM(outlets>=2) multi, SUM(outlets>=5) wide FROM stories "
                       "WHERE status<>'merged' AND last_seen>=?", (_since(days),)).fetchone()
    out_rows = []
    for r in rows:
        d = dict(r)
        d["sides"] = json.loads(d["sides"]) if d["sides"] else None
        d["company_news"] = company.for_story(con, d["id"])
        d["tone"] = slant.story_tone(con, d["id"])
        out_rows.append(d)
    return {"rows": out_rows, "total": t["n"], "articles": t["a"] or 0,
            "all": allt["n"], "multi": allt["multi"] or 0, "wide": allt["wide"] or 0}


LISTED = 500             # articles listed for one story, newest first; the counts are over all of them


def story(con, sid: int) -> dict | None:
    st = con.execute("SELECT st.*, l.id line_id, l.title line_title FROM stories st LEFT JOIN storyline_stories ls "
                     "ON ls.story_id=st.id LEFT JOIN storylines l ON l.id=ls.storyline_id WHERE st.id=?", (sid,)).fetchone()
    if not st:
        return None
    if st["status"] == "merged" and st["merged_into"]:
        return {"merged_into": st["merged_into"]}
    arts = con.execute(
        "SELECT a.language, a.seen_at, o.name outlet, o.ownership, o.country outlet_country, o.id outlet_id, o.lean outlet_lean, "
        "o.establishment outlet_est FROM story_articles sa JOIN articles a ON a.id=sa.article_id JOIN sources s ON s.id=a.source_id "
        "LEFT JOIN outlets o ON o.id=s.outlet_id WHERE sa.story_id=?", (sid,)).fetchall()
    listed = con.execute(
        "SELECT a.id, a.headline, a.url, a.language, a.seen_at, a.wire_of, a.unchecked, sa.distance, o.name outlet, o.ownership, "
        "o.country outlet_country, o.id outlet_id, o.lean outlet_lean, o.establishment outlet_est, "
        "(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1) en "
        "FROM story_articles sa JOIN articles a ON a.id=sa.article_id JOIN sources s ON s.id=a.source_id "
        "LEFT JOIN outlets o ON o.id=s.outlet_id WHERE sa.story_id=? ORDER BY a.seen_at DESC, a.id DESC LIMIT ?", (sid, LISTED)).fetchall()
    by = lambda k: sorted(_count(arts, k).items(), key=lambda kv: -kv[1])
    hours: dict[str, int] = {}
    for a in arts:
        h = (a["seen_at"] or "")[:13]
        hours[h] = hours.get(h, 0) + 1
    from newsdesk import score
    outlets: dict[str, dict] = {}
    for a in arts:
        o = outlets.setdefault(a["outlet_id"] or "?", {"id": a["outlet_id"], "name": a["outlet"] or "?", "n": 0,
                                                     "lean": a["outlet_lean"], "est": a["outlet_est"],
                                                     "country": a["outlet_country"], "ownership": a["ownership"]})
        o["n"] += 1
    by_lean: dict[str, list] = {k: [] for k in ("left", "centre", "right", "unrated")}
    by_est: dict[str, list] = {k: [] for k in ("against", "middle", "official", "unrated")}
    for o in sorted(outlets.values(), key=lambda o: -o["n"]):
        by_lean[score.lean_side(o["lean"])].append(o)
        by_est[score.est_side(o["est"])].append(o)
    std = dict(st)
    std["sides"] = json.loads(std["sides"]) if std.get("sides") else None
    ents = con.execute("SELECT e.id, e.kind, e.name FROM story_entities x JOIN entities e ON e.id=x.entity_id "
                       "WHERE x.story_id=? ORDER BY x.articles DESC", (sid,)).fetchall()
    std["entities"] = [dict(r) for r in ents]
    std["entity_names"] = "|".join(r["name"] for r in ents)
    return {"story": std, "articles": [dict(a) for a in listed], "company_news": company.for_story(con, sid), "tone": slant.story_tone(con, sid), "languages": by("language"),
            "by_lean": by_lean, "by_est": by_est, "score": score.latest_parts(con, sid),
            "score_history": score.history(con, sid),
            "ownership": by("ownership"), "from": by("outlet_country"), "hours": sorted(hours.items()),
            "mark": load_marks().get(str(sid))}


def _count(rows, key) -> dict:
    out: dict = {}
    for r in rows:
        k = r[key] or "?"
        out[k] = out.get(k, 0) + 1
    return out


def list_storylines(con, days: int = 30) -> dict:
    since = _since(days)
    rows = con.execute(
        "SELECT l.id, l.title, l.pilot, l.kind, l.countries, l.opened, COUNT(DISTINCT ls.story_id) stories, "
        "COALESCE(SUM(st.articles),0) articles, MAX(st.last_seen) last_seen FROM storylines l "
        "LEFT JOIN storyline_stories ls ON ls.storyline_id=l.id LEFT JOIN stories st ON st.id=ls.story_id AND st.last_seen>=? "
        "GROUP BY l.id ORDER BY l.pilot DESC, articles DESC LIMIT 200", (since,)).fetchall()
    days_list = [(datetime.now(timezone.utc) - timedelta(days=d)).date().isoformat() for d in range(days - 1, -1, -1)]
    per = {}
    for r in con.execute(
            "SELECT ls.storyline_id l, substr(a.seen_at,1,10) d, COUNT(*) n FROM storyline_stories ls "
            "JOIN story_articles sa ON sa.story_id=ls.story_id JOIN articles a ON a.id=sa.article_id "
            "WHERE a.seen_at>=? GROUP BY 1,2", (since,)):
        per.setdefault(r["l"], {})[r["d"]] = r["n"]
    out = []
    for r in rows:
        d = dict(r)
        d["per_day"] = [per.get(r["id"], {}).get(x, 0) for x in days_list]
        out.append(d)
    return {"rows": out, "days": days_list}


def storyline(con, lid: int, days: int = 90) -> dict | None:
    l = con.execute("SELECT * FROM storylines WHERE id=?", (lid,)).fetchone()
    if not l:
        return None
    since = _since(days)
    days_list = [(datetime.now(timezone.utc) - timedelta(days=d)).date().isoformat() for d in range(days - 1, -1, -1)]
    arts, outs = {}, {}
    for r in con.execute(
            "SELECT substr(a.seen_at,1,10) d, COUNT(*) n, COUNT(DISTINCT s.outlet_id) o FROM storyline_stories ls "
            "JOIN story_articles sa ON sa.story_id=ls.story_id JOIN articles a ON a.id=sa.article_id "
            "JOIN sources s ON s.id=a.source_id WHERE ls.storyline_id=? AND a.seen_at>=? GROUP BY 1", (lid, since)):
        arts[r["d"]], outs[r["d"]] = r["n"], r["o"]
    own = {}
    for r in con.execute(
            "SELECT substr(a.seen_at,1,10) d, COALESCE(o.ownership,'unknown') w, COUNT(*) n FROM storyline_stories ls "
            "JOIN story_articles sa ON sa.story_id=ls.story_id JOIN articles a ON a.id=sa.article_id "
            "JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id "
            "WHERE ls.storyline_id=? AND a.seen_at>=? GROUP BY 1,2", (lid, since)):
        own.setdefault(r["w"], {})[r["d"]] = r["n"]
    stories = con.execute(
        "SELECT st.id, st.title, st.first_seen, st.last_seen, st.articles, st.outlets, st.languages, st.countries, st.status "
        "FROM storyline_stories ls JOIN stories st ON st.id=ls.story_id WHERE ls.storyline_id=? "
        "ORDER BY st.first_seen DESC LIMIT 300", (lid,)).fetchall()
    return {"line": dict(l), "days": days_list, "articles": [arts.get(d, 0) for d in days_list],
            "outlets": [outs.get(d, 0) for d in days_list],
            "ownership": {k: [v.get(d, 0) for d in days_list] for k, v in own.items()},
            "stories": [dict(s) for s in stories]}


def check(con, s: dict, days: int = 14) -> dict:
    at = float(s.get("wiki_match", 0.70))
    since = (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
    per = con.execute(
        "SELECT t.day, COUNT(*) items, SUM(w.sim>=?) found, SUM(w.sim>=? AND w.rank<=50) top50 FROM testset t "
        "LEFT JOIN wiki_matches w ON w.key=t.key WHERE t.kind='wiki_current_events' AND t.day>=? "
        "GROUP BY t.day ORDER BY t.day", (at, at, since)).fetchall()
    missed = con.execute(
        "SELECT t.day, t.input, w.sim, st.id story_id, st.title FROM testset t JOIN wiki_matches w ON w.key=t.key "
        "LEFT JOIN stories st ON st.id=w.story_id WHERE t.day>=? AND w.sim<? ORDER BY t.day DESC, w.sim DESC LIMIT 60",
        (since, at)).fetchall()
    found = con.execute(
        "SELECT t.day, t.input, w.sim, w.rank, st.id story_id, st.title, st.outlets FROM testset t JOIN wiki_matches w "
        "ON w.key=t.key JOIN stories st ON st.id=w.story_id WHERE t.day>=? AND w.sim>=? ORDER BY t.day DESC, w.rank LIMIT 60",
        (since, at)).fetchall()
    marks = load_marks()
    good = sum(1 for m in marks.values() if m.get("mark") == "good")
    mixed = sum(1 for m in marks.values() if m.get("mark") == "mixed")
    pool = [dict(r) for r in con.execute(
        "SELECT id, title, articles, outlets, languages, countries FROM stories WHERE status<>'merged' AND outlets>=3 "
        "AND last_seen>=? ORDER BY id DESC LIMIT 400", (_since(3),))]
    pool = [p for p in pool if str(p["id"]) not in marks]
    random.Random(datetime.now(timezone.utc).strftime("%Y%m%d%H")).shuffle(pool)
    items = sum(r["items"] for r in per)
    f = sum(r["found"] or 0 for r in per)
    t50 = sum(r["top50"] or 0 for r in per)
    return {"per_day": [dict(r) for r in per], "missed": [dict(r) for r in missed], "found": [dict(r) for r in found],
            "items": items, "found_n": f, "top50_n": t50, "checked": sum(1 for r in per for _ in [0] if r["found"] is not None),
            "good": good, "mixed": mixed, "sample": pool[:10], "match_at": at}
