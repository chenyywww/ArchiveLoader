"""
BOOTH (booth.pm): the public display images of shop items.

Links:  an item, a shop (all pages, or one with ?page=N), or one page of a
category or search. Only what the site shows to everyone is read; purchased
files are not. A page answered with a human check is reported as unreadable;
other links are not affected.

The item data (.json) only names the reduced images shown on the page
("..._base_resized.jpg", at most about 1024 px). The enlarged images a click
opens are named by the item page itself (data-origin), so both are read.

An item is translated into the same shape as a post, so naming, recognising
existing files and downloading are shared with the other sites.
"""
import html
import json
import os
import re
import threading
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

import requests

from .model import LinkInfo, PostEntry, ResolveError
from .politeness import limiter
from .session import init_headers

DOMAIN = "booth.pm"
_NOT_SHOPS = {"www", "accounts", "manage", "asset", "apps", "api"}
_CARD = re.compile(r'<li\b[^>]*\bdata-product-id="\d+"[^>]*>.*?(?=<li\b[^>]*\bdata-product-id=|</ul>|\Z)',
                   re.S)
_TITLE = re.compile(r'class="[^"]*item-card__title-anchor[^"]*"[^>]*>(.*?)</a>', re.S)

_SHOP = re.compile(r'class="[^"]*item-card__shop-name(?:\s[^"]*)?"[^>]*>\s*([^<]+)<')


def is_booth(domain: str) -> bool:
    return domain == DOMAIN or domain.endswith("." + DOMAIN)


def parse(url: str) -> LinkInfo:
    parsed = urlparse(url)
    domain = parsed.netloc.lower()
    shop = domain[:-len(DOMAIN)].strip(".")
    if shop in _NOT_SHOPS:
        shop = ""
    parts = [p for p in parsed.path.split("/") if p]
    if parts and re.fullmatch(r"[a-z]{2}(-[a-z]{2})?", parts[0]):
        parts = parts[1:]  # /ja/, /zh-cn/ ...
    page = parse_qs(parsed.query).get("page", [""])[0]

    if len(parts) >= 2 and parts[0] == "items":
        item = re.match(r"\d+", parts[1])
        if item:
            return LinkInfo(url, "booth", DOMAIN, "booth", shop, item.group(0))
    if shop and (not parts or parts[0] in ("items", "item_lists")):
        path = "/items" if not parts or parts[0] == "items" else "/" + "/".join(parts[:2])
        query = [(k, v) for k, vs in parse_qs(parsed.query).items() for v in vs]
        address = f"https://{shop}.{DOMAIN}{path}" + (f"?{urlencode(query)}" if query else "")
        return LinkInfo(url, "booth", DOMAIN, "booth", shop, "", address, bool(page))
    if not shop and parts and parts[0] in ("browse", "search", "items"):
        return LinkInfo(url, "booth", DOMAIN, "booth", "", "", url, True)
    raise ResolveError("无法识别的 BOOTH 链接，支持：商品、店铺、分类页或搜索页")


def _no_shop(url: str) -> ResolveError:
    shop = urlparse(url).netloc.split(".")[0]
    hint = "，链接开头可能少了“://”" if shop.startswith("http") else ""
    return ResolveError(f"BOOTH 上没有“{shop}”这个店铺，请检查链接{hint}")


def item_url(item_id: str) -> str:
    return f"https://{DOMAIN}/ja/items/{item_id}"


def entries_from_page(text: str, link: LinkInfo) -> List[PostEntry]:
    found: Dict[str, PostEntry] = {}

    def add(item_id: str, name: str, shop: str, shop_name: str) -> None:
        if item_id not in found:
            found[item_id] = PostEntry(
                link=LinkInfo(link.url, "booth", DOMAIN, "booth", shop, item_id),
                post_id=item_id, title=name, published="", file_count=None,
                artist=shop_name or shop, preselect=False)

    for raw in re.findall(r'\bdata-item="([^"]*)"', text):      # shop pages
        try:
            item = json.loads(html.unescape(raw))
        except ValueError:
            continue
        shop = item.get("shop") or {}
        add(str(item["id"]), item.get("name", ""),
            urlparse(shop.get("url", "")).netloc.split(".")[0], shop.get("name", ""))
    if not found:
        for card in _CARD.findall(text):                        # category / search
            attrs = {k: html.unescape(v) for k, v in
                     re.findall(r'\b(data-product-[a-z]+)="([^"]*)"', card)}
            title = _TITLE.search(card)
            name = html.unescape(re.sub(r"<[^>]+>", "", title.group(1))).strip() if title else ""
            shop = _SHOP.search(card)
            add(attrs["data-product-id"], name or attrs.get("data-product-name", ""),
                attrs.get("data-product-brand", ""),
                html.unescape(shop.group(1)).strip() if shop else "")
    return list(found.values())


