"""Inventario descartable. Ni las filas ni sus fechas demuestran presencia actual."""

from __future__ import annotations

import json
import ntpath
import posixpath
import re
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from .config import _is_absolute_path
from .destinations import _has_parent_reference, _is_windows_path, _join_path, _safe_component
from .directory_index import DirectoryIndex, IndexLimits, _is_within, _path_key
from .status import MAX_REMOTE_TORRENTS, complete_hashes, identities_match


SCHEMA = {
    "remote_torrents": """CREATE TABLE remote_torrents (
        server TEXT NOT NULL, hash TEXT NOT NULL,
        infohash_v1 TEXT, infohash_v2 TEXT,
        name TEXT NOT NULL, state TEXT NOT NULL, progress REAL,
        save_path TEXT NOT NULL, content_path TEXT NOT NULL, files TEXT,
        PRIMARY KEY (server, hash)
    )""",
    "remote_v1": "CREATE INDEX remote_v1 ON remote_torrents (server, infohash_v1)",
    "remote_v2": "CREATE INDEX remote_v2 ON remote_torrents (server, infohash_v2)",
    "physical_entries": """CREATE TABLE physical_entries (
        server TEXT NOT NULL, root TEXT NOT NULL, path TEXT NOT NULL,
        name TEXT NOT NULL, type TEXT NOT NULL, size INTEGER, observed_at TEXT NOT NULL,
        PRIMARY KEY (server, root, path)
    )""",
    "content_links": """CREATE TABLE content_links (
        server TEXT NOT NULL, root TEXT NOT NULL, path TEXT NOT NULL, hash TEXT NOT NULL,
        PRIMARY KEY (server, root, path, hash)
    )""",
    "inventory_sync": """CREATE TABLE inventory_sync (
        server TEXT NOT NULL, root TEXT NOT NULL,
        attempted_at TEXT NOT NULL, succeeded_at TEXT, coverage TEXT NOT NULL,
        failure TEXT NOT NULL, PRIMARY KEY (server, root)
    )""",
}


def _missing_objects(conn):
    objects = dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL"))
    for name, sql in SCHEMA.items():
        if name in objects and objects[name].split() != sql.split():
            raise sqlite3.DatabaseError(f"Esquema de caché incompatible: {name}")
    return SCHEMA.keys() - objects.keys()


def check_schema(conn):
    if _missing_objects(conn):
        raise sqlite3.DatabaseError("Esquema de caché incompleto")


def repair_missing(conn, version):
    """Reparar solo objetos conocidos, sin borrar tablas de otro formato."""
    if not _missing_objects(conn):
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("PRAGMA user_version").fetchone()[0] != version:
            raise sqlite3.DatabaseError("El catálogo cambió de versión")
        missing = _missing_objects(conn)
        for name, statement in SCHEMA.items():
            if name in missing:
                conn.execute(statement)
        # Una fecha huérfana no demuestra que la lista estuviera vacía.
        if "inventory_sync" in missing:
            conn.execute("DELETE FROM remote_torrents")
            conn.execute("DELETE FROM physical_entries")
        if "remote_torrents" in missing:
            conn.execute("DELETE FROM inventory_sync WHERE root = ''")
        if "physical_entries" in missing:
            conn.execute("DELETE FROM inventory_sync WHERE root <> ''")
        if missing & {"inventory_sync", "remote_torrents", "physical_entries"}:
            conn.execute("DELETE FROM content_links")
        check_schema(conn)


@dataclass(frozen=True)
class CachedListing:
    """Una lectura histórica, siempre pendiente de comprobación en vivo."""

    attempted_at: str
    succeeded_at: str | None
    coverage: str
    failure: str
    rows: list[dict]


def _timestamp():
    return datetime.now(timezone.utc).isoformat()


def _remote_stamp(db, server, at):
    # Dentro de BEGIN IMMEDIATE: ni dos ventanas ni un reloj de baja
    # resolución deben reutilizar la versión de una fotografía anterior.
    row = db.execute("SELECT succeeded_at FROM inventory_sync WHERE server=? AND root=''",
                     (server,)).fetchone()
    if row and row[0]:
        previous = datetime.fromisoformat(row[0])
        if datetime.fromisoformat(at) <= previous:
            return (previous + timedelta(microseconds=1)).isoformat()
    return at


class InvalidInventory(ValueError):
    """Diagnóstico sin valores privados, apto para la interfaz."""


def _hash(value, field="hash"):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?", value):
        raise InvalidInventory(f"{field} ausente o inválido")
    return value.lower()


def _family(row, length, *keys):
    values = {_hash(row[k], k) for k in keys if row.get(k) not in (None, "")}
    if not values:
        return None
    value = values.pop()
    if values or len(value) != length:
        raise InvalidInventory(f"{keys[0]} inválido o contradictorio")
    return value


def _remote(row):
    if not isinstance(row, dict):
        raise InvalidInventory("entrada no válida")
    key = _hash(row.get("hash"))
    v1 = _family(row, 40, "infohash_v1", "info_hash_v1", "info_hash")
    v2 = _family(row, 64, "infohash_v2", "info_hash_v2")
    # El identificador de 40 caracteres sin familia podría ser un prefijo v2.
    if len(key) == 64:
        if v2 and key != v2:
            raise InvalidInventory("hash distinto del v2 declarado")
        v2 = key
    # libtorrent 2 puede preferir el prefijo v2 también en híbridos.
    elif (v1 or v2) and key != v1 and not (v2 and key == v2[:40]):
        raise InvalidInventory("hash incompatible con las identidades declaradas")
    fields = [row.get(k, "") for k in ("name", "state", "save_path", "content_path")]
    if not all(isinstance(v, str) for v in fields) or not fields[0].strip():
        raise InvalidInventory("nombre, estado o ruta no válidos")
    for field, path in zip(("save_path", "content_path"), fields[2:]):
        if path and (not _is_absolute_path(path) or _has_parent_reference(path)):
            raise InvalidInventory(f"{field} no es una ruta absoluta segura")
    progress = row.get("progress")
    if progress is not None and (type(progress) not in (int, float) or not 0 <= progress <= 1):
        raise InvalidInventory("progress inválido")
    files = row.get("files")
    if files is not None:
        if not isinstance(files, list):
            raise InvalidInventory("files no es una lista")
        try:
            files = json.dumps([_file_metadata(item) for item in files])
        except ValueError:
            raise InvalidInventory("nombre o tamaño inválido en files") from None
    return key, v1, v2, fields[0], fields[1], progress, fields[2], fields[3], files


def remote_entries(rows):
    """Valida la fotografía completa antes de permitir cualquier baja."""
    if not isinstance(rows, list) or len(rows) > MAX_REMOTE_TORRENTS:
        raise ValueError
    entries = []
    keys = set()
    families = set()
    for number, row in enumerate(rows, 1):
        try:
            entry = _remote(row)
        except InvalidInventory as exc:
            raise InvalidInventory(f"fila {number}: {exc}") from None
        if entry[0] in keys:
            raise InvalidInventory(f"fila {number}: hash duplicado")
        keys.add(entry[0])
        for identity in entry[1:3]:
            if identity:
                if identity in families:
                    raise InvalidInventory(f"fila {number}: identidad completa duplicada")
                families.add(identity)
        entries.append(entry)
    return entries


def _file_metadata(item):
    if not isinstance(item, dict) or not isinstance(item.get("name"), str):
        raise ValueError
    size = item.get("size")
    if size is not None and (type(size) is not int or not 0 <= size < 2**63):
        raise ValueError
    return {k: item[k] for k in ("name", "size") if k in item}


def _physical(root, row, at):
    item = _file_metadata(row)
    name = item["name"]
    if not name or _safe_component(name, windows=_is_windows_path(root)) != name:
        raise ValueError
    if row["type"] not in ("dir", "file"):
        raise ValueError
    return _join_path(root, name), name, row["type"], item.get("size"), at


