"""Forecasts: the chance a storyline escalates, calms or ends in the next 30 and 90 days.

Method `gdelt-base-v1`, plain and back-tested, no AI:

* Signal. For a set of countries, the share of their GDELT events that are force (QuadClass 4),
  over 30 days. A share, not a count, so GDELT's own growth and shrinking over the years cancels out.
* Outcome at horizon H, from a day t, comparing with the 30 days before t:
    escalate  the share over the next H days is at least 1.25 times as high
    calm      it is at most 0.8 times as high
    end       violent events (CAMEO 18-20) in the last 30 days of the horizon are at most a third of
              the 30 days before t (only asked when there were at least 30 then)
* What the chance is made of: how often each outcome followed, across every country since 2015,
  from the same situation, put into 9 cells: the trend (last 30 days against the 90 before: falling,
  steady, rising) by the level (this country's share against its own past: low, middle, high).
  The country's own record in that cell counts as well, pulled towards everyone's (20 cases' weight).
* Back-test. Every 4 weeks since 2019 the chances are worked out from what was known then and
  checked against what followed. The Brier score is compared with always saying the plain base
  rate; skill above 0 means the cells help. Shown on the Forecasts page beside each chance.
* Live. Each storyline with countries (pilots, watched, or 3+ stories in 30 days) gets new chances
  once a week, kept in `forecasts`, and scored when the horizon has passed.

Needs at least two years of GDELT days loaded (the gdelt step fills them in from 2015).
"""

from __future__ import annotations

import json
import logging
import warnings
from datetime import date, datetime, timedelta, timezone

import numpy as np

from newsdesk import config

log = logging.getLogger(__name__)

METHOD = "gdelt-base-v1"
HORIZONS = (30, 90)
KINDS = ("escalate", "calm", "end")
UP, DOWN, END = 1.25, 0.8, 1 / 3
WINDOW = 30
MIN_EVENTS = 200          # events in the 30 days before t; fewer is too noisy to say
MIN_VIOLENT_END = 30      # violent events in the 30 days before t for "end" to be asked
SHRINK = 20.0
EVERY_DAYS = 7            # a new forecast for a storyline at most this often
MIN_HISTORY_DAYS = 730
STEP_TRAIN = 7            # days between training origins
STEP_TEST = 28            # days between back-test origins
TEST_FROM = date(2019, 1, 1)


# ---------------------------------------------------------------------------------------------- data
class Series:
    """Daily totals per country: all events, force events (quad 4), violent events."""

    def __init__(self, start: date, days: int, countries: list[str], total, force, violent):
        self.start, self.days, self.countries = start, days, countries
        self.idx = {c: i for i, c in enumerate(countries)}
        self.total, self.force, self.violent = total, force, violent

    def day(self, i: int) -> date:
        return self.start + timedelta(days=i)

    def index(self, d: date) -> int:
        return (d - self.start).days

    def combined(self, cs: list[str]):
        rows = [self.idx[c] for c in cs if c in self.idx]
        if not rows:
            return None
        return self.total[rows].sum(0), self.force[rows].sum(0), self.violent[rows].sum(0)


def load(con) -> Series | None:
    days = [r[0] for r in con.execute("SELECT day FROM gdelt_days WHERE status='done' ORDER BY day")]
    if len(days) < MIN_HISTORY_DAYS:
        return None
    start, end = date.fromisoformat(days[0]), date.fromisoformat(days[-1])
    n = (end - start).days + 1
    got = con.execute("SELECT country, day, SUM(events), SUM(CASE WHEN quad=4 THEN events ELSE 0 END), SUM(violent) "
                      "FROM gdelt_daily GROUP BY country, day").fetchall()
    countries = sorted({r[0] for r in got})
    idx = {c: i for i, c in enumerate(countries)}
    total = np.zeros((len(countries), n), dtype=np.float64)
    force = np.zeros_like(total)
    violent = np.zeros_like(total)
    for c, d, t, f, v in got:
        i = (date.fromisoformat(d) - start).days
        if 0 <= i < n:
            total[idx[c], i], force[idx[c], i], violent[idx[c], i] = t, f, v
    return Series(start, n, countries, total, force, violent)


