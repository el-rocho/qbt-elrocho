"""Contrato HTTP y cookies reales durante el índice paralelo, solo DEMO local."""

import json
import threading
import time
from http.server import ThreadingHTTPServer
from urllib.parse import urlencode

from qbt.directory_index import build_directory_index
from qbt.qbittorrent import QBittorrentAuthError, QBittorrentClient
from tests.test_auth_client import SID_COOKIE, _Handler, _ServerTestCase


class _ThreadedServer(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.routes = {}
        self.requests = []


class ParallelDirectoryHTTPTests(_ServerTestCase):
    server: _ThreadedServer

    def setUp(self):
        self.server = _ThreadedServer()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"
        self.origin = self.base_url

    @staticmethod
    def directory_route(path):
        return "/api/v2/app/getDirectoryContent?" + urlencode({"dirPath": path, "withMetadata": "true"})

    def test_session_clear_waits_for_an_inflight_cookie_operation(self):
        from concurrent.futures import ThreadPoolExecutor
        from unittest import mock

        self.route("GET", "/api/v2/app/version", body="v5.3.0")
        client = QBittorrentClient(self.base_url)
        entered = threading.Event()
        release = threading.Event()
        clearing = threading.Event()
        cleared = threading.Event()
        add_cookie = client._cookies.add_cookie_header

        def hold(request):
            entered.set()
            if not release.wait(3):
                raise AssertionError("No se liberó la lectura de cookies")
            return add_cookie(request)

        def clear():
            clearing.set()
            client.clear_session()
            cleared.set()

        with mock.patch.object(client._cookies, "add_cookie_header", side_effect=hold):
            with ThreadPoolExecutor(max_workers=2) as pool:
                reading = pool.submit(client.version)
                try:
                    self.assertTrue(entered.wait(2))
                    clearing_task = pool.submit(clear)
                    self.assertTrue(clearing.wait(2))
                    self.assertFalse(cleared.wait(.02), "Se borraron las cookies durante su lectura")
                finally:
                    release.set()
                self.assertEqual(reading.result(timeout=3), "v5.3.0")
                clearing_task.result(timeout=3)
        self.assertTrue(cleared.is_set())

    def test_authenticated_parallel_reads_all_keep_the_session_cookie(self):
        self.add_login_route()
        tree = {"/r": [{"name": str(i), "type": "dir"} for i in range(32)]}
        tree.update({f"/r/{i}": [{"name": "demo.bin", "type": "file", "size": i}] for i in range(32)})
        for path, entries in tree.items():
            self.protect(self.directory_route(path), body=json.dumps(entries).encode())
        client = QBittorrentClient(self.base_url)
        client.login("DEMO", "DEMO")
        index = build_directory_index(client, ["/r"], max_workers=8)
        self.assertTrue(index.complete)
        self.assertEqual(index.directories_read, len(tree))
        self.assertTrue(client.authenticated)
        self.assertEqual(index.entries["/r/31"][0]["size"], 31)
        requests = [r for r in self.server.requests if r["method"] == "GET"]
        self.assertCountEqual([r["path"] for r in requests], [self.directory_route(path) for path in tree])
        self.assertTrue(all(r["cookie"] == SID_COOKIE for r in requests))
        self.assertEqual([r["path"] for r in self.server.requests if r["method"] == "POST"],
                         ["/api/v2/auth/login"])

    def test_late_http_set_cookie_cannot_restore_an_expired_session(self):
        self.add_login_route()
        self.route("GET", "/api/v2/app/version", body="v5.3.0")
        started = threading.Event()
        release = threading.Event()

        def late(record):
            started.set()
            if not release.wait(3):
                return 500, b"DEMO timeout", {}
            time.sleep(.02)
            return 200, b"[]", {"Set-Cookie": "QBT_SID_8080=DEMO-late; path=/"}

        def expired(record):
            if not started.wait(3):
                return 500, b"DEMO timeout", {}
            release.set()
            return 403, b"", {}

        self.server.routes["GET", self.directory_route("/slow")] = late
        self.server.routes["GET", self.directory_route("/expired")] = expired
        client = QBittorrentClient(self.base_url)
        client.login("DEMO", "DEMO")
        with self.assertRaises(QBittorrentAuthError) as raised:
            build_directory_index(client, ["/slow", "/expired"], max_workers=2)
        self.assertEqual(raised.exception.status_code, 403)
        self.assertIn("/expired", str(raised.exception))
        self.assertFalse(client.authenticated)
        self.assertEqual(client.version(), "v5.3.0")
        self.assertIsNone(self.server.requests[-1]["cookie"])