def next_page(text: str, address: str) -> str:
    for tag in re.findall(r"<a\b[^>]*>", text):
        if re.search(r'\brel="next"', tag):
            href = re.search(r'\bhref="([^"]+)"', tag)
            target = urljoin(address, html.unescape(href.group(1))) if href else ""
            return target if urlparse(target).netloc == urlparse(address).netloc else ""
    return ""


def image_key(url: str) -> str:
    """The same for an enlarged image and its reduced version."""
    stem = os.path.splitext(os.path.basename(urlparse(url).path))[0]
    return stem.removesuffix("_base_resized")


def enlarged_images(page: str) -> Dict[str, str]:
    """{image_key: address} of the images a click on the item page opens."""
    found: Dict[str, str] = {}
    for value in re.findall(r'\bdata-origins?="([^"]*)"', page):
        for address in re.findall(r'https://[^"\s,\]]+', html.unescape(value).replace("\\/", "/")):
            found.setdefault(image_key(address), address)
    return found


def as_post(item: Dict[str, Any], enlarged: Dict[str, str]) -> Dict[str, Any]:
    shop = item.get("shop") or {}
    files = []
    for image in item.get("images") or []:
        address = image.get("original")
        if address:
            address = enlarged.get(image_key(address), address)
            # The site's names are random ids: files are simply numbered.
            files.append({"name": os.path.splitext(urlparse(address).path)[1] or ".jpg",
                          "url": address, "preview_only": False})
    return {"post": {
        "id": str(item["id"]), "service": "booth", "user": shop.get("subdomain", ""),
        "artist": shop.get("name") or shop.get("subdomain", ""),
        "title": item.get("name", ""), "published": item.get("published_at") or "",
        "content": html.escape(item.get("description") or "").replace("\n", "<br>"),
        "files": files}}


class Booth:
    def __init__(self, fetch: Optional[Callable[[str, Dict[str, str]], requests.Response]] = None):
        self._session = requests.Session()
        self._session.headers.update(init_headers)
        self._fetch = fetch or (lambda url, cookies: self._session.get(
            url, cookies=cookies, timeout=(15, 40)))
        # Asks the user whether they are 18 or older, as BOOTH does before it
        # opens an adult item. Called from worker threads.
        self.confirm_adult: Callable[[], bool] = lambda: False
        self.declined = False   # don't ask again for every item of one batch
        self._ask_lock = threading.Lock()

    def _is_adult(self) -> bool:
        with self._ask_lock:
            if not self.declined:
                self.declined = not self.confirm_adult()
            return not self.declined

    def _get(self, url: str, check: Optional[Callable[[], None]],
             cookies: Optional[Dict[str, str]] = None) -> requests.Response:
        last = ""
        for attempt in range(3):
            limiter.wait(url, check, spaced=True)
            try:
                response = self._fetch(url, cookies or {})
            except requests.RequestException as error:
                last = str(error)
                continue
            if urlparse(url).path != "/" and urlparse(response.url).path in ("", "/"):
                # An unknown shop is sent to the front page, which shows a
                # human check of its own: that says nothing about other pages.
                raise _no_shop(url)
            if limiter.note(response):
                last = "网站提示请求过于频繁"
                continue
            if response.headers.get("cf-mitigated") == "challenge":
                raise ResolveError("BOOTH 对这个页面返回了真人验证，程序读不到内容"
                                   "（浏览器里不一定会看到）。可以直接重试")
            if response.status_code == 404:
                raise ResolveError("BOOTH 上没有这个页面，可能已下架")
            if response.status_code < 400:
                response.encoding = "utf-8"
                return response
            last = f"HTTP {response.status_code}"
            if response.status_code < 500:
                break
        raise ResolveError(f"BOOTH 请求失败：{url}（{last}）")

    def list_items(self, link: LinkInfo, on_page: Callable[[List[PostEntry], int], None],
                   check: Callable[[], None]) -> None:
        address, page, seen = link.list_url, 1, set()
        while address and address not in seen:
            seen.add(address)
            text = self._get(address, check).text
            entries = entries_from_page(text, link)
            on_page(entries, page)
            if link.one_page or not entries:
                break
            address = next_page(text, address)
            page += 1

    def detail(self, item_id: str, check: Optional[Callable[[], None]] = None,
               _listed: Any = None) -> Dict[str, Any]:
        try:
            item = self._get(item_url(item_id) + ".json", check).json()
        except ValueError as error:
            raise ResolveError(f"商品 {item_id} 数据格式异常") from error
        if not item.get("images"):
            return as_post(item, {})
        cookies = {}
        if item.get("is_adult"):
            if not self._is_adult():
                raise ResolveError("这是成人商品，BOOTH 要求先确认已满 18 岁")
            cookies = {"adult": "t"}  # what "yes" on BOOTH's own question sets
        page = self._get(item_url(item_id), check, cookies).text
        if "js-approve-adult" in page:
            raise ResolveError(f"商品 {item_id}：BOOTH 仍在询问年龄，读不到大图地址")
        return as_post(item, enlarged_images(page))
