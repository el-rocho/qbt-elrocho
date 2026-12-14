"""Catálogo local SQLite de metadatos de torrents; sin contenido ni credenciales."""

from __future__ import annotations

import os
import sqlite3
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from . import backup, inventory
from .status import identities_match

SCHEMA_VERSION = 7
_SIDECARS = ("-wal", "-shm", "-journal")
# Nombre fijo del SAVEPOINT por operación. Los lotes no se anidan, así que una
# sola pila de un nivel basta; se reutiliza el mismo nombre en cada escritura.
_BATCH_SAVEPOINT = "qbt_batch_op"

# La identidad de una fila es la pareja (servidor, ruta): dos servidores pueden
# ofrecer la misma ruta de origen sin pisarse. El orden de columnas se conserva
# respecto a v4 para no romper lecturas ni pruebas de contrato.
_RECORDS_SCHEMA = """
CREATE TABLE {table} (
    source        TEXT NOT NULL,
    info_hash_v1  TEXT,
    info_hash_v2  TEXT,
    kind          TEXT NOT NULL,
    title         TEXT NOT NULL,
    season        INTEGER,
    quality       TEXT,
    confidence    TEXT NOT NULL,
    destination   TEXT NOT NULL,
    included      INTEGER NOT NULL CHECK (included IN (0, 1)),
    error         TEXT NOT NULL DEFAULT '',
    server        TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (server, source)
)
"""

_SCHEMA = _RECORDS_SCHEMA.format(table="records")

_SEND_HISTORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS send_history (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    source       TEXT NOT NULL,
    info_hash_v1 TEXT,
    info_hash_v2 TEXT,
    title        TEXT NOT NULL,
    destination  TEXT NOT NULL,
    server       TEXT NOT NULL,
    sent_at      TEXT NOT NULL,
    result       TEXT NOT NULL CHECK (result IN ('ok', 'error')),
    message      TEXT NOT NULL DEFAULT ''
)
"""

# Última ubicación observada en el servidor, por servidor e identidad completa.
# Es independiente de ``records`` (eliminar una revisión no la borra) y del
# historial de envíos (allí el destino es el elegido al enviar, no el que
# qBitTorrent declara después). La identidad ausente se guarda como cadena
# vacía para que la clave primaria no admita duplicados con NULL.
_OBSERVED_LOCATIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS observed_locations (
    server       TEXT NOT NULL,
    info_hash_v1 TEXT NOT NULL DEFAULT '',
    info_hash_v2 TEXT NOT NULL DEFAULT '',
    destination  TEXT NOT NULL,
    PRIMARY KEY (server, info_hash_v1, info_hash_v2)
)
"""

# La clave primaria cubre (servidor, v1); una consulta que solo declara v2
# necesita su propio índice para no recorrer todas las observaciones del
# servidor. ``IF NOT EXISTS`` permite añadirlo sin subir la versión de esquema.
_OBSERVED_LOCATIONS_V2_INDEX_SCHEMA = """
CREATE INDEX IF NOT EXISTS observed_locations_v2
    ON observed_locations (server, info_hash_v2)
"""

_OBSERVED_LOCATIONS_COLUMNS = frozenset(
    {"server", "info_hash_v1", "info_hash_v2", "destination"}
)

_COLUMN_LIST = (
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
)
_COLUMNS = ", ".join(_COLUMN_LIST)
_PLACEHOLDERS = ", ".join("?" for _ in _COLUMN_LIST)
_UPDATE_ASSIGNMENTS = ", ".join(
    f"{column} = excluded.{column}"
    for column in _COLUMN_LIST
    if column not in ("source", "server")
)


class CatalogError(ValueError):
    """Catálogo ilegible, incompatible o con datos inválidos."""


@dataclass(frozen=True)
class LocalRecord:
    source: str
    info_hash_v1: str | None
    info_hash_v2: str | None
    kind: str
    title: str
    season: int | None
    quality: str | None
    confidence: str
    destination: str
    included: bool
    error: str = ""
    server: str = ""


@dataclass(frozen=True)
class SendRecord:
    """Una entrada de auditoría del historial de envíos."""

    source: str
    info_hash_v1: str | None
    info_hash_v2: str | None
    title: str
    destination: str
    server: str
    sent_at: str
    result: str
    message: str = ""


def _is_memory(path: str) -> bool:
    return path == ":memory:" or path.startswith("file:")


def _is_lock_error(exc: sqlite3.Error) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _wal_header(path: Path) -> bool:
    """Indica si la cabecera del catálogo declara modo WAL (bytes 18-19)."""
    try:
        with open(path, "rb") as handle:
            header = handle.read(20)
    except OSError:
        return False
    return len(header) >= 20 and header[18:20] == b"\x02\x02"


def _sqlite_sidecars(path: Path) -> list[Path]:
    return [
        candidate
        for suffix in _SIDECARS
        if (candidate := Path(str(path) + suffix)).exists()
        or candidate.is_symlink()
    ]


def _is_readonly_file(path: Path) -> bool:
    """Detecta un archivo que el proceso no puede escribir.

    Se combinan la comprobación efectiva (``os.access``) y los bits de modo:
    así un archivo con permisos 0444 se considera de solo lectura incluso si
    el proceso corre con privilegios que ignoran esos bits.
    """
    if not os.access(path, os.W_OK):
        return True
    try:
        return not (stat.S_IMODE(os.stat(path).st_mode) & 0o222)
    except OSError:
        return False


_HASH_LENGTHS = {"info_hash_v1": 40, "info_hash_v2": 64}
_HEX = frozenset("0123456789abcdef")


