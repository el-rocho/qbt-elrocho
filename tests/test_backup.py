"""Copia de seguridad local: configuración JSON y catálogo SQLite.

Contrato: la copia es un directorio nuevo con ``manifest.json``, ``config.json``
y ``catalog.sqlite3``. Solo incluye los archivos locales indicados: nunca
archivos ``.torrent`` ni descargas, y no añade credenciales propias. La
configuración se copia literalmente, así que el contenido sensible que ya
estuviera en el JSON viaja con ella y debe revisarse antes de compartirla.
El catálogo se copia con la API de respaldo de SQLite, que puede retener
bloqueos de lectura breves, y se verifica antes de publicarse.
"""

import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from qbt import backup
from qbt.backup import BackupError, create_backup
from qbt.catalog import Catalog, LocalRecord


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


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class BackupTempDir(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        self.dest = self.root / "copias"
        self.dest.mkdir()
        self.config_path = self.root / "settings.json"
        self.catalog_path = self.root / "qbt-elrocho.sqlite3"

    def write_config(self, url="http://192.168.0.50:8080"):
        self.config_path.write_text(
            json.dumps(
                {
                    "version": 6,
                    "base_url": url,
                    "connection_mode": "remote",
                    "directories": [],
                }
            ),
            encoding="utf-8",
        )

    def write_catalog(self, rows=2, sends=1):
        catalog = Catalog(self.catalog_path)
        try:
            for index in range(rows):
                catalog.save(record(f"peli-{index}.torrent"))
            if sends:
                catalog.record_send(
                    record("peli-0.torrent"), "http://192.168.0.50:8080",
                    "2026-12-01T10:00:00Z", "ok",
                )
        finally:
            catalog.close()

    def run_backup(self, **overrides):
        options = {
            "config_path": self.config_path,
            "catalog_path": self.catalog_path,
            "destination": self.dest,
        }
        options.update(overrides)
        return create_backup(**options)

    def manifest(self, result):
        return json.loads((result.path / "manifest.json").read_text(encoding="utf-8"))


class BackupContentsTests(BackupTempDir):
    def test_copies_config_and_catalog_with_manifest_and_hashes(self):
        self.write_config()
        self.write_catalog(rows=2, sends=1)

        result = self.run_backup(app_version="0.2.3")

        self.assertTrue(result.path.is_dir())
        self.assertEqual(
            sorted(path.name for path in result.path.iterdir()),
            ["catalog.sqlite3", "config.json", "manifest.json"],
        )
        self.assertEqual(result.record_count, 2)
        self.assertEqual(result.send_count, 1)
        self.assertTrue(result.config_included)
        self.assertTrue(result.catalog_included)
        self.assertEqual(result.warnings, ())

        manifest = self.manifest(result)
        self.assertEqual(manifest["format"], backup.BACKUP_FORMAT_VERSION)
        self.assertEqual(manifest["application"], "qbt-elrocho")
        self.assertEqual(manifest["app_version"], "0.2.3")
        # La copia es literal: no se afirma que no haya credenciales, porque no
        # se puede demostrar sin inspeccionar el contenido.
        self.assertIsNone(manifest["credentials_stored"])
        self.assertTrue(manifest["created_at"].endswith("Z"))
        by_name = {entry["name"]: entry for entry in manifest["contents"]}
        self.assertEqual(by_name["config.json"]["sha256"], sha256(self.config_path))
        self.assertEqual(
            by_name["catalog.sqlite3"]["sha256"],
            sha256(result.path / "catalog.sqlite3"),
        )
        self.assertEqual(by_name["catalog.sqlite3"]["records"], 2)
        self.assertEqual(by_name["catalog.sqlite3"]["send_history"], 1)
        self.assertEqual(by_name["config.json"]["valid_json"], True)
        self.assertEqual(by_name["config.json"]["valid_config"], True)

    def test_summary_is_singular_and_describes_the_restore_flow(self):
        self.write_config()
        self.write_catalog(rows=1, sends=1)

        text = self.run_backup().summary()

        self.assertIn("1 revisión", text)
        self.assertIn("1 envío auditado", text)
        self.assertIn("Restaurar copia", text)
        self.assertIn("siguiente arranque", text)
        self.assertIn(".torrent", text)
        # Texto cautelar: no promete que la copia esté libre de credenciales.
        self.assertNotIn("sin contraseñas", text)
        self.assertNotIn("no incluye contraseñas", text)
        self.assertIn("revise", text.lower())

    def test_backup_copy_is_a_readable_catalog_with_same_version(self):
        self.write_catalog(rows=3, sends=0)

        result = self.run_backup()

        with closing(sqlite3.connect(result.path / "catalog.sqlite3")) as conn:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 5)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM records").fetchone()[0], 3)

    def test_does_not_copy_torrent_files_or_downloads(self):
        self.write_config()
        self.write_catalog(rows=1, sends=0)
        (self.root / "Peli.torrent").write_bytes(b"d4:infod4:name4:demoe")
        (self.root / "descarga.mkv").write_bytes(b"no debe copiarse")

        result = self.run_backup()

        names = {path.name for path in result.path.rglob("*")}
        self.assertNotIn("Peli.torrent", names)
        self.assertNotIn("descarga.mkv", names)
        manifest = self.manifest(result)
        self.assertIn("archivos .torrent", " ".join(manifest["excludes"]))

    def test_rejects_a_torrent_file_as_a_source(self):
        torrent = self.root / "Peli.torrent"
        torrent.write_bytes(b"d4:infod4:name4:demoe")

        with self.assertRaises(BackupError):
            self.run_backup(catalog_path=torrent)

    @unittest.skipIf(os.name == "nt", "enlaces simbólicos requieren privilegios en Windows")
    def test_rejects_a_symlinked_source(self):
        real = self.root / "real.json"
        real.write_text("{}", encoding="utf-8")
        self.config_path.symlink_to(real)

        with self.assertRaises(BackupError):
            self.run_backup()

    def test_source_files_are_not_modified(self):
        self.write_config()
        self.write_catalog(rows=2, sends=1)
        before = (sha256(self.config_path), sha256(self.catalog_path))

        self.run_backup()

        self.assertEqual((sha256(self.config_path), sha256(self.catalog_path)), before)


