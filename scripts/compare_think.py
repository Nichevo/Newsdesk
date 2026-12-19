"""Compare a thinking model with thinking on and off, on real articles (reads a copy of the database).

    python scripts/compare_think.py [--n 40] [--slant 24] [--out <folder>]

Translation: takes articles that were already translated (with thinking on), translates them again
with thinking off, and writes old and new English side by side, with time per batch and any replies
cut off. Two batches are also timed with thinking on. Slant: rates articles with thinking on and off
and reports how often the two ratings agree. Nothing in Newsdesk's own data is changed.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import tempfile
import time
from pathlib import Path

import httpx

from newsdesk import config, slant, translate


def copy_db() -> sqlite3.Connection:
    src = sqlite3.connect(f"file:{config.path('news.sqlite')}?mode=ro", uri=True)
    dst = sqlite3.connect(Path(tempfile.mkdtemp(prefix="nd-think-")) / "news.sqlite")
    src.backup(dst)
    src.close()
    dst.row_factory = sqlite3.Row
    return dst


def timed(fn):
    t = time.monotonic()
    try:
        return fn(), round(time.monotonic() - t, 1), None
    except translate.Cut as exc:
        return {}, round(time.monotonic() - t, 1), str(exc)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=40)
    ap.add_argument("--slant", type=int, default=24)
    ap.add_argument("--out", default=str(config.path("reports")))
    a = ap.parse_args()
    s = config.load_settings()
    url = s.get("ollama_url", "http://127.0.0.1:11434").rstrip("/")
    con = copy_db()
    client = httpx.Client()
    model = translate.pick_model(client, url, s.get("translate_model", ""))
    print("Model:", model)
    rows = con.execute(
        "SELECT a.id, a.language, a.headline, COALESCE(a.lead,'') lead, "
        "(SELECT text FROM translations t WHERE t.article_id=a.id AND t.field='headline') old_h, "
        "(SELECT text FROM translations t WHERE t.article_id=a.id AND t.field='lead') old_l "
        "FROM articles a WHERE a.language<>'en' AND a.wire_of IS NULL "
        "AND EXISTS (SELECT 1 FROM translations t WHERE t.article_id=a.id AND t.field='headline') "
        "ORDER BY a.seen_at DESC LIMIT 2000").fetchall()
    by_lang: dict[str, list] = {}
    for r in rows:
        by_lang.setdefault(r["language"], []).append(r)
    pick = []
    while len(pick) < a.n and any(by_lang.values()):         # spread over languages
        for lang in list(by_lang):
            if by_lang[lang] and len(pick) < a.n:
                pick.append(by_lang[lang].pop(0))
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M")
    lines, times = [], {"off": [], "on": []}
    for k in range(0, len(pick), 10):
        batch = pick[k:k + 10]
        items = [{"i": n, "lang": r["language"], "h": r["headline"], "l": r["lead"][:400]} for n, r in enumerate(batch)]
        got, secs, cut = timed(lambda: translate.ask(client, url, model, items, think=False))
        times["off"].append({"secs": secs, "cut": cut, "done": len(got)})
        if k < 20:
            _, secs_on, cut_on = timed(lambda: translate.ask(client, url, model, items, think=True))
            times["on"].append({"secs": secs_on, "cut": cut_on})
        for n, r in enumerate(batch):
            new = got.get(n, ("(missing)", ""))
            lines.append(f"[{r['language']}] {r['headline']}\n  thinking on : {r['old_h']}\n  thinking off: {new[0]}\n"
                         f"  lead on : {(r['old_l'] or '')[:300]}\n  lead off: {new[1][:300]}\n")
    # slant: same articles rated both ways
    srows = con.execute(
        "SELECT a.id, a.headline, COALESCE(a.lead,'') lead, o.name outlet, o.country FROM articles a "
        "JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id "
        "WHERE a.language='en' AND a.wire_of IS NULL ORDER BY a.seen_at DESC LIMIT ?", (a.slant,)).fetchall()
    sl = {"on": {}, "off": {}, "secs": {"on": 0.0, "off": 0.0}, "cut": {"on": 0, "off": 0}}
    for k in range(0, len(srows), 8):
        batch = srows[k:k + 8]
        items = [{"i": n, "outlet": r["outlet"] or "?", "country": r["country"] or "?", "h": r["headline"],
                  "l": r["lead"][:500]} for n, r in enumerate(batch)]
        for mode, think in (("on", True), ("off", False)):
            got, secs, cut = timed(lambda: slant.ask(client, url, model, items, think=think))
            sl["secs"][mode] += secs
            sl["cut"][mode] += 1 if cut else 0
            for n, v in got.items():
                sl[mode][batch[n]["id"]] = v
    both = [i for i in sl["on"] if i in sl["off"]]
    gap = lambda j: [abs((sl["on"][i][j] or 0) - (sl["off"][i][j] or 0)) for i in both]  # noqa: E731
    summary = {"model": model, "translate": times,
               "slant": {"rated_both": len(both), "secs": sl["secs"], "cut": sl["cut"],
                         "lean_mean_gap": round(sum(gap(0)) / max(1, len(both)), 2),
                         "lean_within_1": sum(1 for g in gap(0) if g <= 1),
                         "est_mean_gap": round(sum(gap(1)) / max(1, len(both)), 2),
                         "est_within_1": sum(1 for g in gap(1) if g <= 1)}}
    (out / f"think-compare-{stamp}.txt").write_text("\n".join(lines), encoding="utf-8")
    (out / f"think-compare-{stamp}.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    print(json.dumps(summary, indent=1))
    print("Side by side:", out / f"think-compare-{stamp}.txt")


if __name__ == "__main__":
    main()
