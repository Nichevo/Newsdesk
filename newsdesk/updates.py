"""Fast war updates: the newest posts from the public Telegram channels Newsdesk reads, tagged.

Each post gets its countries (from the fast path's country tags) and a kind from its English words:
escalation (attacks, strikes, advances), calming (ceasefire, talks, exchanges) or development
(anything else). These are unchecked posts (marked so wherever they show), sent to worldmodel in the
summary as `war_updates` so it can match them to its wars by country.
"""

from __future__ import annotations

import re

ESCALATION = re.compile(r"\b(strikes?|struck|attack(?:s|ed)?|missiles?|drones?|shell(?:ing|ed)|bomb(?:s|ing|ed)?|"
                        r"offensive|assault|advanc(?:e|es|ed|ing)|captur(?:e|ed|es)|killed|dead|explosions?|"
                        r"airstrikes?|air strikes?|rockets?|clash(?:es)?|fighting|invad(?:e|ed|es)|mobili[sz]ation|"
                        r"escalat\w*|raid(?:s|ed)?|interceptions?|intercepted|ambush)\b", re.I)
CALMING = re.compile(r"\b(ceasefire|cease-fire|truce|talks|negotiat\w*|agreement|deal|withdraw\w*|pull(?:s|ed)? back|"
                     r"prisoner (?:swap|exchange)|exchange of prisoners|humanitarian corridor|de-?escalat\w*|peace|"
                     r"aid convoy|evacuat\w*|release[sd]? hostages?|hostages? released)\b", re.I)


def kind(text: str) -> str:
    calm, esc = len(CALMING.findall(text)), len(ESCALATION.findall(text))
    if calm > esc:
        return "calming"
    if esc:
        return "escalation"
    return "development"


def latest(con, hours: int = 24, country: str = "", limit: int = 100) -> list[dict]:
    rows = [dict(r) for r in con.execute(
        "SELECT a.id, a.seen_at, a.published_at, a.url, a.language, a.headline, a.lead, s.address channel, o.name outlet, "
        "(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1) en, "
        "(SELECT group_concat(substr(m.entity_id, 9)) FROM mentions m WHERE m.article_id=a.id AND m.entity_id LIKE 'country:%') countries "
        "FROM articles a JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id "
        "WHERE s.kind='telegram' AND a.seen_at>=datetime('now', ?) ORDER BY a.seen_at DESC LIMIT ?",
        (f"-{int(hours)} hours", limit * 3 if country else limit))]
    out = []
    for r in rows:
        cs = sorted(set((r.pop("countries") or "").split(",")) - {""})
        if country and country.upper() not in cs:
            continue
        text = r["en"] or (r["headline"] if r["language"] == "en" else "") or ""
        out.append({"id": r["id"], "at": r["published_at"] or r["seen_at"], "channel": r["outlet"] or r["channel"],
                    "text": (r["en"] or r["headline"] or "")[:280], "original": r["headline"][:280] if r["en"] else None,
                    "language": r["language"], "countries": cs, "kind": kind(text) if text else "development",
                    "url": r["url"]})
        if len(out) >= limit:
            break
    return out
