"""
Recognising files that are already on disk.

Kemono / Coomer store every file under its SHA-256 (".../data/ab/cd/<sha256>.ext"),
so a local file is identified by its content, whatever it is called. Each
artist folder gets a small hidden index (.kcd_index.json) that
remembers which folder belongs to which post and caches file hashes (by size +
modification time), so files are hashed only once.

`reconcile()` brings a post's files on disk in line with the planned names:
files already present under another name or folder are moved (never
downloaded again), and files already in place are reported as complete.
"""
import hashlib
import json
import os
import re
import tempfile
import threading
import time
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

INDEX_NAME = ".kcd_index.json"
_TMP_SUFFIX = ".kcdtmp"
_HEX64 = re.compile(r"[0-9a-f]{64}")
_PIXIV_DATE = re.compile(r"/img-(?:original|zip-ugoira)/img/((?:\d+/){6})")


# ---------------------------------------------------------------- hashing
PREVIEW_NOTE = "README_previews_only.txt"
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}


def is_thumbnail(url: str) -> bool:
    """A reduced image made by the site, not the original: .../thumbnail/data/...
    or BOOTH's ..._base_resized.jpg."""
    path = urlparse(url).path
    return "/thumbnail/" in path or os.path.splitext(path)[0].endswith("_base_resized")


def is_page_only(url: str) -> bool:
    """A file known only from its temporary link: https://t<N>.<site>/f/<id>/<name>
    (kept without the signature; it has no permanent address and no hash)."""
    return urlparse(url).path.startswith("/f/")


def is_hashless(url: str) -> bool:
    """True when the site publishes no content hash for this file (Kemono-style
    /data/ addresses carry one). Its hash is remembered after the download."""
    return "/data/" not in urlparse(url).path


def url_key(url: str) -> str:
    """File name stem of a URL path (the content hash on these sites).
    Previews get their own key: they are a different file than the original.
    Files known only from a temporary link are identified by the site's id."""
    if is_page_only(url):
        return "page:" + urlparse(url).path.split("/")[2]
    path = urlparse(url).path
    name = os.path.basename(path).lower()
    stem = os.path.splitext(name)[0]
    dated = _PIXIV_DATE.match(path)
    if dated:  # an image the artist replaced keeps its name, only the time changes
        return re.sub(r"\D", "", dated.group(1)) + "_" + stem
    return f"thumb:{stem.removesuffix('_base_resized')}" if is_thumbnail(url) else stem


def content_hash(url: str) -> Optional[str]:
    """The SHA-256 a downloaded file must have, if the URL carries one."""
    if is_page_only(url):
        return None
    if is_thumbnail(url):
        return None  # a preview is a re-encoded image, its hash is not the original's
    key = url_key(url)
    return key if _HEX64.fullmatch(key) else None


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def drop_previews(folder: str, keep: Sequence[str] = ()) -> int:
    """Delete this program's previews in the folder except those in `keep`,
    and the note once no preview is left."""
    if not os.path.isdir(folder):
        return 0
    index = index_for_file(os.path.join(folder, "x"))
    kept = {os.path.normcase(os.path.abspath(p)) for p in keep}
    removed = 0
    for path in index.previews_in(folder):
        if os.path.normcase(os.path.abspath(path)) in kept:
            continue
        try:
            os.remove(path)
            removed += 1
        except OSError:
            pass
    remove_note_if_unused(folder)
    return removed


def remove_note_if_unused(folder: str) -> None:
    index = index_for_file(os.path.join(folder, "x"))
    index.save()
    if not index.previews_in(folder):
        try:
            os.remove(os.path.join(folder, PREVIEW_NOTE))
        except OSError:
            pass


def _is_candidate_file(path: str) -> bool:
    name = os.path.basename(path)
    return (os.path.isfile(path) and not name.endswith((".part", _TMP_SUFFIX))
            and not name.startswith(".kcd") and name != PREVIEW_NOTE)


