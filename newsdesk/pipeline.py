"""The stages of analysis: how much each has done, how much waits, and how long things take.

Each stage counts what it has finished and what is waiting for it, and how long the oldest
waiting item has waited. Stages not built yet still show what would be waiting for them, so
the backlog they will start with is visible. Every hour the worker saves these counts to
pipeline_log, which gives the backlog over time. Run times come from the runs table.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

# what the slant step can take now: English (or already translated), not too old, not rated yet
SLANT_READY = ("SELECT {} FROM articles a WHERE a.wire_of IS NULL AND a.unchecked=0 AND a.seen_at>=:since "
               "AND (a.language='en' OR EXISTS (SELECT 1 FROM translations t WHERE t.article_id=a.id AND t.field='headline')) "
               "AND NOT EXISTS (SELECT 1 FROM article_slants x WHERE x.article_id=a.id)")

# company subjects the model has not read yet (same rule as company.waiting, without the "grew by half" re-reads)
COMPANY_WAIT = ("FROM company_news cn JOIN stories st ON st.id=cn.story_id WHERE cn.role='subject' AND st.status<>'merged' "
                "AND cn.model_articles IS NULL")

# a resent old piece: dated more than the collect age limit before it was seen (grouping leaves these out)
TOO_OLD = "(a.published_at IS NOT NULL AND julianday(a.seen_at) - julianday(a.published_at) > :max_age)"
GROUP_WAIT = ("FROM articles a WHERE a.wire_of IS NULL AND NOT " + TOO_OLD +
              " AND NOT EXISTS (SELECT 1 FROM story_articles sa WHERE sa.article_id=a.id)")

# items held back from a stage for a reason (shown under its waiting count): key -> (SQL count, why)
HELD = {
    "translate": ("SELECT COUNT(*) FROM articles a WHERE a.language<>'en' AND a.wire_of IS NULL AND a.seen_at<:since "
                  "AND NOT EXISTS (SELECT 1 FROM translations t WHERE t.article_id=a.id)",
                  "older than {days} days, not needed"),
    "group": ("SELECT COUNT(*) FROM articles a WHERE a.wire_of IS NULL AND " + TOO_OLD +
              " AND NOT EXISTS (SELECT 1 FROM story_articles sa WHERE sa.article_id=a.id)",
              "old pieces sent again (dated over {days} days before collected), left out on purpose"),
    "slant": ("SELECT COUNT(*) FROM articles a WHERE a.wire_of IS NULL AND a.unchecked=0 AND a.seen_at>=:since AND a.language<>'en' "
              "AND NOT EXISTS (SELECT 1 FROM translations t WHERE t.article_id=a.id AND t.field='headline')",
              "waiting for translation first"),
}

# key, name, what it does, built?, SQL for done, SQL for waiting, SQL for the oldest waiting time
STAGES = [
    ("collect", "Collected", "Fetched from feeds and Telegram, raw copy kept", True,
     "SELECT COUNT(*) FROM articles", None, None),
    ("fast", "Cleaned and tagged", "Wire copies found, countries tagged (fast path, every few minutes)", True,
     "SELECT COUNT(*) FROM articles WHERE cleaned=1", "SELECT COUNT(*) FROM articles WHERE cleaned=0",
     "SELECT MIN(seen_at) FROM articles WHERE cleaned=0"),
    ("translate", "Translated", "Headline and lead put into English by the local model (idle time and overnight)", True,
     "SELECT COUNT(DISTINCT article_id) FROM translations",
     "SELECT COUNT(*) FROM articles a WHERE a.language<>'en' AND a.wire_of IS NULL AND a.seen_at>=:since "
     "AND NOT EXISTS (SELECT 1 FROM translations t WHERE t.article_id=a.id)",
     "SELECT MIN(seen_at) FROM articles a WHERE a.language<>'en' AND a.wire_of IS NULL AND a.seen_at>=:since "
     "AND NOT EXISTS (SELECT 1 FROM translations t WHERE t.article_id=a.id)"),
    ("group", "Grouped into stories", "Similar articles in any language joined into one story (trial; non-English after translation)", True,
     "SELECT COUNT(DISTINCT article_id) FROM story_articles",
     "SELECT COUNT(*) " + GROUP_WAIT, "SELECT MIN(a.seen_at) " + GROUP_WAIT),
    ("extract", "Events and claims", "Who did what, numbers and who said them, pulled from stories 2+ outlets carry (idle time)", True,
     "SELECT COUNT(*) FROM stories WHERE events_at IS NOT NULL",
     "SELECT COUNT(*) FROM stories WHERE status<>'merged' AND outlets>=2 AND events_at IS NULL", None),
    ("score", "Scored", "Importance score with its parts", True,
     "SELECT COUNT(DISTINCT story_id) FROM scores",
     "SELECT COUNT(*) FROM stories st WHERE st.status<>'merged' AND st.score IS NULL", None),
    ("slant", "Left-right, good/bad and kind of piece",
     "One model read per article (idle time and overnight; English text needed): left-right, establishment, good or bad "
     "news, kind of piece, confirmed or claimed, sensational headline", True,
     "SELECT COUNT(DISTINCT article_id) FROM article_slants",
     SLANT_READY.format("COUNT(*)"), SLANT_READY.format("MIN(a.seen_at)")),
    ("company", "Company news read by the model",
     "Good or bad for each company a story is mainly about (MarketMonitor); sent as not checked until read (idle time)", True,
     "SELECT COUNT(*) FROM company_news WHERE role='subject' AND by LIKE 'ollama:%'",
     "SELECT COUNT(*) " + COMPANY_WAIT, "SELECT MIN(cn.made_at) " + COMPANY_WAIT),
    ("outcomes", "Did it happen?",
     "Dates, deadlines, threats and predictions checked a day after they were due (local model, idle time)", True,
     "SELECT COUNT(*) FROM upcoming WHERE status<>'open'",
     "SELECT COUNT(*) FROM upcoming WHERE status='open' AND day<date('now','-1 day')", None),
    ("signs", "Early signs looked for",
     "Stories that broke (10+ outlets in 24 hours, or a storyline turning point): 30 days looked back for earlier signs", True,
     "SELECT COUNT(*) FROM big_stories WHERE checked_at IS NOT NULL",
     "SELECT COUNT(*) FROM big_stories WHERE checked_at IS NULL", None),
    ("learn", "People, organisations and places learned",
     "Names the events step pulled out, matched once a week on Wikidata (or kept when 5+ outlets use them for 2+ weeks)", True,
     "SELECT COUNT(*) FROM profiles",
     "SELECT COUNT(*) FROM (SELECT norm FROM names_seen GROUP BY norm HAVING COUNT(*)>=2) n "
     "WHERE NOT EXISTS (SELECT 1 FROM name_lookups l WHERE l.norm=n.norm)", None),
    ("fulltext", "Full text kept", "Whole article saved for stories above the interest level", True,
     "SELECT COUNT(*) FROM articles WHERE full_at IS NOT NULL AND full_error IS NULL",
     "SELECT COUNT(*) FROM articles WHERE keep_full=1 AND full_at IS NULL",
     "SELECT MIN(seen_at) FROM articles WHERE keep_full=1 AND full_at IS NULL"),
]


def _minutes_since(iso: str | None, now: datetime) -> float | None:
    if not iso:
        return None
    try:
        return round((now - datetime.fromisoformat(iso)).total_seconds() / 60, 1)
    except ValueError:
        return None


def now_counts(con, max_age_days: float = 14) -> list[dict]:
    now = datetime.now(timezone.utc)
    p = {"since": (now - timedelta(days=max_age_days)).isoformat(timespec="seconds"), "max_age": float(max_age_days)}
    q = lambda sql: con.execute(sql, {k: v for k, v in p.items() if f":{k}" in sql}).fetchone()[0]  # noqa: E731
    out = []
    for key, name, what, built, done_sql, wait_sql, oldest_sql in STAGES:
        done = q(done_sql) or 0
        waiting = q(wait_sql) or 0 if wait_sql else 0
        oldest = _minutes_since(q(oldest_sql), now) if oldest_sql and waiting else None
        row = {"key": key, "name": name, "what": what, "built": built, "done": done, "waiting": waiting,
               "oldest_wait_min": oldest}
        if key in HELD:
            row["held"] = q(HELD[key][0]) or 0
            row["held_why"] = HELD[key][1].format(days=int(max_age_days))
        out.append(row)
    return out


def snapshot(con, s: dict | None = None) -> int:
    """Save this hour's counts (the worker runs this hourly)."""
    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:00")
    rows = now_counts(con)
    with con:
        con.executemany("INSERT OR REPLACE INTO pipeline_log(at, stage, done, waiting, oldest_wait_min) VALUES (?,?,?,?,?)",
                        [(at, r["key"], r["done"], r["waiting"], r["oldest_wait_min"]) for r in rows])
    return len(rows)


