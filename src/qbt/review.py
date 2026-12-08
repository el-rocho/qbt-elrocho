"""Coincidencias de revisión: identidad exacta frente a indicios por título."""

import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Iterator
from difflib import SequenceMatcher
from functools import lru_cache

from .classification import classify

_HASH_KEYS = ("hash", "info_hash_v1", "info_hash_v2", "infohash_v1", "infohash_v2")
_HASH_PATTERN = re.compile(r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})")
_WORD_PATTERN = re.compile(r"[^\W_]+")
_NORMALIZED_CACHE_SIZE = 4096
_SIGNATURE_BUCKETS = 16


@lru_cache(maxsize=_NORMALIZED_CACHE_SIZE)
def _normalized_title(text: str) -> str:
    # Añadir extensión evita que Path.stem recorte un sufijo del nombre remoto.
    title = classify(text + ".torrent").title
    normalized = unicodedata.normalize("NFKD", title.casefold())
    return " ".join(_WORD_PATTERN.findall("".join(
        char for char in normalized if not unicodedata.combining(char)
    )))


def _valid_hash(value: object) -> str | None:
    if isinstance(value, str) and _HASH_PATTERN.fullmatch(value):
        return value.lower()
    return None


def _candidate_hashes(candidate: dict) -> frozenset[str]:
    return frozenset(
        h for key in _HASH_KEYS if (h := _valid_hash(candidate.get(key)))
    )


def _query_hashes(info_hash_v1: str | None,
                  info_hash_v2: str | None) -> frozenset[str]:
    return frozenset(
        h for value in (info_hash_v1, info_hash_v2) if (h := _valid_hash(value))
    )


def _titles_similar(own_title: str, other_title: str) -> bool:
    """Criterio original, con cotas seguras antes del cálculo cuadrático.

    La igualdad no exige longitud mínima (como antes); el parecido difuso sí.
    ``quick_ratio`` es una cota superior de ``ratio`` y la cota por longitudes
    descarta pares que no pueden llegar a 0.9. La orientación se conserva:
    primero el título consultado y después el candidato.
    """
    if own_title == other_title:
        return True
    shorter = min(len(own_title), len(other_title))
    if shorter < 6:
        return False
    total = len(own_title) + len(other_title)
    # ratio <= 2*min/(suma); si ni esa cota alcanza 0.9, no hay que medir.
    if 20 * shorter < 9 * total:
        return False
    matcher = SequenceMatcher(None, own_title, other_title)
    if matcher.quick_ratio() < 0.9:
        return False
    return matcher.ratio() >= 0.9


def _title_profile(title: str) -> tuple[bytes | None, Counter[str]]:
    """Firma barata y conteo exacto por carácter de un título normalizado.

    La firma agrupa caracteres en 16 cubos. La intersección por cubos nunca es
    menor que la intersección real, así que sirve como cota superior segura;
    los conteos exactos evitan falsos positivos antes de SequenceMatcher. Si
    algún cubo supera 255 repeticiones se descarta la firma y queda el conteo.
    """
    counts = Counter(title)
    buckets = [0] * _SIGNATURE_BUCKETS
    for char, count in counts.items():
        buckets[ord(char) % _SIGNATURE_BUCKETS] += count
    signature = bytes(buckets) if max(buckets, default=0) <= 255 else None
    return signature, counts


def _multiset_can_reach(own_title: str, own_signature: bytes | None,
                        own_counts: Counter[str], other_title: str,
                        other_signature: bytes | None,
                        other_counts: Counter[str]) -> bool:
    """Cota superior por multiconjunto: si no llega a 0.9, ratio tampoco.

    ``ratio = 2*M/(a+b)`` y ``M`` nunca supera la intersección de multiconjuntos.
    La firma por cubos es aún más gruesa (y por tanto otra cota superior).
    """
    total = len(own_title) + len(other_title)
    if own_signature is not None and other_signature is not None:
        if 20 * sum(map(min, own_signature, other_signature)) < 9 * total:
            return False
    if len(own_counts) <= len(other_counts):
        matches = sum(
            min(count, other_counts.get(char, 0))
            for char, count in own_counts.items()
        )
    else:
        matches = sum(
            min(count, own_counts.get(char, 0))
            for char, count in other_counts.items()
        )
    return 20 * matches >= 9 * total


