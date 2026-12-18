"""Newsdesk's local API and pages (http://localhost:8020).

Reads the database read-only, so it never waits on the worker. worldmodel uses /summary;
the Desk page (/) shows what the worker is doing. The detail pages come later.
"""

from __future__ import annotations

import html
import json

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse

from newsdesk import __version__, config, db, summary, worker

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


PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Newsdesk</title>
<style>
body{{margin:0;font:16px/1.5 system-ui,sans-serif;color:#121318;background:#fff}}
header{{background:#1d2bd8;color:#fff;padding:18px 24px}}h1{{margin:0;font-size:28px}}
main{{max-width:1100px;margin:0 auto;padding:16px 24px}}
table{{border-collapse:collapse;width:100%;font-size:14px}}td,th{{text-align:left;padding:6px 8px;border-bottom:1px solid #dcdee6}}
th{{color:#575a66}}.bad{{color:#c4361d}}button{{font:600 14px system-ui;padding:8px 14px;border-radius:6px;border:1px solid #1d2bd8;background:#fff;color:#1d2bd8;cursor:pointer}}
.muted{{color:#575a66;font-size:14px}}
</style></head><body>
<header><h1>Newsdesk</h1><div>Desk: what the worker is doing</div></header>
<main>
<p><b>Worker:</b> {state} <span class="muted">(last seen {at})</span> &nbsp;
<button id="toggle">{button}</button></p>
<p class="muted">This is the skeleton. Sources, stories, storylines, scores and the weekly report come in the next steps.
The summary for worldmodel is at <a href="/summary">/summary</a>.</p>
<h2>Tables</h2><table><tr><th>Table</th><th>Rows</th></tr>{tables}</table>
<h2>Recent runs</h2><table><tr><th>Step</th><th>Started</th><th>Finished</th><th>Done</th><th>Error</th></tr>{runs}</table>
</main>
<script>
document.getElementById('toggle').addEventListener('click',async()=>{{
  await fetch('{action}',{{method:'POST'}});location.reload();
}});
</script></body></html>"""


@app.get("/", response_class=HTMLResponse)
def desk() -> str:
    hb, is_paused = _heartbeat(), worker.paused()
    e = html.escape
    tables = "".join(f"<tr><td>{e(k)}</td><td>{v:,}</td></tr>" for k, v in _counts().items()) or \
        '<tr><td colspan="2" class="muted">No database yet: start the worker.</td></tr>'
    runs = "".join(
        f"<tr><td>{e(r['step'])}</td><td>{e(r['started_at'] or '')}</td><td>{e(r['finished_at'] or '')}</td>"
        f"<td>{r['done'] or 0}</td><td class=\"bad\">{e(r['error'] or '')}</td></tr>" for r in _runs()) or \
        '<tr><td colspan="5" class="muted">None yet.</td></tr>'
    return PAGE.format(state=e("paused" if is_paused else hb.get("state") or "?"), at=e(hb.get("at") or "never"),
                       button="Resume" if is_paused else "Pause", action="/resume" if is_paused else "/pause",
                       tables=tables, runs=runs)


def main() -> None:
    import uvicorn

    config.load_env()
    with db.opened() as con:  # make sure the file and tables exist before reading
        db.migrate(con)
    uvicorn.run(app, host="127.0.0.1", port=config.API_PORT, log_level="warning")


if __name__ == "__main__":
    main()
