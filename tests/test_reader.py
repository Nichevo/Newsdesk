import json

import httpx
from fastapi.testclient import TestClient

from newsdesk import db, reader
from newsdesk.api import app
from test_group import setup_news


def fake_translator(seen):
    def handler(req):
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3.6:35b"}]})
        body = json.loads(req.content)
        seen.append(body)
        items = json.loads(body["messages"][1]["content"])["items"]
        out = {"items": [{"i": it["i"], "en": "EN " + it["text"]} for it in items if "skip" not in it["text"]]}
        text = json.dumps(out, ensure_ascii=False)
        return httpx.Response(200, text=json.dumps({"message": {"content": text}, "done": False}) + "\n" + json.dumps({"done": True}))
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_paragraphs_and_translation_saved_as_they_come():
    ru_id = setup_news()
    seen = []
    paras = [{"orig": f"Абзац {k}" + (" skip" if k == 3 else ""), "en": None} for k in range(8)]
    reader.translate_paras(ru_id, "ru", paras, {}, fake_translator(seen))
    d = reader.load(ru_id)
    assert d["state"] == "done" and len(seen) == 2                     # 6 + 2 paragraphs
    assert d["paras"][0]["en"] == "EN Абзац 0" and d["paras"][3]["en"] == "(not translated)"
    assert "Russian" in seen[0]["messages"][0]["content"]
    assert reader.paragraphs("one\n\n two \nthree\n\n\n") == ["one", "two", "three"]


def test_fetch_is_polite():
    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private/")
        if req.url.path == "/gone":
            return httpx.Response(403)
        return httpx.Response(200, text="<html><body><article><p>" + "Real text here. " * 40 + "</p></article></body></html>")
    http = httpx.Client(transport=httpx.MockTransport(handler))
    assert reader.fetch("https://news.example/private/x", http)[0] is None
    assert "refused" in reader.fetch("https://news.example/gone", http)[1]
    text, err = reader.fetch("https://news.example/story", http)
    assert err is None and "Real text here" in text


def test_read_page():
    ru_id = setup_news()
    with db.opened() as con:
        en_id = con.execute("SELECT id FROM articles WHERE language='en' LIMIT 1").fetchone()[0]
        con.execute("UPDATE articles SET body=? WHERE id=?", ("First paragraph.\n\nSecond paragraph.", en_id))
        con.commit()
    web = TestClient(app)
    r = web.get(f"/read/{en_id}")
    assert r.status_code == 200 and "original page" in r.text and "First paragraph." in r.text
    d = web.get(f"/api/read/{en_id}").json()
    assert d["state"] == "done" and d["total"] == 2 and d["english"]
    assert web.post(f"/api/read/{en_id}/start").json()["started"] is False
    reader._save(ru_id, {"state": "done", "paras": [{"orig": "Удар", "en": "Strike"}], "by": "m"})
    d = web.get(f"/api/read/{ru_id}").json()
    assert d["paras"][0]["en"] == "Strike" and not d["english"]
    assert web.get("/read/999999").status_code == 404
    assert f'href="/read/{en_id}"' in web.get("/articles").text


def test_reader_marks_gpu_use_and_stops_on_pause(tmp_path, monkeypatch):
    from newsdesk import config, gpu
    ru_id = setup_news()
    monkeypatch.setenv("NEWSDESK_GPU_DIR", str(tmp_path))
    seen_busy = []

    def handler(req):
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3.6:35b"}]})
        body = json.loads(req.content)
        assert body["think"] is False                        # thinking off by default in the reader
        seen_busy.append(gpu.GUARD.state()["busy"])          # the worker would report the GPU busy now
        items = json.loads(body["messages"][1]["content"])["items"]
        text = json.dumps({"items": [{"i": it["i"], "en": "EN"} for it in items]})
        return httpx.Response(200, text=json.dumps({"message": {"content": text}}) + "\n")
    paras = [{"orig": f"Абзац {k}", "en": None} for k in range(3)]
    reader.translate_paras(ru_id, "ru", paras, {}, httpx.Client(transport=httpx.MockTransport(handler)))
    assert seen_busy == [True] and not gpu.GUARD.state()["busy"]   # mark gone afterwards
    assert not (config.home() / "state" / gpu.OTHER).exists()
    # a pause cuts a running request between pieces
    stops = iter([False, True])

    def slow(req):
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3.6:35b"}]})
        return httpx.Response(200, text="\n".join(json.dumps({"message": {"content": "x"}}) for _ in range(5)))
    from newsdesk import translate
    import pytest
    monkeypatch.setattr(translate.time, "monotonic", iter(range(0, 100)).__next__)
    with pytest.raises(gpu.Paused):
        translate.chat_json(httpx.Client(transport=httpx.MockTransport(slow)), "http://o", "m", "s", "u",
                            stop=lambda: next(stops))


def test_think_switch_dropped_for_models_without_it():
    from newsdesk import translate
    bodies = []

    def handler(req):
        body = json.loads(req.content)
        bodies.append(body)
        if "think" in body:
            return httpx.Response(400, json={"error": "model does not support thinking"})
        return httpx.Response(200, text=json.dumps({"message": {"content": "{}"}}) + "\n")
    out = translate.chat_json(httpx.Client(transport=httpx.MockTransport(handler)), "http://o", "m", "s", "u", think=False)
    assert out == "{}" and len(bodies) == 2 and "think" not in bodies[1]
