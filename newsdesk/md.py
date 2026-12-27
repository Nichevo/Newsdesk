"""Newsdesk's main pages as Markdown, for notes, an email or an AI chat (?format=md, or the Copy as Markdown button).

Links go to outlets' own articles, because Newsdesk's own addresses work only on this PC.
"""

from __future__ import annotations

import re
from datetime import datetime

from newsdesk import desk, events, perspectives, push, stories, translate, trending, upcoming

ARTICLES = 30
EVENTS = 40


def esc(t) -> str:
    """Text that Markdown shows as it is, on one line."""
    return re.sub(r"([\\`*_\[\]<>|#])", r"\\\1", " ".join(str(t or "").split()))


def link(text: str, url: str | None) -> str:
    return f"[{esc(text)}](<{url.replace('>', '%3E')}>)" if url and url.startswith("http") else esc(text)


def when(iso: str | None, clock: bool = False) -> str:
    try:
        t = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return ""
    t = t.astimezone() if t.tzinfo else t
    return f"{t.day} {t:%b %Y}" + (f", {t:%H:%M}" if clock else "")


def _n(n, one: str) -> str:
    n = n or 0
    return f"{n:,} {one if n == 1 else one[:-1] + 'ies' if one.endswith('y') else one + 's'}"


def _foot() -> str:
    return f"\n---\nFrom Newsdesk, {when(datetime.now().astimezone().isoformat(), True)}\n"


def _story_line(con, s: dict) -> str:
    title = translate.english_title(con, s["title"], story_id=s["id"])
    bits = [_n(s.get("outlets"), "outlet")] + ([f"score {s['score']:.0f}"] if s.get("score") is not None else [])
    where = s.get("countries")
    where = where if isinstance(where, list) else [c for c in (where or "").split(",") if c]
    return f"{link(title, push.article_link(con, s['id']))} ({', '.join(bits + ([', '.join(where[:4])] if where else []))})"


def _dates(rows: list[dict]) -> list[str]:
    out = []
    for r in rows:
        day = when(r["day_from"]) + (f" to {when(r['day_to'])}" if r["day_to"] != r["day_from"] else "")
        out.append(f"- {'about ' if r['approx'] else ''}{day}: {esc(r['what'])}")
    return out


def desk_page(con) -> str:
    d = desk.desk(con)
    out = [f"# The news on {when(datetime.now().astimezone().isoformat(), True)}", "", "## Top stories, last 24 hours", ""]
    top = stories.list_stories(con, days=1, min_outlets=2, limit=10)["rows"]
    out += [f"{i}. {_story_line(con, s)}" for i, s in enumerate(top, 1)] or ["Nothing yet."]
    lines = d["panels"]["storylines"]
    if lines:
        out += ["", "## Storylines this week", ""] + [
            f"- {esc(r['title'])}: {_n(r['this_week'], 'article')}" + (f", {r['times']:g} times last week" if r["times"] else ", new" if r["new"] else "") for r in lines]
    soon = upcoming.ahead(con, 14)[:10]
    if soon:
        out += ["", "## Coming up, next 14 days", ""] + _dates(soon)
    seek = {r["story_id"]: r for r in reversed(trending.latest(con, hours=24, cover="story", limit=60)) if r["english"]}
    if seek:
        out += ["", "## People are searching for", ""] + [
            f"- {esc(r['english'])} ({esc(r['place_name'])}): {esc(r['story'])}" for r in list(reversed(seek.values()))[:8]]
    return "\n".join(out) + "\n" + _foot()


