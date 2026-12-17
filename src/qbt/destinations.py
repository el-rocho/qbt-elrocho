"""Resolución de destinos a partir de los directorios configurados y del catálogo."""

from __future__ import annotations

import ntpath
import posixpath
import re
import unicodedata
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath

from .classification import classify
from .status import RemoteSnapshot

_LOOSE_YEAR = re.compile(r"(?<!\w)((?:19|20)\d{2})\s*$")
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


def _comparison_key(value: str) -> str:
    """Clave insensible a acentos, mayúsculas y separadores."""
    text = unicodedata.normalize("NFKD", value.casefold())
    return " ".join(re.findall(r"[^\W_]+", "".join(
        char for char in text if not unicodedata.combining(char)
    )))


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
    if not title_base or _comparison_key(title_base) != _comparison_key(candidate_base):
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


def _has_parent_reference(path: str) -> bool:
    """La ruta contiene un componente ``..`` literal (POSIX o Windows)."""
    return any(part == ".." for part in re.split(r"[\\/]+", path))


def _path_within(root: str, path: str) -> bool:
    """``path`` es la raíz o está debajo de ella, sin confundir prefijos.

    Se compara la ruta normalizada y solo dentro del mismo sabor (POSIX o
    Windows). Una ruta hermana como ``/series-otra`` no cuenta como parte de
    ``/series``.
    """
    if not isinstance(root, str) or not isinstance(path, str) or not root or not path:
        return False
    windows = _is_windows_path(root)
    if windows != _is_windows_path(path):
        return False
    if windows:
        normalized_root = ntpath.normpath(root).casefold()
        normalized_path = ntpath.normpath(path).casefold()
        separator = "\\"
    else:
        normalized_root = posixpath.normpath(root)
        normalized_path = posixpath.normpath(path)
        separator = "/"
    if normalized_path == normalized_root:
        return True
    prefix = normalized_root if normalized_root.endswith(separator) else normalized_root + separator
    return normalized_path.startswith(prefix)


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


def is_moving(torrent: dict) -> bool:
    return torrent.get("state") == "moving"


class MovingContent:
    """Evidencia en tránsito de una sola lectura; nunca veta una raíz compartida."""

    def __init__(self, torrents):
        moving = [t for t in torrents or () if isinstance(t, dict) and is_moving(t)]
        self.active = bool(moving)
        self.identities = RemoteSnapshot(moving)
        self.paths = set()
        for torrent in moving:
            self._add(torrent.get("content_path"))
            root = torrent.get("save_path")
            if not isinstance(root, str) or not root:
                continue
            files = torrent.get("files")
            items = files if isinstance(files, (list, tuple)) else ()
            for item in (torrent, *items):
                name = item.get("name") if isinstance(item, dict) else None
                if isinstance(name, str) and name and not _has_parent_reference(name):
                    path = _join_path(root, name)
                    if _path_within(root, path) and not _path_within(path, root):
                        self._add(path)

    @staticmethod
    def _path(value):
        return PureWindowsPath(value) if _is_windows_path(value) else PurePosixPath(value)

    def _add(self, value):
        if isinstance(value, str) and value and not _has_parent_reference(value):
            path = self._path(value)
            if path.is_absolute() and path.name:
                self.paths.add(path)

    def contains(self, value: str) -> bool:
        if not self.paths or not value:
            return False
        path = self._path(value)
        return path in self.paths or any(parent in self.paths for parent in path.parents)

    def filtered(self, cache):
        if not self.paths or not cache:
            return cache
        return _StableEntries(cache, self)


@dataclass
class _StableEntries:
    cache: object
    moving: MovingContent

    def entries_under(self, root):
        for parent, entry in _listed_entries(self.cache, root):
            name = entry.get("name")
            if isinstance(name, str) and not self.moving.contains(_join_path(parent, name)):
                yield parent, entry


def _listed_entries(dir_cache, root: str):
    """Pares ``(carpeta_contenedora, entrada)`` para una raíz.

    El caché de la pestaña es un dict ruta -> nivel inmediato. El índice
    recursivo expone ``entries_under`` y añade los niveles anidados, sin que la
    propuesta tenga que saber cómo se construyó.
    """
    if not dir_cache:
        return
    entries_under = getattr(dir_cache, "entries_under", None)
    if callable(entries_under):
        yield from entries_under(root)
        return
    for entry in dir_cache.get(root, ()) or ():
        yield root, entry


