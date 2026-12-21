import json
from datetime import datetime, timedelta, timezone

import httpx
from fastapi.testclient import TestClient

from newsdesk import company, config, db, entities, fastpath, names, trim
from newsdesk.api import app

FIRMS = {"entities": [
    {"id": "company:META", "kind": "company", "name": "Meta Platforms", "yahoo": "META", "tickers": ["META"],
     "names": {"en": ["Meta Platforms", "Meta", "Meta's", "Facebook", "Instagram", "WhatsApp"]}},
    {"id": "company:GOOGL", "kind": "company", "name": "Alphabet", "yahoo": "GOOGL", "tickers": ["GOOGL"],
     "names": {"en": ["Alphabet", "Google", "YouTube", "Waymo"]}},
    {"id": "company:AAPL", "kind": "company", "name": "Apple", "yahoo": "AAPL", "tickers": ["AAPL"], "names": {"en": ["Apple"]}},
    {"id": "company:KMD.NZ", "kind": "company", "name": "KMD Brands", "yahoo": "KMD.NZ", "tickers": ["KMD"],
     "names": {"en": ["KMD Brands"]}},
    {"id": "company:IPL.NZ", "kind": "company", "name": "Investore", "yahoo": "IPL.NZ", "tickers": ["IPL"],
     "names": {"en": ["Investore"]}},
    {"id": "company:AMZN", "kind": "company", "name": "Amazon", "yahoo": "AMZN", "tickers": ["AMZN"], "names": {"en": ["Amazon"]}},
    {"id": "company:FRW.NZ", "kind": "company", "name": "Freightways", "yahoo": "FRW.NZ", "tickers": ["FRW"],
     "names": {"en": ["Freightways"]}},
    {"id": "company:MEL.NZ", "kind": "company", "name": "Melrose", "yahoo": "MEL.NZ", "names": {"en": ["Melrose"]}},
]}

NOW = datetime.now(timezone.utc)


def write_names():
    p = config.home() / "in"
    p.mkdir(parents=True, exist_ok=True)
    (p / "marketmonitor.json").write_text(json.dumps(FIRMS), encoding="utf-8")


def setup(stories: list[list[tuple]]):
    """stories: each a list of (headline, lead, body); one outlet per article."""
    write_names()
    con = db.connect()
    db.migrate(con)
    with con:
        aid = 0
        for sid, arts in enumerate(stories, start=1):
            t = (NOW - timedelta(hours=sid)).isoformat(timespec="seconds")
            con.execute("INSERT INTO stories(id, title, first_seen, last_seen, articles, outlets, started_at, themes) "
                        "VALUES (?,?,?,?,?,?,?,?)", (sid, arts[0][0], t, t, len(arts), len(arts), t, "markets"))
            for h, lead, body in arts:
                aid += 1
                con.execute("INSERT OR IGNORE INTO outlets(id, name) VALUES (?,?)", (f"o{aid}", f"Outlet {aid}"))
                con.execute("INSERT OR IGNORE INTO sources(id, outlet_id, kind, address) VALUES (?,?,?,?)",
                            (f"s{aid}", f"o{aid}", "rss", "x"))
                con.execute("INSERT INTO articles(id, source_id, seen_at, published_at, headline, lead, body, language, "
                            "full_at) VALUES (?,?,?,?,?,?,?,?,?)", (aid, f"s{aid}", t, t, h, lead, body, "en", t if body else None))
                con.execute("INSERT INTO story_articles(story_id, article_id) VALUES (?,?)", (sid, aid))
    fastpath.run(con, {})
    while entities.retagging():          # what the entities step does before company news (which waits for it)
        entities.retag(con)
    entities.scan_bodies(con)
    return con


def rows(con) -> dict:
    return {(r["story_id"], r["entity_id"]): dict(r) for r in con.execute("SELECT * FROM company_news")}


def test_passing_mentions_are_blanked():
    p = company.passing
    for t in ["Video of the crash circulating on WhatsApp", "He posted on X that he would resign",
              "Police warn of a scam message shared on TikTok", "A Facebook post angered the minister",
              "Members of a WhatsApp group were arrested", "Tech giants such as Apple, Google and Meta Platforms agreed",
              "Siaran langsung Facebook", "Imágenes para enviar por WhatsApp", "He wrote via Telegram"]:
        for b in ("WhatsApp", "Facebook", "TikTok", "Apple", "Google", "Telegram", " X "):
            if b in t:
                assert b not in p(t), (t, b)
    for t in ["WhatsApp outage hits millions", "EU fines Facebook", "EU cracks down on TikTok over addictive design",
              "Apple beats forecasts"]:
        assert p(t) == t
    assert p("Meta says Instagram, Facebook and WhatsApp are back").count("Facebook") == 0   # one owner's list counts once
    assert len(p("x on Facebook")) == len("x on Facebook")                                    # positions hold


