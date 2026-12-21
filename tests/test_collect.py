import gzip
import json
from datetime import date, datetime, timedelta, timezone

import httpx

from newsdesk import collect, config, db, fastpath, fulltext, measure, sources, wikipedia

RSS = """<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
<item><title>Ceasefire talks resume in Geneva between Russia and Ukraine</title>
<link>https://www.example.org/world/talks?utm_source=rss&amp;id=7</link>
<description>&lt;p&gt;Officials from Moscow and Kyiv met.&lt;/p&gt;</description>
<pubDate>Fri, 18 Dec 2026 08:00:00 GMT</pubDate></item>
<item><title>New Zealand dollar falls</title><link>https://www.example.org/nz/dollar/</link>
<pubDate>Fri, 18 Dec 2026 09:00:00 GMT</pubDate></item>
</channel></rss>"""

RSS_COPY = RSS.replace("www.example.org", "other.example.net").replace("New Zealand dollar falls", "Something else")

TG = """<html><body>
<div class="tgme_widget_message text_not_supported_wrap js-widget_message" data-post="SomeChan/101">
<div class="tgme_widget_message_text js-message_text" dir="auto">Strikes reported near Kharkiv<br/>More detail here</div>
<time datetime="2026-12-18T07:00:00+00:00">07:00</time></div></body></html>"""

OUTLETS = [
    {"id": "ex", "name": "Example", "kind": "rss", "lang": "en", "country": "GBR", "ownership": "independent",
     "feeds": [{"id": "ex.world", "address": "https://www.example.org/feed"}]},
    {"id": "other", "name": "Other", "kind": "rss", "lang": "en", "ownership": "state",
     "feeds": [{"id": "other.all", "address": "https://other.example.net/feed"}]},
    {"id": "tg", "name": "Chan", "kind": "telegram", "lang": "en", "ownership": "independent", "every": 15,
     "feeds": [{"id": "tg.posts", "address": "SomeChan"}]},
    {"id": "no", "name": "Says no", "kind": "rss", "lang": "en", "feeds": [{"id": "no.all", "address": "https://no.example.com/feed"}]},
]


def handler(req: httpx.Request) -> httpx.Response:
    host = req.url.host
    if host == "t.me":
        return httpx.Response(200, text=TG)
    if host == "no.example.com":
        return httpx.Response(403)
    if host == "other.example.net":
        return httpx.Response(200, text=RSS_COPY, headers={"ETag": '"b"'})
    if req.headers.get("If-None-Match") == '"a"':
        return httpx.Response(304)
    return httpx.Response(200, text=RSS, headers={"ETag": '"a"'})


def setup(monkeypatch):
    monkeypatch.setattr(collect, "SAME_SITE_GAP", 0)
    con = db.connect()
    db.migrate(con)
    monkeypatch.setattr(sources, "load", lambda p=None: OUTLETS)
    return con, httpx.Client(transport=httpx.MockTransport(handler))


def test_built_in_source_list_is_valid():
    outlets = sources.load(sources.BUILT_IN)
    assert len(outlets) > 80
    langs = {o["lang"] for o in outlets}
    assert {"en", "ar", "zh", "ru", "es", "fr", "de", "pt", "ja", "hi", "tr", "fa", "id", "ko", "uk", "he"} <= langs


def test_url_key_drops_tracking_and_www():
    assert collect.url_key("https://www.example.org/a/b/?utm_source=x&id=2") == "example.org/a/b?id=2"
    assert collect.url_key("http://example.org/a/b") == collect.url_key("https://www.example.org/a/b/")


def test_collect_stores_new_and_skips_repeats(monkeypatch):
    con, http = setup(monkeypatch)
    s = config.load_settings()
    assert collect.run(con, s, http=http) == 2 + 2 + 1  # two feeds of two + one Telegram post
    tg = con.execute("SELECT * FROM articles WHERE unchecked=1").fetchone()
    assert tg["headline"] == "Strikes reported near Kharkiv" and "More detail" in tg["lead"]
    no = con.execute("SELECT refused_at, refused_why FROM sources WHERE id='no.all'").fetchone()
    assert no["refused_at"] and "403" in no["refused_why"]
    # nothing is due again straight away; forcing a fetch gets a 304 and adds nothing
    assert collect.due_sources(con, s) == []
    src = dict(con.execute("SELECT * FROM sources WHERE id='ex.world'").fetchone())
    rep = collect.fetch_source(con, http, src)
    assert rep["status"] == 304 and rep["new"] == 0
    raw = list(config.home().glob("raw/ex.world/*.jsonl.gz"))
    assert raw and json.loads(gzip.open(raw[0], "rt").readline())["items"]
    lead = con.execute("SELECT lead FROM articles WHERE headline LIKE 'Ceasefire%' AND source_id='ex.world'").fetchone()[0]
    assert lead == "Officials from Moscow and Kyiv met."


