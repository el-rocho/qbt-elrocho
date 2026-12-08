"""Regresiones de pérdida de datos por WAL y cambios externos durante restore.

Cada prueba reproduce un defecto observado con los guiones de revisión:

* la recuperación sustituía o borraba el catálogo aunque un programa externo
  hubiera creado ``-wal``/``-shm`` después de la última comprobación;
* la aplicación pisaba una fila confirmada por otro programa justo antes de
  reemplazar el catálogo;
* abrir en modo ``ro`` un catálogo WAL limpio creaba sidecars propios y hacía
  imposible restaurar;
* la propia conexión de la ventana dejaba ``-wal``/``-shm`` que la preparación
  de la restauración rechazaba como ajenos;
* ``inspect_backup`` aceptaba una copia con ``-wal`` junto al catálogo y
  restauraba un archivo al que le faltaban transacciones confirmadas;
* una ``-wal`` aparecida durante la copia de inspección no se detectaba;
* ``cancel`` desde la consola no tomaba el bloqueo de instancia.

Los dos primeros escenarios deben fallar cerrado conservando el diario y los
datos externos; nunca se borran sidecars a ciegas ni se promete atomicidad.
"""

import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from qbt import restore
from qbt.backup import create_backup
from qbt.catalog import Catalog, CatalogError, LocalRecord
from qbt.config import AppConfig, save as save_config
from qbt.instance_lock import InstanceLock, instance_lock_path
from qbt.restore import (
    RestoreError,
    RestoreRecoveryError,
    apply_pending_restore,
    inspect_backup,
    prepare_restore,
    recover_interrupted_restore,
    restore_directory,
)