def test_built_in_rules_for_places_and_leagues():
    write_names()
    ents = {e["id"]: e for e in names.load_entities()}
    assert ents["company:IPL.NZ"]["tickers"] == []
    assert "Kathmandu" in ents["company:KMD.NZ"]["names"]["en"]
    f = names.Finder(list(ents.values()))
    find = lambda t: set(f.find(t, "en"))
    assert "company:KMD.NZ" in find("Kathmandu sales slump as outdoor retailer cuts stores")
    assert "company:KMD.NZ" not in find("Kathmandu mayor visits Everest base camp")
    assert "company:KMD.NZ" not in find("Kathmandu prices rise")                  # market words are not retail words
    assert "company:IPL.NZ" not in find("IPL auction: shares of franchise rise")
    assert "company:AMZN" not in find("Amazon rainforest fires spread in Brazil")
    assert "company:AMZN" in find("Amazon shares rise after strong results")


def test_subjects_types_tones_and_api():
    con = setup([
        [("EU fines Facebook over data transfers", "Brussels fined Meta Platforms.", None),
         ("Meta's appeal planned", "", None)],
        [("Video circulating on WhatsApp shows the flood", "People shared it on Facebook.", None)],
        [("Tech giants such as Apple, Google and Meta Platforms sign AI pledge", "", None)],
        [("Freightways cuts full-year guidance", "Shares in Freightways fell 8%.", None)],
        [("Melrose agrees to buy Freightways in takeover", "", None)],
        [("Rates decision looms", "", "Google said Google would invest. Google again."),
         ("Markets wait", "", None), ("Bonds quiet", "", None), ("Yen steady", "", None)],
        [("Analyst upgrades Apple to buy", "", None)],
    ])
    assert company.run(con, {}) == 7
    r = rows(con)
    assert r[(1, "company:META")]["role"] == "subject" and r[(1, "company:META")]["type"] == "legal"
    assert r[(1, "company:META")]["tone"] == "negative" and r[(1, "company:META")]["why"] == "headline"
    assert r[(2, "company:META")]["role"] == "mention"                       # a channel, not the news
    assert {r[(3, e)]["role"] for e in ("company:AAPL", "company:GOOGL", "company:META")} == {"mention"}
    fw = r[(4, "company:FRW.NZ")]
    assert (fw["role"], fw["type"], fw["tone"]) == ("subject", "profit_warning", "negative")
    assert (r[(5, "company:FRW.NZ")]["type"], r[(5, "company:FRW.NZ")]["tone"]) == ("takeover", "positive")   # target
    assert r[(5, "company:MEL.NZ")]["tone"] == "neutral"                                                         # buyer
    assert (r[(6, "company:GOOGL")]["role"], r[(6, "company:GOOGL")]["why"]) == ("subject", "text")  # 3 times in 1 of 4
    assert (r[(7, "company:AAPL")]["type"], r[(7, "company:AAPL")]["tone"]) == ("analyst_upgrade", "positive")
    assert company.run(con, {}) == 0                                       # nothing waiting until a story changes

    entities.refresh_stories(con, days=3)
    got = {x[0] for x in con.execute("SELECT story_id FROM story_entities WHERE entity_id='company:META'")}
    assert got == {1}                                                       # only where Meta is a main subject
    con.close()

    web = TestClient(app)
    s = web.get("/api/entity/company:META/stories?since=30d").json()["stories"]
    assert [x["id"] for x in s] == [1] and s[0]["started_at"] and s[0]["themes"] == ["markets"]
    # keyword tones are never sent out: not_checked until the model has read the story
    assert s[0]["company_news"] == [{"entity": "company:META", "role": "subject", "type": "legal", "tone": "not_checked",
                                     "confidence": None, "by": "keywords"}]
    assert web.get("/api/company-news?since=30d&tone=negative").json()["rows"] == []
    assert len(web.get("/api/company-news?since=30d&tone=not_checked").json()["rows"]) == len(
        web.get("/api/company-news?since=30d").json()["rows"])
    assert web.get("/api/entity/by-symbol/FRW.NZ/stories?since=30d&order=time").json()["stories"][0]["id"] == 5
    allrows = web.get("/api/company-news?since=30d").json()["rows"]
    assert {(x["story_id"], x["entity"]) for x in allrows} >= {(4, "company:FRW.NZ"), (1, "company:META")}
    assert all(x["role"] == "subject" for x in allrows)
    assert web.get("/api/company-news?type=takeover").json()["rows"][0]["story_id"] == 5
    page = web.get("/story/4").text
    assert "Company news:" in page and "profit warning" in page and "tone not checked yet" in page
    listed = web.get("/api/stories?days=1&min_outlets=1").json()["rows"]
    assert any(x["company_news"] for x in listed)


