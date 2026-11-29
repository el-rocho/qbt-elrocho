"""Resolución de destinos a partir de los directorios configurados y del catálogo."""

from __future__ import annotations

import posixpath
import re
import unicodedata
from pathlib import PureWindowsPath

_PREFIX = re.compile(r"^(?:\[[^]]+\])+\s*")
_WHITESPACE = re.compile(r"\s+")

# Caracteres que Windows no admite en un nombre de carpeta y que, en una ruta
# POSIX, permitirían salir de la raíz configurada. Un título que los contenga
# no se usa como subcarpeta: se devuelve '' para que decida el usuario.
_INVALID_COMPONENT_CHARS = frozenset('<>:"/\\|?*')
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{number}" for number in range(1, 10)}
    | {f"LPT{number}" for number in range(1, 10)}
)
_MAX_COMPONENT_BYTES = 255


def normalize_title(title: str) -> str:
    """Compara títulos ignorando etiquetas, separadores, mayúsculas y espacios."""
    text = _PREFIX.sub("", title or "")
    text = text.replace(".", " ").replace("_", " ")
    text = _WHITESPACE.sub(" ", text).strip()
    return unicodedata.normalize("NFC", text.casefold())


def _safe_component(name: str, windows: bool = True) -> str:
    """Nombre de una sola carpeta, o '' si podría escapar de la raíz o es inválido.

    Conserva mayúsculas y acentos; solo rechaza lo que no puede formar un
    componente seguro y portable (separadores, ``..``, caracteres de control,
    reservados de Windows, puntos finales o nombres demasiado largos).
    """
    if not isinstance(name, str):
        return ""
    if any(ord(char) < 32 or ord(char) == 127 for char in name):
        return ""
    text = name.strip()
    if not text or text in (".", ".."):
        return ""
    if any(char in (_INVALID_COMPONENT_CHARS if windows else "/\\") for char in text):
        return ""
    if text[-1] in ". ":
        return ""
    if text.split(".")[0].strip().upper() in _WINDOWS_RESERVED:
        return ""
    if len(text.encode("utf-8")) > _MAX_COMPONENT_BYTES:
        return ""
    return text


def _is_windows_path(path: str) -> bool:
    """Ruta con unidad o UNC de Windows (``D:\\...`` o ``\\\\servidor\\...``)."""
    return not path.startswith("/") and bool(PureWindowsPath(path).drive)


def _join_path(root: str, name: str) -> str:
    """Concatena un componente seguro a una raíz POSIX o Windows."""
    if _is_windows_path(root):
        return str(PureWindowsPath(root) / name)
    return posixpath.join(root, name)


def _with_subfolder(root: str, title: str) -> str:
    """Raíz + título seguro; '' si el título no puede usarse como carpeta."""
    name = _safe_component(title, windows=_is_windows_path(root))
    return _join_path(root, name) if name else ""


def _kind_directories(kind: str, directories) -> list:
    """Directorios donde puede vivir el tipo: los suyos y el comodín."""
    return [directory for directory in directories
            if directory.kind == kind or directory.kind == "Sin determinar"]


def _folder_matches(title: str, directories, dir_cache) -> list[tuple[str, str]]:
    """Carpetas ya listadas cuyo nombre coincide con el título.

    Devuelve pares ``(raíz, nombre real)`` sin duplicados. Solo se miran los
    directorios del tipo (o el comodín) para no proponer una raíz ajena.
    """
    normalized = normalize_title(title)
    if not normalized or not dir_cache:
        return []
    matches = []
    seen = set()
    for directory in directories:
        for entry in dir_cache.get(directory.path, ()) or ():
            if entry.get("type") != "dir":
                continue
            name = entry.get("name", "")
            if normalize_title(name) != normalized:
                continue
            key = (directory.path, name)
            if key not in seen:
                seen.add(key)
                matches.append(key)
    return matches


