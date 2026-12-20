"""Coverage map: where our news comes from, and which countries it talks about.

"From" is the country an outlet is based in (outlets.country; international outlets such as
UN News have none and count as INT). "About" is a country named in an article (the fast path
tags these). Wire copies are left out, so one agency story counts once.

The world outlines (data/world.json) are Natural Earth 1:50m admin 0 countries (public domain),
simplified to about 0.15 degrees.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def world() -> str:
    return (Path(__file__).parent / "data" / "world.json").read_text(encoding="utf-8")


def _filters(lang: str, ownership: str, args: list) -> str:
    w = ""
    if lang:
        w += " AND a.language=?"
        args.append(lang)
    if ownership:
        w += " AND COALESCE(o.ownership,'unknown')=?"
        args.append(ownership)
    return w


def coverage(con, days: int = 30, lang: str = "", ownership: str = "") -> dict:
    since = (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
    args: list = [since]
    w = _filters(lang, ownership, args)
    base = ("FROM articles a JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id "
            f"WHERE a.seen_at>=? AND a.wire_of IS NULL{w}")
    from_rows = con.execute(
        f"SELECT COALESCE(o.country,'INT') c, COUNT(*) n, COUNT(DISTINCT s.outlet_id) outlets, "
        f"COUNT(DISTINCT a.language) langs {base} GROUP BY c", args).fetchall()
    flows = con.execute(
        f"SELECT COALESCE(o.country,'INT') src, substr(m.entity_id,9) about, COUNT(*) n "
        f"FROM mentions m JOIN articles a ON a.id=m.article_id JOIN sources s ON s.id=a.source_id "
        f"LEFT JOIN outlets o ON o.id=s.outlet_id WHERE m.entity_id LIKE 'country:%' AND a.seen_at>=? "
        f"AND a.wire_of IS NULL{w} GROUP BY src, about", args).fetchall()
    about: dict[str, int] = {}
    for r in flows:
        about[r["about"]] = about.get(r["about"], 0) + r["n"]
    total = con.execute(f"SELECT COUNT(*) {base}", args).fetchone()[0]
    outlets = [dict(r) for r in con.execute(
        "SELECT o.id, o.name, COALESCE(o.country,'INT') country, o.ownership, o.languages, COALESCE(c.n,0) n, "
        "COALESCE(f.feeds_on,0) feeds_on, o.family, COALESCE(k.capped,0) capped FROM outlets o "
        "LEFT JOIN (SELECT s.outlet_id, SUM(x.capped) capped FROM fetches x JOIN sources s ON s.id=x.source_id "
        "           WHERE x.started_at>=? GROUP BY s.outlet_id) k ON k.outlet_id=o.id "
        "LEFT JOIN (SELECT s.outlet_id, COUNT(*) n FROM articles a JOIN sources s ON s.id=a.source_id "
        "           WHERE a.seen_at>=? AND a.wire_of IS NULL GROUP BY s.outlet_id) c ON c.outlet_id=o.id "
        "LEFT JOIN (SELECT outlet_id, COUNT(*) feeds_on FROM sources WHERE on_=1 GROUP BY outlet_id) f ON f.outlet_id=o.id "
        "ORDER BY n DESC", (since, since))]
    names = {r["id"][8:]: r["name"] for r in con.execute("SELECT id, name FROM entities WHERE kind='country'")}
    return {
        "days": days, "total": total,
        "from": {r["c"]: {"articles": r["n"], "outlets": r["outlets"], "langs": r["langs"]} for r in from_rows},
        "about": about,
        "flows": [[r["src"], r["about"], r["n"]] for r in flows],
        "outlets": outlets, "names": names, "figures": _figures(),
    }


def _figures() -> dict | None:
    """Population and GDP per country (from worldmodel; see figures.py), or None when not read yet."""
    from newsdesk import figures
    f = figures.load()
    if not f:
        return None
    return {"pop": f.get("pop") or {}, "gdp": f.get("gdp") or {}, "year": f.get("year"), "made_at": f.get("made_at")}


def world_json() -> dict:
    return json.loads(world())
