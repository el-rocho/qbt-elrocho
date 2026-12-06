"""«Añado un .torrent y no aparece»: mensaje y registro diagnóstico.

Cubre las dos vistas en las que una revisión recién pedida puede quedar
invisible: los filtros de la tabla y la asociación a otro servidor. En ambos
casos la incorporación debe explicarse, sin mover ni reescribir revisiones
ajenas, y quedar en el registro consultable.
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from qbt.app import MainWindow
from qbt.config import AppConfig, DirectoryConfig, save as save_config
from qbt.local_review import ImportLogDialog, TYPE_FILTER_SERIES

DEFAULT_PATHS = ("/library/movies", "/library/series", "/library/books")
SERVER_A = "http://servidor-a"
SERVER_B = "http://servidor-b"


def make_torrent(path: Path, name: str = "DEMO Serie S01E01", byte: bytes = b"a") -> bytes:
    encoded = name.encode("utf-8")
    info = (b"d6:lengthi1e4:name" + str(len(encoded)).encode() + b":" + encoded
            + b"12:piece lengthi16384e6:pieces20:" + byte * 20 + b"e")
    content = b"d4:info" + info + b"e"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return content


class AddVisibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.windows = []
        save_config(AppConfig(directories=tuple(
            DirectoryConfig(path, kind) for path, kind in
            zip(DEFAULT_PATHS, ("Película", "Serie", "Libro"))
        ), connection_mode="local"), self.root / "widths.json")

    def tearDown(self):
        for window in self.windows:
            window.close()
            window.deleteLater()
        QApplication.processEvents()

    def window(self, catalog: str = "review.sqlite3"):
        settings = QSettings(str(self.root / "widths.ini"), QSettings.Format.IniFormat)
        result = MainWindow(settings=settings, catalog_path=self.root / catalog)
        self.windows.append(result)
        return result

    def entries(self, window, limit: int = 50):
        return window.local_group._import_log.entries(limit)

    def raw_log(self, window) -> str:
        return window.local_group.import_log_path.read_text(encoding="utf-8")

    # --- filtros de la vista ---------------------------------------------

    def test_readding_a_row_hidden_by_the_active_filters_is_reported(self):
        movie = self.root / "Peli 2020 1080p.torrent"
        make_torrent(movie, "Peli 2020")
        window = self.window()
        window.url_edit.setText(SERVER_A)
        group = window.local_group
        group.type_filter.setCurrentText(TYPE_FILTER_SERIES)
        window.import_files([str(movie)])
        self.assertIn(movie.name, group.status_label.text())
        self.assertIn("filtros", group.status_label.text())
        self.assertEqual(window.local_table.rowCount(), 0)
        self.assertEqual(self.entries(window)[-1]["event"], "hidden_filters")
        self.assertEqual(self.entries(window)[-1]["reason"], "active_filters")

        # Reimportar el mismo archivo no escribe nada: antes se quedaba en
        # silencio aunque la fila siguiera oculta por el filtro.
        window.import_files([str(movie)])
        text = group.status_label.text()
        self.assertIn(movie.name, text)
        self.assertIn("filtros", text)
        self.assertEqual(window.local_table.rowCount(), 0)

        group.type_filter.setCurrentText("Todos los tipos")
        self.assertEqual(window.local_table.rowCount(), 1)

    # --- asociación por servidor ----------------------------------------

    def test_importing_the_same_path_on_another_server_creates_an_independent_review(self):
        source = self.root / "DEMO.Serie.S01E01.torrent"
        make_torrent(source)
        path = str(source.resolve())
        window = self.window()
        window.url_edit.setText(SERVER_A)
        window.import_files([str(source)])
        window.local_table.item(0, 2).setText("Titulo corregido")
        window.url_edit.setText(SERVER_B)
        self.assertEqual(window.local_table.rowCount(), 0)

        with mock.patch("qbt.local_review.QMessageBox.question") as question:
            window.import_files([str(source)])

        # La misma ruta en otra URL es otra instalación: se crea una revisión
        # propia y no se toca ni se traslada la del servidor anterior.
        self.assertEqual(question.call_count, 0)
        self.assertEqual(window.local_table.rowCount(), 1)
        records = {r.server: r for r in window.local_group._records if r.source == path}
        self.assertEqual(set(records), {SERVER_A, SERVER_B})
        self.assertEqual(records[SERVER_A].title, "Titulo corregido")
        self.assertNotEqual(records[SERVER_B].title, "Titulo corregido")
        self.assertTrue(records[SERVER_B].included)
        self.assertEqual(self.entries(window)[-1]["event"], "imported")
        self.assertEqual(self.entries(window)[-1]["reason"], "")

    def test_counter_reveals_records_that_belong_to_other_servers(self):
        first = self.root / "DEMO.Serie.S01E01.torrent"
        second = self.root / "DEMO.Serie.S01E02.torrent"
        make_torrent(first)
        make_torrent(second, byte=b"b")
        window = self.window()
        window.url_edit.setText(SERVER_A)
        window.import_files([str(first)])
        window.url_edit.setText(SERVER_B)
        group = window.local_group
        self.assertTrue(group.count_label.text().startswith("Mostrando 0 de 0"))
        self.assertIn("1 de otro servidor", group.count_label.text())
        self.assertIn(SERVER_A, group.count_label.toolTip())

        window.import_files([str(second)])
        self.assertTrue(group.count_label.text().startswith("Mostrando 1 de 1"))
        self.assertIn("1 de otro servidor", group.count_label.text())
        window.url_edit.setText(SERVER_A)
        self.assertTrue(group.count_label.text().startswith("Mostrando 1 de 1"))
        self.assertIn("1 de otro servidor", group.count_label.text())

    def test_importing_without_a_server_warns_that_it_will_be_hidden_later(self):
        source = self.root / "DEMO.Serie.S01E01.torrent"
        make_torrent(source)
        window = self.window()
        window.url_edit.setText("")
        window.import_files([str(source)])
        self.assertEqual(window.local_table.rowCount(), 1)
        window.url_edit.setText(SERVER_A)
        group = window.local_group
        self.assertEqual(window.local_table.rowCount(), 0)
        self.assertIn("1 de otro servidor", group.count_label.text())
        self.assertIn("sin servidor", group.count_label.toolTip())

    # --- registro diagnóstico --------------------------------------------

    def test_registry_records_the_import_without_url_path_or_content(self):
        source = self.root / "peliculas" / "DEMO Peli 2020.torrent"
        content = make_torrent(source, "DEMO Peli 2020")
        window = self.window()
        window.url_edit.setText(SERVER_A)
        window.import_files([str(source)])
        self.assertEqual(self.entries(window)[-1]["event"], "imported")

        raw = self.raw_log(window)
        # Solo nombre de archivo y huella corta: ni URL, ni carpeta, ni bytes.
        self.assertIn(source.name, raw)
        self.assertNotIn(SERVER_A, raw)
        self.assertNotIn(str(self.root), raw)
        self.assertNotIn(str(source), raw)
        self.assertNotIn("/library", raw)
        self.assertNotIn("info_hash", raw)
        self.assertNotIn(content.decode("latin-1"), raw)
        allowed = {"ts", "event", "file", "ref", "reason"}
        for entry in self.entries(window):
            self.assertLessEqual(set(entry), allowed)
        self.assertEqual(self.entries(window)[-1]["reason"], "")

    def test_unreadable_torrent_is_logged_as_an_error(self):
        broken = self.root / "roto.torrent"
        broken.write_bytes(b"no es bencode")
        window = self.window()
        window.url_edit.setText(SERVER_A)
        window.import_files([str(broken)])
        last = self.entries(window)[-1]
        self.assertEqual(last["event"], "error")
        self.assertEqual(last["reason"], "torrent_unreadable")

    def test_save_failure_is_logged_as_an_error(self):
        source = self.root / "DEMO.Serie.S01E01.torrent"
        make_torrent(source)
        window = self.window()
        window.url_edit.setText(SERVER_A)
        with mock.patch.object(window.local_group, "_save", return_value=False):
            window.import_files([str(source)])
        last = self.entries(window)[-1]
        self.assertEqual(last["event"], "error")
        self.assertEqual(last["reason"], "catalog_write_failed")

    def test_skipped_import_when_the_catalog_cannot_be_read_is_logged(self):
        source = self.root / "DEMO.Serie.S01E01.torrent"
        make_torrent(source)
        window = self.window()
        window.url_edit.setText(SERVER_A)
        with mock.patch.object(window.local_group, "_reload_records",
                               return_value=False):
            window.import_files([str(source)])
        last = self.entries(window)[-1]
        self.assertEqual(last["event"], "skipped")
        self.assertEqual(last["reason"], "catalog_read_failed")

    def test_dialog_shows_path_and_readable_entries(self):
        source = self.root / "DEMO.Serie.S01E01.torrent"
        make_torrent(source)
        window = self.window()
        window.url_edit.setText(SERVER_A)
        window.import_files([str(source)])
        group = window.local_group
        dialog = ImportLogDialog(
            group.import_log_path, self.entries(window), window
        )
        self.addCleanup(dialog.deleteLater)
        self.assertIn(str(group.import_log_path), dialog.path_label.text())
        text = dialog.text.toPlainText()
        self.assertIn("incorporado", text)
        self.assertIn(source.name, text)
        self.assertNotIn(SERVER_A, text)
        # El panel no expone un botón propio y la ventana principal ya no
        # duplica el visor: el registro vive en Configuración.
        self.assertFalse(hasattr(group, "log_button"))
        self.assertFalse(hasattr(window, "import_log_button"))

    def test_import_log_viewer_is_available_from_configuration_without_connection(self):
        window = self.window()
        window.url_edit.setText("")
        window._open_connection_config()
        dialog = window._setup_dialog
        assert dialog is not None
        dialog.mode_combo.setCurrentIndex(
            dialog.mode_combo.findData("offline")
        )
        self.assertEqual(dialog.diagnostic_button.text(), "Diagnóstico")
        self.assertTrue(dialog.diagnostic_button.isEnabled())

        with mock.patch(
            "qbt.connection_dialog.ImportLogDialog.exec"
        ) as executed:
            dialog.diagnostic_button.click()

        executed.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
