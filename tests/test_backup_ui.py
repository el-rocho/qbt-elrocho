"""Botones «Crear copia» y «Restaurar copia» en Configurar qBitTorrent.

La copia es local y funciona sin conexión. Restaurar valida la copia, pide
confirmación explícita con Cancelar por defecto y prepara una solicitud que se
aplicará en el siguiente arranque; nunca sustituye archivos desde la ventana
abierta.
"""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from PySide6.QtCore import QSettings, QTimer
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox

from qbt import connection_dialog as module
from qbt.app import MainWindow, ask_restore_acceptance
from qbt.backup import BackupSources, create_backup
from qbt.catalog import Catalog, LocalRecord
from qbt.config import AppConfig, save as save_config
from qbt.connection_dialog import ConnectionDialog
from qbt.restore import (
    RestoreError,
    RestoreRecoveryError,
    cancel_pending_restore,
    inspect_backup,
    prepare_restore,
    restore_directory,
)


def sha256(path):
    import hashlib

    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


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
        self.assertEqual(dialog.backup_note.text(), "")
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
        self.assertIn("- configuración válida (config.json).", text)
        self.assertIn(
            "- catálogo (catalog.sqlite3) con 0 revisiones y 0 envíos auditados.",
            text,
        )
        self.assertIn("No incluye archivos .torrent ni descargas.", text)
        self.assertNotIn(str(self.config_path), text)
        self.assertNotIn(str(self.catalog_path), text)
        self.assertNotIn("Restaurar copia", text)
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

    def test_restore_button_selects_a_folder_and_emits_the_request(self):
        dialog = self.dialog(self.sources())
        received = []
        dialog.restore_requested.connect(received.append)

        with mock.patch.object(
            module.QFileDialog, "getExistingDirectory", return_value="/copias/copia-1"
        ) as chooser:
            dialog.restore_button.click()

        chooser.assert_called_once()
        self.assertEqual(received, ["/copias/copia-1"])

    def test_cancelling_the_restore_chooser_changes_nothing(self):
        self.write_state()
        dialog = self.dialog(self.sources())
        received = []
        dialog.restore_requested.connect(received.append)
        before = sorted(path.name for path in self.root.iterdir())

        with mock.patch.object(
            module.QFileDialog, "getExistingDirectory", return_value=""
        ):
            dialog.restore_button.click()

        self.assertEqual(received, [])
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), before)

    def test_pending_restore_blocks_the_dialog_and_its_draft(self):
        dialog = self.dialog(self.sources())
        dialog.set_restore_pending(True)

        self.assertFalse(dialog.save_button.isEnabled())
        # El botón de restaurar queda disponible para cancelar la solicitud.
        self.assertTrue(dialog.restore_button.isEnabled())
        self.assertIn("restauración preparada", dialog.backup_note.text())

        dialog.set_restore_pending(False)
        self.assertTrue(dialog.save_button.isEnabled())
        self.assertTrue(dialog.restore_button.isEnabled())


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


