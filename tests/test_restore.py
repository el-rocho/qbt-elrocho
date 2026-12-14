"""Restauración segura: validación, solicitud, aplicación y recuperación.

Cada prueba usa directorios temporales reales. Las de fallo comprueban que ni
las fuentes ni los destinos cambian, o que el estado anterior se recupera y se
verifica. La terminación abrupta se prueba con un proceso hijo real.
"""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from qbt import restore
from qbt.backup import create_backup
from qbt.catalog import Catalog, LocalRecord
from qbt.config import AppConfig, save as save_config
from qbt.restore import (
    PendingRestoreError,
    RestoreError,
    RestoreRecoveryError,
    apply_pending_restore,
    cancel_pending_restore,
    inspect_backup,
    pending_restore,
    prepare_restore,
    recover_interrupted_restore,
    restore_directory,
)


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


def snapshot(folder):
    folder = Path(folder)
    return {
        str(path.relative_to(folder)): sha256(path)
        for path in folder.rglob("*")
        if path.is_file()
    }


class RestoreBase(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        self.profile = self.root / "perfil"
        self.profile.mkdir()
        self.settings = self.profile / "qbt-elrocho.ini"
        self.config_path = self.profile / "qbt-elrocho.json"
        self.catalog_path = self.profile / "qbt-elrocho.sqlite3"
        self.country = self.root / "copias"
        self.country.mkdir()

    def write_state(self, rows=2, sends=1, url="http://192.168.0.50:8080"):
        save_config(
            AppConfig(base_url=url, connection_mode="remote"), self.config_path
        )
        catalog = Catalog(self.catalog_path)
        try:
            for index in range(rows):
                catalog.save(record(f"peli-{index}.torrent"))
            if sends:
                catalog.record_send(
                    record("peli-0.torrent"), url, "2026-12-01T10:00:00Z", "ok"
                )
        finally:
            catalog.close()

    def make_backup(self):
        return create_backup(
            self.country,
            config_path=self.config_path,
            catalog_path=self.catalog_path,
            app_version="0.2.4",
        )

    def destinations(self):
        return {"config": self.config_path, "catalog": self.catalog_path}

    def assert_destinations_unchanged(self, expected):
        for label, path in self.destinations().items():
            self.assertTrue(path.is_file(), label)
            self.assertEqual(sha256(path), expected[label], label)

    def current_hashes(self):
        return {label: sha256(path) for label, path in self.destinations().items()}

    def manual_backup(self, files, *, overrides=None, name="manual"):
        folder = self.root / name
        folder.mkdir()
        contents = []
        for filename, data in files.items():
            (folder / filename).write_bytes(data)
            kind = "config" if filename == "config.json" else "catalog"
            contents.append(
                {
                    "name": filename,
                    "kind": kind,
                    "source": "/otro/equipo/" + filename,
                    "bytes": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "valid_config": True,
                }
            )
        manifest = {
            "format": 1,
            "application": "qbt-elrocho",
            "app_version": "0.2.4",
            "created_at": "2026-12-01T10:00:00Z",
            "credentials_stored": None,
            "restore_supported": False,
            "warnings": [],
            "contents": contents,
        }
        if overrides:
            overrides(manifest, contents)
        (folder / "manifest.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )
        return folder

    def valid_config_bytes(self):
        return (
            json.dumps(
                {
                    "version": 6,
                    "base_url": "http://192.168.0.99:8080",
                    "connection_mode": "remote",
                    "directories": [],
                }
            )
            + "\n"
        ).encode()


class InspectBackupTests(RestoreBase):
    def test_complete_backup_is_inspected_without_touching_the_source(self):
        self.write_state()
        backup = self.make_backup()
        before = snapshot(backup.path)
        before_country = snapshot(self.country)
        work = self.root / "trabajo"
        work.mkdir()

        inspection = inspect_backup(backup.path, work_root=work)
        self.addCleanup(inspection.discard)

        self.assertEqual(inspection.names, ("config.json", "catalog.sqlite3"))
        self.assertEqual(inspection.created_at, backup.created_at)
        config = inspection.component("config.json")
        catalog = inspection.component("catalog.sqlite3")
        assert config is not None and catalog is not None
        self.assertEqual(config.size, (backup.path / "config.json").stat().st_size)
        self.assertEqual(config.sha256, sha256(backup.path / "config.json"))
        self.assertEqual(catalog.schema_version, 7)
        self.assertEqual(catalog.records, 2)
        self.assertEqual(catalog.send_history, 1)
        for name in inspection.names:
            private = inspection.private_file(name)
            self.assertEqual(sha256(private), sha256(backup.path / name))
        self.assertEqual(snapshot(backup.path), before)
        self.assertEqual(snapshot(self.country), before_country)

    def test_old_manifest_with_restore_supported_false_is_accepted(self):
        self.write_state()
        backup = self.make_backup()
        manifest_path = backup.path / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        # La versión nueva declara que sabe restaurar; una copia antigua con
        # la bandera falsa se acepta porque describía la versión que la creó.
        self.assertIs(manifest["restore_supported"], True)
        manifest["restore_supported"] = False
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        inspection = inspect_backup(backup.path)
        self.addCleanup(inspection.discard)
        self.assertEqual(inspection.names, ("config.json", "catalog.sqlite3"))

    def test_partial_backups_are_accepted_and_report_the_missing_component(self):
        self.write_state()
        only_config = self.root / "solo-config"
        only_config.mkdir()
        config_backup = create_backup(only_config, config_path=self.config_path).path
        only_catalog = self.root / "solo-catalogo"
        only_catalog.mkdir()
        catalog_backup = create_backup(only_catalog, catalog_path=self.catalog_path).path

        with inspect_backup(config_backup) as inspection:
            self.assertEqual(inspection.names, ("config.json",))
            text = "\n".join(inspection.summary_lines())
            self.assertIn("No incluye catalog.sqlite3", text)
        with inspect_backup(catalog_backup) as inspection:
            self.assertEqual(inspection.names, ("catalog.sqlite3",))
            self.assertIn("No incluye config.json", "\n".join(inspection.summary_lines()))

    def test_wrong_hash_or_size_is_rejected(self):
        self.write_state()
        backup = self.make_backup()
        before = snapshot(backup.path)
        for field, value in (("sha256", "0" * 64), ("bytes", 1)):
            with self.subTest(field=field):
                folder = self.root / f"mal-{field}"
                shutil.copytree(backup.path, folder)
                manifest_path = folder / "manifest.json"
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                manifest["contents"][0][field] = value
                manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
                before = snapshot(folder)
                with self.assertRaises(RestoreError):
                    inspect_backup(folder)
                self.assertEqual(snapshot(folder), before)

    def test_wrong_application_and_format_are_rejected(self):
        self.write_state()
        backup = self.make_backup()
        for key, value in (("application", "otra"), ("format", 2)):
            with self.subTest(key=key):
                folder = self.root / f"mal-{key}"
                shutil.copytree(backup.path, folder)
                manifest_path = folder / "manifest.json"
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                manifest[key] = value
                manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
                with self.assertRaises(RestoreError):
                    inspect_backup(folder)

    def test_duplicate_unknown_and_escaping_names_are_rejected(self):
        self.write_state()
        payload = self.valid_config_bytes()
        cases = {
            "duplicado": [("config.json", "config"), ("config.json", "config")],
            "desconocido": [("otro.bin", "config")],
            "escape": [("../config.json", "config")],
            "absoluto": [("/tmp/config.json", "config")],
        }
        for label, entries in cases.items():
            with self.subTest(case=label):
                folder = self.root / f"nombres-{label}"
                folder.mkdir()
                (folder / "config.json").write_bytes(payload)
                manifest = {
                    "format": 1,
                    "application": "qbt-elrocho",
                    "contents": [
                        {
                            "name": name,
                            "kind": kind,
                            "bytes": len(payload),
                            "sha256": hashlib.sha256(payload).hexdigest(),
                        }
                        for name, kind in entries
                    ],
                }
                (folder / "manifest.json").write_text(
                    json.dumps(manifest), encoding="utf-8"
                )
                with self.assertRaises(RestoreError):
                    inspect_backup(folder)

    def test_symlinked_file_is_rejected(self):
        self.write_state()
        backup = self.make_backup()
        folder = self.root / "enlace"
        shutil.copytree(backup.path, folder)
        target = folder / "config.json"
        real = folder / "real.json"
        target.rename(real)
        target.symlink_to(real)
        before = snapshot(folder)

        with self.assertRaises(RestoreError):
            inspect_backup(folder)
        self.assertEqual(snapshot(folder), before)

    def test_invalid_and_future_configuration_are_rejected(self):
        for label, data in (
            ("json", b"{no es json"),
            ("futura", json.dumps({"version": 7, "directories": []}).encode()),
        ):
            with self.subTest(case=label):
                folder = self.manual_backup({"config.json": data}, name=f"cfg-{label}")
                with self.assertRaises(RestoreError):
                    inspect_backup(folder)

    def test_corrupt_foreign_and_future_catalogs_are_rejected(self):
        self.write_state()
        backup = self.make_backup()
        corrupt = self.root / "corrupto"
        corrupt.mkdir()
        (corrupt / "catalog.sqlite3").write_bytes(b"no es sqlite")
        manifest = json.loads((backup.path / "manifest.json").read_text())
        manifest["contents"] = [
            entry for entry in manifest["contents"] if entry["name"] == "catalog.sqlite3"
        ]
        manifest["contents"][0]["bytes"] = (corrupt / "catalog.sqlite3").stat().st_size
        manifest["contents"][0]["sha256"] = sha256(corrupt / "catalog.sqlite3")
        (corrupt / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaises(RestoreError):
            inspect_backup(corrupt)

        foreign = self.root / "ajena.sqlite3"
        with closing(sqlite3.connect(foreign)) as connection, connection:
            connection.execute("CREATE TABLE otra (valor TEXT)")
            connection.execute("PRAGMA user_version=0")
        folder = self.manual_backup(
            {"catalog.sqlite3": foreign.read_bytes()}, name="ajena"
        )
        with self.assertRaises(RestoreError):
            inspect_backup(folder)

        future = self.root / "futura.sqlite3"
        with closing(sqlite3.connect(future)) as connection, connection:
            connection.execute(
                "CREATE TABLE records (source TEXT PRIMARY KEY, info_hash_v1 TEXT,"
                " info_hash_v2 TEXT, kind TEXT, title TEXT, season INTEGER,"
                " quality TEXT, confidence TEXT, destination TEXT, included INTEGER,"
                " error TEXT)"
            )
            connection.execute("PRAGMA user_version=8")
        folder = self.manual_backup(
            {"catalog.sqlite3": future.read_bytes()}, name="futuro"
        )
        with self.assertRaises(RestoreError):
            inspect_backup(folder)

    def test_old_catalog_version_is_accepted_and_source_is_not_migrated(self):
        path = self.root / "antiguo.sqlite3"
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute(
                "CREATE TABLE records (source TEXT PRIMARY KEY, info_hash_v1 TEXT,"
                " info_hash_v2 TEXT, kind TEXT NOT NULL, title TEXT NOT NULL,"
                " season INTEGER, quality TEXT, confidence TEXT NOT NULL,"
                " destination TEXT NOT NULL, included INTEGER NOT NULL,"
                " error TEXT NOT NULL DEFAULT '',"
                " server TEXT NOT NULL DEFAULT '')"
            )
            connection.execute(
                "CREATE TABLE send_history (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " source TEXT NOT NULL, info_hash_v1 TEXT, info_hash_v2 TEXT,"
                " title TEXT NOT NULL, destination TEXT NOT NULL,"
                " server TEXT NOT NULL, sent_at TEXT NOT NULL,"
                " result TEXT NOT NULL, message TEXT NOT NULL DEFAULT '')"
            )
            connection.execute(
                "INSERT INTO records (source, info_hash_v1, kind, title, season,"
                " quality, confidence, destination, included, server)"
                " VALUES ('a.torrent', ?, 'Serie', 'T', 1, '1080p', 'alta', '/d', 1,"
                " 'http://s')",
                ("a" * 40,),
            )
            connection.execute(
                "INSERT INTO send_history (source, title, destination, server,"
                " sent_at, result) VALUES ('a.torrent', 'T', '/d', 'http://s',"
                " '2026-12-01T00:00:00Z', 'ok')"
            )
            connection.execute("PRAGMA user_version=4")
        folder = self.manual_backup(
            {"catalog.sqlite3": path.read_bytes()}, name="antigua"
        )
        before = snapshot(folder)

        with inspect_backup(folder) as inspection:
            catalog = inspection.component("catalog.sqlite3")
            self.assertEqual(catalog.schema_version, 4)
            self.assertEqual(catalog.records, 1)
            self.assertEqual(catalog.send_history, 1)
        self.assertEqual(snapshot(folder), before)
        with closing(sqlite3.connect(path)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 4)

    def test_v5_catalog_without_observations_is_accepted_without_migrating_the_source(self):
        path = self.root / "v5.sqlite3"
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute(
                "CREATE TABLE records (source TEXT NOT NULL, info_hash_v1 TEXT,"
                " info_hash_v2 TEXT, kind TEXT NOT NULL, title TEXT NOT NULL,"
                " season INTEGER, quality TEXT, confidence TEXT NOT NULL,"
                " destination TEXT NOT NULL, included INTEGER NOT NULL,"
                " error TEXT NOT NULL DEFAULT '',"
                " server TEXT NOT NULL DEFAULT '', PRIMARY KEY (server, source))"
            )
            connection.execute(
                "CREATE TABLE send_history (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " source TEXT NOT NULL, info_hash_v1 TEXT, info_hash_v2 TEXT,"
                " title TEXT NOT NULL, destination TEXT NOT NULL,"
                " server TEXT NOT NULL, sent_at TEXT NOT NULL,"
                " result TEXT NOT NULL, message TEXT NOT NULL DEFAULT '')"
            )
            connection.execute(
                "INSERT INTO records (source, info_hash_v1, kind, title, season,"
                " quality, confidence, destination, included, server)"
                " VALUES ('a.torrent', ?, 'Serie', 'T', 1, '1080p', 'alta', '/d', 1,"
                " 'http://s')",
                ("a" * 40,),
            )
            connection.execute(
                "INSERT INTO send_history (source, title, destination, server,"
                " sent_at, result) VALUES ('a.torrent', 'T', '/d', 'http://s',"
                " '2026-12-01T00:00:00Z', 'ok')"
            )
            connection.execute("PRAGMA user_version=5")
        folder = self.manual_backup(
            {"catalog.sqlite3": path.read_bytes()}, name="v5"
        )
        before = snapshot(folder)

        with inspect_backup(folder) as inspection:
            catalog = inspection.component("catalog.sqlite3")
            self.assertEqual(catalog.schema_version, 5)
            self.assertEqual(catalog.records, 1)
            self.assertEqual(catalog.send_history, 1)
        self.assertEqual(snapshot(folder), before)
        with closing(sqlite3.connect(path)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 5)
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        self.assertNotIn("observed_locations", tables)

    def test_concurrent_source_change_is_detected(self):
        self.write_state()
        backup = self.make_backup()

        def mutate(name, source):
            source.write_bytes(source.read_bytes() + b" ")

        with self.assertRaises(RestoreError):
            inspect_backup(backup.path, _after_copy=mutate)

    def test_no_private_directory_is_left_after_a_failure(self):
        work = self.root / "trabajo"
        work.mkdir()
        folder = self.root / "invalida"
        folder.mkdir()
        with self.assertRaises(RestoreError):
            inspect_backup(folder, work_root=work)
        self.assertEqual(list(work.iterdir()), [])


class PrepareRestoreTests(RestoreBase):
    def test_prepare_publishes_a_private_request_with_verified_bytes(self):
        self.write_state()
        before_live = self.current_hashes()
        backup = self.make_backup()
        inspection = inspect_backup(backup.path, work_root=self.profile)
        before_source = snapshot(backup.path)

        request = prepare_restore(self.settings, inspection)

        self.assertEqual(request.names, ("config.json", "catalog.sqlite3"))
        restore_dir = restore_directory(self.settings)
        self.assertTrue((restore_dir / "request.json").is_file())
        self.assertTrue((restore_dir / "payload" / "config.json").is_file())
        self.assertTrue((restore_dir / "payload" / "catalog.sqlite3").is_file())
        pending = pending_restore(self.settings)
        self.assertIsNotNone(pending)
        self.assertEqual(
            pending.destinations,
            {"config": str(self.config_path), "catalog": str(self.catalog_path)},
        )
        if os.name != "nt":
            self.assertEqual(restore_dir.stat().st_mode & 0o777, 0o700)
        self.assertEqual(snapshot(backup.path), before_source)
        # Preparar no sustituye los destinos vivos.
        self.assert_destinations_unchanged(before_live)

    def test_second_prepare_is_rejected_until_cancelled(self):
        self.write_state()
        backup = self.make_backup()
        with inspect_backup(backup.path) as inspection:
            prepare_restore(self.settings, inspection)
        with inspect_backup(backup.path) as inspection:
            with self.assertRaises(PendingRestoreError):
                prepare_restore(self.settings, inspection)

        self.assertTrue(cancel_pending_restore(self.settings))
        self.assertIsNone(pending_restore(self.settings))
        self.assertFalse(restore_directory(self.settings).exists())

    def test_cancel_refuses_after_the_journal_exists(self):
        self.write_state()
        backup = self.make_backup()
        with inspect_backup(backup.path) as inspection:
            prepare_restore(self.settings, inspection)
        (restore_directory(self.settings) / "journal.json").write_text("{}")
        with self.assertRaises(RestoreError):
            cancel_pending_restore(self.settings)


class ApplyRestoreTests(RestoreBase):
    def prepared(self, *, config_path=None, catalog_path=None, backup=None):
        self.write_state()
        backup = backup or self.make_backup()
        inspection = inspect_backup(backup.path, work_root=self.profile)
        request = prepare_restore(
            self.settings, inspection,
            config_path=config_path, catalog_path=catalog_path,
        )
        inspection.discard()
        return backup, request

    def test_apply_replaces_both_files_keeps_a_verified_previous_copy_and_is_idempotent(self):
        backup, _request = self.prepared()
        before = self.current_hashes()

        outcome = apply_pending_restore(self.settings)

        self.assertEqual(outcome.state, "committed")
        self.assertTrue(outcome.applied)
        self.assertEqual(sha256(self.config_path), sha256(backup.path / "config.json"))
        self.assertEqual(sha256(self.catalog_path), sha256(backup.path / "catalog.sqlite3"))
        rollback = outcome.rollback_path
        self.assertEqual(sha256(rollback / "config.json.prev"), before["config"])
        self.assertEqual(sha256(rollback / "catalog.sqlite3.prev"), before["catalog"])
        result = json.loads((restore_directory(self.settings) / "result.json").read_text())
        self.assertEqual(result["state"], "committed")
        self.assertFalse((restore_directory(self.settings) / "payload").exists())
        self.assertFalse((restore_directory(self.settings) / "request.json").exists())
        self.assertIsNone(apply_pending_restore(self.settings))
        catalog = Catalog(self.catalog_path)
        try:
            self.assertEqual(len(catalog.list_records()), 2)
        finally:
            catalog.close()

    def test_partial_backup_does_not_touch_the_missing_component(self):
        self.write_state()
        only_config = self.root / "solo-config"
        only_config.mkdir()
        only_config = create_backup(only_config, config_path=self.config_path).path
        catalog_before = sha256(self.catalog_path)
        inspection = inspect_backup(only_config, work_root=self.profile)
        prepare_restore(self.settings, inspection)
        inspection.discard()

        outcome = apply_pending_restore(self.settings)

        self.assertEqual(outcome.state, "committed")
        self.assertEqual(sha256(self.catalog_path), catalog_before)
        metadata = json.loads(
            (outcome.rollback_path / "metadata.json").read_text()
        )
        self.assertNotIn("catalog.sqlite3", metadata["components"])

    def test_absent_destination_is_created_and_marked_absent_in_the_rollback(self):
        self.write_state()
        backup = self.make_backup()
        self.catalog_path.unlink()  # destino ausente antes de restaurar
        inspection = inspect_backup(backup.path, work_root=self.profile)
        prepare_restore(self.settings, inspection)
        inspection.discard()

        outcome = apply_pending_restore(self.settings)

        self.assertEqual(outcome.state, "committed")
        self.assertTrue(self.catalog_path.is_file())
        metadata = json.loads((outcome.rollback_path / "metadata.json").read_text())
        self.assertIs(metadata["components"]["catalog.sqlite3"]["existed"], False)

    def test_corrupt_prepared_payload_is_refused_without_touching_destinations(self):
        _backup, _request = self.prepared()
        before = self.current_hashes()
        payload = restore_directory(self.settings) / "payload" / "config.json"
        payload.write_bytes(b'{"version": 6, "base_url": "manipulado"}')
        payload_before = sha256(payload)

        with self.assertRaises(RestoreError):
            apply_pending_restore(self.settings)

        self.assert_destinations_unchanged(before)
        self.assertEqual(sha256(payload), payload_before)
        self.assertTrue((restore_directory(self.settings) / "request.json").exists())

    def test_unresolved_sqlite_sidecar_blocks_the_restore(self):
        self.prepared()
        sidecar = Path(str(self.catalog_path) + "-wal")
        # Un programa externo con el catálogo en WAL deja -wal/-shm reales.
        connection = sqlite3.connect(self.catalog_path)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("BEGIN IMMEDIATE")
            before = self.current_hashes()
            self.assertTrue(sidecar.exists())
            with self.assertRaises(RestoreError) as caught:
                apply_pending_restore(self.settings)
            self.assertIn("auxiliar", str(caught.exception))
            self.assert_destinations_unchanged(before)
        finally:
            connection.execute("ROLLBACK")
            connection.close()

    def test_destinations_in_different_directories_work(self):
        self.write_state()
        backup = self.make_backup()
        other = self.root / "otro"
        other.mkdir()
        catalog_dest = other / "catalogo.sqlite3"
        shutil.copy2(self.catalog_path, catalog_dest)
        self.catalog_path.unlink()
        config_dest = self.profile / "otro-nombre.json"
        self.config_path.rename(config_dest)
        inspection = inspect_backup(backup.path, work_root=self.profile)
        prepare_restore(
            self.settings, inspection,
            config_path=config_dest, catalog_path=catalog_dest,
        )
        inspection.discard()

        outcome = apply_pending_restore(
            self.settings, config_path=config_dest, catalog_path=catalog_dest
        )

        self.assertEqual(outcome.state, "committed")
        self.assertEqual(sha256(config_dest), sha256(backup.path / "config.json"))
        self.assertEqual(sha256(catalog_dest), sha256(backup.path / "catalog.sqlite3"))

    def test_request_for_other_destinations_is_not_applied(self):
        self.prepared()
        before = self.current_hashes()
        with self.assertRaises(RestoreError) as caught:
            apply_pending_restore(
                self.settings, config_path=self.root / "ajeno.json"
            )
        self.assertIn("otros destinos", str(caught.exception))
        self.assert_destinations_unchanged(before)

    def test_failure_before_the_journal_keeps_the_request_and_no_changes(self):
        self.prepared()
        before = self.current_hashes()
        with mock.patch.object(
            restore, "_make_rollback", side_effect=OSError("sin espacio")
        ):
            with self.assertRaises(RestoreError):
                apply_pending_restore(self.settings)
        self.assert_destinations_unchanged(before)
        self.assertTrue((restore_directory(self.settings) / "request.json").exists())

    def test_injected_failures_at_each_journal_and_replacement_point_restore_originals(self):
        points = (
            "before_journal_applying",
            "journal_rollback_ready",
            "journal_applying",
            "before_replace_config",
            "after_replace_config",
            "before_replace_catalog",
            "after_replace_catalog",
            "verify_final",
            "before_journal_committed",
        )
        for point in points:
            with self.subTest(point=point):
                shutil.rmtree(restore_directory(self.settings), ignore_errors=True)
                for suffix in ("-wal", "-shm", "-journal"):
                    Path(str(self.catalog_path) + suffix).unlink(missing_ok=True)
                _backup, _request = self.prepared()
                before = self.current_hashes()

                def fault(name, point=point):
                    if name == point:
                        raise RuntimeError(f"fallo inyectado en {point}")

                outcome = apply_pending_restore(self.settings, fault=fault)

                self.assertEqual(outcome.state, "recovered", point)
                self.assert_destinations_unchanged(before)
                payload = restore_directory(self.settings) / "payload"
                self.assertTrue(payload.is_dir(), point)
                self.assertFalse((restore_directory(self.settings) / "journal.json").exists())
                self.assertIsNone(apply_pending_restore(self.settings))

    def test_failure_before_the_first_journal_keeps_the_request(self):
        self.prepared()
        before = self.current_hashes()

        def fault(name):
            if name == "before_journal_rollback_ready":
                raise RuntimeError("fallo antes del primer diario")

        with self.assertRaises(RestoreError):
            apply_pending_restore(self.settings, fault=fault)

        self.assert_destinations_unchanged(before)
        restore_dir = restore_directory(self.settings)
        self.assertTrue((restore_dir / "request.json").is_file())
        self.assertFalse((restore_dir / "journal.json").exists())

    def test_failure_after_commit_verifies_the_new_state(self):
        backup, _request = self.prepared()
        save_config(
            AppConfig(base_url="http://cambiada:8080", connection_mode="remote"),
            self.config_path,
        )
        before = self.current_hashes()

        def fault(name):
            if name == "journal_committed":
                raise RuntimeError("fallo tras confirmar")

        outcome = apply_pending_restore(self.settings, fault=fault)

        self.assertEqual(outcome.state, "committed")
        self.assertEqual(sha256(self.config_path), sha256(backup.path / "config.json"))
        self.assertNotEqual(sha256(self.config_path), before["config"])

    def test_recovery_failure_blocks_and_reports_paths(self):
        self.prepared()
        restore_dir = restore_directory(self.settings)

        def fault(name):
            if name == "after_replace_config":
                (restore_dir / "rollback" / "config.json.prev").write_bytes(b"roto")
                raise RuntimeError("fallo con copia previa ilegible")

        with self.assertRaises(RestoreRecoveryError) as caught:
            apply_pending_restore(self.settings, fault=fault)

        error = caught.exception
        self.assertEqual(error.restore_dir, restore_dir)
        self.assertEqual(error.rollback_dir, restore_dir / "rollback")
        self.assertTrue((restore_dir / "journal.json").exists())
        self.assertIn("copia previa", str(error).lower())

    def test_injected_copy_error_restores_and_keeps_the_prepared_copy_intact(self):
        self.prepared()
        before = self.current_hashes()
        payload_config = restore_directory(self.settings) / "payload" / "config.json"
        payload_hash = sha256(payload_config)

        with mock.patch.object(
            restore, "_replace_from_payload", side_effect=OSError("sin espacio")
        ):
            outcome = apply_pending_restore(self.settings)

        self.assertEqual(outcome.state, "recovered")
        self.assert_destinations_unchanged(before)
        self.assertEqual(sha256(payload_config), payload_hash)


class ReviewFixTests(RestoreBase):
    """Defectos de restauración detectados en revisión.

    Cada prueba fija una garantía: cancelar no miente, la limpieza no destruye
    recuperación, no se borra un rollback huérfano, los sidecars no se tocan a
    ciegas, la confirmación parcial es parcial y no se cambian permisos ajenos.
    """

    def prepared(self):
        self.write_state()
        backup = self.make_backup()
        inspection = inspect_backup(backup.path, work_root=self.profile)
        prepare_restore(self.settings, inspection)
        inspection.discard()
        return backup

    def test_cancel_does_not_claim_success_when_the_request_cannot_be_withdrawn(self):
        self.prepared()
        restore_dir = restore_directory(self.settings)
        with mock.patch.object(
            Path, "unlink", side_effect=PermissionError("bloqueado")
        ), mock.patch.object(
            restore.os, "replace", side_effect=PermissionError("sin permiso")
        ):
            with self.assertRaises(RestoreError) as caught:
                cancel_pending_restore(self.settings)

        self.assertIn("sigue pendiente", str(caught.exception))
        self.assertTrue((restore_dir / "request.json").is_file())
        self.assertIsNotNone(pending_restore(self.settings))

    def test_cancel_withdraws_the_request_by_moving_it_aside_when_entries_block_deletion(
        self,
    ):
        self.prepared()
        restore_dir = restore_directory(self.settings)
        request = restore_dir / "request.json"
        real_unlink = Path.unlink

        def deny(self, *args, **kwargs):
            if self == request:
                raise PermissionError("bloqueado por otro programa")
            return real_unlink(self, *args, **kwargs)

        with mock.patch.object(Path, "unlink", deny):
            self.assertTrue(cancel_pending_restore(self.settings))

        self.assertFalse(restore_dir.exists())
        self.assertIsNone(pending_restore(self.settings))

    def test_cancel_never_deletes_an_orphan_rollback_without_a_journal(self):
        self.prepared()
        restore_dir = restore_directory(self.settings)
        (restore_dir / "rollback").mkdir()
        previous = restore_dir / "rollback" / "config.json.prev"
        previous.write_bytes(b"estado anterior")

        self.assertTrue(cancel_pending_restore(self.settings))

        self.assertIsNone(pending_restore(self.settings))
        preserved = [
            path
            for path in self.root.rglob("config.json.prev")
            if path.read_bytes() == b"estado anterior"
        ]
        self.assertTrue(preserved, "la copia previa debe conservarse")

    def test_cleanup_failure_fails_closed_and_is_retried_on_the_next_start(
        self,
    ):
        self.write_state()
        original_config = self.config_path.read_bytes()
        backup = self.make_backup()
        inspection = inspect_backup(backup.path, work_root=self.profile)
        prepare_restore(self.settings, inspection)
        inspection.discard()
        restore_dir = restore_directory(self.settings)
        real_unlink = Path.unlink

        def deny(self, *args, **kwargs):
            if self.name == "request.json":
                raise PermissionError("bloqueado por otro programa")
            return real_unlink(self, *args, **kwargs)

        with mock.patch.object(Path, "unlink", deny):
            with self.assertRaises(RestoreRecoveryError) as caught:
                apply_pending_restore(self.settings)

        # No se abre la ventana con restos: se falla cerrado conservando todo.
        self.assertIn("no se abre", str(caught.exception))
        self.assertTrue((restore_dir / "request.json").is_file())
        self.assertTrue((restore_dir / "journal.json").is_file())
        self.assertTrue((restore_dir / "payload").is_dir())
        self.assertEqual(
            (restore_dir / "rollback" / "config.json.prev").read_bytes(),
            original_config,
        )

        second = apply_pending_restore(self.settings)

        self.assertEqual(second.state, "committed")
        self.assertFalse((restore_dir / "request.json").exists())
        self.assertFalse((restore_dir / "journal.json").exists())
        self.assertFalse((restore_dir / "payload").exists())
        self.assertEqual(
            (restore_dir / "rollback" / "config.json.prev").read_bytes(),
            original_config,
        )
        self.assertEqual(
            sha256(self.config_path), sha256(backup.path / "config.json")
        )

    def test_orphan_rollback_without_a_journal_blocks_apply_and_is_preserved(self):
        self.prepared()
        restore_dir = restore_directory(self.settings)
        before = self.current_hashes()
        (restore_dir / "rollback").mkdir()
        previous = restore_dir / "rollback" / "config.json.prev"
        previous.write_bytes(b"estado anterior")

        with self.assertRaises(RestoreRecoveryError) as caught:
            apply_pending_restore(self.settings)

        self.assertIn("diario", str(caught.exception))
        self.assertEqual(caught.exception.rollback_dir, restore_dir / "rollback")
        self.assertEqual(previous.read_bytes(), b"estado anterior")
        self.assertTrue((restore_dir / "request.json").is_file())
        self.assert_destinations_unchanged(before)

    def test_partial_restore_reports_only_the_destination_it_replaces(self):
        self.write_state()
        only_config = self.root / "solo-config"
        only_config.mkdir()
        backup = create_backup(only_config, config_path=self.config_path).path
        inspection = inspect_backup(backup, work_root=self.profile)
        prepare_restore(self.settings, inspection)
        inspection.discard()

        outcome = apply_pending_restore(self.settings)

        assert outcome is not None
        self.assertEqual(outcome.state, "committed")
        self.assertEqual(outcome.destinations, {"config": self.config_path})
        expected_message = "\n".join((
            "Restauración aplicada y verificada.",
            "",
            "Copia previa conservada en:",
            str(outcome.rollback_path),
            "",
            "Ningún dato del servidor ha sido modificado.",
        ))
        self.assertEqual(outcome.message(), expected_message)
        result = json.loads(
            (restore_directory(self.settings) / "result.json").read_text()
        )
        self.assertEqual(result["destinations"], {"config": str(self.config_path)})

    def test_catalog_only_restore_reports_only_the_catalog(self):
        self.write_state()
        only_catalog = self.root / "solo-catalogo"
        only_catalog.mkdir()
        backup = create_backup(only_catalog, catalog_path=self.catalog_path).path
        inspection = inspect_backup(backup, work_root=self.profile)
        prepare_restore(self.settings, inspection)
        inspection.discard()

        outcome = apply_pending_restore(self.settings)

        self.assertEqual(outcome.destinations, {"catalog": self.catalog_path})
        self.assertNotIn(str(self.config_path), outcome.message())

    def test_prepare_does_not_change_permissions_of_the_shared_profile_folder(self):
        if os.name == "nt":
            self.skipTest("permisos POSIX")
        import stat

        self.write_state()
        backup = self.make_backup()
        inspection = inspect_backup(backup.path, work_root=self.root)
        os.chmod(self.profile, 0o755)

        prepare_restore(self.settings, inspection)
        inspection.discard()

        self.assertEqual(stat.S_IMODE(self.profile.stat().st_mode), 0o755)
        self.assertEqual(
            stat.S_IMODE(restore_directory(self.settings).stat().st_mode), 0o700
        )

    def test_cancel_is_possible_while_a_sqlite_sidecar_exists(self):
        self.prepared()
        sidecar = Path(str(self.catalog_path) + "-wal")
        sidecar.write_bytes(b"lectura externa")

        self.assertTrue(cancel_pending_restore(self.settings))

        self.assertIsNone(pending_restore(self.settings))
        self.assertEqual(sidecar.read_bytes(), b"lectura externa")


CHILD = textwrap.dedent(
    """
    import os
    import sys

    from qbt.restore import apply_pending_restore

    settings = sys.argv[1]
    point = sys.argv[2]

    def fault(name):
        if name == point:
            os._exit(9)

    outcome = apply_pending_restore(settings, fault=fault)
    print("OUTCOME", outcome.state if outcome is not None else "none", flush=True)
    """
)


class CrashRecoveryTests(RestoreBase):
    def child(self, point="after_replace_config"):
        env = dict(os.environ)
        env["PYTHONPATH"] = (
            str(Path(__file__).resolve().parents[1] / "src")
            + os.pathsep + env.get("PYTHONPATH", "")
        )
        return subprocess.Popen(
            [sys.executable, "-c", CHILD, str(self.settings), point],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )

    def prepare(self):
        # La copia viene de otro equipo: sus datos difieren de los locales.
        # Si el respaldo se creara del mismo estado que el destino, sustituir
        # sería un no-op (huella original == huella preparada), la recuperación
        # no tendría nada que revertir y los puntos de fallo de la recuperación
        # nunca se alcanzarían.
        self.write_state(rows=5, sends=2, url="http://192.168.0.90:8080")
        backup = self.make_backup()
        self.write_state(rows=3, sends=2)
        inspection = inspect_backup(backup.path, work_root=self.profile)
        prepare_restore(self.settings, inspection)
        inspection.discard()
        return backup

    def test_abrupt_process_death_is_recovered_on_the_next_start(self):
        backup = self.prepare()
        before = self.current_hashes()

        process = self.child()
        _out, err = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 9, err)
        # El diario quedó en «applying» con la configuración ya sustituida.
        self.assertTrue((restore_directory(self.settings) / "journal.json").exists())
        self.assertEqual(sha256(self.config_path), sha256(backup.path / "config.json"))
        self.assertNotEqual(sha256(self.config_path), before["config"])

        outcome = apply_pending_restore(self.settings)

        self.assertEqual(outcome.state, "recovered")
        self.assert_destinations_unchanged(before)
        self.assertFalse((restore_directory(self.settings) / "journal.json").exists())
        payload = restore_directory(self.settings) / "payload"
        self.assertEqual(sha256(payload / "config.json"), sha256(backup.path / "config.json"))

    def test_two_recoveries_are_idempotent_and_a_broken_one_can_be_retried(self):
        backup = self.prepare()
        before = self.current_hashes()
        process = self.child()
        process.communicate(timeout=60)
        self.assertEqual(process.returncode, 9)
        # El hijo murió justo después de sustituir la configuración: el destino
        # ya tiene el contenido preparado y el diario sigue en «applying».
        self.assertEqual(sha256(self.config_path), sha256(backup.path / "config.json"))
        self.assertNotEqual(sha256(self.config_path), before["config"])
        journal = restore_directory(self.settings) / "journal.json"
        self.assertEqual(json.loads(journal.read_text())["state"], "applying")

        def fault(name):
            if name == "recovery_after_restore_config":
                raise RuntimeError("interrupción durante la recuperación")

        with self.assertRaises(RestoreRecoveryError) as caught:
            recover_interrupted_restore(self.settings, fault=fault)
        self.assertIn("interrupción durante la recuperación", str(caught.exception))
        self.assertTrue(journal.exists())
        self.assertEqual(json.loads(journal.read_text())["state"], "applying")
        # La recuperación interrumpida sí devolvió la configuración original;
        # el reintento solo tiene que verificar y cerrar el diario sin volver a
        # escribir destinos.
        self.assertEqual(sha256(self.config_path), before["config"])

        outcome = apply_pending_restore(self.settings)
        self.assertEqual(outcome.state, "recovered")
        self.assert_destinations_unchanged(before)
        self.assertFalse(journal.exists())

        self.assertIsNone(apply_pending_restore(self.settings))
        self.assert_destinations_unchanged(before)

    def test_recovery_refuses_to_write_with_sqlite_sidecars_and_preserves_everything(
        self,
    ):
        self.prepare()
        before = self.current_hashes()
        process = self.child()
        process.communicate(timeout=60)
        self.assertEqual(process.returncode, 9)
        restore_dir = restore_directory(self.settings)
        journal = (restore_dir / "journal.json").read_bytes()
        sidecar = Path(str(self.catalog_path) + "-wal")
        sidecar.write_bytes(b"lectura externa")

        with self.assertRaises(RestoreRecoveryError) as caught:
            recover_interrupted_restore(self.settings)

        self.assertIn("auxiliar", str(caught.exception))
        self.assertTrue((restore_dir / "journal.json").is_file())
        self.assertEqual((restore_dir / "journal.json").read_bytes(), journal)
        self.assertTrue((restore_dir / "rollback" / "catalog.sqlite3.prev").is_file())
        self.assertEqual(sidecar.read_bytes(), b"lectura externa")

        sidecar.unlink()
        outcome = recover_interrupted_restore(self.settings)

        self.assertEqual(outcome.state, "recovered")
        self.assert_destinations_unchanged(before)

    def test_crash_after_the_commit_is_verified_on_the_next_start(self):
        self.prepare()
        process = self.child("journal_committed")
        out, err = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 9, err)

        outcome = apply_pending_restore(self.settings)

        self.assertEqual(outcome.state, "committed")
        result = json.loads(
            (restore_directory(self.settings) / "result.json").read_text()
        )
        self.assertEqual(result["state"], "committed")
        self.assertIsNone(apply_pending_restore(self.settings))



class CrashRaceTests(RestoreBase):
    """Carreras de la segunda revisión: nada ajeno se borra ni se revierte.

    Cada prueba reproduce primero el defecto con un proceso hijo que muere en
    un punto concreto del diario. Después comprueba la garantía: rollback_ready
    no toca destinos, applying comprueba huellas antes de escribir, la
    transición terminal es durable antes de limpiar y una limpieza fallida no
    vuelve a revertir cambios posteriores.
    """

    def child(self, point):
        env = dict(os.environ)
        env["PYTHONPATH"] = (
            str(Path(__file__).resolve().parents[1] / "src")
            + os.pathsep + env.get("PYTHONPATH", "")
        )
        return subprocess.Popen(
            [sys.executable, "-c", CHILD, str(self.settings), point],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )

    def prepare_full(self):
        self.write_state()
        backup = self.make_backup()
        inspection = inspect_backup(backup.path, work_root=self.profile)
        prepare_restore(self.settings, inspection)
        inspection.discard()
        return backup

    def prepare_config_only(self):
        self.write_state()
        only_config = self.root / "solo-config"
        only_config.mkdir()
        backup = create_backup(only_config, config_path=self.config_path).path
        inspection = inspect_backup(backup, work_root=self.profile)
        prepare_restore(self.settings, inspection)
        inspection.discard()
        return backup

    def crash_at(self, point):
        process = self.child(point)
        _out, err = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 9, err)
        return restore_directory(self.settings)

    @staticmethod
    def deny_request_unlink():
        real_unlink = Path.unlink

        def deny(self, *args, **kwargs):
            if self.name == "request.json":
                raise PermissionError("bloqueado por otro programa")
            return real_unlink(self, *args, **kwargs)

        return mock.patch.object(Path, "unlink", deny)

    def test_rollback_ready_recovery_leaves_external_files_untouched(self):
        self.write_state()
        backup = self.make_backup()
        self.catalog_path.unlink()  # existed=False en la copia previa
        inspection = inspect_backup(backup.path, work_root=self.profile)
        prepare_restore(self.settings, inspection)
        inspection.discard()
        self.crash_at("journal_rollback_ready")

        external_config = self.valid_config_bytes()
        self.config_path.write_bytes(external_config)
        foreign_catalog = b"catalogo creado por otro programa"
        self.catalog_path.write_bytes(foreign_catalog)

        outcome = apply_pending_restore(self.settings)

        self.assertEqual(outcome.state, "recovered")
        self.assertEqual(self.config_path.read_bytes(), external_config)
        self.assertEqual(self.catalog_path.read_bytes(), foreign_catalog)
        self.assertFalse(
            (restore_directory(self.settings) / "journal.json").exists()
        )

    def test_applying_recovery_refuses_an_external_change_before_writing(self):
        self.prepare_full()
        self.crash_at("after_replace_config")
        foreign = b"cambio externo del catalogo"
        self.catalog_path.write_bytes(foreign)
        config_after_crash = self.config_path.read_bytes()

        with self.assertRaises(RestoreRecoveryError) as caught:
            apply_pending_restore(self.settings)

        self.assertIn("fuera de esta restauración", str(caught.exception))
        self.assertEqual(self.catalog_path.read_bytes(), foreign)
        self.assertEqual(self.config_path.read_bytes(), config_after_crash)
        self.assertTrue(
            (restore_directory(self.settings) / "journal.json").is_file()
        )

    def test_applying_recovery_keeps_a_foreign_file_in_an_absent_destination(self):
        self.write_state()
        backup = self.make_backup()
        self.catalog_path.unlink()
        inspection = inspect_backup(backup.path, work_root=self.profile)
        prepare_restore(self.settings, inspection)
        inspection.discard()
        self.crash_at("before_replace_catalog")
        foreign = b"archivo ajeno en un destino que no existia"
        self.catalog_path.write_bytes(foreign)
        config_after_crash = self.config_path.read_bytes()

        with self.assertRaises(RestoreRecoveryError):
            apply_pending_restore(self.settings)

        self.assertEqual(self.catalog_path.read_bytes(), foreign)
        self.assertEqual(self.config_path.read_bytes(), config_after_crash)

    def test_recovery_cleanup_failure_does_not_reapply_after_later_changes(self):
        self.prepare_full()
        self.crash_at("after_replace_config")
        restore_dir = restore_directory(self.settings)

        with self.deny_request_unlink():
            with self.assertRaises(RestoreRecoveryError) as caught:
                apply_pending_restore(self.settings)

        self.assertIn("no se abre", str(caught.exception))
        journal = json.loads((restore_dir / "journal.json").read_text())
        self.assertEqual(journal["state"], "recovered")
        self.assertTrue((restore_dir / "request.json").is_file())

        changed = self.valid_config_bytes()
        self.config_path.write_bytes(changed)

        second = apply_pending_restore(self.settings)

        self.assertEqual(second.state, "recovered")
        self.assertEqual(self.config_path.read_bytes(), changed)
        self.assertFalse((restore_dir / "journal.json").exists())

    def test_committed_residual_does_not_block_after_later_changes(self):
        self.prepare_full()
        restore_dir = restore_directory(self.settings)

        with self.deny_request_unlink():
            with self.assertRaises(RestoreRecoveryError) as caught:
                apply_pending_restore(self.settings)

        self.assertIn("no se abre", str(caught.exception))
        self.assertTrue((restore_dir / "journal.json").is_file())
        self.assertTrue((restore_dir / "request.json").is_file())
        self.assertIsNone(pending_restore(self.settings))

        changed = self.valid_config_bytes()
        self.config_path.write_bytes(changed)

        second = apply_pending_restore(self.settings)

        self.assertEqual(second.state, "committed")
        self.assertEqual(self.config_path.read_bytes(), changed)
        self.assertFalse((restore_dir / "journal.json").exists())
        self.assertFalse((restore_dir / "request.json").exists())

    def test_new_restore_can_be_prepared_after_a_terminal_residual(self):
        backup = self.prepare_full()
        restore_dir = restore_directory(self.settings)

        with self.deny_request_unlink():
            with self.assertRaises(RestoreRecoveryError):
                apply_pending_restore(self.settings)

        self.assertTrue((restore_dir / "request.json").is_file())

        inspection = inspect_backup(backup.path, work_root=self.profile)
        request = prepare_restore(self.settings, inspection)
        inspection.discard()

        self.assertEqual(request.names, ("config.json", "catalog.sqlite3"))
        self.assertTrue((restore_dir / "request.json").is_file())
        moved = list(self.profile.glob(".qbt-elrocho-restore-anterior-*"))
        self.assertEqual(len(moved), 1)
        self.assertTrue((moved[0] / "journal.json").is_file())
        self.assertTrue((moved[0] / "request.json").is_file())
        journal = json.loads((moved[0] / "journal.json").read_text())
        self.assertEqual(journal["state"], "committed")

    def test_orphan_verify_temporary_does_not_block(self):
        self.prepare_full()
        payload = restore_directory(self.settings) / "payload"
        (payload / "config.json.verify").write_bytes(b"resto")
        (payload / "catalog.sqlite3.verify").write_bytes(b"resto")

        outcome = apply_pending_restore(self.settings)

        self.assertEqual(outcome.state, "committed")
        self.assertFalse(payload.exists())

    def test_partial_restore_does_not_check_the_excluded_catalog(self):
        self.write_state()
        only_config = self.root / "solo-config"
        only_config.mkdir()
        backup = create_backup(only_config, config_path=self.config_path).path
        inspection = inspect_backup(backup, work_root=self.profile)
        prepare_restore(self.settings, inspection)
        inspection.discard()
        catalog_before = sha256(self.catalog_path)
        sidecar = Path(str(self.catalog_path) + "-wal")
        sidecar.write_bytes(b"lectura externa")

        outcome = apply_pending_restore(self.settings)

        self.assertEqual(outcome.state, "committed")
        self.assertEqual(sha256(self.catalog_path), catalog_before)
        self.assertEqual(sidecar.read_bytes(), b"lectura externa")

    def test_partial_recovery_checks_only_the_included_destination(self):
        self.prepare_config_only()
        original_config = self.config_path.read_bytes()
        self.crash_at("after_replace_config")
        sidecar = Path(str(self.catalog_path) + "-wal")
        sidecar.write_bytes(b"lectura externa")

        outcome = recover_interrupted_restore(self.settings)

        self.assertEqual(outcome.state, "recovered")
        self.assertEqual(self.config_path.read_bytes(), original_config)
        self.assertEqual(sidecar.read_bytes(), b"lectura externa")
        self.assertFalse(
            (restore_directory(self.settings) / "journal.json").exists()
        )

    def test_partial_recovery_ignores_a_destination_outside_the_copy(self):
        self.prepare_config_only()
        original_config = self.config_path.read_bytes()
        self.crash_at("after_replace_config")
        other = self.root / "otro-catalogo.sqlite3"

        outcome = recover_interrupted_restore(self.settings, catalog_path=other)

        self.assertEqual(outcome.state, "recovered")
        self.assertEqual(self.config_path.read_bytes(), original_config)
        self.assertFalse(other.exists())

    def test_messages_offer_a_mechanism_that_works_at_startup(self):
        self.prepare_full()
        with self.assertRaises(RestoreError) as caught:
            apply_pending_restore(
                self.settings, config_path=self.root / "otro.json"
            )
        text = str(caught.exception)
        self.assertIn("python -m qbt.restore", text)
        self.assertNotIn("desde la configuración", text)

    def test_orphan_rollback_message_does_not_rely_on_the_window(self):
        self.prepare_full()
        (restore_directory(self.settings) / "rollback").mkdir()
        with self.assertRaises(RestoreRecoveryError) as caught:
            apply_pending_restore(self.settings)
        text = str(caught.exception)
        self.assertIn("python -m qbt.restore", text)
        self.assertNotIn("desde la configuración", text)


