"""
Turn links into posts, and posts into download tasks.

This module talks to Kemono / Coomer; BOOTH is handled by booth.py, Pixiv
by pixiv.py. Everything
from the file list on (naming, recognising files, tasks) is shared.

File naming and folder layout follow the existing CLI exactly
(<root>/<site>/<name-service-id>/posts/<id>_<title>/<n>-<file name>), so files
downloaded earlier are recognised instead of being downloaded again.
"""
import json
import os
import re
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests

from . import booth, pixiv
from .config import CACHE_DIR, Config, get_domains
from .local_index import (  # noqa: F401 (url_key re-exported)
    content_hash, drop_previews, get_index, reconcile, url_key,
)
from .model import (  # noqa: F401 (re-exported)
    Cancelled, LinkInfo, PostEntry, ResolveError,
)
from .politeness import REQUEST_INTERVAL, limiter
from .post_info import save_post_info
from .relay import RelayLinks, names_from_detail, read_json
from .task_store import PREVIEW_ONLY
from .session import cookie_map, headers, init_headers

POST_CACHE = Path(CACHE_DIR) / "posts"        # API data per post, <user>/<post>.json
PROFILES_PATH = os.path.join(CACHE_DIR, "profiles.json")
PAGE_SIZE = 50


def parse_link(url: str) -> LinkInfo:
    url = url.strip()
    if not url:
        raise ResolveError("链接为空")
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    parsed = urlparse(url)
    domain = parsed.netloc.lower()
    if domain.startswith("www."):
        domain = domain[4:]
    if booth.is_booth(domain):
        return booth.parse(url)
    if pixiv.is_pixiv(domain):
        return pixiv.parse(url)
    domains = get_domains()
    site = next((key for key, value in domains.items() if value.lower() == domain), None)
    if site is None:
        raise ResolveError(
            f"不支持的网站：{domain}（当前支持：{', '.join(domains.values())}、booth.pm、pixiv.net，"
            "前两个可在设置里修改域名）"
        )
    parts = [p for p in parsed.path.split("/") if p]
    # service/user/<id>[/post/<post_id>]
    if len(parts) >= 3 and parts[1] == "user":
        service, user_id = parts[0], parts[2]
        post_id = parts[4] if len(parts) >= 5 and parts[3] == "post" else ""
        return LinkInfo(url, site, domain, service, user_id, post_id)
    raise ResolveError("无法识别的链接格式，应为 .../服务/user/作者ID 或 .../服务/user/作者ID/post/帖子ID")


def build_file_list(post_json: Dict[str, Any], default_server: str) -> List[Dict[str, Any]]:
    """Every file of a post: attachments in the site's order plus the main file.

    The main file comes first when the previews name its server, as the
    original downloader numbered it; that tool skipped it otherwise, so then
    it goes last and earlier downloads keep their numbers.
    """
    previews = post_json.get("previews", []) or []
    post = post_json.get("post", post_json)
    if "files" in post:
        return list(post["files"])  # already in the common form (BOOTH, Pixiv)
    attachments = post.get("attachments", []) or []
    all_data = previews + attachments
    files: List[Dict[str, Any]] = []

    def server_for(path: str) -> Optional[str]:
        match = next((item for item in all_data
                      if item.get("path") == path and "server" in item), None)
        return match.get("server").rstrip("/") if match and match.get("server") else None

    partial = not is_complete(post_json)

    main = post.get("file") or {}
    if main.get("path"):
        server = server_for(main["path"])
        if server:
            files.append({"name": main.get("name", "unknown"),
                          "url": f"{server}/data{main['path']}",
                          "preview_only": partial or bool(main.get("preview_only"))})

    for attachment in attachments:
        if not attachment.get("path"):
            continue
        server = server_for(attachment["path"]) or default_server
        url = f"{server}/data{attachment['path']}"
        if url not in [f["url"] for f in files]:
            files.append({"name": attachment.get("name", "unknown"), "url": url,
                          "preview_only": partial or bool(attachment.get("preview_only"))})

    if main.get("path") and url_key(main["path"]) not in {url_key(f["url"]) for f in files}:
        server = (main.get("server") or default_server).rstrip("/")
        files.append({"name": main.get("name", "unknown"), "url": f"{server}/data{main['path']}",
                      "preview_only": partial or bool(main.get("preview_only"))})
    return files


def sanitize_filename(name: str) -> str:
    """File name rule of the original downloader (kept for compatibility)."""
    return re.sub(r'[\\/*?"<>|]', "", name or "").replace(" ", "_")


