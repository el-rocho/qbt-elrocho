"""Última ubicación observada: persistencia separada del historial inmutable.

La ubicación que qBitTorrent declara para un torrent no es la ruta que se eligió
al enviarlo. Este módulo comprueba que se conserva por identidad completa y
servidor, que sobrevive a la eliminación de la revisión y que al reimportar la
misma identidad se recupera en lugar de atribuir como actual una ruta histórica.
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

from qbt.app import MainWindow
from qbt.catalog import Catalog, CatalogError
from qbt.config import AppConfig, DirectoryConfig, save as save_config
from tests.test_catalog import record
from tests.test_local_review import make_torrent

SERVER_A = "http://servidor-a"
SERVER_B = "http://servidor-b"
V1 = "a" * 40
V2 = "b" * 64
# El nombre debe coincidir con el del torrent de ``make_torrent``: la propuesta
# de título no altera la identidad, pero mantiene la prueba legible.
DEMO_NAME = "DEMO Serie"


class ObservedLocationCatalogTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)

    def catalog(self, name="catalogo.sqlite3"):
        catalog = Catalog(self.dir / name)
        self.addCleanup(catalog.close)
        return catalog

    def test_observation_round_trips_across_reopen(self):
        path = self.dir / "catalogo.sqlite3"
        catalog = Catalog(path)
        catalog.remember_observed_location(SERVER_A, V1, None, "/observada")
        catalog.close()

        reopened = Catalog(path)
        self.addCleanup(reopened.close)
        self.assertEqual(
            reopened.last_observed_location(SERVER_A, V1, None), "/observada"
        )
        # No hay dato inventado para una identidad que nunca se observó.
        self.assertIsNone(reopened.last_observed_location(SERVER_A, "c" * 40, None))

    def test_last_observation_wins_for_the_same_identity(self):
        catalog = self.catalog()
        catalog.remember_observed_location(SERVER_A, V1, None, "/primera")
        catalog.remember_observed_location(SERVER_A, V1, None, "/segunda")

        self.assertEqual(
            catalog.last_observed_location(SERVER_A, V1, None), "/segunda"
        )

    def test_observation_survives_deleting_and_clearing_records(self):
        catalog = self.catalog()
        saved = record("a.torrent", info_hash_v1=V1, server=SERVER_A)
        catalog.save(saved)
        catalog.record_send(saved, SERVER_A, "2026-12-01T00:00:00+00:00", "ok")
        catalog.remember_observed_location(SERVER_A, V1, None, "/observada")

        self.assertTrue(catalog.delete(saved.source, saved.server))
        self.assertEqual(catalog.clear(), 0)

        self.assertEqual(catalog.list_records(), [])
        self.assertEqual(
            catalog.last_observed_location(SERVER_A, V1, None), "/observada"
        )
        self.assertEqual(len(catalog.list_sends()), 1)

    def test_observation_is_not_the_send_history_destination(self):
        catalog = self.catalog()
        saved = record(
            "a.torrent", info_hash_v1=V1, server=SERVER_A,
            destination="/elegida/al/enviar",
        )
        catalog.record_send(saved, SERVER_A, "2026-12-01T00:00:00+00:00", "ok")
        catalog.remember_observed_location(SERVER_A, V1, None, "/donde/estaba")

        self.assertEqual(
            catalog.last_observed_location(SERVER_A, V1, None), "/donde/estaba"
        )
        self.assertEqual(catalog.list_sends()[0].destination, "/elegida/al/enviar")

    def test_observations_are_isolated_by_server(self):
        catalog = self.catalog()
        catalog.remember_observed_location(SERVER_A, V1, None, "/solo-a")
        catalog.remember_observed_location(SERVER_B, V1, None, "/solo-b")

        self.assertEqual(
            catalog.last_observed_location(SERVER_A, V1, None), "/solo-a"
        )
        self.assertEqual(
            catalog.last_observed_location(SERVER_B, V1, None), "/solo-b"
        )
        self.assertIsNone(catalog.last_observed_location("http://servidor-c", V1, None))

    def test_ambiguous_compatible_observations_are_not_used(self):
        catalog = self.catalog()
        catalog.remember_observed_location(SERVER_A, V1, None, "/solo-v1")
        catalog.remember_observed_location(SERVER_A, V1, V2, "/con-v2")

        # Dos observaciones compatibles con la misma identidad: no se elige una.
        self.assertIsNone(catalog.last_observed_location(SERVER_A, V1, V2))
        self.assertIsNone(catalog.last_observed_location(SERVER_A, V1, None))

    def test_a_conflicting_hash_does_not_match(self):
        catalog = self.catalog()
        other_v2 = "c" * 64
        catalog.remember_observed_location(SERVER_A, V1, V2, "/primera")
        catalog.remember_observed_location(SERVER_A, V1, other_v2, "/segunda")

        self.assertEqual(
            catalog.last_observed_location(SERVER_A, V1, V2), "/primera"
        )
        self.assertEqual(
            catalog.last_observed_location(SERVER_A, V1, other_v2), "/segunda"
        )

    def test_incomplete_identity_never_returns_a_location(self):
        catalog = self.catalog()
        catalog.remember_observed_location(SERVER_A, V1, None, "/observada")

        self.assertIsNone(catalog.last_observed_location(SERVER_A, None, None))
        with self.assertRaises(CatalogError):
            catalog.last_observed_location(SERVER_A, V1[:39], None)

    def test_invalid_observations_are_rejected(self):
        catalog = self.catalog()
        for server, v1, v2, destination in (
            ("", V1, None, "/observada"),
            (SERVER_A, None, None, "/observada"),
            (SERVER_A, V1[:39], None, "/observada"),
            (SERVER_A, V1.upper(), None, "/observada"),
            (SERVER_A, V1, None, ""),
            (SERVER_A, V1, None, None),
        ):
            with self.subTest(server=server, v1=v1, v2=v2, destination=destination):
                with self.assertRaises(CatalogError):
                    catalog.remember_observed_location(server, v1, v2, destination)

        self.assertIsNone(catalog.last_observed_location(SERVER_A, V1, None))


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


def make_v5_catalog(path, *, rows=1, sends=1):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(_V5_RECORDS)
        conn.execute(_V5_SEND_HISTORY)
        for index in range(rows):
            conn.execute(
                "INSERT INTO records (source, info_hash_v1, kind, title, season,"
                " quality, confidence, destination, included, server)"
                " VALUES (?, ?, 'Serie', ?, 1, '1080p', 'alta', '/destino', 1, ?)",
                (f"peli-{index}.torrent", V1, f"Peli {index}", SERVER_A),
            )
        for index in range(sends):
            conn.execute(
                "INSERT INTO send_history (source, title, destination, server,"
                " sent_at, result) VALUES (?, 'Peli', '/destino', ?,"
                " '2026-12-01T00:00:00+00:00', 'ok')",
                (f"peli-{index}.torrent", SERVER_A),
            )
        conn.execute("PRAGMA user_version=5")


class ObservedLocationMigrationTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)

    def _tables(self, path):
        with closing(sqlite3.connect(path)) as conn:
            return {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }

    def test_v5_migration_adds_the_table_and_keeps_records_and_history(self):
        path = self.dir / "v5.sqlite3"
        make_v5_catalog(path, rows=2, sends=1)

        catalog = Catalog(path)
        self.addCleanup(catalog.close)

        self.assertEqual([r.source for r in catalog.list_records()],
                         ["peli-0.torrent", "peli-1.torrent"])
        self.assertEqual(len(catalog.list_sends()), 1)
        # Un catálogo existente no inventa ubicaciones observadas.
        self.assertIsNone(catalog.last_observed_location(SERVER_A, V1, None))

        with closing(sqlite3.connect(path)) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            columns = [row[1] for row in conn.execute(
                "PRAGMA table_info(observed_locations)"
            )]
        self.assertEqual(version, 7)
        self.assertIn("observed_locations", self._tables(path))
        self.assertEqual(
            columns, ["server", "info_hash_v1", "info_hash_v2", "destination"]
        )

    def test_v4_migration_also_creates_the_observation_table(self):
        from tests.test_catalog import make_v4_catalog

        path = self.dir / "v4.sqlite3"
        make_v4_catalog(path, [(1, "a.torrent", SERVER_A)],
                        sends=[("a.torrent", SERVER_A)])

        catalog = Catalog(path)
        self.addCleanup(catalog.close)

        self.assertEqual([r.source for r in catalog.list_records()],
                         ["a.torrent"])
        self.assertEqual(len(catalog.list_sends()), 1)
        self.assertIn("observed_locations", self._tables(path))
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(
                conn.execute("PRAGMA user_version").fetchone()[0], 7
            )

    def test_future_schema_is_still_rejected(self):
        path = self.dir / "futuro.sqlite3"
        make_v5_catalog(path)
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("PRAGMA user_version=8")

        with self.assertRaises(CatalogError) as caught:
            Catalog(path)
        self.assertIn("8", str(caught.exception))


class ObservedLocationReviewTests(unittest.TestCase):
    """Eliminar la ficha y reimportar el mismo torrent sin reenviarlo."""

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
        self.sent_destination = "/library/series/elegida-al-enviar"
        self.group.record_send(
            replace(self.original, destination=self.sent_destination),
            self.server, "2026-12-11T10:00:00+00:00", "ok",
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
        return {"hash": self.original.info_hash_v1, "name": DEMO_NAME,
                "save_path": destination, **fields}

    def remove_review(self):
        self.window.local_table.selectRow(0)
        self.group.remove_selected()
        self.assertEqual(self.catalog.list_records(), [])

    def observed(self):
        return self.catalog.last_observed_location(
            self.server, self.original.info_hash_v1, None
        )

    def test_observation_survives_delete_and_is_recovered_on_reimport(self):
        destination = "/library/series/Carpeta nueva"
        self.window._fill_torrents([self.remote(destination)])
        self.assertEqual(self.saved().destination, destination)
        self.assertEqual(self.observed(), destination)
        self.assertNotEqual(self.history[0].destination, destination)

        self.remove_review()
        # La ficha desaparece, pero la observación no pertenece a records.
        self.assertEqual(self.observed(), destination)

        self.window.import_files([str(self.source)])
        reimported = self.saved()
        self.assertEqual(reimported.destination, destination)
        self.assertEqual(reimported.confidence, "servidor")
        self.assertEqual(self.catalog.list_sends(), self.history)
        # El historial sigue prohibiendo reenviar la misma identidad.
        self.assertFalse(reimported.included)
        self.assertTrue(self.group._send_locked(reimported))
        self.assertNotIn(reimported, self.group.included_records())

    def test_observation_is_stored_even_when_the_reviewed_path_matches(self):
        self.window._fill_torrents([self.remote(self.original.destination)])

        self.assertEqual(self.observed(), self.original.destination)

    def test_moving_ambiguous_incomplete_or_unsafe_matches_are_not_stored(self):
        for torrents in (
            [self.remote("/library/series/moviendo", state="moving")],
            [self.remote("/library/series/a"), self.remote("/library/series/b")],
            [self.remote(hash=self.original.info_hash_v1[:39])],
            [self.remote("/library/series/../fuera")],
        ):
            with self.subTest(torrents=torrents):
                self.window._fill_torrents(torrents)
                self.assertIsNone(self.observed())

    def test_observations_are_isolated_by_server(self):
        destination = "/library/series/solo-servidor-a"
        self.window._fill_torrents([self.remote(destination)])

        self.assertEqual(self.observed(), destination)
        self.assertIsNone(self.catalog.last_observed_location(
            SERVER_B, self.original.info_hash_v1, None
        ))

    def test_reimport_on_another_server_does_not_reuse_the_observation(self):
        destination = "/library/series/solo-servidor-a"
        self.window._fill_torrents([self.remote(destination)])
        self.remove_review()

        self.window.url_edit.setText(SERVER_B)
        self.window.import_files([str(self.source)])

        reimported = next(r for r in self.catalog.list_records()
                          if r.server == SERVER_B)
        self.assertNotEqual(reimported.destination, destination)
        # Sin raíces ni observación para ese servidor, el respaldo es vacío.
        self.assertEqual(reimported.destination, "")

    def test_reimport_without_observation_does_not_present_a_proposal_as_location(self):
        self.remove_review()

        self.window.import_files([str(self.source)])
        reimported = self.saved()

        # Sin observación no se inventa una ubicación: ni la propuesta de las
        # raíces ni la ruta histórica se presentan como la ubicación actual.
        self.assertEqual(reimported.destination, "")
        self.assertNotEqual(reimported.destination, self.sent_destination)
        self.assertNotEqual(reimported.confidence, "servidor")
        self.assertFalse(reimported.included)
        self.assertTrue(self.group._send_locked(reimported))


class ObservedLocationResendTests(unittest.TestCase):
    """Sin envío previo, la identidad reimportada recupera la ubicación y puede enviarse."""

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
            directories=(DirectoryConfig("/library/series", "Serie", self.server),),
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
        self.pending = self.catalog.list_records()[0]

    def dispose(self):
        self.window.close()
        self.window.deleteLater()
        QApplication.processEvents()

    def test_reimport_ignores_historical_observation_and_stays_sendable(self):
        observed = "/library/series/Observada"
        self.window._fill_torrents([{
            "hash": self.pending.info_hash_v1, "name": DEMO_NAME,
            "save_path": observed,
        }])
        # La revisión pendiente conserva su destino revisado; solo se observa.
        self.assertEqual(
            self.catalog.list_records()[0].destination, self.pending.destination
        )
        self.assertEqual(self.catalog.last_observed_location(
            self.server, self.pending.info_hash_v1, None
        ), observed)

        # Sin foto remota fiable no se puede afirmar presencia; el reenvío no
        # está bloqueado porque nunca se envió esta identidad.
        self.group.set_remote_unreliable()
        self.window.local_table.selectRow(0)
        self.group.remove_selected()
        self.assertEqual(self.catalog.list_records(), [])

        self.window.import_files([str(self.source)])
        reimported = next(r for r in self.catalog.list_records()
                          if r.server == self.server)
        self.assertEqual(reimported.destination, self.pending.destination)
        self.assertNotEqual(reimported.destination, observed)
        self.assertTrue(reimported.included)
        self.assertIn(reimported, self.group.included_records())
        self.assertIsNotNone(self.group.send_record(reimported.source, self.server))


if __name__ == "__main__":
    unittest.main()
