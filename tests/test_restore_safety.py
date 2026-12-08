"""Seguridad de restauración: copia previa validada, instantánea y sidecars.

Estas pruebas fijan los defectos detectados en revisión sin tocar
``tests/test_restore.py`` (editado en paralelo por otro agente):

* la copia previa del catálogo ya no es una copia cruda: se fotografía con la
  API de SQLite (incluye transacciones confirmadas en el WAL) y se valida;
* una configuración o un catálogo actuales ilegibles no se pisan;
* un sidecar que aparece después de la comprobación inicial detiene la
  restauración antes de sustituir nada;
* la recuperación no vuelve a escribir una copia previa inválida y, si hay un
  WAL ajeno, restaura lo independiente y falla cerrado avisando de la mezcla;
* la solicitud publica el payload con fsync;
* la ventana de arranque ofrece apartar la restauración sin depender de Python;
* mientras hay una restauración pendiente, la interfaz no escribe el catálogo.
"""

import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from qbt import restore
from qbt.backup import create_backup
from qbt.catalog import Catalog, LocalRecord
from qbt.config import AppConfig, save as save_config
from qbt.restore import (
    PreviousDataError,
    RestoreError,
    RestoreRecoveryError,
    apply_pending_restore,
    cancel_pending_restore,
    inspect_backup,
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


class RestoreSafetyBase(unittest.TestCase):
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

    def prepared(self):
        self.write_state()
        backup = self.make_backup()
        inspection = inspect_backup(backup.path, work_root=self.profile)
        prepare_restore(self.settings, inspection)
        inspection.discard()
        return backup

    def hashes(self):
        return {
            "config": sha256(self.config_path),
            "catalog": sha256(self.catalog_path),
        }


class RollbackSnapshotTests(RestoreSafetyBase):
    def test_previous_catalog_is_a_validated_snapshot_without_sidecars(self):
        self.write_state(rows=3)
        backup = self.make_backup()
        inspection = inspect_backup(backup.path, work_root=self.profile)
        prepare_restore(self.settings, inspection)
        inspection.discard()

        outcome = apply_pending_restore(self.settings)

        self.assertEqual(outcome.state, "committed")
        previous = outcome.rollback_path / "catalog.sqlite3.prev"
        self.assertTrue(previous.is_file())
        with closing(
            sqlite3.connect(f"file:{previous}?mode=ro", uri=True)
        ) as connection:
            self.assertEqual(
                connection.execute("PRAGMA integrity_check").fetchone()[0], "ok"
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM records").fetchone()[0], 3
            )
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone()[0], "delete"
            )
        for suffix in ("-wal", "-shm", "-journal"):
            self.assertFalse(Path(str(previous) + suffix).exists(), suffix)

    def test_snapshot_includes_committed_rows_that_live_only_in_the_wal(self):
        self.write_state(rows=2)
        connection = sqlite3.connect(self.catalog_path)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                "INSERT INTO records (source, info_hash_v1, info_hash_v2, kind,"
                " title, season, quality, confidence, destination, included,"
                " error, server) VALUES ('wal.torrent', ?, NULL, 'Serie', 'T',"
                " 1, '1080p', 'alta', '/d', 1, '', '')",
                ("b" * 40,),
            )
            connection.commit()
            self.assertTrue(Path(str(self.catalog_path) + "-wal").exists())

            target = self.root / "instantanea.sqlite3"
            restore._snapshot_catalog(self.catalog_path, target)

            with closing(
                sqlite3.connect(f"file:{target}?mode=ro", uri=True)
            ) as snapshot:
                rows = [
                    row[0]
                    for row in snapshot.execute(
                        "SELECT source FROM records ORDER BY source"
                    )
                ]
                self.assertEqual(
                    rows, ["peli-0.torrent", "peli-1.torrent", "wal.torrent"]
                )
                self.assertEqual(
                    snapshot.execute("PRAGMA integrity_check").fetchone()[0], "ok"
                )
            for suffix in ("-wal", "-shm", "-journal"):
                self.assertFalse(Path(str(target) + suffix).exists(), suffix)
        finally:
            connection.close()


