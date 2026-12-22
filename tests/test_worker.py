from newsdesk import config, db, summary, worker


def test_once_writes_summary_then_waits_until_due():
    with db.opened() as con:
        db.migrate(con)
        first = worker.once(con)
        assert [r["step"] for r in first] == ["summary"]
        assert worker.once(con) == []  # not due again yet
    pkg = summary.read()
    assert pkg["format"] == summary.FORMAT and pkg["top_stories"] == []


def test_pause_skips_everything():
    worker.set_paused(True)
    with db.opened() as con:
        db.migrate(con)
        assert worker.once(con) == []
    worker.set_paused(False)
    assert not worker.paused()


def test_failing_step_is_noted(monkeypatch):
    def boom(con, s):
        raise RuntimeError("no network")
    monkeypatch.setattr(worker, "STEPS", [worker.Step("boom", boom, lambda s: 60)])
    with db.opened() as con:
        db.migrate(con)
        out = worker.once(con)
        assert out == [{"step": "boom", "error": "no network"}]
        row = con.execute("SELECT error FROM runs").fetchone()
        assert row[0] == "no network"


def test_heavy_steps_wait_for_quiet_hours_or_idle():
    s = config.load_settings()
    assert worker.heavy_allowed(s, hour=3, idle=0)        # quiet hours
    assert not worker.heavy_allowed(s, hour=14, idle=0.5)  # busy afternoon
    assert worker.heavy_allowed(s, hour=14, idle=5)       # idle afternoon
    assert worker.heavy_allowed({**s, "wait_for_idle": False}, hour=14, idle=0)


def test_settings_keep_only_known_keys():
    s = config.save_setting("summary_every_minutes", 30)
    assert s["summary_every_minutes"] == 30
    try:
        config.save_setting("nope", 1)
    except KeyError:
        pass
    else:
        raise AssertionError("unknown setting accepted")


def test_new_articles_come_in_between_long_steps(monkeypatch):
    calls = []
    step = lambda name: worker.Step(name, lambda con, s: calls.append(name) or 1, lambda s: 0)  # noqa: E731
    monkeypatch.setattr(worker, "STEPS", [step("collect"), step("fast"), step("slant"), step("events")])
    with db.opened() as con:
        db.migrate(con)
        worker.once(con)
    assert calls == ["collect", "fast", "slant", "collect", "fast", "events"]
