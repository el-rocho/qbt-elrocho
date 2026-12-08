"""Copia de seguridad local de la configuración JSON y del catálogo SQLite.

La copia es un directorio nuevo, publicado de forma atómica, con:

* ``config.json``: copia literal de la configuración de dominio. La aplicación
  no escribe usuario ni contraseña, pero el archivo se copia tal cual: si el
  JSON ya contenía claves sensibles (manualmente o por una versión ajena),
  viajan con la copia. No se afirma que esté libre de credenciales.
* ``catalog.sqlite3``: instantánea del catálogo y del historial de envíos
  obtenida con la API de respaldo de SQLite, que incluye las transacciones
  confirmadas que viven en el WAL del origen. Se publica normalizada en modo
  rollback, como un único archivo sin ``-wal``/``-shm``, aunque el origen esté
  en WAL. No modifica el archivo de origen, pero la instantánea puede retener
  un bloqueo de lectura mientras copia y esperar o fallar si otra ventana
  mantiene una escritura; no se promete que los escritores concurrentes no se
  vean afectados.
* ``manifest.json``: formato, fecha UTC, rutas de origen, tamaños, SHA-256,
  versión de esquema, recuentos y avisos. ``credentials_stored`` vale ``null``:
  no se inspecciona el contenido para demostrar que no haya credenciales.

Límites deliberados:

* No copia archivos ``.torrent``, descargas ni el registro de importaciones.
* Si no hay ni configuración ni catálogo en disco, no se crea una copia vacía:
  se informa del error.
* La restauración se prepara desde «Restaurar copia» y se aplica en el
  siguiente arranque, con la aplicación cerrada. Esa versión soporta
  restauración, así que ``restore_supported`` vale ``True`` en las copias
  nuevas; el campo describe la capacidad de la versión que creó la copia, no
  la validez del contenido. Las copias antiguas con ``False`` se aceptan.

El destino debe existir y ser escribible. El nombre del directorio incluye la
fecha UTC y un sufijo si ya existe, de modo que dos copias del mismo segundo no
se pisan. Todo se escribe primero en un directorio temporal oculto del mismo
destino y solo se renombra al final; un fallo no deja copias a medias.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .config import ConfigError, load as load_config

BACKUP_FORMAT_VERSION = 1
APPLICATION = "qbt-elrocho"
MANIFEST_NAME = "manifest.json"
CONFIG_NAME = "config.json"
CATALOG_NAME = "catalog.sqlite3"

# La configuración real ocupa unos pocos KiB. Un archivo mayor no es una
# configuración válida de la aplicación y no se copia a ciegas.
MAX_CONFIG_BYTES = 8 * 1024 * 1024
# Espera máxima si otra ventana mantiene un bloqueo. La API de respaldo toma
# bloqueos de lectura mientras copia y reinicia la instantánea si el origen
# cambia, así que una escritura concurrente puede hacer esperar o fallar la
# copia; no se garantiza que no afecte a los escritores.
BUSY_TIMEOUT_MS = 10_000

EXCLUDES = (
    "archivos .torrent",
    "descargas y bibliotecas de medios",
    "registro de importaciones",
)

# La copia no añade credenciales, pero el JSON se copia literalmente: puede
# contener datos sensibles previos. El texto es cautelar, sin promesas.
CONFIG_CAUTION = (
    "La configuración se copia literalmente; revise la carpeta antes de "
    "compartirla."
)


class BackupError(ValueError):
    """Copia imposible, incompleta o no verificable."""


@dataclass(frozen=True)
class BackupSources:
    """Rutas locales que la ventana puede ofrecer para copiar.

    ``None`` significa que ese dato no vive en disco (por ejemplo, un catálogo
    en memoria o una sesión de pruebas sin archivo de configuración).
    """

    config_path: Path | None = None
    catalog_path: Path | None = None
    app_version: str = ""

    @property
    def available(self) -> bool:
        return self.config_path is not None or self.catalog_path is not None


@dataclass(frozen=True)
class BackupResult:
    """Resultado verificado de una copia, para mostrar en la interfaz."""

    path: Path
    created_at: str
    files: tuple[str, ...]
    config_included: bool
    catalog_included: bool
    config_valid: bool
    record_count: int | None
    send_count: int | None
    warnings: tuple[str, ...] = ()
    config_source: str | None = None
    catalog_source: str | None = None

    def summary(self) -> str:
        """Texto breve y verificable, sin prometer una restauración."""
        lines = [f"Copia creada en: {self.path}"]
        if self.config_included:
            estado = (
                "configuración válida"
                if self.config_valid
                else "configuración copiada tal cual (no se pudo cargar)"
            )
            lines.append(f"Incluye: {estado} (config.json).")
            if self.config_source:
                lines.append(f"Origen: {self.config_source}")
        if self.catalog_included:
            records = (
                "1 revisión" if self.record_count == 1
                else f"{self.record_count} revisiones"
            )
            sends = (
                "1 envío auditado" if self.send_count == 1
                else f"{self.send_count} envíos auditados"
            )
            lines.append(
                f"Incluye: catálogo (catalog.sqlite3) con {records} y {sends}."
            )
            if self.catalog_source:
                lines.append(f"Origen: {self.catalog_source}")
        if not self.config_included and not self.catalog_included:
            # ``create_backup`` no publica una copia sin datos; esta rama solo
            # protege a futuros consumidores que construyan el resultado a mano.
            lines.append("No había configuración ni catálogo en disco.")
        lines.append(
            "No incluye archivos .torrent ni descargas. " + CONFIG_CAUTION
        )
        if self.warnings:
            lines.extend(f"Aviso: {warning}" for warning in self.warnings)
        lines.append(
            "Puede preparar su restauración con «Restaurar copia»: se aplicará "
            "en el siguiente arranque, con la aplicación cerrada. Revise antes "
            "las rutas de .torrent y descargas, que no se copian ni se revierten."
        )
        return "\n".join(lines)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _private_open_flags() -> int:
    """Banderas de apertura exclusiva, sin seguir enlaces y en modo binario.

    ``O_BINARY`` solo existe en Windows: sin él, ``os.write`` puede traducir
    bytes y corromper el JSON o el SQLite copiados.
    """
    return (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )


def _write_private(path: Path, data: bytes) -> None:
    """Escribe el archivo con permisos 0600 y sincroniza a disco."""
    descriptor = os.open(path, _private_open_flags(), 0o600)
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
        # Windows no aplica permisos POSIX; el archivo sigue en el perfil del usuario.
        pass


def _source_path(value) -> Path | None:
    if value is None:
        return None
    text = str(value)
    if text in ("", ".", ":memory:") or text.startswith("file:"):
        return None
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = Path(os.path.abspath(str(path)))
    return path


def _check_source(path: Path, label: str) -> None:
    if path.suffix.lower() == ".torrent":
        raise BackupError(
            f"{label}: la copia no incluye archivos .torrent; revise las rutas configuradas."
        )
    if path.is_symlink():
        raise BackupError(f"{label}: se rechaza un enlace simbólico ({path}).")
    if not path.is_file():
        raise BackupError(f"{label}: no es un archivo legible ({path}).")


def _copy_config(source: Path, target: Path) -> tuple[dict, bool, list[str]]:
    """Copia la configuración y la valida con el cargador de la aplicación.

    La validación se hace sobre la copia ya escrita, con ``config.load``, que
    no reescribe nada. Un objeto JSON que no sea una configuración cargable
    (versión desconocida, campos inválidos) no cuenta como válido.
    """
    try:
        size = source.stat().st_size
    except OSError as exc:
        raise BackupError(f"No se pudo leer la configuración: {exc}") from None
    if size > MAX_CONFIG_BYTES:
        raise BackupError(
            f"La configuración supera {MAX_CONFIG_BYTES} bytes; no parece un JSON de la aplicación."
        )
    try:
        data = source.read_bytes()
    except OSError as exc:
        raise BackupError(f"No se pudo leer la configuración: {exc}") from None
    warnings: list[str] = []
    valid_json = False
    try:
        parsed = json.loads(data.decode("utf-8"))
        valid_json = isinstance(parsed, dict)
    except (UnicodeDecodeError, json.JSONDecodeError):
        valid_json = False
    try:
        _write_private(target, data)
    except OSError as exc:
        raise BackupError(f"No se pudo escribir la copia de la configuración: {exc}") from None
    valid_config = False
    if not valid_json:
        warnings.append(
            "La configuración copiada no es un objeto JSON válido; se conserva "
            "tal cual para diagnóstico, pero no debe restaurarse sin revisarla."
        )
    else:
        try:
            load_config(target)
            valid_config = True
        except ConfigError:
            warnings.append(
                "La configuración copiada no se puede cargar con esta "
                "aplicación (versión desconocida o campos inválidos); se "
                "conserva tal cual, pero no debe restaurarse sin revisarla."
            )
    return (
        {
            "name": CONFIG_NAME,
            "kind": "config",
            "source": str(source),
            "bytes": len(data),
            "sha256": _sha256(target),
            "valid_json": valid_json,
            "valid_config": valid_config,
        },
        valid_config,
        warnings,
    )


def _sqlite_uri(path: Path, *, immutable: bool = False) -> str:
    suffix = "?mode=ro&immutable=1" if immutable else "?mode=ro"
    return path.as_uri() + suffix


def _sidecars(path: Path) -> list[Path]:
    found = []
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            found.append(sidecar)
    return found


def _journal_header(path: Path) -> bytes:
    """Bytes 18-19 de la cabecera: ``b"\\x01\\x01"`` es modo rollback."""
    try:
        with open(path, "rb") as handle:
            header = handle.read(20)
    except OSError as exc:
        raise BackupError(f"No se pudo leer el catálogo: {exc}") from None
    return header[18:20] if len(header) == 20 else b""


def _normalize_catalog(path: Path) -> None:
    """Consolida la instantánea en un único archivo en modo rollback.

    La API de respaldo copia la cabecera del origen: si el catálogo estaba en
    WAL, la copia nace marcada como WAL y solo abrirla en modo lectura crearía
    ``-wal``/``-shm`` en la carpeta publicada. Se pasa a modo ``DELETE`` y se
    comprueba la cabecera. Los sidecars que aparezcan son de esta misma
    instantánea (el destino es un archivo nuevo de la carpeta temporal), así
    que se retiran; nunca se toca el origen.
    """
    connection = None
    try:
        connection = sqlite3.connect(
            str(path), timeout=BUSY_TIMEOUT_MS / 1000
        )
        row = connection.execute("PRAGMA journal_mode").fetchone()
        mode = str(row[0]).lower() if row and row[0] is not None else ""
        if mode != "delete":
            changed = connection.execute("PRAGMA journal_mode=DELETE").fetchone()
            if not changed or str(changed[0]).lower() != "delete":
                actual = changed[0] if changed else "desconocido"
                raise BackupError(
                    "La copia del catálogo no se pudo normalizar a modo "
                    f"rollback (modo resultante: {actual})."
                )
    except sqlite3.Error as exc:
        raise BackupError(
            f"La copia del catálogo no se pudo normalizar: {exc}"
        ) from None
    finally:
        if connection is not None:
            connection.close()
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(path) + suffix)
        try:
            sidecar.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise BackupError(
                f"La copia del catálogo dejó un archivo auxiliar: {exc}"
            ) from None
    if _journal_header(path) != b"\x01\x01":
        raise BackupError(
            "La copia del catálogo no quedó en modo rollback; no se publica."
        )


def _copy_catalog(source: Path, target: Path) -> None:
    """Instantánea con la API de respaldo; no escribe en el archivo de origen.

    La instantánea retiene un bloqueo de lectura del origen mientras copia, de
    modo que un escritor concurrente puede esperar o provocar un error de
    bloqueo. El origen no se modifica.

    Si el origen no tiene sidecars, se abre con ``immutable=1`` para no crear
    ``-wal``/``-shm`` en el perfil: abrir en ``mode=ro`` un catálogo WAL limpio
    los fabricaría y luego bloquearía la restauración. Queda una carrera
    irreducible (otro programa puede crear el WAL justo después); por eso se
    vuelve a comprobar el origen al terminar y se falla cerrado si cambió.

    El volcado hereda la cabecera WAL del origen: antes de publicarlo se
    normaliza a modo rollback para que la copia sea un único archivo y para que
    abrirla en modo lectura no cree sidecars en su carpeta.
    """
    try:
        with open(source, "rb") as handle:
            header = handle.read(16)
    except OSError as exc:
        raise BackupError(f"No se pudo leer el catálogo: {exc}") from None
    if header != b"SQLite format 3\x00":
        raise BackupError(
            "El catálogo indicado no es una base de datos SQLite; no se copia."
        )
    quiescent = not _sidecars(source)
    try:
        before = (source.stat().st_size, _sha256(source))
    except OSError as exc:
        raise BackupError(f"No se pudo leer el catálogo: {exc}") from None
    try:
        origin = sqlite3.connect(
            _sqlite_uri(source, immutable=quiescent),
            uri=True,
            timeout=BUSY_TIMEOUT_MS / 1000,
        )
        try:
            origin.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
            destination = sqlite3.connect(str(target))
            try:
                origin.backup(destination)
            finally:
                destination.close()
        finally:
            origin.close()
    except sqlite3.Error as exc:
        raise BackupError(f"No se pudo copiar el catálogo: {exc}") from None
    # La cabecera heredada del origen puede marcar WAL: se consolida la
    # instantánea en un único archivo antes de medirla y publicarla.
    _normalize_catalog(target)
    if quiescent:
        try:
            after = (source.stat().st_size, _sha256(source))
        except OSError as exc:
            raise BackupError(f"No se pudo releer el catálogo: {exc}") from None
        if _sidecars(source) or after != before:
            raise BackupError(
                "El catálogo cambió o aparecieron archivos auxiliares durante "
                "la copia; la instantánea podría no incluir transacciones "
                "confirmadas y no se publica."
            )
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass


def _verify_catalog(path: Path) -> dict:
    """Comprueba la copia y devuelve versión y recuentos reales.

    Se abre como inmutable: la copia recién creada no tiene escritores y la
    verificación no debe dejar ``-wal``/``-shm`` en la carpeta publicada. Antes
    se exige que sea un único archivo en modo rollback: un sidecar junto a ella
    indicaría que la instantánea no se consolidó y que abrirla fabricaría
    archivos auxiliares que otra restauración rechazaría.
    """
    present = _sidecars(path)
    if present:
        raise BackupError(
            "La copia del catálogo no es un único archivo: "
            + ", ".join(sidecar.name for sidecar in present)
            + "."
        )
    if _journal_header(path) != b"\x01\x01":
        raise BackupError(
            "La copia del catálogo no quedó en modo rollback; no se publica."
        )
    try:
        connection = sqlite3.connect(_sqlite_uri(path, immutable=True), uri=True)
        try:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()
            if not integrity or integrity[0] != "ok":
                raise BackupError(
                    "La copia del catálogo no supera la comprobación de integridad."
                )
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            records = (
                int(connection.execute("SELECT COUNT(*) FROM records").fetchone()[0])
                if "records" in tables else 0
            )
            sends = (
                int(connection.execute("SELECT COUNT(*) FROM send_history").fetchone()[0])
                if "send_history" in tables else 0
            )
        finally:
            connection.close()
    except sqlite3.Error as exc:
        raise BackupError(f"La copia del catálogo no se pudo verificar: {exc}") from None
    return {
        "schema_version": version,
        "records": records,
        "send_history": sends,
    }


def _publish(temp_dir: Path, destination: Path, stamp: str) -> Path:
    """Renombra el temporal al nombre definitivo, sin pisar una copia existente."""
    base = f"{APPLICATION}-copia-{stamp}"
    index = 1
    while True:
        name = base if index == 1 else f"{base}-{index}"
        candidate = destination / name
        if candidate.exists() or candidate.is_symlink():
            index += 1
            continue
        try:
            os.rename(temp_dir, candidate)
        except OSError:
            # Otra instancia pudo reservar el nombre entre la comprobación y el
            # renombrado; se prueba el siguiente sufijo.
            if candidate.exists():
                index += 1
                continue
            raise
        return candidate


def _fsync_directory(path: Path) -> None:
    """Confirma la entrada del directorio; en Windows no aplica."""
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


def _verify_backup(path: Path, contents: list[dict]) -> None:
    manifest_path = path / MANIFEST_NAME
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise BackupError(f"El manifiesto de la copia no es legible: {exc}") from None
    if manifest.get("format") != BACKUP_FORMAT_VERSION:
        raise BackupError("El manifiesto de la copia tiene un formato desconocido.")
    listed = {entry.get("name") for entry in manifest.get("contents", [])}
    if listed != {entry["name"] for entry in contents}:
        raise BackupError("El manifiesto no coincide con los archivos de la copia.")
    for entry in contents:
        target = path / entry["name"]
        if not target.is_file():
            raise BackupError(f"Falta {entry['name']} en la copia publicada.")
        if _sha256(target) != entry["sha256"]:
            raise BackupError(f"La copia de {entry['name']} no coincide con su huella.")


def create_backup(
    destination,
    *,
    config_path=None,
    catalog_path=None,
    app_version: str = "",
    now: datetime | None = None,
) -> BackupResult:
    """Crea y verifica una copia; lanza ``BackupError`` sin dejar restos."""
    destination = Path(str(destination)).expanduser()
    if not destination.is_dir():
        raise BackupError(
            f"La carpeta de destino no existe o no es una carpeta: {destination}"
        )
    config_source = _source_path(config_path)
    catalog_source = _source_path(catalog_path)
    for path, label in ((config_source, "configuración"), (catalog_source, "catálogo")):
        if path is not None and path.exists():
            _check_source(path, label)

    # Sin datos no hay copia: un manifiesto suelto no es un éxito y no debe
    # presentarse como tal. Se falla antes de crear la carpeta temporal.
    has_config = config_source is not None and config_source.exists()
    has_catalog = catalog_source is not None and catalog_source.exists()
    if not has_config and not has_catalog:
        raise BackupError(
            "No hay configuración ni catálogo en disco para copiar; no se "
            "creó ninguna copia."
        )

    moment = now if now is not None else datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(timezone.utc)
    created_at = moment.isoformat(timespec="seconds").replace("+00:00", "Z")
    stamp = moment.strftime("%Y%m%d-%H%M%S")

    try:
        temp_dir = Path(
            tempfile.mkdtemp(prefix=".qbt-copia-", dir=str(destination))
        )
    except OSError as exc:
        raise BackupError(f"No se pudo crear la carpeta temporal de la copia: {exc}") from None
    try:
        os.chmod(temp_dir, 0o700)
    except OSError:
        pass

    contents: list[dict] = []
    warnings: list[str] = []
    config_included = False
    catalog_included = False
    config_valid = False
    record_count: int | None = None
    send_count: int | None = None
    try:
        if config_source is None:
            warnings.append("No hay archivo de configuración en disco; no se copió.")
        elif not config_source.exists():
            warnings.append(f"No existe la configuración indicada: {config_source}")
        else:
            entry, config_valid, config_warnings = _copy_config(
                config_source, temp_dir / CONFIG_NAME
            )
            contents.append(entry)
            warnings.extend(config_warnings)
            config_included = True

        if catalog_source is None:
            warnings.append("El catálogo no vive en disco; no se copió.")
        elif not catalog_source.exists():
            warnings.append(f"No existe el catálogo indicado: {catalog_source}")
        else:
            target = temp_dir / CATALOG_NAME
            _copy_catalog(catalog_source, target)
            details = _verify_catalog(target)
            contents.append(
                {
                    "name": CATALOG_NAME,
                    "kind": "catalog",
                    "source": str(catalog_source),
                    "bytes": target.stat().st_size,
                    "sha256": _sha256(target),
                    **details,
                }
            )
            record_count = details["records"]
            send_count = details["send_history"]
            catalog_included = True

        manifest = {
            "format": BACKUP_FORMAT_VERSION,
            "application": APPLICATION,
            "app_version": app_version,
            "created_at": created_at,
            # No verificable: la configuración se copia literalmente. ``null``
            # evita afirmar que la copia no contiene credenciales.
            "credentials_stored": None,
            "config_caution": CONFIG_CAUTION,
            "restore_supported": True,
            "excludes": list(EXCLUDES),
            "warnings": warnings,
            "contents": contents,
        }
        manifest_bytes = (
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")
        _write_private(temp_dir / MANIFEST_NAME, manifest_bytes)

        final_path = _publish(temp_dir, destination, stamp)
    except BaseException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise

    _fsync_directory(destination)
    try:
        _verify_backup(final_path, contents)
    except BaseException:
        shutil.rmtree(final_path, ignore_errors=True)
        raise

    return BackupResult(
        path=final_path,
        created_at=created_at,
        files=tuple(entry["name"] for entry in contents) + (MANIFEST_NAME,),
        config_included=config_included,
        catalog_included=catalog_included,
        config_valid=config_valid,
        record_count=record_count,
        send_count=send_count,
        warnings=tuple(warnings),
        config_source=str(config_source) if config_included else None,
        catalog_source=str(catalog_source) if catalog_included else None,
    )