def test_fast_path_marks_copies_and_tags_countries(monkeypatch):
    con, http = setup(monkeypatch)
    collect.run(con, config.load_settings(), http=http)
    assert fastpath.run(con, {}) == 5
    rows = {r["source_id"]: r for r in con.execute(
        "SELECT source_id, wire_of FROM articles WHERE headline LIKE 'Ceasefire%'")}
    assert rows["ex.world"]["wire_of"] is None and rows["other.all"]["wire_of"] is not None
    tagged = {r[0] for r in con.execute(
        "SELECT m.entity_id FROM mentions m JOIN articles a ON a.id=m.article_id WHERE a.source_id='ex.world'")}
    assert {"country:RUS", "country:UKR", "country:NZL"} <= tagged
    assert fastpath.run(con, {}) == 0


def test_country_names_in_other_languages():
    from newsdesk import names
    f = names.Finder(names.load_entities())
    assert set(f.find("Переговоры России и Украины", "ru")) == {"country:RUS", "country:UKR"}
    assert set(f.find("中国与美国的贸易", "zh")) == {"country:CHN", "country:USA"}
    assert "country:IRN" in f.find("ايران تعلن", "ar") or "country:IRN" in f.find("إيران تعلن", "ar")


def test_measure_normal_and_quiet(monkeypatch):
    con, _ = setup(monkeypatch)
    sources.sync(con)
    now = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
    with con:
        for i in range(1, 15):
            d = (now - timedelta(days=i)).replace(hour=6).isoformat()
            con.execute("INSERT INTO fetches(source_id, started_at, new_items) VALUES ('ex.world', ?, 40)", (d,))
        con.execute("INSERT INTO fetches(source_id, started_at, new_items) VALUES ('ex.world', ?, 2)",
                    ((now - timedelta(hours=3)).isoformat(),))
    measure.run(con, {}, at=now)
    r = con.execute("SELECT normal_per_day, quiet_since FROM sources WHERE id='ex.world'").fetchone()
    assert r["normal_per_day"] == 40 and r["quiet_since"]


def test_wikipedia_items_go_to_the_test_set():
    text = """'''Armed conflicts and attacks'''
* [[Russian invasion of Ukraine]]
** Russian drones strike [[Kharkiv]], killing three people. ([[Reuters]])
'''Business and economy'''
* The [[Reserve Bank of New Zealand]] cuts its cash rate to 2.25%. ([https://rnz.co.nz RNZ])
"""
    items = wikipedia.parse(text)
    assert [i["section"] for i in items] == ["Armed conflicts and attacks", "Business and economy"]
    assert items[0]["topics"] == ["Russian invasion of Ukraine"] and "Kharkiv" in items[0]["text"]

    def h(req):
        return httpx.Response(200, text=text) if "December_18" in str(req.url) else httpx.Response(404)

    with db.opened() as con:
        db.migrate(con)
        http = httpx.Client(transport=httpx.MockTransport(h))
        assert wikipedia.run(con, {"wikipedia_on": True}, http=http, today=date(2026, 12, 18)) == 2
        assert wikipedia.run(con, {"wikipedia_on": True}, http=http, today=date(2026, 12, 18)) == 0