class SidecarGuardTests(RestoreSafetyBase):
    def test_sidecar_appearing_after_the_last_check_aborts_before_writing(self):
        self.prepared()
        before = self.hashes()
        restore_dir = restore_directory(self.settings)
        catalog = self.catalog_path
        live = {}

        real_verify = restore._verify_payload

        def open_wal_after_check(restore_path, components):
            # Programa externo: abre el catálogo y confirma filas DESPUÉS de la
            # comprobación inicial y antes de la copia previa.
            connection = sqlite3.connect(catalog)
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT INTO records (source, info_hash_v1, info_hash_v2, kind,"
                " title, season, quality, confidence, destination, included,"
                " error, server) VALUES ('externa.torrent', ?, NULL, 'Serie',"
                " 'T', 1, '1080p', 'alta', '/d', 1, '', '')",
                ("c" * 40,),
            )
            connection.commit()
            live["connection"] = connection
            # Lo que el programa externo dejó en disco tras su confirmación.
            live["catalog_after_write"] = sha256(catalog)
            return real_verify(restore_path, components)

        with mock.patch.object(
            restore, "_verify_payload", open_wal_after_check
        ):
            with self.assertRaises(RestoreError) as caught:
                apply_pending_restore(self.settings)

        self.assertIn("auxiliar", str(caught.exception))
        # La restauración no sustituyó ni perdió los datos del escritor
        # externo: el catálogo sigue exactamente como lo dejó.
        self.assertEqual(sha256(self.catalog_path), live["catalog_after_write"])
        self.assertEqual(sha256(self.config_path), before["config"])
        with closing(
            sqlite3.connect(f"file:{catalog}?mode=ro", uri=True)
        ) as check:
            rows = {
                row[0]
                for row in check.execute("SELECT source FROM records")
            }
        self.assertIn("externa.torrent", rows)
        self.assertTrue((restore_dir / "request.json").is_file())
        self.assertFalse((restore_dir / "journal.json").exists())
        # No queda un rollback huérfano creado por el intento abortado.
        self.assertFalse((restore_dir / "rollback").exists())
        live["connection"].close()
        live.clear()


class PreviousDataValidationTests(RestoreSafetyBase):
    def test_invalid_live_config_is_preserved_and_the_restore_aborts(self):
        self.prepared()
        broken = b"{no es json"
        self.config_path.write_bytes(broken)
        restore_dir = restore_directory(self.settings)

        with self.assertRaises(PreviousDataError) as caught:
            apply_pending_restore(self.settings)

        self.assertIn("conserva", str(caught.exception))
        self.assertEqual(self.config_path.read_bytes(), broken)
        self.assertTrue((restore_dir / "request.json").is_file())
        self.assertFalse((restore_dir / "journal.json").exists())
        self.assertFalse((restore_dir / "rollback").exists())

    def test_invalid_live_catalog_is_preserved_and_the_restore_aborts(self):
        self.prepared()
        broken = b"no es una base sqlite"
        self.catalog_path.write_bytes(broken)
        restore_dir = restore_directory(self.settings)

        with self.assertRaises(PreviousDataError) as caught:
            apply_pending_restore(self.settings)

        self.assertIn("conserva", str(caught.exception))
        self.assertEqual(self.catalog_path.read_bytes(), broken)
        self.assertTrue((restore_dir / "request.json").is_file())
        self.assertFalse((restore_dir / "journal.json").exists())
        self.assertFalse((restore_dir / "rollback").exists())