def history(con, days: int) -> dict:
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:00")
    out: dict = {}
    for r in con.execute("SELECT at, stage, done, waiting, oldest_wait_min FROM pipeline_log WHERE at>=? ORDER BY at",
                         (since,)):
        out.setdefault(r["stage"], []).append({"at": r["at"], "done": r["done"], "waiting": r["waiting"],
                                               "oldest": r["oldest_wait_min"]})
    return out


def step_times(con, days: int, by: str = "day") -> list[dict]:
    """Per worker step and day (or hour): runs, items done, seconds spent, items a minute, failures."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    width = 10 if by == "day" else 13
    rows = con.execute(
        f"SELECT step, substr(started_at,1,{width}) t, COUNT(*) runs, SUM(COALESCE(done,0)) items, "
        "SUM((julianday(finished_at)-julianday(started_at))*86400) secs, SUM(error IS NOT NULL) failed, SUM(error IS NULL AND note IS NOT NULL) troubled "
        "FROM runs WHERE started_at>=? AND finished_at IS NOT NULL GROUP BY step, t ORDER BY t", (since,)).fetchall()
    return [{"step": r["step"], "t": r["t"], "runs": r["runs"], "items": r["items"], "seconds": round(r["secs"] or 0, 1),
             "per_min": round(r["items"] / (r["secs"] / 60), 1) if r["secs"] and r["secs"] > 0 else None,
             "failed": r["failed"], "troubled": r["troubled"] or 0} for r in rows]


def fast_lag(con, days: int) -> list[dict]:
    """Minutes from collecting an article to the fast path finishing it, by hour (average and worst)."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    return [{"t": r[0], "articles": r[1], "avg_min": round(r[2] or 0, 1), "max_min": round(r[3] or 0, 1)}
            for r in con.execute(
                "SELECT substr(seen_at,1,13) t, COUNT(*), AVG((julianday(cleaned_at)-julianday(seen_at))*1440), "
                "MAX((julianday(cleaned_at)-julianday(seen_at))*1440) FROM articles "
                "WHERE cleaned_at IS NOT NULL AND seen_at>=? GROUP BY t ORDER BY t", (since,))]


