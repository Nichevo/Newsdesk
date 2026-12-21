from fastapi.testclient import TestClient

from newsdesk import db, group, score, slant
from newsdesk.api import app
from test_group import S, fake_embedder, setup_news
from test_slant import fake_model


def build():
    setup_news()
    c, _ = fake_model()
    e, _ = fake_embedder()
    with db.opened() as con:
        group.embed(con, S, e)
        group.cluster(con, S)
        slant.rate(con, {"slant_on": True, "slant_per_run": 100}, c)
        slant.outlet_averages(con, {"slant_min_articles": 1})
        # make one outlet right-leaning so a story has both sides
        oid = con.execute("SELECT o.id FROM outlets o JOIN sources s ON s.outlet_id=o.id JOIN articles a ON a.source_id=s.id "
                          "JOIN story_articles sa ON sa.article_id=a.id JOIN stories st ON st.id=sa.story_id "
                          "GROUP BY o.id HAVING COUNT(DISTINCT st.id)=1 AND MAX(st.title) LIKE '%Japan%' LIMIT 1").fetchone()[0]
        con.execute("UPDATE outlets SET lean=2.0, establishment=-2.0 WHERE id=?", (oid,))
        con.commit()
        n = score.run(con, {})
    return n


def test_scores_parts_and_sides():
    assert build() == 4
    with db.opened() as con:
        rows = {r["title"]: dict(r) for r in con.execute("SELECT title, score, sides, outlets FROM stories")}
        japan = next(v for k, v in rows.items() if "Japan" in k)
        sudan = next(v for k, v in rows.items() if "Sudan" in k)
        assert 0 < sudan["score"] < japan["score"] <= 100           # more outlets, more points
        import json
        sides = json.loads(japan["sides"])
        assert sides["lean"]["right"] == 1 and sides["lean"]["left"] >= 1
        sid = con.execute("SELECT id FROM stories WHERE title LIKE '%Japan%'").fetchone()[0]
        p = score.latest_parts(con, sid)
        assert set(p["parts"]) == {k for k, _ in score.PARTS} and p["parts"]["sides"]["points"] > 0
        assert abs(sum(x["points"] for x in p["parts"].values()) - p["total"]) < 0.5
        assert len(score.history(con, sid)) == 1
        assert score.run(con, {"score_on": False}) == 0


def test_compute_has_no_country_boost_and_caps():
    st = {"first_seen": "2026-01-01T00:00:00+00:00", "last_seen": "2026-01-09T00:00:00+00:00", "languages": 20}
    many = [{"lean": (-2, 0, 2)[i % 3], "establishment": (-2, 0, 2)[i % 3], "ownership": "independent",
             "country": f"C{i % 30}"} for i in range(80)]
    total, parts, _ = score.compute(st, many, 100, True)
    assert total == 100
    nz = [{"lean": None, "establishment": None, "ownership": "public", "country": "NZL"}] * 3
    other = [{"lean": None, "establishment": None, "ownership": "public", "country": "FRA"}] * 3
    assert score.compute(st, nz, 3, False)[0] == score.compute(st, other, 3, False)[0]


def test_pages_show_score_and_leanings():
    build()
    with db.opened() as con:
        sid = con.execute("SELECT id FROM stories WHERE title LIKE '%Japan%'").fetchone()[0]
    web = TestClient(app)
    r = web.get("/articles")
    assert r.status_code == 200 and 'class="sc' in r.text and "Left/right" in r.text and 'class="ln ' in r.text
    assert web.get("/articles?sort=score").status_code == 200
    j = web.get("/api/articles?limit=5").json()
    assert "score" in j[0] and "lean" in j[0]
    r = web.get("/stories?min_outlets=1")
    assert r.status_code == 200 and 'class="sides"' in r.text
    r = web.get("/stories?min_outlets=1&covered=both")
    import re
    shown = re.findall(r'<a href="/story/\d+">([^<]+)</a>', r.text)
    assert len(shown) == 1 and "Japan" in shown[0], shown
    r = web.get(f"/story/{sid}")
    assert "How the score is made up" in r.text and "Who carries it" in r.text
    assert 'class="ln ' in web.get("/search?lang=en").text
    r = web.get("/stats?l_basis=article")
    assert r.status_code == 200 and "Left/right and establishment over time" in r.text
    t = web.get("/api/leaning-trend?basis=both").json()
    assert sum(t["lean_totals"].values()) == 19 and t["lean_totals"]["left"] >= 1
    t = web.get("/api/leaning-trend?basis=outlet&min_score=1").json()
    assert sum(t["lean_totals"].values()) > 0
    assert web.get("/api/leaning-trend?country=JPN").json()["lean_totals"]["left"] == 0


