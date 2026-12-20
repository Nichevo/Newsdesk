"""The source list: outlets (who speaks) and their feeds, read from data/sources.toml.

The file is the master list. Each start (and each collect pass) brings the database in line
with it: new outlets and feeds are added, changed details are updated, and feeds taken out
of the file are switched off (never deleted, so their articles keep their source).
A local copy at <home>/sources.toml, if present, is used instead, so edits survive updates.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from newsdesk import config

BUILT_IN = Path(__file__).parent / "data" / "sources.toml"
OWNERSHIP = ("independent", "public", "state", "party", "official", "unknown")  # official = a central bank, agency or ministry speaking for itself, not a news outlet
KINDS = ("rss", "telegram", "wikipedia")

# Outlets with one owner count as one outlet in stories and the score (and share one daily cap): the same
# outlet in other languages (dw_ar, dw_hi -> dw; tass_en -> tass) and these known groups. An outlet can
# also set `family = "..."` in sources.toml.
FAMILIES = {"tass": "ru_state", "ria": "ru_state", "rt": "ru_state", "ria_novosti": "ru_state", "sputnik": "ru_state",
            "cgtn": "cn_state", "ecns": "cn_state", "chinanews": "cn_state", "xinhua": "cn_state",
            "peoples_daily": "cn_party", "globaltimes": "cn_party", "chinadaily": "cn_party"}
LANG_SUFFIX = re.compile(r"_[a-z]{2}$")


def family_of(o: dict) -> str:
    """The owner family an outlet belongs to (its own id when it stands alone)."""
    if o.get("family"):
        return str(o["family"])
    oid = str(o["id"])
    base = LANG_SUFFIX.sub("", oid)
    return FAMILIES.get(oid) or FAMILIES.get(base) or base


def file() -> Path:
    mine = config.home() / "sources.toml"
    return mine if mine.exists() else BUILT_IN


def load(p: Path | None = None) -> list[dict]:
    """Outlets with their feeds, checked. Raises ValueError naming the first bad entry."""
    data = tomllib.loads((p or file()).read_text(encoding="utf-8"))
    out, seen = [], set()
    for o in data.get("outlet", []):
        oid = o.get("id")
        if not oid or oid in seen:
            raise ValueError(f"outlet without an id, or id used twice: {oid!r}")
        seen.add(oid)
        if o.get("ownership", "unknown") not in OWNERSHIP:
            raise ValueError(f"{oid}: ownership must be one of {', '.join(OWNERSHIP)}")
        kind = o.get("kind", "rss")
        if kind not in KINDS:
            raise ValueError(f"{oid}: kind must be one of {', '.join(KINDS)}")
        feeds = []
        for f in o.get("feeds", []):
            if not (isinstance(f, list) and len(f) == 2):
                raise ValueError(f"{oid}: each feed is [name, address]")
            feeds.append({"id": f"{oid}.{f[0]}", "address": f[1]})
        out.append({**o, "kind": kind, "feeds": feeds})
    return out


def sync(con, outlets: list[dict] | None = None) -> dict:
    """Make the outlets and sources tables match the list. Returns counts."""
    outlets = load() if outlets is None else outlets
    keep = set()
    with con:
        for o in outlets:
            con.execute(
                "INSERT INTO outlets(id, name, country, languages, ownership, notes, family) VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET name=excluded.name, country=excluded.country, "
                "languages=excluded.languages, ownership=excluded.ownership, notes=excluded.notes, family=excluded.family",
                (o["id"], o["name"], o.get("country"), o.get("lang"), o.get("ownership", "unknown"), o.get("notes"),
                 family_of(o)))
            for f in o["feeds"]:
                keep.add(f["id"])
                con.execute(
                    "INSERT INTO sources(id, outlet_id, kind, address, language, every_minutes, on_) VALUES (?,?,?,?,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET outlet_id=excluded.outlet_id, kind=excluded.kind, "
                    "address=excluded.address, language=excluded.language, every_minutes=excluded.every_minutes, "
                    "on_=excluded.on_",
                    (f["id"], o["id"], o["kind"], f["address"], o.get("lang"), int(o.get("every", 60)),
                     1 if o.get("on", True) else 0))
        gone = [r[0] for r in con.execute("SELECT id FROM sources WHERE on_=1") if r[0] not in keep]
        for sid in gone:
            con.execute("UPDATE sources SET on_=0 WHERE id=?", (sid,))
    return {"outlets": len(outlets), "sources": len(keep), "switched_off": len(gone)}
