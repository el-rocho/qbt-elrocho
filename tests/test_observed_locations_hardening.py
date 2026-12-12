"""Endurecimiento de la ubicación observada: aislamiento, coste y esquema.

Regresiones de la revisión independiente:

* las raíces que autorizan una observación se filtraban por tipo pero no por
  servidor, así que una raíz de otra instancia podía decidir el destino de una
  revisión pendiente;
* ``last_observed_location`` descartaba duplicados de identidad compatible que
  declaran el mismo destino (pérdida de dato) y recorría todas las
  observaciones del servidor en cada consulta;
* ``remember_observed_location`` solo comprobaba que la ruta no estuviera
  vacía, no su forma;
* un catálogo v6 sin ``observed_locations`` abría y fallaba después.
"""

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from qbt.catalog import Catalog, CatalogError
from qbt.config import DirectoryConfig
from qbt.local_review import LocalReviewPanel

SERVER_A = "http://servidor-a"
SERVER_B = "http://servidor-b"
V1 = "a" * 40
OTHER_V1 = "c" * 40
V2 = "b" * 64
OTHER_V2 = "d" * 64
DEMO_NAME = "DEMO Serie"


class _CatalogCase(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)

    def catalog(self, name="catalogo.sqlite3"):
        catalog = Catalog(self.dir / name)
        self.addCleanup(catalog.close)
        return catalog


class ObservedAgreementTests(_CatalogCase):
    """Duplicados compatibles: mismo destino se usa, destinos distintos fallan."""

    def test_compatible_rows_with_the_same_destination_are_used(self):
        catalog = self.catalog()
        catalog.remember_observed_location(SERVER_A, V1, None, "/observada")
        catalog.remember_observed_location(SERVER_A, V1, V2, "/observada")
        catalog.remember_observed_location(SERVER_A, None, V2, "/observada")

        self.assertEqual(
            catalog.last_observed_location(SERVER_A, V1, V2), "/observada"
        )
        self.assertEqual(
            catalog.last_observed_location(SERVER_A, V1, None), "/observada"
        )
        self.assertEqual(
            catalog.last_observed_location(SERVER_A, None, V2), "/observada"
        )

    def test_compatible_rows_with_different_destinations_fail_closed(self):
        catalog = self.catalog()
        catalog.remember_observed_location(SERVER_A, V1, None, "/una")
        catalog.remember_observed_location(SERVER_A, V1, V2, "/otra")

        self.assertIsNone(catalog.last_observed_location(SERVER_A, V1, None))
        self.assertIsNone(catalog.last_observed_location(SERVER_A, V1, V2))

    def test_distinct_identities_never_share_a_destination(self):
        catalog = self.catalog()
        catalog.remember_observed_location(SERVER_A, OTHER_V1, None, "/otra")
        catalog.remember_observed_location(SERVER_A, V1, OTHER_V2, "/cuarta")

        # Cada identidad conserva la suya; una v1 sola coincide con su fila.
        self.assertEqual(
            catalog.last_observed_location(SERVER_A, OTHER_V1, None), "/otra"
        )
        self.assertEqual(
            catalog.last_observed_location(SERVER_A, V1, None), "/cuarta"
        )
        # Un v2 distinto para la misma v1 declara otra identidad: no coincide.
        self.assertIsNone(catalog.last_observed_location(SERVER_A, V1, V2))

    def test_repeating_the_same_observation_does_not_rewrite_it(self):
        catalog = self.catalog()
        catalog.remember_observed_location(SERVER_A, V1, None, "/observada")
        conn = catalog._conn
        assert conn is not None
        before = conn.total_changes

        catalog.remember_observed_location(SERVER_A, V1, None, "/observada")
        changed = conn.total_changes

        self.assertEqual(changed, before)
        catalog.remember_observed_location(SERVER_A, V1, None, "/nueva")
        self.assertEqual(conn.total_changes, before + 1)

    def test_lookups_use_indexes_instead_of_scanning_the_server(self):
        catalog = self.catalog()
        catalog.remember_observed_location(SERVER_A, V1, V2, "/observada")
        statements: list[str] = []
        conn = catalog._conn
        assert conn is not None
        conn.set_trace_callback(statements.append)
        try:
            catalog.last_observed_location(SERVER_A, V1, None)
            catalog.last_observed_location(SERVER_A, None, V2)
            catalog.last_observed_location(SERVER_A, V1, V2)
        finally:
            conn.set_trace_callback(None)

        selects = [
            sql for sql in statements
            if sql.lstrip().upper().startswith("SELECT")
        ]
        self.assertEqual(len(selects), 3)
        # Cada consulta debe filtrar por identidad en el índice, no solo por
        # servidor: «(server=?)» a secas recorre toda la partición del servidor.
        expected_columns = (
            "info_hash_v1=?", "info_hash_v2=?", "info_hash_v1=?",
        )
        for sql, column in zip(selects, expected_columns):
            plan = conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()
            detail = " ".join(str(row[3]) for row in plan)
            with self.subTest(sql=sql):
                self.assertIn("SEARCH", detail.upper())
                self.assertIn(column, detail)
                self.assertNotIn("SCAN", detail.upper())


