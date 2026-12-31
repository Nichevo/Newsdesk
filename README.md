# Newsdesk

A separate app that collects news from free sources, groups headlines into stories and
storylines, ranks what matters with its reasons shown, and pushes a short summary to
[worldmodel](https://github.com/Nichevo/worldmodel), which presents it.

**Status: stage 2 (trial), grouping.** On top of stage 1 (collect and measure), articles are
grouped into stories and storylines; see *Grouping (trial)* below.

Stage 1: About 100 outlets in 16 languages (each labelled
independent, public broadcaster, state-controlled or party/government), public Telegram
channels for fast war updates, and Wikipedia Current events as the yardstick for what we
miss. New articles get wire-copy and country tags within minutes. Articles in stories above
an interest level keep their full text. The Desk shows how every source is doing. Each finished week
is written up on the Week page (Monday to Monday, PC time), with a short write-up from the local model.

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

## Grouping (trial)

- Each article gets a vector from a local embedding model in Ollama (first installed of
  bge-m3, snowflake-arctic-embed2, multilingual-e5, nomic-embed-text ...; setting
  `embed_model`). English text is used where there is some; other languages wait for their
  translation for up to 36 hours. A multilingual model is better: `ollama pull bge-m3`.
- Articles join the closest open story from the last 3 days, or start a new one. Stories
  with 2+ outlets join a storyline: one of the five pilots in `data/storylines.toml` (copy
  it to `var\storylines.toml` to edit) or one started by a story 4+ outlets covered.
- The Stories > Check page compares our stories with Wikipedia Current events (found, and
  found in our top 50 of the day) and lets you mark stories "one event" or "mixed".
- Vectors are kept in `var\vectors.sqlite` (article vectors for 90 days).
- `newsdesk-group --rebuild [--join 0.78]` makes all stories again from the kept vectors and
  prints the check numbers, to compare settings. Stories are not in the summary yet.

## Leaning (measured)

The local model rates each article -3..+3 for **lean** (left to right, by its own country's
conventions; empty when there is no political angle) and **establishment** (against the people in
power in the outlet's country, to repeating the official line), with the cues it used. Outlets get
a 90-day average with its spread (Leaning page, needs 10 rated articles). Fixes on an outlet page
(article or outlet) win over the model and are kept as test cases. Runs in idle time and overnight;
stories several outlets covered go first. Storyline pages show coverage by side over time.
Leaning > Prompt check keeps one fixed set of about 40 articles (picked by the worker once) and rates it
with every model and prompt version, so the page shows how much each new prompt moves the ratings against
the one before (same, one step off, further off, a different side, "no angle" on one side only). Scoring
some of them by hand is optional and adds a second table.

## Attention (extra data)

How much people read and share, kept apart from the score (it leans to online, mostly
English-speaking audiences): Telegram views and reactions (read each time a channel is
fetched), each day's most-read Wikipedia pages in 12 languages matched to our stories, daily
readers of each pilot storyline's Wikipedia pages, the NYT and Guardian most-read lists
(free keys in `.env`), and Hacker News and Bluesky shares of links in stories 5+ outlets
covered (Bluesky needs `BSKY_HANDLE` and an app password in `.env`). See the Attention page.

## What people search for

Every two hours the worker reads Google Trends' "trending now" for 25 countries, and two of China's hot lists: Weibo and Zhihu, from
open archives on GitHub ([weibo-trending-hot-search](https://github.com/justjavac/weibo-trending-hot-search) and
[zhihu-trending-top-search](https://github.com/justjavac/zhihu-trending-top-search), MIT licence) that log them a few times a day. Baidu,
Douyin, Toutiao and The Paper are read too when `trending_china_url` points to a [newsnow](https://github.com/ourongxing/newsnow) copy of
your own; the public one refuses programs. A site that says no is left alone for a day. Each item keeps its place on the list over time
and is matched to our stories by Google's news links, else by meaning. The local model sorts the items when the PC is idle: sport and show
business stay hidden unless asked for. Big searches with no story from two outlets show as "Searched, not covered" in Worth a
look. Pages: Explore > Trending searches, a Desk panel, and a line on story pages. Never part of the score.

## Your interests

Nothing to type in: likely interests are worked out from the pages opened in Newsdesk (`var\state\opened.jsonl`: time, kind and
number only), watched storylines, saved searches, the countries opened in worldmodel (its `var\user\history.jsonl`, read
only) and the names files of other apps. An opening counts half after 30 days, and what is in most news counts for little. They fill the For
you list on the Desk, each story with its reason; no score or other list changes. Analysis > Your interests shows them with Keep,
More, Not an interest and Forget all. It all stays on the PC.

## Web searches for what our outlets miss (off by default)

With `BRAVE_API_KEY` in `.env` and the switch on System > Sources turned on, up to 15 searches a day (450 a month) go to Brave: watched and
pilot storylines with news that day, big searches nobody covers, and big stories only one part of the world carries. Links from sites
outside our list show as "Found outside our outlets"; sites that keep turning up are listed as outlets to add. Only the
headline or the search is sent. A refusal ends the searching for the day.

## Phone alerts (a trial, off by default)

System > Phone alerts sends the very biggest news to a phone through [ntfy](https://ntfy.sh): a story carried by 50 or more
outlets within a day of its start, about one of the topics; a story already running that suddenly grows (50 outlets within 6 hours,
twice its busiest 6 hours of the two days before); or a watched storyline that jumps far above its usual day. At most 3 a day, none from 22:00 to 7:00. The page has the steps, a test message and what the last 7 days would have sent. The topic's
name is random and works like a password (`var\state\ntfy.json`).

## News for the Reader (a trial to start with)

The worker step `news_now` decides, every 15 minutes and without a model, when the news is worth sending to the Reader (a private
newsletter app) and makes an edition: at 7:00 always, at 12:30 and 17:30 when 3 of the top 10 stories are new, and in between for a
story reaching 25 outlets within a day, a running story suddenly growing, a story carried by 3 home outlets, or a jump in a watched
storyline, or a For you story with 10+ outlets and a close match. At most 8 a day, an extra at least 45 minutes after the one before, none from 22:00 to 7:00. The Reader's helper reads
`GET /api/v1/now`. It starts in trial mode: every decision is logged, nothing is sent. System > Reader news shows what was made and
held back, what other limits would have done, and the one-day check. For you (with its reasons) goes in the editions; it can be switched off there.

## For your other tools

System > For other apps (`/docs`) lists what other programs can use:

- **The API**, `/api/v1/...`: stories, storylines with their timelines and sides, search, coming up, early signs, blind spots,
  trending searches, people, companies, articles, the week and the summary. It only reads. Its fields are fixed: new ones may be
  added, none is renamed or taken away, and every reply says `"version": 1`. The older `/api/...` calls keep working.
- **A Python client**, `newsdesk_client`: `from newsdesk_client import Client`. It needs no packages, so the folder can be copied
  beside another tool.
- **An MCP server**, so Claude or another AI assistant can look things up in Newsdesk while you chat. The page has the lines to
  paste into the Claude desktop app (Settings > Developer > Edit config). It is run as `python -m newsdesk_client.mcp_server`.

Only this PC can call Newsdesk. To let another machine on your network read the API, put a long random `NEWSDESK_API_TOKEN` in
`.env`, switch it on on that page and start Newsdesk again; the pages and buttons stay on this PC. Requests under another name than
localhost, and button presses from other websites, are refused.

## Text from outside is not trusted

Headlines, article pages, Telegram posts and searches are written by others, so nothing in them can act (`newsdesk/safe.py`):

- Pages show them as plain text, and a policy in each page lets only Newsdesk's own scripts run. Links are kept only when they are http(s).
- Fetching a page never leads to this PC or your network, also not through a redirect. Feeds you list yourself in sources.toml may be there.
  An answer over 20 MB, or one that takes over 90 seconds, is dropped.
- Hidden characters are removed. The local model is told the text is only material; it has no tools, and its answers are checked field by field.
- An AI assistant connected through MCP gets the same warning, but reads what outlets wrote. Take care when it can also send or delete things.

## Copying pages and keyboard keys

The Desk, Week, story and storyline pages have **Copy as Markdown** (or add `?format=md` to the address), with links to the outlets'
own articles. Press `?` on any page for the keys: `/` search, `g d` Desk, `g w` Week, `j` and `k` next and previous story, `w` watch.
The foot of each page switches the keys off.

## Links to other sites

A feed should link to its own outlet. Items that lead to another site are left out, in case the feed was taken over or carries a
partner's adverts, and are listed under System > Sources with a button for a site that is the outlet's own. Which sites belong to an
outlet is learned from the articles already stored; `sites = [...]` in `sources.toml` adds more. Hacker News and Techmeme link to
others on purpose and are not checked. Setting `feed_link_check`.

## Weekly copy on a NAS

Set `NAS_BACKUP_FOLDER` in `.env` (or `nas_backup_folder` in `var\settings.json`) to a network folder such as
`\\server\Backups`. Once a week, in idle time or quiet hours, the worker copies the database (through SQLite's own
backup, so it is whole while the worker runs), your settings and edited lists, what it learned, and the key names
(not their values) into a `Newsdesk` folder there as one zip; the newest 8 are kept. If the NAS is off it tries again
an hour later. `newsdesk-backup` makes a copy now, `newsdesk-backup --list` lists them. To restore, stop Newsdesk and
unzip a copy into `var\`.

## Sharing the GPU

Another program (such as Forge) can pause Newsdesk's model use by writing
`%LOCALAPPDATA%\Newsdesk\gpu-pause.json`, and read `gpu-state.json` beside it. Translation and
vectors wait; everything else carries on. See [docs/gpu-pause.md](docs/gpu-pause.md).

## How it fits with worldmodel

- Newsdesk is the only writer of its database (`var\news.sqlite`, SQLite in WAL mode, so
  pages read while the worker writes).
- Every hour it writes `var\out\summary.json` (also at `GET /summary`). worldmodel reads
  only that, never the database.
- worldmodel sends back the names to look for and figure moves (into `var\in\`).
- Other local apps can add their own names file (companies, sectors, tickers) and read stories about
  them through a read-only API and the summary. See [docs/other-apps.md](docs/other-apps.md).
- Either app runs without the other.

## Layout

| Path | What |
| --- | --- |
| `newsdesk/config.py` | Data folder and settings |
| `newsdesk/db.py` | Tables and migrations |
| `newsdesk/worker.py` | Steps, schedule, idle and quiet-hours rule, pause |
| `newsdesk/summary.py` | The package for worldmodel and other apps |
| `newsdesk/entities.py` | Companies and sectors from other apps' names files, stories about them |
| `newsdesk/sources.py`, `data/sources.toml` | Outlets, ownership labels, feeds |
| `newsdesk/collect.py` | Polite fetching, raw copies, storing articles |
| `newsdesk/fastpath.py`, `names.py` | Wire copies and country tags (16 languages) |
| `newsdesk/wikipedia.py` | Wikipedia Current events into the test set |
| `newsdesk/fulltext.py` | Full text for stories above the interest level |
| `newsdesk/measure.py` | Normal level per source, quiet sources |
| `newsdesk/check.py` | `check.bat`: try every source once |
| `newsdesk/translate.py` | Headlines and leads into English with the local model |
| `newsdesk/gdelt.py` | GDELT daily history (counts per country) |
| `newsdesk/group.py`, `data/storylines.toml` | Vectors, stories, storylines, Wikipedia check |
| `newsdesk/stories.py` | Reading stories for the pages, good/mixed marks |
| `newsdesk/slant.py` | Left-right and establishment per article and outlet, hand fixes |
| `newsdesk/slantcheck.py` | Fixed article set each slant prompt is compared on (optional hand scores) |
| `newsdesk/attention.py` | Telegram views, Wikipedia readers, most-read lists, HN and Bluesky shares |
| `newsdesk/trending.py` | Google Trends and China's hot lists, matched to stories |
| `newsdesk/interests.py` | Likely interests and the For you list |
| `newsdesk/websearch.py` | A few Brave searches a day for what our outlets miss |
| `newsdesk/push.py` | Phone messages through ntfy |
| `newsdesk/editions.py` | News for the Reader: when to send, the editions and their page |
| `newsdesk/feedcheck.py` | Leaves out feed items that link to another site than the outlet's |
| `newsdesk/safe.py`, `mend.py` | What text, links and answers from outside may do; garbled letters in feeds |
| `newsdesk/v1.py`, `access.py` | The API for other apps, and who may call Newsdesk |
| `newsdesk/md.py` | Pages as Markdown |
| `newsdesk_client/` | Python client and MCP server (no other packages needed for the client) |
| `newsdesk/gpu.py` | GPU pause file and state file for other programs |
| `newsdesk/api.py` | Local API and the Desk page |

Tests: `pip install -e ".[test]"` then `pytest`.

## Credits

Country outlines on the Map page: Natural Earth 1:50m admin 0 countries (public domain), simplified.
