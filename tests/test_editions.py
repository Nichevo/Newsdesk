"""News for the Reader: when an edition is made (regular, extra, held back), the read-only call /api/v1/now, and the page."""
import json
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from newsdesk import config, db, editions, push
from newsdesk.api import app
from test_push_websearch import crowd
from test_signs import art, iso, setup

S = {**config.DEFAULTS, "news_now_mode": "on"}


@pytest.fixture(autouse=True)
def auckland(monkeypatch):
    """The PC's own time zone, which has daylight saving (NZDT, +13 in December)."""
    monkeypatch.setenv("TZ", "Pacific/Auckland")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


DAY = datetime(2026, 12, 30)


def at(h, m=0, days=0):
    """That PC time, as UTC."""
    return (DAY + timedelta(days=days, hours=h, minutes=m)).astimezone().astimezone(timezone.utc)


def mk(con, title, start, outlets, score=10.0, themes="politics", every=2, first=0, countries="USA"):
    """A story carried by `outlets` different outlets, one every `every` minutes from `start`."""
    with con:
        sid = con.execute("INSERT INTO stories(title, first_seen, last_seen, outlets, articles, countries, themes, score) VALUES (?,?,?,?,?,?,?,?)",
                          (title, iso(start), iso(start + timedelta(minutes=every * outlets)), outlets, outlets, countries, themes, score)).lastrowid
        for i in range(outlets):
            art(con, f"o{first + i}", start + timedelta(minutes=every * i), title, (), sid)
    return sid


def world(con, now, n=12, base=50):
    """n ordinary stories of the last day, the first the biggest."""
    return [mk(con, f"Story {k}", now - timedelta(hours=10), 3, score=base - k, first=k) for k in range(n)]


def test_regular_editions_trial_and_the_call():
    con = setup()
    crowd(con)
    world(con, at(7))
    trial = {**S, "news_now_mode": "trial"}
    assert editions.run(con, trial, at(6, 50)) == 0
    assert editions.run(con, trial, at(7, 5)) == 1
    assert editions.run(con, trial, at(7, 20)) == 0                       # the morning is decided once
    r = con.execute("SELECT kind, mode, made, reason, page IS NOT NULL p FROM editions").fetchall()
    assert [tuple(x) for x in r] == [("morning", "trial", 1, "Morning edition: Story 0", 1)]
    c = TestClient(app)
    config.save_setting("news_now_mode", "trial")
    got = c.get("/api/v1/now").json()
    assert got["version"] == 1 and got["mode"] == "trial" and got["send"] is False and got["page"] is None
    assert got["edition"]["kind"] == "morning" and got["checked_at"]

    config.save_setting("news_now_mode", "on")
    assert c.get("/api/v1/now").json()["edition"] is None                 # editions of the trial are never sent
    assert editions.run(con, S, at(7, 25)) == 1
    got = c.get("/api/v1/now").json()
    eid = got["edition"]["id"]
    assert got["send"] is True and [s["title"] for s in got["page"]["top"]][:3] == ["Story 0", "Story 1", "Story 2"]
    assert len(c.get("/api/v1/now").content) < 300_000
    story = got["page"]["top"][0]
    assert story["mark"] is None and story["outlets_by_day"][-1]["outlets"] == 3 and story["read"] and story["unusual"] is None
    again = [c.get(f"/api/v1/now?have={eid}").json() for _ in range(2)]
    assert again[0] == again[1] and again[0]["send"] is False and again[0]["page"] is None and again[0]["edition"]["id"] == eid
    assert c.get("/api/v1/now?have=1").json()["send"] is True             # a failed delivery: the helper still holds the old id

    assert editions.run(con, S, at(12, 35)) == 0                          # nothing new at midday
    held = con.execute("SELECT kind, made, held FROM editions WHERE mode='on' ORDER BY id DESC").fetchone()
    assert tuple(held) == ("midday", 0, "only 0 of the top 10 are new since the last edition")
    for k in range(3):
        mk(con, f"New {k}", at(15), 3, score=90 - k, first=20 + k)
    assert editions.run(con, S, at(17, 40)) == 1
    assert con.execute("SELECT kind, reason FROM editions WHERE made=1 AND mode='on' ORDER BY id DESC").fetchone()[:] == ("evening", "Evening edition: New 0")
    assert con.execute("SELECT COUNT(*) FROM editions WHERE page IS NOT NULL").fetchone()[0] == 1      # only the newest keeps its page
    config.save_setting("news_now_mode", "off")
    assert c.get("/api/v1/now").json() == {"version": 1, "mode": "off", "checked_at": got["checked_at"] and c.get("/api/v1/now").json()["checked_at"],
                                           "send": False, "edition": None, "page": None}
    con.close()


