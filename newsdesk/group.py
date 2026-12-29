"""Grouping: articles into stories (one event, many outlets) and stories into storylines.

Trial stage. Stories and storylines are made and shown on the Desk, but the summary for
worldmodel does not use them yet.

How it works
1. embed: every article (not wire copies) gets a vector from a local embedding model in
   Ollama. English text is used where we have it (the article itself, or its translation);
   a non-English article waits up to `group_wait_hours` for its translation, then goes in
   with its original text. Vectors live in vectors.sqlite beside news.sqlite, so the main
   database stays small; article vectors are dropped after `vector_keep_days`.
2. group: articles are taken oldest first. Each one joins the closest open story seen
   within `group_window_days` if it is at least `group_join` close to the story's centre
   (cosine of the vectors, nudged down when they name only different countries) AND at least
   `group_member_join` close to one article already in it; otherwise it starts a new story.
   The member check stops a story's centre drifting into "everything about Korea". Wire copies follow their original. Stories that come
   out nearly the same (`group_merge`) are merged. Stories quiet for `group_close_days`
   close.
3. storylines: a story covered by two or more outlets joins the closest storyline: a pilot
   (data/storylines.toml, matched against its descriptions) or one made earlier. A bigger
   story that fits none starts a new storyline.
4. check: each Wikipedia Current events item is compared with the stories of its day. If a
   story is at least `wiki_match` close the item counts as found, with that story's rank by
   outlets. That is the recall measure on the Stories > Check page.

Run `newsdesk-group --rebuild` to make all stories again from the kept vectors (after a
change of settings or model); it prints the check numbers so settings can be compared.
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import tomllib
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from newsdesk import config, db, gpu, translate

log = logging.getLogger("newsdesk.group")
METHOD = 3                # bump when grouping changes: stories are then made again from the kept vectors

# multilingual models first; nomic-embed-text is English-mostly, which is why English text is used where we have it
EMBED_PREFER = ["bge-m3", "snowflake-arctic-embed2", "multilingual-e5", "nomic-embed-text-v2", "nomic-embed-text",
                "mxbai-embed-large", "snowflake-arctic-embed", "all-minilm"]
# Closeness limits per embedding model: models put similar texts at different cosine levels, so each
# needs its own. Tuned on real news (scripts/tune_group.py): nomic 2026-12-19 on ~7 h, bge-m3 the same
# day on ~10 h of news; check again with more days. A value set in settings wins over these.
LIMITS = {
    "bge-m3": {"join": 0.74, "member": 0.72, "merge": 0.87},
    "nomic-embed-text": {"join": 0.86, "member": 0.88, "merge": 0.90},
}
LIMITS_OTHER = {"join": 0.86, "member": 0.88, "merge": 0.90}


def limit_for(s: dict, model: str | None, key: str) -> float:
    """join / member / merge limit: the setting if set, else the model's own."""
    v = s.get({"join": "group_join", "member": "group_member_join", "merge": "group_merge"}[key])
    if v is not None:
        return float(v)
    base = (model or "").split("/")[-1]
    for name, vals in LIMITS.items():
        if base.startswith(name) and not (name == "nomic-embed-text" and base.startswith("nomic-embed-text-v2")):
            return vals[key]
    return LIMITS_OTHER[key]


MULTILINGUAL = ("bge-m3", "snowflake-arctic-embed2", "multilingual-e5", "nomic-embed-text-v2")
EMBED_BATCH = 64
MEM_KEEP = 200            # newest member vectors kept per open story for the member check

VEC_SCHEMA = """
CREATE TABLE IF NOT EXISTS vec.meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS vec.avec (article_id INTEGER PRIMARY KEY, model TEXT NOT NULL, v BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS vec.tvec (key TEXT PRIMARY KEY, model TEXT NOT NULL, v BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS vec.svec (story_id INTEGER PRIMARY KEY, v BLOB NOT NULL, n INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS vec.lvec (storyline_id INTEGER PRIMARY KEY, v BLOB NOT NULL, n INTEGER NOT NULL);
"""


# ---------------------------------------------------------------------------------------------- helpers

def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


def ts(s: str | None) -> float:
    if not s:
        return 0.0
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return 0.0
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()


def attach(con) -> None:
    """Open vectors.sqlite as `vec` on this connection (once)."""
    if any(r[1] == "vec" for r in con.execute("PRAGMA database_list")):
        return
    con.execute("ATTACH DATABASE ? AS vec", (str(config.path("vectors.sqlite")),))
    con.executescript(VEC_SCHEMA)


def pack16(v: np.ndarray) -> bytes:
    return np.asarray(v, dtype=np.float16).tobytes()


def pack32(v: np.ndarray) -> bytes:
    return np.asarray(v, dtype=np.float32).tobytes()


def unpack16(b: bytes) -> np.ndarray:
    return np.frombuffer(b, dtype=np.float16).astype(np.float32)


def unpack32(b: bytes) -> np.ndarray:
    return np.frombuffer(b, dtype=np.float32).copy()


def unit(v: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else v


def meta(con, key: str, value: str | None = None) -> str | None:
    if value is not None:
        con.execute("INSERT OR REPLACE INTO vec.meta(key, value) VALUES (?,?)", (key, value))
        return value
    r = con.execute("SELECT value FROM vec.meta WHERE key=?", (key,)).fetchone()
    return r[0] if r else None


def chunks(xs: list, n: int = 900):
    for i in range(0, len(xs), n):
        yield xs[i:i + n]


def article_countries(con, ids: list[int]) -> dict[int, set[str]]:
    out: dict[int, set[str]] = {}
    for part in chunks(ids):
        q = ",".join("?" * len(part))
        for r in con.execute(f"SELECT article_id, entity_id FROM mentions WHERE entity_id LIKE 'country:%' "
                             f"AND article_id IN ({q})", part):
            out.setdefault(r[0], set()).add(r[1][8:])
    return out


def split_list(s: str | None) -> set[str]:
    return {x for x in (s or "").split(",") if x}


# ---------------------------------------------------------------------------------------------- pilots

def pilots() -> dict:
    mine = config.home() / "storylines.toml"      # a local copy wins, so edits survive updates
    f = mine if mine.exists() else Path(__file__).parent / "data" / "storylines.toml"
    return tomllib.loads(f.read_text(encoding="utf-8"))


def sync_pilots(con) -> dict[str, int]:
    """Make sure each pilot storyline exists; returns key -> storyline id."""
    out = {}
    for key, p in pilots().items():
        row = con.execute("SELECT id FROM storylines WHERE key=?", (key,)).fetchone()
        if row:
            con.execute("UPDATE storylines SET title=?, kind=?, themes=?, countries=?, pilot=1, watched=1 WHERE id=?",
                        (p["title"], p.get("kind"), p.get("themes"), ",".join(p.get("countries", [])), row[0]))
            out[key] = row[0]
        else:
            cur = con.execute("INSERT INTO storylines(title, kind, themes, countries, opened, watched, pilot, key) "
                              "VALUES (?,?,?,?,?,1,1,?)", (p["title"], p.get("kind"), p.get("themes"),
                                                           ",".join(p.get("countries", [])), iso(now_utc()), key))
            out[key] = cur.lastrowid
    return out


# ---------------------------------------------------------------------------------------------- 1. vectors

def pick_model(client, url: str, want: str = "") -> str | None:
    names = translate.installed(client, url)
    if names is None:
        return None
    if want:
        return want if want in names else (f"{want}:latest" if f"{want}:latest" in names else None)
    ranked = sorted((model_rank(n), n) for n in names if model_rank(n) < len(EMBED_PREFER))
    return ranked[0][1] if ranked else None


def model_rank(model: str | None) -> int:
    """Place in EMBED_PREFER (lower is better); unknown models come last."""
    base = (model or "").split("/")[-1]
    for i, p in enumerate(EMBED_PREFER):
        if base.startswith(p) and not (p == "nomic-embed-text" and base.startswith("nomic-embed-text-v2")):
            return i
    return len(EMBED_PREFER)


def prefix(model: str) -> str:
    """Some models want a task word in front of the text."""
    return "clustering: " if "nomic-embed-text" in model else ""


def embed_texts(client, url: str, model: str, texts: list[str]) -> list[np.ndarray]:
    with gpu.GUARD.using(client, model, "embed", url):
        return _embed_texts(client, url, model, texts)


def _embed_texts(client, url: str, model: str, texts: list[str]) -> list[np.ndarray]:
    r = client.post(f"{url}/api/embed", timeout=300, json={
        "model": model, "input": [prefix(model) + t for t in texts], "truncate": True, "keep_alive": "10m"})
    r.raise_for_status()
    vs = r.json().get("embeddings") or []
    if len(vs) != len(texts):
        raise ValueError(f"asked for {len(texts)} vectors, got {len(vs)}")
    return [unit(np.asarray(v, dtype=np.float32)) for v in vs]


def article_text(r) -> str:
    h = r["en_h"] or r["headline"]
    lead = (r["en_l"] if r["en_h"] else r["lead"]) or ""
    return f"{h}. {lead[:300]}".strip()


def too_old(max_age_days: float) -> str:
    """SQL condition: the article was dated more than this many days before we saw it (a resent old piece)."""
    if not max_age_days:
        return "0"
    return f"(a.published_at IS NOT NULL AND julianday(a.seen_at) - julianday(a.published_at) > {float(max_age_days)})"


def waiting_articles(con, model: str, limit: int, wait_hours: float, now: datetime | None = None,
                     max_age_days: float = 0) -> list:
    if any(model.split("/")[-1].startswith(m) for m in MULTILINGUAL):
        wait_hours = 0                    # the model reads the original language: no need to wait for English
    cutoff = iso((now or now_utc()) - timedelta(hours=wait_hours))
    return con.execute(
        "SELECT * FROM (SELECT a.id, a.language, a.headline, COALESCE(a.lead,'') lead, a.seen_at, "
        "(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1) en_h, "
        "(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='lead' ORDER BY t.made_at DESC LIMIT 1) en_l "
        f"FROM articles a WHERE a.wire_of IS NULL AND a.cleaned=1 AND NOT {too_old(max_age_days)} "
        "AND NOT EXISTS (SELECT 1 FROM vec.avec v WHERE v.article_id=a.id AND v.model=?)) x "
        "WHERE x.language='en' OR x.en_h IS NOT NULL OR x.seen_at<? ORDER BY x.seen_at DESC LIMIT ?",
        (model, cutoff, limit)).fetchall()


def embed(con, s: dict, client=None, now: datetime | None = None) -> int:
    """Vectors for pilot descriptions, Wikipedia items and waiting articles. Returns articles done."""
    if not s.get("group_on", True) or gpu.paused():
        return 0
    import httpx

    url = s.get("ollama_url", "http://127.0.0.1:11434").rstrip("/")
    own = client is None
    client = client or httpx.Client()
    try:
        attach(con)
        model = meta(con, "model")
        wanted = s.get("embed_model", "")
        if model and not wanted:
            best = pick_model(client, url)
            if best and model_rank(best) < model_rank(model):
                # a better model was installed: make all vectors again with it, then group again once (see run)
                log.warning("Embedding model %s is installed: moving from %s; stories are made again once its vectors are done",
                            best, model)
                with con:
                    meta(con, "model", best)
                    meta(con, "method", "switch")
                model = best
        if not model or (wanted and wanted != model):
            model = pick_model(client, url, wanted)
            if not model:
                log.info("No embedding model in Ollama (try: ollama pull bge-m3)")
                return 0
            old = meta(con, "model")
            with con:
                meta(con, "model", model)
                if old and old != model:
                    log.warning("Embedding model changed from %s to %s: stories are made again once its vectors are done",
                                old, model)
                    meta(con, "method", "switch")
        # pilot descriptions and Wikipedia items (few, cheap)
        extra = []
        for key, p in pilots().items():
            for i, text in enumerate(p.get("seeds", [])):
                extra.append((f"seed:{key}:{i}:{hash_text(text)}", text))
        since = iso((now or now_utc()) - timedelta(days=30))[:10]
        for r in con.execute("SELECT key, input FROM testset WHERE kind='wiki_current_events' AND day>=?", (since,)):
            extra.append((r[0], r[1][:600]))
        have = {r[0] for r in con.execute("SELECT key FROM vec.tvec WHERE model=?", (model,))}
        extra = [x for x in extra if x[0] not in have]
        for k in range(0, len(extra), EMBED_BATCH):
            part = extra[k:k + EMBED_BATCH]
            vs = embed_texts(client, url, model, [t for _, t in part])
            with con:
                con.executemany("INSERT OR REPLACE INTO vec.tvec(key, model, v) VALUES (?,?,?)",
                                [(key, model, pack16(v)) for (key, _), v in zip(part, vs)])
        rows = waiting_articles(con, model, int(s.get("embed_per_run", 2000)), float(s.get("group_wait_hours", 36)), now,
                                float(s.get("collect_max_age_days", 14)))
        done = 0
        for k in range(0, len(rows), EMBED_BATCH):
            part = rows[k:k + EMBED_BATCH]
            vs = embed_texts(client, url, model, [article_text(r) for r in part])
            with con:
                con.executemany("INSERT OR REPLACE INTO vec.avec(article_id, model, v) VALUES (?,?,?)",
                                [(r["id"], model, pack16(v)) for r, v in zip(part, vs)])
            done += len(part)
        return done
    except gpu.Paused:
        log.info("Vectors paused: another program has the GPU")
        return 0
    finally:
        if own:
            client.close()


def hash_text(text: str) -> str:
    import hashlib
    return hashlib.sha1(text.encode()).hexdigest()[:8]


# ---------------------------------------------------------------------------------------------- 2. stories

class Pool:
    """Open stories held in memory while grouping: summed vectors, times and countries."""

    def __init__(self, dim: int):
        self.ids: list[int | None] = []      # story id, None until saved
        self._sum = np.zeros((256, dim), dtype=np.float32)
        self._cen = np.zeros((256, dim), dtype=np.float32)
        self.n: list[int] = []
        self.first: list[float] = []
        self.last: list[float] = []
        self.countries: list[Counter] = []
        self.members: list[list[tuple[int, float]]] = []   # new (article id, closeness) this run
        self.mem: list[list[np.ndarray]] = []               # member vectors (newest MEM_KEEP), for the member check
        self.touched: set[int] = set()

    @property
    def sum(self) -> np.ndarray:
        return self._sum[:len(self.ids)]

    @property
    def cen(self) -> np.ndarray:
        return self._cen[:len(self.ids)]

    def add_story(self, sid, vsum, n, first, last, countries: Counter, mem: list | None = None) -> int:
        j = len(self.ids)
        if j >= self._sum.shape[0]:            # grow by doubling, not one row at a time
            self._sum = np.vstack([self._sum, np.zeros_like(self._sum)])
            self._cen = np.vstack([self._cen, np.zeros_like(self._cen)])
        self._sum[j] = vsum
        self._cen[j] = unit(vsum)
        self.ids.append(sid)
        self.n.append(n)
        self.first.append(first)
        self.last.append(last)
        self.countries.append(countries)
        self.members.append([])
        self.mem.append(list(mem or [])[-MEM_KEEP:])
        return j

    def closest_member(self, j: int, v: np.ndarray) -> float:
        """Closeness to the nearest article already in the story (1.0 when none are known)."""
        if not self.mem[j]:
            return 1.0
        return float(np.max(np.stack(self.mem[j]) @ v))

    def cset(self, j: int) -> set[str]:
        c, n = self.countries[j], max(1, self.n[j])
        top = {k for k, m in c.items() if m >= 0.3 * n}
        if not top and c:
            top = {c.most_common(1)[0][0]}
        return top

    def join(self, j: int, aid: int, v: np.ndarray, t: float, cs: set[str], close: float) -> None:
        self.sum[j] += v
        self.cen[j] = unit(self.sum[j])
        self.n[j] += 1
        self.first[j] = min(self.first[j], t)
        self.last[j] = max(self.last[j], t)
        for c in cs:
            self.countries[j][c] += 1
        self.members[j].append((aid, close))
        self.mem[j].append(v)
        if len(self.mem[j]) > MEM_KEEP:
            del self.mem[j][0]
        self.touched.add(j)


def country_nudge(a: set[str], b: set[str], s: dict) -> float:
    if not a or not b:
        return 0.0
    return float(s.get("group_country_bonus", 0.0)) if a & b else -float(s.get("group_country_penalty", 0.08))


def load_pool(con, since: str, dim: int) -> Pool:
    pool = Pool(dim)
    for r in con.execute("SELECT st.id, st.first_seen, st.last_seen, st.countries, st.articles, sv.v, sv.n "
                         "FROM stories st JOIN vec.svec sv ON sv.story_id=st.id "
                         "WHERE st.status='open' AND st.last_seen>=?", (since,)):
        v = unpack32(r["v"])
        if v.shape[0] != dim:
            continue
        cs = Counter({c: r["n"] for c in split_list(r["countries"])})
        pool.add_story(r["id"], v, r["n"], ts(r["first_seen"]), ts(r["last_seen"]), cs)
    pos = {sid: j for j, sid in enumerate(pool.ids)}
    for part in chunks(list(pos)):
        q = ",".join("?" * len(part))
        for r in con.execute(f"SELECT sa.story_id, v.v FROM story_articles sa JOIN articles a ON a.id=sa.article_id "
                             f"JOIN vec.avec v ON v.article_id=a.id WHERE sa.story_id IN ({q}) AND a.wire_of IS NULL "
                             f"ORDER BY a.seen_at", part):
            m = unpack16(r["v"])
            if m.shape[0] == dim:
                pool.mem[pos[r["story_id"]]].append(m)
    for j in range(len(pool.mem)):
        pool.mem[j] = pool.mem[j][-MEM_KEEP:]
    return pool


def cluster(con, s: dict, now: datetime | None = None, limit: int | None = None) -> int:
    """Put waiting articles into stories. Returns how many articles were placed."""
    if not s.get("group_on", True):
        return 0
    attach(con)
    model = meta(con, "model")
    if not model:
        return 0
    now = now or now_utc()
    join_at = limit_for(s, model, "join")
    member_at = limit_for(s, model, "member")
    window = float(s.get("group_window_days", 3)) * 86400
    rows = con.execute(
        "SELECT a.id, a.seen_at, v.v FROM articles a JOIN vec.avec v ON v.article_id=a.id AND v.model=? "
        f"WHERE a.wire_of IS NULL AND NOT {too_old(float(s.get('collect_max_age_days', 14)))} "
        "AND NOT EXISTS (SELECT 1 FROM story_articles sa WHERE sa.article_id=a.id) "
        "ORDER BY a.seen_at LIMIT ?", (model, int(limit or s.get("group_per_run", 20000)))).fetchall()
    placed = 0
    if rows:
        vecs = np.stack([unpack16(r["v"]) for r in rows])
        dim = vecs.shape[1]
        times = [ts(r["seen_at"]) for r in rows]
        since = iso(datetime.fromtimestamp(min(times) - window, timezone.utc))
        pool = load_pool(con, since, dim)
        acs = article_countries(con, [r["id"] for r in rows])
        B = 512
        for k in range(0, len(rows), B):
            part = range(k, min(k + B, len(rows)))
            m0 = len(pool.ids)
            sims = vecs[k:k + len(part)] @ pool.cen[:m0].T if m0 else None
            first, last = np.array(pool.first[:m0]), np.array(pool.last[:m0])
            for i, idx in enumerate(part):
                aid, v, t = rows[idx]["id"], vecs[idx], times[idx]
                cs = acs.get(aid, set())
                best_j, best = -1, -1.0
                if m0:
                    row = sims[i].copy()
                    row[(last < t - window) | (first > t + window)] = -2
                    for j in np.argsort(-row)[:8]:
                        if row[j] < join_at - 0.05:
                            break
                        j = int(j)
                        # a story touched in this batch has moved: compare with its current centre
                        raw = float(pool.cen[j] @ v) if j in pool.touched else float(row[j])
                        sc = raw + country_nudge(cs, pool.cset(j), s)
                        if sc > best and sc >= join_at and pool.closest_member(j, v) >= member_at:
                            best_j, best = j, sc
                for j in range(m0, len(pool.ids)):      # stories started in this batch
                    if pool.last[j] < t - window:
                        continue
                    sc = float(pool.cen[j] @ v) + country_nudge(cs, pool.cset(j), s)
                    if sc > best and sc >= join_at and pool.closest_member(j, v) >= member_at:
                        best_j, best = j, sc
                if best_j >= 0 and best >= join_at:
                    pool.join(best_j, aid, v, t, cs, best)
                else:
                    j = pool.add_story(None, v.copy(), 1, t, t, Counter(cs), [v])
                    pool.members[j].append((aid, 1.0))
                    pool.touched.add(j)
                placed += 1
        save_pool(con, pool)
        touched = {pool.ids[j] for j in pool.touched}
    else:
        touched = set()
    touched |= place_wire_copies(con)
    touched |= merge_close(con, s, touched)
    refresh(con, touched)
    with con:
        con.execute("UPDATE stories SET status='closed' WHERE status='open' AND last_seen<?",
                    (iso(now - timedelta(days=float(s.get("group_close_days", 4)))),))
        keep = int(s.get("vector_keep_days", 90))
        con.execute("DELETE FROM vec.avec WHERE article_id IN (SELECT id FROM articles WHERE seen_at<?)",
                    (iso(now - timedelta(days=keep)),))
    link_storylines(con, s, touched)
    merge_storylines(con, s)
    check_wikipedia(con, s, now)
    return placed


def save_pool(con, pool: Pool) -> None:
    with con:
        for j in sorted(pool.touched):
            if pool.ids[j] is None:
                t0 = iso(datetime.fromtimestamp(pool.first[j], timezone.utc))
                cur = con.execute("INSERT INTO stories(title, status, first_seen, last_seen, method_version) VALUES "
                                  "('(new)', 'open', ?, ?, ?)", (t0, t0, METHOD))
                pool.ids[j] = cur.lastrowid
            sid = pool.ids[j]
            con.executemany("INSERT OR IGNORE INTO story_articles(story_id, article_id, distance) VALUES (?,?,?)",
                            [(sid, aid, round(1 - c, 4)) for aid, c in pool.members[j]])
            con.execute("INSERT OR REPLACE INTO vec.svec(story_id, v, n) VALUES (?,?,?)", (sid, pack32(pool.sum[j]), pool.n[j]))


def place_wire_copies(con) -> set[int]:
    rows = con.execute("SELECT a.id, sa.story_id FROM articles a JOIN story_articles sa ON sa.article_id=a.wire_of "
                       "WHERE a.wire_of IS NOT NULL AND NOT EXISTS (SELECT 1 FROM story_articles x WHERE x.article_id=a.id)").fetchall()
    with con:
        con.executemany("INSERT OR IGNORE INTO story_articles(story_id, article_id, distance) VALUES (?,?,0)",
                        [(r[1], r[0]) for r in rows])
    return {r[1] for r in rows}


def merge_close(con, s: dict, touched: set[int]) -> set[int]:
    """Merge stories that ended up nearly the same (each side has 2+ articles and they overlap in time)."""
    at = limit_for(s, meta(con, "model"), "merge")
    rows = con.execute("SELECT st.id, st.first_seen, st.last_seen, st.countries, sv.v, sv.n FROM stories st "
                       "JOIN vec.svec sv ON sv.story_id=st.id WHERE st.status='open' AND sv.n>=2").fetchall()
    if len(rows) < 2 or not touched:
        return set()
    ids = [r["id"] for r in rows]
    sums = np.stack([unpack32(r["v"]) for r in rows])
    cen = sums / np.maximum(np.linalg.norm(sums, axis=1, keepdims=True), 1e-9)
    n = np.array([r["n"] for r in rows], dtype=float)
    first = np.array([ts(r["first_seen"]) for r in rows])
    last = np.array([ts(r["last_seen"]) for r in rows])
    cs = [split_list(r["countries"]) for r in rows]
    gone: set[int] = set()
    out: set[int] = set()
    pos = {sid: i for i, sid in enumerate(ids)}
    for sid in sorted((t for t in touched if t in pos), key=lambda t: -n[pos[t]]):
        i = pos[sid]
        if i in gone:
            continue
        sims = cen @ cen[i]
        sims[i] = -2
        for g in gone:
            sims[g] = -2
        sims[(last < first[i] - 86400) | (first > last[i] + 86400)] = -2
        k = int(np.argmax(sims))
        shared = bool(cs[i] and cs[k] and cs[i] & cs[k])
        need = at - float(s.get("group_merge_same_country", 0.05)) if shared else at   # same place: a little looser
        if sims[k] < need or (cs[i] and cs[k] and not shared):
            continue
        big, small = (i, k) if n[i] >= n[k] else (k, i)
        sums[big] += sums[small]
        n[big] += n[small]
        cen[big] = unit(sums[big])
        first[big], last[big] = min(first[big], first[small]), max(last[big], last[small])
        gone.add(small)
        with con:
            con.execute("UPDATE story_articles SET story_id=? WHERE story_id=?", (ids[big], ids[small]))
            con.execute("UPDATE OR IGNORE storyline_stories SET story_id=? WHERE story_id=?", (ids[big], ids[small]))
            con.execute("DELETE FROM storyline_stories WHERE story_id=?", (ids[small],))
            con.execute("UPDATE stories SET status='merged', merged_into=? WHERE id=?", (ids[big], ids[small]))
            con.execute("DELETE FROM vec.svec WHERE story_id=?", (ids[small],))
            con.execute("UPDATE vec.svec SET v=?, n=? WHERE story_id=?", (pack32(sums[big]), int(n[big]), ids[big]))
        out.add(ids[big])
    return out


def refresh(con, story_ids: set[int]) -> None:
    """Counts, countries and title for these stories."""
    with con:
        for sid in story_ids:
            st = con.execute(
                "SELECT COUNT(*) n, COUNT(DISTINCT COALESCE(o.family, s.outlet_id)) o, COUNT(DISTINCT a.language) l, "
                "MIN(a.seen_at) f, MAX(a.seen_at) t "
                "FROM story_articles sa JOIN articles a ON a.id=sa.article_id JOIN sources s ON s.id=a.source_id "
                "LEFT JOIN outlets o ON o.id=s.outlet_id WHERE sa.story_id=?", (sid,)).fetchone()
            if not st["n"]:
                continue
            cc = Counter()
            for r in con.execute("SELECT m.entity_id FROM story_articles sa JOIN mentions m ON m.article_id=sa.article_id "
                                 "WHERE sa.story_id=? AND m.entity_id LIKE 'country:%'", (sid,)):
                cc[r[0][8:]] += 1
            top = [c for c, m in cc.most_common(4) if m >= 0.3 * st["n"]] or [c for c, _ in cc.most_common(1)]
            con.execute("UPDATE stories SET title=?, countries=?, first_seen=?, last_seen=?, articles=?, outlets=?, languages=? "
                        "WHERE id=?", (story_title(con, sid), ",".join(top), st["f"], st["t"], st["n"], st["o"], st["l"], sid))


TITLE_DAYS = 2          # a story running for longer than this is named after its last day: "threatens" becomes "attacks"
TITLE_LEAST = 5         # with at least this many pieces in that day


def story_title(con, sid: int) -> str:
    """The English headline of the member closest to the story's centre (wire copies count with their original); for a story
    running for days, the one closest to the middle of its last day."""
    span = con.execute("SELECT MIN(a.seen_at) f, MAX(a.seen_at) t FROM story_articles sa JOIN articles a ON a.id=sa.article_id "
                       "WHERE sa.story_id=? AND a.wire_of IS NULL", (sid,)).fetchone()
    if not span["f"]:
        return "(untitled)"
    if ts(span["t"]) - ts(span["f"]) > TITLE_DAYS * 86400:
        day = datetime.fromtimestamp(ts(span["t"]) - 86400, timezone.utc).isoformat(timespec="seconds")
        late = headline(con, sid, day, span["t"], TITLE_LEAST)
        if late:
            return late
    return headline(con, sid) or "(untitled)"


def headline(con, sid: int, since: str = "", until: str = "9", least: int = 1) -> str | None:
    """The headline closest to the middle of a story's articles, or of those collected after `since` up to `until`, in English
    where there is any. None when there are fewer than `least`."""
    try:
        attach(con)                     # the pages come with a connection that has not opened the vectors
        v, join = "v.v", "LEFT JOIN vec.avec v ON v.article_id=a.id "
    except sqlite3.OperationalError:    # none made yet: the newest headline has to do
        v, join, since = "NULL v", "", since or "0"
    rows = con.execute(
        f"SELECT a.id, a.headline, a.language, {v}, "
        "(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1) en "
        f"FROM story_articles sa JOIN articles a ON a.id=sa.article_id {join}"
        "WHERE sa.story_id=? AND a.wire_of IS NULL AND a.seen_at>? AND a.seen_at<=? ORDER BY a.seen_at DESC LIMIT 300", (sid, since, until)).fetchall()
    if len(rows) < max(1, least):
        return None
    if since:
        vs = [unpack16(r["v"]).astype(np.float32) for r in rows if r["v"] is not None]
        vs = [v for v in vs if v.shape == vs[0].shape]
        c = unit(np.sum(vs, axis=0)) if vs else None
    else:
        sv = con.execute("SELECT v FROM vec.svec WHERE story_id=?", (sid,)).fetchone()
        c = unit(unpack32(sv[0])) if sv else None
    best, score = rows[0], -9.0
    for r in rows:
        sc = float(unpack16(r["v"]) @ c) if (c is not None and r["v"] is not None and len(r["v"]) // 2 == c.shape[0]) else 0.0
        sc += 0.02 if (r["language"] == "en" or r["en"]) else 0.0
        if sc > score:
            best, score = r, sc
    return (best["en"] if best["language"] != "en" and best["en"] else best["headline"])[:300]


# ---------------------------------------------------------------------------------------------- 3. storylines

def link_storylines(con, s: dict, touched: set[int]) -> int:
    """Put stories (2+ outlets, open, not yet in one) into storylines; start new ones for bigger stories."""
    with con:
        keys = sync_pilots(con)
    model = meta(con, "model")
    seeds: list[tuple[int, np.ndarray]] = []
    for key, p in pilots().items():
        for i, text in enumerate(p.get("seeds", [])):
            r = con.execute("SELECT v FROM vec.tvec WHERE key=? AND model=?", (f"seed:{key}:{i}:{hash_text(text)}", model)).fetchone()
            if r and key in keys:
                seeds.append((keys[key], unpack16(r[0])))
    lines = con.execute("SELECT l.id, l.countries, lv.v, lv.n FROM storylines l LEFT JOIN vec.lvec lv ON lv.storyline_id=l.id "
                        "WHERE l.closed IS NULL").fetchall()
    stories = con.execute(
        "SELECT st.id, st.title, st.countries, st.outlets, st.first_seen, sv.v FROM stories st JOIN vec.svec sv ON sv.story_id=st.id "
        "WHERE st.status='open' AND st.outlets>=2 AND NOT EXISTS (SELECT 1 FROM storyline_stories x WHERE x.story_id=st.id) "
        "ORDER BY st.first_seen").fetchall()
    if not stories:
        return 0
    lid = [r["id"] for r in lines]
    lc = {r["id"]: split_list(r["countries"]) for r in lines}
    lsum = {r["id"]: unpack32(r["v"]) for r in lines if r["v"] is not None}
    ln = {r["id"]: r["n"] for r in lines if r["v"] is not None}
    join_at, seed_at = float(s.get("storyline_join", 0.75)), float(s.get("storyline_seed_join", 0.62))
    new_at = int(s.get("storyline_new_outlets", 4))
    done = 0
    with con:
        for st in stories:
            v = unit(unpack32(st["v"]))
            cs = split_list(st["countries"])
            best, best_sc = None, -1.0
            for l in lid:
                if lc.get(l) and cs and not (lc[l] & cs):
                    continue
                need = 0.02 if (lc.get(l) and not cs) else 0.0   # a story with no country needs to be closer
                if l in lsum:
                    sc = float(unit(lsum[l]) @ v)
                    if sc >= join_at + need and sc > best_sc:
                        best, best_sc = l, sc
            for l, sv in seeds:
                if lc.get(l) and cs and not (lc[l] & cs):
                    continue
                need = 0.04 if (lc.get(l) and not cs) else 0.0
                sc = float(sv @ v)
                if sc >= seed_at + need and sc > best_sc:
                    best, best_sc = l, sc
            if best is None and st["outlets"] >= new_at:
                cur = con.execute("INSERT INTO storylines(title, countries, opened) VALUES (?,?,?)",
                                  (st["title"], st["countries"], st["first_seen"]))
                best = cur.lastrowid
                lid.append(best)
                lc[best] = cs
            if best is None:
                continue
            con.execute("INSERT OR IGNORE INTO storyline_stories(storyline_id, story_id) VALUES (?,?)", (best, st["id"]))
            raw = unpack32(st["v"])
            lsum[best] = lsum.get(best, np.zeros_like(raw)) + unit(raw)
            ln[best] = ln.get(best, 0) + 1
            con.execute("INSERT OR REPLACE INTO vec.lvec(storyline_id, v, n) VALUES (?,?,?)", (best, pack32(lsum[best]), ln[best]))
            done += 1
    return done


def storyline_countries(con) -> int:
    """A made storyline's countries from its member stories (in 30%+ of them, else the most common one); its
    first story alone may have had none or a stray one. Pilots keep the countries they were given."""
    per: dict[int, Counter] = {}
    n: Counter = Counter()
    for r in con.execute("SELECT ls.storyline_id l, st.countries c FROM storyline_stories ls JOIN storylines l "
                         "ON l.id=ls.storyline_id JOIN stories st ON st.id=ls.story_id WHERE l.pilot=0 AND l.key IS NULL "
                         "AND l.closed IS NULL"):
        n[r["l"]] += 1
        per.setdefault(r["l"], Counter()).update(split_list(r["c"]))
    changed = 0
    with con:
        for l, cc in per.items():
            top = [c for c, k in cc.most_common(4) if k >= 0.3 * n[l]] or [c for c, _ in cc.most_common(1)]
            new = ",".join(sorted(top))
            if con.execute("UPDATE storylines SET countries=? WHERE id=? AND COALESCE(countries,'')<>?", (new, l, new)).rowcount:
                changed += 1
    return changed


def forget_storylines(con, where: str, args: tuple = ()) -> None:
    """Before storylines are deleted: drop what only made sense for them (their forecasts and daily
    snapshots) and unhook dated items, so the foreign keys hold."""
    ids = f"SELECT id FROM storylines WHERE {where}"
    con.execute(f"DELETE FROM forecasts WHERE storyline_id IN ({ids})", args)
    con.execute(f"DELETE FROM snapshots WHERE storyline_id IN ({ids})", args)
    con.execute(f"UPDATE upcoming SET storyline_id=NULL WHERE storyline_id IN ({ids})", args)


def merge_storylines(con, s: dict) -> int:
    """Join storylines that turned out to be about the same thing (centres at least `storyline_merge` close and
    sharing a country). The bigger one keeps going. Pilot and watched storylines are left alone: their centres are
    broad, and a narrower storyline folded into one leaves its later stories fitting neither. Returns how many were
    folded in."""
    at = float(s.get("storyline_merge", 0.835))
    storyline_countries(con)
    rows = con.execute(
        "SELECT l.id, l.countries, l.pilot, l.watched, l.key, lv.v, lv.n FROM storylines l JOIN vec.lvec lv "
        "ON lv.storyline_id=l.id WHERE l.closed IS NULL").fetchall()
    if len(rows) < 2:
        return 0
    sums = [unpack32(r["v"]) for r in rows]
    cen = np.stack([unit(v) for v in sums])
    n = [r["n"] or 0 for r in rows]
    fixed = [bool(r["pilot"] or r["watched"] or r["key"]) for r in rows]
    cs = [split_list(r["countries"]) for r in rows]
    sims = cen @ cen.T
    np.fill_diagonal(sims, -2)
    gone: set[int] = set()
    done = 0
    for a, b in sorted(zip(*np.nonzero(np.triu(sims) >= at)), key=lambda p: -sims[p[0], p[1]]):
        if a in gone or b in gone or fixed[a] or fixed[b]:
            continue                      # pilots and watched storylines are never folded into or out of

        if not (cs[a] and cs[b] and cs[a] & cs[b]):
            continue
        keep, drop = (a, b) if n[a] >= n[b] else (b, a)
        if float(unit(sums[keep]) @ unit(sums[drop])) < at:
            continue                      # not close enough (or the kept one has moved since)
        sums[keep] = sums[keep] + sums[drop]
        n[keep] += n[drop]
        gone.add(drop)
        k, d = rows[keep]["id"], rows[drop]["id"]
        with con:
            con.execute("UPDATE OR IGNORE storyline_stories SET storyline_id=? WHERE storyline_id=?", (k, d))
            con.execute("DELETE FROM storyline_stories WHERE storyline_id=?", (d,))
            con.execute("DELETE FROM links WHERE owner_kind='storyline' AND owner_id=?", (d,))
            con.execute("DELETE FROM vec.lvec WHERE storyline_id=?", (d,))
            con.execute("UPDATE upcoming SET storyline_id=? WHERE storyline_id=?", (k, d))
            forget_storylines(con, "id=?", (d,))
            con.execute("DELETE FROM storylines WHERE id=?", (d,))
            con.execute("UPDATE vec.lvec SET v=?, n=? WHERE storyline_id=?", (pack32(sums[keep]), int(n[keep]), k))
        done += 1
    return done


# ---------------------------------------------------------------------------------------------- 4. check

def check_wikipedia(con, s: dict, now: datetime | None = None, days: int = 30) -> int:
    """Match Wikipedia Current events items to stories; recent days are checked again as stories grow."""
    now = now or now_utc()
    model = meta(con, "model")
    if not model:
        return 0
    since = iso(now - timedelta(days=days))[:10]
    recheck = iso(now - timedelta(days=3))[:10]
    items = con.execute(
        "SELECT t.key, t.day, v.v FROM testset t JOIN vec.tvec v ON v.key=t.key AND v.model=? "
        "WHERE t.kind='wiki_current_events' AND t.day>=? AND (t.day>=? OR NOT EXISTS "
        "(SELECT 1 FROM wiki_matches w WHERE w.key=t.key))", (model, since, recheck)).fetchall()
    if not items:
        return 0
    by_day: dict[str, list] = {}
    for it in items:
        by_day.setdefault(it["day"], []).append(it)
    stamp = iso(now)
    n = 0
    with con:
        for day, its in by_day.items():
            d = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
            lo, hi = iso(d - timedelta(days=1)), iso(d + timedelta(days=2))
            st = con.execute("SELECT st.id, st.outlets, st.first_seen, sv.v FROM stories st JOIN vec.svec sv ON sv.story_id=st.id "
                             "WHERE st.status<>'merged' AND st.last_seen>=? AND st.first_seen<? ORDER BY st.outlets DESC, st.articles DESC",
                             (lo, hi)).fetchall()
            if not st:
                continue
            M = np.stack([unit(unpack32(r["v"])) for r in st])
            for it in its:
                sims = M @ unpack16(it["v"])
                k = int(np.argmax(sims))
                con.execute("INSERT OR REPLACE INTO wiki_matches(key, day, story_id, sim, rank, checked_at) VALUES (?,?,?,?,?,?)",
                            (it["key"], day, st[k]["id"], round(float(sims[k]), 4), k + 1, stamp))
                n += 1
    return n


def run(con, s: dict) -> int:
    """The worker's group step. After a change of method all stories are made again once."""
    attach(con)
    model = meta(con, "model")
    if model and meta(con, "method") != str(METHOD):
        if waiting_articles(con, model, 1, float(s.get("group_wait_hours", 36)),
                            max_age_days=float(s.get("collect_max_age_days", 14))):
            return 0                      # wait until every article that can have a vector has one
        log.info("Grouping method %s: making all stories again from the kept vectors", METHOD)
        rep = rebuild(con, s)
        log.info("Rebuilt: %s", rep)
        return rep["articles_placed"]
    recount_families(con)
    return cluster(con, s)


FAMILY_COUNT = "1"  # outlets of one owner count once; bump to count again


def recount_families(con) -> int:
    """Once: recount the outlets of recent stories by owner family (TASS, RIA and RT count as one)."""
    if meta(con, "family_count") == FAMILY_COUNT:
        return 0
    ids = {r[0] for r in con.execute("SELECT id FROM stories WHERE status<>'merged' AND last_seen>=strftime('%Y-%m-%dT%H:%M:%S', 'now', '-30 days')")}
    refresh(con, ids)
    with con:
        meta(con, "family_count", FAMILY_COUNT)
    return len(ids)


# ---------------------------------------------------------------------------------------------- rebuild

def rebuild(con, s: dict) -> dict:
    """Throw away all stories and made storylines and group again from the kept vectors."""
    attach(con)
    from newsdesk import company
    with con:
        company.unlink_all(con)           # company news is kept and found again through its first article
        con.execute("DELETE FROM story_entities")
        con.execute("DELETE FROM storyline_stories")
        con.execute("DELETE FROM story_articles")
        con.execute("UPDATE stories SET merged_into=NULL")
        for t in ("events", "scores", "snapshots", "claims"):
            try:
                con.execute(f"DELETE FROM {t} WHERE story_id IS NOT NULL")
            except Exception:
                pass
        con.execute("DELETE FROM links WHERE owner_kind IN ('story','storyline')")
        con.execute("DELETE FROM stories")
        forget_storylines(con, "pilot=0")
        con.execute("DELETE FROM storylines WHERE pilot=0")
        con.execute("DELETE FROM wiki_matches")
        con.execute("DELETE FROM vec.svec")
        con.execute("DELETE FROM vec.lvec")
        model = meta(con, "model")
        if model:                         # vectors from an earlier model are no longer used
            con.execute("DELETE FROM vec.avec WHERE model<>?", (model,))
            con.execute("DELETE FROM vec.tvec WHERE model<>?", (model,))
    while cluster(con, s, limit=20000):
        pass
    company.relink(con)
    with con:
        meta(con, "method", str(METHOD))
    return report(con, s)


def report(con, s: dict, days: int = 30) -> dict:
    at = float(s.get("wiki_match", 0.70))
    r = con.execute("SELECT COUNT(*) n, SUM(articles>=2) multi, SUM(outlets>=3) wide, MAX(articles) biggest "
                    "FROM stories WHERE status<>'merged'").fetchone()
    w = con.execute("SELECT COUNT(*) n, SUM(sim>=?) found, SUM(sim>=? AND rank<=50) top50 FROM wiki_matches", (at, at)).fetchone()
    placed = con.execute("SELECT COUNT(DISTINCT article_id) FROM story_articles").fetchone()[0]
    return {"stories": r["n"], "with_2plus_articles": r["multi"] or 0, "with_3plus_outlets": r["wide"] or 0,
            "biggest": r["biggest"] or 0, "articles_placed": placed,
            "wiki_items": w["n"], "wiki_found": w["found"] or 0, "wiki_found_top50": w["top50"] or 0,
            "recall": round((w["found"] or 0) / w["n"], 3) if w["n"] else None,
            "recall_top50": round((w["top50"] or 0) / w["n"], 3) if w["n"] else None}


def main() -> None:
    ap = argparse.ArgumentParser(description="Group articles into stories (trial).")
    ap.add_argument("--rebuild", action="store_true", help="make all stories again from the kept vectors")
    ap.add_argument("--join", type=float, help="try another group_join value (not saved)")
    ap.add_argument("--merge", type=float, help="try another group_merge value (not saved)")
    ap.add_argument("--embed", action="store_true", help="make waiting vectors first (needs Ollama)")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    config.load_env()
    s = config.load_settings()
    if a.join:
        s["group_join"] = a.join
    if a.merge:
        s["group_merge"] = a.merge
    with db.opened() as con:
        db.migrate(con)
        if a.embed:
            while embed(con, s):
                pass
        out = rebuild(con, s) if a.rebuild else (cluster(con, s), report(con, s))[1]
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
