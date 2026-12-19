import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from newsdesk import db, gpu, translate
from newsdesk.api import app
from test_pages import fill


@pytest.fixture(autouse=True)
def gpu_dir(tmp_path, monkeypatch):
    d = tmp_path / "gpu"
    monkeypatch.setenv("NEWSDESK_GPU_DIR", str(d))
    monkeypatch.setattr(gpu, "GUARD", gpu.Guard())
    return d


def pause(d, data=None, raw=None):
    d.mkdir(parents=True, exist_ok=True)
    (d / "gpu-pause.json").write_text(raw if raw is not None else json.dumps(data or {}), encoding="utf-8")


def test_pause_file_rules(gpu_dir):
    assert gpu.pause_info()["paused"] is False
    pause(gpu_dir, raw="")
    p = gpu.pause_info()
    assert p["paused"] and p["by"] == "another program" and p["now"] and p["unload"]
    pause(gpu_dir, raw="{not json")
    assert gpu.pause_info()["paused"]
    pause(gpu_dir, raw='\ufeff{"by": "Forge", "reason": "Render", "now": false, "unload": false}')
    p = gpu.pause_info()
    assert (p["by"], p["reason"], p["now"], p["unload"]) == ("Forge", "Render", False, False)
    pause(gpu_dir, {"until": "2001-01-01T00:00:00Z"})
    p = gpu.pause_info()
    assert not p["paused"] and p["expired"]
    pause(gpu_dir, {"until": (time.time() + 3600) * 1000})          # epoch milliseconds
    assert gpu.pause_info()["paused"]
    pause(gpu_dir, {"until": time.time() - 5})                       # epoch seconds, passed
    assert gpu.pause_info()["expired"]
    pause(gpu_dir, {"by": "x" * 99})
    assert len(gpu.pause_info()["by"]) == 40


def test_state_file(gpu_dir):
    g = gpu.GUARD
    s = g.write_state(force=True)
    on_disk = json.loads((gpu_dir / "gpu-state.json").read_text())
    assert on_disk["v"] == 1 and on_disk["busy"] is False and on_disk["paused"] is False and on_disk["app"] == "newsdesk"
    with g.using(None, "qwen3.6:35b"):
        mid = json.loads((gpu_dir / "gpu-state.json").read_text())
        assert mid["busy"] and mid["model"] == "qwen3.6:35b" and mid["provider"] == "ollama" and mid["busySince"]
    pause(gpu_dir, {"by": "Forge", "until": "2099-01-01T00:00:00Z"})
    g.tick()
    s = json.loads((gpu_dir / "gpu-state.json").read_text())
    assert s["paused"] and not s["busy"] and s["pausedBy"] == "Forge" and s["pausedUntil"].startswith("2099")
    with pytest.raises(gpu.Paused):
        with g.using(None, "qwen3.6:35b"):
            pass
    pause(gpu_dir, {"until": "2001-01-01T00:00:00Z"})
    g.tick()
    s = json.loads((gpu_dir / "gpu-state.json").read_text())
    assert not s["paused"] and s["pauseFileExpired"]


def fake(gpu_dir, pause_mid=False):
    calls = []

    def handler(req):
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3.6:35b"}]})
        calls.append(req)
        if pause_mid:                         # Forge asks for the GPU while the model is answering
            pause(gpu_dir, {"by": "Forge"})
            gpu.GUARD.tick()
        items = json.loads(json.loads(req.content)["messages"][1]["content"])["items"]
        out = [{"i": it["i"], "h": "EN", "l": ""} for it in items]
        return httpx.Response(200, json={"message": {"content": json.dumps({"items": out})}})

    return httpx.Client(transport=httpx.MockTransport(handler)), calls


def test_translation_waits_while_paused(gpu_dir):
    fill(40)
    pause(gpu_dir, {"by": "Forge"})
    c, calls = fake(gpu_dir)
    with db.opened() as con:
        assert translate.run(con, {"translate_on": True, "translate_per_run": 50, "translate_batch": 5}, c) == 0
    assert calls == []
    (gpu_dir / "gpu-pause.json").unlink()
    with db.opened() as con:
        assert translate.run(con, {"translate_on": True, "translate_per_run": 50, "translate_batch": 5}, c) > 0


def test_pause_cuts_running_call_and_unloads(gpu_dir, monkeypatch):
    fill(40)
    unloaded = []
    monkeypatch.setattr(gpu.Guard, "unload", lambda self: unloaded.append(dict(self.used)))
    c, calls = fake(gpu_dir, pause_mid=True)
    with db.opened() as con:
        n = translate.run(con, {"translate_on": True, "translate_per_run": 50, "translate_batch": 5}, c)
    assert n == 0 and len(calls) == 1          # stopped at once, no second batch
    assert unloaded == [{"qwen3.6:35b": "chat"}]
    s = json.loads((gpu_dir / "gpu-state.json").read_text())
    assert s["paused"] and not s["busy"]


def test_desk_shows_pause(gpu_dir):
    fill(10)
    web = TestClient(app)
    assert "GPU in use" not in web.get("/").text
    pause(gpu_dir, {"by": "Forge", "reason": "Video render"})
    r = web.get("/")
    assert "GPU in use by Forge" in r.text and "Video render" in r.text
    j = web.get("/api/gpu").json()
    assert j["pause"]["paused"] and j["pause"]["by"] == "Forge"
