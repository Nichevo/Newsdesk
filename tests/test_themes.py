from fastapi.testclient import TestClient

from newsdesk import db, group, score, themes
from newsdesk.api import app
from test_group import S, fake_embedder, setup_news


def test_words_and_feed_hints():
    t = themes.themes_of
    assert "markets" in t(["Stocks slide as bond yields jump", "Wall Street falls after Fed signals rate hike",
                           "Gold prices climb"])
    assert "economy" in t(["Inflation eases to 2.4%", "Tariffs hit exports"])
    assert "markets" not in t(["Troops advance near front line", "Missile strike kills five", "Ceasefire talks stall"])
    assert "conflict" in t(["Troops advance near front line", "Missile strike kills five", "Ceasefire talks stall"])
    # a central bank's own release, or a business feed, counts even without the words
    assert set(t(["Monetary statement"], [("markets", "economy")])) >= {"markets", "economy"}
    # one stray word in a big story is not enough
    many = ["Election results announced"] * 7 + ["Investors watch the election"]
    assert "markets" not in t(many) and "politics" in t(many)


def test_stories_get_themes_and_filter():
    setup_news()
    e, _ = fake_embedder()
    with db.opened() as con:
        group.embed(con, S, e)
        group.cluster(con, S)
        score.run(con, {})
        assert themes.run(con, {}) > 0
        assert themes.run(con, {}) == 0                    # nothing changed the second time
        got = dict(con.execute("SELECT title, themes FROM stories WHERE outlets>=3").fetchall())
    tariffs = next(v for k, v in got.items() if "tariffs" in k)
    quake = next(v for k, v in got.items() if "earthquake" in k)
    assert "economy" in tariffs and "climate" in quake
    web = TestClient(app)
    r = web.get("/stories?theme=economy&min_outlets=1")
    assert r.status_code == 200 and "tariffs" in r.text and "earthquake" not in r.text.split("<table")[-1]
    assert "Markets and finance" in r.text                 # the theme drop-down
    assert web.get("/api/stories?theme=nonsense").json()["rows"]   # unknown theme = no filter


def test_cyber_theme():
    t = themes.themes_of
    got = t(["Ransomware gang hits hospital network", "Hackers linked to Salt Typhoon breached telecoms",
             "CISA warns of zero-day exploited in the wild"])
    assert "cyber" in got
    assert "cyber" not in t(["Power outage hits Auckland", "A certain minister resigns", "Certificate rules change"])
    assert "cyber" in t(["Advisory AA26-350A"], [("cyber",)])          # a cyber agency's own alert


def test_sport_does_not_count_as_war_or_politics():
    t = themes.themes_of
    rugby = ["Parramatta pulls off a major recruitment coup as centre re-signs for the NRL season",
             "Eels' attack fires in derby win as fans stage pitch invasion"]
    assert not {"conflict", "politics", "society"} & set(t(rugby))
    # the real thing, even when sport is mentioned, still counts
    real = ["Army seizes power in coup; troops stop the national football match",
            "Military government bans protests after the World Cup final"]
    assert "conflict" in t(real) and "society" in t(real)