def sanitize_title(title: str) -> str:
    """Folder title rule of the original downloader ("<id>_<title>" folders)."""
    for char in '<>:"/\\|?*.':
        title = title.replace(char, "_")
    return title.strip().rstrip(".")


def safe_file_name(name: str) -> str:
    cleaned = sanitize_filename(name or "")
    cleaned = re.sub(r"[:\x00-\x1f]", "_", cleaned).rstrip(". ")
    if len(cleaned) > 150:
        stem, ext = os.path.splitext(cleaned)
        cleaned = stem[:150 - len(ext)] + ext
    return cleaned or "unnamed"


SERVICE_LABELS = {
    "fanbox": "Pixiv Fanbox",
    "patreon": "Patreon",
    "fantia": "Fantia",
    "afdian": "Afdian",
    "boosty": "Boosty",
    "gumroad": "Gumroad",
    "subscribestar": "SubscribeStar",
    "dlsite": "DLsite",
    "discord": "Discord",
    "onlyfans": "OnlyFans",
    "fansly": "Fansly",
    "candfans": "CandFans",
    "booth": "BOOTH",
    "pixiv": "Pixiv",
}

_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
NAME_LIMIT = 120  # keeps full paths well under Windows' 260-character limit


def clean_component(text: str, limit: int = NAME_LIMIT) -> str:
    """Make text safe as one Windows path component (keeps spaces and CJK)."""
    text = _INVALID.sub("_", text or "")
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        stem, ext = os.path.splitext(text)
        if ext and len(ext) <= 10:
            text = stem[:limit - len(ext)].rstrip() + ext
        else:
            text = text[:limit]
    return text.rstrip(". ")


def _render(template: str, values: Dict[str, str]) -> str:
    def sub(match: "re.Match[str]") -> str:
        return values.get(match.group(1), match.group(0))
    return re.sub(r"\{(\w+)\}", sub, template)


def naming_values(post_id: str, title: str, published: str, service: str,
                  artist: str) -> Dict[str, str]:
    return {
        "id": str(post_id),
        "title": (title or "").strip(),
        "date": (published or "")[:10],
        "service": SERVICE_LABELS.get(service, service),
        "artist": artist or "",
    }


def post_folder_name(values: Dict[str, str], template: str) -> str:
    name = clean_component(_render(template or "{id}", values))
    name = re.sub(r"\(\s*\)", "", name).strip()  # e.g. "()" left by an empty field
    return name or values["id"]


def file_name_for(values: Dict[str, str], template: str, index: int, original: str) -> str:
    template = template or "{index}-{name}"
    if "{index}" not in template and "{name}" not in template:
        template += "_{index}"  # keep names unique inside a post
    if re.fullmatch(r"\.\w+", original or ""):
        # Only the type is known: "{index}-{name}" becomes "1.jpg".
        stem = _render(template, {**values, "index": str(index), "name": ""}).strip(" -_")
        return clean_component((stem or str(index)) + original)
    rendered = _render(template, {**values, "index": str(index),
                                  "name": safe_file_name(original)})
    if "{name}" not in template:
        ext = os.path.splitext(original or "")[1]
        if ext and not rendered.lower().endswith(ext.lower()):
            rendered += ext
    return clean_component(rendered) or f"{index}-{safe_file_name(original)}"


def legacy_folder_names(post_id: str, title: str) -> List[str]:
    """Folder names the CLI / earlier versions used for this post."""
    names = []
    sanitized = sanitize_title((title or "").strip())
    if sanitized:
        names.append(f"{post_id}_{sanitized}")
    names.append(str(post_id))
    return names


def artist_folder(root: str, artist: str, service: str, user_id: str) -> str:
    """下载\\<作者> (<平台>); an ID is added only if another artist has that name."""
    base = clean_component(f"{artist} ({SERVICE_LABELS.get(service, service)})")
    owner = f"{service}/{user_id}"
    candidate = os.path.join(root, base)
    for path in (candidate, os.path.join(root, f"{base} {user_id}")):
        index = get_index(path)
        if index.owner() in (None, owner):
            if os.path.isdir(path) or index.owner() is None:
                index.set_owner(owner)
            return path
    return os.path.join(root, f"{base} {user_id}")


def _is_full(item: Dict[str, Any]) -> bool:
    """Data that already lists every file of the post (a detail response, or a
    listing entry the site marks as fully fetched)."""
    if "post" in item:
        return True
    return bool(item.get("detail_fetched")) and "attachments" in item