def test_extra_editions_gap_quiet_hours_and_a_rebuild():
    con = setup()
    crowd(con)
    world(con, at(7))
    assert editions.run(con, S, at(7)) == 1
    a = mk(con, "Port strike", at(7, 10), 30)                             # reaches 25 outlets at 7:58
    mk(con, "Film star dies", at(7, 10), 30, themes="")                   # no topic: never
    assert editions.run(con, S, at(7, 40)) == 0
    assert editions.run(con, S, at(8)) == 1
    r = con.execute("SELECT kind, reason, story_id FROM editions WHERE made=1 ORDER BY id DESC").fetchone()
    assert tuple(r) == ("big", "Big story: Port strike", a)
    assert editions.run(con, S, at(8, 15)) == 0                           # the same story never twice
    mk(con, "Second story", at(7, 30), 30, first=30)                      # 25 outlets at 8:18
    assert editions.run(con, S, at(8, 30)) == 0                           # waits 45 minutes after the one before
    assert editions.run(con, S, at(8, 50)) == 1
    with con:                                                             # the stories are made again: new numbers, same articles
        for sid in [x[0] for x in con.execute("SELECT id FROM stories")]:
            new = con.execute("INSERT INTO stories(title, first_seen, last_seen, outlets, articles, countries, themes, score) "
                              "SELECT title, first_seen, last_seen, outlets, articles, countries, themes, score FROM stories WHERE id=?", (sid,)).lastrowid
            con.execute("UPDATE story_articles SET story_id=? WHERE story_id=?", (new, sid))
            con.execute("DELETE FROM stories WHERE id=?", (sid,))
    assert editions.run(con, S, at(10)) == 0
    assert editions.run(con, S, at(12, 30)) == 0                          # nor the midday edition: the same top 10
    mk(con, "Night quake", at(22, 5), 30, first=0)
    assert editions.run(con, S, at(23, 30)) == 0                          # quiet hours
    assert editions.run(con, S, at(7, 1, days=1)) == 1                    # the morning covers the night
    assert editions.run(con, S, at(7, 50, days=1)) == 0                   # and the night's story makes no extra after it
    # phone alerts are as before: 30 outlets is not enough for them
    assert push.moments(con, {**config.DEFAULTS}, at(7), at(23)) == []
    con.close()


def test_home_stories_and_the_daily_limit():
    con = setup()
    crowd(con)
    with con:
        for i in range(3):
            con.execute("UPDATE outlets SET country='NZL' WHERE id=?", (f"o{50 + i}",))
    world(con, at(7))
    s = {**S, "news_now_per_day": 3}
    assert editions.run(con, s, at(7)) == 1
    mk(con, "Ferry sinks off Wellington", at(8), 3, first=50, countries="NZL")
    mk(con, "Big quake abroad", at(8), 30)
    assert editions.run(con, s, at(9)) == 0                               # room is kept for midday and evening
    held = [tuple(r) for r in con.execute("SELECT kind, made, held FROM editions WHERE made=0 ORDER BY id")]
    assert held == [("home", 0, "3 a day, keeping room for the 2 regular editions still to come"),
                    ("big", 0, "3 a day, keeping room for the 2 regular editions still to come")]
    assert editions.run(con, s, at(9, 30)) == 0 and con.execute("SELECT COUNT(*) FROM editions").fetchone()[0] == 3   # held back once
    assert editions.run(con, {**S}, at(9, 45, days=1)) == 1               # the PC came on late: the morning edition still comes
    assert con.execute("SELECT kind FROM editions WHERE made=1 ORDER BY id DESC").fetchone()[0] == "morning"
    assert editions.run(con, {**S}, at(10, 45, days=1)) == 0              # and the stories held back yesterday make no extra
    con.close()


