"""The API for other apps: /api/v1/...

Every reply has "version": 1 and the fields written down here. Within version 1 fields are only ever added,
never renamed, moved or taken away (tests/test_v1.py holds the list), so another app can rely on them whatever
happens to Newsdesk's own pages and its older /api/ calls. It only reads: nothing here changes Newsdesk.

By default only this PC can call it. Settings `api_lan` opens /api/v1 (and nothing else) to the local network,
with the token NEWSDESK_API_TOKEN from .env in the Authorization header (see access.py).
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from newsdesk import __version__, config, db, desk, editions, entities, events, learn, perspectives, reader, report, safe, search, signs, stories, summary, themes, translate, trending, upcoming

VERSION = 1
router = APIRouter(prefix="/api/v1", tags=["Newsdesk API, version 1"])


# ------------------------------------------------------------------------------------------- what the replies hold

class M(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class Reply(M):
    version: int = VERSION


class Leaning(M):
    lean: dict[str, int] = Field({}, description="Outlets by side: left, centre, right, unrated")
    est: dict[str, int] = Field({}, description="Outlets by closeness to those in power: against, middle, official, unrated")


class Story(M):
    id: int
    title: str = Field(description="In English where there is a translation")
    title_original: str
    summary: str | None = None
    started_at: str | None = Field(None, description="When its earliest article came out")
    first_seen: str
    last_seen: str
    articles: int
    outlets: int
    languages: int
    score: float | None = Field(None, description="Importance, 0 to 100")
    topics: list[str] = []
    countries: list[str] = Field([], description="ISO3 codes")
    entities: list[str] = Field([], description="Companies, sectors and markets, by id")
    outlet_names: list[str] = Field([], description="Up to 12, those with most articles first")
    leaning: Leaning | None = None
    market_moving: bool = False
    link: str


class Article(M):
    id: int
    headline: str = Field(description="In English where there is a translation")
    headline_original: str
    url: str | None = None
    outlet: str | None = None
    outlet_country: str | None = None
    owner: str | None = Field(None, description="independent, public, state, party, official or unknown")
    language: str | None = None
    seen_at: str
    copy_of: int | None = Field(None, description="The article this is a news agency copy of")
    unchecked: bool = Field(False, description="A Telegram post, which nobody has checked")
    link: str


class Event(M):
    day: str | None = None
    what: str | None = None
    kind: str | None = None
    place: str | None = None
    numbers: list = []
    story_id: int | None = None
    story: str | None = None


class ClaimVersion(M):
    what: str | None = None
    value: str | None = None
    unit: str | None = None
    said_by: str | None = None
    outlets: list[str] = []


class Claim(M):
    topic: str
    disputed: bool
    versions: list[ClaimVersion]


class LineRef(M):
    id: int
    title: str


class StoryReply(Reply):
    story: Story
    storyline: LineRef | None = None
    articles: list[Article]
    events: list[Event]
    claims: list[Claim]


class StoriesReply(Reply):
    days: float
    total: int = Field(description="How many there are; `stories` holds at most `limit` of them")
    stories: list[Story]


class Storyline(M):
    id: int
    title: str
    watched: bool
    countries: list[str] = []
    stories: int
    articles: int
    last_seen: str | None = None
    link: str


class StorylinesReply(Reply):
    days: int
    storylines: list[Storyline]


class Day(M):
    day: str
    articles: int
    outlets: int


class LineStory(M):
    id: int
    title: str
    first_seen: str
    last_seen: str
    articles: int
    outlets: int
    link: str


class StorylineReply(Reply):
    storyline: Storyline
    days: list[Day]
    stories: list[LineStory]


class TimelineReply(Reply):
    storyline: LineRef
    events: list[Event]


class Example(M):
    id: int
    headline: str
    outlet: str | None = None
    link: str


class Side(M):
    side: str
    articles: int
    outlets: int
    good: int | None = Field(None, description="Share of its articles that read as good news, %")
    bad: int | None = None
    neutral: int | None = None
    tone: float | None = Field(None, description="Average, -3 bad news to +3 good news")
    claimed: int | None = Field(None, description="Share resting on what one side says, %")
    words: list[str] = Field([], description="Words this side uses far more than the others")
    left_out: list[str] = Field([], description="Words most others use that this side never does")
    examples: list[Example] = []


class SidesReply(Reply):
    by: str
    sides: list[Side]


class LaneDay(M):
    day: str
    articles: int
    tone: float | None = None
    word: str | None = Field(None, description="The word that set this side apart that day")


class Lane(M):
    side: str
    articles: int
    days: list[LaneDay]


class LanesReply(Reply):
    by: str
    sides: list[Lane]


class SearchReply(Reply):
    total: int
    articles: list[Article]
    error: str | None = None


class Coming(M):
    day: str
    day_to: str
    approx: bool = False
    what: str
    kind: str | None = Field(None, description="scheduled, expiry, deadline, threat or prediction")
    said_by: str | None = None
    outlets: int = 0
    countries: list[str] = []
    storyline: LineRef | None = None
    story_id: int | None = None
    story: str | None = None
    link: str | None = None


class ComingReply(Reply):
    days: int
    items: list[Coming]


class Sign(M):
    at: str
    kind: str = Field(description="telegram, local, state, outlet, gdelt or wikipedia")
    what: str
    outlet: str | None = None
    hours_before: float


class SignStory(M):
    story_id: int
    title: str
    broke_at: str
    outlets: int
    days_before: float | None = Field(None, description="How long before it broke the first sign was there")
    signs: list[Sign]
    link: str


class SignsReply(Reply):
    days: int
    big_stories: int
    with_signs: int
    usual_days_before: float | None = None
    stories: list[SignStory]


class Blind(M):
    story_id: int
    title: str
    outlets: int
    countries: list[str] = []
    status: str = Field(description="none: no outlet of the country carried it; late: first carried 2 or more days late")
    days_late: float | None = None
    carried_by: list[str] = Field([], description="The parts of the world that carried it most")
    link: str


class BlindReply(Reply):
    country: str
    days: int
    missed: int
    late: int
    stories: list[Blind]


class NewsLink(M):
    title: str | None = None
    url: str | None = None
    source: str | None = None


class Trend(M):
    term: str
    english: str | None = None
    place: str
    place_name: str
    list: str
    list_name: str
    searches: int | None = None
    rank: int
    best_rank: int
    first_at: str
    last_at: str
    on_now: bool
    coverage: str = Field(description="story, one (one outlet only), none, or waiting (not looked for yet)")
    story_id: int | None = None
    story: str | None = None
    news: list[NewsLink] = []


class TrendingReply(Reply):
    items: list[Trend]


class Person(M):
    id: str
    kind: str = Field(description="person, org, place or thing")
    name: str
    who: str | None = None
    countries: list[str] = []
    articles: int
    times_usual: float | None = None
    new: bool = False
    link: str


class PeopleReply(Reply):
    days: int
    people: list[Person]


class Position(M):
    what: str | None = None
    start: str | None = None
    end: str | None = None


class PersonFull(M):
    id: str
    kind: str
    name: str
    who: str | None = None
    countries: list[str] = []
    positions: list[Position] = []
    party: str | None = None
    wikidata: str | None = None
    link: str


class PersonReply(Reply):
    person: PersonFull
    stories: list[LineStory]


class Entity(M):
    id: str
    kind: str
    name: str
    tickers: list[str] = []
    stories: int = 0
    articles: int = 0


class EntitiesReply(Reply):
    days: float
    entities: list[Entity]


class EntityStoriesReply(Reply):
    entity: str
    days: float
    stories: list[Story]


class ArticleReply(Reply):
    article: Article
    state: str = Field(description="done; new (the full text was never fetched); fetching, translating or waiting; failed")
    error: str | None = None
    paragraphs: list[str] = Field([], description="In English where translated, else as published")
    story_id: int | None = None


class WeekReply(Reply):
    report: dict = Field(description="The same report as the Week page shows")


class SummaryReply(Reply):
    summary: dict = Field(description="The package worldmodel reads (it has a `format` number of its own)")


class ReadLink(M):
    headline: str = Field(description="In English where there is a translation")
    url: str | None = None
    outlet: str | None = None
    country: str | None = None
    lean: str = Field("unrated", description="The outlet's side: left, centre, right or unrated")


class ScorePart(M):
    part: str = Field(description="outlets, countries, languages, sides, pace, lasting or wikipedia")
    points: float | None = None
    why: str | None = None


class DayOutlets(M):
    day: str
    outlets: int


class Happened(M):
    day: str | None = None
    what: str | None = None
    kind: str | None = None
    place: str | None = None


class Disputed(M):
    topic: str
    versions: list[ClaimVersion]


class Unusual(M):
    label: str = Field(description="rare, unusual or routine")
    similar: int = Field(description="Stories about the same kind of event in the 12 months before")
    last_title: str | None = None
    last_at: str | None = None
    history_days: int = Field(description="How far back the comparison goes")


class NowStory(Story):
    picture: str | None = Field(None, description="An https picture address from one of its articles")
    mark: str | None = Field(None, description="new: first seen in the last 6 hours; growing: 5 or more new outlets in 6 hours, at least twice the 6 hours before")
    score_why: list[ScorePart] = []
    home_score: float | None = Field(None, description="Importance at home, 0 to 100, for stories in `home`")
    unusual: Unusual | None = Field(None, description="Not worked out yet: always null for now")
    flag: str | None = Field(None, description="mostly_claims or good_news")
    claimed_share: float | None = Field(None, description="Share of its rated articles that rest on one side's claim or are unverified, 0 to 1")
    outlets_by_day: list[DayOutlets] = Field([], description="Up to 14 days, oldest first")
    read: list[ReadLink] = Field([], description="Articles to open, best first; none are promised to be free")
    happened: list[Happened] = Field([], description="Up to 4 dated events, newest first")
    disputed: list[Disputed] = Field([], description="Up to 2 disputed claims with who says what")
    because: list[str] = Field([], description="Why it is in For you")


class NowAlert(M):
    storyline_id: int
    title: str
    kind: str = Field(description="jump, worse or due")
    what: str
    at: str
    link: str


class NowMood(M):
    good: int = Field(description="Share of the last 24 hours' rated articles that are good news, %")
    bad: int
    usual_good: int = Field(description="The median of the 14 days before, %")
    usual_bad: int
    vs: str = Field(description="about usual, or how it differs")
    rated: int


class NowTopic(M):
    key: str
    name: str
    today: int
    normal: float | None = None
    vs: str
    line: list[int] = Field([], description="New stories a day, 14 days, today last")


class NowLine(M):
    id: int
    title: str
    state: str = Field(description="rising or quiet")
    this_week: int
    last_week: int = Field(description="For a quiet one: its articles in the three weeks before")
    last_seen: str | None = None
    line: list[int] = Field([], description="Articles a day, 14 days, today last")


class NowSearch(M):
    term: str
    english: str | None = None
    searches: int | None = None
    coverage: str
    story_id: int | None = None


class NowFind(M):
    kind: str
    name: str
    what: str
    link: str


class NowPage(M):
    made_at: str
    home_country: str
    top: list[NowStory] = Field([], description="15 stories of the last day with 2 or more outlets, most important first")
    home: list[NowStory] = Field([], description="Up to 5 about or mainly carried in the home country, by importance at home")
    for_you: list[NowStory] = Field([], description="Empty unless sending For you is switched on")
    alert: NowAlert | None = None
    mood: NowMood | None = None
    topics: list[NowTopic] = []
    storylines: list[NowLine] = []
    searches: list[NowSearch] = []
    worth: list[NowFind] = []
    coming: list[Coming] = []


class NowEdition(M):
    id: int
    made_at: str
    kind: str = Field(description="morning, midday, evening, big, surge, home, jump or for_you")
    reason: str = Field(description="At most 60 characters")


class NowReply(Reply):
    mode: str = Field(description="off, trial or on")
    checked_at: str | None = Field(None, description="When the worker last looked")
    send: bool = Field(description="True when the mode is on, there is an edition, and it is not the one you have")
    edition: NowEdition | None = None
    page: NowPage | None = Field(None, description="The whole page when send is true")


class AboutReply(Reply):
    newsdesk: str
    now: str
    calls: list[str]


# ------------------------------------------------------------------------------------------- filling them

def _use(fn):
    """Run fn(con) on a read-only connection."""
    if not db.db_path().exists():
        raise HTTPException(503, "Newsdesk has no database yet: start it with start.bat.")
    with db.opened(readonly=True) as con:
        return fn(con)


def _split(v) -> list[str]:
    return v if isinstance(v, list) else [x for x in (v or "").split(",") if x]


def _base(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def story_of(con, r, base: str) -> dict:
    d = entities.story_row(con, r, base)
    return {**d, "title_original": d["title"], "title": translate.english_title(con, d["title"], story_id=d["id"]),
            "topics": d["themes"], "outlets": d["outlets"] or 0, "articles": d["articles"] or 0, "languages": d["languages"] or 0}


def stories_by_id(con, ids: list[int], base: str) -> list[dict]:
    if not ids:
        return []
    got = {r["id"]: r for r in con.execute(
        f"SELECT {entities.STORY_COLS} FROM stories st WHERE st.id IN ({','.join('?' * len(ids))})", ids)}
    return [story_of(con, got[i], base) for i in ids if i in got]


def article_of(a: dict, base: str) -> dict:
    return {"id": a["id"], "headline": a.get("en") or a.get("en_headline") or a.get("en_h") or a["headline"] or "", "headline_original": a["headline"] or "",
            "url": safe.web_url(a.get("url")), "outlet": a.get("outlet"), "outlet_country": a.get("outlet_country") or a.get("country"),
            "owner": a.get("ownership"), "language": a.get("language"), "seen_at": a["seen_at"], "copy_of": a.get("wire_of"),
            "unchecked": bool(a.get("unchecked")), "link": f"{base}/read/{a['id']}"}


def line_story(con, r: dict, base: str) -> dict:
    return {**r, "title": translate.english_title(con, r["title"], story_id=r["id"]), "link": f"{base}/story/{r['id']}"}


def _line(con, lid: int):
    r = con.execute("SELECT id, title, countries, COALESCE(watched,0) watched, COALESCE(pilot,0) pilot FROM storylines WHERE id=?", (lid,)).fetchone()
    if not r:
        raise HTTPException(404, f"There is no storyline {lid}.")
    return r


def _story_id(con, sid: int) -> int:
    """The story, or the one it was merged into."""
    for _ in range(5):
        r = con.execute("SELECT status, merged_into FROM stories WHERE id=?", (sid,)).fetchone()
        if not r:
            raise HTTPException(404, f"There is no story {sid}. Stories get new numbers when the grouping is made again.")
        if r["status"] != "merged" or not r["merged_into"]:
            return sid
        sid = r["merged_into"]
    return sid


def _by(by: str) -> str:
    if by not in perspectives.BYS:
        raise HTTPException(422, f"by can be {', '.join(perspectives.BYS)}.")
    return by


# ------------------------------------------------------------------------------------------- the calls

@router.get("", response_model=AboutReply)
def about() -> dict:
    """What this is, and every call there is."""
    return {"newsdesk": __version__, "now": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "calls": [r.path for r in router.routes]}


@router.get("/stories", response_model=StoriesReply)
def get_stories(request: Request, days: float = Query(2, gt=0, le=90), min_outlets: int = Query(2, ge=1), country: str = Query("", max_length=3, description="ISO3 code, e.g. NZL"),
                topic: str = Query("", description="conflict, politics, economy ..."), q: str = Query("", max_length=100, description="Words in the title"),
                min_score: float = Query(0, ge=0, le=100), sort: str = Query("score", description="score, newest or outlets"),
                limit: int = Query(30, ge=1, le=150)) -> dict:
    """The top stories, most important first."""
    if topic and topic not in themes.THEMES:
        raise HTTPException(422, f"topic can be {', '.join(themes.THEMES)}.")
    if sort not in stories.SORTS:
        raise HTTPException(422, f"sort can be {', '.join(stories.SORTS)}.")

    def run(con):
        got = stories.list_stories(con, max(0.04, days), min_outlets, country.upper(), 0, q, limit, "", sort, min_score, topic)
        return {"days": days, "total": got["total"], "stories": stories_by_id(con, [r["id"] for r in got["rows"]], _base(request))}
    return _use(run)


@router.get("/stories/{story_id}", response_model=StoryReply)
def get_story(request: Request, story_id: int, limit: int = Query(100, ge=1, le=500, description="Articles to list")) -> dict:
    """One story: its articles (newest first), what happened, and the claims about it with who said them."""
    def run(con):
        base, sid = _base(request), _story_id(con, story_id)
        d = stories.story(con, sid)
        ev = events.for_story(con, sid)
        st = d["story"]
        return {"story": stories_by_id(con, [sid], base)[0],
                "storyline": {"id": st["line_id"], "title": st["line_title"]} if st.get("line_id") else None,
                "articles": [article_of(a, base) for a in d["articles"][:limit]],
                "events": [{"day": e["day"], "what": e["summary"], "kind": e["kind"], "place": e["place"], "numbers": e["numbers"],
                            "story_id": sid} for e in ev["events"]],
                "claims": [{"topic": t, "disputed": t in ev["disputed"], "versions": [
                    {"what": c["what"], "value": None if c["value"] is None else str(c["value"]), "unit": c["unit"], "said_by": c["claimed_by"],
                     "outlets": [o["name"] for o in c["outlet_info"]]} for c in vs]} for t, vs in ev["topics"].items()]}
    return _use(run)


@router.get("/stories/{story_id}/sides", response_model=SidesReply)
def get_story_sides(request: Request, story_id: int, by: str = Query("region", description="region, country, owner, lean or language")) -> dict:
    """How each side tells one story: tone, the words it uses and leaves out, and example headlines."""
    by = _by(by)
    base = _base(request)
    got = _use(lambda con: perspectives.story_sides(con, _story_id(con, story_id), by))
    return {"by": by, "sides": [{**s, "tone": s["average"], "left_out": s["missing"], "examples": [
        {**x, "link": f"{base}/read/{x['id']}"} for x in s["examples"]]} for s in got["sides"]]}


@router.get("/storylines", response_model=StorylinesReply)
def get_storylines(request: Request, days: int = Query(30, ge=1, le=365), watched: bool = Query(False, description="Only the ones you watch"),
                   q: str = Query("", max_length=100, description="Words in the title"), limit: int = Query(50, ge=1, le=200)) -> dict:
    """The long-running storylines, watched ones first, then those with most articles."""
    def run(con):
        on = {r[0] for r in con.execute("SELECT id FROM storylines WHERE COALESCE(watched,0)=1 OR COALESCE(pilot,0)=1")}
        rows = [{**r, "watched": r["id"] in on, "countries": _split(r["countries"]), "link": f"{_base(request)}/storyline/{r['id']}"}
                for r in stories.list_storylines(con, days)["rows"]]
        rows = [r for r in rows if (r["watched"] or not watched) and (not q or q.lower() in r["title"].lower())]
        rows.sort(key=lambda r: (not r["watched"], -r["articles"]))
        return {"days": days, "storylines": rows[:limit]}
    return _use(run)


@router.get("/storylines/{storyline_id}", response_model=StorylineReply)
def get_storyline(request: Request, storyline_id: int, days: int = Query(30, ge=1, le=365)) -> dict:
    """One storyline: articles and outlets a day, and its stories, newest first."""
    def run(con):
        r, base = _line(con, storyline_id), _base(request)
        d = stories.storyline(con, storyline_id, days)
        got = [s for s in d["stories"] if s["last_seen"] >= d["days"][0]]
        return {"storyline": {"id": r["id"], "title": r["title"], "watched": bool(r["watched"] or r["pilot"]), "countries": _split(r["countries"]),
                              "stories": len(got), "articles": sum(d["articles"]), "last_seen": max((s["last_seen"] for s in got), default=None),
                              "link": f"{base}/storyline/{r['id']}"},
                "days": [{"day": a, "articles": b, "outlets": c} for a, b, c in zip(d["days"], d["articles"], d["outlets"])],
                "stories": [line_story(con, s, base) for s in got[:100]]}
    return _use(run)


@router.get("/storylines/{storyline_id}/timeline", response_model=TimelineReply)
def get_storyline_timeline(storyline_id: int, days: int = Query(90, ge=1, le=365)) -> dict:
    """What happened in one storyline, in order: day, place, numbers and the story it comes from."""
    def run(con):
        r = _line(con, storyline_id)
        return {"storyline": {"id": r["id"], "title": r["title"]}, "events": [
            {"day": e["day"], "what": e["summary"], "kind": e["kind"], "place": e["place"], "numbers": e["numbers"],
             "story_id": e["story_id"], "story": e["title"]} for e in events.storyline_timeline(con, storyline_id, days)]}
    return _use(run)


@router.get("/storylines/{storyline_id}/sides", response_model=LanesReply)
def get_storyline_sides(storyline_id: int, days: int = Query(30, ge=7, le=365),
                        by: str = Query("region", description="region, country, owner, lean or language")) -> dict:
    """How each side covered one storyline over time: articles, tone and the word of the day."""
    by = _by(by)

    def run(con):
        _line(con, storyline_id)
        d = perspectives.storyline_lanes(con, storyline_id, days, by)
        return {"by": by, "sides": [{"side": x["side"], "articles": x["articles"], "days": [
            {"day": day, "articles": c["n"], "tone": c["tone"], "word": c["word"]} for day, c in zip(d["days"], x["days"])]} for x in d["lanes"]]}
    return _use(run)


@router.get("/search", response_model=SearchReply)
def get_search(request: Request, q: str = Query(..., min_length=1, max_length=300, description='Words, "a phrase", -word, OR, NEAR'),
               country: str = Query("", max_length=3, description="ISO3 code"), language: str = Query("", max_length=8), since: str = Query("", description="YYYY-MM-DD"),
               until: str = Query("", description="YYYY-MM-DD"), sort: str = Query("newest", description="newest, oldest or best"),
               copies: bool = Query(False, description="Include news agency copies"), limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)) -> dict:
    """Articles whose headline or opening lines have these words."""
    if sort not in search.SORTS:
        raise HTTPException(422, f"sort can be {', '.join(search.SORTS)}.")
    qq = search.Query(q=q, lang=language, country=country.upper(), since=since, until=until, sort=sort, copies=copies, limit=limit, offset=offset)
    got = _use(lambda con: search.run(con, qq))
    return {"total": got["total"], "error": got.get("error"),
            "articles": [article_of({**r, "country": None}, _base(request)) for r in got["rows"]]}


@router.get("/coming", response_model=ComingReply)
def get_coming(request: Request, days: int = Query(30, ge=1, le=365), group: str = Query("", description="scheduled, threats or predictions"),
               storyline: int = Query(0, ge=0, description="Only this storyline")) -> dict:
    """Dates ahead that the news has named: events, deadlines, expiries, threats and predictions."""
    if group and group not in upcoming.KIND_GROUPS:
        raise HTTPException(422, f"group can be {', '.join(upcoming.KIND_GROUPS)}.")

    def run(con):
        rows = upcoming.ahead(con, days, group, storyline=storyline)
        where = {r[0]: r[1] for r in con.execute("SELECT DISTINCT st.id, st.countries FROM upcoming u JOIN stories st ON st.id=u.story_id WHERE u.status='open'")}
        return {"days": days, "items": [
            {"day": r["day_from"], "day_to": r["day_to"], "approx": bool(r["approx"]), "what": r["what"], "kind": r["kind"], "said_by": r["by_who"],
             "outlets": len(r["outlets"]), "countries": _split(where.get(r["story_id"])),
             "storyline": {"id": r["storyline_id"], "title": r["line_title"]} if r["storyline_id"] and r["line_title"] else None,
             "story_id": r["story_id"], "story": r["story_title"], "link": f"{_base(request)}/story/{r['story_id']}" if r["story_id"] else None}
            for r in rows]}
    return _use(run)


@router.get("/signs", response_model=SignsReply)
def get_signs(request: Request, days: int = Query(30, ge=1, le=365)) -> dict:
    """Early signs: what was already out there before the big stories broke."""
    d = _use(lambda con: signs.overview(con, days))
    return {"days": days, "big_stories": d["big"], "with_signs": d["with_signs"], "usual_days_before": d["median_lead"], "stories": [
        {"story_id": b["story_id"], "title": b["title"], "broke_at": b["broke_at"], "outlets": b["outlets"] or 0, "days_before": b.get("lead_days"),
         "signs": [{"at": s["at"], "kind": s["kind"], "what": s["what"], "outlet": s["outlet"], "hours_before": s["lead_hours"]} for s in b["signs"]],
         "link": f"{_base(request)}/story/{b['story_id']}"} for b in d["stories"]]}


@router.get("/blind-spots", response_model=BlindReply)
def get_blind_spots(request: Request, country: str = Query("", max_length=3, description="Whose outlets: an ISO3 code (default: your home country)"),
                    days: int = Query(30, ge=1, le=365)) -> dict:
    """Big stories that one country's outlets did not carry, or carried two or more days late."""
    c = (country or config.load_settings().get("highlights_home") or "NZL").upper()
    d = _use(lambda con: signs.blind_spots(con, c, days))
    return {"country": c, "days": days, "missed": d["missed"], "late": d["late"], "stories": [
        {**r, "countries": _split(r["countries"]), "days_late": r["late_days"], "link": f"{_base(request)}/story/{r['story_id']}"}
        for r in d["stories"] if r["status"] != "on_time"]}


