import json
from datetime import datetime, timedelta, timezone

import httpx
import numpy as np
from fastapi.testclient import TestClient

from newsdesk import db, fastpath, group, pipeline, sources, stories, translate
from newsdesk.api import app

TOPICS = {"kyiv": 0, "sudan": 1, "japan": 2, "tariff": 3}
DIM = 32


def fake_embedder(model="nomic-embed-text:latest"):
    rnd = np.random.default_rng(7)
    calls = []

    def handler(req):
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3.6:35b"}, {"name": model}]})
        body = json.loads(req.content)
        calls.append(body)
        out = []
        for text in body["input"]:
            low = text.lower()
            base = np.zeros(DIM)
            hit = [i for k, i in TOPICS.items() if k in low]
            if hit:
                base[hit[0]] = 1.0
            else:
                base = rnd.normal(size=DIM)
                base /= np.linalg.norm(base)
            out.append((base + rnd.normal(scale=0.04, size=DIM)).tolist())
        return httpx.Response(200, json={"embeddings": out})

    return httpx.Client(transport=httpx.MockTransport(handler)), calls


TAILS = ["", "officials say", "latest", "live updates", "what we know", "reports", "explained", "in pictures"]
ARTICLES = [  # (topic headline, how many outlets)
    ("Russian drones strike Kyiv overnight as Ukraine power grid hit", 5),
    ("Sudan: RSF attack on El Fasher kills dozens", 3),
    ("Strong earthquake hits northern Japan, tsunami warning issued", 6),
    ("United States raises tariffs on China, Beijing vows response", 4),
]


def setup_news():
    now = datetime.now(timezone.utc)
    with db.opened() as con:
        db.migrate(con)
        sources.sync(con)
        en = [r["id"] for r in con.execute(
            "SELECT s.id FROM sources s WHERE s.on_=1 AND s.kind='rss' AND s.language='en' GROUP BY s.outlet_id ORDER BY s.id LIMIT 8")]
        ru = con.execute("SELECT id FROM sources WHERE on_=1 AND kind='rss' AND language='ru' LIMIT 1").fetchone()[0]
        n = 0
        with con:
            for h, outlets in ARTICLES:
                for k in range(outlets):
                    t = (now - timedelta(hours=10 - k)).isoformat(timespec="seconds")
                    n += 1
                    con.execute("INSERT INTO articles(source_id, url, url_key, language, published_at, seen_at, headline, lead) "
                                "VALUES (?,?,?,?,?,?,?,?)", (en[k], f"https://x/{n}", f"x/{n}", "en", t, t, f"{h} {TAILS[k]}".strip(), "Detail"))
            # a Russian article: waits for its translation, then joins the Kyiv story
            t = (now - timedelta(hours=3)).isoformat(timespec="seconds")
            cur = con.execute("INSERT INTO articles(source_id, url, url_key, language, published_at, seen_at, headline, lead) "
                              "VALUES (?,?,?,?,?,?,?,?)", (ru, "https://x/ru", "x/ru", "ru", t, t, "Удар по Киеву", ""))
            ru_id = cur.lastrowid
            # Wikipedia items: one we have, one we do not
            day = now.date().isoformat()
            for key, text in [("wce:a", "Russian drones hit Kyiv, damaging the Ukraine power grid."),
                              ("wce:b", "A volcano erupts on the Reykjanes peninsula in Iceland.")]:
                con.execute("INSERT INTO testset(kind, day, input, expected, key) VALUES ('wiki_current_events',?,?,?,?)",
                            (day, text, "{}", key))
        fastpath.run(con, {})
    return ru_id


S = {"group_on": True, "embed_per_run": 1000}


