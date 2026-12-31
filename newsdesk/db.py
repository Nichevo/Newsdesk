"""The news database: SQLite in WAL mode, so the worker writes while the API and pages read.

Tables follow the design (outlets and sources -> articles -> stories -> storylines, with
entities, events, claims, daily snapshots, forecasts, fixes and a test set). Vectors, the
Parquet archive and raw copies live in files beside it, not in here. Each schema
change adds a step to MIGRATIONS and never edits an old one.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from newsdesk import config
from newsdesk.mend import mend

SCHEMA_V1 = """
-- Who is speaking ---------------------------------------------------------------
CREATE TABLE outlets (
  id TEXT PRIMARY KEY,           -- e.g. rnz, aljazeera_ar, tass
  name TEXT NOT NULL,
  country TEXT,                  -- ISO3 where it is based
  languages TEXT,                -- comma list, e.g. ar,en
  ownership TEXT NOT NULL DEFAULT 'unknown',  -- independent, public, state, party, unknown
  notes TEXT,
  lean REAL,                     -- left (-3) to right (+3): average of its measured articles
  lean_spread REAL,
  establishment REAL,            -- against the establishment (-3) to the official line (+3), in its own country
  establishment_spread REAL,
  slant_by TEXT,                 -- measured, fix (set by hand on the Desk)
  slant_at TEXT
);
CREATE TABLE sources (
  id TEXT PRIMARY KEY,           -- one feed or channel, e.g. aljazeera_ar.all
  outlet_id TEXT REFERENCES outlets(id),
  kind TEXT NOT NULL,            -- rss, telegram, wikipedia
  address TEXT NOT NULL,
  language TEXT,
  every_minutes INTEGER NOT NULL DEFAULT 60,
  on_ INTEGER NOT NULL DEFAULT 1,
  etag TEXT,
  modified TEXT,
  last_try TEXT,
  last_ok TEXT,
  last_new TEXT,                 -- last time it gave something new
  refused_at TEXT,               -- set when the site said no; we stop until cleared
  refused_why TEXT,
  normal_per_day REAL,           -- median new items a day over the last 14 days
  quiet_since TEXT               -- set when it goes much quieter than normal
);
CREATE TABLE fetches (
  id INTEGER PRIMARY KEY,
  source_id TEXT NOT NULL REFERENCES sources(id),
  started_at TEXT NOT NULL,
  finished_at TEXT,
  status INTEGER,                -- HTTP status
  items INTEGER DEFAULT 0,
  new_items INTEGER DEFAULT 0,
  error TEXT
);
CREATE INDEX fetches_source ON fetches(source_id, started_at);

