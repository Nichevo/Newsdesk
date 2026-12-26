"""A fixed set of hand-scored articles that every slant prompt is checked against.

The model's slant numbers are only as good as the prompt, and a prompt change can move them a lot (prompt v2 left
the lean empty on half the articles v1 had rated). So Newsdesk keeps one frozen set of about SET_SIZE articles:

1. The worker picks them once, at its first slant step (or Leaning > Prompt check > Pick): a spread of outlets, countries, languages and the
   model's own numbers, at most PER_OUTLET from one outlet. Their text is copied into the set file, so trimming
   old articles never changes the set.
2. Optionally, you score some by hand: lean and stance to power, -3 to +3, or "no angle".
3. The worker rates the set with every model and prompt version it uses (a few seconds of the slant step), and
   keeps those numbers apart from the live ratings.
4. The report compares each model and prompt with the one before it on the same articles (so a prompt change
   that moves the ratings shows at once, with no hand scoring needed), and with your scores where there are
   any: exact (within half a point), one step off,
   further off, a different side (left / centre / right as the side bars count them, SIDE_AT 0.75), and
   "no angle" on one side only.

Files (the set: whichever picks it first; your scores: the Desk; the runs: only the worker):
  state/slant_check.json       {"made_at", "items": [{id, outlet, country, h, l}], "scores": {id: {lean, est, at}}}
  state/slant_check_runs.json  {"<model and prompt>": {"at", "got": {id: [lean, est]}}}
"""

from __future__ import annotations

import json
import logging
import random
from datetime import datetime, timedelta, timezone

from newsdesk import config, gpu, slant, translate

log = logging.getLogger("newsdesk.slantcheck")
SET_SIZE = 40
PER_OUTLET = 2
SIDE_AT = 0.75


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read(name: str) -> dict:
    p = config.path("state", name)
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(name: str, d: dict) -> None:
    p = config.path("state", name)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def load() -> dict:
    return _read("slant_check.json")


def runs() -> dict:
    return _read("slant_check_runs.json")


def pick(con, n: int = SET_SIZE, days: int = 30, seed: int | None = None) -> dict:
    """Choose the set once: rated articles with English text, spread over the model's lean and stance numbers
    (including "no angle"), outlets, countries and languages. Does nothing when a set exists."""
    have = load()
    if have.get("items"):
        return have
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    rows = con.execute(
        "SELECT a.id, a.language, a.headline, COALESCE(a.lead,'') lead, o.id oid, o.name outlet, o.country, x.lean, x.establishment, "
        "(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1) en_h, "
        "(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='lead' ORDER BY t.made_at DESC LIMIT 1) en_l "
        "FROM article_slants x JOIN articles a ON a.id=x.article_id JOIN sources s ON s.id=a.source_id "
        "LEFT JOIN outlets o ON o.id=s.outlet_id WHERE x.by<>'fix' AND a.wire_of IS NULL AND a.seen_at>=? "
        "AND x.made_at=(SELECT MAX(y.made_at) FROM article_slants y WHERE y.article_id=a.id AND y.by<>'fix')", (since,)).fetchall()
    rows = [r for r in rows if r["language"] == "en" or r["en_h"]]
    rng = random.Random(seed)
    rng.shuffle(rows)

    def bucket(r):
        lean = "none" if r["lean"] is None else str(max(-2, min(2, round(r["lean"]))))
        est = "none" if r["establishment"] is None else str(max(-2, min(2, round(r["establishment"]))))
        return lean, est
    by: dict[tuple, list] = {}
    for r in rows:
        by.setdefault(bucket(r), []).append(r)
    chosen, per_outlet, langs = [], {}, set()
    while len(chosen) < n and any(by.values()):
        for key in sorted(by, key=lambda k: len(by[k])):         # rare kinds of rating first
            lst = by[key]
            while lst:
                r = lst.pop()
                if per_outlet.get(r["oid"], 0) >= PER_OUTLET:
                    continue
                # prefer a new language while there are other choices
                if r["language"] in langs and len(lst) > 3 and rng.random() < 0.3:
                    lst.insert(0, r)
                    continue
                per_outlet[r["oid"]] = per_outlet.get(r["oid"], 0) + 1
                langs.add(r["language"])
                chosen.append(r)
                break
            if len(chosen) >= n:
                break
    items = [{"id": r["id"], "outlet": r["outlet"] or "?", "country": r["country"] or "?", "language": r["language"],
              "h": r["en_h"] or r["headline"], "l": ((r["en_l"] if r["en_h"] else r["lead"]) or "")[:500]} for r in chosen]
    d = {"made_at": _now(), "items": items, "scores": {}}
    if items:
        _write("slant_check.json", d)
    return d


