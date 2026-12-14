"""Primer inicio y configuración neutral con almacenamiento aislado."""
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from qbt.app import MainWindow
from qbt.config import AppConfig, DirectoryConfig, load, save


class SetupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "settings.json"
        self.windows = []

    def window(self):
        settings = QSettings(str(self.root / "settings.ini"), QSettings.IniFormat)
        window = MainWindow(settings=settings, catalog_path=self.root / "catalog.sqlite3")
        self.windows.append(window)
        return window

    def tearDown(self):
        for window in self.windows:
            window.close()
            window.deleteLater()
        QApplication.processEvents()

    def test_closing_parent_releases_modal_configuration_and_keyboard(self):
        window = self.window()
        window.show()
        window.directory_config_button.click()
        dialog = window._setup_dialog
        QApplication.processEvents()
        self.assertIs(QApplication.activeModalWidget(), dialog)
        window.close()
        QApplication.processEvents()
        self.assertFalse(dialog.isVisible())
        self.assertIsNot(QApplication.activeModalWidget(), dialog)

    def test_unified_settings_tabs_save_together_for_draft_server(self):
        from PySide6.QtWidgets import QPushButton
        a, b = "http://server-a", "http://server-b"
        old = DirectoryConfig("/old", "Serie", a, True)
        save(AppConfig(base_url=a, connection_mode="remote", directories=(old,),
                       setup_completed=True), self.path)
        window = self.window()
        window.show()
        self.assertNotIn("Configuración", [w.text() for w in window.findChildren(QPushButton)])
        window.directory_config_button.click()
        dialog = window._setup_dialog
        tabs = dialog.tabs
        self.assertEqual([tabs.tabText(i) for i in range(tabs.count())],
                         ["qBitTorrent", "Copia seguridad", "Carpetas descarga"])
        self.assertEqual(tabs.currentIndex(), 0)
        for control in (dialog.url_edit, dialog.mode_combo, dialog.access_button,
                        dialog.username_edit, dialog.password_edit, dialog.auth_check):
            self.assertTrue(tabs.widget(0).isAncestorOf(control))
        for control in (dialog.startup_check, dialog.restore_button, dialog.backup_button):
            self.assertTrue(tabs.widget(1).isAncestorOf(control))
        tabs.setCurrentIndex(2)
        self.assertEqual(dialog.directory_editor._collect(), [old])
        tabs.setCurrentIndex(0)
        dialog.url_edit.setText(b)
        tabs.setCurrentIndex(1)
        self.assertFalse(dialog.startup_check.isEnabled())
        tabs.setCurrentIndex(2)
        editor = dialog.directory_editor
        self.assertTrue(tabs.widget(2).isAncestorOf(editor.table))
        self.assertEqual(editor.table.rowCount(), 0)
        editor._append_row("/new", "Serie", True)
        self.assertEqual(load(self.path).directories, (old,))
        with mock.patch("qbt.app.save_config", wraps=save) as store:
            dialog.save_button.click()
        store.assert_called_once()
        config = load(self.path)
        self.assertEqual(config.base_url, b)
        self.assertTrue(config.query_on_startup)
        self.assertEqual(config.directories, (old, DirectoryConfig("/new", "Serie", b, True)))
        self.assertEqual(window.directory_tabs.count(), 1)

    def test_unified_settings_do_not_reassign_unsaved_folders(self):
        window = self.window()
        window.directory_config_button.click()
        dialog = window._setup_dialog
        dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData("remote"))
        dialog.url_edit.setText("http://one")
        dialog.tabs.setCurrentIndex(2)
        dialog.directory_editor._append_row("/one", "Serie", True)
        dialog.tabs.setCurrentIndex(0)
        dialog.url_edit.setText("http://two")
        dialog.save_button.click()
        self.assertIn("otro servidor", dialog.status_label.text())
        self.assertFalse(self.path.exists())
        dialog.url_edit.setText("http://one")
        dialog.tabs.setCurrentIndex(2)
        dialog.save_button.click()
        self.assertEqual(load(self.path).directories,
                         (DirectoryConfig("/one", "Serie", "http://one", True),))

    def test_unified_settings_invalid_folder_and_cancel_leave_no_changes(self):
        window = self.window()
        window.directory_config_button.click()
        dialog = window._setup_dialog
        dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData("local"))
        dialog.tabs.setCurrentIndex(2)
        dialog.directory_editor._append_row("relativa", "Serie")
        dialog.tabs.setCurrentIndex(1)
        dialog.save_button.click()
        self.assertEqual(dialog.tabs.currentIndex(), 2)
        self.assertTrue(dialog.isVisible())
        self.assertTrue(dialog.folder_error.text())
        dialog.later_button.click()
        self.assertFalse(self.path.exists())
        self.assertEqual(window._app_config.directories, ())

    def test_save_connection_config_writes_json_exactly_once(self):
        window = self.window()
        window.startup_query()
        dialog = window._setup_dialog
        with mock.patch("qbt.app.save_config", wraps=save) as wrapped_save:
            dialog.save_button.click()
        self.assertEqual(wrapped_save.call_count, 1)

    def test_enter_in_url_does_not_start_network_or_save(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        window = self.window()
        window.startup_query()
        dialog = window._setup_dialog
        dialog.url_edit.setFocus()
        QApplication.processEvents()
        with mock.patch("qbt.app.QBittorrentClient") as client, mock.patch.object(window, "_dispatch_query"):
            QTest.keyClick(dialog.url_edit, Qt.Key_Return)
        client.assert_not_called()
        self.assertFalse(self.path.exists())
        self.assertTrue(dialog.isVisible())

    def test_fresh_start_has_no_server_no_directories_and_no_network(self):
        window = self.window()
        self.assertEqual(window.url_edit.text(), "")
        self.assertEqual(window._app_config.connection_mode, "offline")
        self.assertEqual(window._app_config.directories, ())
        self.assertEqual(window.directory_tabs.count(), 0)
        self.assertIn(str(self.path), window.directory_config_button.toolTip())
        with mock.patch("qbt.app.QBittorrentClient") as client:
            window.startup_query()
        client.assert_not_called()
        self.assertIsNotNone(window._setup_dialog)
        self.assertTrue(window._setup_dialog.isVisible())
        self.assertEqual(window._setup_dialog.mode_combo.currentData(), "offline")
        self.assertEqual(window._setup_dialog.url_edit.text(), "")
        self.assertFalse(self.path.exists())
        window._setup_dialog.reject()
        self.assertTrue(window.local_group.isEnabled())

    def test_first_run_defaults_to_offline_mode(self):
        window = self.window()
        self.assertEqual(window._app_config.connection_mode, "offline")
        self.assertFalse(window.url_edit.isEnabled())
        self.assertFalse(window.version_button.isEnabled())
        self.assertFalse(window.refresh_button.isEnabled())
        self.assertTrue(window.local_group.isEnabled())

    def test_offline_choice_is_saved_and_reopens_without_network_or_welcome(self):
        window = self.window()
        window.startup_query()
        dialog = window._setup_dialog
        dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData("offline"))
        dialog.save_button.click()
        self.assertTrue(self.path.exists())
        self.assertTrue(load(self.path).setup_completed)
        self.assertEqual(load(self.path).connection_mode, "offline")
        self.assertEqual(load(self.path).base_url, "")
        self.assertFalse(dialog.isVisible())
        window.close()
        reopened = self.window()
        with mock.patch("qbt.app.QBittorrentClient") as client:
            reopened.startup_query()
            reopened.query_version()
            reopened.query_torrents()
            reopened.query_directories()
        client.assert_not_called()
        self.assertIsNone(reopened._setup_dialog)
        self.assertFalse(reopened.refresh_button.isEnabled())
        self.assertFalse(reopened.version_button.isEnabled())
        self.assertFalse(reopened.url_edit.isEnabled())
        self.assertTrue(reopened.local_group.isEnabled())
        reopened.directory_config_button.click()
        self.assertTrue(reopened._setup_dialog.isVisible())

    def test_header_url_edit_does_not_complete_setup(self):
        window = self.window()
        window.startup_query()
        window._setup_dialog.reject()
        window.url_edit.setText("http://localhost:9090")
        self.assertTrue(self.path.exists())
        self.assertFalse(load(self.path).setup_completed)
        with mock.patch("qbt.app.QBittorrentClient") as client:
            window.startup_query()
        client.assert_not_called()
        self.assertTrue(window._setup_dialog.isVisible())

    def test_corrupt_config_is_visible_and_never_overwritten_by_ui(self):
        original = '{"version": 99, "private_data": "preserve"}'
        self.path.write_text(original, encoding="utf-8")
        window = self.window()
        self.assertIn("configuración", window.config_status_label.text().lower())
        self.assertEqual(window.url_edit.text(), "")
        self.assertTrue(window.directory_config_button.isEnabled())
        with mock.patch("qbt.app.QBittorrentClient") as client:
            window.startup_query()
        client.assert_not_called()
        self.assertIsNone(window._setup_dialog)
        window.url_edit.setText("http://localhost:9090")
        window.directory_config_button.click()
        dialog = window._setup_dialog
        dialog.save_button.click()
        self.assertTrue(dialog.isVisible())
        self.assertIn("conserva", dialog.status_label.text())
        self.assertEqual(self.path.read_text(encoding="utf-8"), original)

    def test_save_rejects_control_characters_before_trimming(self):
        window = self.window()
        window.startup_query()
        dialog = window._setup_dialog
        dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData("local"))
        dialog.url_edit.setText("http://localhost:8080\t")
        dialog.save_button.click()
        self.assertFalse(self.path.exists())
        self.assertTrue(dialog.isVisible())
        self.assertIn("control", dialog.status_label.text())

    def test_connected_autoquery_survives_edits_and_reopen(self):
        window = self.window()
        window.startup_query()
        dialog = window._setup_dialog
        dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData("local"))
        dialog.url_edit.setText("http://localhost:8080")
        self.assertFalse(dialog.startup_check.isEnabled())
        dialog.save_button.click()
        saved = load(self.path)
        self.assertEqual(saved.base_url, "http://localhost:8080")
        self.assertEqual(saved.directories, ())
        self.assertTrue(saved.setup_completed)
        self.assertTrue(saved.query_on_startup)
        window.url_edit.setText("http://localhost:9090")
        self.assertTrue(load(self.path).query_on_startup)
        window.directory_config_button.click()
        dialog = window._setup_dialog
        dialog.tabs.setCurrentIndex(2)
        dialog.directory_editor._append_row("/library", "Libro")
        dialog.save_button.click()
        saved = load(self.path)
        self.assertTrue(saved.query_on_startup)
        self.assertTrue(saved.setup_completed)
        self.assertEqual(
            saved.directories,
            (DirectoryConfig("/library", "Libro", "http://localhost:9090"),),
        )
        window.close()
        reopened = self.window()
        with mock.patch.object(reopened, "_run_batch") as batch:
            reopened.startup_query()
        batch.assert_called_once()
        self.assertIsNone(reopened._setup_dialog)
        self.assertTrue(reopened.refresh_button.isEnabled())

    def test_force_start_defaults_off_and_persists_when_toggled_in_local_files(self):
        window = self.window()
        checkbox = window.local_group.force_start_check
        self.assertEqual(checkbox.text(), "Forzar inicio (F)")
        self.assertFalse(checkbox.isChecked())

        checkbox.setChecked(True)
        self.assertTrue(load(self.path).force_start)

        # La opción se conserva al cerrar y abrir, y sigue en la revisión local.
        window.close()
        reopened = self.window()
        self.assertTrue(reopened.local_group.force_start_check.isChecked())
        reopened.local_group.force_start_check.setChecked(False)
        self.assertFalse(load(self.path).force_start)

    def test_force_start_toggle_reverts_when_configuration_save_fails(self):
        from qbt.config import ConfigError

        window = self.window()
        checkbox = window.local_group.force_start_check
        with mock.patch("qbt.app.save_config", side_effect=ConfigError("sin permiso")):
            checkbox.setChecked(True)

        self.assertFalse(checkbox.isChecked())
        self.assertFalse(window._app_config.force_start)
        self.assertIn("sin permiso", window.config_status_label.text())

    def test_force_start_control_is_disabled_while_restore_is_prepared(self):
        window = self.window()
        checkbox = window.local_group.force_start_check
        window.local_group.set_restore_locked(True)
        self.assertFalse(checkbox.isEnabled())
        window.local_group.set_restore_locked(False)
        self.assertTrue(checkbox.isEnabled())

    def test_force_start_remains_available_when_catalog_is_unavailable(self):
        window = self.window()
        group = window.local_group
        catalog = group._catalog
        group._catalog = None
        try:
            group.set_restore_locked(False)
            self.assertTrue(group.force_start_check.isEnabled())
        finally:
            group._catalog = catalog
            group.set_restore_locked(False)

    def test_failed_save_keeps_dialog_open_and_does_not_apply_draft(self):
        window = self.window()
        window.startup_query()
        dialog = window._setup_dialog
        from qbt.config import ConfigError
        with mock.patch("qbt.app.save_config", side_effect=ConfigError("sin permiso")):
            dialog.save_button.click()
        self.assertTrue(dialog.isVisible())
        self.assertIn("sin permiso", dialog.status_label.text())
        self.assertFalse(window._app_config.setup_completed)
        self.assertEqual(window.url_edit.text(), "")
        self.assertFalse(self.path.exists())

    def test_config_read_failures_do_not_connect_or_overwrite(self):
        for original in (b"broken json", b"\xff\xfe", b'{"version":1,"base_url":"ftp://host"}'):
            with self.subTest(original=original):
                self.path.write_bytes(original)
                window = self.window()
                self.assertTrue(window.config_status_label.text())
                with mock.patch("qbt.app.QBittorrentClient") as client:
                    window.startup_query()
                client.assert_not_called()
                window.url_edit.setText("http://localhost:9999")
                window.directory_config_button.click()
                self.assertFalse(window._setup_dialog.tabs.isTabEnabled(2))
                self.assertTrue(window._setup_dialog.tabs.isTabEnabled(1))
                window._setup_dialog.reject()
                self.assertEqual(self.path.read_bytes(), original)
                window.close()

    def test_legacy_config_with_no_url_does_not_invent_a_server(self):
        self.path.write_text(json.dumps({"version": 1, "base_url": "", "directories": []}), encoding="utf-8")
        window = self.window()
        self.assertEqual(window.url_edit.text(), "")
        with mock.patch("qbt.app.QBittorrentClient") as client:
            window.startup_query()
        client.assert_not_called()
        self.assertTrue(window._setup_dialog.isVisible())

    def test_mode_selector_defaults_and_offline_url_empty(self):
        window = self.window()
        window.startup_query()
        dialog = window._setup_dialog
        self.assertEqual(dialog.mode_combo.itemText(0), "Sin conexión")
        self.assertEqual(dialog.mode_combo.itemText(1), "En este ordenador")
        self.assertEqual(dialog.mode_combo.itemText(2), "En otro ordenador o contenedor")
        self.assertEqual(dialog.mode_combo.currentData(), "offline")
        self.assertEqual(dialog.url_edit.text(), "")
        self.assertFalse(dialog.url_edit.isEnabled())

        dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData("local"))
        self.assertEqual(dialog.url_edit.text(), "http://127.0.0.1:8080")
        self.assertTrue(dialog.url_edit.isEnabled())

        dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData("remote"))
        self.assertEqual(dialog.url_edit.text(), "http://192.168.0.X:8080")
        self.assertTrue(dialog.url_edit.isEnabled())

        dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData("offline"))
        self.assertEqual(dialog.url_edit.text(), "")
        self.assertFalse(dialog.url_edit.isEnabled())

    def test_switching_mode_keeps_typed_url_per_mode(self):
        window = self.window()
        window.startup_query()
        dialog = window._setup_dialog
        dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData("local"))
        dialog.url_edit.setText("http://127.0.0.1:9999")
        dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData("remote"))
        self.assertEqual(dialog.url_edit.text(), "http://192.168.0.X:8080")
        dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData("local"))
        self.assertEqual(dialog.url_edit.text(), "http://127.0.0.1:9999")

    def test_saving_mode_records_its_default_url_and_reopens_with_it(self):
        window = self.window()
        window.startup_query()
        dialog = window._setup_dialog
        dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData("local"))
        dialog.url_edit.setText("http://127.0.0.1:9090")
        dialog.save_button.click()
        saved = load(self.path)
        self.assertEqual(saved.base_url, "http://127.0.0.1:9090")
        self.assertEqual(saved.local_url, "http://127.0.0.1:9090")
        self.assertEqual(saved.remote_url, "")

        window._open_connection_config()
        dialog = window._setup_dialog
        dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData("remote"))
        dialog.url_edit.setText("http://192.168.0.50:8080")
        dialog.save_button.click()
        saved = load(self.path)
        self.assertEqual(saved.local_url, "http://127.0.0.1:9090")
        self.assertEqual(saved.remote_url, "http://192.168.0.50:8080")
        self.assertEqual(saved.base_url, "http://192.168.0.50:8080")
        self.assertEqual(saved.connection_mode, "remote")

        window.close()
        reopened = self.window()
        reopened._open_connection_config()
        dialog = reopened._setup_dialog
        self.assertEqual(dialog.mode_combo.currentData(), "remote")
        self.assertEqual(dialog.url_edit.text(), "http://192.168.0.50:8080")

    def test_header_url_empty_with_generic_placeholder_in_offline_mode(self):
        # Una configuración heredada en modo sin conexión podía conservar una
        # URL activa: la cabecera debe quedar vacía y mostrar el marcador genérico.
        save(AppConfig(base_url="http://10.0.4.56:8080", connection_mode="offline",
                       setup_completed=True), self.path)
        window = self.window()
        self.assertEqual(window.url_edit.text(), "")
        self.assertEqual(window.url_edit.placeholderText(), "http(s)://servidor:puerto")
        self.assertFalse(window.url_edit.isEnabled())

    def test_saving_offline_clears_active_url_but_keeps_remembered_urls(self):
        window = self.window()
        window.startup_query()
        dialog = window._setup_dialog
        dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData("remote"))
        dialog.url_edit.setText("http://192.168.0.50:8080")
        dialog.save_button.click()
        saved = load(self.path)
        self.assertEqual(saved.base_url, "http://192.168.0.50:8080")
        self.assertEqual(saved.remote_url, "http://192.168.0.50:8080")

        window._open_connection_config()
        dialog = window._setup_dialog
        dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData("offline"))
        dialog.save_button.click()
        saved = load(self.path)
        self.assertEqual(saved.base_url, "")
        self.assertEqual(saved.connection_mode, "offline")
        self.assertEqual(saved.remote_url, "http://192.168.0.50:8080")
        self.assertEqual(window.url_edit.text(), "")


if __name__ == "__main__":
    unittest.main()
