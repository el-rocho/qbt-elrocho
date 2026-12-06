"""Registro diagnóstico de importaciones locales, sin credenciales ni contenido.

Cada intento de incorporar un ``.torrent`` deja una línea JSON junto al
catálogo local. El registro sirve para responder «¿por qué no aparece el
archivo?» sin abrir una consola: distingue entre incorporado, ya estaba,
oculto por los filtros de la vista, asociado a otro servidor, error de lectura
y error de guardado.

Límites de seguridad y privacidad:

* No se escribe la URL del servidor, ni usuario, contraseña, cookie o cabecera.
* No se escribe el contenido del torrent, su info hash, el destino ni rutas
  completas; del nombre solo se guarda el del archivo sin su carpeta, junto a un
  hash corto de la ruta (para correlacionar el mismo archivo sin revelarla) y un
  código de motivo.
* Las líneas se anexan de una sola escritura y bajo un bloqueo entre procesos,
  de modo que dos ventanas no mezclan ni pierden entradas.
* El archivo se crea con permisos de lectura y escritura solo para el usuario
  (0600) y su carpeta con 0700. Un fallo del registro nunca impide importar.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re

# Resultados admitidos. Cualquier otro valor se registra como «other» para no
# convertir el registro en un canal de datos arbitrarios.
EVENT_IMPORTED = "imported"
EVENT_UNCHANGED = "unchanged"
EVENT_HIDDEN_FILTERS = "hidden_filters"
EVENT_HIDDEN_SERVER = "hidden_server"
EVENT_ERROR = "error"
EVENT_SKIPPED = "skipped"
EVENTS = frozenset({
    EVENT_IMPORTED,
    EVENT_UNCHANGED,
    EVENT_HIDDEN_FILTERS,
    EVENT_HIDDEN_SERVER,
    EVENT_ERROR,
    EVENT_SKIPPED,
})

# Motivos: códigos cerrados, sin texto libre. Ver ``REASONS`` en la interfaz.
REASON_OTHER_SERVER = "other_server"
REASON_ACTIVE_FILTERS = "active_filters"
REASON_TORRENT_UNREADABLE = "torrent_unreadable"
REASON_CATALOG_WRITE_FAILED = "catalog_write_failed"
REASON_CATALOG_UNAVAILABLE = "catalog_unavailable"
REASON_CATALOG_READ_FAILED = "catalog_read_failed"
REASON_HISTORY_READ_FAILED = "history_read_failed"
REASON_ABORTED = "aborted"

_MAX_FILE_CHARS = 200
_MAX_READ_BYTES = 256 * 1024
_REASON_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
# Controles C0/C1 y marcas bidireccionales: evitan saltos de línea y texto que
# se muestre en un orden distinto al guardado.
_CONTROL_PATTERN = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
_WINDOWS_PATH_SPLIT = re.compile(r"[\\/]")


def log_path_for_catalog(catalog_path) -> Path | None:
    """Ruta del registro a partir de la del catálogo; ``None`` si es en memoria.

    En una instalación normal el catálogo se llama ``qbt-elrocho.sqlite3`` y el
    registro queda a su lado como ``qbt-elrocho.importaciones.log``. Guardar la
    ruta en la ayuda emergente evita suponer el perfil del usuario.
    """
    if catalog_path is None:
        return None
    text = str(catalog_path)
    if not text or text == ":memory:" or text.startswith("file:"):
        return None
    path = Path(text).expanduser()
    stem = path.stem or path.name
    return path.with_name(f"{stem}.importaciones.log")


def _file_label(source: str) -> str:
    """Nombre del archivo sin su carpeta, sin controles y con tope de longitud."""
    name = _WINDOWS_PATH_SPLIT.split(str(source))[-1]
    name = _CONTROL_PATTERN.sub("�", name).strip()
    if len(name) > _MAX_FILE_CHARS:
        name = name[:_MAX_FILE_CHARS] + "…"
    return name or "?"


def _path_ref(source: str) -> str:
    """Huella corta de la ruta: correlaciona sin revelar la carpeta."""
    return hashlib.sha256(os.fsencode(str(source))).hexdigest()[:12]


def _safe_reason(reason: str) -> str:
    if not reason:
        return ""
    return reason if _REASON_PATTERN.fullmatch(reason or "") else "other"


@contextmanager
def _exclusive_lock(lock_path: Path):
    """Bloqueo exclusivo entre procesos para anexar al registro.

    POSIX usa ``flock``. Windows usa ``msvcrt.locking``; el archivo contiene un
    byte para que el bloqueo tenga un rango válido. Si la plataforma no ofrece
    bloqueo se continúa: la escritura sigue siendo una sola llamada con
    ``O_APPEND``, que no intercala líneas de menos de un bloque.
    """
    handle = None
    try:
        lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        handle = open(lock_path, "a+b")
        if os.name == "nt":
            import msvcrt

            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    except (ImportError, OSError):
        # El registro es diagnóstico: un bloqueo imposible no debe romper la
        # importación ni impedir el intento de escritura.
        pass
    try:
        yield
    finally:
        if handle is not None:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except (ImportError, OSError):
                pass
            handle.close()


class ImportLog:
    """Anexa y lee el registro diagnóstico; nunca lanza por un fallo de E/S."""

    def __init__(self, path) -> None:
        self.path = Path(path) if path is not None else None
        self.last_error = ""

    @property
    def enabled(self) -> bool:
        return self.path is not None

    def record(self, event: str, source: str, reason: str = "") -> bool:
        """Añade una entrada; devuelve ``False`` si no se pudo escribir."""
        if self.path is None:
            return False
        payload = {
            "ts": datetime.now(timezone.utc)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z"),
            "event": event if event in EVENTS else "other",
            "file": _file_label(source),
            "ref": _path_ref(source),
            "reason": _safe_reason(reason),
        }
        line = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ) + "\n"
        encoded = line.encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        flags |= getattr(os, "O_NOFOLLOW", 0)
        lock_path = self.path.with_name(self.path.name + ".lock")
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with _exclusive_lock(lock_path):
                descriptor = os.open(self.path, flags, 0o600)
                try:
                    written = os.write(descriptor, encoded)
                finally:
                    os.close(descriptor)
            if written != len(encoded):
                raise OSError("escritura incompleta")
        except OSError as exc:
            self.last_error = exc.__class__.__name__
            return False
        self.last_error = ""
        return True

    def entries(self, limit: int = 200) -> list[dict[str, str]]:
        """Últimas ``limit`` entradas válidas, de la más antigua a la más nueva.

        Solo se devuelven los campos conocidos y saneados: aunque alguien
        editara el archivo a mano, la interfaz no mostrará URL ni claves
        ajenas.
        """
        if self.path is None or limit <= 0:
            return []
        try:
            with open(self.path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                start = max(0, size - _MAX_READ_BYTES)
                handle.seek(start)
                data = handle.read()
        except OSError as exc:
            self.last_error = exc.__class__.__name__
            return []
        if start:
            # La primera línea puede estar cortada por el punto de lectura; si
            # no hay ningún salto, todo lo leído es un fragmento.
            _head, separator, rest = data.partition(b"\n")
            data = rest if separator else b""
        entries: list[dict[str, str]] = []
        for raw in data.decode("utf-8", "replace").splitlines():
            try:
                parsed = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(parsed, dict):
                continue
            clean = {
                key: value[:_MAX_FILE_CHARS * 2]
                for key in ("ts", "event", "file", "ref", "reason")
                if isinstance(value := parsed.get(key), str)
            }
            if clean:
                entries.append(clean)
        return entries[-limit:]
