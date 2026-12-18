import json

import httpx

from newsdesk import db, search, translate
from test_pages import fill


def fake_ollama(model="qwen3:14b", broken=False):
    calls = []

    def handler(req):
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "nomic-embed-text:latest"}, {"name": model}]})
        body = json.loads(req.content)
        calls.append(body)
        items = json.loads(body["messages"][1]["content"])["items"]
        if broken:
            return httpx.Response(200, json={"message": {"content": "not json"}})
        out = [{"i": it["i"], "h": f"EN {it['language']} {it['i']} Geneva talks", "l": "English lead"} for it in items]
        return httpx.Response(200, json={"message": {"content": json.dumps({"items": out})}})

    return httpx.Client(transport=httpx.MockTransport(handler)), calls


def test_pick_model_prefers_list_and_respects_setting():
    c, _ = fake_ollama("qwen3-coder:30b")
    assert translate.pick_model(c, "http://x") is None  # coder models change meanings
    c, _ = fake_ollama("qwen3:14b")
    assert translate.pick_model(c, "http://x") == "qwen3:14b"
    assert translate.pick_model(c, "http://x", "qwen3:14b") == "qwen3:14b"
    assert translate.pick_model(c, "http://x", "missing:1b") is None


def test_translates_non_english_and_indexes_english():
    fill(80)
    c, calls = fake_ollama()
    s = {"translate_on": True, "translate_per_run": 500, "translate_batch": 7}
    with db.opened() as con:
        n = translate.run(con, s, c)
        other = con.execute("SELECT COUNT(*) FROM articles WHERE language<>'en' AND wire_of IS NULL").fetchone()[0]
        assert n == other > 0
        assert all(len(json.loads(b["messages"][1]["content"])["items"]) <= 7 for b in calls)
        assert translate.run(con, s, c) == 0  # nothing left
        r = search.run(con, search.Query(q="English lead", lang="ru"))
        assert r["total"] > 0 and r["rows"][0]["en_headline"].startswith("EN Russian")
        # the original words still find it too
        assert search.run(con, search.Query(q="Женеве"))["total"] > 0


def test_bad_model_reply_saves_nothing():
    fill(30)
    c, _ = fake_ollama(broken=True)
    with db.opened() as con:
        assert translate.run(con, {"translate_per_run": 50}, c) == 0
        assert con.execute("SELECT COUNT(*) FROM translations").fetchone()[0] == 0


def test_no_ollama_is_quiet():
    def handler(req):
        raise httpx.ConnectError("refused")
    c = httpx.Client(transport=httpx.MockTransport(handler))
    with db.opened() as con:
        db.migrate(con)
        assert translate.run(con, {}, c) == 0
