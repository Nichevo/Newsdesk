"""Trending searches: reading the lists, place over time, matching to stories, searched but not covered."""
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from newsdesk import collect, config, db, group, highlights, summary, trending
from newsdesk.api import app
from test_group import S, fake_embedder, setup_news


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(collect, "polite_wait", lambda url: None)


def feed(items):
    rows = "".join(
        f"<item><title>{t}</title><ht:approx_traffic>{n}</ht:approx_traffic><pubDate>Sun, 27 Dec 2026 10:00:00 -0800</pubDate>" + "".join(
            f"<ht:news_item><ht:news_item_title>{h}</ht:news_item_title><ht:news_item_url>{u}</ht:news_item_url>"
            f"<ht:news_item_source>{src}</ht:news_item_source></ht:news_item>" for h, u, src in news) + "</item>" for t, n, news in items)
    return (f'<?xml version="1.0" encoding="UTF-8"?><rss xmlns:atom="http://www.w3.org/2005/Atom" xmlns:ht="https://trends.google.com/trending/rss" '
            f'version="2.0"><channel><title>Daily Search Trends</title>{rows}</channel></rss>').encode()


NZ = [("dam collapse", "2000+", [("Dam gives way in the north, hundreds leave as floods spread", "https://elsewhere.example/dam", "Elsewhere")]),
      ("earthquake", "20,000+", [("Strong quake off Japan", "https://x/0?utm_source=trends", "X")]),
      ("rockets vs thunder", "50K+", [("Rockets beat Thunder in overtime", "https://sport.example/1", "Sport")])]


def web(google=NZ, china=None, refuse=(), calls=None):
    calls = calls if calls is not None else []

    def handler(req):
        calls.append(str(req.url))
        if req.url.host == "trends.google.com":
            if "google" in refuse:
                return httpx.Response(429)
            return httpx.Response(200, content=feed(google if req.url.params["geo"] == "NZ" else []))
        if "china" in refuse:
            return httpx.Response(403)
        items = (china or {}).get(req.url.params["id"], [])
        return httpx.Response(200, json={"status": "success", "id": req.url.params["id"], "items": [
            {"id": str(i), "title": t, "url": f"https://s.example/{i}"} for i, t in enumerate(items)]})
    return httpx.Client(transport=httpx.MockTransport(handler)), calls


def settings(**kw):
    return {**config.DEFAULTS, "trending_countries": ["NZL"], "trending_china_on": False, **S, **kw}


def ready():
    setup_news()
    con = db.connect()
    client, _ = fake_embedder()
    group.embed(con, settings(), client=client)
    group.run(con, settings())
    return con, client


def test_numbers_and_feed():
    assert [trending.traffic(t) for t in ("2,000+", "20K+", "1M+", "", None, "many")] == [2000, 20000, 1_000_000, None, None, None]
    got = trending.parse_google(feed(NZ))
    assert [g["term"] for g in got] == ["rockets vs thunder", "earthquake", "dam collapse"]        # most searched first
    assert got[1]["links"][0]["source"] == "X"
    assert trending.parse_google(b"<html>Sorry</html>") == [] and trending.parse_google(b"") == []
    assert trending.is_fun("rockets vs thunder") and not trending.is_fun("general election", "Party leaders debate")


def test_store_keeps_the_way_it_moved():
    with db.opened() as con:
        db.migrate(con)
        t0 = datetime.now(timezone.utc) - timedelta(hours=30)
        it = lambda *terms: [{"term": t, "traffic": 1000 * (9 - i), "links": [], "url": None} for i, t in enumerate(terms)]  # noqa: E731
        with con:
            assert trending.store(con, "NZL", "google", it("a", "b", "c"), t0) == 3
            assert trending.store(con, "NZL", "google", it("b", "A", "a"), t0 + timedelta(hours=2)) == 0      # any case; twice on a list counts once
            trending.store(con, "NZL", "google", it("b"), t0 + timedelta(hours=4))
        r = {x["term"]: x for x in con.execute("SELECT * FROM trends")}
        assert r["b"]["best_rank"] == 1 and [p for _, p in json.loads(r["b"]["path"])] == [2, 1] and r["b"]["on_now"] == 1
        assert r["a"]["on_now"] == 0 and r["a"]["best_rank"] == 1 and r["a"]["rank"] == 2 and r["a"]["traffic"] == 9000
        with con:                                                       # back after more than a day: a new spell
            assert trending.store(con, "NZL", "google", it("a"), t0 + timedelta(hours=29)) == 1


