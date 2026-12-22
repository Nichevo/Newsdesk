"""Finding countries (and later people, groups and places) named in an article.

Country names in 16 languages ship in data/countries.json. worldmodel can add more names by
writing in/names.json ({"entities": [{"id": "country:NZL", "kind": "country", "name": "New Zealand",
"names": {"en": ["Kiwi"], "*": ["NZ"]}}]}). Other apps add their own file beside it (MarketMonitor writes
in/marketmonitor.json with companies and sectors, which may carry stock "tickers"). Every in/*.json is read; a
broken one is skipped. The files are read again when they change.

Market topics (index:^NZ50, currency:NZDUSD=X, rate:^TNX, commodity:GC=F, crypto:BTC-USD, bank:RBNZ, data:NZ-CPI)
are entities like companies, with three optional rules (see RULES): "context" = the article must also hold one of
these words (gold counts beside "ounce" or "futures"), "exclude" = drop the match when one of these words is there
(medal, Olympic), "related" = ids whose stories also belong to this one (the RBNZ for the New Zealand dollar; see
entities.py). "yahoo" (the symbol) and "country" are kept for lookups.

Matching per language: whole words for most; word starts for languages that change word
endings (Russian, Ukrainian, Turkish, German, Indonesian); anywhere in the text for scripts
without spaces or with attached prefixes (Chinese, Japanese, Korean, Arabic, Persian, Hebrew,
Hindi). English names are also looked for in every language, as they often appear as is.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from newsdesk import config

COUNTRIES = Path(__file__).parent / "data" / "countries.json"
STEM_LANGS = {"ru", "uk", "tr", "de", "id", "pl", "sr", "ro"}
ANYWHERE_LANGS = {"zh", "ja", "ko", "ar", "fa", "he", "hi", "bn", "ne"}
DROP = {"English"}  # usually the language, not the country


TICKER_STOP = {"ALL", "AND", "ARE", "BIG", "CAN", "CEO", "EUR", "FOR", "GDP", "HAS", "IPO", "KEY", "NEW", "NOT", "NOW",
               "ONE", "OUT", "THE", "USA", "USD", "WAR", "WHO", "WIN", "YOU", "NZD", "AUD", "GBP", "JPY", "CNY", "LIVE"}
EXCHANGES = r"(?:NYSE|NASDAQ|Nasdaq|LSE|ASX|NZX|TSX|HKEX|SGX|TSE|TYO|KRX|BSE|NSE|SIX|FRA|XETRA|Euronext|AMEX)"


def in_files() -> list[Path]:
    """The name files in in/: names.json (worldmodel) first, then every other *.json (e.g. marketmonitor.json)."""
    d = config.home() / "in"
    if not d.is_dir():
        return []
    files = sorted(p for p in d.glob("*.json") if p.is_file())
    return sorted(files, key=lambda p: p.name != "names.json")


def files_stamp() -> tuple:
    """Changes when any name file in in/ is added, changed or removed (and with the Newsdesk folder)."""
    out = [str(config.home())]
    for p in in_files() + [config.path("state", "wikidata_names.json"), config.path("state", "learned_entities.json")]:
        try:
            st = p.stat()
            out.append((p.name, st.st_mtime_ns, st.st_size))
        except OSError:
            pass
    return tuple(out)


TICKER_RX = re.compile(rf"\$([A-Za-z0-9][A-Za-z0-9.\-]{{0,11}})|\(([A-Z0-9][A-Z0-9.\-]{{0,11}})\)"
                       rf"|{EXCHANGES}\s?:\s?([A-Z0-9][A-Z0-9.\-]{{0,11}})")
WORD = re.compile(r"\w+")
BREAK = re.compile(r"[,;:.!?]\s")


RULES = ("context", "exclude", "related")
# Built-in rules for company names that are also places, rivers or sports leagues, keyed by Yahoo symbol. They are
# added to whatever the name files say (MarketMonitor's file can carry the same words). "names" adds brand names,
# "no_tickers" stops a ticker being matched on its own.
RETAIL = ["store", "stores", "retailer", "retail", "outdoor", "brand", "brands", "sales", "shares", "Rip Curl", "Oboz",
          "KMD", "NZX", "ASX", "profit", "earnings", "chief executive", "CEO"]
BUILT_IN = {
    "KMD.NZ": {"names": ["Kathmandu", "Rip Curl", "Oboz"], "context": RETAIL,
               "exclude": ["Nepal", "Nepali", "Nepalese", "Everest", "Himalaya", "Himalayas", "Himalayan"]},
    "IPL.NZ": {"no_tickers": True},
    "AMZN": {"exclude": ["rainforest", "rain forest", "river", "basin", "deforestation", "Brazil", "Amazonia",
                         "Amazonian", "indigenous", "jungle", "Amazonas", "Colombia", "Colombian", "Peru", "Peruvian",
                         "Ecuador", "tribe", "tribes"]},
    "XYZ": {"exclude": ["St Peter's Square", "Times Square", "Red Square", "Tahrir Square", "Trafalgar Square",
                        "Tiananmen", "Independence Square", "Maidan", "town square", "Square in", "square metres",
                        "square meters", "square kilometres"]},
    "V": {"context": ["card", "cards", "payment", "payments", "Mastercard", "shares", "fintech", "merchant", "merchants",
                      "fees", "network", "stock", "earnings", "transactions"]},
    "STO.AX": {"context": ["oil", "gas", "LNG", "energy", "Barossa", "Narrabri", "Moomba", "shares", "ASX", "Woodside",
                           "emissions", "petroleum", "carbon", "pipeline", "EPA", "drilling", "chief executive", "CEO"]},
    "SAN.MC": {"context": ["bank", "banks", "banking", "Banco", "shares", "profit", "loans", "customers", "branch",
                           "branches", "mortgage", "mortgages", "asset manager", "Botín", "Botin", "lender", "financial"]},
    "TTWO": {"names": ["GTA VI", "GTA 6", "GTA-6", "Grand Theft Auto VI", "Rockstar Games"]},
    "RTX": {"exclude": ["Nvidia", "GeForce", "graphics card", "graphics cards", "GPU", "GPUs", "gaming"]},
}
KEEP = ("yahoo", "country")
# words that show a market moved; they also count as context for entities that ask for context
MOVE_WORDS = ("rise", "rises", "rising", "rose", "gain", "climb", "jump", "rally", "rallies", "surge", "soar", "higher",
              "firm", "strengthen", "advance", "record high", "fall", "falls", "fell", "slide", "slid", "drop", "dip",
              "slump", "sink", "sank", "tumble", "plunge", "weaken", "lower", "ease", "eases", "eased", "sag", "retreat",
              "lowest", "highest", "low against", "high against")


# a bare ticker (KMD, GMT, IPL, NET) counts only beside one of these: on its own it is too often a place, a time
# zone, a cricket league or .NET
MARKET_CTX = re.compile(r"(?<!\w)(shares?|stocks?|NYSE|NASDAQ|Nasdaq|NZX|ASX|TSX|LSE|earnings|investors?|analysts?|"
                        r"price target|market cap\w*|dividends?|sharemarket|traders?|per cent)(?!\w)|%", re.I)


def bare_ticker(t: str) -> bool:
    """A ticker counts on its own (NVDA) only when it is 3+ capital letters and not a common word, and the text
    has a market word (see MARKET_CTX); short ones (F, GM, BP) would match too much text and count only as $F,
    (F) or NYSE: F."""
    return len(t) >= 3 and t.isalpha() and t.isupper() and t not in TICKER_STOP


def load_entities(problems: list | None = None) -> list[dict]:
    """Every entity with names by language: [{id, kind, name, worldmodel_id, names: {lang: [..]}, tickers, source}].

    Countries ship with Newsdesk. Every in/*.json with {"entities": [...]} adds or extends entities; a broken file
    is skipped (noted in `problems`) and the others still load."""
    data = json.loads(COUNTRIES.read_text(encoding="utf-8"))
    out = {}
    for iso3, by_lang in data.items():
        names = {l: [n for n in v if n not in DROP] for l, v in by_lang.items()}
        main = (by_lang.get("en") or [iso3])[0]  # the plain English name comes first in the file
        out[f"country:{iso3}"] = {"id": f"country:{iso3}", "kind": "country", "name": main, "worldmodel_id": iso3,
                                  "names": names, "tickers": [], "source": "built in"}
    for f in in_files():
        try:
            got = json.loads(f.read_text(encoding="utf-8-sig"))
            items = got.get("entities", []) if isinstance(got, dict) else []
        except (OSError, ValueError) as exc:  # a broken file from another app must not stop the worker
            if problems is not None:
                problems.append(f"{f.name}: {exc}")
            continue
        for e in items:
            try:
                eid = str(e["id"]).strip()
                if not eid or ":" not in eid:
                    raise ValueError("id must look like kind:name")
                cur = out.get(eid)
                if cur is None:
                    cur = out[eid] = {"id": eid, "kind": str(e.get("kind") or eid.split(":", 1)[0]),
                                      "name": str(e.get("name") or eid), "worldmodel_id": e.get("worldmodel_id"),
                                      "names": {}, "tickers": [], "source": f.name, "rules": {}}
                rules = cur.setdefault("rules", {})
                for k in RULES:
                    v = e.get(k)
                    if v:
                        v = [v] if isinstance(v, str) else [str(x) for x in v]
                        rules[k] = sorted(set(rules.get(k, [])) | {x for x in v if x.strip()})
                for k in KEEP:
                    if e.get(k) and not rules.get(k):
                        rules[k] = str(e[k])
                for l, v in (e.get("names") or {}).items():
                    v = [v] if isinstance(v, str) else [str(x) for x in v]
                    cur["names"][l] = sorted(set(cur["names"].get(l, [])) | set(v))
                if cur["kind"] != "country" and e.get("name") and str(e["name"]) not in cur["names"].get("en", []):
                    cur["names"]["en"] = sorted(set(cur["names"].get("en", [])) | {str(e["name"])})
                t = e.get("tickers") or []
                cur["tickers"] = sorted(set(cur["tickers"]) | {str(x) for x in ([t] if isinstance(t, str) else t)})
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                if problems is not None:
                    problems.append(f"{f.name}: an entry was skipped ({exc})")
    add_learned(out)
    for e in out.values():
        add_built_in(e)
    add_wikidata(out)
    return list(out.values())


def add_learned(out: dict) -> None:
    """People and organisations learned from the news (learn.py), unless a name file already lists them."""
    try:
        got = json.loads(config.path("state", "learned_entities.json").read_text(encoding="utf-8")).get("entities") or []
    except (OSError, ValueError, AttributeError):
        return
    for e in got:
        if not isinstance(e, dict) or not isinstance(e.get("id"), str) or e["id"] in out:
            continue
        out[e["id"]] = {"id": e["id"], "kind": str(e.get("kind") or "person"), "name": str(e.get("name") or e["id"]),
                        "worldmodel_id": None, "names": {k: [str(x) for x in v] for k, v in (e.get("names") or {}).items()
                                                         if isinstance(v, list)},
                        "tickers": [], "source": "learned", "rules": {}}


def add_wikidata(out: dict) -> None:
    """Names in other languages found on Wikidata (tidyups.wikidata), for entities the files already list."""
    try:
        got = json.loads(config.path("state", "wikidata_names.json").read_text(encoding="utf-8")).get("names") or {}
    except (OSError, ValueError, AttributeError):
        return
    for eid, by_lang in got.items():
        cur = out.get(eid)
        if cur is None or not isinstance(by_lang, dict):
            continue
        for l, v in by_lang.items():
            if l != "en" and isinstance(v, list):
                cur["names"][l] = sorted(set(cur["names"].get(l, [])) | {str(x) for x in v})


def add_built_in(e: dict) -> None:
    """Add the built-in rules (BUILT_IN) for an entity whose Yahoo symbol is listed."""
    sym = (e.get("rules") or {}).get("yahoo") or e["id"].split(":", 1)[1]
    b = BUILT_IN.get(sym)
    if not b or e["kind"] != "company":
        return
    rules = e.setdefault("rules", {})
    for k in ("context", "exclude"):
        if b.get(k):
            rules[k] = sorted(set(rules.get(k, [])) | set(b[k]))
    if b.get("names"):
        e["names"]["en"] = sorted(set(e["names"].get("en", [])) | set(b["names"]))
    if b.get("no_tickers"):
        e["tickers"] = []


def save_entities(con, ents: list[dict]) -> int:
    """Write entities and their names; entities that came from an in/ file which no longer lists them are removed
    (with their tags), so a company MarketMonitor drops stops showing."""
    keep = {e["id"] for e in ents}
    with con:
        gone = [r[0] for r in con.execute("SELECT id FROM entities WHERE source IS NOT NULL AND source<>'built in' "
                                          "AND kind<>'country'") if r[0] not in keep]
        for eid in gone:
            con.execute("DELETE FROM story_entities WHERE entity_id=?", (eid,))
            con.execute("DELETE FROM mentions WHERE entity_id=?", (eid,))
            con.execute("DELETE FROM entity_names WHERE entity_id=?", (eid,))
            con.execute("DELETE FROM entities WHERE id=?", (eid,))
        for e in ents:
            con.execute("INSERT INTO entities(id, kind, name, worldmodel_id, tickers, source, rules) VALUES (?,?,?,?,?,?,?) "
                        "ON CONFLICT(id) DO UPDATE SET kind=excluded.kind, name=excluded.name, "
                        "worldmodel_id=excluded.worldmodel_id, tickers=excluded.tickers, source=excluded.source, "
                        "rules=excluded.rules",
                        (e["id"], e["kind"], e["name"], e.get("worldmodel_id"),
                         json.dumps(e.get("tickers") or []) if e.get("tickers") else None, e.get("source"),
                         json.dumps(e["rules"], sort_keys=True) if e.get("rules") else None))
            con.execute("DELETE FROM entity_names WHERE entity_id=?", (e["id"],))
            for l, v in e["names"].items():
                con.executemany("INSERT OR IGNORE INTO entity_names(entity_id, language, name) VALUES (?,?,?)",
                                [(e["id"], l, n) for n in v])
    return len(ents)


def _pattern(name: str, lang: str) -> str:
    n = re.escape(name)
    if lang in ANYWHERE_LANGS:
        return n
    if lang in STEM_LANGS and len(name) > 5 and " " not in name:
        return rf"(?<!\w){re.escape(name[:-1])}\w{{0,3}}(?!\w)"
    return rf"(?<!\w){n}(?!\w)"


def _any_rx(words) -> re.Pattern | None:
    """Any of these words or phrases, at a word start, any case ("price" also finds "prices"; "%" anywhere)."""
    words = sorted({str(w).strip() for w in words if str(w).strip()}, key=len, reverse=True)
    parts = [(r"(?<!\w)" if w[:1].isalnum() else "") + re.escape(w) for w in words]
    return re.compile("|".join(parts), re.I) if parts else None


class Finder:
    """Finds entities in text, per language. Build once, use for many articles.

    Country names (and names in languages matched by word start or anywhere) go into one regex per language.
    Other names, which can be thousands of companies, go into a word lookup: each run of words in the text is
    looked up in a dict, so the time per article hardly grows with the number of names."""

    def __init__(self, ents: list[dict]):
        by_lang: dict[str, dict[str, list[str]]] = {}
        self.words: dict[tuple, list[str]] = {}   # one name can belong to several entities (NZD/USD and NZD/AUD)
        self.tickers: dict[str, str] = {}
        self.rules: dict[str, tuple] = {}
        name_keys: set[tuple] = set()
        add = lambda d, k, eid: d.setdefault(k, []).append(eid) if eid not in d.get(k, []) else None
        for e in ents:
            plain = e["kind"] != "country"
            for l, v in e["names"].items():
                for n in v:
                    if len(n) < 2:
                        continue
                    # a name written in lower case ("yen", "bitcoin") also counts at the start of a headline
                    forms = {n, n[0].upper() + n[1:]} if plain and n[0].islower() else {n}
                    for n2 in forms:
                        if plain and l not in ANYWHERE_LANGS and l not in STEM_LANGS:
                            key = tuple(WORD.findall(n2))
                            if key:
                                add(self.words, key, e["id"])
                                name_keys.add(key)
                                continue
                        add(by_lang.setdefault(l, {}), n2, e["id"])
            for t in e.get("tickers") or []:
                t = str(t).strip()
                if t and len(t) <= 12:
                    self.tickers.setdefault(t, e["id"])
                    if bare_ticker(t):
                        add(self.words, (t,), e["id"])
            r = e.get("rules") or {}
            if r.get("context") or r.get("exclude"):
                ctx = list(r.get("context") or [])
                # market words count as context for market topics, not for companies ("Kathmandu prices rise")
                more = [] if e["kind"] == "company" else list(MOVE_WORDS)
                self.rules[e["id"]] = (_any_rx(ctx + more) if ctx else None, _any_rx(r.get("exclude") or []))
        self.longest = max((len(k) for k in self.words), default=0)
        # bare tickers that are nobody's name: these need a market word in the text
        self.bare_only = {k for k in self.words if len(k) == 1 and k[0] in self.tickers and k not in name_keys}
        self.lookup: dict[str, dict[str, list[str]]] = {}
        self.rx: dict[str, re.Pattern] = {}
        for l, by_name in by_lang.items():
            pairs = sorted(by_name.items(), key=lambda p: -len(p[0]))
            self.lookup[l] = {}
            parts = []
            for i, (n, eids) in enumerate(pairs):
                g = f"g{i}"
                self.lookup[l][g] = eids
                parts.append(f"(?P<{g}>{_pattern(n, l)})")
            self.rx[l] = re.compile("|".join(parts))

    def rules_ok(self, eid: str, text: str) -> bool:
        """Does the text meet the entity's context and exclude words (see find)?"""
        ctx, excl = self.rules.get(eid, (None, None))
        return not ((excl and excl.search(text)) or (ctx and not ctx.search(text)))

    def find(self, text: str, lang: str | None, rules: bool = True, at: dict | None = None,
             short_brackets: bool = True) -> dict[str, int]:
        """Entity id -> times named. With rules, an entity that asks for context words is kept only when one is in
        the text, and one with exclude words is dropped when one is there. `at`, when given, gets the position of
        each entity's first match. short_brackets=False skips tickers of 1-2 letters in brackets ("(C)" is more
        often a party or a state than Citigroup)."""
        hits: dict[str, int] = {}

        def hit(eids, pos=0):
            for eid in eids:
                hits[eid] = hits.get(eid, 0) + 1
                if at is not None and (eid not in at or pos < at[eid]):
                    at[eid] = pos

        for l in {"en", lang or "en", "*"}:
            rx = self.rx.get(l)
            if not rx:
                continue
            for m in rx.finditer(text):
                hit(self.lookup[l][m.lastgroup], m.start())
        if self.words:
            bare: list = []
            spans = list(WORD.finditer(text))
            toks = [m.group() for m in spans]
            i = 0
            while i < len(toks):
                step = 1
                for k in range(min(self.longest, len(toks) - i), 0, -1):
                    eids = self.words.get(tuple(toks[i:i + k]))
                    # a name of several words does not run across a comma or full stop ("NZD, AUD" is not NZD/AUD)
                    if eids and k > 1 and BREAK.search(text, spans[i].end(), spans[i + k - 1].start()):
                        continue
                    if eids:
                        if k == 1 and eids and tuple(toks[i:i + 1]) in self.bare_only:
                            bare.append((eids, spans[i].start()))
                        else:
                            hit(eids, spans[i].start())
                        step = k
                        break
                i += step
            if bare and MARKET_CTX.search(text):
                for eids, pos in bare:
                    hit(eids, pos)
        if self.tickers and ("$" in text or "(" in text or ":" in text):
            for m in TICKER_RX.finditer(text):
                t = (m.group(1) or m.group(2) or m.group(3) or "").rstrip(".-")
                if not short_brackets and m.group(2) and len(t) <= 2:
                    continue
                eid = self.tickers.get(t)
                if eid and not bare_ticker(t):  # bare-able tickers were already counted as words
                    hit([eid], m.start())
        if rules and self.rules:
            for eid in [x for x in hits if x in self.rules]:
                ctx, excl = self.rules[eid]
                if (excl and excl.search(text)) or (ctx and not ctx.search(text)):
                    del hits[eid]
        return hits
