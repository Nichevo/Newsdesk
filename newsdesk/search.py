"""Searching what we collected: words in any language, with filters.

Words are matched with SQLite's full-text index (headline, lead and, later, the English
translation). Write several words to need all of them, "a phrase" in quotes, -word to leave
one out, and word* for anything starting with it. Chinese, Japanese and similar text has no
spaces between words, so those searches look inside headlines and leads directly instead.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
SORTS = ("newest", "oldest", "best")


@dataclass
class Query:
    q: str = ""
    lang: str = ""
    country: str = ""          # ISO3
    outlet: str = ""
    ownership: str = ""
    kind: str = ""             # "" all, feeds, telegram
    since: str = ""            # YYYY-MM-DD
    until: str = ""
    copies: bool = False       # include wire copies
    sort: str = "newest"
    limit: int = 50
    offset: int = 0
    terms: list[str] = field(default_factory=list)


def fts_expr(q: str) -> tuple[str, list[str]]:
    """Turn what was typed into an FTS5 query, plus the plain words to highlight."""
    parts, words = [], []
    for m in re.finditer(r'(-?)"([^"]+)"|(-?)(\S+)', q):
        neg = m.group(1) or m.group(3)
        text = m.group(2) or m.group(4)
        if text.upper() in ("AND", "OR", "NOT"):
            parts.append(text.upper())
            continue
        star = text.endswith("*")
        clean = re.sub(r'["*]', "", text).strip()
        if not clean:
            continue
        tok = f'"{clean}"' + ("*" if star else "")
        if neg:
            parts.append(f"NOT {tok}")
        else:
            parts.append(tok)
            words.append(clean)
    expr = " ".join(parts)
    if expr.startswith("NOT "):  # FTS5 needs something before NOT
        expr = ""
    return expr, words


def _where(qq: Query, args: list) -> list[str]:
    w = ["1=1"]
    if qq.lang:
        w.append("a.language=?")
        args.append(qq.lang)
    if qq.country:
        w.append("a.id IN (SELECT article_id FROM mentions WHERE entity_id=?)")
        args.append(f"country:{qq.country.upper()}")
    if qq.outlet:
        w.append("s.outlet_id=?")
        args.append(qq.outlet)
    if qq.ownership:
        w.append("COALESCE(o.ownership,'unknown')=?")
        args.append(qq.ownership)
    if qq.kind == "telegram":
        w.append("a.unchecked=1")
    elif qq.kind == "feeds":
        w.append("a.unchecked=0")
    if qq.since:
        w.append("a.seen_at>=?")
        args.append(qq.since)
    if qq.until:
        w.append("a.seen_at<?")
        args.append(qq.until + "T99")
    if not qq.copies:
        w.append("a.wire_of IS NULL")
    return w


def _matching(con, qq: Query) -> tuple[str, list]:
    """SQL for the ids that match (FROM ... WHERE ...), and its arguments."""
    args: list = []
    joins = "FROM articles a JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id"
    where = []
    q = qq.q.strip()
    if q:
        if CJK.search(q):
            words = [w for w in re.split(r"\s+", q) if w and not w.startswith("-")]
            qq.terms = words
            for wd in words:
                where.append("(a.headline LIKE ? OR a.lead LIKE ?)")
                args += [f"%{wd}%", f"%{wd}%"]
        else:
            expr, qq.terms = fts_expr(q)
            if expr:
                joins += " JOIN articles_fts f ON f.rowid=a.id"
                where.append("articles_fts MATCH ?")
                args.append(expr)
    where += _where(qq, args)
    return f"{joins} WHERE {' AND '.join(where)}", args


def run(con, qq: Query) -> dict:
    """Results, the total, counts by language / ownership / country / day for the whole match."""
    qq.sort = qq.sort if qq.sort in SORTS else "newest"
    base, args = _matching(con, qq)
    has_fts = "articles_fts MATCH" in base
    order = {"newest": "a.seen_at DESC", "oldest": "a.seen_at ASC",
             "best": "bm25(articles_fts)" if has_fts else "a.seen_at DESC"}[qq.sort]
    try:
        total = con.execute(f"SELECT COUNT(*) {base}", args).fetchone()[0]
    except Exception as exc:  # a search the index cannot read
        return {"error": f"Could not read that search ({exc}). Try plain words.", "total": 0, "rows": [], "facets": {}}
    rows = [dict(r) for r in con.execute(
        f"SELECT a.id, a.url, a.headline, a.lead, a.language, a.seen_at, a.published_at, a.unchecked, a.wire_of, "
        f"a.keep_full, o.name outlet, o.id outlet_id, COALESCE(o.ownership,'unknown') ownership, o.country outlet_country, "
        f"(SELECT group_concat(substr(entity_id,9), ' ') FROM mentions m WHERE m.article_id=a.id "
        f" AND m.entity_id LIKE 'country:%') countries, "
        f"(SELECT COUNT(*) FROM articles c WHERE c.wire_of=a.id) copies "
        f"{base} ORDER BY {order} LIMIT ? OFFSET ?", (*args, qq.limit, qq.offset))]
    ids = f"SELECT a.id {base}"
    facet = lambda sql: [dict(r) for r in con.execute(sql.format(ids=ids), args)]  # noqa: E731
    facets = {
        "language": facet("SELECT COALESCE(language,'?') k, COUNT(*) n FROM articles WHERE id IN ({ids}) "
                          "GROUP BY k ORDER BY n DESC"),
        "ownership": facet("SELECT COALESCE(o.ownership,'unknown') k, COUNT(*) n FROM articles a JOIN sources s "
                           "ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id WHERE a.id IN ({ids}) "
                           "GROUP BY k ORDER BY n DESC"),
        "country": facet("SELECT substr(entity_id,9) k, COUNT(*) n FROM mentions WHERE entity_id LIKE 'country:%' "
                         "AND article_id IN ({ids}) GROUP BY k ORDER BY n DESC LIMIT 15"),
        "outlet": facet("SELECT o.name k, s.outlet_id id, COUNT(*) n FROM articles a JOIN sources s ON s.id=a.source_id "
                        "LEFT JOIN outlets o ON o.id=s.outlet_id WHERE a.id IN ({ids}) GROUP BY s.outlet_id "
                        "ORDER BY n DESC LIMIT 15"),
        "day": facet("SELECT substr(seen_at,1,10) k, COUNT(*) n FROM articles WHERE id IN ({ids}) GROUP BY k ORDER BY k"),
    }
    return {"total": total, "rows": rows, "facets": facets, "terms": qq.terms}
