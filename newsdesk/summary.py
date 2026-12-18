"""The summary package Newsdesk pushes to worldmodel.

Written to out/summary.json (and served at /summary) every `summary_every_minutes`.
worldmodel reads only this, never the database. The format is versioned: a reader should
check `format` and ignore fields it does not know.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

from newsdesk import __version__, config

FORMAT = 1


def build(con: sqlite3.Connection) -> dict:
    """The package as it stands. The skeleton has no stories yet, so the lists are empty."""
    return {
        "format": FORMAT,
        "newsdesk_version": __version__,
        "made_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "top_stories": [],     # the top stories of the last three days, with score parts
        "countries": {},       # ISO3 -> top stories now, last 30 days, open storylines, counts
        "alerts": [],          # watched storylines that jumped
        "war_updates": [],     # fast updates, matched to worldmodel's wars
        "week": None,          # the latest weekly report's short version
    }


def write(con: sqlite3.Connection) -> dict:
    pkg = build(con)
    p = config.path("out", "summary.json")
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(pkg, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)
    return pkg


def read() -> dict | None:
    try:
        return json.loads(config.path("out", "summary.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
