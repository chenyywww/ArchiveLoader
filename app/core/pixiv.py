"""
Pixiv (pixiv.net): illustrations, manga and animations at original size.

Links:  one artwork, or a user's works (all, illustrations or manga only, or
one tag). Without a login the site shows works for all ages only; for the
others the user logs in on Pixiv's own page (gui/pixiv_login.py) and the
program uses that session. The session is sent to www.pixiv.net only.

An artwork is translated into the same shape as a post (see booth.py).
"""
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

import requests

from .model import LinkInfo, PostEntry, ResolveError
from .politeness import limiter
from .session import init_headers

DOMAIN = "www.pixiv.net"
WORKS_PER_PAGE = 48          # as on the site's own pages
ANIMATION = 2                # illustType
_KINDS = {"artworks": ("illusts", "manga"), "illustrations": ("illusts",), "manga": ("manga",)}
_LOGIN = "菜单“账号 → 登录 Pixiv”"

Check = Optional[Callable[[], None]]


def is_pixiv(domain: str) -> bool:
    return domain in ("pixiv.net", DOMAIN)


def is_session(value: str) -> bool:
    """A PHPSESSID of a logged-in user: "<user id>_<random>". Guests get one
    without the user id."""
    return bool(re.fullmatch(r"\d+_[0-9A-Za-z]+", value or ""))


def parse(url: str) -> LinkInfo:
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    parts = [unquote(p) for p in parsed.path.split("/") if p]
    if parts and re.fullmatch(r"[a-z]{2}", parts[0]):
        parts = parts[1:]  # /en/
    if len(parts) >= 2 and parts[0] == "artworks" and parts[1].isdigit():
        return LinkInfo(url, "pixiv", DOMAIN, "pixiv", "", parts[1])
    if parts == ["member_illust.php"] and query.get("illust_id", [""])[0].isdigit():
        return LinkInfo(url, "pixiv", DOMAIN, "pixiv", "", query["illust_id"][0])
    if len(parts) >= 2 and parts[0] == "users" and parts[1].isdigit():
        kind = parts[2] if len(parts) > 2 else "artworks"
        if kind in _KINDS:
            address = f"https://{DOMAIN}/users/{parts[1]}/{kind}"
            if len(parts) > 3:
                address += "/" + quote(parts[3], safe="")
            return LinkInfo(url, "pixiv", DOMAIN, "pixiv", parts[1], "", address)
    raise ResolveError("无法识别的 Pixiv 链接，支持：作品（/artworks/数字）和用户作品页（/users/数字/artworks）")


def item_url(item_id: str) -> str:
    return f"https://{DOMAIN}/artworks/{item_id}"


def site_date(text: str) -> str:
    """Japan time, as the site shows it: listings use +09:00, details UTC."""
    try:
        return datetime.fromisoformat(text).astimezone(timezone(timedelta(hours=9))).isoformat()
    except ValueError:
        return text or ""


def entry_of(work: Dict[str, Any], link: LinkInfo) -> PostEntry:
    item_id = str(work["id"])
    return PostEntry(
        link=LinkInfo(link.url, "pixiv", DOMAIN, "pixiv", str(work["userId"]), item_id),
        post_id=item_id, title=work.get("title") or "",
        published=site_date(work.get("createDate") or "")[:10],
        file_count=1 if work.get("illustType") == ANIMATION else int(work.get("pageCount") or 1),
        artist=work.get("userName") or str(work["userId"]), raw={"work": work})


def animation_name(item_id: str, frames: List[Dict[str, Any]]) -> str:
    """The archive holds only the frames; their timing goes into the name."""
    delays = {f.get("delay") for f in frames}
    timing = f"_{delays.pop()}ms" if len(delays) == 1 else ""
    return f"{item_id}_ugoira{timing}.zip"


