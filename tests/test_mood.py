import random
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from newsdesk import db, mood, pipeline, sources
from newsdesk.api import app


def fill(days: int = 40, per_day: int = 30, seed: int = 3):
    """Rated articles: UKR news turns worse this week, NZL steady and good."""
    rnd = random.Random(seed)
    now = datetime.now(timezone.utc)
    with db.opened() as con:
        db.migrate(con)
        sources.sync(con)
        src = con.execute("SELECT id FROM sources WHERE on_=1 AND language='en' LIMIT 1").fetchone()[0]
        with con:
            for c, name in (("UKR", "Ukraine"), ("NZL", "New Zealand")):
                con.execute("INSERT OR IGNORE INTO entities(id, kind, name) VALUES (?,?,?)", (f"country:{c}", "country", name))
            n = 0
            for k in range(days):
                t = (now - timedelta(days=k, hours=1)).isoformat(timespec="seconds")
                for j in range(per_day):
                    n += 1
                    c = "UKR" if j % 2 else "NZL"
                    tone = (-2.5 if k < 7 else 0.0) + rnd.uniform(-0.4, 0.4) if c == "UKR" else 1.5
                    aid = con.execute("INSERT INTO articles(source_id, url, url_key, language, seen_at, headline) VALUES "
                                      "(?,?,?,?,?,?)", (src, f"https://x/{n}", f"x/{n}", "en", t, f"h{n}")).lastrowid
                    con.execute("INSERT INTO mentions(article_id, entity_id, role, hits, by) VALUES (?,?,?,?,?)",
                                (aid, f"country:{c}", "named", 1, "names"))
                    con.execute("INSERT INTO article_slants(article_id, lean, by, made_at, tone, piece, certainty, sensational) "
                                "VALUES (?,?,?,?,?,?,?,?)", (aid, None, "ollama:m:v2", t, tone, "report", "confirmed", 0))
        return con


def test_trend_and_countries_show_where_news_turns_worse():
    fill()
    with db.opened() as con:
        t = mood.trend(con, 30)
        assert len(t["days"]) == 30 and t["rated"] > 0
        assert t["bad"][-1] > t["bad"][0]                       # this week is worse than a month ago
        u = mood.trend(con, 30, country="UKR")
        assert u["bad_share"][-1] == 100 and u["average"][0] is not None and u["average"][0] > -1
        cs = {c["country"]: c for c in mood.countries(con)}
        assert cs["UKR"]["change"] < -2 and abs(cs["NZL"]["change"]) < 0.01
        assert next(iter(mood.countries(con)))["country"] == "UKR"   # biggest change first
    web = TestClient(app)
    r = web.get("/mood?country=UKR&days=30")
    assert r.status_code == 200 and "Good or bad news" in r.text and "getting better or worse" in r.text
    assert web.get("/api/mood?days=7").json()["filter"]["rated"] > 0
    assert 'href="/mood"' in web.get("/").text                    # in the menu


def test_pipeline_lists_company_news_and_new_coding():
    with db.opened() as con:
        db.migrate(con)
        names = {r["key"]: r for r in pipeline.now_counts(con)}
    assert "company" in names and "good/bad" in names["slant"]["name"]
    assert TestClient(app).get("/pipeline").status_code == 200
