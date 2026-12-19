"""Letting another program (such as Forge) take the graphics card.

Same deal as the other local apps: a program writes a pause file and Newsdesk keeps off the
GPU until the file is deleted or its `until` time passes; Newsdesk writes a state file
saying whether it is using the GPU. Files live in %LOCALAPPDATA%\\Newsdesk (or
NEWSDESK_GPU_DIR, or <home>/state when there is no LOCALAPPDATA). Spec: docs/gpu-pause.md.

Only the local model calls stop (translation and vectors). Collecting, the fast path,
grouping (plain maths on the CPU), GDELT and the pages carry on.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from newsdesk import __version__, config

log = logging.getLogger("newsdesk.gpu")
PAUSE = "gpu-pause.json"
STATE = "gpu-state.json"
OTHER = "gpu-desk.json"        # model use by the Desk (reader); the worker folds it into the state file
OTHER_FRESH = 120              # seconds: a mark older than this (a crashed Desk) is ignored


def folder() -> Path:
    d = os.environ.get("NEWSDESK_GPU_DIR")
    if d:
        p = Path(d)
    elif os.environ.get("LOCALAPPDATA"):
        p = Path(os.environ["LOCALAPPDATA"]) / "Newsdesk"
    else:
        p = config.home() / "state"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _iso(t: float | None) -> str | None:
    if t is None:
        return None
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _when(v) -> float | None:
    """ISO time, or epoch seconds / milliseconds."""
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v) / 1000 if v > 1e11 else float(v)
    try:
        d = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()


def pause_info(at: float | None = None) -> dict:
    """What the pause file says now: paused, by, reason, since, until, now, unload, expired."""
    p = folder() / PAUSE
    try:
        st = p.stat()
    except OSError:
        return {"paused": False, "expired": False}
    data: dict = {}
    try:
        raw = p.read_text(encoding="utf-8-sig").strip()
        data = json.loads(raw) if raw else {}
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}                           # an unreadable file still counts as a pause, with the defaults
    until = _when(data.get("until"))
    expired = until is not None and (at or time.time()) >= until
    return {"paused": not expired, "expired": expired,
            "by": str(data.get("by") or "another program")[:40],
            "reason": (str(data["reason"])[:200] if data.get("reason") else None),
            "since": st.st_mtime, "until": until, "mtime": st.st_mtime,
            "now": data.get("now", True) is not False, "unload": data.get("unload", True) is not False}


def paused() -> bool:
    return pause_info()["paused"]


def desk_using(model: str, url: str):
    """For the Desk (API) process: mark that it is using `model` while the block runs.

    Only the worker writes the state file; it reads this mark and reports the GPU busy, and on a
    pause unloads this model too. The Desk's own calls stop themselves by checking `paused()`."""
    class _Use:
        def __enter__(self_):
            if paused():
                raise Paused()
            _desk_mark(model, url)
            return self_

        def __exit__(self_, et, ev, tb):
            try:
                (config.home() / "state" / OTHER).unlink()
            except OSError:
                pass
            return False

    return _Use()


def _desk_mark(model: str, url: str) -> None:
    f = config.home() / "state" / OTHER
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps({"model": model, "url": url, "pid": os.getpid(), "since": time.time()}), encoding="utf-8")
        os.replace(tmp, f)
    except OSError as exc:
        log.warning("Could not write %s: %s", f, exc)


def desk_use() -> dict | None:
    """The Desk's current model use, if it marked one recently."""
    f = config.home() / "state" / OTHER
    try:
        if time.time() - f.stat().st_mtime > OTHER_FRESH:
            return None
        d = json.loads(f.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) and d.get("model") else None
    except (OSError, ValueError):
        return None


