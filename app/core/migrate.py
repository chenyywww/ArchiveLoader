"""
Move older layouts to the current one (runs at start-up when needed).

Current:  downloads\\<artist> (<platform>)\\<post folder>\\files
          data\\settings.json, data\\tasks.db, data\\cache\\{posts\\, profiles.json}

Handled:
* the original downloader:  kemono|coomer\\<name>-<service>-<id>\\posts\\<id>_<title>\\,
  config\\*.json, temp_json\\
* the interim Chinese names: 下载\\, 数据\\设置.json, 数据\\下载列表.db, 数据\\缓存\\

Only moves and renames. Deleted: empty post folders (failed old downloads) and
the old program's own bookkeeping files once their content is carried over.
"""
import glob
import json
import os
import re
import shutil
from typing import Dict, List, Tuple

from .config import (
    CACHE_DIR, DATA_DIR, DEFAULT_DOWNLOAD_DIR, PROJECT_ROOT, SETTINGS_PATH, TASKS_DB_PATH,
    Config, default_file_mirrors, load_config, save_config,
)
from .local_index import PREVIEW_NOTE
from .post_info import INFO_NAME

OLD_SITES = ("kemono", "coomer")
CN_DOWNLOADS, CN_DATA = "下载", "数据"
CN_RENAMES = {"说明-网站未提供原图.txt": PREVIEW_NOTE,
              "帖子信息.md": INFO_NAME + ".md", "帖子信息.txt": INFO_NAME + ".txt"}

Moves = List[Tuple[str, str]]


def _p(*parts: str) -> str:
    return os.path.join(PROJECT_ROOT, *parts)


def needs_migration() -> bool:
    return any(os.path.isdir(_p(d)) for d in
               (*OLD_SITES, "config", "temp_json", CN_DOWNLOADS, CN_DATA))


def _move(src: str, dst: str, log: List[str], dry: bool) -> bool:
    if not os.path.exists(src) or os.path.exists(dst):
        return False
    log.append(f"{os.path.relpath(src, PROJECT_ROOT)} → {os.path.relpath(dst, PROJECT_ROOT)}")
    if not dry:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(src, dst)
    return True


def _remove_empty_tree(path: str) -> None:
    for dirpath, _dirs, _files in sorted(os.walk(path), key=lambda x: -len(x[0])):
        try:
            os.rmdir(dirpath)
        except OSError:
            pass


