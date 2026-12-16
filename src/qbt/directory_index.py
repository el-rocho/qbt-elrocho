"""Índice recursivo en memoria de las carpetas configuradas del servidor.

La Web API de qBittorrent solo lista un nivel por consulta. Este módulo lo
recorre por niveles (BFS) para ofrecer una segunda fuente de destinos cuando un
título no coincide con los torrents remotos. Todas las operaciones son lecturas
de ``app/getDirectoryContent``; no se crea, mueve ni borra nada en el servidor.

Garantías de seguridad:

* Límite de profundidad y de entradas retenidas; opcionalmente se pueden fijar
  límites de carpetas leídas y de tiempo.
  Al alcanzarlos el índice se marca ``complete=False`` con el motivo, para no
  presentar un catálogo truncado como completo.
* Cada raíz se lee siempre del servidor: nunca se reutiliza un caché previo que
  podría estar obsoleto y hacer pasar por completo un índice viejo.
* ``merge_indexes`` y ``merge_cached_entries`` conservan las rutas no releídas
  cuando el resultado es parcial, siempre con ``complete=False`` y un motivo
  visible. Si se trunca un listado al llegar al límite de entradas, esa ruta
  cuenta como releída y puede sustituir un listado anterior más completo.
* Cancelación y presupuesto de tiempo cooperativos: se comprueban entre
  consultas; una petición HTTP ya iniciada no se interrumpe ni se destruye.
  El resultado parcial se devuelve marcado.
* Cada nombre se valida como un único componente seguro antes de unirlo a la
  raíz. Nombres con separadores, ``..`` o caracteres de control se omiten; así
  una respuesta hostil no puede escapar de la raíz configurada.
* Se visitan rutas normalizadas una sola vez y la profundidad acota cualquier
  crecimiento tipo symlink, cuyos enlaces no expone la API.
* Un error de permisos o de red en una rama no invalida las demás; cualquier
  ``QBittorrentAuthError`` (con o sin código HTTP) aborta todo el índice porque
  la sesión ya no es utilizable.
"""

from __future__ import annotations

import ntpath
import posixpath
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import PureWindowsPath
from typing import Callable, Mapping, NoReturn

from .destinations import _is_windows_path, _join_path, _safe_component
from .qbittorrent import QBittorrentAuthError, QBittorrentError


@dataclass(frozen=True)
class IndexLimits:
    """Topes de una pasada recursiva; valores deliberadamente conservadores."""

    max_depth: int = 3
    max_directories: int | None = None
    max_entries: int = 20_000
    # Presupuesto de tiempo comprobado *entre* consultas. Una petición HTTP ya
    # iniciada no se interrumpe; el recorrido termina al volver de ella.
    max_seconds: float | None = 60.0

    def __post_init__(self) -> None:
        for name, value in (
            ("max_depth", self.max_depth),
            ("max_entries", self.max_entries),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} debe ser un entero no negativo")
        if self.max_directories is not None and (
            isinstance(self.max_directories, bool)
            or not isinstance(self.max_directories, int) or self.max_directories < 1
        ):
            raise ValueError("max_directories debe ser None o un entero positivo")
        if self.max_seconds is not None and (
            isinstance(self.max_seconds, bool)
            or not isinstance(self.max_seconds, (int, float))
            or self.max_seconds <= 0
        ):
            raise ValueError("max_seconds debe ser un número positivo")


DEFAULT_INDEX_LIMITS = IndexLimits()
MAX_INDEX_WORKERS = 8


def _path_key(path: str) -> str:
    """Clave de visita: ruta normalizada, con mayúsculas plegadas en Windows."""
    if _is_windows_path(path):
        return ntpath.normcase(ntpath.normpath(path))
    return posixpath.normpath(path)


def _is_absolute_root(path: object) -> bool:
    """Raíz absoluta POSIX o Windows, sin caracteres de control."""
    if not isinstance(path, str):
        return False
    if not path or any(ord(char) < 32 or ord(char) == 127 for char in path):
        return False
    if path.startswith("/"):
        return True
    return PureWindowsPath(path).is_absolute()