def _score(v):
    if v in ("", None, "none"):
        return None
    return max(-3.0, min(3.0, round(float(v), 1)))


def save_scores(form: dict) -> int:
    """form: {"lean_<id>": "-1" | "none" | "", "est_<id>": ...}; an article with both left empty stays unscored."""
    d = load()
    if not d.get("items"):
        return 0
    n = 0
    for it in d["items"]:
        k = str(it["id"])
        lean, est = form.get(f"lean_{k}", ""), form.get(f"est_{k}", "")
        if lean == "" and est == "":
            continue
        d.setdefault("scores", {})[k] = {"lean": _score(lean), "est": _score(est), "at": _now()}
        n += 1
    _write("slant_check.json", d)
    return n


def run(con, s: dict, client=None, model: str | None = None, url: str | None = None) -> int:
    """Rate the set with the current model and prompt once (only the articles that model and prompt have not rated)."""
    if not s.get("slant_on", True) or gpu.paused():
        return 0
    d = load() if load().get("items") else pick(con)
    if not d.get("items"):
        return 0
    import httpx
    url = (url or s.get("ollama_url", "http://127.0.0.1:11434")).rstrip("/")
    own = client is None
    client = client or httpx.Client()
    try:
        model = model or translate.pick_model(client, url, s.get("slant_model", "") or s.get("translate_model", ""))
        if not model:
            return 0
        by = slant.by_tag(model)
        r = runs()
        got = r.get(by, {}).get("got", {})
        todo = [it for it in d["items"] if str(it["id"]) not in got]
        if not todo:
            return 0
        size = max(1, int(s.get("slant_batch", 16)))
        done = 0
        for k in range(0, len(todo), size):
            batch = todo[k:k + size]
            items = [{"i": n, "outlet": it["outlet"], "country": it["country"], "h": it["h"], "l": it["l"]}
                     for n, it in enumerate(batch)]
            try:
                with gpu.GUARD.using(client, model, "chat", url):
                    think = translate.think_setting(s, "slant_think", None)
                    out = translate.split_retry(lambda xs: slant.ask(client, url, model, xs, think), items, "Slant check")
            except gpu.Paused:
                break
            except Exception as exc:
                log.warning("Slant check stopped: %s", exc)
                break
            for n, it in enumerate(batch):
                if n in out:
                    got[str(it["id"])] = [out[n][0], out[n][1]]
                    done += 1
        r[by] = {"at": _now(), "got": got}
        _write("slant_check_runs.json", r)
        return done
    finally:
        if own:
            client.close()


def _side(v) -> str:
    if v is None:
        return "none"
    return "low" if v <= -SIDE_AT else "high" if v >= SIDE_AT else "middle"


def compare(mine: dict, theirs: dict) -> dict:
    """mine: {id: number or None} (hand), theirs: {id: number or None} (model). Counts over the ids both have."""
    c = {"n": 0, "exact": 0, "one_step": 0, "further": 0, "other_side": 0, "angle_differs": 0, "worst": []}
    for k, h in mine.items():
        if k not in theirs:
            continue
        m = theirs[k]
        c["n"] += 1
        if (h is None) != (m is None):
            c["angle_differs"] += 1
            continue
        if h is None:
            c["exact"] += 1
            continue
        gap = abs(h - m)
        c["exact" if gap < 0.5 else "one_step" if gap < 1.5 else "further"] += 1
        if _side(h) != _side(m):
            c["other_side"] += 1
        if gap >= 1.5:
            c["worst"].append((k, h, m))
    return c


def report() -> dict:
    """Each model and prompt, newest first, against the run before it and against the hand scores (if any)."""
    d = load()
    scores = d.get("scores", {})
    lean = {k: v["lean"] for k, v in scores.items()}
    est = {k: v["est"] for k, v in scores.items()}
    order = sorted(runs().items(), key=lambda kv: kv[1].get("at") or "")
    rows = []
    for i, (by, r) in enumerate(order):
        got = r.get("got", {})
        ml, me = {k: v[0] for k, v in got.items()}, {k: v[1] for k, v in got.items()}
        row = {"by": by, "at": r.get("at"), "n": len(got), "lean": compare(lean, ml), "est": compare(est, me),
               "before": None}
        if i:
            pb, pr = order[i - 1]
            pg = pr.get("got", {})
            row["before"] = {"by": pb, "lean": compare({k: v[0] for k, v in pg.items()}, ml),
                             "est": compare({k: v[1] for k, v in pg.items()}, me)}
        rows.append(row)
    rows.reverse()
    return {"made_at": d.get("made_at"), "items": d.get("items", []), "scores": scores, "rows": rows}