class RestoreUiTests(unittest.TestCase):
    """Confirmación, preparación y bloqueo del borrador en la ventana real."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        self.settings_path = self.root / "settings.ini"
        self.config_path = self.root / "settings.json"
        self.catalog_path = self.root / "settings.sqlite3"
        self.write_state()
        self.backup = self.make_backup()
        self.warning = mock.patch("qbt.app.QMessageBox.warning").start()
        self.information = mock.patch("qbt.app.QMessageBox.information").start()
        self.addCleanup(mock.patch.stopall)
        self.window = MainWindow(
            settings=QSettings(str(self.settings_path), QSettings.IniFormat)
        )
        self.addCleanup(self.window.deleteLater)
        self.window._open_connection_config()
        self.dialog = self.window._setup_dialog

    def tearDown(self):
        self.window.close()
        QApplication.processEvents()
        try:
            cancel_pending_restore(self.settings_path)
        except Exception:
            pass

    def write_state(self, rows=2, url="http://192.168.0.50:8080"):
        save_config(
            AppConfig(base_url=url, connection_mode="remote"), self.config_path
        )
        catalog = Catalog(self.catalog_path)
        try:
            for index in range(rows):
                catalog.save(
                    LocalRecord(
                        source=f"peli-{index}.torrent",
                        info_hash_v1="a" * 40,
                        info_hash_v2=None,
                        kind="Serie",
                        title=f"Título {index}",
                        season=1,
                        quality="1080p",
                        confidence="alta",
                        destination="/descargas/Series/T",
                        included=True,
                    )
                )
        finally:
            catalog.close()

    def make_backup(self):
        country = self.root / "copias"
        country.mkdir(exist_ok=True)
        return create_backup(
            country,
            config_path=self.config_path,
            catalog_path=self.catalog_path,
            app_version="0.2.4",
        )

    def hashes(self):
        return {
            "config": sha256(self.config_path),
            "catalog": sha256(self.catalog_path),
        }

    def change_live_state(self):
        self.write_state(rows=3, url="http://cambiada:8080")

    def prepare_through_ui(self, answers, *, close_result=False):
        """Responde al modal de aceptación y al aviso si el cierre falla.

        ``answers[0]`` es la respuesta al modal (Yes acepta); el resto responde
        a la pregunta que permite cancelar la solicitud tras un cierre fallido.
        """
        self.acceptance_texts = []
        accept = answers[0] == module.QMessageBox.StandardButton.Yes

        def record_acceptance(parent, text):
            self.acceptance_texts.append(text)
            return accept

        with mock.patch.object(
            module.QFileDialog,
            "getExistingDirectory",
            return_value=str(self.backup.path),
        ), mock.patch(
            "qbt.app.ask_restore_acceptance", side_effect=record_acceptance
        ), mock.patch(
            "qbt.app.QMessageBox.question", side_effect=answers[1:]
        ) as question, mock.patch.object(
            MainWindow, "close", return_value=close_result
        ):
            self.dialog.restore_button.click()
        return question

    def test_negative_confirmation_cancels_without_writing_anything(self):
        before = self.hashes()
        question = self.prepare_through_ui([module.QMessageBox.StandardButton.No])

        # Un único modal de aceptación; sin pregunta posterior porque no se
        # prepara nada.
        self.assertEqual(len(self.acceptance_texts), 1)
        question.assert_not_called()
        text = self.acceptance_texts[0]
        expected = "\n".join((
            f"Se dispone a restaurar la copia: {self.backup.path.name}",
            "",
            "• La aplicación se cerrará, cuando vuelva a ejecutarla se aplicará y se guardará una copia previa verificada.",
            "• Cierre cualquier otra instancia de la aplicación o programa que utilice los archivos de la copia.",
            "• No se modificará ningún dato del servidor.",
        ))
        self.assertEqual(text, expected)
        self.assertFalse(restore_directory(self.settings_path).exists())
        self.assertEqual(self.hashes(), before)

    def test_acceptance_modal_is_really_shown_and_cancel_changes_nothing(self):
        """GUI real: el modal aparece con botones explícitos y Cancelar no toca nada."""
        before = self.hashes()
        seen = {}

        def cancel_modal():
            box = QApplication.activeModalWidget()
            seen["title"] = box.windowTitle() if box is not None else ""
            seen["text"] = box.text() if isinstance(box, QMessageBox) else ""
            if isinstance(box, QMessageBox):
                seen["buttons"] = [button.text() for button in box.buttons()]
                seen["default"] = box.defaultButton().text()
                next(
                    button
                    for button in box.buttons()
                    if button.text() == "Cancelar"
                ).click()

        with mock.patch.object(
            module.QFileDialog,
            "getExistingDirectory",
            return_value=str(self.backup.path),
        ):
            QTimer.singleShot(0, cancel_modal)
            self.dialog.restore_button.click()

        self.assertEqual(seen["title"], "Restaurar copia")
        self.assertTrue(seen["text"].startswith(
            f"Se dispone a restaurar la copia: {self.backup.path.name}\n\n"
        ))
        self.assertEqual(len(seen["text"].splitlines()), 5)
        self.assertNotIn(str(self.config_path), seen["text"])
        self.assertNotIn(str(self.catalog_path), seen["text"])
        # Aceptación explícita en español y Cancelar por defecto.
        self.assertIn("Restaurar y cerrar", seen["buttons"])
        self.assertEqual(seen["default"], "Cancelar")
        self.assertFalse(restore_directory(self.settings_path).exists())
        self.assertEqual(self.hashes(), before)

    def test_acceptance_helper_returns_true_only_for_the_explicit_button(self):
        def click_accept():
            box = QApplication.activeModalWidget()
            assert isinstance(box, QMessageBox)
            next(
                button
                for button in box.buttons()
                if button.text() == "Restaurar y cerrar"
            ).click()

        QTimer.singleShot(0, click_accept)
        self.assertTrue(ask_restore_acceptance(self.window, "¿Restaurar?"))

    def test_positive_confirmation_prepares_but_does_not_replace(self):
        self.change_live_state()
        before = self.hashes()
        question = self.prepare_through_ui(
            [module.QMessageBox.StandardButton.Yes], close_result=True
        )

        restore_dir = restore_directory(self.settings_path)
        self.assertTrue((restore_dir / "request.json").is_file())
        self.assertTrue((restore_dir / "payload" / "config.json").is_file())
        self.assertEqual(self.hashes(), before)
        self.assertTrue(self.window._restore_pending)
        self.assertFalse(self.dialog.save_button.isEnabled())
        self.information.assert_not_called()
        question.assert_not_called()
        self.assertIn("restauración preparada", self.dialog.backup_note.text())
        # La inspección privada se limpia tras preparar.
        self.assertEqual(
            list(self.root.glob(".qbt-restore-inspect-*")), []
        )

    def test_pending_request_can_be_cancelled_from_the_restore_button(self):
        self.prepare_through_ui(
            [
                module.QMessageBox.StandardButton.Yes,
                module.QMessageBox.StandardButton.No,
            ]
        )
        self.information.reset_mock()

        with mock.patch.object(
            module.QMessageBox,
            "question",
            return_value=module.QMessageBox.StandardButton.Yes,
        ):
            self.dialog.restore_button.click()

        self.assertFalse(restore_directory(self.settings_path).exists())
        self.assertFalse(self.window._restore_pending)
        self.assertTrue(self.dialog.save_button.isEnabled())
        self.assertIn("se canceló", self.information.call_args.args[2])

    def test_invalid_backup_is_reported_and_prepares_nothing(self):
        empty = self.root / "vacia"
        empty.mkdir()
        before = self.hashes()
        with mock.patch.object(
            module.QFileDialog, "getExistingDirectory", return_value=str(empty)
        ):
            self.dialog.restore_button.click()

        self.warning.assert_called_once()
        self.assertIn("No se puede restaurar", self.warning.call_args.args[2])
        self.assertFalse(restore_directory(self.settings_path).exists())
        self.assertEqual(self.hashes(), before)

    def test_denied_close_leaves_the_request_pending_and_can_cancel_it(self):
        question = self.prepare_through_ui(
            [
                module.QMessageBox.StandardButton.Yes,
                module.QMessageBox.StandardButton.Yes,
            ]
        )

        self.assertEqual(question.call_count, 1)
        self.assertEqual(question.call_args.args[2],
                         "No se pudo cerrar la aplicación. La restauración sigue "
                         "pendiente. ¿Desea cancelarla?")
        self.assertFalse(restore_directory(self.settings_path).exists())
        self.assertFalse(self.window._restore_pending)
        self.assertTrue(self.dialog.save_button.isEnabled())
        self.assertIn("se canceló", self.information.call_args.args[2])

    def test_saving_the_draft_is_blocked_while_a_restore_is_pending(self):
        self.prepare_through_ui(
            [
                module.QMessageBox.StandardButton.Yes,
                module.QMessageBox.StandardButton.No,
            ]
        )
        self.information.reset_mock()
        self.window._save_connection_config()

        self.information.assert_called_once()
        self.assertIn("no se guarda", self.information.call_args.args[2])
        self.assertTrue((restore_directory(self.settings_path) / "request.json").is_file())

    def test_partial_backup_confirmation_uses_compact_message_without_destinations(self):
        only_config = self.root / "solo-config"
        only_config.mkdir()
        partial = create_backup(only_config, config_path=self.config_path).path
        self.backup = mock.Mock(path=partial)

        self.prepare_through_ui([module.QMessageBox.StandardButton.No])

        text = self.acceptance_texts[0]
        self.assertIn(f"Se dispone a restaurar la copia: {partial.name}", text)
        self.assertNotIn(str(self.config_path), text)
        self.assertNotIn(str(self.catalog_path), text)
        self.assertNotIn("No incluye", text)

    def test_catalog_only_backup_uses_the_same_compact_confirmation(self):
        catalog_only = self.root / "solo-catalogo"
        catalog_only.mkdir()
        partial = create_backup(catalog_only, catalog_path=self.catalog_path).path
        self.backup = mock.Mock(path=partial)

        self.prepare_through_ui([module.QMessageBox.StandardButton.No])

        text = self.acceptance_texts[0]
        self.assertIn(f"Se dispone a restaurar la copia: {partial.name}", text)
        self.assertNotIn(str(self.config_path), text)
        self.assertNotIn(str(self.catalog_path), text)
        self.assertNotIn("No incluye", text)
        self.assertNotIn("conexión", text.lower())

    def test_oserror_while_inspecting_the_backup_is_reported(self):
        with mock.patch.object(
            module.QFileDialog,
            "getExistingDirectory",
            return_value=str(self.backup.path),
        ), mock.patch(
            "qbt.app.inspect_backup", side_effect=OSError("disco no disponible")
        ):
            self.dialog.restore_button.click()

        self.warning.assert_called_once()
        text = self.warning.call_args.args[2]
        self.assertIn("No se puede restaurar", text)
        self.assertIn("disco no disponible", text)
        self.assertFalse(restore_directory(self.settings_path).exists())

    def test_oserror_while_cancelling_is_reported_and_keeps_the_pending_state(
        self,
    ):
        self.prepare_through_ui(
            [
                module.QMessageBox.StandardButton.Yes,
                module.QMessageBox.StandardButton.No,
            ]
        )
        self.warning.reset_mock()

        with mock.patch(
            "qbt.app.cancel_pending_restore", side_effect=OSError("permiso denegado")
        ), mock.patch.object(
            module.QMessageBox,
            "question",
            return_value=module.QMessageBox.StandardButton.Yes,
        ):
            self.dialog.restore_button.click()

        self.warning.assert_called_once()
        self.assertIn("permiso denegado", self.warning.call_args.args[2])
        self.assertTrue(self.window._restore_pending)
        self.assertFalse(self.dialog.save_button.isEnabled())
        self.assertTrue(
            (restore_directory(self.settings_path) / "request.json").is_file()
        )

    def test_a_request_left_on_disk_blocks_sending_and_queries(self):
        catalog = Catalog(self.catalog_path)
        try:
            self.assertEqual(catalog.list_sends(), [])
        finally:
            catalog.close()
        save_config(
            AppConfig(
                base_url="http://192.168.0.50:8080",
                connection_mode="remote",
                setup_completed=True,
                query_on_startup=True,
            ),
            self.config_path,
        )
        inspection = inspect_backup(self.backup.path, work_root=self.root)
        prepare_restore(self.settings_path, inspection)
        inspection.discard()

        second = MainWindow(
            settings=QSettings(str(self.settings_path), QSettings.IniFormat)
        )
        self.addCleanup(second.deleteLater)
        self.addCleanup(second.close)
        self.assertTrue(second._restore_pending)

        with mock.patch.object(second, "_run_batch") as run_batch:
            second.startup_query()
        run_batch.assert_not_called()

        with mock.patch.object(second, "local_group", create=True) as local_group, \
                mock.patch("qbt.app.QMessageBox.warning") as warn:
            second._send_torrents()
        warn.assert_called_once()
        self.assertIn("restauración", warn.call_args.args[2].lower())
        local_group.commit_edits.assert_not_called()
        catalog = Catalog(self.catalog_path)
        try:
            self.assertEqual(catalog.list_sends(), [])
        finally:
            catalog.close()

    def test_restore_is_not_prepared_while_a_send_is_in_progress(self):
        before = self.hashes()
        self.window.busy = True
        try:
            with mock.patch.object(
                module.QFileDialog,
                "getExistingDirectory",
                return_value=str(self.backup.path),
            ):
                self.dialog.restore_button.click()
        finally:
            self.window.busy = False

        self.information.assert_called_once()
        self.assertIn("Espere", self.information.call_args.args[2])
        self.assertFalse(restore_directory(self.settings_path).exists())
        self.assertEqual(self.hashes(), before)

    def test_partial_backup_cycle_leaves_the_missing_component_untouched(self):
        only_config = self.root / "solo-config"
        only_config.mkdir()
        partial = create_backup(only_config, config_path=self.config_path).path
        self.change_live_state()
        catalog_before = sha256(self.catalog_path)
        self.backup = mock.Mock(path=partial)
        self.prepare_through_ui(
            [
                module.QMessageBox.StandardButton.Yes,
                module.QMessageBox.StandardButton.No,
            ]
        )
        self.window.close()
        QApplication.processEvents()

        from qbt.restore import apply_pending_restore

        outcome = apply_pending_restore(self.settings_path)

        self.assertEqual(outcome.state, "committed")
        self.assertEqual(sha256(self.catalog_path), catalog_before)
        self.assertEqual(
            self.config_path.read_bytes(), (partial / "config.json").read_bytes()
        )

    def test_full_cycle_applies_on_the_next_startup_in_a_child_process(self):
        self.change_live_state()
        self.prepare_through_ui(
            [
                module.QMessageBox.StandardButton.Yes,
                module.QMessageBox.StandardButton.No,
            ]
        )
        self.window.close()
        QApplication.processEvents()

        environment = dict(os.environ)
        environment["PYTHONPATH"] = (
            str(Path(__file__).resolve().parents[1] / "src")
            + os.pathsep
            + environment.get("PYTHONPATH", "")
        )
        script = textwrap.dedent(
            """
            import sys
            from PySide6.QtCore import QSettings
            from PySide6.QtWidgets import QApplication

            from qbt.app import _run_under_instance_lock

            class Notify:
                def warning(self, title, text):
                    print("WARN", text.replace("\\n", " "), flush=True)

                def information(self, title, text):
                    print("INFO", text.replace("\\n", " "), flush=True)

                def critical(self, title, text):
                    print("CRIT", text.replace("\\n", " "), flush=True)

            app = QApplication([])
            settings = QSettings(sys.argv[1], QSettings.IniFormat)
            code = _run_under_instance_lock(
                settings, notify=Notify(), run_event_loop=lambda window: 0
            )
            print("RC", code, flush=True)
            """
        )
        result = subprocess.run(
            [sys.executable, "-c", script, str(self.settings_path)],
            capture_output=True, text=True, timeout=180, env=environment,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("RC 0", result.stdout)
        self.assertIn("INFO Restauración aplicada y verificada.", result.stdout)
        self.assertIn("Copia previa conservada en:", result.stdout)
        self.assertIn(
            str(restore_directory(self.settings_path) / "rollback"), result.stdout
        )
        self.assertIn("Ningún dato del servidor ha sido modificado.", result.stdout)
        self.assertNotIn("Destinos actuales:", result.stdout)
        self.assertNotIn("Revise los envíos antes de reenviar", result.stdout)
        self.assertEqual(
            (self.config_path).read_bytes(),
            (self.backup.path / "config.json").read_bytes(),
        )
        catalog = Catalog(self.catalog_path)
        try:
            self.assertEqual(len(catalog.list_records()), 2)
        finally:
            catalog.close()
        self.assertTrue(
            (restore_directory(self.settings_path) / "rollback" / "config.json.prev").is_file()
        )
        result_json = json.loads(
            (restore_directory(self.settings_path) / "result.json").read_text()
        )
        self.assertEqual(result_json["state"], "committed")


STARTUP_CHILD = textwrap.dedent(
    """
    import sys
    import time

    from qbt.app import _run_under_instance_lock

    class Settings:
        def fileName(self):
            return sys.argv[1]

    class Window:
        def show(self):
            pass

        def startup_query(self):
            pass

    class Notify:
        def warning(self, title, text):
            print("WARN", text, flush=True)

        def information(self, title, text):
            print("INFO", flush=True)

        def critical(self, title, text):
            print("CRIT", flush=True)

    def hold(window):
        print("READY", flush=True)
        time.sleep(30)
        return 0

    def quick(window):
        print("SECOND", flush=True)
        return 0

    loop = hold if sys.argv[2] == "hold" else quick
    code = _run_under_instance_lock(
        Settings(), notify=Notify(),
        window_factory=lambda **kwargs: Window(), run_event_loop=loop,
    )
    print("RC", code, flush=True)
    """
)


class StartupLockTests(unittest.TestCase):
    """El arranque real adquiere el bloqueo antes de construir la ventana."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.settings_path = Path(self._dir.name) / "settings.ini"
        env = dict(os.environ)
        env["PYTHONPATH"] = (
            str(Path(__file__).resolve().parents[1] / "src")
            + os.pathsep + env.get("PYTHONPATH", "")
        )
        self.env = env

    def child(self, mode):
        return subprocess.Popen(
            [sys.executable, "-c", STARTUP_CHILD, str(self.settings_path), mode],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env,
        )

    def test_second_startup_exits_without_building_the_window(self):
        owner = self.child("hold")
        self.addCleanup(lambda: owner.poll() is None and owner.kill())
        self.assertEqual(owner.stdout.readline().strip(), "READY")

        second = self.child("quick")
        out, err = second.communicate(timeout=60)
        self.assertIn(
            "WARN Ya hay otra instancia de la aplicación en ejecución con la misma configuración.",
            out,
        )
        self.assertIn("RC 1", out)
        self.assertNotIn("SECOND", out)
        owner.kill()
        owner.communicate(timeout=30)

    def test_oserror_while_applying_stops_startup_without_opening_the_window(self):
        from qbt.app import _run_under_instance_lock

        released, critical = [], []
        settings_path = self.settings_path

        class Lock:
            def acquire(self):
                pass

            def release(self):
                released.append(True)

        class Settings:
            def fileName(self):
                return str(settings_path)

        class Notify:
            def warning(self, *args):
                pass

            def information(self, *args):
                pass

            def critical(self, title, text):
                critical.append(text)

        with mock.patch(
            "qbt.app.apply_pending_restore", side_effect=OSError("permiso denegado")
        ):
            code = _run_under_instance_lock(
                Settings(), notify=Notify(),
                lock_factory=lambda path: Lock(),
                window_factory=lambda **kwargs: self.fail(
                    "no debe abrirse la ventana"
                ),
            )

        self.assertEqual(code, 4)
        self.assertEqual(len(critical), 1)
        self.assertIn("permiso denegado", critical[0])
        self.assertEqual(released, [True])

    def test_unverifiable_recovery_blocks_the_window_and_points_to_the_cli(self):
        from qbt.app import _run_under_instance_lock

        released, critical = [], []
        settings_path = self.settings_path

        class Lock:
            def acquire(self):
                pass

            def release(self):
                released.append(True)

        class Settings:
            def fileName(self):
                return str(settings_path)

        class Notify:
            def warning(self, *args):
                pass

            def information(self, *args):
                pass

            def critical(self, title, text):
                critical.append(text)

        restore_dir = settings_path.parent / ".qbt-elrocho-restore"
        error = RestoreRecoveryError(
            "no se pudo verificar", restore_dir, restore_dir / "rollback"
        )
        with mock.patch("qbt.app.apply_pending_restore", side_effect=error):
            code = _run_under_instance_lock(
                Settings(), notify=Notify(),
                lock_factory=lambda path: Lock(),
                window_factory=lambda **kwargs: self.fail(
                    "no debe abrirse la ventana"
                ),
            )

        self.assertEqual(code, 3)
        self.assertIn("python -m qbt.restore", critical[0])
        self.assertIn("abandon", critical[0])
        self.assertEqual(released, [True])

    def test_restore_error_lists_the_console_commands_without_promising_the_ui(
        self,
    ):
        from qbt.app import _run_under_instance_lock

        critical = []
        settings_path = self.settings_path

        class Lock:
            def acquire(self):
                pass

            def release(self):
                pass

        class Settings:
            def fileName(self):
                return str(settings_path)

        class Notify:
            def warning(self, *args):
                pass

            def information(self, *args):
                pass

            def critical(self, title, text):
                critical.append(text)

        with mock.patch(
            "qbt.app.apply_pending_restore",
            side_effect=RestoreError("solicitud pendiente"),
        ):
            code = _run_under_instance_lock(
                Settings(), notify=Notify(),
                lock_factory=lambda path: Lock(),
                window_factory=lambda **kwargs: self.fail(
                    "no debe abrirse la ventana"
                ),
            )

        self.assertEqual(code, 4)
        self.assertIn("python -m qbt.restore status", critical[0])
        self.assertIn("python -m qbt.restore cancel", critical[0])
        self.assertNotIn("desde la configuración", critical[0])

    def test_lock_is_released_when_window_construction_fails(self):
        from qbt.app import _run_under_instance_lock

        released = []

        class Lock:
            def acquire(self):
                pass

            def release(self):
                released.append(True)

        class Settings:
            def fileName(self):
                return str(self_path)

        class Notify:
            def warning(self, *args):
                pass

            def information(self, *args):
                pass

            def critical(self, *args):
                pass

        self_path = self.settings_path

        def broken(**kwargs):
            raise RuntimeError("fallo al construir la ventana")

        with self.assertRaises(RuntimeError):
            _run_under_instance_lock(
                Settings(), notify=Notify(),
                lock_factory=lambda path: Lock(), window_factory=broken,
            )
        self.assertEqual(released, [True])


if __name__ == "__main__":
    unittest.main()
