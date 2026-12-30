# Reading Newsdesk from another app

Newsdesk runs on `http://127.0.0.1:8020`. Another local app (for example a market monitor) can ask it to
watch companies, sectors or other things, and read back the stories about them. The other app only
writes its own names file; it never writes the database.

For a new tool, start with **`/api/v1`**: its fields are fixed, and `http://localhost:8020/docs` lists every call with its options and
what comes back. There is a Python client (`newsdesk_client`, no packages needed) and an MCP server for AI assistants on the same page.
The calls in section 3 are the older ones; they keep working. Calls must go to `localhost` or `127.0.0.1`, unless the API is opened to
the network with a token (System > For other apps).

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
  (1 is enough in a story of 1-2 articles). Companies have their own, stricter rule (section 2a).
- Each story has `started_at` (its earliest article's publish time, else first seen) to line up
  with price moves, and `market_moving`: the markets theme, or economy news that names a company or
  sector or market topic. Market-moving is a tag only; it is not part of the score.
- `market_wrap`: the story is a daily close report ("NZ sharemarket closes higher").
- Per story and entity: `via` (the related id it came through, else null) and `direction` (`up` /
  `down` when the headlines that name the entity agree, else null; a hint).

## 2a. Company news (for MarketMonitor's "What happened next")

Every story that names a company gets one `company_news` entry per company (code: `newsdesk/company.py`):

- `role`: `subject` when, after passing mentions are taken out, the company or one of its brands is named in
  the story's title, or in at least a quarter of its articles (each naming it in its headline, original or
  English, or 2+ times in its text); otherwise `mention` (passing; ignore these). One headline inside a big
  story does not make it the subject. Passing mentions: a brand used as a
  place or channel ("posted on X", "circulating on WhatsApp", "a Facebook post", "a video on YouTube", also
  "por WhatsApp", "en Facebook" ...), several of one owner's brands in a row (counted once), and a company named
  only as an example in a list ("tech giants such as Apple, Google and Meta"). A story about the brand itself
  counts ("WhatsApp outage hits millions", "EU fines Facebook"). Brands belong to their owner through the names
  file (Facebook, Instagram, WhatsApp listed under company:META). A brand on its own needs the owner's name
  (Meta, Zuckerberg) in the article's headline or lead, or a business word in the headline (outage, regulator,
  fined, lawsuit, new feature, rolls out, shares ...): "a fake bond circulates on WhatsApp" is not Meta news. Only company subjects appear in a company's
  `/api/entity/{id}/stories` and in `entities` on a story.
- `type`: one of `takeover, profit_warning, raised_forecast, analyst_upgrade, analyst_downgrade, leadership,
  buyback, dividend, legal, job_cuts, contract, product, results, other`, from the headlines (first match wins).
  An upgrade or downgrade counts as an analyst's only beside an analyst or rating word.
- `tone`: `positive`, `negative` or `neutral` (neither, or both) for that company, with `confidence` 0-1 and
  `by` `model`, once the local model has read the story (step `company` in idle time, settings
  `company_model_on`, `company_model`). Until then `tone` is `not_checked`, `confidence` null and `by`
  `keywords`: keyword guesses are never sent. `?tone=positive` on `/api/company-news` gives only the model's
  answers; `?tone=not_checked` gives the ones still waiting. In a takeover the
  company named after "to buy" / "bid for" is the target (positive), the one before it the buyer (neutral).
- Built-in rules for names that are also places or leagues, added to the names file's own: Kathmandu (KMD
  Brands, also counted as a name, with Rip Curl and Oboz) only beside retail words and never beside Nepal,
  Everest or Himalaya; Investore's ticker IPL never matched (cricket); Amazon dropped beside rainforest, river,
  basin, deforestation, Brazil ...; also Square (XYZ) as a place, RTX graphics cards, Visa, Santos and
  Santander need company words. See `names.BUILT_IN`.
- Kept: `company_news` rows hold the story's title, start and first article, are never trimmed, survive a
  rebuild of stories (found again through the first article) and stay when a company leaves the names file.
  While stories are being made again (or if a story is gone), `/api/entity/{id}/stories` still lists the
  company's rows from what they kept: `id`, `link` and `url` are null and `kept_only` is true. When the names
  file changes, company news keeps today's answers until the articles have been tagged again.
  Stories with a company subject from the last 3 years are not slimmed by trimming.

```json
{"id": 123, "title": "…", "started_at": "2026-12-21T03:10:00+00:00", "themes": ["markets"],
 "company_news": [{"entity": "company:META", "role": "subject", "type": "legal", "tone": "negative",
                   "confidence": 0.8, "by": "model"}]}
```

