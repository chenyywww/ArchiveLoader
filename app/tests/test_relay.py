"""Temporary links to files the site keeps no permanent copy of."""
import hashlib
import os
import sys
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import test_engine as te  # noqa: E402
from core import download_engine, local_index  # noqa: E402
from core.local_index import PREVIEW_NOTE, index_for_file  # noqa: E402
from core.relay import RelayLinks  # noqa: E402
from core.task_store import DONE, FAILED, MISSING, PREVIEW_ONLY, Task  # noqa: E402

H1, H2 = "ab" * 32, "cd" * 32
POST = "https://pawchive.pw/patreon/user/1/post/2"


def page(expiry, host="t4.pawchive.pw"):
    return f"""<a class="fileThumb" href="https://{host}/f/1/a%20b.png?e={expiry}&amp;s=x" download="a b.png">
      <img data-src="https://img.pawchive.pw/thumbnail/data/ab/ab/{H1}.png"></a>
      <a href="https://t2.pawchive.pw/f/2/c.zip?e={expiry}&amp;s=y" download="c.zip">c.zip</a>
      <a href="https://n1.pawchive.pw/data/{H1}.png">not temporary</a>"""


class LinkTests(unittest.TestCase):
    def links(self, *pages):
        self.fetched = []
        queue = list(pages)

        def fetch(url):
            self.fetched.append(url)
            return queue.pop(0)
        return RelayLinks(lambda task: {H2: "c.zip"}, fetch)

    def task(self, digest, ext):
        return Task(url=f"https://file.pawchive.pw/data/1ab/ab/{digest}{ext}", post_url=POST)

    def test_found_by_hash_and_by_name_with_one_request(self):
        links = self.links(page(int(time.time()) + 9999))
        self.assertTrue(links.link_for(self.task(H1, ".png")).endswith("&s=x"))
        self.assertTrue(links.link_for(self.task(H2, ".zip")).endswith("&s=y"))
        self.assertIsNone(links.link_for(self.task("ef" * 32, ".png")))
        self.assertEqual(len(self.fetched), 1)

    @mock.patch("core.politeness.REQUEST_INTERVAL", 0)
    def test_expired_link_is_requested_again(self):
        now = int(time.time())
        links = self.links(page(now + 90), page(now + 9999))
        self.assertIn(f"e={now + 90}", links.link_for(self.task(H1, ".png")))
        with mock.patch("core.relay.EXPIRY_SLACK", 120):
            self.assertIn(f"e={now + 9999}", links.link_for(self.task(H1, ".png")))

    def test_other_hosts_are_not_trusted(self):
        links = self.links(page(int(time.time()) + 9999, host="t4.pawchive.pw.evil.com"))
        self.assertIsNone(links.link_for(self.task(H1, ".png")))


class FakeRelay:
    def __init__(self, *links):
        self.links = list(links)
        self.calls = 0

    def link_for(self, task, newer_than=0.0, check=None):
        self.calls += 1
        link = self.links.pop(0) if self.links else None
        if isinstance(link, Exception):
            raise link
        return link


