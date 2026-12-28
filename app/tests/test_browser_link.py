"""The connection to the browser extension (local server on a free port)."""
import hashlib
import hmac
import http.client
import json
import os
import sys
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core.browser_link import MAX_BODY, BrowserLink  # noqa: E402

EXTENSION = "chrome-extension://abcdefghijklmnop"


class BrowserLinkTests(unittest.TestCase):
    def setUp(self):
        self.saved, self.pages, self.allow = [], [], True
        self.asked = 0
        self.gate = threading.Event()
        self.gate.set()
        self.link = BrowserLink(self.open_page, self.ask, lambda: "", self.saved.append, port=0)
        self.addCleanup(self.link.close)

    def open_page(self, url, session):
        self.pages.append((url, session))
        return "" if url.startswith("https://") else "不支持"

    def ask(self):
        self.asked += 1
        self.gate.wait(5)
        return self.allow

    def post(self, path, data=None, origin=EXTENSION, host=None, method="POST", body=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.link.port, timeout=5)
        self.addCleanup(connection.close)
        headers = {"Host": host or f"127.0.0.1:{self.link.port}"}
        if origin:
            headers["Origin"] = origin
        connection.request(method, path, body or json.dumps(data or {}), headers)
        response = connection.getresponse()
        text = response.read()
        self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
        return response.status, (json.loads(text) if text.startswith(b"{") else {})

    def pair(self, origin=EXTENSION):
        pairing_id = self.post("/pair", origin=origin)[1]["id"]
        for _ in range(100):
            result = self.post("/pair/result", {"id": pairing_id}, origin)[1]
            if result["state"] != "waiting":
                return result
            time.sleep(0.01)
        self.fail("no answer")

    def test_only_extensions_are_answered(self):
        for origin in ("", "https://www.pixiv.net", "null", "https://chrome-extension://x"):
            for path in ("/hello", "/pair", "/open"):
                self.assertEqual(self.post(path, origin=origin)[0], 403)
        self.assertEqual(self.post("/hello", host="evil.example:8767")[0], 403)
        for method in ("GET", "OPTIONS"):
            self.assertEqual(self.post("/hello", method=method)[0], 501)
        self.assertEqual((self.asked, self.pages), (0, []))

    def test_pairing_then_opening_a_page(self):
        self.assertEqual(self.post("/open", {"key": "", "url": "https://x/"})[0], 403)
        self.assertEqual(self.post("/hello", {"nonce": "n" * 32})[1]["proof"], "")
        key = self.pair()["key"]
        self.assertEqual((self.saved, self.asked), ([key], 1))
        proof = hmac.new(key.encode(), b"n" * 32, hashlib.sha256).hexdigest()
        self.assertEqual(self.post("/hello", {"nonce": "n" * 32})[1]["proof"], proof)
        self.assertEqual(self.post("/hello", {"nonce": ""})[1]["proof"], "")
        self.assertEqual(self.post("/open", {"key": key, "url": "https://x/", "session": "7_a"})[0], 200)
        self.assertEqual(self.pages, [("https://x/", "7_a")])
        self.assertEqual(self.post("/open", {"key": key, "url": "ftp://x/"}), (400, {"error": "不支持"}))
        self.assertEqual(self.post("/open", {"key": "键" * 10, "url": "https://x/"})[0], 403)

        self.link.forget()
        self.assertEqual((self.link.paired, self.saved[-1]), (False, ""))
        self.assertEqual(self.post("/open", {"key": key, "url": "https://x/"})[0], 403)

    def test_refused(self):
        self.allow = False
        self.assertEqual(self.pair(), {"state": "refused"})
        self.assertEqual((self.saved, self.link.paired), ([], False))

    def test_one_question_at_a_time_and_key_goes_to_the_asker_once(self):
        self.gate.clear()
        first = self.post("/pair")[1]["id"]
        self.assertEqual(self.post("/pair")[1]["id"], first)
        other = "chrome-extension://other"
        self.assertEqual(self.post("/pair", origin=other)[0], 409)
        self.assertEqual(self.post("/pair/result", {"id": first}, other)[0], 404)
        self.gate.set()
        time.sleep(0.1)
        self.assertEqual(self.asked, 1)
        self.assertIn("key", self.post("/pair/result", {"id": first})[1])
        self.assertEqual(self.post("/pair/result", {"id": first})[0], 404)

    def test_bad_requests(self):
        self.assertEqual(self.post("/hello", body="[1]")[0], 400)
        self.assertEqual(self.post("/hello", body="not json")[0], 400)
        self.assertEqual(self.link.answer("/x", EXTENSION, {})[0], 404)
        self.assertGreater(MAX_BODY, 1000)

    def test_second_program_cannot_take_the_port(self):
        with self.assertRaises(OSError):
            BrowserLink(self.open_page, self.ask, lambda: "", self.saved.append, port=self.link.port)


if __name__ == "__main__":
    unittest.main()
