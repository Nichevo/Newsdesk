"""Reading an article inside Newsdesk, in its own language with English beside it.

Opening /read/<id> shows what we have at once (headline, summary, full text if it was kept).
If the full text is not kept yet, the page asks for it: the article page is fetched once,
politely (robots.txt honoured, same reader as the full-text step), and the text pulled out.
If the article is not in English, its paragraphs are translated by the local model a few at a
time, and the page fills in as they come.

Results are kept in var/reader/<id>.json (the worker stays the only writer of the database),
so an article read once opens instantly next time. The work runs in a thread inside the Desk
(API) process, one article at a time, because a person is waiting for it. It stops between
pieces when another program (Forge) has paused the GPU (cutting a running request at once), and
carries on when the pause ends. While it translates it leaves a mark that the worker reports in
the GPU state file, so Forge sees the card as busy.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timezone

from newsdesk import collect, config, gpu, translate

log = logging.getLogger("newsdesk.reader")
CHUNK = 6                      # paragraphs per request to the model
MAX_PARAS = 80                 # very long pages: the first 80 paragraphs

SYSTEM = """You translate news text into clear, faithful English. You get numbered paragraphs in LANG.
Translate each one completely. Keep names, numbers, quotes and the order of ideas; add nothing, explain nothing.
Reply with JSON only: {"items": [{"i": <number>, "en": "<English>"}]} with one entry per paragraph."""

_lock = threading.Lock()
_running: set[int] = set()


def path(aid: int):
    return config.path("reader", f"{int(aid)}.json")


def load(aid: int) -> dict | None:
    try:
        return json.loads(path(aid).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _save(aid: int, d: dict) -> None:
    p = path(aid)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def paragraphs(text: str | None) -> list[str]:
    if not text:
        return []
    parts = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"\n\s*\n|\n", text)]
    return [p for p in parts if len(p) > 1][:MAX_PARAS]


def article(con, aid: int) -> dict | None:
    r = con.execute(
        "SELECT a.id, a.url, a.headline, COALESCE(a.lead,'') lead, a.body, a.language, a.seen_at, a.published_at, a.wire_of, "
        "a.full_at, a.full_error, o.id outlet_id, o.name outlet, o.country, o.ownership, "
        "(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1) en_h, "
        "(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='lead' ORDER BY t.made_at DESC LIMIT 1) en_l, "
        "(SELECT sa.story_id FROM story_articles sa WHERE sa.article_id=a.id LIMIT 1) story_id "
        "FROM articles a JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id WHERE a.id=?",
        (aid,)).fetchone()
    return dict(r) if r else None


def status(a: dict) -> dict:
    """What the page can show now: the kept state merged with what the database has."""
    d = load(a["id"]) or {}
    paras = d.get("paras") or [{"orig": p, "en": None} for p in paragraphs(a.get("body"))]
    english = (a["language"] or "en") == "en"
    if english:
        for p in paras:
            p["en"] = p["orig"]
    state = d.get("state") or ("done" if paras and (english or all(p.get("en") for p in paras)) else "new")
    return {"state": state, "paras": paras, "error": d.get("error"), "english": english,
            "translated": sum(1 for p in paras if p.get("en")), "total": len(paras), "by": d.get("by")}


def start(a: dict, s: dict) -> bool:
    """Begin fetching and translating in the background (once). Returns False when already running or done."""
    st = status(a)
    if st["state"] in ("done", "failed") and not (st["state"] == "done" and st["translated"] < st["total"]):
        return False
    with _lock:
        if a["id"] in _running:
            return False
        _running.add(a["id"])
    threading.Thread(target=_work, args=(a, s), daemon=True, name=f"read-{a['id']}").start()
    return True


def _work(a: dict, s: dict) -> None:
    aid = a["id"]
    try:
        d = load(aid) or {}
        paras = d.get("paras") or [{"orig": p, "en": None} for p in paragraphs(a.get("body"))]
        if not paras:
            _save(aid, {"state": "fetching", "paras": []})
            text, err = fetch(a["url"])
            paras = [{"orig": p, "en": None} for p in paragraphs(text)]
            if not paras:
                _save(aid, {"state": "failed", "paras": [], "error": err or "no article text found"})
                return
        english = (a["language"] or "en") == "en"
        if english:
            _save(aid, {"state": "done", "paras": paras})
            return
        _save(aid, {"state": "translating", "paras": paras})
        translate_paras(aid, a["language"], paras, s)
    except Exception as exc:  # the page shows it; nothing else depends on this
        log.warning("Reader failed for %s: %s", aid, exc)
        d = load(aid) or {}
        d.update({"state": "failed", "error": f"{type(exc).__name__}: {exc}"[:300]})
        _save(aid, d)
    finally:
        with _lock:
            _running.discard(aid)


def fetch(url: str, http=None) -> tuple[str | None, str | None]:
    """The article page, once, politely. Returns (text, error)."""
    import httpx

    from newsdesk import fulltext, safe

    own = http is None
    http = http or collect.client()
    try:
        if not fulltext.allowed(http, url):
            return None, "the site's robots.txt asks readers like this one not to fetch the page"
        r = http.get(url)
        if r.status_code in collect.REFUSALS:
            return None, f"the site refused ({r.status_code})"
        if r.status_code >= 400:
            return None, f"HTTP {r.status_code}"
        return fulltext.extract(r.text, str(r.url)), None
    except safe.Refused as exc:
        return None, str(exc)
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        return None, type(exc).__name__
    finally:
        if own:
            http.close()


def translate_paras(aid: int, lang: str, paras: list[dict], s: dict, client=None, stop_when_paused: bool = False) -> None:
    """stop_when_paused: the worker's idle-time use (tidyups.translate_full) gives up at a pause instead of waiting."""
    import httpx

    url = s.get("ollama_url", "http://127.0.0.1:11434").rstrip("/")
    own = client is None
    client = client or httpx.Client()
    try:
        model = translate.pick_model(client, url, s.get("translate_model", ""))
        if not model:
            _save(aid, {"state": "failed", "paras": paras, "error": "no local model for translation (is Ollama running?)"})
            return
        system = SYSTEM.replace("LANG", translate.LANG_NAMES.get(lang, lang))
        todo = [k for k, p in enumerate(paras) if not p.get("en")]
        k = 0
        while k < len(todo):
            if gpu.paused():
                if stop_when_paused:
                    _save(aid, {"state": "translating", "paras": paras, "by": model})
                    return
                _save(aid, {"state": "waiting", "paras": paras, "by": model,
                            "error": "Another program has paused use of the graphics card; carrying on when it ends."})
                time.sleep(5)
                continue
            part = todo[k:k + CHUNK]
            think = translate.think_setting(s, "reader_think", False)

            def one(ids):
                text = translate.chat_json(
                    client, url, model, system,
                    json.dumps({"items": [{"i": i, "text": paras[i]["orig"]} for i in ids]}, ensure_ascii=False),
                    think=think, stop=gpu.paused)
                try:
                    got = json.loads(text).get("items", [])
                except (ValueError, AttributeError):
                    got = []
                return {n: x for n, x in enumerate(got if isinstance(got, list) else [])}
            try:
                with gpu.desk_using(model, url):
                    rows = list(translate.split_retry(one, part, "Reader").values())
            except gpu.Paused:
                if stop_when_paused:
                    _save(aid, {"state": "translating", "paras": paras, "by": model})
                    return
                continue                         # cut part-way: this chunk again once the pause ends
            k += CHUNK
            for x in rows if isinstance(rows, list) else []:
                try:
                    i = int(x.get("i"))
                except (TypeError, ValueError, AttributeError):
                    continue
                if i in part and isinstance(x.get("en"), str) and x["en"].strip():
                    paras[i]["en"] = x["en"].strip()
            for i in part:                       # a paragraph the model skipped: say so rather than loop on it
                if not paras[i].get("en"):
                    paras[i]["en"] = "(not translated)"
            _save(aid, {"state": "translating", "paras": paras, "by": model})
        _save(aid, {"state": "done", "paras": paras, "by": model,
                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    finally:
        if own:
            client.close()
