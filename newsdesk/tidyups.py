"""Smaller tools: Merge and Split on story pages, Watch a storyline, the translation check, whole-article
translation in idle time, and names in every language from Wikidata.

Merge, Split and Watch. The Desk never writes the database: a press is saved to state/desk_requests.json and the
worker applies it within a couple of minutes (step "requests"). Each merge and split is logged in `fixes` (kept to
tune the grouping thresholds) and the story counts are worked out again.

Translation check. Where GDELT's English headline and ours differ a lot (fewer than CHECK_SHARED of their words in
common), the article is flagged, so a bad translation is easy to spot.

Whole articles. Kept full texts (stories above the interest level) in other languages are translated paragraph by
paragraph in idle time, a few articles a run, so the reader opens them in English at once (see reader.py).

Wikidata names. Once a month, people, organisations and companies named in 20+ articles are looked up on Wikidata
by their English name (the item with most Wikipedia pages wins); their names in the languages we collect (labels,
and longer aliases) are saved to state/wikidata_names.json and added to the name finder, so tagging works beyond
English. One small query per 100 names; stops at the first refusal.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone

from newsdesk import config, group

log = logging.getLogger("newsdesk.tidyups")
CHECK_SHARED = 0.25
WIKIDATA_EVERY_DAYS = 30
WIKIDATA_LEAST = 20
WIKIDATA_BATCH = 100
WIKIDATA_MAX = 600
SPARQL = "https://query.wikidata.org/sparql"
FULL_PER_RUN = 3


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ------------------------------------------------------------------------------------------- requests from the Desk

def requests_path():
    return config.path("state", "desk_requests.json")


def load_requests() -> list[dict]:
    try:
        d = json.loads(requests_path().read_text(encoding="utf-8"))
        return d if isinstance(d, list) else []
    except (OSError, ValueError):
        return []


def add_request(kind: str, **kw) -> dict:
    """Written by the Desk; applied by the worker."""
    r = {"kind": kind, **kw, "at": _now(), "uid": uuid.uuid4().hex[:12]}
    requests_path().write_text(json.dumps(load_requests() + [r]), encoding="utf-8")
    return r


def pending(kind: str = "") -> list[dict]:
    return [r for r in load_requests() if not kind or r["kind"] == kind]


def _story_vec(con, sid: int) -> None:
    import numpy as np
    vs = [group.unpack16(r[0]) for r in con.execute(
        "SELECT v.v FROM vec.avec v JOIN story_articles sa ON sa.article_id=v.article_id WHERE sa.story_id=?", (sid,))]
    if vs:
        con.execute("INSERT OR REPLACE INTO vec.svec(story_id, v, n) VALUES (?,?,?)",
                    (sid, group.pack32(np.sum(vs, axis=0)), len(vs)))


def merge(con, keep: int, other: int) -> bool:
    if keep == other:
        return False
    a = con.execute("SELECT id FROM stories WHERE id=? AND status<>'merged'", (keep,)).fetchone()
    b = con.execute("SELECT id, title FROM stories WHERE id=? AND status<>'merged'", (other,)).fetchone()
    if not a or not b:
        return False
    group.attach(con)
    con.execute("INSERT OR IGNORE INTO story_articles(story_id, article_id, distance, sampled) "
                "SELECT ?, article_id, distance, sampled FROM story_articles WHERE story_id=?", (keep, other))
    con.execute("DELETE FROM story_articles WHERE story_id=?", (other,))
    con.execute("DELETE FROM storyline_stories WHERE story_id=?", (other,))
    con.execute("UPDATE stories SET status='merged', merged_into=? WHERE id=?", (keep, other))
    con.execute("DELETE FROM vec.svec WHERE story_id=?", (other,))
    _story_vec(con, keep)
    group.refresh(con, {keep})
    con.execute("INSERT INTO fixes(kind, target_kind, target_id, before, after, made_at) VALUES ('merge','story',?,?,?,?)",
                (str(keep), json.dumps({"other": other, "title": b["title"]}), json.dumps({"into": keep}), _now()))
    return True


def split(con, sid: int, article_ids: list[int]) -> int | None:
    have = {r[0] for r in con.execute("SELECT article_id FROM story_articles WHERE story_id=?", (sid,))}
    move = [a for a in article_ids if a in have]
    if not move or len(move) == len(have):
        return None
    group.attach(con)
    new = con.execute("INSERT INTO stories(title, status, method_version) VALUES ('(split)', 'open', ?)", (group.METHOD,)).lastrowid
    for part in group.chunks(move):
        q = ",".join("?" * len(part))
        con.execute(f"UPDATE story_articles SET story_id=? WHERE story_id=? AND article_id IN ({q})", (new, sid, *part))
    for x in (sid, new):
        _story_vec(con, x)
    group.refresh(con, {sid, new})
    con.execute("INSERT INTO fixes(kind, target_kind, target_id, before, after, made_at) VALUES ('split','story',?,?,?,?)",
                (str(sid), json.dumps({"articles": sorted(move)}), json.dumps({"new_story": new}), _now()))
    return new


def apply_requests(con, s: dict | None = None) -> int:
    reqs = load_requests()
    if not reqs:
        return 0
    done = 0
    for r in reqs:
        try:
            with con:
                if r["kind"] == "merge":
                    merge(con, int(r["keep"]), int(r["other"]))
                elif r["kind"] == "split":
                    split(con, int(r["story"]), [int(x) for x in r["articles"]])
                elif r["kind"] == "person_reject":
                    from newsdesk import learn
                    learn.reject(con, str(r["entity"]))
                    learn.write_names(con)
                elif r["kind"] == "person_merge":
                    from newsdesk import learn
                    learn.merge(con, str(r["keep"]), str(r["other"]))
                    learn.write_names(con)
                elif r["kind"] == "person_pick":
                    from newsdesk import learn
                    learn.repick(con, str(r["entity"]), str(r["qid"]))
                    learn.write_names(con)
                elif r["kind"] == "watch":
                    con.execute("UPDATE storylines SET watched=? WHERE id=?", (1 if r["on"] else 0, int(r["storyline"])))
            done += 1
        except (KeyError, TypeError, ValueError) as exc:
            log.warning("A Desk request was skipped: %s", exc)
    left = [r for r in load_requests() if r["uid"] not in {x["uid"] for x in reqs}]   # pressed while we worked
    requests_path().write_text(json.dumps(left), encoding="utf-8")
    return done


# ------------------------------------------------------------------------------------------- translation check

WORD = re.compile(r"[^\W\d_]{3,}", re.UNICODE)
STOP = {"the", "and", "for", "with", "from", "that", "this", "after", "over", "into", "are", "was", "were", "has", "have", "its"}


def _words(t: str) -> set[str]:
    return {w.lower() for w in WORD.findall(t or "")} - STOP


def differs(a: str, b: str) -> bool:
    wa, wb = _words(a), _words(b)
    if not wa or not wb:
        return False
    return len(wa & wb) / min(len(wa), len(wb)) < CHECK_SHARED


def check_translations(con, ids: list[int] | None = None, days: int = 7, limit: int = 200) -> list[dict]:
    """Headlines where GDELT's translation and ours differ a lot (for these articles, or the last few days)."""
    q = ("SELECT a.id, a.headline, a.language, a.seen_at, o.name outlet, g.text gdelt, m.text ours, m.by FROM articles a "
         "JOIN translations g ON g.article_id=a.id AND g.field='headline' AND g.by='gdelt' "
         "JOIN translations m ON m.article_id=a.id AND m.field='headline' AND m.by<>'gdelt' "
         "JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id ")
    if ids is not None:
        out = []
        for part in group.chunks(ids):
            out += con.execute(q + f"WHERE a.id IN ({','.join('?' * len(part))})", part).fetchall()
        rows = out
    else:
        rows = con.execute(q + "WHERE a.seen_at>=? ORDER BY a.seen_at DESC LIMIT 5000",
                           ((datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds"),)).fetchall()
    return [dict(r) for r in rows if differs(r["gdelt"], r["ours"])][:limit]


# ------------------------------------------------------------------------------------------- whole articles in English

def translate_full(con, s: dict, client=None) -> int:
    """Translate a few kept full texts in other languages (heavy step). Returns articles finished."""
    from newsdesk import gpu, reader
    if not s.get("full_translate_on", True) or gpu.paused():
        return 0
    done = 0
    rows = con.execute("SELECT id FROM articles WHERE keep_full=1 AND full_at IS NOT NULL AND body IS NOT NULL "
                       "AND COALESCE(language,'en')<>'en' ORDER BY seen_at DESC LIMIT 200").fetchall()
    for (aid,) in rows:
        if done >= FULL_PER_RUN or gpu.paused():
            break
        a = reader.article(con, aid)
        st = reader.status(a)
        if st["state"] == "done" and st["translated"] >= st["total"]:
            continue
        paras = (reader.load(aid) or {}).get("paras") or [{"orig": p, "en": None} for p in reader.paragraphs(a["body"])]
        if not paras:
            continue
        reader.translate_paras(aid, a["language"], paras, s, client, stop_when_paused=True)
        st = reader.status(a)
        if st["state"] == "done":
            done += 1
        else:
            break
    return done


# ------------------------------------------------------------------------------------------- Wikidata names

def wikidata_path():
    return config.path("state", "wikidata_names.json")


def wikidata_names() -> dict:
    try:
        return json.loads(wikidata_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _sparql(http, query: str) -> list[dict] | None:
    from newsdesk import collect
    r = http.post(SPARQL, data={"query": query}, timeout=60,
                  headers={"User-Agent": collect.USER_AGENT, "Accept": "application/sparql-results+json"})
    if r.status_code != 200:
        log.info("Wikidata said %s; stopping until next month", r.status_code)
        return None
    return r.json().get("results", {}).get("bindings", [])


def _q(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"@en'


def wikidata(con, s: dict, http=None, now: datetime | None = None) -> int:
    """Monthly: names in other languages for the most-named people, organisations and companies. Returns names saved."""
    if not s.get("wikidata_names_on", True):
        return 0
    now = now or datetime.now(timezone.utc)
    cur = wikidata_names()
    if cur.get("made_at") and (now - datetime.fromisoformat(cur["made_at"])).days < WIKIDATA_EVERY_DAYS:
        return 0
    langs = sorted({r[0] for r in con.execute(
        "SELECT DISTINCT language FROM articles WHERE seen_at>=? AND language IS NOT NULL AND language<>'en'",
        ((now - timedelta(days=30)).isoformat(timespec="seconds"),)) if re.fullmatch(r"[a-z]{2,3}", r[0] or "")})
    ents = con.execute(
        "SELECT e.id, e.name FROM entities e JOIN mentions m ON m.entity_id=e.id WHERE e.kind IN ('person','org','company') "
        "GROUP BY e.id HAVING COUNT(*)>=? ORDER BY COUNT(*) DESC LIMIT ?", (WIKIDATA_LEAST, WIKIDATA_MAX)).fetchall()
    if not ents or not langs:
        return 0
    import httpx
    own = http is None
    http = http or httpx.Client()
    out: dict[str, dict[str, list[str]]] = {}
    try:
        for i in range(0, len(ents), WIKIDATA_BATCH):
            part = ents[i:i + WIKIDATA_BATCH]
            by_name = {e["name"]: e["id"] for e in part}
            q1 = ("SELECT ?name ?item ?n WHERE { VALUES ?name { " + " ".join(_q(n) for n in by_name) + " } "
                  "?item rdfs:label ?name ; wikibase:sitelinks ?n . }")
            rows = _sparql(http, q1)
            if rows is None:
                break
            best: dict[str, tuple[int, str]] = {}
            for r in rows:
                n, item, links = r["name"]["value"], r["item"]["value"].rsplit("/", 1)[-1], int(r["n"]["value"])
                if n not in best or links > best[n][0]:
                    best[n] = (links, item)
            items = {item: by_name[n] for n, (links, item) in best.items() if links >= 3}
            if not items:
                continue
            q2 = ("SELECT ?item ?label ?alias WHERE { VALUES ?item { " + " ".join(f"wd:{x}" for x in items) + " } "
                  "{ ?item rdfs:label ?label } UNION { ?item skos:altLabel ?alias } "
                  "FILTER(LANG(COALESCE(?label, ?alias)) IN (" + ",".join(f'"{l}"' for l in langs) + ")) }")
            rows = _sparql(http, q2)
            if rows is None:
                break
            for r in rows:
                eid = items.get(r["item"]["value"].rsplit("/", 1)[-1])
                x = r.get("label") or r.get("alias")
                if not eid or not x:
                    continue
                text, lang = x["value"].strip(), x.get("xml:lang", "")
                if len(text) < 4 or ("alias" in r and len(text) < 6) or text.isupper() and len(text) <= 5:
                    continue                    # short names and acronyms match too much
                out.setdefault(eid, {}).setdefault(lang, [])
                if text not in out[eid][lang]:
                    out[eid][lang].append(text)
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        log.info("Wikidata names not read: %s", exc)
    finally:
        if own:
            http.close()
    if not out:
        return 0
    wikidata_path().write_text(json.dumps({"made_at": now.isoformat(timespec="seconds"), "langs": langs, "names": out},
                                          ensure_ascii=False), encoding="utf-8")
    return sum(len(v) for e in out.values() for v in e.values())
