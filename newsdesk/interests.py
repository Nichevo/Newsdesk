"""Likely interests, learned from what is opened, so nothing has to be typed in. Never part of the score.

What it learns from:
- pages opened in Newsdesk (state/opened.jsonl, written by the API: time, kind and id, nothing else);
- watched storylines;
- saved searches and comparisons;
- countries opened in worldmodel (its user/history.jsonl, read only);
- names files of other local apps (MarketMonitor's companies), as one interest with a low weight.

Each opening counts OPENED points for what the story is about, shared between its countries, topics and so on, and halves every
HALF_LIFE days. What is common in all news counts less (opening one story that names the United States says little).
An interest needs LEAST points to show. Keep stops one fading, More doubles it, Not an interest hides it for HIDE_DAYS.
"For you" picks stories of the last day that match the interests or read like a story opened lately.
All of it stays on this PC, with one exception (agreed on 30 December 2026, and switched off at System > Reader news): with news_now_for_you on, the For you
stories and their reasons, which can name a story you opened, go in the editions sent to the Reader, your private newsletter app.
Nothing else about what you open is sent.
"""

from __future__ import annotations

import json
import logging
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from newsdesk import config, db, group, saved, themes, translate

log = logging.getLogger("newsdesk.interests")
HALF_LIFE = 30.0
HIDE_DAYS = 90
AGAIN_MINUTES = 30       # the same page opened again within this time counts once
KEEP_LINES = 20000
LEAST = 1.0
KEPT_POINTS = 6.0        # an interest you keep never falls below this
OPENED = {"story": 1.0, "read": 0.7, "storyline": 2.0, "outlet": 0.0, "topic": 1.0, "who": 2.0, "entity": 2.0, "country": 1.5}
KINDS = {"country": "Country", "topic": "Topic", "storyline": "Storyline", "name": "Person, organisation or company",
         "search": "Saved search", "app": "Other apps"}
LIKE = 0.80              # this close to an opened story: "reads like"
FOR_YOU = 8
PER_INTEREST = 3         # at most this many stories for one interest, so one subject does not fill the list
PATHS = [(re.compile(r"^/(story|storyline|read)/(\d+)$"), None), (re.compile(r"^/(topic|who)/([\w:.%=^-]+)$"), None)]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def log_path() -> Path:
    return config.path("state", "opened.jsonl")


def choices_path() -> Path:
    return config.path("state", "interests.json")


# ---------------------------------------------------------------------------------------------- the log

def page_of(path: str, params: dict) -> tuple[str, str] | None:
    """The thing a page address is about: ("story", "12"), ("country", "SDN") ... or None."""
    for pat, _ in PATHS:
        m = pat.match(path)
        if m:
            return m.group(1), m.group(2)
    c = (params.get("country") or "").upper()
    if path in ("/stories", "/history", "/events", "/search") and re.fullmatch(r"[A-Z]{3}", c):
        return "country", c
    if path == "/stories" and params.get("entity"):
        return "entity", params["entity"][:80]
    if path == "/stories" and params.get("theme") in themes.NAMES:
        return "topic", params["theme"]
    return None


def read_log() -> list[dict]:
    try:
        lines = log_path().read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            d = json.loads(line)
            if d.get("at") and d.get("kind") and d.get("id"):
                out.append(d)
        except (ValueError, AttributeError):
            pass
    return out