@router.get("/trending", response_model=TrendingReply)
def get_trending(place: str = Query("", max_length=3, description="ISO3 code"), hours: float = Query(24, gt=0, le=720),
                 coverage: str = Query("", description="none: only what we have no story about; story; one; waiting"),
                 sport: bool = Query(False, description="Include sport and show business"), limit: int = Query(50, ge=1, le=500)) -> dict:
    """What people search for, matched to our stories."""
    rows = _use(lambda con: trending.latest(con, place.upper(), "", hours, sport, coverage, limit))
    return {"items": [{**r, "searches": r["traffic"], "coverage": r["cover"], "news": r["links"]} for r in rows]}


@router.get("/people", response_model=PeopleReply)
def get_people(request: Request, kind: str = Query("", description="person, org, place or thing"), country: str = Query("", max_length=3),
               days: int = Query(7, ge=1, le=90), q: str = Query("", max_length=80, description="Part of the name"), limit: int = Query(50, ge=1, le=500)) -> dict:
    """People, organisations and places in the news, those named most first."""
    rows = _use(lambda con: learn.listing(con, kind, country, days))
    return {"days": days, "people": [
        {"id": r["entity_id"], "kind": r["kind"], "name": r["name"], "who": r["who"] or None, "countries": _split(r["countries"]), "articles": r["now_n"],
         "times_usual": r["times"], "new": r["new"], "link": f"{_base(request)}/who/{r['entity_id']}"}
        for r in rows if (r["now_n"] or q) and q.lower() in r["name"].lower()][:limit]}


