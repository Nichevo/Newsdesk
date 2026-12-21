import json
from datetime import datetime, timezone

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


MARKETS = {"entities": [
    {"id": "index:^NZ50", "kind": "index", "name": "NZX 50", "names": {"en": ["NZX 50", "NZ sharemarket"]}, "yahoo": "^NZ50"},
    {"id": "currency:NZDUSD=X", "kind": "currency", "name": "NZD/USD",
     "names": {"en": ["New Zealand dollar", "kiwi dollar", "the kiwi"]},
     "context": ["traders", "markets", "per cent", "%", "US cents"], "exclude": ["kiwifruit"],
     "related": ["bank:RBNZ"], "yahoo": "NZDUSD=X"},
    {"id": "currency:NZDAUD=X", "kind": "currency", "name": "NZD/AUD", "names": {"en": ["New Zealand dollar"]},
     "context": ["markets", "Australian cents"], "yahoo": "NZDAUD=X"},
    {"id": "currency:JPY=X", "kind": "currency", "name": "USD/JPY", "names": {"en": ["yen"]},
     "context": ["markets", "per dollar"], "related": ["bank:BOJ"], "yahoo": "JPY=X"},
    {"id": "commodity:GC=F", "kind": "commodity", "name": "Gold", "names": {"en": ["gold price", "spot gold", "bullion"]},
     "context": ["ounce", "futures", "price"], "exclude": ["medal", "Olympic", "Gold Coast"], "yahoo": "GC=F"},
    {"id": "bank:RBNZ", "kind": "bank", "name": "Reserve Bank of New Zealand", "names": {"en": ["RBNZ", "Reserve Bank"]}},
    {"id": "bank:BOJ", "kind": "bank", "name": "Bank of Japan", "names": {"en": ["BOJ", "Bank of Japan"]}},
]}


def test_market_names_need_context_and_skip_excluded_words():
    write_in("marketmonitor-markets.json", MARKETS)
    f = names.Finder([e for e in names.load_entities() if e["kind"] != "country"])
    find = lambda t: set(f.find(t, "en"))
    assert find("Yen sags as markets brace for BOJ hike") >= {"currency:JPY=X", "bank:BOJ"}     # 'Yen' at the start too
    assert find("New Zealand dollar slides to 57 US cents") >= {"currency:NZDUSD=X", "currency:NZDAUD=X"}
    assert "currency:NZDUSD=X" not in find("New Zealand dollar coin design unveiled")           # no market word
    assert "currency:NZDUSD=X" in find("New Zealand dollar weakens")                           # a move counts as context
    pair = names.Finder([{"id": "currency:NZDAUD=X", "kind": "currency", "names": {"en": ["NZD/AUD"]}}])
    assert pair.find("NZD/AUD slips", "en") and not pair.find("Yen sags; NZD, AUD slip", "en")
    assert "currency:NZDUSD=X" not in find("The kiwi dollar fell as kiwifruit exports slump")  # exclude word
    assert "commodity:GC=F" in find("Spot gold rose 1% to $2,650 an ounce")
    assert "commodity:GC=F" not in find("Bullion price no help: Olympic medal winners melt theirs down")
    assert not find("Gold Coast price of homes rises")
    assert "commodity:GC=F" in f.find("Gold Coast gold price", "en", rules=False)              # rules can be skipped


