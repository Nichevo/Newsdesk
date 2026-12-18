import random
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from newsdesk import db, fastpath, pipeline, search, sources, stats, worker
from newsdesk.api import app

client = TestClient(app)

HEADLINES = [("en", "Ukraine and Russia hold talks in Geneva"), ("en", "China trade surplus grows as tariffs bite"),
             ("en", "Floods hit Pakistan; thousands displaced"), ("ru", "Переговоры России и Украины в Женеве"),
             ("zh", "中国与美国的贸易谈判"), ("ar", "إيران تعلن عن اتفاق جديد"), ("en", "New Zealand dollar falls on rate cut")]


def fill(n=300):
    with db.opened() as con:
        db.migrate(con)
        sources.sync(con)
        src = {r["language"]: r["id"] for r in con.execute("SELECT id, language FROM sources WHERE on_=1 AND kind='rss'")}
        now = datetime.now(timezone.utc)
        rnd = random.Random(1)
        with con:
            for i in range(n):
                lang, h = rnd.choice(HEADLINES)
                t = (now - timedelta(hours=rnd.uniform(0, 24 * 9))).isoformat(timespec="seconds")
                cur = con.execute("INSERT INTO articles(source_id, url, url_key, language, published_at, seen_at, headline, lead) "
                                  "VALUES (?,?,?,?,?,?,?,?)", (src[lang], f"https://x/{i}", f"x/{i}", lang, t, t, f"{h} {i}",
                                                               "More detail here"))
                con.execute("INSERT INTO articles_fts(rowid, headline, lead, english) VALUES (?,?,?,'')",
                            (cur.lastrowid, f"{h} {i}", "More detail here"))
                con.execute("INSERT INTO fetches(source_id, started_at, finished_at, new_items) VALUES (?,?,?,1)",
                            (src[lang], t, t))
        fastpath.run(con, {})
        pipeline.snapshot(con)
        worker.run_step(con, worker.Step("fast", lambda c, s: 5, lambda s: 5), {})


def test_stats_numbers():
    fill()
    with db.opened(readonly=True) as con:
        s = stats.all_stats(con, 30)
    assert s["totals"]["articles"] == 300
    assert sum(s["by_day"]["total"].values()) == 300
    ids = {c["id"] for c in s["countries"]}
    assert {"UKR", "RUS", "CHN"} <= ids
    assert set(s["by_day"]["language"]) >= {"en", "ru", "zh", "ar"}


def test_pipeline_stages_and_history():
    fill()
    with db.opened(readonly=True) as con:
        p = pipeline.all_pipeline(con, 7)
    st = {x["key"]: x for x in p["stages"]}
    assert st["collect"]["done"] == 300 and st["fast"]["waiting"] == 0 and st["fast"]["done"] == 300
    assert st["translate"]["built"] is False and st["translate"]["waiting"] > 0
    assert p["history"]["fast"] and p["steps_daily"][0]["step"] == "fast"


def test_search_words_filters_and_facets():
    fill()
    with db.opened(readonly=True) as con:
        r = search.run(con, search.Query(q="geneva talks"))
        assert r["total"] > 0 and all("Geneva" in x["headline"] for x in r["rows"])
        r2 = search.run(con, search.Query(q="geneva -ukraine"))
        assert r2["total"] == 0
        r3 = search.run(con, search.Query(q="贸易"))
        assert r3["total"] > 0 and r3["rows"][0]["language"] == "zh"
        r4 = search.run(con, search.Query(country="UKR", lang="ru"))
        assert r4["total"] > 0 and {x["language"] for x in r4["rows"]} == {"ru"}
        assert {f["k"] for f in r4["facets"]["country"]} >= {"UKR", "RUS"}
        bad = search.run(con, search.Query(q='"'))
        assert "error" not in bad or bad["total"] == 0


def test_pages_render():
    fill()
    for path in ("/", "/stats?days=7", "/pipeline", "/search?q=geneva&lang=en", "/search?country=UKR&page=2"):
        r = client.get(path)
        assert r.status_code == 200, path
        assert "Newsdesk" in r.text
    assert "<mark>Geneva</mark>" in client.get("/search?q=geneva").text
    assert client.get("/api/stats", params={"days": 7}).json()["totals"]["articles"] == 300
    assert client.get("/api/search", params={"q": "floods"}).json()["total"] > 0


def test_pages_work_before_any_data():
    for path in ("/stats", "/pipeline", "/search?q=x"):
        assert client.get(path).status_code == 200