def _win(cum, a, b):
    """Sum over days [a, b) from a cumulative array with a leading 0 (works on stacked rows)."""
    return cum[..., b] - cum[..., a]


def _cum(x):
    return np.concatenate([np.zeros(x.shape[:-1] + (1,)), np.cumsum(x, axis=-1)], axis=-1)


# ---------------------------------------------------------------------------------------------- the cells
def features(ct, cf, cv, t: int, hist_shares):
    """Trend bin (0 falling, 1 steady, 2 rising), level bin (0 low, 1 middle, 2 high), share, events, violent."""
    tot = _win(ct, t - WINDOW, t)
    share = np.divide(_win(cf, t - WINDOW, t), tot, out=np.zeros_like(tot), where=tot > 0)
    tot90 = _win(ct, t - WINDOW - 90, t - WINDOW)
    share90 = np.divide(_win(cf, t - WINDOW - 90, t - WINDOW), tot90, out=np.zeros_like(tot90), where=tot90 > 0)
    ratio = np.divide(share, share90, out=np.ones_like(share), where=share90 > 0)
    trend = np.where(ratio < 0.85, 0, np.where(ratio > 1.15, 2, 1))
    lo, hi = hist_shares
    level = np.where(share < lo, 0, np.where(share > hi, 2, 1))
    return trend, level, share, tot, _win(cv, t - WINDOW, t)


def outcomes(ct, cf, cv, t: int, h: int, share, viol):
    tot = _win(ct, t, t + h)
    later = np.divide(_win(cf, t, t + h), tot, out=np.zeros_like(tot), where=tot > 0)
    r = np.divide(later, share, out=np.ones_like(later), where=share > 0)
    end = _win(cv, t + h - WINDOW, t + h) <= END * viol
    return {"escalate": r >= UP, "calm": r <= DOWN, "end": end}


def _shares_at(ct, cf, pts):
    """30-day force shares at the given day indexes: (points, rows), NaN where there were no events."""
    out = []
    for t in pts:
        tot = _win(ct, t - WINDOW, t)
        out.append(np.divide(_win(cf, t - WINDOW, t), tot, out=np.full_like(tot, np.nan), where=tot > 0))
    return np.vstack(out) if out else np.zeros((0,) + ct.shape[:-1])


def _cuts(shares, upto: int, pts):
    """Each row's low/high cut-offs: 33rd/67th percentile of its 30-day shares at points before `upto`."""
    k = int(np.searchsorted(pts, upto))
    if k < 3:
        z = np.zeros(shares.shape[1:])
        return z, z
    with np.errstate(all="ignore"), warnings.catch_warnings():
        warnings.simplefilter("ignore")
        lo, hi = np.nanpercentile(shares[:k], [33, 67], axis=0)
    return np.nan_to_num(lo), np.nan_to_num(hi)


def levels_for(ct, cf, upto: int):
    pts = np.arange(WINDOW + 90, upto, 30)
    return _cuts(_shares_at(ct, cf, pts), upto, pts)


class Prepared:
    """Features and outcomes at every training origin (weekly), each from what was known on that day."""

    def __init__(self, ser: Series, first: int = 365):
        self.ser = ser
        ct, cf, cv = _cum(ser.total), _cum(ser.force), _cum(ser.violent)
        self.cum = (ct, cf, cv)
        pts = np.arange(WINDOW + 90, ser.days, 30)
        shares = _shares_at(ct, cf, pts)
        self.origins = list(range(max(first, WINDOW + 90), ser.days + 1, STEP_TRAIN))
        self.feat = []
        for t in self.origins:
            self.feat.append(features(ct, cf, cv, t, _cuts(shares, t, pts)))

    def outcome(self, j: int, h: int):
        t = self.origins[j]
        _, _, share, _, viol = self.feat[j]
        return outcomes(*self.cum, t, h, share, viol)


