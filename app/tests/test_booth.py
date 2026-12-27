"""BOOTH: links, listings and items (no network, made-up shop)."""
import html
import json
import os
import shutil
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import test_engine as te  # noqa: E402
from core import booth, local_index, politeness  # noqa: E402
from core.config import Config  # noqa: E402
from core.local_index import index_for_file, url_key  # noqa: E402
from core.resolver import ResolveError, Resolver, parse_link  # noqa: E402
from core.task_store import DONE  # noqa: E402

SHOP = {"name": "Test Shop", "url": "https://testshop.booth.pm/", "subdomain": "testshop"}


def shop_page(ids, following=""):
    items = "".join('<li data-item="%s"></li>' % html.escape(json.dumps(
        {"id": i, "name": f"Item {i}", "shop": SHOP}), quote=True) for i in ids)
    link = f'<a rel="next" class="nav-item" href="{following}"></a>' if following else ""
    return f"<ul>{items}</ul>{link}"


CARDS = """<ul><li class="item-card l-card" data-product-brand="testshop" data-product-id="11"
 data-product-name="Long na..."><a class="item-card__title-anchor--multiline nav" href="/ja/items/11">Long
 name &amp; more</a><div class="item-card__shop-name">Test Shop</div></li>
<li class="item-card l-card" data-product-brand="other" data-product-id="12"
 data-product-name="Short"></li></ul><a rel="next" href="?page=2"></a>"""


def item_page(images=2):
    """The site's item page: the enlarged images, each with its own type."""
    return "".join(f'<img src="https://booth.pximg.net/uid/i/11/img{i}_base_resized.jpg" '
                   f'data-origin="https://booth.pximg.net/uid/i/11/img{i}.{"png" if i else "jpg"}">'
                   for i in range(images))


def item(images=2):
    base = "https://booth.pximg.net/%suid/i/11/img%d_base_resized.jpg"
    return {"id": 11, "name": "Item", "published_at": "2026-02-03T04:05:06.000+09:00", "shop": SHOP,
            "description": "line 1\nline 2",
            "images": [{"original": base % ("", i), "resized": base % ("c/72x72_a2_g5/", i)}
                       for i in range(images)]}


def answer(text="", status=200, url="https://booth.pm/x", **headers):
    return SimpleNamespace(text=text, status_code=status, url=url, encoding="", headers=headers,
                           json=lambda: json.loads(text))


class BoothTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        local_index._registry.clear()
        politeness.limiter.__init__()
        patcher = mock.patch("core.politeness.REQUEST_INTERVAL", 0)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = Config(download_root=self.tmp)
        self.pages, self.asked = {}, []
        self.resolver = Resolver(lambda: self.config)
        self.resolver.booth = booth.Booth(self.fetch)

    def tearDown(self):
        local_index._registry.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fetch(self, url, cookies):
        self.asked.append(url)
        self.cookies = cookies
        page = self.pages[url]
        return page if isinstance(page, SimpleNamespace) else answer(page, url=url)

    def listing(self, url):
        entries = []
        self.resolver.list_posts(parse_link(url), "", lambda e, p: entries.extend(e), None)
        return entries

    # ------------------------------------------------------------ links
    def test_item_links(self):
        for url in ("https://booth.pm/zh-cn/items/123", "https://testshop.booth.pm/items/123?x=1",
                    "booth.pm/items/123"):
            self.assertEqual(parse_link(url).post_id, "123")

    def test_shop_links(self):
        link = parse_link("https://testshop.booth.pm/")
        self.assertEqual((link.list_url, link.one_page), ("https://testshop.booth.pm/items", False))
        link = parse_link("https://testshop.booth.pm/items?page=3")
        self.assertEqual((link.list_url, link.one_page),
                         ("https://testshop.booth.pm/items?page=3", True))
        self.assertEqual(parse_link("https://testshop.booth.pm/item_lists/abc").list_url,
                         "https://testshop.booth.pm/item_lists/abc")

    def test_category_and_search_are_one_page(self):
        for url in ("https://booth.pm/ja/browse/X?page=4", "https://booth.pm/ja/search/font"):
            self.assertEqual((parse_link(url).list_url, parse_link(url).one_page), (url, True))

    def test_other_pages_are_refused(self):
        for url in ("https://booth.pm/", "https://accounts.booth.pm/orders", "https://notbooth.pm/items/1"):
            with self.assertRaises(ResolveError):
                parse_link(url)

    # --------------------------------------------------------- listings
    def test_shop_lists_every_page_once(self):
        base = "https://testshop.booth.pm/items"
        self.pages = {base: shop_page([1, 2], "/items?page=2"), base + "?page=2": shop_page([3])}
        entries = self.listing("https://testshop.booth.pm/")
        self.assertEqual([e.post_id for e in entries], ["1", "2", "3"])
        self.assertEqual(self.asked, [base, base + "?page=2"])
        self.assertEqual((entries[0].artist, entries[0].file_count, entries[0].preselect),
                         ("Test Shop", None, False))

    def test_category_reads_only_the_given_page(self):
        url = "https://booth.pm/ja/browse/X"
        self.pages = {url: CARDS}
        entries = self.listing(url)
        self.assertEqual([(e.post_id, e.title, e.artist) for e in entries],
                         [("11", "Long\n name & more", "Test Shop"), ("12", "Short", "other")])
        self.assertEqual(self.asked, [url])

    def test_next_page_on_another_site_is_ignored(self):
        self.assertEqual(booth.next_page('<a rel="next" href="https://evil.example/">',
                                         "https://testshop.booth.pm/items"), "")

    def test_human_check_fails_only_that_page(self):
        url = "https://testshop.booth.pm/items"
        self.pages = {url: answer("", 403, **{"cf-mitigated": "challenge"})}
        with self.assertRaisesRegex(ResolveError, "真人验证"):
            self.listing(url)
        self.assertEqual(len(self.asked), 1)  # not repeated by itself
        self.pages[url] = shop_page([1])
        self.assertEqual(len(self.listing(url)), 1)  # the user can retry at once

    def test_unknown_shop_does_not_stop_the_others(self):
        good, bad = "https://testshop.booth.pm/items", "https://httpstestshop.booth.pm/items"
        self.pages = {good: shop_page([1]),
                      bad: answer("", 403, "https://booth.pm/", **{"cf-mitigated": "challenge"})}
        with self.assertRaisesRegex(ResolveError, "没有“httpstestshop”这个店铺.*://"):
            self.listing("https://httpstestshop.booth.pm")
        self.assertEqual(len(self.listing("https://testshop.booth.pm/")), 1)

    # ------------------------------------------------------------ items
    def entry(self, images=2):
        self.pages[booth.item_url("11") + ".json"] = json.dumps(item(images))
        self.pages[booth.item_url("11")] = item_page(images)
        return self.resolver.single_post(parse_link("https://booth.pm/ja/items/11"), "")

    def test_item_becomes_tasks_for_the_large_images(self):
        entry = self.entry()
        self.assertEqual((entry.artist, entry.file_count, entry.preselect), ("Test Shop", 2, True))
        tasks, folder, _ = self.resolver.tasks_for_post(entry)
        self.assertEqual(os.path.relpath(folder, self.tmp),
                         os.path.join("Test Shop (BOOTH)", "2026-02-03Item (BOOTH)"))
        self.assertEqual([t["name"] for t in tasks], ["1.jpg", "2.png"])
        self.assertEqual([t["url"].rsplit("/", 1)[1] for t in tasks], ["img0.jpg", "img1.png"])
        self.assertEqual(len(self.asked), 2)  # data and page, nothing twice
        self.assertEqual(self.cookies, {})    # no age statement for ordinary items

    def test_image_missing_on_the_page_is_marked_as_preview(self):
        self.entry()
        self.pages[booth.item_url("11")] = item_page(1)
        entry = self.resolver.single_post(parse_link("https://booth.pm/ja/items/11"), "")
        tasks, _, _ = self.resolver.tasks_for_post(entry)
        self.assertEqual([local_index.is_thumbnail(t["url"]) for t in tasks], [False, True])
        self.assertEqual(url_key(tasks[1]["url"]), "thumb:img1")

    def test_images_in_a_list_attribute(self):
        page = '<div data-origins="[&quot;https:\\/\\/x.net\\/a.png&quot;,&quot;https://x.net/b.jpg&quot;]">'
        self.assertEqual(booth.enlarged_images(page),
                         {"a": "https://x.net/a.png", "b": "https://x.net/b.jpg"})

    def test_adult_item_asks_first(self):
        self.pages[booth.item_url("11") + ".json"] = json.dumps({**item(), "is_adult": True})
        self.pages[booth.item_url("11")] = item_page()
        link, answers, asked = parse_link("https://booth.pm/ja/items/11"), [False, True], []
        self.resolver.booth.confirm_adult = lambda: asked.append(1) or answers[min(len(asked), 2) - 1]
        for _ in range(2):  # "no" holds for the whole batch
            with self.assertRaisesRegex(ResolveError, "18"):
                self.resolver.single_post(link, "")
        self.assertEqual(len(asked), 1)
        self.assertNotIn(booth.item_url("11"), self.asked)
        self.resolver.booth.declined = False  # the user tries again
        self.assertEqual(self.resolver.single_post(link, "").file_count, 2)
        self.assertEqual(self.cookies, {"adult": "t"})
        self.pages[booth.item_url("11")] = '<li class="js-approve-adult">'
        with self.assertRaisesRegex(ResolveError, "年龄"):
            self.resolver.single_post(link, "")

    def test_listed_item_is_opened_when_added(self):
        self.entry()
        url = "https://booth.pm/ja/browse/X"
        self.pages[url] = CARDS
        tasks, folder, _ = self.resolver.tasks_for_post(self.listing(url)[0])
        self.assertEqual(len(tasks), 2)
        self.assertEqual((tasks[0]["artist"], tasks[0]["user_id"]), ("Test Shop", "testshop"))

    def test_reordered_images_are_recognised(self):
        tasks, folder, _ = self.resolver.tasks_for_post(self.entry())
        os.makedirs(folder)
        for task in tasks:
            with open(task["path"], "wb") as fh:
                fh.write(task["url"].encode())
            index = index_for_file(task["path"])
            index.remember_page_file(url_key(task["url"]), task["path"], index.hash_of(task["path"]))
        swapped = item()
        swapped["images"].reverse()
        self.pages[booth.item_url("11") + ".json"] = json.dumps(swapped)
        entry = self.resolver.single_post(parse_link("https://booth.pm/ja/items/11"), "")
        tasks, folder, _ = self.resolver.tasks_for_post(entry)
        self.assertEqual([t.get("status") for t in tasks], [DONE, DONE])
        for task in tasks:
            with open(task["path"], "rb") as fh:
                self.assertEqual(fh.read(), task["url"].encode())
        self.assertEqual(sorted(n for n in os.listdir(folder)), ["1.png", "2.jpg"])


