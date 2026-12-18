"""Check every source once and report which work (run check.bat).

Fetches each switched-on feed and Telegram channel one time, stores what it finds as usual,
prints a short table and writes out/source-check.csv. Use it after editing the source list.
A source that refused us before is tried again here (and cleared if it now answers). A feed
whose newest item is over two weeks old is reported as stale.
"""

from __future__ import annotations

import csv
import sys
from datetime import datetime, timedelta, timezone

from newsdesk import collect, config, db, sources


STALE_DAYS = 14  # a feed whose newest item is older than this is reported as stale


def main() -> None:
    config.load_env()
    only = sys.argv[1:]
    with db.opened() as con:
        db.migrate(con)
        try:
            sources.sync(con)
        except ValueError as exc:
            print(f"The source list has a mistake: {exc}")
            raise SystemExit(1)
        rows = [dict(r) for r in con.execute(
            "SELECT s.*, o.name outlet FROM sources s LEFT JOIN outlets o ON o.id=s.outlet_id "
            "WHERE s.on_=1 AND s.kind IN ('rss','telegram') ORDER BY s.language, s.id")]
        if only:
            rows = [r for r in rows if any(r["id"].startswith(o) for o in only)]
        out, good = [], 0
        with collect.client() as http:
            for i, r in enumerate(rows, 1):
                with con:
                    con.execute("UPDATE sources SET refused_at=NULL, refused_why=NULL, etag=NULL, modified=NULL WHERE id=?",
                                (r["id"],))
                rep = collect.fetch_source(con, http, r)
                stale = datetime.now(timezone.utc) - timedelta(days=STALE_DAYS)
                if rep["error"] is None and rep["newest"] and datetime.fromisoformat(rep["newest"]) < stale:
                    rep["error"] = f"stale: newest item is from {rep['newest'][:10]}"
                ok = rep["error"] is None
                good += ok
                print(f"{i:3}/{len(rows)} {'ok ' if ok else 'BAD'} {r['language'] or '':3} {r['id']:<28} "
                      f"{rep['items']:4} items {rep['new']:4} new  {rep['error'] or ''}")
                out.append({"source": r["id"], "outlet": r["outlet"], "language": r["language"], "ok": ok,
                            "status": rep["status"], "items": rep["items"], "new": rep["new"], "error": rep["error"] or "", "newest": rep["newest"] or "",
                            "address": r["address"]})
    p = config.path("out", "source-check.csv")
    with p.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(out[0]) if out else ["source"])
        w.writeheader()
        w.writerows(out)
    print(f"\n{good} of {len(out)} sources work. Details in {p}")


if __name__ == "__main__":
    main()
