"""Saved searches and comparisons, kept in var/state/saved_searches.json.

The API writes this small file itself (the database stays the worker's alone). Each entry
keeps the page it opens ("search" or "compare"), its settings as a link, and when it was last
opened, so the list can show how many new articles have come in since.
"""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timezone

from . import config


def _file():
    return config.path("state", "saved_searches.json")


def load() -> list[dict]:
    try:
        rows = json.loads(_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return rows if isinstance(rows, list) else []


def _write(rows: list[dict]) -> None:
    f = _file()
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(f)


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def add(name: str, page: str, query: str) -> dict:
    rows = load()
    for r in rows:  # same name: replace it
        if r["name"].strip().lower() == name.strip().lower():
            r.update(page=page, query=query, saved_at=now())
            _write(rows)
            return r
    r = {"id": secrets.token_hex(4), "name": name.strip()[:80] or "Saved search", "page": page,
         "query": query, "saved_at": now(), "opened_at": now()}
    rows.append(r)
    _write(rows)
    return r


def remove(sid: str) -> bool:
    rows = load()
    keep = [r for r in rows if r["id"] != sid]
    _write(keep)
    return len(keep) != len(rows)


def opened(sid: str) -> dict | None:
    rows = load()
    for r in rows:
        if r["id"] == sid:
            r["opened_at"] = now()
            _write(rows)
            return r
    return None