@router.get("/people/{person_id}", response_model=PersonReply)
def get_person(request: Request, person_id: str, days: int = Query(30, ge=1, le=90)) -> dict:
    """One person, organisation or place: who they are, and the stories that name them."""
    def run(con):
        try:
            p = learn.profile(con, person_id[:120])
        except (TypeError, ValueError):
            p = None
        if not p:
            raise HTTPException(404, f"There is nobody with the id {person_id}. Look them up at /api/v1/people?q=name.")
        rows = [dict(r) for r in con.execute(
            "SELECT st.id, st.title, st.first_seen, st.last_seen, COALESCE(st.articles,0) articles, COALESCE(st.outlets,0) outlets FROM stories st WHERE st.status<>'merged' "
            "AND st.last_seen>=? AND st.id IN (SELECT sa.story_id FROM mentions m JOIN story_articles sa ON sa.article_id=m.article_id "
            "WHERE m.entity_id=?) ORDER BY COALESCE(st.score,0) DESC LIMIT 30", (entities.since_value(f"{days}d"), p["entity_id"]))]
        base = _base(request)
        return {"person": {"id": p["entity_id"], "kind": p["kind"], "name": p["name"], "who": p["description"] or (p["roles"] or [(None, 0)])[0][0],
                           "countries": p["countries"], "positions": p["positions"], "party": p["party"], "wikidata": p["wikidata"],
                           "link": f"{base}/who/{p['entity_id']}"},
                "stories": [line_story(con, r, base) for r in rows]}
    return _use(run)