class Model:
    """Counts per (horizon, kind, cell), pooled over countries and per country. Origins are added as their
    horizon passes, so a model at a day only knows what had happened by then."""

    def __init__(self, prep: Prepared):
        self.prep = prep
        rows = len(prep.ser.countries)
        self.pool = {(h, k): (np.zeros(9), np.zeros(9)) for h in HORIZONS for k in KINDS}
        self.own = {(h, k): (np.zeros((rows, 9)), np.zeros((rows, 9))) for h in HORIZONS for k in KINDS}
        self.next = {h: 0 for h in HORIZONS}   # next origin index not yet added, per horizon

    def learn_until(self, cutoff: int) -> "Model":
        p = self.prep
        for h in HORIZONS:
            j = self.next[h]
            while j < len(p.origins) and p.origins[j] + h <= cutoff:
                trend, level, share, tot, viol = p.feat[j]
                ok = tot >= MIN_EVENTS
                if ok.any():
                    cell = trend * 3 + level
                    out = p.outcome(j, h)
                    for k in KINDS:
                        rows = np.nonzero(ok & (viol >= MIN_VIOLENT_END) if k == "end" else ok)[0]
                        y = out[k][rows].astype(float)
                        hits, cases = self.pool[(h, k)]
                        np.add.at(cases, cell[rows], 1)
                        np.add.at(hits, cell[rows], y)
                        oh, oc = self.own[(h, k)]
                        np.add.at(oc, (rows, cell[rows]), 1)
                        np.add.at(oh, (rows, cell[rows]), y)
                j += 1
            self.next[h] = j
        return self

    def base(self, h: int, k: str) -> float:
        hits, cases = self.pool[(h, k)]
        return float(hits.sum() / cases.sum()) if cases.sum() else 0.5

    def chance(self, h: int, k: str, row: int | None, cell: int) -> tuple[float, int]:
        hits, cases = self.pool[(h, k)]
        p_pool = (hits[cell] + 1) / (cases[cell] + 2)
        if row is not None:
            oh, oc = self.own[(h, k)]
            return float((oh[row, cell] + SHRINK * p_pool) / (oc[row, cell] + SHRINK)), int(cases[cell])
        return float(p_pool), int(cases[cell])