def _is_within(root: str, path: str) -> bool:
    """``path`` es la raíz o está debajo de ella, sin confundir prefijos."""
    root_key = _path_key(root)
    path_key = _path_key(path)
    if path_key == root_key:
        return True
    separator = "\\" if _is_windows_path(root) else "/"
    if not root_key.endswith(separator):
        root_key += separator
    return path_key.startswith(root_key)


def _reason_list(reasons: list[str]) -> tuple[str, ...]:
    """Motivos únicos en orden de aparición."""
    return tuple(dict.fromkeys(reasons))


def _raise_with_path(error: QBittorrentError, path: str) -> NoReturn:
    """Relanza el mismo tipo de error añadiendo la ruta que falló.

    El mensaje de la API no incluye el ``dirPath`` consultado, así que un
    rechazo de autenticación no diría qué carpeta lo provocó. Se conservan el
    tipo concreto (``QBittorrentAuthError`` o ``QBittorrentError``) y su
    ``status_code`` para que la interfaz siga tratándolo como error de sesión.
    """
    message = str(error).strip() or error.__class__.__name__
    if path not in message:
        message = f"{path}: {message}"
    raise type(error)(message, getattr(error, "status_code", None)) from error


def _sanitize_entries(raw, windows: bool) -> tuple[list[dict], int, list[str]]:
    """Entradas utilizables de un listado, más conteos de descartes.

    Un nombre debe ser un único componente seguro; así ni una respuesta hostil
    ni un caché antiguo pueden escapar de la raíz configurada.
    """
    if not isinstance(raw, (list, tuple)):
        return [], 1, []
    kept: list[dict] = []
    invalid = 0
    unsafe: list[str] = []
    for entry in raw:
        if not isinstance(entry, dict):
            invalid += 1
            continue
        name = entry.get("name")
        entry_type = entry.get("type")
        if not isinstance(name, str) or not name.strip() or entry_type not in ("dir", "file"):
            invalid += 1
            continue
        if _safe_component(name, windows=windows) != name:
            unsafe.append(name)
            continue
        kept.append(entry)
    return kept, invalid, unsafe


@dataclass(frozen=True)
class DirectoryIndex:
    """Catálogo de un servidor: entradas por ruta y estado de completitud.

    ``entries`` mapea cada ruta leída a sus hijos inmediatos. Una consulta por
    propuesta recorre ``entries_under(root)`` y así encuentra carpetas anidadas
    que el listado no recursivo de la pestaña nunca vio.
    """

    server: str
    roots: tuple[str, ...]
    entries: Mapping[str, tuple[dict, ...]]
    complete: bool
    cancelled: bool
    incomplete_reasons: tuple[str, ...]
    failed_paths: tuple[str, ...]
    directories_read: int
    entry_count: int
    folder_count: int
    file_count: int
    unsafe_names: tuple[str, ...] = ()
    invalid_entries: int = 0
    limits: IndexLimits = DEFAULT_INDEX_LIMITS
    # Pares (ruta, error real) de las carpetas que no se pudieron leer. Se
    # conservan para que la interfaz pueda mostrar el detalle accionable sin
    # perder la ruta concreta que falló.
    failures: tuple[tuple[str, str], ...] = ()
    # Tiempo de la pasada más reciente, no de los listados conservados.
    elapsed_seconds: float = 0.0
    partial_paths: tuple[str, ...] = ()

    def valid_for(self, server: str, roots) -> bool:
        """El índice corresponde al servidor y a las raíces actuales."""
        return self.server == server and self.roots == tuple(roots)

    def entries_under(self, root: str):
        """Pares ``(ruta, entrada)`` de la raíz y sus descendientes indexados."""
        for path, entries in self.entries.items():
            if not _is_within(root, path):
                continue
            for entry in entries:
                yield path, entry


