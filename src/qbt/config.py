"""Configuración de dominio de la aplicación: URL de la WebUI y directorios de descarga.

Separada de las preferencias visuales (QSettings) y del catálogo de metadatos
(SQLite): aquí viven la URL base, la lista de directorios de descarga, la
casilla de subcarpeta de cada directorio y la preferencia ``force_start``,
persistidas en un archivo JSON con escritura atómica. Las rutas son absolutas
del servidor remoto, no del disco local de la aplicación.

Contrato de persistencia (``SCHEMA_VERSION`` = 6):

* Cada directorio guarda su propia casilla booleana ``subfolder``: la
  subcarpeta ya no se decide por el par (servidor, tipo).
* El archivo v6 no incluye la lista antigua ``subfolders``.
* ``force_start`` es una preferencia booleana de envío (``False`` por defecto).
  Es una clave opcional de v6: los archivos v1 a v6 que no la traen se leen con
  ``False`` y, al guardar, se escribe siempre. No cambia el número de versión
  porque un lector anterior de v6 ignora las claves que no conoce; un archivo
  de versión desconocida (v7 o superior) se rechaza sin reescribirlo.
* Se aceptan archivos v1 a v6. Las versiones 1 a 4 se cargan con sus reglas
  históricas: en v1 y v2 cada directorio hereda ``base_url`` como servidor; en
  v3 y v4 se respeta el ``server`` de cada entrada. En todas ellas la casilla
  ``subfolder`` vale ``False`` salvo que el archivo v6 la indique.
* La migración v5 aplica a cada directorio la entrada de subcarpetas cuya
  pareja (servidor, tipo) coincide exactamente. Sin pareja exacta la casilla
  queda desactivada: no hay respaldo por «Sin determinar».

Compatibilidad temporal: ``SubfolderConfig``, ``validate_subfolders``,
``replace_subfolders`` y los métodos ``AppConfig.subfolders``,
``subfolders_for`` y ``subfolder_enabled`` se conservan solo para no romper a
los consumidores antiguos. Se validan, y la lectura de v5 usa esa estructura
para la migración, pero v6 no guarda la lista antigua. El modelo vigente es
``DirectoryConfig.subfolder``.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path, PureWindowsPath

SCHEMA_VERSION = 6

# Tipos de directorio. "Sin determinar" es un tipo más: un directorio donde el
# usuario guarda archivos de cualquier clase. No actúa como respaldo al migrar.
DIRECTORY_KINDS = ("Película", "Serie", "Libro", "Otros", "Sin determinar")

# Versiones antiguas que se cargan al vuelo y, al guardar, pasan a v6.
MIGRATABLE_VERSIONS = (1, 2, 3, 4, 5)


class ConfigError(ValueError):
    """Configuración ilegible, incompatible o con datos inválidos."""


def normalize_server(value: str) -> str:
    """Identidad de servidor normalizada: sin espacios ni barra final.

    La misma cadena se usa como clave en la configuración (``server`` de cada
    directorio) y en el catálogo, de modo que un destino solo se ofrece para el
    servidor al que se asoció. Vacío significa «sin servidor» (sin conexión).
    """
    return (value or "").strip().rstrip("/")


@dataclass(frozen=True)
class DirectoryConfig:
    """Directorio de descarga remoto con su servidor y su casilla de subcarpeta.

    ``subfolder`` indica si los envíos a este directorio se colocan en una
    subcarpeta con el nombre del título. Es independiente para cada directorio.
    """

    path: str
    kind: str
    server: str = ""
    subfolder: bool = False


@dataclass(frozen=True)
class SubfolderConfig:
    """Compatibilidad: preferencia antigua de subcarpeta por servidor y tipo.

    No se persiste en v6 y no influye en ``DirectoryConfig.subfolder``; la
    integración la retirará.
    """

    server: str
    kind: str
    enabled: bool = False


@dataclass(frozen=True)
class AppConfig:
    base_url: str = ""
    directories: tuple[DirectoryConfig, ...] = ()
    connection_mode: str = "offline"
    setup_completed: bool = False
    query_on_startup: bool = True
    # Si es True, cada envío se añade con inicio forzado (salta la cola y los
    # límites de ratio/tiempo de siembra, no los de velocidad); False usa el
    # comportamiento normal de qBittorrent.
    force_start: bool = False
    # Valor por defecto recordado para cada modo conectado; vacío significa
    # usar la sugerencia de fábrica de ese modo.
    local_url: str = ""
    remote_url: str = ""
    # Compatibilidad temporal: lista antigua en memoria. ``load`` la deja vacía,
    # ``save`` no la escribe y ninguna decisión de la aplicación depende de ella.
    subfolders: tuple[SubfolderConfig, ...] = ()

    def subfolders_for(self, server: str) -> tuple[SubfolderConfig, ...]:
        """Compatibilidad: preferencias antiguas del servidor indicado."""
        server = normalize_server(server)
        return tuple(item for item in self.subfolders if item.server == server)

    def subfolder_enabled(self, server: str, kind: str) -> bool:
        """Compatibilidad: True si la lista antigua activa ese par.

        El modelo vigente es ``DirectoryConfig.subfolder``; no use este método
        en código nuevo.
        """
        server = normalize_server(server)
        return any(
            item.server == server and item.kind == kind and item.enabled
            for item in self.subfolders
        )


def _is_absolute_path(value: str) -> bool:
    """Ruta absoluta POSIX o Windows, sin caracteres de control."""
    if not value or any(ord(char) < 32 for char in value):
        return False
    return value.startswith("/") or PureWindowsPath(value).is_absolute()


def _validate_directory(
    path: object, kind: object, server: object = "", subfolder: object = False
) -> DirectoryConfig:
    if not isinstance(path, str):
        raise ConfigError("La ruta del directorio debe ser texto")
    if any(ord(char) < 32 for char in path):
        raise ConfigError("La ruta del directorio no puede contener caracteres de control")
    path = path.strip()
    if not _is_absolute_path(path):
        raise ConfigError(
            "La ruta del directorio debe ser absoluta "
            "(empezar por / o por una unidad de Windows)"
        )
    if kind not in DIRECTORY_KINDS:
        raise ConfigError(
            f"Tipo de directorio no válido: {kind!r}. "
            f"Use uno de {', '.join(DIRECTORY_KINDS)}."
        )
    if not isinstance(server, str):
        raise ConfigError("El servidor del directorio debe ser texto")
    if any(ord(char) < 32 for char in server):
        raise ConfigError("El servidor del directorio no puede contener caracteres de control")
    server = normalize_server(server)
    if type(subfolder) is not bool:
        raise ConfigError("La opción de subcarpeta del directorio debe ser booleana")
    return DirectoryConfig(path, kind, server, subfolder)


def validate_directories(directories) -> tuple[DirectoryConfig, ...]:
    """Valida y normaliza una lista de directorios; lanza ConfigError si es inválida."""
    seen: set[tuple[str, str]] = set()
    result = []
    for directory in directories:
        if not isinstance(directory, DirectoryConfig):
            raise ConfigError("Cada directorio debe ser de tipo DirectoryConfig")
        directory = _validate_directory(
            directory.path, directory.kind, directory.server, directory.subfolder
        )
        key = (directory.server, directory.path)
        if key in seen:
            raise ConfigError(f"Directorio duplicado: {directory.path}")
        seen.add(key)
        result.append(directory)
    return tuple(result)


def _validate_subfolder(entry: object) -> SubfolderConfig:
    if not isinstance(entry, SubfolderConfig):
        raise ConfigError("Cada subcarpeta debe ser de tipo SubfolderConfig")
    if entry.kind not in DIRECTORY_KINDS:
        raise ConfigError(
            f"Tipo de subcarpeta no válido: {entry.kind!r}. "
            f"Use uno de {', '.join(DIRECTORY_KINDS)}."
        )
    if type(entry.enabled) is not bool:
        raise ConfigError("La opción de subcarpeta debe ser booleana")
    if not isinstance(entry.server, str):
        raise ConfigError("El servidor de la subcarpeta debe ser texto")
    if any(ord(char) < 32 for char in entry.server):
        raise ConfigError(
            "El servidor de la subcarpeta no puede contener caracteres de control"
        )
    return SubfolderConfig(normalize_server(entry.server), entry.kind, entry.enabled)


def validate_subfolders(subfolders) -> tuple[SubfolderConfig, ...]:
    """Valida y normaliza las preferencias antiguas; lanza ConfigError."""
    seen: set[tuple[str, str]] = set()
    result = []
    for entry in subfolders:
        entry = _validate_subfolder(entry)
        key = (entry.server, entry.kind)
        if key in seen:
            raise ConfigError(
                f"Preferencia de subcarpeta duplicada: {entry.kind} "
                f"({entry.server or 'sin servidor'})"
            )
        seen.add(key)
        result.append(entry)
    return tuple(result)


def replace_subfolders(config: AppConfig, server: str, subfolders) -> AppConfig:
    """Compatibilidad: sustituye las preferencias antiguas de ``server``.

    No modifica ``DirectoryConfig.subfolder`` ni se persiste en v6; la
    integración la retirará.
    """
    if not isinstance(config, AppConfig):
        raise ConfigError("Se esperaba una configuración de tipo AppConfig")
    server = normalize_server(server)
    kept = tuple(
        item for item in config.subfolders if normalize_server(item.server) != server
    )
    incoming = validate_subfolders(() if subfolders is None else subfolders)
    for item in incoming:
        if item.server != server:
            raise ConfigError(
                f"La preferencia de subcarpeta pertenece a otro servidor: {item.server!r}"
            )
    return _validate(replace(config, subfolders=kept + incoming))


def _validate(config: AppConfig) -> AppConfig:
    """Normaliza y valida una configuración completa; lanza ConfigError si no es válida."""
    if not isinstance(config, AppConfig):
        raise ConfigError("Se esperaba una configuración de tipo AppConfig")
    if not isinstance(config.base_url, str):
        raise ConfigError("La URL base debe ser texto")
    if any(ord(char) < 32 for char in config.base_url):
        raise ConfigError("La URL base no puede contener caracteres de control")
    if config.connection_mode not in ("local", "remote", "offline"):
        raise ConfigError("Modo de conexión no válido")
    if type(config.setup_completed) is not bool or type(config.query_on_startup) is not bool:
        raise ConfigError("Las opciones de inicio deben ser booleanas")
    if type(config.force_start) is not bool:
        raise ConfigError("La opción force_start debe ser booleana")
    for field, label in (("local_url", "local"), ("remote_url", "remoto")):
        value = getattr(config, field)
        if not isinstance(value, str):
            raise ConfigError(f"La URL por defecto del modo {label} debe ser texto")
        if any(ord(char) < 32 for char in value):
            raise ConfigError(
                f"La URL por defecto del modo {label} no puede contener caracteres de control"
            )
    return replace(
        config,
        directories=validate_directories(config.directories),
        subfolders=validate_subfolders(config.subfolders),
    )


def _parse_directories(entries, version: int, base_url: str) -> tuple[DirectoryConfig, ...]:
    """Directorios del JSON con las reglas de servidor y casilla de cada versión.

    v1 y v2 guardaban una única lista para la URL del archivo, así que sus
    directorios heredan ``base_url``. Desde v3 cada entrada lleva su servidor.
    Solo v6 tiene casilla ``subfolder`` explícita; en versiones anteriores el
    valor es ``False`` salvo que la migración de v5 lo active.
    """
    result = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ConfigError("Cada directorio debe ser un objeto JSON")
        subfolder = entry.get("subfolder", False) if version >= 6 else False
        if version >= 6 and type(subfolder) is not bool:
            raise ConfigError("La opción de subcarpeta del directorio debe ser booleana")
        server = entry.get("server", "") if version >= 3 else base_url
        result.append(
            DirectoryConfig(
                entry.get("path", ""),
                entry.get("kind", ""),
                server,
                subfolder,
            )
        )
    return tuple(result)


def _parse_legacy_subfolders(entries) -> tuple[SubfolderConfig, ...]:
    if not isinstance(entries, list):
        raise ConfigError("El campo 'subfolders' debe ser una lista")
    raw = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ConfigError("Cada subcarpeta debe ser un objeto JSON")
        raw.append(
            SubfolderConfig(
                entry.get("server", ""),
                entry.get("kind", ""),
                entry.get("enabled", False),
            )
        )
    return validate_subfolders(raw)


def _migrate_v5(
    directories: tuple[DirectoryConfig, ...],
    subfolders: tuple[SubfolderConfig, ...],
) -> tuple[DirectoryConfig, ...]:
    """Traslada cada par (servidor, tipo) de v5 a la casilla del directorio.

    Solo cuenta la pareja exacta. Sin entrada para ese par la casilla queda
    desactivada; «Sin determinar» no actúa como respaldo de otros tipos.
    """
    exact: dict[tuple[str, str], bool] = {
        (item.server, item.kind): item.enabled for item in subfolders
    }
    return tuple(
        replace(
            directory,
            subfolder=exact.get((directory.server, directory.kind), False),
        )
        for directory in directories
    )


def _check_version(data: dict) -> int:
    version = data.get("version")
    if type(version) is int and version in (*MIGRATABLE_VERSIONS, SCHEMA_VERSION):
        return version
    raise ConfigError(
        f"Versión de configuración desconocida: {version!r} "
        f"(se esperaba {SCHEMA_VERSION}); no se modifica el archivo"
    )


def load(path: str | Path) -> AppConfig:
    """Lee la configuración; si el archivo no existe devuelve la configuración vacía.

    Acepta v1 a v6. Las versiones v1-v4 se cargan con sus propias reglas y v5 se
    migra en memoria al modelo de casilla por directorio; ningún archivo se
    reescribe al leer.
    """
    target = Path(str(path)).expanduser()
    if not target.exists():
        return AppConfig()
    try:
        text = target.read_text(encoding="utf-8")
    except UnicodeError:
        raise ConfigError("La configuración no es texto UTF-8 válido") from None
    except OSError as exc:
        raise ConfigError(f"No se pudo leer la configuración: {exc}") from None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"La configuración no es JSON válido: {exc}") from None
    if not isinstance(data, dict):
        raise ConfigError("La configuración debe ser un objeto JSON")
    version = _check_version(data)
    base_url = data.get("base_url", "")
    local_url = data.get("local_url", "")
    remote_url = data.get("remote_url", "")
    # Clave opcional en todas las versiones: ausente equivale a desactivada.
    force_start = data.get("force_start", False)
    entries = data.get("directories", [])
    if not isinstance(entries, list):
        raise ConfigError("El campo 'directories' debe ser una lista")
    directories = _parse_directories(entries, version, base_url)
    if version == 5:
        # Normalizar antes de migrar: el par (servidor, tipo) se compara ya sin
        # espacios ni barra final, igual que en la lista de subcarpetas.
        directories = validate_directories(directories)
        directories = _migrate_v5(
            directories, _parse_legacy_subfolders(data.get("subfolders", []))
        )
    elif version < 5:
        # v1-v4 no tenían esta lista, pero igual que antes se valida si aparece
        # para no aceptar en silencio un archivo corrupto.
        _parse_legacy_subfolders(data.get("subfolders", []))
    options = (
        {"connection_mode": "remote", "setup_completed": bool(base_url), "query_on_startup": True}
        if version == 1 else
        {"connection_mode": data.get("connection_mode", "offline"),
         "setup_completed": data.get("setup_completed", False),
         "query_on_startup": data.get("query_on_startup", True)}
    )
    return _validate(AppConfig(
        base_url=base_url,
        directories=directories,
        force_start=force_start,
        local_url=local_url,
        remote_url=remote_url,
        **options,
    ))


def save(config: AppConfig, path: str | Path) -> None:
    """Guarda la configuración v6 de forma atómica tras validarla."""
    validated = _validate(config)
    target = Path(str(path)).expanduser()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ConfigError(f"No se pudo crear la carpeta de configuración: {exc}") from None
    payload = {
        "version": SCHEMA_VERSION,
        "base_url": validated.base_url,
        "connection_mode": validated.connection_mode,
        "setup_completed": validated.setup_completed,
        "query_on_startup": validated.query_on_startup,
        "force_start": validated.force_start,
        "local_url": validated.local_url,
        "remote_url": validated.remote_url,
        "directories": [
            {
                "path": directory.path,
                "kind": directory.kind,
                "server": directory.server,
                "subfolder": directory.subfolder,
            }
            for directory in validated.directories
        ],
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    temp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=str(target.parent), prefix=".qbt-config-", delete=False
        ) as handle:
            handle.write(text)
            temp_name = handle.name
        os.replace(temp_name, target)
    except OSError as exc:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
        raise ConfigError(f"No se pudo guardar la configuración: {exc}") from None
