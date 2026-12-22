import json

import httpx
from fastapi.testclient import TestClient

from newsdesk import db, group, slant
from newsdesk.api import app
from test_group import S, fake_embedder, setup_news


def fake_model(lean=-1.5, est=2.4, bad_items=()):
    calls = []

    def handler(req):
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3.6:35b"}, {"name": "nomic-embed-text:latest"}]})
        body = json.loads(req.content)
        calls.append(body)
        items = json.loads(body["messages"][1]["content"])["items"]
        out = [{"i": it["i"], "lean": None if "earthquake" in it["h"].lower() else lean, "est": 9 if it["i"] in bad_items else est,
                "tone": -2 if "earthquake" in it["h"].lower() else 0.4, "piece": "Opinion" if it["i"] == 1 else "report",
                "certainty": "claimed", "sensational": 7, "why": "quotes only officials"} for it in items]
        # streamed like Ollama: content in pieces, one JSON object a line
        text = json.dumps({"items": out})
        lines = [json.dumps({"message": {"content": text[k:k + 40]}, "done": False}) for k in range(0, len(text), 40)]
        return httpx.Response(200, text="\n".join(lines + [json.dumps({"done": True})]))

    return httpx.Client(transport=httpx.MockTransport(handler)), calls


def test_rates_articles_and_averages_outlets():
    setup_news()
    c, calls = fake_model(bad_items=(0,))
    s = {"slant_on": True, "slant_per_run": 100, "slant_batch": 6, "slant_min_articles": 2}
    with db.opened() as con:
        n = slant.rate(con, s, c)
        assert n == 18                                # English articles; the Russian one has no English yet
        assert "outlet" in calls[0]["messages"][1]["content"] and calls[0]["stream"] is True
        ests = {r[0] for r in con.execute("SELECT establishment FROM article_slants")}
        assert ests == {3.0, 2.4}                                                  # 9 is cut to the scale
        assert {r[0] for r in con.execute("SELECT by FROM article_slants")} == {"ollama:qwen3.6:35b:v3"}
        codes = con.execute("SELECT tone, piece, certainty, sensational FROM article_slants x JOIN articles a ON a.id=x.article_id "
                            "WHERE a.headline LIKE '%earthquake%'").fetchone()
        assert (codes["tone"], codes["certainty"], codes["sensational"]) == (-2.0, "claimed", 3)   # 7 cut to the scale
        assert {r[0] for r in con.execute("SELECT piece FROM article_slants")} == {"opinion", "report"}
        quake = con.execute("SELECT x.lean FROM article_slants x JOIN articles a ON a.id=x.article_id "
                            "WHERE a.headline LIKE '%earthquake%'").fetchall()
        assert quake and all(q["lean"] is None for q in quake)                      # no political angle: no lean
        assert slant.rate(con, s, c) == 0                                          # nothing left to do
        assert slant.outlet_averages(con, s) > 0
        o = con.execute("SELECT lean, establishment, slant_by FROM outlets WHERE lean IS NOT NULL LIMIT 1").fetchone()
        assert o["lean"] == -1.5 and o["slant_by"] == "measured"


def test_fixes_win_and_become_test_cases():
    setup_news()
    c, _ = fake_model()
    s = {"slant_on": True, "slant_per_run": 100, "slant_min_articles": 1}
    with db.opened() as con:
        slant.rate(con, s, c)
        aid = con.execute("SELECT article_id FROM article_slants LIMIT 1").fetchone()[0]
        oid = con.execute("SELECT s.outlet_id FROM articles a JOIN sources s ON s.id=a.source_id WHERE a.id=?", (aid,)).fetchone()[0]
    slant.add_fix("article", aid, "1", "", "reads right to me")
    slant.add_fix("outlet", oid, "2", "-1")
    with db.opened() as con:
        assert slant.run(con, {"slant_on": False, "slant_min_articles": 1}) == 2
        assert slant.import_fixes(con) == 0                                        # taken in once
        best = slant.article_scores(con, [aid])[aid]
        assert best["by"] == "fix" and best["lean"] == 1.0 and best["establishment"] is None
        o = con.execute("SELECT lean, establishment, slant_by FROM outlets WHERE id=?", (oid,)).fetchone()
        assert (o["lean"], o["establishment"], o["slant_by"]) == (2.0, -1.0, "fix")
        slant.outlet_averages(con, {"slant_min_articles": 1})
        assert con.execute("SELECT lean FROM outlets WHERE id=?", (oid,)).fetchone()[0] == 2.0   # measuring leaves a fix alone
        assert con.execute("SELECT COUNT(*) FROM testset WHERE kind LIKE 'slant%'").fetchone()[0] == 2
        assert con.execute("SELECT COUNT(*) FROM fixes WHERE kind='slant'").fetchone()[0] == 2
    slant.add_fix("outlet", oid, "clear", "")
    with db.opened() as con:
        slant.run(con, {"slant_on": False, "slant_min_articles": 1})
        assert con.execute("SELECT slant_by FROM outlets WHERE id=?", (oid,)).fetchone()[0] == "measured"


