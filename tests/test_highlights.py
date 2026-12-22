"""Worth a look: the analysis pages' best finds on the Desk, in the weekly report, in summary.json and the menu."""
import json
from datetime import timedelta

from fastapi.testclient import TestClient

from newsdesk import config, highlights, report, summary, ui
from newsdesk.api import app
from test_signs import NOW, art, iso, setup, story


def build(con):
    """A big story with early signs 6 days before, a state-media campaign, and a sudden link between two names."""
    with con:
        big = story(con, "Port strike spreads", NOW - timedelta(hours=10), 12, "MLI")
        con.execute("INSERT INTO big_stories(story_id, broke_at, why, checked_at, signs, first_sign_at) VALUES (?,?,?,?,?,?)",
                    (big, iso(NOW - timedelta(hours=8)), "outlets", iso(NOW), 3, iso(NOW - timedelta(days=6, hours=8))))
        con.execute("INSERT INTO early_signs(story_id, ref, kind, at, lead_hours, what, outlet) VALUES (?,?,?,?,?,?,?)",
                    (big, "a:1", "local", iso(NOW - timedelta(days=6, hours=8)), 144, "Dock workers warn", "ml1"))
        short = story(con, "Small warning", NOW - timedelta(hours=10), 11, "MLI")   # signs only a day ahead: not shown
        con.execute("INSERT INTO big_stories(story_id, broke_at, why, checked_at, signs, first_sign_at) VALUES (?,?,?,?,?,?)",
                    (short, iso(NOW - timedelta(hours=6)), "outlets", iso(NOW), 1, iso(NOW - timedelta(days=1))))
        con.execute("INSERT INTO outlets(id, name, country, ownership) VALUES ('cn1','CN1','CHN','state')")
        con.execute("INSERT INTO sources(id, outlet_id, kind, address, language) VALUES ('cn1.all','cn1','rss','x','zh')")
        sid = story(con, "Strike on base", NOW - timedelta(hours=12), 5, "UKR")
        t0 = NOW - timedelta(hours=12)
        ids = [art(con, o, t0 + timedelta(hours=2 * i), "Instructors killed", (), sid) for i, o in enumerate(["ru1", "ru2", "cn1"])]
        con.execute("INSERT INTO claims(story_id, topic, kind, what, articles, first_said) VALUES (?,?,?,?,?,?)",
                    (sid, "who was killed", "fact", "Western instructors killed", json.dumps(ids), iso(t0)))
        con.execute("INSERT INTO entities(id, kind, name) VALUES ('org:nvidia','org','Nvidia')")
        for k in range(10):
            art(con, "us1", NOW - timedelta(days=1, hours=k), "Nvidia junta", ("org:nvidia", "person:junta"))
    return big


def test_collect_finds_each_kind_and_leaves_out_short_leads():
    con = setup()
    big = build(con)
    got = highlights.collect(con, NOW - timedelta(days=1), NOW + timedelta(minutes=1), config.load_settings())
    kinds = {k["kind"]: k for k in got["kinds"]}
    assert set(kinds) >= {"signs", "campaign", "link"}
    assert [it["story_id"] for it in kinds["signs"]["items"]] == [big] and kinds["signs"]["items"][0]["lead_days"] == 6.0
    assert got["counts"]["big"] == 2 and got["counts"]["signs"] == 1
    assert kinds["campaign"]["items"][0]["state_outlets"] == 3
    assert "Nvidia" in highlights.line(kinds["link"], kinds["link"]["items"][0])
    assert "under" not in kinds and "blind" not in kinds          # no figures yet, no big story NZ missed
    only = highlights.collect(con, NOW - timedelta(days=1), NOW + timedelta(minutes=1), {"highlights_kinds": ["campaign"]})
    assert [k["kind"] for k in only["kinds"]] == ["campaign"]
    con.close()


def test_desk_worth_page_week_and_summary():
    con = setup()
    build(con)
    body = report.build(con, report.week_start(NOW), NOW + timedelta(minutes=1))
    assert body["found"] and {k["kind"] for k in body["found"]["kinds"]} >= {"signs", "campaign"}
    assert any("Port strike spreads" in x for k in body["found"]["kinds"] for x in k["lines"])
    assert "found by Newsdesk" in report.prompt(body)
    assert report.short(body)["found"]
    assert report.build(con, report.week_start(NOW), NOW, found=False)["found"] is None
    pkg = summary.build(con)
    assert any(h["kind"] == "signs" and h["countries"] == ["MLI"] for h in pkg["highlights"]["items"])
    con.close()
    web = TestClient(app)
    r = web.get("/")
    assert r.status_code == 200 and "Worth a look" in r.text and "Port strike spreads" in r.text
    r = web.get("/worth?days=7")
    assert r.status_code == 200 and "Western instructors killed" in r.text
    r = web.get("/week")
    assert r.status_code == 200 and "What we found" in r.text and "Big stories with early signs: 1 of 2" in r.text


def test_menu_headings_are_not_links():
    m = ui.menu("/worth")
    assert '<span class="hd">Who says what</span>' in m and 'href=""' not in m
    assert all(href for href, _ in ui.PAGES) and ("/worth", "Worth a look") in ui.PAGES
    assert m.count('class="grp on"') == 1
