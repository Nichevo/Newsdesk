from fastapi.testclient import TestClient

from newsdesk import db, desk, themes, ui
from newsdesk.api import app
from test_score import build


def test_desk_shows_top_stories_and_every_topic():
    build()
    with db.opened() as con:
        themes.run(con)
        d = desk.desk(con)
    assert d["top"] and len(d["topics"]) == len(themes.NAMES)
    assert any(t["today"] for t in d["topics"])
    web = TestClient(app)
    r = web.get("/")
    assert r.status_code == 200 and "Top stories now" in r.text and "Topics today" in r.text
    for name in themes.NAMES.values():
        assert name in r.text                                   # every topic has a tile (and a menu item)
    assert f'href="/story/{d["top"][0]["id"]}"' in r.text
    assert "Balance check" in r.text and "War updates" in r.text


def test_topic_page_and_unknown_topic():
    build()
    with db.opened() as con:
        themes.run(con)
        busy = [t for t in desk.topics(con) if t["today"]][0]["key"]
    web = TestClient(app)
    for days in (1, 7, 30):
        r = web.get(f"/topic/{busy}?days={days}")
        assert r.status_code == 200 and themes.NAMES[busy] in r.text and "Who is covering it" in r.text
    assert web.get("/topic/nonsense").status_code == 404
    assert web.get("/topic/food").status_code == 200           # a quiet topic still has its page


def test_normal_level_and_words():
    assert desk._normal([0, 0, 5]) is None                     # too few days to know a normal day
    assert desk._normal([4, 6, 5, 9]) == 5
    assert desk._vs(20, 5.0) == ("4.0×", "up") and desk._vs(5, 5.0) == ("normal", "flat")
    assert desk._vs(2, 5.0)[1] == "down" and desk._vs(3, None) == ("new", "flat")


def test_menu_groups_every_page():
    m = ui.menu("/stories")
    for href, _ in ui.PAGES:
        assert f'href="{href}"' in m
    assert m.count('class="grp on"') == 1                       # News is marked as the open group
    assert 'href="/topic/conflict"' in ui.menu("/")
    assert 'class="grp on"' in ui.menu("/topic/cyber")


def test_story_in_two_storylines_is_listed_once():
    from newsdesk import stories
    from test_group import setup_news
    setup_news()
    with db.opened() as con, con:
        sid = con.execute("INSERT INTO stories(title, first_seen, last_seen, articles, outlets, languages, themes) "
                          "VALUES ('Cyberattacks hit Australia', datetime('now'), datetime('now'), 3, 3, 1, 'cyber')").lastrowid
        for t in ("Cyberattack disrupts a retailer", "Cyberattack on a ministry"):
            lid = con.execute("INSERT INTO storylines(title, opened) VALUES (?, '2026-01-01')", (t,)).lastrowid
            con.execute("INSERT INTO storyline_stories(storyline_id, story_id) VALUES (?,?)", (lid, sid))
    with db.opened() as con:
        rows = [r for r in stories.list_stories(con, days=2, min_outlets=2)["rows"] if r["id"] == sid]
    assert len(rows) == 1 and rows[0]["line_title"] == "Cyberattack disrupts a retailer"


def test_top_story_cards_show_ratings_and_a_picture():
    build()
    with db.opened() as con, con:
        sid = desk.top_stories(con)[0]["id"]
        aids = [r[0] for r in con.execute("SELECT article_id FROM story_articles WHERE story_id=?", (sid,))]
        con.execute("UPDATE articles SET image='https://example.org/p.jpg' WHERE id=?", (aids[0],))
        con.execute("UPDATE article_slants SET tone=-2, piece='analysis', certainty='claimed', sensational=3 "
                    "WHERE article_id=?", (aids[0],))
        f = desk.story_facts(con, sid)
    assert f["image"] == "https://example.org/p.jpg" and f["tone"] is not None and f["tone_label"] == "bad"
    assert f["pieces"].get("analysis") == 1 and f["claimed"] >= 1 and f["sensational"] >= 1
    assert f["lean"] is not None
    web = TestClient(app)
    r = web.get("/")
    assert 'class="card story2 lead' in r.text and 'src="https://example.org/p.jpg"' in r.text
    assert "Stance to power" in r.text and "rest on claims" in r.text and "sensational headline" in r.text
    from newsdesk import config
    config.save_setting("desk_pictures", False)
    assert "example.org/p.jpg" not in web.get("/").text          # pictures can be switched off