class Guard:
    """Tracks Newsdesk's own model use, writes the state file, and lets go of the GPU when asked.

    One per worker process (`GUARD`). Model calls go through `using(client, model)`; while a
    pause with now=true arrives, a streamed call stops at its next piece (the connection
    closes, so Ollama stops generating) and raises `Paused`; a vector batch (about a second)
    just finishes. Models Newsdesk used are unloaded when the pause asks for it.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.busy_since: float | None = None
        self.model: str | None = None
        self.client = None
        self.cut = False
        self.used: dict[str, str] = {}      # model -> kind (chat, embed) used by this process
        self.ollama_url = "http://127.0.0.1:11434"
        self._last: tuple | None = None
        self._last_write = 0.0
        self._seen_mtime: float | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    # --- model calls -------------------------------------------------------------------
    def using(self, client, model: str, kind: str = "chat", url: str | None = None):
        guard = self

        class _Use:
            def __enter__(self_):
                if paused():
                    raise Paused()
                with guard.lock:
                    guard.busy_since, guard.model, guard.client, guard.cut = time.time(), model, client, False
                    guard.used[model] = kind
                    if url:
                        guard.ollama_url = url
                guard.write_state()
                return self_

            def __exit__(self_, et, ev, tb):
                with guard.lock:
                    was_cut = guard.cut
                    guard.busy_since, guard.model, guard.client, guard.cut = None, None, None, False
                guard.write_state()
                if was_cut and et is not None:
                    raise Paused() from ev
                return False

        return _Use()

    # --- state file --------------------------------------------------------------------
    def state(self) -> dict:
        p = pause_info()
        with self.lock:
            busy, since, model = self.busy_since is not None, self.busy_since, self.model
        if not busy:
            other = desk_use()
            if other:
                busy, since, model = True, float(other.get("since") or time.time()), other["model"]
        return {"v": 1, "helper": __version__, "app": "newsdesk", "pid": os.getpid(), "busy": busy,
                "busySince": _iso(since), "provider": "ollama" if busy else None, "model": model,
                "paused": p["paused"], "pausedBy": p.get("by") if p["paused"] else None,
                "pausedSince": _iso(p.get("since")) if p["paused"] else None,
                "pausedUntil": _iso(p.get("until")) if p["paused"] else None,
                "pauseFileExpired": p["expired"], "ts": _iso(time.time())}

    def write_state(self, force: bool = False) -> dict:
        s = self.state()
        key = (s["busy"], s["model"], s["paused"], s["pausedBy"], s["pausedUntil"], s["pauseFileExpired"])
        if force or key != self._last or time.time() - self._last_write >= 60:
            f = folder() / STATE
            tmp = f.with_suffix(f".{os.getpid()}.tmp")
            try:
                tmp.write_text(json.dumps(s, indent=1), encoding="utf-8")
                os.replace(tmp, f)
                self._last, self._last_write = key, time.time()
            except OSError as exc:
                log.warning("Could not write %s: %s", f, exc)
        return s

    # --- watching the pause file ---------------------------------------------------------
    def tick(self) -> None:
        """Look at the pause file once: on a new or changed pause, stop the running call and unload."""
        p = pause_info()
        if p["paused"] and p["mtime"] != self._seen_mtime:
            self._seen_mtime = p["mtime"]
            log.info("GPU paused by %s%s", p["by"], f" ({p['reason']})" if p.get("reason") else "")
            if p["now"]:
                self.cut_running()
            if p["unload"]:
                self.unload()
        elif not p["paused"]:
            self._seen_mtime = None
        self.write_state()

    def cut_running(self) -> None:
        """Ask the running call to stop: streamed calls check this between pieces and close the connection."""
        with self.lock:
            if self.busy_since is not None:
                self.cut = True

    def unload(self) -> None:
        import httpx

        with self.lock:
            used, url = dict(self.used), self.ollama_url
        other = desk_use()
        if other:
            used.setdefault(other["model"], "chat")
        for model, kind in used.items():
            try:
                with httpx.Client(timeout=15) as c:
                    if kind == "embed":
                        c.post(f"{url}/api/embed", json={"model": model, "input": [], "keep_alive": 0})
                    else:
                        c.post(f"{url}/api/generate", json={"model": model, "keep_alive": 0})
            except Exception as exc:
                log.info("Could not unload %s: %s", model, exc)

    def start(self, every: float = 2.0) -> None:
        if self._thread:
            return

        def loop():
            while not self._stop.wait(every):
                try:
                    self.tick()
                except Exception:
                    log.exception("GPU pause check failed")

        self.write_state(force=True)
        self._thread = threading.Thread(target=loop, name="gpu-pause", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()


class Paused(Exception):
    """The GPU was taken by another program part-way through."""


GUARD = Guard()