def _title_key(title: str) -> str:
    return _comparison_key(_title_parts(title)[0])


def _candidate_keys(title: str):
    """Prefiltro conservador: el comparador final sigue decidiendo sobre el año."""
    key = _title_key(title)
    yield key
    match = _LOOSE_YEAR.search(title)
    if match:
        base = _comparison_key(title[:match.start()].strip(" -._"))
        if base != key:
            yield base


class StorageTitleIndex:
    """Índice temporal por raíz y obra, en orden de listado y sin mutar el inventario."""

    def __init__(self, cache):
        self._cache = cache
        self._roots = {}
        self._files = {}

    def entries_for(self, root, title):
        if root not in self._roots:
            buckets = {}
            for parent, entry in _listed_entries(self._cache, root):
                name = entry.get("name")
                if not isinstance(name, str) or not name.strip():
                    continue
                if entry.get("type") == "file":
                    if name not in self._files:
                        self._files[name] = classify(name)
                    keys = _candidate_keys(self._files[name].title)
                else:
                    keys = (_title_key(name),)
                for key in keys:
                    buckets.setdefault(key, []).append((parent, entry))
            self._roots[root] = buckets
        return self._roots[root].get(_title_key(title), ())

    def file_metadata(self, name):
        return self._files[name]


def _title_entries(cache, root, title):
    if isinstance(cache, StorageTitleIndex):
        return cache.entries_for(root, title)
    return _listed_entries(cache, root)


def _folder_matches(title: str, directories, dir_cache) -> list[tuple[str, str, str]]:
    """Carpetas ya listadas cuyo nombre coincide con el título.

    Devuelve ``(raíz, carpeta_contenedora, nombre_real)`` sin duplicados. Solo
    se miran los directorios del tipo (o el comodín) para no proponer una raíz
    ajena. Con un índice recursivo, una coincidencia puede estar anidada; el
    consumidor conserva la ruta real completa.
    """
    normalized = normalize_title(title)
    if not normalized or not dir_cache:
        return []
    matches = []
    seen = set()
    for directory in directories:
        for parent, entry in _title_entries(dir_cache, directory.path, title):
            if entry.get("type") != "dir":
                continue
            name = entry.get("name", "")
            if not _titles_match(title, name):
                continue
            key = (directory.path, parent, name)
            if key not in seen:
                seen.add(key)
                matches.append(key)
    return matches


def _file_title_matches(title: str, candidate: str) -> bool:
    """El nombre de un archivo real designa la misma obra que el título.

    El título del archivo se compara tal cual cuando ya es una obra reconocible
    (``Dune (2021)``). Además se acepta un año final suelto solo si el título
    revisado declara ese mismo año entre paréntesis o corchetes: así
    ``Dune.2021.1080p`` ubica ``Dune (2021)`` sin confundirla con
    ``Dune.1984.1080p`` ni con títulos numéricos como ``Blade Runner 2049``.
    """
    if _titles_match(title, candidate):
        return True
    title_base, title_year = _title_parts(title)
    if title_year is None:
        return False
    match = _LOOSE_YEAR.search(candidate)
    if match is None or match.group(1) != title_year:
        return False
    candidate_base = candidate[:match.start()].strip(" -._")
    return bool(candidate_base) and _comparison_key(title_base) == _comparison_key(candidate_base)


def _file_matches(title: str, kind: str, candidate) -> bool:
    """El archivo listado pertenece al tipo y obra revisados.

    Se clasifica el nombre del archivo con las mismas reglas que un torrent.
    Un tipo conocido y distinto descarta la evidencia; un tipo sin determinar
    no compite y se deja decidir por el título.
    """
    if (kind != "Sin determinar" and candidate.kind != "Sin determinar"
            and candidate.kind != kind):
        return False
    return _file_title_matches(title, candidate.title)


