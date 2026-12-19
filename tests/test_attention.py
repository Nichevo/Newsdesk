import json
from datetime import datetime, timedelta, timezone

import httpx
from fastapi.testclient import TestClient

from newsdesk import attention, collect, db, group
from newsdesk.api import app
from test_group import S, fake_embedder, setup_news

import pytest


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(collect, "polite_wait", lambda url: None)


YDAY = datetime.now(timezone.utc).date() - timedelta(days=1)


def web_mock(bsky_needs_login=False, calls=None):
    calls = calls if calls is not None else []

    def handler(req):
        u = req.url
        calls.append(str(u))
        if u.host == "wikimedia.org" and "/top/" in u.path:
            lang = u.path.split("/top/")[1].split(".")[0]
            arts = [{"article": "Main_Page", "views": 9_000_000}, {"article": "Special:Search", "views": 800_000},
                    {"article": "Kyiv", "views": 120_000}, {"article": "Japan earthquake", "views": 90_000},
                    {"article": "Some film", "views": 50_000},
                    {"article": "Wikipedia:Hauptseite", "views": 1}, {"article": "Avengers:_Doomsday", "views": 40_000}]
            return httpx.Response(200, json={"items": [{"articles": arts if lang == "en" else arts[2:3]}]})
        if u.host == "en.wikipedia.org":
            titles = u.params["titles"].split("|")
            return httpx.Response(200, json={"query": {
                "redirects": [{"from": titles[0], "to": titles[0] + " (renamed)"}],
                "pages": [{"title": titles[0] + " (renamed)"}] + [{"title": t, "missing": True} for t in titles[1:]]}})
        if u.host == "wikimedia.org" and "/per-article/" in u.path:
            days = [(YDAY - timedelta(days=i)).strftime("%Y%m%d00") for i in range(3)]
            return httpx.Response(200, json={"items": [{"timestamp": d, "views": 1000 + i} for i, d in enumerate(days)]})
        if u.host == "api.nytimes.com":
            return httpx.Response(200, json={"results": [{"url": "https://x/1", "title": "Most read one"},
                                                         {"url": "https://nyt/elsewhere", "title": "Not ours"}]})
        if u.host == "content.guardianapis.com":
            return httpx.Response(200, json={"response": {"mostViewed": [{"webUrl": "https://x/2", "webTitle": "Guardian top"}]}})
        if u.host == "hn.algolia.com":
            q = u.params["query"]
            return httpx.Response(200, json={"hits": [{"url": q, "points": 40, "num_comments": 12},
                                                      {"url": "https://other", "points": 999}]})
        if u.host == "public.api.bsky.app":
            if bsky_needs_login:
                return httpx.Response(403, json={})
            return httpx.Response(200, json={"posts": [{"likeCount": 5, "repostCount": 2, "quoteCount": 1, "replyCount": 3}]})
        if u.host == "bsky.social" and u.path.endswith("createSession"):
            return httpx.Response(200, json={"accessJwt": "t"})
        if u.host == "bsky.social":
            assert req.headers["Authorization"] == "Bearer t"
            return httpx.Response(200, json={"posts": [{"likeCount": 7}]})
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler)), calls


def grouped():
    setup_news()
    e, _ = fake_embedder()
    with db.opened() as con:
        group.embed(con, S, e)
        group.cluster(con, S)
    return e


def test_telegram_views_each_read():
    with db.opened() as con:
        db.migrate(con)
        con.execute("INSERT INTO outlets(id, name) VALUES ('c','Chan')")
        con.execute("INSERT INTO sources(id, outlet_id, kind, address, language) VALUES ('c.tg','c','telegram','chan','en')")
        con.commit()
        src = {"id": "c.tg", "kind": "telegram", "language": "en"}
        item = {"url": "https://t.me/chan/5", "headline": "Strike reported", "lead": "x", "views": 1200, "reactions": 30}
        assert collect.store(con, src, [item]) == 1
        assert collect.store(con, src, [dict(item, views=5400)]) == 0          # same post, read again later
        rows = con.execute("SELECT metric, value FROM attention ORDER BY id").fetchall()
        assert [(r[0], r[1]) for r in rows] == [("views", 1200), ("reactions", 30), ("views", 5400), ("reactions", 30)]


