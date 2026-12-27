"""Links in a feed must lead to the outlet's own site.

A feed whose address has lapsed or been taken over can fill up with links to other places, and an outlet's feed
sometimes carries a partner's adverts. Such items are left out and counted on the Sources page, where a site that
does belong to the outlet can be allowed with a button.

An outlet's own sites are: the site its feeds are on, `sites` in sources.toml, the ones allowed by hand, and the
ones its stored articles already lead to (BBC's feeds are on bbci.co.uk but link to bbc.com). Those are counted
again once a day. An outlet with hardly any articles yet is taken at its word: the sites most of its links lead to.
Aggregators (`links = "any"` in sources.toml: Hacker News, Techmeme) link elsewhere on purpose and are not checked.
"""

from __future__ import annotations

import json
import time
from collections import Counter

from newsdesk import config, sources

LEAST = 3                        # stored articles on a site before it counts as the outlet's
NEW_OUTLET = 10                  # fewer stored articles than this: go by what the feed itself mostly links to
NEW_SHARE = 0.2
RELEARN_HOURS = 24
AGGREGATORS = {"hnrss.org", "techmeme.com"}   # known ones, for a sources.toml of your own without `links`

_toml: tuple = (None, {})


def _file():
    return config.path("state", "feed_sites.json")


def _read() -> dict:
    try:
        d = json.loads(_file().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(d: dict) -> None:
    p = _file()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def learn(con, force: bool = False) -> dict:
    """The sites each outlet's stored articles lead to, counted again when a day old."""
    from newsdesk.collect import site
    d = _read()
    if not force and time.time() - float(d.get("at") or 0) < RELEARN_HOURS * 3600:
        return d
    got: dict[str, Counter] = {}
    for oid, url in con.execute("SELECT s.outlet_id, a.url FROM articles a JOIN sources s ON s.id=a.source_id WHERE s.kind='rss'"):
        got.setdefault(oid, Counter())[site(url)] += 1
    d = {"at": time.time(), "outlets": {o: dict(c.most_common(60)) for o, c in got.items()}, "allowed": _read().get("allowed") or {}}
    _write(d)
    return d


def allow(outlet: str, where: str) -> None:
    """Take a site as the outlet's own from now on (the button on the Sources page)."""
    d = _read()
    mine = d.setdefault("allowed", {}).setdefault(outlet, [])
    if where not in mine:
        mine.append(where)
    _write(d)


def allowed() -> dict[str, list[str]]:
    return _read().get("allowed") or {}


def _listed() -> dict[str, dict]:
    """sources.toml by outlet, read again only when the file changes."""
    global _toml
    try:
        f = sources.file()
        key = (str(f), f.stat().st_mtime)
        if _toml[0] != key:
            _toml = (key, {o["id"]: o for o in sources.load()})
        return _toml[1]
    except (OSError, ValueError):
        return {}


def check(con, source: dict, items: list[dict]) -> tuple[list[dict], Counter]:
    """(the items that lead to the outlet's own site, how many led to each other site)."""
    from newsdesk.collect import site
    oid = source.get("outlet_id")
    entry = _listed().get(oid) or {}
    if source["kind"] != "rss" or entry.get("links") == "any" or site(source["address"]) in AGGREGATORS or not items:
        return items, Counter()
    d = learn(con)
    seen = (d.get("outlets") or {}).get(oid) or {}
    own = {site(source["address"])} | {site(f["address"]) for f in entry.get("feeds", [])} | {site(x) for x in entry.get("sites", [])}
    own |= set((d.get("allowed") or {}).get(oid) or []) | {s for s, n in seen.items() if n >= LEAST}
    if sum(seen.values()) < NEW_OUTLET:
        now = Counter(site(it["url"]) for it in items)
        own |= {s for s, n in now.items() if n >= max(1, NEW_SHARE * len(items))}
    keep, other = [], Counter()
    for it in items:
        s = site(it["url"])
        if s and s in own and it["url"].lower().startswith(("http://", "https://")):
            keep.append(it)
        else:
            other[s or "no address"] += 1
    return keep, other