def _validate_hash(name: str, value: str | None) -> None:
    if value is None:
        return
    if not isinstance(value, str):
        raise CatalogError(f"{name} debe ser texto o None")
    expected = _HASH_LENGTHS[name]
    if len(value) != expected or any(char not in _HEX for char in value):
        raise CatalogError(
            f"{name} debe ser hexadecimal en minúsculas de {expected} caracteres"
        )


def _has_parent_component(value: str) -> bool:
    """Indica si la ruta contiene un componente ``..`` literal."""
    return any(part == ".." for part in value.replace("\\", "/").split("/"))


def _valid_observed_destination(value: object) -> bool:
    """Ruta absoluta y sin ambigüedades para rescatar una observación.

    La migración no conoce las raíces configuradas (viven en otro archivo), así
    que solo comprueba lo que puede demostrar por sí sola: ruta absoluta, sin
    caracteres de control y sin componentes ``..``. La pertenencia a una raíz
    se exige al usar la observación, no al guardarla.
    """
    if not isinstance(value, str) or not value:
        return False
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return False
    if not (value.startswith("/") or PureWindowsPath(value).is_absolute()):
        return False
    return not _has_parent_component(value)


def _validate_record(record: LocalRecord) -> None:
    if not isinstance(record, LocalRecord):
        raise CatalogError("save() espera una instancia de LocalRecord")
    for name in ("source", "kind", "title", "confidence", "destination", "error", "server"):
        if not isinstance(getattr(record, name), str):
            raise CatalogError(f"El campo {name} debe ser texto")
    if not record.source:
        raise CatalogError("El campo source no puede estar vacío")
    if not isinstance(record.included, bool):
        raise CatalogError("El campo included debe ser booleano")
    if record.season is not None:
        if isinstance(record.season, bool) or not isinstance(record.season, int):
            raise CatalogError("El campo season debe ser un entero o None")
        if record.season < 0:
            raise CatalogError("El campo season no puede ser negativo")
    if record.quality is not None and not isinstance(record.quality, str):
        raise CatalogError("El campo quality debe ser texto o None")
    for name in _HASH_LENGTHS:
        _validate_hash(name, getattr(record, name))


