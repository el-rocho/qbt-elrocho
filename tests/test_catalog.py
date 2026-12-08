import os
from contextlib import closing
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from qbt.catalog import Catalog, CatalogError, LocalRecord


def record(source="a.torrent", **overrides):
    fields = dict(
        source=source,
        info_hash_v1="a" * 40,
        info_hash_v2=None,
        kind="Serie",
        title="Tierra de Mafiosos",
        season=2,
        quality="1080p",
        confidence="alta",
        destination="/descargas/Series/Tierra de Mafiosos",
        included=True,
    )
    fields.update(overrides)
    return LocalRecord(**fields)


_V4_RECORDS = (
    "CREATE TABLE records ("
    " source TEXT PRIMARY KEY, info_hash_v1 TEXT, info_hash_v2 TEXT,"
    " kind TEXT NOT NULL, title TEXT NOT NULL, season INTEGER,"
    " quality TEXT, confidence TEXT NOT NULL, destination TEXT NOT NULL,"
    " included INTEGER NOT NULL CHECK (included IN (0, 1)),"
    " error TEXT NOT NULL DEFAULT '', server TEXT NOT NULL DEFAULT '')"
)

_V4_SEND_HISTORY = (
    "CREATE TABLE send_history ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL,"
    " info_hash_v1 TEXT, info_hash_v2 TEXT, title TEXT NOT NULL,"
    " destination TEXT NOT NULL, server TEXT NOT NULL, sent_at TEXT NOT NULL,"
    " result TEXT NOT NULL CHECK (result IN ('ok', 'error')),"
    " message TEXT NOT NULL DEFAULT '')"
)


def make_v4_catalog(path, rows, sends=()):
    """Crea un catálogo v4 real con los rowid que indique ``rows``."""
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(_V4_RECORDS)
        conn.execute(_V4_SEND_HISTORY)
        for rowid, source, server in rows:
            conn.execute(
                "INSERT INTO records (rowid, source, info_hash_v1, kind, title,"
                " season, quality, confidence, destination, included, error,"
                " server) VALUES (?, ?, ?, 'Serie', ?, 1, '1080p', 'alta',"
                " '/destino', 1, '', ?)",
                (rowid, source, "a" * 40, f"Título {source}", server),
            )
        for source, server in sends:
            conn.execute(
                "INSERT INTO send_history (source, title, destination, server,"
                " sent_at, result) VALUES (?, 'T', '/destino', ?,"
                " '2026-12-01T00:00:00+00:00', 'ok')",
                (source, server),
            )
        conn.execute("PRAGMA user_version=4")


class CatalogTempDir(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)


class CatalogMemoryTests(unittest.TestCase):
    def test_new_in_memory_catalog_is_empty(self):
        catalog = Catalog(":memory:")
        self.addCleanup(catalog.close)

        self.assertEqual(catalog.list_records(), [])

    def test_save_round_trips_every_field(self):
        catalog = Catalog(":memory:")
        self.addCleanup(catalog.close)
        saved = record(
            "b.torrent",
            info_hash_v1=None,
            info_hash_v2="b" * 64,
            kind="Pelicula",
            title="Película",
            season=None,
            quality=None,
            confidence="media",
            destination="/descargas/Películas",
            included=False,
            error="revisar nombre",
        )

        catalog.save(saved)

        self.assertEqual(catalog.list_records(), [saved])

    def test_upsert_updates_by_source_and_preserves_insertion_order(self):
        catalog = Catalog(":memory:")
        self.addCleanup(catalog.close)
        catalog.save(record("a.torrent"))
        catalog.save(record("b.torrent", info_hash_v1="c" * 40))
        catalog.save(record("a.torrent", title="Actualizado", included=False))

        records = catalog.list_records()

        self.assertEqual([item.source for item in records], ["a.torrent", "b.torrent"])
        self.assertEqual((records[0].title, records[0].included), ("Actualizado", False))

    def test_same_hash_in_two_sources_is_allowed(self):
        catalog = Catalog(":memory:")
        self.addCleanup(catalog.close)
        catalog.save(record("a.torrent"))
        catalog.save(record("b.torrent"))

        self.assertEqual(len(catalog.list_records()), 2)

    def test_delete_removes_only_the_requested_source(self):
        catalog = Catalog(":memory:")
        self.addCleanup(catalog.close)
        catalog.save(record("a.torrent"))
        catalog.save(record("b.torrent", info_hash_v1="c" * 40))

        self.assertTrue(catalog.delete("a.torrent", ""))
        self.assertEqual([item.source for item in catalog.list_records()], ["b.torrent"])

    def test_delete_missing_source_returns_false(self):
        catalog = Catalog(":memory:")
        self.addCleanup(catalog.close)
        catalog.save(record("a.torrent"))

        self.assertFalse(catalog.delete("inexistente.torrent", ""))
        self.assertEqual(len(catalog.list_records()), 1)

    def test_clear_removes_all_records_and_returns_count(self):
        catalog = Catalog(":memory:")
        self.addCleanup(catalog.close)
        catalog.save(record("a.torrent"))
        catalog.save(record("b.torrent", info_hash_v1="c" * 40))

        self.assertEqual(catalog.clear(), 2)
        self.assertEqual(catalog.list_records(), [])

    def test_delete_with_another_server_keeps_the_row(self):
        # La identidad es (server, source): pedir el borrado con otro servidor
        # no puede destruir la fila guardada bajo una clave distinta.
        catalog = Catalog(":memory:")
        self.addCleanup(catalog.close)
        catalog.save(record("a.torrent", server="http://servidor-b"))

        self.assertFalse(catalog.delete("a.torrent", server="http://servidor-a"))
        self.assertEqual(len(catalog.list_records()), 1)
        self.assertTrue(catalog.delete("a.torrent", server="http://servidor-b"))
        self.assertEqual(catalog.list_records(), [])

    def test_clear_server_removes_only_that_servers_rows(self):
        catalog = Catalog(":memory:")
        self.addCleanup(catalog.close)
        catalog.save(record("a.torrent", server="http://servidor-a"))
        catalog.save(record("b.torrent", info_hash_v1="c" * 40, server="http://servidor-a"))
        catalog.save(record("c.torrent", info_hash_v1="d" * 40, server="http://servidor-b"))

        self.assertEqual(catalog.clear_server("http://servidor-a"), 2)
        self.assertEqual([item.source for item in catalog.list_records()], ["c.torrent"])