class EngineTests(te.EngineTests):
    def test_enlarged_image_replaces_the_reduced_one(self):
        path = os.path.join(self.tmp, "shop", "item", "1.jpg")
        base = {"name": "1.jpg", "path": path, "post_id": "11"}
        ids, _ = self.store.add_tasks([{**base, "url": f"{self.base_a}/i/ok_base_resized.jpg"}])
        self.engine.start()
        self.assertEqual(self.wait(ids[0], {DONE}).status, DONE)
        self.assertTrue(index_for_file(path).is_preview(path))
        again, same = self.store.add_tasks([{**base, "url": f"{self.base_a}/i/ok.jpg"}])
        self.assertEqual((again, same), ([], ids))
        self.assertEqual(self.store.get_many(ids)[0].status, "queued")
        self.engine.wake()
        self.assertEqual(self.wait(ids[0], {DONE}).status, DONE)
        self.assertFalse(index_for_file(path).is_preview(path))
        self.assertEqual(os.listdir(os.path.dirname(path)), ["1.jpg"])

    def test_file_without_published_hash_is_remembered(self):
        path = os.path.join(self.tmp, "shop", "item", "1.jpg")
        ids, _ = self.store.add_tasks([{"name": "1.jpg", "path": path, "url": f"{self.base_a}/i/11/ok.bin"}])
        os.makedirs(os.path.dirname(path))
        with open(path, "wb") as fh:
            fh.write(b"my own picture")
        self.engine.start()
        self.assertEqual(self.wait(ids[0], {DONE}).status, DONE)
        self.assertEqual(self.read(ids[0]), te.PAYLOAD)
        self.assertEqual(index_for_file(path).hash_of_page_file("ok"), te.HASH)
        self.assertEqual(sorted(os.listdir(os.path.dirname(path))), ["1 (old).jpg", "1.jpg"])


for _name in [n for n in dir(te.EngineTests) if n.startswith("test_")]:
    setattr(EngineTests, _name, None)
del _name

if __name__ == "__main__":
    unittest.main()
