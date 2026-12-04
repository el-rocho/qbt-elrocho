"""Catálogo local SQLite de metadatos de torrents; sin contenido ni credenciales."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

SCHEMA_VERSION = 4

_SCHEMA = """
CREATE TABLE records (
    source        TEXT PRIMARY KEY,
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
    server        TEXT NOT NULL DEFAULT ''
)
"""

_SEND_HISTORY_SCHEMA = """
CREATE TABLE send_history (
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
    f"{column} = excluded.{column}" for column in _COLUMN_LIST if column != "source"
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

    def __init__(self, path: str | Path) -> None:
        raw = str(path)
        self._closed = False
        self._conn: sqlite3.Connection | None = None
        if _is_memory(raw):
            self.path = raw
        else:
            self.path = str(Path(raw).expanduser())
            try:
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise CatalogError(
                    f"No se pudo crear la carpeta del catálogo: {exc}"
                ) from None
        try:
            self._conn = sqlite3.connect(self.path, uri=self.path.startswith("file:"))
        except sqlite3.Error as exc:
            self._closed = True
            raise CatalogError(f"No se pudo abrir el catálogo: {exc}") from None
        self._conn.row_factory = sqlite3.Row
        self._initialize()

    def _ensure_open(self) -> None:
        if self._closed or self._conn is None:
            raise CatalogError("El catálogo está cerrado")

    def _discard(self) -> None:
        if self._conn is not None:
            self._conn.close()
        self._closed = True

    def _initialize(self) -> None:
        try:
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            if version == SCHEMA_VERSION:
                return
            if version not in (0, 1, 2, 3):
                raise CatalogError(
                    f"Versión de esquema desconocida: {version} "
                    f"(se esperaba {SCHEMA_VERSION}); no se modifica el catálogo"
                )
            with self._conn:
                if version == 0:
                    self._conn.execute(_SCHEMA)
                elif version == 1:
                    # v1 → v2: se añade la asociación al servidor; los registros
                    # anteriores quedan «sin servidor» (cadena vacía).
                    self._conn.execute(
                        "ALTER TABLE records ADD COLUMN server TEXT NOT NULL DEFAULT ''"
                    )
                # v1 y v2 pueden conservar registros «sin servidor» heredados de
                # antes de la asociación por servidor (27-11-2026). Se eliminan:
                # no hay forma de atribuirlos con seguridad a un servidor y, en
                # modo sin conexión, seguían apareciendo y generaban avisos de
                # «título parecido» entre ellos. Decisión del usuario.
                if version in (1, 2):
                    self._conn.execute("DELETE FROM records WHERE server = ''")
                # El historial de envíos se añade en v4 y no depende de records.
                self._conn.execute(_SEND_HISTORY_SCHEMA)
                self._conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        except CatalogError:
            self._discard()
            raise
        except sqlite3.Error as exc:
            self._discard()
            raise CatalogError(f"No se pudo inicializar el catálogo: {exc}") from None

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
            with self._conn:
                self._conn.execute(
                    f"INSERT INTO records ({_COLUMNS}) VALUES ({_PLACEHOLDERS}) "
                    f"ON CONFLICT (source) DO UPDATE SET {_UPDATE_ASSIGNMENTS}",
                    values,
                )
        except sqlite3.Error as exc:
            raise CatalogError(f"No se pudo guardar {record.source}: {exc}") from None

    def clear_included(self, source: str) -> bool:
        """Desmarca «Incluir» sin reescribir ni recrear el registro.

        Es un ``UPDATE`` dirigido a la fila existente: si otra ventana la
        eliminó, no se vuelve a insertar; si cambió otros campos (por ejemplo
        el destino), se conservan. Devuelve ``True`` si había una fila que
        actualizar y ``False`` si ya no existe, para distinguir «no había nada
        que limpiar» de un error, que se lanza como ``CatalogError``.
        """
        self._ensure_open()
        if not isinstance(source, str) or not source:
            raise CatalogError("El campo source no puede estar vacío")
        try:
            with self._conn:
                cursor = self._conn.execute(
                    "UPDATE records SET included = 0 WHERE source = ?", (source,)
                )
        except sqlite3.Error as exc:
            raise CatalogError(f"No se pudo actualizar {source}: {exc}") from None
        return cursor.rowcount > 0

    def delete(self, source: str, server: str | None = None) -> bool:
        """Elimina un registro por su ruta de origen; devuelve si había uno.

        ``server`` acota el borrado al servidor indicado. La clave primaria es
        solo la ruta, así que otra ventana pudo reasociar la fila a otro
        servidor entre el dibujo y este borrado: el ``WHERE`` condicional evita
        destruir datos ajenos sin depender de una comprobación previa.
        """
        self._ensure_open()
        if server is None:
            statement = "DELETE FROM records WHERE source = ?"
            parameters = (source,)
        else:
            statement = "DELETE FROM records WHERE source = ? AND server = ?"
            parameters = (source, server)
        try:
            with self._conn:
                cursor = self._conn.execute(statement, parameters)
        except sqlite3.Error as exc:
            raise CatalogError(f"No se pudo eliminar {source}: {exc}") from None
        return cursor.rowcount > 0

    def clear_server(self, server: str) -> int:
        """Elimina los registros del servidor indicado y devuelve cuántos había.

        Es un ``DELETE`` acotado por servidor: «Limpiar todo» no debe borrar
        filas que otra ventana reasoció a otro servidor desde el último dibujo.
        """
        self._ensure_open()
        if not isinstance(server, str):
            raise CatalogError("El campo server debe ser texto")
        try:
            with self._conn:
                cursor = self._conn.execute(
                    "DELETE FROM records WHERE server = ?", (server,)
                )
        except sqlite3.Error as exc:
            raise CatalogError(f"No se pudo limpiar el servidor: {exc}") from None
        return cursor.rowcount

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
            with self._conn:
                cursor = self._conn.execute(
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
            with self._conn:
                cursor = self._conn.execute("DELETE FROM records")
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
            with self._conn:
                self._conn.execute(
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