class Catalog:
    """Catálogo de sólo metadatos; la deduplicación visual corresponde a la UI."""

    # Espera máxima por el bloqueo de escritura de otra ventana al migrar. Sin
    # ella, dos aperturas simultáneas fallarían con «database is locked» en vez
    # de serializarse.
    _BUSY_TIMEOUT_MS = 5000
    # Presupuesto total para esperar a que otra ventana termine su migración.
    # Un commit puede tardar más que una espera puntual en discos lentos, y
    # SQLite no siempre invoca su manejador de bloqueo (p. ej. al actualizar un
    # lector): se reintenta hasta este límite antes de rendirse con CatalogError.
    _MIGRATION_WAIT_SECONDS = 30.0
    _MIGRATION_POLL_SECONDS = 0.05

    def __init__(self, path: str | Path) -> None:
        raw = str(path)
        self._closed = False
        self._conn: sqlite3.Connection | None = None
        # ``True`` solo mientras dura un ``with catalog.batch()``: entonces las
        # escrituras no confirman solas y cada una se aísla en un SAVEPOINT.
        self._batch_active = False
        # Un catálogo WAL de solo lectura no se puede consolidar y, si se
        # abre con una conexión normal, SQLite crea -wal/-shm que quedan como
        # restos. Se abre ``immutable`` únicamente cuando no hay sidecars: en
        # ese caso el archivo principal contiene todas las transacciones
        # confirmadas y la lectura no escribe sidecars.
        self._readonly_immutable = False
        if _is_memory(raw):
            self.path = raw
        else:
            self.path = str(Path(raw).expanduser())
            try:
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
                # Fijar el destino antes de abrir: SQLite y la copia previa
                # deben usar el mismo archivo aunque cambie el enlace.
                if Path(self.path).is_symlink():
                    self.path = str(Path(self.path).resolve(strict=True))
            except OSError as exc:
                raise CatalogError(
                    f"No se pudo crear la carpeta del catálogo: {exc}"
                ) from None
            target = Path(self.path)
            if (
                _wal_header(target)
                and not _sqlite_sidecars(target)
                and _is_readonly_file(target)
            ):
                self._readonly_immutable = True
        try:
            if self._readonly_immutable:
                uri = Path(self.path).resolve().as_uri() + "?mode=ro&immutable=1"
                self._conn = sqlite3.connect(uri, uri=True)
            else:
                self._conn = sqlite3.connect(
                    self.path, uri=self.path.startswith("file:")
                )
        except (sqlite3.Error, OSError) as exc:
            self._closed = True
            raise CatalogError(f"No se pudo abrir el catálogo: {exc}") from None
        self._conn.row_factory = sqlite3.Row
        self._initialize()
        self.inventory = inventory.Inventory(self)

    def _ensure_open(self) -> None:
        if self._closed or self._conn is None:
            raise CatalogError("El catálogo está cerrado")

    def _discard(self) -> None:
        if self._conn is not None:
            self._conn.close()
        self._closed = True

    # --- escrituras y lotes ------------------------------------------------

    @contextmanager
    def batch(self):
        """Agrupa muchas escrituras en una sola transacción.

        Al entrar se toma el bloqueo de escritura con ``BEGIN IMMEDIATE`` y al
        salir se confirma una única vez; si el cuerpo lanza una excepción se
        deshace todo. Dentro del lote cada ``save``/``update_import_state``/
        ``clear_included``/``delete`` (y el resto de escrituras) abre su propio
        ``SAVEPOINT``: un error que el llamador atrape deshace solo esa
        operación y conserva las anteriores, sin confirmar nada por el camino.

        Garantías de fallo:

        * un fallo del ``COMMIT`` final se presenta como ``CatalogError`` y no
          deja escrituras parciales (se deshace la transacción);
        * si un error grave hizo que SQLite deshiciera la transacción, se falla
          cerrado: al salir se lanza ``CatalogError`` en vez de confirmar algo
          distinto del lote completo;
        * si ni siquiera se puede deshacer, la conexión se descarta para que
          ninguna escritura posterior confirme trabajo parcial.

        No se admite anidamiento: entrar en un lote ya activo lanza
        ``CatalogError`` sin alterar el lote externo. El lote se confirma
        siempre como una unidad; un padre que atrape el ``CatalogError`` del
        cierre debe releer el catálogo antes de informar del estado.
        """
        self._ensure_open()
        conn = self._conn
        if conn is None:  # pragma: no cover - _ensure_open ya lo rechazó
            raise CatalogError("El catálogo está cerrado")
        if self._batch_active:
            raise CatalogError(
                "El catálogo ya está en un lote; no se admite anidamiento"
            )
        if conn.in_transaction:
            raise CatalogError(
                "El catálogo ya tiene una transacción abierta; no se puede "
                "iniciar un lote"
            )
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            raise CatalogError(
                f"No se pudo iniciar el lote del catálogo: {exc}"
            ) from None
        self._batch_active = True
        try:
            yield self
        except BaseException:
            self._batch_active = False
            self._abort_batch()
            raise
        else:
            self._batch_active = False
            try:
                alive = conn.in_transaction
            except sqlite3.Error as exc:
                raise CatalogError(
                    f"El lote del catálogo se cerró antes de confirmar: {exc}"
                ) from None
            if not alive:
                # Un error grave (E/S, disco lleno…) ya deshizo la transacción:
                # no se puede afirmar que el lote se guardó entero.
                raise CatalogError(
                    "La transacción del lote se perdió por un error grave y no "
                    "se confirmó nada. Vuelva a intentarlo."
                )
            try:
                conn.execute("COMMIT")
            except sqlite3.Error as exc:
                self._abort_batch()
                raise CatalogError(
                    f"No se pudo confirmar el lote del catálogo: {exc}"
                ) from None

    def _run_write(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        """Ejecuta una escritura con la atomicidad que corresponda.

        Fuera de un lote conserva el contrato histórico: la sentencia se
        confirma sola (``with self._conn``) y el error de SQLite se traduce en
        el llamador. Dentro de un lote no se confirma nada: se abre un
        ``SAVEPOINT`` por operación y, si falla, se vuelve a él para conservar
        las escrituras anteriores que el lote ya hizo.
        """
        self._ensure_open()
        conn = self._conn
        if conn is None:  # pragma: no cover - _ensure_open ya lo rechazó
            raise CatalogError("El catálogo está cerrado")
        if not self._batch_active:
            with conn:
                return conn.execute(sql, params)
        # Si la transacción externa se perdió, escribir aquí acabaría
        # confirmando trabajo fuera del lote: se falla cerrado.
        if not conn.in_transaction:
            raise CatalogError(
                "La transacción del lote se perdió por un error grave; no se "
                "confirma nada. Vuelva a intentarlo."
            )
        conn.execute(f"SAVEPOINT {_BATCH_SAVEPOINT}")
        try:
            cursor = conn.execute(sql, params)
        except BaseException:
            self._rollback_operation()
            raise
        try:
            conn.execute(f"RELEASE SAVEPOINT {_BATCH_SAVEPOINT}")
        except sqlite3.Error:
            self._rollback_operation()
            raise
        return cursor

    def _rollback_operation(self) -> None:
        """Deshace solo la operación en curso, conservando el resto del lote."""
        conn = self._conn
        if conn is None:
            return
        try:
            if conn.in_transaction:
                conn.execute(f"ROLLBACK TO SAVEPOINT {_BATCH_SAVEPOINT}")
                conn.execute(f"RELEASE SAVEPOINT {_BATCH_SAVEPOINT}")
        except sqlite3.Error:
            # Si no se puede aislar la operación fallida, no se puede confirmar
            # el lote: el INSERT pudo ejecutarse antes de fallar RELEASE.
            self._abort_batch()

    def _abort_batch(self) -> None:
        """Deshace la transacción del lote; si no puede, descarta la conexión.

        Descartar es la última red: dejar una transacción abierta permitiría
        que una escritura posterior, ya fuera del lote, la confirmara entera.
        """
        conn = self._conn
        if conn is None:
            return
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        except sqlite3.Error:
            self._discard()

    def _read_version(self, conn: sqlite3.Connection) -> int:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])

    def _initialize(self) -> None:
        conn = self._conn
        if conn is None:
            self._closed = True
            raise CatalogError("El catálogo está cerrado")
        try:
            # La lectura inicial tampoco se rinde en busy_timeout: otra
            # ventana puede mantener un bloqueo exclusivo más tiempo mientras
            # migra. Se reintenta dentro del mismo presupuesto total que la
            # migración. Si el catálogo ya está al día, esta lectura evita
            # pedir el bloqueo de escritura y permite abrir un archivo de sólo
            # lectura; la versión que decide la migración se vuelve a leer
            # dentro de la transacción, ya con el bloqueo.
            conn.execute(f"PRAGMA busy_timeout={self._BUSY_TIMEOUT_MS}")
            deadline = time.monotonic() + self._MIGRATION_WAIT_SECONDS
            if self._readonly_immutable:
                # Ya está abierto en ``mode=ro&immutable=1``: no se puede
                # consolidar ni migrar. La lectura es válida solo si el
                # esquema ya está al día; si no, se falla sin tocar el archivo.
                version = self._wait_for_version(conn, deadline)
                if version in (6, SCHEMA_VERSION):
                    if version == SCHEMA_VERSION:
                        inventory.check_schema(conn)
                    self._ensure_observed_locations(conn)
                    return
                self._reject_unknown_version(version)
                raise CatalogError(
                    "El catálogo es de solo lectura y necesita actualizarse "
                    f"de la versión {version} a {SCHEMA_VERSION}; no se "
                    "modifica. Ábralo con permiso de escritura."
                )
            self._check_compatible_before_journal(conn, deadline)
            self._single_file_journal(conn)
            version = self._wait_for_version(conn, deadline)
            if version == 6 and not _is_memory(self.path) and _is_readonly_file(Path(self.path)):
                self._ensure_observed_locations(conn)
                return
            if version == SCHEMA_VERSION:
                inventory.repair_missing(conn, SCHEMA_VERSION)
                self._ensure_observed_locations(conn)
                return
            self._reject_unknown_version(version)
            while True:
                try:
                    self._migrate(conn)
                    inventory.check_schema(conn)
                    self._ensure_observed_locations(conn)
                    return
                except sqlite3.OperationalError as exc:
                    if not _is_lock_error(exc) or time.monotonic() >= deadline:
                        raise
                    # Mientras esperábamos, otra ventana pudo completar la
                    # migración: la versión ya basta para no repetir el DDL.
                    if self._version_or_none(conn) == SCHEMA_VERSION:
                        inventory.check_schema(conn)
                        self._ensure_observed_locations(conn)
                        return
                    time.sleep(self._MIGRATION_POLL_SECONDS)
        except CatalogError:
            self._discard()
            raise
        except sqlite3.Error as exc:
            self._discard()
            raise CatalogError(f"No se pudo inicializar el catálogo: {exc}") from None
        except BaseException:
            # Interrupción durante la migración: ya se deshizo la transacción,
            # pero la conexión no debe quedar abierta.
            self._discard()
            raise

    def _check_compatible_before_journal(
        self, conn: sqlite3.Connection, deadline: float
    ) -> None:
        """Rechaza versiones incompatibles antes de cambiar el modo de diario.

        Si el catálogo está en WAL y no tiene sidecars, la versión se lee con
        una conexión ``immutable`` aparte: consultar ``user_version`` con una
        conexión normal fabricaría ``-wal``/``-shm`` y luego el cambio a
        ``DELETE`` modificaría la cabecera. Un catálogo de una versión futura
        debe quedar byte a byte intacto, aunque se rechace.

        Con sidecars ya presentes se lee con la conexión normal (sin cambiar
        el modo de diario): así se ven las transacciones confirmadas del WAL y
        una versión futura se rechaza sin consolidar ni reescribir la
        cabecera.
        """
        if not _wal_header(Path(self.path)):
            return
        target = Path(self.path)
        if _sqlite_sidecars(target):
            version = self._wait_for_version(conn, deadline)
            if version != SCHEMA_VERSION:
                self._reject_unknown_version(version)
            return
        version = self._read_version_read_only()
        if version != SCHEMA_VERSION:
            self._reject_unknown_version(version)

    def _read_version_read_only(self) -> int:
        """Lee ``user_version`` sin escribir ni crear sidecars."""
        uri = Path(self.path).resolve().as_uri() + "?mode=ro&immutable=1"
        try:
            connection = sqlite3.connect(uri, uri=True)
        except sqlite3.Error as exc:
            raise CatalogError(
                f"No se pudo leer la versión del catálogo: {exc}"
            ) from None
        try:
            return self._read_version(connection)
        except sqlite3.Error as exc:
            raise CatalogError(
                f"No se pudo leer la versión del catálogo: {exc}"
            ) from None
        finally:
            connection.close()

    def _single_file_journal(self, conn: sqlite3.Connection) -> None:
        """Deja el catálogo en modo rollback: un solo archivo, sin sidecars.

        La ventana mantiene esta conexión abierta. En modo WAL, mientras siga
        abierta, existen ``-wal`` y ``-shm``; preparar una restauración desde
        esa misma ventana los rechazaría como si fueran de otro programa. El
        catálogo es un único archivo en las copias y en la restauración, así
        que se normaliza al abrirlo (WAL se consolida en el archivo principal).

        Si otro programa mantiene el catálogo abierto en WAL, el cambio no se
        puede completar sin arriesgar sus transacciones: se falla cerrado y no
        se borra ni se adopta ningún sidecar.
        """
        # El modo WAL está en la cabecera (bytes 18-19). Leerla no toma el
        # bloqueo que otra ventana pueda retener mientras migra; consultar
        # ``PRAGMA journal_mode`` sí lo pediría y rompería esa espera.
        if not _wal_header(Path(self.path)):
            # ``delete``, ``memory``, ``off``…: no dejan -wal/-shm persistentes.
            return
        target = Path(self.path)
        if _sqlite_sidecars(target) and _is_readonly_file(target):
            raise CatalogError(
                "El catálogo está en modo WAL de solo lectura y conserva "
                "archivos auxiliares de SQLite; no se puede consolidar en un "
                "único archivo sin permiso de escritura. No se ha modificado "
                "ni borrado nada."
            )
        try:
            changed = conn.execute("PRAGMA journal_mode=DELETE").fetchone()
        except sqlite3.OperationalError as exc:
            if _is_lock_error(exc):
                raise CatalogError(
                    "El catálogo está abierto en modo WAL por otro programa; "
                    "ciérrelo para que qbt-elrocho pueda consolidarlo en un "
                    "único archivo. No se ha modificado ni borrado nada."
                ) from None
            raise CatalogError(
                f"No se pudo normalizar el catálogo a un único archivo: {exc}"
            ) from None
        if not changed or str(changed[0]).lower() != "delete":
            actual = changed[0] if changed else "desconocido"
            raise CatalogError(
                "El catálogo no se pudo consolidar en un único archivo "
                f"(modo de diario resultante: {actual})."
            )

    def _wait_for_version(
        self, conn: sqlite3.Connection, deadline: float
    ) -> int:
        """Lee ``user_version`` reintentando mientras dure un bloqueo ajeno.

        La primera lectura puede agotar ``busy_timeout`` si otra ventana
        mantiene un bloqueo exclusivo migrando; se espera hasta ``deadline``
        antes de rendirse, igual que en la migración.
        """
        while True:
            try:
                return self._read_version(conn)
            except sqlite3.OperationalError as exc:
                if not _is_lock_error(exc) or time.monotonic() >= deadline:
                    raise
                time.sleep(self._MIGRATION_POLL_SECONDS)

    def _version_or_none(self, conn: sqlite3.Connection) -> int | None:
        try:
            return self._read_version(conn)
        except sqlite3.OperationalError:
            return None

    @staticmethod
    def _reject_unknown_version(version: int) -> None:
        if version not in (0, 1, 2, 3, 4, 5, 6):
            raise CatalogError(
                f"Versión de esquema desconocida: {version} "
                f"(se esperaba {SCHEMA_VERSION}); no se modifica el catálogo"
            )

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """Actualiza el esquema dentro de una transacción de escritura única.

        ``BEGIN IMMEDIATE`` se ejecuta *antes* de leer ``user_version``: si dos
        ventanas migran a la vez, la segunda espera al bloqueo y, al releer la
        versión, ya encuentra el esquema actualizado y no repite el trabajo.
        Todo el DDL comparte la transacción: si algo falla se deshace por
        completo y el catálogo queda en su versión anterior.
        """
        conn.execute("BEGIN IMMEDIATE")
        try:
            version = self._read_version(conn)
            if version == SCHEMA_VERSION:
                conn.execute("ROLLBACK")
                return
            self._reject_unknown_version(version)
            if version == 6 and not _is_memory(self.path):
                existing = {row[0].lower() for row in conn.execute("SELECT name FROM sqlite_master")}
                if existing.intersection(inventory.SCHEMA):
                    raise CatalogError("El catálogo v6 ya contiene objetos reservados de la caché")
                # Bajo el bloqueo de escritor y antes del primer cambio de página.
                try:
                    backup.create_backup(Path(self.path).parent, catalog_path=self.path)
                except backup.BackupError as exc:
                    raise CatalogError(f"Falló la copia previa a la migración: {exc}") from None
            self._upgrade(conn, version)
            self._ensure_observed_locations(conn)
            for statement in inventory.SCHEMA.values():
                conn.execute(statement)
            inventory.check_schema(conn)
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    def _upgrade(self, conn: sqlite3.Connection, version: int) -> None:
        if version == 0:
            conn.execute(_SCHEMA)
            conn.execute(_SEND_HISTORY_SCHEMA)
            conn.execute(_OBSERVED_LOCATIONS_SCHEMA)
            return
        if version == 1:
            # v1 → v2: se añade la asociación al servidor; los registros
            # anteriores quedan «sin servidor» (cadena vacía).
            conn.execute(
                "ALTER TABLE records ADD COLUMN server TEXT NOT NULL DEFAULT ''"
            )
        # v1 y v2 pueden conservar registros «sin servidor» heredados de antes
        # de la asociación por servidor (27-11-2026). Se eliminan: no hay forma
        # de atribuirlos con seguridad a un servidor y, en modo sin conexión,
        # seguían apareciendo y generaban avisos de «título parecido» entre
        # ellos. Decisión del usuario.
        if version in (1, 2):
            conn.execute("DELETE FROM records WHERE server = ''")
        # El historial de envíos se añade en v4 y no depende de records.
        if version < 4:
            conn.execute(_SEND_HISTORY_SCHEMA)
        # v5: la clave primaria pasa de (source) a (server, source).
        if version < 5:
            self._rebuild_records(conn)
        # v6: última ubicación observada, independiente de records e historial.
        if version < 6:
            conn.execute(_OBSERVED_LOCATIONS_SCHEMA)
            conn.execute(_OBSERVED_LOCATIONS_V2_INDEX_SCHEMA)
            self._rescue_observed_locations(conn)

    def _ensure_observed_locations(self, conn: sqlite3.Connection) -> None:
        """Garantiza la tabla de observaciones al abrir un catálogo v6.

        ``user_version`` es una promesa: un catálogo que declara la versión 6
        debe poder guardar y leer observaciones. Si la tabla falta (copia
        parcial o edición externa), se crea vacía —no hay datos que perder— en
        lugar de abrir y fallar en la primera reimportación. Si existe pero le
        faltan columnas, no se toca y se falla cerrado: reconstruirla podría
        perder observaciones reales. Si falta y el archivo no admite escritura,
        tampoco se puede reparar y se rechaza al abrir.

        El índice de v2 se añade con ``IF NOT EXISTS`` y sin subir la versión:
        los catálogos creados por versiones anteriores siguen siendo v6.
        """
        columns = {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(observed_locations)")
        }
        # Un archivo sin permiso de escritura no puede repararse aunque no sea
        # el caso ``immutable`` del WAL: se detecta igual para no convertir una
        # apertura válida de solo lectura en un error de escritura.
        writable = not self._readonly_immutable and (
            _is_memory(self.path) or not _is_readonly_file(Path(self.path))
        )
        if columns:
            missing = _OBSERVED_LOCATIONS_COLUMNS - columns
            if missing:
                raise CatalogError(
                    "La tabla 'observed_locations' del catálogo está "
                    "incompleta (faltan: " + ", ".join(sorted(missing))
                    + "); no se modifica."
                )
        elif not writable:
            raise CatalogError(
                "El catálogo declara la versión 6 pero no contiene la tabla "
                "'observed_locations' y no admite escritura; no se modifica."
            )
        else:
            conn.execute(_OBSERVED_LOCATIONS_SCHEMA)
        if not writable:
            return
        indexed = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?",
            ("observed_locations_v2",),
        ).fetchone()
        if indexed is None:
            conn.execute(_OBSERVED_LOCATIONS_V2_INDEX_SCHEMA)

    @staticmethod
    def _rescue_observed_locations(conn: sqlite3.Connection) -> None:
        """Recupera las ubicaciones que el servidor ya declaró en v5.

        En v5 ``confidence = 'servidor'`` marcaba un destino reescrito desde
        ``save_path``. Al crear la tabla de observaciones se rescatan esas
        filas para que eliminar y reimportar no pierda la ubicación. Solo se
        aceptan identidades completas y rutas absolutas sin ``..`` ni
        controles. Si dos filas de la misma identidad declaran destinos
        distintos, no se elige una arbitrariamente. El historial de envíos no
        se toca: su destino es la ruta elegida al enviar, no una observación.
        """
        rows = conn.execute(
            "SELECT server, info_hash_v1, info_hash_v2, destination "
            "FROM records WHERE confidence = 'servidor'"
        ).fetchall()
        candidates: dict[tuple[str, str, str], str] = {}
        conflicts: set[tuple[str, str, str]] = set()
        for row in rows:
            server, v1, v2, destination = row[0], row[1], row[2], row[3]
            if not isinstance(server, str) or not server:
                continue
            try:
                _validate_hash("info_hash_v1", v1)
                _validate_hash("info_hash_v2", v2)
            except CatalogError:
                continue
            if v1 is None and v2 is None:
                continue
            if not _valid_observed_destination(destination):
                continue
            key = (server, v1 or "", v2 or "")
            if key in candidates and candidates[key] != destination:
                conflicts.add(key)
            else:
                candidates.setdefault(key, destination)
        for key in conflicts:
            candidates.pop(key, None)
        for (server, v1, v2), destination in candidates.items():
            conn.execute(
                "INSERT INTO observed_locations "
                "(server, info_hash_v1, info_hash_v2, destination) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT (server, info_hash_v1, info_hash_v2) DO NOTHING",
                (server, v1, v2, destination),
            )

    def _rebuild_records(self, conn: sqlite3.Connection) -> None:
        """Recrea ``records`` con la PK compuesta conservando ``rowid``.

        El ``rowid`` es el orden visible del catálogo (``ORDER BY rowid``) y no
        se puede perder al reconstruir la tabla: se copia explícitamente. El
        historial de envíos es independiente y no se toca.
        """
        conn.execute(_RECORDS_SCHEMA.format(table="records_v5"))
        conn.execute(
            f"INSERT INTO records_v5 (rowid, {_COLUMNS}) "
            f"SELECT rowid, {_COLUMNS} FROM records"
        )
        conn.execute("DROP TABLE records")
        conn.execute("ALTER TABLE records_v5 RENAME TO records")

    def list_records(self) -> list[LocalRecord]:
        self._ensure_open()
        try:
            rows = self._conn.execute(
                f"SELECT {_COLUMNS} FROM records ORDER BY rowid"
            ).fetchall()
        except sqlite3.Error as exc:
            raise CatalogError(f"No se pudo leer el catálogo: {exc}") from None
        records = [
            LocalRecord(
                source=row["source"],
                info_hash_v1=row["info_hash_v1"],
                info_hash_v2=row["info_hash_v2"],
                kind=row["kind"],
                title=row["title"],
                season=row["season"],
                quality=row["quality"],
                confidence=row["confidence"],
                destination=row["destination"],
                included=bool(row["included"]),
                error=row["error"],
                server=row["server"],
            )
            for row in rows
        ]
        for row, record in zip(rows, records):
            if type(row["included"]) is not int or row["included"] not in (0, 1):
                raise CatalogError("El campo included del catálogo está dañado")
            _validate_record(record)
        return records

    def save(self, record: LocalRecord) -> None:
        self._ensure_open()
        _validate_record(record)
        values = (
            record.source,
            record.info_hash_v1,
            record.info_hash_v2,
            record.kind,
            record.title,
            record.season,
            record.quality,
            record.confidence,
            record.destination,
            int(record.included),
            record.error,
            record.server,
        )
        try:
            self._run_write(
                f"INSERT INTO records ({_COLUMNS}) VALUES ({_PLACEHOLDERS}) "
                f"ON CONFLICT (server, source) DO UPDATE SET {_UPDATE_ASSIGNMENTS}",
                values,
            )
        except sqlite3.Error as exc:
            raise CatalogError(f"No se pudo guardar {record.source}: {exc}") from None

    def update_observed_destination(self, record: LocalRecord, destination: str) -> bool:
        """Guarda una ruta observada sin pisar cambios ni recrear filas.

        La pareja, ambas identidades y el destino anterior deben seguir siendo
        los leídos. Se marca la procedencia «servidor»; el historial y los demás
        campos permanecen intactos.
        La validación de la ruta remota corresponde al panel de revisión.
        """
        self._ensure_open()
        _validate_record(record)
        if not isinstance(destination, str) or not destination:
            raise CatalogError("El destino observado no puede estar vacío")
        try:
            cursor = self._run_write(
                "UPDATE records SET destination = ?, confidence = 'servidor' "
                "WHERE source = ? AND server = ? "
                "AND info_hash_v1 IS ? AND info_hash_v2 IS ? AND destination = ?",
                (destination, record.source, record.server,
                 record.info_hash_v1, record.info_hash_v2, record.destination),
            )
        except sqlite3.Error as exc:
            raise CatalogError(f"No se pudo actualizar la ubicación de {record.source}: {exc}") from None
        return cursor.rowcount > 0

    def clear_included(self, source: str, server: str) -> bool:
        """Desmarca «Incluir» de la fila (``server``, ``source``).

        La identidad es explícita: la misma ruta puede existir en varios
        servidores y el desmarcado no debe alcanzar a los demás. Es un
        ``UPDATE`` dirigido a la fila existente: si otra ventana la eliminó, no
        se vuelve a insertar; si cambió otros campos (por ejemplo el destino),
        se conservan. Devuelve ``True`` si había una fila que actualizar y
        ``False`` si ya no existe, para distinguir «no había nada que limpiar»
        de un error, que se lanza como ``CatalogError``.
        """
        self._ensure_open()
        if not isinstance(source, str) or not source:
            raise CatalogError("El campo source no puede estar vacío")
        if not isinstance(server, str):
            raise CatalogError("El campo server debe ser texto")
        try:
            cursor = self._run_write(
                "UPDATE records SET included = 0 WHERE server = ? AND source = ?",
                (server, source),
            )
        except sqlite3.Error as exc:
            raise CatalogError(f"No se pudo actualizar {source}: {exc}") from None
        return cursor.rowcount > 0

    def delete(self, source: str, server: str) -> bool:
        """Elimina la fila (``server``, ``source``); devuelve si existía.

        ``server`` es obligatorio: la misma ruta de origen puede estar asociada
        a varios servidores y un borrado sólo por ruta destruiría las filas de
        los demás. El ``WHERE`` compuesto identifica exactamente una fila.
        """
        self._ensure_open()
        if not isinstance(source, str) or not source:
            raise CatalogError("El campo source no puede estar vacío")
        if not isinstance(server, str):
            raise CatalogError("El campo server debe ser texto")
        try:
            cursor = self._run_write(
                "DELETE FROM records WHERE server = ? AND source = ?",
                (server, source),
            )
        except sqlite3.Error as exc:
            raise CatalogError(f"No se pudo eliminar {source}: {exc}") from None
        return cursor.rowcount > 0

    def remember_observed_location(
        self, server: str, info_hash_v1: str | None, info_hash_v2: str | None,
        destination: str,
    ) -> None:
        """Guarda la última ubicación que el servidor declaró para una identidad.

        La clave es (servidor, v1, v2) y vive fuera de ``records`` y de
        ``send_history``: eliminar la revisión no borra este dato y el historial
        de envíos no se modifica. Se exige una identidad completa (al menos un
        hash válido) y una ruta absoluta, sin caracteres de control ni
        componentes ``..``; la pertenencia a una raíz se comprueba al usarla,
        porque una observación puede quedar fuera de las raíces actuales.

        La identidad ausente se almacena como cadena vacía: la clave primaria
        nunca compara NULL consigo mismo y dos observaciones equivalentes
        podrían duplicarse. Al repetir la misma clave se conserva solo la
        última ubicación observada; si el destino no cambia, no se reescribe la
        fila.
        """
        self._ensure_open()
        if not isinstance(server, str) or not server:
            raise CatalogError("El campo server no puede estar vacío")
        _validate_hash("info_hash_v1", info_hash_v1)
        _validate_hash("info_hash_v2", info_hash_v2)
        if info_hash_v1 is None and info_hash_v2 is None:
            raise CatalogError(
                "La ubicación observada necesita al menos un hash completo"
            )
        if not isinstance(destination, str) or not destination:
            raise CatalogError("El destino observado no puede estar vacío")
        if not _valid_observed_destination(destination):
            raise CatalogError(
                "El destino observado debe ser una ruta absoluta, sin "
                "componentes '..' ni caracteres de control"
            )
        try:
            self._run_write(
                "INSERT INTO observed_locations "
                "(server, info_hash_v1, info_hash_v2, destination) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT (server, info_hash_v1, info_hash_v2) "
                "DO UPDATE SET destination = excluded.destination "
                "WHERE observed_locations.destination <> excluded.destination",
                (server, info_hash_v1 or "", info_hash_v2 or "", destination),
            )
        except sqlite3.Error as exc:
            raise CatalogError(
                f"No se pudo guardar la ubicación observada: {exc}"
            ) from None

    def last_observed_location(
        self, server: str, info_hash_v1: str | None, info_hash_v2: str | None,
    ) -> str | None:
        """Última ubicación observada, solo con coincidencia completa y única.

        No consulta ``send_history``: la ruta elegida al enviar es histórica y
        no acredita dónde está hoy el torrent. Se exige que la identidad
        consultada sea completa y que al menos una observación guardada comparta
        una familia de hash completa. Varias filas compatibles se aceptan solo
        si declaran el mismo destino: si discrepan, la identidad es ambigua y se
        devuelve ``None`` para que el llamador use su respaldo explícito.

        Cada consulta se resuelve con búsquedas indexadas (clave primaria por
        v1 y el índice ``observed_locations_v2`` cuando solo se declara v2), no
        recorriendo todas las observaciones del servidor.
        """
        self._ensure_open()
        if not isinstance(server, str) or not server:
            return None
        _validate_hash("info_hash_v1", info_hash_v1)
        _validate_hash("info_hash_v2", info_hash_v2)
        if info_hash_v1 is None and info_hash_v2 is None:
            return None
        conn = self._conn
        if conn is None:  # pragma: no cover - _ensure_open ya lo rechazó
            raise CatalogError("El catálogo está cerrado")
        # Solo puede coincidir una fila que comparta una familia declarada:
        # (v1, v2) exacta, la variante solo-v1 o la variante solo-v2. Cualquier
        # otra fila que declare una familia distinta entra en conflicto y no se
        # selecciona; ``identities_match`` confirma la compatibilidad final.
        select = (
            "SELECT info_hash_v1, info_hash_v2, destination "
            "FROM observed_locations WHERE server = ? AND "
        )
        if info_hash_v1 is not None and info_hash_v2 is not None:
            # Tres claves exactas de la primaria, unidas: SQLite no optimiza
            # como búsquedas indexadas la misma condición expresada con OR.
            sql = (
                select + "info_hash_v1 = ? AND info_hash_v2 = ? "
                "UNION ALL " + select + "info_hash_v1 = ? AND info_hash_v2 = '' "
                "UNION ALL " + select + "info_hash_v1 = '' AND info_hash_v2 = ?"
            )
            params = (
                server, info_hash_v1, info_hash_v2,
                server, info_hash_v1,
                server, info_hash_v2,
            )
        elif info_hash_v1 is not None:
            sql = select + "info_hash_v1 = ?"
            params = (server, info_hash_v1)
        else:
            sql = select + "info_hash_v2 = ?"
            params = (server, info_hash_v2)
        try:
            rows = conn.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            raise CatalogError(
                f"No se pudo leer la ubicación observada: {exc}"
            ) from None
        destinations = {
            row["destination"]
            for row in rows
            if identities_match(
                row["info_hash_v1"] or None, row["info_hash_v2"] or None,
                info_hash_v1, info_hash_v2,
            )
        }
        if len(destinations) != 1:
            return None
        return destinations.pop() or None

    def update_import_state(
        self, source: str, server: str, info_hash_v1: str | None,
        info_hash_v2: str | None, error: str, included: bool = False,
    ) -> bool:
        """Actualiza solo ``error`` e ``included`` de una fila concreta.

        Se exige que sigan coincidiendo servidor e identidad: si otra ventana
        reasoció la ruta o la reimportó con otro torrent, no se toca. Un
        ``UPDATE`` dirigido conserva título, destino y confianza que otra
        ventana pudo cambiar, en lugar de reescribir toda la fila.
        """
        self._ensure_open()
        if not isinstance(source, str) or not source:
            raise CatalogError("El campo source no puede estar vacío")
        if not isinstance(server, str):
            raise CatalogError("El campo server debe ser texto")
        if not isinstance(error, str):
            raise CatalogError("El campo error debe ser texto")
        if not isinstance(included, bool):
            raise CatalogError("El campo included debe ser booleano")
        try:
            cursor = self._run_write(
                "UPDATE records SET error = ?, included = ? "
                "WHERE source = ? AND server = ? "
                "AND info_hash_v1 IS ? AND info_hash_v2 IS ?",
                (error, int(included), source, server,
                 info_hash_v1, info_hash_v2),
            )
        except sqlite3.Error as exc:
            raise CatalogError(f"No se pudo actualizar {source}: {exc}") from None
        return cursor.rowcount > 0

    def clear(self) -> int:
        """Elimina todos los registros y devuelve cuántos había."""
        self._ensure_open()
        try:
            cursor = self._run_write("DELETE FROM records")
        except sqlite3.Error as exc:
            raise CatalogError(f"No se pudo limpiar el catálogo: {exc}") from None
        return cursor.rowcount

    def record_send(self, record: LocalRecord, server: str, sent_at: str,
                    result: str, message: str = "") -> None:
        """Añade una entrada de auditoría al historial de envíos."""
        self._ensure_open()
        if not isinstance(record, LocalRecord):
            raise CatalogError("record_send() espera una instancia de LocalRecord")
        for name, value in (("server", server), ("sent_at", sent_at), ("message", message)):
            if not isinstance(value, str):
                raise CatalogError(f"El campo {name} debe ser texto")
            if any(ord(char) < 32 for char in value):
                raise CatalogError(f"El campo {name} no puede contener caracteres de control")
        if not server:
            raise CatalogError("El campo server no puede estar vacío")
        if not sent_at:
            raise CatalogError("El campo sent_at no puede estar vacío")
        if result not in ("ok", "error"):
            raise CatalogError("El campo result debe ser 'ok' o 'error'")
        values = (
            record.source, record.info_hash_v1, record.info_hash_v2, record.title,
            record.destination, server, sent_at, result, message,
        )
        try:
            self._run_write(
                "INSERT INTO send_history "
                "(source, info_hash_v1, info_hash_v2, title, destination, "
                "server, sent_at, result, message) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                values,
            )
        except sqlite3.Error as exc:
            raise CatalogError(f"No se pudo guardar el historial del envío: {exc}") from None

    def list_sends(self) -> list[SendRecord]:
        """Devuelve el historial de envíos en orden cronológico de inserción."""
        self._ensure_open()
        try:
            rows = self._conn.execute(
                "SELECT source, info_hash_v1, info_hash_v2, title, destination, "
                "server, sent_at, result, message FROM send_history ORDER BY id"
            ).fetchall()
        except sqlite3.Error as exc:
            raise CatalogError(f"No se pudo leer el historial de envíos: {exc}") from None
        records = [
            SendRecord(
                source=row["source"],
                info_hash_v1=row["info_hash_v1"],
                info_hash_v2=row["info_hash_v2"],
                title=row["title"],
                destination=row["destination"],
                server=row["server"],
                sent_at=row["sent_at"],
                result=row["result"],
                message=row["message"],
            )
            for row in rows
        ]
        for record in records:
            if record.result not in ("ok", "error"):
                raise CatalogError("El campo result del historial está dañado")
            for name in ("source", "title", "destination", "server", "sent_at", "message"):
                if not isinstance(getattr(record, name), str):
                    raise CatalogError(f"El campo {name} del historial está dañado")
        return records

    def close(self) -> None:
        self._discard()