## 3. Read-only API

| Call | Gives |
| --- | --- |
| `GET /api/entities?kind=company&days=7` | Watched entities with story and article counts, file problems |
| `GET /api/entity/{id}` | One entity with its names and tickers (404 if unknown) |
| `GET /api/entity/{id}/stories?since=7d&min_outlets=1&limit=100` | Stories about it, most important first (via-stories last); `until=`, `order=time` (oldest first), limit up to 2000; companies by start time |
| `GET /api/entity/by-symbol/{yahoo}/stories?since=7d` | The same, found by Yahoo symbol whatever the kind |
| `GET /api/mood?days=30&country=&based=&theme=` | Good, neutral and bad articles a day with shares and average tone (all news or one country named / outlet country / topic, with the all-news line beside it), and countries whose news turned better or worse this week |
| `GET /api/story/{id}/sides?by=region` | How each side tells one story (by `region`, `country`, `owner`, `lean` or `language`): articles, good/bad shares, share resting on one side's claim, its own words, words it never uses, two headlines |
| `GET /api/storyline/{id}/lanes?by=region&days=30` | One lane per side over a storyline's days: articles, average tone and the day's most distinctive word |
| `GET /api/signs?days=30` | Stories that broke (10+ outlets in 24 h, or a storyline turning point), earlier signs found for each in the 30 days before, and which kinds of source come first (with false alarms) |
| `GET /api/blind-spots?country=NZL&days=30` | Big stories (15+ outlets from 4+ countries) a country's outlets did not carry or carried 2+ days late, and which regions each country's media skip |
| `GET /api/spread` | How news moves: `first` (outlets first on stories later carried by 5+, median hours ahead, share held up), `campaigns` (a claim version from 3+ state/party outlets within 12 h, no independent/public outlet within 48 h: "likely campaign"), `links` (pairs of names together this week far more than usual) |
| `GET /api/figures-news?days=90&based=` | `under`: each country's share of news against its share of the harm (deaths in fighting + displaced people, from worldmodel), ratio below 1 = under-covered; `before`: does news on a topic rise before a monthly figure moves |
| `GET /api/translation-check?days=7` | Headlines where GDELT's English and ours differ a lot |
| `GET /api/trending?place=NZL&list=&hours=24&cover=` | What people search for: Google Trends for 25 countries and China's hot lists (`place=CHN`, `list=weibo` ...). Each: `term`, `english`, `kind` (news, sport, show, daily; null until the model has read it), `traffic` (about how many searches), `path` (place on the list over time), `hours`, `on_now`, `story_id`, `cover` (`story`, `one` outlet only, `none`, `waiting`). Sport and show business only with `sport=true` |
| `GET /api/company-news?since=1095d&type=&tone=&entity=&role=subject` | Every tagged company story for all companies, oldest first (past cases per type), up to 50,000 rows |
| `GET /api/entity/{id}/articles?since=24h&limit=200` | Articles naming it, newest first |
| `GET /api/search?entity={id}&q=...` | Full search, filtered to articles naming it |
| `GET /api/stories?entity={id}&moving=true` | The story list, filtered |

Symbols with `^` or `=` can go URL-encoded in the path: `/api/entity/currency:NZDUSD%3DX/stories`.

`since` takes an ISO date or date-time (UTC if no zone), or `24h` / `7d`; the default is 7 days.

A story has: `id, title, started_at, first_seen, last_seen, articles, outlets, languages, score,
leaning` (outlets by left/centre/right and by establishment), `themes, countries, entities,
market_moving, market_wrap, company_news, outlet_names, link, url` (the story page), `summary` (its most reported
event, else the English lead of its first article), `tone` (good or bad news: `{good, bad, neutral, rated,
average, label}` over the articles the model has read, or null). Entity story lists add `via` and `direction`.
An article has: `headline, en_headline, url, read` (in-app
reader with translation), `outlet, outlet_country, ownership, language, published_at, seen_at,
score, lean, lean_from, establishment, establishment_from, story_id`, and the model's coding (null until read):
`tone` (-3 very bad news .. +3 very good news, general, not for any one company) with `tone_label`
(`good`/`bad`/`neutral`), `piece` (`report, analysis, opinion, interview, explainer, live, press_release,
other`), `certainty` (`confirmed`, `claimed` = rests on one side's word, `unverified`), `sensational` (0-3,
the headline oversells the story), and `home` (true when the outlet's own country is in the article, false
when only other countries are, null when it names none).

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
- `alerts`: last 3 days, for watched and pilot storylines: `storyline_id`, `title` (in English where a translation is kept), `kind` (`jump` = far above its usual day,
  `worse` = much more bad news this week, `due` = an item due within 48 hours), `what`, `at`, `link`.
