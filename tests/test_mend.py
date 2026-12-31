import pytest

from newsdesk import collect, db
from newsdesk.mend import mend


@pytest.mark.parametrize("good", ["Iran’s navy", "“Quoted” words", "wait… – and — so", "café, Perú, São Paulo", "£5 and 30°C"])
def test_garbled_text_is_put_right(good):
    assert mend("".join(bytes([b]).decode("cp1252", "ignore") or chr(b) for b in good.encode())) == good
    assert mend(good) == good


@pytest.mark.parametrize("text", ["“AMANHÃ”", "MANHÃ – SÃO PAULO", "LIBERTÉ\u00a0!", "Château à Âge", "ÂGE", "Việt Nam: Ân xá", "Россия", None, ""])
def test_real_writing_is_left_alone(text):
    assert mend(text) == text


def test_feed_headlines_are_mended():
    assert collect.plain("World : Iranâ€™s <b>Navy</b>") == "World : Iran’s Navy"
    assert collect.plain("Iran&acirc;&euro;&trade;s Navy") == "Iran’s Navy"


def test_stored_headlines_are_mended_by_the_update(monkeypatch):
    with db.opened() as con:
        with monkeypatch.context() as m:
            m.setattr(db, "MIGRATIONS", db.MIGRATIONS[:24])
            db.migrate(con)
        con.execute("INSERT INTO sources(id, kind, address) VALUES ('x', 'rss', 'https://example.org/feed')")
        for i, h in enumerate(["UNâ€™s mission", "“AMANHÃ”"], 1):
            con.execute("INSERT INTO articles(id, source_id, url_key, seen_at, headline) VALUES (?,'x',?,'2026-12-31',?)", (i, str(i), h))
        con.execute("INSERT INTO stories(title) VALUES ('UNâ€™s mission')")
        con.commit()
        assert db.migrate(con) == len(db.MIGRATIONS)
        assert [r[0] for r in con.execute("SELECT headline FROM articles ORDER BY id")] == ["UN’s mission", "“AMANHÃ”"]
        assert con.execute("SELECT title FROM stories").fetchone()[0] == "UN’s mission"
