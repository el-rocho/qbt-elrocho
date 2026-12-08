"""Rendimiento y equivalencia de MatchIndex frente a la búsqueda original.

La referencia de abajo reimplementa el algoritmo previo sin usar ningún
símbolo privado de ``qbt.review``: sirve como oráculo independiente para
comparar particiones, orden y booleanos de aviso.
"""

import re
import unicodedata
import unittest
from copy import deepcopy
from difflib import SequenceMatcher
from unittest import mock

import qbt.review as review
from qbt.classification import classify
from qbt.review import MatchIndex, find_matches

_HASH_KEYS = ("hash", "info_hash_v1", "info_hash_v2", "infohash_v1", "infohash_v2")
_HASH_RE = re.compile(r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})")


def _reference_valid_hash(value):
    if isinstance(value, str) and _HASH_RE.fullmatch(value):
        return value.lower()
    return None


def _reference_normalized(text):
    title = classify(text + ".torrent").title
    normalized = unicodedata.normalize("NFKD", title.casefold())
    return " ".join(re.findall(r"[^\W_]+", "".join(
        char for char in normalized if not unicodedata.combining(char)
    )))


def _reference_find_matches(v1, v2, title, candidates):
    """Copia literal del criterio anterior, sin compartir código con review."""
    hashes = {h for value in (v1, v2) if (h := _reference_valid_hash(value))}
    own_title = _reference_normalized(title)
    exact, similar = [], []
    for candidate in candidates:
        other_hashes = {
            h for key in _HASH_KEYS
            if (h := _reference_valid_hash(candidate.get(key)))
        }
        if hashes & other_hashes:
            exact.append(candidate)
        else:
            other_title = _reference_normalized(
                candidate.get("name", candidate.get("title", ""))
            )
            if own_title and (own_title == other_title or (
                min(len(own_title), len(other_title)) >= 6
                and SequenceMatcher(None, own_title, other_title).ratio() >= 0.9
            )):
                similar.append(candidate)
    return exact, similar


def _corpus():
    long_base = " ".join(f"palabra{index}" for index in range(40))
    long_changed = long_base.replace("palabra7", "palabrax")
    candidates = [
        {"name": "Amélie", "hash": "a" * 40},
        {"name": "AMELIE", "info_hash_v1": "A" * 40},
        {"name": "Ａｍｅｌｉｅ", "infohash_v2": "b" * 64},
        {"name": "Amelie", "hash": "1" * 39 + "0"},
        {"name": "Pokémon", "hash": "c" * 40},
        {"name": "Pokemon", "info_hash_v2": "d" * 64},
        {"name": "Pokémon", "hash": "e" * 40},
        {"name": "進撃の巨人", "hash": "f" * 40},
        {"name": "進撃の巨人", "infohash_v1": "0" * 39 + "1"},
        {"name": "Tierra de Mafiosos", "infohash_v1": "a" * 39 + "2"},
        {"name": "[DEMO]Tierra.de.Mafiosos.S02E05.1080p.WEB-DL", "hash": "b" * 39 + "3"},
        {"name": "Tierra de Mafiosos S02E05", "hash": "c" * 39 + "4"},
        {"name": "", "hash": "d" * 39 + "5"},
        {"name": "", "info_hash_v2": "e" * 39 + "6"},
        {"name": "!!!", "hash": "f" * 39 + "7"},
        {"name": "a_b-c", "hash": "0" * 39 + "8"},
        {"name": "A.B.C", "hash": "1" * 39 + "9"},
        {"name": "It", "hash": "2" * 39 + "a"},
        {"name": "it", "hash": "3" * 39 + "b"},
        {"name": "Hit", "hash": "4" * 39 + "c"},
        {"name": "Alfa Bravo Charlie Delta Echo", "hash": "5" * 39 + "d"},
        {"name": "Alfa Bravo Charlie Delta Echo Uno", "hash": "6" * 39 + "e"},
        {"name": "abcdefghij", "hash": "7" * 39 + "f"},
        {"name": "abcdefghix", "hash": "8" * 39 + "0"},
        {"name": long_base, "hash": "9" * 39 + "1"},
        {"name": long_changed, "hash": "a" * 39 + "2"},
        {"title": "Título solo en title", "hash": "b" * 39 + "3"},
        {"name": "Híbrido", "hash": "a" * 40, "info_hash_v2": "b" * 64},
        {"name": "Hash truncado", "hash": "c" * 39},
        {"name": "Hash inválido", "hash": "abc"},
        {"name": "Hash largo inválido", "hash": "d" * 65},
        {"name": "Hash lista", "hash": ["a" * 40]},
        {"name": "Hash nulo", "hash": None},
        {"name": "Dos claves", "hash": "e" * 40, "infohash_v1": "f" * 64},
    ]
    queries = [
        ("a" * 40, None, "Amélie"),
        ("A" * 40, None, "AMELIE"),
        (None, "b" * 64, "Ａｍｅｌｉｅ"),
        ("a" * 40, "b" * 64, "Pokemon"),
        (None, None, ""),
        (None, None, "!!!"),
        (None, None, "!"),
        (None, None, "It"),
        (None, None, "it"),
        (None, None, "Hit"),
        (None, None, "Tierra de Mafiosos"),
        ("abc", None, "Pokémon"),
        ("a" * 39, None, "Pokémon"),
        ("a" * 64, None, "Pokémon"),
        ("z" * 40, None, "Alfa Bravo Charlie Delta Echo"),
        (None, None, "abcdefghij"),
        (None, None, "Alfa Bravo Charlie Delta Echo Uno"),
        (None, None, long_base),
        (None, None, long_changed),
        (None, None, "進撃の巨人"),
    ]
    return candidates, queries


