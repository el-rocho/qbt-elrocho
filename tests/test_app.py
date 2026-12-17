import ctypes
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlencode, urlsplit

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QRect, QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QComboBox, QHeaderView, QLabel, QMessageBox, QWidget,
)

from qbt import __version__
from qbt import app as app_module
from qbt.app import (
    APPLICATION,
    APP_ICON_PATH,
    COLUMN_WIDTHS_GROUP,
    DEFAULT_COLUMN_WIDTHS,
    IDLE_DIRECTORY_TEXT,
    IDLE_TORRENTS_TEXT,
    LOCAL_LAYOUT_KEY,
    ORGANIZATION,
    ErrorDetailsDialog,
    MainWindow,
    _load_app_icon,
)
from qbt.catalog import CatalogError
from qbt.config import AppConfig, DirectoryConfig, save as save_config
from qbt.directory_index import DirectoryIndex, IndexLimits
from qbt.qbittorrent import (
    QBittorrentAuthError, QBittorrentError, ServerCapabilities,
)
from qbt.torrent import read_torrent

# Fixtures explícitos: la aplicación ya no siembra rutas ni servidores.
DEFAULT_URL = "http://localhost:8080"
DEFAULT_PATHS = ("/library/movies", "/library/series", "/library/books")

def seed_config(path, url=DEFAULT_URL):
    save_config(AppConfig(base_url=url, directories=tuple(
        DirectoryConfig(path, kind, url) for path, kind in
        zip(DEFAULT_PATHS, ("Película", "Serie", "Libro"))
    ), connection_mode="local", setup_completed=True), path)


def make_torrent(path: Path, name: str = "DEMO Serie", byte: bytes = b"a") -> bytes:
    encoded = name.encode("utf-8")
    info = (b"d6:lengthi1e4:name" + str(len(encoded)).encode() + b":" + encoded
            + b"12:piece lengthi16384e6:pieces20:" + byte * 20 + b"e")
    content = b"d4:info" + info + b"e"
    path.write_bytes(content)
    return content


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _Handler(BaseHTTPRequestHandler):
    """Servidor estricto: solo rutas exactas; nada de éxito por defecto."""

    def do_GET(self):
        with self.server.lock:
            self.server.requests.append(
                {"method": self.command, "path": self.path, "authorization": self.headers.get("Authorization")}
            )
        route = self.server.routes.get(self.path)
        if route is None and self.path.startswith(
            "/api/v2/torrents/info?includeFiles=false&hashes="
        ):
            # Comprobación previa y verificación posterior del envío: sin una
            # ruta explícita, la consulta filtrada por identidad no encuentra
            # coincidencia (el torrent no está en la lista guionada).
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"[]")
            return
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

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        with self.server.lock:
            self.server.requests.append({
                "method": self.command, "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "cookie": self.headers.get("Cookie"),
                "content_type": self.headers.get("Content-Type"),
                "body": body,
            })
        route = self.server.routes.get(self.path)
        if route is None:
            self.send_response(404)
            self.end_headers()
            return
        status, response_body, delay = route
        if delay:
            threading.Event().wait(delay)
        self.send_response(status)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(response_body)

    def log_message(self, *_args):
        pass


def wait_until(predicate, timeout=4.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        QTest.qWait(10)
    return predicate()


def settings_user_dir() -> str:
    """Directorio que QSettings usa ahora para IniFormat/UserScope."""
    probe = QSettings(
        QSettings.Format.IniFormat, QSettings.Scope.UserScope, ORGANIZATION, APPLICATION
    )
    probe.setFallbacksEnabled(False)
    return os.path.dirname(str(probe.fileName()))


def isolate_settings(testcase, root: str) -> None:
    """Redirige IniFormat/UserScope a ``root`` y restaura al terminar la prueba.

    Ninguna prueba lee ni escribe las preferencias reales del usuario.
    """
    previous = settings_user_dir()
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, root)
    testcase.addCleanup(
        QSettings.setPath, QSettings.Format.IniFormat, QSettings.Scope.UserScope, previous
    )


def settings_file(root: str) -> str:
    return os.path.join(root, ORGANIZATION, f"{APPLICATION}.ini")


def config_file(root: str) -> str:
    return os.path.join(root, ORGANIZATION, f"{APPLICATION}.json")


