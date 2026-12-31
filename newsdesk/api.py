"""Newsdesk's local API and pages (http://localhost:8020).

Reads the database read-only, so it never waits on the worker. worldmodel uses /summary;
the Desk page (/) shows what is being collected, how each source is doing and the latest
articles; /stats has charts over time, /pipeline the stages of analysis and their backlog,
/search finds articles with filters. /stories, /storylines and /stories/check show grouping (trial).
"""

from __future__ import annotations

import asyncio
import html
import json
import re
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlencode, urlsplit
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.openapi.utils import get_openapi
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response

from newsdesk import __version__, access, against, editions, highlights, learn, tidyups, attention, company, desk, mood, perspectives, signs, spread, upcoming, forecast, v1, snapshots, trim, updates, config, entities, events, feedcheck, group, interests, push, reader, db, gdelt, geo, gpu, md, measure, pipeline, report, saved, search, slant, stats, stories, summary, themes, trending, ui, websearch, worker

def _quiet_resets(loop, context) -> None:
    """On Windows, a client that hangs up (a browser tab, another app) makes asyncio print a long
    ConnectionResetError [WinError 10054] traceback. It is harmless, so it is not shown; anything else is."""
    exc = context.get("exception")
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return
    loop.default_exception_handler(context)


@asynccontextmanager
async def _lifespan(_app):
    asyncio.get_running_loop().set_exception_handler(_quiet_resets)
    yield


# /docs is a page of our own (docs_page): FastAPI's loads its scripts from the internet. The machine-readable
# description covers only /api/v1, the calls other apps may rely on.
app = FastAPI(title="Newsdesk", version=__version__, lifespan=_lifespan, docs_url=None, redoc_url=None, openapi_url="/api/v1/openapi.json")
app.include_router(v1.router)
app.openapi = lambda: get_openapi(title="Newsdesk API", version=str(v1.VERSION), routes=v1.router.routes, description=v1.__doc__)


@app.middleware("http")
async def _note_opened(request: Request, call_next):
    """Which story, storyline, topic, name or country page was opened, for Your interests (interests.py)."""
    r = await call_next(request)
    if request.method == "GET" and r.status_code == 200 and request.query_params.get("format") != "md":
        what = interests.page_of(request.url.path, dict(request.query_params))
        if what:
            try:
                if config.load_settings().get("interests_on", True):
                    interests.opened(*what)
            except OSError:          # the page matters more than the note
                pass
    return r


@app.middleware("http")
async def _who_may(request: Request, call_next):
    """This PC may use everything; the network only /api/v1, with the token (access.py). Runs before anything else."""
    no = access.refuse(request.method, request.url.path, request.client.host if request.client else None, request.headers)
    r = JSONResponse({"detail": no[1]}, status_code=no[0]) if no else await call_next(request)
    r.headers["X-Content-Type-Options"] = "nosniff"        # what is sent as text is never run as a script
    r.headers["X-Frame-Options"] = "DENY"                  # no other site can show a page of ours and trick a press on it
    r.headers["Content-Security-Policy"] = "frame-ancestors 'none'"   # the rest of the policy is in each page (ui.page)
    r.headers["Referrer-Policy"] = "same-origin"           # outlets do not see which page a link was on
    return r