class MatchIndexTests(unittest.TestCase):
    def test_exact_matches_reference_across_unicode_hashes_and_edge_titles(self):
        candidates, queries = _corpus()
        index = MatchIndex(candidates)
        for v1, v2, title in queries:
            with self.subTest(title=title, v1=v1, v2=v2):
                expected_exact, expected_similar = _reference_find_matches(
                    v1, v2, title, candidates
                )
                self.assertEqual(find_matches(v1, v2, title, candidates),
                                 (expected_exact, expected_similar))
                self.assertEqual(index.exact(v1, v2), expected_exact)
                self.assertEqual(
                    index.warnings(v1, v2, title),
                    (bool(expected_exact), bool(expected_similar)),
                )

    def test_exact_preserves_original_order_and_duplicates(self):
        first = {"name": "Uno", "hash": "a" * 40}
        second = {"name": "Dos", "hash": "a" * 40}
        third = {"name": "Tres", "hash": "b" * 40}
        fourth = {"name": "Cuatro", "hash": "a" * 40}
        index = MatchIndex([first, second, third, fourth, first])
        exact = index.exact("A" * 40, None)
        self.assertEqual(exact, [first, second, fourth, first])
        self.assertIs(exact[0], first)
        self.assertEqual(index.warnings("A" * 40, None, "Otro"), (True, False))

    def test_hybrid_and_duplicate_hashes_do_not_duplicate_candidates(self):
        hybrid = {"name": "Híbrido", "hash": "a" * 40, "info_hash_v2": "b" * 64}
        repeated = {"name": "Repetido", "infohash_v1": "a" * 40,
                    "infohash_v2": "a" * 40}
        index = MatchIndex([hybrid, repeated])
        self.assertEqual(index.exact("a" * 40, "b" * 64), [hybrid, repeated])
        self.assertEqual(index.exact("a" * 40, None), [hybrid, repeated])
        self.assertEqual(index.exact(None, "b" * 64), [hybrid])

    def test_exclude_source_only_skips_candidates_with_that_source(self):
        local_x = {"name": "Tierra de Mafiosos", "hash": "a" * 40, "source": "/x"}
        local_y = {"name": "Tierra de Mafiosos", "hash": "a" * 40, "source": "/y"}
        remote = {"name": "Tierra de Mafiosos", "hash": "a" * 40}
        remote_none = {"name": "Tierra de Mafiosos", "hash": "a" * 40,
                       "source": None}
        candidates = [local_x, local_y, remote, remote_none]
        index = MatchIndex(candidates)
        self.assertEqual(index.exact("a" * 40, None, exclude_source="/x"),
                         [local_y, remote, remote_none])
        self.assertEqual(index.exact("a" * 40, None, exclude_source="/z"),
                         candidates)
        self.assertEqual(index.exact("a" * 40, None), candidates)

        expected_exact, expected_similar = _reference_find_matches(
            "a" * 40, None, "Tierra de Mafiosos",
            [candidate for candidate in candidates
             if candidate.get("source") != "/x"],
        )
        self.assertEqual(index.exact("a" * 40, None, exclude_source="/x"),
                         expected_exact)
        self.assertEqual(
            index.warnings("a" * 40, None, "Tierra de Mafiosos",
                           exclude_source="/x"),
            (bool(expected_exact), bool(expected_similar)),
        )

    def test_exclude_source_does_not_hide_remote_candidates_without_source(self):
        similar_local = {"name": "Tierra de Mafiosos", "hash": "c" * 40,
                         "source": "/x"}
        similar_remote = {"name": "Tierra de Mafiosos", "hash": "d" * 40}
        unrelated_remote = {"name": "Otra Cosa Distinta", "hash": "e" * 40}
        index = MatchIndex([similar_local, similar_remote])
        self.assertEqual(
            index.warnings("b" * 40, None, "Tierra de Mafiosos",
                           exclude_source="/x"),
            (False, True),
        )
        self.assertEqual(
            index.warnings("b" * 40, None, "Tierra de Mafiosos",
                           exclude_source=None),
            (False, True),
        )
        only_excluded = MatchIndex([similar_local, unrelated_remote])
        self.assertEqual(
            only_excluded.warnings("b" * 40, None, "Tierra de Mafiosos",
                                   exclude_source="/x"),
            (False, False),
        )
        self.assertEqual(
            only_excluded.warnings("b" * 40, None, "Tierra de Mafiosos"),
            (False, True),
        )

    def test_add_extends_in_order_and_matches_a_fresh_index(self):
        first = {"name": "Alfa Bravo Charlie", "hash": "a" * 40, "source": "/1"}
        second = {"name": "Delta Echo Foxtrot", "hash": "b" * 40, "source": "/2"}
        third = {"name": "Alfa Bravo Charlie Delta", "hash": "c" * 40,
                 "source": "/3"}
        index = MatchIndex([first, second])
        index.add(third)
        fresh = MatchIndex([first, second, third])
        self.assertEqual(len(index), 3)
        for v1, v2, title, exclude in (
            ("a" * 40, None, "Alfa Bravo Charlie", None),
            (None, None, "Alfa Bravo Charlie", "/1"),
            ("z" * 40, None, "Delta Echo Foxtrot", None),
            ("a" * 40, "c" * 40, "Alfa Bravo Charlie Delta", None),
        ):
            with self.subTest(title=title, exclude=exclude):
                self.assertEqual(index.exact(v1, v2, exclude_source=exclude),
                                 fresh.exact(v1, v2, exclude_source=exclude))
                self.assertEqual(
                    index.warnings(v1, v2, title, exclude_source=exclude),
                    fresh.warnings(v1, v2, title, exclude_source=exclude),
                )

    def test_construction_does_not_mutate_candidates_or_share_state(self):
        candidates = [
            {"name": "Alfa Bravo Charlie", "hash": "a" * 40, "source": "/1"},
            {"name": "Delta Echo Foxtrot", "hash": "b" * 40},
        ]
        before = deepcopy(candidates)
        first = MatchIndex(candidates)
        second = MatchIndex(candidates)
        second.add({"name": "Alfa Bravo Charlie Delta", "hash": "c" * 40})
        self.assertEqual(candidates, before)
        self.assertEqual(len(first), 2)
        self.assertEqual(len(second), 3)
        candidates.append({"name": "Gamma", "hash": "d" * 40})
        self.assertEqual(len(first), 2)
        self.assertEqual(len(second), 3)
        self.assertNotIn(candidates[-1], first.exact("d" * 40, None))

    def test_construction_normalizes_once_and_queries_do_not_renormalize(self):
        candidates = [
            {"name": f"Zeta Única {index:04d} Serie", "hash": f"{index + 1:040x}"}
            for index in range(120)
        ]
        with mock.patch("qbt.review.classify", wraps=classify) as spy:
            index = MatchIndex(candidates)
            self.assertEqual(spy.call_count, 120)
            for candidate in candidates[:20]:
                index.exact(candidate["hash"], None)
            self.assertEqual(spy.call_count, 120)
            self.assertEqual(
                index.warnings("f" * 40, None, "Zeta Única 0001 Serie"),
                (False, True),
            )
            self.assertEqual(
                index.warnings("f" * 40, None, "Zeta Única 0001 Serie"),
                (False, True),
            )
            self.assertEqual(spy.call_count, 120)
            index.warnings("f" * 40, None, "Título Externo De Consulta")
            self.assertEqual(spy.call_count, 121)
            index.warnings("f" * 40, None, "Título Externo De Consulta")
            self.assertEqual(spy.call_count, 121)

    def test_add_normalizes_only_the_new_candidate(self):
        candidates = [
            {"name": f"Omega Única {index:04d}", "hash": f"{index + 1:040x}"}
            for index in range(40)
        ]
        with mock.patch("qbt.review.classify", wraps=classify) as spy:
            index = MatchIndex(candidates)
            self.assertEqual(spy.call_count, 40)
            index.add({"name": "Omega Única Nueva", "hash": "f" * 40})
            self.assertEqual(spy.call_count, 41)
            index.add({"name": "Omega Única Nueva", "hash": "e" * 40})
            self.assertEqual(spy.call_count, 41)

    def test_similarity_threshold_and_orientation_match_reference(self):
        above = {"name": "abcdefghij", "hash": "b" * 40}
        boundary = {"name": "abcdefghix", "hash": "c" * 40}
        below = {"name": "abcdefghxy", "hash": "d" * 40}
        candidates = [above, boundary, below]
        self.assertEqual(
            SequenceMatcher(None, "abcdefghij", "abcdefghix").ratio(), 0.9
        )
        index = MatchIndex(candidates)
        expected_exact, expected_similar = _reference_find_matches(
            "a" * 40, None, "abcdefghij", candidates
        )
        self.assertEqual(index.exact("a" * 40, None), expected_exact)
        self.assertEqual(
            index.warnings("a" * 40, None, "abcdefghij"),
            (bool(expected_exact), bool(expected_similar)),
        )
        self.assertEqual(index.warnings("a" * 40, None, "abcdefghij"), (False, True))
        # La orientación importa: se compara (consulta, candidato) como antes.
        for query in ("abcdefghxi", "xabcdefghi", " ABCDEFGHIJ "):
            with self.subTest(query=query):
                expected = _reference_find_matches(
                    "a" * 40, None, query, candidates
                )
                self.assertEqual(find_matches("a" * 40, None, query, candidates),
                                 expected)

    def test_empty_and_short_titles_keep_equality_but_not_fuzzy_matching(self):
        candidates = [
            {"name": "It", "hash": "b" * 40},
            {"name": "Hit", "hash": "c" * 40},
            {"name": "", "hash": "d" * 40},
            {"name": "!!!", "hash": "e" * 40},
        ]
        index = MatchIndex(candidates)
        cases = [
            (None, None, "it"),
            (None, None, "It"),
            (None, None, "Hit"),
            (None, None, ""),
            (None, None, "!"),
        ]
        for v1, v2, title in cases:
            with self.subTest(title=title):
                expected_exact, expected_similar = _reference_find_matches(
                    v1, v2, title, candidates
                )
                self.assertEqual(index.exact(v1, v2), expected_exact)
                self.assertEqual(
                    index.warnings(v1, v2, title),
                    (bool(expected_exact), bool(expected_similar)),
                )
                self.assertEqual(find_matches(v1, v2, title, candidates),
                                 (expected_exact, expected_similar))

    def test_warnings_reports_exact_and_similar_together(self):
        exact = {"name": "Otra Cosa", "hash": "a" * 40}
        similar = {"name": "Tierra de Mafiosos", "hash": "b" * 40}
        index = MatchIndex([exact, similar])
        self.assertEqual(
            index.warnings("a" * 40, None, "Tierra de Mafiosos"), (True, True)
        )
        self.assertEqual(index.warnings("a" * 40, None, "Intruso"), (True, False))
        self.assertEqual(
            index.warnings("z" * 40, None, "Tierra de Mafiosos"), (False, True)
        )

    def test_index_does_not_filter_by_server(self):
        local_a = {"name": "Alfa Bravo Charlie", "hash": "a" * 40,
                   "source": "/r/1", "server": "http://a"}
        local_b = {"name": "Alfa Bravo Charlie", "hash": "a" * 40,
                   "source": "/r/2", "server": "http://b"}
        index = MatchIndex([local_a, local_b])
        self.assertEqual(index.exact("a" * 40, None), [local_a, local_b])
        self.assertEqual(
            index.warnings("a" * 40, None, "Alfa Bravo Charlie"), (True, False)
        )

    def test_long_repeated_titles_keep_equivalence_when_signature_saturates(self):
        base = "a" * 300
        near = "a" * 299 + "b"
        far = "a" * 200 + "c" * 100
        candidates = [
            {"name": base, "hash": "b" * 40},
            {"name": near, "hash": "c" * 40},
            {"name": far, "hash": "d" * 40},
        ]
        index = MatchIndex(candidates)
        for title in (base, near, base[:-1] + "z"):
            with self.subTest(title=title[:20]):
                expected_exact, expected_similar = _reference_find_matches(
                    "a" * 40, None, title, candidates
                )
                self.assertEqual(index.exact("a" * 40, None), expected_exact)
                self.assertEqual(
                    index.warnings("a" * 40, None, title),
                    (bool(expected_exact), bool(expected_similar)),
                )
                self.assertEqual(find_matches("a" * 40, None, title, candidates),
                                 (expected_exact, expected_similar))


if __name__ == "__main__":
    unittest.main()
