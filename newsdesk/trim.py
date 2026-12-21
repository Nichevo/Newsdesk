"""Trimming old articles (agreed for Newsdesk only: keep counts and samples, drop the rest of the text).

After `trim_after_days` (90) an article is slimmed:
* Stories keep up to 50 sample articles spread over their life (5 for small stories, score below 20);
  the rest lose their lead, full text, lead translation and vector, and are marked not sampled.
  Headlines, outlet, time, language, tags, leanings and the story's counts all stay.
* Articles in no story lose their full text and vector.
* Never touched: articles whose full text was kept on purpose (keep_full), the stories of pilot
  and watched storylines, and stories with a company as main subject for 3 years (company.KEEP_DAYS), which
  MarketMonitor measures share moves against. Weekly reports, snapshots and forecasts are stored on their own and do not
  need the articles.
Raw copies of feeds are removed after `raw_keep_days` by the tidy step (collect.clean_raw).
Runs in quiet hours or when the PC is idle, a batch of stories at a time.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from newsdesk import company, group

SAMPLE = 50
SAMPLE_SMALL = 5
SMALL_SCORE = 20
STORIES_PER_RUN = 500


def spread(ids: list[int], n: int) -> set[int]:
    """n ids spread evenly over the list (first and last included)."""
    if len(ids) <= n:
        return set(ids)
    if n <= 1:
        return {ids[0]}
    return {ids[round(i * (len(ids) - 1) / (n - 1))] for i in range(n)}


def _drop(con, ids: list[int], stamp: str) -> None:
    for part in group.chunks(ids):
        q = ",".join("?" * len(part))
        con.execute(f"UPDATE articles SET lead=NULL, body=NULL, slimmed_at=? WHERE id IN ({q}) AND keep_full=0", (stamp, *part))
        con.execute(f"DELETE FROM translations WHERE field<>'headline' AND article_id IN ({q}) "
                    f"AND article_id IN (SELECT id FROM articles WHERE keep_full=0)", part)
        con.execute(f"DELETE FROM vec.avec WHERE article_id IN ({q}) "
                    f"AND article_id IN (SELECT id FROM articles WHERE keep_full=0)", part)


def plan(con, s: dict, now: datetime | None = None) -> dict:
    """What trimming would do now (counts only), for the Pipeline page."""
    cut = ((now or datetime.now(timezone.utc)) - timedelta(days=int(s.get("trim_after_days", 90)))).isoformat(timespec="seconds")
    n = con.execute("SELECT COUNT(*) FROM articles WHERE seen_at<? AND slimmed_at IS NULL AND keep_full=0", (cut,)).fetchone()[0]
    return {"on": bool(s.get("trim_on", True)), "after_days": int(s.get("trim_after_days", 90)), "waiting": n,
            "slimmed": con.execute("SELECT COUNT(*) FROM articles WHERE slimmed_at IS NOT NULL").fetchone()[0]}


def run(con, s: dict, now: datetime | None = None) -> int:
    """Slim one batch. Returns articles slimmed."""
    if not s.get("trim_on", True):
        return 0
    now = now or datetime.now(timezone.utc)
    cut = (now - timedelta(days=int(s.get("trim_after_days", 90)))).isoformat(timespec="seconds")
    stamp = now.isoformat(timespec="seconds")
    group.attach(con)
    keep_lines = "SELECT ls.story_id FROM storyline_stories ls JOIN storylines l ON l.id=ls.storyline_id WHERE l.pilot=1 OR l.watched=1"
    keep_firms, firm_args = company.keep_ids_sql(now)
    stories = con.execute(
        f"SELECT st.id, COALESCE(st.score,0) score FROM stories st WHERE st.last_seen<? AND st.id NOT IN ({keep_lines}) "
        f"AND st.id NOT IN ({keep_firms}) "
        f"AND EXISTS (SELECT 1 FROM story_articles sa JOIN articles a ON a.id=sa.article_id "
        f"            WHERE sa.story_id=st.id AND a.slimmed_at IS NULL AND a.keep_full=0) LIMIT ?",
        (cut, *firm_args, STORIES_PER_RUN)).fetchall()
    done = 0
    with con:
        for st in stories:
            ids = [r[0] for r in con.execute(
                "SELECT a.id FROM story_articles sa JOIN articles a ON a.id=sa.article_id WHERE sa.story_id=? ORDER BY a.seen_at",
                (st["id"],))]
            keep = spread(ids, SAMPLE_SMALL if st["score"] < SMALL_SCORE else SAMPLE)
            drop = [i for i in ids if i not in keep]
            for part in group.chunks(drop):
                con.execute(f"UPDATE story_articles SET sampled=0 WHERE story_id=? AND article_id IN ({','.join('?' * len(part))})",
                            (st["id"], *part))
            _drop(con, drop, stamp)
            for part in group.chunks(sorted(keep)):  # samples keep their text; mark them looked at
                con.execute(f"UPDATE articles SET slimmed_at=?, body=CASE WHEN keep_full=1 THEN body ELSE NULL END "
                            f"WHERE id IN ({','.join('?' * len(part))})", (stamp, *part))
            done += len(drop)
        loose = [r[0] for r in con.execute(
            f"SELECT a.id FROM articles a WHERE a.seen_at<? AND a.slimmed_at IS NULL AND a.keep_full=0 "
            f"AND NOT EXISTS (SELECT 1 FROM story_articles sa WHERE sa.article_id=a.id) LIMIT 20000", (cut,))]
        for part in group.chunks(loose):
            q = ",".join("?" * len(part))
            con.execute(f"UPDATE articles SET body=NULL, slimmed_at=? WHERE id IN ({q})", (stamp, *part))
            con.execute(f"DELETE FROM vec.avec WHERE article_id IN ({q})", part)
        done += len(loose)
    return done