# ------------------------------------------------------------------ index
class PostsIndex:
    """Index of one artist's posts folder. Thread-safe; saved after changes."""

    def __init__(self, posts_dir: str):
        self.posts_dir = os.path.abspath(posts_dir)
        self.path = os.path.join(self.posts_dir, INDEX_NAME)
        self._lock = threading.RLock()
        self._data = {"version": 1, "posts": {}, "hashes": {}, "previews": [],
                      "page_files": {}}
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                self._data["posts"].update(loaded.get("posts", {}))
                self._data["hashes"].update(loaded.get("hashes", {}))
                self._data["previews"] = list(loaded.get("previews", []))
                self._data["page_files"].update(loaded.get("page_files", {}))
                if loaded.get("owner"):
                    self._data["owner"] = loaded["owner"]
        except (OSError, ValueError):
            pass

    def _rel(self, path: str) -> str:
        return os.path.relpath(os.path.abspath(path), self.posts_dir)

    def folder_for(self, post_id: str) -> Optional[str]:
        with self._lock:
            return self._data["posts"].get(str(post_id))

    def set_folder(self, post_id: str, folder_name: str) -> None:
        with self._lock:
            self._data["posts"][str(post_id)] = folder_name  # saved by save()

    def hash_of(self, path: str) -> str:
        """SHA-256 of a file, from the cache when size and mtime are unchanged."""
        stat = os.stat(path)
        rel = self._rel(path)
        with self._lock:
            cached = self._data["hashes"].get(rel)
        if cached and cached[0] == stat.st_size and cached[1] == stat.st_mtime_ns:
            return cached[2]
        digest = sha256_file(path)
        with self._lock:
            self._data["hashes"][rel] = [stat.st_size, stat.st_mtime_ns, digest]
        return digest  # saved by the caller's next save()

    def remember(self, path: str, digest: str) -> None:
        stat = os.stat(path)
        with self._lock:
            self._data["hashes"][self._rel(path)] = [stat.st_size, stat.st_mtime_ns, digest]
            self.save()

    def owner(self) -> "Optional[str]":
        """"service/user_id" of the artist this folder belongs to."""
        with self._lock:
            return self._data.get("owner")

    def set_owner(self, owner: str) -> None:
        with self._lock:
            self._data["owner"] = owner  # saved with the next save()

    def move_dir(self, old: str, new: str) -> None:
        """Keep cached hashes and preview marks when a post folder is renamed."""
        old_rel, new_rel = self._rel(old), self._rel(new)
        def moved(rel: str) -> str:
            if rel == old_rel or rel.startswith(old_rel + os.sep):
                return new_rel + rel[len(old_rel):]
            return rel
        with self._lock:
            self._data["hashes"] = {moved(r): v for r, v in self._data["hashes"].items()}
            self._data["previews"] = [moved(r) for r in self._data["previews"]]

    def hash_of_page_file(self, key: str) -> Optional[str]:
        """Content hash seen when a file without a known hash was downloaded."""
        with self._lock:
            return self._data["page_files"].get(key)

    def remember_page_file(self, key: str, path: str, digest: str) -> None:
        with self._lock:
            self._data["page_files"][key] = digest
            self.remember(path, digest)

    def mark_preview(self, path: str) -> None:
        with self._lock:
            rel = self._rel(path)
            if rel not in self._data["previews"]:
                self._data["previews"].append(rel)
            self.save()

    def unmark_preview(self, path: str) -> None:
        with self._lock:
            rel = os.path.normcase(self._rel(path))
            self._data["previews"] = [r for r in self._data["previews"]
                                      if os.path.normcase(r) != rel]

    def is_preview(self, path: str) -> bool:
        return os.path.normcase(os.path.abspath(path)) in {
            os.path.normcase(os.path.abspath(p)) for p in self.previews_in(os.path.dirname(path))}

    def previews_in(self, folder: str) -> List[str]:
        """Preview images this program saved in the folder."""
        with self._lock:
            paths = [os.path.join(self.posts_dir, r) for r in self._data["previews"]]
        folder = os.path.normcase(os.path.abspath(folder))
        return [p for p in paths if os.path.normcase(os.path.dirname(p)) == folder
                and os.path.exists(p)]

    def save(self) -> None:
        with self._lock:
            if not os.path.isdir(self.posts_dir):
                return  # nothing downloaded here yet: don't create an empty folder
            # drop entries of files that no longer exist
            hashes = self._data["hashes"]
            for rel in [r for r in hashes
                        if not os.path.exists(os.path.join(self.posts_dir, r))]:
                del hashes[rel]
            self._data["previews"] = [r for r in self._data["previews"]
                                      if os.path.exists(os.path.join(self.posts_dir, r))]
            fd, tmp = tempfile.mkstemp(dir=self.posts_dir, prefix=".kcd_", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(self._data, fh, ensure_ascii=False)
                for attempt in range(20):
                    try:
                        _unhide(self.path)
                        os.replace(tmp, self.path)
                        break
                    except PermissionError:
                        # Windows: antivirus / indexer may hold the file briefly
                        if attempt == 19:
                            raise
                        time.sleep(0.05)
                _hide(self.path)
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)


_registry: Dict[str, PostsIndex] = {}
_registry_lock = threading.Lock()


def get_index(posts_dir: str) -> PostsIndex:
    key = os.path.normcase(os.path.abspath(posts_dir))
    with _registry_lock:
        index = _registry.get(key)
        if index is None:
            index = _registry[key] = PostsIndex(posts_dir)
        return index


