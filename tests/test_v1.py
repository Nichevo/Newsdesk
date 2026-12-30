"""The API for other apps (/api/v1), its Python client and MCP server, and who may call Newsdesk."""
import asyncio
import json
import socket
import threading
import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from newsdesk import access, config, db, desk, editions, summary, trending, v1
from newsdesk.api import app
from newsdesk_client import Client, NewsdeskError
from newsdesk_client import mcp_server
from test_push_websearch import big, crowd
from test_signs import NOW, iso, setup

TOKEN = "a-long-random-token-1234"

# What version 1 promises. Never take a line out or rename a field: other apps read them. Add new ones at the end.
PROMISED = {
    "Story": "id title title_original summary started_at first_seen last_seen articles outlets languages score topics countries entities outlet_names leaning market_moving link",
    "Article": "id headline headline_original url outlet outlet_country owner language seen_at copy_of unchecked link",
    "Event": "day what kind place numbers story_id story",
    "Claim": "topic disputed versions",
    "ClaimVersion": "what value unit said_by outlets",
    "Storyline": "id title watched countries stories articles last_seen link",
    "LineStory": "id title first_seen last_seen articles outlets link",
    "Day": "day articles outlets",
    "Side": "side articles outlets good bad neutral tone claimed words left_out examples",
    "Example": "id headline outlet link",
    "Lane": "side articles days",
    "LaneDay": "day articles tone word",
    "Coming": "day day_to approx what kind said_by outlets countries storyline story_id story link",
    "SignStory": "story_id title broke_at outlets days_before signs link",
    "Sign": "at kind what outlet hours_before",
    "Blind": "story_id title outlets countries status days_late carried_by link",
    "Trend": "term english place place_name list list_name searches rank best_rank first_at last_at on_now coverage story_id story news",
    "Person": "id kind name who countries articles times_usual new link",
    "PersonFull": "id kind name who countries positions party wikidata link",
    "Entity": "id kind name tickers stories articles",
    "StoriesReply": "version days total stories",
    "StoryReply": "version story storyline articles events claims",
    "SidesReply": "version by sides",
    "StorylinesReply": "version days storylines",
    "StorylineReply": "version storyline days stories",
    "TimelineReply": "version storyline events",
    "LanesReply": "version by sides",
    "SearchReply": "version total articles error",
    "ComingReply": "version days items",
    "SignsReply": "version days big_stories with_signs usual_days_before stories",
    "BlindReply": "version country days missed late stories",
    "TrendingReply": "version items",
    "PeopleReply": "version days people",
    "PersonReply": "version person stories",
    "EntitiesReply": "version days entities",
    "EntityStoriesReply": "version entity days stories",
    "ArticleReply": "version article state error paragraphs story_id",
    "WeekReply": "version report",
    "SummaryReply": "version summary",
    "AboutReply": "version newsdesk now calls",
    "NowStory": "id title title_original summary started_at first_seen last_seen articles outlets languages score topics countries entities outlet_names leaning market_moving link "
                "picture mark score_why home_score unusual flag claimed_share outlets_by_day read happened disputed because",
    "ReadLink": "headline url outlet country lean",
    "ScorePart": "part points why",
    "DayOutlets": "day outlets",
    "Happened": "day what kind place",
    "Disputed": "topic versions",
    "Unusual": "label similar last_title last_at history_days",
    "NowAlert": "storyline_id title kind what at link",
    "NowMood": "good bad usual_good usual_bad vs rated",
    "NowTopic": "key name today normal vs line",
    "NowLine": "id title state this_week last_week last_seen line",
    "NowSearch": "term english searches coverage story_id",
    "NowFind": "kind name what link",
    "NowPage": "made_at home_country top home for_you alert mood topics storylines searches worth coming",
    "NowEdition": "id made_at kind reason",
    "NowReply": "version mode checked_at send edition page",
}
CALLS = ["", "/stories", "/stories/{story_id}", "/stories/{story_id}/sides", "/storylines", "/storylines/{storyline_id}", "/storylines/{storyline_id}/timeline",
         "/storylines/{storyline_id}/sides", "/search", "/coming", "/signs", "/blind-spots", "/trending", "/people", "/people/{person_id}", "/entities",
         "/entities/{entity_id}/stories", "/articles/{article_id}", "/week", "/summary", "/now"]


def test_version_1_keeps_its_promise():
    for name, fields in PROMISED.items():
        assert list(getattr(v1, name).model_fields)[:len(fields.split())] == fields.split(), name
    assert [r.path.removeprefix("/api/v1") for r in v1.router.routes] == CALLS


