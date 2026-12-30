"""The client: one method per call of /api/v1. Each gives back plain dicts and lists."""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

VERSION = 1


class NewsdeskError(RuntimeError):
    """Newsdesk is not running or refused; the message says what to do."""


class Client:
    def __init__(self, url: str | None = None, token: str | None = None, timeout: float = 60):
        """url: where Newsdesk is (default NEWSDESK_URL, else this PC). token: needed only from another machine on the
        network (default NEWSDESK_API_TOKEN)."""
        self.url = (url or os.environ.get("NEWSDESK_URL") or "http://127.0.0.1:8020").rstrip("/")
        self.token = token or os.environ.get("NEWSDESK_API_TOKEN")
        self.timeout = timeout
        self._open = urllib.request.build_opener(urllib.request.ProxyHandler({})).open   # never through a web proxy

    # ------------------------------------------------------------------ plumbing
    def _call(self, path: str, method: str = "GET") -> dict:
        headers = {"Accept": "application/json", **({"Authorization": f"Bearer {self.token}"} if self.token else {})}
        req = urllib.request.Request(self.url + path, headers=headers, method=method, data=b"" if method == "POST" else None)
        try:
            with self._open(req, timeout=self.timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                why = json.loads(exc.read().decode("utf-8")).get("detail")
            except (ValueError, AttributeError):
                why = exc.reason
            if isinstance(why, list):            # a wrong value for an option
                why = "; ".join(f"{'.'.join(str(x) for x in w.get('loc', [])[1:])}: {w.get('msg')}" for w in why)
            raise NewsdeskError(str(why)) from None
        except (urllib.error.URLError, OSError) as exc:
            raise NewsdeskError(f"Cannot reach Newsdesk at {self.url} ({getattr(exc, 'reason', exc)}). Is it running (start.bat)?") from None

    def get(self, path: str, **options) -> dict:
        """Any /api/v1 call as it comes, for example get("/stories", days=1)."""
        q = {k: (str(v).lower() if isinstance(v, bool) else v) for k, v in options.items() if v not in (None, "")}
        got = self._call("/api/v1" + path + ("?" + urllib.parse.urlencode(q) if q else ""))
        if got.get("version") != VERSION:
            raise NewsdeskError(f"Newsdesk answered with API version {got.get('version')}; this client reads version {VERSION}.")
        return got

    @staticmethod
    def _part(x) -> str:
        return urllib.parse.quote(str(x), safe="")

    # ------------------------------------------------------------------ stories and storylines
    def stories(self, days: float = 2, min_outlets: int = 2, country: str = "", topic: str = "", q: str = "", min_score: float = 0,
                sort: str = "score", limit: int = 30) -> list[dict]:
        """The top stories, most important first."""
        return self.get("/stories", days=days, min_outlets=min_outlets, country=country, topic=topic, q=q, min_score=min_score,
                        sort=sort, limit=limit)["stories"]

    def story(self, story_id: int, limit: int = 100) -> dict:
        """One story with `story`, `storyline`, `articles` (newest first), `events` and `claims`."""
        return self.get(f"/stories/{int(story_id)}", limit=limit)

    def story_sides(self, story_id: int, by: str = "region") -> list[dict]:
        return self.get(f"/stories/{int(story_id)}/sides", by=by)["sides"]

    def storylines(self, days: int = 30, watched: bool = False, q: str = "", limit: int = 50) -> list[dict]:
        return self.get("/storylines", days=days, watched=watched, q=q, limit=limit)["storylines"]

    def storyline(self, storyline_id: int, days: int = 30) -> dict:
        """One storyline with `storyline`, `days` and `stories`."""
        return self.get(f"/storylines/{int(storyline_id)}", days=days)

    def timeline(self, storyline_id: int, days: int = 90) -> list[dict]:
        return self.get(f"/storylines/{int(storyline_id)}/timeline", days=days)["events"]

    def storyline_sides(self, storyline_id: int, days: int = 30, by: str = "region") -> list[dict]:
        return self.get(f"/storylines/{int(storyline_id)}/sides", days=days, by=by)["sides"]

    # ------------------------------------------------------------------ finding things
    def search(self, q: str, country: str = "", language: str = "", since: str = "", until: str = "", sort: str = "newest",
               copies: bool = False, limit: int = 50, offset: int = 0) -> list[dict]:
        """Articles with these words in the headline or opening lines."""
        got = self.get("/search", q=q, country=country, language=language, since=since, until=until, sort=sort, copies=copies,
                       limit=limit, offset=offset)
        if got.get("error"):
            raise NewsdeskError(got["error"])
        return got["articles"]

    def article(self, article_id: int, fetch: bool = False, wait: float = 40) -> dict:
        """One article with `paragraphs`. fetch=True asks Newsdesk to get and translate the full text first when it does not
        have it yet, as opening the article there does; that works on the Newsdesk PC only."""
        got = self.get(f"/articles/{int(article_id)}")
        if fetch and got["state"] in ("new", "waiting"):
            self._call(f"/api/read/{int(article_id)}/start", "POST")
            end = time.monotonic() + wait
            while time.monotonic() < end:
                time.sleep(1)
                got = self.get(f"/articles/{int(article_id)}")
                if got["state"] in ("done", "failed", "waiting"):
                    break
        return got

    def people(self, kind: str = "", country: str = "", days: int = 7, q: str = "", limit: int = 50) -> list[dict]:
        return self.get("/people", kind=kind, country=country, days=days, q=q, limit=limit)["people"]

    def person(self, person_id: str, days: int = 30) -> dict:
        """One person, organisation or place, with `person` and `stories`."""
        return self.get(f"/people/{self._part(person_id)}", days=days)

    def entities(self, kind: str = "", days: float = 7) -> list[dict]:
        """Companies, sectors and markets from the names files."""
        return self.get("/entities", kind=kind, days=days)["entities"]

    def entity_stories(self, entity_id: str, days: float = 7, min_outlets: int = 1, limit: int = 50) -> list[dict]:
        return self.get(f"/entities/{self._part(entity_id)}/stories", days=days, min_outlets=min_outlets, limit=limit)["stories"]

    # ------------------------------------------------------------------ what the analysis found
    def coming(self, days: int = 30, group: str = "", storyline: int = 0) -> list[dict]:
        """Dates ahead named in the news."""
        return self.get("/coming", days=days, group=group, storyline=storyline)["items"]

    def signs(self, days: int = 30) -> dict:
        """Early signs before big stories."""
        return self.get("/signs", days=days)

    def blind_spots(self, country: str = "", days: int = 30) -> dict:
        """Big stories one country's outlets missed or carried late."""
        return self.get("/blind-spots", country=country, days=days)

    def trending(self, place: str = "", hours: float = 24, coverage: str = "", sport: bool = False, limit: int = 50) -> list[dict]:
        """What people search for."""
        return self.get("/trending", place=place, hours=hours, coverage=coverage, sport=sport, limit=limit)["items"]

    def week(self, week: str = "") -> dict:
        """The weekly report: the latest finished week, one starting on a given Monday, or "now"."""
        return self.get("/week", week=week)["report"]

    def summary(self) -> dict:
        """The package Newsdesk writes for worldmodel."""
        return self.get("/summary")["summary"]

    def now(self, have: int = 0) -> dict:
        """The newest edition of the news for the Reader: mode, checked_at, send, edition and (when send is true) the page.
        Pass the id of the last edition you delivered as `have`; asking changes nothing in Newsdesk."""
        return self.get("/now", have=have or None)
