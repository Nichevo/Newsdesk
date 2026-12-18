"""Add country names in more languages to newsdesk/data/countries.json (run when adding a language).

Uses Babel's CLDR territory names. Keeps names already in the file.
  python scripts/country_names.py it pl vi
"""

import json
import sys
from pathlib import Path

import pycountry
from babel import Locale

FILE = Path(__file__).resolve().parent.parent / "newsdesk" / "data" / "countries.json"
LOCALES = {"no": ["nb"], "sr": ["sr", "sr_Latn"]}  # our language code -> Babel locales


def main(langs: list[str]) -> None:
    data = json.loads(FILE.read_text(encoding="utf-8"))
    for lang in langs:
        locs = [Locale.parse(x) for x in LOCALES.get(lang, [lang])]
        for iso3, names in data.items():
            c = pycountry.countries.get(alpha_3=iso3)
            if not c:
                continue
            found = [loc.territories.get(c.alpha_2) for loc in locs]
            have = names.setdefault(lang, [])
            for n in found:
                if n and n not in have:
                    have.append(n)
    FILE.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv[1:])