class CatalogServerIsolationTests(unittest.TestCase):
    """La misma ruta de origen no puede mezclarse entre servidores."""

    def setUp(self):
        self.catalog = Catalog(":memory:")
        self.addCleanup(self.catalog.close)

    def test_same_source_on_two_servers_coexists(self):
        first = record("a.torrent", server="http://servidor-a", title="A")
        second = record(
            "a.torrent", server="http://servidor-b", title="B",
            info_hash_v1="b" * 40,
        )

        self.catalog.save(first)
        self.catalog.save(second)

        self.assertEqual(self.catalog.list_records(), [first, second])

    def test_save_updates_only_the_same_server_row(self):
        self.catalog.save(record("a.torrent", server="http://servidor-a", title="A"))
        self.catalog.save(record("a.torrent", server="http://servidor-b", title="B"))

        self.catalog.save(record(
            "a.torrent", server="http://servidor-a", title="Actualizado",
            included=False,
        ))

        by_server = {item.server: item for item in self.catalog.list_records()}
        self.assertEqual(by_server["http://servidor-a"].title, "Actualizado")
        self.assertFalse(by_server["http://servidor-a"].included)
        self.assertEqual(by_server["http://servidor-b"].title, "B")
        self.assertTrue(by_server["http://servidor-b"].included)

    def test_delete_removes_only_the_requested_server_row(self):
        self.catalog.save(record("a.torrent", server="http://servidor-a"))
        self.catalog.save(record("a.torrent", server="http://servidor-b"))

        self.assertTrue(self.catalog.delete("a.torrent", "http://servidor-a"))
        self.assertEqual(
            [item.server for item in self.catalog.list_records()],
            ["http://servidor-b"],
        )
        self.assertTrue(self.catalog.delete("a.torrent", "http://servidor-b"))
        self.assertEqual(self.catalog.list_records(), [])

    def test_clear_included_only_unmarks_the_requested_server_row(self):
        self.catalog.save(record("a.torrent", server="http://servidor-a"))
        self.catalog.save(record("a.torrent", server="http://servidor-b"))

        self.assertTrue(self.catalog.clear_included("a.torrent", "http://servidor-a"))

        by_server = {item.server: item for item in self.catalog.list_records()}
        self.assertFalse(by_server["http://servidor-a"].included)
        self.assertTrue(by_server["http://servidor-b"].included)
        self.assertFalse(self.catalog.clear_included("a.torrent", "http://servidor-c"))

    def test_delete_requires_an_explicit_server(self):
        with self.assertRaises(TypeError):
            self.catalog.delete("a.torrent")  # type: ignore[call-arg]

    def test_clear_included_requires_an_explicit_server(self):
        with self.assertRaises(TypeError):
            self.catalog.clear_included("a.torrent")  # type: ignore[call-arg]

    def test_empty_server_is_still_a_valid_key(self):
        # Los catálogos heredados pueden conservar filas «sin servidor»; la
        # clave compuesta no debe impedir leerlas ni borrarlas explícitamente.
        legacy = record("a.torrent")
        self.catalog.save(legacy)
        self.catalog.save(record("a.torrent", server="http://servidor-a"))

        self.assertTrue(self.catalog.delete("a.torrent", ""))
        self.assertEqual(
            [item.server for item in self.catalog.list_records()],
            ["http://servidor-a"],
        )


