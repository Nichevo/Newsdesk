"""The worker: Newsdesk's only writer. Runs each step when it is due, one at a time.

Steps are registered in STEPS with how often they run and whether they are heavy (heavy
steps wait for an idle PC or quiet hours). Each run is noted in the runs table with its
method version, so an improved method can re-run past months later. Stage 1 collects and
measures: sources, the fast path (copies and country tags), Wikipedia as a yardstick, full
text for stories worth keeping, source health, tidying raw copies, and the summary package.
Stage 2 (trial) groups articles into stories and storylines.
Scoring and the overnight path come next.

Stop with Ctrl+C. Pause from the Desk page (or by creating state/paused).
"""

from __future__ import annotations

import json
import logging
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from newsdesk import attention, backup, collect, company, editions, entities, events, config, figures, forecast, db, fastpath, fulltext, gdelt, learn, gpu, group, measure, score, slant, pipeline, report, signs, snapshots, sources, push, summary, themes, translate, tidyups, trending, trim, upcoming, websearch, wikipedia

log = logging.getLogger("newsdesk.worker")


@dataclass
class Step:
    name: str
    run: Callable  # (con, settings) -> int (items done)
    every_minutes: Callable[[dict], float]
    heavy: bool = False
    method_version: int = 1


STEPS: list[Step] = [
    Step("collect", lambda con, s: collect.run(con, s), lambda s: s["collect_every_minutes"]),
    Step("fast", lambda con, s: fastpath.run(con, s), lambda s: s["fast_every_minutes"]),
    Step("wikipedia", lambda con, s: wikipedia.run(con, s), lambda s: 360),
    Step("fulltext", lambda con, s: fulltext.run(con, s), lambda s: 30),
    Step("measure", lambda con, s: measure.run(con, s), lambda s: 60),
    Step("pipeline", lambda con, s: pipeline.snapshot(con, s), lambda s: 60),
    Step("gdelt", lambda con, s: gdelt.run(con, s), lambda s: 5, heavy=True),
    Step("translate", lambda con, s: translate.run(con, s), lambda s: 5, heavy=True),
    Step("embed", lambda con, s: group.embed(con, s), lambda s: 10),
    Step("group", lambda con, s: group.run(con, s), lambda s: 15),
    Step("score", lambda con, s: score.run(con, s), lambda s: 15),
    Step("themes", lambda con, s: themes.run(con, s), lambda s: 15),
    Step("entities", lambda con, s: entities.run(con, s), lambda s: 15),
    Step("attention", lambda con, s: attention.run(con, s), lambda s: 30),
    Step("trending", lambda con, s: trending.run(con, s), lambda s: 30),   # each list only every trending_every_minutes
    Step("trending_words", lambda con, s: trending.words(con, s), lambda s: 15, heavy=True),
    Step("slant", lambda con, s: slant.run(con, s), lambda s: 10, heavy=True),
    Step("events", lambda con, s: events.run(con, s), lambda s: 10, heavy=True),
    Step("company", lambda con, s: company.run_model(con, s), lambda s: 10, heavy=True),
    Step("report", lambda con, s: report.run(con, s), lambda s: 60),
    Step("forecast", lambda con, s: forecast.run(con, s), lambda s: 360),
    Step("figures", lambda con, s: figures.run(con, s), lambda s: 720),
    Step("snapshots", lambda con, s: snapshots.run(con, s), lambda s: 60),
    Step("signs", lambda con, s: signs.run(con, s), lambda s: 180),
    Step("requests", lambda con, s: tidyups.apply_requests(con, s), lambda s: 2),
    Step("alerts", lambda con, s: upcoming.run_alerts(con, s), lambda s: 30),
    Step("news_now", lambda con, s: editions.run(con, s), lambda s: 15),   # news for the Reader: decides and makes editions, no model
    Step("phone", lambda con, s: push.run(con, s), lambda s: 10),
    Step("websearch", lambda con, s: websearch.run(con, s), lambda s: 180),
    Step("full_translate", lambda con, s: tidyups.translate_full(con, s), lambda s: 30, heavy=True),
    Step("wikidata", lambda con, s: tidyups.wikidata(con, s), lambda s: 1440),
    Step("learn", lambda con, s: learn.run(con, s), lambda s: 60),
    Step("outcomes", lambda con, s: upcoming.check(con, s), lambda s: 60, heavy=True),
    Step("trim", lambda con, s: trim.run(con, s), lambda s: 360, heavy=True),
    Step("report_ai", lambda con, s: report.run_ai(con, s), lambda s: 30, heavy=True),
    Step("tidy", lambda con, s: collect.clean_raw(s), lambda s: 1440, heavy=True),
    Step("optimize", lambda con, s: (con.execute("PRAGMA optimize"), 1)[1], lambda s: 360),
    Step("summary", lambda con, s: (summary.write(con), 1)[1], lambda s: s["summary_every_minutes"]),
    Step("backup", lambda con, s: backup.run(con, s), lambda s: 60, heavy=True),  # weekly NAS copy, when one is set and due
]


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def paused() -> bool:
    return config.path("state", "paused").exists()


def set_paused(on: bool) -> None:
    p = config.path("state", "paused")
    if on:
        p.write_text(now(), encoding="utf-8")
    else:
        p.unlink(missing_ok=True)