class EngineTests(te.EngineTests):
    """Runs against the same two local servers."""

    def start(self, relay, digest=te.HASH, ext=".png", on_disk=None, preview=False, url=None):
        self.engine.relay = relay
        # /dead.bin: the permanent address answers 404 on every server
        path = os.path.join(self.tmp, "artist", "post", "1-a" + ext)
        ids, _ = self.store.add_tasks([{
            "name": "1-a" + ext, "path": path, "post_url": POST, "post_id": "2",
            "url": url or f"{self.base_a}/data/404/{digest}{ext}", "error_kind": PREVIEW_ONLY}])
        if on_disk is not None:
            os.makedirs(os.path.dirname(path))
            with open(path, "wb") as fh:
                fh.write(on_disk)
            if preview:
                index_for_file(path).mark_preview(path)
        with mock.patch.object(download_engine, "preview_url",
                               lambda domain, url: f"{self.base_a}/thumbnail/data/ok.png"):
            self.engine.start()
            task = self.wait(ids[0], {DONE, FAILED, MISSING})
        return task, os.path.dirname(path)

    def test_full_file_from_temporary_link(self):
        task, folder = self.start(FakeRelay(f"{self.base_a}/f/1/ok.bin"))
        self.assertEqual(task.status, DONE)
        self.assertEqual(self.read(task.id), te.PAYLOAD)
        self.assertEqual(os.listdir(folder), ["1-a.png"])

    def test_rejected_link_is_replaced(self):
        relay = FakeRelay(f"{self.base_a}/f/1/dead.bin", f"{self.base_a}/f/1/ok.bin")
        task, _ = self.start(relay)
        self.assertEqual((task.status, relay.calls), (DONE, 2))
        self.assertEqual(self.read(task.id), te.PAYLOAD)

    def test_no_link_falls_back_to_preview(self):
        task, folder = self.start(FakeRelay())
        self.assertEqual(task.status, DONE)
        self.assertIn("/thumbnail/", task.url)
        self.assertTrue(index_for_file(task.path).is_preview(task.path))
        with open(os.path.join(folder, PREVIEW_NOTE), encoding="utf-8") as fh:
            self.assertIn("1-a.png", fh.read())

    def test_unreadable_page_is_a_failure_not_a_preview(self):
        import requests
        task, folder = self.start(FakeRelay(requests.ConnectionError("offline")))
        self.assertEqual(task.status, FAILED)
        self.assertFalse(os.path.exists(folder))

    def test_archive_without_link_is_missing(self):
        task, folder = self.start(FakeRelay(), ext=".zip")
        self.assertEqual(task.status, MISSING)
        self.assertFalse(os.path.exists(folder))

    # ---- files only the page shows (no hash, no permanent address)
    PAGE_ONLY = "https://t2.pawchive.pw/f/0123abcd/ok.zip"

    def test_page_only_file_is_downloaded_and_remembered(self):
        task, _ = self.start(FakeRelay(f"{self.base_a}/f/1/ok.bin"), ext=".zip", url=self.PAGE_ONLY)
        self.assertEqual(task.status, DONE)
        self.assertEqual(self.read(task.id), te.PAYLOAD)
        self.assertEqual(index_for_file(task.path).hash_of_page_file("page:0123abcd"), te.HASH)

    def test_page_only_file_already_there_is_not_downloaded_again(self):
        task, folder = self.start(FakeRelay(f"{self.base_a}/f/1/ok.bin"), ext=".zip",
                                  url=self.PAGE_ONLY, on_disk=te.PAYLOAD)
        self.assertIn("校验完整", task.error)
        self.assertEqual(os.listdir(folder), ["1-a.zip"])

    def test_page_only_file_is_never_mixed_with_another_file(self):
        for own in (b"my own file", te.PAYLOAD + b"longer"):
            with self.subTest(size=len(own)):
                self.tearDown()
                self.setUp()
                task, folder = self.start(FakeRelay(f"{self.base_a}/f/1/ok.bin"), ext=".zip",
                                          url=self.PAGE_ONLY, on_disk=own)
                self.assertEqual(self.read(task.id), te.PAYLOAD)
                with open(os.path.join(folder, "1-a (old).zip"), "rb") as fh:
                    self.assertEqual(fh.read(), own)

    def test_expired_page_only_file(self):
        self.assertEqual(self.start(FakeRelay(), ext=".zip", url=self.PAGE_ONLY)[0].status, MISSING)

    def test_original_replaces_preview_and_note(self):
        relay = FakeRelay(f"{self.base_a}/f/1/ok.bin")
        task, folder = self.start(relay, on_disk=b"small", preview=True)
        self.assertEqual(self.read(task.id), te.PAYLOAD)
        self.assertEqual(os.listdir(folder), ["1-a.png"])
        self.assertFalse(index_for_file(task.path).is_preview(task.path))

    def test_own_file_with_that_name_is_left_alone(self):
        task, folder = self.start(FakeRelay(), on_disk=b"my file")
        self.assertEqual(task.status, MISSING)
        self.assertEqual(self.read(task.id), b"my file")


# only the tests defined here, not the inherited ones again
for _name in [n for n in dir(te.EngineTests) if n.startswith("test_")]:
    setattr(EngineTests, _name, None)
del _name

if __name__ == "__main__":
    unittest.main()