def test_vectors_stories_storylines_and_check():
    ru_id = setup_news()
    c, calls = fake_embedder()
    with db.opened() as con:
        assert group.embed(con, S, c) == 18          # the Russian article waits for its English version
        assert group.meta(con, "model") == "nomic-embed-text:latest"
        assert calls[0]["input"][0].startswith("clustering: ")
        assert group.cluster(con, S) == 18
        rows = con.execute("SELECT title, articles, outlets, countries FROM stories WHERE status='open' ORDER BY articles DESC").fetchall()
        assert [r["articles"] for r in rows] == [6, 5, 4, 3]
        assert any("UKR" in r["countries"] for r in rows)
        # translated later: it joins the Kyiv story
        con.execute("INSERT INTO translations(article_id, field, by, text, made_at) VALUES (?,?,?,?,?)",
                    (ru_id, "headline", "test", "Strike on Kyiv", "2026-01-01"))
        con.commit()
        assert group.embed(con, S, c) == 1
        assert group.cluster(con, S) == 1
        kyiv = con.execute("SELECT st.id, st.articles, st.languages FROM stories st JOIN story_articles sa ON sa.story_id=st.id "
                           "WHERE sa.article_id=?", (ru_id,)).fetchone()
        assert kyiv["articles"] == 6 and kyiv["languages"] == 2
        lines = {r["key"]: r["id"] for r in con.execute("SELECT key, id FROM storylines WHERE pilot=1")}
        assert set(lines) == {"ukraine", "israel_gaza", "sudan", "us_china_trade", "migration"}
        inline = {r[0]: r[1] for r in con.execute("SELECT story_id, storyline_id FROM storyline_stories")}
        assert inline[kyiv["id"]] == lines["ukraine"]
        sudan = con.execute("SELECT id FROM stories WHERE title LIKE 'Sudan%'").fetchone()[0]
        assert inline[sudan] == lines["sudan"]
        japan = con.execute("SELECT id FROM stories WHERE title LIKE '%Japan%'").fetchone()[0]
        made = con.execute("SELECT pilot, title FROM storylines WHERE id=?", (inline[japan],)).fetchone()
        assert made["pilot"] == 0 and "Japan" in made["title"]   # 6 outlets, fits no pilot: a new storyline
        w = {r["key"]: r for r in con.execute("SELECT * FROM wiki_matches")}
        assert w["wce:a"]["sim"] > 0.9 and w["wce:a"]["story_id"] == kyiv["id"]
        assert w["wce:b"]["sim"] < 0.7
        rep = group.report(con, {})
        assert rep["recall"] == 0.5 and rep["stories"] == 4
        again = group.rebuild(con, S)
        assert again["stories"] == 4 and again["articles_placed"] == 19 and again["recall"] == 0.5


def test_wire_copy_follows_original_and_merge():
    setup_news()
    c, _ = fake_embedder()
    with db.opened() as con:
        first = con.execute("SELECT id, source_id FROM articles WHERE headline LIKE 'Sudan%' ORDER BY id LIMIT 1").fetchone()
        other = con.execute("SELECT id FROM sources WHERE language='en' AND kind='rss' AND id<>? ORDER BY id DESC LIMIT 1",
                            (first["source_id"],)).fetchone()[0]
        with con:
            cur = con.execute("INSERT INTO articles(source_id, url, url_key, language, published_at, seen_at, headline, wire_of, cleaned) "
                              "VALUES (?,?,?,?,?,?,?,?,1)", (other, "https://x/w", "x/w", "en", "2026-12-18T00:00:00+00:00",
                                                             "2026-12-18T00:00:00+00:00", "Sudan copy", first["id"]))
        group.embed(con, S, c)
        group.cluster(con, S)
        sid = con.execute("SELECT story_id FROM story_articles WHERE article_id=?", (cur.lastrowid,)).fetchone()[0]
        assert sid == con.execute("SELECT story_id FROM story_articles WHERE article_id=?", (first["id"],)).fetchone()[0]
        assert not con.execute("SELECT 1 FROM vec.avec WHERE article_id=?", (cur.lastrowid,)).fetchone()  # copies get no vector


def test_no_model_does_nothing():
    setup_news()

    def handler(req):
        return httpx.Response(200, json={"models": [{"name": "qwen3.6:35b"}]})

    with db.opened() as con:
        assert group.embed(con, S, httpx.Client(transport=httpx.MockTransport(handler))) == 0
        assert group.cluster(con, S) == 0


