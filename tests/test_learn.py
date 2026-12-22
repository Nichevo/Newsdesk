"""People and organisations learned from the news: names from events and claims, Wikidata matches, pages, fixes."""
import json
from datetime import timedelta

import httpx
from fastapi.testclient import TestClient

from newsdesk import config, db, highlights, learn, names, summary, tidyups
from newsdesk.api import app
from test_signs import NOW, OUTLETS, art, iso, setup, story

QID = "http://www.wikidata.org/entity/"


def test_names_and_titles():
    assert learn.split_role("Defence Minister Jane Example") == ("Jane Example", "defence minister")
    assert learn.split_role("Jane Example, the defence minister") == ("Jane Example", "the defence minister")
    assert learn.split_role("US President Donald Trump") == ("Donald Trump", "us president")
    assert learn.split_role("Hamas") == ("Hamas", None)
    assert learn.split_role("local officials") is None and learn.split_role("12 soldiers") is None
    assert learn.fold("The Ministry of Défense") == "ministry of defense"
    assert learn.guess_kind("Unity Party") == "org" and learn.guess_kind("Jane Example") == "person"


def build(con):
    """Jane Example named in 3 stories (10 outlets), said a claim; a one-off bystander; a country name."""
    with con:
        sids = []
        for k in range(3):
            sid = story(con, f"Border talks {k}", NOW - timedelta(days=3 - k), 10, "MLI")
            sids.append(sid)
            for i, (oid, *_r) in enumerate(OUTLETS[:10]):
                art(con, oid, NOW - timedelta(days=3 - k, hours=-i), f"Jane Example on border talks {k}", (), sid)
            con.execute("INSERT INTO events(story_id, actor, action, target) VALUES (?,?,?,?)",
                        (sid, "Defence Minister Jane Example", "said troops stay", "Mali" if k else "Farmer Bob Smith"))
        con.execute("INSERT INTO claims(story_id, topic, kind, what, claimed_by, articles, first_said) VALUES (?,?,?,?,?,?,?)",
                    (sids[0], "troops", "fact", "Troops will stay until the deal", "Jane Example", "[]", iso(NOW)))
    return sids


def wikidata(asked):
    def handler(req):
        q = dict(httpx.QueryParams(req.content.decode()))["query"]
        asked.append(q)
        if "wikibase:sitelinks" in q:
            row = lambda qid, desc, iso3, links, typ: {"name": {"value": "Jane Example"}, "item": {"value": QID + qid},  # noqa: E731
                                                       "label": {"value": "Jane Example"}, "desc": {"value": desc},
                                                       "links": {"value": str(links)}, "type": {"value": QID + typ},
                                                       "iso3": {"value": iso3}, "born": {"value": "1968-04-01T00:00:00Z"}}
            return httpx.Response(200, json={"results": {"bindings": [
                row("Q1", "American actress", "USA", 40, "Q5"),
                row("Q2", "Malian politician", "MLI", 12, "Q5")]}})
        return httpx.Response(200, json={"results": {"bindings": [
            {"item": {"value": QID + "Q2"}, "posLabel": {"value": "Minister of Defence"}, "start": {"value": "2024-01-01T00:00:00Z"},
             "partyLabel": {"value": "Unity Party"}}]}})
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_collect_match_and_tag():
    con = setup()
    build(con)
    assert learn.collect(con, NOW) >= 4
    assert learn.collect(con, NOW) == 0                                  # only new events and claims
    cands = {c["norm"]: c for c in learn.candidates(con, NOW)}
    assert "jane example" in cands and "bob smith" not in cands and "mali" not in cands   # one story; a country
    asked = []
    assert learn.lookup(con, {}, wikidata(asked), NOW) == 1 and len(asked) == 2
    assert learn.lookup(con, {}, wikidata(asked), NOW) == 0 and len(asked) == 2           # weekly
    p = learn.profile(con, "person:Q2")                                  # the Malian, not the better known actress
    assert p["description"] == "Malian politician" and p["countries"] == ["MLI"] and p["born"] == "1968"
    assert p["positions"][0] == {"what": "Minister of Defence", "start": "2024", "end": None} and p["party"] == "Unity Party"
    assert p["roles"][0] == ("defence minister", 3)
    learn.write_names(con)
    e = next(x for x in names.load_entities() if x["id"] == "person:Q2")
    assert e["source"] == "learned" and "Jane Example" in e["names"]["en"]
    # not this person: gone, and never matched again
    with con:
        assert learn.reject(con, "person:Q2")
    assert learn.profile(con, "person:Q2") is None
    assert con.execute("SELECT result FROM name_lookups WHERE norm='jane example'").fetchone()[0] == "rejected"
    assert learn.lookup(con, {}, wikidata(asked), NOW + timedelta(days=8)) == 0
    con.close()


def test_unmatched_public_figure_kept():
    con = setup()
    with con:
        for k in range(3):
            sid = story(con, f"Raid {k}", NOW - timedelta(days=20 - 9 * k), 6, "MLI")
            for oid, *_r in OUTLETS[:6]:
                art(con, oid, NOW - timedelta(days=20 - 9 * k), "Raid", (), sid)
            con.execute("INSERT INTO events(story_id, actor, action) VALUES (?,?,?)", (sid, "Commander Abu Example", "led a raid"))
    learn.collect(con, NOW)
    empty = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"results": {"bindings": []}})))
    assert learn.lookup(con, {}, empty, NOW) == 0
    assert learn.keep_unmatched(con, NOW) == 1
    p = learn.profile(con, "person:n-abu-example")
    assert p["status"] == "unmatched" and p["roles"][0][0] == "commander" and p["countries"] == ["MLI"]
    con.close()