class RecoverySafetyTests(RestoreSafetyBase):
    def test_recovery_refuses_to_write_an_invalid_previous_config(self):
        self.write_state()
        backup = self.make_backup()
        inspection = inspect_backup(backup.path, work_root=self.profile)
        prepare_restore(self.settings, inspection)
        inspection.discard()
        restore_dir = restore_directory(self.settings)
        rollback = restore_dir / "rollback"

        def fault(name):
            if name == "after_replace_config":
                broken = b"{no es json"
                (rollback / "config.json.prev").write_bytes(broken)
                metadata_path = rollback / "metadata.json"
                metadata = json.loads(metadata_path.read_text())
                entry = metadata["components"]["config.json"]
                entry["bytes"] = len(broken)
                entry["sha256"] = hashlib.sha256(broken).hexdigest()
                entry["backup_bytes"] = len(broken)
                entry["backup_sha256"] = hashlib.sha256(broken).hexdigest()
                metadata_path.write_text(json.dumps(metadata))
                raise RuntimeError("fallo con copia previa inválida")

        with self.assertRaises(RestoreRecoveryError) as caught:
            apply_pending_restore(self.settings, fault=fault)

        self.assertIn("no es válida", str(caught.exception))
        # No se escribe la copia previa inválida: el destino conserva lo que ya
        # había tras la sustitución interrumpida.
        self.assertEqual(
            sha256(self.config_path), sha256(backup.path / "config.json")
        )
        self.assertEqual(
            (rollback / "config.json.prev").read_bytes(), b"{no es json"
        )
        self.assertTrue((restore_dir / "journal.json").is_file())

    def test_sidecar_blocks_only_the_catalog_and_config_is_recovered(self):
        self.write_state()
        backup = self.make_backup()
        inspection = inspect_backup(backup.path, work_root=self.profile)
        prepare_restore(self.settings, inspection)
        inspection.discard()
        restore_dir = restore_directory(self.settings)
        before = self.hashes()
        original_config = self.config_path.read_bytes()
        sidecar = Path(str(self.catalog_path) + "-wal")

        def fault(name):
            if name == "after_replace_config":
                # Un programa externo deja un WAL justo después de sustituir la
                # configuración: la recuperación no puede tocar el catálogo.
                sidecar.write_bytes(b"lectura externa")
                raise RuntimeError("interrupción tras sustituir la configuración")

        with self.assertRaises(RestoreRecoveryError):
            apply_pending_restore(self.settings, fault=fault)

        # La recuperación interna ya restauró la configuración (destino
        # independiente) y falló cerrado por el catálogo.
        self.assertEqual(self.config_path.read_bytes(), original_config)

        with self.assertRaises(RestoreRecoveryError) as caught:
            recover_interrupted_restore(self.settings)

        self.assertIn("mezcla", str(caught.exception))
        # La configuración es independiente: se restauró y verificó.
        self.assertEqual(self.config_path.read_bytes(), original_config)
        # El catálogo no se toca mientras el sidecar exista.
        self.assertEqual(sha256(self.catalog_path), before["catalog"])
        self.assertTrue((restore_dir / "journal.json").is_file())

        sidecar.unlink()
        outcome = recover_interrupted_restore(self.settings)

        self.assertEqual(outcome.state, "recovered")
        self.assertEqual(self.hashes(), before)
        self.assertFalse((restore_dir / "journal.json").exists())
        self.assertEqual(self.config_path.read_bytes(), original_config)


class PrepareDurabilityTests(RestoreSafetyBase):
    def test_prepare_fsyncs_the_payload_directory_before_publishing(self):
        self.write_state()
        backup = self.make_backup()
        inspection = inspect_backup(backup.path, work_root=self.profile)
        calls = []
        real = restore._fsync_directory

        def record_sync(path):
            calls.append(Path(path))
            return real(path)

        with mock.patch.object(restore, "_fsync_directory", record_sync):
            prepare_restore(self.settings, inspection)
        inspection.discard()

        self.assertTrue(
            any(path.name == "payload" for path in calls),
            [str(path) for path in calls],
        )


