"""Company news for MarketMonitor: which companies a story is really about, what kind of news it is, and whether it
is good or bad for each company. MarketMonitor's "What happened next" page measures a share price after each kind
of company news, so these tags are kept for years (see KEEP_DAYS and trim.py).

1. Main subject, not a passing mention. A company is a story's `subject` when, after passing mentions are taken out
   of the text (see passing()), it is named
   - in the story's title, or
   - in at least a quarter of the story's articles, each naming it in its headline (original or English) or 2+
     times in its text (the kept full text, else headline and lead). One headline in a big story is not enough:
     "Week in politics: ...; Lutnick grilled on Nvidia" inside a 108-article Epstein story is a mention.
   Otherwise, if any article names it, it is a `mention` (MarketMonitor ignores these). Passing mentions are a brand
   used as a place or channel ("posted on X", "a video on YouTube", "a WhatsApp group") and a company named only as
   an example in a list ("tech giants such as Apple, Google and Meta"). A story about the brand itself still counts
   ("WhatsApp outage hits millions", "EU fines Facebook"). Brands belong to their owner through the names file
   (Facebook, Instagram and WhatsApp are names of company:META). A brand on its own (no owner name such as Meta
   or Zuckerberg in the article's headline or lead) needs a business word in the headline (outage, regulator,
   fined, lawsuit, new feature, rolls out, shares ...): "a fake bond circulates on WhatsApp" is not Meta news,
   "WhatsApp prepares new keyboard" is.
2. Type, from the headlines that name the company (else all headlines), first match in TYPES order wins.
3. Tone for that company: positive / negative / neutral (neither, or both), with a confidence 0-1. Keywords give a
   first answer at once; the local model reads the story when it has time and its answer replaces the keywords'
   (by = 'keywords' or 'ollama:<model>:company-v<n>'). Other apps get tone 'not_checked' until the model has read
   the story, so keyword guesses are never shown or counted there.

Rows live in company_news, one per story and company, with the story's title, start time and first article, so
they outlast trimming and a rebuild of stories (they are linked to the new story through that first article).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timedelta, timezone

log = logging.getLogger("newsdesk.company")

METHOD = 2            # bump when the subject rules change: every company story is looked at again
PROMPT_VERSION = 1
KEEP_DAYS = 1095      # stories with a company subject are not trimmed for this long (trim.py)
BATCH = 400           # stories looked at per run
TEXT_LEAST = 2        # times named in one article's text

TYPES = ["takeover", "profit_warning", "raised_forecast", "analyst_upgrade", "analyst_downgrade", "leadership",
         "buyback", "dividend", "legal", "job_cuts", "contract", "product", "results", "other"]
TONES = ["positive", "negative", "neutral"]

_GUIDE = r"(?:guidance|forecasts?|outlook|profit (?:forecast|guidance|outlook)|earnings (?:forecast|guidance|outlook))"
_TYPE_RX = {
    "takeover": r"takeovers?|take-?over|to acquire|acquir(?:es|ed|ing)|acquisition|merger|merg(?:e|es|ed|ing) with|"
                r"buy-?out|bids? for|agrees? to buy|deal to buy|to buy (?:\w+ ){0,3}(?:stake|company|firm|maker|group|business|rival)|"
                r"tender offer|counter-?offer|takeover offer",
    "profit_warning": rf"profit warning|warns? (?:on|of) (?:profits?|earnings|sales)|(?:cuts?|lowers?|slashes|trims?|reduces?|"
                      rf"downgrades?)(?: [\w-]+){{0,3}} {_GUIDE}|{_GUIDE} (?:cut|lowered|slashed)",
    "raised_forecast": rf"(?:raises?|lifts?|ups|boosts?|hikes?|increases?|upgrades?|ups)(?: [\w-]+){{0,3}} {_GUIDE}|{_GUIDE} (?:raised|lifted)",
    "analyst_upgrade": r"upgrade[sd]?|upgrading|raised to (?:buy|outperform|overweight)|price targets? (?:raised|lifted|hiked|increased)|"
                       r"(?:raises?|lifts?|hikes?) (?:\w+ )?price targets?",
    "analyst_downgrade": r"downgrade[sd]?|downgrading|cut to (?:sell|underperform|underweight|neutral|hold)|"
                         r"price targets? (?:cut|lowered|slashed|reduced)|(?:cuts?|lowers?|slashes) (?:\w+ )?price targets?",
    "leadership": r"CEO|chief executive|CFO|chief financial officer|chair(?:man|woman|person)?|steps? down|stepping down|"
                  r"resign(?:s|ed|ing|ation)?|appoint(?:s|ed|ment)?|names new|successor|ousted|quits?|to retire",
    "buyback": r"buy-?backs?|share repurchases?|repurchase",
    "dividend": r"dividends?",
    "legal": r"lawsuits?|sue[sd]?|suing|courts?|class action|fine[sd]?|fines|fining|probes?|probing|investigat\w*|"
             r"regulators?|regulatory|antitrust|charged|charges|settle(?:s|d|ment)|verdict|ruling|judge|indict\w*|"
             r"penalt\w*|watchdog|DOJ|SEC|FTC|ACCC|Commerce Commission|competition (?:authority|commission|watchdog)",
    "job_cuts": r"lay-?offs?|lay(?:s|ing)? off|laid off|job cuts?|jobs? (?:cuts|losses|to go)|cuts? [\d,]+ jobs|"
                r"(?:cut|cuts|axe|axes|shed|sheds|slash|slashes) (?:\w+ ){0,3}jobs|restructur\w*|redundanc\w*|workforce",
    "contract": r"contracts?|deals?|partnerships?|partners? with|wins? (?:\w+ )?orders?|orders? for|signs?|agreements?|"
                r"teams? up|tie-?up|alliance|supply (?:deal|pact)",
    "product": r"launch\w*|unveil\w*|approv\w*|introduc\w*|rolls? out|debut\w*|new model|reveals?",
    "results": r"results|earnings|quarterly|quarter|half-?year|full-?year|Q[1-4]|annual profit|net profit|"
               r"(?:first|second|third|fourth)-quarter|revenue|sales|beats? (?:\w+ )?(?:estimates|expectations|forecasts)|"
               r"miss(?:es|ed)? (?:\w+ )?(?:estimates|expectations|forecasts)",
}
TYPE_RX = [(k, re.compile(rf"(?<!\w)(?:{v})(?!\w)", re.I)) for k, v in _TYPE_RX.items()]
TAKEOVER_VERB = re.compile(r"(?<!\w)(?:to acquire|acquir(?:es|ed|ing)|agrees? to buy|deal to buy|to buy|bids? for|"
                           r"takeover (?:bid|offer) for|offer for|swoops? on|buys?|bought)(?!\w)", re.I)

POSITIVE = re.compile(
    r"(?<!\w)(?:ris(?:e|es|en|ing)|rose|jump(?:s|ed)?|soar(?:s|ed|ing)?|surg(?:e|es|ed|ing)|beat(?:s|ing)?|tops|topped|"
    r"wins?|won|upgrade[sd]?|record (?:profit|high|sales|revenue|results)|gain(?:s|ed)?|climb(?:s|ed)?|rall(?:y|ies|ied)|"
    r"boost(?:s|ed)?|approv(?:al|als|es|ed)|buy-?backs?|strong(?:er)?|higher|outperform\w*|special dividend|"
    r"(?:raises?|lifts?|hikes?|increases?) (?:\w+ ){0,2}(?:dividend|guidance|forecast|outlook)|cleared|"
    r"dismiss(?:es|ed)|takeover (?:bid|offer|approach)|snaps? up|lands?|secures?)(?!\w)", re.I)
NEGATIVE = re.compile(
    r"(?<!\w)(?:fall(?:s|en|ing)?|fell|slump(?:s|ed)?|plung(?:e|es|ed)|tumbl(?:e|es|ed)|drop(?:s|ped)?|sink(?:s)?|sank|"
    r"slid(?:e|es)?|miss(?:es|ed)?|warn(?:s|ed|ing)?|cuts?|probes?|fine[sd]?|sue[sd]?|suing|lawsuits?|recall(?:s|ed)?|"
    r"outages?|breach(?:es)?|hack(?:s|ed)?|downgrade[sd]?|lay-?offs?|job cuts|loss(?:es)?|weak(?:er|ness)?|halt(?:s|ed)?|"
    r"ban(?:s|ned)?|investigat\w*|charged|crash(?:es|ed)?|scandal|resign(?:s|ed)?|ousted|quits?|abrupt(?:ly)?|"
    r"sudden(?:ly)?|sell-?off|slow(?:s|ed|down)?|delay(?:s|ed)?|block(?:s|ed)?|reject(?:s|ed)?|fraud|bankrupt\w*|"
    r"default(?:s|ed)?|struggl\w*|accus\w*|boycott\w*|impairment|write-?downs?|smuggl\w*|antitrust|flaws?|"
    r"vulnerabilit\w*|under attack|shortfall|plunge|lowest)(?!\w)", re.I)
TYPE_TONE = {"profit_warning": "negative", "raised_forecast": "positive", "analyst_upgrade": "positive",
             "analyst_downgrade": "negative", "buyback": "positive", "legal": "negative", "job_cuts": "negative",
             "contract": "positive"}

# --- passing mentions ----------------------------------------------------------------------------------------
PLATFORMS = ["Facebook", "Instagram", "WhatsApp", "Messenger", "X", "Twitter", "TikTok", "YouTube", "Telegram",
             "Snapchat", "LinkedIn", "Reddit", "WeChat", "Weibo", "Discord", "Signal", "Twitch", "Bluesky", "Threads",
             "Truth Social", "Spotify", "Netflix", "Google", "Google Play", "Amazon", "Amazon Prime", "Prime Video",
             "App Store", "Apple Podcasts", "Zoom", "Substack", "Gmail", "Disney+", "Roblox", "Steam", "Kick"]
SOCIAL = ["Facebook", "Instagram", "WhatsApp", "Messenger", "X", "Twitter", "TikTok", "YouTube", "Telegram",
          "Snapchat", "LinkedIn", "Reddit", "WeChat", "Weibo", "Discord", "Signal", "Twitch", "Bluesky", "Threads",
          "Truth Social", "Kick"]
_P = "|".join(re.escape(p) for p in sorted(PLATFORMS, key=len, reverse=True))
_S = "|".join(re.escape(p) for p in sorted(SOCIAL, key=len, reverse=True))
_CHANNEL = (r"post(?:s|ed|ing)?|shar(?:e|es|ed|ing)|circulat\w*|viral|wr(?:ote|ites|iting|itten)|sa(?:id|ys|ying)|"
            r"announc\w*|upload\w*|stream\w*|live|livestream\w*|broadcast\w*|publish\w*|appear\w*|seen|watch\w*|"
            r"videos?|clips?|photos?|images?|messages?|comments?|statements?|tweet\w*|chat\w*|spread\w*|ads?|advert\w*|"
            r"footage|content|available|air(?:s|ed|ing)?|premier\w*|releas\w*|sell\w*|sold|bought|buy|order\w*|"
            r"search\w*|found|scams?|fraud\w*|wrote|replied|reply|pages?|groups?|channels?|followers|went|go(?:es|ne)? live|"
            r"podcast\w*|episodes?|series|show|film|movie|song|music|available|exclusive\w*|send|sent|reads?|told")
# a channel word, up to three words, then on/via/... and the platform
P_CHANNEL = re.compile(rf"(?<!\w)(?:{_CHANNEL})(?:\W+\w+){{0,3}}?\W+(?:on|via|through|over|onto|across|in|to)\s+"
                       rf"(?:(?:the|a|an|his|her|their|its|our|my|your)\s+)?(?P<b>{_P})(?:'s)?(?!\w)", re.I)
# via/through a platform always, on a social platform unless it is the target ("crack down on TikTok")
P_VIA = re.compile(rf"(?<!\w)(?:via|through)\s+(?:(?:the|a|an|his|her|their|its)\s+)?(?P<b>{_P})(?!\w)")
# "on" in other languages too (por WhatsApp, en Facebook, через Telegram)
_ON = r"on|por|en|vía|pelo|pela|no|na|nos|nas|sur|auf|über|per|su|tramite|via|через|в|во|на|у|di|lewat|melalui"
_SOC = r"(?:social media|social network|media sosial|red(?:es)? social(?:es)?|réseaux? sociaux?|rede social|соцсет\w*)"
P_ON = re.compile(rf"(?:(?<!\w)(?P<w>\w+(?:\s+\w+)?)\s+|(?:^|(?<=[.!?:;]\s)))(?:{_ON})\s+"
                  rf"(?:(?:the|a|an|his|her|their|its|el|la|o|a|le|les|der|die|das|den|dem)\s+)?(?:{_SOC}\s+)?"
                  rf"(?P<b>{_S})(?!\w)", re.I)
TARGET = re.compile(r"(?<!\w)(?:crack(?:s|ed|ing)? down|crackdown|pressure|bans?|banned|tariffs?|probes?|investigations?|"
                    r"fines?|fined|ruling|rules?|lawsuits?|case|attacks?|war|focus|bets?|betting|stakes?|deal|talks|"
                    r"sanctions?|restrictions?|limits?|hearing|vote|report|outages?|news|update|spotlight|squeeze|"
                    r"demands?|charges?|claims?|views?|verdict|decision|order|orders|blocks?|shuts?|turns?|turned|"
                    r"hits?|sues?|sued|calls?|call|takes?|took|moves?|spends?|spent|cuts?|backs?|down|out)$", re.I)
# a platform's own things: "a Facebook post", "a WhatsApp group", "YouTube channel"
P_THING = re.compile(rf"(?<!\w)(?P<b>{_P})\s+(?i:posts?|pages?|groups?|messages?|chats?|accounts?|videos?|live|"
                     r"livestreams?|channels?|reels?|clips?|threads?|profiles?|stories|story|status|links?|handles?|"
                     r"influencers?|creators?|ads?|adverts?|users? said|voice notes?|broadcasts?|series|shows?|films?|"
                     r"stories|status(?:es)?|logo)(?!\w)")
# the platform's own things named first: "a live Facebook", "siaran langsung Facebook", "un direct sur Facebook"
P_THING_BEFORE = re.compile(rf"(?i:live|livestream|direct|en vivo|ao vivo|siaran langsung|posts?|publica\w*|v[ií]deos?|"
                            rf"grupos?|groupes?|páginas?|cuentas?|comptes?|perfil|status|stories)\s+(?:(?i:de|of|on|do|da)\s+)?"
                            rf"(?P<b>{_S})(?!\w)")
# several of one owner's brands in a row ("Facebook, Instagram and WhatsApp") count once: the rest are blanked
_JOIN = r"(?:\s*,\s*(?:(?:and|or|y|e|et|und|и|dan|ou|o)\s+)?|\s+(?:and|or|y|e|et|und|и|dan|ou|o)\s+|\s*/\s*|\s*-\s*)"
P_BRANDS = re.compile(rf"(?<!\w)(?:{_P})(?P<rest>(?:{_JOIN}(?:{_P}))+)(?!\w)")
# a company named only as an example in a list: "such as Apple, Google and Meta"
_ITEM = r"[A-Z][\w&.'+-]*(?:\s+[A-Z][\w&.'+-]*){0,3}"
P_LIST = re.compile(rf"(?<!\w)(?:such as|including|like|among them|for example,?|e\.g\.,?)\s+"
                    rf"(?P<list>{_ITEM}(?:\s*,\s*{_ITEM})*(?:,?\s+(?:and|or)\s+{_ITEM})|{_ITEM}(?:\s*,\s*{_ITEM})+)")


def _blank(text: str, a: int, b: int) -> str:
    return text[:a] + " " * (b - a) + text[b:]


def passing(text: str) -> str:
    """The text with passing mentions blanked out (same length, so positions still hold)."""
    if not text:
        return text or ""
    out = text
    for m in P_BRANDS.finditer(text):
        out = _blank(out, m.start("rest"), m.end("rest"))
    for rx in (P_CHANNEL, P_VIA, P_THING, P_THING_BEFORE):
        for m in rx.finditer(text):
            out = _blank(out, m.start("b"), m.end("b"))
    for m in P_ON.finditer(text):
        if not (m.group("w") and TARGET.search(m.group("w"))):
            out = _blank(out, m.start("b"), m.end("b"))
    for m in P_LIST.finditer(text):
        out = _blank(out, m.start("list"), m.end("list"))
    return out


# a brand alone (WhatsApp, Instagram ...) makes its owner the subject only beside one of these in the headline
BUSINESS = re.compile(
    r"(?<!\w)(?:outages?|down for|went down|goes down|regulat\w*|watchdogs?|fine[sd]?|fines|penalt\w*|lawsuits?|sue[sd]?|suing|"
    r"court|antitrust|probes?|investigat\w*|ban(?:s|ned)?|new (?:\w+ ){0,2}(?:features?|tools?|options?|functions?|"
    r"keyboards?|buttons?|designs?|look|settings?|apps?|versions?|limits?|rules?|polic(?:y|ies)|AI|chatbots?|subscriptions?)|"
    r"features?|rolls? out|rolling out|launch\w*|unveil\w*|introduc\w*|prepar(?:es|ing)|tests?|testing|updates?|"
    r"shares|stock|investors?|revenue|profits?|earnings|advertis\w*|subscribers?|users|accounts? (?:ban|suspen)\w*|"
    r"privacy|data (?:breach|leak)|breach|hack(?:s|ed)?|encryption|teens?|children|minors|age (?:checks?|verification)|"
    r"parent company|owner|acquir\w*|EU|European Commission)(?!\w)", re.I)
# people who stand for a company the way its name does
OWNER_WORDS = {"company:META": ["Zuckerberg"], "company:GOOGL": ["Pichai"], "company:GOOG": ["Pichai"]}
_SOCIAL_LOWER = {b.lower() for b in SOCIAL}


def brands_of(con) -> dict[str, tuple[re.Pattern, re.Pattern | None]]:
    """Per company with platform brands among its names: (brand pattern, owner pattern or None)."""
    out: dict[str, tuple] = {}
    for eid, name in con.execute("SELECT id, name FROM entities WHERE kind='company'"):
        names = [r[0] for r in con.execute("SELECT DISTINCT name FROM entity_names WHERE entity_id=?", (eid,))]
        brands = [n for n in names if n.lower() in _SOCIAL_LOWER and n.lower() != (name or "").lower()]
        if not brands:
            continue
        own = [n for n in names if n.lower() not in _SOCIAL_LOWER and len(n) >= 3] + OWNER_WORDS.get(eid, [])
        b = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(x) for x in sorted(set(brands), key=len, reverse=True)) + r")(?:'s)?(?!\w)", re.I)
        o = (re.compile(r"(?<!\w)(?:" + "|".join(re.escape(x) for x in sorted(set(own), key=len, reverse=True)) + r")(?!\w)")
             if own else None)
        out[eid] = (b, o)
    return out


def brand_only(rule: tuple | None, head: str, lead: str | None) -> bool:
    """True when a headline names the company only through a platform brand, with no owner name in the headline or
    lead and no business word in the headline (so it is not news about the company)."""
    if not rule:
        return False
    b, o = rule
    if not b.search(head):
        return False
    if o and (o.search(head) or o.search(lead or "")):
        return False
    return not BUSINESS.search(b.sub(" ", head))


# --- tagging ---------------------------------------------------------------------------------------------------

def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def need(n: int) -> int:
    """Articles that must name the company (headline, or 2+ times in the text): a quarter of the story's, at least 1."""
    return max(1, -(-n // 4))


def method_key(con) -> str:
    """Changes with METHOD and with the company names (so a new names file looks at every story again)."""
    rows = con.execute("SELECT e.id, e.rules, e.tickers, group_concat(n.language||':'||n.name, '|') FROM entities e "
                       "LEFT JOIN entity_names n ON n.entity_id=e.id WHERE e.kind='company' GROUP BY e.id ORDER BY e.id")
    h = hashlib.sha1(json.dumps([list(r) for r in rows]).encode()).hexdigest()[:10]
    return f"{METHOD}:{h}"


def pending(con, key: str, limit: int = BATCH) -> list[int]:
    """Stories with a company named in an article that were not looked at since they last changed."""
    return [r[0] for r in con.execute(
        "SELECT DISTINCT sa.story_id FROM mentions m JOIN entities e ON e.id=m.entity_id AND e.kind='company' "
        "JOIN story_articles sa ON sa.article_id=m.article_id JOIN stories st ON st.id=sa.story_id "
        "WHERE st.status<>'merged' AND NOT EXISTS (SELECT 1 FROM company_news cn WHERE cn.story_id=st.id "
        "AND cn.articles=st.articles AND cn.method=?) ORDER BY st.last_seen DESC LIMIT ?", (key, limit))]


def _articles(con, sid: int) -> list[dict]:
    return [dict(r) for r in con.execute(
        "SELECT a.id, a.headline, a.lead, a.body, a.language, a.seen_at, "
        "(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1) en_h, "
        "(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='lead' ORDER BY t.made_at DESC LIMIT 1) en_l "
        "FROM story_articles sa JOIN articles a ON a.id=sa.article_id WHERE sa.story_id=? ORDER BY a.seen_at, a.id", (sid,))]


def judge(finder, arts: list[dict], candidates: set[str], n: int | None = None, title: str | None = None,
          brands: dict | None = None) -> dict[str, dict]:
    """Per candidate company: role, why, the headlines that name it (with where in them). n = story size."""
    n = n or len(arts)
    brands = brands or {}
    out: dict[str, dict] = {e: {"role": "mention", "why": "passing", "heads": [], "text": 0, "arts": 0, "in_title": False}
                            for e in candidates}
    for a in arts:
        whole = f"{a['headline']}\n{a['lead'] or ''}\n{a['body'] or ''}\n{a['en_h'] or ''}\n{a['en_l'] or ''}"
        named_here: set[str] = set()
        for h, lang, lead in ((a["headline"], a["language"], a["lead"]), (a["en_h"], "en", a["en_l"] or a["lead"])):
            if not h:
                continue
            at: dict = {}
            # names in the headline; context and exclude words are looked for in the whole article
            got = finder.find(passing(h), lang, rules=False, at=at, short_brackets=False)
            got = {e: k for e, k in got.items() if e in candidates and finder.rules_ok(e, f"{h}\n{whole}")
                   and not brand_only(brands.get(e), h, lead)}
            for e in got:
                named_here.add(e)
                if not any(x[0] == h for x in out[e]["heads"]):
                    out[e]["heads"].append((h, at[e], lang))
                if title and h == title:
                    out[e]["in_title"] = True
        text = a["body"] or f"{a['headline']}\n{a['lead'] or ''}"
        got = finder.find(passing(text), a["language"], short_brackets=False)
        if a["en_h"] and not a["body"]:
            en = finder.find(passing(f"{a['en_h']}\n{a['en_l'] or ''}"), "en", short_brackets=False)
            got = {e: max(got.get(e, 0), en.get(e, 0)) for e in set(got) | set(en)}
        for e in candidates & {e for e, k in got.items() if k >= TEXT_LEAST}:
            # a brand's own text counts only when the headline is about the company or names the owner
            if e in brands and e not in named_here and brand_only(brands[e], a["en_h"] or a["headline"] or "",
                                                                  f"{a['en_l'] or a['lead'] or ''}\n{a['body'] or ''}"):
                continue
            out[e]["text"] += 1
            named_here.add(e)
        for e in named_here:
            out[e]["arts"] += 1
    for e, d in out.items():
        if d["in_title"]:
            d["role"], d["why"] = "subject", "headline"
        elif d["arts"] >= need(n):
            d["role"], d["why"] = "subject", ("headline" if d["heads"] else "text")
    return out


# an upgrade or downgrade is an analyst's (or a rating agency's) only beside one of these
ANALYST = re.compile(r"(?<!\w)(?:analysts?|ratings?|rated|to (?:strong )?(?:buy|sell|hold|neutral|outperform|underperform|"
                     r"overweight|underweight|equal-?weight)|price targets?|stock|shares|brokers?|Moody'?s|S&P|Fitch|"
                     r"Goldman|Morgan Stanley|JPMorgan|Citi|UBS|Barclays|Jefferies|Bernstein|Macquarie|Jarden|Forsyth Barr|"
                     r"credit|outlook)(?!\w)", re.I)


def news_type(heads: list[str]) -> str:
    for k, rx in TYPE_RX:
        for h in heads:
            if rx.search(h) and (not k.startswith("analyst_") or ANALYST.search(h)):
                return k
    return "other"


def keyword_tone(kind: str, heads: list[tuple], lead: str | None, others: int = 0) -> tuple[str, float]:
    """(tone, confidence) from words. heads = (headline, where the company is named in it)."""
    pos = sum(len(POSITIVE.findall(h)) for h, _ in heads)
    neg = sum(len(NEGATIVE.findall(h)) for h, _ in heads)
    if not pos and not neg and lead:
        pos, neg = len(POSITIVE.findall(lead[:400])), len(NEGATIVE.findall(lead[:400]))
    base = TYPE_TONE.get(kind)
    if kind == "takeover":
        # the target usually rises, the buyer is neutral: the company named after "to buy" is the target
        target = any((m := TAKEOVER_VERB.search(h)) and at > m.start() for h, at in heads)
        buyer = any((m := TAKEOVER_VERB.search(h)) and at < m.start() for h, at in heads)
        if target and not buyer:
            return "positive", 0.6
        if buyer and not target:
            return "neutral", 0.5
        return "neutral", 0.35
    if kind == "legal" and re.search(r"(?<!\w)(?:wins?|won|cleared|dismiss\w*|overturn\w*|acquitted)(?!\w)",
                                     " ".join(h for h, _ in heads), re.I):
        return "positive", 0.5
    if kind == "leadership" and not neg:
        return "neutral", 0.45
    if pos > neg:
        tone = "positive"
    elif neg > pos:
        tone = "negative"
    else:
        tone = base or "neutral"
        return tone, (0.45 if base else 0.3)
    conf = 0.45 + 0.05 * min(3, abs(pos - neg)) + (0.1 if base == tone else 0)
    return tone, round(min(conf, 0.65), 2)


def tag(con, sids: list[int], key: str | None = None) -> int:
    """Look at these stories again with the keyword rules. A model's type and tone stay until the model reads the
    story again (see waiting). Returns stories looked at."""
    from newsdesk import fastpath
    if not sids:
        return 0
    finder = fastpath.others_finder(con)
    key = key or method_key(con)
    companies = {r[0]: r[1] for r in con.execute("SELECT id, name FROM entities WHERE kind='company'")}
    brands = brands_of(con)
    stamp = _iso(datetime.now(timezone.utc))
    done = 0
    for sid in sids:
        st = con.execute("SELECT id, title, articles, first_seen, started_at, status FROM stories WHERE id=?", (sid,)).fetchone()
        if not st or st["status"] == "merged":
            continue
        arts = _articles(con, sid)
        if not arts:
            continue
        ids = [a["id"] for a in arts]
        cand = set()
        for part in _chunks(ids):
            cand |= {r[0] for r in con.execute(
                f"SELECT DISTINCT entity_id FROM mentions WHERE article_id IN ({','.join('?' * len(part))})", part)
                if r[0] in companies}
        got = judge(finder, arts, cand, len(arts), st["title"], brands)
        old = {r["entity_id"]: dict(r) for r in con.execute("SELECT * FROM company_news WHERE story_id=?", (sid,))}
        lead = next((a["en_l"] or a["lead"] for a in arts if a["lead"]), None)
        all_heads = [a["en_h"] or a["headline"] for a in arts if a["headline"]]
        with con:
            con.execute("DELETE FROM company_news WHERE story_id=? AND entity_id NOT IN (%s)" %
                        ",".join("?" * len(got)) if got else "DELETE FROM company_news WHERE story_id=?",
                        (sid, *got) if got else (sid,))
            for e, d in got.items():
                heads = [(h, at) for h, at, lang in d["heads"] if lang == "en"] or [(h, at) for h, at, _ in d["heads"]]
                kind = news_type([h for h, _ in heads] or all_heads)
                tone, conf = keyword_tone(kind, heads, lead)
                by = "keywords"
                o = old.get(e)
                if o and (o["by"] or "").startswith("ollama:") and o["role"] == d["role"] == "subject":
                    kind, tone, conf, by = o["type"], o["tone"], o["confidence"], o["by"]   # the model's answer stays
                con.execute(
                    "INSERT INTO company_news(story_id, entity_id, role, why, type, tone, confidence, by, title, started_at, "
                    "anchor_article, articles, model_articles, method, made_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(story_id, entity_id) DO UPDATE SET role=excluded.role, why=excluded.why, type=excluded.type, "
                    "tone=excluded.tone, confidence=excluded.confidence, by=excluded.by, title=excluded.title, "
                    "started_at=excluded.started_at, anchor_article=excluded.anchor_article, articles=excluded.articles, "
                    "method=excluded.method, made_at=excluded.made_at",
                    (sid, e, d["role"], d["why"], kind, tone, conf, by, st["title"], st["started_at"] or st["first_seen"],
                     ids[0], st["articles"], o["model_articles"] if o else None, key, stamp))
            # story_entities holds only the subjects for companies
            con.execute("DELETE FROM story_entities WHERE story_id=? AND entity_id IN (SELECT id FROM entities WHERE kind='company')",
                        (sid,))
            con.executemany("INSERT OR REPLACE INTO story_entities(story_id, entity_id, articles) VALUES (?,?,?)",
                            [(sid, e, max(len(d["heads"]), d["text"], 1)) for e, d in got.items() if d["role"] == "subject"])
        done += 1
    return done


def subjects(con, sid: int) -> dict[str, int]:
    """Company subjects of a story (from company_news), for entities.refresh_stories."""
    return {r[0]: 1 for r in con.execute("SELECT entity_id FROM company_news WHERE story_id=? AND role='subject'", (sid,))}


def _chunks(xs: list, n: int = 900):
    for i in range(0, len(xs), n):
        yield xs[i:i + n]


def follow_merges(con) -> int:
    """Rows of stories merged into others: the kept story is looked at again (its article count changed), so the
    old rows go, unless the kept story has none yet for that company (then they move, keeping a model's answer)."""
    rows = con.execute("SELECT cn.id, cn.entity_id, st.merged_into FROM company_news cn JOIN stories st ON st.id=cn.story_id "
                       "WHERE st.status='merged' AND st.merged_into IS NOT NULL").fetchall()
    with con:
        for r in rows:
            if con.execute("SELECT 1 FROM company_news WHERE story_id=? AND entity_id=?", (r["merged_into"], r["entity_id"])).fetchone():
                con.execute("DELETE FROM company_news WHERE id=?", (r["id"],))
            else:
                con.execute("UPDATE company_news SET story_id=?, articles=-1 WHERE id=?", (r["merged_into"], r["id"]))
    return len(rows)


def unlink_all(con) -> None:
    """Before stories are made again: keep the rows, without their story (see relink)."""
    con.execute("UPDATE company_news SET story_id=NULL")


def relink(con) -> int:
    """After stories were made again: find each row's story through its first article."""
    with con:
        con.execute("UPDATE company_news SET articles=-1, story_id=(SELECT sa.story_id FROM story_articles sa "
                    "JOIN stories st ON st.id=sa.story_id AND st.status<>'merged' WHERE sa.article_id=company_news.anchor_article "
                    "LIMIT 1) WHERE story_id IS NULL")
        # two old rows can land on one new story: keep the one a model read, else the first
        con.execute("DELETE FROM company_news WHERE story_id IS NOT NULL AND id NOT IN (SELECT MIN(id) FROM company_news "
                    "WHERE story_id IS NOT NULL GROUP BY story_id, entity_id)")
    return con.execute("SELECT COUNT(*) FROM company_news WHERE story_id IS NOT NULL").fetchone()[0]


def run(con, s: dict | None = None) -> int:
    """The keyword pass (part of the entities step): every story waiting, newest first, a batch at a time."""
    s = s or {}
    if not s.get("company_news_on", True):
        return 0
    from newsdesk import fastpath
    fastpath.finder(con)          # names saved first, so the key below is the one tag() works with
    from newsdesk import entities
    if entities.retagging():      # names changed: wait until the articles are tagged again, keeping today's answers
        return 0
    follow_merges(con)
    key = method_key(con)
    return tag(con, pending(con, key), key)


# --- the local model -------------------------------------------------------------------------------------------

SYSTEM = """You judge company news for a stock market tool. You get one news story (its headlines and first paragraph, in English) and the companies it is about.

For each company, return JSON only:
{"companies": [{"ticker": "<as given>", "type": "<one of: TYPES>", "tone": "<positive|negative|neutral>", "confidence": <0 to 1>}]}

Type: what kind of company news this is for that company, the first that fits in this order: takeover (takeover, merger, buyout, bid, agrees to buy), profit_warning (profit warning, cuts guidance or forecast), raised_forecast (raises guidance or forecast), analyst_upgrade, analyst_downgrade, leadership (CEO, chair, CFO leaves or is appointed), buyback, dividend, legal (lawsuit, court, fine, probe, regulator), job_cuts, contract (contract, deal, partnership, order won), product (launch, unveils, approval), results (results, earnings), other.

Tone: is the news good or bad for THAT company's share price, not the general mood?
- positive: beat expectations, raised forecast, won a contract, analyst upgrade, a takeover bid for it (the target usually rises), buyback, dividend raised, approval.
- negative: profit warning, missed expectations, downgrade, lawsuit or fine, job cuts after weak sales, recall, the boss leaves suddenly, outage, data breach.
- neutral: neither, or both.
Judge from the headlines first, then the first paragraph. In a takeover the target is usually positive and the buyer neutral or negative. One story can be good for one company and bad for another (a contract won from a rival).
Confidence: how sure you are of the tone, 0 to 1. Use the tickers you were given."""


def by_tag(model: str) -> str:
    return f"ollama:{model}:company-v{PROMPT_VERSION}"


def waiting(con, limit: int) -> list[int]:
    """Stories with a company subject that the model has not read, or that grew by half since it did."""
    return [r[0] for r in con.execute(
        "SELECT cn.story_id FROM company_news cn JOIN stories st ON st.id=cn.story_id WHERE cn.role='subject' "
        "AND st.status<>'merged' AND (cn.model_articles IS NULL OR st.articles>=cn.model_articles*1.5+1) "
        "GROUP BY cn.story_id ORDER BY MAX(st.last_seen) DESC LIMIT ?", (limit,))]


def ask(client, url: str, model: str, heads: list[str], lead: str | None, firms: list[dict], think=None) -> dict:
    from newsdesk import translate
    user = json.dumps({"headlines": heads[:10], "first_paragraph": (lead or "")[:700],
                       "companies": [{"ticker": f["ticker"], "name": f["name"]} for f in firms]}, ensure_ascii=False)
    text = translate.chat_json(client, url, model, SYSTEM.replace("TYPES", ", ".join(TYPES)), user, think=think)
    return parse(text, {f["ticker"] for f in firms})


def parse(text: str, tickers: set[str]) -> dict[str, dict]:
    try:
        got = json.loads(text)
    except ValueError:
        return {}
    out = {}
    for c in (got.get("companies") if isinstance(got, dict) else None) or []:
        if not isinstance(c, dict) or str(c.get("ticker")) not in tickers:
            continue
        kind = c.get("type") if c.get("type") in TYPES else None
        tone = c.get("tone") if c.get("tone") in TONES else ("neutral" if c.get("tone") == "mixed" else None)
        try:
            conf = max(0.0, min(1.0, float(c.get("confidence"))))
        except (TypeError, ValueError):
            conf = 0.6
        if kind and tone:
            out[str(c["ticker"])] = {"type": kind, "tone": tone, "confidence": round(conf, 2)}
    return out


def run_model(con, s: dict, client=None) -> int:
    """The heavy step: the local model reads waiting company stories (idle time; waits while the GPU is lent out)."""
    from newsdesk import gpu, translate
    if not s.get("company_news_on", True) or not s.get("company_model_on", True) or gpu.paused():
        return 0
    import httpx
    url = s.get("ollama_url", "http://127.0.0.1:11434").rstrip("/")
    own = client is None
    client = client or httpx.Client()
    done = 0
    try:
        model = translate.pick_model(client, url, s.get("company_model", "") or s.get("events_model", "")
                                     or s.get("translate_model", ""))
        if not model:
            return 0
        by = by_tag(model)
        for sid in waiting(con, int(s.get("company_per_run", 40))):
            arts = _articles(con, sid)
            st = con.execute("SELECT articles FROM stories WHERE id=?", (sid,)).fetchone()
            rows = con.execute("SELECT cn.entity_id, e.name, e.tickers, e.rules FROM company_news cn JOIN entities e ON "
                               "e.id=cn.entity_id WHERE cn.story_id=? AND cn.role='subject'", (sid,)).fetchall()
            if not arts or not rows:
                continue
            firms = [{"eid": r[0], "name": r[1], "ticker": r[0].split(":", 1)[1]} for r in rows]
            heads, seen = [], set()
            for a in arts:
                h = a["en_h"] or a["headline"]
                if h and h not in seen:
                    seen.add(h)
                    heads.append(h)
            lead = next((a["en_l"] or a["lead"] for a in arts if a["lead"]), None)
            try:
                with gpu.GUARD.using(client, model, "chat", url):
                    got = ask(client, url, model, heads, lead, firms, think=translate.think_setting(s, "company_think", False))
            except gpu.Paused:
                break
            except Exception as exc:
                log.warning("Company news stopped: %s", exc)
                break
            stamp = _iso(datetime.now(timezone.utc))
            with con:
                for f in firms:
                    g = got.get(f["ticker"])
                    if g:
                        con.execute("UPDATE company_news SET type=?, tone=?, confidence=?, by=?, model_articles=?, made_at=? "
                                    "WHERE story_id=? AND entity_id=?",
                                    (g["type"], g["tone"], g["confidence"], by, st["articles"], stamp, sid, f["eid"]))
                    else:   # not answered: keep the keywords' answer, do not ask again until the story grows
                        con.execute("UPDATE company_news SET model_articles=? WHERE story_id=? AND entity_id=?",
                                    (st["articles"], sid, f["eid"]))
            done += 1
    finally:
        if own:
            client.close()
    return done


# --- reading -----------------------------------------------------------------------------------------------------

NOT_CHECKED = "not_checked"


def shown(by: str | None, tone: str | None, conf) -> tuple:
    """(tone, confidence, by) as other apps get them: keyword guesses are 'not_checked' until the model reads the story."""
    if (by or "").startswith("ollama:"):
        return tone, conf, "model"
    return NOT_CHECKED, None, "keywords"


def for_story(con, sid: int) -> list[dict]:
    """The company_news list MarketMonitor reads on each story: subjects first."""
    return [{"entity": r["entity_id"], "role": r["role"], "type": r["type"],
             **dict(zip(("tone", "confidence", "by"), shown(r["by"], r["tone"], r["confidence"])))}
            for r in con.execute("SELECT entity_id, role, type, tone, confidence, by FROM company_news WHERE story_id=? "
                                 "ORDER BY role='mention', entity_id", (sid,))]


def keep_ids_sql(now: datetime | None = None) -> tuple[str, tuple]:
    """SQL for story ids trimming leaves alone: a company subject that started in the last KEEP_DAYS."""
    since = _iso((now or datetime.now(timezone.utc)) - timedelta(days=KEEP_DAYS))
    return ("SELECT story_id FROM company_news WHERE role='subject' AND story_id IS NOT NULL AND started_at>=?", (since,))


def counts(con, days: float = 30) -> dict:
    since = _iso(datetime.now(timezone.utc) - timedelta(days=days))
    r = con.execute("SELECT SUM(role='subject') subjects, SUM(role='mention') mentions, SUM(role='subject' AND by LIKE 'ollama:%') "
                    "by_model, MIN(started_at) oldest FROM company_news WHERE started_at>=?", (since,)).fetchone()
    return dict(r)
