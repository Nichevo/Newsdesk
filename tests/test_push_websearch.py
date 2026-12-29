"""Phone messages (only the biggest news) and the daily web searches (within their caps)."""
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from newsdesk import api, collect, config, db, push, websearch
from newsdesk.api import app
from test_signs import NOW, art, iso, setup, story


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(collect, "polite_wait", lambda url: None)
    monkeypatch.setenv("BRAVE_API_KEY", "")


def crowd(con, n=60):
    with con:
        for i in range(n):
            con.execute("INSERT INTO outlets(id, name, country, ownership) VALUES (?,?,?,'independent')", (f"o{i}", f"Outlet {i}", ["USA", "FRA", "JPN", "BRA"][i % 4]))
            con.execute("INSERT INTO sources(id, outlet_id, kind, address, language, last_new) VALUES (?,?,'rss',?,'en',?)",
                        (f"o{i}.all", f"o{i}", f"https://feeds.outlet{i}.com/rss", iso(NOW)))


def big(con, title, start, outlets, themes="conflict", minutes=10, line=None):
    with con:
        sid = story(con, title, start, outlets, "JPN")
        con.execute("UPDATE stories SET themes=?, last_seen=? WHERE id=?", (themes, iso(NOW), sid))
        for i in range(outlets):
            art(con, f"o{i}", start + timedelta(minutes=minutes * i), title, (), sid)
        if line:
            con.execute("INSERT INTO storyline_stories(storyline_id, story_id) VALUES (?,?)", (line, sid))
    return sid


S = {**config.DEFAULTS, "ntfy_on": True, "ntfy_quiet_from": 0, "ntfy_quiet_to": 0}


def phone(status=200, got=None):
    got = got if got is not None else []

    def handler(req):
        got.append((str(req.url), json.loads(req.content)))
        return httpx.Response(status, json={"id": "x"})
    return httpx.Client(transport=httpx.MockTransport(handler)), got


def test_only_the_biggest_are_sent_once():
    con = setup()
    crowd(con)
    with con:
        line = con.execute("INSERT INTO storylines(title) VALUES ('Quake in Japan')").lastrowid
    a = big(con, "Quake hits Japan", NOW - timedelta(hours=11), 55, line=line)
    big(con, "Second quake story", NOW - timedelta(hours=10), 52, line=line)          # the same storyline within a day
    big(con, "Film star dies", NOW - timedelta(hours=11), 58, themes="")              # no topic of ours
    big(con, "Vote in parliament", NOW - timedelta(hours=11), 45)                     # big, not the biggest
    big(con, "Slow story", NOW - timedelta(hours=40), 55, minutes=40)                 # took more than a day
    http, got = phone()
    assert push.run(con, {**S, "ntfy_on": False}, http, NOW) == 0 and not got
    assert push.run(con, S, http, NOW) == 1
    url, msg = got[0]
    assert url.rstrip("/") == "https://ntfy.sh" and msg["title"] == "Quake hits Japan" and msg["topic"] == push.topic() and len(msg["topic"]) > 25
    assert msg["message"].startswith("55 outlets in 4 countries; it reached 50 outlets 8 hours after") and msg["click"].startswith("https://x/")
    assert push.run(con, S, http, NOW + timedelta(hours=1)) == 0                      # said already
    r = con.execute("SELECT kind, story_id, ok FROM pushes").fetchall()
    assert [tuple(x) for x in r] == [("big", a, 1)]
    assert [m["title"] for m in push.preview(con, S, now=NOW)] == ["Quake hits Japan"]
    assert {m["title"] for m in push.preview(con, {**S, "ntfy_level": "big"}, now=NOW)} == {"Quake hits Japan", "Vote in parliament"}
    assert push.preview(con, {**S, "ntfy_per_day": 0}, now=NOW) == []
    con.close()