def opened(kind: str, id_: str, now: datetime | None = None) -> bool:
    """Note one page opened. The same page again within half an hour counts once."""
    now = now or _now()
    p = log_path()
    since = (now - timedelta(minutes=AGAIN_MINUTES)).isoformat(timespec="seconds")
    try:
        with p.open("rb") as f:                         # only the end of the file: this runs on every page
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 8000))
            tail = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        tail = []
    for line in tail:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("kind") == kind and d.get("id") == id_ and d.get("at", "") >= since:
            return False
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"at": now.isoformat(timespec="seconds"), "kind": kind, "id": id_}) + "\n")
    if p.stat().st_size > KEEP_LINES * 100:
        rows = read_log()[-KEEP_LINES // 2:]
        tmp = p.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        tmp.replace(p)
    return True


# ---------------------------------------------------------------------------------------------- your choices

def load_choices() -> dict:
    try:
        d = json.loads(choices_path().read_text(encoding="utf-8"))
        return {"keys": dict(d.get("keys") or {}), "forgot_at": d.get("forgot_at") or ""}
    except (OSError, ValueError, AttributeError):
        return {"keys": {}, "forgot_at": ""}


def _save_choices(d: dict) -> None:
    p = choices_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def choose(key: str, act: str) -> bool:
    """keep, more, not, or clear."""
    if act not in ("keep", "more", "not", "clear") or not key:
        return False
    d = load_choices()
    if act == "clear":
        d["keys"].pop(key, None)
    else:
        d["keys"][key[:200]] = {"act": act, "at": _now().isoformat(timespec="seconds")}
    _save_choices(d)
    return True


def forget() -> None:
    """Start again: the log and every choice go, and worldmodel's history counts only from now on."""
    log_path().unlink(missing_ok=True)
    _save_choices({"keys": {}, "forgot_at": _now().isoformat(timespec="seconds")})


# ---------------------------------------------------------------------------------------------- worldmodel and other apps

def worldmodel_history(s: dict) -> Path | None:
    f = s.get("worldmodel_user_folder") or ""
    p = Path(f) if f else config.home().resolve().parent.parent / "worldmodel" / "var" / "user"
    p = p / "history.jsonl"
    return p if p.is_file() else None


def worldmodel_countries(s: dict, since: str) -> list[tuple[str, str]]:
    """(ISO3, time) for each country opened in worldmodel since a time."""
    p = worldmodel_history(s) if s.get("interests_from_worldmodel", True) else None
    if not p:
        return []
    out = []
    try:
        with p.open(encoding="utf-8") as f:
            for line in f:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(d, dict) or (d.get("at") or "") < since:
                    continue
                out += [(c, d["at"]) for c in dict.fromkeys(re.findall(r"\b[A-Z]{3}\b", d.get("entity") or ""))][:6]
    except OSError:
        return []
    return out


# ---------------------------------------------------------------------------------------------- the profile

def _about(con, ids: list[int]) -> dict[int, dict]:
    """What each story is about: countries, topics, storylines, names."""
    out: dict[int, dict] = {}
    for part in group.chunks(ids):
        q = ",".join("?" * len(part))
        for r in con.execute(f"SELECT id, title, countries, themes FROM stories WHERE id IN ({q})", part):
            out[r["id"]] = {"title": r["title"], "country": [c for c in (r["countries"] or "").split(",") if c],
                            "topic": [t for t in (r["themes"] or "").split(",") if t in themes.NAMES], "storyline": [], "name": [], "app": []}
        for r in con.execute(f"SELECT story_id, storyline_id FROM storyline_stories WHERE story_id IN ({q})", part):
            if r[0] in out:
                out[r[0]]["storyline"].append(str(r[1]))
        for r in con.execute(f"SELECT x.story_id, x.entity_id, e.source FROM story_entities x JOIN entities e ON e.id=x.entity_id "
                             f"WHERE x.story_id IN ({q})", part):
            if r[0] in out and not r["entity_id"].startswith("country:"):
                out[r[0]]["name"].append(r["entity_id"])
                src = r["source"] or ""
                if src.endswith(".json") and src != "names.json":
                    out[r[0]]["app"].append(src)
    return out


def _story_of(con, article: int) -> int | None:
    r = con.execute("SELECT story_id FROM story_articles WHERE article_id=? LIMIT 1", (article,)).fetchone()
    return r[0] if r else None


def profile(con, s: dict | None = None, now: datetime | None = None) -> dict:
    """{interests: [{key, kind, id, name, points, why, act, link}], hidden: [...], opened: [story ids, newest first]}"""
    s = s or config.load_settings()
    now = now or _now()
    ch = load_choices()
    since = max(ch["forgot_at"], (now - timedelta(days=HALF_LIFE * 6)).isoformat(timespec="seconds"))
    pts: dict[tuple[str, str], float] = {}
    why: dict[tuple[str, str], dict[str, int]] = {}

    def add(kind, id_, p, at, reason):
        k = (kind, id_)
        age = max(0.0, (now.timestamp() - group.ts(at)) / 86400) if at else 0.0
        pts[k] = pts.get(k, 0.0) + p * 0.5 ** (age / HALF_LIFE)
        why.setdefault(k, {})[reason] = why.setdefault(k, {}).get(reason, 0) + 1

    rows = [r for r in read_log() if r["at"] >= since]
    seen: list[tuple[str, int]] = []
    for r in rows:
        k, i = r["kind"], str(r["id"])
        if k == "story" and i.isdigit():
            seen.append((r["at"], int(i)))
        elif k == "read" and i.isdigit():
            sid = _story_of(con, int(i))
            if sid:
                seen.append((r["at"], sid))
        elif k == "storyline":
            add("storyline", i, OPENED["storyline"], r["at"], "opened")
        elif k == "topic":
            add("topic", i, OPENED["topic"], r["at"], "opened")
        elif k == "country":
            add("country", i, OPENED["country"], r["at"], "opened")
        elif k in ("who", "entity"):
            add("country", i[8:], OPENED["country"], r["at"], "opened") if i.startswith("country:") else add("name", i, OPENED[k], r["at"], "opened")
    about = _about(con, sorted({i for _, i in seen}))
    total = max(1, con.execute("SELECT COUNT(*) FROM stories WHERE status<>'merged' AND outlets>=2 AND last_seen>=?",
                               ((now - timedelta(days=30)).isoformat(timespec="seconds"),)).fetchone()[0])
    common = _common(con, now)
    for at, i in seen:
        a = about.get(i)
        if not a:
            continue
        for kind in ("country", "topic", "storyline", "name"):
            ids = a[kind][:6]
            for x in ids:
                rare = 1.0 if kind == "storyline" else min(1.0, math.log(1 + total / max(1, common.get((kind, x), 1))) / math.log(21))
                add(kind, x, OPENED["story"] * rare / math.sqrt(len(ids)), at, "stories")
    for r in con.execute("SELECT id FROM storylines WHERE watched=1"):
        add("storyline", str(r[0]), 5.0, "", "watched")
    for r in saved.load():
        add("search", r["id"], 3.0, r.get("opened_at") or r.get("saved_at") or "", "saved")
    for c, at in worldmodel_countries(s, since):
        add("country", c, 0.5, at, "worldmodel")
    for r in con.execute("SELECT source, COUNT(*) n FROM entities WHERE source LIKE '%.json' AND source<>'names.json' GROUP BY source"):
        add("app", r["source"], 1.0, "", "names")
        why[("app", r["source"])]["names"] = r["n"]
    names = _names(con, pts)
    out, hidden = [], []
    for (kind, id_), p in pts.items():
        key = f"{kind}:{id_}"
        act = (ch["keys"].get(key) or {})
        name = names.get((kind, id_))
        if not name:
            continue
        if act.get("act") == "not":
            if group.ts(act.get("at")) > now.timestamp() - HIDE_DAYS * 86400:
                hidden.append({"key": key, "kind": kind, "name": name, "until": datetime.fromtimestamp(
                    group.ts(act["at"]) + HIDE_DAYS * 86400, timezone.utc).date().isoformat()})
                continue
            act = {}
        if act.get("act") == "more":
            p = max(p * 2, KEPT_POINTS)
        elif act.get("act") == "keep":
            p = max(p, KEPT_POINTS)
        if p < LEAST and kind != "app":
            continue
        out.append({"key": key, "kind": kind, "id": id_, "name": name, "points": round(p, 2), "act": act.get("act"),
                    "why": reasons(why[(kind, id_)]), "link": _link(kind, id_)})
    # kept ones that nothing points to any more
    have = {o["key"] for o in out} | {h["key"] for h in hidden}
    lost = [(k.split(":", 1)[0], k.split(":", 1)[1]) for k, v in ch["keys"].items() if v.get("act") in ("keep", "more") and k not in have and ":" in k]
    ln = _names(con, dict.fromkeys(lost))
    out += [{"key": f"{k}:{i}", "kind": k, "id": i, "name": ln[(k, i)], "points": KEPT_POINTS, "act": ch["keys"][f"{k}:{i}"]["act"],
             "why": "kept by you", "link": _link(k, i)} for k, i in lost if ln.get((k, i))]
    out.sort(key=lambda d: (-d["points"], d["name"]))
    newest = list(dict.fromkeys(i for _, i in sorted(seen, reverse=True)))
    return {"interests": out[:60], "hidden": sorted(hidden, key=lambda d: d["name"]), "opened": newest, "pages": len(rows),
            "worldmodel": bool(worldmodel_history(s)) if s.get("interests_from_worldmodel", True) else None}


def _common(con, now: datetime) -> dict[tuple[str, str], int]:
    """How many stories of the last 30 days each country, topic and name is in."""
    since = (now - timedelta(days=30)).isoformat(timespec="seconds")
    out: dict[tuple[str, str], int] = {}
    for r in con.execute("SELECT countries, themes, COUNT(*) n FROM stories WHERE status<>'merged' AND outlets>=2 AND last_seen>=? "
                         "GROUP BY countries, themes", (since,)):
        for kind, v in (("country", r["countries"]), ("topic", r["themes"])):
            for x in (v or "").split(","):
                if x:
                    out[(kind, x)] = out.get((kind, x), 0) + r["n"]
    for r in con.execute("SELECT x.entity_id, COUNT(*) FROM story_entities x JOIN stories st ON st.id=x.story_id WHERE st.outlets>=2 "
                         "AND st.last_seen>=? GROUP BY x.entity_id", (since,)):
        out[("name", r[0])] = r[1]
    return out


def reasons(w: dict[str, int]) -> str:
    n = lambda k, one, many: f"{w[k]} {one if w[k] == 1 else many}"  # noqa: E731
    out = []
    if "watched" in w:
        out.append("you watch it")
    if "stories" in w:
        out.append(f'{n("stories", "story", "stories")} opened')
    if "opened" in w:
        out.append(f'page opened {n("opened", "time", "times")}')
    if "saved" in w:
        out.append("a search you saved")
    if "worldmodel" in w:
        out.append(f'{n("worldmodel", "visit", "visits")} in worldmodel')
    if "names" in w:
        out.append(f'{w["names"]:,} name{"" if w["names"] == 1 else "s"} it asked Newsdesk to watch')
    return ", ".join(out)


def _names(con, keys) -> dict:
    out = {}
    countries = {r[0][8:]: r[1] for r in con.execute("SELECT id, name FROM entities WHERE kind='country'")}
    searches = {r["id"]: r["name"] for r in saved.load()}
    for kind, i in keys:
        if kind == "country":
            out[(kind, i)] = countries.get(i)
        elif kind == "topic":
            out[(kind, i)] = themes.NAMES.get(i)
        elif kind == "storyline" and i.isdigit():
            r = con.execute("SELECT title FROM storylines WHERE id=?", (int(i),)).fetchone()
            out[(kind, i)] = translate.english_title(con, r[0], storyline_id=int(i)) if r else None
        elif kind == "name":
            r = con.execute("SELECT name FROM entities WHERE id=? UNION ALL SELECT name FROM profiles WHERE entity_id=? LIMIT 1", (i, i)).fetchone()
            out[(kind, i)] = r[0] if r else None
        elif kind == "search":
            out[(kind, i)] = searches.get(i)
        elif kind == "app":
            out[(kind, i)] = f"Names from {i[:-5]}"
    return out


def _link(kind: str, i: str) -> str:
    from urllib.parse import quote
    return {"country": f"/stories?country={i}", "topic": f"/topic/{i}", "storyline": f"/storyline/{i}", "search": f"/saved/{i}",
            "app": "/entities", "name": f"/who/{quote(i)}" if i.split(":")[0] in ("person", "org", "place", "thing")
            else f"/stories?entity={quote(i)}"}[kind]


# ---------------------------------------------------------------------------------------------- for you

def for_you(con, s: dict | None = None, now: datetime | None = None, limit: int = FOR_YOU, hours: float = 24, skip=()) -> list[dict]:
    """Stories of the last day that match the interests, or read like stories opened lately. Each says why."""
    s = s or config.load_settings()
    now = now or _now()
    if not s.get("interests_on", True):
        return []
    p = profile(con, s, now)
    if not p["interests"] or not (p["opened"] or any(i["kind"] != "app" for i in p["interests"])):
        return []
    done = set(p["opened"]) | set(skip)
    rows = [r for r in con.execute(
        "SELECT id, title, outlets, score, first_seen, last_seen, countries FROM stories WHERE status<>'merged' AND outlets>=2 AND last_seen>=? "
        "ORDER BY COALESCE(score,0) DESC LIMIT 600", ((now - timedelta(hours=hours)).isoformat(timespec="seconds"),)) if r["id"] not in done]
    about = _about(con, [r["id"] for r in rows])
    top = max(i["points"] for i in p["interests"])
    want = {(i["kind"], i["id"]): i for i in p["interests"] if i["kind"] != "search"}
    spread = {"country": 0.7, "topic": 0.35, "storyline": 1.0, "name": 0.9, "app": 0.5}     # how much a match of each kind says
    like = _like(con, [r["id"] for r in rows], p["opened"][:40])
    out = []
    for r in rows:
        a = about[r["id"]]
        hits = []
        for kind, much in spread.items():
            for x in dict.fromkeys(a[kind]):
                i = want.get((kind, x))
                if i:
                    # a story that names nine countries is hardly about each of them
                    hits.append((much * (i["points"] / top) ** 0.5 / (math.sqrt(len(a[kind])) if kind == "country" else 1), i))
        hits.sort(key=lambda h: -h[0])
        val = sum(h[0] * 0.5 ** k for k, h in enumerate(hits[:3]))
        lk = like.get(r["id"])
        if lk:
            val += (lk[1] - LIKE) / (1 - LIKE) + 0.4
        if val < 0.35:
            continue
        val += (r["score"] or 0) / 400                    # between equal matches the bigger story leads
        because = [f'{i["name"]} ({i["why"]})' for _, i in hits[:2]]
        if lk:
            because.append(f"reads like “{lk[0]}”, which you opened")
        out.append({"id": r["id"], "title": r["title"], "outlets": r["outlets"], "score": r["score"], "last_seen": r["last_seen"],
                    "match": round(val, 3), "because": because, "_lead": hits[0][1]["key"] if hits else "like"})
    out.sort(key=lambda d: -d["match"])
    got, n = [], {}
    for d in out:
        k = d.pop("_lead")
        if n.get(k, 0) >= PER_INTEREST:
            continue
        n[k] = n.get(k, 0) + 1
        d["title"] = translate.english_title(con, d["title"], story_id=d["id"])
        got.append(d)
        if len(got) == limit:
            break
    return got


def _like(con, ids: list[int], opened_ids: list[int]) -> dict[int, tuple[str, float]]:
    """Closest story opened lately for each story, when near enough (the vectors the grouping made)."""
    if not ids or not opened_ids or not config.path("vectors.sqlite").exists():
        return {}
    v = db.connect(config.path("vectors.sqlite"), readonly=True)     # its own connection: this runs in the API, which only reads
    try:
        vec: dict[int, np.ndarray] = {}
        for part in group.chunks(sorted(set(ids) | set(opened_ids))):
            for r in v.execute(f"SELECT story_id, v FROM svec WHERE story_id IN ({','.join('?' * len(part))})", part):
                vec[r[0]] = group.unit(group.unpack32(r[1]))
    except Exception:  # noqa: BLE001 - no vectors yet
        return {}
    finally:
        v.close()
    old = [i for i in opened_ids if i in vec]
    new = [i for i in ids if i in vec]
    if not old or not new:
        return {}
    S = np.stack([vec[i] for i in new]) @ np.stack([vec[i] for i in old]).T
    out = {}
    for k, i in enumerate(new):
        j = int(np.argmax(S[k]))
        if S[k, j] >= LIKE:
            r = con.execute("SELECT title FROM stories WHERE id=?", (old[j],)).fetchone()
            if r:
                out[i] = (translate.english_title(con, r[0], story_id=old[j]), float(S[k, j]))
    return out