class BackupPartialStateTests(BackupTempDir):
    def test_missing_config_and_catalog_is_an_error_without_partial_state(self):
        with self.assertRaises(BackupError):
            self.run_backup()

        self.assertEqual(list(self.dest.iterdir()), [])

    def test_no_sources_at_all_is_an_error_not_a_success(self):
        with self.assertRaises(BackupError):
            self.run_backup(config_path=None, catalog_path=None)

        self.assertEqual(list(self.dest.iterdir()), [])

    def test_invalid_config_is_copied_raw_but_flagged(self):
        self.config_path.write_text("{no es json", encoding="utf-8")

        result = self.run_backup()

        self.assertTrue(result.config_included)
        self.assertFalse(result.config_valid)
        self.assertTrue(any("configuración" in text.lower() for text in result.warnings))
        self.assertEqual(
            (result.path / "config.json").read_bytes(), b"{no es json"
        )
        entry = self.manifest(result)["contents"][0]
        self.assertFalse(entry["valid_json"])
        self.assertFalse(entry["valid_config"])

    def test_valid_json_that_is_not_a_configuration_is_rejected_by_the_loader(self):
        self.config_path.write_text(
            json.dumps({"version": 6, "directories": "no"}), encoding="utf-8"
        )

        result = self.run_backup()

        self.assertTrue(result.config_included)
        # Es un objeto JSON, pero la aplicación no lo puede cargar.
        self.assertFalse(result.config_valid)
        entry = self.manifest(result)["contents"][0]
        self.assertTrue(entry["valid_json"])
        self.assertFalse(entry["valid_config"])
        self.assertTrue(any("cargar" in text.lower() for text in result.warnings))

    def test_config_with_extra_credential_like_keys_is_not_claimed_clean(self):
        payload = {
            "version": 6,
            "base_url": "http://192.168.0.50:8080",
            "connection_mode": "remote",
            "directories": [],
            "username": "alguien",
            "password": "secreto-que-no-debe-salir",
        }
        self.config_path.write_text(json.dumps(payload), encoding="utf-8")

        result = self.run_backup()
        summary = result.summary()
        manifest_text = (result.path / "manifest.json").read_text(encoding="utf-8")

        for text in (summary, manifest_text, " ".join(result.warnings)):
            self.assertNotIn("secreto-que-no-debe-salir", text)
        # La configuración se copia tal cual y se avisa de que hay que revisarla.
        self.assertEqual(
            (result.path / "config.json").read_bytes(), self.config_path.read_bytes()
        )
        self.assertIsNone(self.manifest(result)["credentials_stored"])
        self.assertNotIn("sin contraseñas", summary)
        self.assertNotIn("no incluye contraseñas", summary)

    def test_rejects_a_catalog_that_is_not_sqlite(self):
        self.catalog_path.write_bytes(b"esto no es una base de datos")

        with self.assertRaises(BackupError):
            self.run_backup(catalog_path=self.catalog_path)

        self.assertEqual(list(self.dest.iterdir()), [])

    def test_failed_catalog_copy_leaves_no_partial_backup(self):
        self.write_catalog(rows=1, sends=0)

        with mock.patch.object(
            backup, "_copy_catalog", side_effect=BackupError("fallo simulado")
        ):
            with self.assertRaises(BackupError):
                self.run_backup()

        self.assertEqual(list(self.dest.iterdir()), [])

    def test_failed_integrity_check_removes_the_partial_backup(self):
        self.write_catalog(rows=1, sends=0)

        with mock.patch.object(
            backup, "_verify_catalog", side_effect=BackupError("corrupto")
        ):
            with self.assertRaises(BackupError):
                self.run_backup()

        self.assertEqual(list(self.dest.iterdir()), [])

    def test_destination_must_be_an_existing_directory(self):
        missing = self.root / "no-existe"
        with self.assertRaises(BackupError):
            self.run_backup(destination=missing)
        self.assertFalse(missing.exists())

        file_dest = self.root / "archivo.txt"
        file_dest.write_text("x", encoding="utf-8")
        with self.assertRaises(BackupError):
            self.run_backup(destination=file_dest)


