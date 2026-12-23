import sqlite3
import zipfile
from datetime import datetime, timedelta

from newsdesk import backup, config, db


def _setup(home, nas):
    config.save_setting("nas_backup_folder", str(nas))
    with db.opened() as con:
        db.migrate(con)
    (home / "state").mkdir(exist_ok=True)
    (home / "state" / "heartbeat.json").write_text("{}")
    (home / "state" / "story_marks.json").write_text("{}")
    (home / "raw" / "x").mkdir(parents=True)
    (home / "raw" / "x" / "feed.xml").write_text("<rss/>")
    (home / "sources.toml").write_text("# mine")


def test_weekly_copy_holds_the_database_and_settings_only(home, tmp_path):
    nas = tmp_path / "nas"
    nas.mkdir()
    _setup(home, nas)
    con = db.connect()  # the worker's own connection stays open, as while it runs
    assert backup.due()
    with db.opened() as c:
        assert backup.run(c, config.load_settings()) == 1
    con.close()
    [z] = backup.backups()
    assert z.parent == nas / "Newsdesk" and not list(z.parent.glob("*.part"))
    names = zipfile.ZipFile(z).namelist()
    assert {"news.sqlite", "settings.json", "sources.toml", "state/story_marks.json"} <= set(names)
    assert not any(n.startswith(("raw/", "out/")) or n in ("state/heartbeat.json", "vectors.sqlite") for n in names)
    out = tmp_path / "back"
    zipfile.ZipFile(z).extract("news.sqlite", out)
    assert sqlite3.connect(out / "news.sqlite").execute("SELECT COUNT(*) FROM runs").fetchone()[0] >= 0
    assert not backup.due()  # a week until the next
    assert backup.due(now=datetime.now() + timedelta(days=7))


def test_unreachable_nas_is_noted_and_tried_again_an_hour_later(home, tmp_path):
    _setup(home, tmp_path / "asleep")
    try:
        backup.make()
        raise AssertionError("should fail")
    except OSError as exc:
        assert "cannot be reached" in str(exc)
    assert backup.state()["error"] and not backup.due()
    assert backup.due(now=datetime.now() + timedelta(minutes=61))


def test_off_without_a_folder(home, monkeypatch):
    monkeypatch.delenv("NAS_BACKUP_FOLDER", raising=False)
    assert not backup.due() and backup.run(None, config.load_settings()) == 0
    monkeypatch.setenv("NAS_BACKUP_FOLDER", "\\\\box\\Backups")
    assert str(backup.folder()).endswith("Newsdesk")


def test_old_copies_are_removed_past_keep(home, tmp_path):
    nas = tmp_path / "nas"
    (nas / "Newsdesk").mkdir(parents=True)
    _setup(home, nas)
    config.save_setting("nas_backup_keep", 2)
    for d in ("2026-01-01-0300", "2026-01-08-0300", "2026-01-15-0300"):
        (nas / "Newsdesk" / f"{backup.PREFIX}{d}.zip").write_text("old")
    (nas / "Newsdesk" / "mine.txt").write_text("keep me")
    backup.make(say=lambda *_: None)
    left = [p.name for p in backup.backups()]
    assert len(left) == 2 and left[0].startswith(backup.PREFIX + "2026-01-15") and (nas / "Newsdesk" / "mine.txt").exists()
