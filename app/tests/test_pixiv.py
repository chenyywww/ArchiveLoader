"""Pixiv: links, listings and artworks (no network, made-up user)."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import test_engine as te  # noqa: E402
from core import local_index, pixiv, politeness, secret_store  # noqa: E402
from core.config import Config  # noqa: E402
from core.download_engine import REFERERS  # noqa: E402
from core.local_index import url_key  # noqa: E402
from core.resolver import ResolveError, Resolver, parse_link  # noqa: E402
from core.task_store import DONE  # noqa: E402

IMAGE = "https://i.pximg.net/img-original/img/2026/02/03/00/30/00/%s_p%d.png"


def work(i, **more):
    return {"id": str(i), "title": f"Work {i}", "illustType": 0, "tags": ["a"], "userId": "7",
            "userName": "Artist", "pageCount": 2, "createDate": "2026-02-03T00:30:00+09:00", **more}


class PixivTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        local_index._registry.clear()
        politeness.limiter.__init__()
        patcher = mock.patch("core.politeness.REQUEST_INTERVAL", 0)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = Config(download_root=self.tmp)
        self.resolver = Resolver(lambda: self.config)
        self.resolver.pixiv = pixiv.Pixiv(self.fetch)
        self.asked = []
        self.works = {"1": work(1)}
        self.manga = {}
        self.answers = {}

    def fetch(self, url):
        path = urlparse(url).path
        self.asked.append(path)
        if path in self.answers:
            body = self.answers[path]
        elif path.endswith("/profile/all"):
            body = {"illusts": {i: None for i in self.works} or [],
                    "manga": {i: None for i in self.manga} or []}
        elif path.endswith("/profile/illusts"):
            every = {**self.works, **self.manga}
            body = {"works": {i: every[i] for i in parse_qs(urlparse(url).query)["ids[]"]}}
        elif path.endswith("/pages"):
            item = path.split("/")[-2]
            body = [{"urls": {"original": IMAGE % (item, n)}} for n in range(2)]
        else:
            raise AssertionError(url)
        status = 200
        answer = {"error": False, "message": "", "body": body}
        if isinstance(body, int):
            status, answer = body, {"error": True, "message": "gone", "body": []}
        return SimpleNamespace(status_code=status, url=url, headers={}, text=json.dumps(answer),
                               json=lambda: answer)

    def listing(self, url="https://www.pixiv.net/users/7/artworks"):
        entries = []
        self.resolver.list_posts(parse_link(url), "", lambda e, p: entries.extend(e), None)
        return entries

    # ------------------------------------------------------------ links
    def test_links(self):
        for url in ("https://www.pixiv.net/artworks/12", "pixiv.net/en/artworks/12#1",
                    "https://www.pixiv.net/member_illust.php?mode=medium&illust_id=12"):
            link = parse_link(url)
            self.assertEqual((link.site, link.post_id), ("pixiv", "12"))
        for tail in ("", "/artworks", "/illustrations", "/manga", "/artworks/%E7%8C%AB"):
            self.assertEqual(parse_link("https://www.pixiv.net/users/7" + tail).user_id, "7")
        for url in ("https://www.pixiv.net/", "https://www.pixiv.net/users/7/bookmarks/artworks",
                    "https://www.pixiv.net/novel/show.php?id=1", "https://notpixiv.net/artworks/1"):
            with self.assertRaises(ResolveError):
                parse_link(url)

    # --------------------------------------------------------- listings
    def test_many_works_are_read_in_blocks_newest_first(self):
        self.works = {str(i): work(i) for i in range(1, 51)}
        entries = self.listing()
        self.assertEqual([e.post_id for e in entries], [str(i) for i in range(50, 0, -1)])
        self.assertEqual(self.asked.count("/ajax/user/7/profile/illusts"), 2)
        self.assertEqual((entries[0].artist, entries[0].published, entries[0].file_count),
                         ("Artist", "2026-02-03", 2))

    def test_kind_and_tag(self):
        self.works["2"] = work(2, tags=["猫"])
        self.manga = {"3": work(3, tags=["猫"])}
        base = "https://www.pixiv.net/users/7/"
        for tail, expected in (("artworks", "321"), ("illustrations", "21"), ("manga", "3"),
                               ("artworks/%E7%8C%AB", "32")):
            self.assertEqual("".join(e.post_id for e in self.listing(base + tail)), expected)

    def test_user_without_works(self):
        self.works = {}
        self.assertEqual(self.listing(), [])

    def test_notice_tells_whether_the_login_works(self):
        self.listing()
        self.assertIn("未登录", self.resolver.pixiv.notice)
        self.resolver.pixiv.set_session("7_abcDEF123")
        status = "/touch/ajax/user/self/status"
        for logged_in, expected in ((False, "失效"), (True, "")):
            self.answers[status] = {"user_status": {"is_logged_in": logged_in}}
            self.listing()
            self.assertIn(expected, self.resolver.pixiv.notice)
        self.assertEqual(self.resolver.pixiv.notice, "")

    def test_guest_session_is_not_a_login(self):
        self.assertTrue(pixiv.is_session("123_abcDEF"))
        for value in ("", "4d05792d88f625cef672c7484f297d06", "1_a;b"):
            self.assertFalse(pixiv.is_session(value))

    def test_session_is_sent_to_pixiv_only(self):
        reader = pixiv.Pixiv()
        reader.set_session("7_abcDEF123")
        jar = reader._http.cookies
        self.assertEqual({c.domain for c in jar}, {".pixiv.net"})
        reader.set_session("")
        self.assertEqual((len(jar), reader.logged_in), (0, False))

    # --------------------------------------------------------- artworks
    def test_listed_work_becomes_tasks_with_one_request(self):
        entry = self.listing()[0]
        self.asked.clear()
        tasks, folder, _ = self.resolver.tasks_for_post(entry)
        self.assertEqual(self.asked, ["/ajax/illust/1/pages"])
        self.assertEqual(os.path.relpath(folder, self.tmp),
                         os.path.join("Artist (Pixiv)", "2026-02-03Work 1 (Pixiv)"))
        self.assertEqual([t["name"] for t in tasks], ["1-1_p0.png", "2-1_p1.png"])
        self.assertEqual(tasks[0]["post_url"], "https://www.pixiv.net/artworks/1")

    def test_single_work_uses_japan_time_like_the_listing(self):
        self.answers["/ajax/illust/1"] = work(1, createDate="2026-02-02T15:30:00+00:00")
        entry = self.resolver.single_post(parse_link("https://www.pixiv.net/artworks/1"), "")
        self.assertEqual((entry.published, entry.artist, entry.file_count),
                         ("2026-02-03", "Artist", 2))
        self.asked.clear()
        _, folder, _ = self.resolver.tasks_for_post(entry)
        self.assertEqual((os.path.basename(folder), self.asked), ("2026-02-03Work 1 (Pixiv)", []))

    def test_animation(self):
        self.works = {"1": work(1, illustType=2)}
        src = "https://i.pximg.net/img-zip-ugoira/img/2026/02/03/00/30/00/1_ugoira1920x1080.zip"
        self.answers["/ajax/illust/1/ugoira_meta"] = {
            "src": "small", "originalSrc": src, "frames": [{"delay": 50}, {"delay": 50}]}
        tasks, _, _ = self.resolver.tasks_for_post(self.listing()[0])
        self.assertEqual([(t["name"], t["url"]) for t in tasks], [("1-1_ugoira_50ms.zip", src)])
        self.assertEqual(pixiv.animation_name("1", [{"delay": 50}, {"delay": 90}]), "1_ugoira.zip")

    def test_hidden_original_asks_for_a_login(self):
        self.answers["/ajax/illust/1/pages"] = [{"urls": {"original": None}}]
        with self.assertRaisesRegex(ResolveError, "登录"):
            self.resolver.tasks_for_post(self.listing()[0])
        self.answers["/ajax/illust/1/pages"] = 404
        with self.assertRaisesRegex(ResolveError, "gone"):
            self.resolver.tasks_for_post(self.listing()[0])

    def test_replaced_image_has_another_key(self):
        old, new = IMAGE % ("1", 0), (IMAGE % ("1", 0)).replace("/02/03/", "/05/06/")
        self.assertEqual(url_key(old), "20260203003000_1_p0")
        self.assertNotEqual(url_key(old), url_key(new))

    def test_image_server_gets_the_page_address(self):
        self.assertEqual(REFERERS, {"i.pximg.net": "https://www.pixiv.net/"})

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_session_is_stored_encrypted(self):
        with mock.patch.object(secret_store, "DATA_DIR", self.tmp):
            secret_store.save_secret("x", "7_secretVALUE")
            with open(os.path.join(self.tmp, "x.bin"), "rb") as fh:
                self.assertNotIn(b"secretVALUE", fh.read())
            self.assertEqual(secret_store.load_secret("x"), "7_secretVALUE")
            secret_store.save_secret("x", "")
            self.assertEqual((secret_store.load_secret("x"), os.listdir(self.tmp)), ("", []))


class EngineTests(te.EngineTests):
    def test_replaced_file_is_downloaded_again(self):
        path = os.path.join(self.tmp, "artist", "post", "1.bin")
        base = {"name": "1.bin", "path": path, "post_id": "11"}
        ids, _ = self.store.add_tasks([{**base, "url": f"{self.base_a}/i/slow.bin"}])
        self.engine.start()
        self.assertEqual(self.wait(ids[0], {DONE}).status, DONE)
        self.store.add_tasks([{**base, "url": f"{self.base_a}/i/slow.bin"}])
        self.assertEqual(self.store.get_many(ids)[0].status, DONE)  # nothing new
        self.store.add_tasks([{**base, "url": f"{self.base_a}/i/ok.bin"}])
        self.assertEqual(self.store.get_many(ids)[0].status, "queued")
        self.engine.wake()
        self.assertEqual(self.wait(ids[0], {DONE}).status, DONE)
        self.assertEqual(self.read(ids[0]), te.PAYLOAD)
        self.assertEqual(sorted(os.listdir(os.path.dirname(path))), ["1 (old).bin", "1.bin"])


for _name in [n for n in dir(te.EngineTests) if n.startswith("test_")]:
    setattr(EngineTests, _name, None)
del _name

if __name__ == "__main__":
    unittest.main()
