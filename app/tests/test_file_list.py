"""The file list of a post, including its main file."""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core.resolver import build_file_list, fully_archived  # noqa: E402

A, B = "aa" * 32, "bb" * 32


def item(digest, name, **extra):
    return {"name": name, "path": f"/{digest[:2]}/{digest[2:4]}/{digest}.png", **extra}


class FileListTests(unittest.TestCase):
    def names(self, post):
        return [f["name"] for f in build_file_list(post, "https://file.example")]

    def test_main_file_goes_last_so_numbers_stay(self):
        files = build_file_list({"file": item(B, "cover.png", server="https://n2.example"),
                                 "attachments": [item(A, "1.png")]}, "https://file.example")
        self.assertEqual([f["name"] for f in files], ["1.png", "cover.png"])
        self.assertTrue(files[1]["url"].startswith("https://n2.example/data/bb/"))

    def test_main_file_without_server_uses_the_default(self):
        files = build_file_list({"file": item(B, "only.png")}, "https://file.example")
        self.assertEqual(files[0]["url"], f"https://file.example/data/bb/bb/{B}.png")

    def test_main_file_that_is_also_an_attachment_is_listed_once(self):
        self.assertEqual(self.names({"file": item(A, "1.png", server="https://n2.example"),
                                     "attachments": [item(A, "1.png", server="https://n1.example")]}),
                         ["1.png"])

    def test_main_file_with_a_preview_server_stays_first(self):
        self.assertEqual(self.names({
            "post": {"file": item(B, "main.png"), "attachments": [item(A, "1.png")]},
            "previews": [item(B, "main.png", server="https://n1.example")]}), ["main.png", "1.png"])

    def test_main_file_without_permanent_copy_is_flagged(self):
        post = {"file": item(B, "main.png", preview_only=True), "attachments": [item(A, "1.png")]}
        self.assertEqual([f["preview_only"] for f in build_file_list(post, "x")], [False, True])
        self.assertFalse(fully_archived(post))


if __name__ == "__main__":
    unittest.main()
