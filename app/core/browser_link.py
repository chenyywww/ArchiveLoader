"""
Receives pages from the user's own browser extension (Catchlight).

A small server on 127.0.0.1, reachable from this computer only. The extension
sends the address of the page the user clicked on and, for Pixiv, the login
session of that browser.

* Only browser extensions are answered (Origin header); web pages are not.
* The first time, the user allows the connection in the ArchiveLoader window.
  Both sides then share a random key. /hello proves to the extension that it
  talks to this program before it sends a session.
"""
import hashlib
import hmac
import json
import re
import secrets
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Optional, Tuple

PORT = 8767
MAX_BODY = 64 * 1024
_EXTENSION = re.compile(r"(?:chrome|moz)-extension://[\w-]+")

Answer = Tuple[int, Dict[str, Any]]


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False  # no second program on the same port

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, client_address) -> None:
        pass  # a browser that closes the connection is nothing to report


class BrowserLink:
    """`open_page(url, session)` returns an error text or "". `ask_user()`
    blocks until the user allows (True) or refuses the connection."""

    def __init__(self, open_page: Callable[[str, str], str], ask_user: Callable[[], bool],
                 load_key: Callable[[], str], save_key: Callable[[str], None], port: int = PORT):
        self._open_page = open_page
        self._ask_user = ask_user
        self._save_key = save_key
        self._key = load_key()
        self._lock = threading.Lock()
        self._pairing: Optional[Dict[str, str]] = None
        self._server = _Server(("127.0.0.1", port), self._handler())
        self.port = self._server.server_port
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @property
    def paired(self) -> bool:
        return bool(self._key)

    def forget(self) -> None:
        with self._lock:
            self._key = ""
        self._save_key("")

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    # -------------------------------------------------------- requests
    def answer(self, path: str, origin: str, data: Dict[str, Any]) -> Answer:
        if path == "/hello":
            nonce = str(data.get("nonce", ""))
            proof = hmac.new(self._key.encode(), nonce.encode(), hashlib.sha256).hexdigest() \
                if self._key and len(nonce) >= 16 else ""
            return 200, {"app": "ArchiveLoader", "proof": proof}
        if path == "/pair":
            return self._pair(origin)
        if path == "/pair/result":
            return self._pair_result(origin, str(data.get("id", "")))
        if path == "/open":
            if not self._key or not hmac.compare_digest(str(data.get("key", "")).encode(),
                                                        self._key.encode()):
                return 403, {"error": "还没有配对"}
            error = self._open_page(str(data.get("url", "")), str(data.get("session", "")))
            return (400, {"error": error}) if error else (200, {"ok": True})
        return 404, {"error": "未知的请求"}

    def _pair(self, origin: str) -> Answer:
        with self._lock:
            if self._pairing and self._pairing["state"] == "waiting":
                if self._pairing["origin"] == origin:
                    return 200, {"id": self._pairing["id"]}
                return 409, {"error": "正在等待确认另一个连接"}
            pairing = self._pairing = {"id": secrets.token_hex(16), "origin": origin,
                                       "state": "waiting"}
        threading.Thread(target=self._ask, args=(pairing,), daemon=True).start()
        return 200, {"id": pairing["id"]}

    def _ask(self, pairing: Dict[str, str]) -> None:
        allowed = self._ask_user()
        if allowed:
            key = secrets.token_hex(32)
            self._save_key(key)
            with self._lock:
                self._key = key
        with self._lock:
            pairing["state"] = "allowed" if allowed else "refused"

    def _pair_result(self, origin: str, pairing_id: str) -> Answer:
        with self._lock:
            pairing = self._pairing
            if not pairing or pairing["origin"] != origin or \
                    not hmac.compare_digest(pairing["id"].encode(), pairing_id.encode()):
                return 404, {"error": "没有这个配对请求"}
            if pairing["state"] == "waiting":
                return 200, {"state": "waiting"}
            self._pairing = None  # the key is handed out once
            if pairing["state"] == "allowed":
                return 200, {"state": "allowed", "key": self._key}
            return 200, {"state": "refused"}

    def _handler(link):  # noqa: N805
        class Handler(BaseHTTPRequestHandler):
            timeout = 10

            def log_message(self, *args) -> None:
                pass

            def do_POST(self) -> None:
                origin = self.headers.get("Origin", "")
                length = self.headers.get("Content-Length", "")
                # The Host check stops a web address that was pointed at 127.0.0.1.
                if self.headers.get("Host") != f"127.0.0.1:{link.port}" \
                        or not _EXTENSION.fullmatch(origin):
                    return self._send(403, {"error": "只接受浏览器插件的请求"})
                if not length.isdigit() or int(length) > MAX_BODY:
                    return self._send(400, {"error": "请求无效"})
                try:
                    data = json.loads(self.rfile.read(int(length)))
                    if not isinstance(data, dict):
                        raise ValueError
                except ValueError:
                    return self._send(400, {"error": "请求无效"})
                self._send(*link.answer(self.path, origin, data))

            def _send(self, status: int, data: Dict[str, Any]) -> None:
                body = json.dumps(data, ensure_ascii=False).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        return Handler