def test_pages_and_marks():
    setup_news()
    c, _ = fake_embedder()
    with db.opened() as con:
        group.embed(con, S, c)
        group.cluster(con, S)
        sid = con.execute("SELECT id FROM stories ORDER BY articles DESC LIMIT 1").fetchone()[0]
        lid = con.execute("SELECT id FROM storylines WHERE key='ukraine'").fetchone()[0]
        p = pipeline.all_pipeline(con, 7)
    assert {x["key"]: x for x in p["stages"]}["group"]["built"] is True
    web = TestClient(app)
    r = web.get("/stories?days=2&min_outlets=1")
    assert r.status_code == 200 and "earthquake hits northern Japan" in r.text and "Trial" in r.text
    assert web.get(f"/story/{sid}").status_code == 200
    assert web.get("/storylines").status_code == 200 and "Russia&#x27;s war in Ukraine" in web.get("/storylines").text
    assert web.get(f"/storyline/{lid}").status_code == 200
    r = web.get("/stories/check")
    assert r.status_code == 200 and "50%" in r.text and "volcano" in r.text
    r = web.post(f"/story/{sid}/mark", data={"mark": "good"}, follow_redirects=False)
    assert r.status_code == 303
    assert stories.load_marks()[str(sid)]["mark"] == "good"
    assert web.get("/api/stories/check").json()["good"] == 1
    assert web.get("/story/999999").status_code == 404


def test_tune_script_on_a_copy(home, tmp_path_factory, monkeypatch):
    import subprocess
    import sys
    from pathlib import Path
    setup_news()
    c, _ = fake_embedder()
    with db.opened() as con:
        group.embed(con, S, c)
        group.cluster(con, S)
        before = con.execute("SELECT COUNT(*) FROM stories").fetchone()[0]
    out = tmp_path_factory.mktemp("tune")
    script = Path(__file__).resolve().parents[1] / "scripts" / "tune_group.py"
    r = subprocess.run([sys.executable, str(script), "--src", str(home), "--out", str(out), "--joins", "0.8", "0.9"],
                       capture_output=True, text=True, env={**__import__("os").environ, "NEWSDESK_HOME": str(home)})
    assert r.returncode == 0, r.stderr
    summary = json.loads(next(out.glob("tune-summary-*.json")).read_text(encoding="utf-8"))
    assert summary["0.80"]["stories"] == 4
    text = (out / "tune-join-0.80.txt").read_text(encoding="utf-8")
    assert "Biggest 30 stories" in text and "Kyiv" in text
    with db.opened() as con:                         # the live database was not touched
        assert con.execute("SELECT COUNT(*) FROM stories").fetchone()[0] == before


def test_member_check_stops_centre_drift():
    from collections import Counter
    e = np.eye(4, dtype=np.float32)
    pool = group.Pool(4)
    j = pool.add_story(1, e[0] + e[1], 2, 0.0, 0.0, Counter(), [e[0], e[1]])
    v = group.unit(e[0] + e[1])
    assert float(pool.cen[j] @ v) > 0.99            # close to the centre ...
    assert pool.closest_member(j, v) < 0.75         # ... but like no article in it
    pool.join(j, 9, e[0], 1.0, set(), 1.0)
    assert pool.closest_member(j, e[0]) == 1.0


def test_old_resent_articles_left_out_and_multilingual_does_not_wait():
    ru_id = setup_news()
    with db.opened() as con:
        src = con.execute("SELECT id FROM sources WHERE on_=1 AND kind='rss' AND language='en' LIMIT 1").fetchone()[0]
        now = datetime.now(timezone.utc)
        with con:
            cur = con.execute("INSERT INTO articles(source_id, url, url_key, language, published_at, seen_at, headline, lead, cleaned) "
                              "VALUES (?,?,?,?,?,?,?,?,1)", (src, "https://x/old", "x/old", "en",
                                                             (now - timedelta(days=40)).isoformat(timespec="seconds"),
                                                             now.isoformat(timespec="seconds"), "Kyiv old piece resent", ""))
        old = cur.lastrowid
    c, _ = fake_embedder("bge-m3:latest")
    with db.opened() as con:
        assert group.embed(con, S, c) == 19                 # the Russian article goes in at once; the old piece not at all
        have = {r[0] for r in con.execute("SELECT article_id FROM vec.avec")}
        assert ru_id in have and old not in have