class CatalogFileTests(CatalogTempDir):
    def test_creates_missing_parent_directory_and_persists(self):
        path = self.dir / "datos" / "sub" / "catalogo.sqlite3"
        catalog = Catalog(path)
        catalog.save(record("a.torrent"))
        catalog.close()

        self.assertTrue(path.is_file())
        reopened = Catalog(path)
        self.addCleanup(reopened.close)
        self.assertEqual([item.source for item in reopened.list_records()], ["a.torrent"])

    def test_delete_persists_across_reopen(self):
        path = self.dir / "catalogo.sqlite3"
        catalog = Catalog(path)
        catalog.save(record("a.torrent"))
        catalog.save(record("b.torrent", info_hash_v1="c" * 40))
        catalog.delete("a.torrent", "")
        catalog.close()

        reopened = Catalog(path)
        self.addCleanup(reopened.close)
        self.assertEqual([item.source for item in reopened.list_records()], ["b.torrent"])

    def test_schema_version_and_columns_are_exact(self):
        path = self.dir / "catalogo.sqlite3"
        Catalog(path).close()

        with closing(sqlite3.connect(path)) as conn, conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            columns = [row[1] for row in conn.execute("PRAGMA table_info(records)")]
            primary_key = [
                row[1]
                for row in sorted(
                    (row for row in conn.execute("PRAGMA table_info(records)") if row[5]),
                    key=lambda row: row[5],
                )
            ]

        self.assertEqual(version, 5)
        self.assertEqual(primary_key, ["server", "source"])
        self.assertEqual(
            columns,
            [
                "source",
                "info_hash_v1",
                "info_hash_v2",
                "kind",
                "title",
                "season",
                "quality",
                "confidence",
                "destination",
                "included",
                "error",
                "server",
            ],
        )

    def test_v1_catalog_is_migrated_and_serverless_records_removed(self):
        path = self.dir / "v1.sqlite3"
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(
                "CREATE TABLE records ("
                " source TEXT PRIMARY KEY, info_hash_v1 TEXT, info_hash_v2 TEXT,"
                " kind TEXT NOT NULL, title TEXT NOT NULL, season INTEGER,"
                " quality TEXT, confidence TEXT NOT NULL, destination TEXT NOT NULL,"
                " included INTEGER NOT NULL CHECK (included IN (0, 1)),"
                " error TEXT NOT NULL DEFAULT '')"
            )
            conn.execute("PRAGMA user_version=1")
            conn.execute(
                "INSERT INTO records (source, info_hash_v1, kind, title, season,"
                " quality, confidence, destination, included)"
                " VALUES ('a.torrent', ?, 'Serie', 'Serie', 1, '1080p',"
                " 'alta', '/destino', 1)",
                ("a" * 40,),
            )

        catalog = Catalog(path)
        self.addCleanup(catalog.close)
        # Los registros anteriores a la asociación por servidor quedan «sin
        # servidor» y se eliminan en la migración (decisión del usuario).
        self.assertEqual(catalog.list_records(), [])

        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 5)

    def test_v2_catalog_migration_deletes_only_serverless_records(self):
        path = self.dir / "v2.sqlite3"
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(
                "CREATE TABLE records ("
                " source TEXT PRIMARY KEY, info_hash_v1 TEXT, info_hash_v2 TEXT,"
                " kind TEXT NOT NULL, title TEXT NOT NULL, season INTEGER,"
                " quality TEXT, confidence TEXT NOT NULL, destination TEXT NOT NULL,"
                " included INTEGER NOT NULL CHECK (included IN (0, 1)),"
                " error TEXT NOT NULL DEFAULT '', server TEXT NOT NULL DEFAULT '')"
            )
            conn.execute("PRAGMA user_version=2")
            conn.execute(
                "INSERT INTO records (source, info_hash_v1, kind, title, season,"
                " quality, confidence, destination, included, server)"
                " VALUES ('legacy.torrent', ?, 'Serie', 'Legacy', 1, '1080p',"
                " 'alta', '/destino', 1, '')",
                ("a" * 40,),
            )
            conn.execute(
                "INSERT INTO records (source, info_hash_v1, kind, title, season,"
                " quality, confidence, destination, included, server)"
                " VALUES ('remoto.torrent', ?, 'Serie', 'Remoto', 1, '1080p',"
                " 'alta', '/destino', 1, 'http://servidor')",
                ("b" * 40,),
            )

        catalog = Catalog(path)
        self.addCleanup(catalog.close)
        records = catalog.list_records()
        # Solo se elimina el registro «sin servidor»; el asociado se conserva.
        self.assertEqual([item.source for item in records], ["remoto.torrent"])

        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 5)

    def test_rejects_unknown_schema_version_without_rewriting(self):
        path = self.dir / "ajeno.sqlite3"
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("CREATE TABLE marcador (valor TEXT)")
            conn.execute("INSERT INTO marcador VALUES ('intacto')")
            conn.execute("PRAGMA user_version=7")

        with self.assertRaises(CatalogError) as caught:
            Catalog(path)

        self.assertIn("desconocida", str(caught.exception))
        self.assertIn("7", str(caught.exception))
        with closing(sqlite3.connect(path)) as conn, conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 7)
            self.assertEqual(conn.execute("SELECT valor FROM marcador").fetchone()[0], "intacto")
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual(tables, {"marcador"})

    def test_rejects_unknown_schema_version_in_wal_without_rewriting(self):
        path = self.dir / "futura-wal.sqlite3"
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE records (x INTEGER)")
            conn.execute("INSERT INTO records VALUES (42)")
            conn.execute("PRAGMA user_version=99")

        before = path.read_bytes()
        self.assertEqual(before[18:20], b"\x02\x02")
        self.assertFalse(Path(str(path) + "-wal").exists())
        self.assertFalse(Path(str(path) + "-shm").exists())

        with self.assertRaises(CatalogError) as caught:
            Catalog(path)

        self.assertIn("99", str(caught.exception))
        # El catálogo incompatible queda byte a byte intacto: no se consolida
        # el WAL ni se reescribe la cabecera antes de rechazarlo.
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(path.read_bytes()[18:20], b"\x02\x02")
        self.assertFalse(Path(str(path) + "-wal").exists())
        self.assertFalse(Path(str(path) + "-shm").exists())
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 99)

    def test_rejects_unknown_schema_version_with_a_live_wal_without_consolidating(self):
        path = self.dir / "futura-wal-viva.sqlite3"
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE records (x INTEGER)")
            conn.execute("PRAGMA user_version=99")
        writer = sqlite3.connect(path)
        self.addCleanup(writer.close)
        writer.execute("INSERT INTO records VALUES (1)")
        writer.commit()
        before_header = path.read_bytes()[18:20]
        before_sidecars = sorted(
            item.name
            for suffix in ("-wal", "-shm")
            if (item := Path(str(path) + suffix)).exists()
        )
        self.assertTrue(before_sidecars)

        with self.assertRaises(CatalogError):
            Catalog(path)

        # Leer la versión no consolida ni cambia el modo del WAL ajeno.
        self.assertEqual(path.read_bytes()[18:20], before_header)
        self.assertEqual(
            sorted(
                item.name
                for suffix in ("-wal", "-shm")
                if (item := Path(str(path) + suffix)).exists()
            ),
            before_sidecars,
        )

    def test_read_only_wal_catalog_opens_without_creating_sidecars(self):
        path = self.dir / "wal-solo-lectura.sqlite3"
        catalog = Catalog(path)
        catalog.save(record("a.torrent"))
        catalog.close()
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
        self.assertEqual(path.read_bytes()[18:20], b"\x02\x02")
        self.assertFalse(Path(str(path) + "-wal").exists())

        path.chmod(0o444)
        self.addCleanup(path.chmod, 0o644)
        if os.access(path, os.W_OK):
            self.skipTest("el proceso puede escribir pese a 0444")

        readonly = Catalog(path)
        try:
            self.assertEqual([item.source for item in readonly.list_records()], ["a.torrent"])
            # Abrir un WAL de solo lectura no debe fabricar sidecars propios.
            self.assertFalse(Path(str(path) + "-wal").exists())
            self.assertFalse(Path(str(path) + "-shm").exists())
            with self.assertRaises(CatalogError) as caught:
                readonly.save(record("b.torrent"))
            self.assertIn("readonly", str(caught.exception).lower())
        finally:
            readonly.close()
        self.assertFalse(Path(str(path) + "-wal").exists())
        self.assertFalse(Path(str(path) + "-shm").exists())

    def test_corrupt_record_is_rejected_on_read_instead_of_crashing_the_interface(self):
        path = self.dir / "corrupt.sqlite3"
        catalog = Catalog(path)
        self.addCleanup(catalog.close)
        catalog.save(record())
        conn = sqlite3.connect(path)
        try:
            conn.execute("UPDATE records SET season = 'texto'")
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(CatalogError):
            catalog.list_records()

    def test_memory_catalog_does_not_create_files(self):
        workdir = self.dir / "cwd"
        workdir.mkdir()
        previous = Path.cwd()
        os.chdir(workdir)
        try:
            catalog = Catalog(":memory:")
            catalog.save(record("a.torrent"))
            catalog.close()
            self.assertEqual(list(workdir.iterdir()), [])
        finally:
            os.chdir(previous)

    def test_shared_memory_uri_is_recognised_as_memory(self):
        workdir = self.dir / "cwd-uri"
        workdir.mkdir()
        previous = Path.cwd()
        os.chdir(workdir)
        try:
            catalog = Catalog("file:qbt-test?mode=memory&cache=shared")
            catalog.save(record("a.torrent"))
            self.assertEqual(len(catalog.list_records()), 1)
            catalog.close()
            self.assertEqual(list(workdir.iterdir()), [])
        finally:
            os.chdir(previous)

    def test_close_is_idempotent_and_operations_after_close_fail_clearly(self):
        catalog = Catalog(":memory:")
        catalog.close()
        catalog.close()

        with self.assertRaises(CatalogError) as caught:
            catalog.list_records()
        self.assertIn("cerrado", str(caught.exception))
        with self.assertRaises(CatalogError):
            catalog.save(record("a.torrent"))

    def test_expands_tilde_with_home_environment(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.dir), "USERPROFILE": str(self.dir)}):
            catalog = Catalog("~/catalogo.sqlite3")
            catalog.save(record("a.torrent"))
            catalog.close()

        self.assertTrue((self.dir / "catalogo.sqlite3").is_file())

    def test_directory_path_raises_catalog_error(self):
        with self.assertRaises(CatalogError) as caught:
            Catalog(self.dir)
        self.assertIn("No se pudo abrir", str(caught.exception))

    def test_failed_write_keeps_previous_records(self):
        path = Path(self.dir / "catalogo.sqlite3")
        first = Catalog(path)
        first.save(record("a.torrent"))
        first.close()
        path.chmod(0o444)
        self.addCleanup(path.chmod, 0o644)

        readonly = Catalog(path)
        self.addCleanup(readonly.close)
        with self.assertRaises(CatalogError) as caught:
            readonly.save(record("b.torrent"))
        self.assertIn("No se pudo guardar", str(caught.exception))
        self.assertEqual([item.source for item in readonly.list_records()], ["a.torrent"])

        path.chmod(0o644)
        readonly.close()
        reopened = Catalog(path)
        self.addCleanup(reopened.close)
        self.assertEqual([item.source for item in reopened.list_records()], ["a.torrent"])


