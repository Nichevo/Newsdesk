"""Coming up (items pulled in the events call), did it happen, outlets' records, alerts on watched storylines."""
import json
from datetime import date, datetime, timedelta, timezone

import httpx
from fastapi.testclient import TestClient

from newsdesk import db, events, pipeline, summary, upcoming
from newsdesk.api import app
from test_signs import NOW, art, iso, setup, story


def fake_checker(result="happened"):
    calls = []

    def handler(req):
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3.6:35b"}]})
        body = json.loads(req.content)
        calls.append(json.loads(body["messages"][1]["content"]))
        text = json.dumps({"result": result, "why": "The vote was held and the bill passed", "items": [0, 9]})
        return httpx.Response(200, text="\n".join([json.dumps({"message": {"content": text}, "done": False}),
                                                   json.dumps({"done": True})]))
    return httpx.Client(transport=httpx.MockTransport(handler)), calls


def test_parse_ahead_needs_a_time():
    days = ["2026-12-10", "2026-12-12"]
    got = events.parse_ahead([
        {"what": "Vote on the budget", "kind": "scheduled", "day": "2026-12-16", "items": [0]},
        {"what": "Militia will close the port", "kind": "threat", "within_days": 14, "by": "militia", "items": [1, 7]},
        {"what": "Talks some day", "kind": "scheduled"},                       # no time: dropped
        {"what": "Old thing", "kind": "deadline", "day": "2025-01-01"},        # before the articles: dropped
        {"what": "Odd kind", "kind": "rumour", "day": "2026-12-20"},
    ], 2, days)
    assert [g["what"] for g in got] == ["Vote on the budget", "Militia will close the port", "Odd kind"]
    assert got[1]["day"] == "2026-12-26" and got[1]["approx"] and got[1]["items"] == [1] and got[2]["kind"] == "scheduled"


def _line(con, title="Budget fight", watched=1):
    return con.execute("INSERT INTO storylines(title, watched) VALUES (?,?)", (title, watched)).lastrowid


def _ahead(con, sid, items):
    arts = [{"id": art(con, o, NOW - timedelta(days=3), f"Budget story {o}", (), sid), "outlet_id": o, "seen_at": iso(NOW)}
            for o in ("us1", "uk1", "fr1")]
    events.save(con, {"id": sid, "articles": 3}, arts, {"events": [], "claims": [], "ahead": items}, "ollama:m:events-v2")
    return arts


def test_saved_merged_and_shown_as_a_range():
    con = setup()
    with con:
        lid = _line(con)
        a, b = story(con, "Budget A", NOW - timedelta(days=3), 3, "USA"), story(con, "Budget B", NOW - timedelta(days=2), 3, "USA")
        for sid in (a, b):
            con.execute("INSERT INTO storyline_stories(storyline_id, story_id) VALUES (?,?)", (lid, sid))
    d1 = (NOW + timedelta(days=3)).date().isoformat()
    d2 = (NOW + timedelta(days=5)).date().isoformat()
    with con:
        _ahead(con, a, [{"what": "Senate vote on the budget bill", "kind": "scheduled", "day": d1, "approx": False, "by": None, "items": [0, 1]}])
        _ahead(con, b, [{"what": "Budget bill vote in the Senate", "kind": "scheduled", "day": d2, "approx": False, "by": None, "items": [2]},
                        {"what": "Union threatens strike", "kind": "threat", "day": d2, "approx": True, "by": "union", "items": [0]}])
    rows = upcoming.ahead(con, 30)
    assert len(rows) == 2
    vote = next(r for r in rows if r["kind"] == "scheduled")
    assert vote["day_from"] == d1 and vote["day_to"] == d2 and vote["outlets"] == ["fr1", "uk1", "us1"]
    assert [r["kind"] for r in upcoming.ahead(con, 30, "threats")] == ["threat"]
    # read again: open items of that story are replaced, not added
    with con:
        _ahead(con, b, [])
    assert len(upcoming.ahead(con, 30)) == 1
    con.close()