def pc_idle_minutes() -> float | None:
    """Minutes since the last key press or mouse move on Windows; None elsewhere."""
    if sys.platform != "win32":
        return None
    import ctypes

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

    info = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return None
    return (ctypes.windll.kernel32.GetTickCount() - info.dwTime) / 60000


def heavy_allowed(s: dict, hour: int | None = None, idle: float | None = None) -> bool:
    if not s["wait_for_idle"]:
        return True
    h = datetime.now().hour if hour is None else hour
    a, b = s["quiet_hours_from"], s["quiet_hours_to"]
    if (a <= h < b) if a <= b else (h >= a or h < b):
        return True
    idle = pc_idle_minutes() if idle is None else idle
    return idle is None or idle >= 2


def last_finished(con, step: str) -> float | None:
    r = con.execute("SELECT finished_at FROM runs WHERE step=? AND error IS NULL AND finished_at IS NOT NULL "
                    "ORDER BY id DESC LIMIT 1", (step,)).fetchone()
    return datetime.fromisoformat(r[0]).timestamp() if r else None


def due(con, step: Step, s: dict, at: float | None = None) -> bool:
    last = last_finished(con, step.name)
    return last is None or (at or time.time()) - last >= step.every_minutes(s) * 60


def run_step(con, step: Step, s: dict) -> dict:
    with con:
        rid = con.execute("INSERT INTO runs(step, method_version, started_at) VALUES (?,?,?)",
                          (step.name, step.method_version, now())).lastrowid
    translate.take_notes()
    try:
        n = step.run(con, s)
        note = translate.take_notes()
        with con:
            con.execute("UPDATE runs SET finished_at=?, done=?, note=? WHERE id=?", (now(), n, note, rid))
        return {"step": step.name, "done": n, **({"note": note} if note else {})}
    except Exception as exc:  # a failing step is noted and the loop goes on
        log.exception("step %s failed", step.name)
        with con:
            con.execute("UPDATE runs SET finished_at=?, error=?, note=? WHERE id=?",
                        (now(), str(exc)[:500], translate.take_notes(), rid))
        return {"step": step.name, "error": str(exc)}


def beat(state: str) -> None:
    p = config.path("state", "heartbeat.json")
    p.write_text(json.dumps({"at": now(), "state": state}), encoding="utf-8")


def once(con, s: dict | None = None) -> list[dict]:
    """One pass: run every due step (heavy ones only when allowed). Returns what ran."""
    s = s or config.load_settings()
    if paused():
        beat("paused")
        return []
    out = []
    allowed, held, paused_gpu = None, False, False
    for step in STEPS:
        if step.name not in FRESH and out and out[-1]["step"] not in FRESH:
            out += fresh(con, s)       # a long step (a model run can take 10 minutes) does not hold back new articles
        if not due(con, step, s):
            continue
        if step.heavy:
            if allowed is None:
                allowed = heavy_allowed(s)
            if not allowed:
                held = True
                continue
            if step.name in MODEL_STEPS and gpu.paused():
                paused_gpu = True
        beat(f"running {step.name}")
        out.append(run_step(con, step, s))
    beat("waiting")
    note_pass(held, paused_gpu)
    return out


FRESH = ("collect", "fast")           # new articles in and tagged: run again between other steps whenever due


def fresh(con, s: dict) -> list[dict]:
    out = []
    for step in STEPS:
        if step.name in FRESH and due(con, step, s):
            beat(f"running {step.name}")
            out.append(run_step(con, step, s))
    return out


MODEL_STEPS = {"translate", "slant", "events", "embed", "report_ai", "company", "trending_words"}


def note_pass(held: bool, paused_gpu: bool, at: datetime | None = None) -> None:
    """Count, per hour, worker passes in which a heavy step was due but held back (PC in use) or found the GPU
    paused by another program. The Pipeline page shows this as why the backlog did not move."""
    p = config.path("state", "heavy_waits.json")
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    h = (at or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H")
    r = d.setdefault(h, {"passes": 0, "held": 0, "paused": 0})
    r["passes"] += 1
    r["held"] += int(held)
    r["paused"] += int(paused_gpu)
    for k in sorted(d)[:-24 * 8]:  # keep 8 days
        d.pop(k)
    try:
        p.write_text(json.dumps(d), encoding="utf-8")
    except OSError:
        pass


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M")
    config.load_env()
    con = db.connect()
    db.migrate(con)
    try:
        print("Sources:", sources.sync(con))
    except ValueError as exc:
        print(f"The source list has a mistake: {exc}")
        raise SystemExit(1)
    gpu.GUARD.start()
    print(f"Newsdesk worker running. Data in {config.home()}. Ctrl+C to stop.")
    print(f"Other programs can pause its GPU use with {gpu.folder() / gpu.PAUSE}")
    try:
        while True:
            for r in once(con):
                log.info("%s: %s", r["step"], r.get("error") or f"{r['done']} done" + (f" ({r['note']})" if r.get("note") else ""))
            time.sleep(30)
    except KeyboardInterrupt:
        gpu.GUARD.stop()
        beat("stopped")
        print("Stopped.")


if __name__ == "__main__":
    main()
