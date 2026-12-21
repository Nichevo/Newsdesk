# Reading Newsdesk from another app

Newsdesk runs on `http://127.0.0.1:8020`. Another local app (for example a market monitor) can ask it to
watch companies, sectors or other things, and read back the stories about them. The other app only
writes its own names file; it never writes the database.

## 1. A names file in `var\in`

Every `var\in\*.json` is read (worldmodel's `names.json` first, then the rest by name). Use your own
file, for example `var\in\marketmonitor.json`. One broken file, or one bad entry, is skipped and the
others still load; problems are listed on the Companies, sectors and markets page and at `GET /api/entities`.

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
  is 3+ capital letters, not a common word, and the text has a market word (shares, stock, %, NZX,
  earnings ...), so KMD (Kathmandu) or GMT (the time zone) do not tag companies. Short tickers (`F`, `GM`,
  `BP`) never count bare.
- Market topics use the same file and the Yahoo symbol as the id: `index:^NZ50`, `currency:NZDUSD=X`,
  `rate:^TNX`, `commodity:GC=F`, `crypto:BTC-USD`; also `bank:RBNZ` and `data:NZ-CPI` for central banks
  and key data. Give phrases, not bare words ("New Zealand dollar", "spot gold"). Optional fields:
  - `context`: the entity counts only when the headline or lead also has one of these words (word start,
    any case, so "price" finds "prices"; `%` anywhere). Words that show a move (rose, fell, slides,
    weakens ...) always count as context too.
  - `exclude`: drop the match when one of these words is there (gold: medal, Olympic, Gold Coast).
  - `related`: ids whose stories also belong here (`currency:NZDUSD=X` takes `bank:RBNZ` stories);
    found only that way, the related id must be named in 2+ of the story's articles.
  - `yahoo`, `country`: kept for lookups.
  One name may belong to several entities ("New Zealand dollar" in NZD/USD and NZD/AUD). A name written
  in lower case ("yen", "bitcoin") also counts with a capital first letter.
- The file is read again within 15 minutes of a change. When the names change, the last 7 days of
  articles are tagged again. An entity you drop is removed with its tags.

## 2. What gets tagged

- Articles: headline and lead, like countries (`mentions` table). Kept full texts (articles in stories
  above the interest level) are also read for names, not tickers; such an article has `named_in: "text"`
  in `/api/entity/{id}/articles` (else `"headline"`), and it counts toward a story only when the text
  names the entity twice or more.
- Stories: a story is about an entity when 2+ of its articles name it, or a quarter of them
  (1 is enough in a story of 1-2 articles).
- Each story has `started_at` (its earliest article's publish time, else first seen) to line up
  with price moves, and `market_moving`: the markets theme, or economy news that names a company or
  sector or market topic. Market-moving is a tag only; it is not part of the score.
- `market_wrap`: the story is a daily close report ("NZ sharemarket closes higher").
- Per story and entity: `via` (the related id it came through, else null) and `direction` (`up` /
  `down` when the headlines that name the entity agree, else null; a hint).

## 3. Read-only API

| Call | Gives |
| --- | --- |
| `GET /api/entities?kind=company&days=7` | Watched entities with story and article counts, file problems |
| `GET /api/entity/{id}` | One entity with its names and tickers (404 if unknown) |
| `GET /api/entity/{id}/stories?since=7d&min_outlets=1&limit=100` | Stories about it, most important first (via-stories last) |
| `GET /api/entity/by-symbol/{yahoo}/stories?since=7d` | The same, found by Yahoo symbol whatever the kind |
| `GET /api/entity/{id}/articles?since=24h&limit=200` | Articles naming it, newest first |
| `GET /api/search?entity={id}&q=...` | Full search, filtered to articles naming it |
| `GET /api/stories?entity={id}&moving=true` | The story list, filtered |

Symbols with `^` or `=` can go URL-encoded in the path: `/api/entity/currency:NZDUSD%3DX/stories`.

`since` takes an ISO date or date-time (UTC if no zone), or `24h` / `7d`; the default is 7 days.

A story has: `id, title, started_at, first_seen, last_seen, articles, outlets, languages, score,
leaning` (outlets by left/centre/right and by establishment), `themes, countries, entities,
market_moving, market_wrap, outlet_names, link, url` (the story page), `summary` (its most reported
event, else the English lead of its first article). Entity story lists add `via` and `direction`. An article has: `headline, en_headline, url, read` (in-app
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
  `{chance, base, cases}`), the countries, the trend/level cell, `as_of`, `method` and `link`. Back-test and record: `GET /api/forecasts`. Each scored forecast (for a predictions record): `GET /api/forecasts/settled?since=2026-01-01`
  (`storyline`, `title`, `countries`, `made_at`, `horizon_days`, `kind`, `chance`, `base`, `outcome` 1/0, `scored_at`).