def test_check_after_the_date_and_track_record():
    con = setup()
    with con:
        lid = _line(con)
        sid = story(con, "Budget", NOW - timedelta(days=10), 3, "USA")
        con.execute("INSERT INTO storyline_stories(storyline_id, story_id) VALUES (?,?)", (lid, sid))
        due = (NOW - timedelta(days=3)).date().isoformat()
        for k in range(3):
            con.execute("INSERT INTO upcoming(storyline_id, story_id, day, what, kind, outlets, made_by) VALUES (?,?,?,?,?,?,?)",
                        (lid, sid, due, f"Party will win vote {k}", "prediction", json.dumps(["us1"]), "m"))
        # nothing new since this one's date, long ago: closed as no news
        lone = story(con, "Summit", NOW - timedelta(days=40), 2, "FRA")
        con.execute("INSERT INTO upcoming(story_id, day, what, kind, outlets, made_by) VALUES (?,?,?,?,?,?)",
                    (lone, (NOW - timedelta(days=30)).date().isoformat(), "Old summit", "scheduled", "[]", "m"))
        con.execute("INSERT INTO upcoming(storyline_id, story_id, day, what, kind, made_by) VALUES (?,?,?,?,?,?)",
                    (lid, sid, (NOW + timedelta(days=1)).date().isoformat(), "Not due yet", "scheduled", "m"))
        art(con, "uk1", NOW - timedelta(days=1), "Bill passes after vote", (), sid)
    client, calls = fake_checker()
    n = upcoming.check(con, {"ollama_url": "http://x"}, client, NOW)
    assert n == 4 and len(calls) == 3 and calls[0]["headlines"][0]["h"] == "Bill passes after vote"
    st = {r["what"]: r for r in con.execute("SELECT * FROM upcoming")}
    assert st["Party will win vote 0"]["status"] == "happened" and "bill passed" in st["Party will win vote 0"]["outcome"]
    assert st["Old summit"]["status"] == "no_news" and st["Not due yet"]["status"] == "open"
    rec = upcoming.track_record(con)
    assert rec[0]["outlet"] == "us1" and rec[0]["checked"] == 3 and rec[0]["share"] == 100
    assert upcoming.check(con, {"ollama_url": "http://x"}, client, NOW) == 0
    con.close()


def test_unclear_waits_for_newer_news():
    con = setup()
    with con:
        sid = story(con, "Talks", NOW - timedelta(days=5), 3, "USA")
        con.execute("INSERT INTO upcoming(story_id, day, what, kind, made_by) VALUES (?,?,?,?,?)",
                    (sid, (NOW - timedelta(days=2)).date().isoformat(), "Talks resume", "scheduled", "m"))
        art(con, "uk1", NOW - timedelta(hours=5), "Talks: no word yet", (), sid)
    client, _ = fake_checker("unclear")
    assert upcoming.check(con, {"ollama_url": "http://x"}, client, NOW) == 0
    assert tuple(con.execute("SELECT status, checked_at IS NOT NULL FROM upcoming").fetchone()) == ("open", 1)
    con.close()


def test_alert_title_is_put_into_english():
    con = setup()
    with con:
        lid = _line(con, "Grève au port")
        sid = story(con, "Grève au port", NOW - timedelta(days=1), 3, "FRA")
        con.execute("INSERT INTO storyline_stories(storyline_id, story_id) VALUES (?,?)", (lid, sid))
        a = art(con, "us1", NOW - timedelta(hours=5), "Grève au port", (), sid)
        con.execute("UPDATE articles SET language='fr' WHERE headline='Grève au port'")
        con.execute("INSERT INTO alerts(storyline_id, kind, day, what, at) VALUES (?,?,?,?,?)",
                    (lid, "jump", NOW.date().isoformat(), "x", NOW.isoformat()))
    assert upcoming.recent_alerts(con)[0]["title"] == "Grève au port"      # not translated yet
    with con:
        art(con, "uk1", NOW - timedelta(hours=4), "Port strike", (), sid)
    assert upcoming.recent_alerts(con)[0]["title"] == "Port strike"        # an English headline in the same story
    with con:
        con.execute("INSERT INTO translations(article_id, field, by, text, made_at) VALUES (?,'headline','test','Strike at the port',?)", (a, NOW.isoformat()))
    assert upcoming.recent_alerts(con)[0]["title"] == "Strike at the port"
    assert upcoming.recent_alerts(con)[0]["link"].endswith(f"/storyline/{lid}")
    con.close()


