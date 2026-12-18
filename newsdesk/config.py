"""Where Newsdesk keeps its data, and its settings.

Data lives under NEWSDESK_HOME (setup.bat sets it to this folder's var\\), else ./var:

    news.sqlite      the database (one writer: the worker)
    settings.json    your changes to the settings below (only the ones you changed)
    out/             the summary package worldmodel reads
    in/              what worldmodel sends: names to look for, figure moves
    raw/             what each source sent, by source and day (deleted after raw_keep_days)
    state/           worker heartbeat and pause flag
"""

from __future__ import annotations

import json
import os
from pathlib import Path

API_PORT = 8020

DEFAULTS: dict = {
    "collect_every_minutes": 5,      # how often the collector looks for due sources (each has its own timetable)
    "summary_every_minutes": 60,     # how often the summary package is written for worldmodel
    "worldmodel_url": "http://127.0.0.1:8000",  # where worldmodel's API answers (for the names list)
    "wait_for_idle": True,           # heavy steps wait until the PC is idle or quiet hours
    "quiet_hours_from": 1,           # quiet hours, local time (heavy steps may run then)
    "quiet_hours_to": 6,
    "fast_every_minutes": 5,         # fast path: clean new articles, find copies, tag countries
    "raw_keep_days": 90,             # raw copies of what sources sent; older days are deleted
    "keep_full_score": 60,           # stories at or above this interest score keep full article text, never slimmed
    "full_text_per_day": 300,        # most full pages fetched a day (polite)
    "full_text_gap_seconds": 20,     # wait between two pages from the same site
    "telegram_on": True,             # read public Telegram channels (fast war updates)
    "wikipedia_on": True,            # read Wikipedia Current events (used to measure what we miss)
    "gdelt_on": True,                # load GDELT daily history (counts per country) in quiet hours / idle time
    "gdelt_from": "2015-01-01",      # how far back the GDELT history goes
    "gdelt_days_per_run": 8,         # daily files fetched per run (about 5-20 MB each, counts kept, file dropped)
    "gdelt_gap_seconds": 5,          # wait between two files
    "translate_on": True,            # put headlines and leads into English with the local model (when idle / quiet hours)
    "translate_model": "",           # Ollama model to use; empty = first installed of a preferred list
    "translate_per_run": 200,        # articles per run (newest first)
    "translate_batch": 10,           # articles per request to the model
    "ollama_url": "http://127.0.0.1:11434",
}


def home() -> Path:
    p = Path(os.environ.get("NEWSDESK_HOME") or Path.cwd() / "var")
    p.mkdir(parents=True, exist_ok=True)
    return p


def path(*parts: str) -> Path:
    p = home().joinpath(*parts)
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def load_settings() -> dict:
    s = dict(DEFAULTS)
    try:
        mine = json.loads(path("settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        mine = {}
    if isinstance(mine, dict):
        s.update({k: v for k, v in mine.items() if k in DEFAULTS})
    return s


def save_setting(key: str, value) -> dict:
    if key not in DEFAULTS:
        raise KeyError(f"unknown setting {key!r}")
    p = path("settings.json")
    try:
        mine = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        mine = {}
    mine[key] = value
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(mine, indent=1), encoding="utf-8")
    tmp.replace(p)
    return load_settings()


def load_env() -> None:
    """Keys from .env beside the code (KEY=value lines); already-set variables win."""
    f = Path(__file__).resolve().parent.parent / ".env"
    try:
        lines = f.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() and v.strip():
            os.environ.setdefault(k.strip(), v.strip().strip('"'))