def test_worker_step_rebuilds_once_after_a_method_change():
    setup_news()
    c, _ = fake_embedder()
    with db.opened() as con:
        group.embed(con, S, c)
        group.cluster(con, S)
        assert group.meta(con, "method") is None
        group.run(con, S)
        assert group.meta(con, "method") == str(group.METHOD)
        n = con.execute("SELECT COUNT(*) FROM stories WHERE status<>'merged'").fetchone()[0]
        assert n == 4 and group.run(con, S) == 0


def test_moves_to_a_better_model_when_installed_then_groups_again_once():
    setup_news()
    c, _ = fake_embedder()                               # only nomic-embed-text installed
    with db.opened() as con:
        group.embed(con, S, c)
        group.run(con, S)
        assert group.meta(con, "model") == "nomic-embed-text:latest"
    c2, _ = fake_embedder("bge-m3:latest")               # bge-m3 pulled later (nomic still there too)
    def both(req):
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "nomic-embed-text:latest"}, {"name": "bge-m3:latest"}]})
        return c2._transport.handle_request(req)
    c3 = httpx.Client(transport=httpx.MockTransport(both))
    translate._models.clear()                            # as when the kept list runs out after 15 minutes
    with db.opened() as con:
        assert group.run(con, S) == 0                    # nothing new yet
        group.embed(con, {**S, "embed_per_run": 5}, c3)  # switches; only part of the vectors done
        assert group.meta(con, "model") == "bge-m3:latest" and group.meta(con, "method") == "switch"
        assert group.run(con, S) == 0                    # waits for the rest
        while group.embed(con, S, c3):
            pass
        assert group.run(con, S) == 19                   # all made again with the new model (the Russian one too)
        assert group.meta(con, "method") == str(group.METHOD)
        assert {r[0] for r in con.execute("SELECT DISTINCT model FROM vec.avec")} == {"bge-m3:latest"}


def test_limits_follow_the_model_unless_set():
    assert group.limit_for({}, "bge-m3:latest", "join") == 0.74
    assert group.limit_for({}, "bge-m3:latest", "member") == 0.72
    assert group.limit_for({}, "nomic-embed-text:latest", "merge") == 0.90
    assert group.limit_for({}, "something-else", "join") == 0.86
    assert group.limit_for({"group_join": 0.5}, "bge-m3:latest", "join") == 0.5


