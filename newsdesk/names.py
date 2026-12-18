"""Finding countries (and later people, groups and places) named in an article.

Country names in 16 languages ship in data/countries.json. worldmodel can add more names by
writing in/names.json ({"entities": [{"id": "country:NZL", "kind": "country", "name": "New Zealand",
"names": {"en": ["Kiwi"], "*": ["NZ"]}}]}); they are merged in at each start.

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


def load_entities() -> list[dict]:
    """Every entity with names by language: [{id, kind, name, worldmodel_id, names: {lang: [..]}}]."""
    data = json.loads(COUNTRIES.read_text(encoding="utf-8"))
    out = {}
    for iso3, by_lang in data.items():
        names = {l: [n for n in v if n not in DROP] for l, v in by_lang.items()}
        main = (by_lang.get("en") or [iso3])[0]  # the plain English name comes first in the file
        out[f"country:{iso3}"] = {"id": f"country:{iso3}", "kind": "country", "name": main, "worldmodel_id": iso3,
                                  "names": names}
    extra = config.home() / "in" / "names.json"
    if extra.exists():
        try:
            for e in json.loads(extra.read_text(encoding="utf-8")).get("entities", []):
                cur = out.setdefault(e["id"], {"id": e["id"], "kind": e.get("kind", "thing"), "name": e.get("name", e["id"]),
                                               "worldmodel_id": e.get("worldmodel_id"), "names": {}})
                for l, v in (e.get("names") or {}).items():
                    cur["names"][l] = sorted(set(cur["names"].get(l, [])) | set(v))
        except (ValueError, KeyError, TypeError):
            pass  # a broken file from worldmodel must not stop the worker
    return list(out.values())


def save_entities(con, ents: list[dict]) -> int:
    with con:
        for e in ents:
            con.execute("INSERT INTO entities(id, kind, name, worldmodel_id) VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE "
                        "SET name=excluded.name, worldmodel_id=excluded.worldmodel_id", (e["id"], e["kind"], e["name"],
                                                                                        e.get("worldmodel_id")))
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
    """Finds entities in text, per language. Build once, use for many articles."""

    def __init__(self, ents: list[dict]):
        by_lang: dict[str, list[tuple[str, str]]] = {}
        for e in ents:
            for l, v in e["names"].items():
                for n in v:
                    if len(n) >= 2:
                        by_lang.setdefault(l, []).append((n, e["id"]))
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
        return hits
