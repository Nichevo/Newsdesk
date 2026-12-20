import random
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from newsdesk import db, fastpath, pipeline, search, sources, stats, worker
from newsdesk.api import app

client = TestClient(app)

HEADLINES = [("en", "Ukraine and Russia hold talks in Geneva"), ("en", "Hyundai said AI chips plan grows"), ("en", "Ai Weiwei opens show"), ("en", "China trade surplus grows as tariffs bite"),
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
    assert st["translate"]["built"] is True and st["translate"]["waiting"] > 0 and st["group"]["built"] is True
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
    for path in ("/", "/stats?days=7", "/pipeline", "/search?q=geneva&lang=en", "/search?country=UKR&page=2",
                 "/search?q=AI&case=1&match=inside&field=headline", "/compare?t=AI&t=Geneva&per=week", "/compare"):
        r = client.get(path)
        assert r.status_code == 200, path
        assert "Newsdesk" in r.text
    assert "<mark>Geneva</mark>" in client.get("/search?q=geneva").text
    assert client.get("/api/stats", params={"days": 7}).json()["totals"]["articles"] == 300
    assert client.get("/api/search", params={"q": "floods"}).json()["total"] > 0


def test_pages_work_before_any_data():
    for path in ("/stats", "/pipeline", "/search?q=x"):
        assert client.get(path).status_code == 200


def test_search_match_case_and_highlight():
    from newsdesk.api import _mark
    fill()
    with db.opened(readonly=True) as con:
        any_case = search.run(con, search.Query(q="AI"))
        exact = search.run(con, search.Query(q="AI", case=True))
        inside = search.run(con, search.Query(q="ai", match="inside"))
        near = search.run(con, search.Query(q="Hyundai NEAR/3 chips"))
        head = search.run(con, search.Query(q="detail", where="headline"))
    heads = {x["headline"].rsplit(" ", 1)[0] for x in any_case["rows"]}
    assert heads == {"Hyundai said AI chips plan grows", "Ai Weiwei opens show"}
    assert {x["headline"].rsplit(" ", 1)[0] for x in exact["rows"]} == {"Hyundai said AI chips plan grows"}
    assert inside["total"] >= exact["total"] and near["total"] > 0 and head["total"] == 0
    marked = _mark("Hyundai said AI", exact["patterns"])
    assert marked == "Hyundai said <mark>AI</mark>"
    assert _mark("Hyundai said AI", [search.term_pattern("ai", "inside")]).count("<mark>") == 3
    assert search.term_pattern("sanction*") == r"(?i)(?<!\w)sanction"


def test_compare_terms_over_time():
    fill()
    with db.opened(readonly=True) as con:
        c = search.compare(con, ["Geneva", "tariffs", ""], search.Query())
    assert [s["term"] for s in c["series"]] == ["Geneva", "tariffs"]
    assert len(c["periods"]) == len(c["all"]) == len(c["series"][0]["values"])
    assert all(v is None or 0 <= v <= 1000 for v in c["series"][0]["per1000"])
    assert sum(c["series"][0]["values"]) == c["series"][0]["total"] > 0


def test_saved_searches():
    fill()
    r = client.post("/saved", data={"page": "search", "query": "q=Geneva&lang=en", "name": "Geneva talks"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/search?q=Geneva")
    page = client.get("/search").text
    assert "Geneva talks" in page
    from newsdesk import saved
    sid = saved.load()[0]["id"]
    r = client.get(f"/saved/{sid}", follow_redirects=False)
    assert r.headers["location"] == "/search?q=Geneva&lang=en"
    client.post("/saved", data={"page": "compare", "query": "t=AI&t=chips", "name": "AI vs chips"})
    assert len(saved.load()) == 2
    client.post(f"/saved/{sid}/delete")
    assert [x["name"] for x in saved.load()] == ["AI vs chips"]


def test_coverage_map():
    from newsdesk import geo
    fill()
    with db.opened(readonly=True) as con:
        c = geo.coverage(con, 30)
    assert c["about"]["UKR"] > 0 and sum(v["articles"] for v in c["from"].values()) == c["total"]
    assert sum(n for s, a, n in c["flows"] if a == "UKR") == c["about"]["UKR"]
    assert any(o["country"] == "CHN" for o in c["outlets"])
    w = geo.world_json()
    assert len(w) > 200 and {"NZL", "CHN", "USA"} <= {f["id"] for f in w}
    r = client.get("/map?mode=gap&c=RUS")
    assert r.status_code == 200 and "Coverage gap" in r.text
    assert client.get("/api/coverage?days=7").json()["days"] == 7


def test_desk_shows_english_beside_original_and_old_dates():
    from newsdesk import collect
    fill(30)
    with db.opened() as con:
        ru = con.execute("SELECT id FROM articles WHERE language='ru' LIMIT 1").fetchone()[0]
        con.execute("INSERT INTO translations(article_id, field, by, text, made_at) VALUES (?,?,?,?,?)",
                    (ru, "headline", "test", "Russia and Ukraine talks in Geneva (EN)", "2026-01-01"))
        con.execute("UPDATE articles SET published_at='2025-06-01T00:00:00+00:00' WHERE id=?", (ru,))
        con.commit()
        src = {"id": con.execute("SELECT id FROM sources WHERE kind='rss' LIMIT 1").fetchone()[0], "kind": "rss", "language": "en"}
        old = {"url": "https://x/old", "headline": "Old piece resent", "published_at": "2025-01-01T00:00:00+00:00"}
        assert collect.store(con, src, [old]) == 0                       # older than 14 days: left out
        assert collect.store(con, src, [old], max_age_days=0) == 1       # 0 takes everything
    r = client.get("/articles")
    assert "In English" in r.text and "Russia and Ukraine talks in Geneva (EN)" in r.text
    assert "dated 2025-06-01" in r.text and ("waiting for translation" in r.text or "same" in r.text)
