"""Estado visible de una revisión local a partir del historial y de la consulta.

El estado no se guarda en SQLite: se deriva del historial de envíos del servidor
activo y del último resultado remoto que la aplicación pueda considerar fiable.
Así, borrar o reimportar una revisión no puede convertir en pendiente un torrent
que ya se envió, y una consulta fallida nunca se interpreta como ausencia.
"""

from __future__ import annotations

import re

PENDING = "Pendiente"
SENT_PRESENT = "Enviado · presente"
SENT_ABSENT = "Enviado · ausente"
PRESENT = "Presente en servidor"
UNCHECKED = "Sin comprobar"

# Límite de entradas de una respuesta remota (torrents/info). Una lista mayor no
# se considera una fotografía completa y, por tanto, no puede demostrar ausencia.
MAX_REMOTE_TORRENTS = 2_000

_HEX_V1 = re.compile(r"[0-9a-f]{40}")
_HEX_V2 = re.compile(r"[0-9a-f]{64}")


def _full_hash(value: object, length: int) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.lower()
    pattern = _HEX_V1 if length == 40 else _HEX_V2
    return normalized if pattern.fullmatch(normalized) else None


def complete_hashes(
    info_hash_v1: object, info_hash_v2: object,
) -> dict[str, str]:
    """Identidades completas disponibles, por versión (v1 y v2)."""
    hashes: dict[str, str] = {}
    for key, value, length in (
        ("v1", info_hash_v1, 40),
        ("v2", info_hash_v2, 64),
    ):
        valid = _full_hash(value, length)
        if valid is not None:
            hashes[key] = valid
    return hashes


def identities_match(
    left_v1: object, left_v2: object,
    right_v1: object, right_v2: object,
) -> bool:
    """Dos identidades completas describen el mismo torrent.

    Solo se comparan hashes completos (40 o 64 caracteres hexadecimales). Si
    ambas partes declaran la misma versión, esa versión debe coincidir; también
    se exige que coincida cualquier otra versión declarada por ambas. Un hash
    truncado o ausente no prueba identidad.
    """
    left = complete_hashes(left_v1, left_v2)
    right = complete_hashes(right_v1, right_v2)
    shared = left.keys() & right.keys()
    if not shared:
        return False
    return all(left[key] == right[key] for key in shared)


def torrent_identity(torrent: object) -> tuple[str | None, str | None]:
    """Extrae v1/v2 de una entrada de ``torrents/info`` sin inventar campos.

    qBittorrent usa ``hash`` como identidad genérica: un valor de 64 caracteres
    es siempre un v2 completo, pero uno de 40 puede ser una v1 real o un v2
    truncado. Por eso el ``hash`` de 40 solo se acepta como v1 cuando la
    entrada no declara ninguna identidad v2; si la declara, queda como posible
    prefijo y no se presenta como identidad completa. Los campos explícitos
    ``info_hash_v1`` / ``infohash_v1`` (40) e ``info_hash_v2`` /
    ``infohash_v2`` (64) son la fuente fiable cuando la API los ofrece.
    """
    if not isinstance(torrent, dict):
        return None, None
    v1 = _full_hash(
        torrent.get("info_hash_v1")
        or torrent.get("infohash_v1")
        or torrent.get("info_hash"),
        40,
    )
    v2 = _full_hash(
        torrent.get("info_hash_v2")
        or torrent.get("infohash_v2"),
        64,
    )
    generic = torrent.get("hash")
    if isinstance(generic, str):
        generic_v2 = _full_hash(generic, 64)
        if v2 is None and generic_v2 is not None:
            v2 = generic_v2
        # Sin v2 declarada, un hash genérico de 40 es la v1 del torrent (API
        # antigua o torrent v1). Nunca se amplía un hash truncado a v1.
        generic_v1 = _full_hash(generic, 40)
        if v1 is None and v2 is None and generic_v1 is not None:
            v1 = generic_v1
    return v1, v2


def remote_has_identity(
    info_hash_v1: object, info_hash_v2: object, torrents: object,
) -> bool:
    """Indica si la fotografía remota contiene la identidad completa indicada."""
    if not isinstance(torrents, list) or len(torrents) > MAX_REMOTE_TORRENTS:
        return False
    for torrent in torrents:
        v1, v2 = torrent_identity(torrent)
        if identities_match(info_hash_v1, info_hash_v2, v1, v2):
            return True
    return False


def remote_may_be_identity(
    info_hash_v1: object, info_hash_v2: object, torrents: object,
) -> bool:
    """La foto remota podría ser el torrent aunque no lo demuestre.

    El ``hash`` genérico de qBittorrent puede ser una v1 completa o un v2
    truncado a 40 caracteres. Cuando coincide con la v1 local o con el prefijo
    de su v2, la entrada podría ser la misma, pero el truncamiento no permite
    afirmarlo ni descartarlo. Sirve para no convertir esa duda en una ausencia.
    """
    if not isinstance(torrents, list) or len(torrents) > MAX_REMOTE_TORRENTS:
        return False
    v1 = _full_hash(info_hash_v1, 40)
    v2 = _full_hash(info_hash_v2, 64)
    if v1 is None and v2 is None:
        return False
    for torrent in torrents:
        if not isinstance(torrent, dict):
            continue
        generic = _full_hash(torrent.get("hash"), 40)
        if generic is None:
            continue
        if v1 is not None and v1 == generic:
            return True
        if v2 is not None and v2.startswith(generic):
            return True
    return False


def snapshot_identities_complete(torrents: object) -> bool:
    """Indica si todas las entradas exponen alguna identidad completa.

    Una entrada sin hash utilizable no puede descartarse como el torrent
    buscado; con ella la lista no demuestra ausencia aunque sea completa en
    número de elementos.
    """
    if not isinstance(torrents, list) or len(torrents) > MAX_REMOTE_TORRENTS:
        return False
    return all(torrent_identity(torrent) != (None, None) for torrent in torrents)


def status_for(sent: bool, present: bool | None) -> str:
    """Traduce historial y presencia remota al estado visible.

    ``present`` es ``None`` cuando no hay una consulta fiable: un envío previo
    queda «Sin comprobar» y una revisión sin envío sigue «Pendiente». Nunca se
    usa ``False`` para expresar una consulta fallida.
    """
    if sent:
        if present is None:
            return UNCHECKED
        return SENT_PRESENT if present else SENT_ABSENT
    return PRESENT if present else PENDING
