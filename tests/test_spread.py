"""How news moves: first to report, likely campaigns, names suddenly linked."""
import json
from datetime import timedelta

from fastapi.testclient import TestClient

from newsdesk import db, spread
from newsdesk.api import app
from test_signs import NOW, art, iso, setup, story


def test_first_to_report_and_held_up():
    con = setup()
    with con:
        for k in range(3):
            sid = story(con, f"Story {k}", NOW - timedelta(days=k + 2), 6, "MLI")
            t0 = NOW - timedelta(days=k + 2)
            ids = [art(con, o, t0 + timedelta(hours=2 * i), f"Story {k}", (), sid) for i, o in
                   enumerate(["ml1", "us1", "uk1", "fr1", "de1", "in1"])]
            # the first outlet's claim: disputed in story 0 only
            con.execute("INSERT INTO claims(story_id, topic, kind, what, articles, outlets, first_said) VALUES (?,?,?,?,?,?,?)",
                        (sid, "death toll", "number", "12 dead", json.dumps([ids[0]]), '["ml1"]', iso(t0)))
            if k == 0:
                con.execute("INSERT INTO claims(story_id, topic, kind, what, value, articles, outlets, first_said) VALUES (?,?,?,?,?,?,?,?)",
                            (sid, "death toll", "number", "40 dead", 40, json.dumps([ids[1]]), '["us1"]', iso(t0)))
                con.execute("UPDATE claims SET value=12 WHERE what='12 dead' AND story_id=?", (sid,))
    rows = spread.first_to_report(con, now=NOW)
    assert rows[0]["outlet"] == "ml1" and rows[0]["first"] == 3 and rows[0]["hours_ahead"] == 8.0
    assert rows[0]["read"] == 3 and rows[0]["held_up"] == 67
    con.close()


def test_campaign_needs_state_outlets_fast_and_no_independent():
    con = setup()
    with con:
        con.execute("INSERT INTO outlets(id, name, country, ownership) VALUES ('cn1','CN1','CHN','state')")
        con.execute("INSERT INTO sources(id, outlet_id, kind, address, language) VALUES ('cn1.all','cn1','rss','x','zh')")
        sid = story(con, "Strike on base", NOW - timedelta(days=2), 5, "UKR")
        t0 = NOW - timedelta(days=2)
        state = [art(con, o, t0 + timedelta(hours=3 * i), "Instructors killed", (), sid) for i, o in enumerate(["ru1", "ru2", "cn1", "qa1"])]
        con.execute("INSERT INTO claims(story_id, topic, kind, what, articles, first_said) VALUES (?,?,?,?,?,?)",
                    (sid, "who was killed", "fact", "Western instructors killed", json.dumps(state), iso(t0)))
        # the same with an independent outlet carrying it a day later: confirmed, not a campaign
        sid2 = story(con, "Leader fled", NOW - timedelta(days=3), 5, "XXX")
        t1 = NOW - timedelta(days=3)
        ids = [art(con, o, t1 + timedelta(hours=i), "Leader fled", (), sid2) for i, o in enumerate(["ru1", "ru2", "qa1"])]
        ids.append(art(con, "us1", t1 + timedelta(hours=24), "Leader fled", (), sid2))
        con.execute("INSERT INTO claims(story_id, topic, kind, what, articles, first_said) VALUES (?,?,?,?,?,?)",
                    (sid2, "where is the leader", "fact", "Leader fled the country", json.dumps(ids), iso(t1)))
    rows = spread.campaigns(con, now=NOW)
    assert [r["what"] for r in rows] == ["Western instructors killed"]
    assert rows[0]["state_outlets"] == 4 and rows[0]["countries"] == 3 and rows[0]["hours"] == 6.0
    con.close()


def test_links_this_week_against_usual():
    con = setup()
    with con:
        con.execute("INSERT INTO entities(id, kind, name) VALUES ('org:nvidia','org','Nvidia')")
        for k in range(10):                                       # this week: 10 articles name both
            art(con, "us1", NOW - timedelta(days=1, hours=k), "Nvidia junta", ("org:nvidia", "person:junta"))
        for k in range(8):                                        # before: once a week
            art(con, "us1", NOW - timedelta(days=10 + 7 * k), "Nvidia junta", ("org:nvidia", "person:junta"))
            art(con, "us1", NOW - timedelta(days=10 + 7 * k), "x", ("country:USA",))
    rows = spread.links(con, now=NOW)
    assert rows[0]["a_name"] == "Nvidia" and rows[0]["articles"] == 10 and 1.0 <= rows[0]["usual"] <= 1.2 and rows[0]["times"] >= 8
    con.close()
    web = TestClient(app)
    r = web.get("/spread")
    assert r.status_code == 200 and "Who is linked with whom" in r.text and "Nvidia + person:junta" in r.text