class ObservedDestinationValidationTests(_CatalogCase):
    def test_invalid_destinations_are_rejected_and_not_stored(self):
        catalog = self.catalog()
        for destination in (
            "relativa/ruta", "/library/../fuera", "/library/\x01rara", "   ",
        ):
            with self.subTest(destination=destination):
                with self.assertRaises(CatalogError):
                    catalog.remember_observed_location(
                        SERVER_A, V1, None, destination
                    )

        self.assertIsNone(catalog.last_observed_location(SERVER_A, V1, None))
        with closing(sqlite3.connect(self.dir / "catalogo.sqlite3")) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM observed_locations").fetchone()[0],
                0,
            )


_V6_RECORDS = (
    "CREATE TABLE records ("
    " source TEXT NOT NULL, info_hash_v1 TEXT, info_hash_v2 TEXT,"
    " kind TEXT NOT NULL, title TEXT NOT NULL, season INTEGER,"
    " quality TEXT, confidence TEXT NOT NULL, destination TEXT NOT NULL,"
    " included INTEGER NOT NULL CHECK (included IN (0, 1)),"
    " error TEXT NOT NULL DEFAULT '', server TEXT NOT NULL DEFAULT '',"
    " PRIMARY KEY (server, source))"
)

_V6_SEND_HISTORY = (
    "CREATE TABLE send_history ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL,"
    " info_hash_v1 TEXT, info_hash_v2 TEXT, title TEXT NOT NULL,"
    " destination TEXT NOT NULL, server TEXT NOT NULL, sent_at TEXT NOT NULL,"
    " result TEXT NOT NULL CHECK (result IN ('ok', 'error')),"
    " message TEXT NOT NULL DEFAULT '')"
)

_OBSERVED = (
    "server TEXT NOT NULL", "info_hash_v1 TEXT NOT NULL DEFAULT ''",
    "info_hash_v2 TEXT NOT NULL DEFAULT ''", "destination TEXT NOT NULL",
    "PRIMARY KEY (server, info_hash_v1, info_hash_v2)",
)


