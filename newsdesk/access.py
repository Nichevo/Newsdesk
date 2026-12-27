"""Who may call Newsdesk.

This PC may use everything. Settings `api_lan` lets other machines on the network read /api/v1 (and nothing else),
with the token NEWSDESK_API_TOKEN from .env. The pages, the older /api/ calls and every button stay on this PC.

Two checks also protect the PC itself from web pages open in its browser: a request must be addressed to
localhost (so a site cannot point its own name at 127.0.0.1 and read Newsdesk), and a page from another site
cannot press Newsdesk's buttons.
"""

from __future__ import annotations

import hmac
import ipaddress
import os
from urllib.parse import urlsplit

from newsdesk import config

TOKEN = "NEWSDESK_API_TOKEN"
LEAST = 16                       # a shorter token is not accepted
LOCAL_NAMES = {"localhost", "127.0.0.1", "::1", "host.docker.internal", "testserver"}   # testserver: the tests' own client


def token() -> str:
    """The token from .env, or empty when there is none that is long enough."""
    t = (os.environ.get(TOKEN) or "").strip()
    return t if len(t) >= LEAST else ""


def lan_open() -> bool:
    """Whether Newsdesk should listen on the network: the switch is on and there is a token."""
    return bool(config.load_settings().get("api_lan")) and bool(token())


def is_local(peer: str | None) -> bool:
    if peer in (None, "testclient"):
        return True
    try:
        ip = ipaddress.ip_address(peer.split("%")[0])
    except ValueError:
        return False
    return (getattr(ip, "ipv4_mapped", None) or ip).is_loopback


def host_name(host: str) -> str:
    """The name in a Host header or an address, without the port."""
    try:
        return (urlsplit("//" + host).hostname or "").lower()
    except ValueError:
        return ""


def given(headers) -> str:
    a = headers.get("authorization") or ""
    return a[7:].strip() if a[:7].lower() == "bearer " else (headers.get("x-newsdesk-token") or "").strip()


def refuse(method: str, path: str, peer: str | None, headers) -> tuple[int, str] | None:
    """Why this request is not answered (status and words), or None when it is fine."""
    if is_local(peer):
        if host_name(headers.get("host") or "localhost") not in LOCAL_NAMES:
            return 403, "Newsdesk answers this PC at http://localhost:8020 only, not under another name."
        origin = headers.get("origin")
        if method not in ("GET", "HEAD", "OPTIONS") and origin and host_name(urlsplit(origin).netloc) not in LOCAL_NAMES:
            return 403, "Another website asked for this, so Newsdesk did not do it."
        return None
    if not lan_open():
        return 403, "Newsdesk only answers the PC it runs on. System > For other apps can open its API to your network."
    if path != "/api/v1" and not path.startswith("/api/v1/"):
        return 403, "Only the API under /api/v1 is open to the network. Newsdesk's pages stay on the PC it runs on."
    if method not in ("GET", "HEAD"):
        return 403, "The API only reads."
    if not hmac.compare_digest(given(headers).encode(), token().encode()):
        return 401, f"This needs the token: send the header 'Authorization: Bearer ...' with {TOKEN} from .env on the Newsdesk PC."
    return None
