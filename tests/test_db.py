from newsdesk import db


def test_migrate_creates_all_tables_once():
    with db.opened() as con:
        assert db.migrate(con) == len(db.MIGRATIONS)
        assert db.migrate(con) == len(db.MIGRATIONS)  # second run changes nothing
        names = set(db.counts(con))
    assert {"sources", "articles", "stories", "storylines", "scores", "links", "summaries", "reports", "runs"} <= names


def test_wal_lets_a_reader_in_while_writing():
    with db.opened() as w:
        db.migrate(w)
        w.execute("BEGIN")
        w.execute("INSERT INTO sources(id, name, kind) VALUES ('x', 'X', 'rss')")
        with db.opened(readonly=True) as r:  # reader is not blocked and sees the last commit
            assert r.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 0
        w.execute("COMMIT")
        with db.opened(readonly=True) as r:
            assert r.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 1