def index_for_file(path: str) -> PostsIndex:
    """Index of the artist folder that holds <artist>/<post folder>/<file>."""
    return get_index(os.path.dirname(os.path.dirname(os.path.abspath(path))))


def _hide(path: str) -> None:
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x02)
        except Exception:
            pass


def _unhide(path: str) -> None:
    if os.name == "nt" and os.path.exists(path):
        try:
            import ctypes
            ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x80)
        except Exception:
            pass


# -------------------------------------------------------------- reconcile
class Reconciled:
    def __init__(self, folder: str):
        self.folder = folder
        self.present: Dict[str, str] = {}        # hash -> path, already complete
        self.renames: List[Tuple[str, str]] = []  # (old, new) folders and files
        self.set_aside: List[Tuple[str, str]] = []


def _unique(path: str, label: str) -> str:
    stem, ext = os.path.splitext(path)
    candidate = f"{stem} ({label}){ext}"
    n = 2
    while os.path.exists(candidate):
        candidate = f"{stem} ({label}{n}){ext}"
        n += 1
    return candidate


def reconcile(posts_dir: str, post_id: str, desired_name: str,
              legacy_names: Sequence[str],
              planned: Sequence[Tuple[Optional[str], str]]) -> Reconciled:
    """Line up files on disk with the planned (hash, file name) list.

    * The post's existing folder (from the index, an older naming scheme or
      "<id>_...") is renamed to `desired_name`.
    * A planned file whose content is already somewhere in the post's
      folders is moved to its planned name.
    * A file in the way of a planned name that is not needed is renamed
      "<name> (old).ext" instead of being overwritten.
    """
    index = get_index(posts_dir)
    desired = os.path.join(posts_dir, desired_name)

    candidates: List[str] = []
    known = index.folder_for(post_id)
    names = ([known] if known else []) + list(legacy_names)
    if os.path.isdir(posts_dir):
        names += sorted(n for n in os.listdir(posts_dir) if n.startswith(f"{post_id}_"))
    for name in names:
        path = os.path.join(posts_dir, name)
        if (os.path.isdir(path) and os.path.normcase(path) != os.path.normcase(desired)
                and path not in candidates):
            candidates.append(path)

    # Empty folders left by failed downloads are removed, not carried over.
    for path in list(candidates):
        try:
            os.rmdir(path)  # only succeeds when empty
            candidates.remove(path)
        except OSError:
            pass

    if candidates and not os.path.isdir(desired):
        old = candidates.pop(0)
        try:
            os.rename(old, desired)
            index.move_dir(old, desired)
            result = Reconciled(desired)
            result.renames.append((old, desired))
        except OSError:
            folder = old  # in use: keep the old folder this time
            result = Reconciled(old)
    else:
        result = Reconciled(desired)
    folder = result.folder
    others = candidates

    # 1) files already where they should be
    need: List[Tuple[str, str]] = []
    for digest, name in planned:
        target = os.path.join(folder, name)
        if digest and _is_candidate_file(target) and index.hash_of(target) == digest:
            result.present[digest] = target
        elif digest:
            need.append((digest, target))

    # 2) look for the missing ones anywhere in the post's folders
    if need:
        pool: Dict[str, str] = {}
        in_place = {os.path.normcase(p) for p in result.present.values()}
        for directory in [folder] + others:
            if not os.path.isdir(directory):
                continue
            for name in sorted(os.listdir(directory)):
                path = os.path.join(directory, name)
                if _is_candidate_file(path) and os.path.normcase(path) not in in_place:
                    pool.setdefault(index.hash_of(path), path)
        moves = [(pool[d], target, d) for d, target in need if d in pool]

        # two phases, so swapped names never overwrite each other
        staged = []
        for source, target, digest in moves:
            temp = source + _TMP_SUFFIX
            try:
                os.replace(source, temp)
                staged.append((temp, source, target, digest))
            except OSError:
                pass
        for temp, source, target, digest in staged:
            try:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                if os.path.exists(target) and index.is_preview(target):
                    os.remove(target)  # our preview; the original takes its place
                    index.unmark_preview(target)
                if os.path.exists(target):
                    aside = _unique(target, "old")
                    os.replace(target, aside)
                    result.set_aside.append((target, aside))
                os.replace(temp, target)
                index.remember(target, digest)
                result.present[digest] = target
                result.renames.append((source, target))
            except OSError:
                if os.path.exists(temp):
                    os.replace(temp, source)

    for directory in others:  # remove old folders left empty
        try:
            os.rmdir(directory)
        except OSError:
            pass
    index.set_folder(post_id, os.path.basename(folder))
    index.save()
    return result

