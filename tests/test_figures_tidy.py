"""Against the figures (under-covered, news before figures) and the smaller tools (merge/split, watch,
translation check, whole-article translation, Wikidata names)."""
import json
from datetime import date, timedelta

import httpx
from fastapi.testclient import TestClient

from newsdesk import against, config, db, group, names, reader, tidyups
from newsdesk.api import app
from test_signs import NOW, art, iso, setup, story


def test_under_covered_sets_news_against_harm():
    con = setup()
    with con:
        for c in ("SDN", "UKR", "COD"):
            con.execute("INSERT OR IGNORE INTO entities(id, kind, name) VALUES (?,?,?)", (f"country:{c}", "country", c))
        for k in range(30):
            art(con, "us1", NOW - timedelta(days=1), "Ukraine", ("country:UKR",))
        for k in range(2):
            art(con, "us1", NOW - timedelta(days=1), "Sudan", ("country:SDN",))
        art(con, "nz1", NOW - timedelta(days=1), "Sudan from NZ", ("country:SDN",))
    fig = {"deaths": {"SDN": 5000, "UKR": 4000, "COD": 1000}, "displaced": {"SDN": 9e6, "COD": 6e6}, "made_at": iso(NOW), "year": 2026}
    d = against.under_covered(con, 30, fig=fig)
    rows = {r["country"]: r for r in d["rows"]}
    assert d["rows"][0]["country"] == "COD" and rows["COD"]["news"] == 0
    assert rows["SDN"]["harm"] == 55.0 and rows["UKR"]["ratio"] > 1 > rows["SDN"]["ratio"]
    nz = {r["country"]: r for r in against.under_covered(con, 30, "NZL", fig=fig)["rows"]}
    assert nz["SDN"]["news"] == 100.0
    assert against.under_covered(con, 30, fig={})["ready"] is False
    con.close()


def _months(n, start="2020-01"):
    out, m = [], start
    for _ in range(n):
        out.append(m)
        m = against._add(m, 1)
    return out


def test_news_before_figures_and_moved_here():
    con = setup()
    with con:
        con.execute("INSERT OR IGNORE INTO entities(id, kind, name) VALUES ('country:KEN','country','Kenya')")
        # news since 10 months ago; food stories about KEN: 5 a month, 20 in the month before a price jump
        first = NOW - timedelta(days=300)
        art(con, "us1", first, "first", ())
        this = against._month(NOW.date())
        jump = against._add(this, -2)
        before = against._add(jump, -1)
        for k in range(10):
            mo = against._add(this, k - 10)              # one story in each month: steps of 30 days skip or repeat a month on some dates
            n = 20 if mo == before else 5
            sid = story(con, f"Food {k}", datetime_of(mo), 3, "KEN")
            con.execute("UPDATE stories SET themes='food' WHERE id=?", (sid,))
            for j in range(n):
                art(con, "us1", datetime_of(mo), f"Maize prices {k}", ("country:KEN",), sid)
    series = {m: 5.0 + (0.1 if i % 2 else -0.1) for i, m in enumerate(_months(80, against._add(jump, -60)))}
    series[jump] = 15.0
    for m in list(series):
        if m > jump:
            series[m] = 15.0 + (0.1 if int(m[5:]) % 2 else -0.1)
    fig = {"series": {"m_food_cpi_yoy": {"KEN": series}}}
    rows = {r["indicator"]: r for r in against.news_before(con, fig, NOW.date())}
    food = rows["m_food_cpi_yoy"]
    assert food["moves"] >= 1 and food["first"] == 1 and food["lead_months"] == 1.0 and "news first 1 of" in food["verdict"]
    young = against.news_before(con, fig, (NOW - timedelta(days=200)).date())
    assert young[0]["verdict"].startswith("not enough history")
    with con:
        sid = story(con, "Kenya food price jump", datetime_of(jump), 3, "KEN")
    got = against.moved_here(con, sid, fig)
    assert got and got[0]["country"] == "KEN" and got[0]["month"] == jump and got[0]["change"] > 9
    con.close()


def datetime_of(month):
    from datetime import datetime, timezone
    return datetime(int(month[:4]), int(month[5:7]), 10, tzinfo=timezone.utc)


def test_merge_split_and_watch_through_the_worker():
    con = setup()
    group.attach(con)
    with con:
        a, b = story(con, "Quake hits city", NOW - timedelta(days=1), 2, "JPN"), story(con, "Earthquake in city", NOW - timedelta(days=1), 2, "JPN")
        lid = con.execute("INSERT INTO storylines(title) VALUES ('Quake')").lastrowid
        ids_a = [art(con, o, NOW - timedelta(hours=5), "Quake hits city", (), a) for o in ("us1", "uk1")]
        ids_b = [art(con, o, NOW - timedelta(hours=4), "Earthquake in city", (), b) for o in ("fr1", "de1", "jp1")]
    con.close()
    web = TestClient(app)
    assert web.post(f"/story/{a}/fix", data={"act": "merge", "other": f"http://127.0.0.1:8020/story/{b}"},
                    follow_redirects=False).status_code == 303
    assert "waiting for the worker" in web.get(f"/story/{a}").text
    web.post(f"/storyline/{lid}/watch", data={"on": "1"}, follow_redirects=False)
    assert "Watched: stop" in web.get(f"/storyline/{lid}").text          # shown at once, applied by the worker
    with db.opened() as con:
        assert tidyups.apply_requests(con) == 2
        assert con.execute("SELECT articles FROM stories WHERE id=?", (a,)).fetchone()[0] == 5
        assert tuple(con.execute("SELECT status, merged_into FROM stories WHERE id=?", (b,)).fetchone()) == ("merged", a)
        assert con.execute("SELECT watched FROM storylines WHERE id=?", (lid,)).fetchone()[0] == 1
    assert tidyups.pending() == []
    web.post(f"/story/{a}/fix", data={"act": "split", "a": [str(x) for x in ids_b]}, follow_redirects=False)
    with db.opened() as con:
        tidyups.apply_requests(con)
        new = con.execute("SELECT id, articles FROM stories WHERE id NOT IN (?,?)", (a, b)).fetchone()
        assert new["articles"] == 3 and con.execute("SELECT articles FROM stories WHERE id=?", (a,)).fetchone()[0] == 2
        kinds = [r[0] for r in con.execute("SELECT kind FROM fixes ORDER BY id")]
        assert kinds == ["merge", "split"]


