"""Population, GDP and measures of harm per country, and a few monthly figures, from worldmodel.

Population and GDP let coverage be read per person and per GDP. Deaths in fighting (UCDP/ACLED) and
internally displaced people (UNHCR) are the "harm" the Under-covered view sets news against. Monthly food
prices, consumer prices and unemployment (SERIES) are what "News before figures" compares news with.

worldmodel already keeps both (pop_total, gdp_usd). Once a week the `figures` step asks its API
(GET <worldmodel_url>/api/v1/map, latest figure up to five years back) and keeps the answer in
state/country_figures.json. When worldmodel is not running the last copy is used; with none, the
Map's per person and per GDP views say so.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import httpx

from newsdesk import config

log = logging.getLogger(__name__)

INDICATORS = {"pop": "pop_total", "gdp": "gdp_usd", "deaths": "fighting_deaths", "displaced": "idps"}
SERIES = ("m_food_cpi_yoy", "m_cpi_yoy", "m_unemployment")   # monthly, for News before figures
SERIES_YEARS = 6
EVERY_DAYS = 7


def path():
    return config.path("state", "country_figures.json")


def load() -> dict | None:
    try:
        return json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def fetch(url: str, client: httpx.Client, year: int) -> dict:
    out: dict = {"made_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "year": year}
    for key, ind in INDICATORS.items():
        try:
            r = client.get(f"{url.rstrip('/')}/api/v1/map", params={"indicator": ind, "year": year, "back": 5}, timeout=30)
            r.raise_for_status()
            out[key] = {row["entity_id"]: float(row["value"]) for row in r.json().get("rows", [])
                        if row.get("value") and len(str(row.get("entity_id", ""))) == 3}
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            if key in ("pop", "gdp"):
                raise
            out[key] = {}            # harm figures are extra: a worldmodel without them still gives population and GDP
    try:                     # monthly series for the countries with figures (an older worldmodel may not answer)
        r = client.get(f"{url.rstrip('/')}/api/v1/series-many", timeout=60,
                       params={"indicators": ",".join(SERIES), "entities": ",".join(sorted(out["pop"])),
                               "start": year - SERIES_YEARS, "end": year})
        r.raise_for_status()
        out["series"] = {ind: _months(rows) for ind, rows in r.json().items() if ind in SERIES}
    except (httpx.HTTPError, ValueError, AttributeError, KeyError, TypeError) as exc:
        log.info("Monthly figures not read from worldmodel: %s", exc)
        out["series"] = {}
    return out


def _months(rows: list) -> dict[str, dict[str, float]]:
    """entity -> {YYYY-MM: value} from worldmodel series rows (period_start or period, value)."""
    out: dict[str, dict[str, float]] = {}
    for r in rows or []:
        e, v = r.get("entity_id"), r.get("value")
        p = str(r.get("period_start") or r.get("period") or "")[:7]
        if e and v is not None and len(p) == 7 and p[4] == "-":
            out.setdefault(e, {})[p] = float(v)
    return out


def run(con, s: dict, client: httpx.Client | None = None, now: datetime | None = None) -> int:
    """Refresh the copy once a week. Returns countries read (0 when not due or worldmodel did not answer)."""
    now = now or datetime.now(timezone.utc)
    cur = load()
    if cur and "deaths" in cur and (now - datetime.fromisoformat(cur["made_at"])).days < EVERY_DAYS:
        return 0
    own = client is None
    client = client or httpx.Client()
    try:
        got = fetch(s.get("worldmodel_url", "http://127.0.0.1:8000"), client, now.year)
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        log.info("Population and GDP not read from worldmodel: %s", exc)
        return 0
    finally:
        if own:
            client.close()
    if not got["pop"]:
        return 0
    path().write_text(json.dumps(got), encoding="utf-8")
    return len(got["pop"])
