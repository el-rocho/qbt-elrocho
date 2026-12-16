"""Hallazgos de revisión sobre la ubicación observada.

Cubre cuatro defectos de integridad/UX detectados al revisar la recuperación de
observaciones y un defecto de validación en la restauración:

* una observación vieja no puede imponerse a una fotografía remota fiable;
* una observación fuera de las raíces no puede convertirse en destino de una
  revisión pendiente que todavía se puede enviar;
* la migración v5→6 rescata las ubicaciones que el servidor ya declaró;
* una revisión enviada sin observación no presenta una propuesta como si fuera
  la ubicación real y conserva la ruta histórica separada;
* una copia v6 sin ``observed_locations`` no se restaura.
"""

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from qbt import restore
from qbt.app import MainWindow
from qbt.catalog import Catalog, CatalogError
from qbt.config import AppConfig, DirectoryConfig, save as save_config
from qbt.restore import RestoreError
from tests.test_local_review import make_torrent

SERVER_A = "http://servidor-a"
SERVER_B = "http://servidor-b"
V1 = "a" * 40
OTHER_V1 = "c" * 40
V2 = "b" * 64
DEMO_NAME = "DEMO Serie"
ROOT = "/library/series"


class _WindowCase(unittest.TestCase):
    """Ventana real con una raíz de series asociada al servidor A."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.server = SERVER_A
        save_config(AppConfig(
            base_url=self.server, connection_mode="remote", setup_completed=True,
            directories=(DirectoryConfig(ROOT, "Serie", self.server),),
        ), self.root / "prefs.json")
        self.settings = QSettings(
            str(self.root / "prefs.ini"), QSettings.Format.IniFormat
        )
        self.window = MainWindow(
            settings=self.settings, catalog_path=self.root / "catalog.sqlite3"
        )
        self.addCleanup(self.dispose)
        self.source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(self.source)
        self.window.import_files([str(self.source)])
        self.group = self.window.local_group
        self.catalog = self.group._catalog
        assert self.catalog is not None
        self.record = self.catalog.list_records()[0]
        self.v1 = self.record.info_hash_v1
        assert self.v1 is not None

    def dispose(self):
        self.window.close()
        self.window.deleteLater()
        QApplication.processEvents()

    def remote(self, destination, **fields):
        return {"hash": self.v1, "name": DEMO_NAME, "save_path": destination,
                **fields}

    def saved(self):
        records = [r for r in self.catalog.list_records()
                   if r.source == str(self.source.resolve()) and r.server == self.server]
        self.assertEqual(len(records), 1)
        return records[0]

    def observation(self, server=None, v1=None, v2=None):
        return self.catalog.last_observed_location(
            server or self.server, self.v1 if v1 is None else v1, v2
        )

    def remove_review(self):
        self.group.set_remote_unreliable()
        self.window.local_table.selectRow(0)
        self.group.remove_selected()
        self.assertEqual(self.catalog.list_records(), [])

    def combo(self):
        return self.window.local_table.cellWidget(0, 5)

    def warnings(self):
        return self.window.local_table.item(0, 8).text()


class FreshSnapshotPreferenceTests(_WindowCase):
    """Una foto remota fiable manda sobre la observación guardada."""

    def _observe_and_delete(self, old="/library/series/vieja"):
        self.window._fill_torrents([self.remote(old)])
        self.assertEqual(self.observation(), old)
        self.remove_review()
        self.assertEqual(self.observation(), old)

    def test_a_fresh_reliable_snapshot_beats_the_stored_observation(self):
        self._observe_and_delete()
        fresh = "/library/series/nueva"
        self.window._fill_torrents([self.remote(fresh)])

        self.window.import_files([str(self.source)])

        reimported = self.saved()
        self.assertEqual(reimported.destination, fresh)
        self.assertEqual(reimported.confidence, "servidor")
        # Añadir no publica observaciones: solo lee el inventario.
        self.assertEqual(self.observation(), ROOT + "/vieja")

    def _assert_snapshot_is_ignored(self, torrents, expected=ROOT):
        self._observe_and_delete()
        self.window._fill_torrents(torrents)
        self.window.import_files([str(self.source)])
        self.assertEqual(self.saved().destination, expected)
        self.assertEqual(self.observation(), "/library/series/vieja")

    def test_moving_suspends_old_observation_until_stable_refresh(self):
        self._observe_and_delete()
        self.window._fill_torrents([self.remote(ROOT + "/temporal", state="moving")])
        self.window.import_files([str(self.source)])
        self.assertEqual(self.saved().destination, ROOT)
        self.assertEqual(self.observation(), ROOT + "/vieja")
        self.assertTrue(self.group._remote_present(self.saved()))
        self.assertFalse(self.saved().included)
        self.window._fill_torrents([self.remote(ROOT + "/final", state="uploading")])
        self.assertEqual(self.saved().destination, ROOT + "/final")
        self.assertEqual(self.saved().info_hash_v1, self.v1)
        self.assertEqual(self.observation(), ROOT + "/final")
        assert self.catalog is not None
        self.assertEqual(len(self.catalog.list_records()), 1)

    def test_moving_read_after_import_withdraws_previously_suggested_path(self):
        self._observe_and_delete()
        self.window._fill_torrents([self.remote(ROOT + "/vieja")])
        self.window.import_files([str(self.source)])
        self.assertEqual(self.saved().destination, ROOT + "/vieja")
        self.window._fill_torrents([self.remote(ROOT + "/temporal", state="moving")])
        self.assertEqual(self.saved().destination, ROOT)
        self.assertEqual(self.observation(), ROOT + "/vieja")
        self.window._fill_torrents([self.remote(ROOT + "/final", state="uploading")])
        self.assertEqual(self.saved().destination, ROOT + "/final")

    def test_moving_survives_incomplete_refresh_until_verified_location(self):
        assert self.v1 is not None
        self.window._fill_torrents([self.remote(ROOT + "/temporal", state="moving")])
        self.window._fill_torrents([self.remote(ROOT + "/dudosa", hash=self.v1[:39])])
        self.assertIsNone(self.observation())
        self.window._fill_torrents([self.remote(ROOT + "/final", state="uploading")])
        self.assertEqual(self.saved().destination, ROOT + "/final")

    def test_moving_does_not_reuse_catalog_or_overwrite_manual_choice(self):
        self.group._change(self.record.source, destination=ROOT + "/elegida")
        self.window._fill_torrents([self.remote(ROOT + "/temporal", state="moving")])
        proposed = self.group._proposed_destination("Serie", self.record.title, 2)
        self.assertNotEqual(proposed.destination, ROOT + "/elegida")
        self.assertNotIn(ROOT + "/elegida", self.group._destination_options("Serie"))
        self.window._fill_torrents([self.remote(ROOT + "/final", state="uploading")])
        self.assertEqual(self.saved().destination, ROOT + "/elegida")
        self.assertEqual(self.saved().confidence, "manual")
        self.assertEqual(self.observation(), ROOT + "/final")

    def test_ambiguous_snapshot_is_ignored(self):
        self._assert_snapshot_is_ignored([
            self.remote("/library/series/a"), self.remote("/library/series/b"),
        ], expected="")

    def test_incomplete_snapshot_is_ignored(self):
        self._assert_snapshot_is_ignored([
            self.remote("/library/series/incompleto", hash=self.v1[:39]),
        ])

    def test_unreliable_snapshot_is_ignored(self):
        self._observe_and_delete()
        self.window._fill_torrents([self.remote("/library/series/nueva")])
        self.group.set_remote_unreliable()

        self.window.import_files([str(self.source)])

        self.assertEqual(self.saved().destination, ROOT)

    def test_relative_snapshot_path_is_ignored(self):
        self._assert_snapshot_is_ignored([self.remote("relative/ruta")])

    def test_snapshot_path_with_parent_reference_is_ignored(self):
        self._assert_snapshot_is_ignored(
            [self.remote("/library/series/../fuera")]
        )

    def test_snapshot_outside_roots_does_not_choose_the_pending_destination(self):
        self._observe_and_delete()
        self.window._fill_torrents([self.remote("/etc/torrents")])

        self.window.import_files([str(self.source)])

        pending = self.saved()
        # La consulta orienta la revisión sin escribir nuevas observaciones.
        self.assertEqual(self.observation(), ROOT + "/vieja")
        self.assertEqual(pending.destination, ROOT)
        self.assertNotEqual(pending.destination, "/etc/torrents")

    def test_a_snapshot_from_another_server_is_never_reused(self):
        self.window._fill_torrents([self.remote("/library/series/solo-a")])
        self.remove_review()

        self.window.url_edit.setText(SERVER_B)
        self.window.import_files([str(self.source)])

        imported = next(r for r in self.catalog.list_records()
                        if r.server == SERVER_B)
        self.assertNotEqual(imported.destination, "/library/series/solo-a")
        self.assertEqual(imported.destination, "")
        self.assertIsNone(self.observation(server=SERVER_B))


class OutOfRootsObservationTests(_WindowCase):
    """Una observación fuera de raíces solo se muestra en enviados."""

    def test_pending_reimport_keeps_the_proposal_when_the_observation_is_outside(self):
        self.catalog.remember_observed_location(
            self.server, self.v1, None, "/fuera/de/raices"
        )
        self.remove_review()

        self.window.import_files([str(self.source)])

        pending = self.saved()
        self.assertEqual(pending.destination, ROOT)
        self.assertNotEqual(pending.confidence, "servidor")
        # Sigue siendo enviable a la propuesta, nunca a la ruta observada.
        self.assertTrue(pending.included)
        self.assertFalse(self.group._send_locked(pending))

    def test_sent_reimport_shows_the_outside_observation_with_a_warning(self):
        sent = replace(self.record, destination=f"{ROOT}/elegida")
        self.group.record_send(
            sent, self.server, "2026-12-11T10:00:00+00:00", "ok"
        )
        self.catalog.remember_observed_location(
            self.server, self.v1, None, "/fuera/de/raices"
        )
        self.remove_review()
        self.window._fill_torrents([self.remote("/fuera/de/raices")])
        self.window.import_files([str(self.source)])

        reimported = self.saved()
        self.assertEqual(reimported.destination, "/fuera/de/raices")
        self.assertEqual(reimported.confidence, "servidor")
        self.assertFalse(reimported.included)
        self.assertTrue(self.group._send_locked(reimported))
        self.assertFalse(self.combo().isEnabled())
        self.assertIn("fuera de las carpetas configuradas", self.warnings())


class SentWithoutObservationTests(_WindowCase):
    """Un enviado sin observación no inventa una ubicación observada."""

    def setUp(self):
        super().setUp()
        self.history_destination = f"{ROOT}/elegida-al-enviar"
        self.group.record_send(
            replace(self.record, destination=self.history_destination),
            self.server, "2026-12-11T10:00:00+00:00", "ok",
        )
        self.history = self.catalog.list_sends()
        self.remove_review()

    def test_reimport_uses_an_empty_destination_and_keeps_history_separate(self):
        self.window.import_files([str(self.source)])

        reimported = self.saved()
        self.assertEqual(reimported.destination, "")
        self.assertNotEqual(reimported.confidence, "servidor")
        self.assertFalse(reimported.included)
        self.assertTrue(self.group._send_locked(reimported))
        self.assertNotIn(reimported, self.group.included_records())
        self.assertFalse(self.combo().isEnabled())
        self.assertEqual(self.catalog.list_sends(), self.history)

        text = self.warnings()
        self.assertIn("destino del envío registrado", text.lower())
        self.assertIn(self.history_destination, text)
        self.assertNotIn("elegir destino", text.lower())

    def test_tooltip_does_not_claim_a_saved_observation_that_does_not_exist(self):
        self.window.import_files([str(self.source)])

        tooltip = self.combo().toolTip()
        self.assertIn("Destino del envío registrado", tooltip)
        self.assertIn(self.history_destination, tooltip)
        self.assertNotIn("Última ubicación guardada", tooltip)
        self.assertNotIn("Última ubicación observada", tooltip)


_V5_RECORDS = (
    "CREATE TABLE records ("
    " source TEXT NOT NULL, info_hash_v1 TEXT, info_hash_v2 TEXT,"
    " kind TEXT NOT NULL, title TEXT NOT NULL, season INTEGER,"
    " quality TEXT, confidence TEXT NOT NULL, destination TEXT NOT NULL,"
    " included INTEGER NOT NULL CHECK (included IN (0, 1)),"
    " error TEXT NOT NULL DEFAULT '', server TEXT NOT NULL DEFAULT '',"
    " PRIMARY KEY (server, source))"
)

_V5_SEND_HISTORY = (
    "CREATE TABLE send_history ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL,"
    " info_hash_v1 TEXT, info_hash_v2 TEXT, title TEXT NOT NULL,"
    " destination TEXT NOT NULL, server TEXT NOT NULL, sent_at TEXT NOT NULL,"
    " result TEXT NOT NULL CHECK (result IN ('ok', 'error')),"
    " message TEXT NOT NULL DEFAULT '')"
)


class MigrationRescueTests(unittest.TestCase):
    """v5→6 rescata solo ubicaciones de servidor íntegras y no ambiguas."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)

    def make_v5(self, rows):
        path = self.dir / "v5.sqlite3"
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(_V5_RECORDS)
            conn.execute(_V5_SEND_HISTORY)
            for row in rows:
                conn.execute(
                    "INSERT INTO records (source, info_hash_v1, info_hash_v2,"
                    " kind, title, season, quality, confidence, destination,"
                    " included, server) VALUES (?, ?, ?, 'Serie', 'T', 1,"
                    " '1080p', ?, ?, 1, ?)",
                    row,
                )
            conn.execute(
                "INSERT INTO send_history (source, info_hash_v1, info_hash_v2,"
                " title, destination, server, sent_at, result)"
                " VALUES ('a.torrent', ?, NULL, 'T', '/historico', ?,"
                " '2026-12-01T00:00:00+00:00', 'ok')",
                (V1, SERVER_A),
            )
            conn.execute("PRAGMA user_version=5")
        return path

    def open_catalog(self, path):
        catalog = Catalog(path)
        self.addCleanup(catalog.close)
        return catalog

    def test_server_confidence_rows_are_rescued_without_rewriting_audit(self):
        path = self.make_v5([
            ("a.torrent", V1, None, "servidor", "/library/series/observada",
             SERVER_A),
        ])
        with closing(sqlite3.connect(path)) as conn:
            before = conn.execute(
                "SELECT * FROM send_history ORDER BY id"
            ).fetchall()

        catalog = self.open_catalog(path)

        self.assertEqual(
            catalog.last_observed_location(SERVER_A, V1, None),
            "/library/series/observada",
        )
        with closing(sqlite3.connect(path)) as conn:
            after = conn.execute(
                "SELECT * FROM send_history ORDER BY id"
            ).fetchall()
            record = conn.execute(
                "SELECT confidence, destination FROM records"
            ).fetchone()
        self.assertEqual(after, before)
        self.assertEqual(record, ("servidor", "/library/series/observada"))

    def test_only_server_confidence_with_valid_identity_and_path_is_rescued(self):
        path = self.make_v5([
            # No procede del servidor: no se rescata.
            ("alta.torrent", OTHER_V1, None, "alta", "/library/series/alta",
             SERVER_A),
            # Hash truncado: no se rescata.
            ("corto.torrent", V1[:39], None, "servidor", "/library/series/corto",
             SERVER_A),
            # Sin hash completo: no se rescata.
            ("sinhash.torrent", None, None, "servidor", "/library/series/sin",
             SERVER_A),
            # Destinos no utilizables.
            ("relativo.torrent", "d" * 40, None, "servidor", "library/x",
             SERVER_A),
            ("vacio.torrent", "e" * 40, None, "servidor", "", SERVER_A),
            ("padre.torrent", "f" * 40, None, "servidor",
             "/library/series/../fuera", SERVER_A),
            ("control.torrent", "1" * 40, None, "servidor",
             "/library/series/\x00x", SERVER_A),
            # Sin servidor no se puede aislar.
            ("sinserver.torrent", "2" * 40, None, "servidor", "/library/x", ""),
        ])

        catalog = self.open_catalog(path)

        for v1 in (OTHER_V1, None, "d" * 40, "e" * 40, "f" * 40, "1" * 40,
                   "2" * 40):
            with self.subTest(v1=v1):
                self.assertIsNone(catalog.last_observed_location(SERVER_A, v1, None))
        # La consulta con un hash truncado se rechaza, no se responde con una
        # observación rescatada de otra identidad.
        with self.assertRaises(CatalogError):
            catalog.last_observed_location(SERVER_A, V1[:39], None)

    def test_conflicting_destinations_for_the_same_identity_are_not_rescued(self):
        path = self.make_v5([
            ("a.torrent", V1, None, "servidor", "/library/series/a", SERVER_A),
            ("b.torrent", V1, None, "servidor", "/library/series/b", SERVER_A),
        ])

        catalog = self.open_catalog(path)

        self.assertIsNone(catalog.last_observed_location(SERVER_A, V1, None))
        with closing(sqlite3.connect(path)) as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM observed_locations"
            ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_repeated_identical_rows_are_rescued_once(self):
        path = self.make_v5([
            ("a.torrent", V1, None, "servidor", "/library/series/a", SERVER_A),
            ("b.torrent", V1, None, "servidor", "/library/series/a", SERVER_A),
        ])

        catalog = self.open_catalog(path)

        self.assertEqual(
            catalog.last_observed_location(SERVER_A, V1, None),
            "/library/series/a",
        )
        with closing(sqlite3.connect(path)) as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM observed_locations"
            ).fetchone()[0]
        self.assertEqual(count, 1)


