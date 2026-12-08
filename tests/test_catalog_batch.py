"""Contrato de ``Catalog.batch()``: una transacción para muchas escrituras.

Los lotes existen para que una importación de cientos de archivos no pague un
``commit`` (y su ``fsync``) por fila. El contrato que se fija aquí es el que
necesita la importación real: dentro del lote cada operación abre su propio
``SAVEPOINT``, de modo que un error atrapado por el llamador (``_save`` de la
revisión local) deshace solo esa operación y conserva las anteriores; el
``COMMIT`` ocurre una única vez y un fallo al confirmar se presenta como
``CatalogError`` sin dejar escrituras parciales.

Nada de esto toca el catálogo real: todo se abre en directorios temporales o
en memoria.
"""

import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from qbt.catalog import Catalog, CatalogError, LocalRecord

SERVER = "http://servidor-a.invalid"
_BASE = LocalRecord(
    source="a.torrent",
    info_hash_v1="a" * 40,
    info_hash_v2=None,
    kind="Serie",
    title="Tierra de Mafiosos",
    season=2,
    quality="1080p",
    confidence="alta",
    destination="/descargas/Series/Tierra de Mafiosos",
    included=True,
    server=SERVER,
)


def record(source="a.torrent", **overrides):
    return replace(_BASE, source=source, **overrides)


def rows(path):
    """Cuenta filas con una conexión independiente del catálogo en prueba."""
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT count(*) FROM records").fetchone()[0]


def sources(path):
    with closing(sqlite3.connect(path)) as conn:
        return [
            row[0]
            for row in conn.execute("SELECT source FROM records ORDER BY rowid")
        ]


class _InjectingConnection(sqlite3.Connection):
    """Conexión de prueba que falla exactamente donde la prueba lo pide.

    ``sqlite3.Connection`` no admite parchear métodos (es un tipo inmutable),
    así que el fallo se inyecta con una subclase usada como ``factory``: el
    camino ejercitado es el real de SQLite, no un mock del catálogo.
    """

    fail_commit = False
    fail_savepoint_cleanup = False
    lose_source: str | None = None

    def execute(self, sql, parameters=(), /):
        if self.fail_savepoint_cleanup and sql.startswith(("RELEASE", "ROLLBACK TO")):
            raise sqlite3.OperationalError("savepoint cleanup failed")
        if self.fail_commit and sql.strip().upper() == "COMMIT":
            raise sqlite3.OperationalError("disk I/O error")
        if self.lose_source is not None and parameters and self.lose_source in parameters:
            # Error grave: SQLite deshace la transacción completa.
            super().execute("ROLLBACK")
            raise sqlite3.OperationalError("disk I/O error")
        return super().execute(sql, parameters)


class BatchDiskTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Crear el esquema en disco es caro en este equipo; se paga una vez y
        # cada prueba parte de una copia ya migrada.
        cls._template_dir = tempfile.TemporaryDirectory()
        cls._template = Path(cls._template_dir.name) / "plantilla.sqlite3"
        Catalog(cls._template).close()

    @classmethod
    def tearDownClass(cls):
        cls._template_dir.cleanup()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.path = self.dir / "catalog.sqlite3"
        shutil.copyfile(self._template, self.path)
        self.catalog = Catalog(self.path)
        self.addCleanup(self.catalog.close)
        self.trace: list[str] = []
        self.catalog._conn.set_trace_callback(self.trace.append)

    def _inject(self, **flags):
        """Sustituye la conexión por una que falla donde la prueba indique."""
        anterior = self.catalog._conn
        conn = sqlite3.connect(self.path, factory=_InjectingConnection)
        conn.row_factory = sqlite3.Row
        for name, value in flags.items():
            setattr(conn, name, value)
        self.catalog._conn = conn
        if anterior is not None:
            anterior.close()
        return conn

    # --- estructura de la transacción -----------------------------------

    def test_nesting_is_rejected_and_does_not_poison_the_outer_batch(self):
        with self.assertRaises(CatalogError):
            with self.catalog.batch():
                with self.catalog.batch():
                    pass
        self.assertEqual(rows(self.path), 0)

        with self.catalog.batch() as batch:
            self.assertIs(batch, self.catalog)
            self.catalog.save(record("a.torrent"))
            with self.assertRaises(CatalogError):
                with self.catalog.batch():
                    pass
            self.catalog.save(record("b.torrent"))
        self.assertEqual(sources(self.path), ["a.torrent", "b.torrent"])

    def test_hundred_saves_leave_a_single_commit_in_the_sql_trace(self):
        with self.catalog.batch():
            for number in range(100):
                self.catalog.save(record(f"{number:03d}.torrent"))

        statements = [line.strip() for line in self.trace]
        commits = [line for line in statements if line.upper() == "COMMIT"]
        begins = [line for line in statements if line.upper().startswith("BEGIN")]
        savepoints = [
            line for line in statements if line.upper().startswith("SAVEPOINT")
        ]
        releases = [line for line in statements if line.upper().startswith("RELEASE")]

        self.assertEqual(len(commits), 1)
        self.assertEqual(len(begins), 1)
        self.assertEqual(begins[0].upper(), "BEGIN IMMEDIATE")
        self.assertEqual(len(savepoints), 100)
        self.assertEqual(len(releases), 100)
        self.assertEqual(rows(self.path), 100)

    def test_every_batched_write_is_wrapped_in_its_own_savepoint(self):
        server = "http://servidor-a.invalid"
        self.catalog.save(record("existente.torrent", server=server))
        self.trace.clear()

        with self.catalog.batch():
            self.catalog.save(record("nueva.torrent", server=server))
            self.catalog.update_import_state(
                "nueva.torrent", server, "a" * 40, None, "revisar", False
            )
            self.catalog.clear_included("nueva.torrent", server)
            self.catalog.delete("existente.torrent", server)
            self.catalog.record_send(
                record("nueva.torrent", server=server), server,
                "2026-12-08T10:00:00+00:00", "ok",
            )

        statements = [line.strip() for line in self.trace]
        depth = 0
        commits = 0
        writes = 0
        for line in statements:
            head = line.upper()
            if head.startswith("SAVEPOINT"):
                depth += 1
            elif head.startswith("RELEASE"):
                depth -= 1
                self.assertGreaterEqual(depth, 0)
            elif head == "COMMIT":
                commits += 1
                self.assertEqual(depth, 0)
            elif head.split(" ", 1)[0] in {"INSERT", "UPDATE", "DELETE"}:
                writes += 1
                self.assertEqual(depth, 1, line)

        self.assertEqual(writes, 5)
        self.assertEqual(commits, 1)
        self.assertEqual(depth, 0)

    def test_outside_a_batch_each_write_still_commits_on_its_own(self):
        with self.catalog.batch():
            self.catalog.save(record("primera.torrent"))
            self.catalog.save(record("segunda.torrent"))
        self.trace.clear()

        self.catalog.save(record("tercera.torrent"))
        self.assertEqual(rows(self.path), 3)  # visible de inmediato
        self.catalog.clear_included("tercera.torrent", record().server)
        self.catalog.delete("primera.torrent", record().server)

        statements = [line.strip().upper() for line in self.trace]
        self.assertEqual(statements.count("COMMIT"), 3)
        self.assertFalse(any(line.startswith("SAVEPOINT") for line in statements))
        # ``clear_included`` solo desmarca; la fila sigue existiendo.
        self.assertEqual(sources(self.path), ["segunda.torrent", "tercera.torrent"])

    # --- atomicidad vista por lectores -----------------------------------

    def test_separate_reader_sees_nothing_until_the_batch_commits(self):
        with closing(sqlite3.connect(self.path)) as reader:
            with self.catalog.batch():
                self.catalog.save(record("a.torrent"))
                self.catalog.save(record("b.torrent"))
                self.catalog.save(record("c.torrent"))
                self.assertEqual(
                    reader.execute("SELECT count(*) FROM records").fetchone()[0], 0
                )
            self.assertEqual(
                reader.execute("SELECT count(*) FROM records").fetchone()[0], 3
            )

            with self.assertRaises(RuntimeError):
                with self.catalog.batch():
                    self.catalog.delete("a.torrent", record().server)
                    self.catalog.save(record("d.torrent"))
                    raise RuntimeError("interrupción")
            self.assertEqual(
                reader.execute("SELECT count(*) FROM records").fetchone()[0], 3
            )

    def test_exception_rolls_back_the_whole_batch_and_catalog_stays_usable(self):
        self.catalog.save(record("previa.torrent"))

        with self.assertRaises(ValueError):
            with self.catalog.batch():
                self.catalog.save(record("a.torrent"))
                self.catalog.delete("previa.torrent", record().server)
                raise ValueError("fallo del llamador")

        self.assertEqual(sources(self.path), ["previa.torrent"])
        self.catalog.save(record("posterior.torrent"))
        self.assertEqual(sources(self.path), ["previa.torrent", "posterior.torrent"])

    # --- SAVEPOINT: un error atrapado no pierde lo anterior ---------------

    def _poison_trigger(self):
        self.catalog._conn.execute(
            "CREATE TRIGGER poison BEFORE INSERT ON records "
            "WHEN NEW.title = 'POISON' BEGIN SELECT RAISE(ABORT, 'poison'); END"
        )
        self.catalog._conn.commit()

    def test_caught_error_keeps_previous_writes_of_the_batch(self):
        self._poison_trigger()

        with self.catalog.batch():
            self.catalog.save(record("buena-1.torrent"))
            self.catalog.save(record("buena-2.torrent"))
            with self.assertRaises(CatalogError):
                self.catalog.save(record("mala.torrent", title="POISON"))
            self.catalog.save(record("buena-3.torrent"))

        self.assertEqual(
            sources(self.path),
            ["buena-1.torrent", "buena-2.torrent", "buena-3.torrent"],
        )

    def test_import_loop_that_swallows_the_error_keeps_the_successful_prefix(self):
        """Reproduce el ``_save`` real: atrapa CatalogError y corta el bucle."""
        self._poison_trigger()
        files = ["uno.torrent", "dos.torrent", "tres.torrent", "cuatro.torrent"]
        saved: list[str] = []
        failed: str | None = None

        with self.catalog.batch():
            for name in files:
                payload = record(
                    name, title="POISON" if name == "tres.torrent" else "Título"
                )
                try:
                    self.catalog.save(payload)
                except CatalogError as exc:
                    failed = str(exc)
                    break  # como import_files: el prefijo exitoso queda guardado
                saved.append(name)

        self.assertEqual(saved, ["uno.torrent", "dos.torrent"])
        self.assertIsNotNone(failed)
        self.assertEqual(sources(self.path), saved)

    def test_validation_failure_does_not_abort_the_batch(self):
        with self.catalog.batch():
            self.catalog.save(record("valida.torrent"))
            with self.assertRaises(CatalogError):
                self.catalog.save(record("invalida.torrent", title=None))
            self.catalog.save(record("otra.torrent"))

        self.assertEqual(sources(self.path), ["valida.torrent", "otra.torrent"])

    # --- fallo del COMMIT final -------------------------------------------

    def test_commit_failure_raises_catalog_error_and_persists_nothing(self):
        self.catalog.save(record("previa.torrent"))
        self._inject(fail_commit=True)

        with self.assertRaises(CatalogError):
            with self.catalog.batch():
                self.catalog.save(record("a.torrent"))
                self.catalog.save(record("b.torrent"))

        # El padre relee y solo ve el estado anterior; nunca un lote parcial.
        self.assertEqual(sources(self.path), ["previa.torrent"])
        self.assertEqual([item.source for item in self.catalog.list_records()],
                         ["previa.torrent"])

    def test_commit_blocked_by_a_real_reader_fails_closed(self):
        self.catalog._conn.execute("PRAGMA busy_timeout=100")
        reader = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM records").fetchone()

        with self.assertRaises(CatalogError):
            with self.catalog.batch():
                self.catalog.save(record("a.torrent"))
        reader.execute("ROLLBACK")

        self.assertEqual(rows(self.path), 0)
        self.catalog.save(record("posterior.torrent"))
        self.assertEqual(sources(self.path), ["posterior.torrent"])

    def test_lost_transaction_fails_closed_instead_of_committing_a_fragment(self):
        self._inject(lose_source="perdida.torrent")

        with self.assertRaises(CatalogError):
            with self.catalog.batch():
                self.catalog.save(record("a.torrent"))
                with self.assertRaises(CatalogError):
                    self.catalog.save(record("perdida.torrent"))
                # La transacción ya no existe: esta escritura debe fallar
                # cerrado, no empezar una transacción nueva y confirmarla sola.
                with self.assertRaises(CatalogError):
                    self.catalog.save(record("b.torrent"))

        self.assertEqual(sources(self.path), [])

    def test_failed_savepoint_cleanup_cannot_commit_the_failed_operation(self):
        self._inject(fail_savepoint_cleanup=True)
        with self.assertRaises(CatalogError):
            with self.catalog.batch():
                # El INSERT llega a SQLite, pero no puede confirmarse ni
                # deshacerse su savepoint. Atrapar el error no lo hace válido.
                with self.assertRaises(CatalogError):
                    self.catalog.save(record("fallida.torrent"))
        self.assertEqual(sources(self.path), [])

    # --- independencia de servidor, rowid e historial ---------------------

    def test_batch_keeps_server_rows_rowid_order_and_send_history_apart(self):
        server_a = "http://servidor-a.invalid"
        server_b = "http://servidor-b.invalid"
        self.catalog.save(record("primera.torrent", server=server_a))
        self.catalog.save(record("segunda.torrent", server=server_a))
        self.catalog.save(record("primera.torrent", server=server_b))
        self.catalog.record_send(
            record("primera.torrent", server=server_a), server_a,
            "2026-12-01T00:00:00+00:00", "ok",
        )
        en_memoria = self.catalog.list_records()
        with closing(sqlite3.connect(self.path)) as conn:
            rowids = {
                (row[0], row[1]): row[2]
                for row in conn.execute("SELECT server, source, rowid FROM records")
            }

        with self.catalog.batch():
            self.catalog.save(record("primera.torrent", server=server_a,
                                     title="Actualizado", included=False))
            self.catalog.delete("segunda.torrent", server_a)
            self.catalog.save(record("primera.torrent", server=server_b,
                                     title="Del otro servidor"))
            self.catalog.save(record("tercera.torrent", server=server_b))
            self.catalog.record_send(
                record("tercera.torrent", server=server_b), server_b,
                "2026-12-08T00:00:00+00:00", "ok",
            )

        actuales = self.catalog.list_records()
        self.assertEqual(
            [(item.server, item.source, item.title) for item in actuales],
            [
                (server_a, "primera.torrent", "Actualizado"),
                (server_b, "primera.torrent", "Del otro servidor"),
                (server_b, "tercera.torrent", "Tierra de Mafiosos"),
            ],
        )
        with closing(sqlite3.connect(self.path)) as conn:
            despues = {
                (row[0], row[1]): row[2]
                for row in conn.execute("SELECT server, source, rowid FROM records")
            }
        self.assertEqual(
            despues[(server_a, "primera.torrent")],
            rowids[(server_a, "primera.torrent")],
        )
        self.assertEqual(len(despues), 3)
        self.assertEqual(
            [item.result for item in self.catalog.list_sends()], ["ok", "ok"]
        )
        self.assertEqual(len(en_memoria), 3)

    def test_empty_batch_does_not_break_the_catalog(self):
        with self.catalog.batch():
            pass
        self.catalog.save(record("a.torrent"))
        self.assertEqual(sources(self.path), ["a.torrent"])


if __name__ == "__main__":
    unittest.main()