class SendHistoryTests(unittest.TestCase):
    def setUp(self):
        self.catalog = Catalog(":memory:")
        self.addCleanup(self.catalog.close)

    def test_record_send_and_list_sends_round_trip(self):
        saved = record("a.torrent")
        self.catalog.save(saved)
        self.catalog.record_send(saved, "http://servidor", "2026-11-28T12:00:00+00:00", "ok")

        sends = self.catalog.list_sends()

        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0].source, "a.torrent")
        self.assertEqual(sends[0].info_hash_v1, "a" * 40)
        self.assertEqual(sends[0].title, "Tierra de Mafiosos")
        self.assertEqual(sends[0].destination, "/descargas/Series/Tierra de Mafiosos")
        self.assertEqual(sends[0].server, "http://servidor")
        self.assertEqual(sends[0].sent_at, "2026-11-28T12:00:00+00:00")
        self.assertEqual(sends[0].result, "ok")
        self.assertEqual(sends[0].message, "")

    def test_record_send_error_with_message(self):
        saved = record("a.torrent")
        self.catalog.save(saved)
        self.catalog.record_send(
            saved, "http://servidor", "2026-11-28T12:00:00+00:00", "error", "HTTP 403"
        )

        sends = self.catalog.list_sends()
        self.assertEqual(sends[0].result, "error")
        self.assertEqual(sends[0].message, "HTTP 403")

    def test_record_send_is_ordered_by_insertion(self):
        first = record("a.torrent")
        second = record("b.torrent", info_hash_v1="c" * 40, title="Segunda")
        self.catalog.save(first)
        self.catalog.save(second)
        self.catalog.record_send(first, "s", "2026-11-28T12:00:01+00:00", "ok")
        self.catalog.record_send(second, "s", "2026-11-28T12:00:02+00:00", "error", "x")

        self.assertEqual([send.source for send in self.catalog.list_sends()],
                         ["a.torrent", "b.torrent"])

    def test_record_send_rejects_invalid_result(self):
        saved = record("a.torrent")
        with self.assertRaises(CatalogError):
            self.catalog.record_send(saved, "http://servidor", "2026-11-28T12:00:00+00:00", "raro")

    def test_record_send_rejects_empty_server_or_timestamp(self):
        saved = record("a.torrent")
        with self.assertRaises(CatalogError):
            self.catalog.record_send(saved, "", "2026-11-28T12:00:00+00:00", "ok")
        with self.assertRaises(CatalogError):
            self.catalog.record_send(saved, "http://servidor", "", "ok")

    def test_record_send_rejects_non_record(self):
        with self.assertRaises(CatalogError):
            self.catalog.record_send("no es record", "s", "t", "ok")

    def test_list_sends_returns_independent_list(self):
        saved = record("a.torrent")
        self.catalog.save(saved)
        self.catalog.record_send(saved, "s", "t", "ok")
        snapshot = self.catalog.list_sends()
        snapshot.clear()
        self.assertEqual(len(self.catalog.list_sends()), 1)

    def test_deleting_or_clearing_records_preserves_send_history(self):
        saved = record("a.torrent")
        self.catalog.save(saved)
        self.catalog.record_send(
            saved, "http://servidor", "2026-11-28T12:00:00+00:00", "ok"
        )
        self.assertTrue(self.catalog.delete(saved.source, saved.server))
        self.assertEqual(self.catalog.clear(), 0)
        self.assertEqual(len(self.catalog.list_sends()), 1)