class MatchIndex:
    """Índice de candidatos ya preparados para identidad y avisos por título.

    El llamador entrega únicamente el subconjunto que ya filtró (por servidor,
    por origen, etc.); este índice no conoce servidores ni modifica los dicts.
    Normaliza cada título una sola vez al añadirlo y guarda los hashes válidos
    en un índice invertido, de modo que las consultas no vuelven a normalizar
    candidatos.

    ``exclude_source`` descarta un candidato solo cuando su campo ``source``
    coincide; los torrents remotos sin ``source`` nunca se descartan por este
    motivo.
    """

    __slots__ = (
        "_candidates",
        "_normalized",
        "_sources",
        "_signatures",
        "_counts",
        "_by_hash",
        "_by_title",
        "_by_length",
    )

    def __init__(self, candidates: Iterable[dict] = ()):
        self._candidates: list[dict] = []
        self._normalized: list[str] = []
        self._sources: list[object] = []
        self._signatures: list[bytes | None] = []
        self._counts: list[Counter[str]] = []
        self._by_hash: dict[str, list[int]] = {}
        self._by_title: dict[str, list[int]] = {}
        self._by_length: dict[int, list[int]] = {}
        for candidate in candidates:
            self.add(candidate)

    def __len__(self) -> int:
        return len(self._candidates)

    def add(self, candidate: dict) -> None:
        """Añade un candidato al final, conservando el orden de inserción."""
        index = len(self._candidates)
        normalized = _normalized_title(
            candidate.get("name", candidate.get("title", ""))
        )
        signature, counts = _title_profile(normalized)
        self._candidates.append(candidate)
        self._normalized.append(normalized)
        self._sources.append(candidate.get("source"))
        self._signatures.append(signature)
        self._counts.append(counts)
        for identity in _candidate_hashes(candidate):
            self._by_hash.setdefault(identity, []).append(index)
        self._by_title.setdefault(normalized, []).append(index)
        self._by_length.setdefault(len(normalized), []).append(index)

    def _is_excluded(self, index: int, exclude_source: str | None) -> bool:
        return (
            exclude_source is not None
            and self._sources[index] == exclude_source
        )

    def _exact_indices(self, info_hash_v1: str | None,
                       info_hash_v2: str | None,
                       exclude_source: str | None = None) -> set[int]:
        hashes = _query_hashes(info_hash_v1, info_hash_v2)
        if not hashes:
            return set()
        indices: set[int] = set()
        for identity in hashes:
            indices.update(self._by_hash.get(identity, ()))
        if exclude_source is not None:
            indices = {
                index for index in indices
                if not self._is_excluded(index, exclude_source)
            }
        return indices

    def _similar_indices(self, own_title: str, exact_indices: set[int],
                         exclude_source: str | None) -> Iterator[int]:
        """Recorre solo candidatos que pueden alcanzar 0.9.

        La igualdad se resuelve por el índice de títulos (incluye títulos
        cortos, como el criterio original) y el parecido difuso solo recorre
        longitudes compatibles con la cota ``20*min >= 9*(a+b)``. Los índices
        exactos y los excluidos por origen nunca cuentan como parecidos.
        """
        if not own_title:
            return
        seen: set[int] = set()
        for index in self._by_title.get(own_title, ()):
            if (index in exact_indices or index in seen
                    or self._is_excluded(index, exclude_source)):
                continue
            seen.add(index)
            yield index
        own_signature, own_counts = _title_profile(own_title)
        length = len(own_title)
        lower = max(6, (9 * length + 10) // 11)
        upper = (11 * length) // 9
        for other_length in range(lower, upper + 1):
            for index in self._by_length.get(other_length, ()):
                if (index in exact_indices or index in seen
                        or self._is_excluded(index, exclude_source)):
                    continue
                seen.add(index)
                if not _multiset_can_reach(
                    own_title, own_signature, own_counts,
                    self._normalized[index], self._signatures[index],
                    self._counts[index],
                ):
                    continue
                if _titles_similar(own_title, self._normalized[index]):
                    yield index

    def exact(self, info_hash_v1: str | None, info_hash_v2: str | None,
              exclude_source: str | None = None) -> list[dict]:
        """Candidatos con identidad coincidente, en su orden original."""
        indices = self._exact_indices(
            info_hash_v1, info_hash_v2, exclude_source
        )
        return [self._candidates[index] for index in sorted(indices)]

    def warnings(self, info_hash_v1: str | None, info_hash_v2: str | None,
                 title: str, exclude_source: str | None = None
                 ) -> tuple[bool, bool]:
        """``(exacto, parecido)`` con corta-circuito en el primer parecido.

        Ambos booleanos conservan la semántica de ``find_matches``: un
        candidato exacto no cuenta como parecido, pero puede existir otro
        candidato parecido además del exacto.
        """
        exact_indices = self._exact_indices(
            info_hash_v1, info_hash_v2, exclude_source
        )
        own_title = _normalized_title(title)
        for _ in self._similar_indices(own_title, exact_indices, exclude_source):
            return bool(exact_indices), True
        return bool(exact_indices), False


def find_matches(
    info_hash_v1: str | None,
    info_hash_v2: str | None,
    title: str,
    candidates: list[dict],
) -> tuple[list[dict], list[dict]]:
    """No transforma ni elimina candidatos; los títulos nunca prueban identidad."""
    index = MatchIndex(candidates)
    exact_indices = index._exact_indices(info_hash_v1, info_hash_v2)
    exact = [candidate for position, candidate in enumerate(index._candidates)
             if position in exact_indices]
    own_title = _normalized_title(title)
    similar_indices = sorted(
        index._similar_indices(own_title, exact_indices, None)
    )
    similar = [index._candidates[position] for position in similar_indices]
    return exact, similar
