"""Importance score: how big a story is for the world, 0-100, from parts anyone can check.

Big for the world leads; no country gets a boost (New Zealand is a lens, not a weight).
Attention (views, shares) is kept apart as its own data set and is NOT part of the score.

Parts (points at most):
  outlets     40  how many different outlets carry it (log scale, full at 40)
  countries   20  how many countries those outlets are based in (full at 15)
  languages   10  how many languages (full at 8)
  sides       10  carried across left / centre / right and by both establishment and
                  non-establishment outlets (from each outlet's measured leaning)
  pace        10  articles in the last 24 hours (full at 30); falls as a story goes quiet
  lasting      5  days between first and latest article (full at 4)
  wikipedia    5  matches an item in Wikipedia's Current events

Articles show the score of the story they are in. Each scoring is kept in `scores`
(one row per story per hour) so a story's rise and fall can be drawn.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone

PARTS = [("outlets", 40), ("countries", 20), ("languages", 10), ("sides", 10), ("pace", 10), ("lasting", 5), ("wikipedia", 5)]
SIDE_AT = 0.75          # an outlet average at or beyond this counts as left/right (or against/official)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


def lean_side(v) -> str:
    if v is None:
        return "unrated"
    return "left" if v <= -SIDE_AT else ("right" if v >= SIDE_AT else "centre")


def est_side(v) -> str:
    if v is None:
        return "unrated"
    return "against" if v <= -SIDE_AT else ("official" if v >= SIDE_AT else "middle")


def _log_part(n: float, full: float, most: float) -> float:
    if n <= 1:
        return 0.0
    return most * min(1.0, math.log(n) / math.log(full))


def compute(st: dict, outlets: list[dict], n24: int, wiki: bool) -> tuple[float, dict, dict]:
    """Score, its parts (points + why) and the sides, from one story's outlets."""
    lean = {"left": 0, "centre": 0, "right": 0, "unrated": 0}
    est = {"against": 0, "middle": 0, "official": 0, "unrated": 0}
    own: dict[str, int] = {}
    for o in outlets:
        lean[lean_side(o["lean"])] += 1
        est[est_side(o["establishment"])] += 1
        k = o["ownership"] or "unknown"
        own[k] = own.get(k, 0) + 1
    n_out, n_cty = len(outlets), len({o["country"] for o in outlets if o["country"]})
    lean_kinds = sum(1 for k in ("left", "centre", "right") if lean[k])
    est_kinds = sum(1 for k in ("against", "middle", "official") if est[k])
    both_ends = (lean["left"] > 0 and lean["right"] > 0) + (est["against"] > 0 and est["official"] > 0)
    sides_pts = min(10.0, 2.5 * max(0, lean_kinds - 1) + 2.5 * max(0, est_kinds - 1) + 1.25 * both_ends) if n_out >= 2 else 0.0
    try:
        days = (datetime.fromisoformat(st["last_seen"]) - datetime.fromisoformat(st["first_seen"])).total_seconds() / 86400
    except (TypeError, ValueError):
        days = 0.0
    parts = {
        "outlets": (_log_part(n_out, 40, 40), f"{n_out} outlets"),
        "countries": (_log_part(n_cty, 15, 20), f"outlets based in {n_cty} countries"),
        "languages": (_log_part(st["languages"] or 1, 8, 10), f"{st['languages'] or 1} languages"),
        "sides": (sides_pts, f"left {lean['left']} / centre {lean['centre']} / right {lean['right']}; "
                             f"against {est['against']} / middle {est['middle']} / official {est['official']} outlets"),
        "pace": (10 * min(1.0, math.log1p(n24) / math.log1p(30)), f"{n24} articles in the last 24 h"),
        "lasting": (5 * min(1.0, max(0.0, days) / 4), f"{days:.1f} days so far"),
        "wikipedia": (5.0 if wiki else 0.0, "in Wikipedia Current events" if wiki else "not in Wikipedia Current events"),
    }
    out = {k: {"points": round(v, 1), "why": why} for k, (v, why) in parts.items()}
    total = round(min(100.0, sum(v for v, _ in parts.values())), 1)
    return total, out, {"lean": lean, "est": est, "ownership": own}


def run(con, s: dict, now: datetime | None = None, story_ids: list[int] | None = None) -> int:
    """Score stories seen in the last `score_days` (and any not scored yet). Returns how many."""
    if not s.get("score_on", True):
        return 0
    now = now or now_utc()
    since = iso(now - timedelta(days=float(s.get("score_days", 4))))
    if story_ids is None:
        story_ids = [r[0] for r in con.execute(
            "SELECT id FROM stories WHERE status<>'merged' AND (last_seen>=? OR score IS NULL)", (since,))]
    if not story_ids:
        return 0
    day_ago = iso(now - timedelta(hours=24))
    wiki_at = float(s.get("wiki_match", 0.70))
    hour = iso(now)[:13] + ":00"
    done = 0
    for k in range(0, len(story_ids), 400):
        part = story_ids[k:k + 400]
        q = ",".join("?" * len(part))
        sts = {r["id"]: dict(r) for r in con.execute(
            f"SELECT id, first_seen, last_seen, languages FROM stories WHERE id IN ({q})", part)}
        outs: dict[int, list[dict]] = {}
        for r in con.execute(
                f"SELECT DISTINCT sa.story_id, COALESCE(o.family, o.id) oid, o.country, o.ownership, o.lean, o.establishment "
                f"FROM story_articles sa JOIN articles a ON a.id=sa.article_id JOIN sources s ON s.id=a.source_id "
                f"JOIN outlets o ON o.id=s.outlet_id WHERE sa.story_id IN ({q})", part):
            got = outs.setdefault(r["story_id"], [])
            if all(x["oid"] != r["oid"] for x in got):  # one owner family counts once (TASS, RIA and RT; BBC in 13 languages)
                got.append(dict(r))
        n24 = {r[0]: r[1] for r in con.execute(
            f"SELECT sa.story_id, COUNT(*) FROM story_articles sa JOIN articles a ON a.id=sa.article_id "
            f"WHERE sa.story_id IN ({q}) AND a.seen_at>=? GROUP BY sa.story_id", (*part, day_ago))}
        wiki = {r[0] for r in con.execute(
            f"SELECT DISTINCT story_id FROM wiki_matches WHERE story_id IN ({q}) AND sim>=?", (*part, wiki_at))}
        with con:
            for sid in part:
                st = sts.get(sid)
                if not st:
                    continue
                total, parts, sides = compute(st, outs.get(sid, []), n24.get(sid, 0), sid in wiki)
                con.execute("UPDATE stories SET score=?, score_at=?, sides=? WHERE id=?",
                            (total, iso(now), json.dumps(sides), sid))
                con.execute("INSERT OR REPLACE INTO scores(story_id, at, total, parts, provisional) VALUES (?,?,?,?,1)",
                            (sid, hour, total, json.dumps(parts)))
                done += 1
    return done


def latest_parts(con, sid: int) -> dict | None:
    r = con.execute("SELECT parts, total, at FROM scores WHERE story_id=? ORDER BY at DESC LIMIT 1", (sid,)).fetchone()
    return {"total": r["total"], "at": r["at"], "parts": json.loads(r["parts"])} if r else None


def history(con, sid: int) -> list[tuple[str, float]]:
    return [(r[0], r[1]) for r in con.execute("SELECT at, total FROM scores WHERE story_id=? ORDER BY at", (sid,))]
