"""Contrato del botón Diagnóstico del diálogo de configuración.

El botón abre el registro real de importaciones con el mismo visor de la
aplicación (``ImportLogDialog``): es local, de solo lectura y funciona sin
conexión. No consulta la red, no inicia sesión y no duplica «Probar conexión».
"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PySide6.QtWidgets import QApplication, QLabel

from qbt import connection_dialog as module
from qbt.config import AppConfig
from qbt.connection_dialog import ConnectionDialog
from qbt.import_diagnostics import ImportLog


class ConnectionDialogDiagnosticsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def dialog(self, import_log_path=None, **overrides):
        config = AppConfig(**overrides)
        dialog = ConnectionDialog(config, import_log_path=import_log_path)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def log_with_entries(self, *names):
        path = self.root / "review.importaciones.log"
        log = ImportLog(path)
        for name in names:
            self.assertTrue(log.record("imported", name))
        return path

    def test_initial_dialog_text_is_compact(self):
        dialog = self.dialog()
        self.assertEqual(dialog.windowTitle(), "Configurar qBitTorrent")
        self.assertEqual(dialog.startup_check.text(), "Consultar/Actualizar al inicio")
        labels = [label.text() for label in dialog.findChildren(QLabel)]
        self.assertFalse(any(text.startswith("Elija dónde se ejecuta") for text in labels))
        self.assertFalse(any(text.startswith("Las direcciones") for text in labels))
        self.assertEqual(dialog.status_label.text(), "")
        self.assertFalse(any(text.startswith("La copia incluye") for text in labels))
        self.assertEqual(dialog.later_button.text(), "Cancelar")

    def test_force_start_checkbox_is_global_defaults_off_and_reflects_config(self):
        dialog = self.dialog()
        self.assertEqual(dialog.force_start_check.text(), "Forzar inicio (F)")
        self.assertFalse(dialog.force_start_check.isChecked())
        self.assertEqual(
            dialog.force_start_check.accessibleName(),
            "Forzar inicio de los torrents enviados",
        )
        # Explica el alcance: solo envíos nuevos y requiere Web API 2.11.4.
        tooltip = dialog.force_start_check.toolTip().lower()
        self.assertIn("nuevos", tooltip)
        self.assertIn("no cambia los torrents ya existentes", tooltip)
        self.assertIn("2.11.4", tooltip)

        enabled = self.dialog(force_start=True)
        self.assertTrue(enabled.force_start_check.isChecked())

    def test_diagnostic_button_replaces_the_probe_in_every_mode(self):
        dialog = self.dialog()
        self.assertEqual(dialog.diagnostic_button.text(), "Registros")
        self.assertEqual(
            dialog.diagnostic_button.accessibleName(),
            "Ver registro de importaciones",
        )
        self.assertFalse(dialog.diagnostic_button.isHidden())
        # «Probar conexión» duplicaba el botón principal y ya no existe.
        self.assertFalse(hasattr(dialog, "test_button"))

        for mode in ("offline", "local", "remote"):
            dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData(mode))
            self.assertTrue(dialog.diagnostic_button.isEnabled(), mode)

    def test_diagnostic_button_stays_enabled_while_busy(self):
        dialog = self.dialog()
        dialog.set_busy(True)
        self.assertTrue(dialog.diagnostic_button.isEnabled())
        dialog.set_busy(False)
        self.assertTrue(dialog.diagnostic_button.isEnabled())

    def test_diagnostic_button_opens_the_shared_viewer_with_real_history(self):
        path = self.log_with_entries("Peli.torrent", "Serie.torrent")
        dialog = self.dialog(
            import_log_path=path,
            connection_mode="offline",
        )

        with mock.patch.object(module, "ImportLogDialog") as viewer:
            dialog.diagnostic_button.click()

        self.assertEqual(viewer.call_count, 1)
        shown_path, entries, parent = viewer.call_args.args
        self.assertEqual(shown_path, path)
        self.assertEqual(parent, dialog)
        self.assertEqual(entries, ImportLog(path).entries(200))
        self.assertEqual([entry["file"] for entry in entries],
                         ["Peli.torrent", "Serie.torrent"])
        viewer.return_value.exec.assert_called_once_with()

    def test_diagnostic_is_read_only_and_does_not_use_the_draft(self):
        path = self.log_with_entries("Peli.torrent")
        dialog = self.dialog(
            import_log_path=path,
            connection_mode="remote",
            remote_url="http://192.168.0.50:8080",
        )
        url_before = dialog.url_edit.text()
        dialog.username_edit.setText("usuario-secreto")
        dialog.password_edit.setText("clave-secreta")
        dialog.status_label.setText("Sin consultar")

        with mock.patch.object(module.ImportLogDialog, "exec"):
            self.assertTrue(dialog.show_diagnostics())

        self.assertEqual(dialog.url_edit.text(), url_before)
        self.assertEqual(dialog.status_label.text(), "Sin consultar")
        self.assertEqual(dialog.username_edit.text(), "usuario-secreto")
        self.assertEqual(dialog.password_edit.text(), "clave-secreta")

    def test_diagnostic_without_a_catalog_on_disk_explains_and_shows_nothing(self):
        dialog = self.dialog(import_log_path=None)

        with mock.patch.object(module, "ImportLogDialog") as viewer, \
                mock.patch.object(module.QMessageBox, "information") as info:
            self.assertFalse(dialog.show_diagnostics())

        viewer.assert_not_called()
        info.assert_called_once()
        message = info.call_args.args[2]
        self.assertIn("No hay registro de importaciones", message)


if __name__ == "__main__":
    unittest.main()
