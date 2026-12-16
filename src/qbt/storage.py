"""Cruce de rutas observadas con manifiestos, sin abrir las descargas."""

from collections import defaultdict
from dataclasses import dataclass, replace

from .config import _is_absolute_path
from .destinations import (
    _has_parent_reference, _is_windows_path, _join_path, _path_within, _safe_component, is_moving,
)
from .directory_index import DirectoryIndex, _path_key


def _declared_file(row, item):
    root = row.get("save_path")
    name = item.get("name")
    if not root or not _is_absolute_path(root) or _has_parent_reference(root) or not name:
        return None
    windows = _is_windows_path(root)
    parts = (name.replace("\\", "/") if windows else name).split("/")
    if any(not p or _safe_component(p, windows=windows) != p for p in parts):
        return None
    path = root
    for part in parts:
        path = _join_path(path, part)
    content = row.get("content_path")
    if content:
        if _has_parent_reference(content) or not _is_absolute_path(content):
            return None
        # Los nombres pueden incluir la carpeta superior o ser relativos a ella.
        if not _path_within(content, path):
            if not _path_within(root, content) or _safe_component(row["name"], windows=windows) != row["name"]:
                return None
            if _path_key(content) != _path_key(_join_path(root, row["name"])):
                return None
            if len(row["files"]) == 1 and len(parts) == 1:
                return None
            path = content
            for part in parts:
                path = _join_path(path, part)
    return _path_key(path)


@dataclass(frozen=True)
class StorageScan:
    index: DirectoryIndex
    links: dict[str, tuple[str, ...]]
    unchecked: frozenset[str]
    unobserved: int | None
    remote_at: str | None

    def summary(self):
        shared = sum(len(hashes) > 1 for hashes in self.links.values())
        unmatched = self.index.file_count - len(self.links) - len(self.unchecked)
        remote = (f"{self.unobserved} torrent(s) sin archivos observados"
                  if self.unobserved is not None else "Torrents sin comprobar")
        return (f"{len(self.links)} archivo(s) asociado(s), {shared} compartido(s), "
                f"{unmatched} sin asociación, {len(self.unchecked)} con asociación sin comprobar. "
                f"{remote}.")


def _verified_levels(index):
    partial = set(index.partial_paths)
    for folder, entries in index.entries.items():
        names = set()
        for entry in entries:
            key = _path_key(_join_path(folder, entry["name"]))
            size = entry.get("size")
            if key in names or (size is not None and (type(size) is not int or not 0 <= size < 2**63)):
                partial.add(folder)
                break
            names.add(key)
    if not partial:
        return index
    levels = {p: rows for p, rows in index.entries.items() if p not in partial}
    total = sum(map(len, levels.values()))
    dirs = sum(e["type"] == "dir" for rows in levels.values() for e in rows)
    return replace(index, entries=levels, directories_read=len(levels), entry_count=total,
                   folder_count=dirs, file_count=total - dirs, complete=False,
                   partial_paths=tuple(sorted(partial)),
                   incomplete_reasons=(*index.incomplete_reasons, "listados incompletos o ambiguos"))


def associate(index, torrents, remote_at):
    """Solo una ruta exacta y un tamaño conocido permiten proponer un vínculo."""
    index = _verified_levels(index)
    observed = {}
    for folder, entries in index.entries.items():
        for entry in entries:
            if entry["type"] == "file":
                path = _join_path(folder, entry["name"])
                observed[_path_key(path)] = (path, entry.get("size"))
    linked = defaultdict(set)
    seen = set()
    unknown = torrents is None
    for row in torrents or ():
        if is_moving(row) or not row.get("files"):
            unknown = True
            continue
        for item in row["files"]:
            key = _declared_file(row, item)
            if key is None or item.get("size") is None:
                unknown = True
            elif key in observed:
                path, size = observed[key]
                if size == item["size"]:
                    linked[path].add(row["hash"].lower())
                    seen.add(row["hash"])
    unchecked = frozenset(path for path, size in observed.values()
                          if path not in linked and (unknown or size is None))
    return StorageScan(index, {p: tuple(sorted(ids)) for p, ids in linked.items()}, unchecked,
                       None if torrents is None else len(torrents) - len(seen), remote_at)
