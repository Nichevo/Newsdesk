"""The news database: SQLite in WAL mode, so the worker writes while the API and pages read.

Tables follow the plan (sources -> articles -> stories -> storylines, with scores, links,
summaries and reports). The skeleton creates them empty; later steps fill them. Each schema
change adds a step to MIGRATIONS and never edits an old one.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from newsdesk import config

SCHEMA_V1 = """
CREATE TABLE sources (
  id TEXT PRIMARY KEY,           -- e.g. rnz, gdelt, tg_aurora
  name TEXT NOT NULL,
  kind TEXT NOT NULL,            -- rss, api, telegram, wikipedia
  address TEXT,
  country TEXT,                  -- ISO3 the outlet is based in, if any
  language TEXT,
  on_ INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE fetches (
  id INTEGER PRIMARY KEY,
  source_id TEXT NOT NULL REFERENCES sources(id),
  started_at TEXT NOT NULL,
  finished_at TEXT,
  new_items INTEGER DEFAULT 0,
  error TEXT
);
CREATE TABLE articles (
  id INTEGER PRIMARY KEY,
  source_id TEXT NOT NULL REFERENCES sources(id),
  url TEXT,
  url_key TEXT UNIQUE,           -- cleaned link, to drop copies
  outlet TEXT,                   -- the outlet that wrote it (an aggregator's source)
  outlet_country TEXT,
  language TEXT,
  published_at TEXT,
  seen_at TEXT NOT NULL,
  headline TEXT NOT NULL,
  summary TEXT,
  body TEXT,                     -- full text only where the source gives it freely
  image TEXT,
  unchecked INTEGER NOT NULL DEFAULT 0  -- 1 for claims such as Telegram posts
);
CREATE INDEX articles_published ON articles(published_at);
CREATE TABLE article_tags (
  article_id INTEGER NOT NULL REFERENCES articles(id),
  kind TEXT NOT NULL,            -- country, place, person, org, kind, number
  value TEXT NOT NULL,
  PRIMARY KEY (article_id, kind, value)
);
CREATE TABLE vectors (
  article_id INTEGER PRIMARY KEY REFERENCES articles(id),
  model TEXT NOT NULL,
  dims INTEGER NOT NULL,
  data BLOB NOT NULL             -- float16 values
);
CREATE TABLE storylines (
  id INTEGER PRIMARY KEY,
  title TEXT NOT NULL,
  first_day TEXT,
  last_day TEXT,
  open INTEGER NOT NULL DEFAULT 1,
  watched INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE stories (
  id INTEGER PRIMARY KEY,
  storyline_id INTEGER REFERENCES storylines(id),
  title TEXT NOT NULL,
  kind TEXT,
  first_seen TEXT,
  last_seen TEXT
);
CREATE TABLE story_articles (
  story_id INTEGER NOT NULL REFERENCES stories(id),
  article_id INTEGER NOT NULL REFERENCES articles(id),
  PRIMARY KEY (story_id, article_id)
);
CREATE TABLE scores (
  story_id INTEGER NOT NULL REFERENCES stories(id),
  day TEXT NOT NULL,
  total REAL NOT NULL,
  parts TEXT NOT NULL,           -- JSON: part -> points, with reasons
  PRIMARY KEY (story_id, day)
);
CREATE TABLE links (
  story_id INTEGER NOT NULL REFERENCES stories(id),
  target_kind TEXT NOT NULL,     -- country, figure, event, crowd, place, forecast, war
  target_id TEXT NOT NULL,       -- worldmodel's own id
  why TEXT,
  strength REAL,
  PRIMARY KEY (story_id, target_kind, target_id)
);
CREATE TABLE summaries (
  id INTEGER PRIMARY KEY,
  story_id INTEGER REFERENCES stories(id),
  storyline_id INTEGER REFERENCES storylines(id),
  kind TEXT NOT NULL,            -- summary, changed, card
  text TEXT NOT NULL,
  model TEXT,
  made_at TEXT NOT NULL
);
CREATE TABLE reports (
  week TEXT PRIMARY KEY,         -- 2026-W51
  made_at TEXT NOT NULL,
  body TEXT NOT NULL             -- JSON
);
CREATE TABLE runs (
  id INTEGER PRIMARY KEY,
  step TEXT NOT NULL,
  method_version INTEGER NOT NULL DEFAULT 1,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  done INTEGER DEFAULT 0,
  error TEXT
);
"""

MIGRATIONS: list[str] = [SCHEMA_V1]


def db_path() -> Path:
    return config.path("news.sqlite")


def connect(path: Path | None = None, readonly: bool = False) -> sqlite3.Connection:
    p = path or db_path()
    if readonly:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=10, check_same_thread=False)
    else:
        con = sqlite3.connect(p, timeout=30, check_same_thread=False)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.row_factory = sqlite3.Row
    return con


def version(con: sqlite3.Connection) -> int:
    return con.execute("PRAGMA user_version").fetchone()[0]


def migrate(con: sqlite3.Connection) -> int:
    """Bring the database up to the newest schema; returns the version it is at."""
    v = version(con)
    for i, sql in enumerate(MIGRATIONS[v:], start=v + 1):
        with con:
            con.executescript(sql)
            con.execute(f"PRAGMA user_version={i}")
    return version(con)


@contextmanager
def opened(path: Path | None = None, readonly: bool = False):
    con = connect(path, readonly=readonly)
    try:
        yield con
    finally:
        con.close()


def counts(con: sqlite3.Connection) -> dict[str, int]:
    names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    return {n: con.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0] for n in names}
