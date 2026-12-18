# Newsdesk

A separate app that collects news from free sources, groups headlines into stories and
storylines, ranks what matters with its reasons shown, and pushes a short summary to
[worldmodel](https://github.com/Nichevo/worldmodel), which presents it.

**Status: stage 1, collect and measure.** About 100 outlets in 16 languages (each labelled
independent, public broadcaster, state-controlled or party/government), public Telegram
channels for fast war updates, and Wikipedia Current events as the yardstick for what we
miss. New articles get wire-copy and country tags within minutes. Articles in stories above
an interest level keep their full text. The Desk shows how every source is doing. Grouping
into stories, scoring, the overnight path and the weekly report come next.

## On Windows

Run from this folder in PowerShell:

| Script | What it does |
| --- | --- |
| `.\setup.bat` | Once: creates the `newsdesk` conda environment, data goes in `var\` |
| `.\update.bat` | Latest code and packages; data is kept |
| `.\start.bat` | Starts the worker and the Desk (http://localhost:8020) |
| `.\check.bat [ids]` | Tries every source once and lists which work (`var\out\source-check.csv`) |

The source list is `newsdesk/data/sources.toml`. To change it without losing edits on
update, copy it to `var\sources.toml` and edit that copy.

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
| `newsdesk/sources.py`, `data/sources.toml` | Outlets, ownership labels, feeds |
| `newsdesk/collect.py` | Polite fetching, raw copies, storing articles |
| `newsdesk/fastpath.py`, `names.py` | Wire copies and country tags (16 languages) |
| `newsdesk/wikipedia.py` | Wikipedia Current events into the test set |
| `newsdesk/fulltext.py` | Full text for stories above the interest level |
| `newsdesk/measure.py` | Normal level per source, quiet sources |
| `newsdesk/check.py` | `check.bat`: try every source once |
| `newsdesk/api.py` | Local API and the Desk page |

Tests: `pip install -e ".[test]"` then `pytest`.

## Credits

Country outlines on the Map page: Natural Earth 1:50m admin 0 countries (public domain), simplified.
