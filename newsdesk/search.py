"""Searching what we collected: words in any language, with filters.

Words are matched with SQLite's full-text index (headline, lead and, later, the English
translation). Write several words to need all of them, "a phrase" in quotes, -word to leave
one out, word* for anything starting with it, a OR b, and a NEAR b (or NEAR/5) for words close
together. Chinese, Japanese and similar text has no spaces between words, so those searches
look inside headlines and leads directly instead.

Controls on top of that: match whole words (default), words starting with what was typed, or
anywhere inside a word; match case (so "AI" is not "Ai" or "ai"); and look in headlines only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
SORTS = ("newest", "oldest", "best")
MATCHES = ("words", "starts", "inside")
FIELDS = ("all", "headline")


@dataclass
class Query:
    q: str = ""
    lang: str = ""
    country: str = ""          # ISO3
    entity: str = ""           # any entity id, e.g. company:NVDA or sector:semis (country:NZL works too)
    outlet: str = ""
    ownership: str = ""
    kind: str = ""             # "" all, feeds, telegram
    since: str = ""            # YYYY-MM-DD
    until: str = ""
    copies: bool = False       # include wire copies
    sort: str = "newest"
    limit: int = 50
    offset: int = 0
    match: str = "words"       # words / starts (word*) / inside (anywhere in a word)
    case: bool = False         # match upper and lower case exactly
    where: str = "all"         # all (headline + lead) / headline
    terms: list[str] = field(default_factory=list)
    patterns: list[str] = field(default_factory=list)


def term_pattern(term: str, match: str = "words", case: bool = False) -> str:
    """A regular expression for one typed word or phrase, used to filter and to highlight."""
    star = term.endswith("*")
    words = [re.escape(w) for w in term.strip("*").split()]
    if not words:
        return ""
    body = r"\s+".join(words)
    mode = "starts" if star and match == "words" else match
    if mode == "inside":
        pat = body
    elif mode == "starts":
        pat = r"(?<!\w)" + body
    else:
        pat = r"(?<!\w)" + body + r"(?!\w)"
    return pat if case else "(?i)" + pat


def parse(q: str) -> list[tuple[str, str, bool]]:
    """What was typed, as (kind, text, star): kind is word, not, op (AND/OR/NOT) or near (NEAR/n)."""
    out = []
    for m in re.finditer(r'(-?)"([^"]+)"|(-?)(\S+)', q):
        neg = m.group(1) or m.group(3)
        text = m.group(2) or m.group(4)
        up = text.upper()
        if m.group(4) and up in ("AND", "OR", "NOT"):
            out.append(("op", up, False))
            continue
        if m.group(4) and re.fullmatch(r"NEAR(/\d+)?", up):
            out.append(("near", up, False))
            continue
        star = text.endswith("*")
        clean = re.sub(r'["*]', "", text).strip()
        if clean:
            out.append(("not" if neg else "word", clean, star))
    return out


def fts_expr(q: str, match: str = "words", headline_only: bool = False) -> tuple[str, list[str]]:
    """Turn what was typed into an FTS5 query, plus the words to highlight (word* keeps its star)."""
    parts, words = [], []
    items = parse(q)
    i = 0
    while i < len(items):
        kind, text, star = items[i]
        star = star or match in ("starts", "inside")
        tok = f'"{text}"' + ("*" if star else "")
        if kind == "op":
            parts.append(text)
        elif kind == "near":
            pass
        elif kind == "not":
            parts.append(f"NOT {tok}")
        else:
            nxt = items[i + 1] if i + 1 < len(items) else None
            after = items[i + 2] if i + 2 < len(items) else None
            if nxt and nxt[0] == "near" and after and after[0] == "word":
                dist = nxt[1].split("/")[1] if "/" in nxt[1] else "10"
                tok2 = f'"{after[1]}"' + ("*" if after[2] or match in ("starts", "inside") else "")
                parts.append(f"NEAR({tok} {tok2}, {dist})")
                words += [text + ("*" if items[i][2] else ""), after[1] + ("*" if after[2] else "")]
                i += 3
                continue
            parts.append(tok)
            words.append(text + ("*" if items[i][2] else ""))
        i += 1
    while parts and parts[-1] in ("AND", "OR", "NOT"):
        parts.pop()
    while parts and parts[0] in ("AND", "OR"):
        parts.pop(0)
    expr = " ".join(parts)
    if expr.startswith("NOT "):  # FTS5 needs something before NOT
        expr = ""
    if expr and headline_only:
        expr = f"{{headline}} : ({expr})"
    return expr, words


def _where(qq: Query, args: list) -> list[str]:
    w = ["1=1"]
    if qq.lang:
        w.append("a.language=?")
        args.append(qq.lang)
    if qq.country:
        w.append("a.id IN (SELECT article_id FROM mentions WHERE entity_id=?)")
        args.append(f"country:{qq.country.upper()}")
    if qq.entity:
        w.append("a.id IN (SELECT article_id FROM mentions WHERE entity_id=?)")
        args.append(qq.entity)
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
    qq.match = qq.match if qq.match in MATCHES else "words"
    headline_only = qq.where == "headline"
    text_col = "a.headline" if headline_only else "(COALESCE(a.headline,'') || ' ' || COALESCE(a.lead,''))"
    if q:
        items = parse(q)
        if CJK.search(q):
            qq.terms = [t for k, t, _ in items if k == "word"]
            qq.patterns = [term_pattern(t, "inside", qq.case) for t in qq.terms]
            for t in qq.terms:
                where.append(f"{text_col} LIKE ?")
                args.append(f"%{t}%")
            for t in [t for k, t, _ in items if k == "not"]:
                where.append(f"{text_col} NOT LIKE ?")
                args.append(f"%{t}%")
        else:
            expr, qq.terms = fts_expr(q, qq.match, headline_only)
            qq.patterns = [term_pattern(t, qq.match, qq.case) for t in qq.terms]
            if expr:
                joins += " JOIN articles_fts f ON f.rowid=a.id"
                where.append("articles_fts MATCH ?")
                args.append(expr)
            # The index only knows whole words, any case. Exact case, or letters inside a word,
            # are checked again on the text itself (only when there is no OR, which would need
            # the same logic twice).
            has_or = any(k == "op" and t == "OR" for k, t, _ in items)
            if (qq.case or qq.match == "inside") and not has_or:
                for pat in qq.patterns:
                    where.append(f"{text_col} REGEXP ?")
                    args.append(pat)
    where += _where(qq, args)
    return f"{joins} WHERE {' AND '.join(where)}", args


def run(con, qq: Query) -> dict:
    """Results, the total, counts by language / ownership / country / day for the whole match."""
    qq.sort = qq.sort if qq.sort in SORTS else "newest"
    con.create_function("REGEXP", 2, _regexp, deterministic=True)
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
        f"(SELECT COUNT(*) FROM articles c WHERE c.wire_of=a.id) copies, "
        f"(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1) en_headline "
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
    return {"total": total, "rows": rows, "facets": facets, "terms": qq.terms, "patterns": qq.patterns}


_compiled: dict[str, re.Pattern] = {}


def _regexp(pat: str, text: str | None) -> int:
    if text is None:
        return 0
    rx = _compiled.get(pat)
    if rx is None:
        rx = _compiled[pat] = re.compile(pat)
    return 1 if rx.search(text) else 0


def count(con, qq: Query) -> int:
    """Only how many articles match (for saved searches)."""
    con.create_function("REGEXP", 2, _regexp, deterministic=True)
    base, args = _matching(con, qq)
    try:
        return con.execute(f"SELECT COUNT(*) {base}", args).fetchone()[0]
    except Exception:
        return 0


def compare(con, terms: list[str], base: Query, per: str = "day") -> dict:
    """How often each search shows up over time, like a search-trends chart.

    Every term uses the same filters (language, owner, dates, match, case...). Counts are
    given as articles, and per 1,000 articles collected in that period with the same filters,
    so a busy day for collecting does not look like a jump in interest.
    """
    con.create_function("REGEXP", 2, _regexp, deterministic=True)
    cut = 7 if per == "week" else 10
    key = ("strftime('%Y-W%W', a.seen_at)" if per == "week" else f"substr(a.seen_at,1,{cut})")
    allq = Query(**{**base.__dict__, "q": "", "terms": [], "patterns": []})
    b, args = _matching(con, allq)
    totals = {r[0]: r[1] for r in con.execute(f"SELECT {key} k, COUNT(*) {b} GROUP BY k", args)}
    out, errors = [], []
    for t in [t.strip() for t in terms if t and t.strip()][:6]:
        qq = Query(**{**base.__dict__, "q": t, "terms": [], "patterns": []})
        b, args = _matching(con, qq)
        try:
            got = {r[0]: r[1] for r in con.execute(f"SELECT {key} k, COUNT(*) {b} GROUP BY k", args)}
        except Exception as exc:
            errors.append(f"{t}: could not read that search ({exc})")
            continue
        out.append({"term": t, "counts": got, "total": sum(got.values())})
    periods = sorted(set(totals) | {k for s in out for k in s["counts"]})
    for s in out:
        s["values"] = [s["counts"].get(p, 0) for p in periods]
        s["per1000"] = [round(1000 * s["counts"].get(p, 0) / totals[p], 2) if totals.get(p) else None for p in periods]
        del s["counts"]
    return {"periods": periods, "all": [totals.get(p, 0) for p in periods], "series": out, "errors": errors}