def test_run_matches_and_rests_after_a_refusal():
    con, ollama = ready()
    with con:                                                           # Google's news link is an article of ours
        con.execute("UPDATE articles SET url_key=? WHERE id=(SELECT id FROM articles WHERE headline LIKE '%Japan%' LIMIT 1)", (collect.url_key("https://x/0"),))
    http, calls = web()
    assert trending.run(con, settings(), http, ollama) == 3
    rows = {r["term"]: r for r in trending.latest(con, "NZL", fun=True)}
    assert rows["earthquake"]["cover"] == "story" and rows["earthquake"]["how"] == "link" and "Japan" in rows["earthquake"]["story"]
    assert rows["dam collapse"]["cover"] == "none" and rows["rockets vs thunder"]["fun"]
    assert [r["term"] for r in trending.latest(con, "NZL")] == ["earthquake", "dam collapse"]       # sport hidden
    n = len(calls)
    trending.run(con, settings(), http, ollama)
    assert len(calls) == n                                              # not due again yet
    now = datetime.now(timezone.utc)
    window = ((now - timedelta(days=1)).isoformat(timespec="seconds"), (now + timedelta(minutes=1)).isoformat(timespec="seconds"))
    assert [r["term"] for r in trending.uncovered(con, *window)] == ["dam collapse"]
    # a refusal rests the whole site for a day, the other site goes on
    with con:
        con.execute("DELETE FROM trend_lists")
    http, calls = web(refuse=("google",), china={"weibo": ["东京地震"]})
    trending.run(con, settings(trending_countries=["NZL", "AUS"], trending_china_on=True), http, ollama)
    assert sum("trends.google" in c for c in calls) == 1 and sum("id=weibo" in c for c in calls) == 1
    assert {r["place"]: r["error"] for r in trending.state(con) if r["error"] and r["list"] == "google"} == {"NZL": "HTTP 429"}
    trending.run(con, settings(trending_countries=["NZL", "AUS"]), http, ollama)
    assert sum("trends.google" in c for c in calls) == 1
    assert trending.run(con, settings(trending_on=False), http, ollama) == 0
    con.close()


def test_match_by_meaning_waits_for_english():
    con, ollama = ready()
    http, _ = web(google=[], china={"weibo": ["东京地震", "电影票房"]})
    s = settings(trending_countries=[], trending_china_on=True)
    trending.run(con, s, http, ollama)
    assert {r["cover"] for r in trending.latest(con)} == {"waiting"}    # an English-only embedding model waits for the English
    now = datetime.now(timezone.utc)
    window = ((now - timedelta(days=1)).isoformat(timespec="seconds"), (now + timedelta(minutes=1)).isoformat(timespec="seconds"))
    assert trending.uncovered(con, *window) == []

    def model(req):
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3.6:35b"}]})
        items = json.loads(json.loads(req.content)["messages"][-1]["content"])
        items = items if isinstance(items, list) else items["items"]
        en = {"东京地震": "Japan earthquake", "电影票房": "Box office of the new film"}
        text = json.dumps({"items": [{"i": x["i"], "h": en[x["h"]], "l": "", "k": "news" if "Japan" in en[x["h"]] else "show"} for x in items]})
        return httpx.Response(200, text="\n".join([json.dumps({"message": {"content": text}, "done": False}), json.dumps({"done": True})]))
    assert trending.words(con, s, httpx.Client(transport=httpx.MockTransport(model))) == 2
    trending.match(con, s, ollama)
    rows = {r["term"]: r for r in trending.latest(con, fun=True)}
    assert rows["东京地震"]["english"] == "Japan earthquake" and rows["东京地震"]["cover"] == "story" and rows["东京地震"]["how"] == "meaning"
    assert rows["电影票房"]["fun"]
    con.close()


def test_pages_highlight_and_summary():
    con, ollama = ready()
    http, _ = web()
    trending.run(con, settings(), http, ollama)
    now = datetime.now(timezone.utc)
    with con:
        con.execute("UPDATE trends SET first_at=?", ((now - timedelta(hours=2)).isoformat(timespec="seconds"),))
    k = {x["kind"]: x for x in highlights.collect(con, now - timedelta(days=1), now + timedelta(minutes=1), config.load_settings())["kinds"]}["searched"]
    assert highlights.line(k, k["items"][0]) == ("dam collapse is a top search in New Zealand (2,000+ searches), but no story two or more outlets carry is about it")
    assert any(h["kind"] == "searched" and h["countries"] == ["NZL"] for h in summary.build(con)["highlights"]["items"])
    sid = next(r["story_id"] for r in trending.latest(con) if r["term"] == "earthquake")
    con.close()
    c = TestClient(app)
    r = c.get("/trending?place=NZL")
    assert r.status_code == 200 and "dam collapse" in r.text and "Searched, not covered" in r.text and "rockets" not in r.text
    assert "rockets vs thunder" in c.get("/trending?place=NZL&sport=1").text
    assert "earthquake" not in c.get("/trending?place=NZL&cover=none").text
    assert {x["term"] for x in c.get("/api/trending?place=nzl").json()["rows"]} == {"earthquake", "dam collapse"}
    r = c.get("/")
    assert "People are searching for" in r.text and "earthquake (New Zealand)" in r.text and "Searched, not covered" in r.text
    assert "People search for it" in c.get(f"/story/{sid}").text
    assert c.post("/switch", data={"key": "trending_on", "on": "0"}, follow_redirects=False).status_code == 303
    assert config.load_settings()["trending_on"] is False and "People are searching for" not in c.get("/").text
    c.post("/switch", data={"key": "group_on", "on": "0"})                # only the listed switches
    assert "group_on" not in json.loads(config.path("settings.json").read_text())