def test_wikipedia_lists_pilots_and_matching(monkeypatch):
    e = grouped()
    http, calls = web_mock()
    s = {"attention_on": True, "attention_wiki_langs": ["en", "de"], "attention_wiki_match": 0.6}
    # the vectors' story dates: put the stories on yesterday so the day's pages can match them
    with db.opened() as con:
        con.execute("UPDATE stories SET first_seen=?, last_seen=?", (f"{YDAY}T10:00:00+00:00", f"{YDAY}T12:00:00+00:00"))
        con.commit()
        n = attention.wiki_top(con, s, http, e)
        assert n == 5                                       # Main page, Special: and Wikipedia: pages dropped
        rows = {(r["lang"], r["page"]): r for r in con.execute("SELECT * FROM wiki_top")}
        assert ("en", "Main_Page") not in rows and rows[("en", "Kyiv")]["rank"] == 1
        assert ("en", "Avengers:_Doomsday") in rows and ("en", "Wikipedia:Hauptseite") not in rows
        kyiv = con.execute("SELECT id FROM stories WHERE title LIKE '%Kyiv%'").fetchone()[0]
        assert rows[("en", "Kyiv")]["story_id"] == kyiv and rows[("de", "Kyiv")]["story_id"] == kyiv
        assert rows[("en", "Some film")]["story_id"] is None
        assert attention.wiki_top(con, s, http, e) == 0     # a day is fetched once
        m = attention.wiki_pilots(con, s, http)
        assert m == 15                                      # 5 pilots x first page (others "missing") x 3 days
        metrics = {r[0] for r in con.execute("SELECT DISTINCT metric FROM attention WHERE kind='storyline'")}
        assert "views:en:Russian invasion of Ukraine (renamed)" in metrics
        assert attention.wiki_pilots(con, s, http) == 0     # done for the day


def test_lists_and_shares(monkeypatch):
    grouped()
    monkeypatch.setenv("NYT_API_KEY", "k")
    monkeypatch.setenv("GUARDIAN_API_KEY", "g")
    monkeypatch.setenv("BSKY_HANDLE", "me.bsky.social")
    monkeypatch.setenv("BSKY_APP_PASSWORD", "app-pass")
    http, calls = web_mock(bsky_needs_login=True)
    s = {"attention_social_min_outlets": 5, "attention_social_per_run": 50}
    with db.opened() as con:
        assert attention.most_read(con, s, http) == 7       # 3 NYT lists x 2 + 1 Guardian
        assert attention.most_read(con, s, http) == 0       # not again for 3 hours
        ours = con.execute("SELECT COUNT(*) FROM most_read WHERE article_id IS NOT NULL").fetchone()[0]
        assert ours == 4                                    # x/1 three times, x/2 once
        assert attention.shares(con, s, http) == 11         # every link in the two stories 5+ outlets covered
        assert attention.shares(con, s, http) == 0          # not again for 6 hours
        hn = con.execute("SELECT SUM(value) FROM attention WHERE source='hn' AND metric='points'").fetchone()[0]
        assert hn == 440                                    # 40 a link, other links ignored
        assert con.execute("SELECT SUM(value) FROM attention WHERE source='bluesky' AND metric='likes'").fetchone()[0] == 77
        sid = con.execute("SELECT st.id FROM stories st JOIN story_articles sa ON sa.story_id=st.id "
                          "WHERE sa.article_id=(SELECT article_id FROM most_read WHERE url='https://x/1' LIMIT 1)").fetchone()[0]
        a = attention.story(con, sid)
    assert {m["outlet"] for m in a["lists"]} == {"nyt", "guardian"}
    web = TestClient(app)
    r = web.get(f"/story/{sid}")
    assert "Attention" in r.text and "most viewed at the NYT" in r.text
    r = web.get("/attention")
    assert r.status_code == 200 and "Most read one" in r.text and "HN points" in r.text


def test_bluesky_without_login_is_skipped(monkeypatch):
    monkeypatch.delenv("BSKY_HANDLE", raising=False)
    http, calls = web_mock(bsky_needs_login=True)
    b = attention.Bluesky(http)
    assert b.counts("https://x/1") is None and b.off
    assert b.counts("https://x/2") is None
    assert sum("bsky" in c for c in calls) == 1             # stops asking after the first refusal


def test_pages_empty_and_storyline():
    grouped()
    web = TestClient(app)
    assert web.get("/attention").status_code == 200
    with db.opened() as con:
        lid = con.execute("SELECT id FROM storylines WHERE key='ukraine'").fetchone()[0]
        con.execute("INSERT INTO attention(kind, target, source, metric, value, at) VALUES ('storyline',?,?,?,?,?)",
                    (str(lid), "wikipedia", "views:en:Russian invasion of Ukraine", 5000, YDAY.isoformat()))
        con.commit()
    j = web.get(f"/api/storyline/{lid}?days=7").json()
    assert 5000 in j["attention"]["wiki"]["Russian invasion of Ukraine"]
