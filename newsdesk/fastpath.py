"""The fast path: runs every few minutes on articles the collector just stored.

1. Tidy the text (already plain from the collector; trims and drops empty leads).
2. Find wire copies: the same headline from another outlet within three days points at the
   first one (wire_of), so a story told by one agency is not counted as twenty voices.
3. Tag countries named in the headline and lead (names.Finder).

Grouping into stories, scores and the rest come in the next build stages.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from newsdesk import collect, names

_finder: names.Finder | None = None


def finder(con) -> names.Finder:
    """The name finder; entity names are written to the database once per start (and into a new database)."""
    global _finder
    if _finder is None:
        ents = names.load_entities()
        names.save_entities(con, ents)
        _finder = names.Finder(ents)
    elif not con.execute("SELECT 1 FROM entities LIMIT 1").fetchone():
        names.save_entities(con, names.load_entities())
    return _finder


def run(con, s: dict, batch: int = 3000) -> int:
    f = finder(con)
    rows = con.execute(
        "SELECT a.id, a.headline, a.lead, a.language, a.published_at, a.unchecked, s.outlet_id "
        "FROM articles a JOIN sources s ON s.id=a.source_id WHERE a.cleaned=0 ORDER BY a.id LIMIT ?", (batch,)).fetchall()
    stamp = collect.now()
    with con:
        for r in rows:
            g = collect.sig(r["headline"])
            wire = None
            if g and not r["unchecked"]:
                since = (datetime.fromisoformat(r["published_at"]) - timedelta(days=3)).isoformat()
                first = con.execute(
                    "SELECT a.id FROM articles a JOIN sources s ON s.id=a.source_id WHERE a.sig=? AND a.id<? "
                    "AND a.published_at>=? AND s.outlet_id<>? AND a.wire_of IS NULL ORDER BY a.id LIMIT 1",
                    (g, r["id"], since, r["outlet_id"])).fetchone()
                wire = first[0] if first else None
            hits = f.find(f"{r['headline']}\n{r['lead'] or ''}", r["language"])
            con.executemany("INSERT OR REPLACE INTO mentions(article_id, entity_id, role, hits, by) VALUES (?,?,?,?,?)",
                            [(r["id"], e, "named", n, "names") for e, n in hits.items()])
            con.execute("UPDATE articles SET sig=?, wire_of=?, cleaned=1, cleaned_at=? WHERE id=?", (g, wire, stamp, r["id"]))
    return len(rows)