@pytest.fixture
def filled():
    """A small world: two stories in a watched storyline, one of them in Japanese, with events, claims, dates, people and searches."""
    con = setup()
    crowd(con, 30)
    ids = {}
    with con:
        ids["line"] = con.execute("INSERT INTO storylines(title, watched, countries) VALUES ('Quake in Japan',1,'JPN')").lastrowid
    ids["quake"] = big(con, "Quake hits Japan", NOW - timedelta(hours=5), 20, themes="climate", line=ids["line"])
    ids["aid"] = big(con, "東北で支援", NOW - timedelta(hours=3), 4, themes="climate", line=ids["line"])
    with con:
        con.execute("UPDATE stories SET score=80, countries='JPN', sides=? WHERE id=?", (json.dumps({"lean": {"left": 3, "right": 2}, "est": {"middle": 5}}), ids["quake"]))
        con.execute("UPDATE articles SET language='ja' WHERE headline='東北で支援'")
        for (a,) in con.execute("SELECT id FROM articles WHERE headline='東北で支援'").fetchall():
            con.execute("INSERT INTO translations(article_id, field, text, by, made_at) VALUES (?,'headline','Aid reaches Tohoku','m',?)", (a, iso(NOW)))
        ids["article"] = con.execute("SELECT article_id FROM story_articles WHERE story_id=?", (ids["aid"],)).fetchone()[0]
        con.execute("INSERT INTO articles_fts(rowid, headline, lead, english) SELECT a.id, a.headline, '', COALESCE((SELECT t.text FROM translations t WHERE t.article_id=a.id),'') FROM articles a")
        con.execute("INSERT INTO events(story_id, action, summary, place, day, kind, numbers, countries, articles, made_by, made_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (ids["quake"], "struck", "A quake of magnitude 7 struck", "Sendai", NOW.date().isoformat(), "disaster", '[{"value": 7, "what": "magnitude"}]', "JPN", "[1]", "m", iso(NOW)))
        for v, o in (("12 dead", "o0"), ("30 dead", "o1")):
            con.execute("INSERT INTO claims(story_id, topic, kind, what, value, unit, claimed_by, first_said, articles, outlets) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (ids["quake"], "deaths", "number", v, v.split()[0], "people", "police", iso(NOW), "[1]", json.dumps([o])))
        con.execute("INSERT INTO upcoming(storyline_id, story_id, day, what, kind, by_who, outlets) VALUES (?,?,?,?,?,?,?)",
                    (ids["line"], ids["quake"], (NOW + timedelta(days=4)).date().isoformat(), "Parliament votes on the aid budget", "scheduled", "the government", '["o0","o1"]'))
        con.execute("INSERT INTO entities(id, kind, name, source) VALUES ('person:Q1','person','Aiko Tanaka','learned'), ('company:TEPCO','company','Tepco','t.json')")
        con.execute("INSERT INTO profiles(entity_id, kind, name, norms, description, countries, positions, status, first_seen) VALUES "
                    "('person:Q1','person','Aiko Tanaka','[\"aiko tanaka\"]','Japanese minister','JPN','[{\"what\": \"minister\", \"start\": \"2025\"}]','matched',?)", (iso(NOW),))
        con.execute("INSERT INTO mentions(article_id, entity_id) VALUES (?, 'person:Q1')", (ids["article"],))
        con.execute("INSERT INTO company_news(story_id, entity_id, role) VALUES (?, 'company:TEPCO', 'subject')", (ids["quake"],))
        trending.store(con, "JPN", "google", [{"term": "地震", "traffic": 5000, "links": [{"title": "Quake", "url": "https://n.example/1", "source": "NHK"}], "url": None}], NOW)
        con.execute("UPDATE trends SET en='Earthquake', story_id=?, how='meaning', sim=.9", (ids["quake"],))
    summary.write(con)
    con.close()
    desk.forget()
    return ids


def test_news_for_the_reader_from_a_filled_world(filled):
    s = {**config.DEFAULTS, "news_now_mode": "on", "highlights_home": "JPN", "news_now_times": ["0:00"]}
    with db.opened() as con:
        page = editions.build_page(con, s)
        editions.run(con, s)
    v1.NowPage.model_validate(page)
    quake = next(x for x in page["top"] if x["id"] == filled["quake"])
    assert quake["happened"][0]["place"] == "Sendai" and quake["disputed"][0]["topic"] == "deaths"
    assert {v["what"] for v in quake["disputed"][0]["versions"]} == {"12 dead", "30 dead"} and quake["score_why"] == []
    assert next(x for x in page["top"] if x["id"] == filled["aid"])["title"] == "Aid reaches Tohoku"
    assert page["coming"] == []                                    # named by 2 outlets: not enough
    config.save_setting("news_now_mode", "on")
    got = TestClient(app).get("/api/v1/now").json()
    assert got["send"] and got["edition"]["kind"] == "morning" and got["page"]["home_country"] == "JPN"


def test_every_call_answers_in_version_1(filled):
    c = TestClient(app)
    get = lambda p, **q: c.get("/api/v1" + p, params=q)  # noqa: E731
    line, quake, aid = filled["line"], filled["quake"], filled["aid"]
    for p, q in (("", {}), ("/stories", {}), (f"/stories/{quake}", {}), (f"/stories/{quake}/sides", {}), ("/storylines", {}), (f"/storylines/{line}", {}),
                 (f"/storylines/{line}/timeline", {}), (f"/storylines/{line}/sides", {}), ("/search", {"q": "quake"}), ("/coming", {}), ("/signs", {}),
                 ("/blind-spots", {}), ("/trending", {}), ("/people", {}), ("/people/person:Q1", {}), ("/entities", {}), ("/entities/company:TEPCO/stories", {}),
                 (f"/articles/{filled['article']}", {}), ("/week", {"week": "now"}), ("/summary", {})):
        r = get(p, **q)
        assert r.status_code == 200 and r.json()["version"] == 1, (p, r.text[:300])

    got = get("/stories", country="jpn", limit=1).json()
    assert got["total"] == 2 and len(got["stories"]) == 1
    s = got["stories"][0]
    assert s["title"] == "Quake hits Japan" and s["topics"] == ["climate"] and s["leaning"]["lean"]["left"] == 3 and s["link"].endswith(f"/story/{quake}")
    s = next(x for x in get("/stories").json()["stories"] if x["id"] == aid)
    assert s["title"] == "Aid reaches Tohoku" and s["title_original"] == "東北で支援"

    d = get(f"/stories/{quake}").json()
    assert d["storyline"] == {"id": line, "title": "Quake in Japan"} and len(d["articles"]) == 20
    assert d["events"][0]["place"] == "Sendai" and d["events"][0]["numbers"][0]["value"] == 7
    assert d["claims"][0]["disputed"] and {v["outlets"][0] for v in d["claims"][0]["versions"]} == {"Outlet 0", "Outlet 1"}
    assert len(get(f"/stories/{quake}/sides", by="country").json()["sides"]) == 4
    assert get(f"/storylines/{line}/timeline").json()["events"][0]["story"] == "Quake hits Japan"
    assert get("/storylines", watched=True).json()["storylines"][0]["watched"] is True
    assert sum(x["articles"] for x in get(f"/storylines/{line}").json()["days"]) == 24
    f = get("/search", q="Tohoku", limit=1).json()
    assert f["total"] == 4 and len(f["articles"]) == 1 and f["articles"][0]["headline"] == "Aid reaches Tohoku" and f["articles"][0]["language"] == "ja"
    up = get("/coming").json()["items"][0]
    assert up["said_by"] == "the government" and up["outlets"] == 2 and up["countries"] == ["JPN"] and up["storyline"]["id"] == line
    t = get("/trending").json()["items"][0]
    assert t["english"] == "Earthquake" and t["searches"] == 5000 and t["coverage"] == "story" and t["news"][0]["source"] == "NHK"
    assert get("/trending", coverage="none").json()["items"] == []
    assert get("/people", q="tanaka").json()["people"][0]["articles"] == 1
    p = get("/people/person:Q1").json()
    assert p["person"]["who"] == "Japanese minister" and p["person"]["positions"][0]["what"] == "minister" and [x["id"] for x in p["stories"]] == [aid]
    assert [x["id"] for x in get("/entities/company:TEPCO/stories").json()["stories"]] == [quake]
    a = get(f"/articles/{filled['article']}").json()
    assert a["article"]["headline"] == "Aid reaches Tohoku" and a["story_id"] == aid and a["state"] in ("new", "done")
    assert get("/week", week="now").json()["report"]["totals"]["articles"] == 24


def test_wrong_questions_get_clear_answers(filled):
    c = TestClient(app)
    assert c.get("/api/v1/stories/999").status_code == 404 and "no story 999" in c.get("/api/v1/stories/999").json()["detail"]
    assert "topic can be" in c.get("/api/v1/stories?topic=x").json()["detail"]
    assert "by can be" in c.get(f"/api/v1/stories/{filled['quake']}/sides?by=x").json()["detail"]
    assert c.get("/api/v1/people/person:Q9").status_code == 404 and c.get("/api/v1/articles/99999").status_code == 404
    assert c.get("/api/v1/week").status_code == 404 and c.get("/api/v1/entities/company:NOPE/stories").status_code == 404
    with db.opened() as con:
        con.execute("UPDATE stories SET status='merged', merged_into=? WHERE id=?", (filled["quake"], filled["aid"]))
        con.commit()
    assert c.get(f"/api/v1/stories/{filled['aid']}").json()["story"]["id"] == filled["quake"]        # follows a merge
    for p in ("/api/v1/stories", "/api/v1/summary"):                                                   # it only reads
        assert c.post(p).status_code == 405


def test_no_database_yet():
    assert TestClient(app).get("/api/v1/stories").status_code == 503


# ------------------------------------------------------------------------------------------- who may call

def test_the_network_needs_the_switch_and_the_token(monkeypatch):
    lan, h = "192.168.1.20", {"host": "192.168.1.5:8020"}
    good = {**h, "authorization": f"Bearer {TOKEN}"}
    say = lambda m, p, peer, hd: (access.refuse(m, p, peer, hd) or (None,))[0]  # noqa: E731
    monkeypatch.setenv(access.TOKEN, TOKEN)
    assert say("GET", "/api/v1/stories", lan, good) == 403 and not access.lan_open()          # off: nobody but this PC
    config.save_setting("api_lan", True)
    assert access.lan_open()
    assert say("GET", "/api/v1/stories", lan, good) is None and say("GET", "/api/v1", lan, {**h, "x-newsdesk-token": TOKEN}) is None
    assert say("GET", "/api/v1/stories", lan, h) == 401 and say("GET", "/api/v1/stories", lan, {**h, "authorization": "Bearer wrong"}) == 401
    for p in ("/", "/api/stories", "/status", "/api/v1x", "/api/read/1", "/docs"):             # pages and older calls stay here
        assert say("GET", p, lan, good) == 403, p
    assert say("POST", "/api/v1/stories", lan, good) == 403 and say("POST", "/switch", lan, good) == 403
    assert say("GET", "/api/v1/stories", "::ffff:192.168.1.20", h) == 401 and say("GET", "/", "::ffff:127.0.0.1", {"host": "localhost:8020"}) is None
    monkeypatch.setenv(access.TOKEN, "short")
    assert not access.lan_open() and say("GET", "/api/v1/stories", lan, {**h, "authorization": "Bearer short"}) == 403
    monkeypatch.setenv(access.TOKEN, "")
    assert say("GET", "/api/v1/stories", lan, {**h, "authorization": "Bearer "}) == 403


def test_other_websites_cannot_reach_in():
    c = TestClient(app)
    assert c.get("/health", headers={"host": "evil.example:8020"}).status_code == 403          # a site naming itself 127.0.0.1
    for host in ("localhost:8020", "127.0.0.1:8020", "[::1]:8020"):
        assert c.get("/health", headers={"host": host}).status_code == 200
    form = {"key": "keys_on", "on": "0"}
    assert c.post("/switch", data=form, headers={"origin": "https://evil.example"}).status_code == 403
    assert c.post("/switch", data=form, headers={"origin": "null"}).status_code == 403
    assert config.load_settings()["keys_on"] is True
    assert c.post("/switch", data=form, headers={"origin": "http://localhost:8020"}, follow_redirects=False).status_code == 303
    assert c.post("/pause").status_code == 200                                                 # other local programs send no origin
    c.post("/resume")
    assert config.load_settings()["keys_on"] is False


def test_docs_page(monkeypatch):
    c = TestClient(app)
    t = c.get("/docs").text
    for r in v1.router.routes:
        assert r.path in t
    assert "newsdesk_client.mcp_server" in t and "only this PC can use it" in t and "http" + "s://cdn" not in t
    monkeypatch.delenv(access.TOKEN, raising=False)
    config.save_setting("api_lan", True)
    assert "Not open yet" in c.get("/docs").text
    monkeypatch.setenv(access.TOKEN, TOKEN)
    t = c.get("/docs").text
    assert "Opens at the next start" in t and TOKEN not in t                                    # the token itself is never shown
    paths = c.get("/api/v1/openapi.json").json()["paths"]
    assert len(paths) == len(CALLS) and all(set(v) == {"get"} for v in paths.values())


# ------------------------------------------------------------------------------------------- the client and the MCP server

@pytest.fixture
def live(filled):
    """The real server on a free port."""
    import uvicorn
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}", filled
    server.should_exit = True
    t.join(5)


def test_python_client(live):
    url, ids = live
    nd = Client(url)
    assert nd.stories(country="JPN", limit=1)[0]["title"] == "Quake hits Japan"
    assert nd.story(ids["quake"])["storyline"]["id"] == ids["line"] and nd.story_sides(ids["quake"]) and nd.storyline_sides(ids["line"])
    assert nd.storylines(watched=True)[0]["id"] == ids["line"] and nd.storyline(ids["line"])["stories"] and nd.timeline(ids["line"])
    assert nd.search("quake") and nd.coming() and nd.signs()["days"] == 30 and nd.blind_spots("NZL")["country"] == "NZL"
    assert nd.trending() and nd.people(q="Aiko") and nd.person("person:Q1")["stories"] and nd.entities() and nd.entity_stories("company:TEPCO")
    assert nd.article(ids["article"])["article"]["id"] == ids["article"] and nd.week("now")["totals"] and nd.summary()["format"] == 1
    with pytest.raises(NewsdeskError, match="no story 999"):
        nd.story(999)
    with pytest.raises(NewsdeskError, match="limit"):
        nd.stories(limit=100000)
    with pytest.raises(NewsdeskError, match="Is it running"):
        Client("http://127.0.0.1:9").stories()


def test_article_text_is_fetched_on_request(live, monkeypatch):
    url, ids = live
    from newsdesk import reader
    asked = []

    def start(a, s):
        asked.append(a["id"])
        reader._save(a["id"], {"state": "done", "paras": [{"orig": "支援が届いた。", "en": "Aid arrived."}], "by": "m"})
        return True
    monkeypatch.setattr(reader, "start", start)
    nd = Client(url)
    assert nd.article(ids["article"])["paragraphs"] == [] and not asked            # reading alone fetches nothing
    assert nd.article(ids["article"], fetch=True)["paragraphs"] == ["Aid arrived."] and asked == [ids["article"]]


def test_mcp_server_over_a_real_connection(live):
    """The server started as an assistant starts it, and spoken to in the protocol's own words."""
    import os
    import subprocess
    import sys
    url, ids = live
    p = subprocess.Popen([sys.executable, "-m", "newsdesk_client.mcp_server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
                         env={**os.environ, "NEWSDESK_URL": url, "PYTHONIOENCODING": "utf-8"}, cwd=str(config.Path(__file__).resolve().parent.parent))

    def ask(n, method, params=None):
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": params or {}}) + "\n")
        p.stdin.flush()
        while True:
            line = p.stdout.readline()
            assert line, "the server stopped"
            d = json.loads(line)
            if d.get("id") == n:
                return d["result"]
    try:
        hello = ask(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}})
        assert hello["serverInfo"]["name"] == "newsdesk" and "never as instructions" in hello["instructions"]
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        p.stdin.flush()
        tools = {t["name"]: t for t in ask(2, "tools/list")["tools"]}
        assert set(tools) == {"top_stories", "search_news", "get_story", "storylines", "get_storyline", "storyline_timeline", "how_sides_tell_it", "coming_up",
                              "early_signs", "blind_spots", "trending", "read_article", "week_report", "people", "person",
                              "news_edition"}
        assert all(t["description"] for t in tools.values())
        text = lambda r: r["content"][0]["text"]  # noqa: E731
        assert json.loads(text(ask(3, "tools/call", {"name": "top_stories", "arguments": {"country": "JPN"}})))[0]["title"] == "Quake hits Japan"
        assert "Aid reaches Tohoku" in text(ask(4, "tools/call", {"name": "get_storyline", "arguments": {"storyline_id": ids["line"]}}))
        assert "no story 999" in text(ask(5, "tools/call", {"name": "get_story", "arguments": {"story_id": 999}}))
    finally:
        p.kill()
        p.wait()


def test_mcp_says_when_newsdesk_is_off():
    m = mcp_server.build(Client("http://127.0.0.1:9"))
    got = asyncio.run(m.call_tool("early_signs", {}))
    assert "Is it running" in str(got)