def test_translation_check():
    con = setup()
    with con:
        x = art(con, "ru1", NOW, "Путин встретился с Си", ())
        y = art(con, "ru2", NOW, "Цены выросли", ())
        for aid, g, m in ((x, "Putin met Xi in Moscow", "Putin met with Xi in Moscow"), (y, "Prices rose sharply", "The bridge was closed")):
            con.execute("UPDATE articles SET language='ru' WHERE id=?", (aid,))
            con.execute("INSERT INTO translations(article_id, field, by, text, made_at) VALUES (?,?,?,?,?)", (aid, "headline", "gdelt", g, iso(NOW)))
            con.execute("INSERT INTO translations(article_id, field, by, text, made_at) VALUES (?,?,?,?,?)", (aid, "headline", "ollama:m:v1", m, iso(NOW)))
    got = tidyups.check_translations(con)
    assert [r["id"] for r in got] == [y]
    assert [r["id"] for r in tidyups.check_translations(con, [x, y])] == [y]
    con.close()
    r = TestClient(app).get("/translations")
    assert r.status_code == 200 and "The bridge was closed" in r.text


def test_whole_article_translated_in_idle_time():
    con = setup()
    with con:
        aid = art(con, "ru1", NOW, "Новости", ())
        con.execute("UPDATE articles SET language='ru', keep_full=1, full_at=?, body=? WHERE id=?",
                    (iso(NOW), "Первый абзац текста.\n\nВторой абзац текста.", aid))

    def handler(req):
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3.6:35b"}]})
        items = json.loads(json.loads(req.content)["messages"][1]["content"])["items"]
        text = json.dumps({"items": [{"i": it["i"], "en": f"Paragraph {it['i']}"} for it in items]})
        return httpx.Response(200, text="\n".join([json.dumps({"message": {"content": text}, "done": False}), json.dumps({"done": True})]))
    c = httpx.Client(transport=httpx.MockTransport(handler))
    assert tidyups.translate_full(con, {"ollama_url": "http://x"}, c) == 1
    st = reader.status(reader.article(con, aid))
    assert st["state"] == "done" and [p["en"] for p in st["paras"]] == ["Paragraph 0", "Paragraph 1"]
    assert tidyups.translate_full(con, {"ollama_url": "http://x"}, c) == 0
    con.close()


def test_wikidata_names_join_the_finder():
    con = setup()
    with con:
        con.execute("INSERT INTO entities(id, kind, name) VALUES ('person:Q7747','person','Vladimir Putin')")
        for k in range(25):
            art(con, "ru1", NOW - timedelta(days=1), "Путин", ("person:Q7747",))
        con.execute("UPDATE articles SET language='ru'")
    asked = []

    def handler(req):
        q = dict(httpx.QueryParams(req.content.decode()))["query"]
        asked.append(q)
        if "sitelinks" in q:
            return httpx.Response(200, json={"results": {"bindings": [
                {"name": {"value": "Vladimir Putin"}, "item": {"value": "http://www.wikidata.org/entity/Q7747"}, "n": {"value": "250"}},
                {"name": {"value": "Vladimir Putin"}, "item": {"value": "http://www.wikidata.org/entity/Q999"}, "n": {"value": "2"}}]}})
        return httpx.Response(200, json={"results": {"bindings": [
            {"item": {"value": "http://www.wikidata.org/entity/Q7747"}, "label": {"value": "Владимир Путин", "xml:lang": "ru"}},
            {"item": {"value": "http://www.wikidata.org/entity/Q7747"}, "alias": {"value": "ВВП", "xml:lang": "ru"}}]}})
    http = httpx.Client(transport=httpx.MockTransport(handler))
    assert tidyups.wikidata(con, {}, http, NOW) == 1 and len(asked) == 2 and '"ru"' in asked[1]
    assert tidyups.wikidata(con, {}, http, NOW) == 0                     # monthly
    # added to the finder for entities a names file lists
    (config.home() / "in").mkdir(exist_ok=True)
    (config.home() / "in" / "people.json").write_text(json.dumps({"entities": [{"id": "person:Q7747", "kind": "person", "name": "Vladimir Putin"}]}))
    e = next(x for x in names.load_entities() if x["id"] == "person:Q7747")
    assert e["names"]["ru"] == ["Владимир Путин"]
    con.close()


def test_figures_page():
    con = setup()
    con.close()
    r = TestClient(app).get("/figures")
    assert r.status_code == 200 and "Under-covered" in r.text and "No harm figures yet" in r.text and "not enough history" in r.text