class SendHistoryFileTests(CatalogTempDir):
    def test_send_history_persists_across_reopen(self):
        path = self.dir / "catalogo.sqlite3"
        catalog = Catalog(path)
        saved = record("a.torrent")
        catalog.save(saved)
        catalog.record_send(saved, "http://servidor", "2026-11-28T12:00:00+00:00", "ok")
        catalog.close()

        reopened = Catalog(path)
        self.addCleanup(reopened.close)
        sends = reopened.list_sends()
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0].result, "ok")

    def test_send_history_schema_is_exact(self):
        path = self.dir / "catalogo.sqlite3"
        Catalog(path).close()

        with closing(sqlite3.connect(path)) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            columns = [row[1] for row in conn.execute("PRAGMA table_info(send_history)")]

        self.assertEqual(version, 5)
        self.assertEqual(
            columns,
            ["id", "source", "info_hash_v1", "info_hash_v2", "title",
             "destination", "server", "sent_at", "result", "message"],
        )

    def test_v3_catalog_migration_adds_send_history_and_keeps_records(self):
        path = self.dir / "v3.sqlite3"
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(
                "CREATE TABLE records ("
                " source TEXT PRIMARY KEY, info_hash_v1 TEXT, info_hash_v2 TEXT,"
                " kind TEXT NOT NULL, title TEXT NOT NULL, season INTEGER,"
                " quality TEXT, confidence TEXT NOT NULL, destination TEXT NOT NULL,"
                " included INTEGER NOT NULL CHECK (included IN (0, 1)),"
                " error TEXT NOT NULL DEFAULT '', server TEXT NOT NULL DEFAULT '')"
            )
            conn.execute("PRAGMA user_version=3")
            conn.execute(
                "INSERT INTO records (source, info_hash_v1, kind, title, season,"
                " quality, confidence, destination, included, server)"
                " VALUES ('a.torrent', ?, 'Serie', 'Serie', 1, '1080p',"
                " 'alta', '/destino', 1, 'http://servidor')",
                ("a" * 40,),
            )

        catalog = Catalog(path)
        self.addCleanup(catalog.close)
        self.assertEqual([r.source for r in catalog.list_records()], ["a.torrent"])
        self.assertEqual(catalog.list_sends(), [])
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 5)


