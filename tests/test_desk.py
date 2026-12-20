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