def week_page(con, b: dict) -> str:
    t = b["totals"]
    out = [f"# The week {when(b['from'])} to {when(b['to'])}" + ("" if b["finished"] else " (so far)"), "",
           f"{_n(t['articles'], 'article')} from {_n(t['outlets'], 'outlet')} in {_n(t['languages'], 'language')}; {_n(t['stories'], 'story')} that two or more outlets carried."]
    ai = b.get("ai")
    if ai:
        out += ["", esc(ai.get("overview"))] + ([""] if ai.get("points") else []) + [f"- {esc(p)}" for p in ai.get("points") or []]
        out += ["", f"*Written by a local model ({esc(ai.get('model'))}) from the stories below.*"]
    out += ["", "## Top stories", ""]
    for i, s in enumerate(b["top"], 1):
        out.append(f"{i}. {_story_line(con, s)}")
        out += [f"   - {esc(h)}" for h in s.get("happened") or []]
    for key, name in (("rising", "Rising"), ("quiet", "Gone quiet")):
        if b[key]:
            out += ["", f"## {name}", ""] + [f"- {esc(r['title'])}" + (f": {_n(r['this_week'], 'article')}, {r['last_week']} the week before" if key == "rising" else "") for r in b[key]]
    found = [ln for k in (b.get("found") or {}).get("kinds") or [] for ln in k.get("lines") or []]
    if found:
        out += ["", "## What we found", ""] + [f"- {esc(x)}" for x in found]
    if b["ahead"]:
        out += ["", "## Dates ahead", ""] + [f"- {when(r['day'])}: {esc(r['summary'])}" for r in b["ahead"][:15]]
    return "\n".join(out) + "\n" + _foot()


def _events(rows: list[dict]) -> list[str]:
    return [f"- {when(r['day']) + ': ' if r['day'] else ''}{esc(r['summary'])}" + (f" ({esc(r['place'])})" if r["place"] else "") for r in rows if r["summary"]]


def story_page(con, d: dict) -> str:
    st, sid = d["story"], d["story"]["id"]
    title = translate.english_title(con, st["title"], story_id=sid)
    out = [f"# {esc(title)}", "", f"{_n(st['articles'], 'article')} from {_n(st['outlets'], 'outlet')}; first seen {when(st['first_seen'], True)}, latest {when(st['last_seen'], True)}."
           + (f" Score {st['score']:.0f} of 100." if st.get("score") is not None else "")]
    if st.get("line_title"):
        out.append(f"Part of the storyline {esc(st['line_title'])}.")
    ev = events.for_story(con, sid)
    if ev["events"]:
        out += ["", "## What happened", ""] + _events(ev["events"][:EVENTS])
    for t in ev["disputed"]:
        out += ["", f"## Versions differ: {esc(t)}", ""] + [
            f"- {esc(c['what'])}" + (f" (says {esc(c['claimed_by'])})" if c["claimed_by"] else "") + f": {esc(', '.join(o['name'] for o in c['outlet_info'][:6]))}" for c in ev["topics"][t]]
    sides = perspectives.story_sides(con, sid)["sides"]
    if len(sides) > 1:
        out += ["", "## How each side tells it", ""]
        for s in sides:
            tone = "" if s["average"] is None else f", tone {s['average']:+.1f}"
            out.append(f"- **{esc(s['side'])}** ({_n(s['articles'], 'article')}{tone})" + (f": more than others, {esc(', '.join(s['words']))}" if s["words"] else "")
                       + "".join(f"\n  - {esc(x['headline'])} ({esc(x['outlet'])})" for x in s["examples"][:1]))
    arts = [a for a in d["articles"] if not a["wire_of"]]
    out += ["", "## Articles", ""] + [f"- {link(a['en'] or a['headline'], a['url'])}, {esc(a['outlet'])}, {when(a['seen_at'])}" for a in arts[:ARTICLES]]
    if len(arts) > ARTICLES:
        out.append(f"- and {len(arts) - ARTICLES:,} more")
    return "\n".join(out) + "\n" + _foot()


def storyline_page(con, d: dict) -> str:
    ln, lid = d["line"], d["line"]["id"]
    out = [f"# {esc(ln['title'])}", "", f"{_n(sum(d['articles']), 'article')} in the last {len(d['days'])} days."]
    evs = events.storyline_timeline(con, lid, len(d["days"]))
    if evs:
        out += ["", "## Timeline", ""] + _events(evs[-EVENTS:])
    soon = upcoming.ahead(con, 60, storyline=lid)[:15]
    if soon:
        out += ["", "## Coming up", ""] + _dates(soon)
    out += ["", "## Stories", ""] + [f"- {when(s['first_seen'])}: {_story_line(con, s)}" for s in d["stories"][:25]]
    return "\n".join(out) + "\n" + _foot()
