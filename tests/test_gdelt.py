import io
import random
import zipfile
from datetime import date, timedelta

import httpx

from newsdesk import db, gdelt
from fastapi.testclient import TestClient
from newsdesk.api import app


def row(a1, a2, root, quad, gold, narts, tone):
    r = [""] * 58
    r[1] = "20261201"
    r[7], r[17], r[28], r[29], r[30], r[33], r[34] = a1, a2, root, str(quad), str(gold), str(narts), str(tone)
    return "\t".join(r)


def zipped(lines):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("x.export.CSV", "\n".join(lines) + "\n")
    return b.getvalue()


def test_aggregate_counts_both_actors_and_kinds():
    agg = gdelt.aggregate(gdelt.read_zip(zipped([
        row("UKR", "RUS", "19", 4, -10, 5, -8),
        row("RUS", "RUS", "14", 3, -2, 1, -3),   # same country twice counts once
        row("USA", "", "04", 1, 1, 2, 1),
        row("EUR", "X1", "04", 1, 1, 1, 1),       # regional codes stay, broken ones go
        "short\trow",
    ])))
    assert agg[("UKR", 4)][:2] == [1, 5] and agg[("RUS", 4)][5] == 1
    assert agg[("RUS", 3)][4] == 1 and agg[("RUS", 3)][0] == 1
    assert ("USA", 1) in agg and ("EUR", 1) in agg and not any(k[0] == "X1" for k in agg)


def test_run_loads_missing_days_newest_first_and_marks_gaps():
    seen = []

    def handler(req):
        seen.append(req.url.path)
        if "20261201" in req.url.path:
            return httpx.Response(404)
        return httpx.Response(200, content=zipped([row("NZL", "AUS", "04", 1, 3, 2, 2)]))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    s = {"gdelt_from": "2026-11-28", "gdelt_days_per_run": 400, "gdelt_gap_seconds": 0}
    with db.opened() as con:
        db.migrate(con)
        got = gdelt.run(con, s, client)
        # stops at yesterday; nothing more to fetch on a second run up to then
        assert got == len(seen) - 1
        assert seen[0] > seen[-1]
        st = dict(con.execute("SELECT day, status FROM gdelt_days").fetchall())
        assert st["2026-12-01"] == "none" and st["2026-11-28"] == "done"
        assert con.execute("SELECT SUM(events) FROM gdelt_daily WHERE country='NZL'").fetchone()[0] == got
        assert gdelt.run(con, s, client) == 0


def test_series_unusual_and_page():
    rnd = random.Random(2)
    end = date.today() - timedelta(days=1)
    with db.opened() as con:
        db.migrate(con)
        for i in range(120):
            d = (end - timedelta(days=i)).isoformat()
            agg = {("SDN", 4): [rnd.randint(20, 30) * (6 if i < 7 else 1), 50, -100.0, -300.0, 0, 5],
                   ("SDN", 1): [40, 80, 100.0, 80.0, 0, 0], ("NZL", 1): [60, 90, 50.0, 90.0, 1, 0],
                   ("NZL", 4): [30, 10, -10.0, -10.0, 0, 0]}
            gdelt.save_day(con, d, agg, "test")
        s = gdelt.country_series(con, "SDN", "month")
        assert len(s["periods"]) >= 4 and sum(s["quads"][4]) > 0 and len(s["tone"]) == len(s["periods"])
        u = gdelt.unusual(con)
        assert u[0]["country"] == "SDN" and u[0]["force_ratio"] > 3
        assert gdelt.progress(con)["days_done"] == 120
    c = TestClient(app)
    r = c.get("/history?country=SDN&per=month")
    assert r.status_code == 200 and "Unusual this week" in r.text
    assert c.get("/history").status_code == 200


def test_topic_line_matches_topics_and_shows_on_page():
    end = date.today() - timedelta(days=2)
    with db.opened() as con:
        db.migrate(con)
        for i in range(60):
            d = (end - timedelta(days=i)).isoformat()
            gdelt.save_day(con, d, {("SDN", 4): [10 + (i == 0) * 90, 5, -1.0, -1.0, 0, 3],
                                    ("RUS", 4): [5, 5, -1.0, -1.0, 2, 1], ("NZL", 1): [7, 5, 1.0, 1.0, 1, 0]}, "test")
        days = [(date.today() - timedelta(days=k)).isoformat() for k in range(29, -1, -1)]
        line = gdelt.topic_line(con, "conflict", days)
        assert line["values"][-1] is None and line["values"][-3] == 105   # not loaded yet / spike day
        assert line["usual"] == 15 and not line["empty"]
        assert gdelt.topic_line(con, "society", days)["values"][-3] == 3  # protests column
        assert gdelt.topic_line(con, "food", days) is None
    c = TestClient(app)
    assert "GDELT force and conflict events" in c.get("/topic/conflict?days=7").text
    assert "no GDELT line" in c.get("/topic/food").text


def test_a_recent_day_not_out_yet_is_asked_again():
    import httpx

    from datetime import datetime, timedelta, timezone
    from newsdesk import db, gdelt
    yday = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
    old = "2025-06-26"
    with db.opened() as con:
        db.migrate(con)
        with con:  # noted before this fix: yesterday asked just after midnight, an old day really missing
            con.execute("INSERT INTO gdelt_days(day, status, rows, fetched_at) VALUES (?, 'none', 0, ?)", (yday, yday + "T00:05:00+00:00"))
            con.execute("INSERT INTO gdelt_days(day, status, rows, fetched_at) VALUES (?, 'none', 0, '2026-12-19T15:00:00+00:00')", (old,))
        todo = gdelt.missing_days(con, old)
        assert yday in todo and old not in todo
        client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(404)))
        gdelt.run(con, {"gdelt_from": yday, "gdelt_gap_seconds": 0}, client=client)
        assert yday in gdelt.missing_days(con, yday)       # still to come, not marked missing