-- What was said ------------------------------------------------------------------
CREATE TABLE articles (
  id INTEGER PRIMARY KEY,
  source_id TEXT NOT NULL REFERENCES sources(id),
  url TEXT,
  url_key TEXT UNIQUE,           -- cleaned link, to drop repeats
  language TEXT,
  published_at TEXT,
  seen_at TEXT NOT NULL,
  headline TEXT NOT NULL,
  lead TEXT,                     -- first paragraph or summary the source gives
  body TEXT,                     -- only where the source gives it freely; dropped when slimmed
  image TEXT,
  unchecked INTEGER NOT NULL DEFAULT 0,   -- 1 for posts such as Telegram channels
  wire_of INTEGER REFERENCES articles(id),  -- the first article this is a copy of
  sig TEXT,                      -- short fingerprint of headline + lead, for copies
  cleaned INTEGER NOT NULL DEFAULT 0,     -- fast path done
  keep_full INTEGER NOT NULL DEFAULT 0,   -- 1 when its story passed the interest level: full text kept, never slimmed
  full_at TEXT,                  -- when the full page text was fetched
  full_error TEXT,
  slimmed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX articles_published ON articles(published_at);
CREATE INDEX articles_seen ON articles(seen_at);
CREATE INDEX articles_sig ON articles(sig);
CREATE INDEX articles_cleaned ON articles(cleaned);
CREATE INDEX articles_keep ON articles(keep_full, full_at);
CREATE TABLE translations (
  article_id INTEGER NOT NULL REFERENCES articles(id),
  field TEXT NOT NULL,           -- headline, lead
  by TEXT NOT NULL,              -- gdelt, or the local model and its version
  text TEXT NOT NULL,
  made_at TEXT NOT NULL,
  PRIMARY KEY (article_id, field, by)
);
CREATE VIRTUAL TABLE articles_fts USING fts5(headline, lead, english, content='', tokenize='unicode61 remove_diacritics 2');

CREATE TABLE article_slants (
  article_id INTEGER NOT NULL REFERENCES articles(id),
  lean REAL,                     -- -3 left .. +3 right; NULL when the piece has no political angle
  establishment REAL,            -- -3 against .. +3 official line
  reasons TEXT,                  -- short quotes or cues the measure used
  by TEXT NOT NULL,              -- model and prompt version
  made_at TEXT NOT NULL,
  PRIMARY KEY (article_id, by)
);

-- What it is about ---------------------------------------------------------------
CREATE TABLE entities (
  id TEXT PRIMARY KEY,           -- country:NZL, person:Q123, org:Q456, place:Q789
  kind TEXT NOT NULL,            -- country, person, org, place, thing
  name TEXT NOT NULL,
  wikidata TEXT,
  worldmodel_id TEXT             -- e.g. NZL, or a worldmodel indicator / war id
);
CREATE TABLE entity_names (
  entity_id TEXT NOT NULL REFERENCES entities(id),
  language TEXT NOT NULL,        -- en, ar, zh ... ; * = any language
  name TEXT NOT NULL,
  PRIMARY KEY (entity_id, language, name)
);
CREATE TABLE mentions (
  article_id INTEGER NOT NULL REFERENCES articles(id),
  entity_id TEXT NOT NULL REFERENCES entities(id),
  role TEXT NOT NULL DEFAULT 'named',     -- named, actor, target, place
  hits INTEGER NOT NULL DEFAULT 1,
  by TEXT NOT NULL DEFAULT 'names',       -- names (word list), model, fix
  PRIMARY KEY (article_id, entity_id, role)
);
CREATE INDEX mentions_entity ON mentions(entity_id);

-- How it groups ------------------------------------------------------------------
CREATE TABLE storylines (
  id INTEGER PRIMARY KEY,
  title TEXT NOT NULL,
  kind TEXT,                     -- war, trade dispute, election, disaster ...
  themes TEXT,                   -- comma list of the nine themes
  countries TEXT,                -- comma list of ISO3
  opened TEXT,
  closed TEXT,
  watched INTEGER NOT NULL DEFAULT 0,
  pilot INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE stories (
  id INTEGER PRIMARY KEY,
  title TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open',    -- open, closed, merged
  merged_into INTEGER REFERENCES stories(id),
  kind TEXT,
  themes TEXT,
  countries TEXT,
  first_seen TEXT,
  last_seen TEXT,
  articles INTEGER NOT NULL DEFAULT 0,
  outlets INTEGER NOT NULL DEFAULT 0,
  languages INTEGER NOT NULL DEFAULT 0,
  method_version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE story_articles (
  story_id INTEGER NOT NULL REFERENCES stories(id),
  article_id INTEGER NOT NULL REFERENCES articles(id),
  distance REAL,
  sampled INTEGER NOT NULL DEFAULT 1,     -- 0 once slimmed out of the sample
  PRIMARY KEY (story_id, article_id)
);
CREATE INDEX story_articles_article ON story_articles(article_id);
CREATE TABLE storyline_stories (
  storyline_id INTEGER NOT NULL REFERENCES storylines(id),
  story_id INTEGER NOT NULL REFERENCES stories(id),
  turning_point INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (storyline_id, story_id)
);

-- What happened ------------------------------------------------------------------
CREATE TABLE events (
  id INTEGER PRIMARY KEY,
  story_id INTEGER REFERENCES stories(id),
  actor TEXT,                    -- entity id or words
  action TEXT NOT NULL,
  target TEXT,
  place TEXT,
  day TEXT,
  numbers TEXT,                  -- JSON list of {what, value, unit}
  confidence REAL,
  method_version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE claims (
  id INTEGER PRIMARY KEY,
  event_id INTEGER REFERENCES events(id),
  story_id INTEGER REFERENCES stories(id),
  what TEXT NOT NULL,
  value REAL,
  unit TEXT,
  claimed_by TEXT,               -- outlet id or a named speaker
  first_said TEXT,
  article_id INTEGER REFERENCES articles(id),
  status TEXT NOT NULL DEFAULT 'unconfirmed',  -- unconfirmed, confirmed, revised, denied
  settled_by TEXT
);

-- How it changes -----------------------------------------------------------------
CREATE TABLE snapshots (
  storyline_id INTEGER NOT NULL REFERENCES storylines(id),
  day TEXT NOT NULL,
  size REAL,
  lanes TEXT,                    -- JSON: perspective lane -> {articles, tone, says}
  escalation REAL,
  new_events INTEGER,
  summary TEXT,
  PRIMARY KEY (storyline_id, day)
);
CREATE TABLE scores (
  story_id INTEGER NOT NULL REFERENCES stories(id),
  at TEXT NOT NULL,
  total REAL NOT NULL,
  parts TEXT NOT NULL,           -- JSON: part -> points, with reasons
  provisional INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (story_id, at)
);

-- What comes next ----------------------------------------------------------------
CREATE TABLE upcoming (
  id INTEGER PRIMARY KEY,
  storyline_id INTEGER REFERENCES storylines(id),
  story_id INTEGER REFERENCES stories(id),
  day TEXT NOT NULL,
  what TEXT NOT NULL,
  article_id INTEGER REFERENCES articles(id),
  sent INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE forecasts (
  id INTEGER PRIMARY KEY,
  storyline_id INTEGER NOT NULL REFERENCES storylines(id),
  made_at TEXT NOT NULL,
  horizon_days INTEGER NOT NULL,
  kind TEXT NOT NULL,            -- escalate, calm, end
  chance REAL NOT NULL,
  method TEXT NOT NULL,
  outcome INTEGER,
  scored_at TEXT
);

-- Ties and learning --------------------------------------------------------------
CREATE TABLE links (
  owner_kind TEXT NOT NULL,      -- story, storyline
  owner_id INTEGER NOT NULL,
  target_kind TEXT NOT NULL,     -- country, figure, war, project, event
  target_id TEXT NOT NULL,       -- worldmodel's own id
  why TEXT,
  strength REAL,
  PRIMARY KEY (owner_kind, owner_id, target_kind, target_id)
);
CREATE TABLE fixes (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,            -- merge, split, country, not_news, ownership ...
  target_kind TEXT NOT NULL,
  target_id TEXT NOT NULL,
  before TEXT,
  after TEXT,
  made_at TEXT NOT NULL
);
CREATE TABLE testset (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,            -- wiki_current_events, fix, sample
  day TEXT,
  input TEXT NOT NULL,
  expected TEXT,
  from_fix INTEGER REFERENCES fixes(id),
  key TEXT UNIQUE
);

-- Running ------------------------------------------------------------------------
CREATE TABLE queue (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,            -- translate, embed, extract, summary
  target TEXT NOT NULL,
  priority INTEGER NOT NULL DEFAULT 5,
  prompt_version INTEGER NOT NULL DEFAULT 1,
  state TEXT NOT NULL DEFAULT 'waiting',  -- waiting, done, failed
  added_at TEXT NOT NULL,
  done_at TEXT,
  cache_key TEXT,
  UNIQUE (kind, target, prompt_version)
);
CREATE TABLE runs (
  id INTEGER PRIMARY KEY,
  step TEXT NOT NULL,
  method_version INTEGER NOT NULL DEFAULT 1,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  done INTEGER DEFAULT 0,
  error TEXT
);
CREATE TABLE reports (
  week TEXT PRIMARY KEY,         -- 2026-W51
  made_at TEXT NOT NULL,
  body TEXT NOT NULL             -- JSON
);
"""

SCHEMA_V2 = """
ALTER TABLE articles ADD COLUMN cleaned_at TEXT;   -- when the fast path finished it
CREATE TABLE pipeline_log (
  at TEXT NOT NULL,              -- hour the counts were taken
  stage TEXT NOT NULL,
  done INTEGER NOT NULL,
  waiting INTEGER NOT NULL,
  oldest_wait_min REAL,          -- minutes the oldest waiting item has waited
  PRIMARY KEY (at, stage)
);
"""

SCHEMA_V3 = """
CREATE TABLE gdelt_daily (       -- GDELT events per country, day and class (see gdelt.py)
  day TEXT NOT NULL,
  country TEXT NOT NULL,         -- CAMEO actor country (ISO3 for countries)
  quad INTEGER NOT NULL,         -- 1 talk-cooperation, 2 help-deals, 3 talk-conflict, 4 force-conflict
  events INTEGER NOT NULL,
  articles INTEGER NOT NULL,
  goldstein REAL,                -- sum of the Goldstein scale
  tone REAL,                     -- article-weighted average tone
  protest INTEGER NOT NULL DEFAULT 0,
  violent INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (day, country, quad)
) WITHOUT ROWID;
CREATE INDEX gdelt_daily_country ON gdelt_daily(country, day);
CREATE TABLE gdelt_days (        -- which daily files are loaded
  day TEXT PRIMARY KEY,
  status TEXT NOT NULL,          -- done, none (no file at the source)
  rows INTEGER,
  fetched_at TEXT,
  source TEXT
);
"""

SCHEMA_V4 = """
ALTER TABLE storylines ADD COLUMN key TEXT;      -- pilots and other hand-made storylines: their key in data/storylines.toml
CREATE UNIQUE INDEX storylines_key ON storylines(key);
CREATE INDEX stories_status ON stories(status, last_seen);
CREATE INDEX storyline_stories_story ON storyline_stories(story_id);
CREATE TABLE wiki_matches (       -- how each Wikipedia Current events item was found among our stories (see group.py)
  key TEXT PRIMARY KEY,           -- testset key
  day TEXT NOT NULL,
  story_id INTEGER,               -- closest story, if any was near enough to compare
  sim REAL,                       -- how close (0-1)
  rank INTEGER,                   -- that story's place by outlets among the stories of that day
  checked_at TEXT NOT NULL
);
"""

SCHEMA_V5 = """
CREATE TABLE attention (          -- readings of how much people look at or share something (extra data, not in the score)
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,             -- article, storyline
  target TEXT NOT NULL,           -- article id or storyline id
  source TEXT NOT NULL,           -- telegram, wikipedia, hn, bluesky
  metric TEXT NOT NULL,           -- views, reactions, points, comments, posts, likes, reposts, or views:<lang>:<page>
  value REAL NOT NULL,
  at TEXT NOT NULL                -- when read (or the day, for daily counts)
);
CREATE INDEX attention_target ON attention(kind, target, source, metric, at);
CREATE INDEX attention_at ON attention(source, at);
CREATE TABLE wiki_top (           -- each day's most-read Wikipedia pages per language, matched to our stories
  day TEXT NOT NULL,
  lang TEXT NOT NULL,
  rank INTEGER NOT NULL,
  page TEXT NOT NULL,
  views INTEGER NOT NULL,
  story_id INTEGER,
  sim REAL,
  PRIMARY KEY (day, lang, page)
);
CREATE TABLE most_read (          -- outlets' own most-read / most-shared lists
  day TEXT NOT NULL,
  outlet TEXT NOT NULL,           -- nyt, guardian
  list TEXT NOT NULL,             -- viewed, shared, emailed
  rank INTEGER NOT NULL,
  url TEXT NOT NULL,
  url_key TEXT,
  title TEXT,
  article_id INTEGER,
  seen_at TEXT NOT NULL,
  PRIMARY KEY (day, outlet, list, url)
);
"""

# v6: importance score and who covers each story (see score.py)
SCHEMA_V6 = """
ALTER TABLE stories ADD COLUMN score REAL;
ALTER TABLE stories ADD COLUMN score_at TEXT;
ALTER TABLE stories ADD COLUMN sides TEXT;      -- JSON: outlets by left/centre/right and by establishment
CREATE INDEX IF NOT EXISTS stories_score ON stories(score);
CREATE INDEX IF NOT EXISTS article_slants_article ON article_slants(article_id);
"""

# v7: speed. Copies of an article (search counted them by reading every article), articles by feed
# (the map counted per outlet), feeds by outlet; ANALYZE so SQLite picks good plans.
SCHEMA_V7 = """
CREATE INDEX IF NOT EXISTS articles_wire_of ON articles(wire_of) WHERE wire_of IS NOT NULL;
CREATE INDEX IF NOT EXISTS articles_source_seen ON articles(source_id, seen_at);
CREATE INDEX IF NOT EXISTS sources_outlet ON sources(outlet_id);
CREATE INDEX IF NOT EXISTS articles_language_seen ON articles(language, seen_at);
ANALYZE;
"""

# v8: events and claims pulled from stories (see events.py)
SCHEMA_V8 = """
ALTER TABLE stories ADD COLUMN events_at TEXT;          -- when events and claims were last pulled from it
ALTER TABLE stories ADD COLUMN events_articles INTEGER; -- its article count at that time
ALTER TABLE events ADD COLUMN kind TEXT;                -- attack, fighting, protest, election, vote, decision, agreement, talks, statement, sanction, disaster, accident, crime, court, economy, other
ALTER TABLE events ADD COLUMN summary TEXT;             -- one line in English
ALTER TABLE events ADD COLUMN countries TEXT;           -- ISO3 list
ALTER TABLE events ADD COLUMN articles TEXT;            -- JSON list of article ids that report it
ALTER TABLE events ADD COLUMN made_by TEXT;             -- model and prompt version
ALTER TABLE events ADD COLUMN made_at TEXT;
ALTER TABLE claims ADD COLUMN kind TEXT;                -- number, blame, fact, denial, forecast
ALTER TABLE claims ADD COLUMN topic TEXT;               -- what is being claimed about; versions of one topic are compared
ALTER TABLE claims ADD COLUMN articles TEXT;            -- JSON list of article ids that carry this version
ALTER TABLE claims ADD COLUMN outlets TEXT;             -- JSON list of outlet ids that carry it
ALTER TABLE claims ADD COLUMN made_by TEXT;
CREATE INDEX IF NOT EXISTS events_story ON events(story_id);
CREATE INDEX IF NOT EXISTS events_day ON events(day);
CREATE INDEX IF NOT EXISTS claims_story ON claims(story_id);
"""

# v9: a note on a run that finished but had trouble (model replies cut off and retried, ...)
SCHEMA_V9 = """
ALTER TABLE runs ADD COLUMN note TEXT;
"""

# v10: companies and sectors from other apps' name files, which stories are about them, story start, market-moving
SCHEMA_V10 = """
ALTER TABLE entities ADD COLUMN tickers TEXT;           -- JSON list of stock tickers (companies)
ALTER TABLE entities ADD COLUMN source TEXT;            -- 'built in' or the in/ file it came from
ALTER TABLE stories ADD COLUMN started_at TEXT;         -- earliest article time (published, else seen)
ALTER TABLE stories ADD COLUMN market_moving INTEGER;   -- 1 = markets theme, or economy news about a company or sector
CREATE TABLE story_entities (
  story_id INTEGER NOT NULL REFERENCES stories(id),
  entity_id TEXT NOT NULL REFERENCES entities(id),
  articles INTEGER NOT NULL,     -- how many of its articles name it
  PRIMARY KEY (story_id, entity_id)
);
CREATE INDEX story_entities_entity ON story_entities(entity_id);
CREATE INDEX IF NOT EXISTS entities_kind ON entities(kind);
"""

SCHEMA_V11 = """
ALTER TABLE forecasts ADD COLUMN detail TEXT;           -- JSON: countries, cell, share, base rate, cases, as_of day
CREATE INDEX IF NOT EXISTS forecasts_line ON forecasts(storyline_id, made_at);
"""

SCHEMA_V12 = """
ALTER TABLE articles ADD COLUMN slimmed_at TEXT;        -- when trimming looked at it (old articles; see trim.py)
CREATE INDEX IF NOT EXISTS articles_slim ON articles(slimmed_at, seen_at);
CREATE TABLE snapshot_days (    -- days whose storyline snapshots are written
  day TEXT PRIMARY KEY,
  storylines INTEGER NOT NULL,
  made_at TEXT NOT NULL
);
"""

SCHEMA_V13 = """
ALTER TABLE outlets ADD COLUMN family TEXT;            -- owner family: outlets with one owner count once (see sources.family_of)
CREATE INDEX IF NOT EXISTS outlets_family ON outlets(family);
ALTER TABLE fetches ADD COLUMN capped INTEGER;         -- new items left out by the daily cap
"""

SCHEMA_V14 = """
ALTER TABLE entities ADD COLUMN rules TEXT;             -- JSON: context, exclude, related, yahoo, country (market topics)
ALTER TABLE story_entities ADD COLUMN via TEXT;         -- set when the story belongs here through a related id (bank:RBNZ)
ALTER TABLE story_entities ADD COLUMN direction TEXT;   -- up / down: what its headlines say the entity did (a hint)
ALTER TABLE stories ADD COLUMN market_wrap INTEGER;     -- 1 = a daily market close report
"""

# v15: company news for MarketMonitor (see company.py); kept for years, so no foreign key to stories
SCHEMA_V15 = """
CREATE TABLE company_news (
  id INTEGER PRIMARY KEY,
  story_id INTEGER,              -- NULL for a moment while stories are made again (relinked by anchor_article)
  entity_id TEXT NOT NULL,       -- company:SYMBOL (kept when the company leaves the names file)
  role TEXT NOT NULL,            -- subject (main subject) or mention (passing)
  why TEXT,                      -- headline, text (named 2+ times in a quarter of its articles) or passing
  type TEXT,                     -- takeover, profit_warning, ... other (see company.TYPES)
  tone TEXT,                     -- positive, negative, neutral: for this company
  confidence REAL,               -- 0-1
  by TEXT,                       -- keywords, or ollama:<model>:company-v<n>
  title TEXT,                    -- the story's title, start and first article, kept with the tags
  started_at TEXT,
  anchor_article INTEGER,
  articles INTEGER,              -- the story's article count when last looked at
  model_articles INTEGER,        -- and when the model last read it
  method TEXT,                   -- company.METHOD and a hash of the company names
  made_at TEXT,
  UNIQUE (story_id, entity_id)
);
CREATE INDEX company_news_entity ON company_news(entity_id, started_at);
CREATE INDEX company_news_started ON company_news(started_at);
"""

# v16: more article coding read by the model in the slant call (see slant.py): good/bad news, kind of piece,
# confirmed or claimed, sensational headline
SCHEMA_V16 = """
ALTER TABLE article_slants ADD COLUMN tone REAL;         -- -3 very bad news .. +3 very good news; NULL when not rated
ALTER TABLE article_slants ADD COLUMN piece TEXT;        -- report, analysis, opinion, interview, explainer, live, press_release, other
ALTER TABLE article_slants ADD COLUMN certainty TEXT;    -- confirmed, claimed, unverified (what the piece's main point rests on)
ALTER TABLE article_slants ADD COLUMN sensational INTEGER;  -- 0 plain .. 3 the headline oversells the story
"""

# v17: score history keeps only the hours a story's score changed (it had a row per story per hour, most of the database)
SCHEMA_V17 = """
DELETE FROM scores WHERE rowid IN (
  SELECT rid FROM (SELECT rowid rid, total, LAG(total) OVER w prev, LEAD(at) OVER w next FROM scores
                   WINDOW w AS (PARTITION BY story_id ORDER BY at))
  WHERE total=prev AND next IS NOT NULL);
"""

# v18: early signs before big stories broke, and which kinds of source come first (see signs.py)
SCHEMA_V18 = """
CREATE TABLE big_stories (
  story_id INTEGER PRIMARY KEY,  -- no foreign key: stories made again are found again under their new ids
  broke_at TEXT NOT NULL,        -- when it broke: the 10th outlet within 24 hours, or a storyline turning-point day
  why TEXT NOT NULL,             -- outlets, turning
  outlets_24h INTEGER,
  storyline_id INTEGER,
  countries TEXT,
  checked_at TEXT,               -- when the look-back ran
  signs INTEGER NOT NULL DEFAULT 0,
  first_sign_at TEXT,
  method INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX big_stories_broke ON big_stories(broke_at);
CREATE TABLE early_signs (
  story_id INTEGER NOT NULL,
  ref TEXT NOT NULL,             -- a:<article id>, g:<country>:<day> (GDELT), w:<page>:<day> (Wikipedia)
  kind TEXT NOT NULL,            -- telegram, local, state, outlet, gdelt, wikipedia
  at TEXT NOT NULL,
  lead_hours REAL NOT NULL,      -- how long before the story broke
  what TEXT NOT NULL,            -- English headline, or what jumped
  article_id INTEGER,
  outlet TEXT,
  sim REAL,                      -- closeness in meaning to the story (0-1)
  shared TEXT,                   -- names it shares with the story
  PRIMARY KEY (story_id, ref)
);
CREATE TABLE sign_sources (      -- per kind of source: how often and how early it gives signs, and its false alarms
  kind TEXT PRIMARY KEY,
  stories INTEGER, signalled INTEGER, median_days REAL, jumps INTEGER, false_alarms INTEGER, made_at TEXT
);
"""

# v19: what is coming up (dates, deadlines, threats, predictions pulled in the events call), whether it happened, and alerts
SCHEMA_V19 = """
ALTER TABLE upcoming ADD COLUMN kind TEXT;          -- scheduled, deadline, expiry, threat, prediction
ALTER TABLE upcoming ADD COLUMN approx INTEGER NOT NULL DEFAULT 0;  -- 1: worked out from "within N days"
ALTER TABLE upcoming ADD COLUMN by_who TEXT;        -- who says it will happen
ALTER TABLE upcoming ADD COLUMN articles TEXT;      -- JSON list of article ids that say it
ALTER TABLE upcoming ADD COLUMN outlets TEXT;       -- JSON list of outlet ids that say it
ALTER TABLE upcoming ADD COLUMN made_by TEXT;
ALTER TABLE upcoming ADD COLUMN made_at TEXT;
ALTER TABLE upcoming ADD COLUMN status TEXT NOT NULL DEFAULT 'open';  -- open, happened, did_not_happen, postponed, unclear, no_news
ALTER TABLE upcoming ADD COLUMN outcome TEXT;       -- one line: what the news says after the date
ALTER TABLE upcoming ADD COLUMN outcome_articles TEXT;
ALTER TABLE upcoming ADD COLUMN checked_by TEXT;
ALTER TABLE upcoming ADD COLUMN checked_at TEXT;
CREATE INDEX IF NOT EXISTS upcoming_day ON upcoming(day);
CREATE INDEX IF NOT EXISTS upcoming_story ON upcoming(story_id);
CREATE TABLE alerts (
  id INTEGER PRIMARY KEY,
  storyline_id INTEGER NOT NULL,
  kind TEXT NOT NULL,            -- jump, worse, due
  day TEXT NOT NULL,             -- one alert of a kind per storyline per day
  what TEXT NOT NULL,
  at TEXT NOT NULL,
  ref INTEGER,                   -- the upcoming item, for 'due'
  UNIQUE (storyline_id, kind, day)
);
CREATE INDEX alerts_at ON alerts(at);
"""

# v20: people, organisations (and later places and named things) learned from the news (learn.py)
SCHEMA_V20 = """
CREATE TABLE names_seen (
  norm TEXT NOT NULL,            -- the name folded: lower case, no "the", one space
  story_id INTEGER NOT NULL,     -- no foreign key: kept when a story is made again
  name TEXT NOT NULL,            -- as written
  role TEXT,                     -- the title in front or after it: "defence minister"
  how TEXT NOT NULL,             -- actor, target, said, ahead
  at TEXT NOT NULL,              -- the story's first_seen
  PRIMARY KEY (norm, story_id)
);
CREATE INDEX names_seen_at ON names_seen(at);
CREATE TABLE name_lookups (
  norm TEXT PRIMARY KEY,
  looked_at TEXT NOT NULL,
  result TEXT NOT NULL           -- matched:<entity id>, none, rejected (never again), fixed:<entity id>
);
CREATE TABLE profiles (
  entity_id TEXT PRIMARY KEY,    -- person:Q123, org:Q456; person:n-jane-doe when not on Wikidata
  kind TEXT NOT NULL,            -- person, org, place, thing
  name TEXT NOT NULL,
  norms TEXT NOT NULL,           -- JSON list of the folded names that point here
  wikidata TEXT,
  description TEXT,              -- Wikidata's short English description
  born TEXT,
  countries TEXT,                -- comma ISO3 (citizenship or country)
  positions TEXT,                -- JSON [{what, start, end}]
  party TEXT,
  employer TEXT,
  wiki_url TEXT,
  lat REAL,
  lon REAL,
  status TEXT NOT NULL,          -- matched, unmatched, fixed
  first_seen TEXT,
  checked_at TEXT
);
"""

# v21: what people search for in each country (trending.py), web searches for what our outlets miss (websearch.py),
# and phone messages sent (push.py)
SCHEMA_V21 = """
CREATE TABLE trends (            -- one row for each spell an item spent on a list
  id INTEGER PRIMARY KEY,
  place TEXT NOT NULL,           -- ISO3
  list TEXT NOT NULL,            -- google, weibo, baidu, zhihu, douyin, toutiao, thepaper
  term TEXT NOT NULL,
  en TEXT,                       -- in English, from the local model; NULL = it has not read it yet
  about TEXT,                    -- the first news headline beside it, in English
  traffic INTEGER,               -- about how many searches (Google), the most seen
  url TEXT,
  links TEXT,                    -- JSON [{title, url, source}]: news Google ties to it
  first_at TEXT NOT NULL,
  last_at TEXT NOT NULL,
  on_now INTEGER NOT NULL DEFAULT 1,
  rank INTEGER NOT NULL,
  best_rank INTEGER NOT NULL,
  path TEXT NOT NULL,            -- JSON [[time, place on the list]], a pair for each change
  kind TEXT,                     -- news, sport, show, daily (weather, jobs, shopping), from the model; NULL = not read yet
  fun INTEGER NOT NULL DEFAULT 0,    -- 1 = sport or show business (by its words until the model has read it)
  story_id INTEGER,              -- no foreign key: stories are made again and merged
  how TEXT,                      -- link (Google's news link is an article of ours), meaning; NULL = not tried yet
  sim REAL
);
CREATE INDEX trends_list ON trends(place, list, last_at);
CREATE INDEX trends_last ON trends(last_at);
CREATE INDEX trends_first ON trends(first_at);
CREATE INDEX trends_story ON trends(story_id);
CREATE TABLE trend_lists (       -- how each list's last reading went
  place TEXT NOT NULL,
  list TEXT NOT NULL,
  tried_at TEXT NOT NULL,
  ok_at TEXT,
  items INTEGER,
  error TEXT,
  refused_at TEXT,
  PRIMARY KEY (place, list)
);
CREATE TABLE web_searches (      -- every Brave search made: the daily and monthly caps count these
  id INTEGER PRIMARY KEY,
  at TEXT NOT NULL,
  day TEXT NOT NULL,             -- PC date
  kind TEXT NOT NULL,            -- storyline, trend, story
  target TEXT NOT NULL,
  query TEXT NOT NULL,
  status INTEGER,                -- HTTP status; NULL = no answer
  results INTEGER,
  new INTEGER                    -- links from outside our outlets not seen before
);
CREATE INDEX web_searches_day ON web_searches(day);
CREATE TABLE web_finds (
  id INTEGER PRIMARY KEY,
  url TEXT NOT NULL,
  url_key TEXT NOT NULL UNIQUE,
  site TEXT NOT NULL,
  title TEXT NOT NULL,
  published_at TEXT,
  found_at TEXT NOT NULL,
  search_id INTEGER NOT NULL REFERENCES web_searches(id),
  kind TEXT NOT NULL,
  target TEXT NOT NULL
);
CREATE INDEX web_finds_target ON web_finds(kind, target);
CREATE INDEX web_finds_site ON web_finds(site);
CREATE TABLE pushes (            -- phone messages
  id INTEGER PRIMARY KEY,
  at TEXT NOT NULL,
  day TEXT NOT NULL,             -- PC date
  kind TEXT NOT NULL,            -- big (a very big story), jump (a watched storyline far above its usual day)
  story_id INTEGER,
  storyline_id INTEGER,
  title TEXT NOT NULL,
  why TEXT NOT NULL,
  ok INTEGER NOT NULL,           -- 1 = ntfy took it
  error TEXT
);
CREATE INDEX pushes_at ON pushes(at);
"""

SCHEMA_V22 = """
ALTER TABLE fetches ADD COLUMN elsewhere INTEGER;      -- items left out because their link leads to another site (feedcheck.py)
ALTER TABLE fetches ADD COLUMN elsewhere_sites TEXT;   -- JSON: those sites and how many links each had
"""

SCHEMA_V23 = """
DELETE FROM trend_lists WHERE place='CHN';             -- a refusal by newsnow says nothing about the archives read instead
UPDATE trends SET en=NULL WHERE en=term AND kind IS NOT NULL AND last_at>=strftime('%Y-%m-%dT%H:%M:%S', 'now', '-2 days')
  AND (place NOT IN ('NZL','AUS','USA','GBR','CAN','IRL','ZAF','NGA','KEN','IND','PHL') OR term GLOB '*[^ -~]*');   -- left in their own language: asked again
"""

SCHEMA_V24 = """
CREATE TABLE editions (          -- news for the Reader (editions.py): every edition made, and every one held back, with why
  id INTEGER PRIMARY KEY,
  at TEXT NOT NULL,
  day TEXT NOT NULL,             -- PC date
  kind TEXT NOT NULL,            -- morning, midday, evening; big, surge, home, jump, for_you
  slot TEXT,                     -- a regular edition's day and time ("2026-12-30 07:00"), so it is decided once
  reason TEXT NOT NULL,          -- at most 60 characters, shown after the time
  story_id INTEGER,              -- the story behind it (a number that changes when the stories are made again)
  story_key INTEGER,             -- that story's first article, which does not
  storyline_id INTEGER,
  mode TEXT NOT NULL,            -- trial or on
  made INTEGER NOT NULL,         -- 1 = made; 0 = held back
  held TEXT,                     -- why it was held back
  top_keys TEXT,                 -- JSON: first articles of the top 10 then, for the next regular edition's test
  page TEXT                      -- JSON: the whole page, kept for the newest edition only
);
CREATE INDEX editions_at ON editions(at);
CREATE INDEX editions_made ON editions(mode, made, id);
"""

# headlines a feed sent garbled ("Iranâ€™s"), stored before collect.plain put them right; mend() is newsdesk/mend.py
SCHEMA_V25 = "".join(
    f"UPDATE {t} SET {c}=mend({c}) WHERE (instr({c}, 'â') OR instr({c}, 'Ã') OR instr({c}, 'Â')) AND mend({c})<>{c};\n"
    for t, c in (("articles", "headline"), ("articles", "lead"), ("translations", "text"), ("stories", "title"), ("storylines", "title")))


MIGRATIONS: list[str] = [SCHEMA_V1, SCHEMA_V2, SCHEMA_V3, SCHEMA_V4, SCHEMA_V5, SCHEMA_V6, SCHEMA_V7, SCHEMA_V8, SCHEMA_V9,
                         SCHEMA_V10, SCHEMA_V11, SCHEMA_V12, SCHEMA_V13, SCHEMA_V14,
                         SCHEMA_V15, SCHEMA_V16, SCHEMA_V17, SCHEMA_V18, SCHEMA_V19, SCHEMA_V20, SCHEMA_V21, SCHEMA_V22, SCHEMA_V23, SCHEMA_V24, SCHEMA_V25]


def db_path() -> Path:
    return config.path("news.sqlite")


def connect(path: Path | None = None, readonly: bool = False) -> sqlite3.Connection:
    p = path or db_path()
    if readonly:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=10, check_same_thread=False)
    else:
        con = sqlite3.connect(p, timeout=30, check_same_thread=False)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.row_factory = sqlite3.Row
    return con


def version(con: sqlite3.Connection) -> int:
    return con.execute("PRAGMA user_version").fetchone()[0]


def migrate(con: sqlite3.Connection) -> int:
    """Bring the database up to the newest schema; returns the version it is at."""
    v = version(con)
    con.create_function("mend", 1, mend, deterministic=True)
    for i, sql in enumerate(MIGRATIONS[v:], start=v + 1):
        with con:
            con.executescript(sql)
            con.execute(f"PRAGMA user_version={i}")
    if 0 < v < 17 <= version(con):   # v17 dropped most of the score history rows: give the space back once
        try:
            con.execute("VACUUM")
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError:  # in use elsewhere: the space is reused as the database grows instead
            pass
    return version(con)


@contextmanager
def opened(path: Path | None = None, readonly: bool = False):
    con = connect(path, readonly=readonly)
    try:
        yield con
    finally:
        con.close()


def counts(con: sqlite3.Connection) -> dict[str, int]:
    names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND sql NOT LIKE "
                                       "'CREATE VIRTUAL%' AND name NOT LIKE 'articles_fts%' ORDER BY name")]
    return {n: con.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0] for n in names}