def read_text(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def window_tables(window: MainWindow) -> dict[str, object]:
    # Las pruebas de geometría necesitan una tabla de directorio explícita.
    if not window.directory_tables:
        from dataclasses import replace
        server = window._current_server()
        window._app_config = replace(
            window._app_config, directories=(DirectoryConfig("/library", "Otros", server),)
        )
        window._rebuild_directory_tabs()
        window._restore_column_widths()
    return {
        "local": window.local_table,
        "torrents": window.torrents_table,
        "directory": next(iter(window.directory_tables.values()), None),
    }


def apply_widths(window: MainWindow, widths: dict[str, list[int]]) -> None:
    tables = window_tables(window)
    for name, values in widths.items():
        for column, value in enumerate(values):
            tables[name].setColumnWidth(column, value)


def header_widths(window: MainWindow) -> dict[str, list[int]]:
    return {
        name: [
            table.horizontalHeader().sectionSize(column)
            for column in range(table.columnCount())
        ]
        for name, table in window_tables(window).items()
    }


class _MemorySettings:
    """Preferencias en memoria: separa el cierre de la latencia real de disco."""

    def __init__(self):
        self.values = {}

    def value(self, key, default=None):
        return self.values.get(key, default)

    def setValue(self, key, value):
        self.values[key] = value

    def sync(self):
        pass

    def status(self):
        return QSettings.Status.NoError


class _BrokenSettings:
    """Sustituto de QSettings que falla al escribir (disco lleno, permisos...)."""

    def value(self, _key, default=None):
        return default

    def setValue(self, _key, _value):
        raise RuntimeError("no se pudo escribir")

    def sync(self):
        pass

    def status(self):
        return QSettings.Status.NoError


_WRITE_WIDTHS_SCRIPT = textwrap.dedent(
    """
    import json, os, sys
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication
    from qbt.app import MainWindow

    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, os.environ["XDG_CONFIG_HOME"])
    widths = json.loads(sys.argv[1])
    app = QApplication([])
    window = MainWindow()
    tables = {"local": window.local_table, "torrents": window.torrents_table,
              "directory": next(iter(window.directory_tables.values()))}
    for name, values in widths.items():
        for column, value in enumerate(values):
            tables[name].setColumnWidth(column, value)
    window.show()
    app.processEvents()
    window.close()
    app.processEvents()
    print(json.dumps({"closed": not window.isVisible()}))
    """
)

_READ_WIDTHS_SCRIPT = textwrap.dedent(
    """
    import json, os
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication
    from qbt.app import MainWindow

    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, os.environ["XDG_CONFIG_HOME"])
    app = QApplication([])
    window = MainWindow()
    tables = {"local": window.local_table, "torrents": window.torrents_table,
              "directory": next(iter(window.directory_tables.values()))}
    print(json.dumps({name: [t.horizontalHeader().sectionSize(i)
                             for i in range(t.columnCount())]
                      for name, t in tables.items()}))
    window.close()
    """
)


class _FakeNativeFunction:
    """Sustituto de una función de DLL: registra la llamada y devuelve resultado."""

    def __init__(self, name, result, calls):
        self.name = name
        self.result = result
        self.calls = calls
        self.argtypes = None
        self.restype = None

    def __call__(self, *args):
        self.calls.append((self.name, args))
        return self.result


class _FakeWindowsDll:
    """DLL falsa; cualquier función no declarada se considera un fallo."""

    def __init__(self, **results):
        self.calls = []
        for name, result in results.items():
            object.__setattr__(self, name, _FakeNativeFunction(name, result, self.calls))

    def called(self, name):
        return [args for called, args in self.calls if called == name]

    def names(self):
        return [name for name, _ in self.calls]

    def __getattr__(self, name):
        raise AssertionError(f"llamada nativa inesperada: {name}")


class WindowsCaptionTests(unittest.TestCase):
    """Contrato Win32 para ocultar el icono del marco sin perder el de la tarea."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = QWidget()
        self.window.setWindowIcon(_load_app_icon())
        self.addCleanup(self.window.deleteLater)
        self.handle = int(self.window.winId())
        self.icon_key = self.window.windowIcon().cacheKey()

    def _run(self, uxtheme, user32):
        def fake_win_dll(name, use_last_error=False):
            return {"uxtheme": uxtheme, "user32": user32}[name]

        with mock.patch.object(app_module, "_windows_caption_supported",
                               return_value=True), \
                mock.patch.object(ctypes, "WinDLL", fake_win_dll, create=True):
            return app_module._hide_windows_caption_icon(self.window)

    def test_wta_options_is_two_dwords(self):
        self.assertEqual(ctypes.sizeof(app_module._WtaOptions), 8)

    def test_theme_attribute_removes_only_the_caption_icon(self):
        options_size = ctypes.sizeof(app_module._WtaOptions)
        uxtheme = _FakeWindowsDll(SetWindowThemeAttribute=0)
        user32 = _FakeWindowsDll(SetWindowTextW=1)

        self.assertTrue(self._run(uxtheme, user32))

        calls = uxtheme.called("SetWindowThemeAttribute")
        self.assertEqual(len(calls), 1)
        handle, attribute, pointer, size = calls[0]
        self.assertEqual(handle, self.handle)
        self.assertEqual(attribute, app_module.WTA_NONCLIENT)
        self.assertEqual(size, options_size)
        options = ctypes.cast(pointer,
                              ctypes.POINTER(app_module._WtaOptions)).contents
        self.assertEqual(options.dwFlags, app_module.WTNCA_NODRAWICON)
        self.assertEqual(options.dwMask, app_module.WTNCA_NODRAWICON)
        # No hay que tocar el marco ni los iconos: WTNCA_NODRAWICON basta.
        self.assertEqual(user32.names(), ["SetWindowTextW"])
        self.assertEqual(user32.called("SetWindowTextW"), [(self.handle, "")])
        self.assertFalse(self.window.windowIcon().isNull())
        self.assertEqual(self.window.windowIcon().cacheKey(), self.icon_key)

    def test_fallback_uses_modal_frame_without_touching_window_icons(self):
        uxtheme = _FakeWindowsDll(SetWindowThemeAttribute=-2147024809)
        user32 = _FakeWindowsDll(GetWindowLongW=0x00000100,
                                 SetWindowLongW=0x00000100,
                                 SetWindowPos=1,
                                 SetWindowTextW=1)

        self.assertTrue(self._run(uxtheme, user32))

        self.assertEqual(user32.called("SetWindowLongW"),
                         [(self.handle, app_module.GWL_EXSTYLE,
                           0x00000100 | app_module.WS_EX_DLGMODALFRAME)])
        self.assertEqual(user32.called("SetWindowPos"),
                         [(self.handle, None, 0, 0, 0, 0,
                           app_module.CAPTION_FRAME_FLAGS)])
        self.assertEqual(user32.called("SetWindowTextW"), [(self.handle, "")])
        self.assertEqual(self.window.windowIcon().cacheKey(), self.icon_key)

    def test_never_sends_wm_seticon(self):
        # WM_SETICON alteraría ICON_BIG, que alimenta la barra de tareas y
        # Alt+Tab. La implementación no debe usar SendMessage ni SetClassLong.
        for results in (0, -2147024809):
            uxtheme = _FakeWindowsDll(SetWindowThemeAttribute=results)
            user32 = _FakeWindowsDll(GetWindowLongW=0, SetWindowLongW=0,
                                     SetWindowPos=1, SetWindowTextW=1)
            with self.subTest(result=results):
                self._run(uxtheme, user32)
                used = set(uxtheme.names()) | set(user32.names())
                self.assertFalse(
                    used & {"SendMessageW", "SendMessageA",
                            "SetClassLongW", "SetClassLongPtrW"},
                    f"toca los iconos de la ventana: {used}")

    def test_missing_windows_libraries_is_not_fatal(self):
        with mock.patch.object(app_module, "_windows_caption_supported",
                               return_value=True), \
                mock.patch.object(ctypes, "WinDLL", side_effect=OSError,
                                  create=True):
            self.assertFalse(app_module._hide_windows_caption_icon(self.window))
        self.assertEqual(self.window.windowIcon().cacheKey(), self.icon_key)

    def test_cleanup_is_skipped_without_the_windows_backend(self):
        def unexpected(name, use_last_error=False):
            raise AssertionError(f"no debe cargar {name}")

        with mock.patch.object(app_module, "_windows_caption_supported",
                               return_value=False), \
                mock.patch.object(ctypes, "WinDLL", unexpected, create=True):
            self.assertFalse(app_module._hide_windows_caption_icon(self.window))


class MainWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.server.routes = {}
        cls.server.requests = []
        cls.server.lock = threading.Lock()
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join()
        cls.server.server_close()

    def setUp(self):
        with self.server.lock:
            self.server.routes = {}
            self.server.requests = []
        # Los diálogos modales se simulan: evitan bloquear las pruebas offscreen.
        self._warning_patch = mock.patch("qbt.app.QMessageBox.warning")
        self._info_patch = mock.patch("qbt.app.QMessageBox.information")
        # La ventana de detalle es modal; en pruebas se simula su exec para no
        # bloquear el bucle de eventos, pero se conserva el contenido mostrado.
        self._error_dialog_patch = mock.patch("qbt.app.ErrorDetailsDialog.exec")
        self.warning_mock = self._warning_patch.start()
        self.info_mock = self._info_patch.start()
        self.error_dialog_mock = self._error_dialog_patch.start()
        self.addCleanup(self._warning_patch.stop)
        self.addCleanup(self._info_patch.stop)
        self.addCleanup(self._error_dialog_patch.stop)
        # Preferencias aisladas: nunca se toca ~/.config/el-rocho real.
        self.prefs = tempfile.TemporaryDirectory()
        self.addCleanup(self.prefs.cleanup)
        isolate_settings(self, self.prefs.name)
        seed_config(config_file(self.prefs.name), self.base_url)
        self.window = MainWindow()
        self.window.url_edit.setText(self.base_url)
        self.window.show()

    def tearDown(self):
        # El cierre es diferido: no se destruye la ventana con un hilo vivo
        # (el destructor de QThreadPool bloquearía la interfaz).
        if self.window.busy:
            self.window.cancel_query()
            wait_until(lambda: not self.window.busy, timeout=3.0)
        self.window.close()
        if self.window.isVisible():
            wait_until(lambda: not self.window.isVisible(), timeout=3.0)
        self.window.deleteLater()
        QApplication.processEvents()

    def route(self, path, body, status=200, delay=0.0):
        if isinstance(body, str):
            body = body.encode("utf-8")
        with self.server.lock:
            self.server.routes[path] = (status, body, delay)

    def requests(self):
        with self.server.lock:
            return list(self.server.requests)

    def dir_route(self, path):
        return "/api/v2/app/getDirectoryContent?" + urlencode(
            {"dirPath": path, "withMetadata": "true"}
        )

    def set_directories(self, directories):
        from dataclasses import replace
        server = self.window._app_config.base_url
        self.window._app_config = replace(
            self.window._app_config,
            directories=tuple(DirectoryConfig(d.path, d.kind, server) for d in directories),
        )
        self.window._rebuild_directory_tabs()
        self.window._restore_column_widths()

    TORRENTS_PATH = "/api/v2/torrents/info?includeFiles=false"
    MANIFEST_PATH = "/api/v2/torrents/info?includeFiles=true"
    TORRENTS_BODY = json.dumps([
        {"hash": "a" * 40, "name": "Pelicula A", "state": "downloading", "progress": 0.5,
         "save_path": "/mnt/descargas/peliculas"},
        {"hash": "b" * 40, "name": "Serie B", "state": "pausedUP", "progress": 1.0,
         "save_path": "/mnt/descargas/series"},
    ])

    # Anchos distintos de los de fábrica para cada columna de cada tabla.
    CUSTOM_WIDTHS = {
        "local": [171, 92, 233, 61, 118, 241, 72, 221, 133, 87],
        "torrents": [251, 133, 87, 209],
        "directory": [311, 99, 123],
    }

    def test_both_tables_grow_when_window_height_increases(self):
        self.window.resize(1500, 900)
        QApplication.processEvents()
        local_height = self.window.local_table.height()
        remote_height = self.window.torrents_table.height()
        self.window.resize(1500, 1300)
        QApplication.processEvents()
        self.assertGreater(self.window.local_table.height(), local_height)
        self.assertGreater(self.window.torrents_table.height(), remote_height)
        self.assertEqual(self.window.remote_group.title(), "Servidor qBitTorrent")

    def test_local_review_exposes_destination_inclusion_and_warnings(self):
        headers = [self.window.local_table.horizontalHeaderItem(i).text()
                   for i in range(self.window.local_table.columnCount())]
        self.assertEqual(headers, ["Archivo", "Tipo", "Título", "Temporada", "Confianza",
                                   "Destino", "Estado", "Incluir", "Avisos", "Nº"])
        self.assertNotEqual(self.window.local_table.editTriggers(), QAbstractItemView.NoEditTriggers)
        self.assertEqual(self.window.torrents_table.editTriggers(), QAbstractItemView.NoEditTriggers)
        self.assertEqual(next(iter(self.window.directory_tables.values())).editTriggers(),
                         QAbstractItemView.NoEditTriggers)

    def test_previous_five_local_column_widths_are_preserved_when_adding_review_columns(self):
        settings = _MemorySettings()
        legacy = [301, 121, 281, 101, 102]
        settings.setValue(f"{COLUMN_WIDTHS_GROUP}/local", legacy)
        window = MainWindow(settings=settings)
        try:
            self.assertEqual(len(DEFAULT_COLUMN_WIDTHS["local"]), 10)
            self.assertEqual(header_widths(window)["local"],
                             legacy + list(DEFAULT_COLUMN_WIDTHS["local"][5:]))
        finally:
            window.close()
            window.deleteLater()

    def test_previous_eight_local_column_widths_are_preserved_when_adding_status_column(self):
        settings = _MemorySettings()
        legacy = [301, 121, 281, 101, 102, 271, 71, 291]
        settings.setValue(f"{COLUMN_WIDTHS_GROUP}/local", legacy)
        window = MainWindow(settings=settings)
        try:
            self.assertEqual(len(DEFAULT_COLUMN_WIDTHS["local"]), 10)
            self.assertEqual(
                header_widths(window)["local"],
                legacy[:6] + [DEFAULT_COLUMN_WIDTHS["local"][6]] + legacy[6:8]
                + [DEFAULT_COLUMN_WIDTHS["local"][9]],
            )
        finally:
            window.close()
            window.deleteLater()

    def test_previous_nine_local_column_widths_move_status_before_include(self):
        # Orden anterior: … Destino, Incluir, Avisos, Estado.
        settings = _MemorySettings()
        legacy = [301, 121, 281, 101, 102, 271, 71, 291, 133]
        settings.setValue(f"{COLUMN_WIDTHS_GROUP}/local", legacy)
        window = MainWindow(settings=settings)
        try:
            self.assertEqual(header_widths(window)["local"],
                             [301, 121, 281, 101, 102, 271, 133, 71, 291, 70])
        finally:
            window.close()
            window.deleteLater()

    def test_nine_current_widths_survive_new_order_column(self):
        settings = _MemorySettings()
        legacy = [301, 121, 281, 101, 102, 271, 133, 71, 291]
        settings.setValue(f"{COLUMN_WIDTHS_GROUP}/local", legacy)
        settings.setValue(LOCAL_LAYOUT_KEY, 2)
        window = MainWindow(settings=settings)
        try:
            self.assertEqual(header_widths(window)["local"], legacy + [70])
        finally:
            window.close()
            window.deleteLater()

    def test_extra_local_column_widths_are_discarded(self):
        # Una lista más larga que las columnas actuales no es una versión
        # anterior: no se recorta ni se mezcla con los anchos de fábrica.
        settings = _MemorySettings()
        settings.setValue(f"{COLUMN_WIDTHS_GROUP}/local",
                          [111, 112, 113, 114, 115, 116, 117, 118, 119, 120, 121])
        window = MainWindow(settings=settings)
        try:
            self.assertEqual(header_widths(window)["local"],
                             list(DEFAULT_COLUMN_WIDTHS["local"]))
        finally:
            window.close()
            window.deleteLater()

    def test_active_tab_has_theme_aware_highlight(self):
        style = self.window.remote_tabs.styleSheet()
        self.assertIn("QTabBar::tab:selected", style)
        self.assertIn("background: palette(highlight)", style)
        self.assertIn("color: palette(highlighted-text)", style)
        self.assertIn("font-weight: bold", style)
        self.window.remote_tabs.setCurrentIndex(1)
        QApplication.processEvents()
        self.assertEqual(self.window.remote_tabs.currentIndex(), 1)

    def test_remote_tabs_have_visual_separation_without_restyling_local_area(self):
        QApplication.processEvents()
        tabs = self.window.remote_tabs
        gap = tabs.geometry().top() - self.window.connection_label.geometry().bottom()
        self.assertGreaterEqual(gap, 16)
        self.assertGreater(tabs.tabBar().font().pointSizeF(), self.window.font().pointSizeF())
        self.assertIn("border: 1px solid palette(mid)", tabs.styleSheet())
        self.assertEqual(self.window.local_group.styleSheet(), "")
        self.assertEqual(self.window.local_table.font().pointSizeF(), self.window.font().pointSizeF())

    def test_all_tables_enable_sorting_from_their_headers(self):
        tables = (
            self.window.local_table,
            self.window.torrents_table,
            next(iter(self.window.directory_tables.values())),
        )

        for table in tables:
            with self.subTest(table=table):
                self.assertTrue(table.isSortingEnabled())
                self.assertTrue(table.horizontalHeader().sectionsClickable())

    def test_all_tables_allow_manual_column_widths(self):
        for tab, table in ((0, self.window.local_table),
                           (0, self.window.torrents_table),
                           (1, next(iter(self.window.directory_tables.values())))):
            with self.subTest(table=table):
                self.window.remote_tabs.setCurrentIndex(tab)
                QApplication.processEvents()
                header = table.horizontalHeader()
                for column in range(table.columnCount()):
                    self.assertEqual(header.sectionResizeMode(column), QHeaderView.Interactive)
                    header.resizeSection(column, 130 + column * 10)
                QApplication.processEvents()
                start = QPoint(header.sectionViewportPosition(0) + header.sectionSize(0) - 1,
                               header.height() // 2)
                QTest.mousePress(header.viewport(), Qt.LeftButton, pos=start)
                QTest.mouseMove(header.viewport(), start + QPoint(40, 0), delay=20)
                QTest.mouseRelease(header.viewport(), Qt.LeftButton, pos=start + QPoint(40, 0))
                QApplication.processEvents()
                self.assertEqual(header.sectionSize(0), 170)
                widths = [header.sectionSize(i) for i in range(table.columnCount())]
                self.window.resize(self.window.width() + 30, self.window.height())
                self.window._fill_torrents(json.loads(self.TORRENTS_BODY))
                self.window._fill_directory(
                    next(iter(self.window.directory_tables)), [{"name": "DEMO", "type": "dir"}]
                )
                QApplication.processEvents()
                self.assertEqual([header.sectionSize(i) for i in range(table.columnCount())], widths)

    def test_startup_does_not_contact_server_and_keeps_local_table_separate(self):
        window = MainWindow()
        try:
            QTest.qWait(120)
            self.assertEqual(self.requests(), [])
            # La URL persistida en setUp se restaura al abrir una ventana nueva.
            self.assertEqual(window.url_edit.text(), self.base_url)
            self.assertEqual(
                [directory.path for directory in window._app_config.directories],
                list(DEFAULT_PATHS),
            )
            self.assertEqual(window.local_table.columnCount(), 10)
            self.assertEqual(window.local_table.rowCount(), 0)
            self.assertEqual(window.torrents_table.rowCount(), 0)
        finally:
            window.close()
            window.deleteLater()

    def test_remote_section_has_two_tabs_with_their_own_widgets(self):
        tabs = self.window.remote_tabs
        self.assertEqual(tabs.count(), 2)
        self.assertEqual(tabs.tabText(0), "Archivos .torrent")
        self.assertEqual(tabs.tabText(1), "Archivos descargados")
        torrents_page, directory_page = tabs.widget(0), tabs.widget(1)
        for widget in (
            self.window.torrents_table,
            self.window.torrents_status_label,
        ):
            self.assertTrue(torrents_page.isAncestorOf(widget))
        for widget in (
            self.window.directory_index_button,
            self.window.index_cancel_button,
            self.window.directory_status_label,
            self.window.directory_tabs,
        ):
            self.assertTrue(directory_page.isAncestorOf(widget))
        # Configurar, Actualizar y Enviar viven en la barra superior común,
        # fuera de las pestañas.
        for widget in (
            self.window.directory_config_button,
            self.window.refresh_button,
            self.window.send_button,
        ):
            self.assertFalse(torrents_page.isAncestorOf(widget))
            self.assertFalse(directory_page.isAncestorOf(widget))
            self.assertTrue(self.window.main_actions_frame.isAncestorOf(widget))
        # Una pestaña por cada directorio configurado (creado por el fixture).
        self.assertEqual(self.window.directory_tabs.count(), 3)
        self.assertEqual(self.window.directory_tabs.tabText(0), DEFAULT_PATHS[0])
        # Ninguna tabla ni etiqueta se comparte entre pestañas.
        self.assertFalse(torrents_page.isAncestorOf(self.window.directory_tabs))
        self.assertFalse(torrents_page.isAncestorOf(self.window.directory_status_label))
        self.assertFalse(directory_page.isAncestorOf(self.window.torrents_table))
        self.assertFalse(directory_page.isAncestorOf(self.window.torrents_status_label))
        # La cabecera común (URL, versión, mensajes de conexión) queda fuera
        # de las pestañas y la revisión local se mantiene como sección superior.
        for widget in (
            self.window.url_edit,
            self.window.version_button,
            self.window.connection_label,
        ):
            self.assertFalse(torrents_page.isAncestorOf(widget))
            self.assertFalse(directory_page.isAncestorOf(widget))
        self.assertFalse(torrents_page.isAncestorOf(self.window.local_table))
        layout = self.window.centralWidget().layout()
        self.assertLess(
            layout.indexOf(self.window.local_group),
            layout.indexOf(self.window.remote_group),
        )
        for label in (
            self.window.connection_label,
            self.window.torrents_status_label,
            self.window.directory_status_label,
        ):
            self.assertEqual(label.textFormat(), Qt.TextFormat.PlainText)

    def test_single_action_row_groups_local_and_remote_actions(self):
        # Una sola fila: añadir y eliminar a la izquierda; Configurar,
        # Actualizar, Enviar y Forzar inicio a la derecha, tras el hueco.
        window = self.window
        row = window.main_actions_row
        self.assertIs(row, window.local_group.button_row)
        self.assertIs(window.main_actions_frame, window.local_group.actions_frame)
        widgets = [
            row.itemAt(index).widget()
            for index in range(row.count())
            if row.itemAt(index).widget() is not None
        ]
        self.assertEqual(widgets, [
            window.local_group.add_button,
            window.local_group.remove_button,
            window.directory_config_button,
            window.refresh_button,
            window.send_button,
            window.local_group.force_start_check,
        ])
        spacers = [
            index for index in range(row.count())
            if row.itemAt(index).spacerItem() is not None
        ]
        self.assertEqual(spacers, [2])
        self.assertEqual(row.stretch(2), 1)
        self.assertEqual(window.directory_config_button.text(), "Configurar")
        self.assertEqual(window.refresh_button.text(), "Actualizar")
        self.assertEqual(window.send_button.text(), "Enviar a qBitTorrent")
        self.assertFalse(hasattr(window, "torrents_button"))
        self.assertFalse(hasattr(window, "directory_button"))
        # La barra vive dentro de la sección local: ya no hay un marco
        # separado encima de ella.
        root = window.centralWidget().layout()
        self.assertEqual(root.indexOf(window.main_actions_frame), -1)
        for widget in widgets:
            self.assertTrue(window.local_group.isAncestorOf(widget))
        self.assertIn("palette(highlight)", window.refresh_button.styleSheet())
        self.assertIn("font-weight: bold", window.refresh_button.styleSheet())
        self.assertIn("palette(highlight)", window.send_button.styleSheet())

    def test_local_section_has_no_title_and_keeps_its_actions_accessible(self):
        window = self.window
        self.assertEqual(window.local_group.title(), "")
        self.assertTrue(window.local_group.isFlat())
        # El nombre de la sección se conserva solo para lectores de pantalla.
        self.assertEqual(window.local_group.accessibleName(), "Archivos locales")
        # Ninguna etiqueta conserva el rótulo de la sección.
        self.assertEqual(
            [label.text() for label in window.local_group.findChildren(QLabel)
             if label.text() == "Archivos locales"],
            [],
        )
        # Cada acción de la fila conserva un nombre accesible propio.
        row = window.main_actions_row
        for index in range(row.count()):
            widget = row.itemAt(index).widget()
            if widget is None:
                continue
            self.assertTrue(widget.accessibleName(), widget)
        self.assertEqual(
            window.local_group.add_button.accessibleName(),
            "Añadir archivos .torrent",
        )
        self.assertEqual(
            window.local_group.remove_button.accessibleName(),
            "Eliminar los archivos seleccionados",
        )
        self.assertEqual(
            window.send_button.accessibleName(),
            "Enviar los archivos seleccionados a qBitTorrent",
        )

    def test_action_row_keeps_left_and_right_groups_on_one_line_and_visible(self):
        window = self.window
        window.show()
        frame = window.main_actions_frame
        row = window.main_actions_row
        widgets = [
            row.itemAt(index).widget()
            for index in range(row.count())
            if row.itemAt(index).widget() is not None
        ]
        # El estilo y la fuente de Windows pueden agotar los 1400 px.
        minimum = window.minimumSizeHint().width()
        wide = max(1400, minimum, window.sizeHint().width()) + 160
        for width in (minimum, 1400, wide):
            window.resize(width, max(800, window.minimumSizeHint().height()))
            QApplication.processEvents()
            rects = {}
            for widget in widgets:
                rects[widget] = QRect(widget.mapTo(frame, QPoint(0, 0)),
                                      widget.size())
            # Una única línea: todos los centros comparten altura.
            centers = {widget: rect.center().y() for widget, rect in rects.items()}
            self.assertLessEqual(max(centers.values()) - min(centers.values()), 2)
            # Ni recortes ni solapamientos dentro del marco a cualquier ancho.
            for widget, rect in rects.items():
                self.assertTrue(frame.rect().contains(rect), (width, widget, rect))
            for left, right in zip(widgets, widgets[1:]):
                self.assertLessEqual(rects[left].right(), rects[right].left(),
                                     (width, left, right))
            # Añadir empieza en el margen izquierdo; Forzar inicio termina en
            # el margen derecho del marco (margen de 8 px más el borde).
            self.assertLessEqual(rects[widgets[0]].left(), 10)
            self.assertGreaterEqual(rects[widgets[-1]].right(), frame.width() - 12)
        # Con espacio de sobra, el hueco flexible separa los dos grupos.
        self.assertGreater(
            rects[widgets[2]].left() - rects[widgets[1]].right(), 40)

    def test_action_row_tab_order_follows_visual_order(self):
        window = self.window
        row = window.main_actions_row
        widgets = [
            row.itemAt(index).widget()
            for index in range(row.count())
            if row.itemAt(index).widget() is not None
        ]
        chain = []
        widget = widgets[0]
        for _ in range(len(widgets)):
            chain.append(widget)
            widget = widget.nextInFocusChain()
        self.assertEqual(chain, widgets)

    def test_config_button_uses_the_highlighted_action_style(self):
        # Diseño solicitado: «Configurar» precede al envío y debe resaltarse
        # igual que «Enviar a qBitTorrent», no como un botón secundario.
        config_style = self.window.directory_config_button.styleSheet()
        self.assertIn("palette(highlight)", config_style)
        self.assertIn("font-weight: bold", config_style)
        self.assertIn("padding: 8px 20px", config_style)
        self.assertEqual(config_style, self.window.send_button.styleSheet())

    def test_inventory_startup_and_refresh_publish_only_complete_sets(self):
        self.set_directories([])
        self.window._app_config = replace(self.window._app_config, query_on_startup=False)
        catalog = self.window.local_group._catalog
        assert catalog is not None
        cache = catalog.inventory
        rows = [dict(name="Externo", hash="a" * 40, save_path="/a", state="moving")]
        details = "/api/v2/torrents/info?includeFiles=true"

        def refresh(data, *, startup=False, files=True):
            self.route(self.TORRENTS_PATH, json.dumps(data))
            self.route(details, json.dumps([dict(r, files=[dict(name="x", size=1)])
                                            if files else r for r in data]))
            if startup:
                self.window.startup_query()
            else:
                self.window.refresh_button.click()
            self.assertTrue(wait_until(lambda: not self.window.busy))
            return self.window.torrents_status_label.text()

        self.assertIn("Altas: 1", refresh(rows, startup=True))
        self.assertEqual([r["path"] for r in self.requests()], [self.TORRENTS_PATH, details])
        self.assertEqual(cache.load(self.base_url).rows[0]["files"], [dict(name="x", size=1)])
        self.assertIn("Altas: 0 · Cambios: 0 · Bajas: 0", refresh(rows))
        rows[0].update(name="Final", save_path="/b", state="uploading")
        self.assertIn("Cambios: 1", refresh(rows))
        self.assertIn("manifiesto", refresh(rows, files=False))
        last = cache.load(self.base_url)
        self.assertIsNone(last.rows[0]["files"])
        self.assertEqual(last.rows[0]["save_path"], "/b")
        self.assertEqual(self.window.local_group._visible_records(), [])
        refresh([dict(hash="mal", name="Falso")])
        item = self.window.torrents_table.item(0, 0)
        assert item is not None
        self.assertEqual(item.text(), "Final")
        self.assertEqual(cache.load(self.base_url).succeeded_at, last.succeeded_at)
        self.assertIn("Bajas: 1", refresh([]))
        self.assertEqual(cache.load(self.base_url).rows, [])

    def test_startup_hybrid_with_truncated_v2_id(self):
        self.set_directories([])
        v1, v2 = "a" * 40, "b" * 64
        rows = [dict(name="Simple", hash="c" * 40, infohash_v2=""),
                dict(name="Híbrido", hash=v2[:40], infohash_v1=v1, infohash_v2=v2)]
        self.route(self.TORRENTS_PATH, json.dumps(rows))
        self.route(self.MANIFEST_PATH, json.dumps([
            dict(row, files=[dict(name="demo", size=1)]) for row in rows]))
        self.window.startup_query()
        self.assertTrue(wait_until(lambda: not self.window.busy, timeout=15))
        self.assertIn("Altas: 2", self.window.torrents_status_label.text())
        catalog = self.window.local_group._catalog
        assert catalog is not None
        cache = catalog.inventory
        self.assertEqual(cache.match(self.base_url, v1, None), v2[:40])
        self.assertEqual(cache.match(self.base_url, None, v2), v2[:40])
        self.assertIsNone(cache.match(self.base_url, v2[:40], None))
        before = cache.load(self.base_url)
        self.route(self.TORRENTS_PATH, json.dumps([dict(rows[1], hash="d" * 40)]))
        self.window.refresh_all()
        self.assertTrue(wait_until(lambda: not self.window.busy, timeout=15))
        after = cache.load(self.base_url)
        self.assertEqual(after.rows, before.rows)
        self.assertEqual(after.succeeded_at, before.succeeded_at)
        self.assertFalse(self.window.local_group._remote_checked)

    def test_inventory_more_than_2000_over_http_rechecks_set(self):
        self.set_directories([])
        rows = [dict(name=f"Demo {n}", hash=f"{n:040x}") for n in range(1, 2002)]
        self.route(self.TORRENTS_PATH, json.dumps(rows))
        for start in range(0, len(rows), 50):
            batch = rows[start:start + 50]
            hashes = "%7C".join(r["hash"] for r in batch)
            self.route("/api/v2/torrents/info?includeFiles=true&hashes=" + hashes,
                       json.dumps([dict(r, files=[dict(name="demo", size=1)]) for r in batch]))
        self.window.refresh_button.click()
        self.assertTrue(wait_until(lambda: not self.window.busy, timeout=30))
        self.assertEqual(self.window.torrents_table.rowCount(), len(rows))
        paths = [r["path"] for r in self.requests()]
        self.assertEqual(paths.count(self.TORRENTS_PATH), 2)
        self.assertEqual(len(paths), 43)
        self.assertIn("Altas: 2001", self.window.torrents_status_label.text())

    def test_storage_late_cancel_displays_committed_rows(self):
        from qbt.inventory import Inventory

        self.set_directories([DirectoryConfig("/r", "Serie")])
        self.route(self.TORRENTS_PATH, "[]")
        self.route(self.dir_route("/r"), '[{"name":"f","type":"file","size":3}]')
        committed = threading.Event()
        release = threading.Event()
        publish = Inventory.publish_storage

        def delayed(*args, **kwargs):
            result = publish(*args, **kwargs)
            committed.set()
            release.wait(10)
            return result

        with mock.patch.object(Inventory, "publish_storage", delayed):
            self.window.refresh_button.click()
            try:
                self.assertTrue(wait_until(committed.is_set, timeout=30))
                self.window.cancel_query()
            finally:
                release.set()
            self.assertTrue(wait_until(lambda: not self.window.busy, timeout=30))
        self.assertEqual(self.window.directory_tables["/r"].rowCount(), 1)
        self.assertIsNotNone(self.window._recursive_index)

    def test_storage_refresh_descends_beyond_manual_limit(self):
        self.set_directories([DirectoryConfig('/r', 'Serie')])
        self.route(self.TORRENTS_PATH, '[]')
        path = '/r'
        for _ in range(5):
            self.route(self.dir_route(path), '[{"name":"x","type":"dir"}]')
            path += '/x'
        self.route(self.dir_route(path), '[{"name":"f","type":"file","size":3}]')
        self.window.refresh_button.click()
        self.assertTrue(wait_until(lambda: not self.window.busy, timeout=30))
        index = self.window._recursive_index
        catalog = self.window.local_group._catalog
        assert index is not None and catalog is not None
        self.assertTrue(index.complete)
        self.assertEqual(catalog.inventory.load(self.base_url, path).rows[0]['name'], 'f')
        self.assertEqual(self.window.directory_tables['/r'].rowCount(), 1)

    def test_storage_refresh_keeps_shared_file_after_both_torrents_leave(self):
        self.set_directories([DirectoryConfig("/media", "Serie"), DirectoryConfig("/bad", "Serie")])
        self.route(self.dir_route("/bad"), "", status=500)
        self.route(self.dir_route("/media"), '[{"name":"Show","type":"dir"}]')
        self.route(self.dir_route("/media/Show"), '[{"name":"a","size":3,"type":"file"}]')
        rows = [dict(hash=c * 40, name="Show", save_path="/media", content_path="/media/Show",
                     files=[dict(name="Show/a", size=3)]) for c in "ab"]
        self.route(self.TORRENTS_PATH, json.dumps(rows))
        self.route(self.MANIFEST_PATH, json.dumps(rows))
        self.window.startup_query()
        self.assertTrue(wait_until(lambda: not self.window.busy, timeout=30))
        cat = self.window.local_group._catalog
        assert cat is not None
        cache = cat.inventory
        self.assertCountEqual(cache.linked_hashes(self.base_url, "/media/Show", "/media/Show/a"),
                              [r["hash"] for r in rows])
        self.assertIn("parcial", self.window.directory_index_label.text())
        self.assertIn("compartido", self.window.directory_status_label.text())
        self.assertEqual(len(cache.load(self.base_url).rows), 2)
        self.assertEqual(cache.load(self.base_url, "/bad").coverage, "failed")
        self.route(self.TORRENTS_PATH, "[]")
        self.window.refresh_button.click()
        self.assertTrue(wait_until(lambda: not self.window.busy, timeout=30))
        self.assertEqual(cache.linked_hashes(self.base_url, "/media/Show", "/media/Show/a"), [])
        self.assertEqual(cache.load(self.base_url, "/media/Show").rows[0]["size"], 3)
        self.assertIn("sin asociación", self.window.directory_status_label.text())

    def test_unified_refresh_queries_torrents_and_every_directory(self):
        self.route(self.TORRENTS_PATH, self.TORRENTS_BODY)
        self.route(self.MANIFEST_PATH, self.TORRENTS_BODY)
        for path in DEFAULT_PATHS:
            self.route(self.dir_route(path), json.dumps(
                [{"name": "entrada", "type": "dir"}]
            ))
            self.route(self.dir_route(path + "/entrada"), "[]")
        self.window.refresh_button.click()
        self.assertTrue(wait_until(lambda: not self.window.busy, timeout=15))
        paths = [request["path"] for request in self.requests()]
        self.assertIn(self.TORRENTS_PATH, paths)
        for path in DEFAULT_PATHS:
            self.assertIn(self.dir_route(path), paths)
        self.assertEqual(self.window.torrents_table.rowCount(), 2)
        for path in DEFAULT_PATHS:
            self.assertEqual(self.window.directory_tables[path].rowCount(), 1)
        self.assertEqual(self.window._batch_title, "Actualizar")

    def test_unified_refresh_still_works_without_configured_directories(self):
        self.set_directories([])
        self.route(self.TORRENTS_PATH, self.TORRENTS_BODY)
        self.route(self.MANIFEST_PATH, self.TORRENTS_BODY)
        self.window.refresh_button.click()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertEqual(
            [request["path"] for request in self.requests()],
            [self.TORRENTS_PATH, self.MANIFEST_PATH],
        )
        self.assertEqual(self.window.torrents_table.rowCount(), 2)

    def test_refresh_without_torrent_support_or_directories_does_not_blame_the_api(self):
        # La Web API sí admite directorios: lo único que falta son carpetas
        # configuradas. El mensaje no puede atribuir esa carencia a la API.
        from types import SimpleNamespace
        self.set_directories([])
        self.window._capabilities = SimpleNamespace(torrents=False, directories=True)
        with mock.patch.object(self.window, "_run_batch") as batch:
            self.window.refresh_all()
        batch.assert_not_called()
        text = self.window.torrents_status_label.text()
        self.assertNotIn("ni de directorios", text)
        self.assertNotIn("no es compatible con el listado de directorios", text)
        self.assertIn("carpetas configuradas", text)
        self.assertIn("Configurar", text)

    def test_refresh_with_known_capabilities_degrades_without_querying_unsupported_functions(self):
        # Con capacidades comprobadas, una función no compatible se omite y se
        # avisa: no se lanza su consulta ni se convierte en error del lote.
        from types import SimpleNamespace
        path = "/mnt/a"
        self.set_directories([DirectoryConfig(path, "Película")])
        self.route(self.TORRENTS_PATH, self.TORRENTS_BODY)
        self.route(self.MANIFEST_PATH, self.TORRENTS_BODY)
        self.window._capabilities = SimpleNamespace(torrents=True, directories=False)
        self.window.refresh_all()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertEqual(
            [request["path"] for request in self.requests()], [self.TORRENTS_PATH, self.MANIFEST_PATH]
        )
        self.assertEqual(self.window.torrents_table.rowCount(), 2)
        self.error_dialog_mock.assert_not_called()
        self.assertIn("no es compatible con el listado de directorios",
                      self.window.directory_status_label.text())

    def test_refresh_with_unknown_capabilities_reports_the_real_error_and_keeps_them_unknown(self):
        # Sin capacidades comprobadas no se afirma nada: la consulta se intenta
        # y un fallo real se informa como error, sin degradar ni declarar
        # incompatibilidad a partir de un 404.
        path = "/mnt/a"
        self.set_directories([DirectoryConfig(path, "Película")])
        self.route(self.TORRENTS_PATH, self.TORRENTS_BODY)
        self.route(self.MANIFEST_PATH, self.TORRENTS_BODY)
        # La ruta de la carpeta no se registra: el servidor responde 404.
        self.assertIsNone(self.window._capabilities)
        self.window.refresh_all()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertEqual(
            [request["path"] for request in self.requests()],
            [self.TORRENTS_PATH, self.MANIFEST_PATH, self.dir_route(path)],
        )
        self.assertEqual(self.window.torrents_table.rowCount(), 2)
        self.error_dialog_mock.assert_called_once()
        issue = self.window._last_issue
        assert issue is not None
        _title, summary, details = issue
        self.assertIn(path, details)
        self.assertIn("404", details)
        self.assertNotIn("no compatible", summary)
        self.assertNotIn("no es compatible", details)
        # Un 404 de una consulta no demuestra incompatibilidad: las
        # capacidades siguen sin comprobar y la carpeta se reintenta.
        self.assertIsNone(self.window._capabilities)
        self.window.refresh_all()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertEqual(
            [request["path"] for request in self.requests()].count(self.dir_route(path)), 2
        )

    def test_directory_folder_tabs_are_reorderable(self):
        # Cada carpeta de «Archivos descargados» es una pestaña que el usuario
        # puede recolocar arrastrándola con el ratón.
        self.assertTrue(self.window.directory_tabs.isMovable())
        self.assertTrue(self.window.directory_tabs.tabBar().isMovable())
        self.assertGreaterEqual(self.window.directory_tabs.count(), 1)

    def test_add_button_label_has_no_ellipsis(self):
        self.assertEqual(self.window.local_group.add_button.text(), "Añadir archivos .torrent")

    def test_app_icon_is_packaged_and_loads(self):
        self.assertTrue(APP_ICON_PATH.is_file())
        self.assertFalse(_load_app_icon().isNull())
        self.assertFalse(self.window.windowIcon().isNull())

    def test_native_title_bar_does_not_repeat_the_header(self):
        self.assertEqual(self.window.windowTitle(), "")
        self.assertFalse(self.window.windowIcon().isNull())
        for hint in (Qt.WindowType.WindowMinimizeButtonHint,
                     Qt.WindowType.WindowMaximizeButtonHint,
                     Qt.WindowType.WindowCloseButtonHint):
            self.assertTrue(self.window.windowFlags() & hint)

    @unittest.skipUnless(sys.platform == "win32", "Requiere Win32")
    def test_native_title_bar_windows_keeps_controls_without_icon(self):
        if QApplication.platformName() != "windows":
            self.skipTest("Requiere el backend gráfico Windows de Qt")
        import ctypes
        from ctypes import wintypes

        self.window.show()
        QApplication.processEvents()
        user32 = ctypes.windll.user32
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                                        wintypes.WPARAM, wintypes.LPARAM]
        user32.SendMessageW.restype = wintypes.LPARAM
        handle = int(self.window.winId())
        style = user32.GetWindowLongW(handle, -16)
        self.assertEqual(style & 0x000B0000, 0x000B0000)  # menú, minimizar, maximizar
        self.assertEqual(user32.GetWindowTextLengthW(handle), 0)
        # WM_GETICON(ICON_BIG): el icono grande sigue asociado a la ventana, así
        # que la barra de tareas y Alt+Tab no lo pierden.
        self.assertTrue(user32.SendMessageW(handle, 0x007F, 1, 0))

    def test_header_shows_packaged_logo_and_enlarged_title(self):
        self.window.show()
        QApplication.processEvents()
        logo = self.window.header_logo
        title = self.window.header_title
        self.assertIsNotNone(logo.pixmap())
        self.assertFalse(logo.pixmap().isNull())
        self.assertGreaterEqual(logo.pixmap().width(), 36)
        self.assertEqual(title.text(), f"Gestor archivos qBitTorrent — v{__version__}")
        self.assertGreater(title.font().pointSizeF(), self.window.font().pointSizeF())
        self.assertTrue(logo.isVisible())
        self.assertTrue(title.isVisible())
        self.assertLess(logo.geometry().right(), title.geometry().left())

    def test_torrents_messages_stay_in_torrents_tab_when_user_switches_tab(self):
        self.route(self.TORRENTS_PATH, self.TORRENTS_BODY, delay=0.2)
        directory_before = self.window.directory_status_label.text()
        self.window.query_torrents()
        self.assertIn("Consultando torrents", self.window.torrents_status_label.text())
        # El usuario cambia de pestaña mientras la consulta sigue en curso.
        self.window.remote_tabs.setCurrentIndex(1)
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertIn("2 torrent", self.window.torrents_status_label.text())
        self.assertEqual(self.window.directory_status_label.text(), directory_before)
        self.assertEqual(self.window.remote_tabs.currentIndex(), 1)

    def test_torrents_error_is_reported_in_torrents_tab_after_switching_tab(self):
        self.route(self.TORRENTS_PATH, b"", status=403)
        directory_before = self.window.directory_status_label.text()
        self.window.query_torrents()
        self.window.remote_tabs.setCurrentIndex(1)
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertIn("403", self.window.torrents_status_label.text())
        self.assertIn("no autorizado", self.window.torrents_status_label.text().lower())
        self.assertEqual(self.window.directory_status_label.text(), directory_before)
        self.assertNotIn("403", self.window.directory_status_label.text())

    def test_directory_batch_queries_all_configured_directories(self):
        paths = ("/mnt/a", "/mnt/b")
        self.set_directories([
            DirectoryConfig(paths[0], "Película"), DirectoryConfig(paths[1], "Serie")
        ])
        for path in paths:
            self.route(
                self.dir_route(path),
                json.dumps([{"name": f"entrada-{path}", "type": "file", "size": 1}]),
            )
        self.window.query_directories()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertEqual(
            sorted(r["path"] for r in self.requests()),
            sorted(self.dir_route(path) for path in paths),
        )
        for path in paths:
            table = self.window.directory_tables[path]
            self.assertEqual(table.rowCount(), 1)
            self.assertEqual(table.item(0, 0).text(), f"entrada-{path}")

    def test_directory_query_with_no_directories_reports_error(self):
        self.set_directories([])
        self.window.query_directories()
        self.assertIn("No hay directorios", self.window.directory_status_label.text())
        self.assertEqual(self.requests(), [])

    def _set_index_root(self, path, kind="Serie", subfolder=True):
        from dataclasses import replace
        server = self.window._app_config.base_url
        self.window._app_config = replace(
            self.window._app_config,
            directories=(DirectoryConfig(path, kind, server, subfolder),),
        )
        self.window._rebuild_directory_tabs()
        self.window._restore_column_widths()

    def test_directory_action_buttons_have_required_labels_and_right_alignment(self):
        self.assertEqual(self.window.directory_config_button.text(),
                         "Configurar")
        self.assertEqual(self.window.refresh_button.text(), "Actualizar")
        self.assertEqual(self.window.directory_index_button.text(),
                         "Consultar/Actualizar (recursiva tres niveles)")
        self.assertEqual(self.window.index_cancel_button.text(),
                         "Cancelar consulta")
        row = self.window.directory_buttons_row
        widgets = [
            row.itemAt(index).widget() for index in range(row.count())
            if row.itemAt(index).widget() is not None
        ]
        self.assertEqual(widgets[-2], self.window.directory_index_button)
        self.assertEqual(widgets[-1], self.window.index_cancel_button)
        spacer = next(
            index for index in range(row.count())
            if row.itemAt(index).spacerItem() is not None
        )
        self.assertGreater(row.indexOf(self.window.directory_index_button), spacer)
        self.assertGreater(row.indexOf(self.window.index_cancel_button), spacer)
        # La única fila de acciones mantiene el orden solicitado: añadir y
        # eliminar a la izquierda y las acciones del servidor a la derecha.
        actions = [
            self.window.main_actions_row.itemAt(index).widget()
            for index in range(self.window.main_actions_row.count())
            if self.window.main_actions_row.itemAt(index).widget() is not None
        ]
        self.assertEqual(actions, [
            self.window.local_group.add_button,
            self.window.local_group.remove_button,
            self.window.directory_config_button,
            self.window.refresh_button,
            self.window.send_button,
            self.window.local_group.force_start_check,
        ])

    def test_recursive_index_is_an_explicit_read_only_action(self):
        self.assertNotEqual(self.window.directory_index_button.text(),
                            self.window.refresh_button.text())
        self.assertIn("20 000", self.window.directory_index_button.toolTip())
        self.assertIn("rutas configuradas, con profundidad", self.window.directory_index_button.toolTip())
        self.assertIn("profundidad 3",
                      self.window.directory_index_button.toolTip().lower())
        self.assertNotIn("30 s", self.window.directory_index_button.toolTip())
        self.assertIn("60 s", self.window.directory_index_button.toolTip())
        self.assertNotIn("ni de tiempo", self.window.directory_index_button.toolTip())
        self.assertIn("no interrumpe",
                      self.window.index_cancel_button.toolTip().lower())
        self._set_index_root("/library")
        self.route(self.dir_route("/library"), json.dumps([]))
        self.window.query_directory_index()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        requests = self.requests()
        self.assertTrue(requests)
        self.assertEqual({request["method"] for request in requests}, {"GET"})
        self.assertTrue(all(
            request["path"].startswith("/api/v2/app/getDirectoryContent?")
            for request in requests
        ))

    def test_recursive_index_finds_a_nested_folder_for_the_proposal(self):
        self._set_index_root("/library")
        self.route(self.dir_route("/library"),
                   json.dumps([{"name": "Show", "type": "dir"}]))
        self.route(self.dir_route("/library/Show"),
                   json.dumps([{"name": "Season 1", "type": "dir"}]))
        self.route(self.dir_route("/library/Show/Season 1"),
                   json.dumps([{"name": "S01E01.mkv", "type": "file", "size": 10}]))
        self.window.query_directory_index()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        index = self.window._recursive_index
        self.assertIsNotNone(index)
        assert index is not None
        self.assertTrue(index.complete)
        label = self.window.directory_index_label.text()
        self.assertIn("completo", label.lower())
        self.assertIn("3 carpeta(s)", label)
        self.assertIn(f"Duración de la última pasada: {index.elapsed_seconds:.1f} s", label)
        # Mensaje resumido: una sola línea y sin notas largas de la etapa previa.
        self.assertNotIn("\n", label)
        self.assertNotIn("Las propuestas", label)
        self.assertEqual(self.window._dir_cache(), index)
        proposal = self.window.local_group._proposed_destination("Serie", "Season 1", 1)
        self.assertEqual(proposal.destination, "/library/Show/Season 1")
        self.assertEqual(proposal.confidence, "alta")

    def test_recursive_index_ignores_a_stale_root_cache(self):
        self._set_index_root("/library")
        self.window._directory_cache["/library"] = [
            {"name": "Viejo", "type": "dir"}
        ]
        self.window._directory_cache["/library/Viejo"] = [
            {"name": "obsoleto.mkv", "type": "file", "size": 1}
        ]
        self.route(self.dir_route("/library"),
                   json.dumps([{"name": "Nuevo", "type": "dir"}]))
        self.route(self.dir_route("/library/Nuevo"), json.dumps([]))

        self.window.query_directory_index()
        self.assertTrue(wait_until(lambda: not self.window.busy))

        index = self.window._recursive_index
        self.assertIsNotNone(index)
        assert index is not None
        self.assertTrue(index.complete)
        # La raíz se pidió al servidor aunque hubiera un caché previo.
        self.assertIn(self.dir_route("/library"),
                      [request["path"] for request in self.requests()])
        self.assertNotIn("/library/Viejo", index.entries)
        self.assertNotIn(self.dir_route("/library/Viejo"),
                         [request["path"] for request in self.requests()])
        self.assertEqual(
            [entry["name"] for _path, entry in index.entries_under("/library")],
            ["Nuevo"],
        )

    def test_partial_index_preserves_previous_evidence_and_warns(self):
        self._set_index_root("/library")
        self.route(self.dir_route("/library"),
                   json.dumps([{"name": "Show", "type": "dir"}]))
        self.route(self.dir_route("/library/Show"),
                   json.dumps([{"name": "S01E01.mkv", "type": "file", "size": 1}]))
        self.window.query_directory_index()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        first = self.window._recursive_index
        self.assertIsNotNone(first)
        assert first is not None
        self.assertTrue(first.complete)
        self.assertIn("/library/Show", first.entries)

        # La segunda pasada no puede releer Show: el resultado es parcial y no
        # debe borrar la evidencia anterior.
        self.route(self.dir_route("/library/Show"), b"", status=500)
        self.window.query_directory_index()
        self.assertTrue(wait_until(lambda: not self.window.busy))

        index = self.window._recursive_index
        self.assertIsNotNone(index)
        assert index is not None
        self.assertFalse(index.complete)
        self.assertIn("/library/Show", index.entries)
        self.assertEqual(index.entries["/library/Show"][0]["name"], "S01E01.mkv")
        label = self.window.directory_index_label.text().lower()
        self.assertIn("parcial", label)
        self.assertIn("conserv", label)
        self.assertIn("no se pudieron leer", label)

    def test_partial_index_preserves_unread_root_from_previous_cache(self):
        self.set_directories([
            DirectoryConfig("/library", "Serie"),
            DirectoryConfig("/library2", "Serie"),
        ])
        self.window._index_limits = IndexLimits(max_directories=1)
        self.window._directory_cache["/library2"] = [
            {"name": "Cache", "type": "dir"}
        ]
        self.route(self.dir_route("/library"), json.dumps([]))

        self.window.query_directory_index()
        self.assertTrue(wait_until(lambda: not self.window.busy))

        index = self.window._recursive_index
        self.assertIsNotNone(index)
        assert index is not None
        self.assertFalse(index.complete)
        self.assertIn("/library2", index.entries)
        self.assertEqual(index.entries["/library2"][0]["name"], "Cache")
        label = self.window.directory_index_label.text().lower()
        self.assertIn("parcial", label)
        self.assertIn("caché anterior", label)

    def test_index_auth_error_without_status_clears_the_session(self):
        self._set_index_root("/library")
        self.window._client_for_url(self.base_url)
        self.window._capabilities = object()

        self.window._on_index_failure(
            self.window._index_request_id,
            QBittorrentAuthError("credenciales rechazadas"),
        )

        self.assertIsNone(self.window._capabilities)
        label = self.window.directory_index_label.text().lower()
        self.assertIn("credenciales rechazadas", label)
        self.assertIn("iniciar sesión", label)
        self.assertIn("no se reintenta", label)

    def test_recursive_index_partial_result_is_visible_and_not_called_complete(self):
        self._set_index_root("/library")
        self.window._index_limits = IndexLimits(max_depth=1)
        self.route(self.dir_route("/library"),
                   json.dumps([{"name": "Show", "type": "dir"}]))
        self.route(self.dir_route("/library/Show"),
                   json.dumps([{"name": "Season 1", "type": "dir"}]))
        self.window.query_directory_index()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        index = self.window._recursive_index
        self.assertIsNotNone(index)
        self.assertFalse(index.complete)
        self.assertIn("parcial", self.window.directory_index_label.text().lower())
        self.assertIn("profundidad", self.window.directory_index_label.text().lower())
        self.assertNotIn("índice completo", self.window.directory_index_label.text().lower())
        # Alcanzar el límite no es un error: se resume como parcial, sin modal.
        self.error_dialog_mock.assert_not_called()
        self.assertIsNone(self.window._last_issue)
        self.assertEqual([r["path"] for r in self.requests()],
                         [self.dir_route("/library"), self.dir_route("/library/Show")])

    def test_limit_only_rerun_does_not_reopen_historical_failures(self):
        self._set_index_root("/library")
        self.route(self.dir_route("/library"),
                   json.dumps([{"name": "Show", "type": "dir"}]))
        self.route(self.dir_route("/library/Show"), b"", status=500)
        self.window.query_directory_index()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        index = self.window._recursive_index
        self.assertIsNotNone(index)
        assert index is not None
        self.assertIn("/library/Show", dict(index.failures))
        self.error_dialog_mock.assert_called_once()

        # Segunda pasada: solo alcanza el límite de carpetas, sin fallos nuevos.
        self.error_dialog_mock.reset_mock()
        self.window._last_issue = None
        self.window._index_limits = IndexLimits(max_directories=1)
        self.window.query_directory_index()
        self.assertTrue(wait_until(lambda: not self.window.busy))

        # El índice mezclado conserva el fallo histórico para las búsquedas,
        # pero el modal no debe reabrirse si esta pasada no falló.
        self.error_dialog_mock.assert_not_called()
        self.assertIsNone(self.window._last_issue)
        index = self.window._recursive_index
        self.assertIsNotNone(index)
        assert index is not None
        self.assertIn("/library/Show", dict(index.failures))

    def test_batch_error_reports_omitted_and_sanitizes_server_message(self):
        self.window._batch_title = self.window.send_button.text()
        self.window._batch_total = 2
        self.window._batch_outcomes = [(False, "send:/tmp/ejemplo.torrent", "fallo\n\u202edetalle")]
        self.window._finish_batch()
        assert self.window._last_issue is not None
        _title, summary, details = self.window._last_issue
        self.assertEqual(_title, "Error al enviar archivos")
        self.assertIn("1 de 2", summary)
        self.assertIn("1 sin intentar", summary)
        self.assertIn("No se pudieron enviar 1 de 2 archivos", summary)
        self.assertIn("Comprueba la conexión", summary)
        self.assertNotIn("\u202e", details)
        self.assertIn(r"\n", details)

    def test_successful_send_batch_lists_titles_not_filenames(self):
        first = "/tmp/serie-01.torrent"
        second = "/tmp/pelicula-02.torrent"
        self.window._batch_title = self.window.send_button.text()
        self.window._batch_total = 2
        self.window._batch_outcomes = [
            (True, f"send:{first}", "Serie del bosque → /descargas/series"),
            (True, f"send:{second}", "La película → /descargas/peliculas"),
        ]
        self.window._send_records = {
            first: mock.Mock(title="Serie del bosque"),
            second: mock.Mock(title="La película"),
        }

        with mock.patch.object(QMessageBox, "information") as information:
            self.window._finish_batch()

        _parent, title, text = information.call_args.args
        self.assertEqual(title, "Envío realizado")
        expected = "\n".join((
            "2 archivos enviados.",
            "",
            "- Serie del bosque",
            "- La película",
        ))
        self.assertEqual(text, expected)
        self.assertNotIn(".torrent", text)
        self.assertNotIn("/descargas", text)

    def test_batch_skipping_many_blocked_sends_is_iterative(self):
        total = 1500  # supera el límite de recursión de Python
        self.window._batch = True
        self.window._batch_total = total
        self.window._batch_outcomes = []
        self.window._pending = [
            (f"send:/tmp/bloqueado-{index}.torrent", lambda client: None, "Enviando…")
            for index in range(total)
        ]
        with mock.patch.object(self.window.local_group, "send_blocked",
                               return_value=True):
            self.window._start_next_batch_query()
        self.assertFalse(self.window._batch)
        self.assertEqual(self.window._pending, [])

    def test_index_issue_preserves_detailed_error_and_sanitizes_roots(self):
        path = "/library/Show"
        error = "fallo " + "x" * 170 + " motivo final"
        index = DirectoryIndex(server=self.base_url, roots=("/library/\u202eabc",), entries={},
                               complete=False, cancelled=False, incomplete_reasons=("error",),
                               failed_paths=(path,), directories_read=0, entry_count=0,
                               folder_count=0, file_count=0, failures=((path, error),))
        details = self.window._index_issue_details(index)
        self.assertIn("motivo final", details)
        self.assertNotIn("\u202e", details)

    def test_index_issue_preserves_long_paths(self):
        path = "/library/" + "a" * 170 + "/serie-final"
        index = DirectoryIndex(server=self.base_url, roots=("/library",), entries={},
                               complete=False, cancelled=False, incomplete_reasons=("error",),
                               failed_paths=(path,), directories_read=0, entry_count=0,
                               folder_count=0, file_count=0, failures=((path, "HTTP 500"),))
        self.assertIn(path, self.window._index_issue_details(index))

    def test_index_issue_details_neutralizes_control_and_bidi_names(self):
        index = DirectoryIndex(
            server=self.base_url,
            roots=("/library",),
            entries={},
            complete=False,
            cancelled=False,
            incomplete_reasons=("3 entrada(s) omitidas por nombre no seguro",),
            failed_paths=(),
            directories_read=0,
            entry_count=0,
            folder_count=0,
            file_count=0,
            unsafe_names=("evil\x1b[31m\n\u202efile.mkv",),
        )
        details = self.window._index_issue_details(index)
        self.assertNotIn("\x1b", details)
        self.assertNotIn("\u202e", details)
        self.assertIn("u001b", details.lower())
        self.assertIn("u202e", details.lower())
        self.assertNotIn("\nfile.mkv", details)

    def test_index_failure_opens_own_modal_with_real_path_and_error(self):
        self._set_index_root("/library")
        self.route(self.dir_route("/library"),
                   json.dumps([{"name": "Show", "type": "dir"}]))
        self.route(self.dir_route("/library/Show"), b"", status=500)
        self.window.query_directory_index()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertIsNotNone(self.window._last_issue)
        title, summary, details = self.window._last_issue
        self.assertIn("error", title.lower())
        self.assertIn("1", summary)
        self.assertIn("/library/Show", details)
        self.assertIn("HTTP 500", details)
        self.error_dialog_mock.assert_called_once()
        self.assertIn("parcial", self.window.directory_index_label.text().lower())

    def test_index_total_failure_opens_own_modal_with_the_real_error(self):
        self._set_index_root("/library")
        self.window._on_index_failure(
            self.window._index_request_id,
            QBittorrentError("HTTP 500: servidor no disponible", status_code=500),
        )
        self.assertIsNotNone(self.window._last_issue)
        _title, _summary, details = self.window._last_issue
        self.assertIn("/library", details)
        self.assertIn("HTTP 500: servidor no disponible", details)
        self.error_dialog_mock.assert_called_once()

    def test_index_auth_error_modal_names_the_concrete_failing_path(self):
        self._set_index_root("/library")
        self.route(self.dir_route("/library"),
                   json.dumps([{"name": "Show", "type": "dir"}]))
        self.route(self.dir_route("/library/Show"), b"", status=401)
        self.window.query_directory_index()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertIsNone(self.window._recursive_index)
        issue = self.window._last_issue
        self.assertIsNotNone(issue)
        assert issue is not None
        _title, _summary, details = issue
        self.assertIn("/library/Show", details)
        self.assertIn("401", details)

    def test_error_dialog_copies_details_and_has_entendido(self):
        dialog = ErrorDetailsDialog(
            "Errores al crear el índice",
            "Una carpeta no se pudo leer.",
            "/library/Show\nHTTP 500: fallo interno",
        )
        self.assertEqual(dialog.ok_button.text(), "Entendido")
        self.assertEqual(dialog.copy_button.text(), "Copiar")
        dialog._copy()
        copied = QApplication.clipboard().text()
        self.assertIn("Una carpeta no se pudo leer.", copied)
        self.assertIn("/library/Show", copied)
        self.assertIn("HTTP 500: fallo interno", copied)
        dialog.close()
        dialog.deleteLater()

    def test_recursive_index_can_be_cancelled_without_installing_partial_data(self):
        self._set_index_root("/library")
        self.route(self.dir_route("/library"),
                   json.dumps([{"name": "Show", "type": "dir"}]), delay=0.5)
        self.window.query_directory_index()
        self.assertTrue(wait_until(lambda: len(self.requests()) >= 1))
        self.window.cancel_query()
        self.assertIn("cancelación", self.window.directory_index_label.text().lower())
        self.assertIn("no se interrumpe",
                      self.window.directory_index_label.text().lower())
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertIsNone(self.window._recursive_index)
        self.assertIn("cancelado", self.window.directory_index_label.text().lower())

    def test_queued_index_signals_are_ignored_after_cancel(self):
        self._set_index_root("/library")
        self.window._indexing = True
        self.window._cancel_requested = True
        capabilities = object()
        self.window._capabilities = capabilities
        before = self.window.directory_index_label.text()

        # Señales emitidas antes de cancelar pueden entregarse después en Qt.
        self.window._on_index_progress(
            self.window._index_request_id, 2, 3, "/library/Show"
        )
        self.window._on_index_failure(
            self.window._index_request_id,
            QBittorrentAuthError("credenciales rechazadas", status_code=401),
        )

        self.assertEqual(self.window.directory_index_label.text(), before)
        self.assertIsNone(self.window._last_issue)
        self.assertIs(self.window._capabilities, capabilities)
        self.error_dialog_mock.assert_not_called()

    def test_changing_url_invalidates_the_recursive_index(self):
        self._set_index_root("/library")
        self.route(self.dir_route("/library"), json.dumps([]))
        self.window.query_directory_index()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertIsNotNone(self.window._recursive_index)
        self.window.url_edit.setText("http://127.0.0.1:9")
        self.assertIsNone(self.window._recursive_index)
        self.assertIsInstance(self.window._dir_cache(), dict)
        self.assertEqual(self.window.directory_index_label.text(), "")
        self.assertFalse(self.window.directory_index_label.isVisible())

    def test_close_while_index_is_active_is_deferred(self):
        self._set_index_root("/library")
        self.route(self.dir_route("/library"), json.dumps([]), delay=0.5)
        self.window.query_directory_index()
        self.assertTrue(wait_until(lambda: len(self.requests()) >= 1))
        self.window.close()
        self.assertTrue(self.window.isVisible())
        self.assertTrue(self.window.busy)
        self.assertTrue(wait_until(lambda: not self.window.isVisible()))

    def test_index_auth_failure_is_visible_and_does_not_install_an_index(self):
        self._set_index_root("/library")
        self.route(self.dir_route("/library"), b"", status=401)
        self.window.query_directory_index()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertIsNone(self.window._recursive_index)
        self.assertIn("error al crear el índice",
                      self.window.directory_index_label.text().lower())
        self.assertIn("401", self.window.directory_index_label.text())

    def test_cancellation_messages_stay_in_origin_tab_after_switching_tab(self):
        self.route(self.TORRENTS_PATH, self.TORRENTS_BODY, delay=0.4)
        directory_before = self.window.directory_status_label.text()
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: len(self.requests()) >= 1))
        self.window.remote_tabs.setCurrentIndex(1)
        self.window.cancel_query()
        self.assertIn("cancelación", self.window.torrents_status_label.text().lower())
        self.assertEqual(self.window.directory_status_label.text(), directory_before)
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertIn("cancelada", self.window.torrents_status_label.text().lower())
        self.assertEqual(self.window.directory_status_label.text(), directory_before)

    def test_directory_batch_cancellation_stops_remaining_directories(self):
        paths = ("/mnt/a", "/mnt/b")
        self.set_directories([
            DirectoryConfig(paths[0], "Película"), DirectoryConfig(paths[1], "Serie")
        ])
        self.route(self.dir_route(paths[0]), json.dumps([]), delay=0.4)
        self.route(self.dir_route(paths[1]), json.dumps([]))
        self.window.query_directories()
        self.assertTrue(wait_until(lambda: len(self.requests()) >= 1))
        self.window.cancel_query()
        self.assertIn("cancel", self.window.directory_status_label.text().lower())
        self.assertTrue(wait_until(lambda: not self.window.busy))
        # Solo se consultó el primer directorio; el lote se detuvo.
        self.assertEqual([r["path"] for r in self.requests()], [self.dir_route(paths[0])])
        self.assertEqual(self.window.directory_tables[paths[0]].rowCount(), 0)
        self.assertEqual(self.window.directory_tables[paths[1]].rowCount(), 0)

    def test_directory_failure_keeps_previous_rows(self):
        path = "/mnt/a"
        self.set_directories([DirectoryConfig(path, "Película")])
        self.route(self.dir_route(path), json.dumps([{"name": "Carpeta", "type": "dir"}]))
        self.window.query_directories()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertEqual(self.window.directory_tables[path].rowCount(), 1)
        self.route(self.dir_route(path), b"", status=500)
        self.window.query_directories()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertIn("Se mantienen", self.window.directory_status_label.text())
        self.assertEqual(self.window.directory_tables[path].rowCount(), 1)

    def test_failure_only_mentions_kept_rows_of_its_own_tab(self):
        directory_path = "/mnt/a"
        self.set_directories([DirectoryConfig(directory_path, "Película")])
        self.route(self.TORRENTS_PATH, self.TORRENTS_BODY)
        self.route(self.dir_route(directory_path), json.dumps([{"name": "Carpeta", "type": "dir"}]))
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.window.query_directories()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertEqual(self.window.torrents_table.rowCount(), 2)
        self.assertEqual(self.window.directory_tables[directory_path].rowCount(), 1)

        # Falla torrents: conserva sus filas y no toca la otra pestaña.
        self.route(self.TORRENTS_PATH, b"", status=403)
        directory_label_before = self.window.directory_status_label.text()
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertIn("Se mantienen", self.window.torrents_status_label.text())
        self.assertEqual(self.window.directory_status_label.text(), directory_label_before)
        self.assertEqual(self.window.directory_tables[directory_path].rowCount(), 1)
        self.assertEqual(self.window.torrents_table.rowCount(), 2)

        # Falla el directorio: no hay filas propias previas que conservar.
        torrents_label_before = self.window.torrents_status_label.text()
        self.window.directory_tables[directory_path].setRowCount(0)
        self.route(self.dir_route(directory_path), b"", status=500)
        self.window.query_directories()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertNotIn("Se mantienen", self.window.directory_status_label.text())
        self.assertIn("500", self.window.directory_status_label.text())
        self.assertEqual(self.window.torrents_status_label.text(), torrents_label_before)
        self.assertEqual(self.window.torrents_table.rowCount(), 2)
        self.assertEqual(self.window.directory_tables[directory_path].rowCount(), 0)

    def test_directory_batch_messages_stay_in_directory_tab_when_switching(self):
        path = "/mnt/a"
        self.set_directories([DirectoryConfig(path, "Película")])
        self.route(self.dir_route(path), json.dumps([{"name": "Serie", "type": "dir"}]), delay=0.2)
        torrents_before = self.window.torrents_status_label.text()
        self.window.remote_tabs.setCurrentIndex(0)
        self.window.query_directories()
        self.assertIn("Consultando", self.window.directory_status_label.text())
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertIn("1 entrada", self.window.directory_status_label.text())
        self.assertEqual(self.window.torrents_status_label.text(), torrents_before)
        self.assertEqual(self.window.remote_tabs.currentIndex(), 0)

    def test_directory_config_dialog_validates_and_returns_directories(self):
        from qbt.directory_dialog import DirectoryConfigDialog
        dialog = DirectoryConfigDialog([DirectoryConfig("/mnt/a", "Película")], self.window)
        self.assertEqual(dialog.table.rowCount(), 1)
        dialog._accept()
        self.assertEqual(dialog.directories(), [DirectoryConfig("/mnt/a", "Película")])

    def test_directory_config_dialog_rejects_invalid_path(self):
        from qbt.directory_dialog import DirectoryConfigDialog
        dialog = DirectoryConfigDialog([DirectoryConfig("relativa", "Película")], self.window)
        with mock.patch("qbt.directory_dialog.QMessageBox.warning") as warning:
            dialog._accept()
        self.assertIsNone(dialog.directories())
        self.assertEqual(warning.call_count, 1)

    def test_directory_dialog_add_row_opens_browser_and_inserts_chosen_path(self):
        from qbt.directory_dialog import DirectoryConfigDialog
        dialog = DirectoryConfigDialog([], self.window, browser_opener=lambda _path: "/elegida")
        dialog._add_row()
        self.assertEqual(dialog.table.rowCount(), 1)
        item = dialog.table.item(0, 0)
        assert item is not None
        self.assertEqual(item.text(), "/elegida")

    def test_directory_dialog_add_row_cancel_adds_nothing(self):
        from qbt.directory_dialog import DirectoryConfigDialog
        dialog = DirectoryConfigDialog([], self.window, browser_opener=lambda _path: None)
        dialog._add_row()
        self.assertEqual(dialog.table.rowCount(), 0)

    def test_directory_dialog_double_click_opens_browser_and_sets_path(self):
        from qbt.directory_dialog import DirectoryConfigDialog
        dialog = DirectoryConfigDialog(
            [DirectoryConfig("/vieja", "Película")], self.window,
            browser_opener=lambda path: "/nueva" if path == "/vieja" else None,
        )
        dialog._on_cell_double_clicked(0, 0)
        item = dialog.table.item(0, 0)
        assert item is not None
        self.assertEqual(item.text(), "/nueva")

    def test_connection_config_diagnostic_opens_the_import_log_without_network(self):
        # El registro sustituye a «Probar conexión»: no hay consulta de versión
        # ni duplicado del botón «Test conexión» de la ventana principal.
        self.route("/api/v2/app/version", "v5.3.0")
        self.window.directory_config_button.click()
        dialog = self.window._setup_dialog
        assert dialog is not None
        self.assertFalse(hasattr(dialog, "test_button"))
        self.assertFalse(hasattr(self.window, "import_log_button"))
        self.assertTrue(dialog.access_button.isEnabled())
        original = read_text(config_file(self.prefs.name))

        with mock.patch(
            "qbt.connection_dialog.ImportLogDialog.exec"
        ) as executed:
            dialog.diagnostic_button.click()

        executed.assert_called_once_with()
        self.assertEqual(self.requests(), [])
        self.assertFalse(self.window.busy)
        self.assertTrue(dialog.isVisible())
        self.assertEqual(read_text(config_file(self.prefs.name)), original)

    # --- consulta inicial y avisos agregados ---------------------------

    def test_startup_query_populates_torrents_and_directories(self):
        path = "/mnt/a"
        self.set_directories([DirectoryConfig(path, "Película")])
        self.route(self.TORRENTS_PATH, self.TORRENTS_BODY)
        self.route(self.MANIFEST_PATH, self.TORRENTS_BODY)
        self.route(self.dir_route(path), json.dumps([{"name": "Carpeta", "type": "dir"}]))
        self.route(self.dir_route(path + "/Carpeta"), "[]")
        self.window.startup_query()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertEqual(self.window.torrents_table.rowCount(), 2)
        self.assertEqual(self.window.directory_tables[path].rowCount(), 1)
        self.info_mock.assert_called_once()

    def test_startup_with_invalid_url_skips_query(self):
        self.window.url_edit.setText("ftp://servidor")
        self.window.startup_query()
        self.assertFalse(self.window.busy)
        self.assertEqual(self.requests(), [])

    def test_startup_query_without_supported_functions_reports_it_instead_of_an_empty_batch(self):
        # Un lote vacío no informa de nada: el arranque debe decir por qué no
        # se consultó, sin abrir el diálogo de progreso ni dejarlo vacío.
        from types import SimpleNamespace
        self.set_directories([])
        self.window._capabilities = SimpleNamespace(torrents=False, directories=False)
        with mock.patch("qbt.app.BatchProgressDialog") as dialog:
            self.window.startup_query()
        dialog.assert_not_called()
        self.assertFalse(self.window.busy)
        self.assertEqual(self.requests(), [])
        text = self.window.torrents_status_label.text()
        self.assertIn("no es compatible", text)
        self.assertIn("torrents", text)
        self.assertIn("directorios", text)

    def test_startup_query_without_torrent_support_or_directories_does_not_blame_the_api(self):
        # La falta de carpetas es una decisión del usuario, no una carencia de
        # la Web API: el aviso pide configurar una carpeta.
        from types import SimpleNamespace
        self.set_directories([])
        self.window._capabilities = SimpleNamespace(torrents=False, directories=True)
        with mock.patch("qbt.app.BatchProgressDialog") as dialog:
            self.window.startup_query()
        dialog.assert_not_called()
        text = self.window.torrents_status_label.text()
        self.assertIn("carpetas configuradas", text)
        self.assertIn("Configurar", text)
        self.assertNotIn("ni de directorios", text)
        self.assertNotIn("no es compatible con el listado de directorios", text)

    def test_manual_torrents_failure_shows_modal(self):
        self.route(self.TORRENTS_PATH, b"", status=403)
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.warning_mock.assert_called_once()
        self.assertIn("403", self.warning_mock.call_args.args[2])

    def test_manual_torrents_success_does_not_show_modal(self):
        self.route(self.TORRENTS_PATH, self.TORRENTS_BODY)
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.warning_mock.assert_not_called()
        self.info_mock.assert_not_called()

    def test_batch_failure_shows_aggregated_single_dialog(self):
        paths = ("/mnt/a", "/mnt/b")
        self.set_directories([
            DirectoryConfig(paths[0], "Película"), DirectoryConfig(paths[1], "Serie")
        ])
        self.route(self.dir_route(paths[0]), b"", status=500)
        self.route(self.dir_route(paths[1]), b"", status=500)
        self.window.query_directories()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        # Un solo diálogo propio, con ambas rutas y el error real de cada una.
        self.error_dialog_mock.assert_called_once()
        self.warning_mock.assert_not_called()
        _title, summary, details = self.window._last_issue
        self.assertIn("2", summary)
        for path in paths:
            self.assertIn(path, details)
        self.assertEqual(details.count("HTTP 500"), 2)

    # --- envío de torrents ---------------------------------------------

    def _import_included(self, name="DEMO.Serie.S02E01.torrent", byte=b"a"):
        source = Path(self.prefs.name) / name
        make_torrent(source, byte=byte)
        self.window.import_files([str(source)])
        return source

    def _extra_server(self):
        """Servidor qBittorrent adicional con su propia rutas y peticiones."""
        class ExtraServer(ThreadingHTTPServer):
            def __init__(self, address):
                super().__init__(address, _Handler)
                self.routes = {}
                self.requests = []
                self.lock = threading.Lock()

        server = ExtraServer(("127.0.0.1", 0))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        # Orden LIFO: shutdown → join → close.
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server, f"http://127.0.0.1:{server.server_port}"

    def test_same_file_sends_independently_to_two_servers(self):
        source = self._import_included()
        path = str(source.resolve())
        group = self.window.local_group
        catalog = group._catalog
        assert catalog is not None
        a_url = self.base_url

        # Destino propio en A.
        group._change(path, a_url, destination="/library/a-series")

        # La misma ruta local se importa de nuevo con B activo: la clave
        # (servidor, ruta) crea una revisión independiente, no reutiliza A.
        other, b_url = self._extra_server()
        other.routes["/api/v2/torrents/add"] = (200, b"Ok.", 0)
        self.window.url_edit.setText(b_url)
        self.set_directories([DirectoryConfig("/srv/b/series", "Serie")])
        self.window.import_files([path])
        group._change(path, b_url, destination="/srv/b/series/season-1")

        by_server = {r.server: r for r in catalog.list_records() if r.source == path}
        self.assertEqual(set(by_server), {a_url, b_url})
        self.assertTrue(by_server[a_url].included)
        self.assertTrue(by_server[b_url].included)
        self.assertEqual(by_server[a_url].destination, "/library/a-series")
        self.assertEqual(by_server[b_url].destination, "/srv/b/series/season-1")
        # El panel solo dibuja la fila del servidor activo (B).
        self.assertEqual(self.window.local_table.rowCount(), 1)
        combo = self.window.local_table.cellWidget(0, 5)
        assert isinstance(combo, QComboBox)
        self.assertEqual(combo.currentText(), "/srv/b/series/season-1")

        # Enviar a B no consume ni altera la revisión de A.
        with mock.patch("qbt.app.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: not self.window.busy))

        b_posts = [r for r in other.requests if r["method"] == "POST"]
        self.assertEqual(len(b_posts), 1)
        self.assertIn(b"DEMO.Serie.S02E01.torrent", b_posts[0]["body"])
        self.assertIn(b"/srv/b/series/season-1", b_posts[0]["body"])
        self.assertEqual([r for r in self.requests() if r["method"] == "POST"], [])
        after_b = {r.server: r for r in catalog.list_records() if r.source == path}
        self.assertFalse(after_b[b_url].included)
        self.assertTrue(after_b[a_url].included)
        b_history = {s.server: s for s in catalog.list_sends()}
        self.assertEqual(set(b_history), {b_url})
        self.assertEqual(b_history[b_url].destination, "/srv/b/series/season-1")
        self.assertEqual(b_history[b_url].result, "ok")

        # Volver a A: su fila sigue marcada y su destino es el de A, a pesar
        # de que la misma identidad ya se envió con éxito a B.
        self.window.url_edit.setText(a_url)
        self.set_directories([
            DirectoryConfig(path_, kind)
            for path_, kind in zip(DEFAULT_PATHS, ("Película", "Serie", "Libro"))
        ])
        self.assertEqual(self.window.local_table.rowCount(), 1)
        combo = self.window.local_table.cellWidget(0, 5)
        assert isinstance(combo, QComboBox)
        self.assertEqual(combo.currentText(), "/library/a-series")

        self.route("/api/v2/torrents/add", "Ok.")
        with mock.patch("qbt.app.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: not self.window.busy))

        a_posts = [r for r in self.requests() if r["method"] == "POST"]
        self.assertEqual(len(a_posts), 1)
        self.assertIn(b"DEMO.Serie.S02E01.torrent", a_posts[0]["body"])
        self.assertIn(b"/library/a-series", a_posts[0]["body"])
        self.assertEqual(len([r for r in other.requests if r["method"] == "POST"]), 1)
        final = {r.server: r for r in catalog.list_records() if r.source == path}
        self.assertFalse(final[a_url].included)
        self.assertFalse(final[b_url].included)
        self.assertEqual(len(catalog.list_sends()), 2)
        history = {s.server: s for s in catalog.list_sends()}
        self.assertEqual(set(history), {a_url, b_url})
        self.assertEqual(history[a_url].destination, "/library/a-series")
        self.assertEqual(history[b_url].destination, "/srv/b/series/season-1")
        self.assertEqual({s.result for s in history.values()}, {"ok"})

    def test_cached_external_identity_is_not_a_live_snapshot(self):
        source = Path(self.prefs.name) / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        panel = self.window.local_group
        catalog = panel._catalog
        assert catalog is not None
        key = read_torrent(source).info_hash_v1
        row = dict(hash=key, infohash_v1=key, name="Externo", save_path="/library/series/Real")
        self.assertTrue(catalog.inventory.store(self.base_url, [row]))
        catalog.inventory.fail(self.base_url, "sin acceso")
        self._add_from_dialog(source)
        record = panel._records[0]
        self.assertEqual(record.destination, row["save_path"])
        self.assertIsNone(panel._remote_present(record))
        self.assertTrue(panel._send_locked(record))
        self.assertFalse(record.included)
        combo = self.window.local_table.cellWidget(0, 5)
        assert combo is not None
        self.assertIn("anterior", combo.toolTip())
        self.assertEqual(self.requests(), [])

    def test_cached_episode_without_torrent_beats_history(self):
        source = Path(self.prefs.name) / "DEMO.Serie.S02E02.torrent"
        make_torrent(source, name="Nuevo.mkv")
        panel = self.window.local_group
        catalog = panel._catalog
        assert catalog is not None
        key = read_torrent(source).info_hash_v1
        catalog.remember_observed_location(self.base_url, key, None, "/library/series/Retirada")
        inv = catalog.inventory
        self.assertTrue(inv.store(self.base_url, []))
        self.assertTrue(inv.store(self.base_url, [dict(type="dir", name="Original")], "/library/series"))
        path = "/library/series/Original"
        self.assertTrue(inv.store(self.base_url, [dict(type="file", name="DEMO.Serie.S02E01.mkv", size=3)], path))
        self._add_from_dialog(source)
        record = panel._records[0]
        self.assertEqual(record.destination, path)
        panel._change(record.source, destination="/library/series/Manual")
        self._add_from_dialog(source)
        panel._change(record.source, title="Cambio")
        self.assertEqual(panel._records[0].destination, "/library/series/Manual")
        self.assertEqual(self.requests(), [])

    def test_add_button_and_edit_use_only_cached_storage(self):
        source = Path(self.prefs.name) / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        self.route(self.TORRENTS_PATH, "[]")
        for path in DEFAULT_PATHS:
            self.route(self.dir_route(path), "[]")
        self.route(self.dir_route("/library/series"), '[{"type":"dir","name":"DEMO-9"}]')
        self.route(self.dir_route("/library/series/DEMO-9"),
                   '[{"type":"file","name":"DEMO Serie","size":1}]')
        self.window.refresh_button.click()
        self.assertTrue(wait_until(lambda: not self.window.busy, timeout=30))
        before = len(self.requests())
        self.assertGreater(before, 0)
        self._add_from_dialog(source)
        panel = self.window.local_group
        record = panel._visible_records()[0]
        self.assertEqual(self.requests()[before:], [])
        self.assertEqual(record.destination, "/library/series/DEMO-9")
        self.assertEqual(record.confidence, "archivo")
        self.assertFalse(record.included)
        panel._change(record.source, title="Otro")
        self.assertEqual(panel._records[0].destination, record.destination)
        self.assertEqual(self.requests()[before:], [])
        combo = self.window.local_table.cellWidget(0, 5)
        assert combo is not None
        self.assertIn("estructura", combo.toolTip())

    def test_preflight_reads_independent_folders_concurrently_and_fresh(self):
        source = self._import_included()
        records = self.window.local_group._visible_records()
        tree = {}
        for root in DEFAULT_PATHS:
            tree[root] = [{"name": f"DEMO-{i}", "type": "dir"} for i in range(20)]
            tree.update({root + f"/DEMO-{i}": [] for i in range(20)})
        expected = "/library/series/DEMO-19"
        tree[expected] = [{"name": "DEMO Serie", "type": "file", "size": 1}]

        class DelayedClient:
            def __init__(self):
                self.lock = threading.Lock()
                self.calls = []
                self.active = self.peak = 0

            def torrents_info(self, include_files=False):
                self.include_files = include_files
                return []

            def directory_content(self, path, with_metadata=True):
                with self.lock:
                    self.calls.append(path)
                    self.active += 1
                    self.peak = max(self.peak, self.active)
                try:
                    time.sleep(.005)
                    return list(tree[path])
                finally:
                    with self.lock:
                        self.active -= 1

        with mock.patch.object(self.window, "_start_query") as start:
            self.window._start_review(records)
        client = DelayedClient()
        operation = start.call_args.args[0]
        result = operation(client)
        self.assertGreater(client.peak, 1, "La revisión serializa todas las lecturas de carpetas")
        self.assertLessEqual(client.peak, 8)
        self.assertTrue(client.include_files)
        self.assertCountEqual(client.calls, tree)
        self.assertEqual(len(client.calls), len(set(client.calls)))
        *_, locations, complete = result
        self.assertIs(complete, True)
        self.assertEqual(locations[str(source.resolve())], {expected})
        self.assertEqual(client.active, 0)
        # Una segunda revisión relee el árbol; no afirma completitud por caché.
        tree[expected] = []
        *_, locations, complete = operation(client)
        self.assertIs(complete, True)
        self.assertNotIn(str(source.resolve()), locations)
        self.assertEqual(len(client.calls), len(tree) * 2)

    def test_preflight_large_inventory_sends_only_after_confirmation(self):
        source = self._import_included()
        entries = [
            {"name": f"DEMO paquete remoto {i}", "infohash_v1": f"{i + 1:040x}",
             "files": [
                 {"name": f"DEMO/Carpeta de contenidos/archivo-{j:05d}.bin",
                  "size": j, "progress": 1, "priority": 1}
                 for j in range(1100)
             ]}
            for i in range(19)
        ]
        body = json.dumps(entries).encode("utf-8")
        self.assertGreater(len(body), 2_000_000)
        self.route("/api/v2/torrents/info?includeFiles=true", body)
        for path in DEFAULT_PATHS:
            self.route(self.dir_route(path), "[]")
        self.route("/api/v2/torrents/add", "Ok.")

        def confirm(*_args, **_kwargs):
            self.assertFalse(any(r["method"] == "POST" for r in self.requests()))
            return QMessageBox.StandardButton.Yes

        with mock.patch("qbt.app.QMessageBox.question", side_effect=confirm) as ask:
            self.window.send_button.click()
            self.assertTrue(wait_until(lambda: not self.window.busy))
            ask.assert_called_once()
        self.assertEqual(self.requests()[0]["path"], "/api/v2/torrents/info?includeFiles=true")
        posts = [r for r in self.requests() if r["method"] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["path"], "/api/v2/torrents/add")
        self.assertIn(source.read_bytes(), posts[0]["body"])
        self.assertNotIn("Servidor no comprobado", self.window.local_status_label.text())
        catalog = self.window.local_group._catalog
        assert catalog is not None
        self.assertEqual([send.result for send in catalog.list_sends()], ["ok"])

    def test_preflight_present_blocks_before_confirmation(self):
        self._import_included()
        record = self.window.local_group._records[0]
        self.route("/api/v2/torrents/info?includeFiles=true", json.dumps([
            {"name": record.title, "infohash_v1": record.info_hash_v1}
        ]))
        with mock.patch("qbt.app.QMessageBox.question", return_value=QMessageBox.StandardButton.No) as ask:
            self.window.send_button.click()
            self.assertTrue(wait_until(lambda: not self.window.busy))
            ask.assert_not_called()
        self.assertFalse(self.window.local_group.included_records())
        self.assertFalse(any(r["path"].endswith("/add") for r in self.requests()))

    def test_preflight_files_without_torrent_and_cancel(self):
        self._import_included()
        self.route("/api/v2/torrents/info?includeFiles=true", "[]")
        for path in DEFAULT_PATHS:
            entries = [{"type": "file", "name": "DEMO Serie", "size": 1}]
            self.route(self.dir_route(path), json.dumps(entries if path == "/library/series" else []))
        with mock.patch("qbt.app.QMessageBox.question", return_value=QMessageBox.StandardButton.No) as ask:
            self.window.send_button.click()
            self.assertTrue(wait_until(lambda: not self.window.busy))
            self.assertIn("/library/series/DEMO Serie", ask.call_args.args[2])
            self.assertIn("Integridad no comprobada", ask.call_args.args[2])
        self.assertFalse(any(r["path"].endswith("/add") for r in self.requests()))

    def test_preflight_partial_identity_stops_submission(self):
        self._import_included()
        self.route("/api/v2/torrents/info?includeFiles=true", '[{"name":"incompleto"}]')
        with mock.patch("qbt.app.QMessageBox.question", return_value=QMessageBox.StandardButton.No) as ask:
            self.window.send_button.click()
            self.assertTrue(wait_until(lambda: not self.window.busy))
            ask.assert_not_called()
        self.assertIn("no comprobado", self.window.local_status_label.text())

    def _refresh_then_add(self, source, *, reliable=True):
        self.route(self.TORRENTS_PATH, "[]" if reliable else "", status=200 if reliable else 500)
        self.window.refresh_button.click()
        self.assertTrue(wait_until(lambda: not self.window.busy, timeout=30))
        before = len(self.requests())
        self._add_from_dialog(source)
        self.assertEqual(self.requests()[before:], [])

    def test_cached_batch_distinguishes_partial_matches_and_keeps_manual_path(self):
        panel = self.window.local_group
        catalog = panel._catalog
        assert catalog is not None
        root = "/library/series"
        self.set_directories([DirectoryConfig(root, "Serie")])
        path = root + "/Real"
        remote = dict(hash="b" * 40, infohash_v1="b" * 40, name="DEMO.Serie.S02E10",
                      save_path=path, files=[dict(name="uno.mkv", size=1), dict(name="dos.mkv", size=2)])
        self.window._fill_torrents([remote])
        sources = [Path(self.prefs.name) / f"DEMO.Serie.S02E0{i}.torrent" for i in [1, 2]]
        make_torrent(sources[0], name="uno.mkv")
        make_torrent(sources[1], name="nuevo.mkv", byte=b"z")
        self.window.import_files(list(map(str, sources)))
        first, second = panel._visible_records()
        self.assertIn("coincidente", panel._review_note(first) or "")
        self.assertEqual(len(panel.included_records()), 2)
        self.assertEqual(second.destination, path)
        combo = self.window.local_table.cellWidget(1, 5)
        assert combo is not None
        self.assertIn("temporada", combo.toolTip())
        panel._choose_destination(second.source, self.base_url, path)
        self.assertEqual(panel._records[1].confidence, "manual")
        panel._change(second.source, title="Nuevo título")
        self.assertEqual(panel._records[1].destination, path)
        self.assertEqual(self.requests(), [])

    def test_cached_stale_branch_is_not_recovered_by_manual_index(self):
        root = "/library/series"
        self.set_directories([DirectoryConfig(root, "Serie")])
        self.route(self.TORRENTS_PATH, "[]")
        self.route(self.dir_route(root), '[{"type":"dir","name":"Old"}]')
        self.route(self.dir_route(root + "/Old"), '[{"type":"file","name":"Episode.mkv","size":1}]')
        self.window.refresh_button.click()
        self.assertTrue(wait_until(lambda: not self.window.busy, timeout=30))
        panel = self.window.local_group
        catalog = panel._catalog
        assert catalog is not None
        self.assertTrue(catalog.inventory.storage_index(self.base_url, (root,)).complete)
        catalog.inventory.fail(self.base_url, "inaccesible", root)
        source = Path(self.prefs.name) / "DEMO.Serie.S02E01.torrent"
        make_torrent(source, name="Episode.mkv")
        before = len(self.requests())
        self._add_from_dialog(source)
        self.assertEqual(self.requests()[before:], [])
        self.assertEqual(panel._records[0].destination, root)
        self.assertNotIn("Episode.mkv", panel._review_note(panel._records[0]) or "")

    def _add_from_dialog(self, source):
        with mock.patch("qbt.local_review.QFileDialog.getOpenFileNames",
                        return_value=([str(source)], "")):
            self.window.local_group.add_button.click()
        self.assertTrue(wait_until(lambda: not self.window.busy))

    def test_import_moved_iso_finds_file_without_post(self):
        source = Path(self.prefs.name) / "antiX-26 1 x64-core iso.torrent"
        name = "antiX-26.1_x64-core.iso"
        make_torrent(source, name=name)
        panel = self.window.local_group
        panel.import_files([str(source)])
        record = replace(panel._records[0], destination="/library/books")
        panel.record_send(record, self.base_url, "2026-01-01T10:00:00+00:00", "ok")
        assert panel._catalog is not None
        original = panel._catalog.list_sends()
        panel._catalog.clear()
        panel.refresh()
        self.window._fill_torrents([])
        for path in DEFAULT_PATHS:
            files = [{"type": "file", "name": name, "size": 1}]
            self.route(self.dir_route(path), json.dumps(files if path == "/library/movies" else []))
        self._refresh_then_add(source)
        table = self.window.local_table
        destination = table.cellWidget(0, 5)
        status, include, warnings = (table.item(0, col) for col in (6, 7, 8))
        assert isinstance(destination, QComboBox) and status and include and warnings
        self.assertEqual(destination.currentText(), "/library/movies")
        self.assertIn(name, warnings.text())
        self.assertIn("Integridad no comprobada", warnings.text())
        self.assertEqual(status.text(), "Enviado · ausente")
        self.assertEqual(include.checkState(), Qt.CheckState.Unchecked)
        self.assertTrue(include.flags() & Qt.ItemFlag.ItemIsEnabled)
        self.assertEqual(panel._catalog.list_sends(), original)
        self.assertFalse(any(r["method"] == "POST" for r in self.requests()))

    def test_episode_offers_matching_season_first_even_with_partial_index(self):
        root = "/library/series"
        series = root + "/Ejemplo"
        folders = [f"Ejemplo.S0{s}.1080p.WEB-DL.DDP.5.1.H264-DEMO" for s in (1, 2)]
        paths = [series + "/" + name for name in folders]
        episode = "Ejemplo.S01E01.1080p.WEB-DL.DDP.5.1.H264-DEMO.mkv"
        source = Path(self.prefs.name) / "[Demo][12345]Ejemplo.S01E01.1080p.WEB-DL.ESP-ENG.DD+.5.1.H.264.torrent"
        make_torrent(source, name=episode)
        self.set_directories([DirectoryConfig(root, "Serie"), DirectoryConfig("/otra", "Serie")])
        self.window._fill_torrents([dict(hash="f" * 40, name=folders[0], save_path=series,
                                         files=[dict(name=episode, size=1), dict(name="extra", size=2)])])
        self.route(self.dir_route(root), '[{"type":"dir","name":"Ejemplo"}]')
        self.route(self.dir_route(series), json.dumps([dict(type="dir", name=f) for f in reversed(folders)]))
        for path in paths:
            self.route(self.dir_route(path), json.dumps([dict(type="file", name=episode, size=1)]))
        self.route(self.dir_route("/otra"), "", status=500)
        self._refresh_then_add(source)
        panel = self.window.local_group
        combo = self.window.local_table.cellWidget(0, 5)
        assert isinstance(combo, QComboBox)
        self.assertEqual(combo.currentText(), "")
        self.assertEqual([combo.itemText(i) for i in range(2)], paths)
        editor = combo.lineEdit()
        assert editor is not None
        self.assertIn("S01", editor.placeholderText())
        self.assertNotIn(paths[0], panel._destination_models["Serie"].stringList())
        record = panel._records[0]
        self.assertEqual(panel._row_paths(replace(record, season=2))[0], tuple(reversed(paths)))
        self.assertEqual(panel._row_paths(replace(record, title="Otra"))[1], "")
        self.assertEqual(panel._row_paths(replace(record, source="otro.torrent"))[0], ())
        self.assertFalse(panel._records[0].included)
        combo.setCurrentIndex(0)
        combo.activated.emit(0)
        self.assertEqual(panel._records[0].destination, paths[0])
        self.assertEqual(panel._records[0].confidence, "manual")
        self.window._fill_torrents([])
        self.assertEqual(combo.currentText(), paths[0])
        self.assertEqual(combo.findText(paths[1]), -1)
        self.assertFalse(any(r["method"] == "POST" for r in self.requests()))

    def test_storage_refresh_rechecks_warnings_without_overwriting_destination(self):
        source = Path(self.prefs.name) / "DEMO.Serie.S02E01.torrent"
        make_torrent(source, name="Episode.mkv")
        self.set_directories([DirectoryConfig("/series", "Serie")])
        self.route(self.TORRENTS_PATH, "[]")
        self.route(self.dir_route("/series"), '[{"type":"dir","name":"Show"}]')
        self.route(self.dir_route("/series/Show"), '[{"type":"file","name":"Episode.mkv","size":1}]')
        self.window._fill_torrents([])
        self._refresh_then_add(source)
        panel = self.window.local_group
        before = panel._records[0]
        self.assertIn("Episode.mkv", panel._review_note(before) or "")
        self.route(self.dir_route("/series/Show"), "[]")
        self.window.refresh_button.click()
        self.assertTrue(wait_until(lambda: not self.window.busy, timeout=30))
        self.assertNotIn("Episode.mkv", panel._review_note(before) or "")
        self.assertEqual(panel._records[0].destination, before.destination)
        index = self.window._recursive_index
        assert index is not None
        self.assertEqual(index.entries["/series"][0]["name"], "Show")

    def test_add_reads_cached_files_and_never_chooses_between_copies(self):
        source = Path(self.prefs.name) / "DEMO.Serie.S02E01.torrent"
        make_torrent(source, name="Episode.mkv")
        self.window._fill_torrents([])
        for path in DEFAULT_PATHS:
            self.route(self.dir_route(path), '[{"type":"file","name":"Episode.mkv","size":1}]')
        self._refresh_then_add(source)
        row = self.window.local_group._records[0]
        self.assertFalse(row.included)
        self.assertFalse(row.destination)
        warning = self.window.local_table.item(0, 8)
        assert warning is not None
        self.assertIn("Varias ubicaciones", warning.text())
        self.assertIn("/library/series", warning.text())
        panel = self.window.local_group
        panel._change(row.source, title="Nueva clasificación")
        self.assertFalse(panel._records[0].destination)

    def test_add_partial_inventory_does_not_guess_even_with_one_match(self):
        source = Path(self.prefs.name) / "DEMO.Serie.S02E01.torrent"
        make_torrent(source, name="Episode.mkv")
        self.window._fill_torrents([])
        self.route(self.dir_route("/library/series"), '[{"type":"file","name":"Episode.mkv","size":1}]')
        self._refresh_then_add(source)
        row = self.window.local_group._records[0]
        warning = self.window.local_table.item(0, 8)
        assert warning is not None
        self.assertIn("no comprobado", warning.text())
        self.assertIn("Episode.mkv", warning.text())
        self.assertFalse(row.included)
        self.assertFalse(row.destination)

    def test_import_failure_relocks_previously_absent_record(self):
        original = self._select_audited()
        self.route(self.TORRENTS_PATH, "", status=500)
        self.window.refresh_all()
        self.assertTrue(wait_until(lambda: not self.window.busy, timeout=15))
        self._add_from_dialog(original[0].source)
        panel = self.window.local_group
        self.assertFalse(panel.included_records())
        self.assertTrue(panel._send_locked(panel._records[0]))
        warning = self.window.local_table.item(0, 8)
        assert warning is not None
        self.assertIn("no comprobado", warning.text())

    def test_import_ambiguous_remote_identity_keeps_recovery_locked(self):
        original = self._select_audited()
        self.route(self.TORRENTS_PATH, json.dumps([
            {"name": "Incompleto", "infohash_v1": "b" * 40, "infohash_v2": "bad"},
        ]))
        self.window.refresh_all()
        self.assertTrue(wait_until(lambda: not self.window.busy, timeout=15))
        self._add_from_dialog(original[0].source)
        panel = self.window.local_group
        self.assertEqual(panel.status(panel._records[0]), "Sin comprobar")
        self.assertTrue(panel._send_locked(panel._records[0]))

    def test_automatic_suggestion_is_not_reused_when_file_disappears(self):
        source = Path(self.prefs.name) / "antiX.torrent"
        make_torrent(source, name="antiX.iso")
        self.window._fill_torrents([])
        for path in DEFAULT_PATHS:
            self.route(self.dir_route(path), "[]")
        route = self.dir_route("/library/movies")
        self.route(route, '[{"type":"file","name":"antiX.iso","size":1}]')
        self._refresh_then_add(source)
        panel = self.window.local_group
        self.assertEqual(panel._records[0].destination, "/library/movies")
        self.assertFalse(panel._records[0].included)
        panel._change(panel._records[0].source, included=True)
        self.route(route, "[]")
        self.route(self.MANIFEST_PATH, "[]")
        with mock.patch("qbt.app.QMessageBox.question", return_value=QMessageBox.StandardButton.No) as ask:
            self.window.send_button.click()
            self.assertTrue(wait_until(lambda: not self.window.busy))
            ask.assert_not_called()
        self.assertFalse(panel._records[0].destination)
        self.assertFalse(panel.included_records())

    def _select_audited(self):
        self._import_included()
        panel = self.window.local_group
        record = panel._records[0]
        panel.record_send(record, self.base_url, "2026-01-01T10:00:00+00:00", "ok")
        self.window._fill_torrents([])
        checkbox = self.window.local_table.item(0, 7)
        assert checkbox is not None
        checkbox.setCheckState(Qt.CheckState.Checked)
        self.assertEqual(len(panel.included_records()), 1)
        self.route(self.TORRENTS_PATH, "[]")
        self.route("/api/v2/torrents/info?includeFiles=true", "[]")
        for path in DEFAULT_PATHS:
            self.route(self.dir_route(path), "[]")
        assert panel._catalog is not None
        return panel._catalog.list_sends()

    def test_normal_button_no_post_if_absent_torrent_returns_after_confirmation(self):
        original = self._select_audited()
        panel = self.window.local_group
        def confirm(*_args):
            self.route(self.TORRENTS_PATH, json.dumps([{
                "name": "Regresó", "infohash_v1": original[0].info_hash_v1,
            }]))
            return QMessageBox.StandardButton.Yes

        with mock.patch("qbt.app.QMessageBox.question", side_effect=confirm) as ask, \
             mock.patch.object(self.window, "_show_issue_dialog"):
            self.window.send_button.click()
            self.assertTrue(wait_until(lambda: not self.window.busy))
            ask.assert_called_once()
        assert panel._catalog is not None
        self.assertIn(original[0], panel._catalog.list_sends())
        self.assertFalse(any(r["method"] == "POST" for r in self.requests()))
        self.assertFalse(panel.included_records())

    def test_add_found_files_but_incomplete_identity_is_not_sendable(self):
        source = Path(self.prefs.name) / "antiX.torrent"
        make_torrent(source, name="antiX.iso")
        self.route("/api/v2/torrents/info?includeFiles=true", '[{"name":"Sin hash"}]')
        for path in DEFAULT_PATHS:
            self.route(self.dir_route(path), "[]")
        self.route(self.dir_route("/library/movies"), '[{"type":"file","name":"antiX.iso","size":1}]')
        self._refresh_then_add(source, reliable=False)
        panel = self.window.local_group
        record = panel._records[0]
        self.assertFalse(record.included)
        self.assertTrue(panel._send_locked(record))
        warning = self.window.local_table.item(0, 8)
        assert warning is not None
        self.assertIn("antiX.iso", warning.text())
        self.assertIn("no comprobado", warning.text())

    def test_recover_requires_explicit_confirmation(self):
        original = self._select_audited()
        assert self.window.local_group._catalog is not None
        self.assertFalse(hasattr(self.window, "recover_button"))
        with mock.patch("qbt.app.QMessageBox.question", return_value=QMessageBox.StandardButton.No) as ask:
            self.window.send_button.click()
            self.assertTrue(wait_until(lambda: not self.window.busy))
            ask.assert_called_once()
            self.assertIn("detenido", ask.call_args.args[2])
            self.assertEqual(ask.call_args.args[-1], QMessageBox.StandardButton.No)
        self.assertEqual(self.window.local_group._catalog.list_sends(), original)
        self.assertFalse(any(r["path"].endswith("/add") for r in self.requests()))

    def test_preflight_failure_reports_reason_without_sending(self):
        self._import_included()
        self.route("/api/v2/torrents/info?includeFiles=true", "", status=500)
        self.window.send_button.click()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertIn("500", self.window.local_status_label.text())
        self.assertIn("no comprobado", self.window.local_status_label.text())
        self.assertFalse(any(r["path"].endswith("/add") for r in self.requests()))

    def test_recovery_appends_distinct_audit_without_editing_record(self):
        original = self._select_audited()
        panel = self.window.local_group
        record = panel._records[0]
        dest = "/library/series/otra"
        self.route("/api/v2/app/webapiVersion", "2.11.8")
        self.route("/api/v2/torrents/add", "Ok.")
        send = _Handler.do_POST

        def add(handler):
            if handler.path == "/api/v2/torrents/add":
                self.route(self.TORRENTS_PATH, json.dumps([{
                    "name": record.title, "infohash_v1": record.info_hash_v1,
                    "hash": record.info_hash_v1, "state": "stoppedDL", "save_path": dest,
                }]))
            send(handler)

        panel._change(record.source, destination=dest)
        self.window.local_group.force_start_check.setChecked(True)
        with mock.patch.object(_Handler, "do_POST", add), \
             mock.patch("qbt.app.QMessageBox.information"), \
             mock.patch("qbt.app.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
            self.window.send_button.click()
            self.assertTrue(wait_until(lambda: not self.window.busy))
        assert panel._catalog is not None
        history = panel._catalog.list_sends()
        self.assertEqual(len(history), 2, self.window.local_status_label.text())
        self.assertIn(original[0], history)
        latest = next(item for item in history if item != original[0])
        self.assertEqual((latest.destination, latest.result), (dest, "ok"))
        self.assertIn("Reenvío", latest.message)
        updated = panel.current_record(record.source, record.server)
        assert updated is not None
        self.assertFalse(updated.included)
        posts = [r for r in self.requests() if r["path"].endswith("/add")]
        self.assertEqual(len(posts), 1)
        self.assertIn(b'name="stopped"\r\n\r\ntrue', posts[0]["body"])
        self.assertIn(b'name="forced"\r\n\r\nfalse', posts[0]["body"])

    def test_send_posts_torrent_and_records_history(self):
        self._import_included()
        self.assertEqual(self.window.local_table.item(0, 7).checkState(), Qt.Checked)
        self.route("/api/v2/torrents/add", "Ok.")
        with mock.patch("qbt.app.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: not self.window.busy))

        posts = [r for r in self.requests() if r["method"] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["path"], "/api/v2/torrents/add")
        self.assertIn(b"DEMO.Serie.S02E01.torrent", posts[0]["body"])
        self.assertIn(b"/library/series", posts[0]["body"])
        self.assertIn(b'name="autoTMM"', posts[0]["body"])
        # Sin la preferencia no se añade ningún campo de la API 2.11.4.
        self.assertNotIn(b'name="forced"', posts[0]["body"])
        self.assertNotIn(b'name="stopped"', posts[0]["body"])
        sends = self.window.local_group._catalog.list_sends()
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0].result, "ok")
        self.assertEqual(sends[0].title, "DEMO Serie")
        self.assertEqual(sends[0].destination, "/library/series")
        self.assertEqual(sends[0].server, self.base_url)
        self.info_mock.assert_called_once()
        # La fila queda desmarcada tras auditar el éxito, para no reenviarla.
        self.assertEqual(self.window.local_table.item(0, 7).checkState(), Qt.Unchecked)
        self.assertFalse(self.window.local_group._records[0].included)
        # Un «Ok.» del POST no prueba la identidad resultante en el servidor:
        # el estado no puede afirmar presencia hasta una consulta completa.
        status = self.window.local_table.item(0, 6)
        assert status is not None
        self.assertEqual(status.text(), "Sin comprobar")
        self.assertFalse(status.flags() & Qt.ItemIsEditable)
        self.assertTrue(self.window.local_table.item(0, 2).flags() & Qt.ItemIsEditable)
        self.assertFalse(self.window.local_table.item(0, 7).flags() & Qt.ItemIsEnabled)

    def test_send_verifies_add_and_records_effective_path(self):
        self._import_included()
        panel = self.window.local_group
        record = panel._records[0]
        dest = "/library/series/verificada"
        self.route("/api/v2/torrents/add", "Ok.")
        send = _Handler.do_POST

        def add(handler):
            if handler.path == "/api/v2/torrents/add":
                # Tras el POST, el servidor declara el torrent añadido en la
                # consulta filtrada por identidad.
                self.route(
                    f"/api/v2/torrents/info?includeFiles=false&hashes={record.info_hash_v1}",
                    json.dumps([{
                        "name": record.title,
                        "infohash_v1": record.info_hash_v1,
                        "hash": record.info_hash_v1,
                        "state": "downloading",
                        "save_path": dest,
                    }]),
                )
            send(handler)

        with mock.patch.object(_Handler, "do_POST", add), \
             mock.patch("qbt.app.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: not self.window.busy))

        posts = [r for r in self.requests() if r["path"] == "/api/v2/torrents/add"]
        self.assertEqual(len(posts), 1)
        catalog = panel._catalog
        assert catalog is not None
        latest = catalog.list_sends()[-1]
        self.assertEqual(latest.result, "ok")
        self.assertIn("Alta comprobada", latest.message)
        self.assertEqual(
            catalog.last_observed_location(
                self.base_url, record.info_hash_v1, record.info_hash_v2
            ),
            dest,
        )
        # La caché del inventario incorpora el torrent: la siguiente propuesta
        # lo ve sin esperar a «Actualizar».
        self.assertIsNotNone(
            catalog.inventory.match(
                self.base_url, record.info_hash_v1, record.info_hash_v2
            )
        )

    def test_send_skips_when_identity_appears_between_review_and_post(self):
        self._import_included()
        panel = self.window.local_group
        record = panel._records[0]
        self.route("/api/v2/torrents/add", "Ok.")
        self.route(
            f"/api/v2/torrents/info?includeFiles=false&hashes={record.info_hash_v1}",
            json.dumps([{
                "name": record.title,
                "infohash_v1": record.info_hash_v1,
                "hash": record.info_hash_v1,
                "state": "downloading",
                "save_path": "/library/series",
            }]),
        )
        with mock.patch("qbt.app.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: not self.window.busy))

        # El duplicado detectado antes del POST impide una segunda alta.
        self.assertFalse(any(
            r["path"] == "/api/v2/torrents/add" for r in self.requests()
        ))
        catalog = panel._catalog
        assert catalog is not None
        latest = catalog.list_sends()[-1]
        self.assertEqual(latest.result, "error")
        self.assertIn("presente", latest.message)

    def test_send_force_start_warns_in_confirmation_and_posts_forced_true(self):
        self.window.local_group.force_start_check.setChecked(True)
        self._import_included()
        self.route("/api/v2/app/webapiVersion", "2.11.4")
        self.route("/api/v2/torrents/add", "Ok.")
        with mock.patch(
            "qbt.app.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ) as question:
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: not self.window.busy))

        # La confirmación advierte del alcance antes de enviar nada: la marcha
        # forzada ignora la cola y los límites de ratio/tiempo de siembra, no
        # los límites de velocidad.
        self.assertEqual(question.call_args[0][1], "Enviar a qBitTorrent")
        self.assertEqual(question.call_args[0][1], self.window.send_button.text())
        prompt = question.call_args[0][2]
        expected_warning = (
            "«Forzar inicio» está activado.\n\n"
            "qBitTorrent ignorará la cola y los límites de ratio y de tiempo de "
            "siembra, por lo que pueden compartir indefinidamente; no ignora "
            "los límites de velocidad."
        )
        self.assertIn(expected_warning, prompt)
        self.assertNotIn("ATENCIÓN:", prompt)
        self.assertNotIn("si no la admite, ese torrent no se envía", prompt)

        posts = [r for r in self.requests() if r["method"] == "POST"]
        self.assertEqual(len(posts), 1)
        body = posts[0]["body"]
        self.assertIn(b'name="forced"\r\n\r\ntrue\r\n', body)
        self.assertIn(b'name="stopped"\r\n\r\nfalse\r\n', body)
        catalog = self.window.local_group._catalog
        assert catalog is not None
        self.assertEqual([s.result for s in catalog.list_sends()], ["ok"])
        # El éxito solo afirma que se solicitó el inicio forzado: la
        # aplicación no comprueba el estado resultante en el servidor.
        self.assertIn(
            "Enviado; inicio forzado solicitado",
            self.window.local_status_label.text(),
        )
        # La fila enviada deja de estar incluida; no se reenvía.
        included = self.window.local_table.item(0, 7)
        assert included is not None
        self.assertEqual(included.checkState(), Qt.CheckState.Unchecked)

    def test_send_force_start_is_snapshotted_at_confirmation(self):
        self.window.local_group.force_start_check.setChecked(True)
        self._import_included()
        self.route("/api/v2/app/webapiVersion", "2.11.4")
        self.route("/api/v2/torrents/add", "Ok.")
        window = self.window

        def confirm_and_disable(*_args, **_kwargs):
            # Cambiar la preferencia con la confirmación ya abierta no debe
            # convertir el lote aprobado en un envío sin forzar.
            window.local_group.force_start_check.setChecked(False)
            return QMessageBox.StandardButton.Yes

        with mock.patch("qbt.app.QMessageBox.question",
                        side_effect=confirm_and_disable):
            window._send_torrents()
            self.assertTrue(wait_until(lambda: not window.busy))

        posts = [r for r in self.requests() if r["method"] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertIn(b'name="forced"\r\n\r\ntrue\r\n', posts[0]["body"])

    def test_send_force_start_without_server_support_sends_normally_and_warns(self):
        self.window.local_group.force_start_check.setChecked(True)
        self._import_included()
        self.route("/api/v2/app/webapiVersion", "2.11.2")
        self.route("/api/v2/torrents/add", "Ok.")
        with mock.patch("qbt.app.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: not self.window.busy))

        posts = [r for r in self.requests() if r["method"] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertNotIn(b'name="forced"', posts[0]["body"])
        self.assertNotIn(b'name="stopped"', posts[0]["body"])
        catalog = self.window.local_group._catalog
        assert catalog is not None
        sends = catalog.list_sends()
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0].result, "ok")
        self.assertEqual(self.window.local_group._records[0].included, False)
        self.assertIn("no ha podido configurarse en el servidor", sends[0].message)
        self.assertIn("versión Web API no lo permite", sends[0].message)
        self.info_mock.assert_called_once()
        _parent, title, text = self.info_mock.call_args.args
        self.assertEqual(title, "Envío realizado")
        self.assertIn("1 archivo enviado.", text)
        self.assertIn(
            "«Forzar inicio» está activado pero no ha podido configurarse "
            "en el servidor, la actual versión Web API no lo permite.",
            text,
        )
        self.assertIn("- DEMO Serie", text)
        self.assertIn("no ha podido configurarse", self.window.local_status_label.text())

    def test_send_force_start_uses_server_version_even_if_cached_capabilities_are_old(self):
        self.window.local_group.force_start_check.setChecked(True)
        # La capacidad comprobada antes decía 5.0.3, pero el servidor se
        # actualizó bajo la misma URL: el precheck obsoleto no debe bloquear.
        self.window._capabilities = ServerCapabilities(
            version="5.0.3", webapi_version="2.11.2",
            torrents=True, directories=False, force_start=False,
        )
        self._import_included()
        self.route("/api/v2/app/webapiVersion", "2.11.4")
        self.route("/api/v2/torrents/add", "Ok.")
        with mock.patch(
            "qbt.app.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ) as question:
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: not self.window.busy))

        question.assert_called_once()
        posts = [r for r in self.requests() if r["method"] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertIn(b'name="forced"\r\n\r\ntrue\r\n', posts[0]["body"])
        self.assertIn(
            "Enviado; inicio forzado solicitado",
            self.window.local_status_label.text(),
        )

    def test_send_force_start_rechecks_server_version_even_if_cached_capabilities_are_new(self):
        self.window.local_group.force_start_check.setChecked(True)
        # La capacidad cacheada decía 2.11.4, pero bajo la misma URL el
        # servidor pasó a 2.11.2, que ignora `forced` en silencio.
        self.window._capabilities = ServerCapabilities(
            version="5.1.0", webapi_version="2.11.4",
            torrents=True, directories=True, force_start=True,
        )
        self._import_included()
        self.route("/api/v2/app/webapiVersion", "2.11.2")
        self.route("/api/v2/torrents/add", "Ok.")
        with mock.patch("qbt.app.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: not self.window.busy))

        self.assertEqual(
            [r["path"] for r in self.requests()
             if r["method"] == "GET" and r["path"].startswith("/api/v2/app/webapiVersion")],
            ["/api/v2/app/webapiVersion"],
        )
        posts = [r for r in self.requests() if r["method"] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertNotIn(b'name="forced"', posts[0]["body"])
        self.assertNotIn(b'name="stopped"', posts[0]["body"])
        catalog = self.window.local_group._catalog
        assert catalog is not None
        sends = catalog.list_sends()
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0].result, "ok")
        self.assertIn("versión Web API no lo permite", sends[0].message)
        self.assertFalse(self.window.local_group._records[0].included)
        self.assertIn("no ha podido configurarse", self.window.local_status_label.text())

    def test_send_force_start_auth_failure_before_post_sends_nothing(self):
        self.window.local_group.force_start_check.setChecked(True)
        self._import_included()
        self.route("/api/v2/app/webapiVersion", b"", status=401)
        self.route("/api/v2/torrents/add", "Ok.")
        with mock.patch("qbt.app.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: not self.window.busy))

        self.assertEqual(
            [r for r in self.requests() if r["method"] == "POST"], []
        )
        self.assertTrue(self.window.local_group._records[0].included)
        self.assertIn("Error", self.window.local_status_label.text())

    def test_send_force_start_queries_version_before_each_sequential_post(self):
        self.window.local_group.force_start_check.setChecked(True)
        self._import_included()
        self._import_included("DEMO.Serie.S02E02.torrent", byte=b"b")
        self.route("/api/v2/app/webapiVersion", "2.11.4")
        self.route("/api/v2/torrents/add", "Ok.")
        with mock.patch("qbt.app.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: not self.window.busy))

        paths = [r["path"] for r in self.requests() if r["method"] == "GET"]
        # Una comprobación fresca por cada POST forzado del lote secuencial.
        self.assertEqual(paths.count("/api/v2/app/webapiVersion"), 2)
        posts = [r for r in self.requests() if r["method"] == "POST"]
        self.assertEqual(len(posts), 2)
        for post in posts:
            self.assertIn(b'name="forced"\r\n\r\ntrue\r\n', post["body"])

    def test_sent_row_keeps_audited_destination_in_tooltip_and_shows_current_catalog(self):
        # El POST viaja al destino aprobado; las correcciones y observaciones
        # posteriores se muestran sin reescribir esa evidencia histórica.
        source = self._import_included()
        catalog = self.window.local_group._catalog
        assert catalog is not None
        approved = catalog.list_records()[0]
        identity = read_torrent(source)
        self.assertEqual(approved.destination, "/library/series")
        self.route("/api/v2/torrents/add", "Ok.", delay=0.5)
        with mock.patch("qbt.app.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: any(
                request["method"] == "POST" for request in self.requests()
            )))
            catalog.save(replace(approved, destination="/library/peliculas"))
            self.assertTrue(wait_until(lambda: not self.window.busy, timeout=5.0))

        sends = catalog.list_sends()
        self.assertEqual([send.result for send in sends], ["ok"])
        self.assertEqual(sends[0].destination, "/library/series")
        # El cambio ajeno se conserva en el catálogo.
        self.assertEqual(catalog.list_records()[0].destination, "/library/peliculas")

        destination = self.window.local_table.cellWidget(0, 5)
        self.assertIsInstance(destination, QComboBox)
        assert isinstance(destination, QComboBox)
        self.assertEqual(destination.currentText(), "/library/peliculas")
        self.assertIn("/library/series", destination.toolTip())
        self.assertIn("/library/peliculas", destination.toolTip())

        # La consulta posterior refleja la nueva ubicación del servidor.
        self.route(self.TORRENTS_PATH, json.dumps([
            {"hash": identity.info_hash_v1, "name": "DEMO Serie", "state": "pausedUP",
             "progress": 1.0, "save_path": "/library/series/Movida"},
        ]))
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        destination = self.window.local_table.cellWidget(0, 5)
        assert isinstance(destination, QComboBox)
        self.assertEqual(destination.currentText(), "/library/series/Movida")
        self.assertEqual(catalog.list_records()[0].destination, "/library/series/Movida")
        self.assertEqual(catalog.list_sends()[0].destination, "/library/series")
        self.assertEqual(len([r for r in self.requests() if r["method"] == "POST"]), 1)

    def test_unrecorded_success_is_not_presented_as_an_audited_send(self):
        # El servidor aceptó el POST, pero el historial no se pudo escribir.
        # Al confirmarse la presencia no debe mostrarse como «Enviado» sin más:
        # se aclara que falta la auditoría.
        source = self._import_included()
        identity = read_torrent(source)
        catalog = self.window.local_group._catalog
        assert catalog is not None
        self.route("/api/v2/torrents/add", "Ok.")
        with mock.patch.object(catalog, "record_send",
                               side_effect=CatalogError("disco lleno")):
            with mock.patch("qbt.app.QMessageBox.question",
                            return_value=QMessageBox.StandardButton.Yes):
                self.window._send_torrents()
                self.assertTrue(wait_until(lambda: not self.window.busy))

        self.assertEqual(catalog.list_sends(), [])
        self.route(self.TORRENTS_PATH, json.dumps([
            {"hash": identity.info_hash_v1, "name": "DEMO Serie", "state": "pausedUP",
             "progress": 1.0, "save_path": "/library/series"},
        ]))
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: not self.window.busy))

        status_item = self.window.local_table.item(0, 6)
        assert status_item is not None
        self.assertEqual(status_item.text(), "Enviado · presente (no registrado)")
        self.assertIn("no se pudo guardar", status_item.toolTip().lower())

    def test_batch_reports_send_blocked_after_confirmation_instead_of_skipping_silently(self):
        source = self._import_included()
        catalog = self.window.local_group._catalog
        assert catalog is not None
        self.route("/api/v2/torrents/add", "Ok.")
        with mock.patch.object(self.window.local_group, "send_blocked",
                               return_value=True):
            with mock.patch("qbt.app.QMessageBox.question",
                            return_value=QMessageBox.StandardButton.Yes):
                self.window._send_torrents()
                self.assertTrue(wait_until(lambda: not self.window.busy))

        self.assertEqual([r for r in self.requests() if r["method"] == "POST"], [])
        self.assertEqual(catalog.list_sends(), [])
        self.info_mock.assert_called_once()
        text = self.info_mock.call_args.args[2]
        self.assertIn("No se envió", text)
        self.assertIn(source.name, text)
        self.assertIn("no se pudo confirmar", text)

    def test_all_rows_unchecked_after_confirmation_reports_the_reason(self):
        source = self._import_included()
        catalog = self.window.local_group._catalog
        assert catalog is not None

        def uncheck_only(*_args, **_kwargs):
            catalog.clear_included(str(source.resolve()), self.base_url)
            return QMessageBox.StandardButton.Yes

        with mock.patch("qbt.app.QMessageBox.question", side_effect=uncheck_only):
            self.window._send_torrents()

        self.assertEqual([r for r in self.requests() if r["method"] == "POST"], [])
        self.assertEqual(catalog.list_sends(), [])
        self.info_mock.assert_not_called()
        text = self.window.local_status_label.text()
        self.assertIn("No se envió ninguno", text)
        self.assertIn(source.name, text)
        self.assertIn("desmarcó", text)

    def test_batch_reports_row_unchecked_by_another_window_after_confirmation(self):
        first = self._import_included()
        second = self._import_included("DEMO.Serie.S02E02.torrent", byte=b"b")
        catalog = self.window.local_group._catalog
        assert catalog is not None
        self.route("/api/v2/torrents/add", "Ok.")

        def uncheck_second(*_args, **_kwargs):
            catalog.clear_included(str(second.resolve()), self.base_url)
            return QMessageBox.StandardButton.Yes

        with mock.patch("qbt.app.QMessageBox.question", side_effect=uncheck_second):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: not self.window.busy))

        posts = [r for r in self.requests() if r["method"] == "POST"]
        self.assertEqual(len(posts), 1)
        sends = catalog.list_sends()
        self.assertEqual([send.result for send in sends], ["ok"])
        self.assertEqual(sends[0].source, str(first.resolve()))
        # La fila desmarcada por la otra ventana no desaparece del informe.
        self.info_mock.assert_called_once()
        text = self.info_mock.call_args.args[2]
        self.assertIn("No se envió", text)
        self.assertIn(second.name, text)
        self.assertIn("desmarcó", text)

    def test_batch_reports_record_that_disappears_after_confirmation(self):
        source = self._import_included()
        catalog = self.window.local_group._catalog
        assert catalog is not None
        self.route("/api/v2/torrents/add", "Ok.")
        with mock.patch.object(self.window.local_group, "current_record",
                               return_value=None):
            with mock.patch("qbt.app.QMessageBox.question",
                            return_value=QMessageBox.StandardButton.Yes):
                self.window._send_torrents()
                self.assertTrue(wait_until(lambda: not self.window.busy))

        self.assertEqual([r for r in self.requests() if r["method"] == "POST"], [])
        self.assertEqual(catalog.list_sends(), [])
        self.info_mock.assert_called_once()
        text = self.info_mock.call_args.args[2]
        self.assertIn("No se envió", text)
        self.assertIn(source.name, text)
        self.assertIn("no se pudo leer", text)

    def test_cancelled_batch_reports_how_many_elements_were_not_attempted(self):
        paths = ("/mnt/a", "/mnt/b")
        self.set_directories([
            DirectoryConfig(paths[0], "Película"), DirectoryConfig(paths[1], "Serie")
        ])
        self.route(self.dir_route(paths[0]), json.dumps([]), delay=0.4)
        self.route(self.dir_route(paths[1]), json.dumps([]))
        self.window.query_directories()
        self.assertTrue(wait_until(lambda: len(self.requests()) >= 1))
        self.window.cancel_query()
        self.assertTrue(wait_until(lambda: not self.window.busy))

        text = self.window.directory_status_label.text()
        self.assertIn("Lote cancelado", text)
        self.assertIn("sin intentar", text)

    def test_only_a_complete_remote_query_confirms_sent_presence_or_absence(self):
        source = self._import_included()
        identity = read_torrent(source)

        def status_text():
            item = self.window.local_table.item(0, 6)
            assert item is not None
            return item.text()

        # Una consulta completa previa (vacía) demuestra ausencia antes de enviar.
        self.route(self.TORRENTS_PATH, "[]")
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertEqual(status_text(), "Pendiente")

        self.route("/api/v2/torrents/add", "Ok.")
        with mock.patch("qbt.app.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: not self.window.busy))
        # La fotografía es anterior al envío: ya no puede afirmar ausencia.
        self.assertEqual(status_text(), "Sin comprobar")

        self.route(self.TORRENTS_PATH, json.dumps([
            {"hash": identity.info_hash_v1, "name": "DEMO Serie"},
        ]))
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertEqual(status_text(), "Enviado · presente")

        self.route(self.TORRENTS_PATH, "[]")
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertEqual(status_text(), "Enviado · ausente")

    def test_cancel_during_send_audits_the_started_post_and_blocks_its_resend(self):
        first = self._import_included()
        second = self._import_included("DEMO.Serie.S02E02.torrent", byte=b"b")
        catalog = self.window.local_group._catalog
        assert catalog is not None
        self.route("/api/v2/torrents/add", "Ok.", delay=0.6)
        with mock.patch("qbt.app.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: len(self.requests()) >= 1))
            self.window.cancel_query()
            self.assertTrue(wait_until(lambda: not self.window.busy, timeout=5.0))

        # Solo el POST ya iniciado llega al servidor; el resto del lote no.
        posts = [r for r in self.requests() if r["method"] == "POST"]
        self.assertEqual(len(posts), 1)
        sends = catalog.list_sends()
        self.assertEqual([send.result for send in sends], ["ok"])
        self.assertEqual(sends[0].source, str(first.resolve()))
        records = {record.source: record for record in self.window.local_group._records}
        self.assertFalse(records[str(first.resolve())].included)
        self.assertTrue(records[str(second.resolve())].included)
        # El envío auditado no se puede repetir, ni forzando «Incluir».
        self.assertTrue(self.window.local_group._send_locked(records[str(first.resolve())]))
        self.assertEqual(
            [record.source for record in self.window.local_group.included_records()],
            [str(second.resolve())],
        )

    def test_cancel_during_send_audits_the_failed_post(self):
        first = self._import_included()
        second = self._import_included("DEMO.Serie.S02E02.torrent", byte=b"b")
        catalog = self.window.local_group._catalog
        assert catalog is not None
        self.route("/api/v2/torrents/add", "fallo interno", status=500, delay=0.6)
        with mock.patch("qbt.app.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: len(self.requests()) >= 1))
            self.window.cancel_query()
            self.assertTrue(wait_until(lambda: not self.window.busy, timeout=5.0))

        # El POST en curso se audita también cuando falla; el resto no se envía.
        posts = [r for r in self.requests() if r["method"] == "POST"]
        self.assertEqual(len(posts), 1)
        sends = catalog.list_sends()
        self.assertEqual([send.result for send in sends], ["error"])
        self.assertEqual(sends[0].source, str(first.resolve()))
        # Un error de envío no bloquea el reintento, pero tampoco se pierde.
        records = {record.source: record for record in self.window.local_group._records}
        self.assertTrue(records[str(first.resolve())].included)
        self.assertFalse(self.window.local_group._send_locked(records[str(first.resolve())]))
        self.assertTrue(records[str(second.resolve())].included)
        self.assertEqual(
            sorted(record.source for record in self.window.local_group.included_records()),
            sorted([str(first.resolve()), str(second.resolve())]),
        )

    def test_close_during_send_persists_the_audit_before_closing(self):
        source = self._import_included()
        self.route("/api/v2/torrents/add", "Ok.", delay=0.6)
        with mock.patch("qbt.app.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: len(self.requests()) >= 1))
            self.window.close()
            self.assertTrue(self.window.isVisible())  # cierre diferido
            self.assertTrue(wait_until(lambda: not self.window.isVisible(), timeout=5.0))

        reopened = MainWindow()
        try:
            catalog = reopened.local_group._catalog
            assert catalog is not None
            sends = catalog.list_sends()
            self.assertEqual([send.result for send in sends], ["ok"])
            self.assertEqual(sends[0].source, str(source.resolve()))
            record = next(record for record in reopened.local_group._records
                          if record.source == str(source.resolve()))
            self.assertFalse(record.included)
            self.assertTrue(reopened.local_group._send_locked(record))
            status_item = reopened.local_table.item(0, 6)
            checkbox = reopened.local_table.item(0, 7)
            assert status_item is not None and checkbox is not None
            self.assertEqual(status_item.text(), "Sin comprobar")
            self.assertFalse(checkbox.flags() & Qt.ItemFlag.ItemIsEnabled)
        finally:
            reopened.close()
            QApplication.processEvents()

    def test_audit_failure_does_not_unlock_or_claim_the_send_was_recorded(self):
        self._import_included()
        catalog = self.window.local_group._catalog
        assert catalog is not None
        self.route("/api/v2/torrents/add", "Ok.")
        with mock.patch.object(catalog, "record_send",
                               side_effect=CatalogError("disco lleno")):
            with mock.patch("qbt.app.QMessageBox.question",
                            return_value=QMessageBox.StandardButton.Yes):
                self.window._send_torrents()
                self.assertTrue(wait_until(lambda: not self.window.busy))

        self.assertEqual(len([r for r in self.requests() if r["method"] == "POST"]), 1)
        self.assertEqual(catalog.list_sends(), [])
        self.assertIn("historial", self.window.local_status_label.text().lower())
        record = self.window.local_group._records[0]
        self.assertFalse(record.included)
        self.assertTrue(self.window.local_group._send_locked(record))
        self.assertEqual(self.window.local_group.included_records(), [])
        status_item = self.window.local_table.item(0, 6)
        checkbox = self.window.local_table.item(0, 7)
        assert status_item is not None and checkbox is not None
        self.assertEqual(status_item.text(), "Sin comprobar (no registrado)")
        self.assertFalse(checkbox.flags() & Qt.ItemFlag.ItemIsEnabled)

    def test_batch_with_two_rows_of_the_same_identity_posts_only_once(self):
        first = self._import_included()
        second = Path(self.prefs.name) / "COPIA.DEMO.Serie.S02E01.torrent"
        make_torrent(second)  # mismos bytes e identidad que el primero
        self.window.import_files([str(second)])
        catalog = self.window.local_group._catalog
        assert catalog is not None
        for saved in catalog.list_records():
            self.window.local_group._save(replace(saved, included=True))
        self.window.local_group.refresh()
        self.assertEqual(len(self.window.local_group.included_records()), 2)

        self.route("/api/v2/torrents/add", "Ok.")
        with mock.patch("qbt.app.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: not self.window.busy))

        posts = [r for r in self.requests() if r["method"] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertEqual(len(catalog.list_sends()), 1)
        records = {record.source: record for record in self.window.local_group._records}
        self.assertFalse(records[str(first.resolve())].included)
        self.assertFalse(records[str(second.resolve())].included)
        self.assertTrue(self.window.local_group._send_locked(records[str(second.resolve())]))
        # El duplicado no se envía, pero tampoco se omite en silencio.
        self.info_mock.assert_called_once()
        text = self.info_mock.call_args.args[2]
        self.assertIn("misma identidad", text)
        self.assertIn("ya incluido en el lote", text)

    def test_send_hashes_the_exact_bytes_it_uploads(self):
        source = self._import_included()
        original_read_bytes = Path.read_bytes
        other = Path(self.prefs.name) / "otro.torrent"
        other_content = make_torrent(other, byte=b"z")

        def read_bytes(path):
            # Simula que el archivo cambia entre leer el contenido a subir y
            # volver a leerlo para calcular su identidad.
            if Path(path).resolve() == Path(source).resolve():
                return other_content
            return original_read_bytes(path)

        self.route("/api/v2/torrents/add", "Ok.")
        with mock.patch.object(Path, "read_bytes", read_bytes):
            with mock.patch("qbt.app.QMessageBox.question",
                            return_value=QMessageBox.StandardButton.Yes):
                self.window._send_torrents()
                self.assertTrue(wait_until(lambda: not self.window.busy))

        self.assertEqual([r for r in self.requests() if r["method"] == "POST"], [])
        sends = self.window.local_group._catalog.list_sends()
        self.assertEqual([send.result for send in sends], ["error"])
        self.assertIn("identidad", sends[0].message)

    def test_send_rechecks_file_identity_and_does_not_upload_a_replaced_file(self):
        source = self._import_included()
        # El archivo cambia después de añadirlo al catálogo: el hash guardado
        # ya no identifica su contenido actual.
        make_torrent(source, byte=b"z")
        self.route("/api/v2/torrents/add", "Ok.")
        with mock.patch("qbt.app.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: not self.window.busy))

        posts = [r for r in self.requests() if r["method"] == "POST"]
        self.assertEqual(posts, [])
        sends = self.window.local_group._catalog.list_sends()
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0].result, "error")
        self.assertIn("identidad", sends[0].message)

    def test_send_skips_destination_changed_while_confirmation_is_open(self):
        # La otra ventana cambia el destino después de que el diálogo mostrara
        # el original y antes de que el usuario confirme: esa versión nueva no
        # fue aprobada y no puede enviarse.
        self._import_included()
        catalog = self.window.local_group._catalog
        assert catalog is not None
        approved = catalog.list_records()[0]
        self.assertEqual(approved.destination, "/library/series")
        self.route("/api/v2/torrents/add", "Ok.")

        def change_while_open(*_args, **_kwargs):
            catalog.save(replace(approved, destination="/library/peliculas"))
            return QMessageBox.StandardButton.Yes

        with mock.patch("qbt.app.QMessageBox.question", side_effect=change_while_open):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: not self.window.busy))

        self.assertEqual([r for r in self.requests() if r["method"] == "POST"], [])
        sends = catalog.list_sends()
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0].result, "error")
        self.assertIn("destino", sends[0].message)
        self.assertIn("confirmar", sends[0].message)
        # El historial conserva la versión aprobada, no la no aprobada.
        self.assertEqual(sends[0].destination, "/library/series")
        # El cambio ajeno se conserva y la fila sigue marcada para reintentar.
        record = catalog.list_records()[0]
        self.assertEqual(record.destination, "/library/peliculas")
        self.assertTrue(record.included)
        self.assertFalse(self.window.local_group._send_locked(record))
        assert self.window._last_issue is not None
        _title, summary, details = self.window._last_issue
        self.assertIn("1 de 1", summary)
        self.assertIn(str(self.prefs.name), details)
        self.assertIn("destino", details)
        self.error_dialog_mock.assert_called_once()

    def test_send_skips_destination_changed_before_its_dispatch(self):
        # Escenario base: el lote ya está confirmado y, antes de despachar el
        # elemento, otra ventana cambia su destino. No debe enviarse la copia
        # releída sin una nueva confirmación.
        self._import_included()
        catalog = self.window.local_group._catalog
        assert catalog is not None
        approved = catalog.list_records()[0]
        self.route("/api/v2/torrents/add", "Ok.")
        real_run_batch = self.window._run_batch

        def run_batch_after_external_edit(items, title, skipped=None):
            catalog.save(replace(approved, destination="/library/peliculas"))
            return real_run_batch(items, title, skipped=skipped)

        with mock.patch.object(self.window, "_run_batch", run_batch_after_external_edit):
            with mock.patch("qbt.app.QMessageBox.question",
                            return_value=QMessageBox.StandardButton.Yes):
                self.window._send_torrents()
                self.assertTrue(wait_until(lambda: not self.window.busy))

        self.assertEqual([r for r in self.requests() if r["method"] == "POST"], [])
        sends = catalog.list_sends()
        self.assertEqual([send.result for send in sends], ["error"])
        self.assertIn("destino", sends[0].message)
        self.assertIn("confirmar", sends[0].message)
        self.assertEqual(sends[0].destination, "/library/series")
        record = catalog.list_records()[0]
        self.assertEqual(record.destination, "/library/peliculas")
        self.assertTrue(record.included)

    def test_send_skips_title_changed_after_confirmation(self):
        self._import_included()
        catalog = self.window.local_group._catalog
        assert catalog is not None
        approved = catalog.list_records()[0]
        self.route("/api/v2/torrents/add", "Ok.")

        def change_title(*_args, **_kwargs):
            catalog.save(replace(approved, title="Otro título no aprobado"))
            return QMessageBox.StandardButton.Yes

        with mock.patch("qbt.app.QMessageBox.question", side_effect=change_title):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: not self.window.busy))

        self.assertEqual([r for r in self.requests() if r["method"] == "POST"], [])
        sends = catalog.list_sends()
        self.assertEqual([send.result for send in sends], ["error"])
        self.assertIn("título", sends[0].message)
        self.assertIn("confirmar", sends[0].message)
        self.assertEqual(sends[0].title, "DEMO Serie")
        self.assertEqual(catalog.list_records()[0].title, "Otro título no aprobado")
        self.assertTrue(catalog.list_records()[0].included)

    def test_send_skips_identity_changed_after_confirmation(self):
        self._import_included()
        catalog = self.window.local_group._catalog
        assert catalog is not None
        approved = catalog.list_records()[0]
        self.route("/api/v2/torrents/add", "Ok.")

        def change_identity(*_args, **_kwargs):
            catalog.save(replace(approved, info_hash_v1="b" * 40, info_hash_v2=None))
            return QMessageBox.StandardButton.Yes

        with mock.patch("qbt.app.QMessageBox.question", side_effect=change_identity):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: not self.window.busy))

        self.assertEqual([r for r in self.requests() if r["method"] == "POST"], [])
        sends = catalog.list_sends()
        self.assertEqual([send.result for send in sends], ["error"])
        self.assertIn("identidad", sends[0].message)
        self.assertIn("confirmar", sends[0].message)
        self.assertEqual(catalog.list_records()[0].info_hash_v1, "b" * 40)
        self.assertTrue(catalog.list_records()[0].included)

    def test_send_skips_server_changed_after_confirmation(self):
        self._import_included()
        catalog = self.window.local_group._catalog
        assert catalog is not None
        approved = catalog.list_records()[0]
        self.route("/api/v2/torrents/add", "Ok.")

        def change_server(*_args, **_kwargs):
            # Reasignar a otro servidor ya no «mueve» la fila: la clave es
            # (server, source), así que la operación real de otra ventana es
            # eliminar la pareja aprobada y crear la del servidor nuevo.
            catalog.delete(approved.source, approved.server)
            catalog.save(replace(approved, server="http://otro-servidor:8080"))
            return QMessageBox.StandardButton.Yes

        with mock.patch("qbt.app.QMessageBox.question", side_effect=change_server):
            self.window._send_torrents()

        self.assertEqual([r for r in self.requests() if r["method"] == "POST"], [])
        self.assertEqual(catalog.list_sends(), [])
        text = self.window.local_status_label.text()
        self.assertIn("No se envió ninguno", text)
        self.assertIn("ya no está en el catálogo", text)
        remaining = catalog.list_records()
        self.assertEqual([r.server for r in remaining], ["http://otro-servidor:8080"])

    def test_sent_record_cannot_be_resent_even_if_included_is_forced(self):
        self._import_included()
        self.route("/api/v2/torrents/add", "Ok.")
        with mock.patch("qbt.app.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertEqual(len([r for r in self.requests() if r["method"] == "POST"]), 1)

        record = self.window.local_group._records[0]
        self.window.local_group._save(replace(record, included=True))
        self.window._send_torrents()
        self.assertEqual(len([r for r in self.requests() if r["method"] == "POST"]), 1)
        self.assertIn("No hay torrents", self.window.local_status_label.text())

    def test_failed_torrents_query_does_not_assert_absence(self):
        source = self._import_included()
        record = self.window.local_group._records[0]
        identity = read_torrent(source)
        self.window.local_group._catalog.record_send(
            record, self.base_url, "2026-12-04T10:00:00+00:00", "ok"
        )
        self.window.local_group.refresh()
        self.route(self.TORRENTS_PATH, json.dumps([
            {"hash": identity.info_hash_v1, "name": "DEMO Serie", "state": "pausedUP",
             "progress": 1.0, "save_path": "/library/series"},
        ]))
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertEqual(self.window.local_table.item(0, 6).text(), "Enviado · presente")

        self.route(self.TORRENTS_PATH, b"", status=500)
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        # La consulta falló: no se puede afirmar que el torrent ya no esté.
        self.assertEqual(self.window.local_table.item(0, 6).text(), "Sin comprobar")

    def test_send_cancelled_confirmation_sends_nothing(self):
        self._import_included()
        with mock.patch("qbt.app.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.No):
            self.window._send_torrents()
        self.assertEqual(self.requests(), [])
        self.assertEqual(self.window.local_group._catalog.list_sends(), [])
        self.assertFalse(self.window.busy)

    def test_send_without_included_records_shows_message(self):
        self.window._send_torrents()
        self.assertIn("No hay torrents", self.window.local_status_label.text())
        self.assertEqual(self.requests(), [])

    def test_send_button_triggers_send_flow(self):
        # El botón del panel está conectado al flujo de envío de la ventana.
        self.assertTrue(self.window.send_button.isEnabled())
        self.window.send_button.click()
        self.assertIn("No hay torrents", self.window.local_status_label.text())

    def test_send_auth_error_stops_batch_and_records_failure(self):
        self._import_included()
        self._import_included("DEMO.Serie.S02E02.torrent", byte=b"b")
        self.route("/api/v2/torrents/add", "", status=401)
        with mock.patch("qbt.app.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: not self.window.busy))

        posts = [r for r in self.requests() if r["method"] == "POST"]
        self.assertEqual(len(posts), 1)  # el 401 detiene el lote sin reintentos
        sends = self.window.local_group._catalog.list_sends()
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0].result, "error")
        self.assertIn("401", sends[0].message)

    def test_send_fails_response_records_each_error_and_continues(self):
        self._import_included()
        self._import_included("DEMO.Serie.S02E02.torrent", byte=b"b")
        self.route("/api/v2/torrents/add", "Fails.")
        with mock.patch("qbt.app.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: not self.window.busy))

        posts = [r for r in self.requests() if r["method"] == "POST"]
        self.assertEqual(len(posts), 2)
        sends = self.window.local_group._catalog.list_sends()
        self.assertEqual([s.result for s in sends], ["error", "error"])
        self.assertTrue(all("Fails." in s.message for s in sends))
        self.warning_mock.assert_not_called()
        self.error_dialog_mock.assert_called_once()
        _title, summary, details = self.window._last_issue
        self.assertIn("2 de 2", summary)
        self.assertIn("Fails.", details)

    def test_send_error_modal_keeps_the_full_source_path(self):
        first = self._import_included()
        second = self._import_included(
            "DEMO.Serie.S02E02.torrent", byte=b"b"
        )
        self.route("/api/v2/torrents/add", "Fails.")
        with mock.patch("qbt.app.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes):
            self.window._send_torrents()
            self.assertTrue(wait_until(lambda: not self.window.busy))

        issue = self.window._last_issue
        self.assertIsNotNone(issue)
        assert issue is not None
        _title, _summary, details = issue
        self.assertIn(str(first), details)
        self.assertIn(str(second), details)
        self.assertIn("DEMO Serie", details)
        # El detalle no vuelca el contexto interno del lote.
        self.assertNotIn("send:", details)

    def test_version_query_uses_common_header_and_keeps_both_tables(self):
        self.route(self.TORRENTS_PATH, self.TORRENTS_BODY)
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        torrents_summary = self.window.torrents_status_label.text()
        directory_summary = self.window.directory_status_label.text()
        self.route("/api/v2/app/version", "v5.3.0")
        self.window.remote_tabs.setCurrentIndex(1)
        self.window.query_version()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertIn("v5.3.0", self.window.connection_label.text())
        self.assertEqual(self.window.torrents_status_label.text(), torrents_summary)
        self.assertEqual(self.window.directory_status_label.text(), directory_summary)
        self.assertEqual(self.window.torrents_table.rowCount(), 2)
        self.assertEqual(next(iter(self.window.directory_tables.values())).rowCount(), 0)

    def test_url_change_resets_tab_messages_and_tables_of_previous_server(self):
        self.route(self.TORRENTS_PATH, self.TORRENTS_BODY)
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertIn("2 torrent", self.window.torrents_status_label.text())
        self.window.url_edit.setText("http://127.0.0.1:1")
        self.assertEqual(self.window.torrents_table.rowCount(), 0)
        # Los directorios son por servidor: el nuevo no tiene ninguno configurado.
        self.assertEqual(self.window.directory_tables, {})
        self.assertEqual(self.window.torrents_status_label.text(), IDLE_TORRENTS_TEXT)
        self.assertIn("No hay directorios", self.window.directory_status_label.text())
        self.assertIn("descart", self.window.connection_label.text().lower())

    def test_version_query_shows_busy_state_and_result(self):
        self.route("/api/v2/app/version", "v5.3.0", delay=0.05)
        self.window.query_version()
        self.assertTrue(self.window.busy)
        self.assertFalse(self.window.version_button.isEnabled())
        self.assertTrue(self.window.cancel_button.isEnabled())
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertIn("v5.3.0", self.window.connection_label.text())
        self.assertEqual([r["path"] for r in self.requests()], ["/api/v2/app/version"])
        self.assertIsNone(self.requests()[0]["authorization"])

    def test_torrents_query_fills_read_only_table(self):
        self.route(self.TORRENTS_PATH, self.TORRENTS_BODY)
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        table = self.window.torrents_table
        self.assertEqual(table.rowCount(), 2)
        self.assertEqual(table.item(0, 0).text(), "Pelicula A")
        self.assertEqual(table.item(0, 1).text(), "Descargando")
        self.assertIn("50", table.item(0, 2).text())
        self.assertEqual(table.item(0, 3).text(), "/mnt/descargas/peliculas")
        self.assertEqual(table.editTriggers(), QAbstractItemView.NoEditTriggers)
        self.assertEqual(self.requests()[0]["path"], self.TORRENTS_PATH)

    def test_forbidden_response_is_clear_and_keeps_previous_rows(self):
        self.route(self.TORRENTS_PATH, self.TORRENTS_BODY)
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.route(self.TORRENTS_PATH, b"", status=403)
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        status = self.window.torrents_status_label.text().lower()
        self.assertIn("403", status)
        self.assertIn("no autorizado", status)
        self.assertEqual(self.window.torrents_table.rowCount(), 2)

    def test_malformed_response_is_error_and_does_not_fill_rows(self):
        self.route(self.TORRENTS_PATH, json.dumps({"name": "no es lista"}))
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertIn("Error", self.window.torrents_status_label.text())
        self.assertEqual(self.window.torrents_table.rowCount(), 0)

    def test_empty_body_is_error(self):
        self.route(self.TORRENTS_PATH, b"")
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertIn("vacía", self.window.torrents_status_label.text())

    def test_duplicate_query_is_ignored_and_ui_not_blocked(self):
        self.route(self.TORRENTS_PATH, self.TORRENTS_BODY, delay=0.5)
        started = time.monotonic()
        self.window.query_torrents()
        self.assertLess(time.monotonic() - started, 0.3)
        self.assertTrue(self.window.busy)
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertEqual(len(self.requests()), 1)
        self.assertEqual(self.window.torrents_table.rowCount(), 2)

    def test_cancel_keeps_busy_and_blocks_new_queries_until_task_ends(self):
        self.route(self.TORRENTS_PATH, self.TORRENTS_BODY, delay=0.5)
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: len(self.requests()) >= 1))
        self.window.cancel_query()
        # La cancelación no libera el estado ocupado: se descarta el resultado,
        # pero no se permite acumular otro trabajo en el grupo de hilos.
        self.assertTrue(self.window.busy)
        self.assertFalse(self.window.cancel_button.isEnabled())
        self.assertFalse(self.window.refresh_button.isEnabled())
        self.assertFalse(self.window.version_button.isEnabled())
        self.assertFalse(self.window.url_edit.isEnabled())
        self.assertIn("cancel", self.window.torrents_status_label.text().lower())
        self.window.query_version()
        self.assertEqual(len(self.requests()), 1)
        self.assertEqual(len(self.window._tasks), 1)
        self.assertLessEqual(self.window._pool.activeThreadCount(), 1)
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertEqual(self.window.torrents_table.rowCount(), 0)
        self.assertIn("cancel", self.window.torrents_status_label.text().lower())
        self.assertTrue(self.window.refresh_button.isEnabled())
        self.assertTrue(self.window.url_edit.isEnabled())

    def test_cancel_discards_signals_already_queued_for_delivery(self):
        self.route(self.TORRENTS_PATH, self.TORRENTS_BODY, delay=0.3)
        self.window.query_torrents()
        request_id = self.window._active_id
        self.window.cancel_query()
        status = self.window.torrents_status_label.text()
        directory_status = self.window.directory_status_label.text()
        # Una señal emitida antes de cancelar puede entregarse después en Qt.
        self.window._on_success(request_id, "torrents", json.loads(self.TORRENTS_BODY))
        self.assertEqual(self.window.torrents_table.rowCount(), 0)
        self.window._on_failure(request_id, "torrents", "Error tardío")
        self.assertEqual(self.window.torrents_status_label.text(), status)
        self.assertEqual(self.window.directory_status_label.text(), directory_status)
        self.assertTrue(wait_until(lambda: not self.window.busy))

    def test_cancelled_query_can_be_repeated_after_it_ends(self):
        self.route(self.TORRENTS_PATH, self.TORRENTS_BODY, delay=0.3)
        self.window.query_torrents()
        self.window.cancel_query()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertEqual(len(self.requests()), 2)
        self.assertEqual(self.window.torrents_table.rowCount(), 2)

    def test_directory_query_uses_configured_path_with_metadata(self):
        path = "/mnt/descargas/series"
        self.set_directories([DirectoryConfig(path, "Serie")])
        entries = json.dumps([{"name": "Serie", "type": "dir"},
                              {"name": "Capitulo.mkv", "type": "file", "size": 1234}])
        self.route(self.dir_route(path), entries)
        self.window.query_directories()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertEqual(self.requests()[0]["path"], self.dir_route(path))
        table = self.window.directory_tables[path]
        self.assertEqual(table.rowCount(), 2)
        self.assertEqual(table.item(0, 1).text(), "Carpeta")
        self.assertEqual(table.item(1, 1).text(), "Archivo")
        self.assertIn("1,2", table.item(1, 2).text())
        query = parse_qs(urlsplit(self.requests()[0]["path"]).query)
        self.assertEqual(query["dirPath"], [path])
        self.assertEqual(query["withMetadata"], ["true"])

    def test_directory_entry_limit_is_reported(self):
        path = "/mnt/descargas/peliculas"
        self.set_directories([DirectoryConfig(path, "Película")])
        entries = json.dumps([{"name": f"f{i}", "type": "file", "size": 1} for i in range(2001)])
        self.route(self.dir_route(path), entries)
        self.window.query_directories()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertIn("límite", self.window.directory_status_label.text().lower())
        self.assertEqual(self.window.directory_tables[path].rowCount(), 0)

    def test_version_error_does_not_claim_directory_rows_as_version_data(self):
        path = next(iter(self.window.directory_tables))
        self.window._fill_directory(path, [{"name": "DEMO", "type": "dir"}])
        self.route("/api/v2/app/version", b"", status=403)
        self.window.query_version()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertIn("403", self.window.connection_label.text())
        self.assertNotIn("Se mantienen", self.window.connection_label.text())
        self.assertEqual(self.window.directory_tables[path].rowCount(), 1)

    def test_invalid_url_is_rejected_without_request(self):
        self.window.url_edit.setText("ftp://servidor")
        self.window.query_version()
        self.assertFalse(self.window.busy)
        self.assertIn("URL", self.window.connection_label.text())
        self.assertEqual(self.requests(), [])

    def test_malformed_or_unsafe_urls_are_rejected_without_crash(self):
        cases = (
            "http://[::1",                       # IPv6 malformada: urlsplit lanza ValueError
            "http://[zz::1]/",                   # IPv6 no hexadecimal
            "http://127.0.0.1:99999",            # puerto fuera de rango
            "http://127.0.0.1:abc",              # puerto no numérico
            "http://usuario:clave@127.0.0.1:8080",  # credenciales en la URL
            "http://127.0.0.1:8080/?a=1",        # query
            "http://127.0.0.1:8080/#frag",       # fragmento
            "http://",                           # sin host
            "   ",                               # vacía
        )
        for url in cases:
            with self.subTest(url=url):
                self.window.url_edit.setText(url)
                self.window.query_version()
                self.assertFalse(self.window.busy)
                self.assertIn("URL", self.window.connection_label.text())
                self.assertEqual(self.requests(), [])

    def test_directory_status_renders_paths_as_plain_text(self):
        path = "/mnt/descargas/<b>series</b>"
        self.set_directories([DirectoryConfig(path, "Serie")])
        self.route(self.dir_route(path), json.dumps([{"name": "Serie", "type": "dir"}]))
        self.window.query_directories()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertEqual(
            self.window.directory_status_label.textFormat(), Qt.TextFormat.PlainText
        )
        self.assertIn("<b>series</b>", self.window.directory_status_label.text())

    def test_url_change_discards_previous_results(self):
        path = "/mnt/descargas/peliculas"
        self.set_directories([DirectoryConfig(path, "Película")])
        self.route(self.TORRENTS_PATH, self.TORRENTS_BODY)
        self.route(self.dir_route(path), json.dumps([{"name": "Carpeta", "type": "dir"}]))
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.window.query_directories()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertEqual(self.window.torrents_table.rowCount(), 2)
        self.assertEqual(self.window.directory_tables[path].rowCount(), 1)
        self.window.url_edit.setText("http://127.0.0.1:1")
        self.assertEqual(self.window.torrents_table.rowCount(), 0)
        # El servidor nuevo no tiene directorios: su pestaña desaparece.
        self.assertNotIn(path, self.window.directory_tables)
        self.assertIn("descart", self.window.connection_label.text().lower())

    def test_close_while_worker_active_defers_without_blocking(self):
        self.route("/api/v2/app/version", "v5.3.0", delay=0.5)
        self.window.query_version()
        self.assertTrue(self.window.busy)
        started = time.monotonic()
        self.window.close()
        self.assertLess(time.monotonic() - started, 0.25)  # no hay waitForDone bloqueante
        self.assertTrue(self.window.isVisible())          # cierre diferido
        self.assertTrue(self.window.busy)
        self.assertIn("cerr", self.window.connection_label.text().lower())
        self.assertTrue(wait_until(lambda: not self.window.isVisible(), timeout=3.0))
        self.assertFalse(self.window.busy)

    def test_url_change_during_query_discards_active_request(self):
        self.route(self.TORRENTS_PATH, self.TORRENTS_BODY, delay=0.4)
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: len(self.requests()) >= 1))
        self.assertFalse(self.window.url_edit.isEnabled())
        # Cambio programático (la UI lo impide): debe descartar la consulta.
        self.window.url_edit.setText("http://127.0.0.1:1")
        self.assertTrue(self.window.busy)
        self.assertTrue(wait_until(lambda: not self.window.busy))
        self.assertEqual(self.window.torrents_table.rowCount(), 0)
        self.assertEqual(len(self.requests()), 1)

    def test_close_after_cancel_finishes_when_task_ends(self):
        self.route("/api/v2/app/version", "v5.3.0", delay=0.4)
        self.window.query_version()
        self.assertTrue(wait_until(lambda: len(self.requests()) >= 1))
        self.window.cancel_query()
        self.window.close()
        self.assertTrue(self.window.isVisible())
        self.assertTrue(wait_until(lambda: not self.window.isVisible(), timeout=3.0))
        self.assertFalse(self.window.busy)

    def test_close_when_idle_is_immediate(self):
        # La escritura real de QSettings en disco puede tardar; aquí se mide
        # que el cierre no espera a ningún trabajador (sin waitForDone).
        window = MainWindow(settings=_MemorySettings())
        window.show()
        try:
            started = time.monotonic()
            window.close()
            self.assertLess(time.monotonic() - started, 0.25)
            self.assertFalse(window.isVisible())
        finally:
            window.deleteLater()
            QApplication.processEvents()

    # --- persistencia de la URL ----------------------------------------

    def test_url_is_persisted_on_edit_and_restored_by_new_window(self):
        self.window.url_edit.setText("http://10.0.0.99:9090")
        reopened = MainWindow()
        try:
            self.assertEqual(reopened.url_edit.text(), "http://10.0.0.99:9090")
        finally:
            reopened.close()
            reopened.deleteLater()
            QApplication.processEvents()

    def test_invalid_url_is_not_persisted(self):
        # setUp guardó self.base_url; la URL inválida no debe sobrescribirla.
        self.window.url_edit.setText("ftp://servidor")
        reopened = MainWindow()
        try:
            self.assertEqual(reopened.url_edit.text(), self.base_url)
        finally:
            reopened.close()
            reopened.deleteLater()
            QApplication.processEvents()

    def test_startup_without_config_has_empty_url(self):
        root = tempfile.mkdtemp(dir=self.prefs.name)
        QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, root)
        window = MainWindow()
        try:
            self.assertEqual(window.url_edit.text(), "")
        finally:
            window.close()
            window.deleteLater()
            QApplication.processEvents()

    def test_invalid_stored_url_does_not_fall_back_to_another_server(self):
        root = tempfile.mkdtemp(dir=self.prefs.name)
        QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, root)
        path = config_file(root)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(
                {"version": 1, "base_url": "ftp://servidor", "directories": []}, handle
            )
        window = MainWindow()
        try:
            self.assertEqual(window.url_edit.text(), "")
        finally:
            window.close()
            window.deleteLater()
            QApplication.processEvents()

    def test_url_is_saved_to_json_not_ini(self):
        self.window.url_edit.setText(self.base_url)
        ini_path = settings_file(self.prefs.name)
        ini_text = read_text(ini_path) if os.path.isfile(ini_path) else ""
        self.assertNotIn(self.base_url, ini_text)
        json_path = config_file(self.prefs.name)
        self.assertTrue(os.path.isfile(json_path))
        self.assertIn(self.base_url, read_text(json_path))

    # --- persistencia de anchos de columna ------------------------------

    def stored_widths(self):
        settings = QSettings(
            QSettings.Format.IniFormat, QSettings.Scope.UserScope, ORGANIZATION, APPLICATION
        )
        settings.setFallbacksEnabled(False)
        return {
            name: [
                int(value) for value in settings.value(f"{COLUMN_WIDTHS_GROUP}/{name}")
            ]
            for name in self.CUSTOM_WIDTHS
        }

    def run_child(self, script, *args):
        """Ejecuta un proceso hijo real con las mismas preferencias aisladas."""
        env = os.environ.copy()
        env["XDG_CONFIG_HOME"] = self.prefs.name
        env.pop("PYTHONPATH", None)
        completed = subprocess.run(
            [sys.executable, "-c", script, *args],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return completed.stdout.strip().splitlines()[-1]

    def test_widths_are_saved_on_close_and_restored_by_new_window(self):
        apply_widths(self.window, self.CUSTOM_WIDTHS)
        self.window.close()
        self.assertFalse(self.window.isVisible())
        self.assertEqual(self.stored_widths(), self.CUSTOM_WIDTHS)

        restored = MainWindow()
        try:
            self.assertEqual(header_widths(restored), self.CUSTOM_WIDTHS)
            self.assertEqual(restored.local_table.rowCount(), 0)
        finally:
            restored.close()
            restored.deleteLater()
            QApplication.processEvents()

    def test_real_roundtrip_across_processes_restores_all_columns_of_three_tables(self):
        written = self.run_child_with_widths()
        self.assertTrue(written["closed"])

        restored = json.loads(self.run_child(_READ_WIDTHS_SCRIPT))
        self.assertEqual(
            restored,
            {name: list(values) for name, values in self.CUSTOM_WIDTHS.items()},
        )

        # El fichero real en disco solo contiene los anchos de las tres tablas.
        path = settings_file(self.prefs.name)
        self.assertTrue(os.path.isfile(path))
        settings = QSettings(path, QSettings.Format.IniFormat)
        self.assertEqual(
            sorted(settings.allKeys()),
            sorted([f"{COLUMN_WIDTHS_GROUP}/{name}" for name in self.CUSTOM_WIDTHS]
                   + [LOCAL_LAYOUT_KEY]),
        )
        text = read_text(path)
        for forbidden in (DEFAULT_URL, *DEFAULT_PATHS, "Pelicula A", "Serie B"):
            self.assertNotIn(forbidden, text)

    def run_child_with_widths(self):
        return json.loads(
            self.run_child(_WRITE_WIDTHS_SCRIPT, json.dumps(self.CUSTOM_WIDTHS))
        )

    def test_corrupt_stored_widths_keep_defaults(self):
        cases = {
            "valor no numérico": "torrents=360, ochenta, 100, 300",
            "lista incompleta": "torrents=360, 180",
            "ancho negativo": "torrents=-360, 180, 100, 300",
            "ancho desmesurado": "torrents=999999, 180, 100, 300",
            "valor escalar": "torrents=360",
            "valor vacío": "torrents=",
        }
        for case, line in cases.items():
            with self.subTest(case=case):
                # Fichero propio por caso: evita la caché interna de QSettings
                # al reescribir el mismo .ini varias veces.
                root = tempfile.mkdtemp(dir=self.prefs.name)
                QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, root)
                path = settings_file(root)
                os.makedirs(os.path.dirname(path))
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(
                        "[column_widths]\n"
                        "local=301, 121, 281, 101, 102, 241, 72, 221, 133\n"
                        f"{line}\n"
                        "directory=540\n"
                    )
                window = MainWindow()
                try:
                    widths = header_widths(window)
                    # La tabla válida se restaura aunque las otras estén corruptas.
                    # Sus anchos venían del orden anterior (Estado al final) y se
                    # reubican al orden nuevo.
                    self.assertEqual(widths["local"], [301, 121, 281, 101, 102, 241, 133, 72, 221, 70])
                    self.assertEqual(
                        widths["torrents"], list(DEFAULT_COLUMN_WIDTHS["torrents"])
                    )
                    self.assertEqual(
                        widths["directory"], list(DEFAULT_COLUMN_WIDTHS["directory"])
                    )
                finally:
                    window.close()
                    window.deleteLater()
                    QApplication.processEvents()

    def test_close_with_active_query_saves_only_when_window_really_closes(self):
        self.route("/api/v2/app/version", "v5.3.0", delay=0.5)
        apply_widths(self.window, self.CUSTOM_WIDTHS)
        self.window.query_version()
        self.assertTrue(self.window.busy)
        self.window.close()
        # Cierre diferido: la ventana sigue abierta y aún no se ha guardado nada.
        self.assertTrue(self.window.isVisible())
        self.assertFalse(os.path.exists(settings_file(self.prefs.name)))
        self.assertTrue(wait_until(lambda: not self.window.isVisible(), timeout=4.0))
        self.assertFalse(self.window.busy)
        self.assertEqual(self.stored_widths(), self.CUSTOM_WIDTHS)

        restored = MainWindow()
        try:
            self.assertEqual(header_widths(restored), self.CUSTOM_WIDTHS)
        finally:
            restored.close()
            restored.deleteLater()
            QApplication.processEvents()

    def test_save_error_on_close_is_visible_and_still_exits(self):
        # Un directorio ocupando la ruta del .ini provoca AccessError al
        # escribir, también si las pruebas se ejecutan como root.
        root = tempfile.mkdtemp(dir=self.prefs.name)
        QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, root)
        os.makedirs(settings_file(root))

        window = MainWindow()
        window.show()
        apply_widths(window, self.CUSTOM_WIDTHS)
        try:
            with mock.patch("qbt.app.QMessageBox.warning") as warning:
                window.close()
            self.assertFalse(window.isVisible())
            self.assertEqual(warning.call_count, 1)
            title, message = warning.call_args.args[1:3]
            self.assertIn("ancho", title.lower())
            self.assertIn("No se pudieron guardar", message)
        finally:
            window.deleteLater()
            QApplication.processEvents()
        self.assertFalse(os.path.isfile(settings_file(root)))

    def test_deferred_close_with_save_failure_still_closes(self):
        # Cierre diferido (consulta en curso) + fallo al guardar: el aviso no
        # puede dejar la ventana abierta ni _closing colgado para siempre.
        from dataclasses import replace
        root = tempfile.mkdtemp(dir=self.prefs.name)
        QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, root)
        os.makedirs(settings_file(root))
        window = MainWindow()
        window._app_config = replace(window._app_config, connection_mode="local")
        window.show()
        window.url_edit.setText(self.base_url)
        apply_widths(window, self.CUSTOM_WIDTHS)
        self.route("/api/v2/app/version", "v5.3.0", delay=0.4)
        window.query_version()
        self.assertTrue(wait_until(lambda: len(self.requests()) >= 1))
        try:
            with mock.patch("qbt.app.QMessageBox.warning") as warning:
                window.close()
                self.assertTrue(window.isVisible())
                self.assertTrue(
                    wait_until(lambda: not window.isVisible(), timeout=4.0)
                )
            self.assertFalse(window.busy)
            self.assertEqual(warning.call_count, 1)
        finally:
            window.deleteLater()
            QApplication.processEvents()

    def test_unexpected_save_failure_still_closes_with_warning(self):
        window = MainWindow(settings=_BrokenSettings())
        window.show()
        apply_widths(window, self.CUSTOM_WIDTHS)
        try:
            with mock.patch("qbt.app.QMessageBox.warning") as warning:
                window.close()
            self.assertFalse(window.isVisible())
            self.assertEqual(warning.call_count, 1)
        finally:
            window.deleteLater()
            QApplication.processEvents()

    def test_only_column_widths_are_persisted(self):
        self.route(self.TORRENTS_PATH, self.TORRENTS_BODY)
        self.window.url_edit.setText(self.base_url)
        self.window.query_torrents()
        self.assertTrue(wait_until(lambda: not self.window.busy))
        apply_widths(self.window, self.CUSTOM_WIDTHS)
        self.window.close()

        path = settings_file(self.prefs.name)
        text = read_text(path)
        self.assertEqual(self.stored_widths(), self.CUSTOM_WIDTHS)
        for forbidden in (DEFAULT_URL, "/mnt/privado/series", "Pelicula A", "Serie B"):
            self.assertNotIn(forbidden, text)
        settings = QSettings(path, QSettings.Format.IniFormat)
        self.assertEqual(
            sorted(settings.allKeys()),
            sorted([f"{COLUMN_WIDTHS_GROUP}/{name}" for name in self.CUSTOM_WIDTHS]
                   + [LOCAL_LAYOUT_KEY]),
        )


if __name__ == "__main__":
    unittest.main()
