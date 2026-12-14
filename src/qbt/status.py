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
MAX_REMOTE_TORRENTS = 10_000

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
        remote_v1, remote_v2 = torrent_identity(torrent)
        if (v1 and v1 == remote_v1) or (v2 and v2 == remote_v2):
            return True
        generic = _full_hash(torrent.get("hash"), 40)
        if generic is None:
            continue
        if v1 is not None and v1 == generic:
            return True
        if v2 is not None and v2.startswith(generic):
            return True
    return False


def declared_hashes_are_complete(torrent: dict) -> bool:
    """Ningún campo de identidad presente declara un hash truncado.

    qBittorrent puede omitir o dejar vacía una familia que no usa. Un valor
    presente con otra longitud, en cambio, no es una identidad demostrable y
    podría ser el prefijo de la que se busca; se rechaza la fotografía entera.
    """
    for field in ("info_hash_v1", "infohash_v1", "info_hash"):
        value = torrent.get(field)
        if value is None or value == "":
            continue
        if not _full_hash(value, 40):
            return False
    for field in ("info_hash_v2", "infohash_v2"):
        value = torrent.get(field)
        if value is None or value == "":
            continue
        if not _full_hash(value, 64):
            return False
    generic = torrent.get("hash")
    if generic is None or generic == "":
        return True
    # El hash genérico puede ser una v1 completa o una v2 completa; un valor de
    # 40 caracteres también puede ser una v2 truncada, que la comprobación de
    # ambigüedad trata aparte.
    return bool(_full_hash(generic, 40) or _full_hash(generic, 64))


def snapshot_identities_complete(torrents: object) -> bool:
    """Indica si todas las entradas exponen alguna identidad completa.

    Una entrada sin hash utilizable no puede descartarse como el torrent
    buscado; con ella la lista no demuestra ausencia aunque sea completa en
    número de elementos.
    """
    if not isinstance(torrents, list) or len(torrents) > MAX_REMOTE_TORRENTS:
        return False
    return all(torrent_identity(t) != (None, None) and declared_hashes_are_complete(t)
               for t in torrents)


class IdentityIndex:
    """Índice inmutable por familia; los híbridos conservan sus conflictos.

    La unión de las coincidencias de hash solo selecciona candidatos. Después
    se comprueban todas las familias compartidas, igual que identities_match.
    Los ordinales mantienen el orden de entrada y los duplicados legítimos.
    """

    def __init__(self, entries=()) -> None:
        self._entries = []
        self._by_hash: dict[tuple[str, str], list[int]] = {}
        for v1, v2, payload in entries:
            hashes = complete_hashes(v1, v2)
            position = len(self._entries)
            self._entries.append((hashes, payload))
            for key, value in hashes.items():
                self._by_hash.setdefault((key, value), []).append(position)

    def shares_hash(self, v1, v2) -> bool:
        return any(pair in self._by_hash for pair in complete_hashes(v1, v2).items())

    def matching(self, v1, v2) -> list:
        hashes = complete_hashes(v1, v2)
        candidates = set()
        for key, value in hashes.items():
            candidates.update(self._by_hash.get((key, value), ()))
        result = []
        for position in sorted(candidates):
            other, payload = self._entries[position]
            if all(hashes[key] == other[key] for key in hashes.keys() & other.keys()):
                result.append(payload)
        return result


class RemoteSnapshot:
    """Prepara una respuesta sin cambiar las reglas de presencia o ausencia."""

    def __init__(self, torrents) -> None:
        valid = isinstance(torrents, list) and len(torrents) <= MAX_REMOTE_TORRENTS
        entries = torrents if valid else []
        identities = [torrent_identity(torrent) for torrent in entries]
        self._identities = IdentityIndex(
            (v1, v2, torrent) for (v1, v2), torrent in zip(identities, entries)
        )
        self.complete = valid and all(
            pair != (None, None) and declared_hashes_are_complete(torrent)
            for pair, torrent in zip(identities, entries)
        )
        self._generic = {
            value for torrent in entries if isinstance(torrent, dict)
            if (value := _full_hash(torrent.get("hash"), 40)) is not None
        }

    def matching(self, v1, v2) -> list[dict]:
        """Entradas de la fotografía con identidad completa compatible."""
        return self._identities.matching(v1, v2)

    def has_identity(self, v1, v2) -> bool:
        return bool(self._identities.matching(v1, v2))

    def may_be_identity(self, v1, v2) -> bool:
        hashes = complete_hashes(v1, v2)
        # Un híbrido con una familia compartida y otra contradictoria no
        # es coincidencia exacta, pero tampoco permite afirmar ausencia.
        return (self._identities.shares_hash(v1, v2)
                or any(value[:40] in self._generic for value in hashes.values()))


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
