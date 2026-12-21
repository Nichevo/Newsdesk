import json
from datetime import datetime, timedelta, timezone

import httpx
from fastapi.testclient import TestClient

from newsdesk import db, report, summary
from newsdesk.api import app
from test_score import build


def ai_model(answer):
    calls = []

    def handler(req):
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3.6:35b"}]})
        calls.append(json.loads(req.content))
        text = json.dumps(answer)
        return httpx.Response(200, text="\n".join([json.dumps({"message": {"content": text}, "done": False}),
                                                   json.dumps({"done": True})]))

    return httpx.Client(transport=httpx.MockTransport(handler)), calls


def build_this_week():
    """The test news, kept inside this week even when the tests run in the first hours of a Monday (UTC)."""
    build()
    start = report.week_start(datetime.now(timezone.utc)).isoformat(timespec="seconds")
    with db.opened() as con, con:
        con.execute("UPDATE articles SET seen_at=? WHERE seen_at<?", (start, start))
        con.execute("UPDATE articles SET published_at=? WHERE published_at<?", (start, start))


def test_week_bounds_and_labels():
    t = datetime(2026, 12, 20, 22, 0, tzinfo=timezone.utc)
    st = report.week_start(t)
    assert st.weekday() == 0 and st.hour == 0 and st <= t < st + timedelta(days=7)
    assert report.start_of(report.label(st)) == st


def test_this_week_so_far_then_written_up_once():
    build_this_week()
    now = datetime.now(timezone.utc)
    with db.opened() as con:
        so_far = report.build(con, report.week_start(now))
        assert not so_far["finished"] and so_far["totals"]["articles"] >= 18 and so_far["totals"]["stories"] >= 3
        top = so_far["top"][0]
        assert top["outlets"] >= 2 and top["this_week"] >= 2 and "sides" in top
        assert so_far["storylines"] and so_far["storylines"][0]["new"]   # nothing the week before
        assert so_far["themes"] is not None and so_far["countries"]
        later = report.week_start(now) + timedelta(days=7, hours=1)
        assert report.run(con, {}, later) == 1 and report.run(con, {}, later) == 0
        con.commit()
        kept = report.load(con, report.label(report.week_start(now)))
        assert kept["finished"] and kept["ai"] is None and [w["week"] for w in report.weeks(con)] == [kept["week"]]
        assert report.run(con, {"report_on": False}, later + timedelta(days=7)) == 0


def test_rising_needs_growth_and_quiet_needs_a_busy_past(monkeypatch):
    build_this_week()
    monkeypatch.setattr(report, "RISING_LEAST", 1)
    now = datetime.now(timezone.utc)
    with db.opened() as con:
        b = report.build(con, report.week_start(now))
        assert b["rising"] and all(r["new"] for r in b["rising"])
        # move every article three weeks back: the storylines were busy before and are quiet now
        monkeypatch.setattr(report, "QUIET_BEFORE", 1)
        con.execute("UPDATE articles SET seen_at=datetime(seen_at, '-14 days')")
        b = report.build(con, report.week_start(now))
        assert b["quiet"] and not b["top"] and not b["rising"]


def test_ai_write_up_added_once_and_marked():
    build_this_week()
    later = report.week_start() + timedelta(days=7, hours=1)
    c, calls = ai_model({"overview": "A busy week for Ukraine.", "points": ["Drones hit Kyiv"], "watch": ["Talks"]})
    with db.opened() as con:
        report.run(con, {}, later)
        con.commit()
        assert report.run_ai(con, {}, c) == 1 and report.run_ai(con, {}, c) == 0
        assert "Biggest stories" in calls[0]["messages"][1]["content"] and calls[0]["think"] is False
        week = report.weeks(con)[0]["week"]
        ai = report.load(con, week)["ai"]
        assert ai["overview"] == "A busy week for Ukraine." and ai["model"] == "qwen3.6:35b"
        con.commit()
        pkg = summary.build(con)
        assert pkg["week"]["week"] == week and pkg["week"]["ai"]["points"] == ["Drones hit Kyiv"]
        assert pkg["week"]["link"].endswith(f"/week/{week}")
    client = TestClient(app)
    r = client.get(f"/week/{week}")
    assert r.status_code == 200 and "AI (local)" in r.text and "A busy week for Ukraine." in r.text
    assert client.get("/week").status_code == 200 and "This week so far" in client.get("/week").text
    assert client.get("/api/week?week=2001-W01").status_code == 404
    assert client.get("/api/week?week=junk").status_code == 404


def test_unreadable_ai_answer_is_noted_not_retried():
    build_this_week()
    later = report.week_start() + timedelta(days=7, hours=1)
    c, calls = ai_model({"nothing": 1})
    with db.opened() as con:
        report.run(con, {}, later)
        assert report.run_ai(con, {}, c) == 1 and report.run_ai(con, {}, c) == 0 and len(calls) == 1
        b = report.load(con, report.weeks(con)[0]["week"])
        assert b["ai"] is None and "could not be read" in b["ai_failed"]