class CatalogMigrationV5Tests(CatalogTempDir):
    """Migración 4 → 5: PK compuesta sin perder orden ni historial."""

    def _v4(self, rows, sends=()):
        path = self.dir / "v4.sqlite3"
        make_v4_catalog(path, rows, sends)
        return path

    def _raw_state(self, path):
        with closing(sqlite3.connect(path)) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            rowids = list(
                conn.execute("SELECT rowid, source, server FROM records ORDER BY rowid")
            )
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            return version, rowids, tables

    def test_v4_migration_preserves_rows_rowids_and_history(self):
        path = self._v4(
            [(5, "a.torrent", "http://servidor-a"), (9, "b.torrent", "http://servidor-b")],
            sends=[("a.torrent", "http://servidor-a")],
        )

        catalog = Catalog(path)
        self.addCleanup(catalog.close)

        records = catalog.list_records()
        self.assertEqual([item.source for item in records], ["a.torrent", "b.torrent"])
        self.assertEqual(
            [item.server for item in records],
            ["http://servidor-a", "http://servidor-b"],
        )
        self.assertEqual([send.source for send in catalog.list_sends()], ["a.torrent"])

        version, rowids, tables = self._raw_state(path)
        self.assertEqual(version, 5)
        # El rowid es el orden visible del catálogo: debe sobrevivir intacto.
        self.assertEqual(
            rowids,
            [
                (5, "a.torrent", "http://servidor-a"),
                (9, "b.torrent", "http://servidor-b"),
            ],
        )
        self.assertIn("records", tables)
        self.assertIn("send_history", tables)
        self.assertNotIn("records_v5", tables)

    def test_v4_migration_installs_composite_primary_key(self):
        path = self._v4([(1, "a.torrent", "http://servidor-a")])
        catalog = Catalog(path)
        self.addCleanup(catalog.close)

        with closing(sqlite3.connect(path)) as conn:
            columns = list(conn.execute("PRAGMA table_info(records)"))
        primary_key = [
            row[1] for row in sorted((row for row in columns if row[5]), key=lambda row: row[5])
        ]
        self.assertEqual(primary_key, ["server", "source"])

        # La misma ruta ya puede convivir en otro servidor...
        catalog.save(record("a.torrent", server="http://servidor-b", title="Otra"))
        self.assertEqual(len(catalog.list_records()), 2)
        # ...pero la pareja exacta sigue siendo única a nivel de esquema.
        with closing(sqlite3.connect(path)) as conn, conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO records (source, kind, title, confidence,"
                    " destination, included, server) VALUES"
                    " ('a.torrent', 'Serie', 'Duplicada', 'alta', '/destino', 1,"
                    " 'http://servidor-a')"
                )

    def test_failed_migration_rolls_back_schema_version_and_data(self):
        path = self._v4(
            [(3, "a.torrent", "http://servidor-a"), (7, "b.torrent", "http://servidor-b")],
            sends=[("a.torrent", "http://servidor-a")],
        )

        def fail_after_partial_ddl(self, conn):
            # Falla a mitad del DDL para comprobar que la transacción deshace
            # también lo ya creado, no sólo la copia de filas.
            conn.execute("CREATE TABLE records_v5 (source TEXT PRIMARY KEY)")
            raise sqlite3.OperationalError("fallo simulado")

        with mock.patch.object(Catalog, "_rebuild_records", fail_after_partial_ddl):
            with self.assertRaises(CatalogError) as caught:
                Catalog(path)
        self.assertIn("inicializar", str(caught.exception))

        version, rowids, tables = self._raw_state(path)
        self.assertEqual(version, 4)
        self.assertEqual(
            rowids,
            [
                (3, "a.torrent", "http://servidor-a"),
                (7, "b.torrent", "http://servidor-b"),
            ],
        )
        self.assertEqual(tables, {"records", "send_history", "sqlite_sequence"})

        # Sin el fallo simulado, el mismo archivo migra y conserva todo.
        catalog = Catalog(path)
        self.addCleanup(catalog.close)
        self.assertEqual(len(catalog.list_records()), 2)
        self.assertEqual(len(catalog.list_sends()), 1)
        self.assertEqual(self._raw_state(path)[0], 5)

    def test_v3_migration_keeps_serverless_rows_like_before(self):
        # El borrado de filas «sin servidor» sólo aplica a v1/v2 (anteriores a
        # la asociación por servidor). En v3 se conservaban y deben seguir
        # conservándose tras la migración a v5.
        path = self.dir / "v3.sqlite3"
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(_V4_RECORDS)
            conn.execute(
                "INSERT INTO records (source, kind, title, confidence,"
                " destination, included, server) VALUES"
                " ('sin.torrent', 'Serie', 'S', 'alta', '/destino', 1, ''),"
                " ('con.torrent', 'Serie', 'C', 'alta', '/destino', 1,"
                " 'http://servidor')"
            )
            conn.execute("PRAGMA user_version=3")

        catalog = Catalog(path)
        self.addCleanup(catalog.close)

        self.assertEqual(
            sorted(item.source for item in catalog.list_records()),
            ["con.torrent", "sin.torrent"],
        )
        self.assertEqual(catalog.list_sends(), [])
        self.assertEqual(self._raw_state(path)[0], 5)

    def test_waits_for_a_write_lock_held_by_another_window(self):
        path = self._v4([(1, "a.torrent", "http://servidor-a")])
        blocker = sqlite3.connect(path, timeout=5)
        self.addCleanup(blocker.close)
        blocker.execute("BEGIN IMMEDIATE")

        result = {}

        def open_catalog():
            try:
                catalog = Catalog(path)
                result["records"] = [item.source for item in catalog.list_records()]
                catalog.close()
            except BaseException as exc:  # noqa: BLE001 - se reexamina abajo
                result["error"] = exc

        thread = threading.Thread(target=open_catalog)
        thread.start()
        try:
            time.sleep(0.3)
            # Sigue esperando el bloqueo en vez de fallar con «database is locked».
            self.assertTrue(thread.is_alive())
        finally:
            blocker.commit()
        thread.join(10)

        self.assertFalse(thread.is_alive())
        self.assertNotIn("error", result)
        self.assertEqual(result["records"], ["a.torrent"])
        self.assertEqual(self._raw_state(path)[0], 5)

    def test_initial_version_read_waits_for_an_exclusive_lock(self):
        # Otra ventana puede mantener BEGIN EXCLUSIVE más tiempo que
        # busy_timeout. La lectura inicial de user_version debe reintentarse
        # dentro del mismo presupuesto que la migración (30 s), tanto con el
        # esquema al día (v5) como cuando hay que migrar (v4).
        for version in (5, 4):
            with self.subTest(version=version):
                path = self.dir / f"exclusivo-v{version}.sqlite3"
                if version == 5:
                    creado = Catalog(path)
                    creado.save(record("a.torrent", server="http://servidor-a"))
                    creado.close()
                else:
                    make_v4_catalog(path, [(1, "a.torrent", "http://servidor-a")])

                blocker = sqlite3.connect(path, timeout=5)
                self.addCleanup(blocker.close)
                blocker.execute("BEGIN EXCLUSIVE")

                reads = []
                original_read = Catalog._read_version

                def counting_read(catalog, conn):
                    reads.append(conn)
                    return original_read(catalog, conn)

                result: dict[str, object] = {}
                started = threading.Event()

                def open_catalog():
                    started.set()
                    try:
                        catalog = Catalog(path)
                        result["records"] = [
                            item.source for item in catalog.list_records()
                        ]
                        catalog.close()
                    except BaseException as exc:  # noqa: BLE001 - se reexamina abajo
                        result["error"] = exc

                with mock.patch.object(Catalog, "_BUSY_TIMEOUT_MS", 50), \
                        mock.patch.object(Catalog, "_MIGRATION_WAIT_SECONDS", 10.0), \
                        mock.patch.object(Catalog, "_MIGRATION_POLL_SECONDS", 0.02), \
                        mock.patch.object(Catalog, "_read_version", counting_read):
                    thread = threading.Thread(target=open_catalog)
                    thread.start()
                    self.assertTrue(started.wait(5))
                    try:
                        # Se mantiene el bloqueo exclusivo más que busy_timeout
                        # hasta comprobar que la lectura se reintenta.
                        limit = time.monotonic() + 5.0
                        while len(reads) < 2 and time.monotonic() < limit:
                            time.sleep(0.01)
                        attempts = len(reads)
                    finally:
                        blocker.rollback()
                    thread.join(15)

                self.assertGreaterEqual(
                    attempts, 2, "no se reintentó la lectura de versión bloqueada"
                )
                self.assertFalse(thread.is_alive())
                self.assertNotIn("error", result)
                self.assertEqual(result["records"], ["a.torrent"])
                self.assertEqual(self._raw_state(path)[0], 5)

    def test_gives_up_with_catalog_error_when_the_lock_is_never_released(self):
        path = self._v4([(1, "a.torrent", "http://servidor-a")])
        blocker = sqlite3.connect(path, timeout=5)
        self.addCleanup(blocker.close)
        blocker.execute("BEGIN IMMEDIATE")

        with mock.patch.object(Catalog, "_MIGRATION_WAIT_SECONDS", 0.4), \
                mock.patch.object(Catalog, "_BUSY_TIMEOUT_MS", 100), \
                mock.patch.object(Catalog, "_MIGRATION_POLL_SECONDS", 0.05):
            with self.assertRaises(CatalogError) as caught:
                Catalog(path)

        blocker.rollback()
        self.assertIn("inicializar", str(caught.exception))
        version, rowids, _tables = self._raw_state(path)
        self.assertEqual(version, 4)
        self.assertEqual(rowids, [(1, "a.torrent", "http://servidor-a")])

    def test_two_concurrent_opens_migrate_once_without_losing_rows(self):
        rows = [(index, f"{index}.torrent", f"http://servidor-{index % 3}") for index in range(60)]
        path = self._v4(rows)
        barrier = threading.Barrier(2)
        results = []

        def open_catalog():
            barrier.wait(5)
            try:
                catalog = Catalog(path)
                results.append(sorted(item.source for item in catalog.list_records()))
                catalog.close()
            except BaseException as exc:  # noqa: BLE001 - se reexamina abajo
                results.append(exc)

        threads = [threading.Thread(target=open_catalog) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)

        expected = sorted(source for _, source, _ in rows)
        self.assertEqual(len(results), 2)
        for result in results:
            self.assertNotIsInstance(result, BaseException)
            self.assertEqual(result, expected)

        version, rowids, _tables = self._raw_state(path)
        self.assertEqual(version, 5)
        self.assertEqual([row[0] for row in rowids], [index for index, _, _ in rows])
        self.assertEqual(len(rowids), len(rows))