def test_storylines_about_the_same_thing_are_joined():
    setup_news()
    c, _ = fake_embedder()
    with db.opened() as con:
        group.embed(con, S, c)
        group.cluster(con, S)
        sids = [r[0] for r in con.execute("SELECT id FROM stories WHERE status='open' ORDER BY id LIMIT 3")]
        v = np.zeros(group.unpack32(con.execute("SELECT v FROM vec.svec LIMIT 1").fetchone()[0]).shape, dtype=np.float32)
        a, b, other = v.copy(), v.copy(), v.copy()
        a[-1], a[-2] = 1.0, 0.1
        b[-1], b[-2] = 1.0, 0.15
        other[-3] = 1.0
        ids = []
        with con:
            for k, (vec, cs) in enumerate([(a, "UKR,RUS"), (b, "UKR"), (other, "UKR")]):
                lid = con.execute("INSERT INTO storylines(title, countries, opened) VALUES (?,?,?)", (f"L{k}", cs, "2026-01-01")).lastrowid
                con.execute("INSERT INTO vec.lvec(storyline_id, v, n) VALUES (?,?,?)", (lid, group.pack32(vec), 2 - (k == 1)))
                con.execute("INSERT INTO storyline_stories(storyline_id, story_id) VALUES (?,?)", (lid, sids[k]))
                ids.append(lid)
            pilot = con.execute("SELECT id FROM storylines WHERE pilot=1 LIMIT 1").fetchone()[0]
            con.execute(f"UPDATE stories SET countries='UKR' WHERE id IN ({','.join(map(str, sids))})")
            # rows that point at the storyline that will be folded in must not block the merge
            con.execute("INSERT INTO forecasts(storyline_id, made_at, horizon_days, kind, chance, method) VALUES (?,?,?,?,?,?)",
                        (ids[1], "2026-01-02", 30, "escalate", 0.3, "test"))
            con.execute("INSERT INTO snapshots(storyline_id, day) VALUES (?,?)", (ids[1], "2026-01-02"))
            con.execute("INSERT INTO upcoming(storyline_id, day, what) VALUES (?,?,?)", (ids[1], "2026-02-01", "vote"))
        assert group.merge_storylines(con, {"storyline_merge": 0.835}) >= 1
        assert con.execute("SELECT COUNT(*) FROM forecasts WHERE storyline_id=?", (ids[1],)).fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM snapshots WHERE storyline_id=?", (ids[1],)).fetchone()[0] == 0
        assert con.execute("SELECT storyline_id FROM upcoming WHERE what='vote'").fetchone()[0] == ids[0]
        left = {r[0] for r in con.execute("SELECT id FROM storylines")}
        assert ids[0] in left and ids[1] not in left and ids[2] in left and pilot in left
        assert {r[0] for r in con.execute("SELECT story_id FROM storyline_stories WHERE storyline_id=?", (ids[0],))} >= {sids[0], sids[1]}
        assert group.merge_storylines(con, {"storyline_merge": 0.835}) == 0
        assert con.execute("SELECT countries FROM storylines WHERE id=?", (ids[0],)).fetchone()[0] == "UKR"   # from its stories


def test_a_running_story_is_named_after_its_last_day_and_lists_the_newest(monkeypatch):
    setup_news()
    now = datetime.now(timezone.utc)
    ago = lambda **kw: (now - timedelta(**kw)).isoformat(timespec="seconds")  # noqa: E731
    with db.opened() as con:
        group.attach(con)
        src = con.execute("SELECT id FROM sources LIMIT 1").fetchone()[0]
        sid = con.execute("INSERT INTO stories(title, status, first_seen, last_seen) VALUES ('x','open',?,?)", (ago(days=5), ago(hours=1))).lastrowid
        old, new = np.eye(1, 8, 0, dtype=np.float32)[0], np.eye(1, 8, 1, dtype=np.float32)[0]
        for i in range(40):
            late = i >= 34
            aid = con.execute("INSERT INTO articles(source_id, url, url_key, language, seen_at, headline) VALUES (?,?,?,'en',?,?)",
                              (src, f"https://r/{i}", f"r/{i}", ago(hours=40 - i) if late else ago(days=5, minutes=-i), "Island attacked" if late else "Threats grow")).lastrowid
            con.execute("INSERT INTO story_articles(story_id, article_id) VALUES (?,?)", (sid, aid))
            con.execute("INSERT INTO vec.avec(article_id, model, v) VALUES (?,'m',?)", (aid, group.pack16(new if late else old)))
        con.execute("INSERT INTO vec.svec(story_id, v, n) VALUES (?,?,40)", (sid, group.pack32(34 * old + 6 * new)))
        con.commit()
        assert group.story_title(con, sid) == "Island attacked"
        con.execute("UPDATE articles SET seen_at=? WHERE headline='Threats grow'", (ago(hours=30),))
        assert group.story_title(con, sid) == "Threats grow"                       # not running for days: the whole story's middle
        monkeypatch.setattr(stories, "LISTED", 6)
        d = stories.story(con, sid)
        assert len(d["articles"]) == 6 and [a["seen_at"] for a in d["articles"]] == sorted((a["seen_at"] for a in d["articles"]), reverse=True)
        assert sum(n for _, n in d["hours"]) == 40 and sum(n for _, n in d["languages"]) == 40
