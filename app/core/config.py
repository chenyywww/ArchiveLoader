"""Settings (data\\settings.json) and the project's folder layout."""
import json
import os
from dataclasses import dataclass, field, fields
from typing import Dict, List

from .politeness import MAX_WORKERS

PROGRAM_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # app\
PROJECT_ROOT = os.path.dirname(PROGRAM_DIR)
DATA_DIR = os.path.join(PROJECT_ROOT, "data")
CACHE_DIR = os.path.join(DATA_DIR, "cache")
SETTINGS_PATH = os.path.join(DATA_DIR, "settings.json")
TASKS_DB_PATH = os.path.join(DATA_DIR, "tasks.db")
DEFAULT_DOWNLOAD_DIR = os.path.join(PROJECT_ROOT, "downloads")

DEFAULT_DOMAINS = {"kemono": "pawchive.pw", "coomer": "coomer.st"}
DEFAULT_FOLDER_TEMPLATE = "{date}{title} ({service})"
DEFAULT_FILE_TEMPLATE = "{index}-{name}"


def default_file_mirrors() -> Dict[str, List[str]]:
    """File servers tried in order when a file URL fails (404 / dead host).

    Key: the site's base domain (a file URL host must equal it or end with
    ".<key>"). Value: base URLs that serve the same "/data/..." paths.
    The first server of a group is the default server for files whose post
    data names none.
    """
    pawchive = ["https://file.pawchive.pw"] + [f"https://n{i}.pawchive.pw" for i in range(1, 5)]
    return {
        "pawchive.pw": pawchive + ["https://img.pawchive.pw"],
        # kemono.cr links in old records: pawchive mirrors the same files.
        "kemono.cr": [f"https://n{i}.kemono.cr" for i in range(1, 5)] + pawchive,
        "coomer.st": [f"https://n{i}.coomer.st" for i in range(1, 5)],
    }


@dataclass
class Config:
    # Site domains (change here when a site moves).
    domains: Dict[str, str] = field(default_factory=lambda: dict(DEFAULT_DOMAINS))
    # Empty means downloads\ in the project folder.
    download_root: str = ""
    max_workers: int = 3
    # Attempts per server for network errors before moving to the next server.
    max_retries: int = 3
    timeout: int = 30
    # Check existing files by content before accepting them.
    verify_existing: bool = True
    # Use the post listing directly when it already carries full post data.
    quick_resolve: bool = True
    # Seconds between post-detail API requests (never below politeness.REQUEST_INTERVAL).
    api_delay: float = 1.0
    # Restart unfinished downloads when the app starts.
    auto_resume: bool = False
    process_from_oldest: bool = False
    # Write post_info.md/.txt into each post folder.
    save_info: bool = False
    post_info: str = "md"
    # The user told BOOTH's question that they are 18 or older.
    booth_adult: bool = False
    file_mirrors: Dict[str, List[str]] = field(default_factory=default_file_mirrors)
    # Placeholders: {date} {title} {service} {id} {artist}; files also {index} {name}.
    folder_template: str = DEFAULT_FOLDER_TEMPLATE
    file_template: str = DEFAULT_FILE_TEMPLATE

    @classmethod
    def from_dict(cls, data: dict) -> "Config":
        config = cls()
        for f in fields(cls):
            if f.name in data:
                setattr(config, f.name, data[f.name])
        config.max_workers = max(1, min(int(config.max_workers), MAX_WORKERS))
        config.domains = {**DEFAULT_DOMAINS, **(config.domains or {})}
        return config

    def to_dict(self) -> dict:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    def resolved_download_root(self) -> str:
        return os.path.abspath(self.download_root or DEFAULT_DOWNLOAD_DIR)


_current: Config = None  # last loaded/saved settings, for get_domains()


def load_config(path: str = SETTINGS_PATH) -> Config:
    global _current
    try:
        with open(path, "r", encoding="utf-8") as fh:
            _current = Config.from_dict(json.load(fh))
    except (OSError, ValueError):
        _current = Config()
    return _current


def save_config(config: Config, path: str = SETTINGS_PATH) -> None:
    global _current
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(config.to_dict(), fh, indent=4, ensure_ascii=False)
    os.replace(tmp, path)
    _current = config


def get_domains() -> Dict[str, str]:
    """{"kemono": "<domain>", "coomer": "<domain>"} from the current settings."""
    return dict((_current or load_config()).domains)