class Inventory:
    """La raíz vacía identifica la API; las demás, listados de un solo nivel."""

    def __init__(self, catalog):
        self.catalog = catalog

    def _connection(self, server):
        self.catalog._ensure_open()
        if not server or not server.strip():
            raise ValueError("El inventario necesita servidor")
        return self.catalog._conn

    def fail(self, server, reason, root="", *, coverage="failed", at=None):
        db = self._connection(server)
        with self.catalog.batch():
            db.execute("""INSERT INTO inventory_sync VALUES (?, ?, ?, NULL, ?, ?)
                          ON CONFLICT(server, root) DO UPDATE SET
                          attempted_at=excluded.attempted_at, coverage=excluded.coverage,
                          failure=excluded.failure""",
                       (server, root, at or _timestamp(), coverage, reason))

    def publish(self, server, rows):
        db = self._connection(server)
        entries = remote_entries(rows)
        current = {row[0]: row[1:] for row in entries}
        with self.catalog.batch():
            previous = {row[1]: tuple(row[2:]) for row in db.execute(
                "SELECT * FROM remote_torrents WHERE server=?", (server,))}
            added = current.keys() - previous.keys()
            removed = previous.keys() - current.keys()
            changed = {key for key in current.keys() & previous.keys()
                       if current[key] != previous[key]}
            db.executemany("DELETE FROM remote_torrents WHERE server=? AND hash=?",
                           ((server, key) for key in removed | changed))
            # Evitar recorrer todos los enlaces una vez por torrent modificado.
            if removed or changed:
                db.execute("""DELETE FROM content_links WHERE server=? AND hash NOT IN
                              (SELECT hash FROM remote_torrents WHERE server=?)""", (server, server))
            db.executemany("INSERT INTO remote_torrents VALUES (?,?,?,?,?,?,?,?,?,?)",
                           ((server, *row) for row in entries if row[0] in added or row[0] in changed))
            at = _remote_stamp(db, server, _timestamp())
            db.execute("INSERT OR REPLACE INTO inventory_sync VALUES (?,?,?,?,?,?)",
                       (server, "", at, at, "complete", ""))
        return at, len(added), len(changed), len(removed)

    def publish_storage(self, scan, *, cancelled=lambda: False, begin_commit=lambda: True):
        """Cada listado conserva su propia fecha. Publicar la pasada de una vez."""
        index = scan.index
        server = index.server
        db = self._connection(server)
        if index.cancelled or cancelled():
            raise ValueError("Consulta cancelada")
        at = _timestamp()
        entries, links = [], []
        for folder, children in index.entries.items():
            for row in children:
                item = _physical(folder, row, at)
                entries.append((server, folder, *item))
                links.extend((server, folder, item[0], key) for key in scan.links.get(item[0], ()))
        with self.catalog.batch():
            if scan.remote_at is not None:
                version = db.execute("SELECT succeeded_at FROM inventory_sync WHERE server=? AND root=''",
                                     (server,)).fetchone()
                if not version or version[0] != scan.remote_at:
                    raise ValueError("El inventario remoto cambió")
            previous = {r[0] for r in db.execute(
                "SELECT root FROM inventory_sync WHERE server=? AND root<>''", (server,))
                if any(_is_within(root, r[0]) for root in index.roots)}
            # Un [] puede ocultar un error de permisos. Nunca sustituye por sí
            # solo un listado con datos; la interfaz excluye las filas antiguas.
            empty = {p for p, rows in index.entries.items() if not rows and p in previous
                     and db.execute("SELECT 1 FROM physical_entries WHERE server=? AND root=? LIMIT 1",
                                    (server, p)).fetchone()}
            if empty:
                index = replace(index, entries={p: rows for p, rows in index.entries.items() if p not in empty},
                                complete=False, directories_read=index.directories_read - len(empty),
                                incomplete_reasons=(*index.incomplete_reasons,
                                                    f"{len(empty)} vacío(s) sin confirmar"))
            listed = {_path_key(p) for p, rows in index.entries.items() if rows}
            children = {_path_key(row[2]) for row in entries if row[4] == "dir"}
            roots = {_path_key(p) for p in index.roots}
            missing = set()
            for path in previous - index.entries.keys():
                current = _path_key(path)
                dirname = ntpath.dirname if _is_windows_path(path) else posixpath.dirname
                while current not in roots:
                    parent = dirname(current)
                    if parent == current:
                        break
                    if parent in listed:
                        if current not in children:
                            missing.add(path)
                        break
                    current = parent
            failed = set(index.failed_paths)
            stale = (previous | failed | set(index.partial_paths) | set(index.roots)) - index.entries.keys() - missing
            db.executemany("DELETE FROM content_links WHERE server=? AND root=?",
                           ((server, p) for p in previous | index.entries.keys()))
            db.executemany("DELETE FROM physical_entries WHERE server=? AND root=?",
                           ((server, p) for p in missing | index.entries.keys()))
            db.executemany("DELETE FROM inventory_sync WHERE server=? AND root=?",
                           ((server, p) for p in missing))
            db.executemany("INSERT INTO physical_entries VALUES (?,?,?,?,?,?,?)", entries)
            db.executemany("INSERT INTO content_links VALUES (?,?,?,?)", links)
            db.executemany("INSERT OR REPLACE INTO inventory_sync VALUES (?,?,?,?,?,?)",
                           ((server, path, at, at, "level", "") for path in index.entries))
            db.executemany("""INSERT INTO inventory_sync VALUES (?, ?, ?, NULL, ?, ?)
                              ON CONFLICT(server, root) DO UPDATE SET attempted_at=excluded.attempted_at,
                              coverage=excluded.coverage, failure=excluded.failure""",
                           ((server, p, at, "failed" if p in failed else "partial",
                             "Vacío sin confirmar" if p in empty else "Carpeta no comprobada") for p in stale))
            if cancelled() or not begin_commit():
                raise ValueError("Consulta cancelada")
        return replace(scan, index=index)

    def store(self, server, rows, root="", *, at=None):
        db = self._connection(server)
        at = at or _timestamp()
        links = []
        try:
            limit = IndexLimits().max_entries if root else MAX_REMOTE_TORRENTS
            if not isinstance(rows, list) or len(rows) > limit:
                raise ValueError
            if root and (not _is_absolute_path(root) or _has_parent_reference(root)):
                raise ValueError
            data = []
            seen = set()
            families = set()
            for row in rows:
                entry = _physical(root, row, at) if root else _remote(row)
                if entry[0] in seen:
                    raise ValueError
                seen.add(entry[0])
                if root:
                    links.extend((server, root, entry[0], _hash(h)) for h in set(row.get("hashes", ())))
                    data.append((server, root, *entry))
                else:
                    for identity in entry[1:3]:
                        if identity:
                            if identity in families:
                                raise ValueError
                            families.add(identity)
                    data.append((server, *entry))
        except (KeyError, TypeError, ValueError):
            self.fail(server, "Lectura incompleta o ambigua", root, coverage="partial", at=at)
            return False
        with self.catalog.batch():
            if root:
                db.execute("DELETE FROM content_links WHERE server=? AND root=?", (server, root))
                db.execute("DELETE FROM physical_entries WHERE server=? AND root=?", (server, root))
                db.executemany("INSERT INTO physical_entries VALUES (?,?,?,?,?,?,?)", data)
                db.executemany("INSERT INTO content_links VALUES (?,?,?,?)", links)
            else:
                at = _remote_stamp(db, server, at)
                db.execute("DELETE FROM remote_torrents WHERE server=?", (server,))
                db.executemany("INSERT INTO remote_torrents VALUES (?,?,?,?,?,?,?,?,?,?)", data)
                db.execute("""DELETE FROM content_links WHERE server=? AND hash NOT IN
                              (SELECT hash FROM remote_torrents WHERE server=?)""", (server, server))
            db.execute("INSERT OR REPLACE INTO inventory_sync VALUES (?,?,?,?,?,?)",
                       (server, root, at, at, "level" if root else "complete", ""))
        return True

    def last_server(self, candidates):
        """Último éxito solo entre las URL recordadas para este perfil."""
        self.catalog._ensure_open()
        rows = self.catalog._conn.execute(
            "SELECT server FROM inventory_sync WHERE root='' AND succeeded_at IS NOT NULL "
            "ORDER BY succeeded_at DESC, server")
        return next((row[0] for row in rows if row[0] in candidates), None)

    def load(self, server, root=""):
        db = self._connection(server)
        if db.execute("PRAGMA user_version").fetchone()[0] < 7:
            return None  # catálogo v6 abierto en modo de solo lectura
        # Una sola lectura: no mezclar la fecha y las filas de dos ventanas.
        join = ("physical_entries t ON s.server=t.server AND s.root=t.root" if root
                else "remote_torrents t ON s.server=t.server")
        result = db.execute("SELECT s.attempted_at,s.succeeded_at,s.coverage,s.failure,t.* "
                            "FROM inventory_sync s LEFT JOIN " + join +
                            " WHERE s.server=? AND s.root=? ORDER BY t.rowid", (server, root))
        rows = []
        listing = None
        for record in result:
            if listing is None:
                listing = CachedListing(*record[:4], rows)
            if record["server"] is not None:
                item = dict(zip(record.keys()[4:], record[4:]))
                if item.get("files") is not None:
                    item["files"] = json.loads(item["files"])
                rows.append(item)
        return listing

    def storage_index(self, server, roots):
        """Reconstruye únicamente niveles accesibles desde las raíces configuradas."""
        db = self._connection(server)
        levels = {}
        stale = set()
        for path, coverage, name, kind, size in db.execute("""
                SELECT s.root, s.coverage, p.name, p.type, p.size FROM inventory_sync s
                LEFT JOIN physical_entries p ON p.server=s.server AND p.root=s.root
                  AND s.coverage='level'
                WHERE s.server=? AND s.root<>'' ORDER BY p.rowid""", (server,)):
            if coverage != "level":
                stale.add(_path_key(path))
                continue
            entries = levels.setdefault(_path_key(path), [])
            if name is not None:
                entries.append(dict(name=name, type=kind, size=size))
        pending = list(roots)
        failed = []
        visited = set()
        found = {}
        complete = bool(roots)
        folders = files = 0
        for path in pending:
            key = _path_key(path)
            if key in visited:
                continue
            visited.add(key)
            if key in stale or key not in levels:
                if key in stale:
                    failed.append(path)
                complete = False
                continue
            found[path] = tuple(levels[key])
            for entry in found[path]:
                child, _, kind, _, _ = _physical(path, entry, None)
                if kind == "dir":
                    pending.append(child)
                    folders += 1
                else:
                    files += 1
        return DirectoryIndex(server, tuple(roots), found, complete, False, (), tuple(failed),
                              len(found), folders + files, folders, files)

    def linked_hashes(self, server, root, path):
        """Una lista vacía significa asociación desconocida, no ausencia."""
        rows = self._connection(server).execute(
            "SELECT hash FROM content_links WHERE server=? AND root=? AND path=? ORDER BY hash",
            (server, root, path),
        )
        return [row[0] for row in rows]

    def match(self, server, v1, v2):
        hashes = complete_hashes(v1, v2)
        if (v1 and "v1" not in hashes) or (v2 and "v2" not in hashes):
            return None
        rows = self._connection(server).execute(
            """SELECT hash, infohash_v1, infohash_v2 FROM remote_torrents
               WHERE (server=? AND infohash_v1=?) OR (server=? AND infohash_v2=?) LIMIT 2""",
            (server, hashes.get("v1"), server, hashes.get("v2"))).fetchall()
        if len(rows) == 1 and identities_match(v1, v2, rows[0][1], rows[0][2]):
            return rows[0][0]
        return None

    def upsert_remote(self, server, row):
        """Inserta o actualiza una única entrada remota verificada.

        Solo toca la fila de esa identidad: no reemplaza la fotografía ni
        avanza la fecha de la última sincronización. La siguiente
        sincronización completa reconcilia esta fila con la lista real. Una
        lectura incompleta no sustituye a la última válida, así que esta fila
        queda pendiente de confirmar hasta la próxima actualización.
        """
        db = self._connection(server)
        entry = _remote(row)
        with self.catalog.batch():
            db.execute("""INSERT INTO remote_torrents VALUES (?,?,?,?,?,?,?,?,?,?)
                          ON CONFLICT(server, hash) DO UPDATE SET
                          infohash_v1=excluded.infohash_v1, infohash_v2=excluded.infohash_v2,
                          name=excluded.name, state=excluded.state, progress=excluded.progress,
                          save_path=excluded.save_path, content_path=excluded.content_path,
                          files=excluded.files""",
                       (server, *entry))

    def clear(self, server):
        db = self._connection(server)
        with self.catalog.batch():
            for table in ("content_links", "physical_entries", "remote_torrents", "inventory_sync"):
                db.execute(f"DELETE FROM {table} WHERE server=?", (server,))