def test_a_running_story_that_suddenly_grows():
    con = setup()
    crowd(con)
    a = big(con, "Threats against the island", NOW - timedelta(days=6), 20, minutes=60)
    steady = big(con, "The long war", NOW - timedelta(days=6), 20, minutes=60)
    with con:
        for h in range(5 * 24):                                                        # a few outlets an hour, day after day
            for k in range(2):
                art(con, f"o{(h + k * 7) % 25}", NOW - timedelta(days=5, hours=-h, minutes=k), "Talks go on", (), a)
            for k in range(9):
                art(con, f"o{(h * 9 + k) % 60}", NOW - timedelta(days=5, hours=-h, minutes=k), "Fighting goes on", (), steady)
        for i in range(55):                                                            # and then the strike itself
            art(con, f"o{i}", NOW - timedelta(minutes=200 - 2 * i), "The island is attacked", (), a)
        con.execute("UPDATE stories SET outlets=60, last_seen=? WHERE id IN (?,?)", (iso(NOW), a, steady))
    got = push.moments(con, S, NOW - timedelta(days=4), NOW)
    assert [(m["kind"], m["story_id"], m["title"]) for m in got] == [("surge", a, "The island is attacked")]
    assert "outlets in 4 countries within 6 hours, in a story running for 6 days" in got[0]["why"]
    later = push.moments(con, S, NOW - timedelta(hours=18), NOW + timedelta(minutes=50))
    assert [m["at"] for m in later] == [got[0]["at"]]                                  # a later look finds the same moment
    with con:                                                                          # its start was sent long ago: said again now
        con.execute("INSERT INTO pushes(at, day, kind, story_id, title, why, ok) VALUES (?,?,'big',?,'x','x',1)",
                    (iso(NOW - timedelta(days=5)), iso(NOW - timedelta(days=5))[:10], a))
    http, sent = phone()
    assert push.run(con, S, http, NOW) == 1 and sent[0][1]["title"] == "The island is attacked" and sent[0][1]["priority"] == 4
    assert push.run(con, S, http, NOW + timedelta(minutes=30)) == 0
    con.close()
    with db.opened(readonly=True) as ro:                                               # as the Phone alerts page reads it
        assert [m["title"] for m in push.preview(ro, S, days=3, now=NOW)] == ["The island is attacked"]


def test_failures_quiet_hours_and_turning_on():
    con = setup()
    crowd(con)
    big(con, "Quake hits Japan", NOW - timedelta(hours=11), 55)
    http, got = phone(429)
    assert push.run(con, S, http, NOW) == 0 and len(got) == 1
    assert push.run(con, S, http, NOW + timedelta(minutes=10)) == 0 and len(got) == 1             # no hammering
    assert "too many" in con.execute("SELECT error FROM pushes").fetchone()[0]
    http, got = phone()
    h = NOW.astimezone().hour
    assert push.run(con, {**S, "ntfy_quiet_from": h, "ntfy_quiet_to": (h + 2) % 24}, http, NOW + timedelta(minutes=5)) == 0
    push._save({**push.load(), "on_at": iso(NOW)})                                    # switched on after it was big already
    assert push.run(con, S, http, NOW + timedelta(hours=2)) == 0 and not got
    con.close()
    night = {"ntfy_quiet_from": 22, "ntfy_quiet_to": 7}
    assert [push.quiet(night, datetime(2026, 12, 27, x)) for x in (21, 22, 3, 6, 7)] == [False, True, True, True, False]


def test_jump_counts_only_for_watched_storylines():
    con = setup()
    crowd(con)
    with con:
        lines = [con.execute("INSERT INTO storylines(title, watched, pilot) VALUES (?,?,?)", (t, w, p)).lastrowid
                 for t, w, p in (("Watched", 1, 0), ("Pilot", 1, 1))]
        for l in lines:
            con.execute("INSERT INTO alerts(storyline_id, kind, day, what, at) VALUES (?,'jump',?,'about 5 times as many articles',?)", (l, iso(NOW)[:10], iso(NOW)))
    for l in lines:
        big(con, f"Story of {l}", NOW - timedelta(hours=12), 30, line=l)
    got = push.moments(con, S, NOW - timedelta(days=1), NOW)
    assert [(m["kind"], m["storyline_id"]) for m in got] == [("jump", lines[0])] and got[0]["why"] == "You watch Watched: about 5 times as many articles"
    con.close()


def brave(status=200, calls=None):
    calls = calls if calls is not None else []

    def handler(req):
        calls.append(req)
        res = [{"title": "Village chief on the strike", "url": "https://www.localpaper.ml/a?utm_source=x", "page_age": "2026-12-27T08:00:00"},
               {"title": "Again", "url": "https://localpaper.ml/a", "page_age": "bad"},
               {"title": f"Second look {len(calls)}", "url": f"https://news.localpaper.ml/{len(calls)}"},
               {"title": "Ours", "url": "https://edition.outlet3.com/b"}, {"title": "Video", "url": "https://www.youtube.com/watch?v=1"},
               {"title": "", "url": "https://empty.example/"}, {"title": "Bad", "url": "javascript:alert(1)"}]
        return httpx.Response(status, json={"type": "news", "results": res} if status == 200 else {"type": "ErrorResponse"})
    return httpx.Client(transport=httpx.MockTransport(handler)), calls


