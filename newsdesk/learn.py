"""People, organisations, places and named things learned from the news, each matched to one real item with details.

1. collect: the events step already pulls out who acted, who was acted on, who said each claim and who says
   something will happen. Those names (with any title in front or after: "Defence Minister Jane Example") are
   counted per story in names_seen. No new model work.
2. candidates: a name named in CAND_STORIES+ stories that together have CAND_OUTLETS+ outlets in CAND_DAYS. Country
   names, outlets and names the name files already list are left out.
3. lookup (weekly, one batched Wikidata query per LOOKUP_BATCH names, polite, stops at the first refusal): items
   whose label or alias is the name. When several share it, the one whose country fits the stories' countries
   wins, then the best known (most Wikipedia pages). Its kind comes from Wikidata: a human is a person, something
   with a description like party, army or company is an organisation, a law, treaty, operation, storm or weapon is
   a named thing, and anything else with a spot on the map is a place (setting learn_kinds).
   Details: short description, born, countries, positions held (with years), party, employer, Wikipedia page.
4. unmatched names stay out unless KEEP_OUTLETS+ outlets named them over KEEP_DAYS+ days (public figures only:
   a victim named once never gets a page). Those keep what the news calls them.
5. tagging: every learned entity goes into state/learned_entities.json, read with the name files, so articles
   are tagged with it in every language (the monthly Wikidata names step adds other languages).

Fixes from the Desk (via tidyups requests): not this person (the name is never matched again), pick another
Wikidata item, or merge two into one.
"""

from __future__ import annotations

import json
import logging
import math
import re
import unicodedata
from datetime import datetime, timedelta, timezone

from newsdesk import config

log = logging.getLogger(__name__)

CAND_DAYS = 30
CAND_STORIES = 2
CAND_OUTLETS = 3
KEEP_OUTLETS = 5
KEEP_DAYS = 14
LOOKUP_EVERY_DAYS = 7
LOOKUP_AGAIN_DAYS = 90     # a name with no match is asked again after this long
LOOKUP_BATCH = 50
LOOKUP_MAX = 300
MIN_LINKS = 3              # Wikidata items on fewer Wikipedias are too obscure to trust a name match
KINDS = ("person", "org", "place", "thing")

TITLES = {
    "president", "vice", "prime", "minister", "deputy", "foreign", "defence", "defense", "finance", "interior", "health",
    "secretary", "chancellor", "king", "queen", "prince", "princess", "crown", "emperor", "general", "gen", "gen.",
    "lt", "lt.", "col", "col.", "colonel", "major", "maj", "captain", "capt", "admiral", "commander", "chief", "ceo",
    "chair", "chairman", "chairwoman", "governor", "senator", "sen", "sen.", "rep", "rep.", "representative", "mayor",
    "spokesman", "spokeswoman", "spokesperson", "ambassador", "envoy", "leader", "pope", "sheikh", "dr", "dr.", "mr",
    "mr.", "mrs", "mrs.", "ms", "ms.", "judge", "justice", "attorney", "speaker", "head", "founder", "director",
    "former", "acting", "opposition", "supreme", "us", "u.s.", "uk", "un", "eu", "state", "national", "security",
    "adviser", "advisor", "mp", "mep", "cardinal", "archbishop", "bishop", "imam", "ayatollah", "sir", "dame", "lord",
    "lady", "commissioner", "officer", "economy", "trade", "energy", "army", "military", "police", "party",
}
ORG_WORDS = re.compile(
    r"\b(party|army|forces|force|ministry|department|council|bank|group|inc|ltd|corp|corporation|company|agency|"
    r"organi[sz]ation|union|front|movement|brigades?|committee|court|parliament|congress|senate|government|police|"
    r"guard|navy|command|authority|commission|office|fund|institute|university|association|federation|alliance|"
    r"coalition|cartel|network|militia|battalion|regiment|division|church|foundation|exchange|airlines?|"
    r"times|post|news|tv|radio|agency)\b", re.I)