def _heartbeat() -> dict:
    try:
        return json.loads(config.path("state", "heartbeat.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"at": None, "state": "not running"}


def _counts() -> dict:
    if not db.db_path().exists():
        return {}
    with db.opened(readonly=True) as con:
        return db.counts(con)


def _runs(limit: int = 20) -> list[dict]:
    if not db.db_path().exists():
        return []
    with db.opened(readonly=True) as con:
        return [dict(r) for r in con.execute(
            "SELECT step, method_version, started_at, finished_at, done, error, note FROM runs ORDER BY id DESC LIMIT ?", (limit,))]


@app.get("/favicon.svg", include_in_schema=False)
@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> Response:
    """The tab icon (browsers also ask for /favicon.ico on their own; SVG works there too)."""
    return Response(ui.ICON_SVG, media_type="image/svg+xml", headers={"Cache-Control": "max-age=86400"})


@app.get("/health")
def health() -> dict:
    return {"ok": True, "version": __version__}


@app.get("/status")
def status() -> dict:
    return {"version": __version__, "home": str(config.home()), "worker": _heartbeat(),
            "paused": worker.paused(), "tables": _counts(), "runs": _runs(), "settings": config.load_settings()}


@app.get("/summary")
def get_summary() -> dict:
    pkg = summary.read()
    if pkg is None:
        raise HTTPException(503, "No summary yet: the worker writes one within a minute of starting.")
    return pkg


@app.post("/pause")
def pause() -> dict:
    worker.set_paused(True)
    return {"paused": True}


@app.post("/resume")
def resume() -> dict:
    worker.set_paused(False)
    return {"paused": False}


def _q(sql: str, args=()) -> list[dict]:
    if not db.db_path().exists():
        return []
    with db.opened(readonly=True) as con:
        return [dict(r) for r in con.execute(sql, args)]


def _since(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")


def source_rows() -> list[dict]:
    rows = _q(
        "SELECT s.id, s.kind, s.language, s.address, s.on_, s.last_ok, s.last_try, s.refused_at, s.refused_why, "
        "s.normal_per_day, s.quiet_since, o.name outlet, o.ownership, o.country, "
        "(SELECT COALESCE(SUM(new_items),0) FROM fetches f WHERE f.source_id=s.id AND f.started_at>=?) new_24h, "
        "(SELECT error FROM fetches f WHERE f.source_id=s.id ORDER BY f.id DESC LIMIT 1) last_error, s.outlet_id, x.items, x.elsewhere, x.elsewhere_sites "
        "FROM sources s LEFT JOIN outlets o ON o.id=s.outlet_id "
        "LEFT JOIN fetches x ON x.id=(SELECT MAX(f.id) FROM fetches f WHERE f.source_id=s.id AND f.items>0 AND f.started_at>=?) WHERE s.kind IN ('rss','telegram') "
        "ORDER BY s.language, o.name, s.id", (_since(24), _since(72)))
    for r in rows:
        r["elsewhere_sites"] = json.loads(r["elsewhere_sites"] or "{}")
        r["state"] = ("off" if not r["on_"] else "refused" if r["refused_at"] else "never tried" if not r["last_try"]
                      else "failing" if r["last_error"] else "links elsewhere" if (r["elsewhere"] or 0) * 2 >= (r["items"] or 1) else "quiet" if r["quiet_since"] else "ok")
    return rows


ARTICLE_SCORE = ("(SELECT MAX(st.score) FROM story_articles sa JOIN stories st ON st.id=sa.story_id "
                 "WHERE sa.article_id=a.id)")


def article_rows(lang: str = "", country: str = "", limit: int = 60, sort: str = "newest") -> list[dict]:
    where, args = ["1=1"], []
    if sort == "score":
        where.append("a.seen_at>=?")
        args.append(_since(24))
    if lang:
        where.append("a.language=?")
        args.append(lang)
    if country:
        where.append("a.id IN (SELECT article_id FROM mentions WHERE entity_id=?)")
        args.append(f"country:{country.upper()}")
    return _q(
        "SELECT a.id, a.url, a.headline, a.language, a.published_at, a.seen_at, a.unchecked, a.wire_of, a.keep_full, "
        "(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1) en, "
        "o.name outlet, o.ownership, (SELECT group_concat(substr(entity_id,9), ' ') FROM mentions m "
        " WHERE m.article_id=a.id AND m.entity_id LIKE 'country:%') countries "
        f"FROM articles a JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id "
        f"WHERE {' AND '.join(where)} ORDER BY {ARTICLE_SCORE + ' DESC, a.id DESC' if sort == 'score' else 'a.id DESC'} "
        f"LIMIT ?", (*args, limit))


def _leanings(rows: list[dict]) -> dict[int, dict]:
    return _ro(slant.leanings, [r["id"] for r in rows]) or {}


def _lean_cells(d: dict | None) -> str:
    """Score, left/right and establishment cells for an article row."""
    d = d or {}
    return (f'<td class="n">{ui.score_badge(d.get("score"), d.get("story_id"))}</td>'
            f'<td>{ui.lean_badge(d.get("lean"), d.get("lean_from"), d.get("why", ""))}</td>'
            f'<td>{ui.est_badge(d.get("est"), d.get("est_from"), d.get("why", ""))}</td>'
            f'<td>{ui.tone_badge(d.get("tone"))} {ui.code_tags(d)}</td>')


def _article_lean(d: dict | None) -> str:
    """Left/right and establishment only (the story's score is shown once at the top)."""
    d = d or {}
    out = ""
    if d.get("lean") is not None:
        out += " &middot; " + ui.lean_badge(d["lean"], d.get("lean_from"), d.get("why", ""))
    if d.get("est") is not None:
        out += " " + ui.est_badge(d["est"], d.get("est_from"), d.get("why", ""))
    if d.get("tone") is not None:
        out += " " + ui.tone_badge(d["tone"])
    if ui.code_tags(d):
        out += " " + ui.code_tags(d)
    if d.get("fixed"):
        out += ' <span class="tag">set by hand</span>'
    return out


def _lean_tags(d: dict | None) -> str:
    """The same as tags on one line, for result lists."""
    d = d or {}
    out = " &middot; " + ui.score_badge(d.get("score"), d.get("story_id"))
    if d.get("lean") is not None:
        out += " " + ui.lean_badge(d["lean"], d.get("lean_from"), d.get("why", ""))
    if d.get("est") is not None:
        out += " " + ui.est_badge(d["est"], d.get("est_from"), d.get("why", ""))
    if d.get("tone") is not None:
        out += " " + ui.tone_badge(d["tone"])
    if ui.code_tags(d):
        out += " " + ui.code_tags(d)
    if d.get("fixed"):
        out += ' <span class="tag">set by hand</span>'
    return out


@app.get("/api/sources")
def api_sources() -> list[dict]:
    return source_rows()


@app.get("/api/articles")
def api_articles(lang: str = "", country: str = "", limit: int = Query(60, le=500), sort: str = "newest") -> list[dict]:
    rows = article_rows(lang, country, limit, sort)
    ln = _leanings(rows)
    return [{**r, **{k: v for k, v in (ln.get(r["id"]) or {}).items() if k != "why"}} for r in rows]


def _orig(url: str | None) -> str:
    """A small link to the outlet's own page beside a headline that opens the in-app reader."""
    if not url:
        return ""
    return f' <a class="rd" href="{ui.href(url)}" target="_blank" rel="noopener" title="The outlet\'s own page">original&nbsp;&#8599;</a>'


def _english_cell(a) -> str:
    """The English headline beside the original: the article itself, its translation, or a note that it is waiting."""
    e = html.escape
    if (a["language"] or "en") == "en":
        return '<span class="muted">same</span>'
    if a.get("en"):
        return e(a["en"])
    return '<span class="muted">waiting for translation</span>'


def _when(a) -> str:
    """When we saw it; an old date from the outlet is shown too, as feeds sometimes resend old pieces."""
    e = html.escape
    seen, pub = a["seen_at"], a["published_at"]
    out = e(_ago(seen))
    try:
        gap = (datetime.fromisoformat(seen) - datetime.fromisoformat(pub)).total_seconds() / 86400
    except (TypeError, ValueError):
        gap = 0
    if gap > 2:
        out += f'<br><span class="muted" style="font-size:12px">dated {e(pub[:10])}</span>'
    return out


def _ago(iso: str | None) -> str:
    if not iso:
        return "never"
    try:
        mins = (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds() / 60
    except ValueError:
        return iso
    return "just now" if mins < 1 else f"{mins:.0f} min ago" if mins < 90 else f"{mins / 60:.0f} h ago" \
        if mins < 2880 else f"{mins / 1440:.0f} days ago"


TONE = {"up": "#c4361d", "down": "#1d7a35", "flat": "#575a66"}
UPDATE_TONE = {"escalation": "#c4361d", "calming": "#1d7a35", "development": "#575a66"}


def _spark(values: list[int], w: int = 110, h: int = 28) -> str:
    top = max(1, *values) if values else 1
    n = max(1, len(values) - 1)
    pts = " ".join(f"{1 + i * (w - 2) / n:.1f},{h - 2 - (h - 4) * v / top:.1f}" for i, v in enumerate(values))
    return (f'<svg class="spark" viewBox="0 0 {w} {h}" width="{w}" height="{h}" aria-hidden="true">'
            f'<polyline points="{pts}" fill="none" stroke="#1d2bd8" stroke-width="1.8"/></svg>')


def _count_line(counts: dict, colours: dict, words: dict) -> str:
    """"left 9 · centre 25 · right 7 · not rated 2", each in its side's colour."""
    out = [f'<span style="color:{"#575a66" if k in ("centre", "middle") else colours[k]}">{words[k]} {counts[k]}</span>'
           for k in colours if k != "unrated" and counts.get(k)]
    if counts.get("unrated"):
        out.append(f'<span class="muted">not rated {counts["unrated"]}</span>')
    return " · ".join(out)


PIECES = {"report": ("report", "reports"), "analysis": ("analysis", "analysis"), "opinion": ("opinion", "opinion"),
          "interview": ("interview", "interviews"), "explainer": ("explainer", "explainers"),
          "live": ("live blog", "live blogs"), "press_release": ("press release", "press releases"), "other": ("other", "other")}


def _avg_badge(v, kind: str) -> str:
    """The story's average lean or stance, coloured by side, from its articles' own ratings (else outlet averages)."""
    if v is None:
        return ""
    if kind == "lean":
        side = "left" if v <= -0.75 else "right" if v >= 0.75 else "centre"
    else:
        side = "against" if v <= -0.75 else "official" if v >= 0.75 else "middle"
    word = {"official": "establishment"}.get(side, side)
    return (f'<span class="ln {side}" title="Average of its articles (an article\'s own rating, else its outlet\'s average)">'
            f'avg {word} {v:+.1f}</span>')


LEAN_WORDS = {"left": "left", "centre": "centre", "right": "right"}
EST_WORDS = {"against": "against", "middle": "middle", "official": "establishment"}


def _story_card(s: dict, lead: bool = False, pictures: bool = True) -> str:
    e = html.escape
    cs = [c for c in (s.get("countries") or "").split(",") if c]
    th = [ui_theme for ui_theme in (s.get("themes") or "").split(",") if ui_theme]
    tags = " · ".join([themes.NAMES.get(k, k).split(" and ")[0] for k in th[:2]] +
                      ([s["line_title"]] if s.get("line_title") else []))
    f = s.get("facts") or {}
    sides = s.get("sides") or {}
    lean, est = sides.get("lean") or {}, sides.get("est") or {}
    pic = (f'<img class="ph" src="{e(f["image"])}" alt="" loading="lazy" referrerpolicy="no-referrer">'
           if pictures and f.get("image") else "")
    langs = s.get("languages") or 1

    def axis(name, counts, colours, words, avg_html, tip):
        if not sum(counts.values()):
            return ""
        return (f'<span class="ax"><span class="al">{name}</span>{ui.sides_bar(counts, colours, tip)}'
                f'<span class="av">{avg_html}</span><span class="bw">{_count_line(counts, colours, words)}</span></span>')
    axes = (axis("Lean", lean, ui.LEAN_COLOURS, LEAN_WORDS,
                 _avg_badge(f.get("lean"), "lean"),
                 "Outlets left/centre/right") +
            axis("Stance to power", est, ui.EST_COLOURS, EST_WORDS,
                 _avg_badge(f.get("est"), "est"),
                 "Outlets non-establishment/middle/establishment"))
    facts = []
    if f.get("tone") is not None:
        facts.append(ui.tone_badge(f["tone"], "average of its articles"))
    if f.get("pieces"):
        facts.append(e(" · ".join(f'{n} {PIECES[k][n > 1] if k in PIECES else k}' for k, n in f["pieces"].items())))
    if f.get("claimed"):
        facts.append(f'<span class="tag" style="color:#b7791f" title="Pieces whose main point rests on one side\'s '
                     f'claims or unverified material (model)">{f["claimed"]} rest on claims</span>')
    if f.get("sensational"):
        facts.append(f'<span class="tag" style="color:#b42318" title="Headlines that oversell the story (model)">'
                     f'{f["sensational"]} sensational headline{"s" if f["sensational"] > 1 else ""}</span>')
    home = ""
    if f.get("home") or f.get("foreign"):
        home = (f'<span class="muted small" title="Whether each outlet\'s own country is in the article">'
                f'home news {f["home"]} · foreign news {f["foreign"]}</span>')
    return (f'<a class="card story2{" lead" if lead else ""}{"" if pic else " nopic"}" href="/story/{s["id"]}">{pic}'
            f'<span class="body"><span class="top"><b class="score">{(s.get("score") or 0):.0f}</b>'
            f'<span>{s["outlets"]} outlets · {len(cs)} countries · {langs} language{"s" if langs != 1 else ""}</span></span>'
            f'<b class="t">{e(s["title"] or "")}</b><span class="muted">{e(tags)}</span>'
            f'<span class="axes">{axes}</span>'
            + (f'<span class="facts">{" · ".join(facts)}</span>' if facts else "") + f'{home}</span></a>')


def _panel(title: str, href: str, more: str, sub: str, rows: list[tuple]) -> str:
    """rows: (text, link or '', value, colour[, hover text])"""
    e = html.escape

    def row(t, h, v, c, tip=""):
        ti = f' title="{e(tip)}"' if tip else ""
        return ('<div class="row">' + (f'<a href="{e(h)}"{ti}>{e(t)}</a>' if h else f"<span{ti}>{e(t)}</span>") +
                f'<b style="color:{c}">{e(v)}</b></div>')
    body = "".join(row(*r) for r in rows) or '<p class="muted">Nothing yet.</p>'
    return (f'<section class="card panel"><div class="head"><h3>{e(title)}</h3><a href="{href}">{e(more)}</a></div>'
            f'<p class="muted">{e(sub)}</p>{body}</section>')


def _md(fn, *args) -> PlainTextResponse:
    """A page as Markdown (?format=md)."""
    return PlainTextResponse(_ro(fn, *args) or "Nothing collected yet.\n", media_type="text/markdown; charset=utf-8")


@app.get("/", response_class=HTMLResponse)
def desk_page(fmt: str = Query("", alias="format")) -> str:
    if fmt == "md":
        return _md(md.desk_page)
    e = html.escape
    d = _ro(desk.desk) if db.db_path().exists() else None
    if not d:
        return ui.page("Desk", "/", '<p class="muted">Nothing collected yet: start the worker '
                       '(see <a href="/sources">Sources and worker</a>).</p>' + _gpu_line())
    paused = ' <span class="s-quiet">The worker is paused.</span>' if worker.paused() else ""
    pics = config.load_settings().get("desk_pictures", True)
    top = "".join(_story_card(s, i == 0, pics) for i, s in enumerate(d["top"])) or '<p class="muted">No story two or more outlets carry yet today.</p>'
    tiles = []
    for t in d["topics"]:
        heads = "".join(f'<span class="h">{e(x["title"] or "")}</span>' for x in t["top"]) or '<span class="muted">Nothing today yet.</span>'
        normal = "new today" if t["normal"] is None else f'today · normal {t["normal"]:g}'
        tiles.append(
            f'<a class="card topic" href="/topic/{t["key"]}"><span class="top"><b>{e(t["name"])}</b>'
            f'<b style="color:{TONE[t["tone"]]}">{e(t["vs"])}</b></span>'
            f'<span class="num"><b>{t["today"]}</b><span class="muted lbl">{normal}</span>{_spark(t["line"])}</span>{heads}</a>')
    tiles.append('<a class="card topic more" href="/compare">Compare words over time</a>')
    p = d["panels"]
    lines = [(r["title"], f'/storyline/{r["id"]}', "new" if r["new"] else (f'{r["times"]}× last week' if r["times"] else
              f'{r["this_week"]} articles'), TONE["up"] if (r["times"] or 0) >= 1.5 else TONE["flat"]) for r in p["storylines"]]
    rq = [(r["title"], f'/storyline/{r["id"]}', f'rising {r["this_week"] / max(1, r["last_week"]):.0f}×', TONE["up"]) for r in p["rising"]] + \
         [(r["title"], f'/storyline/{r["id"]}', "gone quiet", TONE["flat"]) for r in p["quiet"]]
    soon = _ro(upcoming.ahead, 14) or []
    ahead = ([(r["what"], f'/story/{r["story_id"]}', _due_when(r), KIND_LABEL.get(r["kind"] or "", ("", "#121318"))[1]) for r in soon[:5]]
             or [(r["summary"], f'/story/{r["story_id"]}', r["day"][5:] if r.get("day") else "", "#121318") for r in p["ahead"]])
    alerts = _ro(upcoming.recent_alerts, 1) or []
    worth = _worth_box(_ro_cached(600, _worth_latest)) if config.load_settings().get("highlights_on", True) else ""
    fc = [(f'{r["title"]}: {r["word"]}', f'/storyline/{r["id"]}', f'{r["chance"] * 100:.0f}%'
           + (f' (usual {r["base"] * 100:.0f}%)' if r.get("base") is not None else ""), TONE["up"] if r["word"] == "escalates" else TONE["down"])
          for r in p["forecasts"]]
    up = [(r["text"][:110], r["url"] or "", r["kind"], UPDATE_TONE.get(r["kind"], "#575a66"),
           f'Original: {r["original"]}' if r["original"] else "") for r in p["updates"]]
    mr = [(r["title"] or r["page"], f'/story/{r["story_id"]}', f'{r["views"]:,} views', "#121318") for r in p["most_read"]]
    panels = "".join([
        _panel("Storylines this week", "/storylines", "Storylines", "articles this week against last week", lines),
        _panel("Rising and gone quiet", "/week", "Week so far", "storylines growing fast, and ones that stopped", rq),
        _panel("Coming up", "/coming", "Coming up", "dates, deadlines and threats named in the news, next 14 days", ahead),
        _panel("Chances ahead", "/forecasts", "Forecasts", "next 30 days, biggest change from the usual", fc),
        _panel("War updates", "/updates", "All updates", "Telegram channels: fast, not confirmed", up),
        _panel("Most read", "/attention", "Attention", "English Wikipedia pages matched to stories (extra data)", mr),
        _searches_panel(),
    ])
    b = d["balance"]
    share = f'{b["state_share"] * 100:.1f}%' if b["state_share"] is not None else "–"
    under = " · ".join(f'<b>{e(u["name"])}</b> {u["times"]:g}×' for u in b["under"]) or \
        '<span class="muted">needs population figures from worldmodel</span>'
    body = f"""{_gpu_line()}{_alerts_box(alerts)}{worth}<div class="deskhead"><h1>Top stories now</h1><span class="muted">last 24 hours, by importance
(outlets, countries, languages, sides){paused}</span><a href="/stories">All stories</a>{ui.COPY}</div>
<div class="cards2">{top}</div>
<p class="muted" style="margin:6px 0 0">Bars = outlets carrying it, by each outlet's average: lean
<span style="color:{ui.LEAN_COLOURS['left']}">left</span> · centre · <span style="color:{ui.LEAN_COLOURS['right']}">right</span>;
stance to power <span style="color:{ui.EST_COLOURS['against']}">against</span> · middle ·
<span style="color:{ui.EST_COLOURS['official']}">establishment</span>. The average beside each bar, tone, kinds of piece and claims
come from the articles' own ratings (an article not rated yet counts as its outlet's average).</p>
{_for_you_box([s["id"] for s in d["top"]])}
<div class="deskhead"><h2>Topics today</h2><span class="muted">new stories in the last 24 h against a normal day (median of 14);
line = last 15 days</span></div>
<div class="cards4">{"".join(tiles)}</div>
<div class="cards3">{panels}</div>
<section class="card balance"><h3>Balance check, last 24 h</h3><span>State and party media <b>{share}</b> of
{b["articles"]:,} articles</span><span>Least heard for their people: {under}</span>
<span>Not yet in English: <b>{b["untranslated"]:,}</b></span><a href="/map?mode=pop">Coverage map</a></section>"""
    return ui.page("Desk", "/", body)


@app.get("/topic/{key}", response_class=HTMLResponse)
def topic_page(key: str, days: int = 1) -> HTMLResponse:
    e = html.escape
    days = days if days in (1, 7, 30) else 1
    t = _ro(desk.topic, key, days) if db.db_path().exists() else None
    if t is None:
        if key not in themes.NAMES:
            return HTMLResponse(ui.page("Topic", "/", '<p>No such topic.</p>'), status_code=404)
        t = {"key": key, "name": themes.NAMES[key], "days": days, "stories": [], "total": 0, "line_days": [], "line": [],
             "normal": None, "articles": 0, "outlets": 0, "languages": 0, "not_english": 0, "countries": [], "who": {},
             "lean": {}, "storylines": [], "names": [], "events": []}
    pick = "".join(f'<a class="btn{" on" if d == days else ""}" href="/topic/{key}?days={d}">{w}</a>'
                   for d, w in ((1, "24 h"), (7, "7 days"), (30, "30 days")))
    normal = f'normal day {t["normal"]:g}' if t["normal"] is not None else "no normal level yet"
    tiles = [("Stories", f'{t["total"]:,}', normal), ("Articles", f'{t["articles"]:,}', f'from {t["outlets"]} outlets'),
             ("Countries named", f'{len(t["countries"])}{"+" if len(t["countries"]) >= 8 else ""}',
              ", ".join(c["country"] for c in t["countries"][:3])),
             ("Languages", f'{t["languages"]}', f'{t["not_english"] * 100 / t["articles"]:.0f}% not English' if t["articles"] else ""),
             ("Events pulled out", f'{len(t["events"])}{"+" if len(t["events"]) >= 6 else ""}', "by the local model")]
    tiles_html = "".join(f'<div class="tile"><span class="muted">{e(a)}</span><b>{e(b)}</b><span class="muted">{e(c)}</span></div>'
                         for a, b, c in tiles)
    rows = "".join(
        f'<div class="srow"><b class="score">{(s.get("score") or 0):.0f}</b><div><a href="/story/{s["id"]}">{e(s["title"] or "")}</a>'
        f'<div class="muted">{s["outlets"]} outlets · {len([c for c in (s.get("countries") or "").split(",") if c])} countries'
        f'{" · " + e(s["line_title"]) if s.get("line_title") else ""}</div></div>'
        f'{ui.sides_bar((s.get("sides") or {}).get("lean"), ui.LEAN_COLOURS, "Outlets left/centre/right")}</div>'
        for s in t["stories"]) or '<p class="muted">No story in this topic that two or more outlets carry, in this time.</p>'
    top_c = max([c["stories"] for c in t["countries"]] or [1])
    places = "".join(f'<div class="hbar"><a href="/stories?country={c["country"]}&theme={key}">{e(c["name"])}</a>'
                     f'<div><div class="bar" style="width:{100 * c["stories"] / top_c:.0f}%"></div></div>'
                     f'<span class="v">{c["stories"]}</span></div>' for c in t["countries"]) or '<p class="muted">Nothing yet.</p>'
    tot = sum(t["who"].values()) or 1
    own_names = {"independent": "Independent", "public": "Public broadcasters", "state": "State-controlled",
                 "party": "Party or government", "official": "Official bodies", "unknown": "Unknown"}
    who = "".join(f'<div class="row"><span>{e(own_names.get(k, k))}</span><b>{v * 100 / tot:.0f}%</b></div>'
                  for k, v in sorted(t["who"].items(), key=lambda kv: -kv[1]))
    ln = t["lean"] or {}
    if sum(ln.values()):
        who += (f'<div class="row"><span>Outlets leaning left / right</span><b>{ln.get("left", 0)} / {ln.get("right", 0)}</b></div>')
    side = "".join([
        _panel("Storylines in this topic", "/storylines", "Storylines", "stories in this topic and time",
               [(l["title"], f'/storyline/{l["id"]}', f'{l["n"]} {"story" if l["n"] == 1 else "stories"}', "#575a66") for l in t["storylines"]]),
        _panel("What happened", "/events", "Events", "pulled out of the biggest stories",
               [(x["summary"], f'/story/{x["story_id"]}', (x.get("day") or "")[5:], "#575a66") for x in t["events"]]),
        _panel("Companies, sectors and groups", "/entities", "All names", "named in these stories",
               [(n["name"], f'/stories?entity={n["id"]}&days={max(days, 2)}', f'{n["n"]} articles', "#575a66") for n in t["names"]]),
    ])
    g = t.get("gdelt")
    if not g:
        gd = ('<p class="muted" style="margin:8px 0 0">GDELT sorts events by kind of action, not subject, '
              'so this topic has no GDELT line to compare with.</p>')
    elif g["empty"]:
        gd = (f'<h3 style="margin-top:14px">{e(g["label"])} a day, worldwide</h3>'
              '<p class="muted">No GDELT days loaded for this time yet (see <a href="/history">History</a>).</p>')
    else:
        gd = (f'<h3 style="margin-top:14px">{e(g["label"])} a day, worldwide</h3><div id="gdelt"></div>'
              '<p class="muted" style="margin:4px 0 0">What the world\'s news reported, from GDELT. Counted once for each '
              'country involved. GDELT runs about a day behind, so the last day or two can be empty.</p>')
    body = f"""<div class="deskhead"><h1>{e(t["name"])}</h1><span class="muted">stories two or more outlets carry</span>
<span style="margin-left:auto;display:flex;gap:6px">{pick}</span></div>
<div class="tiles">{tiles_html}</div>
<section class="card"><h3>New stories a day, last 30 days</h3><div id="line"></div>{gd}</section>
<div class="cards3" style="grid-template-columns:2fr 1fr">
<section class="card"><div class="head"><h3>Top stories in this topic</h3><a href="/stories?theme={key}&days={max(days, 2)}">All {t["total"]}</a></div>{rows}</section>
<div style="display:flex;flex-direction:column;gap:14px"><section class="card"><h3>Where it is happening</h3>{places}
<a href="/map">On the map</a></section><section class="card panel"><h3>Who is covering it</h3><p class="muted">articles by owner type</p>{who or '<p class="muted">Nothing yet.</p>'}</section></div></div>
<div class="cards3">{side}</div>"""
    script = ("if(DATA.days.length){chart('line',DATA.days,[{name:'New stories',values:DATA.line,color:'#9aa3e8'}]"
              ",{bars:true,xfmt:d=>d.slice(5),note:DATA.normal!=null?'Normal day (median of the last 14): '+DATA.normal:''});}"
              "if(DATA.gdelt&&!DATA.gdelt.empty&&document.getElementById('gdelt')){chart('gdelt',DATA.days,"
              "[{name:DATA.gdelt.label,values:DATA.gdelt.values,color:'#c98a3d'}]"
              ",{xfmt:d=>d.slice(5),note:DATA.gdelt.usual!=null?'Usual day over the past year: '+DATA.gdelt.usual.toLocaleString():''});}")
    return HTMLResponse(ui.page(t["name"], f"/topic/{key}", body, data={"days": t["line_days"], "line": t["line"],
                                                                         "normal": t["normal"], "gdelt": t.get("gdelt")}, script=script))

def _links_section(srcs: list[dict]) -> str:
    """Feed items left out because their link leads to another site, with a button for a site that is the outlet's own."""
    e = html.escape
    per: dict[str, dict] = {}
    for r in srcs:
        for where, n in r["elsewhere_sites"].items():
            o = per.setdefault(r["outlet_id"], {"name": r["outlet"] or r["outlet_id"], "sites": {}, "most": False})
            o["sites"][where] = o["sites"].get(where, 0) + n
            o["most"] = o["most"] or r["state"] == "links elsewhere"
    allowed = feedcheck.allowed()
    rows = "".join(
        f'<tr><td>{e(o["name"])}{"<div class=s-failing>most of a feed</div>" if o["most"] else ""}</td><td>' + "".join(
            f'<form method="post" action="/sources/site" class="filters" style="margin:2px 0"><input type="hidden" name="outlet" value="{e(oid)}"><input type="hidden" name="site" value="{e(w)}">'
            f'<span style="min-width:220px">{e(w)} <span class="muted">{n}</span></span>'
            + ('<span class="muted">counts as its own from the next check</span>' if w in allowed.get(oid, []) else "" if "." not in w else "<button>This is their site</button>") + "</form>"
            for w, n in sorted(o["sites"].items(), key=lambda kv: -kv[1])) + "</td></tr>" for oid, o in sorted(per.items(), key=lambda kv: (not kv[1]["most"], kv[1]["name"])))
    on = config.load_settings().get("feed_link_check", True)
    say = ("" if not on else "<p class=\"muted\">Nothing was left out at the last checks.</p>" if not rows else
           f'<table><tr><th>Outlet</th><th>Links to</th></tr>{rows}</table>')
    return (f'<h2>Links to other sites</h2>{_switch("feed_link_check", "Leave out feed items that link to another site", "Off: a feed that is taken over, or carries adverts, gets its links into the stories")}'
            f'<p class="muted" style="max-width:860px">A feed should link to its own outlet. Items that lead somewhere else are not collected, in case the feed was taken over or carries a partner\'s adverts. '
            f'What the last checks left out is listed here.</p>{say}')


@app.post("/sources/site")
async def sources_site(request: Request) -> RedirectResponse:
    form = parse_qs((await request.body()).decode())
    outlet, where = (form.get("outlet") or [""])[0], (form.get("site") or [""])[0].lower()
    if _q("SELECT 1 FROM outlets WHERE id=?", (outlet,)) and re.fullmatch(r"[\w-]+(\.[\w-]+)+", where):
        feedcheck.allow(outlet, where)
    return RedirectResponse("/sources", status_code=303)


@app.get("/sources", response_class=HTMLResponse)
def sources_page() -> str:
    e = html.escape
    hb, is_paused = _heartbeat(), worker.paused()
    srcs = source_rows()
    states: dict[str, int] = {}
    for r in srcs:
        states[r["state"]] = states.get(r["state"], 0) + 1
    day = _q("SELECT COUNT(*) n, SUM(wire_of IS NOT NULL) copies, COUNT(DISTINCT language) langs FROM articles "
             "WHERE seen_at>=?", (_since(24),))
    d = day[0] if day else {"n": 0, "copies": 0, "langs": 0}
    wiki = _q("SELECT COUNT(*) n FROM testset WHERE kind='wiki_current_events' AND day>=?", (_since(48)[:10],))
    tiles = [
        ("New articles, last 24 h", f"{d['n'] or 0:,}"),
        ("Wire copies among them", f"{d['copies'] or 0:,}"),
        ("Languages heard", f"{d['langs'] or 0}"),
        ("Sources working", f"{states.get('ok', 0)} of {sum(v for k, v in states.items() if k != 'off')}"),
        ("Quiet or failing", f"{states.get('quiet', 0) + states.get('failing', 0) + states.get('links elsewhere', 0)}"),
        ("Refused us", f"{states.get('refused', 0)}"),
        ("Wikipedia events, 2 days", f"{wiki[0]['n'] if wiki else 0}"),
    ]
    tiles_html = "".join(f'<div class="tile"><span class="muted">{e(a)}</span><b>{e(b)}</b></div>' for a, b in tiles)

    langs = measure_rows()
    days = sorted({r["day"] for r in langs})
    lang_names = sorted({r["language"] for r in langs})
    grid = {(r["day"], r["language"]): r["n"] for r in langs}
    lang_table = ("<tr><th>Language</th>" + "".join(f'<th class="n">{e(x[5:])}</th>' for x in days) + "</tr>" + "".join(
        f"<tr><td>{e(l)}</td>" + "".join(f'<td class="n">{grid.get((x, l), 0):,}</td>' for x in days) + "</tr>"
        for l in lang_names)) if langs else '<tr><td class="muted">Nothing collected yet.</td></tr>'

    src_html = "".join(
        f'<tr><td>{e(r["outlet"] or "")}<span class="tag own-{e(r["ownership"] or "unknown")}">{e(r["ownership"] or "")}</span>'
        f'{"<span class=tag>Telegram</span>" if r["kind"] == "telegram" else ""}<div class="muted">{e(r["id"])}</div></td>'
        f'<td>{e(r["language"] or "")}</td><td>{e(r["country"] or "")}</td>'
        f'<td class="s-{e(r["state"].split()[0])}">{e(r["state"])}'
        f'{"<div class=muted>" + e(r["refused_why"] or r["last_error"] or "") + "</div>" if r["state"] in ("refused", "failing") else ""}</td>'
        f'<td>{e(_ago(r["last_ok"]))}</td><td class="n">{r["new_24h"]:,}</td>'
        f'<td class="n">{"" if r["normal_per_day"] is None else round(r["normal_per_day"])}</td></tr>' for r in srcs) \
        or '<tr><td colspan="7" class="muted">No sources yet: start the worker.</td></tr>'

    runs = "".join(
        f"<tr><td>{e(r['step'])}</td><td>{e(_ago(r['started_at']))}</td><td class=\"n\">{r['done'] or 0}</td>"
        f"<td class=\"s-refused\">{e(r['error'] or '')}</td><td class=\"muted\">{e(r.get('note') or '')}</td></tr>" for r in _runs()) or \
        '<tr><td colspan="5" class="muted">None yet.</td></tr>'
    body = f"""<p><b>Worker:</b> {e("paused" if is_paused else hb.get("state") or "?")} <span class="muted">(last seen {e(_ago(hb.get("at")))})</span>
&nbsp;<button id="toggle" data-action="{"/resume" if is_paused else "/pause"}">{"Resume" if is_paused else "Pause"}</button>{_gpu_line()}
<span class="muted">&nbsp; Summary for worldmodel: <a href="/summary">/summary</a></span></p>
<div class="tiles">{tiles_html}</div>
<h2>New articles by language</h2><table>{lang_table}</table>
{_links_section(srcs)}{_web_section()}
<h2>Sources</h2><p class="muted">Normal a day = the median of the last 14 days. Quiet = under a quarter of normal in the last 24 hours.
Refused = the site said no; it is left alone until you run check.bat for it.</p>
<table><tr><th>Outlet and feed</th><th>Lang</th><th>Based</th><th>State</th><th>Last worked</th><th class="n">New, 24 h</th><th class="n">Normal a day</th></tr>{src_html}</table>
<details><summary>Recent worker runs</summary><table><tr><th>Step</th><th>Started</th><th class="n">Done</th><th>Error</th><th>Trouble</th></tr>{runs}</table></details>"""
    script = """document.getElementById('toggle').addEventListener('click',async ev=>{
  await fetch(ev.target.dataset.action,{method:'POST'});location.reload();});"""
    return ui.page("Sources and worker", "/sources", body, script=script)



@app.get("/articles", response_class=HTMLResponse)
def articles_page(lang: str = "", country: str = "", sort: str = "newest") -> str:
    e = html.escape
    srcs = source_rows()
    sort = sort if sort in ("newest", "score") else "newest"
    arts = article_rows(lang, country, sort=sort)
    ln = _leanings(arts)
    art_html = "".join(
        f'<tr><td><a href="/read/{a["id"]}">{e(a["headline"])}</a>{_orig(a["url"])}'
        f'{"<span class=tag>copy</span>" if a["wire_of"] else ""}{"<span class=tag>unchecked</span>" if a["unchecked"] else ""}'
        f'{"<span class=tag>full text kept</span>" if a["keep_full"] else ""}</td>'
        f'<td>{_english_cell(a)}</td>'
        f'<td>{e(a["outlet"] or "")}<span class="tag own-{e(a["ownership"] or "unknown")}">{e(a["ownership"] or "")}</span></td>'
        f'{_lean_cells(ln.get(a["id"]))}'
        f'<td>{e(a["language"] or "")}</td><td>{e(a["countries"] or "")}</td><td>{_when(a)}</td></tr>'
        for a in arts) or '<tr><td colspan="10" class="muted">None yet.</td></tr>'
    lang_opts = "".join(f'<option value="{e(l)}"{" selected" if l == lang else ""}>{e(l)}</option>'
                        for l in sorted({r["language"] or "" for r in srcs if r["language"]}))

    body = f"""<h1 style="font-size:22px">Latest articles</h1>
<form class="filters" method="get"><select name="lang"><option value="">All languages</option>{lang_opts}</select>
<input name="country" placeholder="Country code, e.g. UKR" value="{e(country)}" size="22">
<select name="sort"><option value="newest">Newest first</option><option value="score"{" selected" if sort == "score" else ""}>Most important, last 24 h</option></select><button>Show</button>
<a href="/search">Full search with more filters</a></form>
<p class="muted" style="margin:2px 0">Score = importance of the story the article is in (0-100; click it for the story).
Left/right and establishment are the article's own measure; <i>in italics</i> = its outlet's average until the article is measured. Hover for the reasons.</p>
<table><tr><th style="width:27%">Headline (original language)</th><th style="width:24%">In English</th><th>Outlet</th><th class="n">Score</th><th>Left/right</th><th>Establishment</th><th>Good/bad, kind</th><th>Lang</th><th>Countries</th><th>When</th></tr>{art_html}</table>"""
    return ui.page("Latest articles", "/articles", body)


def measure_rows() -> list[dict]:
    if not db.db_path().exists():
        return []
    with db.opened(readonly=True) as con:
        return measure.by_language(con)


def _ro(fn, *args):
    if not db.db_path().exists():
        return None
    with db.opened(readonly=True) as con:
        return fn(con, *args)


def _ro_cached(seconds: float, fn, *args):
    """_ro with a short time cache, for pages that read a lot of rows and move slowly (Stats, Pipeline, this week)."""
    key = f"{db.db_path()}:{getattr(fn, '__qualname__', fn)}:{args!r}"
    return desk.cached(key, seconds, lambda: _ro(fn, *args))


def _days(days: int) -> int:
    return max(1, min(int(days), 3650))


def _gpu_line() -> str:
    e = html.escape
    p = gpu.pause_info()
    if p["paused"]:
        why = f": {e(p['reason'])}" if p.get("reason") else ""
        till = f", until {e(_ago_or_time(p['until']))}" if p.get("until") else ""
        return (f'<br><b class="s-quiet">GPU in use by {e(p["by"])} &middot; AI waiting</b> <span class="muted">since '
                f'{e(_ago(datetime.fromtimestamp(p["since"], timezone.utc).isoformat()))}{till}{why}. Translation and new vectors '
                f'wait; collecting and grouping go on.</span>')
    return ""


def _ago_or_time(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%H:%M")


@app.get("/api/gpu")
def api_gpu() -> dict:
    """The worker's GPU state file as it stands, plus the pause file read now."""
    f = gpu.folder() / gpu.STATE
    try:
        state = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = None
    p = gpu.pause_info()
    p.pop("mtime", None)
    return {"folder": str(gpu.folder()), "state": state, "pause": p}


@app.get("/api/stats")
def api_stats(days: int = 30) -> dict:
    return _ro_cached(120, stats.all_stats, _days(days)) or {}


@app.get("/api/pipeline")
def api_pipeline(days: int = 7) -> dict:
    return _ro_cached(30, pipeline.all_pipeline, _days(days)) or {}


STATS_JS = r"""
const D=DATA, bd=D.by_day||{days:[]}, days=bd.days||[];
const short=d=>d.slice(5);
const t=D.totals||{};
document.getElementById('tiles').innerHTML=[
 ['Articles kept',t.articles],['Outlets heard',t.outlets],['Languages',t.languages],['Countries named',t.countries],
 ['Wire copies found',t.copies],['Full texts kept',t.full_text]].map(([a,b])=>`<div class="tile"><span class="muted">${a}</span><b>${fmt(b||0)}</b></div>`).join('')
 +`<div class="tile"><span class="muted">Collecting since</span><b>${t.since||'–'}</b></div>`;
const firstNote=bd.first_day?`The first day (${bd.first_day}) includes the backlog each feed still held when collecting began.`:'';
chart('perday',days,[{name:'Articles',values:series(days,bd.total)},{name:'Wire copies',values:series(days,bd.copies)},{name:'Telegram posts',values:series(days,bd.telegram)}],{xfmt:short,mark:bd.first_day,markLabel:'start',note:firstNote});
const hrs=(D.by_hour||[]);chart('perhour',hrs.map(h=>h.hour),[{name:'Articles',values:hrs.map(h=>h.n)}],{bars:true,height:170,xfmt:h=>h.slice(8,10)+' '+h.slice(11)+':00',note:'UTC hours. Most feeds are read every 30-60 minutes, so the rhythm follows the world\'s news day.'});
const langs=Object.entries(bd.language||{}).map(([k,v])=>[k,days.reduce((a,d)=>a+(v[d]||0),0)]).sort((a,b)=>b[1]-a[1]);
chart('bylang',days,langs.map(([k])=>({name:k,values:series(days,bd.language[k])})),{bars:true,stacked:true,xfmt:short});
hbars('langtotals',langs.map(([k,v])=>({label:k,value:v})));
const owns=['independent','public','state','party','official','unknown'].filter(k=>bd.ownership&&bd.ownership[k]);
chart('byown',days,owns.map(k=>({name:k,values:series(days,bd.ownership[k]),color:OWNC[k]})),{bars:true,stacked:true,xfmt:short});
const ownTot=owns.map(k=>[k,days.reduce((a,d)=>a+(bd.ownership[k][d]||0),0)]);const allTot=ownTot.reduce((a,b)=>a+b[1],0)||1;
hbars('owntotals',ownTot.map(([k,v])=>({label:k,value:v,color:OWNC[k],sub:Math.round(100*v/allTot)+'% of articles'})));
hbars('countries',(D.countries||[]).map(c=>({label:c.name,value:c.articles,href:'/search?country='+c.id,sub:`${c.outlets} outlet${c.outlets==1?'':'s'}, ${c.languages} language${c.languages==1?'':'s'}, ${c.last24} in the last 24 h`})));
const cd=D.country_days||{};const sm=document.getElementById('smallmult');sm.innerHTML='';
Object.keys(cd).forEach((c,i)=>{const box=document.createElement('div');const h=document.createElement('div');const hb=document.createElement('b');hb.textContent=(D.countries.find(x=>x.id===c)||{}).name||c;h.appendChild(hb);box.appendChild(h);const g=document.createElement('div');box.appendChild(g);sm.appendChild(box);chart(g,days,[{name:c,values:series(days,cd[c]),color:PAL[i%PAL.length]}],{height:130,xfmt:short,noLegend:true});});
const rc=D.rising_countries||[];document.getElementById('risingc').innerHTML=rc.length?'<table><tr><th>Country</th><th class="n">Last 24 h</th><th class="n">Usual a day</th><th class="n">Times usual</th></tr>'+rc.map(r=>`<tr><td><a href="/search?country=${encodeURIComponent(r.id)}">${safeText(r.name)}</a></td><td class="n">${fmt(r.last24)}</td><td class="n">${fmt(r.usual)}</td><td class="n">${r.ratio==null?'new':fmt(r.ratio)+'x'}</td></tr>`).join('')+'</table>':'<p class="muted">Needs a few days of collecting to compare against.</p>';
const rw=D.rising_words||[];document.getElementById('risingw').innerHTML=rw.length?'<table><tr><th>Word</th><th class="n">Headlines, 24 h</th><th class="n">Outlets</th><th class="n">Usual a day</th><th class="n">Times usual</th></tr>'+rw.map(r=>`<tr><td><a href="/search?q=${encodeURIComponent(r.word)}&since=${new Date(Date.now()-864e5).toISOString().slice(0,10)}">${safeText(r.word)}</a></td><td class="n">${r.last24}</td><td class="n">${r.outlets}</td><td class="n">${fmt(r.usual)}</td><td class="n">${r.ratio==null?'new':fmt(r.ratio)+'x'}</td></tr>`).join('')+'</table>':'<p class="muted">Nothing stands out yet.</p>';
const H=D.health||{};chart('health',days,[{name:'Sources that worked',values:series(days,H.sources_ok)},{name:'Failed fetches',values:series(days,H.fetch_errors),color:'#c4361d'},{name:'Wikipedia events',values:series(days,H.wikipedia),color:'#c99a06'}],{xfmt:short});
const st=D.sources||[];document.getElementById('srcs').innerHTML='<table><tr><th>Outlet and feed</th><th>Lang</th><th>Articles a day</th><th class="n">Total</th><th class="n">Failed fetches</th></tr>'+st.map(s=>{const v=days.map(d=>(s.days[d]||{}).n||0);const bad=days.reduce((a,d)=>a+((s.days[d]||{}).bad||0),0);const tot=v.reduce((a,b)=>a+b,0);return `<tr><td>${safeText(s.outlet)}<span class="tag own-${safeText(s.ownership)}">${safeText(s.ownership)}</span><div class="muted">${safeText(s.id)}</div></td><td>${safeText(s.language)}</td><td>${spark(v,OWNC[s.ownership])}</td><td class="n">${fmt(tot)}</td><td class="n" style="color:${bad?'#c4361d':'inherit'}">${bad}</td></tr>`}).join('')+'</table>';
"""


@app.get("/api/leaning-trend")
def api_leaning_trend(days: int = 30, lang: str = "", country: str = "", ownership: str = "", based: str = "",
                      line: int = 0, min_score: float = 0, basis: str = "both", outlet: str = "") -> dict:
    return _ro(stats.leaning_trend, _days(days), lang[:8], country[:3], ownership[:20], based[:3], line,
               max(0.0, min(min_score, 100.0)), basis, outlet[:60]) or {}


LEAN_JS = r"""
const L=DATA.leaning||{days:[]},ld=L.days||[];
const lview=document.getElementById('lview');
function drawLean(){const share=lview.value==='share';
 const mk=(m,cols)=>Object.keys(cols).filter(k=>m[k]&&Object.keys(m[k]).length).map(k=>({name:({against:'non-establishment',official:'establishment'})[k]||k,color:cols[k],values:ld.map(d=>{const v=(m[k]||{})[d]||0;if(!share)return v;const t=Object.keys(m).reduce((a,x)=>a+((m[x]||{})[d]||0),0);return t?Math.round(1000*v/t)/10:0;})}));
 const lc={...LEANC,'no angle':'#d6c9a8'},ec={...ESTC,'no angle':'#d6c9a8'};
 chart('leanbars',ld,mk(L.lean||{},lc),{bars:true,stacked:true,unit:share?'%':'',xfmt:d=>d.slice(5)});
 chart('estbars',ld,mk(L.est||{},ec),{bars:true,stacked:true,unit:share?'%':'',xfmt:d=>d.slice(5)});}
lview.addEventListener('change',drawLean);drawLean();
chart('leanavg',ld,[{name:'Average left (-) / right (+)',values:ld.map(d=>(L.lean_avg||{})[d]),color:'#1d2bd8'},{name:'Average non-establishment (-) / establishment (+)',values:ld.map(d=>(L.est_avg||{})[d]),color:'#0a6b6b'}],{height:170,xfmt:d=>d.slice(5),note:'Scale -3 to +3. Only articles with a political angle count towards the averages.'});
"""


def _leaning_form(days: int, f: dict, lines: list[dict]) -> str:
    e = html.escape
    sel = lambda v, cur: " selected" if str(v) == str(cur) else ""  # noqa: E731
    return f"""<form class="filters" method="get" action="/stats#leaning"><input type="hidden" name="days" value="{days}">
<select name="l_basis">{"".join(f'<option value="{k}"{sel(k, f["basis"])}>{n}</option>' for k, n in [("both", "Article, else outlet average"), ("article", "Measured articles only"), ("outlet", "Outlet averages")])}</select>
<input name="l_lang" value="{e(f["lang"])}" placeholder="Language, e.g. ru" size="12">
<input name="l_country" value="{e(f["country"])}" placeholder="Country named (ISO3)" size="16">
<input name="l_based" value="{e(f["based"])}" placeholder="Outlets based in (ISO3)" size="18">
<select name="l_own"><option value="">Any owner</option>{"".join(f'<option value="{k}"{sel(k, f["ownership"])}>{k}</option>' for k in stats.OWNERSHIP)}</select>
<select name="l_line"><option value="0">Any storyline</option>{"".join(f'<option value="{r["id"]}"{sel(r["id"], f["line"])}>{e(r["title"][:50])}</option>' for r in lines)}</select>
<select name="l_score">{"".join(f'<option value="{v}"{sel(v, f["min_score"])}>{n}</option>' for v, n in [(0, "Any story score"), (20, "Stories scoring 20+"), (40, "40+"), (60, "60+")])}</select>
<input name="l_outlet" value="{e(f["outlet"])}" placeholder="Outlet id" size="12">
<button>Show</button> <a href="/stats?days={days}#leaning">Clear</a>
<select id="lview" style="margin-left:auto"><option value="count">Show counts</option><option value="share">Show shares (%)</option></select></form>"""


@app.get("/stats", response_class=HTMLResponse)
def stats_page(days: int = 30, l_basis: str = "both", l_lang: str = "", l_country: str = "", l_based: str = "",
               l_own: str = "", l_line: int = 0, l_score: float = 0, l_outlet: str = "") -> str:
    days = _days(days)
    data = _ro_cached(120, stats.all_stats, days) or {}
    f = {"basis": l_basis, "lang": l_lang, "country": l_country.upper(), "based": l_based.upper(), "ownership": l_own,
         "line": l_line, "min_score": l_score, "outlet": l_outlet}
    data["leaning"] = api_leaning_trend(days, l_lang, l_country, l_own, l_based, l_line, l_score, l_basis, l_outlet)
    lt = data["leaning"]
    mean = lambda v: "–" if v is None else f"{v:+.2f}"  # noqa: E731
    body = f"""{ui.range_picker("/stats", days)}
<div class="tiles" id="tiles"></div>
<h2>Articles a day</h2><p class="muted">New articles we kept each day (UTC), with how many were copies of another outlet's story and how many were Telegram posts.</p><div id="perday"></div>
<h2>Articles an hour, last 3 days</h2><div id="perhour"></div>
<div class="grid2"><div><h2>By language</h2><div id="bylang"></div></div><div><h2>Languages in this period</h2><div id="langtotals"></div></div></div>
<div class="grid2"><div><h2>By who owns the outlet</h2><p class="muted">Green independent, blue public broadcaster, red state-controlled, dark red party or government, purple official bodies (central banks).</p><div id="byown"></div></div><div><h2>Share by ownership</h2><div id="owntotals"></div></div></div>
<h2>Countries named most</h2><p class="muted">Articles naming each country in the headline or first paragraph, copies left out. Click one to search its articles.</p><div id="countries"></div>
<h2>Top countries over time</h2><div class="grid4" id="smallmult"></div>
<div class="grid2"><div><h2>Rising countries</h2><p class="muted">Named far more in the last 24 hours than their usual day over the week before.</p><div id="risingc"></div></div>
<div><h2>Rising words</h2><p class="muted">Words in English headlines, and English versions of other languages, from at least 3 outlets in the last 24 hours, against the week before.</p><div id="risingw"></div></div></div>
<h2 id="leaning">Left/right and establishment over time</h2>
<p class="muted">Articles a day by leaning (wire copies left out). Basis: {html.escape(lt.get("basis_text") or "")}.
Average in this view: left/right <b>{mean(lt.get("lean_mean"))}</b>, establishment <b>{mean(lt.get("est_mean"))}</b> (scale -3 to +3).
"No angle" = measured, nothing political; "unrated" = not measured yet. More on the <a href="/leaning">Leaning</a> page.</p>
{_leaning_form(days, f, lt.get("storylines") or [])}
<div class="grid2"><div><h3>Left / centre / right</h3><div id="leanbars"></div></div><div><h3>Non-establishment / middle / establishment</h3><div id="estbars"></div></div></div>
<div id="leanavg"></div>
<h2>Collecting health</h2><div id="health"></div>
<h2>Each source</h2><div id="srcs"></div>"""
    return ui.page("Stats", "/stats", body, data=data, script=STATS_JS + LEAN_JS, sub="What we collect over time and what shows up")


PIPE_JS = r"""
const D=DATA, st=D.stages||[], FL=D.flow||[];
const mins=m=>m==null?'–':m<90?Math.round(m)+' min':m<2880?(m/60).toFixed(1)+' h':(m/1440).toFixed(1)+' days';
const SCOL={'clear':'#2f7d32','catching up':'#2f7d32','falling behind':'#c4361d','stopped':'#b7791f'};
const r0=v=>v==null?v:Math.abs(v)<10?Math.round(v*10)/10:Math.round(v);
const stateText=f=>f.state==='catching up'?`catching up, clear in about ${mins(f.clear_hours*60)}${f.key==='slant'&&((st.find(x=>x.key==='slant')||{}).held)?' (then what translation sends on)':''}`:f.state==='falling behind'?`falling behind by ${fmt(r0(f.net_per_hour))} an hour`:f.state==='stopped'?'nothing done in the last 6 h':'keeping up';
function pace(k){const f=FL.find(x=>x.key===k);if(!f)return '';return `<div style="margin-top:6px;color:${SCOL[f.state]};font-weight:600">${stateText(f)}</div><div class="muted">${fmt(r0(f.done_6h))} done / ${fmt(r0(f.arrive_6h))} new an hour (last 6 h)</div>`;}
document.getElementById('flow').innerHTML=st.map((s,i)=>`<div class="stage ${s.built?'':'off'}"><span class="num">${i+1}</span><b>${s.name}</b>
<div class="muted" style="min-height:40px">${s.what}</div><div class="big">${fmt(s.done)}</div><div class="muted">done</div>
<div style="margin-top:6px"><b style="color:${s.waiting&&s.built&&s.oldest_wait_min>60?'#c4361d':'inherit'}">${fmt(s.waiting)}</b> <span class="muted">waiting</span></div>
<div class="muted">${s.waiting?(s.oldest_wait_min!=null?'oldest waited '+mins(s.oldest_wait_min):'how long not measured'):'nothing waiting'}</div>${s.held?`<div class="muted">+ ${fmt(s.held)} ${s.held_why}</div>`:''}
${s.built?'':'<div class="tag" style="margin:6px 0 0">not built yet</div>'}${pace(s.key)}</div>`).join('');
const name=k=>(st.find(s=>s.key===k)||{}).name||k;
document.getElementById('keepup').innerHTML='<table><tr><th>Stage</th><th class="n">Waiting</th><th class="n">Done an hour<br><span class="muted">6 h / 24 h</span></th><th class="n">New an hour<br><span class="muted">6 h / 24 h</span></th><th class="n">Queue change an hour</th><th>State</th></tr>'+FL.map(f=>`<tr><td>${name(f.key)}</td><td class="n">${fmt(f.waiting)}</td><td class="n">${fmt(r0(f.done_6h))} <span class="muted">/ ${fmt(r0(f.done_24h))}</span></td><td class="n">${fmt(r0(f.arrive_6h))} <span class="muted">/ ${fmt(r0(f.arrive_24h))}</span></td><td class="n" style="color:${f.net_per_hour>0?'#c4361d':'#2f7d32'}">${f.net_per_hour>0?'+':''}${fmt(r0(f.net_per_hour)||0)}</td><td style="color:${SCOL[f.state]}">${stateText(f)}</td></tr>`).join('')+'</table>';
const ad=[...new Set(FL.flatMap(f=>Object.keys(f.by_day||{})))].sort();
document.getElementById('agetable').innerHTML=ad.length?'<table><tr><th>Stage</th>'+ad.map(d=>`<th class="n">${d.slice(5)}</th>`).join('')+'</tr>'+FL.map(f=>{const tot=Object.values(f.by_day||{}).reduce((a,b)=>a+b,0)||1;return `<tr><td>${name(f.key)}</td>`+ad.map(d=>{const v=(f.by_day||{})[d]||0;return `<td class="n" style="background:rgba(196,54,29,${(0.6*v/tot).toFixed(2)})">${v?fmt(v):''}</td>`}).join('')+'</tr>'}).join('')+'</table>':'<p class="muted">Nothing waiting.</p>';
const MT=D.model_time||[];const mh=[...new Set(MT.map(r=>r.t))].sort();const msteps=['slant','events','translate','embed'];
const MN={slant:'Left-right',events:'Events and claims',translate:'Translation',embed:'Vectors'};
chart('modeltime',mh,msteps.map(k=>({name:MN[k],values:mh.map(h=>{const r=MT.find(x=>x.t===h&&x.step===k);return r?r.minutes:0;})})),{bars:true,stacked:true,unit:' min',xfmt:h=>h.slice(8,10)+' '+h.slice(11)+'h',note:'Minutes per hour Newsdesk had the local model working, by step (UTC). 60 = busy the whole hour. Catching up on a backlog makes this high; once caught up it falls.'});
const HW=D.heavy_waits||[];chart('heldchart',HW.map(r=>r.t),[{name:'Held: PC in use',values:HW.map(r=>r.held_pct),color:'#b7791f'},{name:'GPU paused by another program',values:HW.map(r=>r.paused_pct),color:'#6b4fa0'}],{bars:true,unit:'%',xfmt:h=>h.slice(8,10)+' '+h.slice(11)+'h',note:'Share of worker checks in each hour when a model step was due but waited. Model steps run when the PC has been idle 2 minutes, or 1-6 am.'});
const H=D.history||{};const hours=[...new Set(Object.values(H).flat().map(r=>r.at))].sort();
const val=(k,f)=>hours.map(h=>{const r=(H[k]||[]).find(x=>x.at===h);return r?r[f]:null;});
chart('backlog',hours,st.map((s,i)=>({name:s.name,values:val(s.key,'waiting'),dash:s.built?'':'4 3'})),{xfmt:h=>h.slice(5,10)+' '+h.slice(11,13)+'h',note:'Saved every hour. Dashed lines are stages not built yet: the backlog they will start with.'});
chart('donechart',hours,st.filter(s=>s.built).map(s=>({name:s.name,values:val(s.key,'done')})),{xfmt:h=>h.slice(5,10)+' '+h.slice(11,13)+'h'});
const lag=D.fast_lag||[];chart('lag',lag.map(r=>r.t),[{name:'Average minutes',values:lag.map(r=>r.avg_min)},{name:'Slowest article',values:lag.map(r=>r.max_min),color:'#c4361d'}],{unit:' min',xfmt:h=>h.slice(5,10)+' '+h.slice(11)+'h',note:'Minutes from an article arriving to the fast path finishing it. Rises mean the fast path is falling behind.'});
const sd=D.steps_daily||[];const steps=[...new Set(sd.map(r=>r.step))];const sdays=[...new Set(sd.map(r=>r.t))].sort();
const pick=(rows,ts,step,f)=>ts.map(t=>{const r=rows.find(x=>x.t===t&&x.step===step);return r?r[f]:null;});
chart('stepitems',sdays,steps.map(s=>({name:s,values:pick(sd,sdays,s,'items')})),{bars:true,xfmt:d=>d.slice(5)});
chart('stepsecs',sdays,steps.map(s=>({name:s,values:pick(sd,sdays,s,'seconds')})),{bars:true,unit:' s',xfmt:d=>d.slice(5)});
const sh=D.steps_hourly||[];const shours=[...new Set(sh.map(r=>r.t))].sort();
chart('stephourly',shours,steps.map(s=>({name:s,values:pick(sh,shours,s,'seconds')})),{bars:true,stacked:true,unit:' s',xfmt:h=>h.slice(8,10)+' '+h.slice(11)+'h',note:'Seconds the worker spent on each step per hour. A tall bar is a busy hour; a step that keeps growing is the bottleneck.'});
document.getElementById('steptable').innerHTML='<table><tr><th>Step</th><th class="n">Runs</th><th class="n">Items</th><th class="n">Seconds</th><th class="n">Items a minute</th><th class="n">Failed runs</th><th class="n">Runs with trouble</th></tr>'+steps.map(s=>{const rs=sd.filter(r=>r.step===s);const runs=rs.reduce((a,r)=>a+r.runs,0),it=rs.reduce((a,r)=>a+r.items,0),sec=rs.reduce((a,r)=>a+r.seconds,0),f=rs.reduce((a,r)=>a+r.failed,0),tr=rs.reduce((a,r)=>a+(r.troubled||0),0);return `<tr><td>${s}</td><td class="n">${fmt(runs)}</td><td class="n">${fmt(it)}</td><td class="n">${fmt(sec)}</td><td class="n">${sec>0?fmt(it/(sec/60)):'–'}</td><td class="n" style="color:${f?'#c4361d':'inherit'}">${f}</td><td class="n" style="color:${tr?'#b7791f':'inherit'}">${tr}</td></tr>`}).join('')+'</table>';
const ss=D.slow_sources||[];hbars('slowsrc',ss.map(r=>({label:r.source_id,value:r.avg_s,sub:`worst ${r.max_s} s over ${r.fetches} fetches`})));
"""


def _trim_line() -> str:
    p = _ro(trim.plan, config.load_settings()) or {}
    if not p:
        return ""
    state = "on" if p["on"] else "off (Settings: trim_on)"
    return (f'<h2>Trimming old articles</h2><p class="muted">Trimming is {state}: after {p["after_days"]} days stories keep '
            f'{trim.SAMPLE} sample articles ({trim.SAMPLE_SMALL} when small) and the rest keep only their headlines. '
            f'Pilot and watched storylines and kept full texts are never trimmed. {p["slimmed"]:,} articles slimmed so far, '
            f'{p["waiting"]:,} old enough now.</p>')


@app.get("/pipeline", response_class=HTMLResponse)
def pipeline_page(days: int = 7) -> str:
    days = _days(days)
    data = _ro_cached(30, pipeline.all_pipeline, days) or {}
    first = (_ro(lambda con: con.execute("SELECT MIN(seen_at) FROM articles").fetchone()[0]) or "")[:10]
    since = f" Newsdesk has collected since {html.escape(first)}, so longer ranges show the same until then." if first else ""
    body = f"""<p class="muted">The top of this page is always now and the last few hours or days. The Day / Week / 30 days buttons
change the charts from <a href="#range">Waiting at each stage over time</a> down.</p>
<h2>Stages of analysis now</h2><p class="muted">What each stage has done, what is waiting for it, and how long the oldest waiting item has waited (red when over an hour).
Dashed boxes are stages still to be built; they show the backlog they will start with.</p>
<div class="flow" id="flow"></div>
<h2>Keeping up?</h2><p class="muted">Items done and new items arriving an hour at each stage, and how long the waiting items take to clear at the last 6 hours' pace.</p><div id="keepup"></div>
<h2>Waiting items by the day they arrived</h2><p class="muted">Darker = more of that stage's backlog. A block stuck on an early day is old work done last, not a fault.</p><div id="agetable"></div>
<div class="grid2"><div><h2>Model time per hour, last 3 days</h2><div id="modeltime"></div></div>
<div><h2>Why model steps waited</h2><div id="heldchart"></div></div></div>
<h2 id="range">Waiting at each stage over time</h2>
{ui.range_picker("/pipeline", days, anchor="range")}<p class="muted">Range for this chart and those below it.{since}</p><div id="backlog"></div>
<h2>Done at each built stage over time</h2><div id="donechart"></div>
<h2>Fast path delay</h2><div id="lag"></div>
<div class="grid2"><div><h2>Items processed a day, by step</h2><div id="stepitems"></div></div>
<div><h2>Time spent a day, by step</h2><div id="stepsecs"></div></div></div>
<h2>Time spent per hour, last 3 days</h2><div id="stephourly"></div>
<h2>Steps in this period</h2><div id="steptable"></div>
<h2>Slowest sources to fetch</h2><p class="muted">Average seconds per fetch, including the polite pause.</p><div id="slowsrc"></div>
{_trim_line()}"""
    return ui.page("Pipeline", "/pipeline", body, data=data, script=PIPE_JS,
                   sub="Stages of analysis, backlog and time taken")


def copy_tag(r: dict) -> str:
    return f'<span class="tag">+{r["copies"]} copies</span>' if r.get("copies") else ""


def _mark(text: str, patterns: list[str]) -> str:
    """Highlight what the search matched, following its whole-word / case settings."""
    text = text or ""
    spans = []
    for pat in patterns:
        if not pat:
            continue
        try:
            spans += [(m.start(), m.end()) for m in re.finditer(pat, text) if m.end() > m.start()]
        except re.error:
            continue
    spans.sort()
    out, at = [], 0
    for a, b in spans:
        if a < at:
            continue
        out.append(html.escape(text[at:a]) + "<mark>" + html.escape(text[a:b]) + "</mark>")
        at = b
    out.append(html.escape(text[at:]))
    return "".join(out)


FILTER_KEYS = ("lang", "country", "outlet", "ownership", "kind", "since", "until", "copies", "sort", "match", "case", "field")


def _query(q="", lang="", country="", outlet="", ownership="", kind="", since="", until="", copies=False, sort="newest",
           match="words", case=False, field="all", limit=50, offset=0) -> search.Query:
    return search.Query(q=q, lang=lang, country=country.upper(), outlet=outlet, ownership=ownership, kind=kind,
                        since=since, until=until, copies=copies, sort=sort, limit=limit, offset=offset,
                        match=match, case=case, where=field)


@app.get("/api/search")
def api_search(q: str = "", lang: str = "", country: str = "", outlet: str = "", ownership: str = "", kind: str = "",
               since: str = "", until: str = "", copies: bool = False, sort: str = "newest", match: str = "words",
               case: bool = False, field: str = "all", limit: int = Query(50, le=500), offset: int = 0,
               entity: str = "") -> dict:
    qq = _query(q, lang, country, outlet, ownership, kind, since, until, copies, sort, match, case, field, limit, offset)
    qq.entity = entity.strip()
    return _ro(search.run, qq) or {"total": 0, "rows": [], "facets": {}}


def _filters_html(p: dict, sort: bool = True) -> str:
    """The shared filter controls for Search and Compare."""
    e = html.escape
    srcs = source_rows()
    langs = sorted({r["language"] for r in srcs if r["language"]})
    outlets = sorted({(r["outlet"] or "", r["id"].split(".")[0]) for r in srcs})
    sel = lambda name, cur, opts, tip="": f'<select name="{name}" title="{e(tip)}">' + "".join(  # noqa: E731
        f'<option value="{e(v)}"{" selected" if v == cur else ""}>{e(t)}</option>' for v, t in opts) + "</select>"
    return f"""{sel("match", p["match"], [("words", "Whole words"), ("starts", "Words starting with"), ("inside", "Anywhere in a word")], "How each word must match")}
<label class="muted" title="AI will not match Ai or ai"><input type="checkbox" name="case" value="1"{" checked" if p["case"] else ""}> Match case</label>
{sel("field", p["field"], [("all", "Headline and lead"), ("headline", "Headline only")], "Where to look")}
{sel("lang", p["lang"], [("", "All languages")] + [(l, l) for l in langs])}
<input name="country" value="{e(p["country"])}" placeholder="Country (ISO3, e.g. UKR)" size="18">
{sel("outlet", p["outlet"], [("", "All outlets")] + [(i, n) for n, i in outlets])}
{sel("ownership", p["ownership"], [("", "Any owner"), ("independent", "Independent"), ("public", "Public broadcaster"), ("state", "State-controlled"), ("party", "Party or government"), ("unknown", "Unknown")])}
{sel("kind", p["kind"], [("", "Feeds and Telegram"), ("feeds", "Feeds only"), ("telegram", "Telegram only")])}
<label class="muted">From <input type="date" name="since" value="{e(p["since"])}"></label>
<label class="muted">To <input type="date" name="until" value="{e(p["until"])}"></label>
<label class="muted"><input type="checkbox" name="copies" value="1"{" checked" if p["copies"] else ""}> include wire copies</label>
{sel("sort", p["sort"], [("newest", "Newest first"), ("oldest", "Oldest first"), ("best", "Best match")]) if sort else ""}"""


SEARCH_HELP = ("<b>How to search:</b> <code>chips export</code> both words &middot; <code>\"export controls\"</code> a phrase &middot; "
               "<code>-Hyundai</code> leave out &middot; <code>sanction*</code> words starting with &middot; "
               "<code>Gaza OR Rafah</code> either &middot; <code>Taiwan NEAR chips</code> close together (<code>NEAR/5</code> within 5 words). "
               "Use <i>Match case</i> so <code>AI</code> only finds AI.")


def _saved_html(page_kind: str) -> str:
    e = html.escape
    rows = [r for r in saved.load()]
    if not rows:
        return ('<div class="facet"><h3>Saved</h3><p class="muted" style="font-size:12px">Save a search or comparison '
                'to come back to it. New articles since you last opened it are counted here.</p></div>')
    items = []
    for r in rows:
        new = ""
        if r["page"] == "search":
            ps = {k: v[0] for k, v in parse_qs(r["query"]).items()}
            try:
                qq = _query(q=ps.get("q", ""), lang=ps.get("lang", ""), country=ps.get("country", ""),
                            outlet=ps.get("outlet", ""), ownership=ps.get("ownership", ""), kind=ps.get("kind", ""),
                            since=max(ps.get("since", ""), r.get("opened_at", "")), until=ps.get("until", ""),
                            copies=bool(ps.get("copies")), match=ps.get("match", "words"),
                            case=bool(ps.get("case")), field=ps.get("field", "all"))
                n = _ro(search.count, qq) or 0
                new = f'<span class="muted" title="New since you last opened it">{n:,} new</span>' if n else '<span class="muted">-</span>'
            except Exception:
                new = ""
        icon = "&#x1F50D;&#xFE0E;" if r["page"] == "search" else "&#x2248;"
        items.append(f'<div class="saved"><a href="/saved/{e(r["id"])}"><span>{icon} {e(r["name"])}</span>{new}</a>'
                     f'<form method="post" action="/saved/{e(r["id"])}/delete">'
                     f'<button class="x" title="Remove {e(r["name"])}">&times;</button></form></div>')
    return '<div class="facet"><h3>Saved</h3>' + "".join(items) + "</div>"


def _save_form(page_kind: str, query: str, default: str) -> str:
    e = html.escape
    if not query:
        return ""
    return (f'<form method="post" action="/saved" class="filters" style="gap:6px;margin:6px 0">'
            f'<input type="hidden" name="page" value="{page_kind}"><input type="hidden" name="query" value="{e(query)}">'
            f'<input name="name" value="{e(default[:60])}" size="28" placeholder="Name"><button>Save this {"search" if page_kind == "search" else "comparison"}</button></form>')


@app.post("/saved")
async def saved_add(request: Request):
    form = {k: v[0] for k, v in parse_qs((await request.body()).decode("utf-8", "replace")).items()}
    page_kind = "compare" if form.get("page") == "compare" else "search"
    r = saved.add(str(form.get("name") or "Saved search"), page_kind, str(form.get("query") or ""))
    return RedirectResponse(f"/{page_kind}?{r['query']}&saved=1", status_code=303)


@app.post("/saved/{sid}/delete")
def saved_delete(sid: str, request: Request):
    saved.remove(sid)
    back = request.headers.get("referer") or "/search"
    return RedirectResponse(back if back.startswith("http://127.0.0.1") or back.startswith("http://localhost") else "/search",
                            status_code=303)


@app.get("/saved/{sid}")
def saved_open(sid: str):
    r = saved.opened(sid)
    if not r:
        return RedirectResponse("/search", status_code=303)
    return RedirectResponse(f"/{r['page']}?{r['query']}", status_code=303)


@app.get("/api/saved")
def api_saved() -> list[dict]:
    return saved.load()


def _link_params(p: dict) -> str:
    out = {}
    for k, v in p.items():
        if v in ("", None, False, "words", "all") and k in ("match", "field") or v in ("", None, False):
            continue
        out[k] = "1" if v is True else v
    return urlencode(out, doseq=True)


@app.get("/search", response_class=HTMLResponse)
def search_page(q: str = "", lang: str = "", country: str = "", outlet: str = "", ownership: str = "", kind: str = "",
                since: str = "", until: str = "", copies: bool = False, sort: str = "newest", match: str = "words",
                case: bool = False, field: str = "all", page: int = 1, saved_note: str = Query("", alias="saved")) -> str:
    e = html.escape
    per = 50
    qq = _query(q, lang, country, outlet, ownership, kind, since, until, copies, sort, match, case, field, per,
                (max(page, 1) - 1) * per)
    res = _ro(search.run, qq) or {"total": 0, "rows": [], "facets": {}}
    params = {"q": q, "lang": lang, "country": country.upper(), "outlet": outlet, "ownership": ownership, "kind": kind,
              "since": since, "until": until, "copies": copies, "sort": sort, "match": match, "case": case, "field": field}

    def link(**change) -> str:
        return "/search?" + _link_params({**params, **change})

    form = f"""<form class="filters" method="get" style="gap:8px">
<input name="q" value="{e(q)}" placeholder='Words, "a phrase", -leave out, start*, a OR b, a NEAR b' size="40" autofocus>
{_filters_html(params)}
<button>Search</button> <a href="/search">Clear</a> <a href="/compare?{e(_link_params({**params, "q": "", "t": [q] if q else []}))}">Compare over time</a></form>
<p class="muted" style="font-size:12px;margin:4px 0">{SEARCH_HELP}</p>"""
    f = res.get("facets") or {}

    def facet(title, key, param, label=lambda r: r["k"], value=lambda r: r["k"]):
        rows = f.get(key) or []
        if not rows:
            return ""
        return f'<div class="facet"><h3>{e(title)}</h3>' + "".join(
            f'<a href="{e(link(**{param: value(r), "page": ""}))}"><span>{e(str(label(r)))}</span><span class="muted">{r["n"]:,}</span></a>'
            for r in rows) + "</div>"

    facets = (_saved_html("search") + facet("Language", "language", "lang") + facet("Owner", "ownership", "ownership")
              + facet("Countries named", "country", "country") + facet("Outlet", "outlet", "outlet", value=lambda r: r["id"]))
    pats = res.get("patterns") or []
    ln = _leanings(res["rows"])
    items = "".join(
        f'<div class="result"><div class="h"><a href="/read/{r["id"]}">{_mark(r["headline"], pats)}</a>{_orig(r["url"])}'
        f'{"<span class=tag>unchecked</span>" if r["unchecked"] else ""}{"<span class=tag>copy</span>" if r["wire_of"] else ""}'
        f'{copy_tag(r)}'
        f'{"<span class=tag>full text kept</span>" if r["keep_full"] else ""}</div>'
        f'<div class="muted">{e(r["outlet"] or "")}<span class="tag own-{e(r["ownership"])}">{e(r["ownership"])}</span>'
        f' &middot; {e(r["language"] or "")} &middot; {e(_ago(r["seen_at"]))} &middot; {e(r["countries"] or "")}'
        f'{_lean_tags(ln.get(r["id"]))}</div>'
        f'{(chr(60) + "div class=en>EN: " + _mark(r["en_headline"], pats) + chr(60) + "/div>") if r.get("en_headline") else ""}'
        f'<div>{_mark((r["lead"] or "")[:320], pats)}</div></div>' for r in res["rows"])
    total = res.get("total", 0)
    pages = (total + per - 1) // per
    nav = ""
    if pages > 1:
        nav = '<p class="filters">' + (f'<a class="btn" href="{e(link(page=page - 1))}">Newer</a>' if page > 1 else "") + \
              f' <span class="muted">Page {page} of {pages}</span> ' + \
              (f'<a class="btn" href="{e(link(page=page + 1))}">Older</a>' if page < pages else "") + "</p>"
    err = f'<p class="s-refused">{e(res["error"])}</p>' if res.get("error") else ""
    note = '<p class="s-ok">Saved. It is listed on the left.</p>' if saved_note else ""
    body = f"""{form}{err}{note}
<p><b>{total:,}</b> articles{" (wire copies left out)" if not copies else ""}.
<span class="muted">Stories: see the <a href="/stories">Stories</a> page.</span></p>
{_save_form("search", _link_params({k: v for k, v in params.items() if k != "sort" or v != "newest"}), q)}
<div id="matchdays"></div>
<div class="cols"><div>{facets}</div><div>{items or '<p class="muted">No articles match.</p>'}{nav}</div></div>"""
    days = f.get("day") or []
    script = ("const md=DATA.day||[];if(md.length>1)chart('matchdays',md.map(r=>r.k),[{name:'Matching articles',values:md.map(r=>r.n)}],"
              "{bars:true,height:150,xfmt:d=>d.slice(5),note:'How often this shows up, day by day.'});")
    return ui.page("Search", "/search", body, data={"day": days}, script=script, sub="Find articles in any language")


@app.get("/api/compare")
def api_compare(t: list[str] = Query([]), lang: str = "", country: str = "", outlet: str = "", ownership: str = "",
                kind: str = "", since: str = "", until: str = "", copies: bool = False, match: str = "words",
                case: bool = False, field: str = "all", per: str = "day") -> dict:
    base = _query("", lang, country, outlet, ownership, kind, since, until, copies, "newest", match, case, field)
    return _ro(search.compare, t, base, per) or {"periods": [], "series": [], "all": []}


COMPARE_JS = r"""
const C=DATA;const per=C.per;
function draw(){
  const share=document.getElementById('share').checked;
  const s=C.series.map((x,i)=>({name:x.term,values:share?x.per1000:x.values,color:PAL[i%PAL.length]}));
  if(!C.periods.length){return;}
  chart('cmp',C.periods,s,{height:300,unit:share?' per 1,000':'',xfmt:p=>per==='week'?p.replace('-W',' wk '):p.slice(5),
    note:share?'Articles matching each search, per 1,000 articles collected that '+per+' with the same filters. This evens out busy and quiet collecting days.':'Articles matching each search each '+per+'.'});
  chart('base',C.periods,[{name:'All articles (same filters)',values:C.all,color:'#9aa0ad'}],{bars:true,height:120,xfmt:p=>per==='week'?p.replace('-W',' wk '):p.slice(5),note:'Everything collected with these filters, for scale.'});
}
document.getElementById('share').addEventListener('change',()=>{document.getElementById('cmp').innerHTML='';document.getElementById('base').innerHTML='';draw();});
draw();
"""


@app.get("/compare", response_class=HTMLResponse)
def compare_page(t: list[str] = Query([]), lang: str = "", country: str = "", outlet: str = "", ownership: str = "",
                 kind: str = "", since: str = "", until: str = "", copies: bool = False, match: str = "words",
                 case: bool = False, field: str = "all", per: str = "day", saved_note: str = Query("", alias="saved")) -> str:
    e = html.escape
    per = "week" if per == "week" else "day"
    terms = [x for x in t if x.strip()][:6]
    params = {"lang": lang, "country": country.upper(), "outlet": outlet, "ownership": ownership, "kind": kind,
              "since": since, "until": until, "copies": copies, "match": match, "case": case, "field": field, "sort": "newest"}
    res = api_compare(terms, lang, country, outlet, ownership, kind, since, until, copies, match, case, field, per) if terms \
        else {"periods": [], "series": [], "all": []}
    boxes = "".join(
        f'<input name="t" value="{e(terms[i] if i < len(terms) else "")}" placeholder="Search {i + 1}" size="22" '
        f'style="border-left:5px solid var(--c{i})">' for i in range(6))
    form = f"""<form class="filters" method="get" style="gap:8px">{boxes}
<select name="per"><option value="day"{" selected" if per == "day" else ""}>By day</option><option value="week"{" selected" if per == "week" else ""}>By week</option></select>
{_filters_html(params, sort=False)}
<button>Compare</button> <a href="/compare">Clear</a></form>
<p class="muted" style="font-size:12px;margin:4px 0">Each box is a full search, so phrases, OR, -words and NEAR all work. {SEARCH_HELP}</p>"""
    rows = "".join(
        f'<tr><td><i style="display:inline-block;width:10px;height:10px;background:var(--c{i})"></i> '
        f'<a href="/search?{e(_link_params({**params, "q": s["term"]}))}">{e(s["term"])}</a></td>'
        f'<td class="num">{s["total"]:,}</td>'
        f'<td class="num">{(1000 * s["total"] / max(sum(res["all"]), 1)):.1f}</td>'
        f'<td class="num">{max(s["values"] or [0]):,}</td>'
        f'<td>{e(res["periods"][s["values"].index(max(s["values"]))] if s["values"] and max(s["values"]) else "")}</td></tr>'
        for i, s in enumerate(res["series"]))
    table = (f'<table><tr><th>Search</th><th>Articles</th><th>Per 1,000</th><th>Busiest {per}</th><th>When</th></tr>{rows}</table>'
             if rows else "")
    errs = "".join(f'<p class="s-refused">{e(x)}</p>' for x in res.get("errors", []))
    note = '<p class="s-ok">Saved. It is listed on the Search page and below.</p>' if saved_note else ""
    query = _link_params({**params, "t": terms, "per": per if per != "day" else "", "sort": ""}) if terms else ""
    name = " vs ".join(terms)
    empty = '<p class="muted">Type two or more searches above to compare how often they show up over time.</p>' if not terms else ""
    body = f"""{form}{errs}{note}{empty}
<p><label><input type="checkbox" id="share" checked> Show per 1,000 articles collected (fairer while collecting grows)</label></p>
<div id="cmp"></div>{table}<div id="base"></div>
{_save_form("compare", query, name)}
<div style="max-width:420px">{_saved_html("compare")}</div>"""
    data = {**res, "per": per}
    return ui.page("Compare", "/compare", body, data=data, script=COMPARE_JS, sub="How often searches show up over time")


@app.get("/api/coverage")
def api_coverage(days: int = 30, lang: str = "", ownership: str = "") -> dict:
    return _ro(geo.coverage, _days(days), lang, ownership) or {"from": {}, "about": {}, "flows": [], "outlets": [], "names": {}}


@app.get("/api/world")
def api_world():
    from fastapi.responses import Response
    return Response(geo.world(), media_type="application/json", headers={"Cache-Control": "max-age=86400"})


MAP_JS = r"""
const D=DATA, W=WORLD;
const mode0=new URLSearchParams(location.search).get('mode')||'about';
let mode=mode0, sel=(new URLSearchParams(location.search).get('c')||'').replace(/[^A-Za-z]/g,'').slice(0,3).toUpperCase();
const nm=id=>id==='INT'?'International (no home country)':(D.names[id]||(W.find(f=>f.id===id)||{}).name||id);
const sumA=Object.values(D.about).reduce((a,b)=>a+b,0)||1, sumF=Object.values(D.from).reduce((a,b)=>a+b.articles,0)||1;
const BLUES=['#e3e8f6','#c3cdee','#93a5e3','#6079d6','#3349c9','#1d2bd8','#10198a'];
const GAP=['#a50f15','#de2d26','#fb6a4a','#fcbba1','#e8e8e8','#c7e9c0','#74c476','#31a354','#006d2c'];
function seq(v,max){if(!v)return '#fbfbfb';const t=Math.log(1+v)/Math.log(1+max);return BLUES[Math.min(BLUES.length-1,Math.floor(t*BLUES.length))];}
function gapOf(id){const a=(D.about[id]||0), f=(D.from[id]||{}).articles||0;
  if(a<3&&!f)return null; if(!f)return -99; const r=Math.log2(((f/sumF)+1e-6)/((a/sumA)+1e-6)); return r;}
function gapLabel(g){if(g===null)return '';if(g===-99)return 'no outlet from here';const k=Math.max(-4,Math.min(4,Math.round(g)));return k<=-2?'heard about far more than from':k===-1?'somewhat under-heard':k===0?'balanced':k===1?'somewhat over-heard':'heard from far more than about';}
function gapColour(g){if(g===null)return '#fbfbfb';if(g===-99)return '#67000d';const k=Math.max(-4,Math.min(4,Math.round(g)));return GAP[k+4];}
const FG=D.figures||null, basis0=new URLSearchParams(location.search).get('b')||'from';
let basis=basis0;
const cnt=id=>basis==='about'?(D.about[id]||0):((D.from[id]||{}).articles||0);
const sumB=()=>basis==='about'?sumA:sumF;
const figSum=k=>FG?Object.values(FG[k]||{}).reduce((a,b)=>a+b,0)||1:1;
const SUMP=figSum('pop'), SUMG=figSum('gdp');
// share of our articles against its share of the world's people (or GDP): log2 of the ratio, 0 = in line
function perOf(id,k){if(!FG||id==='INT')return null;const v=(FG[k]||{})[id];if(!v)return null;
  const n=cnt(id), w=v/(k==='pop'?SUMP:SUMG);
  if(!n)return w>=(k==='pop'?0.002:0.002)?-99:null;
  return Math.log2((n/sumB())/w);}
function perLabel(g,k){if(g===null)return '';if(g===-99)return 'none, though '+(k==='pop'?'many people live there':'a big economy');
  const x=Math.pow(2,g);return x>=1?`${x.toFixed(x>=10?0:1)}× its share of ${k==='pop'?'people':'GDP'}`:`${(1/x).toFixed(1/x>=10?0:1)}× less than its share of ${k==='pop'?'people':'GDP'}`;}
function fill(id){
  if(mode==='pop'||mode==='gdp')return gapColour(perOf(id,mode));
  if(mode==='about'){const max=Math.max(1,...Object.values(D.about));return seq(D.about[id]||0,max);}
  if(mode==='from'){const max=Math.max(1,...Object.values(D.from).map(x=>x.articles));return seq((D.from[id]||{}).articles||0,max);}
  return gapColour(gapOf(id));
}
function project(ring){return ring.map(([x,y])=>[x,y]);}
function shapes(){
  const out=[];
  for(const f of W){let d='';for(const poly of f.p){const xs=poly[0].map(p=>p[0]);const mean=xs.reduce((a,b)=>a+b,0)/xs.length;const sh=mean<-25?360:0;
    for(const r of poly){if(r.every(p=>p[1]<-58))continue;d+='M'+r.map(([x,y])=>((x+sh+25)*2).toFixed(1)+','+((84-y)*2).toFixed(1)).join('L')+'Z';}}
    if(d)out.push([f.id,d]);}
  return out;
}
const SH=shapes();
function draw(){
  const host=document.getElementById('worldmap');
  let svg='<svg viewBox="0 0 720 284" xmlns="http://www.w3.org/2000/svg">';
  for(const [id,d] of SH)svg+=`<path data-id="${id}" d="${d}" fill="${fill(id)}" class="${id===sel?'sel':''}" fill-rule="evenodd"><title>${safeText(tip(id))}</title></path>`;
  host.innerHTML=svg+'</svg>';
  host.querySelectorAll('path').forEach(p=>p.addEventListener('click',()=>{sel=p.dataset.id;draw();panel();}));
  legend();
}
function tip(id){const a=D.about[id]||0,f=D.from[id]||{};
  const per=(mode==='pop'||mode==='gdp')?'; '+(basis==='about'?'talked about ':'news from it ')+perLabel(perOf(id,mode),mode):'';
  return `${nm(id)}: talked about in ${a.toLocaleString()} articles; ${(f.articles||0).toLocaleString()} articles from ${f.outlets||0} outlet${f.outlets==1?'':'s'} based here${per}`;}
function figLines(id){if(!FG)return '';const p=(FG.pop||{})[id],g=(FG.gdp||{})[id];if(!p&&!g)return '';
  const a=D.about[id]||0,f=(D.from[id]||{}).articles||0;
  return `<p class="muted">${p?`${(100*p/SUMP).toFixed(2)}% of the world's people`:''}${p&&g?' · ':''}${g?`${(100*g/SUMG).toFixed(2)}% of world GDP`:''}<br>
  News from it: ${p?`${sig(f/(p/1e6))} articles per million people`:''}${g?` · ${sig(f/(g/1e9))} per $1bn GDP`:''}<br>
  ${p?`From it: ${perLabel(perOf2(id,'pop','from'),'pop')}. About it: ${perLabel(perOf2(id,'pop','about'),'pop')}.`:''}</p>`;}
const sig=v=>!v?'0':v>=100?Math.round(v).toLocaleString():Number(v.toPrecision(2)).toString();
function perOf2(id,k,b){const keep=basis;basis=b;const g=perOf(id,k);basis=keep;return g;}
function legend(){
  const L=document.getElementById('legend');
  document.getElementById('basis').style.display=(mode==='pop'||mode==='gdp')?'':'none';
  if(mode==='pop'||mode==='gdp'){
    if(!FG){L.innerHTML='<span>Population and GDP come from worldmodel. They are read once worldmodel is running (Settings: worldmodel_url), within the hour.</span>';return;}
    const w=mode==='pop'?'people':'GDP';
    L.innerHTML=`<span><i style="background:#67000d"></i>None, though a big share of ${w}</span>`+
    [[-3,`8× less than its share of ${w}`],[-2,''],[-1,'2× less'],[0,'In line'],[1,'2× more'],[2,''],[3,`8× more than its share of ${w}`]].map(([g,t])=>`<span><i style="background:${gapColour(g)}${t?'':';margin-left:-8px'}"></i>${t}</span>`).join('')+
    `<span><i style="background:#f7f7f7;border:1px solid #ccc"></i>No figure</span>`;return;}
  if(mode==='gap'){L.innerHTML=`<span><i style="background:#67000d"></i>Talked about, no outlet from here</span>`+
    [[-3,'Heard about far more than from'],[-2,''],[-1,'Somewhat under-heard'],[0,'Balanced'],[1,'Somewhat over-heard'],[2,''],[3,'Heard from far more than about']].map(([g,t])=>`<span><i style="background:${gapColour(g)}${t?'':';margin-left:-8px'}"></i>${t}</span>`).join('')+
    `<span><i style="background:#f7f7f7;border:1px solid #ccc"></i>Little or nothing</span>`;}
  else L.innerHTML=`<span>${mode==='about'?'Articles naming the country':'Articles from outlets based there'}:</span>`+BLUES.map((c,i)=>`<i style="background:${c};margin:0"></i>`).join('')+'<span>more</span><span><i style="background:#f7f7f7;border:1px solid #ccc"></i>none</span>';
}
function bars(rows,max){return rows.map(([k,n])=>`<div class="bar"><span style="width:130px;overflow:hidden;white-space:nowrap;text-overflow:ellipsis">${safeText(k)}</span><b style="width:${Math.max(2,140*n/max)}px"></b><span class="muted">${n.toLocaleString()}</span></div>`).join('');}
function panel(){
  const P=document.getElementById('cpanel');
  if(!sel){P.innerHTML=summaryHtml();return;}
  const a=D.about[sel]||0,f=D.from[sel]||{};
  const by=D.flows.filter(r=>r[1]===sel).sort((x,y)=>y[2]-x[2]);
  const self=(by.find(r=>r[0]===sel)||[0,0,0])[2];
  const talks=D.flows.filter(r=>r[0]===sel&&r[1]!==sel).sort((x,y)=>y[2]-x[2]).slice(0,10);
  const outs=D.outlets.filter(o=>o.country===sel);
  const qs=new URLSearchParams(location.search);qs.delete('mode');qs.delete('c');
  P.innerHTML=`<h2>${safeText(nm(sel))}</h2>
  <p>Talked about in <b>${a.toLocaleString()}</b> articles${a?` (${(100*a/sumA).toFixed(1)}% of country mentions)`:''}.<br>
  <b>${(f.articles||0).toLocaleString()}</b> articles from <b>${f.outlets||0}</b> outlet${f.outlets==1?'':'s'} based here.<br>
  ${a?`<b>${a?Math.round(100*self/a):0}%</b> of what we read about it comes from its own outlets.`:''}</p>${figLines(sel)}
  <p><a href="/search?country=${sel}">Search articles about it</a> &middot; <a href="/map?${safeText(qs)}&mode=${encodeURIComponent(mode)}">Close</a></p>
  ${by.length?`<h3>Who reports on it (by outlet's country)</h3>${bars(by.slice(0,12).map(r=>[nm(r[0]),r[2]]),by[0][2])}`:''}
  ${talks.length?`<h3>What its outlets talk about</h3>${bars(talks.map(r=>[nm(r[1]),r[2]]),talks[0][2])}`:''}
  <h3>Our outlets based here</h3>${outs.length?outs.map(o=>`<div class="bar"><span>${safeText(o.name)}</span><span class="tag own-${safeText(o.ownership)}">${safeText(o.ownership)}</span><span class="muted">${safeText(o.languages)} &middot; ${o.n.toLocaleString()} articles${o.capped?` &middot; ${o.capped.toLocaleString()} left out by the daily cap`:''}${o.feeds_on?'':' &middot; feeds off'}</span></div>`).join(''):'<p class="muted">None yet. Its view only reaches us through other countries\u2019 outlets.</p>'}`;
}
function summaryHtml(){
  const rows=Object.keys(D.about).filter(id=>id!=='INT').map(id=>({id,a:D.about[id],f:(D.from[id]||{}).articles||0})).sort((x,y)=>y.a-x.a);
  const blind=rows.filter(r=>!r.f).slice(0,15);
  return `<h3>Click a country</h3><p class="muted">to see who reports on it, what its own outlets talk about, and which of our outlets are based there.</p>
  <p><b>${Object.keys(D.from).filter(k=>k!=='INT').length}</b> countries we hear from &middot; <b>${rows.length}</b> countries talked about.</p>
  <h3>Most talked about with no outlet of their own</h3>${blind.length?bars(blind.map(r=>[nm(r.id),r.a]),blind[0].a):'<p class="muted">None yet.</p>'}`;
}
document.querySelectorAll('[data-mode]').forEach(b=>b.addEventListener('click',e=>{e.preventDefault();mode=b.dataset.mode;
  document.querySelectorAll('[data-mode]').forEach(x=>x.classList.toggle('on',x===b));const u=new URL(location);u.searchParams.set('mode',mode);history.replaceState(null,'',u);draw();panel();}));
document.querySelectorAll('[data-mode]').forEach(x=>x.classList.toggle('on',x.dataset.mode===mode));
document.querySelectorAll('[data-b]').forEach(b=>{b.classList.toggle('on',b.dataset.b===basis);b.addEventListener('click',e=>{e.preventDefault();basis=b.dataset.b;
  document.querySelectorAll('[data-b]').forEach(x=>x.classList.toggle('on',x===b));const u=new URL(location);u.searchParams.set('b',basis);history.replaceState(null,'',u);draw();panel();});});
draw();panel();
// tables under the map
const T=Object.keys({...D.about,...D.from,...(FG?FG.pop:{})}).filter(id=>id!=='INT'||D.from[id]).map(id=>({id,a:D.about[id]||0,f:(D.from[id]||{}).articles||0,o:(D.from[id]||{}).outlets||0,g:gapOf(id),
  p:FG?(FG.pop||{})[id]:null,gd:FG?(FG.gdp||{})[id]:null})).sort((x,y)=>(y.a+y.f)-(x.a+x.f)||(y.p||0)-(x.p||0));
const fmt1=v=>v==null?'':v.toFixed(v>=10?0:1);
document.getElementById('ctable').innerHTML='<table><tr><th>Country</th><th class="num">Talked about</th><th class="num">From its outlets</th><th class="num">Outlets</th><th>Coverage</th>'+
  (FG?'<th class="num">People (m)</th><th class="num">From it per m people</th><th class="num">From it per $1bn GDP</th>':'')+'</tr>'+
  T.slice(0,80).map(r=>`<tr><td><a href="#" data-c="${safeText(r.id)}">${safeText(nm(r.id))}</a></td><td class="num">${r.a.toLocaleString()}</td><td class="num">${r.f.toLocaleString()}</td><td class="num">${r.o}</td><td><i style="display:inline-block;width:12px;height:10px;background:${gapColour(r.g)}"></i> ${gapLabel(r.g)}</td>`+
  (FG?`<td class="num">${r.p?fmt1(r.p/1e6):''}</td><td class="num">${r.p?sig(r.f/(r.p/1e6)):''}</td><td class="num">${r.gd?sig(r.f/(r.gd/1e9)):''}</td>`:'')+'</tr>').join('')+'</table>';
document.querySelectorAll('[data-c]').forEach(a=>a.addEventListener('click',e=>{e.preventDefault();sel=a.dataset.c;draw();panel();window.scrollTo({top:0,behavior:'smooth'});}));
"""


@app.get("/map", response_class=HTMLResponse)
def map_page(days: int = 30, lang: str = "", ownership: str = "") -> str:
    e = html.escape
    days = _days(days)
    data = api_coverage(days, lang, ownership)
    langs = sorted({r["language"] for r in source_rows() if r["language"]})
    sel = lambda name, cur, opts: f'<select name="{name}" data-submit>' + "".join(  # noqa: E731
        f'<option value="{e(v)}"{" selected" if v == cur else ""}>{e(t)}</option>' for v, t in opts) + "</select>"
    extra = "".join(f"&{k}={e(v)}" for k, v in (("lang", lang), ("ownership", ownership)) if v)
    body = f"""<div style="display:flex;gap:14px;flex-wrap:wrap;align-items:center">
{ui.range_picker("/map", days, extra)}
<form class="filters" method="get" style="gap:8px"><input type="hidden" name="days" value="{days}">
{sel("lang", lang, [("", "All languages")] + [(l, l) for l in langs])}
{sel("ownership", ownership, [("", "Any owner"), ("independent", "Independent"), ("public", "Public broadcaster"), ("state", "State-controlled"), ("party", "Party or government"), ("unknown", "Unknown")])}
</form>
<div class="filters" style="display:flex;gap:6px"><a class="btn" href="#" data-mode="about">Talked about</a>
<a class="btn" href="#" data-mode="from">News from</a><a class="btn" href="#" data-mode="gap">Coverage gap</a>
<a class="btn" href="#" data-mode="pop">Per person</a><a class="btn" href="#" data-mode="gdp">Per GDP</a></div>
<div class="filters" id="basis" style="display:flex;gap:6px"><span class="muted">compare</span><a class="btn" href="#" data-b="from">News from it</a><a class="btn" href="#" data-b="about">Talked about</a></div></div>
<p class="muted" style="margin:4px 0"><b>Talked about</b>: articles naming the country. <b>News from</b>: articles by outlets based there.
<b>Coverage gap</b>: its share of what we read from it compared with its share of what we read about it. Dark red means it is talked about
but we have no outlet of its own, so its view only reaches us second hand. <b>Per person</b> and <b>Per GDP</b>: its share of our articles
(from it, or about it) against its share of the world's people or GDP; in line is pale grey. {data.get("total", 0):,} articles in this range, wire copies left out.</p>
<div class="mapwrap"><div><div id="worldmap"></div><div id="legend" class="legend"></div><div id="ctable"></div></div>
<div id="cpanel" class="cpanel"></div></div>"""
    script = f"const WORLD={geo.world()};" + MAP_JS
    return ui.page("Map", "/map", body, data=data, script=script, sub="Where our news comes from, and what it talks about")


def _history(con, country: str, per: str) -> dict:
    return {"progress": gdelt.progress(con, config.load_settings().get("gdelt_from", "2015-01-01")),
            "series": gdelt.country_series(con, country, per) if country else None,
            "unusual": gdelt.unusual(con),
            "names": {r["id"][8:]: r["name"] for r in con.execute("SELECT id, name FROM entities WHERE kind='country'")}}


@app.get("/api/history")
def api_history(country: str = "", per: str = "week") -> dict:
    return _ro(_history, country.upper(), "month" if per == "month" else "week") or {}


HISTORY_JS = r"""
const H=DATA, S=H.series, nm=c=>H.names[c]||c;
const P=H.progress;
document.getElementById('prog').innerHTML = P.days_done
  ? `<b>${P.days_done.toLocaleString()}</b> of ${P.days_total.toLocaleString()} days loaded (${Math.round(100*P.days_done/Math.max(1,P.days_total))}%), from ${P.first} to ${P.last}. The rest loads in quiet hours and idle time, newest first.`
  : 'Nothing loaded yet. The history loads in quiet hours (1-6 am) and when the PC is idle, newest days first, about 100 days an hour.';
if(S&&S.periods.length){
  const x=S.periods, f=d=>d.slice(0,7);
  chart('conflict',x,[{name:'Force, conflict',values:S.quads[4],color:'#c4361d'},{name:'Talk, conflict',values:S.quads[3],color:'#e8730c'},
    {name:'Help, deals',values:S.quads[2],color:'#1d7a35'},{name:'Talk, cooperation',values:S.quads[1],color:'#3f7ad6'}],
    {height:260,xfmt:f,note:'Events GDELT found in the news involving this country, by kind. "Force" is fighting, attacks, arrests, sanctions enforced.'});
  chart('violent',x,[{name:'Violence (assault, fight, mass violence)',values:S.violent,color:'#7a0f0f'},{name:'Protests',values:S.protest,color:'#7a3fc4'}],{height:200,xfmt:f});
  chart('arts',x,[{name:'Articles',values:S.articles,color:'#1d2bd8'}],{bars:true,height:160,xfmt:f,note:'How much was written: articles mentioning these events.'});
  chart('tone',x,[{name:'Average tone',values:S.tone,color:'#575a66'}],{height:160,xfmt:f,note:'Below zero is negative coverage.'});
}
const U=H.unusual||[];
document.getElementById('unusual').innerHTML = U.length ? '<table><tr><th>Country</th><th class="num">Force events, last 7 days</th><th class="num">Usual week</th><th class="num">x usual</th><th class="num">All events</th><th class="num">x usual</th></tr>'+
  U.map(r=>`<tr><td><a href="/history?country=${encodeURIComponent(r.country)}">${safeText(nm(r.country))}</a></td><td class="num">${r.force.toLocaleString()}</td><td class="num">${r.force_usual.toLocaleString()}</td><td class="num"><b>${r.force_ratio??''}</b></td><td class="num">${r.events.toLocaleString()}</td><td class="num">${r.ratio??''}</td></tr>`).join('')+'</table>'
  : '<p class="muted">Needs at least 8 weeks of history loaded.</p>';
"""


@app.get("/history", response_class=HTMLResponse)
def history_page(country: str = "", per: str = "week") -> str:
    e = html.escape
    country = country.upper()[:3]
    per = "month" if per == "month" else "week"
    data = api_history(country, per)
    names = data.get("names") or {}
    opts = "".join(f'<option value="{e(k)}"{" selected" if k == country else ""}>{e(v)}</option>'
                   for k, v in sorted(names.items(), key=lambda kv: kv[1]))
    title = f"<h2>{e(names.get(country, country))}</h2>" if country else ""
    body = f"""<form class="filters" method="get" style="gap:8px"><select name="country" data-submit>
<option value="">Pick a country</option>{opts}</select>
<select name="per" data-submit><option value="week"{" selected" if per == "week" else ""}>By week</option>
<option value="month"{" selected" if per == "month" else ""}>By month</option></select></form>
<p class="muted" id="prog"></p>
{title}<div id="conflict"></div><div id="violent"></div><div id="arts"></div><div id="tone"></div>
<h2>Unusual this week</h2><p class="muted">Countries with more "force" events in the last 7 days than their usual week over the past year (GDELT).</p>
<div id="unusual"></div>
<p class="muted" style="font-size:12px">Source: GDELT 1.0 daily event files (gdeltproject.org), counts only. GDELT codes events automatically from news, so single days can be noisy; the long run is what matters.</p>"""
    return ui.page("History", "/history", body, data=data, script=HISTORY_JS, sub="How much news each country made, back to 2015")


# ---------------------------------------------------------------------------------------------- stories (trial)

TRIAL = ('<p class="muted" style="background:#fff7e0;border:1px solid #f0d78c;padding:6px 10px;border-radius:6px">'
         'Trial: grouping is new and still being tuned. Stories are not used in the summary for worldmodel yet. '
         'Non-English articles join stories once they are translated (mostly overnight).</p>')


def _tabs(active: str) -> str:
    tabs = [("/stories", "Stories"), ("/storylines", "Storylines"), ("/entities", "Companies and markets"),
            ("/stories/check", "Check")]
    return '<div class="filters" style="display:flex;gap:6px;margin:10px 0">' + "".join(
        f'<a class="btn{" on" if h == active else ""}" href="{h}">{n}</a>' for h, n in tabs) + "</div>"


def _themes(t: str | None) -> str:
    return "".join(f'<a class="tag theme" href="/stories?theme={html.escape(k)}">{html.escape(themes.NAMES.get(k, k))}</a>'
                   for k in (t or "").split(",") if k)


def _tags(countries: str | None) -> str:
    return "".join(f'<span class="tag">{html.escape(c)}</span>' for c in (countries or "").split(",") if c)


def _moving(r: dict) -> str:
    return ' <span class="tag moving" title="Markets news, or economy news about a company or sector">market-moving</span>' \
        if r.get("market_moving") else ""


def _company_news(rows: list | None) -> str:
    """Company news tags on a story page (what MarketMonitor reads); passing mentions in grey."""
    if not rows:
        return ""
    e = html.escape
    tone = {"positive": "#1a7f37", "negative": "#b42318", "neutral": "#575a66"}
    parts = [f'<span class="tag" style="color:{tone.get(r["tone"], "#575a66")}" title="{e(r["by"])}">{e(r["entity"].split(":", 1)[1])}: '
             f'{e((r["type"] or "").replace("_", " "))}, '
             + (f'{e(r["tone"] or "")} {r["confidence"] or 0:.1f}' if r["by"] == "model" else "tone not checked yet")
             + '</span>'
             for r in rows if r["role"] == "subject"]
    passing = [e(r["entity"].split(":", 1)[1]) for r in rows if r["role"] == "mention"]
    return (f'<p class="muted">Company news: {" ".join(parts) or "none"}'
            f'{" &middot; passing mention of " + ", ".join(passing) if passing else ""}</p>')


def _story_tone(t: dict | None) -> str:
    if not t:
        return ""
    return (f'<p class="muted">Good or bad news: {ui.tone_badge(t["average"])} &middot; {t["good"]} articles good, '
            f'{t["bad"]} bad, {t["neutral"]} neutral (of {t["rated"]} read by the model)</p>')


def _ents(names: str | None) -> str:
    return "".join(f'<span class="tag ent">{html.escape(n)}</span>' for n in (names or "").split("|")[:6] if n)


@app.get("/api/stories")
def api_stories(days: float = 2, min_outlets: int = 2, country: str = "", line: int = 0, q: str = "",
                covered: str = "", sort: str = "score", min_score: float = 0, theme: str = "", entity: str = "",
                moving: bool = False) -> dict:
    return _ro(stories.list_stories, max(0.04, min(days, 90)), max(1, min_outlets), country.upper()[:3], line, q[:100],
               150, covered if covered in stories.COVERED else "", sort if sort in stories.SORTS else "score",
               max(0.0, min(min_score, 100.0)), theme if theme in themes.THEMES else "", entity[:80], moving) or {"rows": []}


@app.get("/stories", response_class=HTMLResponse)
def stories_page(days: float = 2, min_outlets: int = 2, country: str = "", line: int = 0, q: str = "",
                 covered: str = "", sort: str = "score", min_score: float = 0, theme: str = "", entity: str = "",
                 moving: bool = False) -> str:
    e = html.escape
    d = api_stories(days, min_outlets, country, line, q, covered, sort, min_score, theme, entity, moving)
    sel = lambda v, cur: " selected" if v == cur else ""
    form = f"""<form class="filters" method="get">
<select name="days">{"".join(f'<option value="{v}"{sel(v, days)}>{n}</option>' for v, n in [(0.25, "Last 6 hours"), (1, "Last day"), (2, "Last 2 days"), (7, "Last week"), (30, "Last 30 days")])}</select>
<select name="min_outlets">{"".join(f'<option value="{v}"{sel(v, min_outlets)}>{n}</option>' for v, n in [(1, "All stories"), (2, "2+ outlets"), (3, "3+ outlets"), (5, "5+ outlets"), (10, "10+ outlets")])}</select>
<input name="country" value="{e(country)}" placeholder="Country (ISO3)" size="12">
<input name="q" value="{e(q)}" placeholder="Words in the title" size="22">
<select name="theme"><option value="">Any theme</option>{"".join(f'<option value="{k}"{sel(k, theme)}>{n}</option>' for k, n in themes.NAMES.items())}</select>
<select name="covered">{"".join(f'<option value="{v}"{sel(v, covered)}>{n}</option>' for v, n in stories.COVERED_NAMES)}</select>
<select name="min_score">{"".join(f'<option value="{v}"{sel(v, min_score)}>{n}</option>' for v, n in [(0, "Any score"), (20, "Score 20+"), (40, "Score 40+"), (60, "Score 60+")])}</select>
<select name="sort">{"".join(f'<option value="{v}"{sel(v, sort)}>{n}</option>' for v, n in [("score", "Most important first"), ("outlets", "Most outlets first"), ("newest", "Latest first")])}</select>
<label><input type="checkbox" name="moving" value="true"{" checked" if moving else ""}> Market-moving only</label>
{f'<input type="hidden" name="line" value="{line}">' if line else ""}{f'<input type="hidden" name="entity" value="{e(entity)}">' if entity else ""}<button>Show</button> <a href="/stories">Clear</a>{f' <span class="tag ent">{e(entity)}</span>' if entity else ""}</form>"""
    rows = "".join(
        f'<tr><td><a href="/story/{r["id"]}">{e(r["title"])}</a>{_tags(r["countries"])}{_themes(r.get("themes"))}'
        f'{_ents(r.get("entity_names"))}{_moving(r)}'
        f'{(" <span class=muted>&middot; <a href=/storyline/" + str(r["line_id"]) + ">" + e(r["line_title"]) + "</a></span>") if r["line_id"] else ""}</td>'
        f'<td class="n">{ui.score_badge(r["score"])}</td>'
        f'<td>{ui.sides_bar((r["sides"] or {}).get("lean"), ui.LEAN_COLOURS, "Outlets left/centre/right")}<br>'
        f'{ui.sides_bar((r["sides"] or {}).get("est"), ui.EST_COLOURS, "Outlets non-establishment/middle/establishment")}</td>'
        f'<td class="n">{r["outlets"]}</td><td class="n">{r["languages"]}</td><td class="n">{r["articles"]}</td>'
        f'<td class="muted">{e(_ago(r["first_seen"]))}</td><td class="muted">{e(_ago(r["last_seen"]))}</td></tr>' for r in d["rows"])
    tiles = (f'<div class="tiles"><div class="tile"><b>{d.get("all", 0):,}</b>stories in range</div>'
             f'<div class="tile"><b>{d.get("multi", 0):,}</b>covered by 2+ outlets</div>'
             f'<div class="tile"><b>{d.get("wide", 0):,}</b>covered by 5+ outlets</div></div>')
    body = f"""{TRIAL}{_tabs("/stories")}{form}{tiles}
<p><b>{d.get("total", 0):,}</b> stories match{" (first 150 shown)" if d.get("total", 0) > 150 else ""}.</p>
<p class="muted">Score = importance 0-100 (outlets, countries, languages, sides, pace, how long it lasts, Wikipedia).
Who carries it: top bar <span style="color:#1d2bd8">left</span> / grey centre / <span style="color:#c4361d">right</span> outlets,
bottom bar <span style="color:#7a3fc4">non-establishment</span> / grey middle / <span style="color:#0a6b6b">establishment</span>, by each outlet's measured average; pale = not measured yet.</p>
<table><tr><th>Story</th><th class="n">Score</th><th>Who carries it</th><th class="n">Outlets</th><th class="n">Languages</th><th class="n">Articles</th><th>First seen</th><th>Latest</th></tr>
{rows or '<tr><td colspan=8 class="muted">No stories yet. They appear once the embedding model has made vectors (needs Ollama) and the group step has run.</td></tr>'}</table>"""
    return ui.page("Stories", "/stories", body, sub="One event, many outlets (trial)")


def _base(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def _entity_or_404(con, eid: str) -> dict:
    r = con.execute("SELECT id, kind, name, worldmodel_id, tickers, source, rules FROM entities WHERE id=?", (eid,)).fetchone()
    if not r:
        raise HTTPException(404, f"No entity {eid}. Add it to a names file in var\\in (read again within 15 minutes).")
    d = dict(r)
    d["tickers"] = json.loads(d["tickers"]) if d["tickers"] else []
    rules = json.loads(d.pop("rules")) if d.get("rules") else {}
    d["yahoo"] = rules.get("yahoo")
    for k in ("context", "exclude", "related"):
        d[k] = rules.get(k) or []
    d["names"] = {}
    for n in con.execute("SELECT language, name FROM entity_names WHERE entity_id=? ORDER BY language, name", (eid,)):
        d["names"].setdefault(n[0], []).append(n[1])
    return d


@app.get("/api/entities")
def api_entities(kind: str = "", days: float = 7) -> dict:
    """Companies, sectors and other non-country entities, with how many stories and articles named them lately."""
    rows = _ro(entities.listing, kind[:20], max(0.04, min(days, 90))) or []
    return {"entities": rows, "problems": entities.problems(), "retagging": entities.retagging()}


@app.get("/api/entity/by-symbol/{symbol}/stories")
def api_symbol_stories(request: Request, symbol: str, since: str = "", min_outlets: int = 1,
                       limit: int = Query(100, ge=1, le=2000), until: str = "", order: str = "") -> dict:
    """Stories for a Yahoo symbol (^NZ50, NZDUSD=X, GC=F, NVDA), whatever kind of entity it is."""
    if not db.db_path().exists():
        raise HTTPException(503, "No database yet")
    with db.opened(readonly=True) as con:
        eid = entities.by_symbol(con, symbol)
    if not eid:
        raise HTTPException(404, f"No entity for {symbol}. Add it to a names file in var\\in (read again within 15 minutes).")
    return api_entity_stories(request, eid, since, min_outlets, limit, until, order)


@app.get("/api/entity/{eid}")
def api_entity(eid: str) -> dict:
    if not db.db_path().exists():
        raise HTTPException(503, "No database yet")
    with db.opened(readonly=True) as con:
        return _entity_or_404(con, eid)


@app.get("/api/entity/{eid}/stories")
def api_entity_stories(request: Request, eid: str, since: str = "", min_outlets: int = 1,
                       limit: int = Query(100, ge=1, le=2000), until: str = "", order: str = "") -> dict:
    """Stories about one entity, most important first (order=time: oldest first). since / until = ISO date/time, or
    24h / 7d / 1095d (default since 7 days ago). Each story carries company_news (see company.py)."""
    if not db.db_path().exists():
        raise HTTPException(503, "No database yet")
    with db.opened(readonly=True) as con:
        ent = _entity_or_404(con, eid)
        rows = entities.entity_stories(con, eid, since, max(1, min_outlets), limit, _base(request), until,
                                       "time" if order == "time" else "")
    return {"entity": ent, "since": entities.since_value(since), "stories": rows}


@app.get("/api/company-news")
def api_company_news(since: str = "1095d", until: str = "", entity: str = "", type: str = "", tone: str = "",
                     role: str = "subject", limit: int = Query(5000, ge=1, le=50000)) -> dict:
    """Every tagged company story, oldest first, for all companies at once (MarketMonitor's past cases per type).
    Rows outlive trimming; story_id may point at a story that was made again (follow it with /api/story/{id})."""
    if not db.db_path().exists():
        raise HTTPException(503, "No database yet")
    where, args = ["started_at>=?"], [entities.since_value(since, 1095)]
    if until:
        where.append("started_at<?")
        args.append(entities.since_value(until))
    for col, v in (("entity_id", entity), ("type", type), ("role", role if role != "all" else "")):
        if v:
            where.append(f"{col}=?")
            args.append(v[:80])
    if tone == company.NOT_CHECKED:
        where.append("by NOT LIKE 'ollama:%'")
    elif tone:                    # a tone is only ever the model's: keyword guesses are not_checked
        where += ["tone=?", "by LIKE 'ollama:%'"]
        args.append(tone[:20])
    with db.opened(readonly=True) as con:
        rows = []
        for r in con.execute("SELECT story_id, entity_id entity, role, type, tone, confidence, by, title, started_at, why "
                             "FROM company_news WHERE " + " AND ".join(where) + " ORDER BY started_at, id LIMIT ?",
                             (*args, limit)):
            d = dict(r)
            d["tone"], d["confidence"], d["by"] = company.shown(d["by"], d["tone"], d["confidence"])
            rows.append(d)
    return {"since": args[0], "rows": rows}


@app.get("/api/entity/{eid}/articles")
def api_entity_articles(request: Request, eid: str, since: str = "", limit: int = Query(200, ge=1, le=1000)) -> dict:
    """Articles that name one entity, newest first, with outlet, score, left/right and establishment."""
    if not db.db_path().exists():
        raise HTTPException(503, "No database yet")
    with db.opened(readonly=True) as con:
        ent = _entity_or_404(con, eid)
        rows = entities.entity_articles(con, eid, since, limit, _base(request))
    return {"entity": ent, "since": entities.since_value(since), "articles": rows}


@app.get("/entities", response_class=HTMLResponse)
def entities_page(kind: str = "", days: float = 7) -> str:
    e = html.escape
    d = api_entities(kind, days)
    kinds = sorted({r["kind"] for r in d["entities"]})
    sel = lambda v, cur: " selected" if v == cur else ""
    form = (f'<form class="filters" method="get"><select name="kind"><option value="">Every kind</option>'
            + "".join(f'<option value="{e(k)}"{sel(k, kind)}>{e(k)}</option>' for k in kinds)
            + f'</select><select name="days">'
            + "".join(f'<option value="{v}"{sel(v, days)}>{n}</option>' for v, n in [(1, "Last day"), (7, "Last week"), (30, "Last 30 days")])
            + '</select><button>Show</button></form>')
    rows = "".join(
        f'<tr><td><a href="/stories?entity={e(r["id"])}&days={days:g}&min_outlets=1">{e(r["name"])}</a></td><td>{e(r["kind"])}</td>'
        f'<td>{e(", ".join(r["tickers"]) or (r.get("yahoo") or ""))}</td><td class="n">{r["stories"]:,}</td><td class="n">{r["articles"]:,}</td>'
        f'<td class="muted">{e(r["source"] or "")}</td></tr>' for r in d["entities"])
    probs = "".join(f"<li>{e(p)}</li>" for p in d["problems"])
    rt = d.get("retagging")
    body = f"""{_tabs("/entities")}{form}
<p class="muted">Companies, sectors, markets (share indices, currencies, interest rates, commodities, crypto), central
banks and key data that other apps asked Newsdesk to watch, from the name files in var\\in (MarketMonitor writes
marketmonitor.json). Names are matched like country names (case matters); stock tickers count as $NVDA, (NVDA) or
NASDAQ: NVDA, and bare only when 3+ capital letters. Market names can ask for a context word in the same article
(gold beside "ounce" or "futures") and drop matches with an exclude word (medal). A story is about one when 2+ of its
articles (or a quarter) name it; a currency also takes stories about its related central bank or data (shown as "via").</p>
{f'<p class="muted">Tagging the last week of articles again after a names change (from article {rt["next"]:,} to {rt["upto"]:,}).</p>' if rt else ""}
{f'<p><b>Problems reading the name files:</b></p><ul>{probs}</ul>' if probs else ""}
<table><tr><th>Name</th><th>Kind</th><th>Tickers / symbol</th><th class="n">Stories</th><th class="n">Articles</th><th>From</th></tr>
{rows or '<tr><td colspan=6 class="muted">None yet. Another app adds them by writing a names file into var\\in.</td></tr>'}</table>"""
    return ui.page("Companies, sectors and markets", "/stories", body, sub="Named things other apps watch")


@app.get("/api/story/{sid}")
def api_story(sid: int) -> dict:
    d = _ro(stories.story, sid)
    if d is None:
        raise HTTPException(404, "No such story")
    return d


@app.get("/story/{sid}", response_class=HTMLResponse)
def story_page(sid: int, by: str = "region", fix: str = "", fmt: str = Query("", alias="format")) -> HTMLResponse:
    e = html.escape
    d = api_story(sid)
    if "merged_into" in d:
        return RedirectResponse(f"/story/{d['merged_into']}{'?format=md' if fmt == 'md' else ''}", status_code=303)
    if fmt == "md":
        return _md(md.story_page, d)
    st = d["story"]
    ln = _leanings(d["articles"])
    att = _ro(attention.story, sid) or {}
    mark = (d.get("mark") or {}).get("mark")
    marks = "".join(
        f'<button name="mark" value="{v}" class="{"btn on" if mark == v else ""}">{n}</button> '
        for v, n in [("good", "Good: one event"), ("mixed", "Mixed: more than one event"), ("clear", "Clear mark")])
    odd = {r["id"] for r in (_ro(tidyups.check_translations, [a["id"] for a in d["articles"] if a["language"] != "en"]) or [])}
    arts = "".join(
        f'<div class="result"><div class="h"><input type="checkbox" name="a" value="{a["id"]}" form="splitform" title="Tick to split out"> '
        f'<a href="/read/{a["id"]}">{e(a["headline"])}</a>{_orig(a["url"])}'
        f'{"<span class=tag style=color:#b25e00 title=See&nbsp;Translation&nbsp;check>translations differ</span>" if a["id"] in odd else ""}'
        f'{"<span class=tag>copy</span>" if a["wire_of"] else ""}{"<span class=tag>unchecked</span>" if a["unchecked"] else ""}</div>'
        f'<div class="muted">{e(a["outlet"] or "")}<span class="tag own-{e(a["ownership"] or "unknown")}">{e(a["ownership"] or "unknown")}</span>'
        f' &middot; {e(a["language"] or "")} &middot; {e(_ago(a["seen_at"]))}'
        f'{" &middot; closeness " + format(1 - a["distance"], ".2f") if a["distance"] is not None and not a["wire_of"] else ""}'
        f'{_article_lean(ln.get(a["id"]))}</div>'
        f'{("<div class=en>EN: " + e(a["en"]) + "</div>") if a["en"] and a["language"] != "en" else ""}</div>' for a in d["articles"])
    facts = lambda rows: ", ".join(f"{e(str(k))} {v}" for k, v in rows[:12])
    line = f' &middot; storyline <a href="/storyline/{st["line_id"]}">{e(st["line_title"])}</a>' if st.get("line_id") else ""
    ln_ = _q("SELECT watched, pilot FROM storylines WHERE id=?", (st["line_id"],)) if st.get("line_id") else []
    watch = _watch_form(st["line_id"], bool(ln_[0]["watched"]), bool(ln_[0]["pilot"]), ("Watch its storyline", "Its storyline is watched: stop")) if ln_ else ""
    body = f"""{TRIAL}{_tabs("")}<h2>{e(st["title"])} {ui.COPY}</h2>
<p class="muted">{st["articles"]} articles from {st["outlets"]} outlets in {st["languages"]} languages &middot; {e(st["status"])}
&middot; started {e(_ago(st.get("started_at") or st["first_seen"]))}, first seen {e(_ago(st["first_seen"]))}, latest {e(_ago(st["last_seen"]))}{line} {_tags(st["countries"])}{_themes(st.get("themes"))}{_ents(st.get("entity_names"))}{_moving(st)}</p>
{_story_tone(d.get("tone"))}{_figures_moved(sid)}{_company_news(d.get("company_news"))}{_fix_box(sid, fix == "saved")}
<form method="post" action="/story/{sid}/mark" class="filters">Is this one event? {marks}</form>{watch}
{_people_box(sid)}{_score_box(d)}{_sides_box(sid, by)}{_signs_box(sid)}{_events_box(_ro(events.for_story, sid) or {})}{_carriers_box(d)}
<div id="hours"></div>
<p class="muted">Languages: {facts(d["languages"])}<br>Owners: {facts(d["ownership"])}<br>Outlets based in: {facts(d["from"])}</p>
{_attention_box(att)}{_searched_box(sid)}{_outside_box(_ro(websearch.for_story, sid))}<h2>Articles</h2><p class="muted">Newest first{f", the latest {len(d['articles']):,} of {st['articles']:,}" if (st["articles"] or 0) > len(d["articles"]) else ""}.</p><form method="post" action="/story/{sid}/fix" id="splitform" class="filters">
<input type="hidden" name="act" value="split"><button>Split ticked articles out</button></form>{arts}"""
    script = ("const SH=DATA.score_history||[];if(SH.length>1)chart('scorehist',SH.map(r=>r[0]),[{name:'Score',values:SH.map(r=>r[1])}],"
              "{height:120,xfmt:d=>d.slice(5,10)+' '+d.slice(11,13)+'h'});"
              "const H=DATA.hours;if(H.length>1)chart('hours',H.map(r=>r[0]),[{name:'Articles',values:H.map(r=>r[1])}],"
              "{bars:true,height:140,xfmt:d=>d.slice(5,10)+' '+d.slice(11)+'h',note:'Articles by hour (UTC).'});")
    return HTMLResponse(ui.page(st["title"][:60], "/stories", body, data={"hours": d["hours"], "score_history": d.get("score_history") or []}, script=script,
                                sub="One story"))


def _score_box(d: dict) -> str:
    e = html.escape
    sc = d.get("score")
    if not sc:
        return '<p class="muted">Not scored yet (the score step runs every 15 minutes).</p>'
    from newsdesk import score as score_mod
    rows = "".join(f'<tr><td>{e(k)}</td><td class="n">{sc["parts"].get(k, {}).get("points", 0):.1f} / {most}</td>'
                   f'<td class="muted">{e(sc["parts"].get(k, {}).get("why", ""))}</td></tr>' for k, most in score_mod.PARTS)
    return (f'<h2>Importance {ui.score_badge(sc["total"])}</h2><details><summary>How the score is made up</summary>'
            f'<table><tr><th>Part</th><th class="n">Points</th><th>Why</th></tr>{rows}</table></details><div id="scorehist"></div>')


def _numbers(nums: list[dict]) -> str:
    e = html.escape
    out = []
    for n in nums or []:
        v = n.get("value")
        if v is None:
            continue
        v = f"{v:,.0f}" if float(v).is_integer() else f"{v:,.2f}"
        out.append(f'<span class="tag">{e(v)} {e(n.get("unit") or "")} {e(n.get("what") or "")}</span>'.replace("  ", " "))
    return "".join(out)


SIDE_WORD = {"left": "left", "centre": "centre", "right": "right", "unrated": "not measured"}


def _events_box(ev: dict) -> str:
    """What happened (events) and what is claimed, with differing versions side by side."""
    e = html.escape
    evs, topics = ev.get("events") or [], ev.get("topics") or {}
    if not evs and not topics:
        return ('<p class="muted">Events and claims: not read yet. The local model reads stories that 2+ outlets carry, '
                'most important first, when the PC is idle.</p>')
    rows = "".join(
        f'<tr><td class="muted">{e(x["day"] or "")}</td><td><span class="tag">{e(x["kind"] or "")}</span></td>'
        f'<td>{e(x["summary"] or "")}{_numbers(x["numbers"])}'
        f'{("<div class=muted>" + e(", ".join(p for p in [x["place"], x["countries"]] if p)) + "</div>") if x["place"] or x["countries"] else ""}</td>'
        f'<td class="n muted">{len(x["articles"])}</td></tr>' for x in evs)
    disputed = set(ev.get("disputed") or [])

    def version(c: dict) -> str:
        outs = ", ".join(
            f'<a href="/outlet/{e(o["id"])}">{e(o["name"])}</a> <span class="ln {e(SIDE_KEY.get(o["id"], "unrated"))}">'
            f'{e(SIDE_WORD[SIDE_KEY.get(o["id"], "unrated")])}</span>' for o in c["outlet_info"][:8])
        more = f' and {len(c["outlet_info"]) - 8} more' if len(c["outlet_info"]) > 8 else ""
        return (f'<div style="margin:3px 0 6px 12px"><b>{e(c["what"] or "")}</b>'
                f'{(" <span class=muted>says " + e(c["claimed_by"]) + "</span>") if c["claimed_by"] else ""}'
                f'<div class="muted">{outs}{e(more)}</div></div>')

    from newsdesk import score as score_mod
    SIDE_KEY = {o["id"]: score_mod.lean_side(o["lean"]) for vs in topics.values() for c in vs for o in c["outlet_info"]}
    order = sorted(topics, key=lambda t: (t not in disputed, t))
    claims = "".join(
        f'<div style="margin:8px 0"><b>{e(t.capitalize())}</b> '
        f'{"<span class=tag style=color:#c4361d;border-color:#c4361d>versions differ</span>" if t in disputed else ""}'
        f'<span class="tag">{e(topics[t][0]["kind"] or "")}</span>{"".join(version(c) for c in topics[t])}</div>' for t in order)
    return (f'<h2>What happened</h2><table><tr><th>Day</th><th>Kind</th><th>Event</th><th class="n">Articles</th></tr>{rows}</table>'
            + (f'<h2>Claims{" &middot; " + str(len(disputed)) + " where versions differ" if disputed else ""}</h2>'
               f'<p class="muted">Statements that can be checked or disputed, with who says them and which outlets carry each version '
               f'(and their measured side). Pulled by the local model from a spread of the articles; it can miss or misread things.</p>{claims}'
               if topics else ""))


def _carriers_box(d: dict) -> str:
    e = html.escape

    def cols(groups: dict, names: dict, colours: dict) -> str:
        return '<div class="sidecols">' + "".join(
            f'<div><h3 style="color:{colours[k] if k != "unrated" else "#575a66"}">{e(names[k])} ({len(v)})</h3>' + "".join(
                f'<div><a href="/outlet/{e(o["id"] or "")}">{e(o["name"])}</a> <span class="muted">{e(o["country"] or "")}'
                f' &middot; {o["n"]}</span></div>'
                for o in v[:25]) + (f'<div class="muted">and {len(v) - 25} more</div>' if len(v) > 25 else "") + "</div>"
            for k, v in groups.items()) + "</div>"
    bl, be = d.get("by_lean") or {}, d.get("by_est") or {}
    if not any(bl.values()):
        return ""
    return ('<h2>Who carries it</h2><p class="muted">Outlets by their measured average over 90 days '
            '(see Leaning). The number is how many of this story\'s articles each sent.</p>'
            + cols(bl, {"left": "Left", "centre": "Centre", "right": "Right", "unrated": "Not measured yet"}, ui.LEAN_COLOURS)
            + '<div style="height:10px"></div>'
            + cols(be, {"against": "Non-establishment", "middle": "Middle", "official": "Establishment",
                        "unrated": "Not measured yet"}, ui.EST_COLOURS))


@app.post("/story/{sid}/mark")
async def story_mark(sid: int, request: Request) -> RedirectResponse:
    form = parse_qs((await request.body()).decode())
    mark = (form.get("mark") or [""])[0]
    title = ""
    d = _ro(stories.story, sid)
    if d and "story" in d:
        title = d["story"]["title"]
    stories.set_mark(sid, mark, title)
    back = request.headers.get("referer") or f"/story/{sid}"
    ok = back.startswith("http://127.0.0.1") or back.startswith("http://localhost")
    return RedirectResponse(back if ok else f"/story/{sid}", status_code=303)


@app.get("/api/storylines")
def api_storylines(days: int = 30, min_stories: int = 2) -> dict:
    d = _ro(stories.list_storylines, max(7, min(days, 365))) or {"rows": [], "days": []}
    rows = d["rows"]
    d["hidden"] = sum(1 for r in rows if not r["pilot"] and r["stories"] < min_stories)
    d["rows"] = [r for r in rows if r["pilot"] or r["stories"] >= min_stories]
    return d


STORYLINES_JS = r"""
document.querySelectorAll('[data-spark]').forEach(el=>{const i=+el.dataset.spark;el.innerHTML=spark(DATA.rows[i].per_day,DATA.rows[i].pilot?'#c4361d':'#1d2bd8');});
"""


@app.get("/storylines", response_class=HTMLResponse)
def storylines_page(days: int = 30, all: bool = False) -> str:
    e = html.escape
    d = api_storylines(days, 1 if all else 2)
    rows = "".join(
        f'<tr><td><a href="/storyline/{r["id"]}">{e(r["title"])}</a>{" <span class=tag>pilot</span>" if r["pilot"] else ""}{_tags(r["countries"])}</td>'
        f'<td data-spark="{i}"></td><td class="n">{r["stories"]}</td><td class="n">{r["articles"]:,}</td>'
        f'<td class="muted">{e(_ago(r["last_seen"])) if r["last_seen"] else ""}</td></tr>' for i, r in enumerate(d["rows"]))
    body = f"""{TRIAL}{_tabs("/storylines")}{ui.range_picker("/storylines", days)}
<p class="muted">A storyline follows one situation over weeks or months: the five pilots, plus storylines started by stories that 4 or more outlets covered.
{f'{d["hidden"]} with only one story so far are left out (<a href="/storylines?days={days}&all=true">show them</a>).' if d.get("hidden") else ""}</p>
<table><tr><th>Storyline</th><th>Articles a day</th><th class="n">Stories</th><th class="n">Articles</th><th>Latest</th></tr>
{rows or '<tr><td colspan=5 class="muted">None yet.</td></tr>'}</table>"""
    return ui.page("Storylines", "/stories", body, data=d, script=STORYLINES_JS, sub="Situations followed over time (trial)")


@app.get("/api/storyline/{lid}")
def api_storyline(lid: int, days: int = 90) -> dict:
    d = _ro(stories.storyline, lid, max(7, min(days, 730)))
    if d is None:
        raise HTTPException(404, "No such storyline")
    d["sides"] = _ro(slant.storyline_sides, lid, d["days"])
    d["attention"] = _ro(attention.storyline, lid, d["days"])
    return d


STORYLINE_JS = r"""
const L=DATA, f=d=>d.slice(5);
chart('arts',L.days,[{name:'Articles',values:L.articles,color:'#1d2bd8'}],{bars:true,height:170,xfmt:f,note:'Articles a day in this storyline.'});
chart('outs',L.days,[{name:'Outlets',values:L.outlets,color:'#1d7a35'}],{height:140,xfmt:f,note:'How many different outlets wrote about it each day: a sign of how widely it is followed.'});
const C={independent:'#1d7a35',public:'#1d2bd8',state:'#c4361d',party:'#7a0f0f',unknown:'#8a8d99'};
if(L.sides){const S=L.sides.sides;chart('sides',L.days,[{name:'Left',values:S.left,color:'#1d2bd8'},{name:'Centre',values:S.centre,color:'#9aa0ad'},{name:'Right',values:S.right,color:'#c4361d'},{name:'No political angle / not rated',values:S.none,color:'#dcdee6'}],{stacked:true,bars:true,height:170,xfmt:f,note:'Articles a day by lean (the article\'s own score, else its outlet\'s average).'});
 if(L.sides.establishment.some(v=>v!=null))chart('est',L.days,[{name:'Average stance to those in power',values:L.sides.establishment,color:'#7a3fc4'}],{height:140,xfmt:f,note:'-3 against the people in power in the outlet\'s country, +3 repeats the official line.'});}
const A=L.attention||{};const WC=['#1d2bd8','#c4361d','#1d7a35','#7a3fc4','#b25e00'];
if(A.wiki&&Object.keys(A.wiki).length)chart('wiki',L.days,Object.entries(A.wiki).map(([k,v],i)=>({name:k,values:v,color:WC[i%5]})),{height:170,xfmt:f,note:'Attention (extra data): readers a day of these English Wikipedia pages.'});
if(A.telegram&&A.telegram.some(v=>v))chart('tgv',L.days,[{name:'Telegram views',values:A.telegram,color:'#2a9fd6'}],{bars:true,height:140,xfmt:f,note:'Attention (extra data): views of this storyline\'s Telegram posts, by the day they were posted.'});
chart('own',L.days,Object.entries(L.ownership).map(([k,v])=>({name:k,values:v,color:C[k]||'#575a66'})),{height:170,xfmt:f,note:'Who is writing: articles a day by outlet owner.'});
"""


@app.get("/storyline/{lid}", response_class=HTMLResponse)
def storyline_page(lid: int, days: int = 90, by: str = "region", fmt: str = Query("", alias="format")) -> str:
    e = html.escape
    d = api_storyline(lid, days)
    if fmt == "md":
        return _md(md.storyline_page, d)
    l = d["line"]
    rows = "".join(
        f'<tr><td><a href="/story/{s["id"]}">{e(s["title"])}</a>{_tags(s["countries"])}</td><td class="n">{s["outlets"]}</td>'
        f'<td class="n">{s["articles"]}</td><td class="muted">{e((s["first_seen"] or "")[:10])}</td></tr>' for s in d["stories"])
    body = f"""{TRIAL}{_tabs("/storylines")}<h2>{e(l["title"])}{" <span class=tag>pilot</span>" if l["pilot"] else ""} {ui.COPY}</h2>
<p class="muted">{e(l.get("kind") or "")} {_tags(l["countries"])}</p>
{ui.range_picker(f"/storyline/{lid}", days)}
<div id="arts"></div><div id="outs"></div>{_lanes_box(lid, by, days)}<div id="sides"></div><div id="est"></div><div id="own"></div><div id="wiki"></div><div id="tgv"></div>
{_storyline_coming(lid, bool(l["watched"]), bool(l["pilot"]))}{forecast_block(lid)}
{_days_block(lid)}
{_timeline(_ro(events.storyline_timeline, lid, days) or [])}{_outside_box(_ro(websearch.finds, "storyline", lid))}
<h2>Stories</h2><table><tr><th>Story</th><th class="n">Outlets</th><th class="n">Articles</th><th>Started</th></tr>
{rows or '<tr><td colspan=4 class="muted">No stories yet.</td></tr>'}</table>"""
    return ui.page(l["title"][:60], "/stories", body, data=d, script=STORYLINE_JS, sub="One storyline over time")


def _timeline(rows: list[dict]) -> str:
    e = html.escape
    if not rows:
        return '<h2>Timeline</h2><p class="muted">No events read yet for this storyline.</p>'
    items = "".join(
        f'<tr><td class="muted">{e(r["day"] or "")}</td><td><span class="tag">{e(r["kind"] or "")}</span></td>'
        f'<td>{e(r["summary"] or "")}{_numbers(r["numbers"])} <span class="muted">&middot; <a href="/story/{r["story_id"]}">story</a></span></td>'
        f'<td class="n">{ui.score_badge(r["score"])}</td></tr>' for r in rows[-150:])
    return (f'<h2>Timeline</h2><p class="muted">Events pulled from this storyline\'s stories, oldest first.</p>'
            f'<table><tr><th>Day</th><th>Kind</th><th>Event</th><th class="n">Score</th></tr>{items}</table>')


@app.get("/api/read/{aid}")
def api_read(aid: int) -> dict:
    a = _ro(reader.article, aid)
    if not a:
        raise HTTPException(404, "No such article")
    return reader.status(a)


@app.post("/api/read/{aid}/start")
def api_read_start(aid: int) -> dict:
    a = _ro(reader.article, aid)
    if not a:
        raise HTTPException(404, "No such article")
    return {"started": reader.start(a, config.load_settings()), **reader.status(a)}


READ_JS = r"""
const AID=DATA.id;const box=document.getElementById('paras'),note=document.getElementById('rnote');
function esc(t){const d=document.createElement('div');d.textContent=t==null?'':t;return d.innerHTML;}
function draw(d){
 const words={new:'Getting the full text…',fetching:'Fetching the article page…',translating:`Translating… ${d.translated} of ${d.total} paragraphs`,
  waiting:d.error||'Waiting…',failed:'Could not get the full text: '+(d.error||'unknown')+'. The summary above is what we have.',done:d.english?'':`Translated by ${d.by||'the local model'}. Check the original for anything that matters.`};
 note.textContent=words[d.state]||'';
 box.innerHTML=(d.paras||[]).map(p=>d.english?`<p>${esc(p.orig)}</p>`:`<div class="rrow"><p class="orig">${esc(p.orig)}</p><p class="${p.en?'':'muted'}">${p.en?esc(p.en):'…'}</p></div>`).join('');
 return d.state==='done'||d.state==='failed';
}
async function poll(){const r=await fetch('/api/read/'+AID);const d=await r.json();if(!draw(d))setTimeout(poll,2500);}
(async()=>{let d=DATA.status;if(!draw(d)){const r=await fetch('/api/read/'+AID+'/start',{method:'POST'});d=await r.json();draw(d);setTimeout(poll,1500);}})();
"""


@app.get("/read/{aid}", response_class=HTMLResponse)
def read_page(aid: int) -> str:
    e = html.escape
    a = _ro(reader.article, aid)
    if not a:
        raise HTTPException(404, "No such article")
    ln = (_ro(slant.leanings, [aid]) or {}).get(aid)
    english = (a["language"] or "en") == "en"
    head = (f'<h2 style="margin-bottom:2px">{e(a["headline"] or "")}</h2>'
            + ("" if english else f'<h3 style="margin:2px 0 6px;font-weight:600;color:#3c3f4a">'
               f'{e(a["en_h"]) if a["en_h"] else "<span class=muted>English headline waiting</span>"}</h3>'))
    meta = (f'<p class="muted">{e(a["outlet"] or "")}<span class="tag own-{e(a["ownership"] or "unknown")}">{e(a["ownership"] or "")}</span>'
            f' &middot; {e(a["country"] or "")} &middot; {e(a["language"] or "")} &middot; {_when(a)}{_lean_tags(ln)}'
            f'{(" &middot; <a href=/story/" + str(a["story_id"]) + ">its story</a>") if a["story_id"] else ""}'
            f' &middot; <a href="{ui.href(a["url"])}" target="_blank" rel="noopener">original page</a></p>')
    lead = ""
    if a["lead"]:
        lead = (f'<div class="rrow lead"><p class="orig">{e(a["lead"])}</p><p>{e(a["en_l"] or "")}</p></div>' if not english
                else f'<p class="lead"><b>{e(a["lead"])}</b></p>')
    body = f"""{head}{meta}{lead}<p class="note" id="rnote"></p><div id="paras" class="{"" if english else "two"}"></div>"""
    data = {"id": aid, "status": reader.status(a)}
    return ui.page((a["en_h"] or a["headline"] or "Article")[:60], "", body, data=data, script=READ_JS,
                   sub="Read the article, in its own language and in English")


@app.get("/api/events")
def api_events(days: int = 7, kind: str = "", country: str = "") -> list[dict]:
    return _ro(events.latest, max(1, min(days, 365)), kind if kind in events.KINDS else "", country[:3]) or []


@app.get("/events", response_class=HTMLResponse)
def events_page(days: int = 7, kind: str = "", country: str = "") -> str:
    e = html.escape
    rows = api_events(days, kind, country)
    sel = lambda v, cur: " selected" if str(v) == str(cur) else ""  # noqa: E731
    form = f"""<form class="filters" method="get">
<select name="days">{"".join(f'<option value="{v}"{sel(v, days)}>{n}</option>' for v, n in [(1, "Last day"), (3, "Last 3 days"), (7, "Last week"), (30, "Last 30 days")])}</select>
<select name="kind"><option value="">All kinds</option>{"".join(f'<option{sel(k, kind)}>{k}</option>' for k in events.KINDS)}</select>
<input name="country" value="{e(country)}" placeholder="Country (ISO3)" size="14"><button>Show</button> <a href="/events">Clear</a></form>"""
    items = "".join(
        f'<tr><td class="muted">{e(r["day"] or "")}</td><td><span class="tag">{e(r["kind"] or "")}</span></td>'
        f'<td><a href="/story/{r["story_id"]}">{e(r["summary"] or "")}</a>{_numbers(r["numbers"])}'
        f'<div class="muted">{e(", ".join(p for p in [r["place"], r["countries"]] if p))}</div></td>'
        f'<td class="n">{ui.score_badge(r["score"])}</td><td class="n">{r["outlets"]}</td><td class="n">{r["topics"] or ""}</td></tr>'
        for r in rows)
    body = f"""{form}<p class="muted">Who did what, where and when, pulled by the local model from stories that 2+ outlets carry
(most important first, when the PC is idle). Click one for its story, claims and the versions outlets give.</p>
<table><tr><th>Day</th><th>Kind</th><th>Event</th><th class="n">Score</th><th class="n">Outlets</th><th class="n">Claim topics</th></tr>
{items or '<tr><td colspan=6 class="muted">No events read yet.</td></tr>'}</table>"""
    return ui.page("Events", "/events", body, sub="What happened, from the stories")


def _week_body(con, week: str) -> dict | None:
    if week in ("", "now"):
        return report.build(con, report.week_start())
    try:
        report.start_of(week)
    except ValueError:
        return None
    return report.load(con, week)


@app.get("/api/week")
def api_week(week: str = "") -> dict:
    """A week's report: a finished week as it was written up, or this week so far (week empty or "now")."""
    got = _ro_cached(120, _week_body, week[:10]) if week[:10] in ("", "now") else _ro(_week_body, week[:10])
    if got is None:
        raise HTTPException(404, "No report for that week.")
    return got


@app.get("/api/weeks")
def api_weeks() -> list[dict]:
    return _ro(report.weeks) or []


def _week_html(b: dict, past: list[dict]) -> str:
    e = html.escape
    t = b["totals"]
    tiles = "".join(f'<div class="tile"><span class="muted">{e(a)}</span><b>{v:,}</b></div>' for a, v in [
        ("Articles", t["articles"]), ("Outlets", t["outlets"]), ("Languages", t["languages"]),
        ("Stories (2+ outlets)", t["stories"]), ("Storylines that moved", t["storylines"])])

    def chips(cs):
        return "".join(f'<a class="tag" href="/stories?country={e(c)}">{e(c)}</a>' for c in cs[:6])

    def sides(x):
        sd = x.get("sides")
        return f' <span class="muted">left {sd["left"]} · centre {sd["centre"]} · right {sd["right"]}</span>' if sd else ""

    moving = '<span class="tag moving">markets</span>'

    def line_link(x):
        ln = x.get("storyline")
        return f' · storyline <a href="/storyline/{ln["id"]}">{e(ln["title"])}</a>' if ln else ""

    ai = b.get("ai")
    ai_html = ""
    if ai:
        pts = "".join(f"<li>{e(x)}</li>" for x in ai.get("points") or [])
        watch = "".join(f"<li>{e(x)}</li>" for x in ai.get("watch") or [])
        ai_html = (f'<div class="card"><h2>The week in short <span class="tag">AI (local): {e(ai.get("model") or "")}</span></h2>'
                   f'<p>{e(ai["overview"])}</p>{f"<ul>{pts}</ul>" if pts else ""}'
                   f'{f"<p class=muted>To watch:</p><ul>{watch}</ul>" if watch else ""}</div>')
    elif b.get("finished"):
        ai_html = ('<p class="muted">The short write-up from the local model is added when the PC is idle'
                   + (f' ({e(b["ai_failed"])})' if b.get("ai_failed") else "") + '.</p>')
    top = "".join(
        f'<tr><td class="n">{ui.score_badge(x["score"])}</td><td><a href="/story/{x["id"]}">{e(x["title"])}</a>'
        f'{moving if x["market_moving"] else ""}'
        f'{"".join(f"<div class=muted>{e(h)}</div>" for h in x.get("happened") or [])}'
        f'<div class="muted">{x["outlets"]} outlets · {x["languages"]} language{"" if x["languages"] == 1 else "s"} · {x["this_week"]} articles this week{sides(x)}'
        f'{line_link(x)}'
        f' {chips(x["countries"])}</div></td></tr>' for x in b["top"])

    def line_rows(rows, what):
        if not rows:
            return f'<p class="muted">{what}</p>'
        return "<ul>" + "".join(
            f'<li><a href="/storyline/{r["id"]}">{e(r["title"])}</a> <span class="muted">'
            + (f'{r["this_week"]} articles' + (f', {r["last_week"]} the week before' if r.get("last_week") else ", new")
               if "this_week" in r else f'{r["before"]} articles in the 3 weeks before, last {e((r.get("last_seen") or "")[:10])}')
            + (f' · top story: <a href="/story/{r["top_story"]["id"]}">{e(r["top_story"]["title"])}</a>' if r.get("top_story") else "")
            + "</span></li>" for r in rows) + "</ul>"

    themes_html = "".join(f'<tr><td><a href="/stories?theme={e(r["theme"])}">{e(r["name"])}</a></td><td class="n">{r["stories"]}</td>'
                          f'<td><a href="/story/{r["top"]["id"]}">{e(r["top"]["title"])}</a></td></tr>' for r in b["themes"])
    countries_html = "".join(f'<tr><td><a href="/stories?country={e(r["country"])}">{e(r["name"])}</a></td><td class="n">{r["stories"]}</td>'
                             f'<td><a href="/story/{r["top"]["id"]}">{e(r["top"]["title"])}</a></td></tr>' for r in b["countries"])
    ahead = "".join(f'<tr><td class="muted">{e(r["day"])}</td><td><a href="/story/{r["story_id"]}">{e(r["summary"])}</a>'
                    f'<div class="muted">{e(r["title"])}</div></td></tr>' for r in b["ahead"])
    gd = "".join(f'<li>{e(r["country"])}: {r["force"]:,} force events against a usual {r["force_usual"]:,} '
                 f'({r["force_ratio"]} times)</li>' for r in b["gdelt"])
    bs = b.get("both_sides") or {}
    found_html = _found_html(b.get("found"))
    weeks_html = " ".join(f'<a href="/week/{e(w["week"])}">{e(w["from"] or w["week"])}</a>' for w in past[:12])
    state = ("Written up " + e(b["made_at"][:16].replace("T", " ")) + " UTC, kept as made." if b.get("finished")
             else "This week so far, worked out now. It is written up and kept once the week is over.")
    return f"""<h2>Week of {e(b["from"])} to {e(b["to"])} <span class="muted">{e(b["week"])}</span> {ui.COPY}</h2>
<p class="muted">{state} <a href="/week">This week so far</a>{" · Past weeks: " + weeks_html if weeks_html else ""}</p>
<div class="tiles">{tiles}</div>{ai_html}
<h2>Biggest stories</h2><p class="muted">By score, then outlets. {bs.get("left_and_right", 0)} of {bs.get("top", 0)} were carried by both left and right outlets.</p>
<table>{top or '<tr><td class="muted">No stories yet.</td></tr>'}</table>{found_html}
<div class="grid2"><div><h2>Storylines this week</h2>{line_rows(b["storylines"], "No storylines moved.")}</div>
<div><h2>Rising fast, still small</h2>{line_rows(b["rising"], "Nothing grew several times over.")}
<h2>Went quiet</h2>{line_rows(b["quiet"], "No busy storyline went quiet.")}</div></div>
<div class="grid2"><div><h2>By theme</h2>{f'<table><tr><th>Theme</th><th class="n">Stories</th><th>Biggest</th></tr>{themes_html}</table>' if themes_html else '<p class="muted">No stories with a theme this week.</p>'}</div>
<div><h2>By country</h2><table><tr><th>Country</th><th class="n">Stories</th><th>Biggest</th></tr>{countries_html}</table></div></div>
<h2>Coming up</h2><p class="muted">Things the week's news says will happen in the next two weeks (from events the local model pulled out).</p>
<table>{ahead or '<tr><td class="muted">Nothing dated ahead yet.</td></tr>'}</table>
{f'<h2>Stood out in GDELT</h2><p class="muted">Countries with far more use-of-force events than in their usual week.</p><ul>{gd}</ul>' if gd else ""}"""


def _found_html(f: dict | None) -> str:
    """The weekly report's "What we found": each kind's top finds, then the scorecard."""
    if not f:
        return ""
    e = html.escape
    rows = "".join(
        f'<tr><td><a href="{e(k["page"])}"><b>{e(k["name"])}</b></a></td><td>'
        + "".join(f'<div>{_worth_item(k, it, dated=True)}</div>' for it in k["items"]) + f'</td><td class="n">{k["count"]}</td></tr>'
        for k in f.get("kinds") or [])
    c = f.get("card") or {}
    pills = []
    if c.get("big"):
        pills.append(f'Big stories with early signs: {c.get("with_signs", 0)} of {c["big"]}')
    if c.get("settled"):
        pills.append(f'Coming-up items settled: {c.get("happened", 0)} of {c["settled"]} happened')
    if c.get("alerts"):
        pills.append(f'Alerts on watched storylines: {c["alerts"]}')
    if c.get("coming"):
        pills.append(f'Coming up in the next 7 days: {c["coming"]}')
    pill_html = " ".join(f'<span class="tag">{e(x)}</span>' for x in pills)
    return (f'<h2>What we found</h2><p class="muted">The week\'s best finds of the analysis pages (blind spots are about '
            f'{e(f.get("home") or "")} media).</p>'
            + (f'<table><tr><th>Kind</th><th>Top finds</th><th class="n">Found</th></tr>{rows}</table>' if rows
               else '<p class="muted">Nothing stood out this week.</p>')
            + (f'<p>{pill_html}</p>' if pill_html else ""))


@app.get("/week", response_class=HTMLResponse)
@app.get("/week/{week}", response_class=HTMLResponse)
def week_page(week: str = "", fmt: str = Query("", alias="format")) -> str:
    b = api_week(week)
    if fmt == "md":
        return _md(md.week_page, b)
    return ui.page("Week", "/week", _week_html(b, api_weeks()), sub="The week's news, written up")


@app.get("/api/forecasts")
def api_forecasts(storyline: int | None = None) -> dict:
    """The newest chances per storyline, how the method did in its back-test, and how settled forecasts did."""
    return {"method": forecast.METHOD, "storylines": _ro(forecast.latest, storyline) or [],
            "backtest": forecast.backtest_saved(), "record": _ro(forecast.record) or {}}


@app.get("/api/forecasts/settled")
def api_forecasts_settled(since: str = "", limit: int = 2000) -> list[dict]:
    """Every scored forecast made since a day (ISO), newest first, with whether it happened (outcome 1/0)."""
    return _ro(forecast.settled, since[:25], limit) or []


FC_LABEL = {"escalate": "Escalates", "calm": "Calms", "end": "Ends"}


def _fc_cells(f: dict, bt: dict | None) -> str:
    e = html.escape
    out = []
    for h in forecast.HORIZONS:
        for k in forecast.KINDS:
            c = f["chances"].get(f"{k}_{h}")
            if not c:
                out.append('<td class="n muted">–</td>')
                continue
            skill = ((bt or {}).get("results") or {}).get(f"{k}_{h}", {}).get("skill")
            tip = f"Base rate {round(100 * (c.get('base') or 0))}% from {c.get('cases') or 0:,} past cases like this"
            weak = skill is not None and skill <= 0
            out.append(f'<td class="n" title="{e(tip)}">{"<span class=muted>" if weak else ""}{round(100 * c["chance"])}%{"</span>" if weak else ""}</td>')
    return "".join(out)


def _fc_head() -> str:
    return "".join(f'<th class="n">{FC_LABEL[k]} {h} d</th>' for h in forecast.HORIZONS for k in forecast.KINDS)


def forecast_block(lid: int) -> str:
    e = html.escape
    d = api_forecasts(lid)
    if not d["storylines"]:
        return ('<h2>Chances ahead</h2><p class="muted">No forecast yet: it needs two years of GDELT days loaded and '
                'enough events about this storyline\'s countries. See <a href="/forecasts">Forecasts</a>.</p>')
    f = d["storylines"][0]
    cell = f.get("cell") or {}
    return (f'<h2>Chances ahead</h2><p class="muted">From GDELT counts for {e(", ".join(f["countries"]))} as of {e(f.get("as_of") or "")}: '
            f'force is {e(cell.get("level", "?"))} for them and {e(cell.get("trend", "?"))}. How often each followed from the same situation since 2015. '
            f'<a href="/forecasts">How it works and how well it did</a></p>'
            f'<table><tr>{_fc_head()}</tr><tr>{_fc_cells(f, d["backtest"])}</tr></table>')


@app.get("/forecasts", response_class=HTMLResponse)
def forecasts_page() -> str:
    e = html.escape
    d = api_forecasts()
    bt = d["backtest"]
    rows = "".join(
        f'<tr><td><a href="/storyline/{f["id"]}">{e(f["title"])}</a> {_tags(",".join(f["countries"]))}'
        f'<div class="muted">force {e((f.get("cell") or {}).get("level", ""))}, {e((f.get("cell") or {}).get("trend", ""))} · as of {e(f.get("as_of") or "")}</div></td>'
        f'{_fc_cells(f, bt)}</tr>' for f in d["storylines"])
    def bt_rows():
        if not bt:
            return '<p class="muted">Not back-tested yet: it runs once two years of GDELT days are loaded (see History).</p>'
        r = "".join(
            f'<tr><td>{FC_LABEL[x["kind"]]} within {x["horizon"]} days</td><td class="n">{x["cases"]:,}</td>'
            f'<td class="n">{x["brier"] if x["brier"] is not None else "–"}</td><td class="n">{x["brier_base"] if x["brier_base"] is not None else "–"}</td>'
            f'<td class="n">{"–" if x["skill"] is None else f"{x["skill"]:+.0%}"}</td>'
            f'<td class="muted">{e(", ".join(f"said {c["said"]}: {round(100 * c["happened"])}%" for c in x["calibration"] if c["cases"] >= 30))}</td></tr>'
            for x in bt["results"].values())
        return (f'<p class="muted">Every 4 weeks from {e(bt["from"])} to {e(bt["to"])}, for every country with enough events, the chances were worked out '
                f'from what was known on the day and checked against what followed. Brier score: lower is better. Skill: how much better than always '
                f'saying the plain base rate (above 0 helps). Chances whose kind has no skill are shown grey.</p>'
                f'<table><tr><th>Question</th><th class="n">Cases</th><th class="n">Brier</th><th class="n">Base rate Brier</th><th class="n">Skill</th><th>When it said … it happened</th></tr>{r}</table>')
    rec = "".join(f'<tr><td>{e(k)}</td><td class="n">{v["cases"]}</td><td class="n">{v["brier"]}</td><td class="n">{"–" if v["skill"] is None else f"{v["skill"]:+.0%}"}</td></tr>'
                  for k, v in sorted(d["record"].items()))
    body = f"""<h2>Chances ahead for each storyline</h2>
<p class="muted">Will the fighting and force in a storyline's countries go up, down or stop? Method {e(d["method"])}, no AI: the share of
their GDELT events that are force, now against the 90 days before (trend) and against their own past (level). The chance is how often
each outcome followed from the same trend and level, across every country since 2015. <b>Escalates</b>: force share over the next 30 or 90 days
at least {forecast.UP}× the last 30 days. <b>Calms</b>: at most {forecast.DOWN}×. <b>Ends</b>: violent events in the last 30 days of the horizon at most a
third of the last 30 days (asked only where there were {forecast.MIN_VIOLENT_END}+). New chances once a week; each is checked when its time is up.
Hover a chance for its base rate.</p>
<table><tr><th>Storyline</th>{_fc_head()}</tr>{rows or '<tr><td colspan=7 class="muted">No forecasts yet.</td></tr>'}</table>
<h2>How well the method did in the past</h2>{bt_rows()}
<h2>How our own forecasts did</h2>{f'<table><tr><th>Question</th><th class="n">Settled</th><th class="n">Brier</th><th class="n">Skill</th></tr>{rec}</table>' if rec else '<p class="muted">None settled yet: the first are checked 30 days after they were made.</p>'}"""
    return ui.page("Forecasts", "/forecasts", body, sub="Chances ahead, back-tested")


@app.get("/api/updates")
def api_updates(hours: int = 24, country: str = "", limit: int = 100) -> list[dict]:
    """Telegram posts of the last hours, tagged by country and kind. Unchecked: never counted in stories."""
    return _ro(updates.latest, max(1, min(hours, 24 * 14)), country[:3], max(1, min(limit, 500))) or []


@app.get("/updates", response_class=HTMLResponse)
def updates_page(hours: int = 24, country: str = "", kind: str = "") -> str:
    e = html.escape
    rows = [r for r in api_updates(hours, country, 300) if not kind or r["kind"] == kind]
    sel = lambda v, cur: " selected" if str(v) == str(cur) else ""  # noqa: E731
    form = f"""<form class="filters" method="get">
<select name="hours">{"".join(f'<option value="{v}"{sel(v, hours)}>{n}</option>' for v, n in [(6, "Last 6 hours"), (24, "Last day"), (72, "Last 3 days"), (168, "Last week")])}</select>
<select name="kind"><option value="">All kinds</option>{"".join(f'<option{sel(k, kind)}>{k}</option>' for k in updates.KINDS)}</select>
<input name="country" value="{e(country)}" placeholder="Country (ISO3)" size="14"><button>Show</button> <a href="/updates">Clear</a></form>"""
    colour = {"escalation": "#b3261e", "calming": "#1d7a35", "development": "#575a66", "other": "#9a9caa", "waiting": "#9a9caa"}
    items = "".join(
        f'<tr><td class="muted">{e((r["at"] or "")[:16].replace("T", " "))}</td><td>{e(r["channel"] or "")}</td>'
        f'<td><span class="tag" style="color:{colour[r["kind"]]};border-color:{colour[r["kind"]]}">{r["kind"]}</span></td>'
        f'<td><a href="{ui.href(r["url"])}" target="_blank" rel="noreferrer">{e(r["text"])}</a>'
        f'{f"<div class=muted>{e(r["original"])}</div>" if r["original"] else ""}'
        f'</td><td>{_tags(",".join(r["countries"]))}</td></tr>' for r in rows)
    body = f"""{form}<p class="muted">Posts from the public Telegram channels Newsdesk reads, newest first, in English (the original below a
translation), with a kind from their English words. "waiting" = not translated yet (Telegram posts are translated first);
"other" = no war or security words (left out of the Desk and of the war updates worldmodel gets). These are unchecked posts,
marked so wherever they show.</p>
<table><tr><th>When (UTC)</th><th>Channel</th><th>Kind</th><th>Post</th><th>Countries</th></tr>
{items or '<tr><td colspan=5 class="muted">No posts in this time.</td></tr>'}</table>"""
    return ui.page("Fast updates", "/updates", body, sub="Telegram posts, unchecked")


def _days_block(lid: int) -> str:
    e = html.escape
    rows = _ro(snapshots.for_storyline, lid, 365) or []
    if not rows:
        return '<h2>Day by day</h2><p class="muted">Each day is written down once it is over (kept for good, even after old articles are slimmed).</p>'
    turns = [r for r in rows if r["turning_point"]]
    body = "".join(
        f'<tr><td class="muted">{e(r["day"])}{" <span class=tag>turning point</span>" if r["turning_point"] else ""}</td>'
        f'<td class="n">{int(r["size"] or 0)}</td><td class="n">{r["lanes"].get("outlets", 0)}</td><td class="n">{r["lanes"].get("languages", 0)}</td>'
        f'<td class="muted">{e(" · ".join(f"{k} {v}" for k, v in sorted((r["lanes"].get("lean") or {}).items())))}</td>'
        f'<td class="n">{r["new_events"] or ""}</td><td class="n">{"" if r["escalation"] is None else f"{100 * r["escalation"]:.0f}%"}</td>'
        f'<td>{e(r["summary"] or "")}</td></tr>' for r in reversed(rows[-60:]))
    return (f'<h2>Day by day</h2><p class="muted">One row per day, kept for good. Turning points: days at least {snapshots.TURN_TIMES:g} times the usual '
            f'size of the 14 days before ({len(turns)} in this time). Force: share of GDELT events about its countries that are force.</p>'
            f'<table><tr><th>Day</th><th class="n">Articles</th><th class="n">Outlets</th><th class="n">Languages</th><th>Outlets by lean</th>'
            f'<th class="n">New events</th><th class="n">Force</th><th>Biggest story</th></tr>{body}</table>')


@app.get("/api/stories/check")
def api_stories_check(days: int = 14) -> dict:
    s = config.load_settings()
    return _ro(stories.check, s, max(1, min(days, 90))) or {}


CHECK_JS = r"""
const C=DATA, P=C.per_day||[];
if(P.length){chart('recall',P.map(r=>r.day),[
  {name:'Found among our stories (%)',values:P.map(r=>r.items?Math.round(100*(r.found||0)/r.items):0),color:'#1d2bd8'},
  {name:'Found in our top 50 of the day (%)',values:P.map(r=>r.items?Math.round(100*(r.top50||0)/r.items):0),color:'#1d7a35'}],
  {height:200,xfmt:d=>d.slice(5),note:'Share of Wikipedia Current events items for each day that match one of our stories. Target: 90% in the top 50.'});}
"""


@app.get("/stories/check", response_class=HTMLResponse)
def stories_check_page(days: int = 14) -> str:
    e = html.escape
    c = api_stories_check(days)
    pct = lambda a, b: f"{round(100 * a / b)}%" if b else "-"
    marked = c.get("good", 0) + c.get("mixed", 0)
    tiles = (f'<div class="tiles"><div class="tile"><b>{pct(c.get("found_n", 0), c.get("items", 0))}</b>Wikipedia items found</div>'
             f'<div class="tile"><b>{pct(c.get("top50_n", 0), c.get("items", 0))}</b>found in our top 50 of the day</div>'
             f'<div class="tile"><b>{pct(c.get("good", 0), marked)}</b>marked one event ({marked} marked)</div>'
             f'<div class="tile"><b>{c.get("items", 0):,}</b>Wikipedia items, last {days} days</div></div>')
    sample = "".join(
        f'<tr><td><a href="/story/{s["id"]}">{e(s["title"])}</a>{_tags(s["countries"])}</td><td class="n">{s["outlets"]}</td>'
        f'<td><form method="post" action="/story/{s["id"]}/mark" style="display:flex;gap:4px">'
        f'<button name="mark" value="good">Good</button><button name="mark" value="mixed">Mixed</button></form></td></tr>'
        for s in c.get("sample", []))
    miss = "".join(
        f'<tr><td class="muted">{e(m["day"][5:])}</td><td>{e(m["input"][:220])}</td>'
        f'<td>{("<a href=/story/" + str(m["story_id"]) + ">" + e(m["title"] or "") + "</a>") if m["story_id"] else ""}</td>'
        f'<td class="n">{m["sim"]:.2f}</td></tr>' for m in c.get("missed", []))
    hit = "".join(
        f'<tr><td class="muted">{e(m["day"][5:])}</td><td>{e(m["input"][:220])}</td>'
        f'<td><a href="/story/{m["story_id"]}">{e(m["title"] or "")}</a></td><td class="n">{m["rank"]}</td><td class="n">{m["sim"]:.2f}</td></tr>'
        for m in c.get("found", []))
    body = f"""{TRIAL}{_tabs("/stories/check")}{ui.range_picker("/stories/check", days)}{tiles}
<div id="recall"></div>
<h2>Is each story one event?</h2><p class="muted">Ten random stories from the last 3 days that 3+ outlets covered. Your marks give the "one event" number and become test cases.</p>
<table><tr><th>Story</th><th class="n">Outlets</th><th></th></tr>{sample or '<tr><td colspan=3 class="muted">Nothing to mark right now.</td></tr>'}</table>
<h2>Missed: Wikipedia items with no close story</h2><p class="muted">The closest story is shown; closeness under {c.get("match_at", 0.7):.2f} counts as missed.</p>
<table><tr><th>Day</th><th>Wikipedia item</th><th>Closest story</th><th class="n">Closeness</th></tr>{miss or '<tr><td colspan=4 class="muted">None.</td></tr>'}</table>
<details><summary>Found ({c.get("found_n", 0)})</summary><table><tr><th>Day</th><th>Wikipedia item</th><th>Our story</th><th class="n">Rank</th><th class="n">Closeness</th></tr>{hit}</table></details>"""
    return ui.page("Check", "/stories", body, data=c, script=CHECK_JS, sub="How well grouping finds what happened (trial)")


# ---------------------------------------------------------------------------------------------- leaning

def _slant_tags(x: dict | None) -> str:
    if not x:
        return ""
    e = html.escape
    out = ""
    if x.get("lean") is not None:
        out += f' <span class="tag" title="{e(x.get("reasons") or "")}">lean {x["lean"]:+.1f}</span>'
    if x.get("establishment") is not None:
        out += f' <span class="tag" title="{e(x.get("reasons") or "")}">establishment {x["establishment"]:+.1f}</span>'
    if x.get("by") == "fix":
        out += ' <span class="tag">set by hand</span>'
    return out


@app.get("/api/leaning")
def api_leaning(country: str = "") -> dict:
    return {"outlets": _ro(slant.outlets_table, country.upper()[:3]) or []}


LEANING_JS = r"""
const ALL=(DATA.outlets||[]).filter(o=>o.lean!=null&&o.establishment!=null);
const host=document.getElementById('plot'), ctl=document.getElementById('plotctl');
const C={independent:'#1d7a35',public:'#1d2bd8',state:'#c4361d',party:'#7a0f0f',official:'#6b4fa0',unknown:'#8a8d99'};
const NAMES={independent:'Independent',public:'Public broadcaster',state:'State-controlled',party:'Party or government',official:'Official body',unknown:'Unknown'};
const esc=t=>String(t==null?'':t).replace(/[<&"]/g,c=>({'<':'&lt;','&':'&amp;','"':'&quot;'}[c]));
const st={own:new Set(Object.keys(C)),country:'',lang:'',min:10,find:'',scale:'fit',labels:'room',zoom:null};
if(!ALL.length){host.innerHTML='<p class="muted">No outlet has enough rated articles yet (each needs 10 in the last 90 days). Rating runs in idle time and overnight.</p>';}
else{
 const owners=Object.keys(C).filter(k=>ALL.some(o=>(o.ownership||'unknown')===k));
 const countries=[...new Set(ALL.map(o=>o.country).filter(Boolean))].sort();
 const langs=[...new Set(ALL.map(o=>o.languages).filter(Boolean))].sort();
 ctl.innerHTML=`<div class="filters">
 ${owners.map(k=>`<label style="color:${C[k]}"><input type="checkbox" data-own="${k}" checked> ${NAMES[k]} (${ALL.filter(o=>(o.ownership||'unknown')===k).length})</label>`).join(' ')}
 </div><div class="filters">
 <select id="pcountry"><option value="">All countries</option>${countries.map(c=>`<option>${esc(c)}</option>`).join('')}</select>
 <select id="plang"><option value="">All languages</option>${langs.map(c=>`<option>${esc(c)}</option>`).join('')}</select>
 <label>At least <select id="pmin">${[10,25,50,100,250].map(v=>`<option value="${v}">${v}</option>`).join('')}</select> rated articles</label>
 <input id="pfind" placeholder="Find an outlet" size="16">
 <select id="pscale"><option value="fit">Scale: fit to the outlets shown</option><option value="full">Scale: full -3 to +3</option></select>
 <select id="plabels"><option value="room">Labels where there is room</option><option value="all">All labels</option><option value="none">No labels (point at a dot)</option></select>
 <button id="preset" type="button">Reset zoom</button></div>
 <p class="muted" style="margin:2px 0">Drag across the chart to zoom into a crowd; Reset zoom goes back.</p>`;
 ctl.querySelectorAll('[data-own]').forEach(b=>b.addEventListener('change',()=>{b.checked?st.own.add(b.dataset.own):st.own.delete(b.dataset.own);draw();}));
 const on=(id,ev,f)=>document.getElementById(id).addEventListener(ev,f);
 on('pcountry','change',e=>{st.country=e.target.value;st.zoom=null;draw();});
 on('plang','change',e=>{st.lang=e.target.value;st.zoom=null;draw();});
 on('pmin','change',e=>{st.min=+e.target.value;draw();});
 on('pfind','input',e=>{st.find=e.target.value.toLowerCase();draw();});
 on('pscale','change',e=>{st.scale=e.target.value;st.zoom=null;draw();});
 on('plabels','change',e=>{st.labels=e.target.value;draw();});
 on('preset','click',()=>{st.zoom=null;draw();});
 draw();
}
function draw(){
 const O=ALL.filter(o=>st.own.has(o.ownership||'unknown')&&(!st.country||o.country===st.country)&&(!st.lang||o.languages===st.lang)&&(o.rated||0)>=st.min);
 const W=900,H=560,P=56;
 let x0=-3,x1=3,y0=-3,y1=3;
 if(st.zoom){[x0,x1,y0,y1]=st.zoom;}
 else if(st.scale==='fit'&&O.length){
  const xs=O.map(o=>o.lean),ys=O.map(o=>o.establishment),pad=(a,b)=>Math.max(.15,(b-a)*.08);
  x0=Math.min(...xs,0);x1=Math.max(...xs,0);y0=Math.min(...ys,0);y1=Math.max(...ys,0);
  const px=pad(x0,x1),py=pad(y0,y1);x0-=px;x1+=px;y0-=py;y1+=py;}
 const X=v=>P+(v-x0)/(x1-x0)*(W-2*P),Y=v=>H-P-(v-y0)/(y1-y0)*(H-2*P);
 const inView=o=>o.lean>=x0&&o.lean<=x1&&o.establishment>=y0&&o.establishment<=y1;
 let s=`<svg id="lsvg" viewBox="0 0 ${W} ${H}" style="width:100%;max-width:${W}px;font:11px system-ui;user-select:none">`;
 s+=`<rect x="${P}" y="${P}" width="${W-2*P}" height="${H-2*P}" fill="#fafbfd" stroke="#dcdee6"/>`;
 const step=(a,b)=>{const r=b-a;return r>4?1:r>2?.5:r>1?.25:r>.5?.1:.05;};
 const sx=step(x0,x1),sy=step(y0,y1);
 for(let v=Math.ceil(x0/sx)*sx;v<=x1+1e-9;v+=sx){const x=X(v);s+=`<line x1="${x}" x2="${x}" y1="${P}" y2="${H-P}" stroke="${Math.abs(v)<1e-9?'#b3b7c4':'#eceef3'}" ${Math.abs(v)<1e-9?'stroke-dasharray="3 3"':''}/><text x="${x}" y="${H-P+14}" text-anchor="middle" fill="#8a8d99">${(+v.toFixed(2))}</text>`;}
 for(let v=Math.ceil(y0/sy)*sy;v<=y1+1e-9;v+=sy){const y=Y(v);s+=`<line x1="${P}" x2="${W-P}" y1="${y}" y2="${y}" stroke="${Math.abs(v)<1e-9?'#b3b7c4':'#eceef3'}" ${Math.abs(v)<1e-9?'stroke-dasharray="3 3"':''}/><text x="${P-6}" y="${y+4}" text-anchor="end" fill="#8a8d99">${(+v.toFixed(2))}</text>`;}
 s+=`<text x="${P}" y="${H-P+30}" fill="#575a66">&larr; Left</text><text x="${W-P}" y="${H-P+30}" text-anchor="end" fill="#575a66">Right &rarr;</text>`;
 s+=`<text x="${P}" y="${P-8}" fill="#575a66">&uarr; Official line</text><text x="${P}" y="${H-12}" fill="#575a66">&darr; Against those in power</text>`;
 // labels: most-rated first, skip any that would overlap a label or dot already placed
 const shown=O.filter(inView).sort((a,b)=>(b.rated||0)-(a.rated||0));
 const boxes=shown.map(o=>[X(o.lean)-5,Y(o.establishment)-5,X(o.lean)+5,Y(o.establishment)+5]);
 const hit=(b)=>boxes.some(c=>b[0]<c[2]&&b[2]>c[0]&&b[1]<c[3]&&b[3]>c[1]);
 let dots='',labels='',hidden=0;
 shown.forEach(o=>{const x=X(o.lean),y=Y(o.establishment),c=C[o.ownership||'unknown']||'#575a66';
  const match=st.find&&o.name.toLowerCase().includes(st.find);
  const r=match?7:5, dim=st.find&&!match;
  dots+=`<a href="/outlet/${encodeURIComponent(o.id)}"><circle cx="${x}" cy="${y}" r="${r}" fill="${c}" fill-opacity="${dim?.25:.85}" stroke="${match?'#000':'#fff'}" stroke-width="${match?2:1}"><title>${esc(o.name)} (${esc(o.country||'')}, ${esc(o.ownership||'')}): lean ${o.lean>0?'+':''}${o.lean}, establishment ${o.establishment>0?'+':''}${o.establishment}, ${o.rated} rated</title></circle></a>`;
  const name=esc(o.name.slice(0,24)), w=name.length*5.6+4;
  let want=st.labels==='all'||match||(st.labels==='room'&&!dim);
  if(!want)return;
  const right=x+w+8<W-P;const b=right?[x+7,y-7,x+7+w,y+6]:[x-7-w,y-7,x-7,y+6];
  if(st.labels==='room'&&!match&&hit(b)){hidden++;return;}
  boxes.push(b);
  labels+=`<text x="${right?x+8:x-8}" y="${y+4}" text-anchor="${right?'start':'end'}" fill="${match?'#000':'#3c3f4a'}" font-weight="${match?600:400}" pointer-events="none">${name}</text>`;});
 s+=dots+labels+`<rect id="lsel" x="0" y="0" width="0" height="0" fill="#1d2bd8" fill-opacity=".08" stroke="#1d2bd8" stroke-dasharray="3 2" visibility="hidden"/></svg>`;
 const out=O.length-shown.length;
 host.innerHTML=s+`<p class="muted">${shown.length} outlets shown${out?`, ${out} outside the zoomed area`:''}${hidden?`; ${hidden} labels left off where crowded (point at a dot for its name, or zoom in)`:''}.</p>`;
 // drag to zoom
 const svg=document.getElementById('lsvg'),sel=document.getElementById('lsel');
 const pt=ev=>{const r=svg.getBoundingClientRect();return [(ev.clientX-r.left)*W/r.width,(ev.clientY-r.top)*H/r.height];};
 let a=null;
 svg.addEventListener('mousedown',ev=>{if(ev.target.closest('a'))return;a=pt(ev);ev.preventDefault();});
 svg.addEventListener('mousemove',ev=>{if(!a)return;const b=pt(ev);sel.setAttribute('x',Math.min(a[0],b[0]));sel.setAttribute('y',Math.min(a[1],b[1]));
  sel.setAttribute('width',Math.abs(b[0]-a[0]));sel.setAttribute('height',Math.abs(b[1]-a[1]));sel.setAttribute('visibility','visible');});
 window.onmouseup=ev=>{if(!a)return;const b=pt(ev),A=a;a=null;sel.setAttribute('visibility','hidden');
  if(Math.abs(b[0]-A[0])<12||Math.abs(b[1]-A[1])<12)return;
  const ix=px=>x0+(px-P)/(W-2*P)*(x1-x0),iy=py=>y0+(H-P-py)/(H-2*P)*(y1-y0);
  st.zoom=[ix(Math.min(A[0],b[0])),ix(Math.max(A[0],b[0])),iy(Math.max(A[1],b[1])),iy(Math.min(A[1],b[1]))];draw();};
}
"""


@app.get("/leaning", response_class=HTMLResponse)
def leaning_page(country: str = "") -> str:
    e = html.escape
    country = country.upper()[:3]
    d = api_leaning(country)
    num = lambda v, sp=None: "" if v is None else f"{v:+.1f}" + (f" <span class=muted>±{sp:.1f}</span>" if sp is not None else "")
    rows = "".join(
        f'<tr><td><a href="/outlet/{e(o["id"])}">{e(o["name"])}</a><span class="tag own-{e(o["ownership"])}">{e(o["ownership"])}</span>'
        f'{" <span class=tag>set by hand</span>" if o["slant_by"] == "fix" else ""}</td><td>{e(o["country"] or "")}</td>'
        f'<td class="n">{num(o["lean"], o["lean_spread"])}</td><td class="n">{num(o["establishment"], o["establishment_spread"])}</td>'
        f'<td class="n">{o["rated"]:,}</td><td class="n">{o["political"]:,}</td></tr>' for o in d["outlets"] if o["rated"] or o["lean"] is not None)
    waiting = [o for o in d["outlets"] if not o["rated"] and o["lean"] is None]
    later = ", ".join(f'<a href="/outlet/{e(o["id"])}">{e(o["name"])}</a>' for o in waiting)
    body = f"""<form class="filters" method="get"><input name="country" value="{e(country)}" placeholder="Country (ISO3)" size="12">
<button>Show</button> <a href="/leaning">All</a></form>
<p class="muted">Each article with a political angle gets two numbers from the local model: <b>lean</b> (-3 far left .. +3 far right, judged by its own
country's conventions) and <b>establishment</b> (-3 against the people in power in the outlet's country .. +3 repeats the official line).
An outlet's numbers are the average of its last 90 days (±: how much its articles vary). These are a model's reading with its own blind spots:
fix anything that looks wrong on the outlet page, and fixes become test cases. Dot colour: owner.
<a href="/leaning/check">Prompt check</a>: how much each new prompt moves the ratings on one fixed set of articles.</p>
<div id="plotctl"></div><div id="plot"></div>
<table><tr><th>Outlet</th><th>Country</th><th class="n">Lean</th><th class="n">Establishment</th><th class="n">Rated (90 days)</th>
<th class="n">With a political angle</th></tr>{rows or '<tr><td colspan=6 class="muted">Nothing rated yet.</td></tr>'}</table>
<details><summary>{len(waiting)} outlets with nothing rated yet</summary><p class="muted">{later}</p></details>"""
    return ui.page("Leaning", "/leaning", body, data=d, script=LEANING_JS, sub="Left-right and for/against those in power (measured)")


@app.get("/api/mood")
def api_mood(days: int = 30, country: str = "", based: str = "", theme: str = "") -> dict:
    """Good or bad news a day (the model's tone per article), for all news or one country named / outlet country /
    topic, plus the world line to compare with and which countries' news is turning better or worse."""
    days = _days(days)
    country, based, theme = country.upper()[:3], based.upper()[:3], theme if theme in themes.NAMES else ""

    def go(con):
        d = {"filter": mood.trend(con, days, country, based, theme), "countries": mood.countries(con, based=based, theme=theme),
             "since": mood.first_day(con), "days": days, "country": country, "based": based, "theme": theme}
        d["world"] = mood.trend(con, days, "", based, theme) if country else None
        return d
    return _ro(go) or {"filter": {"days": [], "rated": 0}, "countries": [], "since": None, "days": days,
                       "country": country, "based": based, "theme": theme, "world": None}


MOOD_JS = r"""
const F=DATA.filter;
if(F.rated){
 chart('bars',F.days,[{name:'Good news',values:F.good,color:'#1a7f37'},{name:'Neutral',values:F.neutral,color:'#c9ccd6'},
   {name:'Bad news',values:F.bad,color:'#b42318'}],{bars:true,stacked:true,xfmt:d=>d.slice(5)});
 const lines=[{name:(DATA.country?DATA.country:'All news')+': share bad',values:F.bad_share,color:'#b42318'},
   {name:(DATA.country?DATA.country:'All news')+': share good',values:F.good_share,color:'#1a7f37'}];
 if(DATA.world){lines.push({name:'All news: share bad',values:DATA.world.bad_share,color:'#e8a29c',dash:'4 3',width:1.5});
   lines.push({name:'All news: share good',values:DATA.world.good_share,color:'#8fc79a',dash:'4 3',width:1.5});}
 chart('share',F.days,lines,{unit:'%',xfmt:d=>d.slice(5)});
 const av=[{name:(DATA.country||'All news')+': average',values:F.average,color:'#1d2bd8'}];
 if(DATA.world)av.push({name:'All news: average',values:DATA.world.average,color:'#575a66',dash:'4 3',width:1.5});
 chart('avg',F.days,av,{xfmt:d=>d.slice(5),note:'-3 very bad news .. +3 very good news; days with fewer than 5 rated articles left out'});
}
"""


@app.get("/mood", response_class=HTMLResponse)
def mood_page(days: int = 30, country: str = "", based: str = "", theme: str = "") -> str:
    e = html.escape
    d = api_mood(days, country, based, theme)
    sel = lambda v, cur: " selected" if str(v) == str(cur) else ""  # noqa: E731
    form = (f'<form class="filters" method="get"><select name="days">'
            + "".join(f'<option value="{v}"{sel(v, d["days"])}>{n}</option>' for v, n in
                      [(7, "Last 7 days"), (30, "Last 30 days"), (90, "Last 90 days"), (365, "Last year")])
            + f'</select><input name="country" value="{e(d["country"])}" placeholder="About country (ISO3)" size="18">'
            f'<input name="based" value="{e(d["based"])}" placeholder="Outlets based in (ISO3)" size="18">'
            '<select name="theme"><option value="">Every topic</option>'
            + "".join(f'<option value="{k}"{sel(k, d["theme"])}>{e(n)}</option>' for k, n in themes.NAMES.items())
            + '</select><button>Show</button> <a href="/mood">Clear</a></form>')
    rows = "".join(
        f'<tr><td><a href="/mood?country={e(c["country"])}&days={d["days"]}">{e(c["name"])}</a></td>'
        f'<td class="n">{c["articles"]:,}</td><td class="n">{c["good_pct"]}%</td><td class="n">{c["bad_pct"]}%</td>'
        f'<td class="n">{c["average"]:+.2f}</td><td class="n">{"" if c["before"] is None else format(c["before"], "+.2f")}</td>'
        f'<td class="n" style="color:{"#1a7f37" if (c["change"] or 0) > 0 else "#b42318" if (c["change"] or 0) < 0 else "inherit"}">'
        f'{"new" if c["change"] is None else format(c["change"], "+.2f")}</td></tr>' for c in d["countries"][:60])
    since = (f'The model has read articles for this since {e(d["since"])}.' if d["since"]
             else "No articles have been read for this yet: it starts once the model reads new articles with the new coding.")
    body = f"""{form}
<p class="muted">How good or bad the news itself is, from the local model's reading of each article (-3 very bad .. +3 very good;
good = +1 or more, bad = -1 or less). Wire copies count once. {since} A country counts when an article names it.</p>
<section class="card" style="margin:12px 0"><h3>Articles a day: good, neutral and bad{(" about " + e(d["country"])) if d["country"] else ""}</h3><div id="bars"></div></section>
<section class="card" style="margin:12px 0"><h3>Share of good and bad news{" (dashed: all news)" if d["country"] else ""}</h3><div id="share"></div></section>
<section class="card" style="margin:12px 0"><h3>Average tone</h3><div id="avg"></div></section>
<h2>Countries in the news: getting better or worse?</h2>
<p class="muted">Last 7 days against the 30 days before, for countries named in 20+ rated articles this week. Biggest changes first.</p>
<table><tr><th>Country</th><th class="n">Articles, 7 days</th><th class="n">Good</th><th class="n">Bad</th><th class="n">Average now</th>
<th class="n">30 days before</th><th class="n">Change</th></tr>{rows or '<tr><td colspan=7 class="muted">Not enough rated articles yet.</td></tr>'}</table>"""
    return ui.page("Good or bad news", "/mood", body, data=d, script=MOOD_JS, sub="Is the news getting better or worse, and where")


@app.get("/outlet/{oid}", response_class=HTMLResponse)
def outlet_page(oid: str, saved: int = 0) -> str:
    e = html.escape
    rows = _ro(lambda con: con.execute("SELECT * FROM outlets WHERE id=?", (oid,)).fetchone())
    if not rows:
        raise HTTPException(404, "No such outlet")
    o = dict(rows)
    arts = _ro(slant.outlet_articles, oid) or []
    num = lambda v: "-" if v is None else f"{v:+.1f}"
    fix_form = lambda kind, target, label: (
        f'<form method="post" action="/slant/fix" class="filters" style="margin:2px 0"><input type="hidden" name="kind" value="{kind}">'
        f'<input type="hidden" name="id" value="{e(str(target))}"><input type="hidden" name="back" value="/outlet/{e(oid)}">'
        f'{label} lean <input name="lean" size="4" placeholder="-3..3"> establishment <input name="est" size="4" placeholder="-3..3">'
        f' <input name="note" size="24" placeholder="why (optional)"> <button>Set</button></form>')
    items = "".join(
        f'<div class="result"><div class="h"><a href="{ui.href(a["url"])}" target="_blank" rel="noopener">{e(a["headline"])}</a></div>'
        f'<div class="muted">{e(a["language"] or "")} &middot; {e(_ago(a["seen_at"]))} &middot; lean <b>{num(a["lean"])}</b>, establishment '
        f'<b>{num(a["establishment"])}</b>{" (set by hand)" if a["by"] == "fix" else ""} &middot; {e(a["reasons"] or "")}</div>'
        f'{("<div class=en>EN: " + e(a["en"]) + "</div>") if a["en"] and a["language"] != "en" else ""}'
        f'<details><summary style="font-size:12px">Fix this article</summary>{fix_form("article", a["id"], "")}</details></div>' for a in arts)
    note = '<p class="s-ok">Saved. The worker takes it in within a few minutes.</p>' if saved else ""
    body = f"""{note}<h2>{e(o["name"])}</h2>
<p class="muted">{e(o.get("country") or "")} <span class="tag own-{e(o["ownership"])}">{e(o["ownership"])}</span> &middot; lean <b>{num(o["lean"])}</b>
{f'(±{o["lean_spread"]:.1f})' if o.get("lean_spread") is not None else ""}, establishment <b>{num(o["establishment"])}</b>
{f'(±{o["establishment_spread"]:.1f})' if o.get("establishment_spread") is not None else ""} &middot; {"set by hand" if o["slant_by"] == "fix" else "measured"}</p>
<details><summary>Set this outlet's numbers by hand</summary>{fix_form("outlet", oid, "")}
<form method="post" action="/slant/fix" class="filters"><input type="hidden" name="kind" value="outlet"><input type="hidden" name="id" value="{e(oid)}">
<input type="hidden" name="lean" value="clear"><input type="hidden" name="back" value="/outlet/{e(oid)}"><button>Go back to measured</button></form></details>
{_skipped_box(oid)}<h2>Rated articles</h2>{items or '<p class="muted">None rated yet.</p>'}"""
    return ui.page(o["name"], "/leaning", body, sub="One outlet's measured leaning")


def _skipped_box(oid: str) -> str:
    e = html.escape
    rows = _ro(signs.outlet_skipped, oid) or []
    if not rows:
        return ""
    items = "".join(f'<tr><td><a href="/story/{r["story_id"]}">{e(r["title"])}</a></td><td class="n">{r["outlets"]}</td>'
                    f'<td class="n">{r["home_outlets"]}</td><td class="muted">{e(r["first_seen"][:10])}</td></tr>' for r in rows)
    return ('<h2>Big stories this outlet skipped</h2><p class="muted">Last 30 days: stories 15+ outlets from 4+ countries carried, '
            'that 2+ other outlets from its own country carried and this one did not (while it was sending news).</p>'
            f'<table><tr><th>Story</th><th class="n">Outlets</th><th class="n">From its country</th><th>Started</th></tr>{items}</table>')


CHECK_CHOICES = [("", "–"), ("none", "no angle")] + [(str(v), f"{v:+d}") for v in range(-3, 4)]


def _check_select(name: str, cur) -> str:
    want = "none" if cur == "none" else "" if cur is None else str(int(round(cur)))
    return f'<select name="{name}">' + "".join(
        f'<option value="{v}"{" selected" if v == want else ""}>{w}</option>' for v, w in CHECK_CHOICES) + "</select>"


@app.get("/leaning/check", response_class=HTMLResponse)
def slant_check_page(saved: int = 0) -> str:
    from newsdesk import slantcheck
    e = html.escape
    d = slantcheck.report()
    intro = (f'<p class="muted">A fixed set of about {slantcheck.SET_SIZE} articles. The worker rates the same set with every model and '
             'prompt it uses, apart from the live ratings, so each prompt change adds a row, compared with the prompt before it. '
             '"One step" is off by about 1 point; "other side" means the side bars would count it differently '
             '(left / centre / right, or against / middle / establishment). Scoring some articles yourself is optional: '
             'it adds a second table against your own scores.</p>')
    if not d["items"]:
        body = intro + ('<form method="post" action="/leaning/check/pick"><button>Pick the articles</button></form>'
                        '<p class="muted">Picks rated articles from the last 30 days with a spread of outlets, countries, languages and '
                        'ratings, at most 2 per outlet. The set is kept from then on.</p>')
        return ui.page("Prompt check", "/leaning", body, sub="Slant prompts compared on one fixed set of articles")
    scored = len(d["scores"])

    def pct(c, k):
        return f'{c[k]} <span class="muted">({100 * c[k] / c["n"]:.0f}%)</span>' if c["n"] else "–"

    def cells(c):
        return (f'<td class="n">{c["n"]}</td><td class="n">{pct(c, "exact")}</td><td class="n">{pct(c, "one_step")}</td>'
                f'<td class="n">{pct(c, "further")}</td><td class="n">{pct(c, "other_side")}</td><td class="n">{pct(c, "angle_differs")}</td>')
    head = "".join(f'<th class="n">{w}</th>' for w in ("Compared", "Same", "One step", "Further", "Other side", "Angle differs"))

    def tbl(first, rows_html):
        return (f'<table><tr><th rowspan=2>{first}</th><th rowspan=2>Rated</th><th colspan=6>Lean</th>'
                f'<th colspan=6>Stance to power</th></tr><tr>{head}{head}</tr>{rows_html}</table>')
    when = lambda r: e((r["at"] or "")[:16].replace("T", " "))
    vs_before = "".join(f'<tr><td>{e(r["by"])}<br><span class="muted">against {e(r["before"]["by"])}</span></td><td>{when(r)}</td>'
                        f'{cells(r["before"]["lean"])}{cells(r["before"]["est"])}</tr>' for r in d["rows"] if r["before"])
    vs_mine = "".join(f'<tr><td>{e(r["by"])}</td><td>{when(r)}</td>{cells(r["lean"])}{cells(r["est"])}</tr>' for r in d["rows"])
    first = (f'<p class="muted">Rated so far with: {", ".join(e(r["by"]) for r in d["rows"])}.</p>' if d["rows"] else
             '<p class="muted">Not rated yet: the worker rates the set in its next slant step (idle time).</p>')
    table = (tbl("Model and prompt", vs_before) if vs_before else
             first + '<p class="muted">The comparison appears when a second model or prompt has rated the set.</p>')
    if scored and d["rows"]:
        table += "<h2>Against your own scores</h2>" + tbl("Model and prompt", vs_mine)
    model = {}
    if d["rows"]:
        got = slantcheck.runs().get(d["rows"][0]["by"], {}).get("got", {})
        model = {k: v for k, v in got.items()}
    num = lambda v: "no angle" if v is None else f"{v:+.1f}"

    def mine(it, ax):
        sc = d["scores"].get(str(it["id"]))
        return None if sc is None else ("none" if sc[ax] is None else sc[ax])
    items = "".join(
        f'<tr><td><b>{e(it["h"])}</b><br><span class="muted">{e(it["outlet"])} · {e(it["country"])} · {e(it["language"] or "")}'
        f'</span><br><span style="font-size:12.5px">{e(it["l"][:300])}</span></td>'
        f'<td>{_check_select("lean_" + str(it["id"]), mine(it, "lean"))}</td>'
        f'<td>{_check_select("est_" + str(it["id"]), mine(it, "est"))}</td>'
        f'<td class="muted" style="font-size:12px">{"" if str(it["id"]) not in model else "lean " + num(model[str(it["id"])][0]) + "<br>stance " + num(model[str(it["id"])][1])}</td></tr>'
        for it in d["items"])
    note = '<p class="s-ok">Saved.</p>' if saved else ""
    body = f"""{intro}{note}<h2>Each prompt against the one before</h2>{table}
<details{" open" if scored else ""}><summary>Score some articles yourself (optional)</summary><h2>Your scores <span class="muted" style="font-size:14px;font-weight:400">{scored} of {len(d["items"])} scored · set picked {e((d["made_at"] or "")[:10])}</span></h2>
<p class="muted">Lean: -3 far left .. 0 centre or balanced .. +3 far right, by the outlet's own country's conventions. Stance to power: -3 hostile to
the people in power in the outlet's country .. +3 repeats the official line. "No angle": nothing political, or no official line in play.
Score from the headline and summary shown, as the model sees only those. The model's numbers (newest prompt) are on the right; look at them
after you score, not before.</p>
<form method="post" action="/leaning/check"><table><tr><th>Article</th><th>Lean</th><th>Stance</th><th>Model</th></tr>{items}</table>
<p><button>Save scores</button></p></form></details>"""
    return ui.page("Prompt check", "/leaning", body, sub="Slant prompts compared on one fixed set of articles")


@app.post("/leaning/check/pick")
def slant_check_pick() -> RedirectResponse:
    from newsdesk import slantcheck
    with db.opened(readonly=True) as con:
        slantcheck.pick(con)
    return RedirectResponse("/leaning/check", status_code=303)


@app.post("/leaning/check")
async def slant_check_save(request: Request) -> RedirectResponse:
    from newsdesk import slantcheck
    form = {k: v[0] for k, v in parse_qs((await request.body()).decode(), keep_blank_values=True).items()}
    slantcheck.save_scores(form)
    return RedirectResponse("/leaning/check?saved=1", status_code=303)


@app.post("/slant/fix")
async def slant_fix(request: Request) -> RedirectResponse:
    form = {k: v[0] for k, v in parse_qs((await request.body()).decode()).items()}
    kind, target = form.get("kind", "article"), form.get("id", "")
    if not target:
        raise HTTPException(400, "Missing id")
    lean = form.get("lean", "")
    if lean != "clear":
        try:
            [float(x) for x in (lean, form.get("est", "")) if x not in ("", None)]
        except ValueError:
            raise HTTPException(400, "Numbers from -3 to 3")
    slant.add_fix(kind, target, lean, form.get("est", ""), form.get("note", ""))
    back = form.get("back", "/leaning")
    return RedirectResponse((back if back.startswith("/") and not back.startswith("//") else "/leaning") + "?saved=1", status_code=303)


# ---------------------------------------------------------------------------------------------- attention

ATTN_NOTE = ('<p class="muted">Attention is extra data on how much people read and share the news. It is not part of any score: '
             'Wikipedia, Telegram, Hacker News, Bluesky and the most-read lists lean to online and mostly English-speaking audiences.</p>')


def _attention_box(a: dict) -> str:
    e = html.escape
    t = a.get("totals") or {}
    bits = []
    if t.get("telegram_views"):
        bits.append(f'Telegram views <b>{int(t["telegram_views"]):,}</b>')
    if t.get("telegram_reactions"):
        bits.append(f'reactions <b>{int(t["telegram_reactions"]):,}</b>')
    if t.get("hn_posts"):
        bits.append(f'Hacker News <b>{int(t["hn_points"]):,}</b> points, {int(t.get("hn_comments", 0)):,} comments')
    if t.get("bluesky_posts"):
        bits.append(f'Bluesky <b>{int(t["bluesky_posts"]):,}</b> posts, {int(t.get("bluesky_likes", 0)):,} likes, '
                    f'{int(t.get("bluesky_reposts", 0)):,} reposts')
    for m in a.get("lists") or []:
        bits.append(f'#{m["rank"]} most {e(m["list"])} at {e({"nyt": "the NYT", "guardian": "the Guardian"}.get(m["outlet"], m["outlet"]))}')
    wiki = ", ".join(f'{e(w["page"].replace("_", " "))} ({e(w["lang"])}, {w["views"]:,} readers on {e(w["day"][5:])})'
                     for w in a.get("wiki") or [])
    if wiki:
        bits.append("Wikipedia: " + wiki)
    if not bits:
        return ""
    return f'<div class="tile" style="margin:10px 0"><b style="font-size:14px">Attention</b> <span class="muted">(extra data, not in any score)</span><br>{" &middot; ".join(bits)}</div>'


@app.get("/api/attention")
def api_attention() -> dict:
    return _ro(attention.overview) or {}


@app.get("/attention", response_class=HTMLResponse)
def attention_page() -> str:
    e = html.escape
    d = api_attention()
    names = {"en": "English", "es": "Spanish", "fr": "French", "de": "German", "ru": "Russian", "ar": "Arabic", "zh": "Chinese",
             "ja": "Japanese", "pt": "Portuguese", "hi": "Hindi", "fa": "Persian", "tr": "Turkish"}
    story = lambda sid, title: f' &rarr; <a href="/story/{sid}">{e(title or "story")}</a>' if sid else ""
    wiki = "".join(
        f'<div><h3 style="margin:14px 0 4px">{e(names.get(lang, lang))}</h3><table>' + "".join(
            f'<tr><td class="n muted">{r["rank"]}</td><td><a href="https://{e(lang)}.wikipedia.org/wiki/{e(r["page"])}" target="_blank" rel="noopener">'
            f'{e(r["page"].replace("_", " "))}</a>{story(r["story_id"], r["title"])}</td><td class="n">{r["views"]:,}</td></tr>'
            for r in rows[:15]) + "</table></div>" for lang, rows in (d.get("wiki") or {}).items())
    tg = "".join(
        f'<tr><td><a href="{ui.href(r["url"])}" target="_blank" rel="noopener">{e(r["headline"])}</a>{story(r["story_id"], "")}</td>'
        f'<td>{_english_cell(r)}</td>'
        f'<td class="muted">{e(r["outlet"] or "")}</td><td class="n">{int(r["views"]):,}</td></tr>' for r in d.get("telegram") or [])
    lists = "".join(
        f'<tr><td class="muted">{e({"nyt": "NYT", "guardian": "Guardian"}.get(r["outlet"], r["outlet"]))} most {e(r["list"])}</td>'
        f'<td class="n">{r["rank"]}</td><td><a href="{ui.href(r["url"])}" target="_blank" rel="noopener">{e(r["title"] or r["url"])}</a>'
        f'{story(r["story_id"], "our story")}</td></tr>' for r in d.get("lists") or [])
    keys = d.get("keys") or {}
    need = []
    if not keys.get("nyt"):
        need.append("NYT_API_KEY (free at developer.nytimes.com)")
    if not keys.get("guardian"):
        need.append("GUARDIAN_API_KEY (free at open-platform.theguardian.com)")
    keys_note = f'<p class="muted">Add to .env for more lists: {e("; ".join(need))}.</p>' if need else ""
    shared = "".join(
        f'<tr><td><a href="/story/{r["id"]}">{e(r["title"])}</a></td><td class="n">{r["outlets"]}</td>'
        f'<td class="n">{int(r["hn_points"]):,}</td><td class="n">{int(r["hn_comments"]):,}</td>'
        f'<td class="n">{int(r["bsky_posts"]):,}</td><td class="n">{int(r["bsky_likes"]):,}</td></tr>' for r in d.get("shared") or [])
    body = f"""{ATTN_NOTE}
<h2>What Wikipedia readers looked up{(" on " + e(d.get("day"))) if d.get("day") else ""}</h2>
<p class="muted">Each language's most-read pages for the day, linked to one of our stories when the page is close enough in meaning.</p>
<div class="grid4">{wiki or '<p class="muted">Loads once a day (yesterday\'s counts).</p>'}</div>
<h2>Most viewed Telegram posts, last 24 hours</h2><table><tr><th>Post</th><th>In English</th><th>Channel</th><th class="n">Views</th></tr>
{tg or '<tr><td colspan=4 class="muted">None yet.</td></tr>'}</table>
<h2>Outlets' own most-read lists</h2>{keys_note}<table><tr><th>List</th><th class="n">Rank</th><th>Article</th></tr>
{lists or '<tr><td colspan=3 class="muted">None yet.</td></tr>'}</table>
<h2>Most shared stories, last 3 days</h2><p class="muted">Links in stories 5+ outlets covered, looked up on Hacker News and Bluesky.</p>
<table><tr><th>Story</th><th class="n">Outlets</th><th class="n">HN points</th><th class="n">HN comments</th><th class="n">Bluesky posts</th>
<th class="n">Bluesky likes</th></tr>{shared or '<tr><td colspan=6 class="muted">None yet.</td></tr>'}</table>"""
    return ui.page("Attention", "/attention", body, sub="How much people read and share (extra data)")


def main() -> None:

    import uvicorn

    config.load_env()
    with db.opened() as con:  # make sure the file and tables exist before reading
        db.migrate(con)
    lan = app.state.lan = access.lan_open()
    if lan:
        print(f"The API (/api/v1) is open to your network on port {config.API_PORT}, with the token. Switch it off under System > For other apps.")
    uvicorn.run(app, host="0.0.0.0" if lan else "127.0.0.1", port=config.API_PORT, log_level="warning", proxy_headers=False)


if __name__ == "__main__":
    main()


# ------------------------------------------------------------------------------------------- perspectives, early signs, blind spots

@app.get("/api/story/{sid}/sides")
def api_story_sides(sid: int, by: str = "region") -> dict:
    """How each side tells one story: outlets grouped by region, country, owner, left/right or language."""
    return _ro(perspectives.story_sides, sid, by) or {"by": by, "sides": [], "articles": 0}


def _bar3(good, neutral, bad) -> str:
    if good is None:
        return '<div class="muted" style="font-size:12px">not read by the model yet</div>'
    return (f'<div style="display:flex;height:7px;border-radius:3px;overflow:hidden;margin:4px 0">'
            f'<span style="width:{good}%;background:#1a7f37"></span><span style="width:{neutral}%;background:#c9ccd6"></span>'
            f'<span style="width:{bad}%;background:#b42318"></span></div>')


def _sides_box(sid: int, by: str) -> str:
    e = html.escape
    d = api_story_sides(sid, by)
    if len(d["sides"]) < 2:
        return ""
    btns = "".join(f'<a class="btn{" on" if k == d["by"] else ""}" href="/story/{sid}?by={k}#sides">{e(n)}</a> '
                   for k, n in perspectives.BYS.items())

    def col(x: dict) -> str:
        ex = "".join(f'<div style="margin-top:4px">"{e(a["headline"])}" <span class="muted">&middot; {e(a["outlet"])}</span></div>'
                     for a in x["examples"])
        tone = (f'{x["good"]}% good &middot; {x["bad"]}% bad' if x["good"] is not None else "")
        claim = (f'<div><b style="color:#b25e00">{x["claimed"]}%</b> rest on one side\'s claim</div>' if x["claimed"] is not None else "")
        own = (f'<div>Its own words: <b>{e(", ".join(x["words"]))}</b></div>' if x["words"] else "")
        miss = (f'<div class="muted">Doesn\'t say: {e(", ".join(x["missing"]))}</div>' if x["missing"] else "")
        return (f'<div class="card" style="font-size:13px"><div class="top"><b>{e(x["side"])}</b>'
                f'<span>{x["articles"]} articles, {x["outlets"]} outlets</span></div>{_bar3(x["good"], x["neutral"], x["bad"])}'
                f'<div class="muted">{tone}</div>{claim}{own}{miss}{ex}</div>')
    n = len(d["sides"])
    left = f' ({d["left_out"]} articles)' if d.get("left_out") else ""
    return (f'<h2 id="sides">How each side tells it</h2><div class="filters" style="margin:6px 0">Group by {btns}</div>'
            f'<div style="display:grid;gap:10px;grid-template-columns:repeat({n},minmax(0,1fr))">{"".join(col(x) for x in d["sides"])}</div>'
            f'<p class="muted">Bars: good / neutral / bad news by the model\'s reading. "Own words" are words this side\'s headlines use '
            f'far more than the others (English headlines, translated where needed; no model). "Doesn\'t say": words most other '
            f'headlines use that this side never does. Sides with fewer than 3 articles are left out'
            f'{left}.</p>')


def _signs_box(sid: int) -> str:
    e = html.escape
    b = _ro(signs.for_story, sid)
    if not b:
        return ""
    if not b["checked_at"]:
        return (f'<h2>Early signs</h2><p class="muted">This story broke {e(_ago(b["broke_at"]))}. The look-back for earlier signs '
                f'runs within a few hours.</p>')
    if not b["signs"]:
        return (f'<h2>Early signs</h2><p class="muted">Broke {e((b["broke_at"] or "")[:16].replace("T", " "))} UTC. '
                f'Nothing close was found in the {signs.LOOK_DAYS} days before it started.</p>')
    rows = "".join(
        f'<tr><td class="muted">{e(x["at"][:16].replace("T", " "))}</td><td class="n">{x["lead_hours"] / 24:.1f} d</td>'
        f'<td><span class="tag">{e(signs.KINDS.get(x["kind"], x["kind"]))}</span></td>'
        f'<td>{("<a href=/read/" + str(x["article_id"]) + ">" + e(x["what"]) + "</a>") if x["article_id"] else e(x["what"])}'
        f'{(" <span class=muted>&middot; " + e(x["outlet"]) + "</span>") if x["outlet"] else ""}</td>'
        f'<td class="n muted">{"" if x["sim"] is None else format(x["sim"], ".2f")}</td></tr>' for x in b["signs"])
    return (f'<h2>Early signs</h2><p class="muted">Broke {e(b["broke_at"][:16].replace("T", " "))} UTC '
            f'({"10+ outlets within 24 hours" if b["why"] == "outlets" else "storyline turning point"}). Earlier items that name '
            f'the same people, places or groups and are close in meaning, plus GDELT and Wikipedia jumps. '
            f'<a href="/signs">All big stories</a></p><table><tr><th>When</th><th class="n">Ahead</th><th>Source</th><th>What</th>'
            f'<th class="n">Closeness</th></tr>{rows}</table>')


@app.get("/api/storyline/{lid}/lanes")
def api_storyline_lanes(lid: int, by: str = "region", days: int = 30) -> dict:
    """Each side's telling of a storyline day by day: articles, average tone and the day's most distinctive word."""
    return _ro(perspectives.storyline_lanes, lid, days, by) or {"by": by, "days": [], "lanes": []}


def _tone_colour(t, n: int) -> str:
    if not n:
        return "#f1f2f5"
    if t is None:
        return "#e3e5ec"
    if t <= -1:
        return "#b42318" if t <= -2 else "#f0b4ad"
    if t >= 1:
        return "#1a7f37" if t >= 2 else "#b5dcbf"
    return "#e8e9ee"


def _lanes_box(lid: int, by: str, days: int) -> str:
    e = html.escape
    d = api_storyline_lanes(lid, by, min(days, 60))
    if not d["lanes"]:
        return ""
    btns = "".join(f'<a class="btn{" on" if k == d["by"] else ""}" href="/storyline/{lid}?days={days}&by={k}#lanes">{e(n)}</a> '
                   for k, n in perspectives.BYS.items())
    cols = len(d["days"])

    def cell(c: dict, day: str) -> str:
        dark = c["tone"] is not None and abs(c["tone"]) >= 2
        tip = f'{day}: {c["n"]} articles' + (f', average tone {c["tone"]:+.1f}' if c["tone"] is not None else "")
        return (f'<td title="{e(tip)}" style="background:{_tone_colour(c["tone"], c["n"])};color:{"#fff" if dark else "#121318"};'
                f'font-size:10.5px;text-align:center;padding:4px 1px;border:2px solid #fff;overflow:hidden;white-space:nowrap">'
                f'{e(c["word"] or "")}</td>')
    rows = "".join(f'<tr><td style="font-size:12.5px;white-space:nowrap;padding-right:8px"><b>{e(l["side"])}</b> '
                   f'<span class="muted">{l["articles"]}</span></td>{"".join(cell(c, dd) for c, dd in zip(l["days"], d["days"]))}</tr>'
                   for l in d["lanes"])
    return (f'<h2 id="lanes">How each side\'s telling shifted</h2><div class="filters" style="margin:6px 0">Group by {btns}</div>'
            f'<div style="overflow-x:auto"><table style="table-layout:fixed;min-width:{120 + cols * 22}px">'
            f'<tr><th style="width:150px"></th>{"".join(f"<th style=font-size:10px;font-weight:400>{e(x[8:])}</th>" for x in d["days"])}</tr>'
            f'{rows}</table></div><p class="muted">One lane per side, a cell per day (UTC, last {cols} days): colour is the average '
            f'good or bad news (green good, red bad, grey neutral or not read yet, pale nothing that day); the word is that day\'s '
            f'most distinctive word for the side, against everything said in the storyline in these days (days with 3+ articles).</p>')


@app.get("/api/signs")
def api_signs(days: int = 30) -> dict:
    """Big stories that broke, the earlier signs found for each, and which kinds of source come first."""
    return _ro(signs.overview, max(7, min(days, 365))) or {"days": days, "big": 0, "stories": [], "sources": []}


@app.get("/api/blind-spots")
def api_blind_spots(country: str = "NZL", days: int = 30) -> dict:
    """Big stories (15+ outlets from 4+ countries) one country's outlets did not carry, or carried 2+ days late."""
    return _ro(signs.blind_spots, country, max(7, min(days, 180))) or {"country": country, "stories": [], "countries": []}


def _timeline_svg(b: dict) -> str:
    """Signs placed on a line from 30 days before the story started to when it broke."""
    e = html.escape
    broke = datetime.fromisoformat(b["broke_at"])
    start = broke - timedelta(days=signs.LOOK_DAYS + 1)
    span = (broke - start).total_seconds()
    col = {"telegram": "#7a3fc4", "local": "#1d2bd8", "state": "#c4361d", "outlet": "#575a66", "gdelt": "#b25e00",
           "wikipedia": "#0a6b6b"}
    dots = []
    for i, x in enumerate(b["signs"]):
        t = datetime.fromisoformat(x["at"])
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        px = max(0.0, min(1.0, (t - start).total_seconds() / span)) * 92
        dots.append(f'<circle cx="{px:.1f}%" cy="{26 + (i % 3) * 12}" r="5" fill="{col.get(x["kind"], "#575a66")}">'
                    f'<title>{e(x["at"][:10])}: {e(x["what"])}{" (" + e(x["outlet"]) + ")" if x["outlet"] else ""}</title></circle>')
    return (f'<svg width="100%" height="70" style="display:block"><line x1="0" x2="92%" y1="62" y2="62" stroke="#c9ccd6"/>'
            f'<rect x="92%" y="8" width="8%" height="56" fill="#fbe3e0"/><text x="96%" y="40" text-anchor="middle" '
            f'font-size="11" fill="#b42318">broke</text>{"".join(dots)}'
            f'<text x="0" y="76" font-size="10" fill="#575a66"></text></svg>'
            f'<div class="muted" style="display:flex;justify-content:space-between;font-size:11px"><span>{e(start.date().isoformat())}</span>'
            f'<span>{e(broke.date().isoformat())}</span></div>')


@app.get("/signs", response_class=HTMLResponse)
def signs_page(tab: str = "signs", days: int = 30, country: str = "NZL") -> str:
    e = html.escape
    tabs = '<div class="filters" style="display:flex;gap:6px;margin:10px 0">' + "".join(
        f'<a class="btn{" on" if k == tab else ""}" href="/signs?tab={k}">{n}</a>'
        for k, n in [("signs", "Early signs"), ("blind", "Blind spots")]) + "</div>"
    if tab == "blind":
        d = api_blind_spots(country, days)
        opts = "".join(f'<option value="{e(c["country"])}"{" selected" if c["country"] == d["country"] else ""}>'
                       f'{e(c["country"])} ({c["outlets"]} outlets)</option>' for c in d["countries"])
        st = {"none": '<b style="color:#b42318">none</b>', "late": '<b style="color:#b25e00">{n}, after {late} days</b>',
              "on_time": '<b style="color:#1a7f37">{n}, same time</b>'}
        rows = "".join(
            f'<tr><td><a href="/story/{r["story_id"]}">{e(r["title"])}</a>{_tags(r["countries"])}</td><td class="n">{r["outlets"]}</td>'
            f'<td>{st[r["status"]].format(n=r["mine"], late=r["late_days"])}</td><td class="muted">{e(", ".join(r["carried_by"]))}</td></tr>'
            for r in d["stories"][:150])
        bg = d.get("by_region") or {"regions": [], "rows": []}
        heat = "".join(
            f'<tr><td><a href="/signs?tab=blind&country={e(r["country"])}&days={d["days"]}">{e(r["country"])}</a></td>'
            + "".join(f'<td class="n" style="background:rgba(180,35,24,{v / 140:.2f});color:{"#fff" if v > 70 else "inherit"}">{v}%</td>'
                      for v in r["skipped"]) + "</tr>" for r in bg["rows"]) if bg["regions"] else ""

        heads = "".join(f'<th class="n">{e(x)} <span class="muted">({n})</span></th>' for x, n in zip(bg["regions"], bg.get("stories", [])))
        body = f"""{tabs}<form class="filters" method="get"><input type="hidden" name="tab" value="blind">Country's media
<select name="country">{opts or f'<option>{e(d["country"])}</option>'}</select><select name="days">
{"".join(f'<option value="{v}"{" selected" if v == d["days"] else ""}>Last {v} days</option>' for v in (7, 30, 90))}</select><button>Show</button></form>
<p class="muted">Big stories: carried by {d["rules"]["outlets"]}+ outlets from {d["rules"]["countries"]}+ countries. For {e(d["country"])}'s
outlets: <b>{d.get("missed", 0)}</b> not carried at all, <b>{d.get("late", 0)}</b> carried {d["rules"]["late_days"]}+ days after the story started.
Each outlet's page also lists the big stories it skipped.</p>
<table><tr><th>Story</th><th class="n">Outlets worldwide</th><th>{e(d["country"])} outlets</th><th>Who did carry it most</th></tr>
{rows or '<tr><td colspan=4 class="muted">No big stories in these days yet.</td></tr>'}</table>
<h2>Which countries' media skip which regions</h2><p class="muted">Share of big stories about each region (by the countries the story names)
that no outlet based in the country carried. Countries with 3+ outlets sending news; regions with 3+ big stories.</p>
<table><tr><th>Outlets in</th>{heads}</tr>{heat or '<tr><td class="muted">Not enough big stories yet.</td></tr>'}</table>"""
        return ui.page("Blind spots", "/signs", body, data=d, sub="Big stories a country's media skipped or carried late")
    d = api_signs(days)
    r = d.get("rules") or {"outlets": signs.BIG_OUTLETS, "hours": signs.BIG_HOURS, "look_days": signs.LOOK_DAYS,
                           "alarm_days": signs.ALARM_DAYS}

    def story(b: dict) -> str:
        if not b.get("checked_at"):
            return (f'<div class="card"><div class="top"><a href="/story/{b["story_id"]}"><b>{e(b["title"])}</b></a>'
                    f'<span>broke {e(b["broke_at"][:10])} &middot; looking back soon</span></div></div>')
        first = (f'first sign {b["lead_days"]} days before' if b.get("lead_days") is not None else "no earlier signs found")
        lst = "".join(f'<div style="font-size:12.5px"><span class="tag">{e(signs.KINDS.get(x["kind"], x["kind"]))}</span> '
                      f'<span class="muted">{e(x["at"][:10])}</span> {e(x["what"])}'
                      f'{(" <span class=muted>&middot; " + e(x["outlet"]) + "</span>") if x["outlet"] else ""}</div>' for x in b["signs"][:6])
        return (f'<div class="card"><div class="top"><a href="/story/{b["story_id"]}"><b>{e(b["title"])}</b></a>'
                f'<span>broke {e(b["broke_at"][:10])} &middot; {b["outlets"]} outlets &middot; {first}</span></div>'
                f'{_timeline_svg(b) if b["signs"] else ""}{lst}</div>')
    src = "".join(
        f'<tr><td>{e(x["name"])}</td><td class="n">{x["signalled"]} of {x["stories"]}</td>'
        f'<td class="n">{"" if x["median_days"] is None else x["median_days"]}</td>'
        f'<td class="n">{"" if not x["jumps"] else str(round(100 * x["false_alarms"] / x["jumps"])) + "%"}'
        f'{"" if not x["jumps"] else " <span class=muted>of " + str(x["jumps"]) + "</span>"}</td></tr>' for x in d.get("sources", []))
    stat = lambda label, v: f'<div class="card"><div class="muted" style="font-size:12.5px">{label}</div><b style="font-size:22px">{v}</b></div>'  # noqa: E731
    body = f"""{tabs}{ui.range_picker("/signs", d["days"])}
<p class="muted">For each story that suddenly got big ({r["outlets"]}+ outlets within {r["hours"]} hours, or the biggest story on a storyline's
turning-point day), Newsdesk looks back {r["look_days"]} days before its first article for faint earlier signs: articles naming the same
people, places or groups that are close in meaning, GDELT conflict events far above usual for its countries, and jumps in readers of the
storyline's Wikipedia pages. No model is used.</p>
<div class="cards3" style="grid-template-columns:repeat(3,minmax(0,1fr))">{stat(f"Big stories, last {d['days']} days", d["big"])}
{stat("Had signs 2+ days before", f'{d.get("with_signs", 0)}' + (f' ({d["share"]}%)' if d.get("share") is not None else ""))}
{stat("Median lead when there were signs", f'{d["median_lead"]} days' if d.get("median_lead") is not None else "–")}</div>
{f'<p class="muted">{d["waiting"]} still to be looked back at.</p>' if d.get("waiting") else ""}
<h2>Which sources come first</h2><table><tr><th>Source</th><th class="n">Big stories it signalled a day+ ahead</th>
<th class="n">Median days ahead</th><th class="n">False alarms</th></tr>{src or '<tr><td colspan=4 class="muted">Worked out after the first look-back.</td></tr>'}</table>
<p class="muted">Last {signs.TABLE_DAYS} days. False alarms: days when that kind of source suddenly said far more than usual about a country
({signs.JUMP_TIMES:.0f}x its usual day, GDELT {signs.GDELT_TIMES:.0f}x) and no big story about that country broke within {r["alarm_days"]} days,
so a source that shouts every day does not look clever. Wikipedia jumps are per storyline and have no false-alarm count.</p>
<h2>Big stories</h2><div style="display:flex;flex-direction:column;gap:10px">{"".join(story(b) for b in d["stories"]) or '<p class="muted">None yet.</p>'}</div>"""
    return ui.page("Early signs", "/signs", body, data={"days": d["days"]}, sub="Could we have seen it coming?")


# ------------------------------------------------------------------------------------------- people and organisations

KIND_NAME = {"person": "Person", "org": "Organisation", "place": "Place", "thing": "Named thing"}
KIND_COLOUR = {"person": "#1f5fa8", "org": "#7048a8", "place": "#1d7a35", "thing": "#b25e00"}


def _dot_map(points: list[dict], width: int = 760, height: int = 380) -> str:
    """A plain world map (country outlines) with a dot per place, sized by its articles: points [{lat, lon, n, name, href}]."""
    import json as _json
    e = html.escape
    sx, sy = width / 360, height / 180
    xy = lambda lon, lat: (f"{(lon + 180) * sx:.1f}", f"{(90 - lat) * sy:.1f}")  # noqa: E731
    paths = []
    for c in _json.loads(geo.world()):
        for poly in c["p"]:
            for ring in poly:
                if len(ring) > 2:
                    paths.append("M" + "L".join(",".join(xy(lon, lat)) for lon, lat in ring) + "Z")
    top = max([p.get("n") or 0 for p in points] + [1])
    dots = "".join(
        f'<a href="{e(p["href"])}"><circle cx="{xy(p["lon"], p["lat"])[0]}" cy="{xy(p["lon"], p["lat"])[1]}" '
        f'r="{3 + 9 * ((p.get("n") or 0) / top) ** 0.5:.1f}" fill="#1d7a35" fill-opacity="0.75" stroke="#fff" stroke-width="0.8">'
        f'<title>{e(p["name"])}: {p.get("n") or 0} articles</title></circle></a>'
        for p in sorted(points, key=lambda p: -(p.get("n") or 0)) if p.get("lat") is not None)
    return (f'<svg viewBox="0 0 {width} {height}" style="width:100%;max-width:{width}px;background:#f4f6f8;border-radius:6px">'
            f'<path d="{" ".join(paths)}" fill="#dfe3e8" stroke="#fff" stroke-width="0.4"/>{dots}</svg>')


def _people_box(sid: int) -> str:
    e = html.escape
    rows = _ro(learn.in_story, sid) or []
    if not rows:
        return ""
    items = " &middot; ".join(f'<a href="/who/{e(r["entity_id"])}">{e(r["name"])}</a>'
                              + (f' <span class="muted">({e(r["description"])})</span>' if r.get("description") else "") for r in rows)
    return f'<p><b>People, organisations and places in this story:</b> {items}</p>'


def _vs_usual(r: dict) -> str:
    if r["new"]:
        return "new"
    return f'{r["times"]:g}×' if r["times"] else ""


@app.get("/api/people")
def api_people(kind: str = "", country: str = "", days: int = 7) -> dict:
    """People, organisations, places and named things learned from the news, with articles in the last `days` against their usual."""
    days = max(1, min(90, days))
    return {"days": days, "rows": _ro(learn.listing, kind[:10], country[:3], days) or []}


@app.get("/api/who/{eid}")
def api_who(eid: str) -> dict:
    d = _ro(learn.profile, eid[:120])
    if not d:
        raise HTTPException(404, "No such person or organisation.")
    return d


@app.get("/people", response_class=HTMLResponse)
def people_page(kind: str = "", country: str = "", days: int = 7, new: int = 0) -> str:
    e = html.escape
    d = api_people(kind, country, days)
    rows = [r for r in d["rows"] if r["new"]] if new else [r for r in d["rows"] if r["now_n"]]
    sel = lambda v, cur: " selected" if str(v) == str(cur) else ""
    form = (f'<form class="filters" method="get"><select name="kind"><option value="">Everything</option>'
            + "".join(f'<option value="{k}"{sel(k, kind)}>{n}</option>' for k, n in KIND_NAME.items())
            + f'</select><input name="country" size="5" placeholder="ISO3" value="{e(country)}"><select name="days">'
            + "".join(f'<option value="{v}"{sel(v, days)}>{n}</option>' for v, n in [(1, "Last day"), (7, "Last week"), (30, "Last 30 days")])
            + f'</select><label><input type="checkbox" name="new" value="1"{" checked" if new else ""}> only new</label><button>Show</button></form>')
    body_rows = "".join(
        f'<tr><td><a href="/who/{e(r["entity_id"])}">{e(r["name"])}</a></td><td style="color:{KIND_COLOUR.get(r["kind"], "inherit")}">{e(KIND_NAME.get(r["kind"], r["kind"]))}</td>'
        f'<td>{e(r["who"] or "")}</td><td>{e(r["countries"] or "")}</td><td class="n">{r["now_n"]:,}</td>'
        f'<td class="n">{_vs_usual(r)}</td>'
        f'<td>{"Wikidata" if r["status"] != "unmatched" else "<span style=color:#b7791f>not matched</span>"}</td></tr>'
        for r in rows[:300])
    places = [{"lat": r["lat"], "lon": r["lon"], "n": r["now_n"], "name": r["name"], "href": f'/who/{r["entity_id"]}'}
              for r in rows if r["kind"] == "place" and r.get("lat") is not None and kind in ("", "place")]
    pmap = (f'<h2>Places in the news</h2>{_dot_map(places)}<p class="muted">Each dot is a place named in the stories, '
            f'bigger with more articles in this range. Click one for its page.</p>' if places else "")
    body = f"""{form}<p class="muted">Names the events step pulled out of the stories (who acted, who was acted on, who said
what, where), matched once a week to one person, organisation, place or named thing (a law, treaty, operation, storm or
weapon) on Wikidata. A name Wikidata does not know is kept once 5 or more outlets used it over 2+ weeks. Click one for its
page; a wrong match can be fixed there.</p>{pmap}
<table><tr><th>Name</th><th>Kind</th><th>Who</th><th>Country</th><th class="n">Articles</th><th class="n">Against usual</th><th>Match</th></tr>
{body_rows or '<tr><td colspan=7 class="muted">Nobody learned yet. The first names are matched a day or so after the events step has read stories.</td></tr>'}</table>"""
    return ui.page("People, organisations and places", "/people", body, sub="Learned from the news")


@app.get("/who/{eid}", response_class=HTMLResponse)
def who_page(eid: str, fix: str = "") -> str:
    e = html.escape
    d = api_who(eid)

    def go(con):
        since = (datetime.now(timezone.utc) - timedelta(days=60)).date()
        per = {r[0]: r[1] for r in con.execute(
            "SELECT substr(a.seen_at,1,10) d, COUNT(*) FROM mentions m JOIN articles a ON a.id=m.article_id "
            "WHERE m.entity_id=? AND a.seen_at>=? GROUP BY d", (d["entity_id"], since.isoformat()))}
        days = [(since + timedelta(days=k)).isoformat() for k in range(61)]
        tot = con.execute("SELECT COUNT(DISTINCT a.id), COUNT(DISTINCT s.outlet_id), COUNT(DISTINCT a.language) FROM mentions m "
                          "JOIN articles a ON a.id=m.article_id JOIN sources s ON s.id=a.source_id WHERE m.entity_id=?",
                          (d["entity_id"],)).fetchone()
        top = entities.entity_stories(con, d["entity_id"], "60d", 1, 8, "")
        q = ",".join("?" * len(d["norms"])) or "''"
        said = [dict(r) for r in con.execute(
            f"SELECT DISTINCT c.what, c.topic, c.story_id, c.outlets, c.first_said FROM claims c JOIN names_seen n ON n.story_id=c.story_id "
            f"WHERE n.norm IN ({q}) AND c.claimed_by LIKE ? ORDER BY c.first_said DESC LIMIT 6",
            (*d["norms"], f"%{d['name'].split()[-1]}%"))]
        ahead = [dict(r) for r in con.execute(
            "SELECT day, what, kind, story_id FROM upcoming WHERE status='open' AND by_who LIKE ? AND day>=date('now') "
            "ORDER BY day LIMIT 5", (f"%{d['name'].split()[-1]}%",))]
        withs = [dict(r) for r in con.execute(
            "SELECT e.id, e.name, COUNT(*) n FROM mentions m1 JOIN mentions m2 ON m2.article_id=m1.article_id "
            "JOIN entities e ON e.id=m2.entity_id JOIN articles a ON a.id=m1.article_id "
            "WHERE m1.entity_id=? AND m2.entity_id<>m1.entity_id AND a.seen_at>=? GROUP BY e.id ORDER BY n DESC LIMIT 8",
            (d["entity_id"], since.isoformat()))]
        lean = {r[0]: r[1] for r in con.execute(
            "SELECT CASE WHEN o.lean<=-0.5 THEN 'left' WHEN o.lean>=0.5 THEN 'right' WHEN o.lean IS NULL THEN 'unrated' ELSE 'centre' END k, "
            "COUNT(*) FROM mentions m JOIN articles a ON a.id=m.article_id JOIN sources s ON s.id=a.source_id "
            "LEFT JOIN outlets o ON o.id=s.outlet_id WHERE m.entity_id=? AND a.seen_at>=? GROUP BY k", (d["entity_id"], since.isoformat()))}
        tone = {r[0]: r[1] for r in con.execute(
            "SELECT CASE WHEN o.lean<=-0.5 THEN 'left' WHEN o.lean>=0.5 THEN 'right' ELSE 'centre' END k, ROUND(AVG(sl.tone),1) "
            "FROM mentions m JOIN articles a ON a.id=m.article_id JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id "
            "JOIN article_slants sl ON sl.article_id=a.id WHERE m.entity_id=? AND a.seen_at>=? AND sl.tone IS NOT NULL "
            "AND o.lean IS NOT NULL GROUP BY k", (d["entity_id"], since.isoformat()))}
        first = con.execute(f"SELECT MIN(at) FROM names_seen WHERE norm IN ({q})", d["norms"]).fetchone()[0]
        return {"line": [per.get(x, 0) for x in days], "tot": tot, "top": top, "said": said, "ahead": ahead,
                "with": withs, "lean": lean, "tone": tone, "first": first}
    x = _ro(go) or {}
    kv = []
    if d.get("description"):
        kv.append(("Who", e(d["description"]) + (' <span class="muted">(Wikidata)</span>' if d["wikidata"] else "")))
    if d.get("born"):
        kv.append(("Born", e(d["born"])))
    if d["countries"]:
        kv.append(("Country", " ".join(f'<a class="tag" href="/stories?country={e(c)}">{e(c)}</a>' for c in d["countries"])))
    if d.get("party"):
        kv.append(("Party", e(d["party"])))
    if d.get("employer"):
        kv.append(("Works for", e(d["employer"])))
    if d["positions"]:
        kv.append(("Positions", "<br>".join(f'{e(p["what"])} <span class="muted">({e(p["start"] or "?")}–{e(p["end"] or "")})</span>'
                                             for p in d["positions"])))
    if d["roles"]:
        kv.append(("The news calls them", " ".join(f'<span class="tag">{e(r)} ({n})</span>' for r, n in d["roles"])))
    if d.get("lat") is not None:
        kv.append(("Where", f'{d["lat"]:.3f}, {d["lon"]:.3f} &middot; <a href="https://www.openstreetmap.org/?mlat={d["lat"]:.4f}&mlon={d["lon"]:.4f}#map=8/{d["lat"]:.4f}/{d["lon"]:.4f}">OpenStreetMap</a>'))
    links = [f'<a href="{ui.href(d["wiki_url"])}">Wikipedia</a>' if d.get("wiki_url") else "",
             f'<a href="https://www.wikidata.org/wiki/{e(d["wikidata"])}">Wikidata</a>' if d.get("wikidata") else "",
             f'<a href="/stories?entity={e(d["entity_id"])}&days=30&min_outlets=1">All stories</a>']
    kv.append(("Links", " &middot; ".join(l for l in links if l)))
    kv_html = "".join(f"<tr><th style='width:170px'>{k}</th><td>{v}</td></tr>" for k, v in kv)
    tot = x.get("tot") or (0, 0, 0)
    lean = x.get("lean") or {}
    lt = sum(lean.values()) or 1
    bar = "".join(f'<span style="width:{100 * lean.get(k, 0) / lt:.0f}%;background:{ui.LEAN_COLOURS[k]}"></span>'
                  for k in ("left", "centre", "right", "unrated"))
    tone = x.get("tone") or {}
    tone_txt = " · ".join(f"{k} {v:+.1f}" for k, v in tone.items()) if tone else "not read yet"
    top = "".join(f'<li><a href="/story/{s["id"]}">{e(s["title"] or "")}</a> <span class="muted">{s.get("outlets") or 0} outlets</span></li>'
                  for s in x.get("top") or [])
    said = "".join(f'<li>{e(c["what"])} <span class="muted">({e(c["topic"] or "")})</span> <a href="/story/{c["story_id"]}">story</a></li>'
                   for c in x.get("said") or [])
    ahead = "".join(f'<li><b>{e(a["day"])}</b> {e(a["what"])} <a href="/story/{a["story_id"]}">story</a></li>' for a in x.get("ahead") or [])
    withs = " ".join(f'<a class="tag" href="{"/who/" if not w["id"].startswith(("country:", "company:")) else "/stories?entity="}{e(w["id"])}">{e(w["name"])} ({w["n"]})</a>'
                     for w in x.get("with") or [])
    note = ('<p class="s-ok">Saved. The worker applies it within a couple of minutes; reload then.</p>' if fix == "saved" else "")
    fixbox = (f'{note}<details><summary>Wrong match? Fix it</summary>'
              f'<form method="post" action="/who/{e(eid)}/fix" class="filters"><input type="hidden" name="act" value="reject">'
              f'<button>Not this {"person" if d["kind"] == "person" else "one"}</button> <span class="muted">(its names are never matched again)</span></form>'
              f'<form method="post" action="/who/{e(eid)}/fix" class="filters"><input type="hidden" name="act" value="pick">'
              f'Pick another Wikidata item: <input name="qid" size="12" placeholder="Q12345"> <button>Use it</button></form>'
              f'<form method="post" action="/who/{e(eid)}/fix" class="filters"><input type="hidden" name="act" value="merge">'
              f'Merge another into this one: <input name="other" size="28" placeholder="its link (/who/person:Q1)"> <button>Merge</button></form></details>')
    body = f"""<div class="grid2"><div class="card"><h2 style="margin:0">{e(d["name"])} <span class="muted" style="font-size:14px">{e(KIND_NAME.get(d["kind"], d["kind"]))}{"" if d["status"] != "unmatched" else " · not on Wikidata"}</span></h2>
<table>{kv_html}</table>{fixbox}</div>
<div class="card"><h3 style="margin:0">In the news, last 60 days</h3>{_spark(x.get("line") or [0], 420, 70)}
<p class="muted">{tot[0]:,} articles from {tot[1]:,} outlets in {tot[2]} language{"" if tot[2] == 1 else "s"} in all.
{("First named " + e((x.get("first") or "")[:10]) + ".") if x.get("first") else ""}</p>
<p class="muted">Who names them, last 60 days:</p><div style="display:flex;height:10px;border-radius:5px;overflow:hidden;width:100%">{bar}</div>
<p class="muted">left · centre · right · unrated outlets. Good or bad tone by side (-3 to +3): {e(tone_txt)}</p>
{_dot_map([{"lat": d["lat"], "lon": d["lon"], "n": 1, "name": d["name"], "href": "#"}], 420, 210) if d.get("lat") is not None and d["kind"] == "place" else ""}</div></div>
<div class="grid2"><div><h2>Top stories</h2><ul>{top or '<li class="muted">None in the last 60 days.</li>'}</ul></div>
<div><h2>What they said</h2><ul>{said or '<li class="muted">No claims read yet.</li>'}</ul>
{f"<h2>Said to be coming</h2><ul>{ahead}</ul>" if ahead else ""}</div></div>
<h2>Often named with</h2><p>{withs or '<span class="muted">Nobody yet.</span>'}</p>"""
    return ui.page(d["name"], "/people", body, sub="From the news, matched on Wikidata" if d["wikidata"] else "From the news")


@app.post("/who/{eid}/fix")
async def who_fix(eid: str, request: Request) -> RedirectResponse:
    """Not this person, pick another Wikidata item, or merge another into this one. Saved for the worker to apply."""
    form = parse_qs((await request.body()).decode())
    act = (form.get("act") or [""])[0]
    if act == "reject":
        tidyups.add_request("person_reject", entity=eid)
        return RedirectResponse("/people?fix=saved", status_code=303)
    if act == "pick":
        m = re.search(r"Q\d+", (form.get("qid") or [""])[0])
        if m:
            tidyups.add_request("person_pick", entity=eid, qid=m.group(0))
    elif act == "merge":
        m = re.search(r"((?:person|org|place|thing):[\w.-]+)\s*$", (form.get("other") or [""])[0])
        if m and m.group(1) != eid:
            tidyups.add_request("person_merge", keep=eid, other=m.group(1))
    return RedirectResponse(f"/who/{eid}?fix=saved", status_code=303)


# ------------------------------------------------------------------------------------------- worth a look (highlights)

WORTH_COLOUR = {"signs": "#b7791f", "blind": "#b42318", "campaign": "#6b3fd1", "link": "#0b7a75", "under": "#1d2bd8",
                "first": "#1a7f37", "newface": "#c2255c", "searched": "#0a6b8f"}


def _worth_latest(con) -> dict:
    return highlights.latest(con)


def _worth_item(k: dict, it: dict, dated: bool = False) -> str:
    """One find: the linked headline (or names) and a short line under it."""
    e = html.escape
    kind = k["kind"]
    href = highlights.link_of(k, it)
    if kind == "signs":
        f = it.get("first") or {}
        src = signs.KINDS.get(f.get("kind") or "", f.get("kind") or "")
        return (f'<a href="{href}">{e(it["title"] or "")}</a> broke {e("on " + it["broke_at"][:10] if dated else _ago(it["broke_at"]))}. {it["signs"]} early sign'
                f'{"" if it["signs"] == 1 else "s"}, the first {it["lead_days"]:g} days before.'
                + (f'<div class="muted">First sign: {e(src)}{" (" + e(f["outlet"]) + ")" if f.get("outlet") else ""}</div>' if f else ""))
    if kind == "blind":
        return (f'<a href="{href}">{e(it["title"] or "")}</a>: {it["outlets"]} outlets, none from here.'
                + (f'<div class="muted">Carried most in {e(", ".join(it["carried_by"]))}</div>' if it.get("carried_by") else ""))
    if kind == "campaign":
        return (f'<a href="{href}">{e(it["what"] or it["title"] or "")}</a>'
                f'<div class="muted">{it["state_outlets"]} state or party outlets in {it["hours"]:g} h, no independent outlet yet</div>')
    if kind == "link":
        return (f'<a href="{href}">{e(it["a_name"])} and {e(it["b_name"])}</a> together in {it["articles"]} articles this week'
                f'<div class="muted">usually {it["usual"]:g} a week</div>')
    if kind == "under":
        return (f'<a href="/figures">{e(it["name"])}</a>: {it["harm"]:g}% of the harm, {it["news"]:g}% of the news'
                f'<div class="muted">ratio {it["ratio"]:g}</div>')
    if kind == "newface":
        return (f'<a href="{href}">{e(it["name"])}</a>{" (" + e(it["who"]) + ")" if it.get("who") else ""}'
                f'<div class="muted">new in the news, already {it["outlets"]} outlets</div>')
    if kind == "searched":
        size = f'{it["traffic"]:,}+ searches' if it["traffic"] else f'number {it["best_rank"]} on {it["list_name"]}'
        about = it.get("about") or next((x["title"] for x in it["links"]), "")
        return (f'<a href="{href}">{e(it["english"])}</a> in {e(it["place_name"])}: {e(size)}'
                + (f'<div class="muted">{e(about)}</div>' if about else ""))
    return (f'<a href="{href}">{e(it["name"])}</a> was first on {it["first"]} stories that grew big'
            f'<div class="muted">{it["hours_ahead"]:g} h ahead of the 5th outlet (median)</div>')


def _worth_grid(got: dict, per: int = 2) -> str:
    e = html.escape
    out = []
    for k in got.get("kinds") or []:
        c = WORTH_COLOUR.get(k["kind"], "#575a66")
        items = "".join(f'<div class="t">{_worth_item(k, it)}</div>' for it in k["items"][:per])
        more = f' <a class="muted" href="{e(k["page"])}">all {k["count"]}</a>' if k["count"] > per else ""
        out.append(f'<div class="witem" style="--c:{c}"><div class="k">{e(k["name"])}{more}</div>{items}</div>')
    return '<div class="wgrid">' + "".join(out) + "</div>"


WORTH_STYLE = """<style>.wgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:10px}
.witem{border-left:4px solid var(--c);padding:6px 10px;background:#fafbfd;border-radius:0 6px 6px 0;display:flex;flex-direction:column;gap:4px}
.witem .k{font-size:12px;font-weight:700;color:var(--c);text-transform:uppercase;letter-spacing:.03em}.witem .k a{text-transform:none;font-weight:400}
.witem .t{font-size:14px}.witem .t .muted{font-size:12.5px}</style>"""


def _worth_box(got: dict | None) -> str:
    if not got or not got.get("kinds"):
        return ""
    when = "last 3 days (nothing new in the last 24 hours)" if got.get("wider") else "last 24 hours"
    return (f'{WORTH_STYLE}<section class="card" style="margin:12px 0"><div style="display:flex;gap:10px;align-items:baseline">'
            f'<h3 style="margin:0;flex-grow:1">Worth a look</h3><span class="muted">{when} · <a href="/worth">more</a></span></div>'
            f'{_worth_grid(got)}</section>')


@app.get("/api/highlights")
def api_highlights(days: int = 1) -> dict:
    """The analysis pages' best finds of the last `days` days (1 to 30)."""
    days = max(1, min(30, days))

    def go(con):
        now = datetime.now(timezone.utc)
        return highlights.collect(con, now - timedelta(days=days), now, top=8)
    return (_ro_cached(600, go) if days == 1 else _ro(go)) or {"kinds": []}


@app.get("/worth", response_class=HTMLResponse)
def worth_page(days: int = 1) -> str:
    days = max(1, min(30, days))
    got = api_highlights(days) or {"kinds": []}
    picker = '<div class="filters" style="display:flex;gap:6px;margin:10px 0">' + "".join(
        f'<a class="btn{" on" if d == days else ""}" href="/worth?days={d}">{lbl}</a>'
        for d, lbl in ((1, "Day"), (3, "3 days"), (7, "Week"), (30, "30 days"))) + "</div>"
    body = (f'{WORTH_STYLE}{picker}<p class="muted">The best finds of the analysis pages: early signs, blind spots in '
            f'{html.escape(got.get("home") or "home")} media, likely campaigns, new links between names, under-covered countries, '
            f'the quickest outlet and big searches our outlets do not cover. Each kind links to its own page. Switch kinds off in Settings (highlights_kinds).</p>'
            + (_worth_grid(got, per=8) if got.get("kinds") else '<p class="muted">Nothing found yet in this time. The checks need a few days of news first.</p>'))
    return ui.page("Worth a look", "/worth", body, sub="What the analysis found")


# ------------------------------------------------------------------------------------------- coming up, did it happen, alerts

KIND_LABEL = {"scheduled": ("scheduled", "#1d2bd8"), "deadline": ("deadline", "#b25e00"), "expiry": ("expiry", "#b25e00"),
              "threat": ("threat", "#b42318"), "prediction": ("prediction", "#575a66")}
RESULT_LABEL = {"happened": ("happened", "#1a7f37"), "did_not_happen": ("did not happen", "#b42318"),
                "postponed": ("put off", "#b25e00"), "unclear": ("unclear", "#575a66"), "no_news": ("no news since", "#575a66")}


@app.get("/api/upcoming")
def api_upcoming(days: int = 30, group: str = "", storyline: int = 0) -> dict:
    """What the news says is coming (next N days), what was due and whether it happened, outlets' records, alerts."""
    days = max(1, min(days, 365))

    def go(con):
        return {"ahead": upcoming.ahead(con, days, group, storyline=storyline), "settled": upcoming.settled(con, storyline=storyline),
                "record": upcoming.track_record(con), "alerts": upcoming.recent_alerts(con), "days": days, "group": group}
    return _ro(go) or {"ahead": [], "settled": [], "record": [], "alerts": [], "days": days, "group": group}


def _kind_tag(k: str | None) -> str:
    w, c = KIND_LABEL.get(k or "", (k or "", "#575a66"))
    return f'<span class="tag" style="color:{c};border-color:{c}">{html.escape(w)}</span>'


def _due_when(r: dict) -> str:
    a, b = r["day_from"], r["day_to"]
    s = a[5:] if a == b else f"{a[5:]} to {b[5:]}"
    return ("~" if r.get("approx") else "") + s


def _alerts_box(alerts: list[dict]) -> str:
    e = html.escape
    if not alerts:
        return ""
    items = "".join(f'<div><b><a href="/storyline/{a["storyline_id"]}">{e(a["title"])}</a></b> &middot; {e(a["what"])} '
                    f'<span class="muted">&middot; {e(_ago(a["at"]))}</span></div>' for a in alerts[:12])
    return (f'<section class="card" style="border-color:#e8a29c;background:#fdf3f2;margin:12px 0"><h3 style="color:#b42318">'
            f'Alerts on watched storylines</h3>{items}<div class="muted" style="font-size:12px">A watched storyline (or a pilot) '
            f'that jumps to {upcoming.JUMP_TIMES:.0f}x its usual day, turns much worse on good/bad news, or has an item due within '
            f'{upcoming.DUE_HOURS} hours. Also sent to worldmodel in the summary.</div></section>')


@app.get("/coming", response_class=HTMLResponse)
def coming_page(days: int = 30, group: str = "") -> str:
    e = html.escape
    d = api_upcoming(days, group)
    btns = "".join(f'<a class="btn{" on" if k == d["group"] else ""}" href="/coming?days={d["days"]}&group={k}">{n}</a> '
                   for k, n in [("", "All"), ("scheduled", "Scheduled"), ("threats", "Threats and deadlines"),
                                ("predictions", "Outlets' predictions")])
    rows = "".join(
        f'<tr><td>{e(_due_when(r))}</td><td>{e(r["what"])}{(" <span class=muted>&middot; says " + e(r["by_who"]) + "</span>") if r["by_who"] else ""}</td>'
        f'<td>{_kind_tag(r["kind"])}</td><td>{("<a href=/storyline/" + str(r["storyline_id"]) + ">" + e(r["line_title"] or "") + "</a>") if r["storyline_id"] else ("<a href=/story/" + str(r["story_id"]) + ">story</a>")}</td>'
        f'<td class="n">{len(r["outlets"])}</td></tr>' for r in d["ahead"])
    done = "".join(
        f'<tr><td class="muted">{e(_due_when(r))}</td><td>{e(r["what"])} {_kind_tag(r["kind"])}</td><td>{e(r["outcome"] or "")}</td>'
        f'<td><b style="color:{RESULT_LABEL.get(r["status"], ("", "#575a66"))[1]}">{e(RESULT_LABEL.get(r["status"], (r["status"],))[0])}</b></td></tr>'
        for r in d["settled"])
    rec = "".join(f'<tr><td><a href="/outlet/{e(r["outlet"])}">{e(r["name"])}</a></td><td class="n">{r["checked"]}</td>'
                  f'<td class="n">{r["happened"]}</td><td class="n">{r["share"]}%</td></tr>' for r in d["record"][:40])
    body = f"""{_alerts_box(d["alerts"])}<div class="filters" style="margin:10px 0">{btns}</div>{ui.range_picker("/coming", d["days"], f"&group={e(group)}")}
<h2>Coming up, next {d["days"]} days</h2><table><tr><th>When</th><th>What</th><th>Kind</th><th>Storyline</th><th class="n">Outlets saying it</th></tr>
{rows or '<tr><td colspan=5 class="muted">Nothing yet. Items are pulled by the local model in the events step it already runs (stories 2+ outlets carry), so the list fills as stories are read.</td></tr>'}</table>
<p class="muted">Only items with a date or a clear "within N days" (~ = worked out from that). The same item from several stories of a
storyline shows once; when outlets give different days they show as a range. Sent to worldmodel in the summary.</p>
<h2>After the date: did it happen?</h2><table><tr><th>Due</th><th>Said beforehand</th><th>What the news says now</th><th>Result</th></tr>
{done or '<tr><td colspan=4 class="muted">Nothing checked yet: each item is checked by the model a day after its date, from the newest headlines of its storyline.</td></tr>'}</table>
<h2>Outlets' record on threats and predictions</h2><p class="muted">Threats and predictions an outlet carried that have been checked
(3 or more), and how many happened.</p><table><tr><th>Outlet</th><th class="n">Checked</th><th class="n">Happened</th><th class="n">Share</th></tr>
{rec or '<tr><td colspan=4 class="muted">Not enough checked yet.</td></tr>'}</table>"""
    return ui.page("Coming up", "/coming", body, sub="Dates, deadlines, threats and predictions in the news")


@app.post("/storyline/{lid}/watch")
async def storyline_watch(lid: int, request: Request) -> RedirectResponse:
    form = parse_qs((await request.body()).decode())
    on = (form.get("on") or ["1"])[0] == "1"
    tidyups.add_request("watch", storyline=lid, on=on)        # the Desk never writes the database: the worker applies it
    return RedirectResponse(_back(request, f"/storyline/{lid}"), status_code=303)


def _watch_form(lid: int, watched: bool, pilot: bool, words: tuple[str, str] = ("Watch this storyline", "Watched: stop")) -> str:
    """The Watch button of a storyline (a click may still wait for the worker)."""
    asked = [r for r in tidyups.pending("watch") if r.get("storyline") == lid]
    watched = bool(asked[-1]["on"]) if asked else watched
    return ("" if pilot else
            f'<form method="post" action="/storyline/{lid}/watch" class="filters" style="display:inline"><input type="hidden" name="on" '
            f'value="{0 if watched else 1}"><button class="btn{" on" if watched else ""}">{words[1] if watched else words[0]}</button></form>')


def _storyline_coming(lid: int, watched: bool, pilot: bool) -> str:
    e = html.escape
    d = api_upcoming(60, "", lid)
    form = _watch_form(lid, watched, pilot)
    items = "".join(f'<tr><td>{e(_due_when(r))}</td><td>{e(r["what"])} {_kind_tag(r["kind"])}</td><td class="n">{len(r["outlets"])}</td></tr>'
                    for r in d["ahead"])
    done = "".join(f'<tr><td class="muted">{e(_due_when(r))}</td><td>{e(r["what"])}</td><td><b style="color:{RESULT_LABEL.get(r["status"], ("", "#575a66"))[1]}">'
                   f'{e(RESULT_LABEL.get(r["status"], (r["status"],))[0])}</b> <span class="muted">{e(r["outcome"] or "")}</span></td></tr>'
                   for r in d["settled"][:10])
    al = [a for a in d["alerts"] if a["storyline_id"] == lid]
    return (f'<p>{form} <span class="muted">{"Pilot storylines are always watched. " if pilot else ""}Watched storylines get alerts '
            f'(jumps, turning much worse, items due) and are never trimmed.</span></p>{_alerts_box(al)}'
            + (f'<h2>Coming up</h2><table><tr><th>When</th><th>What</th><th class="n">Outlets</th></tr>{items}</table>' if items else "")
            + (f'<h2>Was due: did it happen?</h2><table><tr><th>Due</th><th>What</th><th>Result</th></tr>{done}</table>' if done else ""))


# ------------------------------------------------------------------------------------------- how news moves

@app.get("/api/spread")
def api_spread() -> dict:
    """First to report (90 days), likely campaigns (30 days), names suddenly linked (this week)."""
    def go(con):
        return {"first": spread.first_to_report(con), "campaigns": spread.campaigns(con), "links": spread.links(con)}
    return _ro_cached(600, go) or {"first": [], "campaigns": [], "links": []}


@app.get("/spread", response_class=HTMLResponse)
def spread_page() -> str:
    e = html.escape
    d = api_spread()
    first = "".join(
        f'<tr><td><a href="/outlet/{e(r["outlet"])}">{e(r["name"])}</a> <span class="muted">{e(r["country"] or "")}</span>'
        f'<span class="tag own-{e(r["ownership"] or "unknown")}">{e(r["ownership"] or "unknown")}</span></td>'
        f'<td class="n">{r["first"]}</td><td class="n">{r["hours_ahead"]}</td>'
        f'<td class="n">{"" if r["held_up"] is None else str(r["held_up"]) + "%"} <span class="muted">{("of " + str(r["read"])) if r["read"] else ""}</span></td></tr>'
        for r in d["first"][:40])
    camp = "".join(
        f'<div class="card" style="margin:8px 0"><div class="top"><b>"{e(r["what"])}"</b><span class="tag" style="color:#b25e00;'
        f'border-color:#b25e00">likely campaign</span></div><div class="muted">{r["state_outlets"]} state or party outlets in '
        f'{r["countries"]} countries within {r["hours"]} hours &middot; {r["languages"]} languages &middot; no independent or public '
        f'outlet carried it within {spread.CONFIRM_HOURS} hours{(" &middot; " + str(r["other_versions"]) + " other versions of this") if r["other_versions"] else ""}'
        f'{(" &middot; says " + e(r["by"])) if r["by"] else ""} &middot; <a href="/story/{r["story_id"]}">{e(r["title"])}</a></div></div>'
        for r in d["campaigns"][:40])
    lk = "".join(
        f'<tr><td><a href="/stories?entity={e(r["a"])}&q={e(r["b_name"])}&days=7">{e(r["a_name"])} + {e(r["b_name"])}</a></td>'
        f'<td class="n">{r["articles"]}</td><td class="n">{r["usual"]}</td><td class="n"><b>{r["times"]}x</b></td></tr>' for r in d["links"])
    body = f"""<div class="cards3" style="grid-template-columns:repeat(2,minmax(0,1fr));align-items:start">
<section class="card"><h3>First to report</h3><p class="muted">Stories later carried by {spread.FIRST_LEAST}+ outlets, last {spread.FIRST_DAYS} days
(outlets first on {spread.FIRST_MIN_STORIES}+). Hours ahead = median hours before the {spread.FIRST_LEAST}th outlet started. Held up = share of its
first reports whose claims sit in no topic where versions differ (stories the model has read).</p>
<table><tr><th>Outlet</th><th class="n">First</th><th class="n">Hours ahead</th><th class="n">Held up</th></tr>
{first or '<tr><td colspan=4 class="muted">Not enough stories yet.</td></tr>'}</table></section>
<section class="card"><h3>Who is linked with whom</h3><p class="muted">Pairs named in the same article this week far more than in an
average week of the {spread.LINK_WEEKS} before ({spread.LINK_LEAST}+ articles this week). Opens the stories naming both.</p>
<table><tr><th>Pair</th><th class="n">Articles</th><th class="n">Usual week</th><th class="n">Times usual</th></tr>
{lk or '<tr><td colspan=4 class="muted">Nothing unusual this week.</td></tr>'}</table></section></div>
<h2>Claims that spread: possible campaigns</h2><p class="muted">One version of a claim (as the events step read it) carried by
{spread.CAMPAIGN_OUTLETS}+ state or party outlets within {spread.CAMPAIGN_HOURS} hours, with no independent or public outlet carrying it within
{spread.CONFIRM_HOURS} hours. Labelled "likely campaign", never as fact either way: open the story to see every version side by side.
Last {spread.CAMPAIGN_DAYS} days.</p>{camp or '<p class="muted">None found.</p>'}"""
    return ui.page("How news moves", "/spread", body, sub="Who reports first, claims that spread, who is suddenly linked")


# ------------------------------------------------------------------------------------------- against the figures, tidy-ups

@app.get("/api/figures-news")
def api_figures_news(days: int = 90, based: str = "") -> dict:
    """Under-covered (news share against share of deaths in fighting and displaced people) and news before figures."""
    based = based.upper()[:3]

    def go(con):
        return {"under": against.under_covered(con, max(7, min(days, 365)), based), "before": against.news_before(con)}
    return _ro_cached(600, go) or {"under": {"rows": [], "ready": False}, "before": []}


@app.get("/figures", response_class=HTMLResponse)
def figures_page(days: int = 90, based: str = "") -> str:
    e = html.escape
    d = api_figures_news(days, based)
    u = d["under"]
    top = max([r["ratio"] for r in u["rows"]] + [1])

    def bar(r):
        w = min(100, 100 * r["ratio"] / max(top, 2))
        col = "#b42318" if r["ratio"] < 0.5 else "#b25e00" if r["ratio"] < 1 else "#1a7f37"
        return f'<span style="display:inline-block;height:9px;width:{w:.0f}%;background:{col};border-radius:2px"></span>'
    rows = "".join(
        f'<tr><td>{e(r["country"])}</td><td class="n">{r["harm"]}%</td><td class="n">{r["news"]}%</td>'
        f'<td style="width:30%">{bar(r)}</td><td class="n"><b>{r["ratio"]}</b></td></tr>' for r in u["rows"][:60])
    note = ("" if u.get("ready") else '<p class="s-quiet">No harm figures yet: they come from worldmodel (deaths in fighting, '
            'displaced people) once a week while it is running.</p>')
    bf = "".join(
        f'<tr><td>{e(r["name"])}</td><td class="n">{r["moves"] or ""}</td><td class="n">{r["first"] or ""}</td>'
        f'<td class="n">{"" if r["lead_months"] is None else r["lead_months"]}</td>'
        f'<td class="n">{"" if not r["rises"] else str(round(100 * r["false_alarms"] / r["rises"])) + "%"}</td><td>{e(r["verdict"] or "")}</td></tr>'
        for r in d["before"])
    body = f"""<form class="filters" method="get"><select name="days">{"".join(f'<option value="{v}"{" selected" if v == days else ""}>Last {v} days</option>' for v in (30, 90, 365))}</select>
<input name="based" value="{e(based)}" placeholder="Outlets based in (ISO3)" size="20"><button>Show</button></form>
<h2>Under-covered: share of the news against share of the harm</h2>{note}
<p class="muted">Harm = each country's share of the world's deaths in fighting (UCDP/ACLED) and of internally displaced people (UNHCR),
averaged, from worldmodel{(" (" + e(str(u.get("year"))) + ", read " + e((u.get("made_at") or "")[:10]) + ")") if u.get("made_at") else ""}.
News = share of articles naming the country{(" from outlets based in " + e(based)) if based else ""}. Ratio below 1 = less news than its
share of the harm. Countries with {against.HARM_LEAST}%+ of the harm.</p>
<table><tr><th>Country</th><th class="n">Share of harm</th><th class="n">Share of news</th><th>News for its harm</th><th class="n">Ratio</th></tr>
{rows or '<tr><td colspan=5 class="muted">Nothing yet.</td></tr>'}</table>
<h2>News before figures: does coverage move first?</h2><p class="muted">For each kind of news and monthly figure from worldmodel: months the
figure moved a lot in a country ({against.MOVE_SD} standard deviations of its monthly changes), how often news of that kind about the country
had risen ({against.RISE}x its usual month) in the {against.LEAD_MONTHS} months before, by how many months, and how often news rose with no
move after (false alarms). Needs {against.MIN_MONTHS} months of news first. Story pages show "Figures that moved here".</p>
<table><tr><th>News kind and figure</th><th class="n">Moves checked</th><th class="n">News came first</th><th class="n">Months ahead</th>
<th class="n">False alarms</th><th>Verdict</th></tr>{bf}</table>"""
    return ui.page("Against the figures", "/figures", body, data={"days": days}, sub="Who gets less news than their share of the harm, and does news move first")


@app.get("/api/translation-check")
def api_translation_check(days: int = 7) -> list[dict]:
    """Headlines where GDELT's English and ours differ a lot."""
    return _ro(tidyups.check_translations, None, max(1, min(days, 60))) or []


@app.get("/translations", response_class=HTMLResponse)
def translations_page(days: int = 7) -> str:
    e = html.escape
    rows = api_translation_check(days)
    items = "".join(
        f'<div class="result"><div class="h"><a href="/read/{r["id"]}">{e(r["headline"])}</a></div>'
        f'<div class="muted">{e(r["outlet"] or "")} &middot; {e(r["language"] or "")} &middot; {e(_ago(r["seen_at"]))}</div>'
        f'<div class="en">GDELT: {e(r["gdelt"])}</div><div class="en">Ours ({e(r["by"].split(":")[1] if ":" in r["by"] else r["by"])}): {e(r["ours"])}</div></div>'
        for r in rows)
    body = (f'{ui.range_picker("/translations", days)}<p class="muted">Headlines translated both by GDELT and by our local model where the '
            f'two share fewer than {int(tidyups.CHECK_SHARED * 100)}% of their words: one of them is likely wrong. Open the article to '
            f'read the original.</p>{items or "<p class=muted>None in these days.</p>"}')
    return ui.page("Translation check", "/translations", body, sub="Where GDELT's translation and ours differ a lot")


@app.post("/story/{sid}/fix")
async def story_fix(sid: int, request: Request) -> RedirectResponse:
    """Merge another story into this one, or split ticked articles out. Saved for the worker to apply."""
    form = parse_qs((await request.body()).decode())
    act = (form.get("act") or [""])[0]
    if act == "merge":
        m = re.search(r"(\d+)\s*$", (form.get("other") or [""])[0])
        if m and int(m.group(1)) != sid:
            tidyups.add_request("merge", keep=sid, other=int(m.group(1)))
    elif act == "split":
        ids = [int(x) for x in form.get("a", []) if x.isdigit()]
        if ids:
            tidyups.add_request("split", story=sid, articles=ids[:500])
    return RedirectResponse(f"/story/{sid}?fix=saved", status_code=303)


def _fix_box(sid: int, saved: bool) -> str:
    note = ('<p class="s-ok">Saved. The worker applies it within a couple of minutes; reload then.</p>' if saved else "")
    waiting = [r for r in tidyups.pending() if r.get("keep") == sid or r.get("story") == sid]
    wait = f'<p class="muted">{len(waiting)} change(s) to this story waiting for the worker.</p>' if waiting else ""
    return (f'{note}{wait}<details><summary>Merge or split this story</summary><form method="post" action="/story/{sid}/fix" class="filters">'
            f'<input type="hidden" name="act" value="merge">Join another story into this one: <input name="other" size="28" '
            f'placeholder="its number or link (/story/123)"> <button>Merge</button></form>'
            f'<p class="muted">To split, tick the articles below that belong elsewhere and press "Split ticked articles out". '
            f'Merges and splits are logged and used to tune the grouping.</p></details>')


def _figures_moved(sid: int) -> str:
    e = html.escape
    rows = _ro(against.moved_here, sid) or []
    if not rows:
        return ""
    items = " &middot; ".join(f'{e(r["name"])} in {e(r["country"])} moved {r["change"]:+.1f} in {e(r["month"])} (now {r["value"]:.1f})'
                              for r in rows)
    return f'<p class="muted"><b>Figures that moved here</b> (worldmodel): {items}</p>'


# ------------------------------------------------------------------------------------------- switches on the pages

SWITCHES = {"trending_on", "trending_china_on", "trending_show_sport", "interests_on", "interests_from_worldmodel", "for_you_on_desk",
            "brave_on", "ntfy_on", "api_lan", "keys_on", "feed_link_check", "news_now_for_you"}


def _back(request: Request, fallback: str) -> str:
    """The page a button was pressed on, only when it is one of ours."""
    p = urlsplit(request.headers.get("referer") or "")
    return (p.path + (f"?{p.query}" if p.query else "")) if p.netloc == request.url.netloc and p.path.startswith("/") else fallback


def _switch(key: str, label: str, note: str = "") -> str:
    """One on/off setting as a button."""
    on = bool(config.load_settings().get(key))
    return (f'<form method="post" action="/switch" class="filters" style="margin:4px 0"><input type="hidden" name="key" value="{key}">'
            f'<input type="hidden" name="on" value="{0 if on else 1}"><button class="btn{" on" if on else ""}" style="min-width:52px">{"On" if on else "Off"}</button>'
            f'<span><b>{html.escape(label)}</b>{f" <span class=muted>{html.escape(note)}</span>" if note else ""}</span></form>')


@app.post("/switch")
async def switch(request: Request) -> RedirectResponse:
    form = parse_qs((await request.body()).decode())
    key, on = (form.get("key") or [""])[0], (form.get("on") or ["0"])[0] == "1"
    if key in SWITCHES:
        config.save_setting(key, on)
        if key == "ntfy_on" and on:
            push.switched_on()
    return RedirectResponse(_back(request, "/"), status_code=303)


# ------------------------------------------------------------------------------------------- trending searches

COVER_TAG = {"story": ("in our stories", "#1a7f37"), "one": ("1 outlet only", "#b25e00"), "none": ("Searched, not covered", "#b42318"),
             "waiting": ("not matched yet", "#8a8d99")}


def _rank_line(r: dict) -> str:
    """The place on the list over time, first place at the top."""
    path = r["path"]
    a, b = group.ts(r["first_at"]), max(group.ts(r["last_at"]), group.ts(r["first_at"]) + 1)
    low = max(10, max(p for _, p in path))
    w, h = 130, 26
    x = lambda t: 2 + (w - 6) * (group.ts(t) - a) / (b - a)  # noqa: E731
    y = lambda p: 3 + (h - 6) * (p - 1) / (low - 1)  # noqa: E731
    d = f"M{x(path[0][0]):.1f} {y(path[0][1]):.1f}" + "".join(f"H{x(t):.1f}V{y(p):.1f}" for t, p in path[1:]) + f"H{x(r['last_at']) if len(path) > 1 or r['hours'] else w - 4:.1f}"
    tip = f"in at {path[0][1]}, best {r['best_rank']}, " + (f"now {r['rank']}" if r["on_now"] else "off the list")
    c = "#1d2bd8" if r["on_now"] else "#9aa0ad"
    return (f'<svg width="{w}" height="{h}" role="img" aria-label="{html.escape(tip)}"><title>{html.escape(tip)}</title>'
            f'<path d="{d}" fill="none" stroke="{c}" stroke-width="1.8"/></svg><div class="muted" style="white-space:nowrap">{html.escape(tip)}</div>')


@app.get("/api/trending")
def api_trending(place: str = "", list: str = "", hours: int = 24, sport: bool = False, cover: str = "", limit: int = Query(100, ge=1, le=500)) -> dict:
    """What people search for: Google Trends by country, and China's hot lists. `cover`: story, one, none, waiting."""
    place = place.upper()[:3]
    hours = max(1, min(hours, 24 * 90))
    rows = _ro(trending.latest, place, list if list in trending.CHINA or list == "google" else "", hours, sport,
               cover if cover in COVER_TAG else "", limit) or []
    return {"place": place, "list": list, "hours": hours, "rows": rows}


@app.get("/trending", response_class=HTMLResponse)
def trending_page(place: str = "", list: str = "", hours: int = 24, sport: int = -1, cover: str = "") -> str:
    e = html.escape
    s = config.load_settings()
    show = bool(s.get("trending_show_sport")) if sport < 0 else bool(sport)
    d = api_trending(place, list, hours, show, cover, 150)
    place, hours = d["place"], d["hours"]
    q = lambda **kw: "/trending?" + urlencode({k: v for k, v in {"place": place, "list": list, "hours": hours, "sport": int(show), "cover": cover, **kw}.items() if v != ""})  # noqa: E731
    btn = lambda on, href, label: f'<a class="btn{" on" if on else ""}" href="{e(href)}">{e(label)}</a>'  # noqa: E731
    places = "".join(btn(place == p, q(place=p, list=""), trending.NAMES[p]) for p in s.get("trending_countries") or [] if p in trending.PLACES)
    if china := trending.china_lists(s):
        places += btn(place == "CHN" and not list, q(place="CHN", list=""), "China, all lists") + \
            "".join(btn(list == k, q(place="CHN", list=k), n) for k, n in china.items())
    finds = {}
    if d["rows"]:
        ids = [str(r["id"]) for r in d["rows"]]
        for f in _q(f"SELECT target, site, title, url FROM web_finds WHERE kind='trend' AND target IN ({','.join('?' * len(ids))}) ORDER BY id DESC", ids):
            finds.setdefault(int(f["target"]), []).append(f)

    def row(r: dict) -> str:
        term = e(r["term"]) if not r["url"] else f'<a href="{ui.href(r["url"])}" target="_blank" rel="noopener noreferrer">{e(r["term"])}</a>'
        en = r["english"] if r["english"] and r["english"] != r["term"] else ("" if r["english"] or r["kind"] else "waiting for its English")
        links = [f'<a href="{ui.href(x["url"])}" target="_blank" rel="noopener noreferrer">{e(x["title"] or x["source"])}</a> <span class="muted">{e(x["source"])}</span>'
                 for x in r["links"][:1]]
        word, colour = COVER_TAG[r["cover"]]
        if r["cover"] in ("story", "one"):
            word = f'Story, {r["outlets"]} outlets' if r["cover"] == "story" else word
            how = "Google's news link is one of our articles" if r["how"] == "link" else f"matched by meaning, closeness {r['sim']:.2f}"
            story = (f'<a href="/story/{r["story_id"]}">{e(r["story"] or "")}</a> <span class="tag" style="color:{colour};border-color:{colour}" title="{e(how)}">{e(word)}</span>')
        else:
            story = f'<span class="tag" style="color:{colour};border-color:{colour}">{e(word)}</span>'
        found = "".join(f'<div class="muted">Found outside our outlets: <a href="{ui.href(f["url"])}" target="_blank" rel="noopener noreferrer">{e(f["title"])}</a> ({e(f["site"])})</div>'
                        for f in finds.get(r["id"], [])[:2])
        where = "" if place and (list or place != "CHN") else f'<td>{e(r["place_name"])}{f"<div class=muted>{e(r["list_name"])}</div>" if r["list"] != "google" else ""}</td>'
        return (f'<tr>{where}<td><b>{term}</b>{f"<div class=en>{e(en)}</div>" if en else ""}{"".join(f"<div>{x}</div>" for x in links)}</td>'
                f'<td class="n">{f"{r["traffic"]:,}+" if r["traffic"] else ""}</td><td>{_rank_line(r)}</td><td class="n">{r["hours"]:g}</td><td>{story}{found}</td></tr>')
    rows = "".join(row(r) for r in d["rows"])
    state = _ro(trending.state) or []
    ok = [r["ok_at"] for r in state if r["ok_at"] and place in ("", r["place"]) and list in ("", r["list"])]
    trouble = [r for r in state if r["error"]]
    head = "" if place and (list or place != "CHN") else "<th>Where</th>"
    empty = ("Trending searches are switched off." if not s.get("trending_on", True) else
             "Nothing here in this time." if ok else "Nothing read yet: the worker reads the lists within half an hour of starting.")
    body = f"""<style>.pick{{display:flex;flex-wrap:wrap;gap:6px;margin:8px 0}}.pick .btn{{padding:4px 9px;font-weight:500}}</style><div class="pick">{btn(not place, q(place="", list=""), "All countries")}{places}</div>
<div class="pick">{"".join(btn(hours == h, q(hours=h), n) for h, n in ((24, "Last 24 hours"), (72, "3 days"), (168, "Week")))}
<span style="width:12px"></span>{"".join(btn(cover == c, q(cover=c), n) for c, n in (("", "All"), ("story", "In our stories"), ("one", "1 outlet only"), ("none", "Not covered")))}
<span style="width:12px"></span>{btn(show, q(sport=0 if show else 1), "Sport and show business shown" if show else "Show sport and show business")}</div>
<p class="muted">What people search for, never part of a story's score. Google gives a round number of searches; the place on its list is worked out from that.
China's lists give the place only{" and are logged a few times a day, so they can be some hours old" if china and not trending.newsnow(s) else ""}. Latest reading: {e(_ago(max(ok))) if ok else "none yet"}.</p>
<table><tr>{head}<th style="width:34%">Search</th><th class="n">Searches</th><th style="width:170px">Place over time</th><th class="n">Hours</th><th style="width:32%">In our stories</th></tr>
{rows or f'<tr><td colspan="6" class="muted">{empty}</td></tr>'}</table>
{f'<h2>Lists that could not be read</h2><table><tr><th>Place</th><th>List</th><th>What happened</th><th>Last worked</th></tr>' + "".join(
    f'<tr><td>{e(r["place_name"])}</td><td>{e(r["list_name"])}</td><td>{e(r["error"])}{" (left alone for a day)" if r["refused_at"] else ""}</td><td>{e(_ago(r["ok_at"]))}</td></tr>' for r in trouble) + "</table>" if trouble else ""}
<h2>Settings</h2>{_switch("trending_on", "Read trending searches", "Off: nothing is fetched and the Desk panel and Searched, not covered stop filling")}
{_switch("trending_china_on", "China's hot lists", "Weibo and Zhihu, from open archives on GitHub by justjavac; Baidu, Douyin, Toutiao and The Paper need a newsnow copy of your own")}
{_switch("trending_show_sport", "Show sport and show business from the start")}
<p class="muted">Countries, how often and your own newsnow copy: trending_countries, trending_every_minutes and trending_china_url in var\\settings.json.</p>"""
    return ui.page("Trending searches", "/trending", body, sub="What people search for, beside what the outlets cover")


def _searches_panel() -> str:
    if not config.load_settings().get("trending_on", True):
        return ""
    rows = _ro_cached(300, trending.latest, "", "", 24, False, "story", 60) or []
    out, seen = [], set()
    for r in rows:
        if r["story_id"] in seen or not r["english"]:
            continue
        seen.add(r["story_id"])
        out.append((f'{r["english"]} ({r["place_name"]})', f'/story/{r["story_id"]}', f'{r["traffic"]:,}+' if r["traffic"] else f'no. {r["best_rank"]}',
                    "#121318", f'Story: {r["story"]}'))
    if not out:
        return ""
    e = html.escape
    items = "".join(f'<div class="row"><a href="{e(h)}" title="{e(tip)}">{e(t)}</a><b style="color:{c}">{e(v)}</b></div>' for t, h, v, c, tip in out[:9])
    return ('<section class="card panel" style="grid-column:1/-1"><div class="head"><h3>People are searching for</h3><a href="/trending">Trending</a></div>'
            '<p class="muted">top searches of the last 24 hours that match a story (extra data)</p>'
            f'<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:0 28px">{items}</div></section>')


def _searched_box(sid: int) -> str:
    """On a story page: where people search for it."""
    e = html.escape
    rows = _ro(trending.for_story, sid) or []
    if not rows:
        return ""
    items = " &middot; ".join(f'<a href="/trending?place={e(r["place"])}">{e(r["english"] or r["term"])}</a> in {e(r["place_name"])} '
                              f'<span class="muted">({f"{r["traffic"]:,}+ searches" if r["traffic"] else f"no. {r["best_rank"]} on {e(r["list_name"])}"})</span>' for r in rows[:10])
    return f'<h2>People search for it</h2><p>{items}</p>'


# ------------------------------------------------------------------------------------------- web searches

def _outside_box(rows: list[dict] | None) -> str:
    e = html.escape
    if not rows:
        return ""
    return ('<h2>Found outside our outlets</h2><p class="muted">From the daily web searches: sites we do not collect. Not counted in the numbers above.</p>' + "".join(
        f'<div class="result"><div class="h"><a href="{ui.href(r["url"])}" target="_blank" rel="noopener noreferrer">{e(r["title"])}</a></div>'
        f'<div class="muted">{e(r["site"])} &middot; {e(_ago(r["published_at"] or r["found_at"]))}</div></div>' for r in rows))


def _web_section() -> str:
    """On Sources: the search meter and the outlets that keep turning up."""
    e = html.escape
    u = _ro(websearch.usage, config.load_settings())
    if u is None:
        return ""
    why = ("BRAVE_API_KEY is empty in .env, so nothing is searched" if u["on"] and not u["key"] else
           f'Brave answered HTTP {u["stopped"]}, so searching stopped for today' if u["stopped"] else "")
    add = "".join(f'<tr><td><b>{e(r["site"])}</b></td><td class="n">{r["n"]}</td><td class="n">{r["subjects"]}</td>'
                  f'<td><a href="{ui.href(r["url"])}" target="_blank" rel="noopener noreferrer">{e(r["example"])}</a></td></tr>' for r in _ro(websearch.to_add) or [])
    last = "".join(f'<tr><td>{e(_ago(r["at"]))}</td><td>{e(r["query"])}</td><td class="n">{r["results"] or 0}</td><td class="n">{r["new"] or 0}</td>'
                   f'<td class="muted">{"" if r["status"] == 200 else e("HTTP " + str(r["status"]) if r["status"] else "no answer")}</td></tr>'
                   for r in _q("SELECT at, query, results, new, status FROM web_searches ORDER BY id DESC LIMIT 15"))
    return (f'<h2 id="web">Web searches (Brave)</h2>{_switch("brave_on", "Search the web for what our outlets miss", "Watched and pilot storylines, big searches nobody covers, and big stories only one part of the world carries")}'
            f'<p>Today <b>{u["today"]}</b> of {u["per_day"]} &middot; this month <b>{u["month"]}</b> of {u["per_month"]}'
            f'{f" &middot; <span class=s-refused>{e(why)}</span>" if why else ""} <span class="muted">Hard stops: brave_per_day and brave_per_month. The same key also serves worldmodel, '
            f'whose searches are not counted here.</span></p>'
            + (f'<h3>Outlets you might add</h3><p class="muted">Sites outside our list that turned up {websearch.ADD_LEAST} or more times in 30 days, on two or more subjects.</p>'
               f'<table><tr><th>Site</th><th class="n">Links</th><th class="n">Subjects</th><th>Latest</th></tr>{add}</table>' if add else "")
            + (f'<details><summary>Latest searches</summary><table><tr><th>When</th><th>Searched</th><th class="n">Results</th><th class="n">New, outside our outlets</th><th></th></tr>{last}</table></details>' if last else ""))


# ------------------------------------------------------------------------------------------- your interests

@app.get("/api/interests")
def api_interests() -> dict:
    return _ro(interests.profile) or {"interests": [], "hidden": [], "opened": [], "pages": 0, "worldmodel": None}


@app.get("/api/for-you")
def api_for_you(limit: int = Query(8, ge=1, le=50)) -> list[dict]:
    """Stories of the last day that match your likely interests, each with why."""
    return _ro(interests.for_you, None, None, limit) or []


def _for_you_box(top: list[int]) -> str:
    s = config.load_settings()
    if not (s.get("interests_on", True) and s.get("for_you_on_desk", True)):
        return ""
    e = html.escape
    rows = _ro_cached(300, _for_you, tuple(top)) or []
    if not rows:
        return ""
    items = "".join(f'<div class="fy"><a href="/story/{r["id"]}"><b>{e(r["title"] or "")}</b></a><div class="muted">{r["outlets"]} outlets &middot; '
                    f'{e("; ".join(r["because"]))}</div></div>' for r in rows)
    return ('<style>.fygrid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px 24px}@media(max-width:900px){.fygrid{grid-template-columns:1fr}}'
            '.fy{border-left:3px solid #1d2bd8;padding:2px 10px}.fy .muted{font-size:12.5px}</style>'
            '<div class="deskhead"><h2>For you</h2><span class="muted">last 24 hours, from what you tend to open; not part of any score</span>'
            f'<a href="/interests">Your interests</a></div><section class="card"><div class="fygrid">{items}</div></section>')


def _for_you(con, top: tuple) -> list[dict]:
    return interests.for_you(con, skip=top)


@app.get("/interests", response_class=HTMLResponse)
def interests_page() -> str:
    e = html.escape
    s = config.load_settings()
    d = api_interests()
    most = max([r["points"] for r in d["interests"]] or [1])

    def btn(key: str, act: str, label: str, on: bool = False) -> str:
        return (f'<form method="post" action="/interests" style="display:inline"><input type="hidden" name="key" value="{e(key)}">'
                f'<input type="hidden" name="act" value="{act}"><button class="btn{" on" if on else ""}">{label}</button></form> ')
    rows = "".join(
        f'<tr><td><a href="{e(r["link"])}"><b>{e(r["name"])}</b></a></td><td class="muted">{e(interests.KINDS[r["kind"]])}</td>'
        f'<td style="width:180px"><div style="height:9px;border-radius:3px;background:#1d2bd8;margin-top:6px;width:{max(3, 100 * r["points"] / most):.0f}%"></div></td>'
        f'<td>{e(r["why"])}</td><td style="white-space:nowrap">'
        f'{btn(r["key"], "clear" if r["act"] == "keep" else "keep", "Kept" if r["act"] == "keep" else "Keep", r["act"] == "keep")}'
        f'{btn(r["key"], "clear" if r["act"] == "more" else "more", "More", r["act"] == "more")}{btn(r["key"], "not", "Not an interest")}</td></tr>' for r in d["interests"])
    hidden = "".join(f'<tr><td>{e(r["name"])}</td><td class="muted">{e(interests.KINDS[r["kind"]])}</td><td class="muted">until {e(r["until"])}</td>'
                     f'<td>{btn(r["key"], "clear", "Show again")}</td></tr>' for r in d["hidden"])
    wm = {None: "", True: "worldmodel's page history was found.", False: "worldmodel's page history was not found (set worldmodel_user_folder in var\\settings.json to its var\\user folder)."}[d["worldmodel"]]
    body = f"""<p class="muted" style="max-width:900px">Worked out from the pages you open here ({d["pages"]:,} noted in the last six months), the storylines you watch, your saved searches,
the countries you open in worldmodel and the names other apps ask Newsdesk to watch. An opening counts half after {interests.HALF_LIFE:.0f} days. It fills the For you list on the Desk and
changes nothing else: no score, no Top stories. It all stays on this PC{"" if not config.load_settings().get("news_now_for_you") else
", except For you: it is switched on for the Reader (System > Reader news), so For you stories and their reasons, which can name a story you opened, go in its editions"}. {e(wm)}</p>
<table><tr><th>Likely interest</th><th>Kind</th><th>Weight</th><th>Why</th><th></th></tr>
{rows or '<tr><td colspan="5" class="muted">Nothing yet: open a few stories and it starts to fill.</td></tr>'}</table>
<p class="muted">Keep: it never fades. More: counts double. Not an interest: hidden for {interests.HIDE_DAYS} days.</p>
{f'<h2>Hidden</h2><table>{hidden}</table>' if hidden else ""}
<h2>Settings</h2>{_switch("interests_on", "Learn likely interests", "Off: openings are no longer noted and For you goes away")}
{_switch("interests_from_worldmodel", "Learn from worldmodel too", "Reads the countries in its page history")}
{_switch("for_you_on_desk", "Show For you on the Desk")}
<form method="post" action="/interests" class="filters"><input type="hidden" name="act" value="forget">
<button style="border-color:#b42318;color:#b42318" data-ask="Forget every page opened and every choice made here?">Forget all</button>
<span class="muted">Deletes the list of pages opened and your choices; worldmodel's history counts only from then on.</span></form>"""
    return ui.page("Your interests", "/interests", body, sub="What Newsdesk thinks you follow, and why")


@app.post("/interests")
async def interests_choose(request: Request) -> RedirectResponse:
    form = parse_qs((await request.body()).decode())
    act = (form.get("act") or [""])[0]
    if act == "forget":
        interests.forget()
    else:
        interests.choose((form.get("key") or [""])[0], act)
    desk.forget()
    return RedirectResponse("/interests", status_code=303)


# ------------------------------------------------------------------------------------------- phone alerts (ntfy, a trial)

@app.get("/phone", response_class=HTMLResponse)
def phone_page(said: str = "") -> str:
    e = html.escape
    s = config.load_settings()
    on, name = bool(s.get("ntfy_on")), push.topic()
    server = (s.get("ntfy_server") or config.DEFAULTS["ntfy_server"]).rstrip("/")
    would = _ro(push.preview, s) or []
    sent = _ro(push.sent_lately) or []
    row = lambda r, last="": (f'<tr><td style="white-space:nowrap">{e(datetime.fromisoformat(r["at"]).astimezone().strftime("%a %d %b %H:%M"))}</td>'  # noqa: E731
                              f'<td>{f"<a href=/story/{r["story_id"]}>{e(r["title"])}</a>" if r["story_id"] else e(r["title"])}<div class="muted">{e(r["why"])}</div></td>{last}</tr>')
    would_rows = "".join(row(r) for r in would)
    sent_rows = "".join(row(r, f'<td>{"sent" if r["ok"] else "<span class=s-refused>" + e(r["error"] or "not sent") + "</span>"}</td>') for r in sent)
    note = {"ok": '<p class="note"><b>Test message sent.</b> It should be on the phone within a few seconds.</p>'}.get(
        said, f'<p class="note"><b>The test message was not sent:</b> {e(said)}.</p>' if said else "")
    levels = "".join(f'<option value="{k}"{" selected" if k == s.get("ntfy_level") else ""}>{e(push.LEVEL_WORDS[k])} ({n}+ outlets within a day)</option>' for k, n in push.LEVELS.items())
    body = f"""<p style="max-width:860px">A trial: a message on your phone for the very biggest news only. A story counts when that many different outlets carry it within a day
of its start and it is about one of the topics (no sport or show business). A story already running for days counts again when it suddenly grows: that many outlets within
{push.SURGE_HOURS} hours, and at least {push.SURGE_TIMES} times as many as in its busiest {push.SURGE_HOURS} hours of the two days before. A storyline you press Watch on also counts on a day it jumps far above its usual.
At most {int(s["ntfy_per_day"])} a day, none between {int(s["ntfy_quiet_from"])}:00 and {int(s["ntfy_quiet_to"])}:00; the night's news comes in the morning.</p>{note}
<h2>1. Set up the phone</h2><p>Install the free <b>ntfy</b> app (<a href="https://ntfy.sh" target="_blank" rel="noopener noreferrer">ntfy.sh</a>, on Google Play, F-Droid and the App Store); no account is needed.
In the app press +, and subscribe to this topic{"" if server == "https://ntfy.sh" else f" on the server <b>{e(server)}</b>"}:</p>
<p><code style="font-size:18px;background:#f4f5f9;padding:8px 12px;border-radius:6px;user-select:all">{e(name)}</code></p>
<p class="muted" style="max-width:860px">Anyone who knows this name can read the messages, so it is long and random; keep it to yourself. Messages pass through {e(server)} and hold only the headline, how many outlets
carry it and a link to one outlet's article, nothing about you.</p>
<form method="post" action="/phone" class="filters"><button name="act" value="test">Send a test message</button>
<button name="act" value="new" data-ask="Make a new topic name? The phone must then subscribe to the new one.">New topic name</button></form>
<h2>2. Switch it on</h2>{_switch("ntfy_on", "Send phone messages", "On from now: what is big already is not sent")}
<form method="post" action="/phone" class="filters"><select name="level">{levels}</select><button name="act" value="level">Save</button></form>
<h2>What the last 7 days would have sent</h2><p class="muted">With these settings, whether or not it was on: {len(would)} message{"" if len(would) == 1 else "s"}.</p>
<table>{would_rows or '<tr><td class="muted">Nothing was big enough.</td></tr>'}</table>
{f'<h2>Sent</h2><table>{sent_rows}</table>' if sent_rows else ""}
<p class="muted">More settings in var\\settings.json: ntfy_per_day, ntfy_quiet_from, ntfy_quiet_to, and ntfy_server for a server of your own.</p>"""
    return ui.page("Phone alerts", "/phone", body, sub="A trial with ntfy: only the biggest news")


@app.post("/phone")
async def phone_act(request: Request) -> RedirectResponse:
    form = parse_qs((await request.body()).decode())
    act, said = (form.get("act") or [""])[0], ""
    if act == "new":
        push.topic(new=True)
    elif act == "level" and (form.get("level") or [""])[0] in push.LEVELS:
        config.save_setting("ntfy_level", form["level"][0])
    elif act == "test":
        said = await asyncio.to_thread(push.send, config.load_settings(), "Newsdesk test", "Phone alerts work. Only the biggest news will come this way.") or "ok"
    return RedirectResponse("/phone" + (f"?{urlencode({'said': said})}" if said else ""), status_code=303)


# ------------------------------------------------------------------------------------------- news for the Reader

MODE_WORDS = {"off": "Off: no editions are made", "trial": "Trial: decide and log only; the Reader is never told to send",
              "on": "On: the Reader's helper gets each new edition"}


def _try_limits(con, s: dict) -> list[dict]:
    """What other limits would have done over the last 7 days: extra editions a day."""
    out, seen, now = [], {}, datetime.now(timezone.utc)
    for name, key, values in (("Outlets for a big or growing story", "news_now_outlets", (15, 20, 25, 30, 40)),
                              ("Home outlets for a home story", "news_now_home_outlets", (2, 3, 4, 5)),
                              ("Minutes between editions", "news_now_gap_minutes", (30, 45, 60, 90))):
        got = []
        for v in values:
            ex = editions.preview(con, {**s, key: v}, now=now, seen=seen)
            got.append({"value": v, "extras": len(ex), "kinds": {k: sum(1 for x in ex if x["kind"] == k) for k in editions.EXTRA_KINDS}})
        out.append({"name": name, "key": key, "now": s.get(key), "rows": got})
    return out


@app.get("/reader-news", response_class=HTMLResponse)
def reader_news_page() -> str:
    e = html.escape
    s = config.load_settings()
    m = editions.mode(s)
    rows = _ro(editions.log_rows) or []
    would = _ro(editions.preview, s) or []
    tries = _ro_cached(300, _try_limits, s) or []
    newest = _ro(editions.newest, m) if m != "off" else None
    when = lambda t: e(datetime.fromisoformat(t).astimezone().strftime("%a %d %b %H:%M"))  # noqa: E731
    log_rows = "".join(
        f'<tr><td style="white-space:nowrap">{when(r["at"])}</td><td>{e(editions.WORDS.get(r["kind"], r["kind"]))}</td>'
        f'<td>{f"<a href=/story/{r["story_id"]}>{e(r["reason"])}</a>" if r["story_id"] else e(r["reason"])}</td>'
        f'<td>{"made" if r["made"] else "<span class=muted>held back: " + e(r["held"] or "") + "</span>"}</td><td class="muted">{e(r["mode"])}</td></tr>'
        for r in rows)
    would_rows = "".join(f'<tr><td style="white-space:nowrap">{when(r["at"])}</td><td>{e(editions.WORDS[r["kind"]])}</td>'
                         f'<td><a href="/story/{r["story_id"]}">{e(r["reason"])}</a><div class="muted">{e(r["why"])}</div></td></tr>' for r in would)
    try_html = "".join(
        f'<h3>{e(t["name"])} <span class="muted">(now {e(str(t["now"]))})</span></h3><table><tr><th>Value</th><th>Extra editions in 7 days</th><th>A day</th><th>By kind</th></tr>'
        + "".join(f'<tr{" style=font-weight:600" if r["value"] == t["now"] else ""}><td>{r["value"]}</td><td>{r["extras"]}</td><td>{r["extras"] / 7:.1f}</td>'
                  f'<td class="muted">{e(", ".join(f"{k} {n}" for k, n in r["kinds"].items() if n) or "none")}</td></tr>' for r in t["rows"]) + "</table>"
        for t in tries)
    modes = "".join(f'<option value="{k}"{" selected" if k == m else ""}>{e(w)}</option>' for k, w in MODE_WORDS.items())
    chk = _ro(editions.check, s)
    mark = {True: '<span class="s-ok">fine</span>', False: '<span class="s-refused">look</span>', None: '<span class="muted">too soon</span>'}
    check_html = (f'<h2>One-day check</h2><p class="muted">The last {chk["hours"]:g} hours of news_now (since {when(chk["from"]) if chk["from"] else "-"}); '
                  f'also as <a href="/reader-news/check.json">check.json</a>. Look at it a day after the trial starts and a day after it goes on.</p>'
                  '<table><tr><th>Check</th><th></th><th>What was found</th></tr>'
                  + "".join(f'<tr><td>{e(r["name"])}</td><td>{mark[r["ok"]]}</td><td>{e(r["what"])}</td></tr>' for r in chk["rows"]) + "</table>") if chk else ""
    made = sum(1 for r in rows if r["made"])
    look = editions.checked_at()
    body = f"""<p style="max-width:900px">An edition of the news for the Reader, your private newsletter app. Its helper on this PC asks
<code>/api/v1/now</code> every 15 minutes and passes the page on only when there is a new edition. Regular editions at {e(", ".join(s.get("news_now_times") or []))}
(the first one always; the others only when {int(s["news_now_changed"])} of the top 10 stories are new). Extra editions between them: a story reaching {int(s["news_now_outlets"])} outlets
within a day, a running story suddenly growing to that many in 6 hours, a story carried by {int(s["news_now_home_outlets"])} outlets in {e(s.get("highlights_home") or "NZL")}, or a jump in a
storyline you watch. Stories with no topic (sport, show business) never make one. An extra waits {int(s["news_now_gap_minutes"])} minutes after the edition before it, none between
{int(s["news_now_quiet_from"])}:00 and {int(s["news_now_quiet_to"])}:00, at most {int(s["news_now_per_day"])} editions a day.</p>
<p class="muted">Last looked: {when(look) if look else "not yet (the worker looks every 15 minutes)"}.{f' Newest edition: {when(newest["made_at"])}, {e(newest["reason"])} (<a href="/reader-news/page.json">its page</a>).' if newest else ""}</p>
<form method="post" action="/reader-news" class="filters"><select name="mode">{modes}</select><button name="act" value="mode">Save</button></form>
{_switch("news_now_for_you", "Send For you to the Reader", "Off: For you stays on this PC and never makes an edition. On: the stories and their reasons, which can name a story you opened, go to the Reader")}
{check_html}
<h2>The last 14 days</h2><p class="muted">{made} edition{"" if made == 1 else "s"} made, {len(rows) - made} held back.</p>
<table><tr><th>When</th><th>Kind</th><th>Reason</th><th></th><th>Mode</th></tr>{log_rows or '<tr><td colspan="5" class="muted">Nothing yet.</td></tr>'}</table>
<h2>Extra editions the last 7 days would have had</h2><p class="muted">With these settings, counting every regular edition as made; For you is left out (what was opened then cannot be replayed): {len(would)}.</p>
<table>{would_rows or '<tr><td class="muted">None.</td></tr>'}</table>
<h2>With other limits</h2>{try_html}
<p class="muted">More settings in var\\settings.json: news_now_times, news_now_changed, news_now_match, news_now_per_day, news_now_quiet_from, news_now_quiet_to.</p>"""
    return ui.page("Reader news", "/reader-news", body, sub="When the news is worth sending to the Reader, and what was sent")


@app.post("/reader-news")
async def reader_news_act(request: Request) -> RedirectResponse:
    form = parse_qs((await request.body()).decode())
    if (form.get("act") or [""])[0] == "mode" and (form.get("mode") or [""])[0] in editions.MODES:
        config.save_setting("news_now_mode", form["mode"][0])
    return RedirectResponse("/reader-news", status_code=303)


@app.get("/reader-news/check.json")
def reader_news_check(hours: float = Query(24, gt=0, le=24 * 14)) -> JSONResponse:
    """The one-day check: news_now's runs, the other steps, editions, phone alerts, room taken and the page."""
    got = _ro(editions.check, config.load_settings(), hours)
    if got is None:
        raise HTTPException(503, "Newsdesk has no database yet.")
    return JSONResponse(got)


@app.get("/reader-news/page.json")
def reader_news_json() -> JSONResponse:
    """The newest edition's page as it was made, whatever the mode (to check the trial)."""
    m = editions.mode(config.load_settings())
    got = _ro(editions.newest, m) if m != "off" else None
    if not got or not got["page"]:
        raise HTTPException(404, "No edition has been made yet.")
    return JSONResponse(got)


# ------------------------------------------------------------------------------------------- for other apps

def _lan_box() -> str:
    """The switch that opens the API to the network, and what is still missing."""
    e = html.escape
    on, has = bool(config.load_settings().get("api_lan")), bool(access.token())
    if not on:
        now = "<b>Now:</b> only this PC can use it, and no token is needed."
    elif not has:
        now = (f'<b class="s-quiet">Not open yet:</b> there is no {access.TOKEN} of at least {access.LEAST} characters in the .env file in Newsdesk\'s folder. '
               'Add it as below, then close the Newsdesk API window and run start.bat.')
    else:
        now = ("<b>Now:</b> open to your network, with the token." if getattr(app.state, "lan", False) else
               '<b class="s-quiet">Opens at the next start:</b> close the Newsdesk API window, then run start.bat. '
               'Windows may ask once whether to allow it: choose private networks only.')
    return f"""{_switch("api_lan", "Let other machines on your network read it", "Read only, with a token; the pages and buttons stay on this PC")}
<p style="max-width:860px">{now}</p>
<details{" open" if on and not has else ""}><summary>How to set the token</summary><p style="max-width:860px">Make a long random one in PowerShell and put it in the .env file in Newsdesk's folder as the line below.
The other machine sends it as the header <code>Authorization: Bearer ...</code>. It travels unencrypted, so use this on your own network only.</p>
<pre>python -c "import secrets; print('{e(access.TOKEN)}=' + secrets.token_urlsafe(24))"</pre></details>"""


@app.get("/docs", response_class=HTMLResponse)
def docs_page(request: Request) -> str:
    """What other apps can use: the API, the Python client and the server for AI assistants."""
    import sys
    e = html.escape
    base = _base(request)
    words = lambda t: re.sub(r"`([^`]+)`", r"<code>\1</code>", e(t))  # noqa: E731

    def opts(c: dict) -> str:
        return "".join(f'<tr><td><code>{e(o["name"])}</code></td><td>{words(o["what"])}</td><td class="muted">{"needed" if o["default"] is None else "" if o["default"] in ("", False) else e(str(o["default"]))}</td></tr>'
                       for o in c["options"])

    def fields(c: dict) -> str:
        return "".join(f'<tr><td style="padding-left:{8 + 18 * d}px"><code>{e(n)}</code></td><td class="muted">{e(k)}</td><td>{words(w)}</td></tr>' for d, n, k, w in v1.fields(c["model"]))
    tries = {"/api/v1/search": "?q=election", "/api/v1/entities/{entity_id}/stories": None}
    rows = ""
    for c in v1.calls():
        path = c["path"]
        try_it = path + tries.get(path, "") if "{" not in path else None
        shown = f'<a href="{e(try_it)}" target="_blank" rel="noopener">{e(path)}</a>' if try_it else e(path)
        rows += (f'<div class="result"><div><code style="font-weight:600">{shown}</code></div><div>{e(c["what"])}</div>'
                 + '<div class="callbits">' + (f'<details><summary>Options</summary><table>{opts(c)}</table></details>' if c["options"] else "")
                 + f'<details><summary>What comes back</summary><table>{fields(c)}</table></details></div></div>')
    conf = json.dumps({"mcpServers": {"newsdesk": {"command": sys.executable, "args": ["-m", "newsdesk_client.mcp_server"]}}}, indent=2, ensure_ascii=False)
    body = f"""<style>.callbits{{display:flex;flex-wrap:wrap;gap:0 26px}}.callbits details[open]{{flex-basis:100%}}</style>
<p style="max-width:860px">Your other tools can read everything Newsdesk has found. These calls only read, and their fields stay as they are:
new ones may be added, but none is renamed or taken away. Every reply says <code>"version": 1</code>. The older <code>/api/...</code> calls keep working too.</p>
<h2>Who can use it</h2>{_lan_box()}
<h2>From Python</h2><p>In Newsdesk's own environment it is ready to use. For another tool, copy the folder <code>newsdesk_client</code> beside its code; it needs no packages.</p>
<pre>from newsdesk_client import Client

nd = Client()                       # from another machine: Client("http://&lt;this PC&gt;:{config.API_PORT}", token="...")
for s in nd.stories(days=1, limit=5):
    print(s["score"], s["title"], s["link"])
for a in nd.search("sanctions", country="IRN", limit=10):
    print(a["outlet"], a["headline"], a["url"])</pre>
<h2>From Claude and other AI assistants</h2><p style="max-width:860px">Newsdesk comes with an MCP server, which lets an assistant look things up here: top stories, search, storylines and their timelines, how each side tells a story,
what is coming up, early signs, blind spots, trending searches, people and the weekly report. In the Claude desktop app open Settings &gt; Developer &gt; Edit config, add these lines, and start the app again.
If the file already has <code>mcpServers</code>, add only the <code>newsdesk</code> part to it.</p>
<pre id="conf">{e(conf)}</pre><p><button type="button" id="copyconf">Copy these lines</button></p>
<p class="muted" style="max-width:860px">What the assistant asks for is sent to the company that runs it, like anything else in a chat. The server itself only talks to Newsdesk.</p>
<h2>The calls</h2><p class="muted">Addresses start with <code>{e(base)}</code>. A description for programs that read OpenAPI is at <a href="/api/v1/openapi.json">/api/v1/openapi.json</a>.</p>{rows}"""
    script = ("document.getElementById('copyconf').addEventListener('click',async ev=>{await navigator.clipboard.writeText(document.getElementById('conf').textContent);"
              "ev.target.textContent='Copied';setTimeout(()=>ev.target.textContent='Copy these lines',2000);});")
    return ui.page("For other apps", "/docs", body, script=script, sub="The API, the Python client and the server for AI assistants")