def test_pages():
    setup_news()
    c, _ = fake_model()
    e, _ = fake_embedder()
    with db.opened() as con:
        group.embed(con, S, e)
        group.cluster(con, S)
        slant.rate(con, {"slant_on": True, "slant_per_run": 100}, c)
        slant.outlet_averages(con, {"slant_min_articles": 1})
        oid = con.execute("SELECT id FROM outlets WHERE lean IS NOT NULL LIMIT 1").fetchone()[0]
        sid = con.execute("SELECT id FROM stories WHERE title LIKE '%Kyiv%'").fetchone()[0]
        lid = con.execute("SELECT id FROM storylines WHERE key='ukraine'").fetchone()[0]
    web = TestClient(app)
    r = web.get("/leaning")
    assert r.status_code == 200 and "Leaning" in r.text and '"lean": -1.5' in r.text
    r = web.get(f"/outlet/{oid}")
    assert r.status_code == 200 and "quotes only officials" in r.text
    assert web.get("/outlet/nope").status_code == 404
    r = web.post("/slant/fix", data={"kind": "outlet", "id": oid, "lean": "0.5", "est": "", "back": f"/outlet/{oid}"},
                 follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/outlet/{oid}?saved=1"
    assert web.post("/slant/fix", data={"kind": "outlet", "id": oid, "lean": "lots"}).status_code == 400
    assert slant.load_fixes()[-1]["lean"] == 0.5
    assert "left -1.5" in web.get(f"/story/{sid}").text
    j = web.get(f"/api/storyline/{lid}").json()
    assert sum(j["sides"]["sides"]["left"]) == 5 and 2.4 in j["sides"]["establishment"]


def test_v1_ratings_are_not_done_again_and_codes_reach_lists():
    setup_news()
    c, calls = fake_model()
    s = {"slant_on": True, "slant_per_run": 100, "slant_batch": 6, "slant_min_articles": 2}
    with db.opened() as con:
        aid = con.execute("SELECT id FROM articles WHERE language='en' LIMIT 1").fetchone()[0]
        con.execute("INSERT INTO article_slants(article_id, lean, by, made_at) VALUES (?,1,'ollama:qwen3.6:35b:v1','2026-01-01')", (aid,))
        con.commit()
        n = slant.rate(con, s, c)
        assert n == 17 and not con.execute("SELECT 1 FROM article_slants WHERE article_id=? AND by LIKE '%:v3'", (aid,)).fetchone()
        other = con.execute("SELECT article_id FROM article_slants WHERE by LIKE '%:v3' LIMIT 1").fetchone()[0]
        d = slant.leanings(con, [other])[other]
        assert d["tone_label"] == "neutral" and d["certainty"] == "claimed" and d["sensational"] == 3
        assert d["home"] in (True, False, None)
        sid = con.execute("SELECT story_id FROM story_articles WHERE article_id=?", (other,)).fetchone()
    assert "sensational headline" in TestClient(app).get("/articles").text


def test_v2_ratings_are_read_again():
    """Prompt v2 left the lean empty where v1 and v3 say centre, so its ratings are not counted as done."""
    setup_news()
    with db.opened() as con:
        aid = con.execute("SELECT id FROM articles WHERE language='en' LIMIT 1").fetchone()[0]
        con.execute("INSERT INTO article_slants(article_id, lean, by, made_at) VALUES (?,NULL,'ollama:qwen3.6:35b:v2','2026-01-01')", (aid,))
        con.commit()
        ids = {r["id"] for r in slant.waiting(con, slant.by_tag("qwen3.6:35b"), 100)}
        assert aid in ids
