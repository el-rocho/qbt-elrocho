"""Caché reconstruible: nunca sustituye las decisiones de la ficha local."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from qbt.backup import BackupError, create_backup
from qbt.catalog import Catalog, CatalogError, LocalRecord
from qbt.restore import (
    apply_pending_restore, inspect_backup, prepare_restore,
)

A, B = "http://one", "http://two"
V1, V2 = "a" * 40, "b" * 64
STAMP = "2026-12-14T09:00:00+00:00"


class InventoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "qbt-elrocho.sqlite3"
        self.record = LocalRecord("a.torrent", V1, V2, "Serie", "Corregido", 1,
                                  None, "manual", "/elegida", True, server=A)

    def legacy(self):
        from tests.test_observed_locations_hardening import _V6_RECORDS, _V6_SEND_HISTORY, _OBSERVED
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(_V6_RECORDS)
            db.execute(_V6_SEND_HISTORY)
            db.execute("CREATE TABLE observed_locations (" + ", ".join(_OBSERVED) + ")")
            db.execute("INSERT INTO records VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                       ("a.torrent", V1, V2, "Serie", "Corregido", 1, None,
                        "manual", "/elegida", 1, "", A))
            db.execute("INSERT INTO send_history VALUES (7,?,?,?,?,?,?,?,?,?)",
                       ("a.torrent", V1, V2, "Histórico", "/enviada", A, STAMP, "ok", ""))
            db.execute("INSERT INTO observed_locations VALUES (?,?,?,?)", (A, V1, V2, "/vista"))
            db.execute("PRAGMA user_version=6")

    def test_backup_before_migration_preserves_all_local_state(self):
        self.legacy()
        with closing(Catalog(self.path)) as catalog:
            self.assertEqual(catalog.list_records(), [self.record])
            self.assertEqual(catalog.list_sends()[0].destination, "/enviada")
            self.assertEqual(catalog.last_observed_location(A, V1, V2), "/vista")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 7)
            self.assertEqual(db.execute("SELECT id FROM send_history").fetchall(), [(7,)])
            self.assertEqual(db.execute("SELECT * FROM remote_torrents").fetchall(), [])
        Catalog(self.path).close()
        copies = list(self.root.glob("qbt-elrocho-copia-*/catalog.sqlite3"))
        self.assertEqual(len(copies), 1)
        with closing(sqlite3.connect(copies[0])) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 6)
            self.assertEqual(db.execute("SELECT title FROM records").fetchone()[0], "Corregido")
        inspect_backup(copies[0].parent).discard()

    def test_missing_cache_is_rebuilt_without_losing_local_records(self):
        with closing(Catalog(self.path)) as cat:
            cat.save(self.record)
            cat.inventory.store(A, [self.row])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TABLE inventory_sync")
        with closing(Catalog(self.path)) as cat:
            self.assertEqual(cat.list_records(), [self.record])
            self.assertIsNone(cat.inventory.match(A, V1, V2))
            self.assertTrue(cat.inventory.store(A, [self.row]))

    def test_symlink_migration_backs_up_the_actual_database(self):
        self.legacy()
        link = self.root / "alias.sqlite3"
        try:
            link.symlink_to(self.path)
        except OSError as exc:
            self.skipTest(str(exc))
        with closing(Catalog(link)) as cat:
            self.assertEqual(cat.list_records(), [self.record])
        self.assertTrue(link.is_symlink())
        self.assertEqual(len(list(self.root.glob("qbt-elrocho-copia-*/catalog.sqlite3"))), 1)

    def test_directory_has_its_own_limit_and_rejects_duplicate_paths(self):
        with closing(Catalog(self.path)) as cat:
            rows = [dict(name=str(i), type="file") for i in range(2001)]
            self.assertTrue(cat.inventory.store(A, rows, root="/media"))
            self.assertFalse(cat.inventory.store(A, rows[:1] * 2, root="/media"))
            self.assertEqual(len(cat.inventory.load(A, "/media").rows), len(rows))

    def test_backup_failure_prevents_migration(self):
        self.legacy()
        before = self.path.read_bytes()
        with patch("qbt.backup.create_backup", side_effect=BackupError("sin espacio")):
            with self.assertRaisesRegex(CatalogError, "sin espacio"):
                Catalog(self.path)
        self.assertEqual(self.path.read_bytes(), before)

    def test_reserved_names_fail_before_creating_repeated_backups(self):
        self.legacy()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE inventory_sync (other TEXT)")
        before = self.path.read_bytes()
        with self.assertRaises(CatalogError):
            Catalog(self.path)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(list(self.root.glob("qbt-elrocho-copia-*")))

    def test_ddl_failure_rolls_back_whole_migration(self):
        self.legacy()
        before = self.path.read_bytes()
        with patch.dict("qbt.inventory.SCHEMA", {"broken": "CREATE TABLE broken ("}):
            with self.assertRaises(CatalogError):
                Catalog(self.path)
        self.assertEqual(self.path.read_bytes(), before)

    row = dict(hash=V1, infohash_v1=V1, infohash_v2=V2, name="Remoto",
               state="moving", save_path="/temporal", content_path="/temporal/x",
               files=[{"name": "x", "size": 12}])

    def test_servers_and_originals_are_independent(self):
        from dataclasses import replace
        with closing(Catalog(self.path)) as cat:
            cat.save(self.record)
            cat.save(replace(self.record, source="b.torrent"))
            cache = cat.inventory
            cache.store(A, [self.row], at=STAMP)
            cache.store(B, [dict(self.row, name="Otro")])
            self.assertEqual(cache.match(A, V1, V2), V1)
            self.assertEqual(cache.match(A, None, V2), V1)
            self.assertIsNone(cache.match(A, V1, "f" * 64))
            self.assertEqual(len(cache.load(A).rows), 1)
            cache.clear(A)
            self.assertIsNone(cache.load(A))
            self.assertEqual(cache.load(B).rows[0]["name"], "Otro")
            self.assertEqual([r.title for r in cat.list_records()], ["Corregido"] * 2)
            self.assertIsNone(cat.last_observed_location(A, V1, V2))

    def test_short_identifier_is_not_a_full_identity(self):
        with closing(Catalog(self.path)) as cat:
            cache = cat.inventory
            cache.store(A, [dict(hash=V2[:40], name="v2", infohash_v2=V2)])
            self.assertIsNone(cache.match(A, V2[:40], None))
            self.assertEqual(cache.match(A, None, V2), V2[:40])
            cache.store(B, [dict(hash=V2[:40], name="sin familia")])
            self.assertIsNone(cache.match(B, V2[:40], None))

    def test_partial_conflicting_and_failed_reads_keep_last_good(self):
        with closing(Catalog(self.path)) as cat:
            cache = cat.inventory
            cache.store(A, [self.row], at=STAMP)
            for rows in ([self.row, self.row], [dict(self.row, hash="bad")],
                         [dict(self.row, info_hash_v1="f" * 40)],
                         [dict(self.row, infohash_v1="f" * 40)],
                         [dict(self.row, infohash_v2=V2[:-1])]):
                self.assertFalse(cache.store(A, rows))
                self.assertEqual(cache.load(A).coverage, "partial")
            cache.fail(A, "conexión")
        with closing(Catalog(self.path)) as cat:
            snap = cat.inventory.load(A)
            self.assertEqual(snap.succeeded_at, STAMP)
            self.assertEqual(snap.failure, "conexión")
            self.assertEqual(snap.rows[0]["files"], self.row["files"])
            self.assertEqual(snap.rows[0]["state"], "moving")

    def test_physical_listing_independent_of_torrent_and_failure(self):
        with closing(Catalog(self.path)) as cat:
            cache = cat.inventory
            cache.store(A, [self.row])
            cache.store(A, [dict(name="x", type="file", size=12, hashes=[V1]),
                            dict(name="vacía", type="dir")], root="/media")
            self.assertEqual(cache.linked_hashes(A, "/media", "/media/x"), [V1])
            cache.store(A, [])
            self.assertEqual(cache.linked_hashes(A, "/media", "/media/x"), [])
            cache.fail(A, "red", root="/media")
            self.assertFalse(cache.store(A, [dict(name="../x", type="file")], root="/media"))
            self.assertEqual(cache.load(A).rows, [])
            self.assertEqual(len(cache.load(A, "/media").rows), 2)
            self.assertIsNone(cache.load(B, "/media"))
            self.assertIsNone(cache.load(A, "/otra"))

    def test_restore_keeps_cache_without_promoting_it_to_live_data(self):
        with closing(Catalog(self.path)) as cat:
            cat.save(self.record)
            cat.inventory.store(A, [self.row], at=STAMP)
            cat.inventory.store(A, [dict(name="x", type="file")], root="/media", at=STAMP)
        folder = create_backup(self.root, catalog_path=self.path).path
        settings = self.root / "qbt-elrocho.ini"
        inspection = inspect_backup(folder, work_root=self.root)
        try:
            prepare_restore(settings, inspection, catalog_path=self.path)
        finally:
            inspection.discard()
        with closing(Catalog(self.path)) as cat:
            cat.inventory.clear(A)
        apply_pending_restore(settings)
        with closing(Catalog(self.path)) as cat:
            self.assertEqual(cat.list_records(), [self.record])
            self.assertEqual(cat.inventory.load(A).succeeded_at, STAMP)
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QApplication
        from qbt.config import AppConfig, DirectoryConfig, save
        from qbt.app import MainWindow
        app = QApplication.instance() or QApplication([])
        save(AppConfig(base_url=A, connection_mode="remote", setup_completed=True,
                       directories=(DirectoryConfig("/media", "Serie", A),)),
             settings.with_suffix(".json"))
        window = MainWindow(settings=QSettings(str(settings), QSettings.Format.IniFormat),
                            catalog_path=self.path)
        try:
            self.assertEqual(window.torrents_table.item(0, 0).text(), "Remoto")
            self.assertIn("2026-12-14", window.torrents_status_label.text())
            self.assertIn("pendiente", window.torrents_status_label.text())
            self.assertFalse(window.local_group._remote_torrents)
            self.assertFalse(window._directory_cache)
            self.assertIn("pendiente", window.directory_cache_label.text())
            self.assertEqual(window.directory_tables["/media"].rowCount(), 1)
            window._active_id = 1
            window._active_server = B
            window._on_success(1, "torrents", [])
            self.assertEqual(window.torrents_table.rowCount(), 1)
            window._active_server = A
            window._batch = True
            window._on_success(1, "torrents", [dict(self.row, name="Actual")])
            window._batch = False
            window._finish_review(A, [], [dict(self.row, name="Solo revisión")], {}, ("/media",), True, {})
        finally:
            window.close()
            app.processEvents()
        with closing(Catalog(self.path)) as cat:
            self.assertEqual(cat.inventory.load(A).rows[0]["name"], "Actual")
            self.assertEqual(cat.inventory.load(A).rows[0]["files"], self.row["files"])

    def test_offline_startup_displays_last_known_server_without_authorizing_it(self):
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QApplication
        from qbt.config import AppConfig, save
        from qbt.app import MainWindow
        app = QApplication.instance() or QApplication([])
        with closing(Catalog(self.path)) as cat:
            cat.inventory.store(A, [self.row], at=STAMP)
            cat.inventory.store(B, [dict(self.row, name="Distinto")])
        save(AppConfig(connection_mode="offline", setup_completed=True, remote_url=A),
             self.path.with_suffix(".json"))
        settings = QSettings(str(self.path.with_suffix(".ini")), QSettings.Format.IniFormat)
        with patch("qbt.app.QBittorrentClient") as client:
            window = MainWindow(settings=settings, catalog_path=self.path)
            try:
                window.startup_query()
                client.assert_not_called()
                self.assertEqual(window.torrents_table.rowCount(), 1)
                self.assertIn(A, window.torrents_status_label.text())
                self.assertIn("Sin conexión", window.torrents_status_label.text())
                self.assertFalse(window.local_group._remote_checked)
                self.assertEqual(window._current_server(), "")
            finally:
                window.close()
                app.processEvents()

    def test_incomplete_or_conflicting_refresh_cannot_replace_rows(self):
        with closing(Catalog(self.path)) as cat:
            cache = cat.inventory
            cache.store(A, [self.row], at=STAMP)
            other = dict(self.row, hash="f" * 40, infohash_v1="f" * 40)
            self.assertFalse(cache.store(A, [self.row, other]))
            self.assertFalse(cache.store(A, [dict(self.row, save_path="../tmp")]))
            self.assertFalse(cache.store(A, [], root="../tmp"))
            self.assertEqual(cache.load(A).succeeded_at, STAMP)
            self.assertEqual(cache.match(A, V1, V2), V1)

    def test_failed_insert_rolls_back_old_snapshot_and_date(self):
        with closing(Catalog(self.path)) as cat:
            cat.inventory.store(A, [self.row], at=STAMP)
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("""CREATE TRIGGER broken BEFORE INSERT ON remote_torrents
                              BEGIN SELECT RAISE(ABORT, 'fallo de prueba'); END""")
            with self.assertRaises((sqlite3.Error, CatalogError)):
                cat.inventory.store(A, [dict(self.row, name="Cambio")])
            snap = cat.inventory.load(A)
            self.assertEqual(snap.succeeded_at, STAMP)
            self.assertEqual(snap.rows[0]["name"], "Remoto")
