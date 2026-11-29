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


def _directory_subfolder(directory) -> bool:
    """Opción de subcarpeta de una raíz concreta; False si no la declara."""
    return bool(getattr(directory, "subfolder", False))


def _root_options(directories, override) -> dict[str, bool | None]:
    """Opción efectiva por ruta de raíz.

    ``override`` (``True``/``False``) es la integración antigua: una sola
    preferencia para todas las raíces. Con ``None`` manda el atributo
    ``subfolder`` de cada directorio. Una misma ruta declarada con opciones
    contradictorias queda como ``None``: no se elige por ella.
    """
    options: dict[str, bool | None] = {}
    for directory in directories:
        path = getattr(directory, "path", "")
        if not path:
            continue
        value = _directory_subfolder(directory) if override is None else bool(override)
        if path not in options:
            options[path] = value
        elif options[path] != value:
            options[path] = None
    return options


def _option_for(options: dict[str, bool | None], path: str, override) -> bool | None:
    """Opción de una ruta; las rutas previas (catálogo) no la declaran."""
    if override is not None:
        return bool(override)
    return options.get(path, False)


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
    subfolder: bool | None = None,
) -> str:
    """Propone un destino; devuelve '' cuando debe decidirlo el usuario.

    Orden: reutilizar el destino de un registro previo del mismo título y tipo
    (para series, primero el de la misma temporada), después la carpeta ya
    listada cuyo nombre coincide con el título, después la raíz única del tipo
    concreto y, por último, el respaldo «Sin determinar». Los directorios y
    registros previos se limitan al servidor ``server``.

    Con ``subfolder=None`` (por defecto) cada raíz aplica su propia opción: una
    raíz con la subcarpeta activada devuelve ``raíz/nombre`` y una sin ella
    devuelve la raíz. Si una carpeta existente coincide, se usa la opción de la
    raíz donde vive y se respeta el nombre real; varias raíces o varias
    carpetas coincidentes distintas devuelven '' para que elija el usuario. Con
    la subcarpeta activada, un título que no puede formar una carpeta segura
    (separadores, ``..``, caracteres inválidos) también devuelve ''. Los
    destinos previos de otros títulos solo cuentan como raíces cuando ninguna
    raíz concreta tiene la subcarpeta activada (compatibilidad).

    Pasar ``subfolder=True`` o ``False`` explícito mantiene el contrato
    antiguo: esa preferencia única se aplica a todas las raíces. La ruta
    resultante usa el separador POSIX o Windows de la raíz.
    """
    directories = [directory for directory in directories
                   if getattr(directory, "server", "") == server]
    prior_records = [record for record in prior_records
                     if getattr(record, "server", "") == server]
    options = _root_options(directories, subfolder)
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
        option = _option_for(options, root, subfolder)
        if option is None:
            return ""
        if option:
            name = _safe_component(real_name, windows=_is_windows_path(root))
            if not name:
                return ""
            destination = _join_path(root, name)
        else:
            destination = root
        if destination not in proposed:
            proposed.append(destination)
    if len(proposed) == 1:
        return proposed[0]
    if len(proposed) > 1:
        return ""
    # 4. Raíz única del tipo concreto. Los destinos previos del mismo tipo
    #    también cuentan como raíces si ninguna raíz usa subcarpeta
    #    (compatibilidad con el contrato antiguo); en modo subcarpeta son
    #    destinos completos de otros títulos y no se mezclan.
    concrete = [directory for directory in directories if directory.kind == kind]
    use_prior_roots = subfolder is not True and not any(
        _option_for(options, directory.path, subfolder) for directory in concrete
    )
    candidates = list(dict.fromkeys(
        directory.path for directory in concrete if directory.path
    ))
    if use_prior_roots:
        candidates += [record.destination for record in prior_records
                       if record.kind == kind and record.destination
                       and record.destination not in candidates]
    if len(candidates) == 1:
        option = _option_for(options, candidates[0], subfolder)
        if option is None:
            return ""
        return _with_subfolder(candidates[0], title) if option else candidates[0]
    if len(candidates) > 1:
        return ""
    # 5. Respaldo: un único directorio «Sin determinar».
    fallback = list(dict.fromkeys(
        directory.path for directory in directories
        if directory.kind == "Sin determinar" and directory.path
    ))
    if len(fallback) != 1:
        return ""
    option = _option_for(options, fallback[0], subfolder)
    if option is None:
        return ""
    return _with_subfolder(fallback[0], title) if option else fallback[0]