def test_searches_within_the_caps_and_only_new_outside_links(monkeypatch):
    con = setup()
    crowd(con)
    with con:
        ids = [con.execute("INSERT INTO storylines(title, watched) VALUES (?,1)", (f"Port strike {i}",)).lastrowid for i in range(4)]
        quiet_line = con.execute("INSERT INTO storylines(title, watched) VALUES ('Gone quiet',1)").lastrowid
    for i in ids:
        big(con, f"Strike {i}", NOW - timedelta(hours=5), 3, line=i)
    on = {**config.DEFAULTS, "brave_on": True, "brave_per_day": 3}
    http, calls = brave()
    assert websearch.run(con, config.DEFAULTS, http) == 0 and websearch.run(con, on, http) == 0 and not calls    # off; then no key
    monkeypatch.setenv("BRAVE_API_KEY", "test")
    assert websearch.run(con, on, http) == 4 and len(calls) == 3                     # the day's cap
    q = calls[0].url.params
    assert q["freshness"] == "pd" and q["q"].startswith("Port strike") and calls[0].headers["X-Subscription-Token"] == "test"
    assert websearch.run(con, on, http) == 0 and len(calls) == 3
    done = [r["target"] for r in con.execute("SELECT target FROM web_searches")]
    assert str(quiet_line) not in done
    rows = websearch.finds(con, "storyline", done[0])
    assert {r["site"] for r in rows} == {"localpaper.ml"} and "2026-12-27T08:00:00+00:00" in {r["published_at"] for r in rows}
    assert [(r["site"], r["n"], r["subjects"]) for r in websearch.to_add(con)] == [("localpaper.ml", 4, 3)]
    u = websearch.usage(con, on)
    assert (u["today"], u["month"], u["stopped"]) == (3, 3, None) and websearch.left({**u, "per_month": 3, "per_day": 15}) == 0
    # only what was not searched lately is left; a refusal ends the day
    http, calls = brave(429)
    more = {**on, "brave_per_day": 15}
    assert websearch.run(con, more, http) == 0 and len(calls) == 1
    assert websearch.usage(con, more)["stopped"] == 429 and websearch.run(con, more, http) == 0 and len(calls) == 1
    con.close()
    c = TestClient(app)
    r = c.get("/sources")
    assert "Outlets you might add" in r.text and "localpaper.ml" in r.text and "Search the web for what our outlets miss" in r.text
    assert "Found outside our outlets" in c.get(f"/storyline/{done[0]}").text


def test_site_of_a_link():
    got = [collect.site(u) for u in ("https://news.bbc.co.uk/x", "https://edition.cnn.com", "https://www.nzherald.co.nz/a", "elpais.com", "", "https://a.b.ml/x")]
    assert got == ["bbc.co.uk", "cnn.com", "nzherald.co.nz", "elpais.com", "", "b.ml"]


def test_phone_page(monkeypatch):
    con = setup()
    crowd(con)
    big(con, "Quake hits Japan", NOW - timedelta(hours=11), 55)
    con.close()
    config.save_setting("ntfy_quiet_to", 0)
    config.save_setting("ntfy_quiet_from", 0)
    c = TestClient(app)
    r = c.get("/phone")
    name = push.topic()
    assert r.status_code == 200 and name in r.text and "Quake hits Japan" in r.text and "1 message." in r.text
    said = []
    monkeypatch.setattr(api.push, "send", lambda s, title, text: said.append(title))
    assert "Test message sent" in c.post("/phone", data={"act": "test"}).text and said == ["Newsdesk test"]
    monkeypatch.setattr(api.push, "send", lambda s, title, text: "ntfy answered HTTP 500")
    assert "not sent" in c.post("/phone", data={"act": "test"}).text
    c.post("/phone", data={"act": "new"})
    assert push.topic() != name
    c.post("/phone", data={"act": "level", "level": "big"})
    assert config.load_settings()["ntfy_level"] == "big"
    c.post("/switch", data={"key": "ntfy_on", "on": "1"})
    assert config.load_settings()["ntfy_on"] is True and push.load()["on_at"]