class RestoreObservedTableTests(unittest.TestCase):
    """La restauración no acepta un catálogo v6 sin la tabla de observaciones."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)
        self.work = self.dir / "trabajo"
        self.work.mkdir()

    def make_v6(self, *, observed_columns=None):
        path = self.dir / "catalog.sqlite3"
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(_V5_RECORDS)
            conn.execute(_V5_SEND_HISTORY)
            if observed_columns is not None:
                conn.execute(
                    "CREATE TABLE observed_locations ("
                    + ", ".join(observed_columns) + ")"
                )
            conn.execute("PRAGMA user_version=6")
        return path

    def test_v6_without_observed_locations_is_rejected(self):
        path = self.make_v6()

        with self.assertRaises(RestoreError) as caught:
            restore._validate_catalog_bytes(path, self.work)

        self.assertIn("observed_locations", str(caught.exception))

    def test_v6_with_incomplete_observed_columns_is_rejected(self):
        path = self.make_v6(observed_columns=(
            "server TEXT NOT NULL", "info_hash_v1 TEXT NOT NULL",
            "info_hash_v2 TEXT NOT NULL",
        ))

        with self.assertRaises(RestoreError) as caught:
            restore._validate_catalog_bytes(path, self.work)

        self.assertIn("observed_locations", str(caught.exception))

    def test_complete_v6_catalog_is_accepted(self):
        path = self.make_v6(observed_columns=(
            "server TEXT NOT NULL", "info_hash_v1 TEXT NOT NULL DEFAULT ''",
            "info_hash_v2 TEXT NOT NULL DEFAULT ''",
            "destination TEXT NOT NULL",
            "PRIMARY KEY (server, info_hash_v1, info_hash_v2)",
        ))

        version, records, sends = restore._validate_catalog_bytes(path, self.work)

        self.assertEqual((version, records, sends), (6, 0, 0))


if __name__ == "__main__":
    unittest.main()
