import json

from fastapi.testclient import TestClient

from newsdesk import config, db, entities, fastpath, group, names, score, summary, themes
from newsdesk.api import app
from test_group import S, fake_embedder, setup_news

MM = {"entities": [
    {"id": "company:NVDA", "kind": "company", "name": "Nvidia", "names": {"en": ["Nvidia", "NVIDIA Corp"]},
     "tickers": ["NVDA"]},
    {"id": "company:F", "kind": "company", "name": "Ford Motor", "names": {"en": ["Ford Motor"]}, "tickers": ["F"]},
    {"id": "sector:trade", "kind": "sector", "name": "Trade and tariffs", "names": {"en": ["tariffs"]}},
]}


def write_in(name: str, data) -> None:
    p = config.home() / "in"
    p.mkdir(parents=True, exist_ok=True)
    (p / name).write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")


def test_extra_name_files_and_tickers():
    write_in("names.json", {"entities": [{"id": "country:NZL", "kind": "country", "names": {"en": ["Kiwi"]}}]})
    write_in("marketmonitor.json", MM)
    write_in("broken.json", "{ not json")
    write_in("odd.json", {"entities": [{"name": "no id"}, {"id": "sector:energy", "kind": "sector", "name": "Energy"}]})
    problems = []
    ents = {e["id"]: e for e in names.load_entities(problems)}
    assert "Kiwi" in ents["country:NZL"]["names"]["en"]                  # worldmodel's file still read
    assert ents["company:NVDA"]["tickers"] == ["NVDA"] and ents["company:NVDA"]["source"] == "marketmonitor.json"
    assert "sector:energy" in ents                                        # a bad entry skips only itself
    assert any("broken.json" in p for p in problems) and any("odd.json" in p for p in problems)
    f = names.Finder(list(ents.values()))
    find = lambda t: set(f.find(t, "en"))
    assert "company:NVDA" in find("NVIDIA Corp beats forecasts") and "company:NVDA" in find("Shares of $NVDA rose.")
    assert "company:NVDA" in find("Chipmaker (NASDAQ: NVDA) slips") and "company:NVDA" in find("NVDA falls 3%")
    assert "company:NVDA" not in find("nvidia")                          # case matters, as for countries
    assert "company:F" in find("Ford Motor (F) recalls trucks") and "company:F" in find("NYSE:F down")
    assert "company:F" not in find("F grade for the plan")              # short tickers never bare
    assert "company:F" in find("$F up 2%")


def test_tags_stories_api_and_summary():
    setup_news()                                     # articles arrive before the names file exists
    write_in("marketmonitor.json", MM)
    e, _ = fake_embedder()
    web = TestClient(app)
    with db.opened() as con:
        group.embed(con, S, e)
        group.cluster(con, S)
        score.run(con, {})
        themes.run(con, {})
        assert entities.run(con, {}) > 0             # names changed: last week's articles tagged again
        assert entities.retagging() is None
        tariffs = con.execute("SELECT id FROM stories WHERE title LIKE '%tariffs%'").fetchone()[0]
        got = con.execute("SELECT entity_id, articles FROM story_entities WHERE story_id=?", (tariffs,)).fetchall()
        assert [(r[0], r[1]) for r in got] == [("sector:trade", 4)]
        st = con.execute("SELECT started_at, first_seen, market_moving FROM stories WHERE id=?", (tariffs,)).fetchone()
        assert st["started_at"] <= st["first_seen"] and st["market_moving"] == 1   # economy news about a sector
        quake = con.execute("SELECT market_moving FROM stories WHERE title LIKE '%earthquake%'").fetchone()[0]
        assert quake == 0
        summary.write(con)

    r = web.get("/api/entity/sector:trade/stories?since=7d").json()
    assert r["entity"]["name"] == "Trade and tariffs" and [s["id"] for s in r["stories"]] == [tariffs]
    s0 = r["stories"][0]
    assert s0["market_moving"] and s0["started_at"] and s0["outlets"] == 4 and s0["link"].endswith(f"/story/{tariffs}")
    assert s0["entities"] == ["sector:trade"] and len(s0["outlet_names"]) == 4
    a = web.get("/api/entity/sector:trade/articles").json()["articles"]
    assert len(a) == 4 and a[0]["outlet"] and "lean" in a[0] and a[0]["story_id"] == tariffs
    assert web.get("/api/entity/sector:trade/articles?since=2000-01-01").json()["articles"]
    assert web.get("/api/entity/company:NOPE/stories").status_code == 404
    assert web.get("/api/search?entity=sector:trade").json()["total"] == 4
    ents = {x["id"]: x for x in web.get("/api/entities").json()["entities"]}
    assert ents["sector:trade"]["stories"] == 1 and ents["company:NVDA"]["tickers"] == ["NVDA"]
    page = web.get("/entities")
    assert page.status_code == 200 and "Trade and tariffs" in page.text
    sp = web.get(f"/stories?entity=sector:trade&min_outlets=1")
    assert "market-moving" in sp.text and "earthquake" not in sp.text.split("<table")[-1]
    assert "Trade and tariffs" in web.get(f"/story/{tariffs}").text

    pkg = web.get("/summary").json()
    assert pkg["format"] == 1 and pkg["top_stories"] and pkg["entities"]["sector:trade"] == [tariffs]
    assert str(tariffs) in pkg["stories"] and pkg["stories"][str(tariffs)]["market_moving"] is True
    assert all(str(i) in pkg["stories"] for i in pkg["top_stories"])
    assert "USA" in pkg["countries"] or "CHN" in pkg["countries"]

    # MarketMonitor drops a company: it goes, with its tags
    write_in("marketmonitor.json", {"entities": [MM["entities"][0]]})
    with db.opened() as con:
        entities.run(con, {})
        assert not con.execute("SELECT 1 FROM entities WHERE id='sector:trade'").fetchone()
        assert not con.execute("SELECT 1 FROM story_entities WHERE entity_id='sector:trade'").fetchone()
        assert not con.execute("SELECT 1 FROM mentions WHERE entity_id='sector:trade'").fetchone()
        assert con.execute("SELECT 1 FROM entities WHERE id='country:NZL'").fetchone()


def test_new_articles_tagged_by_fast_path():
    write_in("marketmonitor.json", MM)
    setup_news()
    with db.opened() as con:
        n = con.execute("SELECT COUNT(*) FROM mentions WHERE entity_id='sector:trade'").fetchone()[0]
    assert n == 4


def test_since_values():
    assert entities.since_value("2026-01-02") == "2026-01-02T00:00:00+00:00"
    assert entities.since_value("2026-01-02T10:00:00Z") == "2026-01-02T10:00:00+00:00"
    assert entities.since_value("24h") > entities.since_value("7d") > entities.since_value("nonsense", 30)