class GuiRecoveryTests(RestoreSafetyBase):
    """La versión empaquetada no tiene ``python -m qbt.restore``."""

    class Lock:
        def __init__(self, released):
            self.released = released

        def acquire(self):
            pass

        def release(self):
            self.released.append(True)

    class Settings:
        def __init__(self, path):
            self.path = path

        def fileName(self):
            return str(self.path)

    class Notify:
        def __init__(self, answer=True):
            self.answer = answer
            self.offers = []
            self.criticals = []
            self.informations = []

        def warning(self, *args):
            pass

        def information(self, title, text):
            self.informations.append(text)

        def critical(self, title, text):
            self.criticals.append(text)

        def offer_restore_recovery(self, title, text):
            self.offers.append(text)
            return self.answer

    class Window:
        def show(self):
            pass

        def startup_query(self):
            pass

    def make_restore_dir(self):
        restore_dir = restore_directory(self.settings)
        restore_dir.mkdir()
        (restore_dir / "request.json").write_text("{}")
        return restore_dir

    def run_startup(self, notify, *, window_factory=None):
        from qbt.app import _run_under_instance_lock

        released = []
        code = _run_under_instance_lock(
            self.Settings(self.settings),
            notify=notify,
            lock_factory=lambda path: self.Lock(released),
            window_factory=window_factory or (
                lambda **kwargs: self.fail("no debe abrirse la ventana")
            ),
            run_event_loop=lambda window: 0,
        )
        return code, released

    def test_unverifiable_recovery_offers_abandon_with_mixing_warning(self):
        restore_dir = self.make_restore_dir()
        error = RestoreRecoveryError(
            "no se pudo verificar", restore_dir, restore_dir / "rollback"
        )
        notify = self.Notify(answer=True)
        with mock.patch("qbt.app.apply_pending_restore", side_effect=error):
            code, released = self.run_startup(notify)

        self.assertEqual(code, 5)
        self.assertEqual(released, [True])
        self.assertFalse(restore_dir.exists())
        moved = list(self.profile.glob(".qbt-elrocho-restore-abandonada-*"))
        self.assertEqual(len(moved), 1)
        self.assertIn("mezcla", " ".join(notify.offers).lower())
        self.assertIn("sin borrar", " ".join(notify.offers).lower())

    def test_declined_gui_offer_keeps_failing_closed_with_the_cli_hint(self):
        restore_dir = self.make_restore_dir()
        error = RestoreRecoveryError(
            "no se pudo verificar", restore_dir, restore_dir / "rollback"
        )
        notify = self.Notify(answer=False)
        with mock.patch("qbt.app.apply_pending_restore", side_effect=error):
            code, _released = self.run_startup(notify)

        self.assertEqual(code, 3)
        self.assertTrue(restore_dir.exists())
        self.assertIn("python -m qbt.restore", notify.criticals[0])

    def test_restore_error_can_be_discarded_from_the_gui_and_the_window_opens(self):
        restore_dir = self.make_restore_dir()
        notify = self.Notify(answer=True)
        with mock.patch(
            "qbt.app.apply_pending_restore", side_effect=RestoreError("fallo")
        ):
            code, released = self.run_startup(
                notify, window_factory=lambda **kwargs: self.Window()
            )

        self.assertEqual(code, 0)
        self.assertEqual(released, [True])
        self.assertFalse(restore_dir.exists())
        self.assertGreaterEqual(len(notify.informations), 1)


class LocalWriteLockTests(unittest.TestCase):
    def setUp(self):
        from PySide6.QtWidgets import QApplication

        self.app = QApplication.instance() or QApplication([])
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        self.catalog_path = self.root / "catalogo.sqlite3"
        self.settings_path = self.root / "qbt-elrocho.ini"

    def make_torrent(self, name="DEMO Serie"):
        path = self.root / "demo.torrent"
        encoded = name.encode("utf-8")
        info = (
            b"d6:lengthi1e4:name"
            + str(len(encoded)).encode()
            + b":"
            + encoded
            + b"12:piece lengthi16384e6:pieces20:"
            + b"a" * 20
            + b"e"
        )
        path.write_bytes(b"d4:info" + info + b"e")
        return path

    def test_locked_panel_does_not_write_and_unlock_restores_writes(self):
        from PySide6.QtCore import QSettings

        from qbt.local_review import LocalReviewPanel

        settings = QSettings(str(self.settings_path), QSettings.Format.IniFormat)
        panel = LocalReviewPanel(
            settings, lambda: [], lambda: {}, catalog_path=self.catalog_path,
            restore_locked=True,
        )
        self.addCleanup(panel.close_catalog)
        torrent = self.make_torrent()

        panel.import_files([str(torrent)])
        self.assertFalse(panel.add_button.isEnabled())
        catalog = Catalog(self.catalog_path)
        try:
            self.assertEqual(catalog.list_records(), [])
        finally:
            catalog.close()

        panel.set_restore_locked(False)
        self.assertTrue(panel.add_button.isEnabled())
        panel.import_files([str(torrent)])
        catalog = Catalog(self.catalog_path)
        try:
            self.assertEqual(len(catalog.list_records()), 1)
        finally:
            catalog.close()


if __name__ == "__main__":
    unittest.main()