def test_pages_new_face_summary_and_fixes():
    con = setup()
    sids = build(con)
    learn.collect(con, NOW)
    learn.lookup(con, {}, wikidata([]), NOW)
    with con:
        con.execute("INSERT INTO entities(id, kind, name, source) VALUES ('person:Q2','person','Jane Example','learned')")
        for sid in sids:                     # tagged by the finder: on the story and its articles
            con.execute("INSERT INTO story_entities(story_id, entity_id, articles) VALUES (?,?,?)", (sid, "person:Q2", 10))
            for (aid,) in con.execute("SELECT article_id FROM story_articles WHERE story_id=?", (sid,)).fetchall():
                con.execute("INSERT INTO mentions(article_id, entity_id) VALUES (?,?)", (aid, "person:Q2"))
    got = highlights.collect(con, NOW - timedelta(days=7), NOW + timedelta(minutes=1), {"highlights_kinds": ["newface"]})
    assert got["kinds"] and got["kinds"][0]["items"][0]["name"] == "Jane Example" and got["kinds"][0]["items"][0]["outlets"] == 10
    assert summary.build(con)["people"]["MLI"][0]["name"] == "Jane Example"
    con.close()
    web = TestClient(app)
    r = web.get("/people")
    assert r.status_code == 200 and "Jane Example" in r.text and "Malian politician" in r.text
    r = web.get("/who/person:Q2")
    assert r.status_code == 200 and "Minister of Defence" in r.text and "defence minister (3)" in r.text
    assert "Troops will stay" in r.text and "Border talks" in r.text
    assert "Jane Example" in web.get(f"/story/{sids[0]}").text
    assert web.get("/who/person:Q404").status_code == 404
    r = web.post("/who/person:Q2/fix", data={"act": "merge", "other": "/who/person:n-jane"}, follow_redirects=False)
    assert r.status_code == 303 and tidyups.pending("person_merge")[0]["other"] == "person:n-jane"
    web.post("/who/person:Q2/fix", data={"act": "reject"}, follow_redirects=False)
    with db.opened() as con:
        tidyups.apply_requests(con)
        assert learn.profile(con, "person:Q2") is None
    assert json.loads(config.path("state", "learned_entities.json").read_text())["entities"] == []


def test_places_and_named_things():
    con = setup()
    with con:
        for k in range(3):
            sid = story(con, f"Fighting near Kidal {k}", NOW - timedelta(days=3 - k), 10, "MLI")
            for i, (oid, *_r) in enumerate(OUTLETS[:10]):
                art(con, oid, NOW - timedelta(days=3 - k, hours=-i), f"Kidal fighting {k}", (), sid)
            con.execute("INSERT INTO events(story_id, actor, action, target) VALUES (?,?,?,?)",
                        (sid, "Operation Desert Example", "struck", "Kidal"))
    learn.collect(con, NOW)

    def handler(req):
        q = dict(httpx.QueryParams(req.content.decode()))["query"]
        if "wikibase:sitelinks" not in q:
            return httpx.Response(200, json={"results": {"bindings": []}})
        row = lambda name, qid, desc, typ, coord=None: {  # noqa: E731
            "name": {"value": name}, "item": {"value": QID + qid}, "label": {"value": name}, "desc": {"value": desc},
            "links": {"value": "20"}, "type": {"value": QID + typ}, "iso3": {"value": "MLI"},
            **({"coord": {"value": coord}} if coord else {})}
        return httpx.Response(200, json={"results": {"bindings": [
            row("Kidal", "Q7", "town in northern Mali", "Q3957", "Point(1.41 18.44)"),
            row("Operation Desert Example", "Q8", "military operation in Mali", "Q645883")]}})
    wd = httpx.Client(transport=httpx.MockTransport(handler))
    assert learn.lookup(con, {"learn_kinds": ["person", "org"]}, wd, NOW) == 0      # switched off: neither is kept
    con.execute("DELETE FROM name_lookups")
    assert learn.lookup(con, {}, wd, NOW, force=True) == 2                              # on by default now
    p = learn.profile(con, "place:Q7")
    assert p["kind"] == "place" and (p["lat"], p["lon"]) == (18.44, 1.41)
    assert learn.profile(con, "thing:Q8")["kind"] == "thing"
    with con:
        con.execute("INSERT INTO entities(id, kind, name, source) VALUES ('place:Q7','place','Kidal','learned')")
        for (aid,) in con.execute("SELECT id FROM articles").fetchall():
            con.execute("INSERT INTO mentions(article_id, entity_id) VALUES (?,?)", (aid, "place:Q7"))
    assert "MLI" not in summary.build(con)["people"]        # places stay out of the people part
    con.close()
    web = TestClient(app)
    r = web.get("/people")
    assert r.status_code == 200 and "Places in the news" in r.text and "<circle" in r.text and "Kidal: 30 articles" in r.text
    r = web.get("/who/place:Q7")
    assert r.status_code == 200 and "openstreetmap.org/?mlat=18.4400" in r.text and "<circle" in r.text