def test_full_text_kept_for_stories_above_the_interest_level(monkeypatch):
    con, http = setup(monkeypatch)
    collect.run(con, config.load_settings(), http=http)
    with con:
        con.execute("INSERT INTO stories(id, title, score) VALUES (1, 'talks', 72), (2, 'dollar', 30)")
        con.execute("INSERT INTO story_articles(story_id, article_id) SELECT 1, id FROM articles WHERE headline LIKE 'Ceasefire%'")
        con.execute("INSERT INTO story_articles(story_id, article_id) SELECT 2, id FROM articles WHERE headline LIKE 'New Zealand%'")
        con.execute("INSERT INTO scores(story_id, at, total, parts) VALUES (1, '2026-12-18', 72, '{}'), (2, '2026-12-18', 30, '{}')")
    page = "<html><body><article><h1>Talks</h1>" + "<p>The talks went on for hours in Geneva. " * 30 + "</p></article></body></html>"

    def h(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /")
        return httpx.Response(200, text=page)

    s = {**config.load_settings(), "full_text_gap_seconds": 0}
    assert fulltext.run(con, s, http=httpx.Client(transport=httpx.MockTransport(h))) == 2  # both copies of the talks
    kept = con.execute("SELECT keep_full, body FROM articles WHERE headline LIKE 'Ceasefire%'").fetchall()
    assert all(k["keep_full"] == 1 and "Geneva" in (k["body"] or "") for k in kept)
    assert con.execute("SELECT keep_full FROM articles WHERE headline LIKE 'New Zealand%'").fetchone()[0] == 0


def test_double_escaped_titles_are_cleaned():
    assert collect.plain("It&amp;#039;s here") == "It's here"


def test_loose_feed_dates_in_local_time():
    from newsdesk import collect
    # interest.co.nz prints New Zealand time with no zone: 6:00am NZDT = 17:00 UTC the day before
    assert collect.loose_date("20th Dec 25, 6:00am", "https://www.interest.co.nz/x") == "2025-12-19T17:00:00+00:00"
    assert collect.loose_date("3rd Jan 2025, 2:15pm", "https://other.example/x") == "2025-01-03T14:15:00+00:00"
    assert collect.loose_date("yesterday", "https://www.interest.co.nz/x") is None
    feed = (b'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title><item><title>RBNZ holds the OCR</title>'
            b'<link>https://www.interest.co.nz/a</link><pubDate>20th Dec 25, 6:00am</pubDate></item></channel></rss>')
    assert collect.parse_feed(feed)[0]["published_at"] == "2025-12-19T17:00:00+00:00"


def test_finance_outlets_listed():
    from newsdesk import sources
    outs = {o["id"]: o for o in sources.load()}
    assert {"bloomberg", "wsj", "ft", "economist", "handelsblatt", "rbnz", "fed"} <= set(outs)
    assert outs["rbnz"]["ownership"] == "official" and "central bank" in outs["rbnz"]["notes"]
    assert {"the_record", "bleepingcomputer", "ncsc_uk", "acsc"} <= set(outs) and "cyber" in outs["acsc"]["notes"]


TECHMEME = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Techmeme</title>
<item><title>Nvidia agrees to buy a chip start-up for $4B (Jane Doe/Reuters)</title>
<link>http://www.techmeme.com/261221/p1#a261221p1</link>
<description>&lt;A HREF="http://www.techmeme.com/261221/p1#a261221p1"&gt;&lt;IMG SRC="x.jpg"&gt;&lt;/A&gt;
&lt;P&gt;&lt;A HREF="https://www.reuters.com/tech/nvidia-deal-2026-12-21/"&gt;Jane Doe / Reuters&lt;/A&gt;:
&lt;B&gt;Nvidia agrees to buy a chip start-up for $4B&lt;/B&gt; - The deal adds networking chips.&lt;/P&gt;</description>
<pubDate>Sun, 21 Dec 2026 03:00:00 -0500</pubDate></item></channel></rss>"""


def test_techmeme_items_point_at_the_original_article():
    from newsdesk import collect
    items = collect.unwrap("https://www.techmeme.com/feed.xml", collect.parse_feed(TECHMEME))
    it = items[0]
    assert it["url"] == "https://www.reuters.com/tech/nvidia-deal-2026-12-21/"
    assert it["headline"] == "Nvidia agrees to buy a chip start-up for $4B" and it["via"] == "Jane Doe/Reuters"
    assert "_html" not in it
    other = collect.unwrap("https://example.com/feed", collect.parse_feed(TECHMEME))[0]
    assert other["url"].startswith("http://www.techmeme.com/") and "_html" not in other


def test_hacker_news_items_keep_the_article_link_without_the_counts_summary():
    from newsdesk import collect
    feed = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>HN</title><item><title>A new database</title>
<link>https://example.org/db</link><description>&lt;p&gt;Article URL: https://example.org/db&lt;/p&gt;&lt;p&gt;Points: 207&lt;/p&gt;</description>
</item></channel></rss>"""
    it = collect.unwrap("https://hnrss.org/frontpage?points=100", collect.parse_feed(feed))[0]
    assert it["url"] == "https://example.org/db" and it["lead"] is None and "_html" not in it