def _file_destinations(kind: str, title: str, directories, dir_cache,
                       season: int | None = None) -> list[str]:
    """Carpetas reales que contienen archivos de la obra revisada.

    Solo se usa cuando ninguna carpeta se llama como el título. El destino es
    el contenedor real del archivo —nunca ``contenedor/título``—, de modo que
    el índice recursivo aporta ubicaciones sin inventar un nivel que no existe.
    """
    if not dir_cache:
        return []
    proposed: list[str] = []
    for directory in _kind_directories(kind, directories):
        for parent, entry in _title_entries(dir_cache, directory.path, title):
            if entry.get("type") != "file":
                continue
            name = entry.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            # Una clave hostil del caché no puede proponer una ruta fuera de
            # la raíz configurada.
            if not _path_within(directory.path, parent):
                continue
            candidate = (dir_cache.file_metadata(name) if isinstance(dir_cache, StorageTitleIndex)
                         else classify(name))
            if not _file_matches(title, kind, candidate):
                continue
            if kind == "Serie" and season is not None:
                file_season = candidate.season
                if file_season != season:
                    continue
            destination = parent
            if destination and destination not in proposed:
                proposed.append(destination)
    return proposed


def _usable_prior_records(directories, prior_records, server: str):
    """Una ruta observada no equivale a una elección manual fuera de las raíces."""
    result = []
    for record in prior_records:
        if getattr(record, "server", "") != server:
            continue
        if getattr(record, "confidence", "") == "servidor":
            destination = record.destination
            if (_has_parent_reference(destination)
                    or any(ord(char) < 32 or ord(char) == 127 for char in destination)
                    or not any(
                        getattr(root, "server", "") == server
                        and _path_within(root.path, destination)
                        for root in _kind_directories(record.kind, directories)
                    )):
                continue
        result.append(record)
    return result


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
    for record in _usable_prior_records(directories, prior_records, server):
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
    for root, parent, real_name in _folder_matches(
        title, _kind_directories(kind, directories), dir_cache
    ):
        option = _option_for(options, root, subfolder)
        if option is None:
            continue
        if option:
            name = _safe_component(real_name, windows=_is_windows_path(root))
            if not name:
                continue
            # ``parent`` procede del índice validado; conservar la ruta real
            # permite proponer carpetas anidadas sin inventar un nivel.
            destination = _join_path(parent, name)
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


def _prior_proposal(
    kind: str, title: str, season: int | None, prior_records,
) -> tuple[DestinationProposal, bool] | None:
    """Propuesta del catálogo local y si procede de una corrección manual.

    Una ruta guardada explícitamente por el usuario (``confidence='manual'``)
    elige el destino frente al resto de registros del mismo título. La
    confianza sigue mirando todos los registros compatibles: una ruta manual
    no convierte en inequívoca una evidencia que sigue siendo contradictoria.
    """
    same_title = [record for record in prior_records
                  if record.destination and record.kind == kind
                  and _titles_match(title, record.title)]
    same_season = [record for record in same_title
                   if kind == "Serie" and season is not None
                   and getattr(record, "season", None) == season]
    matching = same_season or same_title
    if not matching:
        return None
    manual = [record for record in matching
              if getattr(record, "confidence", "") == "manual"]
    if same_season or not (kind == "Serie" and season is not None):
        # La corrección manual manda cuando comparte la temporada revisada (o
        # cuando la obra no tiene temporada). Sin coincidencia de temporada se
        # conserva el primer destino del título, como antes: la elección de otra
        # temporada no debe reescribir la ubicación de una temporada nueva.
        chosen = manual or matching
        manual_priority = bool(manual)
    else:
        chosen = matching
        manual_priority = False
    distinct = {record.destination for record in matching}
    confidence = "alta" if len(distinct) == 1 else "baja"
    if any(getattr(record, "confidence", "alta") == "baja" for record in matching):
        confidence = "baja"
    return _proposal(chosen[0].destination, confidence), manual_priority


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

    Orden de evidencia para propuestas nuevas: corrección manual explícita del
    mismo título y tipo, índice o listado de archivos descargados (carpeta real
    o contenedor real de un archivo), destino automático previo del catálogo,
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
    prior_records = _usable_prior_records(directories, prior_records, server)
    options = _root_options(directories, subfolder)

    prior = _prior_proposal(kind, title, season, prior_records)
    if prior is not None and prior[1]:
        # Una corrección manual explícita nunca la sustituye el índice.
        return prior[0]

    # Carpeta ya existente en los listados o, si no hay una carpeta con el
    # título, contenedor real de un archivo de la obra. El índice precede al
    # catálogo automático para las propuestas nuevas.
    matches = _folder_destinations(kind, title, directories, options, subfolder, dir_cache)
    if not matches:
        matches = _file_destinations(kind, title, directories, dir_cache, season)
    if matches:
        return _proposal(matches[0], "alta" if len(matches) == 1 else "baja")

    if prior is not None:
        return prior[0]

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
