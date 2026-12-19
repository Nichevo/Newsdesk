import json

import httpx
from fastapi.testclient import TestClient

from newsdesk import db, events, group, score
from newsdesk.api import app
from test_group import S, fake_embedder, setup_news


def fake_events_model():
    calls = []

    def handler(req):
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3.6:35b"}, {"name": "nomic-embed-text:latest"}]})
        body = json.loads(req.content)
        calls.append(body)
        arts = json.loads(body["messages"][1]["content"])["articles"]
        n = len(arts)
        out = {"events": [{"summary": "Something happened", "actor": "Someone", "action": "did it", "target": None,
                           "place": "Kyiv", "countries": ["UKR", "xx"], "day": "2026-12-18", "kind": "attack",
                           "numbers": [{"what": "dead", "value": "12", "unit": "people"}, {"what": "bad", "value": "lots"}],
                           "items": list(range(n)) + [99]}],
               "claims": [{"topic": "Death toll", "kind": "number", "what": "12 dead", "value": 12, "unit": "people",
                           "by": "officials", "items": [0]},
                          {"topic": "death toll", "kind": "number", "what": "40 dead", "value": 40, "unit": "people",
                           "by": "local medics", "items": [1]},
                          {"topic": "who fired", "kind": "blame", "what": "X fired", "by": "Y", "items": [0]},
                          {"topic": "weather", "kind": "made-up", "what": "It was cold", "items": []}]}
        text = json.dumps(out)
        lines = [json.dumps({"message": {"content": text[k:k + 50]}, "done": False}) for k in range(0, len(text), 50)]
        return httpx.Response(200, text="\n".join(lines + [json.dumps({"done": True})]))

    return httpx.Client(transport=httpx.MockTransport(handler)), calls


def build():
    setup_news()
    e, _ = fake_embedder()
    with db.opened() as con:
        group.embed(con, S, e)
        group.cluster(con, S)
        score.run(con, {})


def test_parse_checks_the_answer():
    got = events.parse('{"events":[{"summary":"A","kind":"weird","day":"yesterday","items":[0,5,"x"]}],'
                       '"claims":[{"what":"B","kind":"blame","items":[1]}, {"what":""}]}', 2)
    assert got["events"][0]["kind"] == "other" and got["events"][0]["day"] is None and got["events"][0]["items"] == [0]
    assert len(got["claims"]) == 1 and got["claims"][0]["topic"] == "b"
    assert events.parse("not json", 3) == {"events": [], "claims": []}


def test_reads_stories_and_shows_versions():
    build()
    c, calls = fake_events_model()
    with db.opened() as con:
        n = events.run(con, {"events_per_run": 10, "events_min_outlets": 3}, c)
        assert n == 4 and len(calls) == 4
        assert events.run(con, {"events_per_run": 10, "events_min_outlets": 3}, c) == 0   # nothing new to read
        sid = con.execute("SELECT id FROM stories WHERE title LIKE '%Kyiv%'").fetchone()[0]
        ev = events.for_story(con, sid)
        assert len(ev["events"]) == 1
        x = ev["events"][0]
        assert x["countries"] == "UKR" and x["numbers"] == [{"what": "dead", "value": 12.0, "unit": "people"}]
        assert len(x["articles"]) == 5
        assert set(ev["topics"]) == {"death toll", "who fired", "weather"}
        assert ev["disputed"] == ["death toll"]
        assert ev["topics"]["weather"][0]["kind"] == "fact"
        assert all(c["outlet_info"] for c in ev["topics"]["death toll"])
        # the story grows: it is read again and the old extraction replaced
        con.execute("UPDATE stories SET articles=articles*3 WHERE id=?", (sid,))
        con.commit()
        assert events.run(con, {"events_per_run": 10, "events_min_outlets": 3}, c) == 1
        assert con.execute("SELECT COUNT(*) FROM events WHERE story_id=?", (sid,)).fetchone()[0] == 1
        lid = con.execute("SELECT id FROM storylines WHERE key='ukraine'").fetchone()[0]
        assert events.storyline_timeline(con, lid, 3650)
    web = TestClient(app)
    r = web.get(f"/story/{sid}")
    assert "What happened" in r.text and "versions differ" in r.text and "local medics" in r.text
    r = web.get("/events?days=3650")
    assert r.status_code == 200 and "Something happened" in r.text
    assert web.get("/api/events?days=3650&kind=attack&country=UKR").json()
    assert web.get("/api/events?days=3650&kind=protest").json() == []
    assert "Timeline" in web.get(f"/storyline/{lid}").text
    assert web.get("/pipeline").status_code == 200


def test_spread_picks_every_outlet_before_repeating():
    build()
    with db.opened() as con:
        sid = con.execute("SELECT id FROM stories WHERE title LIKE '%Japan%'").fetchone()[0]
        arts = events.pick_articles(con, sid, 4)
        assert len(arts) == 4 and len({a["outlet_id"] for a in arts}) == 4


def test_paused_or_off():
    build()
    c, calls = fake_events_model()
    with db.opened() as con:
        assert events.run(con, {"events_on": False}, c) == 0 and not calls
