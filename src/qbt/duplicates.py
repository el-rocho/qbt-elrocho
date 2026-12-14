"""Detección de posibles duplicados entre revisiones locales, torrents remotos
y archivos ya observados en el índice del servidor.

El módulo compara solo metadatos: identidades completas, nombre y tamaño,
manifiestos declarados por los .torrent y rutas/tamaños del índice. No abre
ninguna ruta de un manifiesto, no descarga contenido y no comprueba integridad
de piezas. Por eso los avisos hablan de coincidencias, no de certezas.

Contrato de :func:`analyze`:

* ``records``: ``LocalRecord`` del mismo servidor.
* ``torrents``: lista de dicts de ``torrents_info(include_files=True)`` o
  ``None`` si la fotografía remota no es fiable.
* ``entries``: lista de ``(ruta absoluta, tamaño o None)`` observada en el
  índice de carpetas, o ``None`` si no se dispone de ella.
* Devuelve ``{record.source: aviso}`` solo para las revisiones con alguna
  coincidencia. Cada aviso indica la procedencia, un ejemplo de ruta y, cuando
  corresponde, qué no se pudo comprobar.

Los índices invertidos evitan comparar todos los pares cuando no hay
coincidencias: sin hashes, nombres ni archivos repetidos el coste es lineal.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING

from .destinations import MovingContent
from .status import (
    complete_hashes,
    identities_match,
    torrent_identity,
)
from .torrent import TorrentError, read_torrent_manifest

if TYPE_CHECKING:
    from .catalog import LocalRecord

__all__ = ["analyze"]

_Manifest = Counter[tuple[str, int]]


@dataclass(frozen=True)
class _LocalView:
    index: int
    record: LocalRecord
    manifest: _Manifest | None
    name: str | None
    size: int | None
    unchecked: str | None


@dataclass(frozen=True)
class _RemoteView:
    index: int
    torrent: dict
    v1: str | None
    v2: str | None
    name: str | None
    size: int | None
    manifest: _Manifest | None
    path: str


@dataclass(frozen=True)
class _Entry:
    index: int
    path: str
    size: int | None


def _components(text: str) -> tuple[str, ...]:
    """Componentes de una ruta, con ambos separadores y sin vacíos."""
    return tuple(
        part for part in text.replace("\\", "/").split("/") if part
    )


def _normalized_path(text: str) -> str:
    return "/".join(_components(text))


def _valid_size(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _identity_pair(v1: object, v2: object) -> tuple[str | None, str | None]:
    hashes = complete_hashes(v1, v2)
    return hashes.get("v1"), hashes.get("v2")


def _same_identity(record: LocalRecord, manifest_identity) -> bool:
    return _identity_pair(record.info_hash_v1, record.info_hash_v2) == _identity_pair(
        manifest_identity.info_hash_v1, manifest_identity.info_hash_v2
    )


def _read_local(index: int, record: LocalRecord) -> _LocalView:
    try:
        manifest = read_torrent_manifest(record.source)
    except TorrentError as exc:
        return _LocalView(
            index, record, None, None, None,
            f"no comprobado el manifiesto local: {exc}",
        )
    if not _same_identity(record, manifest.identity):
        name = Path(record.source).name
        return _LocalView(
            index, record, None, None, None,
            "no comprobado el manifiesto local: la identidad de "
            f"{name} ya no coincide con la del catálogo",
        )
    files = Counter(
        (_normalized_path(path), size) for path, size in manifest.files
    )
    return _LocalView(
        index, record, files, manifest.content_name, manifest.total_size, None
    )


def _remote_path(torrent: dict, name: str | None, index: int) -> str:
    content = torrent.get("content_path")
    if isinstance(content, str) and content.strip():
        return content
    save_path = torrent.get("save_path")
    if isinstance(save_path, str) and save_path.strip() and name:
        separator = "\\" if (
            "\\" in save_path
            or (len(save_path) >= 2 and save_path[1] == ":")
        ) else "/"
        return save_path.rstrip("/\\") + separator + name
    return name or f"torrent remoto #{index + 1}"


def _remote_manifest(torrent: dict, name: str | None) -> _Manifest | None:
    """Manifiesto remoto normalizado, o None si la entrada no es fiable.

    Se exige que todas las entradas de ``files`` sean válidas. Un manifiesto
    incompleto no debe producir avisos de solapamiento parcial engañosos.
    """
    files = torrent.get("files")
    if not isinstance(files, (list, tuple)) or not files:
        return None
    manifest: _Manifest = Counter()
    root = _normalized_path(name) if name else ""
    for item in files:
        if not isinstance(item, dict):
            return None
        raw_name = item.get("name")
        size = _valid_size(item.get("size"))
        if not isinstance(raw_name, str) or not raw_name.strip() or size is None:
            return None
        path = _normalized_path(raw_name)
        if not path:
            return None
        if root and path != root and not path.startswith(root + "/"):
            path = f"{root}/{path}"
        manifest[(path, size)] += 1
    return manifest or None


def _remote_views(torrents) -> tuple[list[_RemoteView], int]:
    views: list[_RemoteView] = []
    missing_manifests = 0
    for torrent in torrents:
        if not isinstance(torrent, dict):
            continue
        index = len(views)
        v1, v2 = torrent_identity(torrent)
        name = torrent.get("name")
        if not isinstance(name, str) or not name.strip():
            name = None
        manifest = _remote_manifest(torrent, name)
        if manifest is None:
            missing_manifests += 1
        size = _valid_size(torrent.get("size"))
        if size is None and manifest:
            size = sum(file_size for _path, file_size in manifest)
        views.append(_RemoteView(
            index=index,
            torrent=torrent,
            v1=v1,
            v2=v2,
            name=name,
            size=size,
            manifest=manifest,
            path=_remote_path(torrent, name, index),
        ))
    return views, missing_manifests


def _identity_index(items):
    """Índices de identidades compatibles sin comparar todos los pares.

    Devuelve ``(completas, por_v1, por_v2, solo_v1, solo_v2)``. Una identidad
    con v1 y v2 solo es compatible con otra completa igual, con una que solo
    declare v1 o con una que solo declare v2; así un grupo grande de v1 iguales
    con v2 distintos no se recorre en cada consulta.
    """
    full: dict[tuple[str, str], list[int]] = defaultdict(list)
    by_v1: dict[str, list[int]] = defaultdict(list)
    by_v2: dict[str, list[int]] = defaultdict(list)
    v1_only: dict[str, list[int]] = defaultdict(list)
    v2_only: dict[str, list[int]] = defaultdict(list)
    for owner, v1, v2 in items:
        if v1 is not None:
            by_v1[v1].append(owner)
        if v2 is not None:
            by_v2[v2].append(owner)
        if v1 is not None and v2 is not None:
            full[(v1, v2)].append(owner)
        elif v1 is not None:
            v1_only[v1].append(owner)
        elif v2 is not None:
            v2_only[v2].append(owner)
    return full, by_v1, by_v2, v1_only, v2_only


def _identity_candidates(v1: str | None, v2: str | None, index):
    full, by_v1, by_v2, v1_only, v2_only = index
    if v1 is not None and v2 is not None:
        for owner in full.get((v1, v2), ()):
            yield owner
        for owner in v1_only.get(v1, ()):
            yield owner
        for owner in v2_only.get(v2, ()):
            yield owner
    elif v1 is not None:
        yield from by_v1.get(v1, ())
    elif v2 is not None:
        yield from by_v2.get(v2, ())


def _local_identity_matches(
    views: list[_LocalView],
) -> dict[int, int]:
    """Primera coincidencia de identidad completa por revisión local."""
    index = _identity_index(
        (view.index, *_identity_pair(view.record.info_hash_v1, view.record.info_hash_v2))
        for view in views
    )
    matches: dict[int, int] = {}
    for view in views:
        v1, v2 = _identity_pair(view.record.info_hash_v1, view.record.info_hash_v2)
        for other_index in _identity_candidates(v1, v2, index):
            if other_index == view.index:
                continue
            other = views[other_index].record
            if identities_match(
                view.record.info_hash_v1, view.record.info_hash_v2,
                other.info_hash_v1, other.info_hash_v2,
            ):
                matches[view.index] = other_index
                break
    return matches


def _remote_identity_matches(
    views: list[_LocalView], remotes: list[_RemoteView]
) -> dict[int, int]:
    index = _identity_index(
        (remote.index, remote.v1, remote.v2) for remote in remotes
    )
    matches: dict[int, int] = {}
    for view in views:
        v1, v2 = _identity_pair(view.record.info_hash_v1, view.record.info_hash_v2)
        for remote_index in _identity_candidates(v1, v2, index):
            remote = remotes[remote_index]
            if identities_match(
                view.record.info_hash_v1, view.record.info_hash_v2,
                remote.v1, remote.v2,
            ):
                matches[view.index] = remote_index
                break
    return matches


def _name_size_buckets(items):
    buckets: dict[tuple[str, int], list[int]] = defaultdict(list)
    for index, name, size in items:
        if name is not None and size is not None:
            buckets[(name, size)].append(index)
    return buckets


def _first_other(bucket: list[int], index: int) -> int | None:
    for other in bucket:
        if other != index:
            return other
    return None


def _file_names(manifest):
    # Un episodio puede estar en paquetes con raíces distintas. La ruta
    # completa se conserva para el índice físico y la igualdad estricta.
    names = Counter()
    for (path, size), count in manifest.items():
        names[path.rsplit('/', 1)[-1], size] += count
    return names


def _manifest_index(manifests) -> dict[tuple[str, int], dict[int, int]]:
    """Índice (nombre, tamaño) -> {propietario: repeticiones}."""
    index: dict[tuple[str, int], dict[int, int]] = {}
    for owner, manifest in manifests:
        for key, count in _file_names(manifest).items():
            index.setdefault(key, {})[owner] = count
    return index


def _best_manifest_match(
    manifest: _Manifest,
    index: dict[tuple[str, int], dict[int, int]],
    owner: int | None,
) -> tuple[int, int] | None:
    """Mejor solapamiento multiconjunto (propietario, archivos en común).

    Recorre solo las claves del manifiesto consultado y los propietarios de esa
    clave. Sin archivos repetidos, cada lista tiene un único propietario y no se
    genera ningún par. ``owner=None`` compara contra otro espacio de índices.
    """
    overlaps: dict[int, int] = defaultdict(int)
    for key, count in _file_names(manifest).items():
        owners = index.get(key)
        if not owners:
            continue
        if owner is not None and len(owners) == 1 and owner in owners:
            continue
        for other, other_count in owners.items():
            if owner is not None and other == owner:
                continue
            overlaps[other] += min(count, other_count)
    if not overlaps:
        return None
    best = min(overlaps, key=lambda other: (-overlaps[other], other))
    return best, overlaps[best]


def _remote_by_manifest(
    view: _LocalView,
    index: dict[tuple[str, int], dict[int, int]],
    remotes: list[_RemoteView],
) -> tuple[_RemoteView, int] | None:
    if not view.manifest:
        return None
    match = _best_manifest_match(view.manifest, index, None)
    if match is None:
        return None
    other_index, overlap = match
    return remotes[other_index], overlap


def _entry_index(entries) -> tuple[dict[tuple[tuple[str, ...], int | None], list[_Entry]], int]:
    """Índice por sufijo de ruta y tamaño, con entradas de tamaño desconocido.

    Cada archivo del índice se registra bajo todos sus sufijos de componentes.
    Así un manifiesto encuentra sus candidatos con una consulta exacta y no
    recorre todos los archivos que comparten nombre base.
    """
    by_suffix: dict[tuple[tuple[str, ...], int | None], list[_Entry]] = defaultdict(list)
    invalid = 0
    for index, item in enumerate(entries):
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            invalid += 1
            continue
        path, size = item
        if not isinstance(path, str) or not path.strip():
            invalid += 1
            continue
        if size is not None and _valid_size(size) is None:
            invalid += 1
            continue
        parts = _components(path)
        if not parts:
            invalid += 1
            continue
        entry = _Entry(index, path, size)
        for length in range(1, len(parts) + 1):
            by_suffix[(parts[-length:], size)].append(entry)
    return by_suffix, invalid


def _physical_match(
    manifest: _Manifest,
    by_suffix: dict[tuple[tuple[str, ...], int | None], list[_Entry]],
) -> tuple[int, int, str | None, int]:
    """Cuenta archivos del manifiesto presentes en el índice.

    Devuelve ``(verificados, tamaño_desconocido, ejemplo, total)``. Primero se
    busca una entrada con el tamaño exacto y, si no la hay, una de tamaño
    desconocido. La comparación es por componentes: nunca se abre la ruta.
    """
    used: set[int] = set()
    verified = unknown = 0
    example: str | None = None
    for (relative, size), count in manifest.items():
        parts = _components(relative)
        if not parts:
            continue
        for _ in range(count):
            exact: _Entry | None = None
            for entry in by_suffix.get((parts, size), ()):
                if entry.index not in used:
                    exact = entry
                    break
            chosen = exact
            if chosen is None:
                for entry in by_suffix.get((parts, None), ()):
                    if entry.index not in used:
                        chosen = entry
                        break
            if chosen is None:
                continue
            used.add(chosen.index)
            if chosen.size is None:
                unknown += 1
            else:
                verified += 1
            if example is None:
                example = chosen.path
    return verified, unknown, example, sum(manifest.values())


def _remote_label(remote: _RemoteView) -> str:
    return remote.name or remote.path


def _local_message(
    view: _LocalView,
    identity: int | None,
    manifest_index: dict[tuple[str, int], dict[int, int]],
    name_size: dict[tuple[str, int], list[int]],
    views: list[_LocalView],
) -> str | None:
    if identity is not None:
        return (
            "misma identidad completa que el registro local "
            f"{views[identity].record.source}"
        )
    manifest = view.manifest
    manifest_match = None
    if manifest:
        manifest_match = _best_manifest_match(manifest, manifest_index, view.index)
    if manifest_match is not None:
        other_index, _overlap = manifest_match
        other = views[other_index]
        if manifest == other.manifest:
            return (
                "manifiesto idéntico al del registro local "
                f"{other.record.source}"
            )
    if view.name is not None and view.size is not None:
        other_index = _first_other(name_size.get((view.name, view.size), []), view.index)
        if other_index is not None:
            return (
                "mismo nombre y tamaño que el registro local "
                f"{views[other_index].record.source}"
            )
    if manifest_match is not None:
        other_index, overlap = manifest_match
        total = sum(manifest.values()) if manifest is not None else 0
        return (
            "manifiesto parcialmente coincidente con el registro local "
            f"{views[other_index].record.source} "
            f"({overlap} de {total} archivos)"
        )
    return None


def _remote_message(
    view: _LocalView,
    identity: int | None,
    remotes: list[_RemoteView],
    manifest_index: dict[tuple[str, int], dict[int, int]],
    name_size: dict[tuple[str, int], list[int]],
) -> str | None:
    if identity is not None:
        remote = remotes[identity]
        return (
            "identidad completa coincidente con un torrent del servidor remoto: "
            f"«{_remote_label(remote)}» ({remote.path})"
        )
    manifest = view.manifest
    manifest_match = _remote_by_manifest(view, manifest_index, remotes)
    if manifest_match is not None:
        remote, _overlap = manifest_match
        if manifest == remote.manifest:
            return (
                "manifiesto idéntico al del torrent remoto "
                f"«{_remote_label(remote)}» ({remote.path})"
            )
    if view.name is not None and view.size is not None:
        remote_index = _first_other(
            name_size.get((view.name, view.size), []), -1
        )
        if remote_index is not None:
            remote = remotes[remote_index]
            return (
                "mismo nombre y tamaño que el torrent remoto "
                f"«{_remote_label(remote)}» ({remote.path})"
            )
    if manifest_match is not None:
        remote, overlap = manifest_match
        total = sum(manifest.values()) if manifest is not None else 0
        return (
            "manifiesto parcialmente coincidente con el torrent remoto "
            f"«{_remote_label(remote)}» ({remote.path}; "
            f"{overlap} de {total} archivos)"
        )
    return None


def _physical_message(
    view: _LocalView,
    by_suffix: dict[tuple[tuple[str, ...], int | None], list[_Entry]],
) -> str | None:
    if not view.manifest:
        return None
    # Para avisar basta el nombre del archivo aunque se haya movido. Solo
    # _save_paths exige además la estructura interna completa del paquete.
    verified, unknown, example, total = _physical_match(_file_names(view.manifest), by_suffix)
    found = verified + unknown
    if found == 0 or example is None:
        return None
    checked = f"tamaño no comprobado en {unknown} archivo(s)" if unknown else ""
    if found == total:
        message = (
            "archivos ya presentes en el índice del servidor "
            f"(ejemplo: {example})"
        )
    else:
        message = (
            "parte de los archivos ya presentes en el índice del servidor "
            f"(ejemplo: {example}; {found} de {total})"
        )
    if checked:
        message += f"; {checked}"
    if verified:
        message += "; coincidencia de nombre y tamaño"
    return message + ". Integridad no comprobada"


def _save_paths(manifest, by_suffix, moving):
    """Raíces comunes de guardado, no la carpeta interna del paquete."""
    common = None
    for (relative, size), count in manifest.items():
        parts = _components(relative)
        candidates = set()
        if count != 1 or not parts or any(part in (".", "..") for part in parts):
            return set()
        for entry in by_suffix.get((parts, size), ()):
            if moving.contains(entry.path):
                continue
            path = (PurePosixPath if entry.path.startswith("/") else PureWindowsPath)(entry.path)
            if path.is_absolute() and len(path.parents) >= len(parts):
                candidates.add(str(path.parents[len(parts) - 1]))
        common = candidates if common is None else common & candidates
        if not common:
            return set()
    return common or set()


def analyze(records, torrents, entries, *, locations=None) -> dict[str, str]:
    """Devuelve un aviso en español por cada revisión con posibles duplicados.

    Ante una lista remota recibida, las comprobaciones incompletas se
    indican incluso sin coincidencias. Sin lista, el llamador debe bloquear
    el envío y señalar que la presencia no está comprobada.
    """
    views = [_read_local(index, record) for index, record in enumerate(records)]
    if not views:
        return {}

    remote_available = isinstance(torrents, (list, tuple))
    remote_note = None
    if not remote_available:
        remote_note = (
            "no comprobado en el servidor remoto: sin listado fiable"
        )
        remotes: list[_RemoteView] = []
    else:
        remotes, missing_manifests = _remote_views(torrents)
        if remotes and missing_manifests:
            if missing_manifests == len(remotes):
                remote_note = (
                    "no comprobado el manifiesto remoto: "
                    "el listado no incluyó archivos"
                )
            else:
                remote_note = (
                    "no comprobado el manifiesto remoto: "
                    f"{missing_manifests} torrent(s) sin archivos"
                )

    moving = MovingContent(torrents if remote_available else ())
    entries_available = isinstance(entries, (list, tuple))
    entries_note = None
    by_suffix: dict[tuple[tuple[str, ...], int | None], list[_Entry]] = {}
    invalid_entries = 0
    if not entries_available:
        entries_note = "no comprobado en el índice de archivos: sin datos"
    else:
        by_suffix, invalid_entries = _entry_index(entries)
        if invalid_entries:
            entries_note = (
                f"no comprobado en el índice de archivos: "
                f"{invalid_entries} entrada(s) no válidas"
            )

    local_identity = _local_identity_matches(views)
    remote_identity = _remote_identity_matches(views, remotes) if remotes else {}

    local_name_size = _name_size_buckets(
        (view.index, view.name, view.size) for view in views
    )
    remote_name_size = _name_size_buckets(
        (remote.index, remote.name, remote.size) for remote in remotes
    )

    local_manifest_index = _manifest_index(
        (view.index, view.manifest) for view in views if view.manifest
    )
    remote_manifest_index = _manifest_index(
        (remote.index, remote.manifest) for remote in remotes if remote.manifest
    )

    result: dict[str, str] = {}
    for view in views:
        parts = []
        local_finding = _local_message(
            view, local_identity.get(view.index), local_manifest_index,
            local_name_size, views,
        )
        if local_finding:
            parts.append(local_finding)
        remote_finding = _remote_message(
            view, remote_identity.get(view.index), remotes,
            remote_manifest_index, remote_name_size,
        )
        if remote_finding:
            parts.append(remote_finding)
        physical_finding = _physical_message(view, by_suffix)
        if physical_finding:
            parts.append(physical_finding)
            if locations is not None and not invalid_entries:
                locations[view.record.source] = _save_paths(view.manifest, by_suffix, moving)
        if not parts:
            if remote_available:
                incomplete = [msg for msg in (view.unchecked, remote_note, entries_note) if msg]
                if incomplete:
                    result[view.record.source] = "; ".join(incomplete)
            continue
        notes = []
        if view.unchecked:
            notes.append(view.unchecked)
        if remote_note:
            notes.append(remote_note)
        if entries_note:
            notes.append(entries_note)
        result[view.record.source] = (
            "Posible duplicado: " + "; ".join(parts + notes) + "."
        )
    return result
