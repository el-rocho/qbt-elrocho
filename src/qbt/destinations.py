"""Resolución de destinos a partir de los directorios configurados y del catálogo."""

from __future__ import annotations

import posixpath
import re
import unicodedata
from dataclasses import dataclass
from pathlib import PureWindowsPath

_PREFIX = re.compile(r"^(?:\[[^]]+\])+\s*")
_WHITESPACE = re.compile(r"\s+")
_TRAILING_YEAR = re.compile(
    r"^(?P<base>.+?)[\s._-]*[\(\[]\s*(?P<year>(?:19|20)\d{2})\s*[\)\]]\s*$"
)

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


def _title_parts(title: str) -> tuple[str, str | None]:
    """Título normalizado sin un año final entre paréntesis, y ese año."""
    normalized = normalize_title(title)
    match = _TRAILING_YEAR.match(normalized)
    if match is None:
        return normalized, None
    base = match.group("base").strip(" -._")
    if not base:
        return normalized, None
    return base, match.group("year")


def _titles_match(title: str, candidate: str) -> bool:
    """El título propuesto y un nombre existente designan la misma obra.

    Un año final entre paréntesis o corchetes es metadato y puede faltar en la
    carpeta o en el registro previo (``Oppenheimer (2023)`` y ``Oppenheimer``).
    Si el candidato declara año, debe coincidir con el del título para no unir
    películas distintas. Un año suelto nunca se recorta: ``Blade Runner 2049``
    y ``1917`` forman parte del título.
    """
    title_base, title_year = _title_parts(title)
    candidate_base, candidate_year = _title_parts(candidate)
    if not title_base or title_base != candidate_base:
        return False
    if candidate_year is not None:
        return title_year == candidate_year
    return True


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
            if not _titles_match(title, name):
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


def _folder_destinations(
    kind: str, title: str, directories, options: dict[str, bool | None], subfolder, dir_cache,
) -> list[str]:
    """Destinos válidos de las carpetas listadas que coinciden con el título.

    Se conserva el orden de configuración y de listado. Una raíz con opción
    contradictoria o una carpeta cuyo nombre no puede usarse como componente
    seguro se descarta; si ninguna queda, la propuesta continúa por las raíces.
    """
    proposed: list[str] = []
    for root, real_name in _folder_matches(title, _kind_directories(kind, directories), dir_cache):
        option = _option_for(options, root, subfolder)
        if option is None:
            continue
        if option:
            name = _safe_component(real_name, windows=_is_windows_path(root))
            if not name:
                continue
            destination = _join_path(root, name)
        else:
            destination = root
        if destination and destination not in proposed:
            proposed.append(destination)
    return proposed


def _root_destination(path: str, title: str, options: dict[str, bool | None], subfolder) -> str:
    """Raíz con su política de subcarpeta; '' si no puede proponerse con seguridad."""
    option = _option_for(options, path, subfolder)
    if option is None:
        return ""
    return _with_subfolder(path, title) if option else path


@dataclass(frozen=True)
class DestinationProposal:
    """Destino propuesto y confianza de esa propuesta.

    ``confidence`` califica el destino, no el tipo detectado: ``alta`` cuando
    hay una única evidencia o raíz, ``media`` cuando la evidencia es indirecta
    (respaldo «Sin determinar» o destino previo de otro título) y ``baja``
    cuando hay varias raíces equivalentes, no hay ninguna o el título no
    permite una subcarpeta segura.
    """

    destination: str
    confidence: str


def _proposal(destination: str, confidence: str) -> DestinationProposal:
    """Normaliza la confianza: sin destino nunca se presume confianza."""
    return DestinationProposal("" if not destination else destination,
                               confidence if destination else "baja")


def propose_destination_with_confidence(
    kind: str,
    title: str,
    directories,
    prior_records=(),
    dir_cache=None,
    season: int | None = None,
    server: str = "",
    subfolder: bool | None = None,
) -> DestinationProposal:
    """Propone el destino más probable y la confianza de esa propuesta.

    Orden de evidencia: destino previo del mismo título y tipo (en series,
    primero el de la misma temporada), carpeta ya listada cuyo nombre coincide,
    raíz única del tipo concreto y respaldo «Sin determinar». Con varias raíces
    equivalentes se elige la primera en el orden configurado, pero la confianza
    es ``baja``. Una única raíz del tipo es ``alta``; el respaldo único es
    ``media``. La decisión no depende de que la raíz use subcarpeta: la
    confianza califica igual la raíz sola que la raíz con el título añadido.

    Se mantienen las garantías de ``propose_destination``: aislamiento por
    servidor, títulos sin componente seguro y raíces con opciones
    contradictorias nunca producen una ruta; en esos casos el destino es '' y
    la confianza ``baja``.
    """
    directories = [directory for directory in directories
                   if getattr(directory, "server", "") == server]
    prior_records = [record for record in prior_records
                     if getattr(record, "server", "") == server]
    options = _root_options(directories, subfolder)

    # Recoger todas las rutas equivalentes evita presentar un empate como certeza.
    same_title = [record for record in prior_records
                  if record.destination and record.kind == kind
                  and _titles_match(title, record.title)]
    same_season = [record for record in same_title
                   if kind == "Serie" and season is not None
                   and getattr(record, "season", None) == season]
    matching = same_season or same_title
    if matching:
        distinct = {record.destination for record in matching}
        confidence = "alta" if len(distinct) == 1 else "baja"
        if any(getattr(record, "confidence", "alta") == "baja" for record in matching):
            confidence = "baja"
        return _proposal(matching[0].destination, confidence)

    # 3. Carpeta ya existente en los listados, para cualquier tipo.
    matches = _folder_destinations(kind, title, directories, options, subfolder, dir_cache)
    if matches:
        return _proposal(matches[0], "alta" if len(matches) == 1 else "baja")

    # 4. Raíces del tipo concreto. Si ninguna usa subcarpeta, los destinos
    #    previos de otros títulos siguen contando como raíces (compatibilidad).
    concrete = list(dict.fromkeys(
        directory.path for directory in directories
        if directory.kind == kind and directory.path
    ))
    prior_roots: list[str] = []
    if subfolder is not True and not any(
        _option_for(options, path, subfolder) for path in concrete
    ):
        prior_roots = list(dict.fromkeys(
            record.destination for record in prior_records
            if record.kind == kind and record.destination
            and record.destination not in concrete
        ))
    if concrete:
        candidates = concrete + prior_roots
        destination = _root_destination(candidates[0], title, options, subfolder)
        return _proposal(destination, "alta" if len(candidates) == 1 else "baja")
    if prior_roots:
        return _proposal(_root_destination(prior_roots[0], title, options, subfolder),
                         "media" if len(prior_roots) == 1 else "baja")

    # 5. Respaldo: un directorio «Sin determinar»; si hay varios, el primero.
    fallback = list(dict.fromkeys(
        directory.path for directory in directories
        if directory.kind == "Sin determinar" and directory.path
    ))
    if not fallback:
        return DestinationProposal("", "baja")
    destination = _root_destination(fallback[0], title, options, subfolder)
    return _proposal(destination, "media" if len(fallback) == 1 else "baja")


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
    """Devuelve solo el destino propuesto; '' cuando no puede proponerse uno.

    Envoltorio compatible de :func:`propose_destination_with_confidence`: con
    varias raíces equivalentes elige la primera, igual que la propuesta
    detallada, y mantiene las mismas reglas de seguridad.
    """
    return propose_destination_with_confidence(
        kind, title, directories, prior_records, dir_cache, season, server, subfolder
    ).destination
