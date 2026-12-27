"""
Background download engine.

* N worker threads take queued tasks from the TaskStore.
* Downloads go to "<file>.part" and resume with HTTP Range after a drop.
* 404/410 moves on to the next mirror server; when every server says 404 the
  task becomes MISSING (retrying would not help). Other errors are retried
  with back-off, then the task becomes FAILED and can be retried by hand.
* Files the site keeps no permanent copy of (PREVIEW_ONLY) come from a
  temporary link while the site offers one, else as a preview image.
* An existing file is verified with a single ranged request instead of being
  downloaded again.

The engine knows nothing about Qt: the GUI polls `poll()` for status changes,
live progress and log lines.
"""
import dataclasses
import os
import shutil
import threading
import time
from collections import deque
from typing import Callable, Deque, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse, urlunparse

import requests

from .config import Config, get_domains
from .local_index import (
    IMAGE_EXTS, PREVIEW_NOTE, content_hash, index_for_file, is_hashless, is_page_only,
    is_thumbnail,
    remove_note_if_unused, sha256_file, url_key,
)
from .politeness import MAX_NOT_FOUND, MAX_WORKERS, limiter
from .relay import RelayLinks, preview_url
from .session import cookie_map, headers as default_headers
from .task_store import (
    DONE, DOWNLOADING, FAILED, MISSING, PAUSED, PREVIEW_ONLY, QUEUED, Task, TaskStore,
)

CHUNK = 64 * 1024
PROGRESS_INTERVAL = 0.25
PREVIEW_DONE = "预览图（网站未提供原图）"
HOST_DOWN_SECONDS = 300  # skip a host that refused/timed out a connection


class _HostDown(Exception):
    """Could not connect at all: try the next server right away."""


