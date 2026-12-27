"""Likely interests: learned from what is opened, your choices, worldmodel's history, and For you."""
import json
from datetime import timedelta

from fastapi.testclient import TestClient

from newsdesk import config, group, interests
from newsdesk.api import app
from test_signs import NOW, V_STORY, iso, setup, story

import numpy as np


def news(con):
    """Sudan stories among many about the United States; one about dams; one that reads like the first."""
    with con:
        for e, k, n in (("country:SDN", "country", "Sudan"), ("country:NZL", "country", "New Zealand"), ("company:NVDA", "company", "Nvidia")):
            con.execute("INSERT INTO entities(id, kind, name, source) VALUES (?,?,?,?)", (e, k, n, "marketmonitor.json" if k == "company" else "names.json"))
        con.execute("UPDATE entities SET name='United States' WHERE id='country:USA'")
        ids = {"sudan1": story(con, "Talks on Sudan resume", NOW - timedelta(hours=20), 6, "SDN,USA"),
               "sudan2": story(con, "Aid reaches Darfur", NOW - timedelta(hours=9), 5, "SDN"),
               "like": story(con, "Mediators meet again in Jeddah", NOW - timedelta(hours=8), 4, "SAU"),
               "nvidia": story(con, "Nvidia opens a plant", NOW - timedelta(hours=7), 4, "TWN")}
        for i in range(40):
            ids[f"us{i}"] = story(con, f"Washington story {i}", NOW - timedelta(hours=5), 8, "USA")
        con.execute("INSERT INTO story_entities(story_id, entity_id, articles) VALUES (?,?,3)", (ids["nvidia"], "company:NVDA"))
        side = np.zeros(16, dtype=np.float32)
        side[1] = 1
        for k, v in (("sudan1", V_STORY), ("like", V_STORY * 0.95 + side * 0.2), ("nvidia", side)):
            con.execute("INSERT INTO vec.svec(story_id, v, n) VALUES (?,?,?)", (ids[k], group.pack32(v), 1))
        line = con.execute("INSERT INTO storylines(title, watched) VALUES ('War in Sudan', 1)").lastrowid
        con.execute("INSERT INTO storyline_stories(storyline_id, story_id) VALUES (?,?)", (line, ids["sudan1"]))
    return ids, line


def test_pages_that_count():
    p = interests.page_of
    assert p("/story/12", {}) == ("story", "12") and p("/who/person:kaja-kallas", {}) == ("who", "person:kaja-kallas")
    assert p("/stories", {"country": "sdn"}) == ("country", "SDN") and p("/stories", {"theme": "food"}) == ("topic", "food")
    assert p("/", {}) is None and p("/api/story/12", {}) is None and p("/stories", {}) is None and p("/story/check", {}) is None


def test_log_counts_a_page_once_in_half_an_hour():
    assert interests.opened("story", "5", NOW - timedelta(hours=2)) and not interests.opened("story", "5", NOW - timedelta(hours=1, minutes=45))
    assert interests.opened("story", "5", NOW) and interests.opened("story", "6", NOW)
    with interests.log_path().open("a") as f:
        f.write("broken\n")
    assert [r["id"] for r in interests.read_log()] == ["5", "5", "6"]


def test_profile_choices_and_forget():
    con = setup()
    ids, line = news(con)
    s = {**config.DEFAULTS, "worldmodel_user_folder": str(config.home() / "wm")}
    p = interests.profile(con, s, NOW)
    assert {r["key"] for r in p["interests"]} == {f"storyline:{line}", "app:marketmonitor.json"} and p["worldmodel"] is False
    for h, i in ((30, ids["sudan1"]), (20, ids["sudan2"]), (10, ids["us1"])):
        interests.opened("story", str(i), NOW - timedelta(hours=h))
    interests.opened("country", "SDN", NOW - timedelta(hours=1))
    (config.home() / "wm").mkdir()
    (config.home() / "wm" / "history.jsonl").write_text("".join(json.dumps(r) + "\n" for r in [
        {"id": "1", "at": iso(NOW - timedelta(days=1)), "kind": "view", "entity": "NZL"},
        {"id": "2", "at": iso(NOW - timedelta(days=1)), "kind": "view", "entity": "NZL,AUS"},
        {"id": "3", "at": iso(NOW - timedelta(days=1)), "kind": "indicator", "entity": "NZL"},
        {"id": "4", "at": iso(NOW - timedelta(days=1)), "kind": "page"}]) + "not json\n")
    p = interests.profile(con, s, NOW)
    by = {r["key"]: r for r in p["interests"]}
    assert by["country:SDN"]["points"] > 3 and by["country:SDN"]["why"] == "2 stories opened, page opened 1 time"
    assert by["country:NZL"]["why"] == "3 visits in worldmodel" and p["worldmodel"] is True
    assert "country:USA" not in by                      # one opening of something in nearly every story says little
    assert by[f"storyline:{line}"]["why"].startswith("you watch it") and by[f"storyline:{line}"]["name"] == "War in Sudan"
    # half after a month
    later = {r["key"]: r for r in interests.profile(con, s, NOW + timedelta(days=30))["interests"]}
    assert abs(later["country:SDN"]["points"] - by["country:SDN"]["points"] / 2) < 0.2
    interests.choose("country:SDN", "more")
    assert {r["key"]: r for r in interests.profile(con, s, NOW)["interests"]}["country:SDN"]["points"] > by["country:SDN"]["points"] * 1.9
    interests.choose("country:SDN", "not")
    p = interests.profile(con, s, NOW)
    assert [h["name"] for h in p["hidden"]] == ["Sudan"] and "country:SDN" not in {r["key"] for r in p["interests"]}
    assert interests.profile(con, s, NOW + timedelta(days=95))["hidden"] == []
    interests.choose("country:NZL", "keep")
    kept = {r["key"]: r for r in interests.profile(con, s, NOW + timedelta(days=400))["interests"]}
    assert kept["country:NZL"]["why"] == "kept by you"
    interests.forget()
    p = interests.profile(con, s, NOW)
    assert {r["key"] for r in p["interests"]} == {f"storyline:{line}", "app:marketmonitor.json"} and not p["hidden"] and not p["opened"]
    con.close()


def test_for_you_says_why():
    con = setup()
    ids, line = news(con)
    s = {**config.DEFAULTS, "worldmodel_user_folder": str(config.home())}
    interests.opened("story", str(ids["sudan1"]), NOW - timedelta(hours=1))
    interests.opened("country", "SDN", NOW - timedelta(hours=1))
    got = {r["id"]: r for r in interests.for_you(con, s, NOW)}
    assert ids["sudan1"] not in got                                      # opened already
    assert any("Sudan" in b for b in got[ids["sudan2"]]["because"])
    assert got[ids["like"]]["because"] == ["reads like “Talks on Sudan resume”, which you opened"]
    assert not any(ids[f"us{i}"] in got for i in range(40))
    assert ids["sudan2"] not in {r["id"] for r in interests.for_you(con, s, NOW, skip=[ids["sudan2"]])}
    assert interests.for_you(con, {**s, "interests_on": False}, NOW) == []
    con.close()


def test_pages():
    con = setup()
    ids, line = news(con)
    con.close()
    c = TestClient(app)
    assert "War in Sudan (you watch it)" in c.get("/").text               # nothing opened yet, one storyline watched
    c.get(f"/story/{ids['sudan1']}")
    c.get("/stories?country=SDN")
    c.get("/story/999999")
    assert [(r["kind"], r["id"]) for r in interests.read_log()] == [("story", str(ids["sudan1"])), ("country", "SDN")]
    r = c.get("/interests")
    assert r.status_code == 200 and "Sudan" in r.text and "Not an interest" in r.text and "Names from marketmonitor" in r.text
    assert c.post("/interests", data={"key": "country:SDN", "act": "not"}, follow_redirects=False).status_code == 303
    assert "Show again" in c.get("/interests").text
    c.post("/interests", data={"key": "country:SDN", "act": "clear"})
    assert any(x["title"] == "Aid reaches Darfur" for x in c.get("/api/for-you").json())
    r = c.get("/")
    assert "For you" in r.text and "Aid reaches Darfur" in r.text
    c.post("/switch", data={"key": "interests_on", "on": "0"})
    n = len(interests.read_log())
    c.get(f"/story/{ids['like']}")
    assert len(interests.read_log()) == n and "For you" not in c.get("/").text
    c.post("/interests", data={"act": "forget"})
    assert interests.read_log() == []
