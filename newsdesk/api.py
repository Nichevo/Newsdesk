"""Newsdesk's local API and pages (http://localhost:8020).

Reads the database read-only, so it never waits on the worker. worldmodel uses /summary;
the Desk page (/) shows what is being collected, how each source is doing and the latest
articles. Story and storyline pages come with the grouping stage.
"""

from __future__ import annotations

import html
import json
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse

from newsdesk import __version__, config, db, measure, summary, worker

app = FastAPI(title="Newsdesk", version=__version__)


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
            "SELECT step, method_version, started_at, finished_at, done, error FROM runs ORDER BY id DESC LIMIT ?", (limit,))]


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
        "(SELECT error FROM fetches f WHERE f.source_id=s.id ORDER BY f.id DESC LIMIT 1) last_error "
        "FROM sources s LEFT JOIN outlets o ON o.id=s.outlet_id WHERE s.kind IN ('rss','telegram') "
        "ORDER BY s.language, o.name, s.id", (_since(24),))
    for r in rows:
        r["state"] = ("off" if not r["on_"] else "refused" if r["refused_at"] else "never tried" if not r["last_try"]
                      else "failing" if r["last_error"] else "quiet" if r["quiet_since"] else "ok")
    return rows


def article_rows(lang: str = "", country: str = "", limit: int = 60) -> list[dict]:
    where, args = ["1=1"], []
    if lang:
        where.append("a.language=?")
        args.append(lang)
    if country:
        where.append("a.id IN (SELECT article_id FROM mentions WHERE entity_id=?)")
        args.append(f"country:{country.upper()}")
    return _q(
        "SELECT a.id, a.url, a.headline, a.language, a.published_at, a.unchecked, a.wire_of, a.keep_full, "
        "o.name outlet, o.ownership, (SELECT group_concat(substr(entity_id,9), ' ') FROM mentions m "
        " WHERE m.article_id=a.id AND m.entity_id LIKE 'country:%') countries "
        f"FROM articles a JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id "
        f"WHERE {' AND '.join(where)} ORDER BY a.id DESC LIMIT ?", (*args, limit))


@app.get("/api/sources")
def api_sources() -> list[dict]:
    return source_rows()


@app.get("/api/articles")
def api_articles(lang: str = "", country: str = "", limit: int = Query(60, le=500)) -> list[dict]:
    return article_rows(lang, country, limit)


STYLE = """
body{margin:0;font:15px/1.45 system-ui,sans-serif;color:#121318;background:#fff}
header{background:#1d2bd8;color:#fff;padding:16px 24px}h1{margin:0;font-size:26px}header div{opacity:.9}
main{max-width:1200px;margin:0 auto;padding:12px 24px 40px}h2{margin:28px 0 8px;font-size:19px}
table{border-collapse:collapse;width:100%;font-size:13.5px}td,th{text-align:left;padding:5px 8px;border-bottom:1px solid #dcdee6;vertical-align:top}
th{color:#575a66;font-weight:600}td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
.muted{color:#575a66;font-size:13px}.tiles{display:flex;gap:12px;flex-wrap:wrap}
.tile{border:1px solid #dcdee6;border-radius:8px;padding:10px 14px;min-width:140px}.tile b{display:block;font-size:22px}
.s-ok{color:#1d7a35}.s-quiet,.s-failing{color:#b25e00}.s-refused{color:#c4361d}.s-off,.s-never{color:#8a8d99}
.tag{font-size:11.5px;border:1px solid #dcdee6;border-radius:4px;padding:0 5px;margin-left:4px;color:#575a66;white-space:nowrap}
.own-state,.own-party{border-color:#c4361d;color:#c4361d}.own-public{border-color:#1d2bd8;color:#1d2bd8}
button{font:600 13px system-ui;padding:6px 12px;border-radius:6px;border:1px solid #1d2bd8;background:#fff;color:#1d2bd8;cursor:pointer}
form.filters{display:flex;gap:8px;align-items:center;margin:6px 0}select,input{font:14px system-ui;padding:4px 6px}
a{color:#1d2bd8;text-decoration:none}a:hover{text-decoration:underline}
details summary{cursor:pointer;color:#1d2bd8;font-weight:600;margin:6px 0}
"""


