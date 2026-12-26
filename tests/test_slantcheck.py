from fastapi.testclient import TestClient

from newsdesk import db, slantcheck
from newsdesk.api import app
from test_score import build
from test_slant import fake_model


def test_pick_score_rate_and_report():
    build()
    web = TestClient(app)
    assert "Pick the articles" in web.get("/leaning/check").text
    assert web.post("/leaning/check/pick").status_code == 200
    d = slantcheck.load()
    assert d["items"] and len(d["items"]) <= slantcheck.SET_SIZE
    ids = [str(it["id"]) for it in d["items"]]
    with db.opened() as con:
        again = slantcheck.pick(con)                       # the set is frozen once picked
    assert [str(it["id"]) for it in again["items"]] == ids
    form = {f"lean_{ids[0]}": "-2", f"est_{ids[0]}": "none"}
    if len(ids) > 1:
        form[f"lean_{ids[1]}"] = "0"
    r = web.post("/leaning/check", data=form)
    assert r.status_code == 200 and "Saved." in r.text
    sc = slantcheck.load()["scores"]
    assert sc[ids[0]] == {"lean": -2.0, "est": None, "at": sc[ids[0]]["at"]}
    c, _ = fake_model()
    with db.opened() as con:
        n = slantcheck.run(con, {"slant_on": True}, c, model="m", url="http://x")
        assert n == len(ids)
        assert slantcheck.run(con, {"slant_on": True}, c, model="m", url="http://x") == 0     # once per model and prompt
    rep = slantcheck.report()
    assert rep["rows"] and rep["rows"][0]["lean"]["n"] >= 1
    assert "Against your own scores" in web.get("/leaning/check").text


def test_compare_counts_steps_sides_and_angle():
    c = slantcheck.compare({"a": 0.0, "b": -1.0, "c": 2.0, "d": None, "e": 0.0},
                           {"a": 0.2, "b": 0.0, "c": -0.5, "d": None, "e": None})
    assert c["n"] == 5 and c["exact"] == 2 and c["one_step"] == 1 and c["further"] == 1
    assert c["other_side"] == 2 and c["angle_differs"] == 1      # -1 vs 0 changes side; 2 vs -0.5 too


def test_worker_picks_the_set_and_compares_prompts():
    build()
    c, _ = fake_model(lean=-1.5)
    with db.opened() as con:
        assert slantcheck.run(con, {"slant_on": True}, c, model="m", url="http://x") > 0      # picked and rated
    r = slantcheck.runs()
    first = next(iter(r))
    r["ollama:m:v9"] = {"at": "2099-01-01T00:00:00+00:00",
                         "got": {k: [(v[0] + 1 if v[0] is not None else None), v[1]] for k, v in r[first]["got"].items()}}
    slantcheck._write("slant_check_runs.json", r)
    rep = slantcheck.report()
    top = rep["rows"][0]
    assert top["by"] == "ollama:m:v9" and top["before"]["by"] == first
    lean = top["before"]["lean"]
    assert lean["n"] and lean["one_step"] + lean["angle_differs"] + lean["exact"] == lean["n"]
    page = TestClient(app).get("/leaning/check").text
    assert "Each prompt against the one before" in page and "ollama:m:v9" in page
