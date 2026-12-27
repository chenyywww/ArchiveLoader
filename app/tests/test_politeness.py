"""The load put on the source sites stays low."""
import os
import sys
import time
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import test_engine as te  # noqa: E402
from core import politeness  # noqa: E402
from core.config import Config  # noqa: E402
from core.politeness import SiteLimiter, site_of  # noqa: E402
from core.task_store import DONE, FAILED, MISSING  # noqa: E402


def answer(status, url="https://n1.pawchive.pw/x", **headers):
    return SimpleNamespace(status_code=status, url=url,
                           headers={k.replace("_", "-"): v for k, v in headers.items()})


class LimiterTests(unittest.TestCase):
    def setUp(self):
        self.limiter = SiteLimiter()
        self.breaks = []
        self.limiter.on_break = lambda site, seconds: self.breaks.append((site, seconds))

    def test_all_servers_of_a_site_count_as_one(self):
        self.assertEqual(site_of("https://n3.pawchive.pw/data/x"), site_of("https://pawchive.pw/api"))
        self.assertNotEqual(site_of("https://pawchive.pw/"), site_of("https://coomer.st/"))

    def test_api_requests_are_spaced(self):
        with mock.patch.object(politeness, "REQUEST_INTERVAL", 0.2):
            started = time.time()
            for _ in range(3):
                self.limiter.wait("https://pawchive.pw/api", spaced=True)
        self.assertGreaterEqual(time.time() - started, 0.4)

    def test_break_lasts_as_long_as_the_site_asks(self):
        self.assertTrue(self.limiter.note(answer(429, Retry_After="90")))
        self.assertEqual(self.breaks, [("pawchive.pw", 90.0)])

    def test_unspecified_breaks_get_longer_and_reset(self):
        for _ in range(3):
            self.limiter.note(answer(429))
            self.limiter._break_until.clear()
        self.assertEqual([s for _, s in self.breaks], [60, 120, 240])
        self.limiter.note(answer(200))
        self.limiter.note(answer(429))
        self.assertEqual(self.breaks[-1][1], 60)

    def test_waiting_can_be_given_up(self):
        self.limiter.note(answer(429, Retry_After="90"))
        with self.assertRaises(KeyboardInterrupt):
            self.limiter.wait("https://file.pawchive.pw/x", mock.Mock(side_effect=KeyboardInterrupt))

    def test_worker_count_is_capped(self):
        self.assertEqual(Config.from_dict({"max_workers": 16}).max_workers, 5)


class EngineTests(te.EngineTests):
    def test_429_pauses_every_download_of_the_site(self):
        self.config.max_workers = 1
        first, second = self.add("busy.bin"), self.add("ok.bin")
        self.engine.start()
        while not politeness.limiter._break_until:  # the 429 has arrived
            time.sleep(0.01)
        self.engine.set_workers(2)
        for task_id in (first, second):
            self.assertEqual(self.wait(task_id, {DONE, FAILED}).status, DONE)
        times = [t for _, t in te.Handler.times]
        self.assertGreaterEqual(min(times[1:]) - times[0], 1.9)
        self.assertEqual(len(times), 3)

    def test_missing_file_asks_two_servers_and_can_be_retried_at_once(self):
        extra = te.start_server("C")
        self.addCleanup(extra.server_close)
        self.addCleanup(extra.shutdown)
        host = self.base_a.split("//")[1]
        self.config.file_mirrors[host].append(f"http://127.0.0.1:{extra.server_address[1]}")
        task_id = self.add("dead.bin")
        self.engine.start()
        self.wait(task_id, {MISSING})
        self.assertEqual([server for server, _, _ in te.Handler.log], ["A", "B"])
        self.engine.queue([task_id], [MISSING])
        end = time.time() + 5
        while len(te.Handler.log) < 4 and time.time() < end:
            time.sleep(0.02)
        self.wait(task_id, {MISSING})
        self.assertEqual([server for server, _, _ in te.Handler.log], ["A", "B", "A", "B"])


for _name in [n for n in dir(te.EngineTests) if n.startswith("test_")]:
    setattr(EngineTests, _name, None)
del _name

if __name__ == "__main__":
    unittest.main()
