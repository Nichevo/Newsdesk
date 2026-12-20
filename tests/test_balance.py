import json
from datetime import datetime, timezone

import httpx
from fastapi.testclient import TestClient

from newsdesk import collect, db, figures, group, sources
from newsdesk.api import app
from test_score import build


def test_families():
    f = lambda oid, **k: sources.family_of({"id": oid, **k})  # noqa: E731
    assert f("tass") == f("tass_en") == f("ria") == f("rt_ar") == f("rt_es") == "ru_state"
    assert f("dw_ar") == f("dw_hi") == "dw" and f("bbc_ru") == f("bbc") == "bbc"
    assert f("the_hindu") == "the_hindu" and f("tg_lbci") == "tg_lbci"
    assert f("anything", family="mine") == "mine"


def _state_source(con):
    db.migrate(con)
    sources.sync(con)
    return dict(con.execute("SELECT s.* FROM sources s WHERE s.outlet_id='tass' LIMIT 1").fetchone())


def test_daily_caps_spread_over_the_day_and_count_the_family():
    with db.opened() as con:
        src = _state_source(con)
        noon = datetime(2026, 12, 20, 11, 30, tzinfo=timezone.utc)   # hour 11: half the day's room
        s = {"outlet_daily_cap": 400, "state_family_daily_cap": 100}
        assert collect.room(con, src, s, noon) == 51
        ria = con.execute("SELECT id FROM sources WHERE outlet_id='ria' LIMIT 1").fetchone()[0]
        con.executemany("INSERT INTO articles(source_id, url, url_key, language, seen_at, headline) VALUES (?,?,?,?,?,?)",
                        [(ria, f"https://r/{i}", f"r/{i}", "ru", "2026-12-20T05:00:00+00:00", f"H{i}") for i in range(40)])
        assert collect.room(con, src, s, noon) == 11                  # RIA's articles use TASS's family room
        assert collect.room(con, src, {}, noon) is None
        bbc = dict(con.execute("SELECT * FROM sources WHERE outlet_id='bbc' LIMIT 1").fetchone())
        assert collect.room(con, bbc, s, noon) == 201                 # not state-run: only the outlet cap
        items = [{"url": f"https://t/{i}", "headline": f"T{i}"} for i in range(30)]
        assert collect.store(con, src, items, 0, 11) == 11 and collect.store.capped == 19
        assert collect.store(con, src, items, 0, 0) == 0 and collect.store.capped == 19   # stored ones are not capped again


def test_story_outlets_count_owner_families_once():
    build()
    with db.opened() as con:
        group.attach(con)
        sid, n = con.execute("SELECT id, outlets FROM stories ORDER BY outlets DESC LIMIT 1").fetchone()
        oids = [r[0] for r in con.execute(
            "SELECT DISTINCT s.outlet_id FROM story_articles sa JOIN articles a ON a.id=sa.article_id "
            "JOIN sources s ON s.id=a.source_id WHERE sa.story_id=?", (sid,))]
        con.execute(f"UPDATE outlets SET family='one' WHERE id IN ({','.join('?' * len(oids[:3]))})", oids[:3])
        con.commit()
        group.meta(con, "family_count", "0")
        assert group.recount_families(con) >= 1 and group.recount_families(con) == 0
        assert con.execute("SELECT outlets FROM stories WHERE id=?", (sid,)).fetchone()[0] == n - 2


def test_population_and_gdp_from_worldmodel_on_the_map():
    def handler(req):
        ind = req.url.params["indicator"]
        rows = [{"entity_id": "NZL", "value": 5.2e6 if ind == "pop_total" else 2.5e11},
                {"entity_id": "RUS", "value": 1.44e8 if ind == "pop_total" else 2.0e12},
                {"entity_id": "US-06", "value": 8e9}]
        return httpx.Response(200, json={"rows": rows})

    c = httpx.Client(transport=httpx.MockTransport(handler))
    build()
    with db.opened() as con:
        assert figures.run(con, {}, c) == 2 and figures.run(con, {}, c) == 0     # weekly
    got = figures.load()
    assert got["pop"]["NZL"] == 5.2e6 and "US-06" not in got["pop"]
    client = TestClient(app)
    d = client.get("/api/coverage?days=30").json()
    assert d["figures"]["gdp"]["RUS"] == 2.0e12
    page = client.get("/map?mode=pop").text
    assert "Per person" in page and "Per GDP" in page and 'data-b="about"' in page


def test_map_works_without_worldmodel():
    build()
    with db.opened() as con:
        assert figures.run(con, {"worldmodel_url": "http://127.0.0.1:9"}, httpx.Client(timeout=0.5)) == 0
    assert TestClient(app).get("/api/coverage").json()["figures"] is None


def test_built_in_families_do_not_join_unrelated_outlets():
    """An id like abc_au is read as 'abc in another language'. Outlets from different countries
    landing in one family usually means two unrelated outlets share a name (ABC Australia, ABC US,
    ABC Spain), which would count them as one voice. Politico and Politico Europe are one owner."""
    import collections
    from newsdesk import sources
    fams = collections.defaultdict(set)
    for o in sources.load(sources.BUILT_IN):
        if o.get("country"):
            fams[sources.family_of(o)].add(o["country"])
    mixed = {f for f, cs in fams.items() if len(cs) > 1} - {"politico"}
    assert not mixed, mixed