ORG_DESC = re.compile(
    r"\b(party|organi[sz]ation|company|corporation|group|agency|ministry|department|army|armed forces|military|militia|"
    r"movement|bank|union|council|court|government|police|broadcaster|newspaper|university|alliance|association|"
    r"federation|committee|parliament|legislature|intergovernmental|non-governmental|business|enterprise|conglomerate|"
    r"airline|manufacturer|insurgent|terrorist|paramilitary|faction|coalition|branch|unit|brigade|regiment)\b", re.I)
THING_DESC = re.compile(
    r"\b(law|act|treaty|agreement|accord|operation|storm|cyclone|hurricane|typhoon|missile|aircraft|drone|weapon|"
    r"rifle|tank|submarine|warship|vaccine|bill|sanctions?|programme|program|summit|conference|election|software|"
    r"language model|chatbot|smartphone|satellite|pipeline|initiative|plan|resolution|protocol|war|conflict|"
    r"invasion|offensive|war crime|massacre)\b", re.I)
SKIP_NORMS = {"the outlet", "officials", "police", "the government", "government", "the army", "the military",
              "unknown", "residents", "witnesses", "sources", "analysts", "experts", "the president", "the ministry",
              "local media", "state media", "reports", "authorities", "the authorities", "rebels", "protesters"}


def _iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


def fold(name: str) -> str:
    """The name for counting: no accents, lower case, no leading "the", one space."""
    s = unicodedata.normalize("NFKD", name)
    s = "".join(c for c in s if not unicodedata.combining(c)).casefold()
    s = re.sub(r"[’'`]s\b", "", s)
    s = re.sub(r"[^\w\s.-]", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" .-")
    return s[4:] if s.startswith("the ") else s


def split_role(text: str) -> tuple[str, str | None] | None:
    """("Jane Example", "defence minister") from "Defence Minister Jane Example" or "Jane Example, defence minister".
    None when it is not a proper name (lower case words, numbers, too long)."""
    t = re.sub(r"\s+", " ", (text or "").strip(" .,;:\"'()[]"))
    if not t or len(t) > 80 or re.search(r"\d", t):
        return None
    role = None
    if "," in t:
        head, tail = t.split(",", 1)
        if head.strip() and tail.strip() and len(tail.split()) <= 6:
            t, role = head.strip(), tail.strip().lower()
    words = t.split(" ")
    if words and words[0].lower() in ("the", "a", "an"):
        words = words[1:]
    cut = 0
    for i, w in enumerate(words[:-1]):
        if w.lower().strip(".") in TITLES or w.lower() in TITLES:
            cut = i + 1
        elif i >= cut + 1:
            break
    if cut:
        role = " ".join(words[:cut]).lower()
        words = words[cut:]
    if not words or len(words) > 6:
        return None
    if not all(w[:1].isupper() or w.lower() in ("of", "al", "bin", "ibn", "de", "da", "van", "von", "el", "and", "for", "la", "le", "del")
               or w[:1] in "'(" for w in words):
        return None                 # "local officials", "the army"
    name = " ".join(words)
    if len(name) < 3:
        return None
    return name, role


def guess_kind(name: str) -> str:
    if ORG_WORDS.search(name) or re.fullmatch(r"[A-Z]{2,6}", name):
        return "org"
    return "person" if len(name.split()) >= 2 else "?"


# ------------------------------------------------------------------------------------------------ collect