class BackupConcurrencyTests(BackupTempDir):
    def test_backup_with_another_catalog_connection_open(self):
        self.write_catalog(rows=2, sends=0)
        self.write_config()
        other_window = Catalog(self.catalog_path)
        self.addCleanup(other_window.close)

        result = self.run_backup()

        self.assertEqual(result.record_count, 2)
        # La otra ventana conserva su conexión y puede seguir escribiendo.
        other_window.save(record("nueva.torrent"))
        self.assertEqual(len(other_window.list_records()), 3)
        # La copia es una instantánea: no incorpora escrituras posteriores.
        with closing(sqlite3.connect(result.path / "catalog.sqlite3")) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM records").fetchone()[0], 2)

    def test_two_simultaneous_backups_are_independent(self):
        self.write_catalog(rows=2, sends=0)
        first_dest = self.root / "copias-a"
        second_dest = self.root / "copias-b"
        first_dest.mkdir()
        second_dest.mkdir()

        fixed = datetime(2026, 12, 7, 15, 30, 12, tzinfo=timezone.utc)
        first = self.run_backup(destination=first_dest, now=fixed)
        second = self.run_backup(destination=second_dest, now=fixed)

        self.assertNotEqual(first.path, second.path)
        self.assertEqual(first.path.parent, first_dest)
        self.assertEqual(second.path.parent, second_dest)
        self.assertEqual(first.path.name, second.path.name)
        self.assertTrue((first.path / "catalog.sqlite3").is_file())
        self.assertTrue((second.path / "catalog.sqlite3").is_file())

    def test_names_do_not_collide_within_the_same_second(self):
        self.write_config()
        fixed = datetime(2026, 12, 7, 15, 30, 12, tzinfo=timezone.utc)

        first = self.run_backup(now=fixed)
        second = self.run_backup(now=fixed)

        self.assertEqual(first.path.name, "qbt-elrocho-copia-20261207-153012")
        self.assertEqual(second.path.name, "qbt-elrocho-copia-20261207-153012-2")
        self.assertNotEqual(first.path, second.path)

    @unittest.skipIf(os.name == "nt", "Windows no aplica permisos POSIX 0600")
    def test_file_permissions_are_private(self):
        self.write_config()
        self.write_catalog(rows=1, sends=0)

        result = self.run_backup()

        for path in result.path.iterdir():
            if path.is_file():
                self.assertEqual(path.stat().st_mode & 0o777, 0o600, path.name)


