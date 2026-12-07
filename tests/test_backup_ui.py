"""Botones «Crear copia» y «Restaurar copia» en Configurar qBitTorrent.

La copia es local y funciona sin conexión. La restauración no se ejecuta en
esta versión: el botón explica el bloqueo en lugar de simular un éxito.
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QLabel

from qbt import connection_dialog as module
from qbt.app import MainWindow
from qbt.backup import BackupSources
from qbt.catalog import Catalog
from qbt.config import AppConfig, save as save_config
from qbt.connection_dialog import ConnectionDialog


class BackupUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        self.country = self.root / "copias"
        self.country.mkdir()
        self.config_path = self.root / "settings.json"
        self.catalog_path = self.root / "qbt-elrocho.sqlite3"

    def write_state(self):
        self.config_path.write_text(
            json.dumps(
                {
                    "version": 6,
                    "base_url": "http://192.168.0.50:8080",
                    "connection_mode": "remote",
                    "directories": [],
                }
            ),
            encoding="utf-8",
        )
        Catalog(self.catalog_path).close()

    def sources(self):
        return BackupSources(
            config_path=self.config_path,
            catalog_path=self.catalog_path,
            app_version="0.2.3",
        )

    def dialog(self, backup_sources=None, **overrides):
        dialog = ConnectionDialog(
            AppConfig(**overrides), backup_sources=backup_sources
        )
        self.addCleanup(dialog.deleteLater)
        return dialog

    def test_buttons_and_note_are_visible(self):
        dialog = self.dialog(self.sources())

        self.assertEqual(dialog.backup_button.text(), "Crear copia")
        self.assertEqual(dialog.restore_button.text(), "Restaurar copia")
        self.assertTrue(dialog.backup_button.isEnabled())
        self.assertTrue(dialog.restore_button.isEnabled())
        self.assertEqual(dialog.backup_button.accessibleName(), "Crear copia de seguridad local")
        note = dialog.backup_note.text()
        self.assertIn(".torrent", note)
        self.assertIn("catálogo", note)
        # Texto cautelar: la copia es literal y hay que revisarla; no se
        # prometen credenciales ausentes.
        self.assertIn("revise", note.lower())
        self.assertNotIn("sin contraseñas", note)
        self.assertNotIn("sin contraseñas", dialog.backup_button.toolTip())

    def test_backup_buttons_work_without_connection(self):
        dialog = self.dialog(self.sources(), connection_mode="offline")
        self.assertEqual(dialog.mode_combo.currentData(), "offline")

        self.assertTrue(dialog.backup_button.isEnabled())
        self.assertTrue(dialog.restore_button.isEnabled())

    def test_backup_stays_available_while_a_query_is_busy(self):
        dialog = self.dialog(self.sources())
        dialog.set_busy(True)

        self.assertTrue(dialog.backup_button.isEnabled())
        self.assertTrue(dialog.restore_button.isEnabled())

    def test_backup_button_really_creates_the_backup_and_reports_paths(self):
        self.write_state()
        dialog = self.dialog(self.sources())

        with mock.patch.object(
            module.QFileDialog, "getExistingDirectory", return_value=str(self.country)
        ) as chooser, mock.patch.object(module.QMessageBox, "information") as info:
            dialog.backup_button.click()

        chooser.assert_called_once()
        info.assert_called_once()
        _parent, title, text = info.call_args.args
        self.assertIn("Copia", title)
        created = list(self.country.iterdir())
        self.assertEqual(len(created), 1)
        backup_dir = created[0]
        self.assertIn(str(backup_dir), text)
        self.assertIn(str(self.config_path), text)
        self.assertIn(str(self.catalog_path), text)
        self.assertIn("no incluye", text.lower())
        self.assertNotIn("sin contraseñas", text.lower())
        self.assertTrue((backup_dir / "manifest.json").is_file())
        self.assertTrue((backup_dir / "config.json").is_file())
        self.assertTrue((backup_dir / "catalog.sqlite3").is_file())

    def test_cancel_the_folder_chooser_does_nothing(self):
        self.write_state()
        dialog = self.dialog(self.sources())

        with mock.patch.object(
            module.QFileDialog, "getExistingDirectory", return_value=""
        ), mock.patch.object(module.QMessageBox, "information") as info:
            dialog.backup_button.click()

        info.assert_not_called()
        self.assertEqual(list(self.country.iterdir()), [])

    def test_without_local_state_explains_and_does_not_ask_for_a_folder(self):
        dialog = self.dialog(None)

        with mock.patch.object(module.QFileDialog, "getExistingDirectory") as chooser, \
                mock.patch.object(module.QMessageBox, "information") as info:
            dialog.backup_button.click()

        chooser.assert_not_called()
        info.assert_called_once()
        self.assertIn("No hay configuración ni catálogo en disco", info.call_args.args[2])

    def test_failed_backup_reports_the_error_without_claiming_success(self):
        self.write_state()
        dialog = self.dialog(self.sources())
        missing = self.root / "no-existe"

        with mock.patch.object(module.QMessageBox, "warning") as warning, \
                mock.patch.object(module.QMessageBox, "information") as info:
            result = dialog.create_backup_at(missing)

        self.assertIsNone(result)
        info.assert_not_called()
        warning.assert_called_once()
        self.assertIn("No se creó la copia", warning.call_args.args[2])
        self.assertIn("No se ha modificado", warning.call_args.args[2])

    def test_missing_local_files_do_not_produce_a_success_message(self):
        dialog = self.dialog(
            BackupSources(
                config_path=self.root / "no-hay.json",
                catalog_path=self.root / "no-hay.sqlite3",
            )
        )

        with mock.patch.object(module.QMessageBox, "warning") as warning, \
                mock.patch.object(module.QMessageBox, "information") as info:
            result = dialog.create_backup_at(self.country)

        self.assertIsNone(result)
        info.assert_not_called()
        warning.assert_called_once()
        self.assertIn("No se creó la copia", warning.call_args.args[2])
        self.assertEqual(list(self.country.iterdir()), [])

    def test_restore_is_blocked_and_explains_the_multi_window_risk(self):
        self.write_state()
        dialog = self.dialog(self.sources())
        before = sorted(path.name for path in self.root.iterdir())

        with mock.patch.object(module.QMessageBox, "information") as info:
            dialog.restore_button.click()

        info.assert_called_once()
        _parent, title, text = info.call_args.args
        self.assertEqual(title, "Restaurar copia")
        self.assertIn("no está disponible", text)
        self.assertIn("Cierre todas las ventanas", text)
        self.assertIn("catálogo", text)
        # La copia usa config.json/catalog.sqlite3; la instalación usa los
        # nombres reales con prefijo de la aplicación. La ayuda no debe
        # confundir el origen con el destino.
        self.assertIn("qbt-elrocho.json", text)
        self.assertIn("qbt-elrocho.sqlite3", text)
        self.assertIn("config.json", text)
        self.assertIn("catalog.sqlite3", text)
        self.assertNotIn("Sustituya config.json y catalog.sqlite3 de esta instalación", text)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), before)


class MainWindowBackupSourcesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        self.warning = mock.patch("qbt.app.QMessageBox.warning").start()
        self.information = mock.patch("qbt.app.QMessageBox.information").start()
        self.addCleanup(mock.patch.stopall)
        save_config(AppConfig(connection_mode="offline"), self.root / "settings.json")
        self.window = MainWindow(
            settings=QSettings(str(self.root / "settings.ini"), QSettings.IniFormat),
            catalog_path=self.root / "catalog.sqlite3",
        )
        self.window._open_connection_config()
        self.dialog = self.window._setup_dialog
        self.addCleanup(self.window.deleteLater)

    def tearDown(self):
        self.window.close()
        QApplication.processEvents()

    def test_window_passes_the_real_config_and_catalog_paths(self):
        sources = self.dialog.backup_sources
        self.assertEqual(sources.config_path, self.root / "settings.json")
        self.assertEqual(sources.catalog_path, self.root / "catalog.sqlite3")
        self.assertTrue((self.root / "catalog.sqlite3").is_file())

    def test_backup_from_the_window_copies_the_open_catalog(self):
        destination = self.root / "copias"
        destination.mkdir()

        with mock.patch.object(
            module.QFileDialog, "getExistingDirectory", return_value=str(destination)
        ), mock.patch.object(module.QMessageBox, "information") as info:
            self.dialog.backup_button.click()

        info.assert_called_once()
        backup_dir = next(destination.iterdir())
        manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
        names = {entry["name"] for entry in manifest["contents"]}
        self.assertEqual(names, {"config.json", "catalog.sqlite3"})
        self.assertTrue((backup_dir / "catalog.sqlite3").is_file())


if __name__ == "__main__":
    unittest.main()
