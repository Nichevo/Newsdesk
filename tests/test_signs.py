"""Perspectives (how each side tells it, lanes over time), early signs before big stories, blind spots."""
from datetime import datetime, timedelta, timezone

import numpy as np
from fastapi.testclient import TestClient

from newsdesk import db, group, perspectives, pipeline, signs
from newsdesk.api import app

NOW = datetime.now(timezone.utc).replace(microsecond=0)
OUTLETS = [  # id, country, ownership, lean
    ("us1", "USA", "independent", -1.0), ("us2", "USA", "independent", 1.2), ("uk1", "GBR", "public", 0.0),
    ("ru1", "RUS", "state", None), ("ru2", "RUS", "state", None), ("qa1", "QAT", "state", None),
    ("fr1", "FRA", "public", 0.0), ("de1", "DEU", "independent", 0.0), ("in1", "IND", "independent", 0.0),
    ("jp1", "JPN", "independent", 0.0), ("au1", "AUS", "independent", 0.0), ("nz1", "NZL", "independent", 0.0),
    ("nz2", "NZL", "public", 0.0), ("nz3", "NZL", "independent", 0.0), ("ml1", "MLI", "independent", 0.0),
    ("br1", "BRA", "independent", 0.0), ("za1", "ZAF", "independent", 0.0), ("tg1", "MLI", "unknown", None),
]
V_STORY = np.eye(16, dtype=np.float32)[0]


def iso(t):
    return t.isoformat(timespec="seconds")


def setup():
    con = db.connect()
    db.migrate(con)
    group.attach(con)
    with con:
        for oid, c, own, lean in OUTLETS:
            con.execute("INSERT INTO outlets(id, name, country, ownership, lean) VALUES (?,?,?,?,?)", (oid, oid.upper(), c, own, lean))
            con.execute("INSERT INTO sources(id, outlet_id, kind, address, language, last_new) VALUES (?,?,?,?,?,?)",
                        (oid + ".all", oid, "telegram" if oid == "tg1" else "rss", "x", "en", iso(NOW)))
        for e, k in (("country:MLI", "country"), ("person:junta", "person"), ("country:USA", "country")):
            con.execute("INSERT INTO entities(id, kind, name) VALUES (?,?,?)", (e, k, e))
    return con


N = [0]


def art(con, oid, t, headline, ents=(), story=None, vec=None, tone=None, certainty=None):
    N[0] += 1
    aid = con.execute("INSERT INTO articles(source_id, url, url_key, language, seen_at, headline) VALUES (?,?,?,?,?,?)",
                      (oid + ".all", f"https://x/{N[0]}", f"x/{N[0]}", "en", iso(t), headline)).lastrowid
    for e in ents:
        con.execute("INSERT INTO mentions(article_id, entity_id) VALUES (?,?)", (aid, e))
    if story:
        con.execute("INSERT INTO story_articles(story_id, article_id) VALUES (?,?)", (story, aid))
    if vec is not None:
        con.execute("INSERT INTO vec.avec(article_id, model, v) VALUES (?,?,?)", (aid, "bge-m3", group.pack16(vec)))
    if tone is not None or certainty:
        con.execute("INSERT INTO article_slants(article_id, by, made_at, tone, certainty) VALUES (?,?,?,?,?)",
                    (aid, "ollama:m:v3", iso(t), tone, certainty))
    return aid


def story(con, title, first, outlets, countries):
    sid = con.execute("INSERT INTO stories(title, first_seen, last_seen, outlets, articles, countries) VALUES (?,?,?,?,?,?)",
                      (title, iso(first), iso(first + timedelta(days=1)), outlets, outlets, countries)).lastrowid
    return sid


