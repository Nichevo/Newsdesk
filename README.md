# Newsdesk

A separate app that collects news from free sources, groups headlines into stories and
storylines, ranks what matters with its reasons shown, and pushes a short summary to
[worldmodel](https://github.com/Nichevo/worldmodel), which presents it.

**Status: skeleton.** Settings, the database, an empty worker loop, the local API, a
placeholder Desk page and the (empty) summary package. Sources, grouping, scoring and
reports follow once the requirements are settled.

## On Windows

Run from this folder in PowerShell:

| Script | What it does |
| --- | --- |
| `.\setup.bat` | Once: creates the `newsdesk` conda environment, data goes in `var\` |
| `.\update.bat` | Latest code and packages; data is kept |
| `.\start.bat` | Starts the worker and the Desk (http://localhost:8020) |

Optional keys (Guardian, NYT, Brave) go in `.env`; see `.env.example`.

## How it fits with worldmodel

- Newsdesk is the only writer of its database (`var\news.sqlite`, SQLite in WAL mode, so
  pages read while the worker writes).
- Every hour it writes `var\out\summary.json` (also at `GET /summary`). worldmodel reads
  only that, never the database.
- worldmodel sends back the names to look for and figure moves (into `var\in\`).
- Either app runs without the other.

## Layout

| Path | What |
| --- | --- |
| `newsdesk/config.py` | Data folder and settings |
| `newsdesk/db.py` | Tables and migrations |
| `newsdesk/worker.py` | Steps, schedule, idle and quiet-hours rule, pause |
| `newsdesk/summary.py` | The package for worldmodel |
| `newsdesk/api.py` | Local API and the Desk page |

Tests: `pip install -e ".[test]"` then `pytest`.