class ObservedSchemaTests(_CatalogCase):
    """La versión 6 promete la tabla: repararla o fallar al abrir, nunca después."""

    def make_v6(self, *, observed=None, wal=False):
        path = self.dir / "v6.sqlite3"
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(_V6_RECORDS)
            conn.execute(_V6_SEND_HISTORY)
            if observed is not None:
                conn.execute(
                    "CREATE TABLE observed_locations (" + ", ".join(observed) + ")"
                )
            conn.execute(
                "INSERT INTO records (source, info_hash_v1, kind, title, season,"
                " quality, confidence, destination, included, server)"
                " VALUES ('peli.torrent', ?, 'Serie', 'Peli', 1, '1080p',"
                " 'alta', '/destino', 1, ?)",
                (V1, SERVER_A),
            )
            conn.execute(
                "INSERT INTO send_history (source, title, destination, server,"
                " sent_at, result) VALUES ('peli.torrent', 'Peli', '/destino', ?,"
                " '2026-12-01T00:00:00+00:00', 'ok')",
                (SERVER_A,),
            )
            conn.execute("PRAGMA user_version=6")
        if wal:
            with closing(sqlite3.connect(path)) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
        return path

    def raw(self, path):
        with closing(sqlite3.connect(path)) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            tables = {
                row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            indexes = {
                row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                )
            }
            return version, tables, indexes

    def test_v6_without_the_table_is_repaired_without_bumping_the_version(self):
        path = self.make_v6()

        catalog = Catalog(path)
        self.addCleanup(catalog.close)

        self.assertEqual([r.source for r in catalog.list_records()], ["peli.torrent"])
        self.assertIsNone(catalog.last_observed_location(SERVER_A, V1, None))

        catalog.remember_observed_location(SERVER_A, V1, None, "/observada")
        self.assertEqual(
            catalog.last_observed_location(SERVER_A, V1, None), "/observada"
        )
        self.assertEqual(
            catalog.last_observed_location(SERVER_A, None, None), None
        )

        version, tables, indexes = self.raw(path)
        self.assertEqual(version, 6)
        self.assertIn("observed_locations", tables)
        self.assertIn("observed_locations_v2", indexes)

    def test_v6_with_an_incomplete_table_fails_at_open_without_touching_it(self):
        path = self.make_v6(observed=_OBSERVED[:3])
        before = path.read_bytes()

        with self.assertRaises(CatalogError) as caught:
            Catalog(path)

        self.assertIn("observed_locations", str(caught.exception))
        self.assertEqual(path.read_bytes(), before)
        _, tables, _ = self.raw(path)
        self.assertIn("observed_locations", tables)

    def test_readonly_v6_with_the_table_and_no_index_still_opens(self):
        path = self.make_v6(observed=_OBSERVED)
        path.chmod(0o444)
        self.addCleanup(path.chmod, 0o644)
        if os.access(path, os.W_OK):
            self.skipTest("el proceso puede escribir pese a 0444")

        catalog = Catalog(path)
        try:
            self.assertEqual(
                [r.source for r in catalog.list_records()], ["peli.torrent"]
            )
            self.assertIsNone(catalog.last_observed_location(SERVER_A, V1, None))
        finally:
            catalog.close()
        _, _, indexes = self.raw(path)
        # Sin permiso de escritura no se añade el índice, pero se puede leer.
        self.assertNotIn("observed_locations_v2", indexes)

    def test_readonly_v6_without_the_table_is_rejected_without_touching_it(self):
        path = self.make_v6(wal=True)
        path.chmod(0o444)
        self.addCleanup(path.chmod, 0o644)
        if os.access(path, os.W_OK):
            self.skipTest("el proceso puede escribir pese a 0444")
        before = path.read_bytes()

        with self.assertRaises(CatalogError) as caught:
            Catalog(path)

        self.assertIn("observed_locations", str(caught.exception))
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(Path(str(path) + "-wal").exists())
        self.assertFalse(Path(str(path) + "-shm").exists())


class ObservedRootIsolationTests(unittest.TestCase):
    """Una raíz de otra instancia no autoriza el destino observado."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "catalog.sqlite3"

    def panel(self, *directories, server=SERVER_A):
        panel = LocalReviewPanel(
            None, lambda: list(directories), lambda: {}, str(self.path),
            server=lambda: server,
        )
        self.addCleanup(self.dispose, panel)
        return panel

    def dispose(self, panel):
        panel.close_catalog()
        panel.close()
        panel.deleteLater()
        QApplication.processEvents()

    def test_roots_are_filtered_by_the_active_server(self):
        panel = self.panel(
            DirectoryConfig("/library/series-b", "Serie", SERVER_B),
            DirectoryConfig("/library/series-a", "Serie", SERVER_A),
        )

        self.assertEqual(
            panel._compatible_roots("Serie", SERVER_A), ["/library/series-a"]
        )
        self.assertEqual(
            panel._compatible_roots("Serie", SERVER_B), ["/library/series-b"]
        )
        self.assertEqual(panel._compatible_roots("Película", SERVER_A), [])

    def test_an_observation_inside_another_servers_root_is_not_adopted(self):
        panel = self.panel(DirectoryConfig("/library/series-b", "Serie", SERVER_B))
        catalog = panel._catalog
        assert catalog is not None
        catalog.remember_observed_location(
            SERVER_A, V1, None, "/library/series-b/observada"
        )

        self.assertIsNone(
            panel._observed_import_destination(SERVER_A, V1, None, "Serie", False)
        )

    def test_an_observation_inside_its_own_servers_root_is_adopted(self):
        panel = self.panel(
            DirectoryConfig("/library/series-a", "Serie", SERVER_A),
            DirectoryConfig("/library/series-b", "Serie", SERVER_B),
        )
        catalog = panel._catalog
        assert catalog is not None
        catalog.remember_observed_location(
            SERVER_A, V1, None, "/library/series-a/observada"
        )

        self.assertEqual(
            panel._observed_import_destination(SERVER_A, V1, None, "Serie", False),
            "/library/series-a/observada",
        )


if __name__ == "__main__":
    unittest.main()