class CatalogTwoWindowTests(CatalogTempDir):
    """Dos ventanas (dos conexiones) sobre el mismo archivo de catálogo."""

    def setUp(self):
        super().setUp()
        self.path = self.dir / "compartido.sqlite3"
        self.first = Catalog(self.path)
        self.addCleanup(self.first.close)
        self.second = Catalog(self.path)
        self.addCleanup(self.second.close)

    def test_each_window_only_touches_its_own_server_row(self):
        self.first.save(record("a.torrent", server="http://servidor-a", title="A"))
        self.second.save(record("a.torrent", server="http://servidor-b", title="B"))

        # Cada conexión ve las dos filas: no hay caché obsoleta.
        for catalog in (self.first, self.second):
            self.assertEqual(
                [(r.server, r.title) for r in catalog.list_records()],
                [("http://servidor-a", "A"), ("http://servidor-b", "B")],
            )

        # Desmarcar y borrar desde la segunda ventana no alcanza a la primera.
        self.assertTrue(self.second.clear_included("a.torrent", "http://servidor-a"))
        self.assertTrue(self.second.delete("a.torrent", "http://servidor-b"))

        self.assertEqual(
            [(r.server, r.included) for r in self.first.list_records()],
            [("http://servidor-a", False)],
        )

    def test_a_save_waits_for_another_connection_instead_of_failing(self):
        # La ventana que escribe espera el bloqueo de la otra (busy_timeout) en
        # vez de rendirse con «database is locked».
        self.first.save(record("a.torrent", server="http://servidor-a"))
        blocker = sqlite3.connect(self.path, timeout=5)
        self.addCleanup(blocker.close)
        blocker.execute("BEGIN IMMEDIATE")

        result: dict[str, object] = {}

        def save_from_another_window() -> None:
            try:
                window = Catalog(self.path)
                window.save(record("b.torrent", server="http://servidor-a"))
                window.close()
                result["ok"] = True
            except BaseException as exc:  # noqa: BLE001 - se reexamina abajo
                result["error"] = exc

        thread = threading.Thread(target=save_from_another_window)
        thread.start()
        try:
            time.sleep(0.3)
            self.assertTrue(thread.is_alive())
        finally:
            blocker.commit()
        thread.join(30)

        self.assertNotIn("error", result)
        self.assertTrue(result.get("ok"))
        self.assertEqual(
            [r.source for r in self.first.list_records()],
            ["a.torrent", "b.torrent"],
        )

    def test_clear_included_does_not_recreate_a_row_deleted_by_another_window(self):
        self.first.save(record("a.torrent", server="http://servidor-a"))
        self.assertTrue(self.second.delete("a.torrent", "http://servidor-a"))

        self.assertFalse(self.first.clear_included("a.torrent", "http://servidor-a"))
        self.assertEqual(self.first.list_records(), [])


