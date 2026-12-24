"""
Temporary links to files the site keeps no permanent copy of.

Pawchive marks such files "preview_only": /data/... answers 404 for them. For
a while after a post was imported, its web page links each one to the full
file instead: https://t<N>.<site>/f/<id>/<name>?e=<expiry>&s=<signature>.
The API does not return these links, so they are read from the page. Archives
of posts the site has not fully archived are listed only there. Older
posts have none; only the site's small preview image is left then.
"""
import json
import re
import threading
import time
from html import unescape
from typing import Callable, Dict, List, Optional
from urllib.parse import parse_qs, unquote, urlparse

import requests

from .local_index import is_page_only, url_key
from .session import init_headers
from .task_store import Task

PAGE_TTL = 600         # reuse one page's links for this long
PAGE_INTERVAL = 1.0    # at most one page request per second
EXPIRY_SLACK = 60      # do not start on a link about to expire

_ANCHOR = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.S | re.I)
_ATTR = re.compile(r"""([\w-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_THUMB = re.compile(r"""/thumbnail(/data/[^"'\s>?]+)""")


def preview_url(domain: str, file_url: str) -> str:
    """The site's preview image of a file: https://img.<site>/thumbnail/data/..."""
    path = urlparse(file_url).path
    data_path = path[path.index("/data/"):] if "/data/" in path else path
    return f"https://img.{domain}/thumbnail{data_path}"


def is_relay_url(url: str, domain: str) -> bool:
    parsed = urlparse(url)
    return (parsed.scheme == "https" and parsed.path.startswith("/f/")
            and re.fullmatch(r"t\d*\." + re.escape(domain), parsed.netloc.lower()) is not None)


def expires_at(url: str) -> float:
    try:
        return float(parse_qs(urlparse(url).query)["e"][0])
    except (KeyError, ValueError):
        return float("inf")


class PageLinks:
    """The temporary links of one post page."""

    def __init__(self, html: str, domain: str):
        self.by_hash: Dict[str, str] = {}
        self.by_name: Dict[str, Optional[str]] = {}  # None: name used twice
        self.by_id: Dict[str, str] = {}
        self.files: List[Dict[str, str]] = []        # url (no signature), name, hash
        for attributes, inner in _ANCHOR.findall(html):
            attrs = {k.lower(): unescape(a or b) for k, a, b in _ATTR.findall(attributes)}
            href = attrs.get("href", "")
            if not is_relay_url(href, domain):
                continue
            thumb = _THUMB.search(inner)
            if thumb:
                self.by_hash.setdefault(url_key(thumb.group(1)), href)
            name = attrs.get("download", "").strip() or \
                unquote(urlparse(href).path.rsplit("/", 1)[-1])
            if url_key(href) not in self.by_id:
                self.by_id[url_key(href)] = href
                self.files.append({"url": href.split("?", 1)[0], "name": name,
                                   "hash": url_key(thumb.group(1)) if thumb else ""})
            if name:
                known = self.by_name.get(name, href)
                self.by_name[name] = href if known == href else None


class RelayLinks:
    """Finds the temporary link of a task; one page request serves a whole post."""

    def __init__(self, names_of_post: Callable[[Task], Dict[str, str]],
                 fetch_page: Optional[Callable[[str], str]] = None):
        self._names_of_post = names_of_post  # {file hash: name on the site}
        self._fetch_page = fetch_page or self._request_page
        self._lock = threading.Lock()
        self._post_locks: Dict[str, threading.Lock] = {}
        self._pages: Dict[str, tuple] = {}   # post url -> (fetched at, PageLinks)
        self._next_request = 0.0

    def link_for(self, task: Task, newer_than: float = 0.0) -> Optional[str]:
        """The link, or None when the page offers none. A page fetched before
        `newer_than` is not reused. Raises RequestException when the page
        could not be read (which says nothing about the file)."""
        if not task.post_url:
            return None
        with self._lock:
            post_lock = self._post_locks.setdefault(task.post_url, threading.Lock())
        with post_lock:
            fetched, page = self._pages.get(task.post_url, (0.0, None))
            link = self._usable(page, task)
            stale = time.time() - fetched > PAGE_TTL or fetched < newer_than
            expired = page is not None and link is None and self._find(page, task) is not None
            if page is None or stale or expired:
                self._wait_turn()
                domain = urlparse(task.post_url).netloc.lower()
                page = PageLinks(self._fetch_page(task.post_url), domain)
                self._pages[task.post_url] = (time.time(), page)
                link = self._usable(page, task)
            return link

    def page_files(self, post_url: str) -> List[Dict[str, str]]:
        """All files the post page links temporarily (page fetched afresh)."""
        with self._lock:
            post_lock = self._post_locks.setdefault(post_url, threading.Lock())
        with post_lock:
            self._wait_turn()
            page = PageLinks(self._fetch_page(post_url), urlparse(post_url).netloc.lower())
            self._pages[post_url] = (time.time(), page)
            return page.files

    def _find(self, page: PageLinks, task: Task) -> Optional[str]:
        key = url_key(task.url)
        if is_page_only(task.url):
            return page.by_id.get(key)
        if key in page.by_hash:
            return page.by_hash[key]
        return page.by_name.get(self._names_of_post(task).get(key, ""))

    def _usable(self, page: Optional[PageLinks], task: Task) -> Optional[str]:
        link = self._find(page, task) if page else None
        return link if link and expires_at(link) - EXPIRY_SLACK > time.time() else None

    def _wait_turn(self) -> None:
        with self._lock:
            now = time.time()
            turn = max(now, self._next_request)
            self._next_request = turn + PAGE_INTERVAL
        time.sleep(max(0.0, turn - now))

    @staticmethod
    def _request_page(url: str) -> str:
        last: Optional[Exception] = None
        for attempt in range(3):
            try:
                response = requests.get(url, headers=init_headers, timeout=(10, 30))
                if response.status_code in (404, 410):
                    return ""  # the post itself is gone: no links
                response.raise_for_status()
                response.encoding = "utf-8"
                return response.text
            except requests.RequestException as error:
                last = error
                if attempt < 2:
                    time.sleep(3 * (attempt + 1))
        raise last


def names_from_detail(detail: Dict) -> Dict[str, str]:
    post = detail.get("post", detail)
    items: List[Dict] = list(post.get("attachments") or [])
    if post.get("file"):
        items.append(post["file"])
    return {url_key(i["path"]): i.get("name") or "" for i in items if i.get("path")}


def read_json(path) -> Dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}
