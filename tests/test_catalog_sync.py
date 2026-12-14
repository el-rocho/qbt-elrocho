"""Sincronización de revisiones enviadas, sin escrituras en el servidor."""

import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QApplication, QComboBox

from qbt.app import MainWindow
from qbt.catalog import Catalog, CatalogError
from qbt.config import AppConfig, DirectoryConfig, save as save_config
from tests.test_local_review import make_torrent


class CatalogSyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.server = "http://servidor-a"
        save_config(AppConfig(
            base_url=self.server, connection_mode="remote", setup_completed=True,
            directories=(DirectoryConfig("/library/series", "Serie", self.server),),
        ), self.root / "prefs.json")
        self.windows = []
        self.window = self.open_window()
        self.source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(self.source)
        self.window.import_files([str(self.source)])
        self.group = self.window.local_group
        self.catalog = self.group._catalog
        assert self.catalog is not None
        self.original = self.catalog.list_records()[0]
        self.group.record_send(
            self.original, self.server, "2026-12-11T10:00:00+00:00", "ok",
        )
        self.history = self.catalog.list_sends()

    def open_window(self):
        settings = QSettings(str(self.root / "prefs.ini"), QSettings.Format.IniFormat)
        window = MainWindow(settings=settings, catalog_path=self.root / "catalog.sqlite3")
        self.windows.append(window)
        return window

    def tearDown(self):
        for window in self.windows:
            window.close()
            window.deleteLater()
        QApplication.processEvents()

    def saved(self):
        return next(r for r in self.catalog.list_records()
                    if r.source == str(self.source.resolve()) and r.server == self.server)

    def remote(self, destination="/library/series/Carpeta nueva", **fields):
        return {"hash": self.original.info_hash_v1, "name": "DEMO Serie",
                "save_path": destination, **fields}

    def test_sent_metadata_is_editable_without_changing_destination_or_history(self):
        self.group._change(self.original.source, title="Título corregido", season=9)
        saved = self.saved()
        self.assertEqual((saved.title, saved.season), ("Título corregido", 9))
        self.assertEqual(saved.destination, self.original.destination)
        self.assertEqual(self.catalog.list_sends(), self.history)
        self.assertFalse(saved.included)
        self.assertTrue(self.group._send_locked(saved))
        table = self.window.local_table
        self.assertTrue(table.item(0, 2).flags() & Qt.ItemFlag.ItemIsEditable)
        self.assertTrue(table.cellWidget(0, 1).isEnabled())
        self.assertFalse(table.item(0, 7).flags() & Qt.ItemFlag.ItemIsEnabled)

    def test_sent_title_edit_preserves_a_subfolder_destination(self):
        destination = "/library/series/DEMO Serie"
        self.catalog.save(replace(self.saved(), destination=destination, confidence="alta"))
        with mock.patch.object(self.group, "_directories", return_value=(
            DirectoryConfig("/library/series", "Serie", self.server, subfolder=True),
        )):
            self.group._change(self.original.source, title="Otro Título")
        self.assertEqual(self.saved().title, "Otro Título")
        self.assertEqual(self.saved().destination, destination)
        self.assertEqual(self.catalog.list_sends(), self.history)
        self.assertTrue(self.group._send_locked(self.saved()))

    def test_update_uses_exact_remote_location_without_rewriting_history(self):
        destination = "/library/series/Carpeta nueva"
        self.window._fill_torrents([self.remote(destination)])
        self.assertEqual(self.saved().destination, destination)
        self.assertEqual(self.catalog.list_sends(), self.history)
        editor = self.window.local_table.cellWidget(0, 5)
        self.assertEqual(editor.currentText(), destination)
        self.assertIn(self.original.destination, editor.toolTip())
        self.assertFalse(editor.isEnabled())
        self.assertTrue(self.group._send_locked(self.saved()))

    def test_remote_file_problem_is_visible_without_claiming_torrent_absence(self):
        self.window._fill_torrents([self.remote(state="missingFiles")])
        self.assertEqual(self.group.status(self.saved()), "Enviado · presente")
        warning = self.window.local_table.item(0, 8).text()
        self.assertIn("qBitTorrent informa de archivos ausentes", warning)
        self.assertEqual(self.catalog.list_sends(), self.history)
        self.window._fill_torrents([self.remote(state="uploading")])
        self.assertNotIn("archivos ausentes", self.window.local_table.item(0, 8).text())

    def test_browser_edits_recovery_destination_only_after_confirmed_absence(self):
        path = "/library/series/corregida"
        with mock.patch.object(self.group, "_browser_opener", return_value=path) as browser:
            self.group._on_row_double_clicked(0, 0)
            browser.assert_not_called()
            self.window._fill_torrents([])
            self.assertEqual(self.group.status(self.saved()), "Enviado · ausente")
            self.assertTrue(self.window.local_table.cellWidget(0, 5).isEnabled())
            self.group._on_row_double_clicked(0, 0)
            browser.assert_called_once()
        self.assertEqual(self.saved().destination, path)
        self.assertEqual(self.catalog.list_sends(), self.history)
        self.assertFalse(self.group._send_locked(self.saved()))
        self.assertFalse(self.saved().included)

    def test_unsafe_or_unusable_remote_paths_do_not_replace_the_saved_location(self):
        for path in (None, "", "relativa", "/series/../otra", "/series/\n", "/series/\x7f", 42):
            with self.subTest(path=repr(path)):
                self.window._fill_torrents([self.remote(path)])
                self.assertEqual(self.saved().destination, self.original.destination)
        self.assertEqual(self.catalog.list_sends(), self.history)

    def test_content_location_is_in_the_existing_tooltip_not_a_new_column(self):
        content = "/library/series/Carpeta nueva/Nombre renombrado"
        self.window._fill_torrents([self.remote(content_path=content)])
        editor = self.window.local_table.cellWidget(0, 5)
        self.assertIn(content, editor.toolTip())
        self.assertEqual(editor.currentText(), self.remote()["save_path"])
        self.assertEqual(self.window.local_table.columnCount(), 10)
        self.group.set_remote_unreliable()
        self.assertNotIn("Ubicación del contenido", editor.toolTip())

    def test_an_observed_location_outside_configured_roots_is_shown_with_a_warning(self):
        destination = "/library-renombrada/series/DEMO"
        self.window._fill_torrents([self.remote(destination)])
        self.assertEqual(self.saved().destination, destination)
        self.assertIn("fuera de las carpetas configuradas", self.window.local_table.item(0, 8).text())
        self.assertTrue(self.group._send_locked(self.saved()))
        self.window._fill_torrents([self.remote("/library/series/DEMO")])
        self.assertNotIn("fuera de las carpetas configuradas", self.window.local_table.item(0, 8).text())
        with mock.patch.object(self.group, "_directories", return_value=(
            DirectoryConfig("/otra-raiz", "Serie", self.server),
        )):
            self.group._render()
            self.assertIn("fuera de las carpetas configuradas", self.window.local_table.item(0, 8).text())

    def test_partial_or_oversized_snapshot_never_updates_saved_locations(self):
        self.group.set_remote_torrents([self.remote()], reliable=False)
        self.assertEqual(self.saved().destination, self.original.destination)
        fillers = [{"hash": f"{i:040x}", "name": "DEMO"} for i in range(10000)]
        self.window._fill_torrents([self.remote(), *fillers])
        self.assertEqual(self.saved().destination, self.original.destination)
        self.assertEqual(self.group.status(self.saved()), "Sin comprobar")
        self.assertFalse(self.window.local_table.cellWidget(0, 5).isEnabled())

    def test_incomplete_or_ambiguous_identity_never_updates_a_location(self):
        for torrents in ([self.remote(), {"name": "Sin identidad"}],
                         [self.remote(), self.remote("/otro/destino")],
                         [self.remote(hash=self.original.info_hash_v1[:39])],
                         [self.remote(hash="a" * 40)]):
            with self.subTest(torrents=torrents):
                self.window._fill_torrents(torrents)
                self.assertEqual(self.saved().destination, self.original.destination)

    def test_moving_does_not_replace_location_until_a_later_stable_query(self):
        self.window._fill_torrents([self.remote(state="moving")])
        self.assertEqual(self.saved().destination, self.original.destination)
        self.window._fill_torrents([self.remote(state="uploading")])
        self.assertEqual(self.saved().destination, self.remote()["save_path"])

    def test_pending_exact_match_keeps_its_reviewed_destination(self):
        source = self.root / "DEMO.Otra.S01E01.torrent"
        make_torrent(source, byte=b"z")
        self.window.import_files([str(source)])
        self.group._change(str(source.resolve()), destination="/elegida/manual")
        pending = next(r for r in self.catalog.list_records() if r.source == str(source.resolve()))
        self.window._fill_torrents([self.remote(), {
            "hash": pending.info_hash_v1, "name": "DEMO Otra", "save_path": "/remota/otra",
        }])
        saved = next(r for r in self.catalog.list_records() if r.source == pending.source)
        self.assertEqual(saved.destination, pending.destination)
        self.assertEqual(saved.confidence, "manual")

    def test_failure_retains_the_last_location_but_invalidates_presence(self):
        self.window._fill_torrents([self.remote()])
        self.group.set_remote_unreliable()
        self.assertEqual(self.saved().destination, self.remote()["save_path"])
        self.assertEqual(self.group.status(self.saved()), "Sin comprobar")
        self.assertFalse(self.window.local_table.cellWidget(0, 5).isEnabled())
        self.assertTrue(self.group._send_locked(self.saved()))

    def test_absence_keeps_history_and_allows_explicit_recovery_only(self):
        self.window._fill_torrents([])
        self.assertEqual(self.group.status(self.saved()), "Enviado · ausente")
        self.assertTrue(self.window.local_table.cellWidget(0, 5).isEnabled())
        self.assertFalse(self.saved().included)
        self.group._choose_destination(self.original.source, "/library/series/otra")
        self.assertEqual(self.saved().destination, "/library/series/otra")
        self.group._change(self.original.source, included=True)
        self.assertEqual(self.group.included_records(), [self.saved()])
        self.window._fill_torrents([self.remote()])
        self.assertFalse(self.saved().included)
        self.assertEqual(self.group.included_records(), [])
        self.assertEqual(self.catalog.list_sends(), self.history)
        self.assertTrue(self.source.exists())
        self.assertEqual(len(self.catalog.list_records()), 1)

    def test_reopening_keeps_last_location_without_persisting_remote_presence(self):
        self.window._fill_torrents([self.remote()])
        self.window.close()
        reopened = self.open_window()
        saved = reopened.local_group._records[0]
        self.assertEqual(saved.destination, self.remote()["save_path"])
        self.assertEqual(reopened.local_group.status(saved), "Sin comprobar")
        self.assertIsNone(reopened.local_group._remote_torrents)
        self.assertTrue(reopened.local_group._send_locked(saved))

    def test_sync_does_not_change_the_same_source_in_another_server(self):
        other = replace(self.saved(), server="http://servidor-b", destination="/solo/b")
        self.catalog.save(other)
        self.window._fill_torrents([self.remote()])
        saved = next(r for r in self.catalog.list_records() if r.server == other.server)
        self.assertEqual(saved, other)
        self.window.url_edit.setText(other.server)
        self.assertEqual(self.group._records[1].destination, "/solo/b")
        self.assertIsNone(self.group._remote_torrents)

    def test_a_late_response_cannot_update_records_of_a_different_server(self):
        self.window.url_edit.setText("http://servidor-b")
        self.window.import_files([str(self.source)])
        other = next(r for r in self.catalog.list_records() if r.server == "http://servidor-b")
        self.group.record_send(other, other.server, "2026-12-11T10:01:00+00:00", "ok")
        self.window._active_id = 997
        self.window._active_server = self.server
        self.window._on_success(997, "torrents", [self.remote("/solo/servidor-a")])
        saved = next(r for r in self.catalog.list_records() if r.server == other.server)
        self.assertEqual(saved.destination, other.destination)
        self.assertIsNone(self.group._remote_torrents)
        self.assertEqual(self.window.torrents_table.rowCount(), 0)

    def test_observed_external_location_is_not_reused_as_a_manual_destination(self):
        destination = "/library-renombrada/series/DEMO"
        self.catalog.save(replace(self.saved(), confidence="manual"))
        self.window._fill_torrents([self.remote(destination)])
        self.assertEqual(self.saved().confidence, "servidor")
        source = self.root / "DEMO.Serie.S02E02.torrent"
        make_torrent(source, byte=b"z")
        self.window.import_files([str(source)])
        pending = next(r for r in self.catalog.list_records() if r.source == str(source.resolve()))
        self.assertEqual(pending.destination, "/library/series")
        self.assertNotIn(destination, self.group._destination_options("Serie"))

    def test_a_repeated_observation_does_not_start_a_write_transaction(self):
        self.window._fill_torrents([self.remote()])
        statements = []
        self.catalog._conn.set_trace_callback(statements.append)
        try:
            self.window._fill_torrents([self.remote()])
        finally:
            self.catalog._conn.set_trace_callback(None)
        writes = [sql for sql in statements if sql.startswith(("BEGIN", "UPDATE", "COMMIT"))]
        self.assertEqual(writes, [])

    def test_sync_failure_rolls_back_locations_and_keeps_the_error_visible(self):
        other = replace(self.saved(), source="otra.torrent", destination="/anterior/otra")
        self.catalog.save(other)
        update = self.catalog.update_observed_destination
        calls = []

        def fail_second(record, destination):
            calls.append(record.source)
            if len(calls) == 2:
                raise CatalogError("disco lleno")
            return update(record, destination)

        with mock.patch.object(self.catalog, "update_observed_destination", side_effect=fail_second):
            self.window._fill_torrents([self.remote()])
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.saved().destination, self.original.destination)
        self.assertEqual(self.catalog.list_records()[1], other)
        self.assertIn("disco lleno", self.group.status_label.text())
        self.assertEqual(self.catalog.list_sends(), self.history)

    def test_unreadable_history_does_not_update_locations(self):
        with mock.patch.object(self.catalog, "list_sends", side_effect=CatalogError("no legible")):
            self.window._fill_torrents([self.remote()])
        self.assertEqual(self.saved().destination, self.original.destination)
        self.assertIn("historial", self.group.status_label.text())


