import json
from datetime import date, datetime, timedelta, timezone

import numpy as np
from fastapi.testclient import TestClient

from newsdesk import db, forecast, summary
from newsdesk.api import app

START = date(2015, 1, 1)


def fill(con, days=1500, countries=30, seed=1):
    """Fake GDELT counts: each country switches between calm and fighting now and then."""
    rng = np.random.default_rng(seed)
    rows = []
    for c in range(countries):
        code = "UKR" if c == 0 else "RUS" if c == 1 else f"Q{c:02d}"
        lvl, state = 0.1, 1 if c < 2 else 0
        for i in range(days):
            if rng.random() < 0.01 and c >= 2:
                state = 1 - state
            lvl += 0.05 * ((0.35 if state else 0.08) - lvl) + rng.normal(0, 0.005)
            tot = 300 + int(rng.poisson(50))
            f = int(tot * max(0.01, lvl))
            d = (START + timedelta(days=i)).isoformat()
            rows += [(d, code, 4, f, f, int(f * 0.4)), (d, code, 1, tot - f, tot - f, 0)]
    con.executemany("INSERT INTO gdelt_daily(day,country,quad,events,articles,violent) VALUES (?,?,?,?,?,?)", rows)
    con.executemany("INSERT INTO gdelt_days(day,status) VALUES (?, 'done')",
                    [((START + timedelta(days=i)).isoformat(),) for i in range(days)])
    con.execute("INSERT INTO storylines(id, title, countries, pilot) VALUES (1, 'Russia''s war in Ukraine', 'UKR,RUS', 1)")
    con.execute("INSERT INTO storylines(id, title, countries, pilot) VALUES (2, 'Nowhere', 'ZZZ', 1)")
    con.commit()


def test_needs_two_years_of_gdelt():
    with db.opened() as con:
        db.migrate(con)
        fill(con, days=400, countries=3)
        assert forecast.load(con) is None and forecast.run(con, {}) == 0


def test_backtest_beats_base_rate_and_knows_only_the_past(monkeypatch):
    monkeypatch.setattr(forecast, "TEST_FROM", date(2016, 6, 1))
    with db.opened() as con:
        db.migrate(con)
        fill(con)
        ser = forecast.load(con)
        prep = forecast.Prepared(ser)
        m = forecast.Model(prep).learn_until(800)
        assert all(prep.origins[j] + 90 <= 800 for j in range(m.next[90]))      # nothing learned from after the day
        bt = forecast.backtest(prep)
        r = bt["results"]["escalate_90"]
        assert r["cases"] > 100 and r["skill"] > 0 and r["calibration"]


def test_forecasts_made_weekly_shown_and_scored():
    later = datetime(2019, 2, 20, tzinfo=timezone.utc)
    with db.opened() as con:
        db.migrate(con)
        fill(con)
        assert forecast.run(con, {}, later) == 1                     # the storyline with no GDELT country is skipped
        assert forecast.run(con, {}, later + timedelta(days=2)) == 0  # once a week
        con.commit()
        got = forecast.latest(con)
        assert len(got) == 1 and got[0]["countries"] == ["UKR", "RUS"]
        ch = got[0]["chances"]
        assert set(ch) == {f"{k}_{h}" for k in forecast.KINDS for h in forecast.HORIZONS}
        assert all(0 < c["chance"] < 1 for c in ch.values())
        assert json.loads(forecast.backtest_saved() and json.dumps(forecast.backtest_saved()))["method"] == forecast.METHOD
        # pretend the forecasts were made 100 days before the last loaded day: they can be settled now
        con.execute("UPDATE forecasts SET made_at=?", ((START + timedelta(days=1350)).isoformat() + "T00:00:00+00:00",))
        assert forecast.score(con, forecast.load(con)) == 6
        con.commit()
        assert forecast.record(con)["escalate_30"]["cases"] == 1
        pkg = summary.build(con)
        assert pkg["forecasts"]["1"]["chances"]["calm_90"]["chance"] == ch["calm_90"]["chance"]
    c = TestClient(app)
    page = c.get("/forecasts").text
    assert "Russia&#x27;s war in Ukraine" in page and "How well the method did" in page and "Skill" in page
    assert "Chances ahead" in c.get("/storyline/1").text
    assert "No forecast yet" in c.get("/storyline/2").text


def test_settled_list_for_worldmodel():
    with db.opened() as con:
        db.migrate(con)
        con.execute("INSERT INTO storylines(id, title, countries, pilot) VALUES (7, 'Fighting in Sudan', 'SDN', 1)")
        con.executemany("INSERT INTO forecasts(storyline_id, made_at, horizon_days, kind, chance, method, outcome, scored_at, detail) "
                        "VALUES (7, ?, ?, ?, ?, 'gdelt-base-v1', ?, ?, ?)",
                        [("2026-09-01T00:00:00+00:00", 30, "escalate", 0.3, 1, "2026-10-02", json.dumps({"base": 0.25, "cases": 900})),
                         ("2026-09-01T00:00:00+00:00", 90, "calm", 0.4, None, None, "{}")])
        con.commit()
    got = TestClient(app).get("/api/forecasts/settled", params={"since": "2026-01-01"}).json()
    assert len(got) == 1 and got[0]["outcome"] == 1 and got[0]["base"] == 0.25 and got[0]["countries"] == ["SDN"]
    assert TestClient(app).get("/api/forecasts/settled", params={"since": "2026-12-01"}).json() == []
