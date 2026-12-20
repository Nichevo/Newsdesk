"""Themes: what a story is about (economy, markets, conflict ...), so the lists can be filtered.

Plain word lists over the English headlines of a story's articles (translations where the
original is not English), plus a hint from the feed an article came from (a "business" or
"markets" feed, a central bank). No model: cheap enough to redo for every recent story each run.

A story gets a theme when enough of its articles match it: at least 2 articles, or at least a
quarter of them (a one- or two-article story needs one). A story can have several themes.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

METHOD_VERSION = 2


def _w(*words: str) -> re.Pattern:
    return re.compile(r"\b(?:" + "|".join(words) + r")", re.I)


# order = how they are listed; (label, pattern)
THEMES: dict[str, tuple[str, re.Pattern]] = {
    "markets": ("Markets and finance", _w(
        r"stocks?\b", r"shares?\b", r"equit(?:y|ies)", r"bonds?\b", r"yields?\b", r"treasur(?:y|ies)", r"gilts?\b",
        r"wall street", r"nasdaq", r"s&p", r"dow jones", r"\bdow\b", r"ftse", r"nikkei 225", r"hang seng", r"dax\b",
        r"index(?:es)? (?:rose|fell|closed)", r"investors?", r"traders?", r"rall(?:y|ies|ied)", r"sell-?off", r"slump",
        r"currenc(?:y|ies)", r"dollar", r"\byen\b", r"\beuro\b", r"yuan", r"sterling", r"rupee", r"exchange rate",
        r"oil prices?", r"brent", r"crude", r"gold prices?", r"copper", r"commodit(?:y|ies)",
        r"interest rates?", r"rate (?:cut|hike|rise|decision)s?", r"central bank", r"federal reserve", r"\bfed\b",
        r"\becb\b", r"bank of (?:england|japan|canada)", r"\brba\b", r"\brbnz\b", r"\bpboc\b", r"monetary policy",
        r"\bipos?\b", r"earnings", r"profits?\b", r"quarterly results", r"bitcoin", r"crypto", r"hedge funds?",
        r"banks?\b", r"lenders?", r"credit rating", r"default(?:s|ed)?\b", r"debt sale", r"valuation")),
    "economy": ("Economy and trade", _w(
        r"econom(?:y|ic|ies)", r"\bgdp\b", r"growth", r"recession", r"inflation", r"prices? rise", r"cost of living",
        r"jobs?\b", r"unemployment", r"jobless", r"wages?\b", r"payrolls?", r"tariffs?", r"trade (?:war|deal|talks|deficit|surplus)",
        r"exports?", r"imports?", r"sanctions?", r"budget", r"deficit", r"public debt", r"national debt", r"\btax(?:es)?\b",
        r"subsid(?:y|ies)", r"\bimf\b", r"world bank", r"manufacturing", r"factory", r"supply chain", r"retail sales",
        r"housing market", r"house prices", r"consumer", r"spending", r"investment", r"industr(?:y|ial)")),
    "conflict": ("Conflict and security", _w(
        r"war\b", r"wars\b", r"attacks?", r"strikes? on", r"airstrikes?", r"missiles?", r"drones?", r"troops", r"army",
        r"military", r"killed", r"shelling", r"ceasefire", r"rebels?", r"militants?", r"terror", r"bomb", r"invasion",
        r"front ?line", r"hostages?", r"insurgen", r"clashes", r"defen[cs]e minist", r"nato\b")),
    "politics": ("Politics and government", _w(
        r"elections?", r"vote[sd]?\b", r"parliament", r"congress", r"senate", r"president", r"prime minister",
        r"minister", r"government", r"coalition", r"opposition", r"party\b", r"campaign", r"polls?\b", r"cabinet",
        r"impeach", r"referendum", r"summit", r"diplomat", r"talks\b")),
    "population": ("Population and health", _w(
        r"migra(?:nt|nts|tion)", r"refugees?", r"asylum", r"border crossings?", r"deport", r"birth ?rate", r"fertility",
        r"ageing|aging population", r"population", r"pandemic", r"epidemic", r"outbreak", r"virus", r"vaccin",
        r"disease", r"cholera", r"measles", r"hospitals?", r"health system")),
    "cyber": ("Cyber attacks and security", _w(
        r"cyber", r"hack(?:ers?|ed|ing)?\b", r"ransomware", r"malware", r"spyware", r"phishing", r"data breach",
        r"breach(?:ed)? .{0,30}data", r"leak(?:ed)? .{0,20}data", r"ddos", r"denial.of.service", r"zero-?day",
        r"vulnerabilit(?:y|ies)", r"exploit(?:ed|s)?\b", r"\bcve-\d", r"patch(?:es|ed)? .{0,20}flaw", r"botnet",
        r"apt\d+", r"state-(?:backed|sponsored) hack", r"lazarus", r"volt typhoon", r"salt typhoon", r"sandworm",
        r"fancy bear", r"cozy bear", r"infostealer", r"backdoor", r"supply.chain attack", r"\bcisa\b",
        r"\bncsc\b", r"\bcert-(?:nz|eu|in|ua)\b", r"internet (?:outage|shutdown|blackout)")),
    "technology": ("Technology", _w(
        r"artificial intelligence", r"\bai\b", r"chips?\b", r"semiconductor", r"nvidia", r"tsmc", r"openai",
        r"software", r"satellites?", r"space\b", r"rocket", r"launch(?:es|ed)? into",
        r"quantum", r"robot", r"electric vehicles?", r"\bevs?\b", r"batter(?:y|ies)", r"5g\b", r"data cent")),
    "society": ("Society, law and rights", _w(
        r"court", r"judge", r"ruling", r"law\b", r"rights", r"protests?", r"demonstrat", r"police", r"arrest",
        r"religio", r"church", r"mosque", r"schools?", r"universit", r"education", r"gender", r"abortion",
        r"censorship", r"press freedom", r"journalists?", r"crime", r"sentenced", r"trial\b")),
    "climate": ("Climate and environment", _w(
        r"climate", r"emissions?", r"carbon", r"heatwave", r"floods?", r"flooding", r"drought", r"wildfires?",
        r"storms?\b", r"cyclone", r"hurricane", r"typhoon", r"earthquake", r"pollution", r"renewable", r"solar",
        r"wind (?:farm|power)", r"fossil fuel", r"cop\d\d", r"glacier", r"deforestation")),
    "food": ("Food and farming", _w(
        r"food (?:prices?|security|crisis|shortage)", r"famine", r"hunger", r"harvests?", r"crops?", r"wheat", r"rice\b",
        r"maize", r"corn\b", r"soy", r"grain", r"fertili[sz]er", r"farm(?:ers?|ing)?\b", r"livestock", r"dairy",
        r"fisher(?:y|ies)", r"export bans?")),
    "infrastructure": ("Infrastructure and big projects", _w(
        r"infrastructure", r"railways?", r"high-speed rail", r"pipelines?", r"ports?\b", r"airports?", r"bridges?",
        r"dams?\b", r"power plants?", r"nuclear plant", r"reactor", r"grid\b", r"megaproject", r"motorway", r"highway",
        r"belt and road", r"construction of")),
}
NAMES = {k: v[0] for k, v in THEMES.items()}

# Sport borrows the words of war and politics ("recruitment coup", "pitch invasion", "attack", "campaign",
# "derby clash"). In a piece that reads as sport, these themes count only when something from the real
# world of armies, governments and police is named too.
SPORT = _w(
    r"rugby", r"football(?:er)?s?", r"soccer", r"cricket(?:er)?s?", r"tennis", r"golf(?:er)?s?", r"\bnrl\b", r"\bafl\b",
    r"\bnba\b", r"\bnfl\b", r"\bmlb\b", r"\bnhl\b", r"premier league", r"champions league", r"la liga", r"serie a",
    r"bundesliga", r"super rugby", r"all blacks", r"wallabies", r"world cup", r"olympi", r"grand prix", r"formula (?:one|1)",
    r"\bf1\b", r"matches\b", r"match\b", r"fixtures?", r"coach(?:es|ed)?\b", r"striker", r"midfielder", r"goalkeeper",
    r"quarterback", r"playoffs?", r"semi-?finals?", r"grand final", r"tournament", r"re-?signs?\b", r"re-?signed",
    r"transfer (?:window|fee|target)", r"derby", r"wickets?", r"innings", r"centre-?back", r"halfback", r"five-eighth",
    r"touchdowns?", r"premiership", r"knockout stage", r"title race", r"sports?\b", r"athletes?")
REAL_WORLD = _w(
    r"troops", r"soldiers?", r"army", r"armed forces", r"military", r"militar", r"government", r"police",
    r"junta", r"minist(?:er|ry)", r"parliament", r"president", r"missiles?", r"airstrikes?", r"shelling",
    r"rebels?", r"militants?", r"ceasefire", r"martial law")
SPORT_SENSITIVE = {"conflict", "politics", "society"}


def _counts(key: str, pat: re.Pattern, text: str) -> bool:
    if not pat.search(text):
        return False
    if key in SPORT_SENSITIVE and SPORT.search(text) and not REAL_WORLD.search(text):
        return False
    return True
# feed names (the part after the outlet id) that say what an article is about
FEED_HINTS = {"business": ("economy", "markets"), "economy": ("economy",), "markets": ("markets",),
              "finance": ("markets",), "money": ("markets",), "security": ("cyber",), "alerts": ("cyber",),
              "advisories": ("cyber",)}


def themes_of(texts: list[str], hints: list[tuple[str, ...]] | None = None) -> list[str]:
    """Themes for one story from its articles' English texts (one string per article) and feed hints."""
    n = len(texts)
    if not n:
        return []
    need = 1 if n <= 2 else max(2, -(-n // 4))
    out = []
    for key, (_, pat) in THEMES.items():
        hits = 0
        for k, t in enumerate(texts):
            hinted = bool(hints and k < len(hints) and key in hints[k])
            if hinted or _counts(key, pat, t or ""):
                hits += 1
        if hits >= need:
            out.append(key)
    return out


def run(con, s: dict | None = None, days: float = 3) -> int:
    """Tag every story seen in the last `days` days. Returns how many stories changed."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    rows = con.execute(
        "SELECT sa.story_id sid, st.themes old, s.id source_id, o.notes, "
        "COALESCE((SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1),"
        " CASE WHEN a.language='en' THEN a.headline END, '') || ' ' || "
        "COALESCE((SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='lead' ORDER BY t.made_at DESC LIMIT 1),"
        " CASE WHEN a.language='en' THEN substr(COALESCE(a.lead,''),1,300) END, '') txt "
        "FROM stories st JOIN story_articles sa ON sa.story_id=st.id JOIN articles a ON a.id=sa.article_id "
        "JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id "
        "WHERE st.status<>'merged' AND st.last_seen>=? AND a.wire_of IS NULL", (since,)).fetchall()
    by: dict[int, dict] = {}
    for r in rows:
        d = by.setdefault(r["sid"], {"old": r["old"], "texts": [], "hints": []})
        d["texts"].append(r["txt"] or "")
        feed = (r["source_id"] or "").split(".", 1)[-1]
        hint = FEED_HINTS.get(feed, ())
        notes = (r["notes"] or "").lower()
        if "central bank" in notes:
            hint = hint + ("markets", "economy")
        if "cyber" in notes:
            hint = hint + ("cyber",)
        d["hints"].append(hint)
    changed = 0
    with con:
        for sid, d in by.items():
            new = ",".join(themes_of(d["texts"], d["hints"])) or None
            if new != d["old"]:
                con.execute("UPDATE stories SET themes=? WHERE id=?", (new, sid))
                changed += 1
    return changed
