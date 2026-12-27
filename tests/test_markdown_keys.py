"""Pages as Markdown, and the keyboard keys."""
from fastapi.testclient import TestClient

from newsdesk import config, interests, md
from newsdesk.api import app
from test_v1 import filled  # noqa: F401


def test_pages_as_markdown(filled):  # noqa: F811
    c = TestClient(app)
    want = {"/": ["## Top stories, last 24 hours", "1. [Quake hits Japan](<http", "## Coming up", "## People are searching for", "Earthquake (Japan)"],
            "/week": ["(so far)", "## Top stories", "A quake of magnitude 7 struck", "Aid reaches Tohoku"],
            f"/story/{filled['quake']}": ["# Quake hits Japan", "20 articles from 20 outlets", "## What happened", "(Sendai)", "## Versions differ: deaths", "30 dead (says police): Outlet 1",
                                          "## How each side tells it", "## Articles"],
            f"/storyline/{filled['line']}": ["# Quake in Japan", "24 articles", "## Timeline", "## Coming up", "Parliament votes on the aid budget", "## Stories", "Aid reaches Tohoku"]}
    for path, words in want.items():
        r = c.get(path, params={"format": "md"})
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/markdown"), path
        for w in words:
            assert w in r.text, (path, w, r.text)
        assert "localhost" not in r.text and "127.0.0.1" not in r.text          # those links work only on this PC
        page = c.get(path).text
        assert 'class="copymd"' in page
    assert [x["id"] for x in interests.read_log() if x["kind"] == "story"].count(str(filled["quake"])) == 1   # copying is not opening


def test_markdown_shows_text_as_it_is():
    assert md.esc("A [b] *c*\n_d_ <i>") == r"A \[b\] \*c\* \_d\_ \<i\>"
    assert md.link("T", "javascript:alert(1)") == "T" and md.link("T", "https://a.b/x_(1)>") == "[T](<https://a.b/x_(1)%3E>)"
    assert md._n(1, "story") == "1 story" and md._n(1200, "story") == "1,200 stories" and md._n(2, "outlet") == "2 outlets"


def test_empty_desk_as_markdown():
    assert "Nothing collected yet" in TestClient(app).get("/?format=md").text


def test_keys_and_their_switch():
    c = TestClient(app)
    t = c.get("/stories").text
    assert 'id="showkeys"' in t and "dialog class=\"keys\"" in t and "addEventListener('keydown'" in t
    c.post("/switch", data={"key": "keys_on", "on": "0"}, headers={"referer": "http://testserver/stories"})
    t = c.get("/stories").text
    assert "Keyboard keys are off" in t and "addEventListener('keydown'" not in t
    assert config.load_settings()["keys_on"] is False


def test_watch_from_a_story_page(filled):  # noqa: F811
    c = TestClient(app)
    page = c.get(f"/story/{filled['quake']}").text
    assert "Its storyline is watched: stop" in page and f'action="/storyline/{filled["line"]}/watch"' in page
    r = c.post(f"/storyline/{filled['line']}/watch", data={"on": "0"}, headers={"referer": f"http://testserver/story/{filled['quake']}"}, follow_redirects=False)
    assert r.headers["location"] == f"/story/{filled['quake']}" and "Watch its storyline" in c.get(f"/story/{filled['quake']}").text


