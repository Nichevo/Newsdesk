"""The fast path: runs every few minutes on articles the collector just stored.

1. Tidy the text (already plain from the collector; trims and drops empty leads).
2. Find wire copies: the same headline from another outlet within three days points at the
   first one (wire_of), so a story told by one agency is not counted as twenty voices.
3. Tag countries, companies and sectors named in the headline and lead (names.Finder).

Grouping into stories, scores and the rest come in the next build stages.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from newsdesk import collect, names

_finder: names.Finder | None = None
_others: names.Finder | None = None
_bodies: names.Finder | None = None
_stamp: tuple | None = None


def finder(con) -> names.Finder:
    """The name finder. Entity names are written to the database at start, into a new database, and again whenever
    a name file in in/ changes; a change to the non-country names asks for recent articles to be tagged again."""
    global _finder, _others, _bodies, _stamp
    stamp = names.files_stamp()
    if _finder is None or stamp != _stamp:
        from newsdesk import entities
        problems: list[str] = []
        ents = names.load_entities(problems)
        names.save_entities(con, ents)
        others = [e for e in ents if e["kind"] != "country"]
        _finder, _others, _stamp = names.Finder(ents), names.Finder(others), stamp
        _bodies = names.Finder([{**e, "tickers": []} for e in others])  # full text: names only, no tickers
        entities.names_loaded(con, others, problems)
    elif not con.execute("SELECT 1 FROM entities LIMIT 1").fetchone():
        names.save_entities(con, names.load_entities())
    return _finder


def body_finder(con) -> names.Finder:
    """Non-country names without tickers, for full article text (see entities.scan_bodies)."""
    finder(con)
    return _bodies


def others_finder(con) -> names.Finder:
    """Only the non-country entities (companies, sectors, ...), for tagging older articles again."""
    finder(con)
    return _others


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
