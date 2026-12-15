"""Recognising files already on disk: no duplicates, no overwrites."""
import hashlib
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core import local_index  # noqa: E402
from core.local_index import get_index, reconcile  # noqa: E402
from core.task_store import DONE, FAILED, QUEUED, TaskStore  # noqa: E402

A, B, C = b"A" * 5000, b"B" * 7000, b"junk" * 100
HA, HB = hashlib.sha256(A).hexdigest(), hashlib.sha256(B).hexdigest()
NEW = "2026-09-05标题 (Pixiv Fanbox)"


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.posts = os.path.join(self.tmp, "downloads", "artist (Pixiv Fanbox)")
        local_index._registry.clear()

    def tearDown(self):
        local_index._registry.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def put(self, rel, data):
        path = os.path.join(self.posts, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)
        return path

    def read(self, rel):
        with open(os.path.join(self.posts, rel), "rb") as fh:
            return fh.read()

    def files(self, folder):
        return sorted(n for n in os.listdir(os.path.join(self.posts, folder)))

    def test_old_cli_folder_is_renamed_and_files_recognised(self):
        self.put("100_标题/1-a.jpg", A)
        self.put("100_标题/2-b.jpg", B)
        r = reconcile(self.posts, "100", NEW, ["100_标题", "100"],
                      [(HA, "1-a.jpg"), (HB, "2-b.jpg")])
        self.assertEqual(os.path.basename(r.folder), NEW)
        self.assertEqual(set(r.present), {HA, HB})
        self.assertFalse(os.path.exists(os.path.join(self.posts, "100_标题")))
        self.assertEqual(self.files(NEW), ["1-a.jpg", "2-b.jpg"])

    def test_naming_changed_twice_still_recognised(self):
        self.put("100_标题/1-a.jpg", A)
        reconcile(self.posts, "100", NEW, ["100_标题"], [(HA, "1-a.jpg")])
        # user switches folder AND file template again; legacy names no longer match
        r = reconcile(self.posts, "100", "标题 新格式", ["100_标题"], [(HA, "标题_1.jpg")])
        self.assertEqual(os.path.basename(r.folder), "标题 新格式")
        self.assertIn(HA, r.present)
        self.assertEqual(self.files("标题 新格式"), ["标题_1.jpg"])
        self.assertFalse(os.path.exists(os.path.join(self.posts, NEW)))

    def test_swapped_names_do_not_overwrite_each_other(self):
        # the site reordered attachments: contents now belong under each other's name
        self.put(f"{NEW}/1.jpg", B)
        self.put(f"{NEW}/2.jpg", A)
        r = reconcile(self.posts, "100", NEW, [], [(HA, "1.jpg"), (HB, "2.jpg")])
        self.assertEqual(set(r.present), {HA, HB})
        self.assertEqual(self.read(f"{NEW}/1.jpg"), A)
        self.assertEqual(self.read(f"{NEW}/2.jpg"), B)
        self.assertEqual(self.files(NEW), ["1.jpg", "2.jpg"])

    def test_unrelated_file_in_the_way_is_kept(self):
        self.put(f"{NEW}/1.jpg", C)          # something else under the planned name
        self.put(f"{NEW}/old-name.jpg", A)   # the wanted file under another name
        r = reconcile(self.posts, "100", NEW, [], [(HA, "1.jpg")])
        self.assertIn(HA, r.present)
        self.assertEqual(self.read(f"{NEW}/1.jpg"), A)
        self.assertEqual(self.read(f"{NEW}/1 (old).jpg"), C)  # nothing lost

    def test_files_left_in_a_second_old_folder_are_merged(self):
        self.put(f"{NEW}/1-a.jpg", A)
        self.put("100_标题/2-b.jpg", B)
        r = reconcile(self.posts, "100", NEW, ["100_标题"], [(HA, "1-a.jpg"), (HB, "2-b.jpg")])
        self.assertEqual(set(r.present), {HA, HB})
        self.assertFalse(os.path.exists(os.path.join(self.posts, "100_标题")))

    def test_missing_file_is_not_reported_present(self):
        self.put("100_标题/1-a.jpg", A[:100])  # unfinished old download
        r = reconcile(self.posts, "100", NEW, ["100_标题"], [(HA, "1-a.jpg")])
        self.assertNotIn(HA, r.present)
        self.assertEqual(self.read(f"{NEW}/1-a.jpg"), A[:100])  # left for resuming

    def test_empty_old_folder_is_removed_not_renamed(self):
        os.makedirs(os.path.join(self.posts, "100_标题"))  # failed old download
        r = reconcile(self.posts, "100", NEW, ["100_标题"], [(HA, "1-a.jpg")])
        self.assertEqual(r.present, {})
        self.assertEqual(r.renames, [])
        self.assertFalse(os.path.exists(os.path.join(self.posts, "100_标题")))
        self.assertFalse(os.path.exists(os.path.join(self.posts, NEW)))

    def test_hashes_are_cached(self):
        self.put(f"{NEW}/1-a.jpg", A)
        reconcile(self.posts, "100", NEW, [], [(HA, "1-a.jpg")])
        calls = []
        original = local_index.sha256_file
        local_index.sha256_file = lambda p: calls.append(p) or original(p)
        try:
            local_index._registry.clear()  # fresh process: index read from disk
            r = reconcile(self.posts, "100", NEW, [], [(HA, "1-a.jpg")])
        finally:
            local_index.sha256_file = original
        self.assertIn(HA, r.present)
        self.assertEqual(calls, [])


class StoreDedupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = TaskStore(os.path.join(self.tmp, "t.db"))

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def item(self, path, **extra):
        base = {"site": "kemono", "user_id": "1", "post_id": "100", "name": os.path.basename(path),
                "url": f"https://x/data/aa/bb/{HA}.jpg", "path": os.path.join(self.tmp, path)}
        base.update(extra)
        return base

    def test_same_file_new_name_reuses_row(self):
        ids, _ = self.store.add_tasks([self.item("old/1.jpg", status=FAILED)])
        new, existing = self.store.add_tasks([self.item("new/1.jpg")])
        self.assertEqual((new, existing), ([], ids))
        task = self.store.get(ids[0])
        self.assertTrue(task.path.endswith(os.path.join("new", "1.jpg")))
        self.assertEqual(len(self.store.all_tasks()), 1)

    def test_present_on_disk_marks_existing_row_done(self):
        ids, _ = self.store.add_tasks([self.item("p/1.jpg", status=QUEUED)])
        self.store.add_tasks([self.item("p/1.jpg", status=DONE, size=5000)])
        self.assertEqual(self.store.get(ids[0]).status, DONE)

    def test_partial_file_follows_new_path(self):
        ids, _ = self.store.add_tasks([self.item("old/1.jpg", status=FAILED)])
        part = os.path.join(self.tmp, "old", "1.jpg.part")
        os.makedirs(os.path.dirname(part))
        with open(part, "wb") as fh:
            fh.write(A[:100])
        self.store.add_tasks([self.item("new/1.jpg")])
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "new", "1.jpg.part")))
        self.assertFalse(os.path.exists(part))


if __name__ == "__main__":
    unittest.main()