class CatalogValidationTests(unittest.TestCase):
    def setUp(self):
        self.catalog = Catalog(":memory:")
        self.addCleanup(self.catalog.close)

    def assert_rejected(self, bad_record, fragment):
        with self.assertRaises(CatalogError) as caught:
            self.catalog.save(bad_record)
        self.assertIn(fragment, str(caught.exception))
        self.assertEqual(self.catalog.list_records(), [])

    def test_rejects_empty_source(self):
        self.assert_rejected(record(""), "source")

    def test_rejects_non_text_title(self):
        self.assert_rejected(record(title=None), "title")

    def test_rejects_non_bool_included(self):
        self.assert_rejected(record(included=1), "included")

    def test_rejects_bool_season(self):
        self.assert_rejected(record(season=True), "season")

    def test_rejects_negative_season(self):
        self.assert_rejected(record(season=-1), "season")

    def test_accepts_none_season_and_quality(self):
        saved = record(season=None, quality=None)
        self.catalog.save(saved)
        self.assertEqual(self.catalog.list_records(), [saved])

    def test_rejects_uppercase_hash(self):
        self.assert_rejected(record(info_hash_v1="A" * 40), "info_hash_v1")

    def test_rejects_hash_with_wrong_length(self):
        self.assert_rejected(record(info_hash_v1="a" * 64), "info_hash_v1")
        self.assert_rejected(record(info_hash_v2="b" * 40), "info_hash_v2")

    def test_rejects_non_hex_hash(self):
        self.assert_rejected(record(info_hash_v2="z" * 64), "info_hash_v2")

    def test_rejects_non_text_error(self):
        self.assert_rejected(record(error=None), "error")

    def test_previous_records_survive_validation_failure(self):
        good = record("bueno.torrent")
        self.catalog.save(good)
        with self.assertRaises(CatalogError):
            self.catalog.save(record(season=-3))

        self.assertEqual(self.catalog.list_records(), [good])

    def test_source_with_sql_metacharacters_is_stored_verbatim(self):
        hostile = "x'); DROP TABLE records;--"
        saved = record(hostile)
        self.catalog.save(saved)

        self.assertEqual(self.catalog.list_records(), [saved])

    def test_list_records_returns_an_independent_list(self):
        self.catalog.save(record("a.torrent"))
        snapshot = self.catalog.list_records()
        snapshot.clear()

        self.assertEqual(len(self.catalog.list_records()), 1)


class ContractShapeTests(unittest.TestCase):
    def test_local_record_field_order_defaults_and_immutability(self):
        self.assertEqual(
            list(LocalRecord.__dataclass_fields__),
            [
                "source",
                "info_hash_v1",
                "info_hash_v2",
                "kind",
                "title",
                "season",
                "quality",
                "confidence",
                "destination",
                "included",
                "error",
                "server",
            ],
        )
        self.assertEqual(LocalRecord.__dataclass_fields__["error"].default, "")
        self.assertEqual(LocalRecord.__dataclass_fields__["server"].default, "")
        with self.assertRaises(AttributeError):
            record("a.torrent").title = "otro"


if __name__ == "__main__":
    unittest.main()