class RestoreCliTests(RestoreBase):
    """Mecanismo seguro cuando la ventana no puede abrirse."""

    def run_module(self, *args):
        env = dict(os.environ)
        env["PYTHONPATH"] = (
            str(Path(__file__).resolve().parents[1] / "src")
            + os.pathsep + env.get("PYTHONPATH", "")
        )
        return subprocess.run(
            [sys.executable, "-m", "qbt.restore", *args],
            capture_output=True, text=True, timeout=120, env=env,
        )

    def prepared(self):
        self.write_state()
        backup = self.make_backup()
        inspection = inspect_backup(backup.path, work_root=self.profile)
        prepare_restore(self.settings, inspection)
        inspection.discard()
        return backup

    def test_status_is_read_only_and_reports_the_request(self):
        self.prepared()
        restore_dir = restore_directory(self.settings)
        before = snapshot(restore_dir)

        result = self.run_module("status", str(self.settings))

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Solicitud: prepared", result.stdout)
        self.assertEqual(snapshot(restore_dir), before)

    def test_cancel_with_a_journal_refuses_and_points_to_abandon(self):
        self.prepared()
        restore_dir = restore_directory(self.settings)
        (restore_dir / "journal.json").write_bytes(b"{}")

        result = self.run_module("cancel", str(self.settings))

        self.assertEqual(result.returncode, 1)
        self.assertIn("abandon", (result.stdout + result.stderr).lower())
        self.assertTrue((restore_dir / "request.json").is_file())

    def test_abandon_moves_the_folder_aside_without_deleting(self):
        self.prepared()
        restore_dir = restore_directory(self.settings)
        before = self.current_hashes()

        result = self.run_module("abandon", str(self.settings))

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(restore_dir.exists())
        moved = list(self.profile.glob(".qbt-elrocho-restore-abandonada-*"))
        self.assertEqual(len(moved), 1)
        self.assertTrue((moved[0] / "request.json").is_file())
        self.assertTrue((moved[0] / "payload" / "config.json").is_file())
        self.assert_destinations_unchanged(before)

    def test_abandon_refuses_while_the_app_holds_the_instance_lock(self):
        self.prepared()
        from qbt.instance_lock import InstanceLock, instance_lock_path

        lock = InstanceLock(instance_lock_path(self.settings))
        lock.acquire()
        self.addCleanup(lock.release)

        result = self.run_module("abandon", str(self.settings))

        self.assertEqual(result.returncode, 1)
        self.assertTrue(restore_directory(self.settings).exists())

if __name__ == "__main__":
    unittest.main()