def build():
    con = setup()
    broke = NOW - timedelta(days=3)
    with con:
        big = story(con, "Army seizes state TV in Mali", broke - timedelta(hours=5), 14, "MLI")
        con.execute("INSERT INTO vec.svec(story_id, v, n) VALUES (?,?,?)", (big, group.pack32(V_STORY * 14), 14))
        con.execute("INSERT INTO story_entities(story_id, entity_id, articles) VALUES (?,?,?)", (big, "person:junta", 10))
        con.execute("INSERT INTO story_entities(story_id, entity_id, articles) VALUES (?,?,?)", (big, "country:MLI", 14))
        tones = {"RUS": 0.0, "QAT": -2.0}
        for i, (oid, c, *_r) in enumerate([o for o in OUTLETS if o[0] not in ("tg1", "nz1", "nz2", "nz3")]):
            word = "coup" if c in ("USA", "GBR", "FRA") else "patriots" if c == "RUS" else "army"
            art(con, oid, broke - timedelta(hours=5) + timedelta(hours=i * 0.3), f"Mali soldiers {word} take state television",
                ("country:MLI", "person:junta"), big, V_STORY, tone=tones.get(c, -2.0),
                certainty="claimed" if c == "RUS" else "confirmed")
        art(con, "us1", broke, "Mali coup leaders speak on television", ("country:MLI",), big, V_STORY, tone=-2)
        # earlier faint signs: a local outlet 9 days before, a Telegram post 4 days before; and an unrelated piece
        near = (V_STORY * 0.8 + np.eye(16, dtype=np.float32)[1] * 0.6)
        small = story(con, "Soldiers unpaid in Mali", broke - timedelta(days=9), 1, "MLI")
        art(con, "ml1", broke - timedelta(days=9), "Soldiers unpaid for months, junta under strain", ("country:MLI", "person:junta"),
            small, near)
        art(con, "tg1", broke - timedelta(days=4), "Troops moving near the capital", ("country:MLI",), None, near)
        art(con, "fr1", broke - timedelta(days=6), "Mali football cup final", ("country:MLI",), None, np.eye(16, dtype=np.float32)[5])
        # GDELT: usual 40 conflict events a day for a year, then 120 one week before
        for k in range(400):
            d = (broke - timedelta(days=k + 1)).date().isoformat()
            con.execute("INSERT INTO gdelt_daily(day, country, quad, events, articles) VALUES (?,?,?,?,?)",
                        (d, "MLI", 4, 120 if k == 6 else 40, 10))
    return con, big


def test_broke_at_needs_ten_outlets_in_a_day():
    t = NOW
    slow = [(f"o{i}", iso(t + timedelta(hours=5 * i))) for i in range(12)]
    assert signs.broke_at(slow) is None
    fast = [(f"o{i}", iso(t + timedelta(hours=i))) for i in range(12)] + [("o0", iso(t + timedelta(hours=30)))]
    at, n = signs.broke_at(fast)
    assert at == iso(t + timedelta(hours=9)) and n == 10


def test_look_back_finds_local_and_telegram_signs_and_gdelt():
    con, big = build()
    assert signs.run(con, {}, NOW) == 1
    b = signs.for_story(con, big)
    assert b["why"] == "outlets" and b["checked_at"]
    kinds = {x["kind"]: x for x in b["signs"]}
    assert kinds["local"]["what"].startswith("Soldiers unpaid") and kinds["local"]["lead_hours"] > 24 * 8
    assert "telegram" in kinds and "gdelt" in kinds and "football" not in " ".join(x["what"] for x in b["signs"])
    assert "4.0x usual" in kinds["gdelt"]["what"] or "3.0x usual" in kinds["gdelt"]["what"]
    o = signs.overview(con, 30, NOW)
    assert o["big"] == 1 and o["with_signs"] == 1 and o["median_lead"] >= 8
    src = {r["kind"]: r for r in o["sources"]}
    assert src["local"]["signalled"] == 1 and src["telegram"]["signalled"] == 1 and src["state"]["signalled"] == 0
    assert signs.run(con, {}, NOW) == 0                  # nothing new to look at
    con.close()