def test_market_stories_related_direction_wrap_and_symbol_lookup():
    setup_news()
    write_in("marketmonitor-markets.json", MARKETS)
    heads = [("NZ sharemarket closes higher as NZX 50 gains 0.8 per cent", 3),
             ("New Zealand dollar slides against greenback as traders eye RBNZ", 2),
             ("RBNZ cuts the official cash rate to 2.25 per cent", 3)]
    web = TestClient(app)
    with db.opened() as con:
        fastpath.finder(con)
        srcs = [r[0] for r in con.execute("SELECT id FROM sources WHERE on_=1 AND kind='rss' AND language='en' LIMIT 4")]
        now = entities._iso(datetime.now(timezone.utc))
        sids = []
        with con:
            for h, n in heads:
                sid = con.execute("INSERT INTO stories(title, first_seen, last_seen, articles, outlets, languages, themes) "
                                  "VALUES (?,?,?,?,?,1,'economy')", (h, now, now, n, n)).lastrowid
                sids.append(sid)
                for k in range(n):
                    aid = con.execute("INSERT INTO articles(source_id, url, url_key, language, published_at, seen_at, headline, "
                                      "lead) VALUES (?,?,?,?,?,?,?,?)", (srcs[k], f"https://m/{sid}/{k}", f"m/{sid}/{k}", "en",
                                                                         now, now, h, "Markets wrap for the day.")).lastrowid
                    con.execute("INSERT INTO story_articles(story_id, article_id) VALUES (?,?)", (sid, aid))
        fastpath.run(con, {})
        entities.run(con, {})
        got = {(r[0], r[1]): (r[2], r[3]) for r in con.execute(
            "SELECT story_id, entity_id, via, direction FROM story_entities")}
        assert got[(sids[0], "index:^NZ50")] == (None, "up")
        assert got[(sids[1], "currency:NZDUSD=X")] == (None, "down")
        assert got[(sids[2], "currency:NZDUSD=X")] == ("bank:RBNZ", None)     # through its central bank
        assert (sids[2], "currency:NZDAUD=X") not in got                      # NZD/AUD lists no related bank
        wraps = {r[0]: r[1] for r in con.execute("SELECT id, market_wrap FROM stories")}
        assert wraps[sids[0]] == 1 and wraps[sids[2]] == 0
        assert con.execute("SELECT market_moving FROM stories WHERE id=?", (sids[1],)).fetchone()[0] == 1

    r = web.get("/api/entity/currency:NZDUSD%3DX/stories?since=7d&limit=20")
    assert r.status_code == 200
    st = r.json()["stories"]
    assert [s["id"] for s in st] == [sids[1], sids[2]]                      # direct first, then via
    assert st[0]["direction"] == "down" and st[0]["via"] is None and st[1]["via"] == "bank:RBNZ"
    assert st[0]["url"].endswith(f"/story/{sids[1]}") and st[0]["summary"] == "Markets wrap for the day."
    assert {"id", "title", "summary", "first_seen", "outlets", "market_moving", "url"} <= set(st[0])
    assert web.get("/api/entity/index:%5ENZ50/stories").json()["stories"][0]["market_wrap"] is True
    e = web.get("/api/entity/currency:NZDUSD%3DX").json()
    assert e["yahoo"] == "NZDUSD=X" and e["related"] == ["bank:RBNZ"] and "traders" in e["context"]
    assert [x["id"] for x in web.get("/api/entities?kind=currency").json()["entities"]] and all(
        x["kind"] == "currency" for x in web.get("/api/entities?kind=currency").json()["entities"])
    # by Yahoo symbol, whatever the kind; a proper entry wins over an old company: stand-in
    write_in("markets.json", {"entities": [{"id": "company:^NZ50", "kind": "index", "name": "NZX 50", "yahoo": "^NZ50",
                                            "names": {"en": ["NZX 50"]}}]})
    with db.opened() as con:
        fastpath.finder(con)
        assert entities.by_symbol(con, "^NZ50") == "index:^NZ50"
        assert entities.by_symbol(con, "GC=F") == "commodity:GC=F" and entities.by_symbol(con, "NOPE") is None
    assert web.get("/api/entity/by-symbol/NZDUSD%3DX/stories").json()["entity"]["id"] == "currency:NZDUSD=X"
    assert web.get("/api/entity/by-symbol/%5ENZ50/stories").json()["entity"]["id"] == "index:^NZ50"
    assert web.get("/api/entity/by-symbol/ZZZ/stories").status_code == 404
    page = web.get("/entities?kind=currency")
    assert page.status_code == 200 and "NZDUSD=X" in page.text and "Companies, sectors and markets" in page.text


def test_bare_tickers_need_a_market_word():
    f = names.Finder([{"id": "company:KMD.NZ", "kind": "company", "names": {"en": ["KMD Brands"]}, "tickers": ["KMD"]},
                      {"id": "company:GMT.NZ", "kind": "company", "names": {"en": ["Goodman Property"]}, "tickers": ["GMT"]}])
    assert not f.find("KMD flights resume to Kathmandu valley", "en")      # a place code, not the company
    assert not f.find("Talks start at 09:00 GMT", "en")
    assert "company:KMD.NZ" in f.find("KMD shares slide 4% after profit warning", "en")
    assert "company:GMT.NZ" in f.find("NZX: GMT lifts its dividend", "en")      # exchange form needs no market word


def test_names_in_full_text_are_weaker_matches():
    write_in("marketmonitor.json", {"entities": [
        {"id": "company:CRWD", "kind": "company", "name": "CrowdStrike", "names": {"en": ["CrowdStrike"]}, "tickers": ["CRWD"]}]})
    setup_news()
    with db.opened() as con:
        fastpath.finder(con)
        src = con.execute("SELECT id FROM sources WHERE on_=1 AND kind='rss' AND language='en' LIMIT 2").fetchall()
        now = entities._iso(datetime.now(timezone.utc))
        texts = ["Breach at password firm. CrowdStrike was called in. CrowdStrike says the attackers left.",
                 "Windows rewrite. It recalls the 2024 CrowdStrike outage. CRWD is not named here."]
        sids = []
        with con:
            for k, body in enumerate(texts):
                sid = con.execute("INSERT INTO stories(title, first_seen, last_seen, articles, outlets, languages) "
                                  "VALUES (?,?,?,1,1,1)", (f"Story {k}", now, now)).lastrowid
                aid = con.execute("INSERT INTO articles(source_id, url, url_key, language, published_at, seen_at, headline, "
                                  "lead, cleaned, body, full_at) VALUES (?,?,?,'en',?,?,?,?,1,?,?)",
                                  (src[k][0], f"https://b/{k}", f"b/{k}", now, now, f"Story {k}", "No names here", body,
                                   now)).lastrowid
                con.execute("INSERT INTO story_articles(story_id, article_id) VALUES (?,?)", (sid, aid))
                sids.append(sid)
        entities.run(con, {})
        m = {r[0]: (r[1], r[2]) for r in con.execute(
            "SELECT a.url, m.role, m.hits FROM mentions m JOIN articles a ON a.id=m.article_id WHERE m.entity_id='company:CRWD'")}
        assert m == {"https://b/0": ("body", 2), "https://b/1": ("body", 1)}      # tickers are not read in full text
        tagged = {r[0] for r in con.execute("SELECT story_id FROM story_entities WHERE entity_id='company:CRWD'")}
        assert tagged == {sids[0]}                                             # a passing mention does not count
        assert entities.scan_bodies(con) == 0                                  # each text is read once
    arts = TestClient(app).get("/api/entity/company:CRWD/articles").json()["articles"]
    assert {a["named_in"] for a in arts} == {"text"}
