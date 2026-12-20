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
    ("slant", "Left-right and establishment", "Two scores per article by the local model (idle time and overnight; English text needed)", True,
     "SELECT COUNT(DISTINCT article_id) FROM article_slants",
     SLANT_READY.format("COUNT(*)"), SLANT_READY.format("MIN(a.seen_at)")),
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


def all_pipeline(con, days: int) -> dict:
    return {"stages": now_counts(con), "history": history(con, days), "steps_daily": step_times(con, days, "day"),
            "steps_hourly": step_times(con, min(days, 3), "hour"), "fast_lag": fast_lag(con, min(days, 7)),
            "slow_sources": fetch_times(con, days)}
