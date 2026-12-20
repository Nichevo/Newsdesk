"""Finding countries (and later people, groups and places) named in an article.

Country names in 16 languages ship in data/countries.json. worldmodel can add more names by
writing in/names.json ({"entities": [{"id": "country:NZL", "kind": "country", "name": "New Zealand",
"names": {"en": ["Kiwi"], "*": ["NZ"]}}]}). Other apps add their own file beside it (MarketMonitor writes
in/marketmonitor.json with companies and sectors, which may carry stock "tickers"). Every in/*.json is read; a
broken one is skipped. The files are read again when they change.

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
    for p in in_files():
        try:
            st = p.stat()
            out.append((p.name, st.st_mtime_ns, st.st_size))
        except OSError:
            pass
    return tuple(out)


TICKER_RX = re.compile(rf"\$([A-Za-z0-9][A-Za-z0-9.\-]{{0,11}})|\(([A-Z0-9][A-Z0-9.\-]{{0,11}})\)"
                       rf"|{EXCHANGES}\s?:\s?([A-Z0-9][A-Z0-9.\-]{{0,11}})")
WORD = re.compile(r"\w+")


def bare_ticker(t: str) -> bool:
    """A ticker counts on its own (NVDA) only when it is 3+ capital letters and not a common word; short ones
    (F, GM, BP) would match too much text and count only as $F, (F) or NYSE: F."""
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
                                      "names": {}, "tickers": [], "source": f.name}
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
    return list(out.values())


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
            con.execute("INSERT INTO entities(id, kind, name, worldmodel_id, tickers, source) VALUES (?,?,?,?,?,?) "
                        "ON CONFLICT(id) DO UPDATE SET kind=excluded.kind, name=excluded.name, "
                        "worldmodel_id=excluded.worldmodel_id, tickers=excluded.tickers, source=excluded.source",
                        (e["id"], e["kind"], e["name"], e.get("worldmodel_id"),
                         json.dumps(e.get("tickers") or []) if e.get("tickers") else None, e.get("source")))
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


class Finder:
    """Finds entities in text, per language. Build once, use for many articles.

    Country names (and names in languages matched by word start or anywhere) go into one regex per language.
    Other names, which can be thousands of companies, go into a word lookup: each run of words in the text is
    looked up in a dict, so the time per article hardly grows with the number of names."""

    def __init__(self, ents: list[dict]):
        by_lang: dict[str, list[tuple[str, str]]] = {}
        self.words: dict[tuple, str] = {}
        self.tickers: dict[str, str] = {}
        for e in ents:
            plain = e["kind"] != "country"
            for l, v in e["names"].items():
                for n in v:
                    if len(n) < 2:
                        continue
                    if plain and l not in ANYWHERE_LANGS and l not in STEM_LANGS:
                        key = tuple(WORD.findall(n))
                        if key:
                            self.words.setdefault(key, e["id"])
                            continue
                    by_lang.setdefault(l, []).append((n, e["id"]))
            for t in e.get("tickers") or []:
                t = str(t).strip()
                if t and len(t) <= 12:
                    self.tickers.setdefault(t, e["id"])
                    if bare_ticker(t):
                        self.words.setdefault((t,), e["id"])
        self.longest = max((len(k) for k in self.words), default=0)
        self.lookup: dict[str, dict[str, str]] = {}
        self.rx: dict[str, re.Pattern] = {}
        for l, pairs in by_lang.items():
            pairs.sort(key=lambda p: -len(p[0]))
            self.lookup[l] = {}
            parts = []
            for i, (n, eid) in enumerate(pairs):
                g = f"g{i}"
                self.lookup[l][g] = eid
                parts.append(f"(?P<{g}>{_pattern(n, l)})")
            self.rx[l] = re.compile("|".join(parts))

    def find(self, text: str, lang: str | None) -> dict[str, int]:
        hits: dict[str, int] = {}
        for l in {"en", lang or "en", "*"}:
            rx = self.rx.get(l)
            if not rx:
                continue
            for m in rx.finditer(text):
                eid = self.lookup[l][m.lastgroup]
                hits[eid] = hits.get(eid, 0) + 1
        if self.words:
            toks = WORD.findall(text)
            i = 0
            while i < len(toks):
                step = 1
                for k in range(min(self.longest, len(toks) - i), 0, -1):
                    eid = self.words.get(tuple(toks[i:i + k]))
                    if eid:
                        hits[eid] = hits.get(eid, 0) + 1
                        step = k
                        break
                i += step
        if self.tickers and ("$" in text or "(" in text or ":" in text):
            for m in TICKER_RX.finditer(text):
                t = (m.group(1) or m.group(2) or m.group(3) or "").rstrip(".-")
                eid = self.tickers.get(t)
                if eid and not bare_ticker(t):  # bare-able tickers were already counted as words
                    hits[eid] = hits.get(eid, 0) + 1
        return hits