def fetch_times(con, days: int) -> list[dict]:
    """Slowest sources: average and worst seconds per fetch."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    return [dict(r) for r in con.execute(
        "SELECT source_id, COUNT(*) fetches, ROUND(AVG((julianday(finished_at)-julianday(started_at))*86400),1) avg_s, "
        "ROUND(MAX((julianday(finished_at)-julianday(started_at))*86400),1) max_s FROM fetches "
        "WHERE started_at>=? AND finished_at IS NOT NULL GROUP BY source_id ORDER BY avg_s DESC LIMIT 15", (since,))]


# stage -> (worker step that does it, SQL for items arriving since :t, SQL for waiting items by day)
FLOW = {
    "translate": ("translate",
                  "SELECT COUNT(*) FROM articles a WHERE a.language<>'en' AND a.wire_of IS NULL AND a.seen_at>=:t",
                  "SELECT substr(a.seen_at,1,10) d, COUNT(*) n FROM articles a WHERE a.language<>'en' AND a.wire_of IS NULL "
                  "AND a.seen_at>=:since AND NOT EXISTS (SELECT 1 FROM translations t WHERE t.article_id=a.id) GROUP BY d"),
    "group": ("group",
              "SELECT COUNT(*) FROM articles a WHERE a.wire_of IS NULL AND NOT " + TOO_OLD + " AND a.seen_at>=:t",
              "SELECT substr(a.seen_at,1,10) d, COUNT(*) n " + GROUP_WAIT + " GROUP BY d"),
    "extract": ("events",
                "SELECT COUNT(*) FROM stories WHERE status<>'merged' AND outlets>=2 AND first_seen>=:t",
                "SELECT substr(first_seen,1,10) d, COUNT(*) n FROM stories WHERE status<>'merged' AND outlets>=2 "
                "AND events_at IS NULL GROUP BY d"),
    "slant": ("slant",
              "SELECT COUNT(*) FROM articles a WHERE a.wire_of IS NULL AND a.unchecked=0 AND a.seen_at>=:t",
              SLANT_READY.format("substr(a.seen_at,1,10) d, COUNT(*) n") + " GROUP BY d"),
    "company": ("company",
                "SELECT COUNT(*) FROM company_news WHERE role='subject' AND made_at>=:t AND model_articles IS NULL",
                "SELECT substr(cn.made_at,1,10) d, COUNT(*) n " + COMPANY_WAIT + " GROUP BY d"),
    "fulltext": ("fulltext",
                 "SELECT COUNT(*) FROM articles a WHERE a.keep_full=1 AND a.seen_at>=:t",
                 "SELECT substr(seen_at,1,10) d, COUNT(*) n FROM articles WHERE keep_full=1 AND full_at IS NULL GROUP BY d"),
}


def _done_since(con, step: str, t: str) -> int:
    return con.execute("SELECT COALESCE(SUM(done),0) FROM runs WHERE step=? AND started_at>=? AND error IS NULL",
                       (step, t)).fetchone()[0]


def flow(con, stages: list[dict], max_age_days: float = 14, now: datetime | None = None) -> list[dict]:
    """Per stage with a queue: done and arriving an hour (last 6 h and last 24 h), the net change, and how long
    the waiting items would take to clear at the last 6 hours' pace. Also what day the waiting items are from."""
    now = now or datetime.now(timezone.utc)
    waiting = {r["key"]: r["waiting"] for r in stages}
    base = {"since": (now - timedelta(days=max_age_days)).isoformat(timespec="seconds"), "max_age": float(max_age_days)}
    out = []
    for key, (step, arrive_sql, age_sql) in FLOW.items():
        row = {"key": key, "step": step, "waiting": waiting.get(key, 0)}
        for hrs in (6, 24):
            t = (now - timedelta(hours=hrs)).isoformat(timespec="seconds")
            args = {k: v for k, v in {**base, "t": t}.items() if f":{k}" in arrive_sql}
            row[f"done_{hrs}h"] = round(_done_since(con, step, t) / hrs, 1)
            row[f"arrive_{hrs}h"] = round((con.execute(arrive_sql, args).fetchone()[0] or 0) / hrs, 1)
        net = row["done_6h"] - row["arrive_6h"]
        row["net_per_hour"] = round(-net, 1)                     # + = the queue grows
        if not row["waiting"] or (row["waiting"] <= max(row["arrive_6h"], 1) and row["done_6h"] > 0):
            row["state"], row["clear_hours"] = "clear", 0         # no more than an hour's worth: keeping up
        elif row["done_6h"] == 0:
            row["state"], row["clear_hours"] = "stopped", None
        elif net > 0:
            row["state"], row["clear_hours"] = "catching up", round(row["waiting"] / net, 1)
        else:
            row["state"], row["clear_hours"] = "falling behind", None
        args = {k: v for k, v in base.items() if f":{k}" in age_sql}
        row["by_day"] = {r["d"]: r["n"] for r in con.execute(age_sql, args) if r["d"]}
        out.append(row)
    return out