def _ago(iso: str | None) -> str:
    if not iso:
        return "never"
    try:
        mins = (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds() / 60
    except ValueError:
        return iso
    return "just now" if mins < 1 else f"{mins:.0f} min ago" if mins < 90 else f"{mins / 60:.0f} h ago" \
        if mins < 2880 else f"{mins / 1440:.0f} days ago"


@app.get("/", response_class=HTMLResponse)
def desk(lang: str = "", country: str = "") -> str:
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
        ("Quiet or failing", f"{states.get('quiet', 0) + states.get('failing', 0)}"),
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

    arts = article_rows(lang, country)
    art_html = "".join(
        f'<tr><td><a href="{e(a["url"] or "#")}" target="_blank" rel="noopener">{e(a["headline"])}</a>'
        f'{"<span class=tag>copy</span>" if a["wire_of"] else ""}{"<span class=tag>unchecked</span>" if a["unchecked"] else ""}'
        f'{"<span class=tag>full text kept</span>" if a["keep_full"] else ""}</td>'
        f'<td>{e(a["outlet"] or "")}<span class="tag own-{e(a["ownership"] or "unknown")}">{e(a["ownership"] or "")}</span></td>'
        f'<td>{e(a["language"] or "")}</td><td>{e(a["countries"] or "")}</td><td>{e(_ago(a["published_at"]))}</td></tr>'
        for a in arts) or '<tr><td colspan="5" class="muted">None yet.</td></tr>'
    lang_opts = "".join(f'<option value="{e(l)}"{" selected" if l == lang else ""}>{e(l)}</option>'
                        for l in sorted({r["language"] or "" for r in srcs if r["language"]}))

    runs = "".join(
        f"<tr><td>{e(r['step'])}</td><td>{e(_ago(r['started_at']))}</td><td class=\"n\">{r['done'] or 0}</td>"
        f"<td class=\"s-refused\">{e(r['error'] or '')}</td></tr>" for r in _runs()) or \
        '<tr><td colspan="4" class="muted">None yet.</td></tr>'
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Newsdesk</title><style>{STYLE}</style></head><body>
<header><h1>Newsdesk</h1><div>Collecting and measuring. Grouping into stories comes next.</div></header><main>
<p><b>Worker:</b> {e("paused" if is_paused else hb.get("state") or "?")} <span class="muted">(last seen {e(_ago(hb.get("at")))})</span>
&nbsp;<button id="toggle" data-action="{"/resume" if is_paused else "/pause"}">{"Resume" if is_paused else "Pause"}</button>
<span class="muted">&nbsp; Summary for worldmodel: <a href="/summary">/summary</a></span></p>
<div class="tiles">{tiles_html}</div>
<h2>Latest articles</h2>
<form class="filters" method="get"><select name="lang"><option value="">All languages</option>{lang_opts}</select>
<input name="country" placeholder="Country code, e.g. UKR" value="{e(country)}" size="22"><button>Show</button></form>
<table><tr><th>Headline (original language)</th><th>Outlet</th><th>Lang</th><th>Countries</th><th>When</th></tr>{art_html}</table>
<h2>New articles by language</h2><table>{lang_table}</table>
<h2>Sources</h2><p class="muted">Normal a day = the median of the last 14 days. Quiet = under a quarter of normal in the last 24 hours.
Refused = the site said no; it is left alone until you run check.bat for it.</p>
<table><tr><th>Outlet and feed</th><th>Lang</th><th>Based</th><th>State</th><th>Last worked</th><th class="n">New, 24 h</th><th class="n">Normal a day</th></tr>{src_html}</table>
<details><summary>Recent worker runs</summary><table><tr><th>Step</th><th>Started</th><th class="n">Done</th><th>Error</th></tr>{runs}</table></details>
</main><script>
document.getElementById('toggle').addEventListener('click',async ev=>{{
  await fetch(ev.target.dataset.action,{{method:'POST'}});location.reload();
}});
</script></body></html>"""


def measure_rows() -> list[dict]:
    if not db.db_path().exists():
        return []
    with db.opened(readonly=True) as con:
        return measure.by_language(con)


def main() -> None:
    import uvicorn

    config.load_env()
    with db.opened() as con:  # make sure the file and tables exist before reading
        db.migrate(con)
    uvicorn.run(app, host="127.0.0.1", port=config.API_PORT, log_level="warning")


if __name__ == "__main__":
    main()