def build_directory_index(
    client,
    roots,
    *,
    server: str = "",
    limits: IndexLimits = DEFAULT_INDEX_LIMITS,
    is_cancelled: Callable[[], bool] | None = None,
    on_progress: Callable[[str, int, int], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
    max_workers: int = 1,
) -> DirectoryIndex:
    """Recorre las raíces en anchura y devuelve un índice inmutable en memoria.

    Todas las rutas se leen del servidor en esta pasada: no se acepta ni se
    reutiliza un caché anterior, que podría estar obsoleto y producir un
    índice «completo» con datos viejos.

    ``clock`` permite inyectar un reloj en pruebas; por defecto usa
    ``time.monotonic``. El presupuesto ``limits.max_seconds`` se comprueba
    entre consultas: no interrumpe la petición HTTP en curso. Con
    ``max_workers > 1`` se solapan lecturas independientes, sin reutilizar
    listados previos; los límites y la combinación se aplican en orden BFS.
    Al terminar se espera siempre a todas las peticiones iniciadas.
    """
    if (isinstance(max_workers, bool) or not isinstance(max_workers, int)
            or not 1 <= max_workers <= MAX_INDEX_WORKERS):
        raise ValueError(f"max_workers debe estar entre 1 y {MAX_INDEX_WORKERS}")
    roots = (roots,) if isinstance(roots, str) else tuple(dict.fromkeys(roots or ()))
    for root in roots:
        if not _is_absolute_root(root):
            raise ValueError(f"Raíz no válida para el índice: {root!r}")

    cancelled = is_cancelled or (lambda: False)
    started = clock()
    entries: dict[str, tuple[dict, ...]] = {}
    reasons: list[str] = []
    failed_paths: list[str] = []
    partial_paths: list[str] = []
    failures: list[tuple[str, str]] = []
    unsafe_names: list[str] = []
    invalid_entries = 0
    directories_read = 0
    entry_count = folder_count = file_count = 0
    visited: set[str] = set()
    queue: deque[tuple[str, int]] = deque((root, 0) for root in roots)
    depth_truncated = False
    entry_truncated = False
    time_truncated = False
    was_cancelled = False

    pending = deque()
    abort = threading.Event()
    failure_lock = threading.Lock()
    auth_failures = []

    def read_directory(path):
        if abort.is_set():
            return []
        try:
            return client.directory_content(path, with_metadata=True)
        except QBittorrentError as exc:
            if isinstance(exc, QBittorrentAuthError) or exc.status_code in {401, 403}:
                with failure_lock:
                    if not auth_failures:
                        auth_failures.append((path, exc))
                abort.set()
            raise

    def check_failure():
        with failure_lock:
            failure = auth_failures[0] if auth_failures else None
        if failure is not None:
            path, error = failure
            _raise_with_path(error, path)

    pool = ThreadPoolExecutor(max_workers=max_workers) if max_workers > 1 else None
    try:
        while queue or pending:
            check_failure()
            if cancelled():
                was_cancelled = True
                reasons.append("cancelado por el usuario")
                break
            if limits.max_seconds is not None and clock() - started >= limits.max_seconds:
                time_truncated = True
                break
            future = None
            if pool is None:
                path, depth = queue.popleft()
                key = _path_key(path)
                if key in visited:
                    continue
                if limits.max_directories is not None and directories_read >= limits.max_directories:
                    reasons.append(f"límite de {limits.max_directories} carpetas")
                    break
                visited.add(key)
            else:
                # Las reservas cuentan para el límite aunque aún no se hayan leído.
                # Solo hay hasta max_workers respuestas en vuelo, no una tarea por
                # cada carpeta del árbol. Se consumen en orden BFS determinista.
                while queue and _path_key(queue[0][0]) in visited:
                    queue.popleft()
                if not queue and not pending:
                    break
                if limits.max_directories is not None and directories_read >= limits.max_directories:
                    reasons.append(f"límite de {limits.max_directories} carpetas")
                    break
                while queue and len(pending) < max_workers and not abort.is_set() and not cancelled():
                    if limits.max_seconds is not None and clock() - started >= limits.max_seconds:
                        time_truncated = True
                        break
                    if (limits.max_directories is not None
                            and directories_read + len(pending) >= limits.max_directories):
                        break
                    next_path, next_depth = queue.popleft()
                    key = _path_key(next_path)
                    if key in visited:
                        continue
                    visited.add(key)
                    pending.append((next_path, next_depth, pool.submit(read_directory, next_path)))
                check_failure()
                if not pending:
                    continue
                path, depth, future = pending.popleft()

            try:
                raw = read_directory(path) if future is None else future.result()
            except QBittorrentAuthError as exc:
                # Un fallo de autenticación, aunque no traiga status_code, invalida
                # toda la sesión: no tiene sentido seguir leyendo ramas.
                _raise_with_path(exc, path)
            except QBittorrentError as exc:
                if getattr(exc, "status_code", None) in {401, 403}:
                    _raise_with_path(exc, path)
                failed_paths.append(path)
                failures.append((path, str(exc).strip() or exc.__class__.__name__))
                continue
            check_failure()
            windows = _is_windows_path(path)
            kept, invalid, unsafe = _sanitize_entries(raw, windows)
            invalid_entries += invalid
            unsafe_names.extend(unsafe)

            remaining = limits.max_entries - entry_count
            if len(kept) > remaining:
                kept = kept[:max(0, remaining)]
                entry_truncated = True
                reasons.append(f"límite de {limits.max_entries} entradas")

            if invalid or unsafe or entry_truncated:
                partial_paths.append(path)
            entries[path] = tuple(kept)
            directories_read += 1
            entry_count += len(kept)
            for entry in kept:
                if entry.get("type") == "dir":
                    folder_count += 1
                else:
                    file_count += 1
            if on_progress is not None:
                on_progress(path, directories_read, entry_count)

            if entry_truncated:
                break
            if cancelled():
                was_cancelled = True
                reasons.append("cancelado por el usuario")
                break

            for entry in kept:
                if entry.get("type") != "dir":
                    continue
                child = _join_path(path, entry["name"])
                if _path_key(child) in visited:
                    continue
                if depth >= limits.max_depth:
                    depth_truncated = True
                    continue
                queue.append((child, depth + 1))

    finally:
        abort.set()
        if pool is not None:
            # Cancelar descarta las peticiones pendientes, pero las ya iniciadas
            # deben acabar antes de liberar el cliente o cerrar la ventana.
            pool.shutdown(wait=True, cancel_futures=True)
        if auth_failures:
            # Ninguna respuesta paralela puede restaurar una cookie después de
            # invalidar la sesión: se limpia de nuevo tras reunir los hilos.
            clear_session = getattr(client, "clear_session", None)
            if callable(clear_session):
                clear_session()
            check_failure()

    if depth_truncated:
        reasons.append(f"límite de profundidad ({limits.max_depth})")
    if time_truncated and limits.max_seconds is not None:
        reasons.append(f"límite de tiempo ({limits.max_seconds:g} s)")
    if failed_paths:
        reasons.append(f"{len(failed_paths)} carpeta(s) no se pudieron leer")
    if invalid_entries:
        reasons.append(f"{invalid_entries} entrada(s) no válidas omitidas")
    if unsafe_names:
        reasons.append(f"{len(unsafe_names)} entrada(s) omitidas por nombre no seguro")
    unique_reasons = _reason_list(reasons)
    return DirectoryIndex(
        server=server,
        roots=roots,
        entries=entries,
        complete=not unique_reasons and not was_cancelled,
        cancelled=was_cancelled,
        incomplete_reasons=unique_reasons,
        failed_paths=tuple(failed_paths),
        directories_read=directories_read,
        entry_count=entry_count,
        folder_count=folder_count,
        file_count=file_count,
        unsafe_names=tuple(unsafe_names),
        invalid_entries=invalid_entries,
        limits=limits,
        failures=tuple(failures),
        elapsed_seconds=max(0.0, clock() - started),
        partial_paths=tuple(partial_paths),
    )


def merge_indexes(previous: DirectoryIndex, latest: DirectoryIndex) -> DirectoryIndex:
    """Combina un índice nuevo parcial con las rutas anteriores no releídas.

    Las rutas que ``latest`` sí releyó mandan, porque son más recientes. Las que
    solo estaban en ``previous`` (no visitadas por el límite, el tiempo o un
    error de rama) se conservan. El resultado es siempre parcial: la pasada
    nueva no cubrió todo el árbol, así que no puede presentarse como completo.
    """
    if previous.server != latest.server or previous.roots != latest.roots:
        return latest
    entries = dict(previous.entries)
    entries.update(latest.entries)
    preserved = sum(
        1 for path in previous.entries
        if path not in latest.entries
    )
    reasons = list(latest.incomplete_reasons)
    if preserved:
        reasons.append(
            f"{preserved} carpeta(s) conservadas del índice anterior"
        )
    folder_count = file_count = 0
    for values in entries.values():
        for entry in values:
            if entry.get("type") == "dir":
                folder_count += 1
            else:
                file_count += 1
    # Un fallo anterior deja de serlo si esta pasada releyó esa ruta con éxito;
    # los fallos nuevos mandan y se conservan los de ramas no revisitadas.
    failures = dict(previous.failures)
    for path in latest.entries:
        failures.pop(path, None)
    failures.update(dict(latest.failures))
    return DirectoryIndex(
        server=latest.server,
        roots=latest.roots,
        entries=entries,
        complete=False,
        cancelled=latest.cancelled,
        incomplete_reasons=_reason_list(reasons),
        failed_paths=tuple(failures),
        directories_read=len(entries),
        entry_count=sum(len(values) for values in entries.values()),
        folder_count=folder_count,
        file_count=file_count,
        unsafe_names=tuple(dict.fromkeys(
            previous.unsafe_names + latest.unsafe_names
        )),
        invalid_entries=latest.invalid_entries,
        limits=latest.limits,
        failures=tuple(failures.items()),
        elapsed_seconds=latest.elapsed_seconds,
    )


def merge_cached_entries(
    index: DirectoryIndex, cached: Mapping[str, object]
) -> DirectoryIndex:
    """Conserva listados cacheados de raíces que una pasada parcial no leyó.

    Solo se añaden rutas ausentes del índice (las releídas mandan) y siempre se
    mantiene ``complete=False`` con un aviso: son evidencia anterior, no una
    lectura fresca. Se aplican las mismas validaciones de nombre seguro que a
    una respuesta del servidor.
    """
    if index.complete or not cached:
        return index
    entries = dict(index.entries)
    reasons = list(index.incomplete_reasons)
    invalid_entries = index.invalid_entries
    unsafe_names = list(index.unsafe_names)
    preserved = 0
    for path, raw in cached.items():
        if not isinstance(path, str) or path in entries:
            continue
        if not isinstance(raw, (list, tuple)):
            continue
        if not any(_is_within(root, path) for root in index.roots):
            continue
        kept, invalid, unsafe = _sanitize_entries(raw, _is_windows_path(path))
        entries[path] = tuple(kept)
        invalid_entries += invalid
        unsafe_names.extend(unsafe)
        preserved += 1
    if not preserved:
        return index
    reasons.append(f"{preserved} listado(s) conservados del caché anterior")
    folder_count = file_count = 0
    for values in entries.values():
        for entry in values:
            if entry.get("type") == "dir":
                folder_count += 1
            else:
                file_count += 1
    return DirectoryIndex(
        server=index.server,
        roots=index.roots,
        entries=entries,
        complete=False,
        cancelled=index.cancelled,
        incomplete_reasons=_reason_list(reasons),
        failed_paths=index.failed_paths,
        directories_read=len(entries),
        entry_count=sum(len(values) for values in entries.values()),
        folder_count=folder_count,
        file_count=file_count,
        unsafe_names=tuple(unsafe_names),
        invalid_entries=invalid_entries,
        limits=index.limits,
        failures=index.failures,
        elapsed_seconds=index.elapsed_seconds,
    )