class Pixiv:
    def __init__(self, fetch: Optional[Callable[[str], requests.Response]] = None):
        self._http = requests.Session()
        self._http.headers.update({**init_headers, "Accept": "application/json",
                                   "Referer": f"https://{DOMAIN}/"})
        self._fetch = fetch or (lambda url: self._http.get(url, timeout=(15, 40)))
        self._lock = threading.Lock()
        self.session = ""
        self.logged_in = False
        self.notice = ""  # what the user should know about the last listing

    def set_session(self, value: str) -> None:
        with self._lock:
            self._http.cookies.clear()
            self.logged_in = is_session(value)
            self.session = value if self.logged_in else ""
            if self.logged_in:
                self._http.cookies.set("PHPSESSID", value, domain=".pixiv.net", secure=True)

    def _get(self, path: str, check: Check) -> Any:
        url, last = f"https://{DOMAIN}{path}", ""
        for attempt in range(3):
            limiter.wait(url, check, spaced=True)
            try:
                response = self._fetch(url)
            except requests.RequestException as error:
                last = str(error)
                continue
            if limiter.note(response):
                last = "网站提示请求过于频繁"
                continue
            if response.headers.get("cf-mitigated") == "challenge":
                raise ResolveError("Pixiv 对这个页面返回了真人验证，程序读不到内容。可以直接重试")
            if response.status_code >= 500:
                last = f"HTTP {response.status_code}"
                continue
            try:
                answer = response.json()
            except ValueError:
                raise ResolveError(f"Pixiv 返回的数据格式异常（HTTP {response.status_code}）") from None
            if response.status_code >= 400 or answer.get("error"):
                reason = answer.get("message") or f"HTTP {response.status_code}"
                hint = "" if self.logged_in else f"。也可能需要登录：{_LOGIN}"
                raise ResolveError(f"Pixiv：{reason}{hint}")
            return answer["body"]
        raise ResolveError(f"Pixiv 请求失败：{url}（{last}）")

    def _session_notice(self, check: Check) -> str:
        if not self.logged_in:
            return f"未登录 Pixiv，只能看到全年龄作品；要看其他作品请先登录：{_LOGIN}"
        status = self._get("/touch/ajax/user/self/status?lang=ja", check)
        if not (status.get("user_status") or {}).get("is_logged_in"):
            return f"Pixiv 登录已失效，只能看到全年龄作品；请重新登录：{_LOGIN}"
        return ""

    def list_items(self, link: LinkInfo, on_page: Callable[[List[PostEntry], int], None],
                   check: Check) -> None:
        self.notice = ""
        parts = [unquote(p) for p in urlparse(link.list_url).path.split("/") if p]
        kind, tag = parts[2], parts[3] if len(parts) > 3 else ""
        self.notice = self._session_notice(check)
        everything = self._get(f"/ajax/user/{link.user_id}/profile/all?lang=ja", check)
        # A user without works has [] instead of {}.
        ids = sorted({i for group in _KINDS[kind] for i in (everything.get(group) or {})},
                     key=int, reverse=True)
        for page, start in enumerate(range(0, len(ids), WORKS_PER_PAGE), start=1):
            wanted = ids[start:start + WORKS_PER_PAGE]
            query = urlencode([("ids[]", i) for i in wanted]
                              + [("work_category", "illustManga"),
                                 ("is_first_page", int(page == 1)), ("lang", "ja")])
            works = self._get(f"/ajax/user/{link.user_id}/profile/illusts?{query}", check)["works"]
            on_page([entry_of(works[i], link) for i in wanted
                     if works.get(i) and not works[i].get("isMasked")
                     and (not tag or tag in works[i].get("tags", []))], page)

    def detail(self, item_id: str, check: Check = None,
               listed: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """`listed`: the entry's listing data, which saves a request."""
        work = (listed or {}).get("work") or self._get(f"/ajax/illust/{item_id}?lang=ja", check)
        if work.get("illustType") == ANIMATION:
            data = self._get(f"/ajax/illust/{item_id}/ugoira_meta?lang=ja", check)
            files = [(data.get("originalSrc"), animation_name(item_id, data.get("frames") or []))]
        else:
            pages = self._get(f"/ajax/illust/{item_id}/pages?lang=ja", check)
            originals = [(p.get("urls") or {}).get("original") for p in pages]
            files = [(url, (url or "").rsplit("/", 1)[-1]) for url in originals]
        if not files or not all(url for url, _ in files):
            raise ResolveError("Pixiv 没有给出这件作品的原图地址"
                               + ("，请检查账号是否允许显示这类作品" if self.logged_in
                                  else f"，需要先登录：{_LOGIN}"))
        return {"post": {
            "id": str(item_id), "service": "pixiv", "user": str(work["userId"]),
            "artist": work.get("userName") or str(work["userId"]),
            "title": work.get("title") or "", "published": site_date(work.get("createDate") or ""),
            "content": work.get("description") or "",
            "files": [{"name": name, "url": url, "preview_only": False} for url, name in files]}}