def _version(item: Dict[str, Any]) -> tuple:
    post = item.get("post", item)
    return (post.get("edited"), post.get("added"), post.get("published"),
            len(post.get("attachments") or []))


def is_complete(post_json: Dict[str, Any]) -> bool:
    """False when the site says it has only previews of this post so far."""
    return post_json.get("post", post_json).get("has_full", True) is not False


def fully_archived(post_json: Dict[str, Any]) -> bool:
    """True when the site keeps a permanent copy of every file of the post."""
    post = post_json.get("post", post_json)
    items = [post.get("file") or {}, *(post.get("attachments") or [])]
    return is_complete(post_json) and not any(i.get("preview_only") for i in items)


def _check(cancel: Optional[threading.Event]) -> None:
    if cancel is not None and cancel.is_set():
        raise Cancelled()


class Resolver:
    """Talks to the site API. One instance can be shared across threads."""

    def __init__(self, config_provider: Callable[[], Config]):
        self.config_provider = config_provider
        self._session = requests.Session()
        self._session.headers.update(headers)
        self._warmed: set = set()
        self.last_set_aside: List[Tuple[str, str]] = []
        self.last_page_error = ""  # of the last tasks_for_post()
        self.relay = RelayLinks(self.names_of_post)
        self.booth = booth.Booth()
        self.pixiv = pixiv.Pixiv()
        self._lock = threading.Lock()

    def _own_reader(self, link: LinkInfo):
        """The reader of a site that does not have the Kemono API."""
        return {"booth": self.booth, "pixiv": self.pixiv}.get(link.site)

    # ----------------------------------------------------------- network
    def _warm(self, link: LinkInfo) -> None:
        with self._lock:
            if link.site in self._warmed:
                return
            self._warmed.add(link.site)
        try:
            limiter.wait(f"https://{link.domain}", spaced=True)
            response = requests.get(f"https://{link.domain}", headers=init_headers, timeout=20)
            cookies = response.cookies.get_dict()
            cookie_map[link.site] = cookies
            self._session.cookies.update(cookies)
        except requests.RequestException:
            pass

    def _get_json(self, url: str, cancel: Optional[threading.Event] = None) -> Any:
        last: Optional[Exception] = None
        for attempt in range(4):
            _check(cancel)
            limiter.wait(url, lambda: _check(cancel), spaced=True)
            try:
                response = self._session.get(url, timeout=(15, 60))
                if limiter.note(response):
                    last = requests.HTTPError("网站提示请求过于频繁", response=response)
                    continue  # the next wait() lasts as long as the site asked
                if response.status_code == 403 or response.status_code >= 500:
                    raise requests.HTTPError(f"HTTP {response.status_code}", response=response)
                response.raise_for_status()
                response.encoding = "utf-8"
                return response.json()
            except requests.HTTPError as error:
                code = error.response.status_code if error.response is not None else 0
                if code in (400, 401, 404):
                    raise ResolveError(f"接口返回 {code}：{url}") from error
                last = error
            except (requests.RequestException, ValueError) as error:
                last = error
            end = time.time() + 3 * (2 ** attempt)
            while attempt < 3 and time.time() < end:
                _check(cancel)
                time.sleep(0.2)
        raise ResolveError(f"请求失败：{url}（{last}）")

    def api_base(self, link: LinkInfo) -> str:
        return f"https://{link.domain}/api/v1/{link.service}/user/{link.user_id}"

    def default_file_server(self, link: LinkInfo) -> str:
        mirrors = self.config_provider().file_mirrors or {}
        for base_domain, bases in mirrors.items():
            if link.domain == base_domain or link.domain.endswith("." + base_domain):
                if bases:
                    return bases[0].rstrip("/")
        return f"https://{link.domain}"

    # ----------------------------------------------------------- profile
    def fetch_profile(self, link: LinkInfo, cancel: Optional[threading.Event] = None) -> Dict[str, Any]:
        if self._own_reader(link):
            return {"name": link.user_id}  # the name comes with the items
        self._warm(link)
        profiles_path = PROFILES_PATH
        profiles: Dict[str, Any] = {}
        if os.path.exists(profiles_path):
            try:
                with open(profiles_path, "r", encoding="utf-8") as fh:
                    profiles = json.load(fh)
            except (OSError, ValueError):
                profiles = {}
        try:
            profile = self._get_json(f"{self.api_base(link)}/profile", cancel)
        except ResolveError:
            if link.user_id in profiles:
                return profiles[link.user_id]
            raise
        if isinstance(profile, dict):
            profiles[link.user_id] = profile
            os.makedirs(os.path.dirname(profiles_path), exist_ok=True)
            with open(profiles_path, "w", encoding="utf-8") as fh:
                json.dump(profiles, fh, indent=4, ensure_ascii=False)
            return profile
        raise ResolveError("作者资料格式异常")

    def list_posts(self, link: LinkInfo, artist: str,
                   on_page: Callable[[List[PostEntry], int], None],
                   cancel: threading.Event) -> None:
        """Page through a profile; on_page(entries, page_number) per page."""
        reader = self._own_reader(link)
        if reader:
            reader.list_items(link, on_page, lambda: _check(cancel))
            return
        offset = 0
        page = 1
        while True:
            if cancel.is_set():
                raise Cancelled()
            url = f"{self.api_base(link)}/posts" + (f"?o={offset}" if offset else "")
            data = self._get_json(url, cancel)
            if not isinstance(data, list) or not data:
                break
            on_page([self._entry_from_item(link, item, artist) for item in data], page)
            if len(data) < PAGE_SIZE:
                break
            offset += PAGE_SIZE
            page += 1

    def _entry_from_item(self, link: LinkInfo, item: Dict[str, Any], artist: str) -> PostEntry:
        post = item.get("post", item)
        count = len(build_file_list(item, self.default_file_server(link)))
        return PostEntry(
            link=LinkInfo(link.url, link.site, link.domain, post.get("service", link.service),
                          str(post.get("user", link.user_id)), str(post.get("id", ""))),
            post_id=str(post.get("id", "")),
            title=post.get("title", "") or "",
            published=(post.get("published") or post.get("added") or "")[:10],
            file_count=count,
            artist=post.get("artist") or artist,
            raw=item,
            complete=fully_archived(item),
        )

    def single_post(self, link: LinkInfo, artist: str,
                    cancel: Optional[threading.Event] = None) -> PostEntry:
        detail = self.post_detail(link, link.post_id, cancel, refresh=True)
        entry = self._entry_from_item(link, detail, artist)
        entry.raw = detail
        return entry

    # ------------------------------------------------------------ detail
    def post_detail(self, link: LinkInfo, post_id: str,
                    cancel: Optional[threading.Event] = None,
                    listing_item: Optional[Dict[str, Any]] = None,
                    refresh: bool = False) -> Dict[str, Any]:
        """Current post data. Artists add files to old posts, so a cached copy
        is only used when the site's listing shows the post unchanged, or
        when the site cannot be reached.
        """
        reader = self._own_reader(link)
        if reader:
            if listing_item and "post" in listing_item and not refresh:
                return listing_item
            # Listings lack the description, which the info file needs.
            use_listed = not refresh and not self.config_provider().save_info
            return reader.detail(post_id, lambda: _check(cancel),
                                 listing_item if use_listed else None)
        cache = POST_CACHE / link.user_id / f"{post_id}.json"
        cached: Optional[Dict[str, Any]] = None
        if cache.exists():
            try:
                with cache.open("r", encoding="utf-8") as fh:
                    cached = json.load(fh)
            except (OSError, ValueError):
                cached = None
        config = self.config_provider()
        if not refresh and listing_item and _is_full(listing_item) and (
                config.quick_resolve or "post" in listing_item):
            data = listing_item  # fresh from the site, nothing more to fetch
        elif (not refresh and cached and listing_item and fully_archived(cached)
              and _version(cached) == _version(listing_item)):
            return cached  # listing says unchanged since it was cached
        else:
            try:
                self._warm(link)
                time.sleep(max(0.0, float(config.api_delay) - REQUEST_INTERVAL))
                data = self._get_json(f"{self.api_base(link)}/post/{post_id}", cancel)
            except ResolveError:
                if cached:
                    return cached  # offline / rate limited: last known data
                raise
            if not isinstance(data, dict):
                raise ResolveError(f"帖子 {post_id} 数据格式异常")
        cache.parent.mkdir(parents=True, exist_ok=True)
        with cache.open("w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, ensure_ascii=False)
        return data

    def tasks_for_post(self, entry: PostEntry, cancel: Optional[threading.Event] = None
                       ) -> Tuple[List[Dict[str, Any]], str, List[Tuple[str, str]]]:
        """Download tasks for one post, its folder, and renames done on disk.

        Folders/files saved under an older naming scheme are renamed to the
        current one, so they are recognised instead of downloaded again.
        """
        config = self.config_provider()
        link = entry.link
        detail = self.post_detail(link, entry.post_id, cancel, listing_item=entry.raw)
        post = detail.get("post", detail)
        artist = post.get("artist") or entry.artist
        link = replace(link, user_id=str(post.get("user") or link.user_id))
        title = post.get("title", "") or entry.title
        published = post.get("published") or post.get("added") or entry.published
        values = naming_values(entry.post_id, title, published, link.service, artist)
        posts_dir = artist_folder(config.resolved_download_root(), artist or link.user_id,
                                  link.service, link.user_id)
        files, self.last_page_error = self.files_of(detail, link, entry.post_id, cancel)
        index_of_artist = get_index(posts_dir)
        digests = [content_hash(f["url"]) or index_of_artist.hash_of_page_file(url_key(f["url"]))
                   for f in files]

        names: List[str] = []
        used = set()
        for index, item in enumerate(files, start=1):
            file_name = file_name_for(values, config.file_template, index, item["name"])
            if file_name.lower() in used:
                stem, ext = os.path.splitext(file_name)
                file_name = f"{stem}_{index}{ext}"
            used.add(file_name.lower())
            names.append(file_name)

        # Recognise what is already on disk (by content), under any old name.
        state = reconcile(
            posts_dir, entry.post_id,
            post_folder_name(values, config.folder_template),
            legacy_folder_names(entry.post_id, title),
            list(zip(digests, names)),
        )
        folder = state.folder
        renames = state.renames
        if fully_archived(detail):
            # Previews under a planned name are replaced when their original
            # is downloaded; others (renumbered since) are no longer needed.
            drop_previews(folder, keep=[os.path.join(folder, n) for n in names])
        self.last_set_aside = state.set_aside

        post_url = self.post_url(link, entry.post_id)
        tasks = []
        for index, (item, file_name, digest) in enumerate(zip(files, names, digests), start=1):
            path = os.path.join(folder, file_name)
            task = {
                "site": link.site,
                "service": link.service,
                "user_id": link.user_id,
                "artist": artist,
                "post_id": entry.post_id,
                "post_title": title,
                "post_url": post_url,
                "file_index": index,
                "name": file_name,
                "url": item["url"],
                "path": path,
            }
            if item["preview_only"] and not (digest and digest in state.present):
                # The engine tries the temporary link, then the preview.
                task.update(error_kind=PREVIEW_ONLY, error="网站没有永久原文件，先试临时链接")
            if digest and digest in state.present:
                size = os.path.getsize(path)
                task.update(status="done", size=size, downloaded=size,
                            error="本地已有，内容一致")
            tasks.append(task)
        if config.save_info:
            try:
                save_post_info(detail, folder, post_url, config.post_info.lower())
            except OSError:  # info file is optional
                pass
        return tasks, folder, renames

    def names_of_post(self, task) -> Dict[str, str]:
        """{content hash: file name on the site} of the task's post."""
        return names_from_detail(read_json(POST_CACHE / task.user_id / f"{task.post_id}.json"))

    def current_files(self, link: LinkInfo, post_id: str,
                      cancel: Optional[threading.Event] = None
                      ) -> List[Dict[str, Any]]:
        """Fresh file list of a post straight from the site (cache refreshed)."""
        detail = self.post_detail(link, post_id, cancel, refresh=True)
        files, page_error = self.files_of(detail, link, post_id, cancel)
        if page_error:
            raise ResolveError(page_error)
        return files

    @staticmethod
    def post_url(link: LinkInfo, post_id: str) -> str:
        if link.site == "booth":
            return booth.item_url(post_id)
        if link.site == "pixiv":
            return pixiv.item_url(post_id)
        return f"https://{link.domain}/{link.service}/user/{link.user_id}/post/{post_id}"

    def files_of(self, detail: Dict[str, Any], link: LinkInfo, post_id: str,
                 cancel: Optional[threading.Event] = None
                 ) -> Tuple[List[Dict[str, Any]], str]:
        """The API's file list, plus files only the post page shows: archives of
        posts the site has not fully archived. Also an error message when the
        page could not be read."""
        files = build_file_list(detail, self.default_file_server(link))
        if is_complete(detail):
            return files, ""

        try:
            on_page = self.relay.page_files(self.post_url(link, post_id), lambda: _check(cancel))
        except requests.RequestException as error:
            return files, f"无法读取帖子网页，可能漏掉压缩包（{error}）"
        hashes = {url_key(f["url"]) for f in files}
        names = {f["name"] for f in files}
        files += [{"name": f["name"], "url": f["url"], "preview_only": True}
                  for f in on_page if f["hash"] not in hashes and f["name"] not in names]
        return files, ""
