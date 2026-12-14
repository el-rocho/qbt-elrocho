"""Restauración segura de una copia local verificada.

Flujo en tres fases, coordinado por el bloqueo de instancia de ``app.main``:

1. ``inspect_backup`` copia la copia externa a una carpeta temporal privada,
   valida los mismos bytes que después se preparan (manifiesto, tamaño,
   SHA-256, configuración y catálogo) y no modifica el origen.
2. ``prepare_restore`` publica en el perfil una solicitud privada con esos
   archivos ya verificados. No sustituye destinos: eso ocurre en el siguiente
   arranque, con la aplicación cerrada.
3. ``apply_pending_restore`` (en ``main``, bajo el bloqueo y antes de abrir
   datos) guarda una copia previa verificada, escribe un diario durable y
   sustituye configuración y catálogo. Si se interrumpe, ``recover`` restaura
   todos los originales desde la copia previa.

No hay atomicidad entre dos archivos: el diario y la copia previa permiten
recuperar tras una interrupción. El diario y la copia previa se sincronizan a
disco antes de cada sustitución. Cualquier fallo que impida verificar la
recuperación o completar la limpieza detiene el arranque.

La recuperación es conservadora: solo revierte un destino cuando su contenido
coincide con los bytes preparados; un archivo modificado o creado por otro
programa se conserva y detiene la recuperación. El diario pasa a un estado
terminal durable (``committed`` o ``recovered``) antes de limpiar, de modo que
reintentar la limpieza nunca vuelve a tocar los destinos. La solicitud y el
diario deben desaparecer para abrir la ventana; si no, se falla cerrado y se
indica el mecanismo de consola (``status``/``cancel``/``abandon``).

La huella detecta corrupción, no autentica la procedencia. Las rutas ``source``
del manifiesto se ignoran: los destinos se calculan siempre desde el perfil
actual.

Límites explícitos de la exclusión externa: el bloqueo de instancia solo
coordina procesos de esta versión con el mismo perfil. No demuestra que otra
herramienta no tenga el catálogo abierto ni impide que cree ``-wal``/``-shm``
entre dos comprobaciones. Por eso los sidecars se comprueban inmediatamente
antes de cada escritura y de nuevo justo después; si aparecen, se falla cerrado
sin seguir escribiendo. En la recuperación también se verifica, justo antes de
sustituir o borrar, que el destino sigue teniendo exactamente los bytes
preparados: un cambio externo se conserva y detiene la recuperación. Si un
sidecar aparece antes del estado terminal del diario, este permanece en
``applying`` para que el arranque siga bloqueado; si apareciera en el intervalo
mínimo entre la última comprobación y el reemplazo, se avisa de que el catálogo
puede contener una mezcla. Nunca se borran los sidecars a ciegas.

La copia previa del catálogo se obtiene con la API de respaldo de SQLite, que
incluye las transacciones confirmadas que viven en ``-wal``, y se normaliza a
modo rollback (un único archivo sin sidecars). Solo cuando el catálogo actual
no tenía sidecars y permaneció idéntico durante la operación se conserva además
una copia de bytes exacta (``.prev``), que la recuperación prefiere para
devolver el mismo archivo; esa copia se publica únicamente si supera la misma
validación que el volcado. Si no es demostrable, se usa el volcado (``.snapshot``).
Si el catálogo no tenía sidecars, ambas lecturas usan ``immutable=1`` para no
crear ``-wal``/``-shm`` propios y se vuelve a comprobar el origen al terminar;
si apareció un WAL en ese intervalo, la copia podría omitir transacciones
confirmadas y se falla cerrado. Es una ventana de carrera irreducible:
``immutable`` no bloquea a un escritor externo. Esa copia previa y la
configuración anterior se validan antes de sustituir nada y otra vez antes de
volver a escribirlas durante una recuperación. Un archivo actual corrupto no se
pisa: se conserva intacto y la restauración se detiene para revisión manual.

Una copia de la que se va a restaurar debe tener el catálogo como un único
archivo: si su carpeta contiene ``-wal``/``-shm``/``-journal`` junto al
catálogo, se rechaza antes y después de copiarla, sin borrar esos archivos,
porque los bytes del manifiesto podrían omitir transacciones confirmadas.
Por la misma razón, ``Catalog`` consolida el catálogo del perfil en modo
rollback al abrirlo: la conexión que mantiene la ventana abierta no deja
sidecars propios que después se confundirían con los de otro programa.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from .backup import (
    APPLICATION,
    BACKUP_FORMAT_VERSION,
    CATALOG_NAME,
    CONFIG_NAME,
    MANIFEST_NAME,
    MAX_CONFIG_BYTES,
)
from .catalog import Catalog, CatalogError, SCHEMA_VERSION as CATALOG_SCHEMA_VERSION
from .config import ConfigError, load as load_config
from .instance_lock import (
    InstanceAlreadyActive,
    InstanceLock,
    InstanceLockError,
    instance_lock_path,
)

REQUEST_FORMAT = 1
JOURNAL_FORMAT = 1
MAX_MANIFEST_BYTES = 1024 * 1024
# Espera máxima al abrir el catálogo actual para fotografarlo o validarlo.
BUSY_TIMEOUT_MS = 10_000
RESTORE_DIR_NAME = ".qbt-elrocho-restore"
REQUEST_NAME = "request.json"
JOURNAL_NAME = "journal.json"
RESULT_NAME = "result.json"
PAYLOAD_DIR = "payload"
ROLLBACK_DIR = "rollback"
ROLLBACK_META_NAME = "metadata.json"

STATE_ROLLBACK_READY = "rollback_ready"
STATE_APPLYING = "applying"
STATE_COMMITTED = "committed"
STATE_RECOVERED = "recovered"
STATE_PREPARED = "prepared"
# Estados en los que ya no queda ninguna escritura pendiente sobre los
# destinos: la limpieza puede reintentarse sin volver a tocarlos.
TERMINAL_STATES = (STATE_COMMITTED, STATE_RECOVERED)

COMPONENT_KINDS = {CONFIG_NAME: "config", CATALOG_NAME: "catalog"}
COMPONENT_ORDER = (CONFIG_NAME, CATALOG_NAME)
SIDECARS = ("-wal", "-shm", "-journal")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MIN_RECORD_COLUMNS = {
    "source", "info_hash_v1", "info_hash_v2", "kind", "title", "season",
    "quality", "confidence", "destination", "included", "error",
}
_MIN_SEND_COLUMNS = {
    "source", "title", "destination", "server", "sent_at", "result",
}
_MIN_OBSERVED_COLUMNS = {
    "server", "info_hash_v1", "info_hash_v2", "destination",
}


class RestoreError(ValueError):
    """Copia o solicitud no restaurable; no se sustituyó nada."""


class PreviousDataError(RestoreError):
    """Los archivos actuales no se pueden validar; no se sustituye nada.

    Se distinguen del resto de ``RestoreError`` para que la ventana de arranque
    pueda avisar de que los datos actuales se conservan intactos —aunque sean
    ilegibles— y ofrecer apartar la restauración sin borrarlos.
    """


class PendingRestoreError(RestoreError):
    """Ya hay una solicitud preparada que el usuario no ha cancelado."""


class RestoreRecoveryError(RestoreError):
    """La recuperación no pudo verificarse; el arranque debe detenerse.

    ``restore_dir`` y ``rollback_dir`` permiten mostrar al usuario dónde están
    los datos, sin abrirlos ni modificarlos.
    """

    def __init__(self, message: str, restore_dir: Path, rollback_dir: Path) -> None:
        super().__init__(message)
        self.restore_dir = Path(restore_dir)
        self.rollback_dir = Path(rollback_dir)


class RestoreInterrupted(RestoreError):
    """Fallo inyectado durante la aplicación; la recuperación ya se intentó."""


@dataclass(frozen=True)
class BackupComponent:
    name: str
    kind: str
    size: int
    sha256: str
    schema_version: int | None = None
    records: int | None = None
    send_history: int | None = None


@dataclass(frozen=True)
class BackupInspection:
    """Resultado inmutable de inspeccionar una copia.

    ``private_dir`` contiene los mismos bytes validados que se prepararán;
    ``discard()`` lo elimina y es idempotente.
    """

    folder: Path
    created_at: str
    app_version: str
    components: tuple[BackupComponent, ...]
    private_dir: Path
    _discarded: bool = field(default=False, compare=False)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(component.name for component in self.components)

    def component(self, name: str) -> BackupComponent | None:
        return next((item for item in self.components if item.name == name), None)

    def private_file(self, name: str) -> Path:
        return self.private_dir / name

    def summary_lines(self) -> list[str]:
        lines = []
        for component in self.components:
            if component.kind == "config":
                lines.append(
                    f"Incluye configuración (config.json, "
                    f"{component.size} bytes)."
                )
            else:
                lines.append(
                    f"Incluye catálogo (catalog.sqlite3, esquema "
                    f"v{component.schema_version}, {component.records} "
                    f"revisiones, {component.send_history} envíos)."
                )
        missing = [name for name in COMPONENT_ORDER if name not in self.names]
        for name in missing:
            lines.append(
                f"No incluye {name}: ese componente no se borrará ni se "
                "alterará."
            )
        return lines

    def discard(self) -> None:
        if self._discarded:
            return
        shutil.rmtree(self.private_dir, ignore_errors=True)
        object.__setattr__(self, "_discarded", True)

    def __enter__(self) -> "BackupInspection":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.discard()


@dataclass(frozen=True)
class RestoreRequest:
    path: Path
    created_at: str
    source_folder: str
    components: tuple[BackupComponent, ...]
    destinations: dict[str, str]

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(component.name for component in self.components)


@dataclass(frozen=True)
class RestoreOutcome:
    state: str
    destinations: dict[str, Path]
    rollback_path: Path
    detail: str = ""

    @property
    def applied(self) -> bool:
        return self.state == STATE_COMMITTED

    def message(self) -> str:
        if self.applied:
            lines = [
                "Restauración aplicada y verificada.",
                "",
                "Copia previa conservada en:",
                str(self.rollback_path),
                "",
                "Ningún dato del servidor ha sido modificado.",
            ]
            if self.detail:
                lines.append(f"Detalle: {self.detail}")
            return "\n".join(lines)

        destinations = "\n".join(
            f"• {label}: {path}"
            for label, path in (
                ("Configuración", self.destinations.get("config")),
                ("Catálogo", self.destinations.get("catalog")),
            )
            if path is not None
        )
        head = (
            "La restauración se interrumpió y se recuperó el estado "
            "anterior, verificado."
        )
        lines = [head]
        if destinations:
            lines.append("Destinos actuales:")
            lines.append(destinations)
        lines.append(f"Copia previa conservada en: {self.rollback_path}")
        lines.append(
            "No incluye .torrent, descargas ni preferencias visuales INI; "
            "qBittorrent y las descargas remotas no se revierten."
        )
        if self.detail:
            lines.append(f"Detalle: {self.detail}")
        return "\n".join(lines)


# --------------------------------------------------------------------------
# Rutas y utilidades de archivo
# --------------------------------------------------------------------------


def restore_directory(settings_path) -> Path:
    """Carpeta privada de solicitudes/diario junto al INI del perfil."""
    path = Path(str(settings_path)).expanduser()
    return path.parent / RESTORE_DIR_NAME


def restore_destinations(
    settings_path, *, config_path=None, catalog_path=None
) -> dict[str, Path]:
    """Destinos efectivos: derivados del perfil, nunca del manifiesto."""
    ini = Path(str(settings_path)).expanduser()
    config = Path(str(config_path)).expanduser() if config_path is not None else ini.with_suffix(".json")
    catalog = Path(str(catalog_path)).expanduser() if catalog_path is not None else ini.with_suffix(".sqlite3")
    return {"config": config, "catalog": catalog}


def restore_cli_command(action: str, settings_path) -> str:
    """Orden de consola equivalente, válida con la ventana cerrada."""
    settings = Path(str(settings_path)).expanduser()
    return f'python -m qbt.restore {action} "{settings}"'


def startup_recovery_hint(settings_path) -> str:
    """Mecanismo seguro cuando la ventana no llega a abrirse.

    No promete botones: el arranque bloqueado no ofrece interfaz. ``status``
    solo lee; ``abandon`` aparta la carpeta completa sin borrar nada. La versión
    instalada ofrece además la misma acción desde el aviso de arranque, sin
    asumir que haya un intérprete de Python disponible.
    """
    return (
        "Con la aplicación cerrada puede revisar el estado con "
        f"{restore_cli_command('status', settings_path)}. Para conservar los "
        "archivos actuales y volver a abrir la aplicación, aparte la "
        "restauración sin borrar nada con "
        f"{restore_cli_command('abandon', settings_path)}. Si usa la versión "
        "instalada, el aviso de arranque permite apartarla sin necesidad de "
        "Python."
    )


def _now() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _hash_regular_file(
    path: Path, *, limit: int | None = None, label: str | None = None
) -> tuple[int, str]:
    """Comprueba que es un archivo regular y devuelve (bytes, SHA-256).

    No sigue enlaces ni crea temporales: verificar un archivo no debe dejar
    restos que, tras una muerte abrupta, bloqueen las siguientes aperturas.
    """
    name = label or path.name
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise RestoreError(f"No se pudo leer {name}: {exc}") from None
    if stat.S_ISLNK(info.st_mode):
        raise RestoreError(f"Se rechaza un enlace simbólico: {path}")
    if not stat.S_ISREG(info.st_mode):
        raise RestoreError(f"No es un archivo regular: {path}")
    if limit is not None and info.st_size > limit:
        raise RestoreError(
            f"{name} supera el límite de {limit} bytes; no parece una copia válida."
        )
    digest = hashlib.sha256()
    size = 0
    descriptor = os.open(
        path,
        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0),
    )
    try:
        while True:
            block = os.read(descriptor, 1024 * 1024)
            if not block:
                break
            size += len(block)
            if limit is not None and size > limit:
                raise RestoreError(
                    f"{name} supera el límite de {limit} bytes; no parece una copia válida."
                )
            digest.update(block)
    finally:
        os.close(descriptor)
    return size, digest.hexdigest()


def _private_flags() -> int:
    return (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )


def _write_private(path: Path, data: bytes) -> None:
    descriptor = os.open(path, _private_flags(), 0o600)
    try:
        view = memoryview(data)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("escritura incompleta")
            view = view[written:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _read_limited(path: Path, limit: int) -> bytes:
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0),
        )
    except OSError as exc:
        raise RestoreError(f"No se pudo leer {path.name}: {exc}") from None
    try:
        info = os.fstat(descriptor)
        if stat.S_ISLNK(info.st_mode):
            raise RestoreError(f"Se rechaza un enlace simbólico: {path}")
        if not stat.S_ISREG(info.st_mode):
            raise RestoreError(f"No es un archivo regular: {path}")
        if info.st_size > limit:
            raise RestoreError(
                f"{path.name} supera el límite de {limit} bytes; no parece "
                "una copia válida."
            )
        chunks = []
        remaining = info.st_size
        while remaining > 0:
            block = os.read(descriptor, min(1024 * 1024, remaining))
            if not block:
                break
            chunks.append(block)
            remaining -= len(block)
        if remaining != 0:
            raise RestoreError(f"{path.name} cambió durante la lectura.")
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _copy_verified(source: Path, target: Path, *, limit: int | None, expected: tuple[int, str] | None = None) -> tuple[int, str]:
    """Copia sin seguir enlaces y calcula hash; opcionalmente comprueba."""
    try:
        info = os.lstat(source)
    except OSError as exc:
        raise RestoreError(f"No se pudo leer {source}: {exc}") from None
    if stat.S_ISLNK(info.st_mode):
        raise RestoreError(f"Se rechaza un enlace simbólico: {source}")
    if not stat.S_ISREG(info.st_mode):
        raise RestoreError(f"No es un archivo regular: {source}")
    if limit is not None and info.st_size > limit:
        raise RestoreError(
            f"{source.name} supera el límite de {limit} bytes; no parece una copia válida."
        )
    digest = hashlib.sha256()
    size = 0
    descriptor = os.open(
        source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    )
    try:
        output = os.open(target, _private_flags(), 0o600)
        try:
            while True:
                block = os.read(descriptor, 1024 * 1024)
                if not block:
                    break
                size += len(block)
                if limit is not None and size > limit:
                    raise RestoreError(
                        f"{source.name} supera el límite de {limit} bytes; no parece una copia válida."
                    )
                digest.update(block)
                view = memoryview(block)
                while view:
                    written = os.write(output, view)
                    if written <= 0:
                        raise OSError("escritura incompleta")
                    view = view[written:]
            os.fsync(output)
        finally:
            os.close(output)
    finally:
        os.close(descriptor)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    sha = digest.hexdigest()
    if expected is not None:
        expected_size, expected_sha = expected
        if size != expected_size:
            raise RestoreError(
                f"{source.name} mide {size} bytes, pero el manifiesto declara {expected_size}."
            )
        if sha != expected_sha:
            raise RestoreError(
                f"{source.name} no coincide con su huella SHA-256."
            )
    return size, sha


def _atomic_replace_bytes(target: Path, data: bytes, *, name: str = "") -> None:
    """Escribe un temporal en el directorio destino y lo sustituye."""
    parent = target.parent
    descriptor, temp_name = tempfile.mkstemp(
        prefix=f".qbt-restore-{name or target.name}-", dir=str(parent)
    )
    temp = Path(temp_name)
    try:
        try:
            view = memoryview(data)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise OSError("escritura incompleta")
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        try:
            os.chmod(temp, 0o600)
        except OSError:
            pass
        if _sha256(temp) != hashlib.sha256(data).hexdigest():
            raise RestoreError(f"El temporal de {target.name} no coincide con su contenido.")
        os.replace(temp, target)
        _fsync_directory(parent)
    except BaseException:
        try:
            descriptor  # ya cerrado
        except Exception:
            pass
        try:
            temp.unlink()
        except OSError:
            pass
        raise


def _read_json(path: Path, limit: int, label: str) -> dict:
    data = _read_limited(path, limit)
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RestoreError(f"{label} no es JSON UTF-8 válido.") from None
    if not isinstance(parsed, dict):
        raise RestoreError(f"{label} debe ser un objeto JSON.")
    return parsed


def _validate_entry(entry, name: str, kind: str) -> BackupComponent:
    size = entry.get("bytes")
    sha = entry.get("sha256")
    if type(size) is not int or size <= 0:
        raise RestoreError(f"{MANIFEST_NAME}: tamaño inválido para {name}.")
    if entry.get("kind") != kind:
        raise RestoreError(f"{MANIFEST_NAME}: tipo inválido para {name}.")
    if not isinstance(sha, str) or not _SHA256_RE.match(sha):
        raise RestoreError(f"{MANIFEST_NAME}: huella SHA-256 inválida para {name}.")
    if name == CONFIG_NAME and size > MAX_CONFIG_BYTES:
        raise RestoreError(
            f"La configuración de la copia supera {MAX_CONFIG_BYTES} bytes."
        )
    return BackupComponent(name=name, kind=kind, size=size, sha256=sha)


# --------------------------------------------------------------------------
# Validación del catálogo
# --------------------------------------------------------------------------


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {
        str(row[1])
        for row in connection.execute(f'PRAGMA table_info("{table}")')
    }


def _validate_catalog_bytes(path: Path, work_dir: Path) -> tuple[int, int, int]:
    """Valida una copia privada sin escribir en ella; devuelve versión y recuentos.

    La migración de prueba se ejecuta sobre otra copia, nunca sobre ``path``.
    La copia debe ser un único archivo: un sidecar junto a ella indicaría que
    falta el WAL o que no es el artefacto verificado. Se abre con
    ``immutable=1`` para que la propia validación no cree ``-wal``/``-shm``.
    """
    try:
        with open(path, "rb") as handle:
            if handle.read(16) != b"SQLite format 3\x00":
                raise RestoreError("El catálogo de la copia no es una base SQLite.")
    except OSError as exc:
        raise RestoreError(f"No se pudo leer el catálogo: {exc}") from None
    present = _catalog_sidecars(path)
    if present:
        raise RestoreError(
            "El catálogo de la copia tiene archivos auxiliares de SQLite ("
            + ", ".join(sidecar.name for sidecar in present)
            + "); una copia válida es un único archivo y no se acepta."
        )
    uri = path.as_uri() + "?mode=ro&immutable=1"
    try:
        connection = sqlite3.connect(uri, uri=True)
        try:
            integrity = connection.execute("PRAGMA integrity_check").fetchall()
            if not integrity or any(row[0] != "ok" for row in integrity):
                raise RestoreError(
                    "El catálogo de la copia no supera PRAGMA integrity_check."
                )
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version not in (0, 1, 2, 3, 4, 5, 6, CATALOG_SCHEMA_VERSION):
                raise RestoreError(
                    f"El catálogo tiene una versión de esquema no admitida: {version}."
                )
            tables = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            if "records" not in tables:
                raise RestoreError(
                    "El catálogo no contiene la tabla 'records'; no es un "
                    "catálogo de qbt-elrocho."
                )
            missing = _MIN_RECORD_COLUMNS - _table_columns(connection, "records")
            if missing:
                raise RestoreError(
                    "La tabla 'records' no tiene las columnas esperadas: "
                    + ", ".join(sorted(missing))
                )
            if version >= 4 or "send_history" in tables:
                if "send_history" not in tables:
                    raise RestoreError(
                        "El catálogo declara una versión con historial pero no "
                        "contiene 'send_history'."
                    )
                missing = _MIN_SEND_COLUMNS - _table_columns(connection, "send_history")
                if missing:
                    raise RestoreError(
                        "La tabla 'send_history' no tiene las columnas esperadas: "
                        + ", ".join(sorted(missing))
                    )
            if version >= 6:
                # La versión 6 promete observaciones persistentes; una copia sin
                # esa tabla abriría y luego fallaría al guardar o reimportar.
                if "observed_locations" not in tables:
                    raise RestoreError(
                        f"El catálogo declara la versión {version} pero no contiene la "
                        "tabla 'observed_locations'; no se restaura."
                    )
                missing = _MIN_OBSERVED_COLUMNS - _table_columns(
                    connection, "observed_locations"
                )
                if missing:
                    raise RestoreError(
                        "La tabla 'observed_locations' no tiene las columnas "
                        "esperadas: " + ", ".join(sorted(missing))
                    )
        finally:
            connection.close()
    except sqlite3.Error as exc:
        raise RestoreError(f"El catálogo de la copia no es legible: {exc}") from None

    original_sha = _sha256(path)
    trial_dir = Path(tempfile.mkdtemp(prefix=".qbt-catalog-", dir=work_dir))
    trial = trial_dir / "catalog.sqlite3"
    try:
        _copy_verified(path, trial, limit=None)
        try:
            catalog = Catalog(trial)
        except (CatalogError, sqlite3.Error) as exc:
            raise RestoreError(f"El catálogo no se puede abrir ni migrar: {exc}") from None
        try:
            records = len(catalog.list_records())
            sends = len(catalog.list_sends())
        except CatalogError as exc:
            raise RestoreError(f"El catálogo no se puede leer: {exc}") from None
        finally:
            catalog.close()
    finally:
        shutil.rmtree(trial_dir, ignore_errors=True)
    if _sha256(path) != original_sha:
        raise RestoreError(
            "La validación modificó la copia privada del catálogo; se rechaza."
        )
    return version, records, sends


def _snapshot_catalog(source: Path, target: Path) -> tuple[int, str]:
    """Copia consistente del catálogo con la API de respaldo de SQLite.

    Una copia de bytes del archivo principal puede perder las transacciones
    confirmadas que aún viven en ``-wal`` y quedar desgarrada si otro programa
    hace un checkpoint a la vez. La API de respaldo obtiene una instantánea
    coherente; después se normaliza a modo rollback para que la copia previa sea
    un único archivo sin archivos auxiliares.

    Si no había sidecars, la lectura usa ``immutable=1`` para no crear
    ``-wal``/``-shm`` propios: abrir en ``mode=ro`` un catálogo WAL limpio los
    fabricaría y la restauración se bloquearía a sí misma. ``immutable`` solo
    es seguro con ausencia verificada de WAL; queda una carrera irreducible
    (otro programa puede crearlo justo después), así que al terminar se
    comprueba de nuevo el catálogo y se falla cerrado si cambió.
    """
    sidecars = _catalog_sidecars(source)
    quiescent = not sidecars
    uri = source.as_uri() + (
        "?mode=ro&immutable=1" if quiescent else "?mode=ro"
    )
    before = _hash_regular_file(source)
    try:
        origin = sqlite3.connect(
            uri, uri=True, timeout=BUSY_TIMEOUT_MS / 1000
        )
    except sqlite3.Error as exc:
        raise RestoreError(
            f"No se pudo abrir el catálogo actual para copiarlo: {exc}"
        ) from None
    descriptor = os.open(target, _private_flags(), 0o600)
    os.close(descriptor)
    try:
        try:
            origin.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
            destination = sqlite3.connect(
                str(target), timeout=BUSY_TIMEOUT_MS / 1000
            )
            try:
                origin.backup(destination)
            finally:
                destination.close()
        finally:
            origin.close()
        if quiescent and (
            _catalog_sidecars(source) or _hash_regular_file(source) != before
        ):
            # El WAL pudo crearse entre la comprobación y la apertura; entonces
            # immutable habría ignorado transacciones confirmadas.
            raise RestoreError(
                "El catálogo actual cambió o aparecieron archivos auxiliares "
                "durante la instantánea; la copia previa podría no incluir "
                "transacciones confirmadas y no se publica."
            )
        # El volcado hereda la cabecera WAL del origen. Se pasa a modo
        # rollback: la copia queda completa en un solo archivo y al restaurarla
        # no aparecen sidecars ajenos junto al destino.
        normalize = sqlite3.connect(str(target), timeout=BUSY_TIMEOUT_MS / 1000)
        try:
            mode = normalize.execute("PRAGMA journal_mode=DELETE").fetchone()
            if not mode or str(mode[0]).lower() != "delete":
                raise RestoreError(
                    "No se pudo normalizar la copia previa del catálogo."
                )
        finally:
            normalize.close()
    except sqlite3.Error as exc:
        raise RestoreError(
            f"No se pudo obtener una instantánea consistente del catálogo: {exc}"
        ) from None
    # Los sidecars que haya creado esta misma instantánea son nuestros y se
    # retiran para no confundirlos con los de un programa externo.
    for suffix in SIDECARS:
        try:
            Path(str(target) + suffix).unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise RestoreError(
                f"La instantánea del catálogo dejó archivos auxiliares: {exc}"
            ) from None
    try:
        # ``r+b`` y no ``rb``: en Windows ``os.fsync`` sobre un descriptor de
        # solo lectura puede fallar con un error de argumento; el descriptor
        # debe permitir escritura aunque no se escriba nada.
        with open(target, "r+b") as handle:
            os.fsync(handle.fileno())
        os.chmod(target, 0o600)
    except OSError as exc:
        raise RestoreError(
            f"No se pudo sincronizar la copia previa del catálogo: {exc}"
        ) from None
    return _hash_regular_file(target)


def _validate_previous_component(
    component: BackupComponent, path: Path, work_dir: Path
) -> None:
    """Valida la copia previa antes de publicarla o de volver a escribirla.

    Se rechaza una configuración ilegible o un catálogo que no supera
    ``PRAGMA integrity_check``. El error deja claro que el archivo actual no se
    sobrescribe: se conserva para revisión manual.
    """
    if component.kind == "config":
        try:
            load_config(path)
        except ConfigError as exc:
            raise PreviousDataError(
                "La configuración actual no se puede validar "
                f"({exc}). No se sustituye nada y ese archivo se conserva "
                "intacto para revisión manual."
            ) from None
        return
    try:
        _validate_catalog_bytes(path, work_dir)
    except RestoreError as exc:
        raise PreviousDataError(
            "El catálogo actual no se puede validar "
            f"({exc}). No se sustituye nada y ese archivo se conserva intacto "
            "para revisión manual."
        ) from None


# --------------------------------------------------------------------------
# Inspección
# --------------------------------------------------------------------------


def inspect_backup(
    folder,
    *,
    work_root=None,
    _after_copy=None,
) -> BackupInspection:
    """Valida una copia sin modificar su carpeta y aísla los bytes verificados.

    ``_after_copy`` es una costura de prueba: se invoca con (nombre, ruta de
    origen) tras copiar cada archivo, para simular una modificación concurrente.
    """
    folder = Path(str(folder)).expanduser()
    if folder.is_symlink() or not folder.is_dir():
        raise RestoreError(f"La carpeta indicada no es una carpeta: {folder}")
    manifest = _read_json(folder / MANIFEST_NAME, MAX_MANIFEST_BYTES, MANIFEST_NAME)
    if manifest.get("application") != APPLICATION:
        raise RestoreError("El manifiesto no pertenece a qbt-elrocho.")
    if (
        type(manifest.get("format")) is not int
        or manifest.get("format") != BACKUP_FORMAT_VERSION
    ):
        raise RestoreError(
            f"Formato de copia no admitido: {manifest.get('format')!r}."
        )
    contents = manifest.get("contents")
    if not isinstance(contents, list) or not contents:
        raise RestoreError("El manifiesto no declara ningún componente.")
    components: list[BackupComponent] = []
    seen: set[str] = set()
    for entry in contents:
        if not isinstance(entry, dict):
            raise RestoreError("Cada componente del manifiesto debe ser un objeto.")
        name = entry.get("name")
        if not isinstance(name, str) or name not in COMPONENT_KINDS:
            raise RestoreError(
                f"Nombre de componente no reconocido: {name!r}. Se esperaba "
                "config.json o catalog.sqlite3."
            )
        if name in seen:
            raise RestoreError(f"Componente duplicado en el manifiesto: {name}.")
        seen.add(name)
        if name != Path(name).name or "/" in name or "\\" in name or name in (".", ".."):
            raise RestoreError(f"Nombre de componente inseguro: {name!r}.")
        components.append(_validate_entry(entry, name, COMPONENT_KINDS[name]))
    if not components:
        raise RestoreError("El manifiesto no declara ningún componente válido.")

    # El manifiesto describe el archivo principal; un WAL junto al catálogo
    # contendría transacciones confirmadas que no forman parte de esos bytes.
    # Se comprueba antes de copiar y otra vez después, sin borrar nada.
    if any(component.name == CATALOG_NAME for component in components):
        _refuse_source_sidecars(folder)

    created_at = manifest.get("created_at", "")
    app_version = manifest.get("app_version", "")
    if not isinstance(created_at, str):
        created_at = ""
    if not isinstance(app_version, str):
        app_version = ""

    base = Path(work_root) if work_root is not None else None
    try:
        private_dir = Path(
            tempfile.mkdtemp(prefix=".qbt-restore-inspect-", dir=base)
        )
    except OSError as exc:
        raise RestoreError(
            f"No se pudo crear la carpeta privada de inspección: {exc}"
        ) from None
    try:
        os.chmod(private_dir, 0o700)
    except OSError:
        pass
    try:
        results: list[BackupComponent] = []
        for component in components:
            source = folder / component.name
            target = private_dir / component.name
            size, sha = _copy_verified(
                source,
                target,
                limit=MAX_CONFIG_BYTES if component.kind == "config" else None,
                expected=(component.size, component.sha256),
            )
            if _after_copy is not None:
                _after_copy(component.name, source)
            if component.kind == "catalog":
                # Puerta de la carrera: otro programa pudo abrir la copia y
                # confirmar filas en su WAL durante el tiempo de la copia.
                _refuse_source_sidecars(folder)
            # La fuente no debe cambiar entre la copia y la comprobación: los
            # bytes preparados son los que se validan, y coinciden con el
            # manifiesto; una fuente modificada se detecta al revalidar.
            after = _sha256(source) if source.exists() else ""
            if after != component.sha256:
                raise RestoreError(
                    f"{component.name} cambió mientras se inspeccionaba la copia."
                )
            details: dict[str, object] = {}
            if component.kind == "config":
                try:
                    load_config(target)
                except ConfigError as exc:
                    raise RestoreError(
                        f"La configuración de la copia no es compatible: {exc}"
                    ) from None
            else:
                version, records, sends = _validate_catalog_bytes(target, private_dir)
                details = {
                    "schema_version": version,
                    "records": records,
                    "send_history": sends,
                }
            results.append(
                BackupComponent(
                    name=component.name,
                    kind=component.kind,
                    size=size,
                    sha256=sha,
                    **details,
                )
            )
        # Solo destinos calculados desde el perfil: el manifiesto no se usa
        # para escribir. Aquí no hay perfil todavía; se expone la carpeta.
        return BackupInspection(
            folder=folder,
            created_at=created_at,
            app_version=app_version,
            components=tuple(results),
            private_dir=private_dir,
        )
    except BaseException:
        shutil.rmtree(private_dir, ignore_errors=True)
        raise


# --------------------------------------------------------------------------
# Solicitud preparada
# --------------------------------------------------------------------------


def _request_payload(
    inspection: BackupInspection, destinations: dict[str, Path]
) -> dict:
    return {
        "format": REQUEST_FORMAT,
        "application": APPLICATION,
        "state": STATE_PREPARED,
        "created_at": _now(),
        "source_folder": str(inspection.folder),
        "components": [
            {
                "name": component.name,
                "kind": component.kind,
                "bytes": component.size,
                "sha256": component.sha256,
            }
            for component in inspection.components
        ],
        "destinations": {
            "config": str(destinations["config"]),
            "catalog": str(destinations["catalog"]),
        },
    }


def _catalog_sidecars(catalog: Path) -> list[Path]:
    """Sidecars de SQLite presentes junto al catálogo, sin seguir enlaces."""
    found = []
    for suffix in SIDECARS:
        sidecar = Path(str(catalog) + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            found.append(sidecar)
    return found


def _refuse_sidecars(catalog: Path) -> None:
    """Rechaza escribir con archivos auxiliares de SQLite presentes.

    No se borra ni se ignora ningún sidecar: otra herramienta puede tener el
    catálogo abierto y su contenido no forma parte de la copia verificada.
    """
    present = _catalog_sidecars(catalog)
    if present:
        names = ", ".join(sidecar.name for sidecar in present)
        raise RestoreError(
            f"Existe el archivo auxiliar de SQLite {names}. Cierre "
            "qBittorrent, otra versión de qbt-elrocho o cualquier programa "
            "que use el catálogo antes de restaurar; no se borra a ciegas ni "
            "se continúa escribiendo."
        )


def _refuse_source_sidecars(folder: Path) -> None:
    """Rechaza una copia cuyo catálogo tiene sidecars en su carpeta.

    El manifiesto declara el tamaño y la huella del archivo principal; las
    transacciones confirmadas que solo viven en ``-wal`` no forman parte de
    esos bytes. Restaurar ese archivo perdería filas que el programa externo
    ya confirmó. No se borran los sidecars: se pide cerrar el programa que
    tenga abierta la copia o volver a crearla.
    """
    present = _catalog_sidecars(folder / CATALOG_NAME)
    if present:
        names = ", ".join(sidecar.name for sidecar in present)
        raise RestoreError(
            f"La copia contiene archivos auxiliares de SQLite junto al "
            f"catálogo ({names}). El catálogo declarado en el manifiesto "
            "podría omitir transacciones confirmadas que viven en el WAL; "
            "cierre el programa que tenga abierta esa copia o vuelva a "
            "crearla. No se restaura ni se borra ningún archivo."
        )


def _validate_destinations(
    destinations: dict[str, Path],
    restore_dir: Path,
    *,
    included: set[str] | None = None,
) -> None:
    """Valida solo los destinos que la copia incluye.

    Una copia parcial no debe fallar por el componente ausente: ni sus rutas,
    ni sus permisos, ni sus archivos auxiliares de SQLite se tocan.
    """
    labels = set(destinations) if included is None else set(included)
    if not labels:
        raise RestoreError("La restauración no declara ningún destino incluido.")
    if destinations["config"] == destinations["catalog"]:
        raise RestoreError(
            "Los destinos de configuración y catálogo coinciden; se rechaza."
        )
    for label in sorted(labels):
        path = destinations[label]
        if not path.is_absolute():
            raise RestoreError(f"El destino de {label} debe ser una ruta absoluta.")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise RestoreError(
                f"No se pudo preparar la carpeta del destino de {label}: {exc}"
            ) from None
        if path.is_symlink():
            raise RestoreError(
                f"El destino de {label} es un enlace simbólico; se rechaza: {path}"
            )
        if path.exists() and not path.is_file():
            raise RestoreError(
                f"El destino de {label} no es un archivo regular: {path}"
            )
        try:
            path.relative_to(restore_dir)
        except ValueError:
            pass
        else:
            raise RestoreError(
                f"El destino de {label} cae dentro de la carpeta de restauración: {path}"
            )
    if "catalog" in labels:
        _refuse_sidecars(destinations["catalog"])


def _aside_restore_dir(restore_dir: Path, label: str) -> Path:
    """Aparta el directorio completo con un nombre nuevo y lo devuelve.

    Nunca borra: sirve para retirar de la ruta activa una solicitud o un
    diario sin perder la copia previa, el payload ni la auditoría.
    """
    if not restore_dir.exists():
        raise FileNotFoundError(str(restore_dir))
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    target = restore_dir.with_name(f"{restore_dir.name}-{label}-{stamp}")
    index = 1
    while target.exists():
        target = restore_dir.with_name(f"{restore_dir.name}-{label}-{stamp}-{index}")
        index += 1
    os.replace(restore_dir, target)
    _fsync_directory(target.parent)
    return target


def _stale_restore_dir(restore_dir: Path) -> Path:
    """Aparta un directorio sin solicitud ni diario y devuelve su nueva ruta."""
    return _aside_restore_dir(restore_dir, "anterior")


def prepare_restore(
    settings_path,
    inspection: BackupInspection,
    *,
    config_path=None,
    catalog_path=None,
) -> RestoreRequest:
    """Publica atómicamente una solicitud privada con los bytes verificados."""
    if not isinstance(inspection, BackupInspection):
        raise RestoreError("Se esperaba el resultado de inspect_backup().")
    if not inspection.components:
        raise RestoreError("La inspección no contiene componentes.")
    settings = Path(str(settings_path)).expanduser()
    restore_dir = restore_directory(settings)
    if restore_dir.exists():
        if (restore_dir / JOURNAL_NAME).is_file():
            try:
                journal = _read_journal(restore_dir)
            except RestoreRecoveryError as exc:
                raise PendingRestoreError(
                    "La restauración anterior no se puede verificar; no se "
                    "prepara otra. Cierre la aplicación y revise la carpeta "
                    f"con el mecanismo de consola antes de continuar. {exc}"
                ) from None
            if journal.get("state") not in TERMINAL_STATES:
                raise PendingRestoreError(
                    "Hay una restauración a medio aplicar; no se prepara otra. "
                    "Cierre la aplicación y vuelva a abrirla para completar la "
                    "recuperación."
                )
            # Diario terminal sin limpiar: ya no se escribirá en los destinos.
            # Se aparta completo (sin borrar la copia previa) para publicar la
            # nueva solicitud; la anterior queda disponible para auditoría.
            try:
                _stale_restore_dir(restore_dir)
            except OSError as exc:
                raise PendingRestoreError(
                    "La restauración anterior ya se aplicó, pero no se pudo "
                    f"apartar su carpeta ({restore_dir}): {exc}"
                ) from None
        elif (restore_dir / REQUEST_NAME).exists():
            raise PendingRestoreError(
                "Ya hay una restauración preparada pendiente. Cancélela "
                "explícitamente antes de preparar otra."
            )
    destinations = restore_destinations(
        settings, config_path=config_path, catalog_path=catalog_path
    )
    _validate_destinations(
        destinations,
        restore_dir,
        included={COMPONENT_KINDS[component.name] for component in inspection.components},
    )
    parent = settings.parent
    # El perfil es una carpeta compartida con el INI y otros archivos: no se
    # cambian sus permisos. Solo las carpetas privadas creadas aquí se ajustan.
    try:
        parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".qbt-restore-prepare-", dir=parent))
    except OSError as exc:
        raise RestoreError(
            f"No se pudo preparar la carpeta privada de la solicitud: {exc}"
        ) from None
    try:
        os.chmod(staging, 0o700)
    except OSError:
        pass
    try:
        _ensure_private_dir(staging / PAYLOAD_DIR)
        for component in inspection.components:
            source = inspection.private_file(component.name)
            target = staging / PAYLOAD_DIR / component.name
            _copy_verified(
                source, target, limit=None,
                expected=(component.size, component.sha256),
            )
        # Cada archivo se sincroniza al copiarlo; la entrada del directorio del
        # payload debe ser durable antes de publicar la solicitud.
        _fsync_directory(staging / PAYLOAD_DIR)
        payload = _request_payload(inspection, destinations)
        data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        _write_private(staging / REQUEST_NAME, data)
        _fsync_directory(staging)
        if restore_dir.exists():
            try:
                _stale_restore_dir(restore_dir)
            except OSError as exc:
                raise RestoreError(
                    f"No se pudo apartar la restauración anterior: {exc}"
                ) from None
        try:
            os.replace(staging, restore_dir)
        except OSError as exc:
            if restore_dir.exists():
                raise PendingRestoreError(
                    "Ya hay una restauración preparada pendiente."
                ) from None
            raise RestoreError(
                f"No se pudo publicar la solicitud de restauración: {exc}"
            ) from None
        _fsync_directory(parent)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return RestoreRequest(
        path=restore_dir,
        created_at=payload["created_at"],
        source_folder=payload["source_folder"],
        components=tuple(inspection.components),
        destinations=dict(payload["destinations"]),
    )


def _load_request(restore_dir: Path) -> tuple[dict, list[BackupComponent]]:
    request = _read_json(restore_dir / REQUEST_NAME, MAX_MANIFEST_BYTES, REQUEST_NAME)
    if request.get("format") != REQUEST_FORMAT or request.get("application") != APPLICATION:
        raise RestoreError("La solicitud preparada no tiene el formato esperado.")
    if request.get("state", STATE_PREPARED) != STATE_PREPARED:
        raise RestoreError(
            "La solicitud preparada no está en estado 'prepared'; no se aplica."
        )
    entries = request.get("components")
    if not isinstance(entries, list) or not entries:
        raise RestoreError("La solicitud preparada no declara componentes.")
    components = []
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise RestoreError("Componente no válido en la solicitud preparada.")
        name = entry.get("name")
        if name not in COMPONENT_KINDS or name in seen:
            raise RestoreError(
                f"Componente no válido o duplicado en la solicitud: {name!r}."
            )
        seen.add(name)
        components.append(_validate_entry(entry, name, COMPONENT_KINDS[name]))
    return request, components


def pending_restore(settings_path) -> RestoreRequest | None:
    """Solicitud realmente pendiente de aplicarse.

    Una solicitud residual junto a un diario terminal ya no se aplicará: la
    restauración terminó y solo falta limpiar. Devolverla bloquearía la ventana
    después de un commit correcto. Un diario no terminal tampoco debe
    interpretarse como solicitud pendiente: la aplicación no debería estar
    abierta con ese estado.
    """
    restore_dir = restore_directory(settings_path)
    if not (restore_dir / REQUEST_NAME).is_file():
        return None
    if (restore_dir / JOURNAL_NAME).is_file():
        journal = _read_journal(restore_dir)
        if journal.get("state") in TERMINAL_STATES:
            return None
        raise RestoreError(
            "La restauración quedó a medio aplicar y su recuperación no se ha "
            "completado. No se abre la configuración ni el catálogo con este "
            "perfil hasta resolverlo."
        )
    request, components = _load_request(restore_dir)
    return RestoreRequest(
        path=restore_dir,
        created_at=str(request.get("created_at", "")),
        source_folder=str(request.get("source_folder", "")),
        components=tuple(components),
        destinations=dict(request.get("destinations", {})),
    )


def cancel_pending_restore(settings_path) -> bool:
    """Cancela una solicitud antes de aplicarla; se niega si hay diario.

    Devuelve ``True`` solo si la solicitud dejó de estar pendiente. Si no se
    puede retirar, falla con ``RestoreError`` y no se borra nada más. Cuando el
    contenido de la carpeta impide borrar la solicitud, la carpeta completa se
    aparta con un nombre nuevo: la solicitud ya no se aplica y los datos
    (incluida cualquier copia previa) se conservan para revisión manual.
    """
    restore_dir = restore_directory(settings_path)
    if (restore_dir / JOURNAL_NAME).exists():
        try:
            state = _read_journal(restore_dir).get("state")
        except RestoreError:
            state = None
        if state in TERMINAL_STATES:
            raise RestoreError(
                "La restauración ya terminó; solo quedan restos de la "
                "solicitud. No se cancela ni se revierte nada. Vuelva a abrir "
                "la aplicación para completar la limpieza o, si persiste, "
                "apártela sin borrar nada con "
                f"{restore_cli_command('abandon', settings_path)}."
            )
        raise RestoreError(
            "La restauración ya empezó a aplicarse; no puede cancelarse. "
            "El siguiente arranque la completará o recuperará el estado anterior. "
            "Si el arranque no puede verificar la recuperación, apártela sin "
            "borrar nada con "
            f"{restore_cli_command('abandon', settings_path)}."
        )
    if not (restore_dir / REQUEST_NAME).exists():
        return False
    try:
        (restore_dir / REQUEST_NAME).unlink()
    except OSError as exc:
        try:
            target = _stale_restore_dir(restore_dir)
            _fsync_directory(target.parent)
        except OSError as move_exc:
            raise RestoreError(
                "No se pudo cancelar la restauración preparada: la solicitud "
                f"sigue pendiente en {restore_dir} ({exc}; {move_exc})."
            ) from None
        # Apartada, no borrada: la copia previa y los bytes preparados quedan
        # disponibles para revisión manual, pero ya no se aplican.
        if not (target / ROLLBACK_DIR).exists():
            # Sin copia previa no hay recuperación que conservar; se intenta
            # limpiar el resto, sin que un fallo vuelva a marcar la solicitud.
            shutil.rmtree(target, ignore_errors=True)
        return True
    _fsync_directory(restore_dir)
    payload = restore_dir / PAYLOAD_DIR
    try:
        shutil.rmtree(payload)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise RestoreError(
            "La solicitud se retiró y ya no se aplicará, pero no se pudieron "
            f"borrar los datos preparados en {payload}: {exc}. Bórrelos "
            "manualmente con la aplicación cerrada."
        ) from None
    try:
        (restore_dir / RESULT_NAME).unlink()
    except OSError:
        pass
    _fsync_directory(restore_dir)
    try:
        restore_dir.rmdir()
    except OSError:
        # Queda contenido ajeno a la solicitud (por ejemplo, una copia previa
        # sin diario): se conserva y la próxima preparación lo apartará.
        pass
    return True


# --------------------------------------------------------------------------
# Diario y copia previa
# --------------------------------------------------------------------------


def _write_journal(restore_dir: Path, journal: dict) -> None:
    data = (json.dumps(journal, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    descriptor, temp_name = tempfile.mkstemp(
        prefix=".qbt-journal-", dir=str(restore_dir)
    )
    temp = Path(temp_name)
    try:
        try:
            view = memoryview(data)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise OSError("escritura incompleta")
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(temp, restore_dir / JOURNAL_NAME)
        _fsync_directory(restore_dir)
    except BaseException:
        try:
            temp.unlink()
        except OSError:
            pass
        raise


def _read_journal(restore_dir: Path) -> dict:
    journal = _read_json(restore_dir / JOURNAL_NAME, MAX_MANIFEST_BYTES, JOURNAL_NAME)
    if journal.get("format") != JOURNAL_FORMAT or journal.get("application") != APPLICATION:
        raise RestoreRecoveryError(
            "El diario de restauración no tiene el formato esperado.",
            restore_dir,
            restore_dir / ROLLBACK_DIR,
        )
    if journal.get("state") not in (
        STATE_ROLLBACK_READY, STATE_APPLYING, STATE_COMMITTED, STATE_RECOVERED
    ):
        raise RestoreRecoveryError(
            f"Estado de diario desconocido: {journal.get('state')!r}.",
            restore_dir,
            restore_dir / ROLLBACK_DIR,
        )
    return journal


def _expected_new_hashes(components: list[BackupComponent]) -> dict:
    return {component.name: component.sha256 for component in components}


def _make_rollback(
    restore_dir: Path,
    destinations: dict[str, Path],
    components: list[BackupComponent],
    fault,
) -> dict:
    rollback = restore_dir / ROLLBACK_DIR
    if rollback.exists() or rollback.is_symlink():
        # Nunca se borra una copia previa existente: sin diario no se puede
        # demostrar que no contiene el único estado anterior recuperable.
        raise RestoreError(
            f"Ya existe una copia previa en {rollback}; no se borra ni se "
            "reutiliza. Cancele la restauración o revísela manualmente."
        )
    _ensure_private_dir(rollback)
    metadata: dict[str, dict] = {}
    includes_catalog = any(component.kind == "catalog" for component in components)
    for component in components:
        dest = destinations[component.kind]
        label = component.kind
        fault(f"rollback_copy_{label}")
        if dest.exists():
            if dest.is_symlink() or not dest.is_file():
                raise RestoreError(
                    f"El destino de {label} no es un archivo regular: {dest}"
                )
            target = rollback / (component.name + ".prev")
            if component.kind == "catalog":
                # Se toman dos copias. El volcado con la API de SQLite
                # (``.snapshot``) es el canónico: incluye las transacciones
                # confirmadas del WAL y se normaliza a modo rollback. La copia
                # de bytes (``.prev``) solo se conserva si no había sidecars
                # antes ni después y el archivo permaneció idéntico durante la
                # operación; entonces la recuperación la prefiere para
                # devolver exactamente los mismos bytes. Si esa igualdad no se
                # puede demostrar, se descarta y manda el volcado validado.
                _refuse_sidecars(dest)
                raw_target = rollback / (component.name + ".prev")
                snapshot_target = rollback / (component.name + ".snapshot")
                raw_size, raw_sha = _copy_verified(dest, raw_target, limit=None)
                _refuse_sidecars(dest)
                if _hash_regular_file(dest) != (raw_size, raw_sha):
                    # Cambió durante la copia de bytes: no representa un estado
                    # consistente. Se descarta y manda el volcado de SQLite.
                    raw_target.unlink(missing_ok=True)
                    raw_size, raw_sha = 0, ""
                try:
                    snapshot_size, snapshot_sha = _snapshot_catalog(
                        dest, snapshot_target
                    )
                except PreviousDataError:
                    raise
                except RestoreError as exc:
                    raise PreviousDataError(
                        "El catálogo actual no se puede fotografiar de forma "
                        f"verificable ({exc}). No se sustituye nada y ese "
                        "archivo se conserva intacto para revisión manual."
                    ) from None
                final_size, final_sha = _hash_regular_file(dest)
                _refuse_sidecars(dest)
                # El volcado siempre se valida; si se publica la copia cruda,
                # también se valida antes de darla por buena.
                _validate_previous_component(
                    BackupComponent(
                        name=component.name, kind="catalog",
                        size=snapshot_size, sha256=snapshot_sha,
                    ),
                    snapshot_target,
                    restore_dir,
                )
                if raw_sha and (raw_size, raw_sha) == (final_size, final_sha):
                    _validate_previous_component(
                        BackupComponent(
                            name=component.name, kind="catalog",
                            size=raw_size, sha256=raw_sha,
                        ),
                        raw_target,
                        restore_dir,
                    )
                    backup_name = raw_target.name
                    backup_size, backup_sha = raw_size, raw_sha
                    raw_name, raw_bytes = raw_target.name, raw_size
                else:
                    if raw_target.exists():
                        raw_target.unlink(missing_ok=True)
                    backup_name = snapshot_target.name
                    backup_size, backup_sha = snapshot_size, snapshot_sha
                    raw_name, raw_bytes = "", 0
                metadata[component.name] = {
                    "existed": True,
                    "backup": backup_name,
                    # Estado exacto del destino al publicar la copia previa.
                    "bytes": final_size,
                    "sha256": final_sha,
                    # Bytes reales de la copia previa elegida.
                    "backup_bytes": backup_size,
                    "backup_sha256": backup_sha,
                    # Copia de bytes exacta, solo si coincide con el destino.
                    "raw": raw_name,
                    "raw_bytes": raw_bytes,
                    "raw_sha256": raw_sha if raw_name else "",
                    "snapshot": snapshot_target.name,
                    "snapshot_sha256": snapshot_sha,
                }
                continue
            original_size, original_sha = _hash_regular_file(dest)
            _copy_verified(dest, target, limit=MAX_CONFIG_BYTES)
            metadata[component.name] = {
                "existed": True,
                "backup": target.name,
                # Bytes originales del destino, para detectar cambios externos.
                "bytes": original_size,
                "sha256": original_sha,
                # La configuración se copia en crudo y es byte a byte igual.
                "backup_bytes": original_size,
                "backup_sha256": original_sha,
            }
        else:
            metadata[component.name] = {"existed": False}
    if includes_catalog:
        # Si un programa externo abrió el catálogo durante la instantánea, sus
        # escrituras posteriores no están en la copia y sustituir perdería
        # datos: se falla cerrado antes de publicar el diario.
        _refuse_sidecars(destinations["catalog"])
    # Verificación de la copia previa antes de publicar el diario.
    for component in components:
        entry = metadata[component.name]
        if not entry["existed"]:
            continue
        backup = rollback / entry["backup"]
        backup_sha = entry.get("backup_sha256", entry["sha256"])
        backup_bytes = entry.get("backup_bytes", entry["bytes"])
        if (
            _sha256(backup) != backup_sha
            or backup.stat().st_size != backup_bytes
        ):
            raise RestoreError(
                f"La copia previa de {component.name} no se pudo verificar."
            )
        # JSON y SQLite válidos: una copia previa corrupta no se publica ni se
        # usará después para pisar el destino.
        _validate_previous_component(component, backup, restore_dir)
    meta_payload = {
        "format": REQUEST_FORMAT,
        "components": metadata,
    }
    data = (
        json.dumps(meta_payload, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    _write_private(rollback / ROLLBACK_META_NAME, data)
    _fsync_directory(rollback)
    _fsync_directory(restore_dir)
    return metadata


def _read_rollback_meta(restore_dir: Path) -> dict:
    meta = _read_json(
        restore_dir / ROLLBACK_DIR / ROLLBACK_META_NAME,
        MAX_MANIFEST_BYTES,
        ROLLBACK_META_NAME,
    )
    components = meta.get("components")
    if meta.get("format") != REQUEST_FORMAT or not isinstance(components, dict):
        raise RestoreRecoveryError(
            "La copia previa no tiene metadatos válidos.",
            restore_dir,
            restore_dir / ROLLBACK_DIR,
        )
    return components


def _previous_backup(rollback: Path, entry: dict) -> tuple[Path, int, str]:
    """Copia previa que se usará para recuperar, con sus bytes y huella.

    Se prefiere la copia de bytes exacta solo cuando su huella coincide con el
    estado que tenía el destino al publicar el diario. Así la recuperación
    devuelve exactamente los mismos bytes sin depender de cómo SQLite reescriba
    la cabecera al volcar. Si no coincide, se usa el volcado validado.
    """
    backup_name = str(entry.get("backup", ""))
    backup_bytes = entry.get("backup_bytes", entry.get("bytes", 0))
    backup_sha = entry.get("backup_sha256", entry.get("sha256", ""))
    raw_name = str(entry.get("raw", "") or "")
    raw_sha = str(entry.get("raw_sha256", "") or "")
    if (
        raw_name
        and raw_sha
        and raw_sha == entry.get("sha256")
        and type(entry.get("raw_bytes")) is int
    ):
        candidate = rollback / raw_name
        if candidate.is_file() and not candidate.is_symlink():
            return candidate, entry["raw_bytes"], raw_sha
    return rollback / backup_name, backup_bytes, backup_sha


def _verify_payload(
    restore_dir: Path, components: list[BackupComponent]
) -> None:
    """Verifica los bytes preparados sin escribir ni crear temporales.

    Una verificación anterior pudo morir justo tras crear su archivo temporal;
    por eso aquí se hashea en el sitio: así ningún resto previo puede impedir
    la siguiente apertura.
    """
    for component in components:
        path = restore_dir / PAYLOAD_DIR / component.name
        size, sha = _hash_regular_file(
            path,
            limit=MAX_CONFIG_BYTES if component.kind == "config" else None,
        )
        if size != component.size or sha != component.sha256:
            raise RestoreError(
                f"La copia preparada de {component.name} no coincide con la "
                "solicitud; no se sustituye nada."
            )


def _matrix_destinations(journal: dict, destinations: dict[str, Path], restore_dir: Path) -> None:
    recorded = journal.get("destinations")
    if not isinstance(recorded, dict):
        raise RestoreRecoveryError(
            "El diario no declara destinos.", restore_dir, restore_dir / ROLLBACK_DIR
        )
    for label, path in destinations.items():
        if recorded.get(label) != str(path):
            raise RestoreRecoveryError(
                f"El diario apunta a otro destino de {label} "
                f"({recorded.get(label)!r}); no se escribe nada. Se esperaba {path}.",
                restore_dir,
                restore_dir / ROLLBACK_DIR,
            )


def _cleanup_applied(
    restore_dir: Path,
    outcome_state: str,
    destinations: dict[str, Path],
    detail: str = "",
) -> str:
    """Retira solicitud y diario tras confirmar o recuperar.

    Devuelve un aviso si la limpieza no se pudo completar; los llamadores
    exigen que solicitud y diario hayan desaparecido antes de abrir la ventana.
    El orden importa: primero el resultado (auditoría), después la solicitud y
    solo al final el diario. Si algo falla, el diario permanece en un estado
    terminal para que el próximo arranque reintente la limpieza sin volver a
    aplicar nada ni borrar la copia previa. El payload solo se borra cuando ya
    no hay diario ni solicitud, y su borrado es best-effort: un resto privado
    no se puede reaplicar y no justifica perder la auditoría.
    """
    result = {
        "format": REQUEST_FORMAT,
        "state": outcome_state,
        "finished_at": _now(),
        "destinations": {label: str(path) for label, path in destinations.items()},
        "detail": detail,
    }
    data = (json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    temp = restore_dir / ".result.tmp"
    try:
        temp.unlink()
    except OSError:
        pass
    try:
        _write_private(temp, data)
        os.replace(temp, restore_dir / RESULT_NAME)
        _fsync_directory(restore_dir)
    except OSError as exc:
        return (
            "No se pudo escribir el resultado de la restauración "
            f"({exc}); se conserva el diario y se reintentará la limpieza."
        )
    try:
        (restore_dir / REQUEST_NAME).unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        return (
            "La restauración está verificada, pero no se pudo retirar la "
            f"solicitud preparada ({exc}). Se conservan el diario, el payload "
            "y la copia previa; la limpieza se reintentará en el próximo "
            "arranque."
        )
    _fsync_directory(restore_dir)
    try:
        (restore_dir / JOURNAL_NAME).unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        return (
            "La restauración está verificada, pero no se pudo retirar el "
            f"diario ({exc}). Se conserva la copia previa; el próximo arranque "
            "volverá a verificar el estado."
        )
    _fsync_directory(restore_dir)
    if outcome_state != "recovered":
        # Tras una recuperación se conserva la copia preparada intacta para
        # diagnóstico; aquí ya no hay solicitud ni diario que la reapliquen.
        shutil.rmtree(restore_dir / PAYLOAD_DIR, ignore_errors=True)
    return ""


def _included_destinations(
    destinations: dict[str, Path], names: tuple[str, ...] | list[str]
) -> dict[str, Path]:
    """Solo los destinos que la copia incluye: una copia parcial no toca el resto."""
    kinds = {COMPONENT_KINDS[name] for name in names if name in COMPONENT_KINDS}
    return {label: path for label, path in destinations.items() if label in kinds}


def _cleanup_incomplete(restore_dir: Path) -> bool:
    """La solicitud o el diario siguen presentes: la limpieza no es verificable."""
    request = restore_dir / REQUEST_NAME
    journal = restore_dir / JOURNAL_NAME
    return (
        request.exists() or request.is_symlink()
        or journal.exists() or journal.is_symlink()
    )


def _require_cleanup_complete(
    restore_dir: Path, warning: str, settings_path
) -> None:
    """Falla cerrado si quedan solicitud o diario tras un estado terminal.

    Abrir la ventana con ellos reabriría la restauración en el siguiente
    arranque. Se conserva todo y se indica el mecanismo de consola.
    """
    if not _cleanup_incomplete(restore_dir):
        return
    detail = f" {warning}" if warning else ""
    raise RestoreRecoveryError(
        "La restauración tiene un estado terminal ya verificado, pero no se "
        "pudo retirar la solicitud o el diario; no se abre la aplicación para "
        f"no volver a aplicarla.{detail}\n"
        + startup_recovery_hint(settings_path),
        restore_dir,
        restore_dir / ROLLBACK_DIR,
    )


def _outcome(
    state: str, destinations: dict[str, Path], restore_dir: Path, detail: str = ""
) -> RestoreOutcome:
    return RestoreOutcome(
        state=state,
        destinations=dict(destinations),
        rollback_path=restore_dir / ROLLBACK_DIR,
        detail=detail,
    )


def _verify_destination_hashes(destinations: dict[str, Path], expected: dict) -> None:
    for name, sha in expected.items():
        kind = COMPONENT_KINDS[name]
        path = destinations[kind]
        if not path.is_file() or path.is_symlink():
            raise RestoreError(f"Falta el destino restaurado de {name}: {path}")
        if _sha256(path) != sha:
            raise RestoreError(
                f"El destino de {name} no coincide con la huella esperada."
            )


def _replace_from_payload(
    payload: Path,
    target: Path,
    expected_sha: str,
    label: str,
    *,
    guard=None,
    verify_destination=None,
) -> None:
    """Sustituye ``target`` con los bytes preparados, ya verificados.

    ``guard`` se ejecuta inmediatamente antes y después de ``os.replace``: es la
    última comprobación posible de sidecars externos. Si aparece uno, la
    excepción detiene la sustitución o la recuperación, sin borrar el sidecar.
    ``verify_destination`` se ejecuta justo antes del reemplazo para no pisar un
    cambio externo confirmado entre la copia previa y este punto; lanza
    ``PreviousDataError`` y conserva el archivo ajeno.
    """
    try:
        info = os.lstat(payload)
    except OSError as exc:
        raise RestoreError(f"No se pudo leer el archivo preparado de {label}: {exc}") from None
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise RestoreError(f"El archivo preparado de {label} no es un archivo regular.")
    digest = hashlib.sha256()
    descriptor, temp_name = tempfile.mkstemp(
        prefix=f".qbt-restore-{label}-", dir=str(target.parent)
    )
    temp = Path(temp_name)
    source = os.open(
        payload, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    )
    try:
        try:
            while True:
                block = os.read(source, 1024 * 1024)
                if not block:
                    break
                digest.update(block)
                view = memoryview(block)
                while view:
                    written = os.write(descriptor, view)
                    if written <= 0:
                        raise OSError("escritura incompleta")
                    view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        os.close(source)
    try:
        try:
            os.chmod(temp, 0o600)
        except OSError:
            pass
        if digest.hexdigest() != expected_sha:
            raise RestoreError(
                f"El contenido preparado de {label} no coincide con su huella."
            )
        if verify_destination is not None:
            verify_destination()
        if guard is not None:
            guard()
        os.replace(temp, target)
        if guard is not None:
            guard()
        _fsync_directory(target.parent)
    except BaseException:
        try:
            temp.unlink()
        except OSError:
            pass
        raise


# --------------------------------------------------------------------------
# Recuperación
# --------------------------------------------------------------------------


def _destination_state(path: Path) -> tuple[str, str]:
    """Estado actual de un destino, sin escribir: (tipo, SHA-256).

    ``absent``, ``file``, ``symlink`` u ``other``. Solo los archivos regulares
    tienen huella; un enlace o una carpeta nunca se consideran parte de la
    restauración.
    """
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return "absent", ""
    except OSError as exc:
        raise RestoreError(f"No se pudo leer el destino {path}: {exc}") from None
    if stat.S_ISLNK(info.st_mode):
        return "symlink", ""
    if not stat.S_ISREG(info.st_mode):
        return "other", ""
    return "file", _sha256(path)


def _ensure_destination_unchanged(dest: Path, entry: dict, label: str) -> None:
    """Comprueba justo antes de sustituir que el destino no cambió.

    La copia previa se publicó con la huella del destino; si otro programa lo
    modificó después, sustituirlo perdería esa confirmación. Se falla cerrado
    conservando el archivo externo y el diario.
    """
    state, current = _destination_state(dest)
    if entry.get("existed"):
        if state != "file" or current != entry.get("sha256"):
            raise PreviousDataError(
                f"El destino de {label} cambió fuera de esta restauración "
                "justo antes de sustituirlo; no se sustituye ese destino y "
                "el archivo externo se conserva."
            )
    elif state != "absent":
        raise PreviousDataError(
            f"El destino de {label} apareció fuera de esta restauración "
            "justo antes de sustituirlo; no se sustituye ese destino y el "
            "archivo externo se conserva."
        )


def _mismatched_destinations(
    destinations: dict[str, Path], expected: dict
) -> list[str]:
    """Componentes cuyo destino ya no tiene la huella esperada (solo lectura)."""
    changed = []
    for name, sha in expected.items():
        kind = COMPONENT_KINDS.get(name)
        if kind is None or kind not in destinations:
            continue
        try:
            state, current = _destination_state(destinations[kind])
        except RestoreError:
            changed.append(name)
            continue
        if state != "file" or current != sha:
            changed.append(name)
    return changed


def _restore_originals(
    restore_dir: Path,
    journal: dict,
    destinations: dict[str, Path],
    components: list[BackupComponent],
    fault,
    settings_path=None,
) -> None:
    """Recupera desde la copia previa sin borrar ni pisar cambios externos.

    Solo se invoca en estado ``applying``: en ``rollback_ready`` no se sustituyó
    nada y no hay que tocar los destinos. Primero se comprueba cada destino
    contra la huella original y la preparada; solo lo que coincide con esta
    última se revierte. Cualquier otro contenido es un cambio externo y detiene
    la recuperación antes de escribir nada.
    """
    metadata = _read_rollback_meta(restore_dir)
    rollback = restore_dir / ROLLBACK_DIR
    sources: dict[str, tuple[Path, int, str]] = {}
    for component in components:
        entry = metadata.get(component.name)
        if not isinstance(entry, dict) or type(entry.get("existed")) is not bool:
            raise RestoreRecoveryError(
                f"Los metadatos de la copia previa de {component.name} no son válidos.",
                restore_dir,
                rollback,
            )
        if entry["existed"]:
            for field in ("backup", "raw", "snapshot"):
                name = str(entry.get(field, "") or "")
                if not name:
                    continue
                candidate = rollback / name
                if candidate.name in ("", ".", "..") or candidate.parent != rollback:
                    raise RestoreRecoveryError(
                        f"Ruta de copia previa insegura para {component.name}.",
                        restore_dir,
                        rollback,
                    )
            source, source_bytes, source_sha = _previous_backup(rollback, entry)
            if source.parent != rollback or source.name in ("", ".", ".."):
                raise RestoreRecoveryError(
                    f"Ruta de copia previa insegura para {component.name}.",
                    restore_dir,
                    rollback,
                )
            exists = source.is_file() and not source.is_symlink()
            if (
                not exists
                or source_bytes != source.stat().st_size
                or _sha256(source) != source_sha
            ):
                raise RestoreRecoveryError(
                    f"La copia previa de {component.name} falta o no coincide "
                    f"con su huella. Destinos incluidos: "
                    + ", ".join(str(path) for path in destinations.values()),
                    restore_dir,
                    rollback,
                )
            sources[component.name] = (source, source_bytes, source_sha)
    # La copia previa debe ser JSON/SQLite válida antes de volver a escribirla:
    # una copia corrupta no debe pisar un destino que quizá sea recuperable.
    for component in components:
        entry = metadata[component.name]
        if not entry["existed"]:
            continue
        try:
            _validate_previous_component(
                component, sources[component.name][0], restore_dir
            )
        except RestoreError as exc:
            raise RestoreRecoveryError(
                f"La copia previa de {component.name} no es válida; no se "
                f"escribe nada. {exc}",
                restore_dir,
                rollback,
            ) from None
    # Planificación sin escrituras: detectar conflictos antes de tocar nada.
    plan: list[tuple[BackupComponent, str]] = []
    conflicts: list[tuple[Path, str]] = []
    for component in components:
        entry = metadata[component.name]
        dest = destinations[component.kind]
        state, sha = _destination_state(dest)
        if entry["existed"]:
            original_sha = entry["sha256"]
            backup_sha = entry.get("backup_sha256", original_sha)
            if state == "file" and sha == original_sha:
                plan.append((component, "keep"))
            elif state == "file" and sha == backup_sha:
                # La recuperación se interrumpió después de escribir la
                # instantánea: ya representa el estado anterior validado.
                plan.append((component, "keep"))
            elif state == "file" and component.sha256 and sha == component.sha256:
                plan.append((component, "restore"))
            else:
                conflicts.append(
                    (dest, "no coincide ni con el estado anterior ni con el preparado")
                )
        else:
            if state == "absent":
                plan.append((component, "keep"))
            elif state == "file" and component.sha256 and sha == component.sha256:
                plan.append((component, "delete"))
            else:
                conflicts.append((dest, "apareció fuera de esta restauración"))
    if conflicts:
        detail = "\n".join(f"• {path} ({reason})" for path, reason in conflicts)
        hint = (
            f"\n{startup_recovery_hint(settings_path)}" if settings_path else ""
        )
        raise RestoreRecoveryError(
            "No se recupera el estado anterior porque un destino cambió fuera "
            "de esta restauración; no se sobrescribe ni se borra nada.\n"
            f"{detail}{hint}",
            restore_dir,
            rollback,
        )
    for component, action in plan:
        if action == "keep":
            continue
        label = component.kind
        entry = metadata[component.name]
        dest = destinations[label]
        fault(f"recovery_before_restore_{label}")
        # Guarda inmediata antes de escribir o borrar el catálogo: el fallo
        # inyectado y cualquier programa externo pueden crear el WAL entre la
        # planificación y este punto. Nunca se borra el sidecar.
        if label == "catalog":
            try:
                _refuse_sidecars(dest)
            except RestoreError as exc:
                raise RestoreRecoveryError(
                    "No se recupera el catálogo porque aparecieron archivos "
                    f"auxiliares de SQLite antes de escribirlo ({exc}) No se "
                    "ha sustituido ni borrado el catálogo. El diario se "
                    "conserva para que el arranque siga bloqueado.",
                    restore_dir,
                    rollback,
                ) from None
        # El destino debe seguir exactamente en el estado que dejó esta
        # restauración (los bytes preparados); cualquier otra cosa es un
        # cambio externo que no se pisa ni se elimina.
        state, current = _destination_state(dest)
        if (
            state != "file"
            or not component.sha256
            or current != component.sha256
        ):
            raise RestoreRecoveryError(
                f"El destino de {label} cambió fuera de esta restauración "
                "justo antes de recuperarlo; no se sobrescribe ni se borra "
                "nada. El diario se conserva para revisión manual.",
                restore_dir,
                rollback,
            )
        if action == "restore":
            source, _source_bytes, source_sha = sources[component.name]
            data = source.read_bytes()
            if hashlib.sha256(data).hexdigest() != source_sha:
                raise RestoreRecoveryError(
                    f"La copia previa de {component.name} cambió durante la recuperación.",
                    restore_dir,
                    rollback,
                )
            _atomic_replace_bytes(dest, data, name=component.name)
        else:
            if dest.is_symlink() or not dest.is_file():
                raise RestoreRecoveryError(
                    f"El destino creado de {component.name} no es un archivo "
                    f"regular; no se elimina: {dest}",
                    restore_dir,
                    rollback,
                )
            dest.unlink()
            _fsync_directory(dest.parent)
        fault(f"recovery_after_restore_{label}")
        if label == "catalog":
            try:
                _refuse_sidecars(dest)
            except RestoreError as exc:
                # La sustitución ya ocurrió y el WAL ajeno puede describir el
                # archivo anterior. No se puede deshacer sin arriesgar más
                # datos: se falla cerrado y se conserva el diario no terminal.
                raise RestoreRecoveryError(
                    "Aparecieron archivos auxiliares de SQLite justo después "
                    f"de recuperar el catálogo ({exc}) El catálogo puede "
                    "contener una mezcla entre los bytes restaurados y el WAL "
                    "ajeno. No se borra ningún sidecar ni se confirma la "
                    "recuperación: el diario se conserva para revisión manual.",
                    restore_dir,
                    rollback,
                ) from None
        # Verificación inmediata del efecto de la acción.
        state, current = _destination_state(dest)
        if action == "restore":
            accepted = {
                entry["sha256"],
                entry.get("backup_sha256", entry["sha256"]),
            }
            if state != "file" or current not in accepted:
                raise RestoreRecoveryError(
                    f"La recuperación de {component.name} no se pudo verificar.",
                    restore_dir,
                    rollback,
                )
        elif state != "absent":
            raise RestoreRecoveryError(
                f"La recuperación no eliminó el destino creado de {component.name}.",
                restore_dir,
                rollback,
            )
    # Verificar que el estado anterior quedó restaurado.
    for component in components:
        entry = metadata[component.name]
        dest = destinations[component.kind]
        state, sha = _destination_state(dest)
        if entry["existed"]:
            accepted = {
                entry["sha256"],
                entry.get("backup_sha256", entry["sha256"]),
            }
            if state != "file" or sha not in accepted:
                raise RestoreRecoveryError(
                    f"La recuperación de {component.name} no se pudo verificar.",
                    restore_dir,
                    rollback,
                )
        elif state != "absent":
            raise RestoreRecoveryError(
                f"La recuperación no eliminó el destino creado de {component.name}.",
                restore_dir,
                rollback,
            )


def recover_interrupted_restore(
    settings_path,
    *,
    config_path=None,
    catalog_path=None,
    fault=None,
) -> RestoreOutcome | None:
    """Recupera el estado previo si hay diario; no toca datos sin él."""
    restore_dir = restore_directory(settings_path)
    if not (restore_dir / JOURNAL_NAME).is_file():
        return None
    destinations = restore_destinations(
        settings_path, config_path=config_path, catalog_path=catalog_path
    )
    fault = fault or (lambda name: None)
    rollback = restore_dir / ROLLBACK_DIR
    try:
        journal = _read_journal(restore_dir)
        state = journal.get("state")
        if state == STATE_COMMITTED:
            expected = journal.get("expected")
            if not isinstance(expected, dict):
                raise RestoreRecoveryError(
                    "El diario confirmado no declara huellas esperadas.",
                    restore_dir,
                    rollback,
                )
            unknown = set(expected) - set(COMPONENT_KINDS)
            if unknown:
                raise RestoreRecoveryError(
                    "El diario confirmado declara componentes no reconocidos: "
                    + ", ".join(sorted(str(item) for item in unknown)),
                    restore_dir,
                    rollback,
                )
            names = [name for name in COMPONENT_ORDER if name in expected]
            included = _included_destinations(destinations, names)
            # La confirmación se escribió después de verificar los destinos.
            # Si ahora no coinciden, el cambio es posterior y legítimo: no se
            # revierte ni se bloquea el arranque; solo se informa.
            changed = _mismatched_destinations(included, expected)
            detail = ""
            if changed:
                detail = (
                    "El destino cambió después de confirmar la restauración; "
                    "se conserva tal cual, sin revertirlo: "
                    + ", ".join(
                        str(included[COMPONENT_KINDS[name]]) for name in changed
                    )
                    + "."
                )
            warning = _cleanup_applied(
                restore_dir, STATE_COMMITTED, included, detail=detail
            )
            _require_cleanup_complete(restore_dir, warning, settings_path)
            text = " ".join(part for part in (detail, warning) if part)
            return _outcome(STATE_COMMITTED, included, restore_dir, text)
        expected = journal.get("expected_new")
        if not isinstance(expected, dict):
            raise RestoreRecoveryError(
                "El diario no declara los componentes que se aplicaban.",
                restore_dir,
                rollback,
            )
        names = [name for name in COMPONENT_ORDER if name in expected]
        unknown = set(expected) - set(COMPONENT_KINDS)
        if unknown or not names:
            raise RestoreRecoveryError(
                "El diario declara componentes no reconocidos: "
                + ", ".join(sorted(str(item) for item in unknown or expected)),
                restore_dir,
                rollback,
            )
        included = _included_destinations(destinations, names)
        if state == STATE_RECOVERED:
            # Transición terminal ya durable: no se vuelve a tocar ningún
            # destino, solo se reintenta la limpieza pendiente.
            detail = (
                "La recuperación ya estaba verificada; se completó la limpieza "
                "pendiente."
            )
            warning = _cleanup_applied(
                restore_dir, STATE_RECOVERED, included, detail=detail
            )
            _require_cleanup_complete(restore_dir, warning, settings_path)
            if warning:
                detail = f"{detail} {warning}"
            return _outcome(STATE_RECOVERED, included, restore_dir, detail)
        if state == STATE_APPLYING:
            # Solo los destinos incluidos: una copia parcial no debe fallar
            # por el componente ausente ni por sus archivos auxiliares.
            _matrix_destinations(journal, included, restore_dir)
            # Los sidecars de SQLite no se borran ni se ignoran. Si existen, no
            # se toca el catálogo; aun así se restauran los demás destinos
            # (por ejemplo, la configuración), que son independientes. Después
            # se falla cerrado para que no se abra la aplicación con una
            # posible mezcla entre el catálogo y un WAL ajeno.
            catalog_blocked = ""
            if "catalog" in included:
                try:
                    _refuse_sidecars(destinations["catalog"])
                except RestoreError as exc:
                    catalog_blocked = str(exc)
            components = [
                BackupComponent(
                    name=name,
                    kind=COMPONENT_KINDS[name],
                    size=0,
                    sha256=expected[name],
                )
                for name in names
                if not (catalog_blocked and COMPONENT_KINDS[name] == "catalog")
            ]
            if components:
                _restore_originals(
                    restore_dir,
                    journal,
                    included,
                    components,
                    fault,
                    settings_path=settings_path,
                )
            if catalog_blocked:
                raise RestoreRecoveryError(
                    "El catálogo no se recupera porque hay archivos auxiliares "
                    f"de SQLite ({catalog_blocked}) Los demás destinos se "
                    "restauraron y verificaron. No se abre la aplicación: el "
                    "catálogo puede contener una mezcla y no se borra ningún "
                    "sidecar a ciegas.\n"
                    + startup_recovery_hint(settings_path),
                    restore_dir,
                    rollback,
                )
        # En rollback_ready no se sustituyó nada: no se toca ningún destino.
        # La transición terminal se escribe y sincroniza ANTES de limpiar; si
        # la limpieza falla, el próximo arranque no reaplica la recuperación.
        journal["state"] = STATE_RECOVERED
        journal["recovered_at"] = _now()
        fault("before_journal_recovered")
        # Última guarda antes del estado terminal: un sidecar que aparezca aquí
        # ya no se puede revertir sin riesgo, pero nunca se confirma la
        # recuperación ni se borra nada. El diario queda en ``applying`` para
        # que el arranque siga bloqueado y no se abra una posible mezcla.
        # En ``rollback_ready`` no se sustituyó ningún destino: un WAL no es
        # una mezcla y no debe impedir cerrar la recuperación.
        if state != STATE_ROLLBACK_READY and "catalog" in included:
            try:
                _refuse_sidecars(destinations["catalog"])
            except RestoreError as exc:
                raise RestoreRecoveryError(
                    "Aparecieron archivos auxiliares de SQLite antes de "
                    f"confirmar la recuperación ({exc}) No se escribe el "
                    "estado terminal y no se borra ningún sidecar. El "
                    "catálogo puede contener una mezcla entre los bytes "
                    "restaurados y el WAL ajeno; el diario se conserva para "
                    "revisión manual.",
                    restore_dir,
                    rollback,
                ) from None
        _write_journal(restore_dir, journal)
        fault("journal_recovered")
        detail = "Estado anterior recuperado tras una interrupción."
        if state == STATE_ROLLBACK_READY:
            detail = (
                "La restauración no llegó a aplicarse; no se modificó ningún "
                "dato y solo se retiró la solicitud."
            )
        warning = _cleanup_applied(
            restore_dir, STATE_RECOVERED, included, detail=detail
        )
        _require_cleanup_complete(restore_dir, warning, settings_path)
        if warning:
            detail = f"{detail} {warning}"
        return _outcome(STATE_RECOVERED, included, restore_dir, detail)
    except RestoreRecoveryError:
        raise
    except RestoreError as exc:
        raise RestoreRecoveryError(
            str(exc), restore_dir, restore_dir / ROLLBACK_DIR
        ) from None
    except (OSError, sqlite3.Error) as exc:
        raise RestoreRecoveryError(
            f"No se pudo recuperar el estado anterior: {exc}",
            restore_dir,
            restore_dir / ROLLBACK_DIR,
        ) from None
    except Exception as exc:  # incluye fallos inyectados y errores inesperados
        raise RestoreRecoveryError(
            f"La recuperación se interrumpió: {exc}",
            restore_dir,
            restore_dir / ROLLBACK_DIR,
        ) from None


# --------------------------------------------------------------------------
# Aplicación
# --------------------------------------------------------------------------


def apply_pending_restore(
    settings_path,
    *,
    config_path=None,
    catalog_path=None,
    fault=None,
) -> RestoreOutcome | None:
    """Aplica una solicitud preparada; recupera el estado previo si falla."""
    fault = fault or (lambda name: None)
    restore_dir = restore_directory(settings_path)
    if not restore_dir.exists():
        return None
    destinations = restore_destinations(
        settings_path, config_path=config_path, catalog_path=catalog_path
    )
    if (restore_dir / JOURNAL_NAME).is_file():
        return recover_interrupted_restore(
            settings_path,
            config_path=config_path,
            catalog_path=catalog_path,
            fault=fault,
        )
    if not (restore_dir / REQUEST_NAME).is_file():
        return None
    # Sin diario no consta que se sustituyera nada, pero una copia previa
    # existente puede ser el único estado anterior recuperable: no se borra ni
    # se sobrescribe. Se falla cerrado conservándola.
    rollback = restore_dir / ROLLBACK_DIR
    if rollback.exists() or rollback.is_symlink():
        raise RestoreRecoveryError(
            "La carpeta de restauración contiene una copia previa "
            f"({rollback}) sin diario. No se puede verificar si se aplicó algo "
            "ni cuál es el estado anterior, así que no se aplica, no se borra "
            "y no se abre la aplicación. Revise esa carpeta o aparte la "
            "solicitud sin perder la copia.\n"
            + startup_recovery_hint(settings_path),
            restore_dir,
            rollback,
        )
    # Solicitud aún no aplicada: se aplica en este arranque.
    request, components = _load_request(restore_dir)
    included_labels = {component.kind for component in components}
    _validate_destinations(
        destinations, restore_dir, included=included_labels
    )
    _verify_payload(restore_dir, components)
    # Validación de los bytes preparados (configuración y catálogo).
    requested_destinations = request.get("destinations")
    if not isinstance(requested_destinations, dict) or any(
        requested_destinations.get(label) != str(path)
        for label, path in destinations.items()
        if label in included_labels
    ):
        raise RestoreError(
            "La solicitud se preparó para otros destinos. No se sustituye "
            "nada. Cancele la solicitud con la ventana abierta o, con la "
            "aplicación cerrada, con "
            f"{restore_cli_command('cancel', settings_path)}."
        )
    for component in components:
        payload = restore_dir / PAYLOAD_DIR / component.name
        if component.kind == "config":
            try:
                load_config(payload)
            except ConfigError as exc:
                raise RestoreError(
                    f"La configuración preparada no es válida: {exc}"
                ) from None
        else:
            _validate_catalog_bytes(payload, restore_dir / PAYLOAD_DIR)
    # Guarda inmediata tras la verificación: un programa externo pudo abrir el
    # catálogo y crear sidecars desde la comprobación inicial. Se falla cerrado
    # antes de fotografiar o sustituir nada.
    if "catalog" in included_labels:
        _refuse_sidecars(destinations["catalog"])

    journal = {
        "format": JOURNAL_FORMAT,
        "application": APPLICATION,
        "state": STATE_ROLLBACK_READY,
        "created_at": _now(),
        "destinations": {label: str(path) for label, path in destinations.items()},
        "expected": _expected_new_hashes(components),
        "expected_new": _expected_new_hashes(components),
    }
    included = _included_destinations(
        destinations, [component.name for component in components]
    )
    cleanup_warning = ""
    try:
        metadata = _make_rollback(restore_dir, destinations, components, fault)
        # Ningún destino debe haber cambiado mientras se copiaba: la copia
        # previa debe representar exactamente el estado que se va a sustituir.
        for component in components:
            entry = metadata[component.name]
            state, current = _destination_state(destinations[component.kind])
            if entry["existed"]:
                if state != "file" or current != entry["sha256"]:
                    raise PreviousDataError(
                        f"El destino de {component.kind} cambió mientras se "
                        "preparaba la copia previa; no se sustituye nada y no "
                        "se sobrescribe ese archivo."
                    )
            elif state != "absent":
                raise PreviousDataError(
                    f"El destino de {component.kind} apareció mientras se "
                    "preparaba la copia previa; no se sustituye nada y no se "
                    "sobrescribe ese archivo."
                )
        journal["rollback"] = metadata
        fault("before_journal_rollback_ready")
        _write_journal(restore_dir, journal)
        fault("journal_rollback_ready")
        journal["state"] = STATE_APPLYING
        fault("before_journal_applying")
        _write_journal(restore_dir, journal)
        fault("journal_applying")
        # Última guarda antes de tocar destinos. El diario ya está en
        # «applying»: si algo cambia aquí, la recuperación restaurará la copia
        # previa validada.
        if "catalog" in included_labels:
            _refuse_sidecars(destinations["catalog"])
        for component in components:
            label = component.kind
            fault(f"before_replace_{label}")
            _replace_from_payload(
                restore_dir / PAYLOAD_DIR / component.name,
                destinations[label],
                component.sha256,
                label,
                guard=(
                    (lambda: _refuse_sidecars(destinations["catalog"]))
                    if label == "catalog" else None
                ),
                verify_destination=lambda component=component, label=label: (
                    _ensure_destination_unchanged(
                        destinations[label],
                        metadata[component.name],
                        label,
                    )
                ),
            )
            fault(f"after_replace_{label}")
        _verify_destination_hashes(
            destinations, _expected_new_hashes(components)
        )
        fault("verify_final")
        journal["state"] = STATE_COMMITTED
        fault("before_journal_committed")
        # Antes del estado terminal: un sidecar aparecido tras la última guarda
        # impide confirmar. La recuperación posterior conservará el diario.
        if "catalog" in included_labels:
            try:
                _refuse_sidecars(destinations["catalog"])
            except RestoreError as exc:
                raise RestoreError(
                    "Aparecieron archivos auxiliares de SQLite antes de "
                    f"confirmar la restauración ({exc}) No se escribe el "
                    "estado terminal. El catálogo puede contener una mezcla "
                    "entre los bytes restaurados y el WAL ajeno; no se borra "
                    "ningún sidecar."
                ) from None
        _write_journal(restore_dir, journal)
        fault("journal_committed")
        cleanup_warning = _cleanup_applied(
            restore_dir, STATE_COMMITTED, included
        )
    except BaseException as exc:
        if (restore_dir / JOURNAL_NAME).is_file():
            try:
                outcome = recover_interrupted_restore(
                    settings_path,
                    config_path=config_path,
                    catalog_path=catalog_path,
                )
            except RestoreRecoveryError as recovery_exc:
                raise RestoreRecoveryError(
                    "La restauración no se pudo completar de forma verificable; "
                    f"no se abre la aplicación. {recovery_exc}",
                    restore_dir,
                    restore_dir / ROLLBACK_DIR,
                ) from None
            if outcome is not None:
                detail = f"Fallo durante la aplicación: {exc}"
                if outcome.state == STATE_COMMITTED:
                    detail = f"Fallo tras confirmar; estado verificado: {exc}"
                if outcome.detail:
                    detail = f"{detail} {outcome.detail}"
                return replace(outcome, detail=detail)
        # Sin diario no se sustituyó nada: se conserva la solicitud. La copia
        # previa que creó este mismo intento se retira para no dejar un
        # rollback huérfano que bloquee el siguiente arranque. Al entrar se
        # comprobó que no existía ninguna y el bloqueo de instancia impide que
        # otra ventana cree una; por tanto, la que haya aquí es de este intento.
        rollback = restore_dir / ROLLBACK_DIR
        if rollback.is_symlink():
            try:
                rollback.unlink()
            except OSError:
                pass
        elif rollback.exists():
            shutil.rmtree(rollback, ignore_errors=True)
        if isinstance(exc, RestoreError):
            raise
        if isinstance(exc, OSError):
            raise RestoreError(
                f"No se pudo aplicar la restauración: {exc}"
            ) from None
        raise RestoreError(str(exc)) from None
    _require_cleanup_complete(restore_dir, cleanup_warning, settings_path)
    return _outcome(STATE_COMMITTED, included, restore_dir, cleanup_warning)


# --------------------------------------------------------------------------
# Herramienta de consola para cuando la ventana no puede abrirse
# --------------------------------------------------------------------------


def _restore_status_lines(settings_path) -> list[str]:
    """Estado de la restauración, solo lectura, para la consola."""
    settings = Path(str(settings_path)).expanduser()
    restore_dir = restore_directory(settings)
    lines = [f"Perfil: {settings}", f"Carpeta: {restore_dir}"]
    if not restore_dir.exists():
        lines.append("Estado: no hay restauración pendiente.")
    else:
        for filename, label in (
            (REQUEST_NAME, "Solicitud"),
            (JOURNAL_NAME, "Diario"),
            (RESULT_NAME, "Resultado"),
        ):
            path = restore_dir / filename
            if not path.is_file():
                lines.append(f"{label}: no")
                continue
            try:
                data = _read_json(path, MAX_MANIFEST_BYTES, filename)
                lines.append(f"{label}: {data.get('state', 'desconocido')}")
            except RestoreError as exc:
                lines.append(f"{label}: ilegible ({exc})")
        lines.append(f"Copia previa: {restore_dir / ROLLBACK_DIR}")
    destinations = restore_destinations(settings)
    lines.append(f"Destino de configuración: {destinations['config']}")
    lines.append(f"Destino del catálogo: {destinations['catalog']}")
    return lines


def _abandon_restore_locked(settings_path) -> Path:
    """Aparta la carpeta de restauración sin borrar nada.

    El llamador ya mantiene el bloqueo de perfil. Se usa desde la ventana de
    arranque cuando la versión empaquetada no dispone de ``python -m
    qbt.restore``: la acción es equivalente a ``abandon`` y se ejecuta en el
    mismo proceso.
    """
    settings = Path(str(settings_path)).expanduser()
    restore_dir = restore_directory(settings)
    if not restore_dir.exists():
        raise RestoreError(
            f"No hay ninguna carpeta de restauración que apartar en {restore_dir}."
        )
    return _aside_restore_dir(restore_dir, "abandonada")


def _abandon_pending_restore(settings_path) -> Path:
    """Aparta la carpeta completa, sin borrar nada, bajo el bloqueo de perfil."""
    settings = Path(str(settings_path)).expanduser()
    lock = InstanceLock(instance_lock_path(settings))
    lock.acquire()
    try:
        return _abandon_restore_locked(settings)
    finally:
        lock.release()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m qbt.restore",
        description=(
            "Revisa, cancela o aparta una restauración sin abrir la ventana. "
            "No sustituye destinos ni borra datos."
        ),
    )
    parser.add_argument(
        "action", choices=("status", "cancel", "abandon"),
        help="status solo lee; cancel retira una solicitud sin aplicar; "
             "abandon aparta la carpeta completa sin borrarla",
    )
    parser.add_argument("settings", help="Ruta del INI del perfil")
    args = parser.parse_args(argv)
    settings = Path(args.settings).expanduser()
    try:
        if args.action == "status":
            print("\n".join(_restore_status_lines(settings)))
            return 0
        if args.action == "cancel":
            # Bajo el mismo bloqueo que usa el arranque: sin él, una ventana
            # podía aplicar la solicitud mientras la consola la retiraba.
            lock = InstanceLock(instance_lock_path(settings))
            lock.acquire()
            try:
                cancelled = cancel_pending_restore(settings)
            finally:
                lock.release()
            print(
                "Solicitud de restauración cancelada; no se modificó ningún dato."
                if cancelled
                else "No había una solicitud de restauración pendiente."
            )
            return 0
        target = _abandon_pending_restore(settings)
        print(
            "Carpeta de restauración apartada sin borrar ni modificar nada:\n"
            f"{target}"
        )
        return 0
    except InstanceAlreadyActive:
        print(
            "Ya hay una ventana de qbt-elrocho abierta con este perfil. "
            "Ciérrela antes de cancelar o apartar la restauración.",
            file=sys.stderr,
        )
        return 1
    except InstanceLockError as exc:
        print(
            f"No se pudo bloquear el perfil: {exc}. No se modificó nada.",
            file=sys.stderr,
        )
        return 2
    except (RestoreError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        if args.action in ("cancel", "abandon"):
            print(
                "Puede revisar el estado con "
                f"{restore_cli_command('status', settings)}. Si la "
                "restauración está a medias y desea conservar los archivos "
                "actuales, apártela sin borrar nada con "
                f"{restore_cli_command('abandon', settings)}.",
                file=sys.stderr,
            )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
