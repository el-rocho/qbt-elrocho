"""Equivalencia de índices de identidad con el criterio conservador original."""

import unittest
from unittest import mock

import qbt.status as status


class IdentityIndexTests(unittest.TestCase):
    def test_index_preserves_order_and_hybrid_conflicts(self):
        identities = [
            (None, None), ("a" * 40, None), (None, "b" * 64),
            ("a" * 40, "b" * 64), ("a" * 40, "c" * 64),
            ("d" * 40, "b" * 64), ("bad", "b" * 64),
            ("A" * 40, "B" * 64), ("a" * 40, None),
        ]
        self.assertTrue(hasattr(status, "IdentityIndex"), "falta índice de identidades")
        index = status.IdentityIndex((v1, v2, i) for i, (v1, v2) in enumerate(identities))
        for left in identities:
            with self.subTest(left=left):
                expected = [i for i, right in enumerate(identities)
                            if status.identities_match(*left, *right)]
                self.assertEqual(index.matching(*left), expected)

    def test_lookup_does_not_validate_every_unrelated_hash(self):
        self.assertTrue(hasattr(status, "IdentityIndex"), "falta índice de identidades")
        index = status.IdentityIndex((f"{i:040x}", None, i) for i in range(700))
        with mock.patch.object(status, "complete_hashes", wraps=status.complete_hashes) as normalize:
            self.assertEqual(index.matching(f"{699:040x}", None), [699])
            self.assertLessEqual(normalize.call_count, 3)

    def test_remote_snapshot_matches_reference_for_incomplete_and_truncated_data(self):
        self.assertTrue(hasattr(status, "RemoteSnapshot"), "falta índice remoto")
        entries = [
            {"hash": "a" * 40}, {"hash": "b" * 64},
            {"hash": "b" * 40, "infohash_v2": "b" * 64},
            {"info_hash_v1": "a" * 40, "info_hash_v2": "c" * 64},
            {"info_hash": "a" * 40}, {"hash": []}, {}, None,
        ]
        queries = [(None, None), ("a" * 40, None), (None, "b" * 64),
                   ("a" * 40, "b" * 64), ("d" * 40, "c" * 64)]
        for torrents in [None, [], entries, entries[:4], entries * 251]:
            index = status.RemoteSnapshot(torrents)
            self.assertEqual(index.complete, status.snapshot_identities_complete(torrents))
            for v1, v2 in queries:
                self.assertEqual(index.has_identity(v1, v2), status.remote_has_identity(v1, v2, torrents))
                self.assertEqual(index.may_be_identity(v1, v2), status.remote_may_be_identity(v1, v2, torrents))


if __name__ == "__main__":
    unittest.main()