@router.get("/entities", response_model=EntitiesReply)
def get_entities(kind: str = Query("", description="company, sector, index, currency ..."), days: float = Query(7, gt=0, le=90)) -> dict:
    """Companies, sectors and markets from the names files, with how many stories name them."""
    rows = _use(lambda con: entities.listing(con, kind[:20], max(0.04, days)))
    return {"days": days, "entities": [{**r, "tickers": r["tickers"] or [], "stories": r["stories"] or 0, "articles": r["articles"] or 0} for r in rows]}


@router.get("/entities/{entity_id}/stories", response_model=EntityStoriesReply)
def get_entity_stories(request: Request, entity_id: str, days: float = Query(7, gt=0, le=1095), min_outlets: int = Query(1, ge=1),
                       limit: int = Query(50, ge=1, le=150)) -> dict:
    """Stories about one company, sector or market (its id, such as company:NVDA, or a Yahoo symbol)."""
    def run(con):
        eid = entity_id[:80] if con.execute("SELECT 1 FROM entities WHERE id=?", (entity_id[:80],)).fetchone() else entities.by_symbol(con, entity_id[:80])
        if not eid:
            raise HTTPException(404, f"There is no {entity_id} in the names files. /api/v1/entities lists them.")
        rows = [r for r in entities.entity_stories(con, eid, f"{days * 24:g}h", min_outlets, limit) if r.get("id")]
        return {"entity": eid, "days": days, "stories": stories_by_id(con, [r["id"] for r in rows], _base(request))}
    return _use(run)


