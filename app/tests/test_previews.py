"""Posts without originals on the site: previews + note, replaced later."""
import hashlib
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core import local_index  # noqa: E402
from core.config import Config  # noqa: E402
from core.local_index import index_for_file  # noqa: E402
from core.relay import RelayLinks, preview_url  # noqa: E402
from core.resolver import LinkInfo, PostEntry, Resolver  # noqa: E402
from core.task_store import DONE, PREVIEW_ONLY, QUEUED, TaskStore  # noqa: E402

H1 = hashlib.sha256(b"one").hexdigest()
H2 = hashlib.sha256(b"two").hexdigest()


def post(has_full):
    return {"id": "100", "user": "1", "service": "fanbox", "title": "标题",
            "published": "2026-09-05T00:00:00", "has_full": has_full,
            "attachments": [{"name": "a.jpeg", "path": f"/1{H1[:2]}/{H1[2:4]}/{H1}.jpg",
                             "server": "https://n1.pawchive.pw"},
                            {"name": "b.zip", "path": f"/1{H2[:2]}/{H2[2:4]}/{H2}.zip",
                             "server": "https://n1.pawchive.pw"}]}


class PreviewTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("core.politeness.REQUEST_INTERVAL", 0)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = tempfile.mkdtemp()
        local_index._registry.clear()
        self.config = Config(download_root=self.tmp)
        self.resolver = Resolver(lambda: self.config)
        self.page = ""  # HTML of the post page
        self.resolver.relay = RelayLinks(self.resolver.names_of_post, lambda url: self.page)
        self.link = LinkInfo("", "kemono", "pawchive.pw", "fanbox", "1", "100")

    def tearDown(self):
        local_index._registry.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def tasks(self, has_full):
        data = post(has_full)
        self.resolver.post_detail = lambda *a, **k: data
        entry = PostEntry(self.link, "100", "标题", "2026-09-05", 2, "artist", data)
        tasks, folder, _ = self.resolver.tasks_for_post(entry)
        return {os.path.splitext(t["name"])[1]: t for t in tasks}, folder

    def test_missing_originals_are_left_to_the_engine(self):
        tasks, _ = self.tasks(has_full=False)
        for task in tasks.values():  # original address kept: its hash identifies the file
            self.assertEqual(task["error_kind"], PREVIEW_ONLY)
            self.assertIn("n1.pawchive.pw/data/", task["url"])

    ARCHIVE = ('<a class="post__attachment-link" href="https://t2.pawchive.pw/f/0123abcd/all%20in.7z'
               '?e=9999999999&amp;s=x" download="all in.7z">all in.7z</a>')

    def test_archive_shown_only_on_the_page_is_listed_last(self):
        self.page = self.ARCHIVE + self.ARCHIVE.replace("0123abcd", "ffff").replace("all in.7z", "b.zip")
        tasks, _ = self.tasks(has_full=False)
        self.assertEqual(tasks[".7z"]["name"], "3-all_in.7z")
        self.assertEqual(tasks[".7z"]["url"], "https://t2.pawchive.pw/f/0123abcd/all%20in.7z")
        self.assertEqual(tasks[".7z"]["error_kind"], PREVIEW_ONLY)
        self.assertEqual(len(tasks), 3)  # b.zip is already in the API's list

    def test_archive_on_disk_is_recognised_under_a_new_name(self):
        self.page = self.ARCHIVE
        tasks, folder = self.tasks(has_full=False)
        path = tasks[".7z"]["path"]
        os.makedirs(folder)
        with open(path, "wb") as fh:
            fh.write(b"archive")
        index = index_for_file(path)
        index.remember_page_file("page:0123abcd", path, index.hash_of(path))
        self.config.file_template = "{title}_{index}"
        tasks, _ = self.tasks(has_full=False)
        self.assertEqual(tasks[".7z"]["status"], DONE)
        self.assertEqual(os.listdir(folder), [tasks[".7z"]["name"]])

    def test_complete_posts_do_not_open_the_page(self):
        self.resolver.relay = None
        self.assertEqual(len(self.tasks(has_full=True)[0]), 2)

    def test_unreadable_page_is_reported(self):
        def fail(url):
            raise requests.ConnectionError("offline")
        self.resolver.relay = RelayLinks(self.resolver.names_of_post, fail)
        tasks, _ = self.tasks(has_full=False)
        self.assertEqual(len(tasks), 2)
        self.assertIn("压缩包", self.resolver.last_page_error)

    def test_single_preview_only_file_in_a_complete_post(self):
        data = post(True)
        data["attachments"][0]["preview_only"] = True
        self.resolver.post_detail = lambda *a, **k: data
        entry = PostEntry(self.link, "100", "标题", "2026-09-05", 2, "artist", data)
        tasks, _, _ = self.resolver.tasks_for_post(entry)
        self.assertEqual([t.get("error_kind", "") for t in tasks], [PREVIEW_ONLY, ""])

    def test_preview_stays_until_its_original_is_downloaded(self):
        tasks, folder = self.tasks(has_full=False)
        preview_path = tasks[".jpeg"]["path"]
        orphan = os.path.join(folder, "9-renumbered.jpeg")
        os.makedirs(folder)
        for path in (preview_path, orphan):
            with open(path, "wb") as fh:
                fh.write(b"small preview")
            index_for_file(path).mark_preview(path)
        tasks, folder = self.tasks(has_full=True)
        self.assertNotIn("error_kind", tasks[".jpeg"])
        self.assertTrue(os.path.exists(preview_path))
        self.assertFalse(os.path.exists(orphan))

    def test_original_already_on_disk_is_not_replaced_by_preview(self):
        tasks, folder = self.tasks(has_full=True)
        os.makedirs(folder)
        with open(tasks[".jpeg"]["path"], "wb") as fh:
            fh.write(b"one")
        tasks, _ = self.tasks(has_full=False)
        self.assertEqual(tasks[".jpeg"]["status"], DONE)
        self.assertNotIn("/thumbnail/", tasks[".jpeg"]["url"])

    def test_preview_marks_survive_folder_rename(self):
        tasks, folder = self.tasks(has_full=False)
        os.makedirs(folder)
        path = tasks[".jpeg"]["path"]
        with open(path, "wb") as fh:
            fh.write(b"small preview")
        index_for_file(path).mark_preview(path)
        self.config.folder_template = "{id} {title}"
        tasks, new_folder = self.tasks(has_full=True)  # renamed and completed at once
        self.assertNotEqual(folder, new_folder)
        moved = os.path.join(new_folder, os.path.basename(path))
        self.assertTrue(index_for_file(moved).is_preview(moved))

    def test_store_swaps_preview_and_original_rows(self):
        store = TaskStore(os.path.join(self.tmp, "t.db"))
        try:
            tasks, _ = self.tasks(has_full=False)
            url = preview_url("pawchive.pw", tasks[".jpeg"]["url"])
            preview = dict(tasks[".jpeg"], status=DONE, url=url)
            ids, _ = store.add_tasks([preview])
            tasks, _ = self.tasks(has_full=True)
            new, existing = store.add_tasks([tasks[".jpeg"]])
            self.assertEqual((new, existing), ([], ids))
            row = store.get(ids[0])
            self.assertEqual(row.status, QUEUED)
            self.assertNotIn("/thumbnail/", row.url)
            self.assertEqual(row.content_key, H1)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