def model_time(con, days: int) -> list[dict]:
    """Minutes per hour each model step spent (local model on the GPU), last `days` days."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    return [{"t": r[0], "step": r[1], "minutes": round((r[2] or 0) / 60, 1)} for r in con.execute(
        "SELECT substr(started_at,1,13) t, step, SUM((julianday(finished_at)-julianday(started_at))*86400) FROM runs "
        "WHERE step IN ('translate','slant','events','embed','company') AND started_at>=? AND finished_at IS NOT NULL "
        "GROUP BY t, step ORDER BY t", (since,))]


def heavy_waits(days: int) -> list[dict]:
    """Per hour: share of worker passes where heavy steps were held back (PC in use) or the GPU was paused."""
    import json

    from newsdesk import config
    try:
        d = json.loads(config.path("state", "heavy_waits.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H")
    return [{"t": h, "passes": r.get("passes", 0),
             "held_pct": round(100 * r.get("held", 0) / r["passes"]) if r.get("passes") else 0,
             "paused_pct": round(100 * r.get("paused", 0) / r["passes"]) if r.get("passes") else 0}
            for h, r in sorted(d.items()) if h >= since]


def all_pipeline(con, days: int) -> dict:
    stages = now_counts(con)
    return {"stages": stages, "flow": flow(con, stages), "model_time": model_time(con, min(days, 3)),
            "heavy_waits": heavy_waits(min(days, 3)), "history": history(con, days), "steps_daily": step_times(con, days, "day"),
            "steps_hourly": step_times(con, min(days, 3), "hour"), "fast_lag": fast_lag(con, min(days, 7)),
            "slow_sources": fetch_times(con, days)}