def test_model_answer_replaces_keywords_and_history_survives():
    con = setup([[("Freightways wins NZ Post contract", "", None)], [("Weather calm", "", None)]])
    company.run(con, {})
    calls = []

    def handler(req):
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3.6:35b"}]})
        calls.append(json.loads(req.content))
        text = json.dumps({"companies": [{"ticker": "FRW.NZ", "type": "contract", "tone": "positive", "confidence": 0.85},
                                         {"ticker": "NOPE", "type": "x", "tone": "y"}]})
        return httpx.Response(200, text="\n".join([json.dumps({"message": {"content": text}, "done": False}),
                                                   json.dumps({"done": True})]))

    assert company.run_model(con, {}, httpx.Client(transport=httpx.MockTransport(handler))) == 1
    r = rows(con)[(1, "company:FRW.NZ")]
    assert r["by"].startswith("ollama:qwen3.6") and r["confidence"] == 0.85 and r["model_articles"] == 1
    assert company.waiting(con, 10) == []

    # a keyword pass after the story changed keeps the model's answer
    with con:
        con.execute("UPDATE stories SET articles=2 WHERE id=1")
    company.run(con, {})
    assert rows(con)[(1, "company:FRW.NZ")]["confidence"] == 0.85

    # stories made again: rows found through their first article; trimming leaves company stories alone
    with con:
        company.unlink_all(con)
        con.execute("UPDATE story_articles SET story_id=2 WHERE story_id=1")
    assert company.relink(con) == 1 and rows(con)[(2, "company:FRW.NZ")]["by"].startswith("ollama:")
    old = (NOW - timedelta(days=200)).isoformat(timespec="seconds")
    with con:
        con.execute("UPDATE stories SET last_seen=?", (old,))
        con.execute("UPDATE articles SET seen_at=?", (old,))
        con.execute("UPDATE company_news SET started_at=?", (old,))
    from newsdesk import group
    group.attach(con)
    trim.run(con, {"trim_after_days": 90})
    assert con.execute("SELECT slimmed_at FROM articles WHERE id=1").fetchone()[0] is None
    con.close()


def test_brand_alone_is_not_the_owner_and_one_headline_in_a_big_story_is_not_enough():
    big = [(f"Congress overrides veto, day {k}", "", None) for k in range(20)]
    big[7] = ("Week in Politics: Congress overrides veto; Lutnick grilled on Alphabet", "", None)
    con = setup([
        [("A fake Christmas bond with the president's name circulates on WhatsApp", "", None)],
        [("30 cards with Merry Christmas images to download for free and print on WhatsApp", "", None)],
        [("A military officer publishes insults against the opposition on WhatsApp", "", None)],
        [("WhatsApp Christmas stickers: how to get them", "", None)],
        [("Meta puts a brake on teens' scrolling", "", None)],
        [("WhatsApp prepares new keyboard to find emojis", "", None)],
        [("Instagram down for thousands of users", "", None)],
        [("Zuckerberg shows Instagram changes", "", None)],
        big,
        [("Stocks jump; yen strengthens after BOJ hike", "", None), ("Asian shares gain as Apple powers tech", "", None)]
        + [(f"Yen moves after BOJ, part {k}", "", None) for k in range(8)],
    ])
    company.run(con, {})
    r = rows(con)
    role = lambda sid, e: (r.get((sid, e)) or {}).get("role")
    for sid in (1, 2, 3, 4):
        assert role(sid, "company:META") in (None, "mention"), sid
    for sid in (5, 6, 7, 8):
        assert role(sid, "company:META") == "subject", sid
    assert role(9, "company:GOOGL") == "mention"          # 1 headline of 20
    assert role(10, "company:AAPL") == "mention"          # 1 headline of 10
    con.close()


def test_company_news_waits_while_names_are_tagged_again_and_is_served_during_a_rebuild():
    con = setup([[("Freightways wins NZ Post contract", "", None), ("Freightways contract", "", None)]])
    assert company.run(con, {}) == 1
    entities.request_retag(con)
    assert company.run(con, {}) == 0                       # names changing: today's answers stay as they are
    while entities.retagging():
        entities.retag(con)
    company.unlink_all(con)                                 # stories being made again
    con.commit()
    con.close()
    web = TestClient(app)
    s = web.get("/api/entity/company:FRW.NZ/stories?since=30d").json()["stories"]
    assert len(s) == 1 and s[0]["id"] is None and s[0]["kept_only"] and s[0]["title"] == "Freightways wins NZ Post contract"
    assert s[0]["company_news"][0]["tone"] == "not_checked"
