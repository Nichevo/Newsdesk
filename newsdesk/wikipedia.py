"""Wikipedia Current events: the day's notable events, written by editors.

Not shown as news: it is the yardstick. Each item goes into the test set, so we can measure
how many of the events Wikipedia lists our own collection found (target: 90% of them among
our top 50 stories of the day, once grouping exists).
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone

import httpx

from newsdesk import collect

MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December"]


def page_title(d: date) -> str:
    return f"Portal:Current_events/{d.year}_{MONTHS[d.month - 1]}_{d.day}"


def wiki_plain(s: str) -> str:
    s = re.sub(r"<ref[^>]*?/>|<ref[^>]*>.*?</ref>", "", s, flags=re.S)
    s = re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]+)\]\]", r"\1", s)
    s = re.sub(r"\[https?://\S+ ([^\]]+)\]", r"\1", s)
    s = re.sub(r"\[https?://\S+\]", "", s)
    s = re.sub(r"\{\{[^}]*\}\}", "", s)
    s = re.sub(r"'{2,}", "", s)
    return re.sub(r"\s+", " ", s).strip()


def parse(text: str) -> list[dict]:
    """Bulleted items with their section and topic chain."""
    out, section, chain = [], "", []
    for line in text.splitlines():
        line = line.rstrip()
        m = re.match(r"^'''(.+?)'''\s*$", line) or re.match(r"^;\s*(.+)$", line)
        if m:
            section, chain = wiki_plain(m.group(1)), []
            continue
        m = re.match(r"^(\*+)\s*(.*)$", line)
        if not m:
            continue
        depth, body = len(m.group(1)), wiki_plain(m.group(2))
        if not body:
            continue
        chain = chain[:depth - 1]
        has_link = "(" in body and ")" in body and re.search(r"\(([^()]+)\)\s*$", body)
        if has_link or len(body) > 80:
            out.append({"section": section, "topics": list(chain), "text": body})
        chain.append(body)
    return out


def fetch_day(http: httpx.Client, d: date) -> list[dict] | None:
    url = f"https://en.wikipedia.org/w/index.php?title={page_title(d)}&action=raw"
    collect.polite_wait(url)
    r = http.get(url)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return parse(r.text)


def run(con, s: dict, http: httpx.Client | None = None, today: date | None = None) -> int:
    if not s.get("wikipedia_on", True):
        return 0
    today = today or datetime.now(timezone.utc).date()
    own = http is None
    http = http or collect.client()
    n = 0
    try:
        for d in (today - timedelta(days=1), today):
            items = fetch_day(http, d) or []
            with con:
                for it in items:
                    key = "wce:" + hashlib.sha1(f"{d}|{it['text']}".encode()).hexdigest()[:20]
                    cur = con.execute("INSERT OR IGNORE INTO testset(kind, day, input, expected, key) VALUES (?,?,?,?,?)",
                                      ("wiki_current_events", d.isoformat(), it["text"],
                                       json.dumps({"section": it["section"], "topics": it["topics"]}), key))
                    n += cur.rowcount
    finally:
        if own:
            http.close()
    return n