class _Stop(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _Missing(Exception):
    pass


def mirror_urls(url: str, mirrors: Dict[str, List[str]]) -> List[str]:
    """Original URL first, then the same /data path on each mirror server."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    candidates = [url]
    if "/data/" not in parsed.path or "/thumbnail/" in parsed.path:
        return candidates
    data_path = parsed.path[parsed.path.index("/data/"):]
    groups = mirrors or {}
    # The group of the URL's own site; only when none matches, a group that
    # lists this host as one of its servers.
    matched = [bases for domain, bases in groups.items()
               if host == domain.lower() or host.endswith("." + domain.lower())]
    if not matched:
        matched = [bases for bases in groups.values()
                   if host in {urlparse(b).netloc.lower() for b in bases}][:1]
    for bases in matched:
        for base in bases:
            b = urlparse(base)
            candidate = urlunparse((b.scheme or "https", b.netloc, data_path,
                                    "", parsed.query, ""))
            if candidate not in candidates:
                candidates.append(candidate)
    return candidates


def _parse_total(response: requests.Response, offset: int) -> int:
    content_range = response.headers.get("Content-Range", "")
    if "/" in content_range:
        total = content_range.rsplit("/", 1)[1].strip()
        if total.isdigit():
            return int(total)
    length = response.headers.get("Content-Length")
    if length and length.isdigit():
        return int(length) + (offset if response.status_code == 206 else 0)
    return 0


def classify_error(error: BaseException) -> Tuple[str, str]:
    """(kind, Chinese message) for display."""
    if isinstance(error, requests.exceptions.HTTPError) and error.response is not None:
        code = error.response.status_code
        if code == 429:
            return "http_429", "请求过于频繁 (429)"
        if code == 403:
            return "http_403", "拒绝访问 (403)"
        return f"http_{code}", f"服务器错误 ({code})"
    if isinstance(error, requests.exceptions.Timeout):
        return "timeout", "连接超时"
    if isinstance(error, (requests.exceptions.ChunkedEncodingError,
                          requests.exceptions.ContentDecodingError)):
        return "incomplete", "连接中断，文件未下完"
    if isinstance(error, requests.exceptions.ConnectionError):
        return "network", "网络连接失败"
    if isinstance(error, OSError):
        return "io", f"文件写入失败：{error}"
    return "other", str(error)


class DownloadEngine:
    def __init__(self, store: TaskStore, config_provider: Callable[[], Config],
                 relay: Optional[RelayLinks] = None):
        self.store = store
        self.config_provider = config_provider
        self.relay = relay
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._shutdown = False
        self._target_workers = 0
        self._worker_count = 0
        self._stop_flags: Dict[int, str] = {}
        self._changed: set = set()
        self._live: Dict[int, Tuple[int, int, float]] = {}
        self._logs: Deque[str] = deque(maxlen=2000)
        self._local = threading.local()
        self._down_hosts: Dict[str, float] = {}
        limiter.on_break = lambda site, seconds: self.log(
            f"{site} 提示请求过于频繁：所有任务暂停 {seconds:.0f} 秒，之后自动继续")

    # ------------------------------------------------------------ control
    def start(self) -> None:
        self.set_workers(self.config_provider().max_workers)

    def set_workers(self, count: int) -> None:
        count = max(1, min(int(count), MAX_WORKERS))
        with self._lock:
            self._target_workers = count
            to_spawn = max(0, count - self._worker_count)
            self._worker_count += to_spawn
        for _ in range(to_spawn):
            threading.Thread(target=self._worker_loop, daemon=True).start()
        self._wake.set()

    def wake(self) -> None:
        self._wake.set()

    def shutdown(self, timeout: float = 3.0) -> None:
        """Stop workers; downloads in flight go back to QUEUED (kept .part)."""
        with self._lock:
            self._shutdown = True
            for task_id in self.store.ids_with_status([DOWNLOADING]):
                self._stop_flags[task_id] = "shutdown"
        self._wake.set()
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                if self._worker_count == 0:
                    break
            time.sleep(0.05)

    def queue(self, ids: Sequence[int], from_statuses: Sequence[str]) -> List[int]:
        changed = self.store.set_status(ids, QUEUED, only_from=from_statuses,
                                        reset_error=True)
        self._mark_changed(changed)
        self._wake.set()
        return changed

    def pause(self, ids: Sequence[int]) -> None:
        changed = self.store.set_status(ids, PAUSED, only_from=[QUEUED])
        self._mark_changed(changed)
        with self._lock:
            for task_id in self.store.ids_with_status([DOWNLOADING], among=ids):
                self._stop_flags[task_id] = "pause"

    def remove(self, ids: Sequence[int], delete_partial: bool) -> None:
        tasks = self.store.get_many(ids)
        with self._lock:
            for task in tasks:
                if task.status == DOWNLOADING:
                    self._stop_flags[task.id] = "remove_partial" if delete_partial else "remove"
        self.store.delete(ids)
        if delete_partial:
            for task in tasks:
                if task.status != DOWNLOADING:
                    _silent_remove(task.path + ".part")

    def poll(self) -> Tuple[List[int], Dict[int, Tuple[int, int, float]], List[str]]:
        """Changed task ids, live progress (downloaded, total, speed), new log lines."""
        with self._lock:
            changed = list(self._changed)
            self._changed.clear()
            live = dict(self._live)
            logs = list(self._logs)
            self._logs.clear()
        return changed, live, logs

    def log(self, message: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        with self._lock:
            self._logs.append(f"[{stamp}] {message}")

    # ------------------------------------------------------------ internals
    def notify_changed(self, ids: Sequence[int]) -> None:
        """Tell the GUI these rows changed outside the engine."""
        self._mark_changed(ids)

    def _mark_changed(self, ids: Sequence[int]) -> None:
        with self._lock:
            self._changed.update(ids)

    def _flag(self, task_id: int) -> Optional[str]:
        with self._lock:
            if self._shutdown and task_id not in self._stop_flags:
                return "shutdown"
            return self._stop_flags.get(task_id)

    def _session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.headers.update(default_headers)
            adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=4)
            session.mount("https://", adapter)
            session.mount("http://", adapter)
            self._local.session = session
        for site, cookies in list(cookie_map.items()):  # each site only gets its own
            for name, value in cookies.items():
                session.cookies.set(name, value, domain="." + get_domains().get(site, "invalid"))
        return session

    def _worker_loop(self) -> None:
        try:
            while True:
                with self._lock:
                    if self._shutdown or self._worker_count > self._target_workers:
                        return
                task = self.store.claim_next()
                if task is None:
                    self._wake.wait(1.0)
                    self._wake.clear()
                    continue
                self._mark_changed([task.id])
                self._run(task)
        finally:
            with self._lock:
                self._worker_count -= 1

    def _mark_down(self, url: str) -> None:
        host = urlparse(url).netloc.lower()
        with self._lock:
            self._down_hosts[host] = time.time() + HOST_DOWN_SECONDS

    def _order_by_health(self, urls: List[str]) -> List[str]:
        """Servers that recently failed to connect go last."""
        now = time.time()
        with self._lock:
            down = {h for h, until in self._down_hosts.items() if until > now}
        return sorted(urls, key=lambda u: urlparse(u).netloc.lower() in down)

    def _check_stop(self, task_id: int) -> None:
        flag = self._flag(task_id)
        if flag:
            raise _Stop(flag)

    def _sleep(self, task_id: int, seconds: float) -> None:
        end = time.time() + seconds
        while time.time() < end:
            flag = self._flag(task_id)
            if flag:
                raise _Stop(flag)
            time.sleep(0.2)

    def _run(self, task: Task) -> None:
        try:
            note = self._download(task)
            self.store.update(task.id, status=DONE, error=note, error_kind="",
                              downloaded=task.size, size=task.size)
            if note:
                self.log(f"完成（{note}）：{task.name}")
        except _Stop as stop:
            if stop.reason == "pause":
                self.store.update(task.id, status=PAUSED)
            elif stop.reason == "shutdown":
                self.store.update(task.id, status=QUEUED)
            elif stop.reason == "remove_partial":
                _silent_remove(task.path + ".part")
                _silent_remove(task.path + ".preview.part")
        except _Missing as missing:
            if task.error_kind == PREVIEW_ONLY:
                self.store.update(task.id, status=MISSING, error_kind=PREVIEW_ONLY,
                                  error="网站没有保存原文件，临时链接也没有或已过期")
                self.log(f"网站没有保存原文件：{task.name}（{task.post_title}）")
            else:
                self.store.update(task.id, status=MISSING, error=str(missing),
                                  error_kind="http_404")
                self.log(f"服务器上已没有此文件：{task.name}（{task.post_title}）")
            _remove_if_empty(os.path.dirname(task.path))
        except Exception as error:  # noqa: BLE001 - every failure is recorded
            kind, message = classify_error(error)
            self.store.update(task.id, status=FAILED, error=message, error_kind=kind)
            self.log(f"下载失败：{task.name} — {message}")
            _remove_if_empty(os.path.dirname(task.path))
        finally:
            with self._lock:
                self._stop_flags.pop(task.id, None)
                self._live.pop(task.id, None)
                self._changed.add(task.id)

    def _download(self, task: Task) -> str:
        """Download one task. Returns a note for DONE, raises otherwise."""
        config = self.config_provider()
        final = task.path
        part = final + ".part"

        expected = content_hash(task.url)
        existing_final = os.path.exists(final) and os.path.getsize(final) > 0
        if existing_final and not is_thumbnail(task.url) and index_for_file(final).is_preview(final):
            existing_final = False  # our own preview, not (part of) the original
        if existing_final and not os.path.exists(part):
            if not config.verify_existing:
                task.size = os.path.getsize(final)
                return "已存在，跳过"
            if expected:
                # Content check on disk: no network needed when it matches.
                if index_for_file(final).hash_of(final) == expected:
                    index_for_file(final).save()
                    task.size = os.path.getsize(final)
                    return "本地已有，内容一致"

        urls = self._order_by_health(mirror_urls(task.url, config.file_mirrors))
        if task.error_kind != PREVIEW_ONLY and not is_page_only(task.url):
            note = self._fetch(task, urls, final, part, existing_final, config)
            self._remember_content(task)
            return note

        note = self._from_temporary_link(task, final, part, existing_final, config)
        if note is not None:
            self._remember_content(task)
            return note
        if is_page_only(task.url):
            if existing_final and not os.path.exists(part):
                task.size = os.path.getsize(final)
                return "已存在；临时链接已过期，无法核对"
            raise _Missing("临时链接已没有或已过期")
        try:
            # Archived for good since?
            return self._fetch(task, urls, final, part, existing_final, config)
        except _Missing:
            if existing_final:
                raise  # something else has this name: leave it alone
            return self._preview_instead(task, config)

    @staticmethod
    def _remember_content(task: Task) -> None:
        """No hash is published for the file: remember what was received, so it
        is recognised later under any name."""
        if is_hashless(task.url):
            index = index_for_file(task.path)
            index.remember_page_file(url_key(task.url), task.path, index.hash_of(task.path))

    def _from_temporary_link(self, task: Task, final: str, part: str,
                             existing_final: bool, config: Config) -> Optional[str]:
        """None when the site offers no (working) link. Network trouble is
        raised instead, so the file is retried and not reduced to a preview."""
        asked = 0.0
        for _ in range(2 if self.relay else 0):
            link = self.relay.link_for(task, newer_than=asked,
                                       check=lambda: self._check_stop(task.id))
            if link is None:
                return None
            asked = time.time()
            try:
                return self._fetch(task, [link], final, part, existing_final, config) \
                    or "原文件（网站临时链接）"
            except _Missing:
                continue  # expired early: ask the page for a new one
            except requests.exceptions.HTTPError as error:
                if error.response is None or error.response.status_code not in (400, 401, 403):
                    raise
        return None

    def _preview_instead(self, task: Task, config: Config) -> str:
        if os.path.splitext(urlparse(task.url).path)[1].lower() not in IMAGE_EXTS \
                or not task.post_url:
            raise _Missing("网站没有保存原文件")
        url = preview_url(urlparse(task.post_url).netloc, task.url)
        index = index_for_file(task.path)
        if os.path.exists(task.path) and index.is_preview(task.path):
            task.size = os.path.getsize(task.path)
            note = PREVIEW_DONE
        else:
            # own part file: an unfinished original must not be mixed into it
            part = task.path + ".preview.part"
            _silent_remove(part)
            preview = dataclasses.replace(task, url=url, error_kind="")
            note = self._fetch(preview, [url], task.path, part, False, config)
            task.size = preview.size
        # The row now stands for the preview: adding the post again looks for
        # the original again.
        self.store.update(task.id, url=url, content_key=url_key(url))
        return note

    def _fetch(self, task: Task, urls: List[str], final: str, part: str,
               existing_final: bool, config: Config) -> str:
        """Try the servers in order, with retries."""
        expected = content_hash(task.url)
        retries = max(1, int(config.max_retries))
        last_error: Optional[BaseException] = None
        not_found = 0
        unreachable = 0

        use_final = existing_final  # try to continue an existing same-named file
        asked = remembered = in_trouble = breaks = 0
        for url in urls:
            if not_found >= MAX_NOT_FOUND or in_trouble >= MAX_NOT_FOUND:
                break  # enough to tell; don't bother every server
            asked += 1
            if limiter.known_not_found(url):
                not_found += 1
                remembered += 1
                continue
            attempt = 0
            while attempt < retries:
                self._check_stop(task.id)
                limiter.wait(url, lambda: self._check_stop(task.id))
                try:
                    return self._attempt(task, url, final, part, use_final, config)
                except _Stop:
                    raise
                except _Corrupt as error:
                    last_error = error
                    if use_final:
                        # The local file is not this file: download afresh
                        # (it is kept and set aside when the new one is done).
                        use_final = False
                        continue
                    attempt += 1
                    continue
                except _HostDown as error:
                    last_error = error.__cause__ or error
                    unreachable += 1
                    self._mark_down(url)
                    break  # next server, no waiting
                except requests.exceptions.HTTPError as error:
                    code = error.response.status_code if error.response is not None else 0
                    if code in (404, 410):
                        not_found += 1
                        if not is_page_only(url):
                            limiter.remember_not_found(url)
                        break  # next mirror
                    last_error = error
                    if error.response is not None and limiter.note(error.response) and breaks < 5:
                        breaks += 1
                        continue  # same server again after the break
                    if 400 <= code < 500 and code not in (403, 408, 429):
                        break
                except (requests.exceptions.RequestException, _Incomplete) as error:
                    last_error = error
                attempt += 1
                if attempt < retries:
                    self._sleep(task.id, min(30, 2 * (2 ** (attempt - 1))))
                else:
                    in_trouble += 1

        if unreachable == asked:
            raise RuntimeError(f"全部 {asked} 个服务器都连不上，请检查网络或代理")
        if not_found == asked or not_found >= MAX_NOT_FOUND:
            if existing_final and not os.path.exists(part):
                if not expected:
                    task.size = os.path.getsize(final)
                    return "已存在；服务器已删除原文件，无法校验"
                raise _Missing("服务器无此文件；本地同名文件内容不一致（已保留，未改动）")
            when = "，一小时内刚查过" if remembered == not_found else ""
            raise _Missing(f"服务器无此文件（{not_found} 个服务器均为 404{when}）")
        if not_found:
            # Mixed answers: some servers lack the file, others failed for
            # another reason (busy, rate limit, unreachable) - worth a retry.
            _, reason = classify_error(last_error) if last_error else ("", "出错")
            raise RuntimeError(f"{not_found} 个服务器返回 404，其余 {asked - not_found} 个"
                               f"服务器暂时出错（{reason}），可稍后重试")
        if isinstance(last_error, _Incomplete):
            raise requests.exceptions.ChunkedEncodingError(str(last_error))
        if isinstance(last_error, _Corrupt):
            raise RuntimeError(str(last_error))
        raise last_error or RuntimeError("未知错误")

    def _attempt(self, task: Task, url: str, final: str, part: str,
                 existing_final: bool, config: Config) -> str:
        session = self._session()
        if os.path.exists(part):
            base, offset = "part", os.path.getsize(part)
        elif existing_final:
            base, offset = "final", os.path.getsize(final)
        else:
            base, offset = "none", 0

        request_headers = {"Range": f"bytes={offset}-"} if offset else {}
        timeout = (min(10, config.timeout), config.timeout)
        try:
            response = session.get(url, stream=True, timeout=timeout,
                                   headers=request_headers)
        except (requests.exceptions.ConnectTimeout,
                requests.exceptions.SSLError) as error:
            raise _HostDown() from error
        except requests.exceptions.ConnectionError as error:
            if "Read timed out" in str(error):
                raise
            raise _HostDown() from error
        with response:
            if response.status_code == 416 and offset:
                # Range starts at/after the end: what we have is complete.
                task.size = offset
                if base == "part":
                    return self._finish(task, part, final, offset)
                size_differs = _parse_total(response, 0) not in (0, offset)
                if content_hash(task.url) or (is_hashless(task.url) and size_differs):
                    raise _Corrupt("本地同名文件与服务器文件不一致")
                return "已存在，校验完整"
            response.raise_for_status()
            limiter.note(response)

            total = _parse_total(response, offset)
            if response.status_code == 206:
                if base == "final":
                    if total and total == offset and not content_hash(task.url):
                        task.size = total
                        return "已存在，校验完整"
                    # Without a hash, a mix of two files could not be noticed:
                    # only .part files are continued then, never a named file.
                    if (total and total <= offset) or is_hashless(task.url):
                        raise _Corrupt("本地同名文件与服务器文件不一致")
                    # Probably an unfinished old download: continue it on a
                    # copy, so the original stays untouched if it is not.
                    shutil.copyfile(final, part)
                mode, written = "ab", offset
            else:
                if base == "final" and total and total == offset and not content_hash(task.url):
                    task.size = total
                    return "已存在，校验完整"
                mode, written = "wb", 0  # server ignored Range: start over

            task.size = total
            self.store.update(task.id, size=total)
            started, last_report, window_bytes = time.time(), 0.0, 0
            speed = 0.0
            handle = _open_creating_dir(part, mode)  # folder only once data arrives
            with handle:
                for chunk in response.iter_content(CHUNK):
                    flag = self._flag(task.id)
                    if flag:
                        raise _Stop(flag)
                    if not chunk:
                        continue
                    handle.write(chunk)
                    written += len(chunk)
                    window_bytes += len(chunk)
                    now = time.time()
                    if now - last_report >= PROGRESS_INTERVAL:
                        elapsed = now - (last_report or started)
                        speed = window_bytes / elapsed if elapsed > 0 else 0.0
                        window_bytes, last_report = 0, now
                        with self._lock:
                            self._live[task.id] = (written, total, speed)

        size = os.path.getsize(part)
        if total and size < total:
            self.store.update(task.id, downloaded=size)
            raise _Incomplete(f"文件未下完：{size}/{total} 字节")
        return self._finish(task, part, final, size)

    def _finish(self, task: Task, part: str, final: str, size: int) -> str:
        """Check the content hash, then move the finished file into place."""
        expected = content_hash(task.url)
        if expected:
            digest = sha256_file(part)
            if digest != expected:
                _silent_remove(part)  # next attempt starts clean
                raise _Corrupt("下载的文件与服务器校验值不一致（已删除，重新下载）")
        replaced_preview = False
        if os.path.exists(final):
            # Something else sits at this name (e.g. an unrelated old file):
            # keep it instead of overwriting.
            index = index_for_file(final)
            same = expected and index.hash_of(final) == expected
            if index.is_preview(final):
                index.unmark_preview(final)  # the original replaces our preview
                replaced_preview = True
            elif not same and not _is_prefix(final, part):
                stem, ext = os.path.splitext(final)
                aside, n = f"{stem} (old){ext}", 2
                while os.path.exists(aside):
                    aside, n = f"{stem} (old{n}){ext}", n + 1
                os.replace(final, aside)
                self.log(f"同名的其他文件已改名保留：{os.path.basename(aside)}")
        os.replace(part, final)
        if expected:
            index_for_file(final).remember(final, expected)
        task.size = size
        if is_thumbnail(task.url):
            index_for_file(final).mark_preview(final)
            _write_preview_note(os.path.dirname(final), task)
            return PREVIEW_DONE
        if replaced_preview:
            _write_preview_note(os.path.dirname(final), task)
            return "已用原图替换预览图"
        return ""


class _Incomplete(Exception):
    pass


class _Corrupt(Exception):
    pass


def _is_prefix(short_path: str, long_path: str) -> bool:
    """True when the first file is an unfinished copy of the second."""
    try:
        if os.path.getsize(short_path) >= os.path.getsize(long_path):
            return False
        with open(short_path, "rb") as a, open(long_path, "rb") as b:
            while True:
                block = a.read(1 << 20)
                if not block:
                    return True
                if block != b.read(len(block)):
                    return False
    except OSError:
        return False


_note_lock = threading.Lock()


def _write_preview_note(folder: str, task: Task) -> None:
    """List the folder's previews in the note; remove it when there are none."""
    with _note_lock:
        names = [os.path.basename(p) for p in index_for_file(task.path).previews_in(folder)]
        if not names:
            remove_note_if_unused(folder)
            return
        names.sort(key=lambda n: (int(n.split("-")[0]) if n.split("-")[0].isdigit() else 0, n))
        text = (
            "网站没提供原图。\n\n"
            "下面列出的图片是网站的预览图（尺寸较小），下载时网站上已经没有它们的原图；"
            "没有列出的文件都是原文件。\n"
            "以后网站补全原图后，在下载器里重新添加这个帖子，会自动换成原图。\n\n"
            f"帖子：{task.post_title}\n"
            f"链接：{task.post_url}\n"
            f"更新时间：{time.strftime('%Y-%m-%d %H:%M')}\n\n"
            f"预览图（{len(names)} 张）：\n" + "\n".join(names) + "\n")
        try:
            with open(os.path.join(folder, PREVIEW_NOTE), "w", encoding="utf-8") as fh:
                fh.write(text)
        except OSError:
            pass


def _open_creating_dir(path: str, mode: str):
    for _ in range(3):  # another worker may remove an empty folder meanwhile
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            return open(path, mode)
        except FileNotFoundError:
            continue
    return open(path, mode)


def _remove_if_empty(directory: str) -> None:
    """Do not leave an empty post folder behind after a failed download."""
    try:
        os.rmdir(directory)  # fails (and keeps it) when anything is inside
    except OSError:
        pass


def _silent_remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass
