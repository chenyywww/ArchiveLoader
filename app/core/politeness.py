"""
Rules that keep the load on the source sites low. Shared by everything that
talks to them (API, post pages, file servers), per site, not per server.

* API and page requests: at most one per second.
* A site that answers 429 (or 503 with Retry-After) gets a break from ALL
  requests, for as long as it asks, else 1, 2, 4... minutes.
* At most MAX_WORKERS downloads at once.
* An address that answered 404 is not asked again for a while.

Nothing here runs on its own: every request starts with a user action.
"""
import threading
import time
from email.utils import parsedate_to_datetime
from typing import Callable, Dict, Optional
from urllib.parse import urlparse

import requests

MAX_WORKERS = 5
MAX_NOT_FOUND = 2          # servers asked before a file counts as missing
REQUEST_INTERVAL = 1.0
DEFAULT_BREAK = 60.0
LONGEST_BREAK = 3600.0
NOT_FOUND_TTL = 3600.0


def site_of(url: str) -> str:
    """n3.pawchive.pw and pawchive.pw are one site; IPs and ports are kept."""
    host = urlparse(url).netloc.lower()
    labels = host.split(".")
    return host if labels[-1].split(":")[0].isdigit() else ".".join(labels[-2:])


def retry_after(response: requests.Response) -> Optional[float]:
    value = (response.headers.get("Retry-After") or "").strip()
    if not value:
        return None
    if value.isdigit():
        return float(value)
    try:
        return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError):
        return None


class SiteLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next: Dict[str, float] = {}
        self._break_until: Dict[str, float] = {}
        self._strikes: Dict[str, int] = {}
        self._not_found: Dict[str, float] = {}
        self.on_break: Callable[[str, float], None] = lambda site, seconds: None

    def wait(self, url: str, check: Optional[Callable[[], None]] = None,
             spaced: bool = False) -> None:
        """Return when a request to the site is due. `check` is called while
        waiting and may raise to give up. `spaced`: API or page request."""
        site = site_of(url)
        while True:
            with self._lock:
                now = time.time()
                due = self._break_until.get(site, 0.0)
                if spaced:
                    due = max(due, self._next.get(site, 0.0))
                if due <= now:
                    if spaced:
                        self._next[site] = now + REQUEST_INTERVAL
                    return
            if check:
                check()
            time.sleep(min(0.2, max(0.01, due - now)))

    def note(self, response: requests.Response) -> bool:
        """Look at an answer; True when the site asked for a break."""
        site = site_of(response.url)
        asked = retry_after(response)
        if response.status_code == 429 or (response.status_code == 503 and asked is not None):
            with self._lock:
                now = time.time()
                if self._break_until.get(site, 0.0) > now and asked is None:
                    return True  # answers to requests already under way
                strikes = self._strikes.get(site, 0)
                self._strikes[site] = strikes + 1
                seconds = min(LONGEST_BREAK,
                              asked if asked is not None else DEFAULT_BREAK * 2 ** min(strikes, 6))
                self._break_until[site] = max(self._break_until.get(site, 0.0), now + seconds)
            self.on_break(site, seconds)
            return True
        if response.status_code < 400:
            with self._lock:
                self._strikes.pop(site, None)
        return False

    # ------------------------------------------------- remembered 404s
    def remember_not_found(self, url: str) -> None:
        with self._lock:
            now = time.time()
            if len(self._not_found) > 20000:
                self._not_found = {u: t for u, t in self._not_found.items() if t > now}
            self._not_found[url] = now + NOT_FOUND_TTL

    def known_not_found(self, url: str) -> bool:
        with self._lock:
            return self._not_found.get(url, 0.0) > time.time()


limiter = SiteLimiter()
