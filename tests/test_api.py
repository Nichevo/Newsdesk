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
    assert "No database yet" in client.get("/").text
    client.post("/pause")
    assert client.get("/status").json()["paused"] is True
    assert "Resume" in client.get("/").text
    client.post("/resume")
    assert client.get("/status").json()["paused"] is False