class WalCatalogBackupTests(BackupTempDir):
    """La copia publicada es un único archivo en modo rollback.

    Si el catálogo de origen tiene cabecera WAL, la API de respaldo hereda esa
    cabecera en el destino. Publicarla así hace que solo abrirla en modo lectura
    cree ``-wal``/``-shm`` en la carpeta de la copia y que una restauración
    posterior los rechace o pierda transacciones.
    """

    def write_wal_catalog(self, rows=2):
        self.write_catalog(rows=rows, sends=0)
        connection = sqlite3.connect(self.catalog_path)
        try:
            self.assertEqual(
                connection.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal"
            )
            connection.execute(
                "INSERT INTO records (source, info_hash_v1, info_hash_v2, kind,"
                " title, season, quality, confidence, destination, included,"
                " error, server) VALUES ('en_wal.torrent', NULL, NULL, 'Serie',"
                " 'W', 1, '1080p', 'alta', '/d', 1, '', '')"
            )
            connection.commit()
        finally:
            connection.close()
        # Cierre limpio: el WAL se consolida y no quedan sidecars.
        self.assertEqual(
            [p.name for p in self.root.glob("qbt-elrocho.sqlite3-*")], []
        )

    def test_backup_from_a_wal_catalog_is_a_single_delete_mode_file(self):
        self.write_config()
        self.write_wal_catalog(rows=2)

        result = self.run_backup()

        target = result.path / "catalog.sqlite3"
        self.assertEqual(target.read_bytes()[18:20], b"\x01\x01")
        self.assertEqual(
            sorted(path.name for path in result.path.iterdir()),
            ["catalog.sqlite3", "config.json", "manifest.json"],
        )
        with closing(sqlite3.connect(f"file:{target}?mode=ro", uri=True)) as check:
            self.assertEqual(
                check.execute("PRAGMA journal_mode").fetchone()[0], "delete"
            )
            self.assertEqual(
                [
                    row[0]
                    for row in check.execute(
                        "SELECT source FROM records ORDER BY source"
                    )
                ],
                ["en_wal.torrent", "peli-0.torrent", "peli-1.torrent"],
            )
        # Abrir la copia en modo lectura no debe fabricar sidecars propios.
        self.assertEqual(
            sorted(p.name for p in result.path.iterdir() if p.name != target.name),
            ["config.json", "manifest.json"],
        )

    def test_backup_is_accepted_by_inspection_after_a_read_only_open(self):
        from qbt.restore import inspect_backup

        self.write_config()
        self.write_wal_catalog(rows=2)
        result = self.run_backup()

        open_target = result.path / "catalog.sqlite3"
        with closing(sqlite3.connect(f"file:{open_target}?mode=ro", uri=True)) as check:
            check.execute("SELECT COUNT(*) FROM records").fetchone()

        inspection = inspect_backup(result.path, work_root=self.root)
        try:
            self.assertEqual(inspection.names, ("config.json", "catalog.sqlite3"))
        finally:
            inspection.discard()


class PrivateWriteFlagsTests(unittest.TestCase):
    def test_private_write_requests_binary_and_exclusive_flags(self):
        with mock.patch.object(backup.os, "O_BINARY", 0x8000, create=True):
            flags = backup._private_open_flags()

        # En Windows, abrir sin O_BINARY corrompe el archivo (traducción CRLF).
        self.assertTrue(flags & 0x8000)
        self.assertTrue(flags & os.O_EXCL)
        self.assertTrue(flags & os.O_CREAT)