def candidate_destinations(kind: str, directories, prior_records=(), server: str = "") -> list[str]:
    """Destinos candidatos: directorios del tipo, respaldo y destinos previos del tipo.

    Solo se consideran los directorios y registros asociados al servidor
    ``server``; los de otro servidor (o «sin servidor») no se ofrecen.
    """
    result = []
    for directory in directories:
        if getattr(directory, "server", "") != server:
            continue
        if directory.kind == kind and directory.path not in result:
            result.append(directory.path)
    for directory in directories:
        if getattr(directory, "server", "") != server:
            continue
        if directory.kind == "Sin determinar" and directory.path not in result:
            result.append(directory.path)
    for record in prior_records:
        if getattr(record, "server", "") != server:
            continue
        if record.kind == kind and record.destination and record.destination not in result:
            result.append(record.destination)
    return result


def propose_destination(
    kind: str,
    title: str,
    directories,
    prior_records=(),
    dir_cache=None,
    season: int | None = None,
    server: str = "",
    subfolder: bool = False,
) -> str:
    """Propone un destino; devuelve '' cuando debe decidirlo el usuario.

    Orden: reutilizar el destino de un registro previo del mismo título y tipo
    (para series, primero el de la misma temporada), después la carpeta ya
    listada cuyo nombre coincide con el título, después la raíz única del tipo
    concreto y, por último, el respaldo «Sin determinar». Los directorios y
    registros previos se limitan al servidor ``server``.

    Con ``subfolder=False`` (por defecto) se devuelve la raíz: una carpeta
    coincidente indica dónde vive ya el título y un directorio configurado es
    la raíz de descarga. Con ``subfolder=True`` se añade el nombre real de la
    carpeta encontrada, o el título seguro si solo hay una raíz; si el título
    no puede formar una carpeta segura (separadores, ``..``, caracteres
    inválidos) se devuelve ''. Varias raíces o carpetas coincidentes distintas
    también devuelven '' para que elija el usuario. Los destinos previos de
    otros títulos no se mezclan como raíces cuando ``subfolder`` es verdadero.
    La ruta resultante usa el separador POSIX o Windows de la raíz.
    """
    directories = [directory for directory in directories
                   if getattr(directory, "server", "") == server]
    prior_records = [record for record in prior_records
                     if getattr(record, "server", "") == server]
    normalized = normalize_title(title)
    # 1. Serie: reutilizar el destino de la misma serie y temporada.
    if normalized and kind == "Serie" and season is not None:
        for record in prior_records:
            if (record.destination
                    and record.kind == kind
                    and normalize_title(record.title) == normalized
                    and getattr(record, "season", None) == season):
                return record.destination
    # 2. Reutilizar el destino de un registro previo con el mismo título y tipo.
    if normalized:
        for record in prior_records:
            if (record.destination
                    and record.kind == kind
                    and normalize_title(record.title) == normalized):
                return record.destination
    # 3. Carpeta ya existente en los listados, para cualquier tipo.
    matches = _folder_matches(title, _kind_directories(kind, directories), dir_cache)
    proposed = []
    for root, real_name in matches:
        name = _safe_component(real_name, windows=_is_windows_path(root))
        if not name:
            continue
        destination = _join_path(root, name) if subfolder else root
        if destination not in proposed:
            proposed.append(destination)
    if len(proposed) == 1:
        return proposed[0]
    if len(proposed) > 1:
        return ""
    # 4. Raíz única del tipo concreto. Sin subcarpeta, los destinos previos del
    #    mismo tipo también cuentan como raíces (compatibilidad). Con
    #    subcarpeta no se mezclan: son destinos de otros títulos ya completos.
    concrete = [directory.path for directory in directories if directory.kind == kind]
    if not subfolder:
        concrete += [record.destination for record in prior_records
                     if record.kind == kind and record.destination]
    candidates = list(dict.fromkeys(path for path in concrete if path))
    if len(candidates) == 1:
        return _with_subfolder(candidates[0], title) if subfolder else candidates[0]
    if len(candidates) > 1:
        return ""
    # 5. Respaldo: un único directorio «Sin determinar».
    fallback = list(dict.fromkeys(
        directory.path for directory in directories
        if directory.kind == "Sin determinar" and directory.path
    ))
    if len(fallback) != 1:
        return ""
    return _with_subfolder(fallback[0], title) if subfolder else fallback[0]
