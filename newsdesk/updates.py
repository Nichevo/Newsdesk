"""Fast war updates: the newest posts from the public Telegram channels Newsdesk reads, tagged.

Each post gets its countries (from the fast path's country tags) and a kind from its English words
(the translation when the post is in another language): escalation (attacks, strikes, advances), calming
(ceasefire, talks, exchanges), development (other war and security news), other (no war or security words,
e.g. a protest march; left out of the Desk panel and the summary) or waiting (not translated yet; Telegram
posts are translated first). These are unchecked posts (marked so wherever they show), sent to worldmodel in the
summary as `war_updates` so it can match them to its wars by country.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from newsdesk import themes

ESCALATION = re.compile(r"\b(strikes?|struck|attack(?:s|ed)?|missiles?|drones?|shell(?:ing|ed)|bomb(?:s|ing|ed)?|"
                        r"offensive|assault|advanc(?:e|es|ed|ing)|captur(?:e|ed|es)|killed|dead|explosions?|"
                        r"airstrikes?|air strikes?|rockets?|clash(?:es)?|fighting|invad(?:e|ed|es)|mobili[sz]ation|"
                        r"escalat\w*|raid(?:s|ed)?|interceptions?|intercepted|ambush)\b", re.I)
CALMING = re.compile(r"\b(ceasefire|cease-fire|truce|talks|negotiat\w*|agreement|deal|withdraw\w*|pull(?:s|ed)? back|"
                     r"prisoner (?:swap|exchange)|exchange of prisoners|humanitarian corridor|de-?escalat\w*|peace|"
                     r"aid convoy|evacuat\w*|release[sd]? hostages?|hostages? released)\b", re.I)


KINDS = ("escalation", "calming", "development", "other", "waiting")
# war and security words that the conflict theme leaves out but these channels use a lot
WAR = re.compile(r"\b(front|soldiers?|forces|occupation|occupied|settlers?|prisoners?|detain\w*|arrest\w*|siege|"
                 r"IDF|Hamas|Hezbollah|Houthis?|Wagner|militia\w*|navy|naval|warships?|air ?force|air defen[cs]e|"
                 r"sirens?|curfew|martial law|security forces|intelligence|sabotage|partisans?|incursion|frontier)\b", re.I)


def kind(text: str) -> str:
    calm, esc = len(CALMING.findall(text)), len(ESCALATION.findall(text))
    if calm > esc:
        return "calming"
    if esc:
        return "escalation"
    _, pat = themes.THEMES["conflict"]
    return "development" if themes._counts("conflict", pat, text) or WAR.search(text) else "other"


def latest(con, hours: int = 24, country: str = "", limit: int = 100, war_only: bool = False,
           english_only: bool = False) -> list[dict]:
    """Newest posts first. war_only leaves out posts of kind 'other'; english_only also leaves out posts
    still waiting for a translation."""
    rows = [dict(r) for r in con.execute(
        "SELECT a.id, a.seen_at, a.published_at, a.url, a.language, a.headline, a.lead, s.address channel, o.name outlet, "
        "(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1) en, "
        "(SELECT group_concat(substr(m.entity_id, 9)) FROM mentions m WHERE m.article_id=a.id AND m.entity_id LIKE 'country:%') countries "
        "FROM articles a JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id "
        "WHERE s.kind='telegram' AND a.seen_at>=? ORDER BY a.seen_at DESC LIMIT ?",
        ((datetime.now(timezone.utc) - timedelta(hours=int(hours))).isoformat(timespec="seconds"), limit * 3 if (country or war_only or english_only) else limit))]
    out = []
    for r in rows:
        cs = sorted(set((r.pop("countries") or "").split(",")) - {""})
        if country and country.upper() not in cs:
            continue
        text = r["en"] or (r["headline"] if r["language"] == "en" else "") or ""
        k = kind(text) if text else "waiting"
        if (war_only or english_only) and k == "other" or english_only and k == "waiting":
            continue
        out.append({"id": r["id"], "at": r["published_at"] or r["seen_at"], "channel": r["outlet"] or r["channel"],
                    "text": (r["en"] or r["headline"] or "")[:280], "original": r["headline"][:280] if r["en"] else None,
                    "language": r["language"], "countries": cs, "kind": k, "url": r["url"]})
        if len(out) >= limit:
            break
    return out
