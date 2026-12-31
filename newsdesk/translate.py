"""Putting headlines and leads into English with a local model (Ollama on this PC; free, private).

The original stays as it is; the English goes into the translations table (one row per field,
marked with the model that made it) and into the search index, so an English search also finds
articles written in other languages. Newest articles first, in small batches, only while the PC
is idle or in quiet hours (a heavy step). If Ollama is not running, the step does nothing.

Model: the setting translate_model, or the first installed model from PREFER.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone

from newsdesk import config, gpu, safe

log = logging.getLogger("newsdesk.translate")


class Cut(Exception):
    """The model ran out of room (its token limit) before finishing the answer; the reply is unusable."""


# what went wrong in model calls during the current step, for the run's note (reset by take_notes)
_notes: dict[str, int] = {}


def note(key: str, n: int = 1) -> None:
    _notes[key] = _notes.get(key, 0) + n


def take_notes() -> str | None:
    """A short line for the runs table, e.g. '3 replies cut off (retried smaller)'; clears the notes."""
    if not _notes:
        return None
    words = {"cut": "replies cut off (retried smaller)", "lost": "items given up after a cut",
             "bad_json": "replies not readable"}
    out = ", ".join(f"{n} {words.get(k, k)}" for k, n in sorted(_notes.items()))
    _notes.clear()
    return out

# best first; tried on real headlines in 10 languages (Dec 2026): qwen3.6:35b made no clear errors,
# qwen3.8:27b slipped on a place name, qwen3-coder changed meanings (so coder models are never picked)
PREFER = ["qwen3.6", "qwen3.8", "gemma4", "translategemma", "qwen3", "qwen2.5", "gemma3", "aya-expanse", "aya",
          "mistral-small", "mistral-nemo", "llama3.1"]
SKIP = ("coder", "embed", "devstral")
LANG_NAMES = {"ar": "Arabic", "zh": "Chinese", "ru": "Russian", "es": "Spanish", "fr": "French", "de": "German",
              "pt": "Portuguese", "ja": "Japanese", "hi": "Hindi", "tr": "Turkish", "fa": "Persian", "id": "Indonesian",
              "ko": "Korean", "uk": "Ukrainian", "he": "Hebrew", "it": "Italian", "pl": "Polish", "vi": "Vietnamese",
              "sv": "Swedish", "no": "Norwegian", "sr": "Serbian", "ro": "Romanian", "bn": "Bengali", "nl": "Dutch",
              "ne": "Nepali"}
SYSTEM = ("You translate news headlines and their summaries into plain, natural English. Keep names, places, "
          "numbers, dates and the meaning exact; keep any slant the original has; add nothing and explain "
          "nothing. Reply with JSON only: {\"items\": [{\"i\": <number>, \"h\": <headline>, \"l\": <summary>}]} "
          "with one entry for every item you were given.")


LIST_KEEP = 900                # seconds the installed-model list is kept before Ollama is asked again
_models: dict[str, tuple[float, list[str]]] = {}


def installed(client, url: str) -> list[str] | None:
    """Ollama's installed models, asked at most every 15 minutes (each worker step used to ask on every run).
    None when Ollama does not answer (not kept, so the next run asks again)."""
    hit = _models.get(url)
    if hit and time.monotonic() - hit[0] < LIST_KEEP:
        return hit[1]
    try:
        names = [m["name"] for m in client.get(f"{url}/api/tags", timeout=10).json().get("models", [])]
    except Exception:
        return None
    _models[url] = (time.monotonic(), names)
    return names


def pick_model(client, url: str, want: str = "") -> str | None:
    names = installed(client, url)
    if names is None:
        return None
    if want:
        return want if want in names or f"{want}:latest" in names else None
    for p in PREFER:
        for n in sorted(names):
            if n.split("/")[-1].startswith(p) and not any(x in n for x in SKIP):
                return n
    return None


def think_setting(s: dict, key: str, default: bool | None):
    """A step's thinking switch: True / False, or None for the model's own default ('model' in settings)."""
    v = s.get(key, default)
    return None if v in (None, "model", "") else bool(v)


def split_retry(ask_one, items: list, label: str) -> dict:
    """Ask for a batch; when the reply is cut off, ask again in two halves (down to one item each).
    An item still cut off on its own is given up for this run (counted in the run's note)."""
    try:
        return ask_one(items)
    except Cut:
        if len(items) == 1:
            note("lost")
            log.info("%s: one item still cut off on its own; left for later", label)
            return {}
        mid = len(items) // 2
        return {**split_retry(ask_one, items[:mid], label), **split_retry(ask_one, items[mid:], label)}


def ask(client, url: str, model: str, items: list[dict], think: bool | None = False) -> dict[int, tuple[str, str]]:
    """Translate a batch. items: [{i, lang, h, l}] -> {i: (headline, lead)}."""
    payload = [{"i": it["i"], "language": LANG_NAMES.get(it["lang"], it["lang"]), "h": it["h"], "l": it["l"]}
               for it in items]
    text = chat_json(client, url, model, SYSTEM, json.dumps({"items": payload}, ensure_ascii=False), think=think)
    try:
        data = json.loads(text)
    except ValueError:
        note("bad_json")
        return {}
    rows = data.get("items", data) if isinstance(data, dict) else data
    out = {}
    for x in rows if isinstance(rows, list) else []:
        try:
            i = int(x.get("i"))
        except (TypeError, ValueError, AttributeError):
            continue
        h = str(x.get("h") or "").strip()
        if h:
            out[i] = (h[:500], str(x.get("l") or "").strip()[:1500])
    return out


CTX = 8192          # one context size for every chat step: Ollama reloads the model whenever it changes


def keep_alive() -> str:
    try:
        return str(config.load_settings().get("model_keep_alive") or "20m")
    except Exception:  # noqa: BLE001 - a bad settings file must not stop the model call
        return "20m"


def chat_json(client, url: str, model: str, system: str, user: str, ctx: int = CTX,
              think: bool | None = None, stop=None) -> str:
    """One chat call asking for JSON. Streamed, so a GPU pause can cut it between pieces: leaving
    the stream early closes the connection and Ollama stops generating.

    think: False asks a thinking model to answer straight away (much faster); None leaves the model's default.
    A model that does not take the switch is asked again without it.
    stop: optional callable checked between pieces (at most twice a second); True stops with `Paused`.
    Raises `Cut` when the model hit its token limit before finishing (thinking at length can do that)."""
    body = {"model": model, "stream": True, "format": "json", "keep_alive": keep_alive(),
            "options": {"temperature": 0, "num_ctx": ctx},
            "messages": [{"role": "system", "content": system + safe.MODEL_NOTE}, {"role": "user", "content": user}]}
    if think is not None:
        body["think"] = think
    parts = []
    checked = 0.0
    reason = None
    with client.stream("POST", f"{url}/api/chat", timeout=300, json=body) as r:
        if r.status_code == 400 and "think" in body:
            r.read()
            body.pop("think")
            return chat_json(client, url, model, system, user, ctx, None, stop)
        r.raise_for_status()
        for line in r.iter_lines():
            if gpu.GUARD.cut:
                raise gpu.Paused()
            if stop is not None and time.monotonic() - checked >= 0.5:
                checked = time.monotonic()
                if stop():
                    raise gpu.Paused()
            if not line.strip():
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            parts.append((d.get("message") or {}).get("content", "") or "")
            if d.get("done"):
                reason = d.get("done_reason")
    if reason == "length":
        note("cut")
        raise Cut(f"{model} reached its token limit")
    return "".join(parts)


def waiting(con, limit: int, max_age_days: float = 14) -> list:
    """Articles to translate. Telegram posts of the last two days first (up to half a run), then mostly the
    newest (so today's news is readable quickly), but a quarter of the rest goes to the oldest still waiting,
    so nothing waits for ever when new articles keep coming.
    Articles older than max_age_days are left (grouping and scores no longer use them)."""
    base = ("SELECT a.id, a.language, a.headline, COALESCE(a.lead,'') lead FROM articles a "
            "WHERE a.language<>'en' AND a.wire_of IS NULL AND a.seen_at>=? "
            "AND NOT EXISTS (SELECT 1 FROM translations t WHERE t.article_id=a.id AND t.field='headline') ")
    since = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat(timespec="seconds")
    # Telegram posts of the last two days go first: they are short and show at once as war updates
    fast_since = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(timespec="seconds")
    fast = con.execute(base + "AND a.source_id IN (SELECT id FROM sources WHERE kind='telegram') "
                       "ORDER BY a.seen_at DESC LIMIT ?", (fast_since, limit // 2)).fetchall()
    seen = {r["id"] for r in fast}
    rest = limit - len(fast)
    old_n = rest // 4
    newest = [r for r in con.execute(base + "ORDER BY a.seen_at DESC LIMIT ?", (since, rest - old_n + len(fast))).fetchall()
              if r["id"] not in seen][:rest - old_n]
    seen |= {r["id"] for r in newest}
    oldest = [r for r in con.execute(base + "ORDER BY a.seen_at ASC LIMIT ?", (since, old_n)).fetchall() if r["id"] not in seen]
    return fast + newest + oldest


def save(con, art, by: str, h: str, l: str) -> None:
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    con.execute("INSERT OR REPLACE INTO translations(article_id, field, by, text, made_at) VALUES (?,?,?,?,?)",
                (art["id"], "headline", by, h, stamp))
    if l:
        con.execute("INSERT OR REPLACE INTO translations(article_id, field, by, text, made_at) VALUES (?,?,?,?,?)",
                    (art["id"], "lead", by, l, stamp))
    # the index has no stored copy, so the old entry is removed with the values it was made from
    con.execute("INSERT INTO articles_fts(articles_fts, rowid, headline, lead, english) VALUES ('delete',?,?,?,'')",
                (art["id"], art["headline"], art["lead"]))
    con.execute("INSERT INTO articles_fts(rowid, headline, lead, english) VALUES (?,?,?,?)",
                (art["id"], art["headline"], art["lead"], f"{h} {l}".strip()))


def run(con, s: dict, client=None) -> int:
    if not s.get("translate_on", True) or gpu.paused():
        return 0
    import httpx

    url = s.get("ollama_url", "http://127.0.0.1:11434").rstrip("/")
    own = client is None
    client = client or httpx.Client()
    done = 0
    try:
        model = pick_model(client, url, s.get("translate_model", ""))
        if not model:
            log.info("No local model for translation (is Ollama running?)")
            return 0
        todo = waiting(con, int(s.get("translate_per_run", 400)), float(s.get("collect_max_age_days", 14)))
        size = max(1, int(s.get("translate_batch", 10)))
        for k in range(0, len(todo), size):
            batch = todo[k:k + size]
            items = [{"i": n, "lang": a["language"], "h": a["headline"], "l": a["lead"][:400]} for n, a in enumerate(batch)]
            try:
                with gpu.GUARD.using(client, model, "chat", url):
                    think = think_setting(s, "translate_think", False)
                    got = split_retry(lambda xs: ask(client, url, model, xs, think), items, "Translation")
            except gpu.Paused:
                log.info("Translation paused: another program has the GPU")
                break
            except Exception as exc:
                log.warning("Translation stopped: %s", exc)
                break
            with con:
                for n, a in enumerate(batch):
                    if n in got:
                        save(con, a, f"ollama:{model}", *got[n])
                        done += 1
    finally:
        if own:
            client.close()
    return done


def english_title(con, title: str, story_id: int | None = None, storyline_id: int | None = None) -> str:
    """A story's or storyline's title in English. A title is the headline of one of its articles: that article's translation
    where it is in another language, else the first headline there in English, else the title as it is."""
    where, arg = ("sa.story_id=?", story_id) if story_id else (
        "sa.story_id IN (SELECT story_id FROM storyline_stories WHERE storyline_id=?)", storyline_id)
    rows = con.execute(
        "SELECT a.headline h, COALESCE(a.language,'en') l, (SELECT t.text FROM translations t WHERE t.article_id=a.id AND "
        f"t.field='headline' ORDER BY t.made_at DESC LIMIT 1) en FROM story_articles sa JOIN articles a ON a.id=sa.article_id WHERE {where} "
        "ORDER BY a.headline=? DESC, a.seen_at LIMIT 200", (arg, title)).fetchall()
    if not rows or rows[0]["h"] != title or rows[0]["l"] == "en":      # typed in by hand, or English already
        return title
    return rows[0]["en"] or next((r["en"] or r["h"] for r in rows if r["en"] or r["l"] == "en"), title)


def english(con, article_id: int) -> dict:
    """Latest English headline and lead for one article."""
    out = {}
    for r in con.execute("SELECT field, text FROM translations WHERE article_id=? ORDER BY made_at", (article_id,)):
        out[r[0]] = r[1]
    return out