def test_a_home_story_makes_an_extra():
    con = setup()
    crowd(con)
    with con:
        for i in range(3):
            con.execute("UPDATE outlets SET country='NZL' WHERE id=?", (f"o{50 + i}",))
    world(con, at(7), n=15)                                               # the top 15 is full, so it shows under home
    editions.run(con, S, at(7))
    mk(con, "Ferry sinks off Wellington", at(8), 3, first=50, countries="NZL", score=5)
    assert editions.run(con, S, at(9)) == 1
    r = con.execute("SELECT kind, reason, page FROM editions ORDER BY id DESC").fetchone()
    assert (r["kind"], r["reason"]) == ("home", "News at home: Ferry sinks off Wellington")
    page = json.loads(r["page"])
    assert [x["title"] for x in page["home"]] == ["Ferry sinks off Wellington"] and page["home"][0]["home_score"] > 40
    assert page["for_you"] == [] and page["home_country"] == "NZL"
    con.close()


def test_story_card_fields():
    con = setup()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    with con:
        con.execute("INSERT INTO outlets(id, name, country, ownership, family) VALUES ('us3','US3','USA','independent','fam')")
        con.execute("INSERT INTO outlets(id, name, country, ownership, family) VALUES ('us4','US4','USA','independent','fam')")
        for o in ("us3", "us4"):
            con.execute("INSERT INTO sources(id, outlet_id, kind, address, language) VALUES (?,?,'rss','x','en')", (o + ".all", o))
        sid = con.execute("INSERT INTO stories(title, first_seen, last_seen, outlets, articles, countries, themes, score) VALUES "
                          "('Coup claims in Mali', ?, ?, 8, 9, 'MLI', 'conflict', 40)", (iso(now - timedelta(hours=3)), iso(now))).lastrowid
        ids = [art(con, o, now - timedelta(minutes=10 * k), f"Coup claims {k}", (), sid, certainty="claimed" if k < 5 else None)
               for k, o in enumerate(("uk1", "fr1", "de1", "us1", "us2", "us3", "us4", "tg1", "in1"))]
        con.execute("UPDATE articles SET image='https://img/x.jpg' WHERE id=?", (ids[2],))
        con.execute("UPDATE articles SET image='http://img/plain.jpg' WHERE id=?", (ids[0],))
        jp = con.execute("INSERT INTO stories(title, first_seen, last_seen, outlets, articles, themes, score) VALUES "
                         "('東京で地震', ?, ?, 3, 3, 'disaster', 45)", (iso(now - timedelta(hours=2)), iso(now))).lastrowid
        for o in ("jp1", "au1", "br1"):
            con.execute("INSERT INTO story_articles(story_id, article_id) VALUES (?,?)", (jp, con.execute(
                "INSERT INTO articles(source_id, url, url_key, language, seen_at, headline) VALUES (?,?,?,?,?,?)",
                (o + ".all", f"https://jp/{o}", f"jp/{o}", "ja", iso(now), "東京で地震")).lastrowid))
    page = editions.build_page(con, S, now)
    assert [s["title"] for s in page["top"]] == ["Coup claims in Mali"]    # the one not in English yet waits
    c = page["top"][0]
    assert c["picture"] == "https://img/x.jpg" and c["mark"] == "new" and c["flag"] == "mostly_claims" and c["claimed_share"] == 1.0
    outlets = [r["outlet"] for r in c["read"]]
    assert len(outlets) == 5 and "TG1" not in outlets and not ({"US3", "US4"} <= set(outlets))          # no Telegram, one per family
    assert {"left", "right"} <= {r["lean"] for r in c["read"]}
    assert c["happened"] == [] and c["disputed"] == [] and c["because"] == [] and c["score_why"] == []
    assert page["mood"] is None and page["alert"] is None and page["for_you"] == []
    empty = db.connect(config.path("empty.sqlite"))
    db.migrate(empty)
    got = editions.build_page(empty, S, now)
    assert got["top"] == got["home"] == got["topics"] == got["coming"] == [] and got["mood"] is None
    empty.close()
    con.close()


