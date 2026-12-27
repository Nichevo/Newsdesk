from fastapi.testclient import TestClient

from newsdesk import db, worker
from newsdesk.api import app

client = TestClient(app)


def test_health_and_summary_before_and_after_worker():
    assert client.get("/health").json()["ok"] is True
    assert client.get("/summary").status_code == 503
    with db.opened() as con:
        db.migrate(con)
        worker.once(con)
    assert client.get("/summary").json()["format"] == 1


def test_desk_page_and_pause_button():
    assert "No sources yet" in client.get("/sources").text
    client.post("/pause")
    assert client.get("/status").json()["paused"] is True
    assert "Resume" in client.get("/sources").text
    client.post("/resume")
    assert client.get("/status").json()["paused"] is False


def test_desk_shows_sources_and_articles():
    from newsdesk import sources
    with db.opened() as con:
        db.migrate(con)
        sources.sync(con)
        con.execute("INSERT INTO articles(source_id, url, url_key, language, published_at, seen_at, headline) "
                    "VALUES ('tass.all', 'https://tass.ru/x', 'tass.ru/x', 'ru', '2026-12-18T00:00:00+00:00', "
                    "'2026-12-18T00:00:00+00:00', 'Заголовок <b>')")
        con.commit()
    page = client.get("/sources").text
    assert "TASS" in page and "never tried" in page
    assert "Заголовок &lt;b&gt;" in client.get("/articles").text
    assert client.get("/api/articles", params={"lang": "ru"}).json()[0]["outlet"] == "TASS"
    assert any(r["id"] == "bbc.world" for r in client.get("/api/sources").json())


def test_client_hang_ups_are_not_printed():
    import asyncio

    from newsdesk import api
    seen = []
    loop = asyncio.new_event_loop()
    try:
        loop.default_exception_handler = lambda ctx: seen.append(ctx)
        api._quiet_resets(loop, {"message": "x", "exception": ConnectionResetError(10054, "forcibly closed")})
        assert seen == []
        api._quiet_resets(loop, {"message": "x", "exception": ValueError("real")})
        assert len(seen) == 1
    finally:
        loop.close()
    with TestClient(api.app) as web:              # the handler is set when the app starts
        assert web.get("/api/entities").status_code == 200


def test_tab_icon_served_and_linked():
    r = client.get("/favicon.svg")
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml")
    assert client.get("/favicon.ico").text == r.text
    assert 'rel="icon" href="/favicon.svg"' in client.get("/sources").text