# ---------------------------------------------------------------------------------------------- back-test
def backtest(prep: Prepared) -> dict:
    """Brier score of the cells against the plain base rate, origins every 4 weeks since 2019."""
    ser = prep.ser
    acc = {(h, k): {"n": 0, "brier": 0.0, "base": 0.0, "bins": np.zeros((10, 2))} for h in HORIZONS for k in KINDS}
    m = Model(prep)
    first = ser.index(TEST_FROM)
    for j, t in enumerate(prep.origins):
        if t < first or (t - prep.origins[0]) % STEP_TEST:
            continue
        m.learn_until(t)
        trend, level, share, tot, viol = prep.feat[j]
        ok = tot >= MIN_EVENTS
        for h in HORIZONS:
            if t + h > ser.days:
                continue
            out = prep.outcome(j, h)
            for k in KINDS:
                a = acc[(h, k)]
                base = m.base(h, k)
                if not m.pool[(h, k)][1].sum():
                    continue
                for row in np.nonzero(ok & (viol >= MIN_VIOLENT_END) if k == "end" else ok)[0]:
                    p, _ = m.chance(h, k, int(row), int(trend[row] * 3 + level[row]))
                    y = float(out[k][row])
                    a["n"] += 1
                    a["brier"] += (p - y) ** 2
                    a["base"] += (base - y) ** 2
                    a["bins"][min(9, int(p * 10))] += (1, y)
    res = {}
    for (h, k), a in acc.items():
        n = a["n"]
        res[f"{k}_{h}"] = {
            "kind": k, "horizon": h, "cases": n,
            "brier": round(a["brier"] / n, 4) if n else None,
            "brier_base": round(a["base"] / n, 4) if n else None,
            "skill": round(1 - a["brier"] / a["base"], 3) if n and a["base"] else None,
            "calibration": [{"said": f"{i * 10}-{i * 10 + 10}%", "cases": int(c), "happened": round(y / c, 3)}
                            for i, (c, y) in enumerate(a["bins"]) if c]}
    return {"method": METHOD, "made_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "from": TEST_FROM.isoformat(), "to": ser.day(ser.days - 1).isoformat(), "results": res}


# ---------------------------------------------------------------------------------------------- live
def storylines(con) -> list[dict]:
    rows = con.execute(
        "SELECT l.id, l.title, l.countries, l.pilot, l.watched, "
        "(SELECT COUNT(*) FROM storyline_stories ls JOIN stories st ON st.id=ls.story_id "
        " WHERE ls.storyline_id=l.id AND st.last_seen>=strftime('%Y-%m-%dT%H:%M:%S', 'now', '-30 days')) recent "
        "FROM storylines l WHERE l.countries IS NOT NULL AND l.countries<>'' AND l.closed IS NULL").fetchall()
    return [dict(r) for r in rows if r["pilot"] or r["watched"] or r["recent"] >= 3]


def predict(ser: Series, m: Model, cs: list[str], t: int) -> dict | None:
    """Chances for a set of countries on day index t (their combined series)."""
    got = ser.combined(cs)
    if got is None:
        return None
    ct, cf, cv = (_cum(x[None]) for x in got)
    trend, level, share, n, viol = features(ct, cf, cv, t, levels_for(ct, cf, t))
    if n[0] < MIN_EVENTS:
        return None
    cell = int(trend[0] * 3 + level[0])
    row = ser.idx.get(cs[0]) if len(cs) == 1 else None
    out = {"cell": {"trend": ["falling", "steady", "rising"][int(trend[0])], "level": ["low", "middle", "high"][int(level[0])]},
           "share": round(float(share[0]), 4), "events": int(n[0]), "violent": int(viol[0]), "chances": {}}
    for h in HORIZONS:
        for k in KINDS:
            if k == "end" and viol[0] < MIN_VIOLENT_END:
                continue
            p, cases = m.chance(h, k, row, cell)
            out["chances"][f"{k}_{h}"] = {"kind": k, "horizon": h, "chance": round(p, 3), "cases": cases,
                                          "base": round(m.base(h, k), 3)}
    return out


def score(con, ser: Series) -> int:
    """Settle forecasts whose horizon has passed, with the same outcome rules."""
    done = 0
    rows = con.execute("SELECT f.id, f.storyline_id, f.made_at, f.horizon_days, f.kind, l.countries "
                       "FROM forecasts f JOIN storylines l ON l.id=f.storyline_id WHERE f.outcome IS NULL").fetchall()
    for r in rows:
        made = datetime.fromisoformat(r["made_at"]).date()
        t = ser.index(made)
        if t - WINDOW < 0 or t + r["horizon_days"] > ser.days:
            continue
        got = ser.combined(_split(r["countries"]))
        if got is None:
            continue
        ct, cf, cv = (_cum(x[None]) for x in got)
        tot = _win(ct, t - WINDOW, t)
        share = np.divide(_win(cf, t - WINDOW, t), tot, out=np.zeros_like(tot), where=tot > 0)
        out = outcomes(ct, cf, cv, t, r["horizon_days"], share, _win(cv, t - WINDOW, t))
        con.execute("UPDATE forecasts SET outcome=?, scored_at=? WHERE id=?",
                    (int(out[r["kind"]][0]), datetime.now(timezone.utc).isoformat(timespec="seconds"), r["id"]))
        done += 1
    return done


def _split(v) -> list[str]:
    return [x for x in (v or "").split(",") if x]


def run(con, s: dict, now: datetime | None = None) -> int:
    """Back-test once a week, score settled forecasts, and make new ones for storylines due. Returns forecasts made."""
    if not s.get("forecast_on", True):
        return 0
    ser = load(con)
    if ser is None:
        return 0
    now = now or datetime.now(timezone.utc)
    bt_path = config.path("state", "forecast_backtest.json")
    try:
        bt = json.loads(bt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        bt = None
    prep = None
    if not bt or bt.get("method") != METHOD or (now - datetime.fromisoformat(bt["made_at"])).days >= 7:
        prep = Prepared(ser)
        bt_path.write_text(json.dumps(backtest(prep)), encoding="utf-8")
    score(con, ser)
    t = ser.days  # forecasts stand on the last loaded day
    m = Model(prep or Prepared(ser)).learn_until(t)
    made = 0
    stamp = now.isoformat(timespec="seconds")
    for ln in storylines(con):
        last = con.execute("SELECT MAX(made_at) FROM forecasts WHERE storyline_id=? AND method=?", (ln["id"], METHOD)).fetchone()[0]
        if last and (now - datetime.fromisoformat(last)).days < EVERY_DAYS:
            continue
        cs = _split(ln["countries"])[:4]
        p = predict(ser, m, cs, t)
        if not p:
            continue
        for c in p["chances"].values():
            con.execute("INSERT INTO forecasts(storyline_id, made_at, horizon_days, kind, chance, method, detail) "
                        "VALUES (?,?,?,?,?,?,?)", (ln["id"], stamp, c["horizon"], c["kind"], c["chance"], METHOD,
                                                  json.dumps({"countries": cs, "cases": c["cases"], "base": c["base"],
                                                              "as_of": ser.day(t - 1).isoformat(), **{k: p[k] for k in ("cell", "share", "events", "violent")}})))
        made += 1
    return made


# ---------------------------------------------------------------------------------------------- reading
def latest(con, lid: int | None = None) -> list[dict]:
    """The newest forecast set for each storyline (or one)."""
    rows = con.execute(
        "SELECT f.storyline_id, l.title, l.countries, f.made_at, f.horizon_days, f.kind, f.chance, f.detail FROM forecasts f "
        "JOIN storylines l ON l.id=f.storyline_id WHERE (? IS NULL OR f.storyline_id=?) "
        "AND f.made_at=(SELECT MAX(g.made_at) FROM forecasts g WHERE g.storyline_id=f.storyline_id) "
        "ORDER BY l.pilot DESC, l.id", (lid, lid)).fetchall()
    out: dict[int, dict] = {}
    for r in rows:
        d = json.loads(r["detail"] or "{}")
        o = out.setdefault(r["storyline_id"], {"id": r["storyline_id"], "title": r["title"], "countries": _split(r["countries"]),
                                               "made_at": r["made_at"], "as_of": d.get("as_of"), "cell": d.get("cell"),
                                               "share": d.get("share"), "chances": {}})
        o["chances"][f"{r['kind']}_{r['horizon_days']}"] = {"chance": r["chance"], "base": d.get("base"), "cases": d.get("cases")}
    return list(out.values())


def settled(con, since: str = "", limit: int = 2000) -> list[dict]:
    """Forecasts already scored, newest first (for worldmodel's predictions record): each one chance, what it
    was about, its base rate, and whether it happened (outcome 1 or 0)."""
    rows = con.execute(
        "SELECT f.id, f.storyline_id, l.title, l.countries, f.made_at, f.horizon_days, f.kind, f.chance, f.method, "
        "f.outcome, f.scored_at, f.detail FROM forecasts f JOIN storylines l ON l.id=f.storyline_id "
        "WHERE f.outcome IS NOT NULL AND f.made_at>=? ORDER BY f.made_at DESC, f.id LIMIT ?",
        (since or "", max(1, min(int(limit), 10000)))).fetchall()
    out = []
    for r in rows:
        d = json.loads(r["detail"] or "{}")
        out.append({"id": r["id"], "storyline": r["storyline_id"], "title": r["title"], "countries": _split(r["countries"]),
                    "made_at": r["made_at"], "as_of": d.get("as_of"), "horizon_days": r["horizon_days"], "kind": r["kind"],
                    "chance": r["chance"], "base": d.get("base"), "cases": d.get("cases"), "method": r["method"],
                    "outcome": r["outcome"], "scored_at": r["scored_at"]})
    return out


def record(con) -> dict:
    """How settled forecasts did: count, Brier score, and against the base rate they carried."""
    rows = con.execute("SELECT kind, horizon_days, chance, outcome, detail FROM forecasts WHERE outcome IS NOT NULL").fetchall()
    res: dict[str, dict] = {}
    for r in rows:
        a = res.setdefault(f"{r['kind']}_{r['horizon_days']}", {"n": 0, "brier": 0.0, "base": 0.0})
        base = (json.loads(r["detail"] or "{}").get("base")) or 0.5
        a["n"] += 1
        a["brier"] += (r["chance"] - r["outcome"]) ** 2
        a["base"] += (base - r["outcome"]) ** 2
    return {k: {"cases": a["n"], "brier": round(a["brier"] / a["n"], 4),
                "skill": round(1 - a["brier"] / a["base"], 3) if a["base"] else None} for k, a in res.items()}


def backtest_saved() -> dict | None:
    try:
        return json.loads(config.path("state", "forecast_backtest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