@router.get("/articles/{article_id}", response_model=ArticleReply)
def get_article(request: Request, article_id: int) -> dict:
    """One article with the text Newsdesk holds. This does not fetch the page; opening the article in Newsdesk does."""
    a = _use(lambda con: reader.article(con, article_id))
    if not a:
        raise HTTPException(404, f"There is no article {article_id}. Articles are kept for a limited time.")
    st = reader.status(a)
    return {"article": article_of(a, _base(request)), "state": st["state"], "error": st["error"], "story_id": a["story_id"],
            "paragraphs": [p.get("en") or p["orig"] for p in st["paras"]]}


@router.get("/week", response_model=WeekReply)
def get_week(week: str = Query("", description="The Monday it starts, YYYY-MM-DD; empty for the latest finished week, now for this week so far")) -> dict:
    """The weekly report."""
    def run(con):
        if week == "now":
            return desk.cached(f"{db.db_path()}:v1:week", 120, lambda: report.build(con, report.week_start()))
        w = week or next((r["week"] for r in report.weeks(con)), "")
        return report.load(con, w) if w else None
    got = _use(run)
    if got is None:
        raise HTTPException(404, "There is no report for that week." if week else "No week has been written up yet. Use week=now for this week so far.")
    return {"report": got}


@router.get("/summary", response_model=SummaryReply)
def get_summary() -> dict:
    """Everything in one go: the package Newsdesk writes for worldmodel every few minutes."""
    pkg = summary.read()
    if pkg is None:
        raise HTTPException(503, "No summary yet: the worker writes one within a minute of starting.")
    return {"summary": pkg}