def test_alerts_jump_worse_and_due():
    con = setup()
    with con:
        lid = _line(con, "Sudan war")
        quiet = _line(con, "Not watched", watched=0)
        sid = story(con, "Fighting", NOW - timedelta(days=30), 5, "SDN")
        other = story(con, "Other", NOW - timedelta(days=30), 5, "SDN")
        con.execute("INSERT INTO storyline_stories(storyline_id, story_id) VALUES (?,?)", (lid, sid))
        con.execute("INSERT INTO storyline_stories(storyline_id, story_id) VALUES (?,?)", (quiet, other))
        for k in range(1, 30):                     # 3 articles a day, mostly neutral, before this week
            for j in range(3):
                art(con, "us1", NOW - timedelta(days=k, hours=j), "Sudan", (), sid, tone=0 if k > 7 else -2)
                art(con, "us1", NOW - timedelta(days=k, hours=j), "Other", (), other)
        for j in range(15):                        # today: 15
            art(con, "uk1", NOW - timedelta(hours=1 + j % 20), "Sudan city falls", (), sid, tone=-2)
            art(con, "uk1", NOW - timedelta(hours=1 + j % 20), "Other big", (), other)
        con.execute("INSERT INTO upcoming(storyline_id, story_id, day, what, kind, made_by) VALUES (?,?,?,?,?,?)",
                    (lid, sid, (NOW + timedelta(days=1)).date().isoformat(), "Ceasefire deadline", "deadline", "m"))
    kinds = {a["kind"]: a for a in upcoming.find_alerts(con, NOW)}
    assert set(kinds) == {"jump", "worse", "due"} and all(a["storyline_id"] == lid for a in kinds.values())
    assert kinds["jump"]["what"] == "about 5 times as many articles as on a usual day (15 in the last 24 hours)"
    assert "up from 3% before" in kinds["worse"]["what"] and "->" not in kinds["worse"]["what"]
    assert "Ceasefire deadline" in kinds["due"]["what"]
    assert upcoming.run_alerts(con, {}, NOW) == 3 and upcoming.run_alerts(con, {}, NOW) == 0
    con.close()
    s = summary.build(db.connect())
    assert len(s["alerts"]) == 3 and s["upcoming"][0]["what"] == "Ceasefire deadline" and s["upcoming"][0]["kind"] == "deadline"
    assert isinstance(s["upcoming"][0]["countries"], list)


def test_pages():
    con = setup()
    with con:
        lid = _line(con, "Budget fight", watched=0)
        sid = story(con, "Budget", NOW - timedelta(days=3), 3, "USA")
        con.execute("INSERT INTO storyline_stories(storyline_id, story_id) VALUES (?,?)", (lid, sid))
        con.execute("INSERT INTO upcoming(storyline_id, story_id, day, what, kind, made_by, outlets) VALUES (?,?,?,?,?,?,?)",
                    (lid, sid, (NOW + timedelta(days=2)).date().isoformat(), "Senate vote", "scheduled", "m", '["us1"]'))
        con.execute("INSERT INTO upcoming(storyline_id, story_id, day, what, kind, made_by, status, outcome) VALUES (?,?,?,?,?,?,?,?)",
                    (lid, sid, (NOW - timedelta(days=2)).date().isoformat(), "Strike", "threat", "m", "did_not_happen", "No strike"))
        art(con, "us1", NOW, "Budget news", (), sid)
    con.close()
    web = TestClient(app)
    r = web.get("/coming")
    assert r.status_code == 200 and "Senate vote" in r.text and "did not happen" in r.text and "No strike" in r.text
    assert "Senate vote" not in web.get("/coming?group=threats").text
    r = web.get(f"/storyline/{lid}")
    assert "Watch this storyline" in r.text and "Senate vote" in r.text
    r = web.post(f"/storyline/{lid}/watch", data={"on": "1"}, follow_redirects=False)
    assert r.status_code == 303
    assert "Watched: stop" in web.get(f"/storyline/{lid}").text
    r = web.get("/")
    assert r.status_code == 200 and "Senate vote" in r.text
    assert web.get("/api/upcoming?days=7").json()["ahead"][0]["what"] == "Senate vote"
    with db.opened() as c:
        st = {x["key"]: x for x in pipeline.now_counts(c)}
        assert st["outcomes"]["done"] == 1 and st["outcomes"]["waiting"] == 0
