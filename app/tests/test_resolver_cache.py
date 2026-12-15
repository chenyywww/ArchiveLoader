"""Artists add files to old posts: a cached copy must not hide them."""
import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core import local_index, resolver  # noqa: E402
from core.config import Config  # noqa: E402
from core.resolver import LinkInfo, PostEntry, Resolver  # noqa: E402


def post(n_files, edited="2026-09-30T13:08:43"):
    atts = []
    for i in range(n_files):
        h = hashlib.sha256(str(i).encode()).hexdigest()
        atts.append({"name": f"{i}.jpeg", "path": f"/{h[:2]}/{h[2:4]}/{h}.jpeg",
                     "server": "https://n1.pawchive.pw"})
    return {"id": "100", "user": "1", "service": "fanbox", "title": "t", "has_full": True,
            "detail_fetched": True, "published": "2026-07-31T00:00:00", "edited": edited,
            "attachments": atts}


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        local_index._registry.clear()
        self.old_cache = resolver.POST_CACHE
        resolver.POST_CACHE = resolver.Path(self.tmp) / "cache"
        cache = resolver.POST_CACHE / "1" / "100.json"
        cache.parent.mkdir(parents=True)
        cache.write_text(json.dumps(post(8)), encoding="utf-8")  # saved months ago
        self.r = Resolver(lambda: Config(download_root=self.tmp))
        self.link = LinkInfo("", "kemono", "pawchive.pw", "fanbox", "1", "100")

    def tearDown(self):
        resolver.POST_CACHE = self.old_cache
        local_index._registry.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_fresh_listing_beats_old_cache(self):
        entry = PostEntry(self.link, "100", "t", "2026-07-31", 13, "a", post(13))
        tasks, _, _ = self.r.tasks_for_post(entry)
        self.assertEqual(len(tasks), 13)

    def test_listing_without_full_data_refetches_when_changed(self):
        listing = {k: v for k, v in post(13, edited="2026-12-01").items() if k != "detail_fetched"}
        fetched = []
        self.r._get_json = lambda url, cancel=None: fetched.append(url) or post(13)
        self.r._warm = lambda link: None
        self.r.config_provider = lambda: Config(download_root=self.tmp, api_delay=0)
        entry = PostEntry(self.link, "100", "t", "2026-07-31", 13, "a", listing)
        tasks, _, _ = self.r.tasks_for_post(entry)
        self.assertEqual(len(tasks), 13)
        self.assertEqual(len(fetched), 1)


if __name__ == "__main__":
    unittest.main()
