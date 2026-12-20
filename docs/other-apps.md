# Reading Newsdesk from another app

Newsdesk runs on `http://127.0.0.1:8020`. Another local app (for example a market monitor) can ask it to
watch companies, sectors or other things, and read back the stories about them. The other app only
writes its own names file; it never writes the database.

## 1. A names file in `var\in`

Every `var\in\*.json` is read (worldmodel's `names.json` first, then the rest by name). Use your own
file, for example `var\in\marketmonitor.json`. One broken file, or one bad entry, is skipped and the
others still load; problems are listed on the Companies and sectors page and at `GET /api/entities`.

```json
{"entities": [
  {"id": "company:NVDA", "kind": "company", "name": "Nvidia",
   "names": {"en": ["Nvidia", "NVIDIA Corp"]}, "tickers": ["NVDA"]},
  {"id": "sector:semis", "kind": "sector", "name": "Semiconductors",
   "names": {"en": ["chipmaker", "chipmakers", "semiconductor"]}}
]}
```

- `id` is `kind:something`. `name` is shown and is also looked for (in English).
- `names` by language code; English names are looked for in every language; `*` = any language.
  Matching is whole words and **case matters**, so give each spelling you want ("Nvidia", "NVIDIA").
  Avoid names that are common words ("Meta", "Shell", "Target"): use a longer form ("Meta Platforms").
- `tickers` count as `$NVDA`, `(NVDA)` or `NASDAQ: NVDA`; a bare `NVDA` counts only when the ticker
  is 3+ capital letters and not a common word. Short tickers (`F`, `GM`, `BP`) never count bare.
- The file is read again within 15 minutes of a change. When the names change, the last 7 days of
  articles are tagged again. An entity you drop is removed with its tags.

## 2. What gets tagged

- Articles: headline and lead, like countries (`mentions` table).
- Stories: a story is about an entity when 2+ of its articles name it, or a quarter of them
  (1 is enough in a story of 1-2 articles).
- Each story has `started_at` (its earliest article's publish time, else first seen) to line up
  with price moves, and `market_moving`: the markets theme, or economy news that names a company or
  sector. Market-moving is a tag only; it is not part of the score.

## 3. Read-only API

| Call | Gives |
| --- | --- |
| `GET /api/entities?kind=company&days=7` | Watched entities with story and article counts, file problems |
| `GET /api/entity/{id}` | One entity with its names and tickers (404 if unknown) |
| `GET /api/entity/{id}/stories?since=7d&min_outlets=1&limit=100` | Stories about it, most important first |
| `GET /api/entity/{id}/articles?since=24h&limit=200` | Articles naming it, newest first |
| `GET /api/search?entity={id}&q=...` | Full search, filtered to articles naming it |
| `GET /api/stories?entity={id}&moving=true` | The story list, filtered |

`since` takes an ISO date or date-time (UTC if no zone), or `24h` / `7d`; the default is 7 days.

A story has: `id, title, started_at, first_seen, last_seen, articles, outlets, languages, score,
leaning` (outlets by left/centre/right and by establishment), `themes, countries, entities,
market_moving, outlet_names, link`. An article has: `headline, en_headline, url, read` (in-app
reader with translation), `outlet, outlet_country, ownership, language, published_at, seen_at,
score, lean, lean_from, establishment, establishment_from, story_id`.

## 4. The summary (poll this hourly)

`var\out\summary.json`, also `GET /summary`, `format: 1` (fields are only added within a format):

- `top_stories`: story ids, most important first (last 3 days, 2+ outlets, up to 30)
- `entities`: entity id -> story ids (last 7 days, by score, up to 20 each)
- `countries`: ISO3 -> story ids (last 3 days, up to 10 each)
- `stories`: story id -> the story as above, once for every id named in the lists, plus `events`: up to 3 of what
  happened (`what` in English, `place` as written or null, `day`, `kind`, `countries`, `reports` = articles saying it),
  those with a place first, then the most reported. Empty until the events step has read the story.
- `week`: the latest finished week's report, short: `week` (2026-W51), `from`, `to`, `totals`, `top` (up to 8 stories with link),
  `rising`, `quiet` (storylines), `ai` (overview + points from the local model, or null), `link` to the full report.
  The full report is `GET /api/week?week=2026-W51` (or no week for this week so far); past weeks at `GET /api/weeks`.
- `war_updates`: Telegram posts of the last 24 hours, newest first: `at`, `channel`, `text` (English where translated), `original`,
  `countries`, `kind` (escalation, calming, development), `url`. Unchecked posts. More at `GET /api/updates?hours=&country=`.
- `forecasts`: storyline id -> the newest chances (`escalate_30`, `calm_30`, `end_30`, and the same for 90 days; each
  `{chance, base, cases}`), the countries, the trend/level cell, `as_of`, `method` and `link`. Back-test and record: `GET /api/forecasts`.