def test_speed_indexes_are_used():
    from newsdesk import db
    with db.opened() as con:
        db.migrate(con)
        names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert {"articles_wire_of", "articles_source_seen", "sources_outlet"} <= names
        plan = " ".join(r[3] for r in con.execute(
            "EXPLAIN QUERY PLAN SELECT a.id, (SELECT COUNT(*) FROM articles c WHERE c.wire_of=a.id) FROM articles a"))
        assert "articles_wire_of" in plan


def test_attention_shared_uses_latest_reading():
    from newsdesk import attention
    build()
    with db.opened() as con:
        aid, sid = con.execute("SELECT sa.article_id, sa.story_id FROM story_articles sa JOIN stories st ON st.id=sa.story_id "
                               "WHERE st.title LIKE '%Japan%' LIMIT 1").fetchone()
        with con:
            for src, metric, v, at in [("hn", "points", 10, "2026-01-01T00:00:00"), ("hn", "points", 50, "2026-01-02T00:00:00"),
                                       ("bluesky", "likes", 7, "2026-01-01T00:00:00")]:
                con.execute("INSERT INTO attention(kind, target, source, metric, value, at) VALUES ('article',?,?,?,?,?)",
                            (str(aid), src, metric, v, at))
        shared = attention.overview(con)["shared"]
        assert [(r["id"], r["hn_points"], r["bsky_likes"]) for r in shared] == [(sid, 50, 7)]


def test_unchanged_scores_are_not_stored_again_but_history_has_every_hour():
    from datetime import datetime, timedelta, timezone

    from newsdesk import db, score
    with db.opened() as con:
        db.migrate(con)
        with con:
            con.execute("INSERT INTO stories(id, title, first_seen, last_seen, languages) VALUES "
                        "(1, 't', '2026-12-20T00:00:00+00:00', '2026-12-20T01:00:00+00:00', 1)")
        t0 = datetime(2026, 12, 20, 2, tzinfo=timezone.utc)
        for h in range(5):
            score.run(con, {}, now=t0 + timedelta(hours=h), story_ids=[1])
        assert con.execute("SELECT COUNT(*) FROM scores").fetchone()[0] == 1
        hist = score.history(con, 1)
        assert [a for a, _ in hist] == [f"2026-12-20T0{h}:00" for h in range(2, 7)]
        assert len({v for _, v in hist}) == 1
        assert score.latest_parts(con, 1)["total"] == hist[-1][1]


def test_migration_drops_repeated_score_rows():
    from newsdesk import db
    with db.opened() as con:
        db.migrate(con)
        with con:
            con.execute("INSERT INTO stories(id, title) VALUES (1, 't')")
            con.executemany("INSERT INTO scores(story_id, at, total, parts) VALUES (1,?,?,'{}')",
                            [("2026-12-20T00:00", 5), ("2026-12-20T01:00", 5), ("2026-12-20T02:00", 7), ("2026-12-20T03:00", 7)])
        con.executescript(db.SCHEMA_V17)
        assert [tuple(r) for r in con.execute("SELECT at, total FROM scores ORDER BY at")] == [
            ("2026-12-20T00:00", 5), ("2026-12-20T02:00", 7), ("2026-12-20T03:00", 7)]