def test_story_sides_words_tone_and_claims():
    con, big = build()
    d = perspectives.story_sides(con, big, "region", least=1)
    sides = {s["side"]: s for s in d["sides"]}
    assert "Russia / Belarus" in sides and "US / Canada" in sides
    ru = sides["Russia / Belarus"]
    assert ru["claimed"] == 100 and ru["good"] == 0 and ru["bad"] == 0 and "patriots" in ru["words"]
    assert "coup" in sides["US / Canada"]["words"]
    o = perspectives.story_sides(con, big, "owner", least=1)
    assert {s["side"] for s in o["sides"]} >= {"State", "Independent"}
    lanes = perspectives.storyline_lanes(con, 999, 30)
    assert lanes["lanes"] == [] and len(lanes["days"]) == 30
    con.close()


def test_lanes_over_a_storyline():
    con, big = build()
    with con:
        lid = con.execute("INSERT INTO storylines(title) VALUES ('Mali')").lastrowid
        con.execute("INSERT INTO storyline_stories(storyline_id, story_id) VALUES (?,?)", (lid, big))
    d = perspectives.storyline_lanes(con, lid, 14, "region")
    lanes = {l["side"]: l for l in d["lanes"]}
    us = lanes["US / Canada"]
    day = next(c for c in us["days"] if c["n"])
    assert day["tone"] == -2.0 and us["articles"] == 3
    con.close()


def test_blind_spots_and_outlet_skipped():
    con, big = build()
    with con:
        con.execute("UPDATE stories SET outlets=16 WHERE id=?", (big,))
        # two of NZ's three outlets carry it four days late; nz1 never does
        art(con, "nz2", NOW, "Mali coup update", ("country:MLI",), big)
        art(con, "nz3", NOW, "Mali coup explained", ("country:MLI",), big)
        art(con, "nz1", NOW - timedelta(days=2), "Local weather", ())
    d = signs.blind_spots(con, "NZL", 30, NOW)
    row = d["stories"][0]
    assert row["story_id"] == big and row["status"] == "late" and row["mine"] == 2 and row["late_days"] >= 3
    assert signs.blind_spots(con, "JPN", 30, NOW)["stories"][0]["status"] == "on_time"
    assert signs.blind_spots(con, "BRA", 30, NOW)["stories"][0]["status"] == "on_time"
    assert signs.blind_spots(con, "CHL", 30, NOW)["missed"] == 1
    assert d["by_region"]["rows"] is not None
    sk = signs.outlet_skipped(con, "nz1", 30, NOW)
    assert [r["story_id"] for r in sk] == [big] and sk[0]["home_outlets"] == 2
    assert signs.outlet_skipped(con, "nz2", 30, NOW) == []
    con.close()


def test_pages_and_pipeline_stage():
    con, big = build()
    with con:
        lid = con.execute("INSERT INTO storylines(title) VALUES ('Mali')").lastrowid
        con.execute("INSERT INTO storyline_stories(storyline_id, story_id) VALUES (?,?)", (lid, big))
    signs.run(con, {}, NOW)
    con.close()
    web = TestClient(app)
    r = web.get(f"/story/{big}?by=owner")      # by region only one side has 3+ articles here, so the box is left out
    assert r.status_code == 200 and "How each side tells it" in r.text and "Early signs" in r.text and "Soldiers unpaid" in r.text
    assert "How each side tells it" not in web.get(f"/story/{big}").text
    r = web.get(f"/storyline/{lid}?by=lean")
    assert r.status_code == 200 and "telling shifted" in r.text
    r = web.get("/signs")
    assert r.status_code == 200 and "Which sources come first" in r.text and "Army seizes" in r.text
    r = web.get("/signs?tab=blind&country=NZL")
    assert r.status_code == 200 and "Blind spots" in r.text
    assert web.get("/outlet/nz1").status_code == 200
    assert web.get("/api/signs").json()["big"] == 1
    assert web.get(f"/api/story/{big}/sides?by=language").json()["by"] == "language"
    with db.opened() as c2:
        st = {x["key"]: x for x in pipeline.now_counts(c2)}
        assert st["signs"]["done"] == 1 and st["signs"]["waiting"] == 0