INSERT_EXTERNAL = (
    "INSERT INTO records (source, info_hash_v1, info_hash_v2, kind, title,"
    " season, quality, confidence, destination, included, error, server)"
    " VALUES (?, ?, NULL, 'Serie', 'EXTERNA', 1, '1080p', 'alta', '/d', 1,"
    " '', '')"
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
    return LocalRecord(**fields)  # type: ignore[arg-type]


def sha256(path):
    import hashlib

    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def sidecars(catalog):
    catalog = Path(catalog)
    return sorted(
        path.name
        for suffix in ("-wal", "-shm", "-journal")
        if (path := Path(str(catalog) + suffix)).exists()
    )


class WalSafetyBase(unittest.TestCase):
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
        self.restore_dir = restore_directory(self.settings)

    def write_state(self, rows=3, url="http://192.168.0.50:8080"):
        save_config(AppConfig(base_url=url, connection_mode="remote"), self.config_path)
        catalog = Catalog(self.catalog_path)
        try:
            catalog.clear()
            for index in range(rows):
                catalog.save(record(f"peli-{index}.torrent"))
        finally:
            catalog.close()

    def make_backup(self):
        return create_backup(
            self.country,
            config_path=self.config_path,
            catalog_path=self.catalog_path,
            app_version="0.2.4",
        )

    def prepared(self, backup_rows=5, current_rows=3):
        self.write_state(rows=backup_rows)
        backup = self.make_backup()
        self.write_state(rows=current_rows)
        inspection = inspect_backup(backup.path, work_root=self.profile)
        prepare_restore(self.settings, inspection)
        inspection.discard()
        return backup

    def rows(self, path=None):
        path = Path(path or self.catalog_path)
        with closing(
            sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        ) as connection:
            return [
                row[0]
                for row in connection.execute("SELECT source FROM records ORDER BY source")
            ]

    def journal_state(self):
        return json.loads((self.restore_dir / "journal.json").read_text())["state"]

    def external_wal_write(self, source="externa.torrent"):
        """Simula otro programa: convierte el catálogo a WAL y confirma una fila."""
        connection = sqlite3.connect(self.catalog_path)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(INSERT_EXTERNAL, (source, "e" * 40))
        connection.commit()
        return connection

    def interrupt_after_catalog_replace(self):
        """Deja el diario en ``applying`` con el catálogo ya sustituido.

        La recuperación automática se aplaza para poder inyectar el fallo del
        escenario justo en el punto de recuperación que se quiere probar.
        """
        deferred = RestoreRecoveryError(
            "recuperación aplazada por la prueba",
            self.restore_dir,
            self.restore_dir / "rollback",
        )

        def fault(name):
            if name == "after_replace_catalog":
                raise SystemExit("interrupción simulada")

        with mock.patch.object(
            restore, "recover_interrupted_restore", side_effect=deferred
        ):
            with self.assertRaises(RestoreRecoveryError):
                apply_pending_restore(self.settings, fault=fault)
        self.assertEqual(self.journal_state(), "applying")


class ApplyExternalChangeTests(WalSafetyBase):
    def test_apply_does_not_overwrite_a_row_committed_just_before_replace(self):
        self.prepared()
        captured = {}

        def fault(name):
            if name == "before_replace_catalog":
                connection = sqlite3.connect(self.catalog_path)
                connection.execute(INSERT_EXTERNAL, ("externa.torrent", "c" * 40))
                connection.commit()
                connection.close()
                captured["sha"] = sha256(self.catalog_path)

        with self.assertRaises(RestoreRecoveryError):
            apply_pending_restore(self.settings, fault=fault)

        # El cambio externo se conserva intacto: no se sustituyó el catálogo.
        self.assertEqual(sha256(self.catalog_path), captured["sha"])
        self.assertIn("externa.torrent", self.rows())
        self.assertEqual(len(self.rows()), 4)
        # Se falla cerrado conservando diario, solicitud y copia previa.
        self.assertEqual(self.journal_state(), "applying")
        self.assertTrue((self.restore_dir / "journal.json").is_file())
        self.assertTrue((self.restore_dir / "request.json").is_file())
        self.assertTrue((self.restore_dir / "rollback").is_dir())

    def test_apply_does_not_commit_with_a_sidecar_before_the_terminal_journal(self):
        self.prepared()
        captured = {}
        live = {}

        def fault(name):
            if name == "before_journal_committed":
                live["connection"] = self.external_wal_write("mezcla.torrent")
                captured["sha"] = sha256(self.catalog_path)
                captured["sidecars"] = sidecars(self.catalog_path)

        try:
            with self.assertRaises(RestoreRecoveryError) as caught:
                apply_pending_restore(self.settings, fault=fault)

            self.assertIn("mezcla", str(caught.exception).lower())
            # No se confirma ni se limpia: el diario sigue bloqueando el arranque.
            self.assertEqual(self.journal_state(), "applying")
            self.assertTrue((self.restore_dir / "journal.json").is_file())
            self.assertEqual(sha256(self.catalog_path), captured["sha"])
            self.assertEqual(sidecars(self.catalog_path), captured["sidecars"])
        finally:
            live["connection"].close()


class RecoveryWalTests(WalSafetyBase):
    def test_recovery_does_not_replace_catalog_when_a_wal_appears_first(self):
        self.prepared()
        self.interrupt_after_catalog_replace()
        captured = {}
        live = {}

        def fault(name):
            if name == "recovery_before_restore_catalog":
                live["connection"] = self.external_wal_write("ajeno.torrent")
                captured["sha"] = sha256(self.catalog_path)
                captured["sidecars"] = sidecars(self.catalog_path)

        try:
            with self.assertRaises(RestoreRecoveryError):
                recover_interrupted_restore(self.settings, fault=fault)

            # No se sustituyó el catálogo bajo un WAL ajeno: los bytes del
            # archivo principal siguen siendo los que dejó el escritor externo.
            self.assertEqual(sha256(self.catalog_path), captured["sha"])
            self.assertEqual(captured["sidecars"], ["qbt-elrocho.sqlite3-shm", "qbt-elrocho.sqlite3-wal"])
            self.assertEqual(sidecars(self.catalog_path), captured["sidecars"])
            self.assertIn("ajeno.torrent", self.rows())
            # El diario se conserva en estado no terminal y nada se limpia.
            self.assertEqual(self.journal_state(), "applying")
            self.assertTrue((self.restore_dir / "rollback").is_dir())
            self.assertTrue((self.restore_dir / "payload").is_dir())
        finally:
            live["connection"].close()

    def test_recovery_does_not_delete_catalog_when_a_wal_appears_first(self):
        self.write_state(rows=3)
        backup = self.make_backup()
        self.config_path.unlink()
        self.catalog_path.unlink()
        inspection = inspect_backup(backup.path, work_root=self.profile)
        prepare_restore(self.settings, inspection)
        inspection.discard()
        self.interrupt_after_catalog_replace()
        self.assertTrue(self.catalog_path.is_file())
        captured = {}
        live = {}

        def fault(name):
            if name == "recovery_before_restore_catalog":
                live["connection"] = self.external_wal_write("fantasma.torrent")
                captured["sha"] = sha256(self.catalog_path)
                captured["sidecars"] = sidecars(self.catalog_path)

        try:
            with self.assertRaises(RestoreRecoveryError):
                recover_interrupted_restore(self.settings, fault=fault)

            # El catálogo creado por la restauración no se borra: el programa
            # externo pudo escribir en él y sus sidecars no se tocan.
            self.assertTrue(self.catalog_path.is_file())
            self.assertEqual(sha256(self.catalog_path), captured["sha"])
            self.assertEqual(sidecars(self.catalog_path), captured["sidecars"])
            self.assertIn("fantasma.torrent", self.rows())
            self.assertEqual(self.journal_state(), "applying")
        finally:
            live["connection"].close()

    def test_recovery_preserves_journal_if_a_sidecar_appears_after_replace(self):
        self.prepared()
        self.interrupt_after_catalog_replace()
        live = {}

        def fault(name):
            if name == "recovery_after_restore_catalog":
                live["connection"] = self.external_wal_write("tardia.torrent")

        try:
            with self.assertRaises(RestoreRecoveryError) as caught:
                recover_interrupted_restore(self.settings, fault=fault)

            self.assertIn("mezcla", str(caught.exception).lower())
            self.assertEqual(self.journal_state(), "applying")
            self.assertTrue((self.restore_dir / "journal.json").is_file())
            self.assertTrue((self.restore_dir / "rollback").is_dir())
            self.assertTrue(sidecars(self.catalog_path))
        finally:
            live["connection"].close()

        # Un segundo intento sigue fallando cerrado y no toca el catálogo.
        stable = sha256(self.catalog_path)
        with self.assertRaises(RestoreRecoveryError):
            recover_interrupted_restore(self.settings)
        self.assertEqual(sha256(self.catalog_path), stable)
        self.assertEqual(self.journal_state(), "applying")

    def test_recovery_does_not_write_terminal_journal_after_a_late_sidecar(self):
        self.prepared()
        self.interrupt_after_catalog_replace()
        captured = {}
        live = {}

        def fault(name):
            if name == "before_journal_recovered":
                # Se mantiene abierta: los sidecars siguen presentes, no se
                # confunden con un cierre limpio que los checkpointearía.
                live["connection"] = self.external_wal_write("ultima.torrent")
                captured["sha"] = sha256(self.catalog_path)
                captured["sidecars"] = sidecars(self.catalog_path)

        try:
            with self.assertRaises(RestoreRecoveryError) as caught:
                recover_interrupted_restore(self.settings, fault=fault)

            self.assertIn("mezcla", str(caught.exception).lower())
            # El diario NO pasa a recovered: el siguiente arranque sigue bloqueado.
            self.assertEqual(self.journal_state(), "applying")
            self.assertTrue((self.restore_dir / "journal.json").is_file())
            self.assertEqual(sha256(self.catalog_path), captured["sha"])
            self.assertEqual(sidecars(self.catalog_path), captured["sidecars"])
        finally:
            live["connection"].close()


class CleanWalCatalogTests(WalSafetyBase):
    def test_snapshot_of_a_clean_wal_catalog_creates_no_sidecars(self):
        self.write_state(rows=2)
        connection = sqlite3.connect(self.catalog_path)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(INSERT_EXTERNAL, ("wal.torrent", "b" * 40))
            connection.commit()
        finally:
            connection.close()
        self.assertEqual(sidecars(self.catalog_path), [])

        target = self.root / "instantanea.sqlite3"
        restore._snapshot_catalog(self.catalog_path, target)

        # Abrir en ro con immutable no debe fabricar -wal/-shm propios.
        self.assertEqual(sidecars(self.catalog_path), [])
        self.assertEqual(
            self.rows(target), ["peli-0.torrent", "peli-1.torrent", "wal.torrent"]
        )
        with closing(sqlite3.connect(str(target))) as check:
            self.assertEqual(
                check.execute("PRAGMA journal_mode").fetchone()[0], "delete"
            )

    def test_apply_succeeds_with_a_clean_wal_mode_catalog(self):
        self.write_state(rows=3)
        backup = self.make_backup()
        connection = sqlite3.connect(self.catalog_path)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(INSERT_EXTERNAL, ("externa.torrent", "d" * 40))
            connection.commit()
        finally:
            connection.close()
        self.assertEqual(sidecars(self.catalog_path), [])

        inspection = inspect_backup(backup.path, work_root=self.profile)
        prepare_restore(self.settings, inspection)
        inspection.discard()
        outcome = apply_pending_restore(self.settings)

        self.assertIsNotNone(outcome)
        assert outcome is not None
        self.assertEqual(outcome.state, "committed")
        self.assertEqual(
            self.rows(), ["peli-0.torrent", "peli-1.torrent", "peli-2.torrent"]
        )
        previous = outcome.rollback_path / "catalog.sqlite3.prev"
        self.assertEqual(
            self.rows(previous),
            [
                "externa.torrent",
                "peli-0.torrent",
                "peli-1.torrent",
                "peli-2.torrent",
            ],
        )
        self.assertEqual(sidecars(self.catalog_path), [])
        self.assertFalse((self.restore_dir / "journal.json").exists())

    def test_backup_from_a_clean_wal_catalog_can_be_restored(self):
        self.write_state(rows=3)
        connection = sqlite3.connect(self.catalog_path)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(INSERT_EXTERNAL, ("previa.torrent", "f" * 40))
            connection.commit()
        finally:
            connection.close()
        self.assertEqual(sidecars(self.catalog_path), [])

        backup = self.make_backup()
        # Crear la copia no debe dejar sidecars en el perfil ni en la copia.
        self.assertEqual(sidecars(self.catalog_path), [])
        self.assertEqual(sidecars(backup.path / "catalog.sqlite3"), [])

        self.write_state(rows=2)
        inspection = inspect_backup(backup.path, work_root=self.profile)
        prepare_restore(self.settings, inspection)
        inspection.discard()
        outcome = apply_pending_restore(self.settings)

        self.assertIsNotNone(outcome)
        assert outcome is not None
        self.assertEqual(outcome.state, "committed")
        # Antes de abrir el catálogo en modo lectura: esa lectura de un archivo
        # con cabecera WAL puede crear sidecars, y no es un resto de la copia.
        self.assertEqual(sidecars(self.catalog_path), [])
        self.assertEqual(
            self.rows(),
            [
                "peli-0.torrent",
                "peli-1.torrent",
                "peli-2.torrent",
                "previa.torrent",
            ],
        )


class SnapshotSyncPortabilityTests(WalSafetyBase):
    """La sincronización de la instantánea no depende de un descriptor ``rb``.

    En Windows ``os.fsync`` sobre un descriptor abierto en modo lectura puede
    fallar con un error de argumento. El volcado debe abrir el archivo para
    lectura y escritura antes de sincronizarlo.
    """

    def test_snapshot_opens_the_target_for_update_before_the_sync(self):
        self.write_state(rows=2)
        target = self.root / "instantanea.sqlite3"
        modes = []
        real_open = open

        def tracking_open(file, mode="r", *args, **kwargs):
            if str(file) == str(target):
                modes.append(mode)
            return real_open(file, mode, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=tracking_open):
            restore._snapshot_catalog(self.catalog_path, target)

        self.assertIn("r+b", modes)
        self.assertNotIn("rb", modes)

    def test_snapshot_survives_windows_style_fsync_on_read_only_handles(self):
        try:
            import fcntl
        except ImportError:  # pragma: no cover - plataformas sin fcntl
            self.skipTest("fcntl no está disponible en esta plataforma")

        self.write_state(rows=2)
        target = self.root / "instantanea.sqlite3"
        real_fsync = os.fsync

        def windows_like_fsync(descriptor):
            flags = fcntl.fcntl(descriptor, fcntl.F_GETFL)
            if (flags & os.O_ACCMODE) == os.O_RDONLY:
                # Reproduce el error de Windows al sincronizar un descriptor
                # de solo lectura; no afirma que se haya probado en Windows.
                raise OSError(22, "Invalid argument")
            return real_fsync(descriptor)

        with mock.patch.object(restore.os, "fsync", side_effect=windows_like_fsync):
            restore._snapshot_catalog(self.catalog_path, target)

        self.assertTrue(target.is_file())


class CliCancelLockTests(WalSafetyBase):
    def test_cli_cancel_is_refused_while_the_instance_lock_is_held(self):
        self.prepared()
        lock = InstanceLock(instance_lock_path(self.settings))
        lock.acquire()
        self.addCleanup(lock.release)
        out, err = io.StringIO(), io.StringIO()

        with redirect_stdout(out), redirect_stderr(err):
            code = restore.main(["cancel", str(self.settings)])

        self.assertEqual(code, 1)
        self.assertIn("ventana", err.getvalue().lower())
        self.assertTrue((self.restore_dir / "request.json").is_file())

    def test_cli_cancel_works_under_the_instance_lock_when_idle(self):
        self.prepared()
        out, err = io.StringIO(), io.StringIO()

        with redirect_stdout(out), redirect_stderr(err):
            code = restore.main(["cancel", str(self.settings)])

        self.assertEqual(code, 0, err.getvalue())
        self.assertFalse((self.restore_dir / "request.json").exists())


class OwnCatalogConnectionTests(WalSafetyBase):
    """La ventana mantiene el catálogo abierto: no debe bloquear su restauración.

    ``Catalog`` es la conexión que usa la interfaz. Si abre un catálogo con
    cabecera WAL y lo deja en ese modo, crea ``-wal``/``-shm`` propios y la
    siguiente preparación de restauración los rechaza como si fueran ajenos.
    """

    def make_wal_header_catalog(self):
        self.write_state(rows=2)
        connection = sqlite3.connect(self.catalog_path)
        try:
            self.assertEqual(
                connection.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal"
            )
            connection.execute(INSERT_EXTERNAL, ("previa.torrent", "1" * 40))
            connection.commit()
        finally:
            connection.close()
        # Cierre limpio: la cabecera sigue marcando WAL, sin sidecars.
        self.assertEqual(sidecars(self.catalog_path), [])

    def test_opening_the_catalog_normalizes_it_to_a_single_file(self):
        self.make_wal_header_catalog()

        catalog = Catalog(self.catalog_path)
        try:
            self.assertEqual(sidecars(self.catalog_path), [])
            self.assertEqual(
                [item.source for item in catalog.list_records()],
                ["peli-0.torrent", "peli-1.torrent", "previa.torrent"],
            )
            with closing(
                sqlite3.connect(f"file:{self.catalog_path}?mode=ro", uri=True)
            ) as check:
                self.assertEqual(
                    check.execute("PRAGMA journal_mode").fetchone()[0], "delete"
                )
        finally:
            catalog.close()
        self.assertEqual(sidecars(self.catalog_path), [])

    def test_prepare_restore_succeeds_with_the_app_catalog_open(self):
        self.write_state(rows=3)
        backup = self.make_backup()
        self.write_state(rows=2)
        connection = sqlite3.connect(self.catalog_path)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
        finally:
            connection.close()

        catalog = Catalog(self.catalog_path)  # la ventana lo mantiene abierto
        try:
            self.assertEqual(sidecars(self.catalog_path), [])
            inspection = inspect_backup(backup.path, work_root=self.profile)
            prepare_restore(self.settings, inspection)
            inspection.discard()
        finally:
            catalog.close()

        outcome = apply_pending_restore(self.settings)
        self.assertIsNotNone(outcome)
        assert outcome is not None
        self.assertEqual(outcome.state, "committed")
        self.assertEqual(sidecars(self.catalog_path), [])

    def test_opening_the_catalog_does_not_remove_a_live_external_wal(self):
        self.write_state(rows=2)
        writer = sqlite3.connect(self.catalog_path)
        try:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute(INSERT_EXTERNAL, ("viva.torrent", "2" * 40))
            writer.commit()
            before = sidecars(self.catalog_path)
            self.assertTrue(before)

            with self.assertRaises(CatalogError):
                Catalog(self.catalog_path)

            # Los sidecars del programa externo no se borran ni se adoptan.
            self.assertEqual(sidecars(self.catalog_path), before)
        finally:
            writer.close()


class SourceSidecarInspectionTests(WalSafetyBase):
    """Inspeccionar una copia con ``-wal`` junto al catálogo perdería filas."""

    def make_legacy_wal_backup(self):
        """Copia como las creaba la versión anterior: cabecera WAL.

        El manifiesto se recalcula para describir exactamente el archivo con
        cabecera WAL: así el escenario aísla el sidecar y no una huella
        desactualizada.
        """
        self.write_state(rows=2)
        backup = self.make_backup()
        target = backup.path / "catalog.sqlite3"
        data = bytearray(target.read_bytes())
        data[18:20] = b"\x02\x02"
        target.write_bytes(bytes(data))

        manifest_path = backup.path / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        entry = next(
            item for item in manifest["contents"] if item["name"] == "catalog.sqlite3"
        )
        entry["bytes"] = target.stat().st_size
        entry["sha256"] = sha256(target)
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        external = sqlite3.connect(target)
        try:
            external.execute(INSERT_EXTERNAL, ("EN_WAL.torrent", "3" * 40))
            external.commit()
            self.assertTrue(sidecars(target))
            return backup, external
        except BaseException:
            external.close()
            raise

    def test_inspect_rejects_sidecars_next_to_the_backup_catalog(self):
        backup, external = self.make_legacy_wal_backup()
        main_sha = sha256(backup.path / "catalog.sqlite3")
        try:
            with self.assertRaises(RestoreError) as caught:
                inspect_backup(backup.path, work_root=self.profile)
            self.assertIn("auxiliares", str(caught.exception))
            # La comprobación no borra ni modifica nada de la copia original.
            self.assertEqual(
                sidecars(backup.path / "catalog.sqlite3"),
                [
                    "catalog.sqlite3-shm",
                    "catalog.sqlite3-wal",
                ],
            )
            self.assertEqual(sha256(backup.path / "catalog.sqlite3"), main_sha)
        finally:
            external.close()

    def test_inspect_detects_sidecars_created_while_copying(self):
        self.write_state(rows=2)
        backup = self.make_backup()
        target = backup.path / "catalog.sqlite3"
        # Cabecera WAL con la huella del manifiesto al día: la escritura
        # posterior va solo al -wal y no cambia el archivo principal.
        data = bytearray(target.read_bytes())
        data[18:20] = b"\x02\x02"
        target.write_bytes(bytes(data))
        manifest_path = backup.path / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        entry = next(
            item for item in manifest["contents"] if item["name"] == "catalog.sqlite3"
        )
        entry["bytes"] = target.stat().st_size
        entry["sha256"] = sha256(target)
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        live = {}

        def hook(name, source):
            if name != "catalog.sqlite3":
                return
            connection = sqlite3.connect(source)
            connection.execute(INSERT_EXTERNAL, ("durante.torrent", "4" * 40))
            connection.commit()
            live["connection"] = connection

        try:
            with self.assertRaises(RestoreError) as caught:
                inspect_backup(
                    backup.path, work_root=self.profile, _after_copy=hook
                )
            self.assertIn("auxiliares", str(caught.exception))
            self.assertTrue(sidecars(backup.path / "catalog.sqlite3"))
        finally:
            live["connection"].close()


class RollbackReadyTests(WalSafetyBase):
    """Una interrupción en ``rollback_ready`` no sustituyó ningún destino."""

    def test_recovery_from_rollback_ready_does_not_touch_destinations(self):
        self.prepared(backup_rows=5, current_rows=2)
        before = {
            name: sha256(path)
            for name, path in (
                ("config.json", self.config_path),
                ("catalog.sqlite3", self.catalog_path),
            )
        }
        deferred = RestoreRecoveryError(
            "recuperación aplazada por la prueba",
            self.restore_dir,
            self.restore_dir / "rollback",
        )

        def fault(name):
            if name == "journal_rollback_ready":
                raise SystemExit("interrupción simulada")

        with mock.patch.object(
            restore, "recover_interrupted_restore", side_effect=deferred
        ):
            with self.assertRaises(RestoreRecoveryError):
                apply_pending_restore(self.settings, fault=fault)
        self.assertEqual(self.journal_state(), "rollback_ready")
        self.assertEqual(sha256(self.config_path), before["config.json"])
        self.assertEqual(sha256(self.catalog_path), before["catalog.sqlite3"])

        outcome = apply_pending_restore(self.settings)
        self.assertIsNotNone(outcome)
        assert outcome is not None
        self.assertEqual(outcome.state, "recovered")
        self.assertEqual(sha256(self.config_path), before["config.json"])
        self.assertEqual(sha256(self.catalog_path), before["catalog.sqlite3"])
        self.assertFalse((self.restore_dir / "journal.json").exists())
        self.assertFalse((self.restore_dir / "request.json").exists())

    def test_a_stray_sidecar_does_not_block_rollback_ready_recovery(self):
        """En ``rollback_ready`` nada se sustituyó: un WAL no es una mezcla."""
        self.prepared(backup_rows=5, current_rows=2)
        deferred = RestoreRecoveryError(
            "recuperación aplazada por la prueba",
            self.restore_dir,
            self.restore_dir / "rollback",
        )

        def fault(name):
            if name == "journal_rollback_ready":
                raise SystemExit("interrupción simulada")

        with mock.patch.object(
            restore, "recover_interrupted_restore", side_effect=deferred
        ):
            with self.assertRaises(RestoreRecoveryError):
                apply_pending_restore(self.settings, fault=fault)
        self.assertEqual(self.journal_state(), "rollback_ready")

        stray = Path(str(self.catalog_path) + "-wal")
        stray.write_bytes(b"lectura externa")
        try:
            outcome = apply_pending_restore(self.settings)
        finally:
            stray.unlink()

        self.assertIsNotNone(outcome)
        assert outcome is not None
        self.assertEqual(outcome.state, "recovered")
        # Ningún destino se escribió ni se borró.
        self.assertEqual(
            len(self.rows()),
            2,
        )
        self.assertFalse((self.restore_dir / "journal.json").exists())


if __name__ == "__main__":
    unittest.main()
