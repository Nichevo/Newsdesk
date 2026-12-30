"""Where Newsdesk keeps its data, and its settings.

Data lives under NEWSDESK_HOME (setup.bat sets it to this folder's var\\), else ./var:

    news.sqlite      the database (one writer: the worker)
    settings.json    your changes to the settings below (only the ones you changed)
    out/             the summary package worldmodel reads
    in/              what worldmodel sends: names to look for, figure moves
    raw/             what each source sent, by source and day (deleted after raw_keep_days)
    state/           worker heartbeat and pause flag
    (a weekly copy goes to a NAS when one is set: see backup.py)
"""

from __future__ import annotations

import json
import os
from pathlib import Path

API_PORT = 8020

DEFAULTS: dict = {
    "collect_every_minutes": 5,      # how often the collector looks for due sources (each has its own timetable)
    "summary_every_minutes": 60,     # how often the summary package is written for worldmodel
    "worldmodel_url": "http://127.0.0.1:8000",  # where worldmodel's API answers (for the names list)
    "wait_for_idle": True,           # heavy steps wait until the PC is idle or quiet hours
    "quiet_hours_from": 1,           # quiet hours, local time (heavy steps may run then)
    "quiet_hours_to": 6,
    "fast_every_minutes": 5,         # fast path: clean new articles, find copies, tag countries
    "raw_keep_days": 90,             # raw copies of what sources sent; older days are deleted
    "collect_max_age_days": 14,      # feed items dated older than this are not taken in or grouped (some feeds resend old pieces); 0 = take all
    "outlet_daily_cap": 400,         # most new articles taken from one outlet a day (UTC), spread over the day; 0 = no cap
    "state_family_daily_cap": 250,   # most a day from one state- or party-run owner (TASS, RIA and RT together count as one); 0 = no cap
    "keep_full_score": 60,           # stories at or above this interest score keep full article text, never slimmed
    "full_text_per_day": 1000,       # most full pages fetched a day (still one page per site per gap, robots.txt obeyed)
    "full_text_gap_seconds": 20,     # wait between two pages from the same site
    "telegram_on": True,             # read public Telegram channels (fast war updates)
    "wikipedia_on": True,            # read Wikipedia Current events (used to measure what we miss)
    "gdelt_on": True,                # load GDELT daily history (counts per country) in quiet hours / idle time
    "gdelt_from": "2015-01-01",      # how far back the GDELT history goes
    "gdelt_days_per_run": 8,         # daily files fetched per run (about 5-20 MB each, counts kept, file dropped)
    "gdelt_gap_seconds": 5,          # wait between two files
    "translate_on": True,            # put headlines and leads into English with the local model (when idle / quiet hours)
    "translate_model": "",           # Ollama model to use; empty = first installed of a preferred list
    "translate_per_run": 400,        # articles per run (three quarters newest first, a quarter oldest waiting)
    "translate_batch": 10,           # articles per request to the model
    "translate_think": False,        # let a thinking model think first: False (fast; thinking cut off 1 in 3 replies at the token limit), True, or "model" for its own default
    "ollama_url": "http://127.0.0.1:11434",
    "group_on": True,                # group articles into stories and stories into storylines (trial: not used by the summary yet)
    "embed_model": "",               # Ollama embedding model; empty = first installed of a preferred list (bge-m3, nomic-embed-text ...)
    "embed_per_run": 2000,           # articles turned into vectors per run
    "group_wait_hours": 36,          # non-English articles wait this long for their English version before grouping on the original
    "group_join": None,              # how close (0-1) an article must be to a story's centre to join it (None = the model's own, see group.LIMITS)
    "group_member_join": None,       # ... and how close to at least one article already in it (stops topic/country lumps)
    "group_country_bonus": 0.0,      # added when the article and story name the same country
    "group_country_penalty": 0.08,   # taken off when they name only different countries
    "group_window_days": 3,          # an article only joins stories seen within this many days of it
    "group_close_days": 4,           # stories with nothing new for this many days are closed
    "group_merge": None,             # two stories this close are merged (None = the model's own)
    "storyline_join": 0.75,          # how close a story must be to a storyline to join it
    "storyline_seed_join": 0.62,     # how close a story must be to a pilot's description to join it
    "storyline_merge": 0.835,        # two storylines this close (and sharing a country) become one
    "group_merge_same_country": 0.05,  # two stories about the same country merge this much more easily
    "storyline_new_outlets": 4,      # a story covered by this many outlets that fits no storyline starts a new one
    "score_on": True,                # importance score 0-100 for stories (see score.py)
    "desk_pictures": True,           # Desk top stories show a picture from an article's feed (loaded from the outlet's site)
    "score_days": 4,                 # stories seen within this many days are scored again each run
    "wiki_match": 0.70,              # a Wikipedia Current events item counts as found when a story is this close
    "vector_keep_days": 90,
    "attention_on": True,            # extra data on how much people read and share (Telegram views, Wikipedia, most-read lists, HN, Bluesky); never in the score
    "attention_wiki_langs": ["en", "es", "fr", "de", "ru", "ar", "zh", "ja", "pt", "hi", "fa", "tr"],
    "attention_wiki_top": 200,       # most-read pages kept per language a day
    "attention_wiki_match": 0.62,    # how close a page title must be to a story to link them
    "attention_social_min_outlets": 5,   # only stories this many outlets covered are looked up on Hacker News and Bluesky
    "attention_social_per_run": 60,  # most links looked up per run (polite)
    "slant_on": True,                # rate articles left-right and for/against the establishment with the local model (idle / quiet hours)
    "slant_model": "",               # Ollama model; empty = the translation model, else the first of the preferred list
    "slant_per_run": 1000,           # articles per run (stories several outlets covered first, newest first)
    "slant_batch": 16,               # articles per request to the model (40 made the model skip the numbers)
    "slant_think": False,            # thinking before rating: False (faster; scores matched within 1 point in a test), "model" or True
    "slant_min_articles": 10,        # rated articles an outlet needs (last 90 days) before it gets an average
    "events_on": True,               # pull events (who did what, where, when, numbers) and claims from stories with the local model (idle / quiet hours)
    "events_model": "",              # Ollama model; empty = the translation model, else the first of the preferred list
    "events_per_run": 30,            # stories per run, most important first
    "events_min_outlets": 2,         # only stories at least this many outlets carry
    "events_articles": 14,           # articles read per story, spread across outlets, sides and languages
    "events_again_growth": 0.5,      # read a story again once it has grown by this share of articles
    "events_think": False,           # thinking before pulling out events: False (about 4 s a story, same main facts), "model" or True (about 20 s)
    "upcoming_check_on": True,       # a day after something was due, the local model reads the newer headlines: did it happen?
    "upcoming_checks_per_run": 20,
    "alerts_on": True,               # alerts for watched and pilot storylines: jumps, turning much worse, items due in 48 h
    "full_translate_on": True,       # translate kept full texts in other languages paragraph by paragraph in idle time
    "wikidata_names_on": True,       # once a month: names in other languages for the most-named people and organisations
    "model_keep_alive": "20m",       # how long Ollama keeps the chat model loaded after a call (steps run every 10 minutes)
    "report_on": True,               # write up each week (Monday to Monday, PC time) once it is over; kept as made
    "report_ai": True,               # add a short write-up of the week from the local model (marked AI (local))
    "report_model": "",              # Ollama model for it; empty = the events model, else the translation model
    "report_think": False,           # thinking before writing it up: "model", True or False
    "forecast_on": True,             # chances that storylines escalate, calm or end in 30 and 90 days (GDELT, back-tested weekly)
    "snapshots_on": True,            # write each storyline's day (size, lanes, events, GDELT force share) once the day is over; kept for good
    "learn_on": True,                # learn people and organisations from the news and match them on Wikidata (weekly, batched)
    "learn_kinds": ["person", "org", "place", "thing"],   # place: towns, regions, sites; thing: laws, treaties, operations, storms, weapons
    "learn_lookup_days": 7,
    "highlights_on": True,           # "Worth a look": the best finds of the analysis pages on the Desk, in the weekly report and in summary.json
    "highlights_kinds": ["signs", "blind", "campaign", "link", "under", "first", "newface", "searched"],   # which kinds to show
    "highlights_home": "NZL",        # whose media the blind spots are about (ISO3)
    "trending_on": True,             # what people search for in each country (Google Trends) and China's hot lists; never in the score
    "trending_countries": ["NZL", "AUS", "USA", "GBR", "CAN", "IRL", "IND", "JPN", "KOR", "DEU", "FRA", "ITA", "ESP", "BRA", "MEX",
                           "ARG", "ZAF", "NGA", "KEN", "EGY", "TUR", "SAU", "IDN", "PHL", "UKR"],   # ISO3; the ones offered are in trending.PLACES
    "trending_china_on": True,       # Weibo and Zhihu, from open archives on GitHub that log them a few times a day
    "trending_china_url": "",        # your own newsnow copy (https://.../api/s): then also Baidu, Douyin, Toutiao and The Paper
    "trending_every_minutes": 120,   # how often each list is read (30 at the least)
    "trending_match": None,          # how close a search's headline must be to a story to link them (0-1; None = the tested values for the embedding model)
    "interests_on": True,            # work out likely interests from the pages you open here (kept on this PC, state/opened.jsonl); never in the score
    "interests_from_worldmodel": True,   # also learn from the countries you open in worldmodel (its history file)
    "worldmodel_user_folder": "",    # worldmodel's user folder; empty = var\\user of a worldmodel folder beside Newsdesk's
    "for_you_on_desk": True,         # the For you panel on the Desk
    "feed_link_check": True,         # leave out feed items whose link leads to a site that is not the outlet's (counted on the Sources page)
    "keys_on": True,                 # keyboard keys on Newsdesk's pages (press ? for the list)
    "api_lan": False,                # let other machines on the network read /api/v1 with NEWSDESK_API_TOKEN from .env (after a restart)
    "brave_on": False,               # web searches with Brave (BRAVE_API_KEY) for watched storylines and gaps in our coverage
    "brave_per_day": 15,             # most searches a day; the free credit (about 1,000 a month) is shared with worldmodel
    "brave_per_month": 450,
    "ntfy_on": False,                # phone messages through ntfy for very big stories only (turn on and test on the Phone alerts page)
    "ntfy_server": "https://ntfy.sh",
    "ntfy_level": "biggest",         # biggest, big: how big a story must be (see push.LEVELS)
    "ntfy_per_day": 3,               # most messages a day
    "ntfy_quiet_from": 22,           # no messages between these hours, PC time; a story still big in the morning is sent then
    "ntfy_quiet_to": 7,
    "news_now_mode": "trial",        # news for the Reader (System > Reader news): off; trial = decide and log only, GET /api/v1/now always says send: false; on
    "news_now_times": ["7:00", "12:30", "17:30"],   # regular editions, PC time; the first is always made, the others only when the news changed
    "news_now_changed": 3,           # a later regular edition needs this many of the top 10 stories to be new since the last edition
    "news_now_outlets": 25,          # an extra edition: a story reaching this many outlets within a day, or a running story surging to it in 6 hours
    "news_now_home_outlets": 3,      # an extra edition: a story under a day old carried by this many outlets of the home country (highlights_home)
    "news_now_match": 0.9,           # an extra edition for For you (only with news_now_for_you): a match this close, 10+ outlets
    "news_now_gap_minutes": 45,      # an extra waits this long after the edition before it
    "news_now_per_day": 8,           # most editions a day, the regular ones included
    "news_now_quiet_from": 22,       # no extra editions between these hours (PC time); the morning edition covers the night
    "news_now_quiet_to": 7,
    "news_now_for_you": True,        # send For you (with its reasons, which can name stories you opened) to the Reader (agreed 30 Dec 2026); off: For you stays on this PC
    "signs_on": True,                # find stories that broke (10+ outlets in 24 h) and look back 30 days for earlier signs (no model)
    "company_news_on": True,         # tag company stories for MarketMonitor (main subject or passing, type, good/bad); off = no company_news, and companies count by the old naming rule
    "company_model_on": True,        # the local model judges type and good/bad (idle / quiet hours); off = keywords only
    "company_model": "",             # Ollama model; empty = the events model, else the translation model
    "company_per_run": 40,           # stories per run, newest first
    "company_think": False,
    "trim_on": True,                 # slim articles older than trim_after_days: stories keep 50 samples (5 when small), the rest keep only headlines
    "trim_after_days": 90,
    "reader_think": False,
    "nas_backup_folder": "",         # a weekly copy of the database and settings on a network drive, such as \\server\Backups (a Newsdesk folder is made in it); blank: NAS_BACKUP_FOLDER in .env, else off
    "nas_backup_days": 7,            # a copy once this many days have passed since the last one that worked (idle time or quiet hours)
    "nas_backup_keep": 8,            # copies kept on the NAS; older newsdesk-backup-*.zip files there are removed
    "nas_backup_vectors": False,     # also copy vectors.sqlite (about as big as the database; off: made again from the articles after a restore)           # let a thinking model think before translating reader paragraphs (slower, slightly better wording)
}


def home() -> Path:
    p = Path(os.environ.get("NEWSDESK_HOME") or Path.cwd() / "var")
    p.mkdir(parents=True, exist_ok=True)
    return p


def path(*parts: str) -> Path:
    p = home().joinpath(*parts)
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def load_settings() -> dict:
    s = dict(DEFAULTS)
    try:
        mine = json.loads(path("settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        mine = {}
    if isinstance(mine, dict):
        s.update({k: v for k, v in mine.items() if k in DEFAULTS})
    return s


def save_setting(key: str, value) -> dict:
    if key not in DEFAULTS:
        raise KeyError(f"unknown setting {key!r}")
    p = path("settings.json")
    try:
        mine = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        mine = {}
    mine[key] = value
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(mine, indent=1), encoding="utf-8")
    tmp.replace(p)
    return load_settings()


def load_env() -> None:
    """Keys from .env beside the code (KEY=value lines); already-set variables win."""
    f = Path(__file__).resolve().parent.parent / ".env"
    try:
        lines = f.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() and v.strip():
            os.environ.setdefault(k.strip(), v.strip().strip('"'))
