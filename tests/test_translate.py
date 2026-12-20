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
    translate._models.clear()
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


def test_cut_off_replies_are_retried_smaller_and_noted():
    from newsdesk import worker
    fill(30)
    calls = []

    def handler(req):
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3.6:35b"}]})
        body = json.loads(req.content)
        calls.append(body)
        items = json.loads(body["messages"][1]["content"])["items"]
        if len(items) > 2:              # a big batch runs out of room
            return httpx.Response(200, text=json.dumps({"message": {"content": '{"items": ['}, "done": True,
                                                        "done_reason": "length"}) + "\n")
        out = [{"i": it["i"], "h": "EN", "l": "lead"} for it in items]
        return httpx.Response(200, text=json.dumps({"message": {"content": json.dumps({"items": out})}, "done": True,
                                                    "done_reason": "stop"}) + "\n")
    c = httpx.Client(transport=httpx.MockTransport(handler))
    s = {"translate_per_run": 8, "translate_batch": 8}
    with db.opened() as con:
        want = min(8, con.execute("SELECT COUNT(*) FROM articles WHERE language<>'en' AND wire_of IS NULL").fetchone()[0])
        step = worker.Step("translate", lambda con, s: translate.run(con, s, c), lambda s: 5, heavy=True)
        r = worker.run_step(con, step, s)
        assert r["done"] == want and "cut off" in r["note"]
        assert all(b["think"] is False for b in calls)              # thinking off for translation by default
        assert con.execute("SELECT note FROM runs ORDER BY id DESC").fetchone()[0] == r["note"]
    assert translate.think_setting({"translate_think": "model"}, "translate_think", False) is None
    assert translate.think_setting({}, "translate_think", False) is False


def test_model_list_is_asked_once_per_quarter_hour(monkeypatch):
    asked = []

    def handler(req):
        asked.append(req.url.path)
        return httpx.Response(200, json={"models": [{"name": "qwen3.6:35b"}]})
    c = httpx.Client(transport=httpx.MockTransport(handler))
    for _ in range(5):
        assert translate.pick_model(c, "http://o") == "qwen3.6:35b"
    assert asked == ["/api/tags"]
    clock = [translate.time.monotonic() + translate.LIST_KEEP + 1]
    monkeypatch.setattr(translate.time, "monotonic", lambda: clock[0])
    translate.pick_model(c, "http://o")
    assert len(asked) == 2


def test_oldest_get_a_share_and_too_old_are_left():
    from datetime import datetime, timedelta, timezone
    from newsdesk import pipeline
    fill(80)
    with db.opened() as con:
        ids = [r[0] for r in con.execute("SELECT id FROM articles WHERE language<>'en' AND wire_of IS NULL ORDER BY id")]
        now = datetime.now(timezone.utc)
        for k, aid in enumerate(ids):              # spread over the last few days
            con.execute("UPDATE articles SET seen_at=? WHERE id=?", ((now - timedelta(hours=3 * k)).isoformat(), aid))
        old = ids[-1]
        con.execute("UPDATE articles SET seen_at=? WHERE id=?", ((now - timedelta(days=20)).isoformat(), old))
        con.commit()
        got = [r["id"] for r in translate.waiting(con, 8)]
        assert ids[0] in got and old not in got
        assert ids[-2] in got                       # the oldest still wanted gets its share
        st = {s["key"]: s for s in pipeline.now_counts(con)}
        assert st["translate"]["waiting"] == len(ids) - 1 and st["translate"]["held"] == 1
        assert st["slant"]["oldest_wait_min"] is not None and "translation" in st["slant"]["held_why"]
        assert st["slant"]["held"] == len(ids) - 1


def test_old_pieces_held_back_from_grouping():
    from datetime import datetime, timedelta, timezone
    from newsdesk import pipeline
    fill(10)
    with db.opened() as con:
        aid = con.execute("SELECT id FROM articles WHERE wire_of IS NULL ORDER BY id LIMIT 1").fetchone()[0]
        now = datetime.now(timezone.utc)
        con.execute("UPDATE articles SET seen_at=?, published_at=? WHERE id=?",
                    (now.isoformat(), (now - timedelta(days=400)).isoformat(), aid))
        con.commit()
        before = con.execute("SELECT COUNT(*) FROM articles WHERE wire_of IS NULL").fetchone()[0]
        st = {s["key"]: s for s in pipeline.now_counts(con)}
        assert st["group"]["held"] == 1 and st["group"]["waiting"] == before - 1
        assert "left out on purpose" in st["group"]["held_why"]


def test_pipeline_flow_and_held_passes(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from fastapi.testclient import TestClient
    from newsdesk import pipeline, worker
    from newsdesk.api import app
    fill(40)
    now = datetime.now(timezone.utc)
    with db.opened() as con:
        with con:
            con.execute("UPDATE articles SET seen_at=?", ((now - timedelta(minutes=30)).isoformat(),))
            for k in range(3):
                con.execute("INSERT INTO runs(step, method_version, started_at, finished_at, done) VALUES ('translate',1,?,?,?)",
                            ((now - timedelta(hours=k + 1)).isoformat(), (now - timedelta(hours=k + 1, minutes=-5)).isoformat(), 30))
        fl = {f["key"]: f for f in pipeline.flow(con, pipeline.now_counts(con))}
    t = fl["translate"]
    assert t["done_6h"] == 15.0 and t["arrive_6h"] > 0 and t["by_day"] and t["state"] in ("catching up", "falling behind", "clear")
    assert sum(t["by_day"].values()) == t["waiting"]
    worker.note_pass(True, False)
    worker.note_pass(False, True)
    hw = pipeline.heavy_waits(1)
    assert hw[-1]["passes"] == 2 and hw[-1]["held_pct"] == 50 and hw[-1]["paused_pct"] == 50
    r = TestClient(app).get("/pipeline")
    assert r.status_code == 200 and "Keeping up?" in r.text and "Model time per hour" in r.text
    d = TestClient(app).get("/api/pipeline").json()
    assert d["flow"] and d["model_time"]
