"""A weekly copy of what Newsdesk cannot fetch again, on a network drive (a NAS).

The worker makes it (step "backup", idle time or quiet hours) once nas_backup_days have passed
since the last copy that worked, as one zip in <NAS folder>/Newsdesk:

    news.sqlite      the database: every article, story, storyline, rating and run (copied through
                     SQLite's own backup, so it is whole even while the worker writes)
    settings.json, *.toml   your settings and edited source / storyline lists
    state/*.json     what the worker learned and your marks (not the heartbeat)
    in/, reader/     what worldmodel and other apps sent, translated reader pages
    .env.names       which keys were set (their values stay out: the zip is not encrypted)

Left out: raw/ (what the sources sent, kept 90 days), out/ (written again every hour) and, unless
nas_backup_vectors is on, vectors.sqlite (made again from the articles, which takes the model a while).

The folder is the nas_backup_folder setting, else NAS_BACKUP_FOLDER in .env. The newest
nas_backup_keep copies are kept; older newsdesk-backup-*.zip files in that folder are removed.
If the NAS cannot be reached the step fails (shown on the Desk) and is tried again an hour later.

    newsdesk-backup          a copy now, whether due or not
    newsdesk-backup --list   the copies on the NAS
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

from newsdesk import config

PREFIX = "newsdesk-backup-"
STATE = ("state", "nas_backup.json")
RETRY_MINUTES = 60
PACKED = {".zip", ".gz", ".png", ".jpg", ".jpeg", ".webp", ".pdf"}


def root(s: dict | None = None) -> str:
    s = s or config.load_settings()
    return str(s.get("nas_backup_folder") or "").strip() or os.environ.get("NAS_BACKUP_FOLDER", "").strip().strip('"')


def folder(s: dict | None = None) -> Path | None:
    r = root(s)
    return Path(r) / "Newsdesk" if r else None


def state() -> dict:
    try:
        d = json.loads(config.path(*STATE).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(d: dict) -> None:
    config.path(*STATE).write_text(json.dumps(d, indent=1), encoding="utf-8")


def due(s: dict | None = None, now: datetime | None = None) -> bool:
    """Set, the last copy older than nas_backup_days, and no failed try in the last hour."""
    s = s or config.load_settings()
    if not root(s):
        return False
    now = now or datetime.now()
    st = state()
    try:
        if st.get("error") and st.get("last_try") and now - datetime.fromisoformat(st["last_try"]) < timedelta(minutes=RETRY_MINUTES):
            return False
        if st.get("last_ok"):
            return now - datetime.fromisoformat(st["last_ok"]) >= timedelta(days=float(s.get("nas_backup_days", 7)), hours=-1)
    except ValueError:
        pass
    return True


def key_names(text: str) -> str:
    out = ["# The keys this copy had (values left out of backups)."]
    for line in text.splitlines():
        m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)", line)
        if m:
            out.append(f"{m.group(1)}=" if m.group(2).strip() else f"# {m.group(1)} was blank")
    return "\n".join(out) + "\n"


def _files(home: Path, s: dict) -> list[tuple[Path, str]]:
    """Every file to copy: (path, name in the zip). Databases come first."""
    out: list[tuple[Path, str]] = []
    dbs = ["news.sqlite"] + (["vectors.sqlite"] if s.get("nas_backup_vectors") else [])
    out += [(home / n, n) for n in dbs if (home / n).is_file()]
    out += [(p, p.name) for p in sorted(home.glob("*.toml")) if p.is_file()]
    out += [(p, p.name) for p in sorted(home.glob("*.json")) if p.is_file()]
    for sub in ("state", "in", "reader"):
        for p in sorted((home / sub).rglob("*")):
            if p.is_file() and p.name != "heartbeat.json" and not p.name.endswith(".tmp"):
                out.append((p, p.relative_to(home).as_posix()))
    return out


def _add_db(z: zipfile.ZipFile, p: Path, arc: str, tmp_dir: Path) -> None:
    tmp = tmp_dir / f"backup-{arc}"
    tmp.unlink(missing_ok=True)
    src = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=60)
    dst = sqlite3.connect(tmp)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    try:
        z.write(tmp, arc)
    finally:
        tmp.unlink(missing_ok=True)


def backups(s: dict | None = None) -> list[Path]:
    d = folder(s)
    return sorted(d.glob(f"{PREFIX}*.zip")) if d and d.is_dir() else []


def make(s: dict | None = None, say=print) -> Path:
    """One copy now. Raises OSError with a plain message when the NAS cannot be reached (noted for the next try)."""
    s = s or config.load_settings()
    d = folder(s)
    if d is None:
        raise OSError("no NAS folder set (the nas_backup_folder setting, or NAS_BACKUP_FOLDER in .env)")
    st = state()
    st["last_try"] = datetime.now().isoformat(timespec="seconds")
    home = config.home()
    part = None
    try:
        if not d.parent.is_dir():
            raise OSError(f"the NAS folder {d.parent} cannot be reached (is the NAS on, and can this PC open that folder?)")
        d.mkdir(exist_ok=True)
        (home / "state").mkdir(exist_ok=True)
        target = d / f"{PREFIX}{datetime.now().strftime('%Y-%m-%d-%H%M')}.zip"
        part = target.with_name(target.name + ".part")  # renamed when whole, so a stopped copy never looks like one
        n = 0
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for p, arc in _files(home, s):
                try:
                    if p.suffix == ".sqlite":
                        _add_db(z, p, arc, home / "state")
                    else:
                        z.write(p, arc, compress_type=zipfile.ZIP_STORED if p.suffix.lower() in PACKED else zipfile.ZIP_DEFLATED)
                except (OSError, sqlite3.Error) as exc:
                    if p.suffix == ".sqlite":
                        raise OSError(f"could not copy {arc}: {exc}") from exc
                    continue  # a small file that went away meanwhile
                n += 1
            env = Path(__file__).resolve().parent.parent / ".env"
            if env.is_file():
                z.writestr(".env.names", key_names(env.read_text(encoding="utf-8", errors="replace")))
        part.replace(target)
    except BaseException as exc:
        if part is not None:
            part.unlink(missing_ok=True)
        if isinstance(exc, Exception):
            st["error"] = str(exc)[:300]
            _save(st)
        raise
    mb = target.stat().st_size / 1024 ** 2
    st.update(last_ok=st["last_try"], last_file=target.name, last_mb=round(mb, 1), error=None)
    _save(st)
    say(f"Copied {n} files to {target} ({mb:.0f} MB).")
    keep = max(1, int(s.get("nas_backup_keep", 8)))
    for old in backups(s)[:-keep]:
        try:
            old.unlink()
            say(f"Removed an old copy: {old.name}")
        except OSError:
            pass
    return target


def run(con, s: dict) -> int:
    """The worker's step: a copy when one is due. Returns 1 when a copy was made."""
    if not due(s):
        return 0
    make(s, say=lambda *_: None)
    return 1


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    config.load_env()
    s = config.load_settings()
    if "--list" in args:
        for p in backups(s):
            print(f"{p.name}  {p.stat().st_size / 1024 ** 2:.0f} MB")
        st = state()
        print(f"Last copy that worked: {st.get('last_ok') or 'none'}" + (f"; last failure: {st['error']}" if st.get("error") else ""))
        return
    try:
        make(s)
    except OSError as exc:
        print(f"NAS copy failed: {exc}")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