def test_reasons_and_times():
    assert len(editions.reason("Growing fast", "x" * 100)) == 60
    assert editions.times({"news_now_times": ["17:30", "7:00", "bad", "25:00", "12:30"]}) == [(7, 0), (12, 30), (17, 30)]
    night = {"news_now_quiet_from": 22, "news_now_quiet_to": 7}
    assert [editions.quiet(night, at(h)) for h in (21, 22, 3, 6, 7)] == [False, True, True, True, False]
    # across the change to standard time (5 April 2026, 3 am back to 2 am in New Zealand), 7:00 is still 7:00
    assert editions.local_at(datetime(2026, 4, 5).date(), 7, 0).astimezone().hour == 7
    assert editions.local_at(datetime(2026, 4, 4).date(), 7, 0).hour == 18 and editions.local_at(datetime(2026, 4, 5).date(), 7, 0).hour == 19


def test_reader_news_page():
    con = setup()
    crowd(con)
    world(con, datetime.now(timezone.utc))
    editions.run(con, {**S, "news_now_mode": "trial"})
    con.close()
    c = TestClient(app)
    html = c.get("/reader-news").text
    assert "Reader news" in html and "Morning edition" in html or "held back" in html
    assert "Send For you to the Reader" in html and "With other limits" in html
    assert c.post("/reader-news", data={"act": "mode", "mode": "on"}, follow_redirects=False).status_code == 303
    assert config.load_settings()["news_now_mode"] == "on"
    assert c.get("/reader-news/page.json").status_code == 404                # no edition made in this mode yet


def test_what_the_last_week_would_have_had():
    con = setup()
    crowd(con)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    s = {**S, "news_now_quiet_from": 0, "news_now_quiet_to": 0, "news_now_times": []}
    for k in range(3):                                                   # three big stories close together
        mk(con, f"Big {k}", now - timedelta(hours=10, minutes=5 * k), 30)
    got = editions.preview(con, s, now=now)[::-1]
    gaps = [(editions._t(b["at"]) - editions._t(a["at"])).total_seconds() / 60 for a, b in zip(got, got[1:])]
    assert len(got) == 2 and gaps[0] >= 45     # the second waits 45 minutes; the third is in that edition already, as it is live
    assert len(editions.preview(con, {**s, "news_now_outlets": 40}, now=now)) == 0
    assert len(editions.preview(con, {**s, "news_now_per_day": 1}, now=now)) <= 2   # at most one a PC day (the window can span two)
    con.close()


def test_the_one_day_check():
    con = setup()
    crowd(con)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    assert editions.check(con, S, now=now)["rows"][0]["ok"] is None             # not run yet
    world(con, now)
    with con:
        for k in range(96):                                                     # a day of news_now every 15 minutes, collect before and after
            t = now - timedelta(minutes=15 * k + 1)
            con.execute("INSERT INTO runs(step, started_at, finished_at) VALUES ('news_now',?,?)", (iso(t), iso(t + timedelta(seconds=2))))
        for k in range(48 * 12):
            t = now - timedelta(minutes=5 * k + 2)
            con.execute("INSERT INTO runs(step, started_at, finished_at) VALUES ('collect',?,?)", (iso(t), iso(t + timedelta(seconds=30))))
    editions.run(con, {**S, "news_now_times": ["0:00"]}, now)
    got = {r["name"]: r for r in editions.check(con, S, now=now)["rows"]}
    assert got["news_now runs"]["ok"] is True and "96 runs" in got["news_now runs"]["what"]
    assert got["Other steps"]["ok"] is True and got["Editions"]["ok"] is True and got["Database size"]["ok"] is True
    assert got["The page"]["ok"] is False and "without a picture" in got["The page"]["what"]   # the made-up stories have no pictures
    con.close()
    c = TestClient(app)
    assert c.get("/reader-news/check.json").json()["rows"][0]["name"] == "news_now runs"
    assert "One-day check" in c.get("/reader-news").text