class ObservedDestinationWriteTests(unittest.TestCase):
    def setUp(self):
        from tests.test_catalog import record
        self.catalog = Catalog(":memory:")
        self.addCleanup(self.catalog.close)
        self.original = record(server="http://servidor-a")
        self.catalog.save(self.original)

    def test_directed_update_preserves_all_other_fields(self):
        self.assertTrue(self.catalog.update_observed_destination(self.original, "/observada"))
        self.assertEqual(self.catalog.list_records(), [replace(self.original, destination="/observada", confidence="servidor")])

    def test_deleted_or_reidentified_rows_are_not_recreated_or_overwritten(self):
        self.catalog.delete(self.original.source, self.original.server)
        self.assertFalse(self.catalog.update_observed_destination(self.original, "/observada"))
        self.assertEqual(self.catalog.list_records(), [])
        changed = replace(self.original, info_hash_v1="f" * 40)
        self.catalog.save(changed)
        self.assertFalse(self.catalog.update_observed_destination(self.original, "/observada"))
        self.assertEqual(self.catalog.list_records(), [changed])

    def test_stale_destination_does_not_overwrite_another_correction(self):
        corrected = replace(self.original, destination="/corregida", title="Título nuevo")
        self.catalog.save(corrected)
        self.assertFalse(self.catalog.update_observed_destination(self.original, "/observada"))
        self.assertEqual(self.catalog.list_records(), [corrected])

    def test_update_does_not_touch_the_same_source_in_another_server(self):
        other = replace(self.original, server="http://servidor-b")
        self.catalog.save(other)
        self.catalog.update_observed_destination(self.original, "/observada")
        self.assertEqual(self.catalog.list_records()[1], other)