def _state() -> dict:
    try:
        return json.loads(config.path("state", "learn.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(d: dict) -> None:
    config.path("state", "learn.json").write_text(json.dumps(d), encoding="utf-8")


def _skip_norms(con) -> set[str]:
    """Country names, outlet names and names an entity from the name files already has."""
    from newsdesk import names
    out = set(SKIP_NORMS)
    for by_lang in json.loads(names.COUNTRIES.read_text(encoding="utf-8")).values():
        for n in (by_lang.get("en") or []) + (by_lang.get("*") or []):
            out.add(fold(n))
    for r in con.execute("SELECT en.name FROM entity_names en JOIN entities e ON e.id=en.entity_id "
                         "WHERE en.language IN ('en','*') AND COALESCE(e.source,'') <> 'learned'"):
        out.add(fold(r[0]))
    for r in con.execute("SELECT id, name FROM outlets"):
        out.add(fold(r[0]))
        out.add(fold(r[1] or ""))
    return out


def collect(con, now: datetime | None = None) -> int:
    """Names from events, claims and coming-up items since the last run. Returns names counted."""
    st = _state()
    marks = {"events": st.get("events", 0), "claims": st.get("claims", 0), "upcoming": st.get("upcoming", 0)}
    skip = _skip_norms(con)
    rows: list[tuple] = []

    def add(text, sid, how, at):
        got = split_role(text or "")
        if not got or not sid:
            return
        name, role = got
        n = fold(name)
        if n in skip or len(n) < 3:
            return
        rows.append((n, sid, name, role, how, at))

    first = {}

    def at_of(sid):
        if sid not in first:
            r = con.execute("SELECT first_seen FROM stories WHERE id=?", (sid,)).fetchone()
            first[sid] = r[0] if r else _iso(now or datetime.now(timezone.utc))
        return first[sid]

    top = dict(marks)
    for r in con.execute("SELECT id, story_id, actor, target FROM events WHERE id>? ORDER BY id LIMIT 20000", (marks["events"],)):
        add(r["actor"], r["story_id"], "actor", at_of(r["story_id"]))
        add(r["target"], r["story_id"], "target", at_of(r["story_id"]))
        top["events"] = r["id"]
    for r in con.execute("SELECT id, story_id, claimed_by FROM claims WHERE id>? ORDER BY id LIMIT 20000", (marks["claims"],)):
        add(r["claimed_by"], r["story_id"], "said", at_of(r["story_id"]))
        top["claims"] = r["id"]
    try:
        for r in con.execute("SELECT id, story_id, by_who FROM upcoming WHERE id>? ORDER BY id LIMIT 20000", (marks["upcoming"],)):
            add(r["by_who"], r["story_id"], "ahead", at_of(r["story_id"]))
            top["upcoming"] = r["id"]
    except Exception:  # an older database
        pass
    with con:
        for n, sid, name, role, how, at in rows:
            con.execute("INSERT INTO names_seen(norm, story_id, name, role, how, at) VALUES (?,?,?,?,?,?) "
                        "ON CONFLICT(norm, story_id) DO UPDATE SET role=COALESCE(names_seen.role, excluded.role)",
                        (n, sid, name, role, how, at))
    _save_state({**st, **top})
    return len(rows)


# ------------------------------------------------------------------------------------------------ candidates

def candidates(con, now: datetime | None = None) -> list[dict]:
    """Names in CAND_STORIES+ stories with CAND_OUTLETS+ outlets in the last CAND_DAYS, most named first."""
    now = now or datetime.now(timezone.utc)
    since = _iso(now - timedelta(days=CAND_DAYS))
    out = []
    for r in con.execute("SELECT norm, COUNT(*) n, MIN(at) first, MAX(at) last FROM names_seen WHERE at>=? GROUP BY norm "
                         "HAVING COUNT(*)>=? ORDER BY n DESC LIMIT 3000", (since, CAND_STORIES)).fetchall():
        sids = [x[0] for x in con.execute("SELECT story_id FROM names_seen WHERE norm=? AND at>=?", (r["norm"], since))]
        q = ",".join("?" * len(sids))
        outlets = con.execute(f"SELECT COUNT(DISTINCT s.outlet_id) FROM story_articles sa JOIN articles a ON a.id=sa.article_id "
                              f"JOIN sources s ON s.id=a.source_id WHERE sa.story_id IN ({q})", sids).fetchone()[0]
        if outlets < CAND_OUTLETS:
            continue
        names = con.execute("SELECT name, COUNT(*) c FROM names_seen WHERE norm=? GROUP BY name ORDER BY c DESC", (r["norm"],)).fetchall()
        countries: dict[str, int] = {}
        for x in con.execute(f"SELECT countries FROM stories WHERE id IN ({q})", sids):
            for c in (x[0] or "").split(","):
                if c:
                    countries[c] = countries.get(c, 0) + 1
        out.append({"norm": r["norm"], "name": names[0]["name"], "stories": r["n"], "outlets": outlets,
                    "first": r["first"], "last": r["last"], "countries": countries, "kind": guess_kind(names[0]["name"])})
    return out


def roles(con, norms: list[str], top: int = 5) -> list[tuple[str, int]]:
    """What the news calls them, most used first."""
    if not norms:
        return []
    q = ",".join("?" * len(norms))
    return [(r[0], r[1]) for r in con.execute(
        f"SELECT role, COUNT(*) c FROM names_seen WHERE norm IN ({q}) AND role IS NOT NULL GROUP BY role ORDER BY c DESC LIMIT ?",
        (*norms, top))]


# ------------------------------------------------------------------------------------------------ Wikidata

def _q(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"@en'


def _val(r: dict, k: str) -> str | None:
    v = r.get(k)
    return v["value"] if v else None


def kind_of(types: set[str], desc: str, has_coord: bool) -> str | None:
    if "Q5" in types:
        return "person"
    if THING_DESC.search(desc or ""):
        return "thing"
    if ORG_DESC.search(desc or ""):
        return "org"
    if has_coord:
        return "place"
    return None


def find_items(http, names: list[str]) -> dict[str, list[dict]] | None:
    """Wikidata items labelled with each name: {name: [{qid, label, desc, links, types, countries, born, wiki, lat, lon}]}."""
    from newsdesk import tidyups
    q = ("SELECT ?name ?item ?label ?desc ?links ?type ?iso3 ?born ?wiki ?coord WHERE { "
         "VALUES ?name { " + " ".join(_q(n) for n in names) + " } "
         "?item rdfs:label|skos:altLabel ?name ; wikibase:sitelinks ?links . FILTER(?links >= " + str(MIN_LINKS) + ") "
         "OPTIONAL { ?item rdfs:label ?label FILTER(LANG(?label)='en') } "
         "OPTIONAL { ?item schema:description ?desc FILTER(LANG(?desc)='en') } "
         "OPTIONAL { ?item wdt:P31 ?type } "
         "OPTIONAL { ?item wdt:P27|wdt:P17 ?c . ?c wdt:P298 ?iso3 } "
         "OPTIONAL { ?item wdt:P569 ?born } "
         "OPTIONAL { ?wiki schema:about ?item ; schema:isPartOf <https://en.wikipedia.org/> } "
         "OPTIONAL { ?item wdt:P625 ?coord } }")
    rows = tidyups._sparql(http, q)
    if rows is None:
        return None
    out: dict[str, dict[str, dict]] = {}
    for r in rows:
        name, qid = r["name"]["value"], r["item"]["value"].rsplit("/", 1)[-1]
        d = out.setdefault(name, {}).setdefault(qid, {"qid": qid, "label": None, "desc": "", "links": 0, "types": set(),
                                                      "countries": set(), "born": None, "wiki": None, "lat": None, "lon": None})
        d["label"] = d["label"] or _val(r, "label")
        d["desc"] = d["desc"] or (_val(r, "desc") or "")
        d["links"] = max(d["links"], int(_val(r, "links") or 0))
        if _val(r, "type"):
            d["types"].add(_val(r, "type").rsplit("/", 1)[-1])
        if _val(r, "iso3"):
            d["countries"].add(_val(r, "iso3"))
        d["born"] = d["born"] or ((_val(r, "born") or "")[:4] or None)
        d["wiki"] = d["wiki"] or _val(r, "wiki")
        c = _val(r, "coord")
        if c and d["lat"] is None:
            m = re.match(r"Point\(([-\d.]+) ([-\d.]+)\)", c)
            if m:
                d["lon"], d["lat"] = float(m.group(1)), float(m.group(2))
    return {n: list(v.values()) for n, v in out.items()}


def details(http, qids: list[str]) -> dict[str, dict] | None:
    """Positions held (with years), party and employer for people."""
    from newsdesk import tidyups
    if not qids:
        return {}
    q = ("SELECT ?item ?posLabel ?start ?end ?partyLabel ?employerLabel WHERE { "
         "VALUES ?item { " + " ".join(f"wd:{x}" for x in qids) + " } "
         "OPTIONAL { ?item p:P39 ?st . ?st ps:P39 ?pos . OPTIONAL { ?st pq:P580 ?start } OPTIONAL { ?st pq:P582 ?end } } "
         "OPTIONAL { ?item wdt:P102 ?party } OPTIONAL { ?item wdt:P108 ?employer } "
         "SERVICE wikibase:label { bd:serviceParam wikibase:language 'en'. } }")
    rows = tidyups._sparql(http, q)
    if rows is None:
        return None
    out: dict[str, dict] = {}
    for r in rows:
        qid = r["item"]["value"].rsplit("/", 1)[-1]
        d = out.setdefault(qid, {"positions": {}, "party": None, "employer": None})
        p = _val(r, "posLabel")
        if p and not re.fullmatch(r"Q\d+", p):
            cur = d["positions"].setdefault(p, {"what": p, "start": None, "end": None})
            s, e = (_val(r, "start") or "")[:4] or None, (_val(r, "end") or "")[:4] or None
            if s and (not cur["start"] or s > cur["start"]):
                cur["start"], cur["end"] = s, e
        for k in ("party", "employer"):
            v = _val(r, f"{k}Label")
            if v and not re.fullmatch(r"Q\d+", v):
                d[k] = d[k] or v
    for d in out.values():
        d["positions"] = sorted(d["positions"].values(), key=lambda x: (x["end"] is not None, -(int(x["start"] or 0))))[:8]
    return out


def pick(items: list[dict], countries: dict[str, int], want: tuple[str, ...]) -> dict | None:
    """The item that fits: a kind we keep, then the stories' countries, then the best known."""
    best, score = None, -1.0
    total = sum(countries.values()) or 1
    for it in items:
        k = kind_of(it["types"], it["desc"], it["lat"] is not None)
        if k not in want:
            continue
        fit = sum(countries.get(c, 0) for c in it["countries"]) / total
        sc = 3 * fit + math.log10(1 + it["links"])
        if sc > score:
            best, score = {**it, "kind": k}, sc
    return best


def lookup(con, s: dict, http=None, now: datetime | None = None, force: bool = False) -> int:
    """Weekly: match new candidate names on Wikidata. Returns names matched."""
    now = now or datetime.now(timezone.utc)
    st = _state()
    if not force and st.get("looked_at") and (now - datetime.fromisoformat(st["looked_at"])).days < s.get("learn_lookup_days", LOOKUP_EVERY_DAYS):
        return 0
    want = tuple(k for k in (s.get("learn_kinds") or list(KINDS)) if k in KINDS)
    again = _iso(now - timedelta(days=LOOKUP_AGAIN_DAYS))
    done = {r[0]: r[1] for r in con.execute("SELECT norm, result FROM name_lookups WHERE result<>'none' OR looked_at>=?", (again,))}
    todo = [c for c in candidates(con, now) if c["norm"] not in done][:LOOKUP_MAX]
    matched = 0
    if todo:
        import httpx
        own = http is None
        http = http or httpx.Client()
        try:
            for i in range(0, len(todo), LOOKUP_BATCH):
                part = todo[i:i + LOOKUP_BATCH]
                found = find_items(http, sorted({c["name"] for c in part}))
                if found is None:
                    break
                hits = {c["norm"]: pick(found.get(c["name"], []), c["countries"], want) for c in part}
                people = [h["qid"] for h in hits.values() if h and h["kind"] == "person"]
                more = details(http, people) if people else {}
                with con:
                    for c in part:
                        h = hits[c["norm"]]
                        if h:
                            matched += _save_match(con, c, h, (more or {}).get(h["qid"], {}), now)
                        result = f"matched:{h['kind']}:{h['qid']}" if h else "none"
                        con.execute("INSERT OR REPLACE INTO name_lookups(norm, looked_at, result) VALUES (?,?,?)",
                                    (c["norm"], _iso(now), result))
                if more is None:
                    break
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            log.info("Wikidata lookup stopped: %s", exc)
        finally:
            if own:
                http.close()
    _save_state({**_state(), "looked_at": _iso(now)})
    return matched


def _save_match(con, c: dict, h: dict, more: dict, now: datetime) -> int:
    eid = f"{h['kind']}:{h['qid']}"
    old = con.execute("SELECT norms, status FROM profiles WHERE entity_id=?", (eid,)).fetchone()
    norms = sorted(set(json.loads(old["norms"]) if old else []) | {c["norm"]})
    if old and old["status"] == "fixed":
        con.execute("UPDATE profiles SET norms=? WHERE entity_id=?", (json.dumps(norms), eid))
        return 0
    con.execute(
        "INSERT INTO profiles(entity_id, kind, name, norms, wikidata, description, born, countries, positions, party, "
        "employer, wiki_url, lat, lon, status, first_seen, checked_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'matched',?,?) "
        "ON CONFLICT(entity_id) DO UPDATE SET norms=excluded.norms, description=excluded.description, born=excluded.born, "
        "countries=excluded.countries, positions=excluded.positions, party=excluded.party, employer=excluded.employer, "
        "wiki_url=excluded.wiki_url, lat=excluded.lat, lon=excluded.lon, checked_at=excluded.checked_at, "
        "first_seen=MIN(profiles.first_seen, excluded.first_seen)",
        (eid, h["kind"], h["label"] or c["name"], json.dumps(norms), h["qid"], h["desc"] or None, h["born"],
         ",".join(sorted(h["countries"])) or None, json.dumps(more.get("positions") or []), more.get("party"),
         more.get("employer"), h["wiki"], h["lat"], h["lon"], c["first"], _iso(now)))
    return 1


def keep_unmatched(con, now: datetime | None = None) -> int:
    """Names Wikidata does not know that KEEP_OUTLETS+ outlets used over KEEP_DAYS+ days get a profile of their own."""
    now = now or datetime.now(timezone.utc)
    n = 0
    taken = {x for r in con.execute("SELECT norms FROM profiles") for x in json.loads(r[0])}
    with con:
        for c in candidates(con, now):
            if c["norm"] in taken or c["kind"] not in ("person", "org") or c["outlets"] < KEEP_OUTLETS:
                continue
            res = con.execute("SELECT result FROM name_lookups WHERE norm=?", (c["norm"],)).fetchone()
            if not res or res[0] != "none":
                continue                   # not asked yet, matched, or turned down
            if (datetime.fromisoformat(c["last"]) - datetime.fromisoformat(c["first"])).days < KEEP_DAYS:
                continue
            slug = re.sub(r"[^a-z0-9]+", "-", c["norm"]).strip("-")[:60]
            top = (max(c["countries"], key=c["countries"].get) if c["countries"] else None)
            con.execute("INSERT OR IGNORE INTO profiles(entity_id, kind, name, norms, countries, status, first_seen, checked_at) "
                        "VALUES (?,?,?,?,?,'unmatched',?,?)",
                        (f"{c['kind']}:n-{slug}", c["kind"], c["name"], json.dumps([c["norm"]]), top, c["first"], _iso(now)))
            n += 1
    return n


# ------------------------------------------------------------------------------------------------ tagging

def write_names(con) -> int:
    """state/learned_entities.json for names.load_entities: each profile with the names it was seen under."""
    ents = []
    for r in con.execute("SELECT entity_id, kind, name, norms FROM profiles"):
        norms = json.loads(r["norms"])
        q = ",".join("?" * len(norms))
        seen = [x[0] for x in con.execute(f"SELECT DISTINCT name FROM names_seen WHERE norm IN ({q})", norms)] if norms else []
        names = sorted({r["name"], *[x for x in seen if len(x.split()) >= 2 or x == r["name"]]})
        ents.append({"id": r["entity_id"], "kind": r["kind"], "name": r["name"], "names": {"en": names}})
    p = config.path("state", "learned_entities.json")
    body = json.dumps({"entities": ents}, ensure_ascii=False, sort_keys=True)
    try:
        if p.read_text(encoding="utf-8") == body:
            return 0
    except OSError:
        pass
    p.write_text(body, encoding="utf-8")
    return len(ents)


def run(con, s: dict, http=None, now: datetime | None = None) -> int:
    if not s.get("learn_on", True):
        return 0
    n = collect(con, now)
    n += lookup(con, s, http, now)
    n += keep_unmatched(con, now)
    write_names(con)
    return n


# ------------------------------------------------------------------------------------------------ fixes

def reject(con, eid: str) -> bool:
    """Not this person: the profile goes and its names are never matched again."""
    r = con.execute("SELECT norms FROM profiles WHERE entity_id=?", (eid,)).fetchone()
    if not r:
        return False
    for n in json.loads(r[0]):
        con.execute("INSERT OR REPLACE INTO name_lookups(norm, looked_at, result) VALUES (?,?,'rejected')", (n, _iso(datetime.now(timezone.utc))))
    con.execute("DELETE FROM profiles WHERE entity_id=?", (eid,))
    con.execute("INSERT INTO fixes(kind, target_kind, target_id, before, after, made_at) VALUES ('reject','profile',?,?,?,?)",
                (eid, r[0], None, _iso(datetime.now(timezone.utc))))
    return True


def merge(con, keep: str, other: str) -> bool:
    a = con.execute("SELECT norms FROM profiles WHERE entity_id=?", (keep,)).fetchone()
    b = con.execute("SELECT norms FROM profiles WHERE entity_id=?", (other,)).fetchone()
    if not a or not b or keep == other:
        return False
    norms = sorted(set(json.loads(a[0])) | set(json.loads(b[0])))
    con.execute("UPDATE profiles SET norms=?, status='fixed' WHERE entity_id=?", (json.dumps(norms), keep))
    con.execute("DELETE FROM profiles WHERE entity_id=?", (other,))
    for n in json.loads(b[0]):
        con.execute("INSERT OR REPLACE INTO name_lookups(norm, looked_at, result) VALUES (?,?,?)",
                    (n, _iso(datetime.now(timezone.utc)), f"fixed:{keep}"))
    con.execute("INSERT INTO fixes(kind, target_kind, target_id, before, after, made_at) VALUES ('merge','profile',?,?,?,?)",
                (keep, json.dumps({"other": other}), json.dumps({"into": keep}), _iso(datetime.now(timezone.utc))))
    return True


def repick(con, eid: str, qid: str, http=None) -> bool:
    """Pick another Wikidata item for a profile's names (Q123)."""
    if not re.fullmatch(r"Q\d+", qid or ""):
        return False
    r = con.execute("SELECT norms, name FROM profiles WHERE entity_id=?", (eid,)).fetchone()
    if not r:
        return False
    import httpx
    own = http is None
    http = http or httpx.Client()
    try:
        from newsdesk import tidyups
        rows = tidyups._sparql(http, "SELECT ?label WHERE { wd:" + qid + " rdfs:label ?label FILTER(LANG(?label)='en') }")
        label = rows[0]["label"]["value"] if rows else r["name"]
        found = find_items(http, [label]) or {}
        item = next((x for x in found.get(label, []) if x["qid"] == qid), None)
        if item is None:
            return False
        k = kind_of(item["types"], item["desc"], item["lat"] is not None) or eid.split(":", 1)[0]
        more = (details(http, [qid]) or {}).get(qid, {}) if k == "person" else {}
    except (httpx.HTTPError, ValueError, KeyError, IndexError):
        return False
    finally:
        if own:
            http.close()
    norms = json.loads(r["norms"])
    con.execute("DELETE FROM profiles WHERE entity_id=?", (eid,))
    c = {"norm": norms[0], "name": label, "first": _iso(datetime.now(timezone.utc))}
    _save_match(con, c, {**item, "kind": k}, more, datetime.now(timezone.utc))
    new = f"{k}:{qid}"
    con.execute("UPDATE profiles SET norms=?, status='fixed' WHERE entity_id=?", (json.dumps(norms), new))
    for n in norms:
        con.execute("INSERT OR REPLACE INTO name_lookups(norm, looked_at, result) VALUES (?,?,?)",
                    (n, _iso(datetime.now(timezone.utc)), f"fixed:{new}"))
    return True


# ------------------------------------------------------------------------------------------------ pages

def profile(con, eid: str) -> dict | None:
    r = con.execute("SELECT * FROM profiles WHERE entity_id=?", (eid,)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["norms"] = json.loads(d["norms"])
    d["positions"] = json.loads(d["positions"] or "[]")
    d["countries"] = [c for c in (d["countries"] or "").split(",") if c]
    d["roles"] = roles(con, d["norms"])
    return d


def listing(con, kind: str = "", country: str = "", days: int = 7, now: datetime | None = None) -> list[dict]:
    """Learned people and organisations with articles in the last `days` against their usual (the 4 weeks before)."""
    now = now or datetime.now(timezone.utc)
    a, b = _iso(now - timedelta(days=days)), _iso(now - timedelta(days=days + 28))
    where, args = [], []
    if kind:
        where.append("p.kind=?")
        args.append(kind)
    if country:
        where.append("(','||COALESCE(p.countries,'')||',') LIKE ?")
        args.append(f"%,{country.upper()[:3]},%")
    rows = []
    for r in con.execute("SELECT p.entity_id, p.kind, p.name, p.description, p.countries, p.status, p.first_seen, p.lat, p.lon, "
                         "(SELECT COUNT(*) FROM mentions m JOIN articles x ON x.id=m.article_id WHERE m.entity_id=p.entity_id AND x.seen_at>=?) now_n, "
                         "(SELECT COUNT(*) FROM mentions m JOIN articles x ON x.id=m.article_id WHERE m.entity_id=p.entity_id AND x.seen_at>=? AND x.seen_at<?) before_n "
                         f"FROM profiles p {'WHERE ' + ' AND '.join(where) if where else ''}", (a, b, a, *args)):
        d = dict(r)
        usual = d["before_n"] * days / 28
        d["times"] = round(d["now_n"] / usual, 1) if usual >= 1 else None
        d["new"] = (d["first_seen"] or "") >= a
        d["who"] = d["description"] or (roles(con, json.loads(con.execute("SELECT norms FROM profiles WHERE entity_id=?",
                                                                          (d["entity_id"],)).fetchone()[0]), 1) or [("", 0)])[0][0]
        rows.append(d)
    rows.sort(key=lambda d: -d["now_n"])
    return rows


def in_story(con, sid: int) -> list[dict]:
    return [dict(r) for r in con.execute(
        "SELECT p.entity_id, p.kind, p.name, p.description, x.articles FROM story_entities x JOIN profiles p ON p.entity_id=x.entity_id "
        "WHERE x.story_id=? ORDER BY x.articles DESC LIMIT 12", (sid,))]


def by_country(con, days: int = 7, per: int = 5, now: datetime | None = None) -> dict[str, list[dict]]:
    """Each country's most-named people and organisations (their own country, from Wikidata or their stories), for
    summary.json. Places and named things are left out here: they are on the People page and its map."""
    now = now or datetime.now(timezone.utc)
    since = _iso(now - timedelta(days=days))
    out: dict[str, list[dict]] = {}
    for r in con.execute("SELECT p.entity_id, p.kind, p.name, p.description, p.countries, COUNT(*) n FROM profiles p "
                         "JOIN mentions m ON m.entity_id=p.entity_id JOIN articles a ON a.id=m.article_id "
                         "WHERE a.seen_at>=? AND p.countries IS NOT NULL AND p.kind IN ('person','org') GROUP BY p.entity_id ORDER BY n DESC", (since,)):
        for c in r["countries"].split(","):
            lst = out.setdefault(c, [])
            if len(lst) < per:
                lst.append({"id": r["entity_id"], "kind": r["kind"], "name": r["name"], "who": r["description"], "articles": r["n"]})
    return out
