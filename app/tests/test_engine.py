"""Download engine tests against two local HTTP servers (python -m unittest)."""
import hashlib
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core import local_index, politeness  # noqa: E402
from core.config import Config  # noqa: E402
from core.download_engine import DownloadEngine, mirror_urls  # noqa: E402
from core.task_store import (  # noqa: E402
    DONE, FAILED, MISSING, PAUSED, QUEUED, TaskStore,
)

PAYLOAD = os.urandom(300_000)
HASH = hashlib.sha256(PAYLOAD).hexdigest()
SLOW = os.urandom(2_000_000)


class Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass  # client aborts (pause test) are expected


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    log = []          # (server_name, path, range header)
    flaky_hits = {}
    times = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        name = self.server.name
        rng = self.headers.get("Range")
        Handler.log.append((name, self.path, rng))
        Handler.times.append((self.path, time.time()))
        path = self.path.split("?")[0]
        body = SLOW if path.endswith("slow.bin") else PAYLOAD

        if path.endswith("gone.bin") and name == "A":
            return self._status(404)
        if path.endswith("dead.bin") or "/404/" in path:
            return self._status(404)
        if path.endswith("busy.bin") and Handler.flaky_hits.setdefault("busy", 0) == 0:
            Handler.flaky_hits["busy"] = 1
            self.send_response(429)
            self.send_header("Retry-After", "2")
            self.send_header("Content-Length", "0")
            return self.end_headers()
        if path.endswith("err500.bin"):
            return self._status(500)

        start = 0
        if rng:
            start = int(rng.split("=")[1].split("-")[0])
            if start >= len(body):
                return self._status(416, f"bytes */{len(body)}")
        chunk = body[start:]
        self.send_response(206 if rng else 200)
        self.send_header("Content-Length", str(len(chunk)))
        if rng:
            self.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
        self.end_headers()

        if path.endswith("flaky.bin"):
            hits = Handler.flaky_hits.get(path, 0)
            Handler.flaky_hits[path] = hits + 1
            if hits == 0:  # first time: drop the connection half-way
                self.wfile.write(chunk[: len(chunk) // 2])
                self.wfile.flush()
                self.close_connection = True
                return
        if path.endswith("slow.bin"):
            for i in range(0, len(chunk), 65536):
                self.wfile.write(chunk[i:i + 65536])
                time.sleep(0.03)
            return
        self.wfile.write(chunk)

    def _status(self, code, content_range=None):
        self.send_response(code)
        if content_range:
            self.send_header("Content-Range", content_range)
        self.send_header("Content-Length", "0")
        self.end_headers()


def start_server(name):
    server = Server(("127.0.0.1", 0), Handler)
    server.name = name
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class EngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.a = start_server("A")
        cls.b = start_server("B")
        cls.base_a = f"http://127.0.0.1:{cls.a.server_address[1]}"
        cls.base_b = f"http://127.0.0.1:{cls.b.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.a.shutdown()
        cls.b.shutdown()

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = TaskStore(os.path.join(self.tmp, "t.db"))
        host = f"127.0.0.1:{self.a.server_address[1]}"
        self.config = Config(max_workers=2, max_retries=2, timeout=10,
                             file_mirrors={host: [self.base_a, self.base_b]})
        self.engine = DownloadEngine(self.store, lambda: self.config)
        local_index._registry.clear()
        politeness.limiter.__init__()  # shared by the whole program
        Handler.log.clear()
        Handler.flaky_hits.clear()
        Handler.times.clear()

    def tearDown(self):
        self.engine.shutdown()
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def add(self, name, **extra):
        item = {"name": name, "url": f"{self.base_a}/data/aa/bb/{name}",
                "path": os.path.join(self.tmp, "out", name)}
        item.update(extra)
        ids, _ = self.store.add_tasks([item])
        return ids[0]

    def wait(self, task_id, statuses, timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            task = self.store.get(task_id)
            if task.status in statuses:
                return task
            time.sleep(0.05)
        self.fail(f"task {task_id} stuck in {self.store.get(task_id).status}")

    def read(self, task_id):
        with open(self.store.get(task_id).path, "rb") as fh:
            return fh.read()

    # ------------------------------------------------------------------
    def test_mirror_urls(self):
        urls = mirror_urls("https://n2.kemono.cr/data/aa/bb/x.png?f=x",
                           {"kemono.cr": ["https://n1.kemono.cr", "https://n2.kemono.cr"]})
        self.assertEqual(urls, ["https://n2.kemono.cr/data/aa/bb/x.png?f=x",
                                "https://n1.kemono.cr/data/aa/bb/x.png?f=x"])

    def test_plain_download(self):
        task_id = self.add("ok.bin")
        self.engine.start()
        self.wait(task_id, {DONE})
        self.assertEqual(self.read(task_id), PAYLOAD)
        self.assertFalse(os.path.exists(self.store.get(task_id).path + ".part"))

    def test_resume_after_dropped_connection(self):
        task_id = self.add("flaky.bin")
        self.engine.start()
        self.wait(task_id, {DONE})
        self.assertEqual(self.read(task_id), PAYLOAD)
        ranges = [r for _, p, r in Handler.log if p.endswith("flaky.bin")]
        self.assertIsNone(ranges[0])
        self.assertIsNotNone(ranges[1])  # resumed, not restarted
        resumed_at = int(ranges[1].split("=")[1].rstrip("-"))
        self.assertGreater(resumed_at, 0)

    def test_404_falls_back_to_mirror(self):
        task_id = self.add("gone.bin")
        self.engine.start()
        self.wait(task_id, {DONE})
        self.assertEqual(self.read(task_id), PAYLOAD)
        self.assertEqual([s for s, p, _ in Handler.log if p.endswith("gone.bin")], ["A", "B"])

    def test_404_everywhere_is_missing_not_retried(self):
        task_id = self.add("dead.bin")
        self.engine.start()
        task = self.wait(task_id, {MISSING, FAILED})
        self.assertEqual(task.status, MISSING)
        self.assertEqual(len([1 for _, p, _ in Handler.log if p.endswith("dead.bin")]), 2)

    def test_failed_download_leaves_no_empty_folder(self):
        task_id = self.add("dead.bin")
        self.engine.start()
        self.wait(task_id, {MISSING})
        self.assertFalse(os.path.exists(os.path.dirname(self.store.get(task_id).path)))

    def test_preview_only_post_gets_explained(self):
        ids, _ = self.store.add_tasks([{"name": "d.bin", "url": f"{self.base_a}/data/aa/bb/dead.bin",
                                        "path": os.path.join(self.tmp, "out", "d.bin"),
                                        "error_kind": "preview_only"}])
        self.engine.start()
        task = self.wait(ids[0], {MISSING})
        self.assertIn("网站没有保存", task.error)
        self.engine.queue(ids, [MISSING])  # retry keeps the reason
        self.assertEqual(self.store.get(ids[0]).error_kind, "preview_only")

    def test_server_error_fails_then_manual_retry(self):
        task_id = self.add("err500.bin")
        self.engine.start()
        task = self.wait(task_id, {FAILED, MISSING}, timeout=30)
        self.assertEqual(task.status, FAILED)
        self.assertIn("500", task.error)
        self.engine.queue([task_id], [FAILED])
        self.assertIn(self.store.get(task_id).status, {QUEUED, "downloading", FAILED})

    def test_existing_complete_file_is_verified_not_redownloaded(self):
        task_id = self.add("ok.bin")
        path = self.store.get(task_id).path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(PAYLOAD)
        self.engine.start()
        task = self.wait(task_id, {DONE})
        self.assertIn("校验完整", task.error)
        self.assertEqual(Handler.log[-1][2], f"bytes={len(PAYLOAD)}-")

    def test_existing_partial_file_is_completed(self):
        task_id = self.add("ok.bin")
        path = self.store.get(task_id).path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(PAYLOAD[:100_000])  # left over by the old CLI
        self.engine.start()
        self.wait(task_id, {DONE})
        self.assertEqual(self.read(task_id), PAYLOAD)
        self.assertEqual(Handler.log[-1][2], "bytes=100000-")

    def test_pause_keeps_part_and_resume_continues(self):
        task_id = self.add("slow.bin")
        self.engine.start()
        self.wait(task_id, {"downloading"})
        time.sleep(0.5)
        self.engine.pause([task_id])
        self.wait(task_id, {PAUSED})
        part = self.store.get(task_id).path + ".part"
        partial = os.path.getsize(part)
        self.assertGreater(partial, 0)
        self.assertLess(partial, len(SLOW))
        self.engine.queue([task_id], [PAUSED])
        self.wait(task_id, {DONE})
        self.assertEqual(self.read(task_id), SLOW)
        self.assertEqual(Handler.log[-1][2], f"bytes={partial}-")

    def test_unreachable_host_switches_server_without_waiting(self):
        import socket
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        dead_port = sock.getsockname()[1]
        sock.close()  # nothing listens here: connection refused
        dead = f"127.0.0.1:{dead_port}"
        self.config.file_mirrors = {dead: [f"http://{dead}", self.base_b]}
        ids, _ = self.store.add_tasks([{"name": "x.bin", "url": f"http://{dead}/data/aa/ok.bin",
                                        "path": os.path.join(self.tmp, "out", "x.bin")}])
        started = time.time()
        self.engine.start()
        self.wait(ids[0], {DONE})
        self.assertLess(time.time() - started, 5)  # no back-off on a dead host
        self.assertEqual(self.read(ids[0]), PAYLOAD)

    # ---- content hash (real site URLs are .../data/xx/yy/<sha256>.ext)
    def add_hashed(self, digest, name="h.bin"):
        ids, _ = self.store.add_tasks([{
            "name": name, "url": f"{self.base_a}/data/aa/bb/{digest}.bin",
            "path": os.path.join(self.tmp, "posts", "p", name)}])
        return ids[0]

    def write(self, task_id, data):
        path = self.store.get(task_id).path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)
        return path

    def test_existing_identical_file_needs_no_network(self):
        task_id = self.add_hashed(HASH)
        self.write(task_id, PAYLOAD)
        self.engine.start()
        task = self.wait(task_id, {DONE})
        self.assertIn("内容一致", task.error)
        self.assertEqual(Handler.log, [])

    def test_unfinished_file_resumes_and_leaves_no_copy(self):
        task_id = self.add_hashed(HASH)
        path = self.write(task_id, PAYLOAD[:100_000])
        self.engine.start()
        self.wait(task_id, {DONE})
        self.assertEqual(self.read(task_id), PAYLOAD)
        self.assertEqual(Handler.log[-1][2], "bytes=100000-")
        self.assertEqual(sorted(os.listdir(os.path.dirname(path))), ["h.bin"])

    def test_different_file_with_same_name_is_kept(self):
        task_id = self.add_hashed(HASH)
        path = self.write(task_id, b"my own file" * 50_000)  # bigger, unrelated
        self.engine.start()
        self.wait(task_id, {DONE})
        self.assertEqual(self.read(task_id), PAYLOAD)
        with open(os.path.join(os.path.dirname(path), "h (old).bin"), "rb") as fh:
            self.assertEqual(fh.read(), b"my own file" * 50_000)

    def test_download_not_matching_hash_is_rejected(self):
        task_id = self.add_hashed(hashlib.sha256(b"something else").hexdigest())
        self.engine.start()
        task = self.wait(task_id, {FAILED, DONE, MISSING}, timeout=30)
        self.assertEqual(task.status, FAILED)
        self.assertIn("校验", task.error)
        self.assertFalse(os.path.exists(task.path))

    def test_preview_download_writes_note_and_skips_hash_check(self):
        url = f"{self.base_a}/thumbnail/data/aa/bb/{hashlib.sha256(b'orig').hexdigest()}.bin"
        ids, _ = self.store.add_tasks([{"name": "p.bin", "url": url, "post_title": "T",
                                        "path": os.path.join(self.tmp, "posts", "p", "p.bin")}])
        self.engine.start()
        task = self.wait(ids[0], {DONE, FAILED, MISSING})
        self.assertEqual(task.status, DONE)
        self.assertIn("预览", task.error)
        folder = os.path.dirname(task.path)
        self.assertTrue(os.path.exists(os.path.join(folder, local_index.PREVIEW_NOTE)))
        self.assertEqual(local_index.index_for_file(task.path).previews_in(folder), [task.path])
        self.assertEqual(len(Handler.log), 1)  # previews have no mirrors

    def test_store_dedupes_by_path(self):
        self.add("ok.bin")
        ids, existing = self.store.add_tasks([{"name": "ok.bin", "url": "x",
                                               "path": os.path.join(self.tmp, "out", "ok.bin")}])
        self.assertEqual(ids, [])
        self.assertEqual(len(existing), 1)


if __name__ == "__main__":
    unittest.main()
