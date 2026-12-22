import json

import httpx
from fastapi.testclient import TestClient

from newsdesk import db, events, group, score, summary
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
    assert events.parse("not json", 3) == {"events": [], "claims": [], "ahead": []}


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
        st = summary.build(con)["stories"].get(str(sid))       # the summary carries where it happened, for maps
        assert st and st["events"][0]["place"] == "Kyiv" and st["events"][0]["countries"] == ["UKR"]
        assert st["events"][0]["what"] == "Something happened" and st["events"][0]["reports"] == 5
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


def test_days_checked_against_article_dates():
    days = ["2026-12-18", "2026-12-19"]
    assert events.fix_day("2024-12-18", days) == "2026-12-18"       # guessed year moved to the articles' year
    assert events.fix_day("2026-12-17", days) == "2026-12-17"
    assert events.fix_day("2019-05-01", days) is None              # far away: dropped
    assert events.parse('{"events":[{"summary":"A","day":"2024-12-18"}]}', 1, days)["events"][0]["day"] == "2026-12-18"


def _v(kind, what, value=None, unit=None, lands=("USA",)):
    return {"kind": kind, "what": what, "value": value, "unit": unit, "outlet_info": [{"country": x} for x in lands]}


def test_versions_differ_by_unit_and_year():
    # sentence lengths: exact, compared in months
    assert events.differ([_v("number", "35 years 4 months", 424, "months"), _v("number", "425 months", 425, "months")])
    assert not events.differ([_v("number", "35 years", 35, "years"), _v("number", "420 months", 420, "months")])
    # money: different currencies are not compared; an Australian outlet's dollars are not US dollars
    assert not events.differ([_v("number", "fine", 1.9, "EUR billion"), _v("number", "fine", 2.4, "USD billion")])
    assert not events.differ([_v("number", "won", 400000, "USD"), _v("number", "won", 560000, "$?", ("AUS",))])
    assert not events.differ([_v("number", "won", 400000, "USD"), _v("number", "won", 560000, "USD", ("AUS",))])
    assert events.differ([_v("number", "won", 400000, "USD"), _v("number", "won", 560000, "$?", ("USA",))])
    # years named for the same thing
    assert events.differ([_v("forecast", "Meeting with Kim in 2025"), _v("forecast", "Meeting with Kim in 2027")])
    assert not events.differ([_v("forecast", "Meeting in 2027"), _v("forecast", "Meeting next year, in 2027")])
    assert not events.differ([_v("fact", "2000 troops stay"), _v("fact", "2500 troops leave")])
    # the same thing in different units lands on one topic
    assert events.topic_key("Sentence (years)") == events.topic_key("sentence in months") == "sentence"


def test_prompt_has_dates_and_old_prompts_are_read_again():
    build()
    c, calls = fake_events_model()
    with db.opened() as con:
        assert events.run(con, {"events_per_run": 1, "events_min_outlets": 3}, c) == 1
        system = calls[0]["messages"][0]["content"]
        assert "Today is 20" in system and "acquitted" in system
        assert all(a["date"] for a in json.loads(calls[0]["messages"][1]["content"])["articles"])
        before = len(events.waiting(con, {"events_min_outlets": 3}, 10))
        con.execute("UPDATE events SET method_version=1")
        con.commit()
        assert len(events.waiting(con, {"events_min_outlets": 3}, 10)) == before + 1


def test_one_context_size_so_the_model_stays_loaded():
    """Events, slant and translation ask for the same context size and keep-alive: Ollama reloads the
    model whenever the context size changes, which was most of the time these steps took."""
    from newsdesk import config, translate
    build()
    c, calls = fake_events_model()
    with db.opened() as con:
        events.run(con, {"events_per_run": 1, "events_min_outlets": 3}, c)
    body = calls[0]
    assert body["options"]["num_ctx"] == translate.CTX and body["think"] is False
    assert body["keep_alive"] == config.DEFAULTS["model_keep_alive"]
    c, calls = fake_events_model()
    with db.opened() as con:
        events.run(con, {"events_per_run": 1, "events_min_outlets": 3, "events_think": True}, c)
    assert calls[0]["options"]["num_ctx"] == 2 * translate.CTX   # thinking needs room