# ------------------------------------------------------------ settings
def _migrate_settings(log: List[str], dry: bool) -> Config:
    if os.path.exists(SETTINGS_PATH):
        return load_config()
    data: Dict = {}
    cn_settings = _p(CN_DATA, "设置.json")
    if os.path.exists(cn_settings):
        with open(cn_settings, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if os.path.normcase(os.path.abspath(data.get("download_root") or "")) == \
                os.path.normcase(_p(CN_DOWNLOADS)):
            data["download_root"] = ""
    elif os.path.isdir(_p("config")):
        for name in ("conf.json", "domain.json"):
            try:
                with open(_p("config", name), "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                data.update({"domains": loaded} if name == "domain.json" else loaded)
            except (OSError, ValueError):
                pass
        data["download_root"] = ""  # old "" meant the project folder
    else:
        return load_config()
    config = Config.from_dict(data)
    if len(config.file_mirrors.get("pawchive.pw", [])) <= 2:
        config.file_mirrors = default_file_mirrors()
    log.append("设置 → data\\settings.json")
    if not dry:
        save_config(config)
    return config


# ------------------------------------------------- interim Chinese names
def _migrate_cn(log: List[str], moves: Moves, dry: bool) -> None:
    for suffix in ("", "-wal", "-shm"):
        _move(_p(CN_DATA, "下载列表.db" + suffix), TASKS_DB_PATH + suffix, log, dry)
    _move(_p(CN_DATA, "缓存", "帖子"), os.path.join(CACHE_DIR, "posts"), log, dry)
    _move(_p(CN_DATA, "缓存", "作者资料.json"), os.path.join(CACHE_DIR, "profiles.json"), log, dry)
    if _move(_p(CN_DOWNLOADS), DEFAULT_DOWNLOAD_DIR, log, dry):
        moves.append((_p(CN_DOWNLOADS), DEFAULT_DOWNLOAD_DIR))
    root = DEFAULT_DOWNLOAD_DIR if not dry else _p(CN_DOWNLOADS)
    renamed = 0
    for old_name, new_name in CN_RENAMES.items():
        for path in glob.glob(os.path.join(glob.escape(root), "*", "*", old_name)):
            renamed += 1
            target = os.path.join(os.path.dirname(path), new_name)
            if not dry and not os.path.exists(target):
                os.replace(path, target)
                moves.append((path, target))  # applied after the folder move
    for path in glob.glob(os.path.join(glob.escape(root), "*", "*", "* (旧*)*")):
        renamed += 1
        target = os.path.join(os.path.dirname(path),
                              re.sub(r" \(旧(\d*)\)", r" (old\1)", os.path.basename(path)))
        if not dry and not os.path.exists(target):
            os.replace(path, target)
    if renamed:
        log.append(f"程序生成的文件改英文名：{renamed} 个")
    if os.path.isdir(_p(CN_DATA)):
        if os.path.exists(_p(CN_DATA, "设置.json")) and os.path.exists(SETTINGS_PATH) and not dry:
            os.remove(_p(CN_DATA, "设置.json"))
        if not dry:
            _remove_empty_tree(_p(CN_DATA))


# --------------------------------------------- the original downloader
def _load_old_profiles() -> Dict[str, Dict]:
    profiles: Dict[str, Dict] = {}
    for site in OLD_SITES:
        try:
            with open(_p(site, "profiles.json"), "r", encoding="utf-8") as fh:
                profiles.update(json.load(fh))
        except (OSError, ValueError):
            pass
    return profiles


def _migrate_original(config: Config, log: List[str], moves: Moves, dry: bool) -> None:
    from .resolver import (  # late import: resolver imports config
        POST_CACHE, PROFILES_PATH, artist_folder, naming_values, post_folder_name,
    )
    from .local_index import get_index

    _move(_p("temp_json"), str(POST_CACHE), log, dry)
    profiles = _load_old_profiles()
    if profiles and not dry:
        merged: Dict = {}
        if os.path.exists(PROFILES_PATH):
            with open(PROFILES_PATH, "r", encoding="utf-8") as fh:
                merged = json.load(fh)
        merged.update(profiles)
        os.makedirs(os.path.dirname(PROFILES_PATH), exist_ok=True)
        with open(PROFILES_PATH, "w", encoding="utf-8") as fh:
            json.dump(merged, fh, indent=1, ensure_ascii=False)
    cache_root = _p("temp_json") if dry and os.path.isdir(_p("temp_json")) else str(POST_CACHE)

    root = config.resolved_download_root()
    empty = moved = 0
    for site in OLD_SITES:
        site_dir = _p(site)
        if not os.path.isdir(site_dir):
            continue
        for artist_dir in sorted(os.listdir(site_dir)):
            posts_dir = os.path.join(site_dir, artist_dir, "posts")
            match = re.match(r"^(.*)-([^-]+)-([^-]+)$", artist_dir)
            if not os.path.isdir(posts_dir) or not match:
                continue
            name, service, user_id = match.groups()
            name = profiles.get(user_id, {}).get("name") or name
            new_artist = artist_folder(root, name, service, user_id)
            index = get_index(new_artist)
            for post_dir in sorted(os.listdir(posts_dir)):
                src = os.path.join(posts_dir, post_dir)
                if not os.path.isdir(src):
                    continue
                if not os.listdir(src):
                    empty += 1
                    if not dry:
                        os.rmdir(src)
                    continue
                post_id = post_dir.split("_", 1)[0]
                new_name = post_dir
                cached = os.path.join(cache_root, user_id, f"{post_id}.json")
                if post_id.isdigit() and os.path.exists(cached):
                    with open(cached, "r", encoding="utf-8") as fh:
                        post = json.load(fh)
                    post = post.get("post", post)
                    values = naming_values(post_id, post.get("title", ""),
                                           post.get("published") or post.get("added") or "",
                                           service, name)
                    new_name = post_folder_name(values, config.folder_template)
                dst = os.path.join(new_artist, new_name)
                if os.path.exists(dst):
                    dst = os.path.join(new_artist, f"{new_name} {post_id}")
                moves.append((src, dst))
                moved += 1
                if not dry:
                    os.makedirs(new_artist, exist_ok=True)
                    shutil.move(src, dst)
                    index.set_folder(post_id, os.path.basename(dst))
            if not dry:
                index.save()
                for leftover in glob.glob(os.path.join(site_dir, artist_dir, "posts-*.json")):
                    os.remove(leftover)
                _remove_empty_tree(os.path.join(site_dir, artist_dir))
            log.append(f"{site}\\{artist_dir} → {os.path.relpath(new_artist, PROJECT_ROOT)}")
        if not dry:
            try:
                os.remove(os.path.join(site_dir, "profiles.json"))
            except OSError:
                pass
            _remove_empty_tree(site_dir)
    if moved or empty:
        log.append(f"帖子文件夹：移动 {moved} 个，删除空文件夹 {empty} 个")
    if not dry and os.path.isdir(_p("config")) and os.path.exists(SETTINGS_PATH):
        shutil.rmtree(_p("config"), ignore_errors=True)


def migrate(dry_run: bool = False) -> Tuple[List[str], Moves]:
    """Returns (log lines, [(old path, new path)]) - apply the pairs to the task list."""
    log: List[str] = []
    moves: Moves = []
    if not dry_run:
        os.makedirs(DATA_DIR, exist_ok=True)
    config = _migrate_settings(log, dry_run)
    _migrate_cn(log, moves, dry_run)
    _migrate_original(config, log, moves, dry_run)
    return log, moves
