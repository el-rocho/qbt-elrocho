"""Lectura completa de identidades y enriquecimiento opcional por manifiestos."""

import json

from .inventory import InvalidInventory, remote_entries
from .qbittorrent import QBittorrentError


# Mantener incluso los filtros de hashes v2 por debajo de 4 KiB.
BATCH_SIZE = 50
MAX_MANIFEST_BYTES = 64_000_000


def _index(rows, stage):
    try:
        return {entry[0]: entry[1:3] for entry in remote_entries(rows)}
    except InvalidInventory as exc:
        raise QBittorrentError(f"Inventario no válido ({stage}), {exc}.") from None
    except (ValueError, KeyError, TypeError):
        raise QBittorrentError(f"Inventario incompleto o fuera de límite ({stage}).") from None


def synchronize(client, cancelled):
    def read(**options):
        if cancelled():
            raise QBittorrentError("Consulta cancelada")
        return client.torrents_info(**options)

    rows = read(include_files=False)
    identities = _index(rows, "listado inicial")
    keys = list(identities)
    manifests = {}
    remaining = MAX_MANIFEST_BYTES
    for start in range(0, len(keys), BATCH_SIZE):
        batch = keys[start:start + BATCH_SIZE]
        filters = {"hashes": batch} if len(keys) > BATCH_SIZE else {}
        details = read(include_files=True, **filters)
        checked = _index(details, f"manifiestos, lote {start // BATCH_SIZE + 1}")
        if checked != {key: identities[key] for key in batch}:
            raise QBittorrentError("Cambió el inventario durante la consulta. Pulse Actualizar.")
        for row, entry in zip(details, remote_entries(details)):
            if row.get("files"):
                remaining -= len(entry[-1])
                if remaining < 0:
                    raise QBittorrentError("Los manifiestos superan el límite conjunto de memoria.")
                files = json.loads(entry[-1])
                if all(item["name"].strip() and item.get("size") is not None for item in files):
                    manifests[entry[0]] = files
        if not filters:
            rows = details
    if len(keys) > BATCH_SIZE:
        rows = read(include_files=False)
        if _index(rows, "comprobación final") != identities:
            raise QBittorrentError("Cambió el inventario durante la consulta. Pulse Actualizar.")
    return [dict(row, files=manifests.get(row["hash"].lower())) for row in rows]
