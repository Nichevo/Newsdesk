from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from newsdesk import db, group, snapshots, summary, translate, trim, updates
from newsdesk.api import app
from test_score import build


def test_snapshots_written_once_per_finished_day():
    build()
    tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
    with db.opened() as con:
        assert snapshots.run(con, {}, datetime.now(timezone.utc) - timedelta(days=5)) == 0  # nothing over yet
        n = snapshots.run(con, {}, tomorrow + timedelta(days=1))
        assert n >= 1 and snapshots.run(con, {}, tomorrow + timedelta(days=1)) == 0
        con.commit()
        lid = con.execute("SELECT storyline_id FROM snapshots ORDER BY size DESC LIMIT 1").fetchone()[0]
        rows = snapshots.for_storyline(con, lid)
        assert rows and sum(r["size"] for r in rows) >= 3 and rows[0]["lanes"]["outlets"] >= 2
        assert rows[0]["summary"] and "ownership" in rows[0]["lanes"]
    assert "Day by day" in TestClient(app).get(f"/storyline/{lid}").text


def test_update_kinds():
    assert updates.kind("Russian drones struck Kharkiv overnight") == "escalation"
    assert updates.kind("Ceasefire talks resume in Doha") == "calming"
    assert updates.kind("Minister visits the front") == "development"
    assert updates.kind("Occupation forces arrest the freed prisoner at his home in Qalqilya") == "development"
    assert updates.kind("Demonstrators marched through Cork City, Ireland, at the 166th weekly rally") == "other"


def test_telegram_posts_are_war_updates():
    build()
    with db.opened() as con:
        src = con.execute("SELECT id FROM sources WHERE kind='telegram' LIMIT 1").fetchone()[0]
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        aid = con.execute("INSERT INTO articles(source_id, url, url_key, language, seen_at, headline, unchecked) "
                          "VALUES (?, 'https://t.me/x/1', 't.me/x/1', 'en', ?, 'Missile strike on Odesa port', 1)", (src, now)).lastrowid
        con.execute("INSERT INTO mentions(article_id, entity_id) VALUES (?, 'country:UKR')", (aid,))
        con.commit()
        got = updates.latest(con, 24)
        assert got[0]["id"] == aid and got[0]["kind"] == "escalation" and got[0]["countries"] == ["UKR"]
        assert updates.latest(con, 24, "RUS") == [] and summary.build(con)["war_updates"][0]["id"] == aid
        # a post in Arabic waits for its translation, then shows in English with the original kept
        ar = con.execute("INSERT INTO articles(source_id, url, url_key, language, seen_at, headline, unchecked) "
                         "VALUES (?, 'https://t.me/x/2', 't.me/x/2', 'ar', ?, 'قوات الاحتلال تعتقل الأسير', 1)", (src, now)).lastrowid
        march = con.execute("INSERT INTO articles(source_id, url, url_key, language, seen_at, headline, unchecked) "
                            "VALUES (?, 'https://t.me/x/3', 't.me/x/3', 'en', ?, 'Demonstrators marched through Cork City at the weekly rally', 1)",
                            (src, now)).lastrowid
        con.commit()
        k = {r["id"]: r["kind"] for r in updates.latest(con, 24)}
        assert k[ar] == "waiting" and k[march] == "other"
        assert ar not in {r["id"] for r in updates.latest(con, 24, english_only=True)}
        assert march not in {r["id"] for r in summary.build(con)["war_updates"]}
        assert translate.waiting(con, 10)[0]["id"] == ar                     # Telegram posts are translated first
        con.execute("INSERT INTO translations(article_id, field, by, text, made_at) VALUES (?, 'headline', 'test', "
                    "'Occupation forces arrest the prisoner', ?)", (ar, now))
        con.commit()
        r = next(x for x in updates.latest(con, 24, english_only=True) if x["id"] == ar)
        assert r["text"] == "Occupation forces arrest the prisoner" and r["original"] and r["kind"] == "development"
    page = TestClient(app).get("/updates?country=UKR").text
    assert "Missile strike on Odesa port" in page and "escalation" in page
    desk_html = TestClient(app).get("/").text
    assert "Occupation forces arrest the prisoner" in desk_html and "Cork City" not in desk_html
    assert 'title="Original: ' in desk_html


def test_trim_keeps_samples_counts_and_pilots(monkeypatch):
    build()
    monkeypatch.setattr(trim, "SAMPLE", 2)
    monkeypatch.setattr(trim, "SAMPLE_SMALL", 2)
    later = datetime.now(timezone.utc) + timedelta(days=100)
    with db.opened() as con:
        group.attach(con)
        con.execute("UPDATE articles SET lead='Lead text', body='Full text'")
        keep = con.execute("SELECT MIN(id) FROM articles").fetchone()[0]
        con.execute("UPDATE articles SET keep_full=1 WHERE id=?", (keep,))
        pilot_stories = {r[0] for r in con.execute(
            "SELECT ls.story_id FROM storyline_stories ls JOIN storylines l ON l.id=ls.storyline_id WHERE l.pilot=1")}
        counts = dict(con.execute("SELECT id, articles FROM stories").fetchall())
        vecs = con.execute("SELECT COUNT(*) FROM vec.avec").fetchone()[0]
        con.commit()
        assert trim.plan(con, {}, later)["waiting"] > 0
        n = trim.run(con, {}, later)
        assert n > 0 and trim.run(con, {"trim_on": False}, later) == 0
        assert dict(con.execute("SELECT id, articles FROM stories").fetchall()) == counts          # counts stay
        assert con.execute("SELECT COUNT(*) FROM vec.avec").fetchone()[0] < vecs
        assert con.execute("SELECT body FROM articles WHERE id=?", (keep,)).fetchone()[0] == "Full text"
        for sid in counts:
            sampled = con.execute("SELECT COUNT(*) FROM story_articles sa JOIN articles a ON a.id=sa.article_id "
                                  "WHERE sa.story_id=? AND a.lead IS NOT NULL", (sid,)).fetchone()[0]
            if sid in pilot_stories:
                assert sampled == counts[sid]          # pilot storylines are never trimmed
            else:
                assert sampled <= 2 + 1                # samples (+ a kept full text)
        assert con.execute("SELECT COUNT(*) FROM articles WHERE headline IS NULL OR headline=''").fetchone()[0] == 0
    assert "Trimming old articles" in TestClient(app).get("/pipeline").text


def test_spread_picks_first_and_last():
    assert trim.spread(list(range(10)), 3) == {0, 4, 9} or trim.spread(list(range(10)), 3) == {0, 5, 9}
    assert trim.spread([1, 2], 5) == {1, 2}


def test_war_updates_window_is_hours_not_days():
    build()
    with db.opened() as con:
        src = con.execute("SELECT id FROM sources WHERE kind='telegram' LIMIT 1").fetchone()[0]
        at = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat(timespec="seconds")
        old = con.execute("INSERT INTO articles(source_id, url, url_key, language, seen_at, headline, unchecked) "
                          "VALUES (?, 'https://t.me/x/9', 't.me/x/9', 'en', ?, 'Missile strike on Odesa port', 1)", (src, at)).lastrowid
        con.commit()
        assert old not in {r["id"] for r in updates.latest(con, 24)}
        assert old in {r["id"] for r in updates.latest(con, 36)}