- `upcoming`: next 30 days (for a calendar): `day`, `day_to` (a range when outlets give different days), `what`, `kind`
  (`scheduled`, `deadline`, `expiry`, `threat`, `prediction`), `approx` (worked out from "within N days"), `by`, `outlets`
  (how many say it), `storyline`, `story`, `countries` (the story's), `link`. More, with what was due and whether it happened, at
  `GET /api/upcoming?days=30&group=scheduled|threats|predictions&storyline=`.
- `highlights` (null when `highlights_on` is off): "Worth a look", the analysis pages' best finds of the last 24 hours
  (the last 3 days when nothing new): `from`, `to`, `home` (whose media the blind spots are about), `items` (each `kind`:
  `signs` early signs before a big story, `blind` a big story the home country's media did not carry, `campaign` the same
  claim from several state or party outlets with no independent outlet, `link` two names together far more than usual,
  `under` a country with little news for its share of harm, `first` the quickest outlet; plus `name`, `what` (one line),
  `link`, `countries`), and `under_covered` (every country with figures: `country`, `ratio` = news share / harm share,
  `harm`, `news` in %). More, for any number of days: `GET /api/highlights?days=7`.
- `week` also carries `found`: the week's finds by kind (`kind`, `name`, `count`, `lines`).
- `people`: ISO3 -> up to 5 people or organisations of that country most named in the last 7 days, learned from the
  news and matched on Wikidata (`id` like `person:Q123`, `kind` person/org, `name`, `who` = Wikidata's short
  description, `articles`, `link` to the page in Newsdesk). Places and named things (laws, treaties, operations, storms,
  weapons) are learned too but left out of `people`; every one, any kind (person/org/place/thing, places with `lat`/`lon`):
  `GET /api/people?kind=&country=&days=7`;
  one: `GET /api/who/{id}` (description, born, countries, positions with years, party, employer, Wikipedia link, what
  the news calls them). `highlights` items may also be `newface` (first seen this week, already in 10+ outlets) or
  `searched` (a big search in a country that no story two or more outlets carry is about; `countries` is where people search).

## 5. News for the Reader: `GET /api/v1/now?have=<edition id>`

For the Reader's helper on this PC, which asks every 15 minutes. The worker step `news_now` (every 15 minutes, no model)
decides when the news is worth sending and makes an edition; the call only reads the newest one back, so asking twice with the
same `have` gives the same answer and changes nothing. Settings and the log: System > Reader news (`/reader-news`).

- `mode`: `off`, `trial` (decided and logged, but `send` is always false) or `on`. It starts in `trial`.
- `checked_at`: when the step last looked. `send`: true when the mode is `on`, there is an edition and its id is not `have`.
  Keep the old id until the page has been delivered: a failed delivery is then offered again. After a pause only the newest
  edition comes.
- `edition`: `id`, `made_at`, `kind` (`morning`, `midday`, `evening`; extras `big`, `surge`, `home`, `jump`, `for_you`) and
  `reason` (at most 60 characters, to show after the time), or null.
- `page` (only when `send` is true, under 300 KB): `made_at`, `home_country`, `top` (15 stories of the last day with 2+ outlets),
  `home` (5 about or mainly carried in the home country, by `home_score`), `for_you` (up to 8 with `because`; empty when `news_now_for_you` is switched off),
  `alert` (the newest watched storyline alert of the last day), `mood` (good and bad shares of the last 24 hours against the
  median of the 14 days before; null with fewer than 50 rated articles), `topics` (3 furthest from a normal day), `storylines`
  (2 rising, 1 gone quiet, each with a 14-day line), `searches` (3 top searches in the home country), `worth` (3 finds),
  `coming` (3 dated items in the next 7 days named by 4+ outlets).
- Each story is a version 1 Story plus `picture` (https or null), `mark` (`new`, `growing` or null), `score_why`,
  `home_score`, `unusual` (always null for now), `flag` (`mostly_claims`, `good_news` or null), `claimed_share`,
  `outlets_by_day` (14 days), `read` (3 to 5 outlets' own pages, one per owner family, with `lean`; no paywall is known),
  `happened` (4 dated events, newest first), `disputed` (2 claims with who says what) and `because` (For you only).
  Translations, tone and claims wait for an idle PC, so a fresh story often has none of them.
