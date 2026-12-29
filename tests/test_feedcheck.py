"""Links in a feed must lead to the outlet's own site."""
import httpx
import pytest
from fastapi.testclient import TestClient

from newsdesk import collect, config, db, feedcheck
from newsdesk.api import app


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(collect, "polite_wait", lambda url: None)


@pytest.fixture
def con(monkeypatch):
    con = db.connect()
    db.migrate(con)
    with con:
        con.execute("INSERT INTO outlets(id, name) VALUES ('bbc','BBC'), ('new','New'), ('hn','HN')")
        con.execute("INSERT INTO sources(id, outlet_id, kind, address, language) VALUES ('bbc.w','bbc','rss','https://feeds.bbci.co.uk/rss.xml','en'), "
                    "('new.a','new','rss','https://feeds.feedburner.com/new','en'), ('hn.f','hn','rss','https://hnrss.org/frontpage','en')")
    monkeypatch.setattr(feedcheck, "_listed", lambda: {"bbc": {"id": "bbc", "feeds": [], "sites": ["bbc.co.uk"]}})
    yield con
    con.close()


def feed(*urls):
    n = {"i": 0}

    def item(u):
        n["i"] += 1
        return f"<item><title>Headline number {n['i']} about {u.split('/')[-1]}</title><link>{u}</link></item>"
    body = '<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>' + "".join(item(u) for u in urls) + "</channel></rss>"
    return httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body.encode())))


def fetch(con, sid, *urls, **s):
    src = dict(con.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone())
    return collect.fetch_source(con, feed(*urls), src, 14, s)


def old(con, sid, url, n):
    with con:
        for i in range(n):
            con.execute("INSERT INTO articles(source_id, url, url_key, language, published_at, seen_at, headline) VALUES (?,?,?,?,?,?,?)",
                        (sid, f"{url}/{i}", f"{url}/{i}", "en", "2026-12-01", "2026-12-01", f"Old {i}"))


def test_links_to_other_sites_are_left_out(con):
    old(con, "bbc.w", "https://www.bbc.com/news", 12)                # bbc.com is learned from what is stored
    old(con, "bbc.w", "https://partner.example/ad", 2)               # twice is not enough
    rep = fetch(con, "bbc.w", "https://www.bbc.com/news/a", "https://www.bbc.co.uk/news/b", "https://casino.example/c", "https://partner.example/d")
    assert rep["new"] == 2 and rep["items"] == 4 and rep["elsewhere"] == 2
    r = con.execute("SELECT elsewhere, elsewhere_sites FROM fetches ORDER BY id DESC").fetchone()
    assert r["elsewhere"] == 2 and "casino.example" in r["elsewhere_sites"]
    assert not con.execute("SELECT 1 FROM articles WHERE url LIKE '%casino%'").fetchone()
    page = TestClient(app).get("/sources").text
    assert "casino.example" in page and "This is their site" in page and "most of a feed" in page
    assert next(x for x in TestClient(app).get("/api/sources").json() if x["id"] == "bbc.w")["state"] == "links elsewhere"


def test_a_site_can_be_allowed(con):
    old(con, "bbc.w", "https://www.bbc.com/news", 12)
    assert fetch(con, "bbc.w", "https://partner.example/d")["elsewhere"] == 1
    c = TestClient(app)
    c.post("/sources/site", data={"outlet": "bbc", "site": "partner.example"})
    c.post("/sources/site", data={"outlet": "bbc", "site": "not a site"})
    c.post("/sources/site", data={"outlet": "nobody", "site": "a.example"})
    assert feedcheck.allowed() == {"bbc": ["partner.example"]}
    assert "counts as its own from the next check" in c.get("/sources").text
    assert fetch(con, "bbc.w", "https://partner.example/d")["new"] == 1
    feedcheck.learn(con, force=True)
    assert feedcheck.allowed() == {"bbc": ["partner.example"]}       # kept when the sites are counted again


def test_new_outlets_and_aggregators(con):
    rep = fetch(con, "new.a", *[f"https://new.example/{i}" for i in range(9)], "https://casino.example/c")
    assert rep["new"] == 9 and rep["elsewhere"] == 1                 # nothing stored yet: what most links lead to
    assert fetch(con, "hn.f", "https://a.example/1", "https://b.example/2")["new"] == 2


def test_it_can_be_switched_off(con):
    old(con, "bbc.w", "https://www.bbc.com/news", 12)
    assert fetch(con, "bbc.w", "https://casino.example/c", feed_link_check=False)["new"] == 1
    assert config.DEFAULTS["feed_link_check"] is True


def test_the_built_in_list_marks_its_aggregators():
    from newsdesk import sources
    assert {o["id"] for o in sources.load() if o.get("links") == "any"} == {"techmeme", "hackernews"}


def test_known_sister_sites_are_in_the_list():
    from newsdesk import sources
    by = {o["id"]: o for o in sources.load()}
    assert "bbc.co.uk" in by["bbc_ru"]["sites"] and "fedscoop.com" in by["cyberscoop"]["sites"]
