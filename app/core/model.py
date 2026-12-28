"""What every supported site is translated into."""
from dataclasses import dataclass, field
from typing import Any, Dict, Optional


class ResolveError(Exception):
    pass


class Cancelled(Exception):
    pass


@dataclass
class LinkInfo:
    url: str
    site: str        # "kemono" / "coomer" / "booth" / "pixiv"
    domain: str      # e.g. pawchive.pw
    service: str
    user_id: str
    post_id: str = ""
    list_url: str = ""       # listing page, when it is not derived from user_id
    one_page: bool = False   # list only that page

    @property
    def is_post(self) -> bool:
        return bool(self.post_id)


@dataclass
class PostEntry:
    """One post (or shop item) shown in the selection list."""
    link: LinkInfo
    post_id: str
    title: str
    published: str
    file_count: Optional[int]   # None: not known before the post is opened
    artist: str = ""
    raw: Optional[Dict[str, Any]] = field(default=None, repr=False)
    complete: bool = True
    preselect: bool = True
