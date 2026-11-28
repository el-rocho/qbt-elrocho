import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlencode

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest

from qbt.directory_browser import (
    DirectoryBrowserDialog,
    _is_absolute,
    _join_path,
    _normalize_typed_path,
    _parent_path,
)
from qbt.qbittorrent import QBittorrentClient


def wait_until(predicate, timeout=4.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        QTest.qWait(10)
    return predicate()


class PathHelpersTests(unittest.TestCase):
    def test_normalize_drive_letter_to_root(self):
        self.assertEqual(_normalize_typed_path("D:"), "D:\\")
        self.assertEqual(_normalize_typed_path("D:\\"), "D:\\")
        self.assertEqual(_normalize_typed_path(" /home "), "/home")

    def test_is_absolute(self):
        self.assertTrue(_is_absolute("/home"))
        self.assertTrue(_is_absolute("C:\\Users"))
        self.assertTrue(_is_absolute("C:/Users"))
        self.assertFalse(_is_absolute("relativa"))
        self.assertFalse(_is_absolute("C:"))
        self.assertFalse(_is_absolute(""))

    def test_join_posix(self):
        self.assertEqual(_join_path("/", "home"), "/home")
        self.assertEqual(_join_path("/home", "ana"), "/home/ana")

    def test_join_windows(self):
        self.assertEqual(_join_path("C:\\", "Users"), "C:\\Users")
        self.assertEqual(_join_path("C:\\Users", "Ana"), "C:\\Users\\Ana")

    def test_parent_posix(self):
        self.assertEqual(_parent_path("/home/ana"), "/home")
        self.assertEqual(_parent_path("/home"), "/")
        self.assertEqual(_parent_path("/"), "/")

    def test_parent_windows(self):
        self.assertEqual(_parent_path("C:\\Users\\Ana"), "C:\\Users")
        self.assertEqual(_parent_path("C:\\Users"), "C:\\")
        self.assertEqual(_parent_path("C:\\"), "C:\\")


class _Handler(BaseHTTPRequestHandler):
    """Servidor estricto: solo responde rutas exactas registradas por la prueba."""

    def do_GET(self):
        self.server.requests.append(self.path)
        route = self.server.routes.get(self.path)
        if route is None:
            self.send_response(404)
            self.end_headers()
            return
        status, body, delay = route
        if delay:
            threading.Event().wait(delay)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class BrowserDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.server.routes = {}
        self.server.requests = []
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"
        self.dialogs = []

    def tearDown(self):
        for dialog in self.dialogs:
            dialog.deleteLater()
        QApplication.processEvents()
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def route(self, path, body, status=200, delay=0.0):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.server.routes[path] = (status, body, delay)

    def dir_route(self, path):
        return "/api/v2/app/getDirectoryContent?" + urlencode(
            {"dirPath": path, "withMetadata": "true", "mode": "dirs"}
        )

    def browser(self, initial_path=""):
        dialog = DirectoryBrowserDialog(
            QBittorrentClient(self.base_url), initial_path=initial_path
        )
        self.dialogs.append(dialog)
        return dialog

    def test_lists_root_and_selects_navigated_directory(self):
        self.route(
            self.dir_route("/"),
            json.dumps([{"name": "home", "type": "dir"}, {"name": "mnt", "type": "dir"}]),
        )
        self.route(self.dir_route("/mnt"), json.dumps([{"name": "descargas", "type": "dir"}]))
        dialog = self.browser()
        self.assertTrue(wait_until(lambda: not dialog._busy))
        self.assertEqual(
            [dialog.list_widget.item(i).text() for i in range(dialog.list_widget.count())],
            ["home", "mnt"],
        )
        self.assertEqual(dialog._current_path, "/")
        dialog._navigate("/mnt")
        self.assertTrue(wait_until(lambda: not dialog._busy))
        self.assertEqual(
            [dialog.list_widget.item(i).text() for i in range(dialog.list_widget.count())],
            ["descargas"],
        )
        self.assertEqual(dialog._current_path, "/mnt")
        dialog._accept()
        self.assertEqual(dialog.selected_path(), "/mnt")

    def test_empty_directory_reports_empty_or_no_permission(self):
        self.route(self.dir_route("/"), json.dumps([]))
        dialog = self.browser()
        self.assertTrue(wait_until(lambda: not dialog._busy))
        self.assertEqual(dialog.list_widget.count(), 0)
        self.assertIn("vacía", dialog.status_label.text())
        self.assertIn("permiso", dialog.status_label.text())

    def test_nonexistent_directory_reports_not_found(self):
        self.route(self.dir_route("/"), json.dumps([{"name": "home", "type": "dir"}]))
        self.route(self.dir_route("/nope"), b"", status=404)
        dialog = self.browser()
        self.assertTrue(wait_until(lambda: not dialog._busy))
        dialog._navigate("/nope")
        self.assertTrue(wait_until(lambda: not dialog._busy))
        self.assertIn("no existe", dialog.status_label.text())

    def test_up_button_navigates_to_parent(self):
        self.route(
            self.dir_route("/mnt/descargas"), json.dumps([{"name": "pelis", "type": "dir"}])
        )
        self.route(self.dir_route("/mnt"), json.dumps([{"name": "descargas", "type": "dir"}]))
        dialog = self.browser(initial_path="/mnt/descargas")
        self.assertTrue(wait_until(lambda: not dialog._busy))
        self.assertEqual(dialog._current_path, "/mnt/descargas")
        dialog._go_up()
        self.assertTrue(wait_until(lambda: not dialog._busy))
        self.assertEqual(dialog._current_path, "/mnt")


if __name__ == "__main__":
    unittest.main()