@router.get("/now", response_model=NowReply)
def get_now(have: int = Query(0, ge=0, description="The id of the last edition you delivered")) -> dict:
    """The newest edition of the news for the Reader, and whether to send it. Read only: asking does not change anything."""
    m = editions.mode(config.load_settings())
    ed = _use(lambda con: editions.newest(con, m)) if m != "off" else None
    send = bool(m == "on" and ed and ed["id"] != have and ed["page"])
    return {"mode": m, "checked_at": editions.checked_at(), "send": send,
            "edition": {k: ed[k] for k in ("id", "made_at", "kind", "reason")} if ed else None, "page": ed["page"] if send else None}


def calls() -> list[dict]:
    """The calls as the /docs page lists them: path, what it gives, and its options."""
    out = []
    for r in router.routes:
        opts = [{"name": p.alias, "default": None if p.field_info.is_required() else p.field_info.default, "what": p.field_info.description or ""}
                for p in r.dependant.query_params]
        out.append({"path": r.path, "what": (r.endpoint.__doc__ or "").strip().split("\n")[0], "options": opts, "model": r.response_model})
    return out


def fields(model, depth: int = 0) -> list[tuple[int, str, str, str]]:
    """A reply's fields for the /docs page: (depth, name, kind, what)."""
    import typing
    out = []
    for name, f in model.model_fields.items():
        kind, inner = f.annotation, None
        words = str(kind).replace("typing.", "") if not isinstance(kind, type) else kind.__name__
        for t in (kind, *typing.get_args(kind), *(x for a in typing.get_args(kind) for x in typing.get_args(a))):
            if isinstance(t, type) and issubclass(t, BaseModel):
                inner = t
        if inner:
            words = "list" if str(kind).startswith("list") else "object"
        out.append((depth, name, words.replace(" | None", " or null").replace("NoneType", "null"), f.description or ""))
        if inner:
            out += fields(inner, depth + 1)
    return out
