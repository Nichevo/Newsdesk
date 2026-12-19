"""Try grouping settings on a copy of the database and write what came out, for a person to read.

    python scripts/tune_group.py --joins 0.74 0.77 0.80 0.83 --out %TEMP%\\newsdesk-tune

The live var\\ folder is only read (a consistent copy is taken with SQLite's backup), so the
worker can keep running. For each join value all stories are made again on the copy and a
text file shows: how many stories of each size, the biggest stories with sample headlines
and how spread out they are, articles that only just got in (to spot wrong joins) and pairs
of stories that look like the same event (to spot splits).
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sqlite3
import sys
import tempfile
import time
from pathlib import Path


def copy_db(src: Path, dst: Path) -> None:
    a = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    b = sqlite3.connect(dst)
    a.backup(b)
    b.close()
    a.close()


def en(con, aid: int) -> str:
    r = con.execute("SELECT a.headline, a.language, (SELECT t.text FROM translations t WHERE t.article_id=a.id "
                    "AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1) en, o.name src FROM articles a "
                    "JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id WHERE a.id=?", (aid,)).fetchone()
    h = r["en"] or r["headline"] or ""
    tag = "" if r["en"] or (r["language"] or "en").startswith("en") else f" [{r['language']}]"
    return f"{h[:110]}{tag}  ({r['src'] or '?'})"


def look(con, group, np, join_at: float, merge_at: float, out, rnd: random.Random) -> dict:
    sizes = con.execute("SELECT SUM(articles=1), SUM(articles BETWEEN 2 AND 4), SUM(articles BETWEEN 5 AND 19), "
                        "SUM(articles BETWEEN 20 AND 99), SUM(articles>=100), COUNT(*) FROM stories "
                        "WHERE status<>'merged'").fetchone()
    p = lambda *a: print(*a, file=out)
    p(f"Stories by size: 1={sizes[0]}  2-4={sizes[1]}  5-19={sizes[2]}  20-99={sizes[3]}  100+={sizes[4]}  all={sizes[5]}")
    # spread of the biggest stories: how far members sit from the centre
    top = con.execute("SELECT st.id, st.title, st.articles, st.outlets, st.first_seen, st.last_seen, sv.v FROM stories st "
                      "JOIN vec.svec sv ON sv.story_id=st.id WHERE st.status<>'merged' ORDER BY st.outlets DESC, "
                      "st.articles DESC LIMIT 30").fetchall()
    drift = []
    p("\n== Biggest 30 stories (outlets / articles / days; members' closeness to centre: median, lowest 10%) ==")
    for r in top:
        c = group.unit(group.unpack32(r["v"]))
        mem = con.execute("SELECT a.id, v.v FROM story_articles sa JOIN articles a ON a.id=sa.article_id "
                          "JOIN vec.avec v ON v.article_id=a.id WHERE sa.story_id=? AND a.wire_of IS NULL", (r["id"],)).fetchall()
        if not mem:
            continue
        sims = np.array([float(group.unpack16(m["v"]) @ c) for m in mem])
        order = np.argsort(sims)
        days = (group.ts(r["last_seen"]) - group.ts(r["first_seen"])) / 86400
        low = float(np.percentile(sims, 10))
        drift.append(low)
        p(f"\n#{r['id']} {r['outlets']} outlets / {r['articles']} articles / {days:.1f} d   centre {np.median(sims):.2f}, low10% {low:.2f}")
        p(f"  title: {r['title'][:120]}")
        pick = list(order[-3:][::-1]) + list(order[len(order) // 2: len(order) // 2 + 1]) + list(order[:3])
        for k in dict.fromkeys(pick):
            p(f"  {sims[k]:.2f}  {en(con, mem[k]['id'])}")
    # only just got in
    lo, hi = join_at, join_at + 0.03
    near = con.execute("SELECT sa.article_id, sa.story_id, 1-sa.distance c FROM story_articles sa JOIN stories st "
                       "ON st.id=sa.story_id WHERE sa.distance>0 AND 1-sa.distance BETWEEN ? AND ? AND st.articles>=3",
                       (lo - 0.05, hi)).fetchall()
    p(f"\n== 40 articles that only just joined (closeness {lo - 0.05:.2f}-{hi:.2f} incl. country nudge; {len(near)} such) ==")
    for r in rnd.sample(near, min(40, len(near))):
        t = con.execute("SELECT title FROM stories WHERE id=?", (r["story_id"],)).fetchone()[0]
        p(f"\n  {r['c']:.3f}  ARTICLE {en(con, r['article_id'])}")
        p(f"         STORY   {t[:110]}")
    # possible splits: two stories 3+ articles, overlapping in time, centres close but under merge
    rows = con.execute("SELECT st.id, st.title, st.first_seen, st.last_seen, st.articles, sv.v FROM stories st JOIN vec.svec sv "
                       "ON sv.story_id=st.id WHERE st.status<>'merged' AND st.articles>=3").fetchall()
    splits = []
    if len(rows) > 1:
        cen = np.stack([group.unit(group.unpack32(r["v"])) for r in rows])
        f = np.array([group.ts(r["first_seen"]) for r in rows])
        l = np.array([group.ts(r["last_seen"]) for r in rows])
        for i in range(0, len(rows), 1000):
            s = cen[i:i + 1000] @ cen.T
            for a in range(s.shape[0]):
                ia = i + a
                ok = (s[a] >= join_at - 0.02) & (s[a] < merge_at) & (np.arange(len(rows)) > ia) & \
                     (f <= l[ia] + 86400) & (l >= f[ia] - 86400)
                for jb in np.nonzero(ok)[0]:
                    splits.append((float(s[a, jb]), ia, int(jb)))
    p(f"\n== Pairs of 3+ article stories that may be one event (centres {join_at - 0.02:.2f}-{merge_at:.2f}, overlapping days; {len(splits)} pairs) ==")
    for sim, a, b in rnd.sample(splits, min(30, len(splits))):
        p(f"\n  {sim:.3f}  A ({rows[a]['articles']}) {rows[a]['title'][:100]}")
        p(f"         B ({rows[b]['articles']}) {rows[b]['title'][:100]}")
    return {"sizes": {"1": sizes[0], "2-4": sizes[1], "5-19": sizes[2], "20-99": sizes[3], "100+": sizes[4], "all": sizes[5]},
            "split_pairs": len(splits), "near_joins": len(near),
            "top30_low10_median": round(float(np.median(drift)), 3) if drift else None}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--src", default=os.environ.get("NEWSDESK_HOME") or str(Path(__file__).resolve().parents[1] / "var"))
    ap.add_argument("--out", default=str(Path(tempfile.gettempdir()) / "newsdesk-tune"))
    ap.add_argument("--joins", type=float, nargs="+", default=[0.74, 0.77, 0.80, 0.83])
    ap.add_argument("--merge", type=float, default=None)
    ap.add_argument("--window", type=float, default=None)
    ap.add_argument("--members", type=float, nargs="+", default=[None], help="group_member_join values to try with each join")
    ap.add_argument("--bonus", type=float, default=None, help="group_country_bonus")
    ap.add_argument("--keep-copy", action="store_true", help="reuse the copy from last time")
    a = ap.parse_args()
    out = Path(a.out)
    home = out / "var"
    home.mkdir(parents=True, exist_ok=True)
    if not (a.keep_copy and (home / "news.sqlite").exists()):
        for name in ("news.sqlite", "vectors.sqlite"):
            print(f"copying {name} ...", flush=True)
            copy_db(Path(a.src) / name, home / name)
    os.environ["NEWSDESK_HOME"] = str(home)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import numpy as np
    from newsdesk import config, db, group
    s = config.load_settings()
    s["group_per_run"] = 20000
    if a.merge:
        s["group_merge"] = a.merge
    if a.window:
        s["group_window_days"] = a.window
    if a.bonus is not None:
        s["group_country_bonus"] = a.bonus
    results = {}
    with db.opened() as con:
        group.attach(con)
        n = con.execute("SELECT COUNT(*) FROM vec.avec").fetchone()[0]
        arts = con.execute("SELECT COUNT(*), MIN(seen_at), MAX(seen_at) FROM articles").fetchone()
        print(f"{arts[0]} articles ({arts[1]} to {arts[2]}), {n} with vectors, model {group.meta(con, 'model')}", flush=True)
        for j in a.joins:
          for m in a.members:
            s["group_join"] = j
            if m is not None:
                s["group_member_join"] = m
            name = f"{j:.2f}" + (f"-m{m:.2f}" if m is not None else "")
            t0 = time.time()
            rep = group.rebuild(con, s)
            secs = round(time.time() - t0, 1)
            with open(out / f"tune-join-{name}.txt", "w", encoding="utf-8") as f:
                model = group.meta(con, "model")
                print(f"model {model}  join {j}  member {group.limit_for(s, model, 'member')}  merge {group.limit_for(s, model, 'merge')}  "
                      f"window {s.get('group_window_days')} d  ({secs} s)", file=f)
                print(json.dumps(rep), file=f)
                more = look(con, group, np, j, group.limit_for(s, model, "merge"), f, random.Random(7))
            results[name] = {**rep, **more, "seconds": secs}
            print(f"{name}: {json.dumps(results[name])}", flush=True)
    (out / f"tune-summary-{int(time.time())}.json").write_text(json.dumps(results, indent=1), encoding="utf-8")
    print(f"written to {out}")


if __name__ == "__main__":
    main()
