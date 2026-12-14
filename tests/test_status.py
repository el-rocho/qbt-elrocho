import unittest

from qbt.status import (
    MAX_REMOTE_TORRENTS,
    PENDING,
    PRESENT,
    RemoteSnapshot,
    SENT_ABSENT,
    SENT_PRESENT,
    UNCHECKED,
    identities_match,
    remote_has_identity,
    remote_may_be_identity,
    snapshot_identities_complete,
    status_for,
    torrent_identity,
)


class StatusTests(unittest.TestCase):
    def test_differing_hybrid_with_shared_v1_cannot_prove_absence(self):
        snapshot = RemoteSnapshot([{"infohash_v1": "a" * 40, "infohash_v2": "b" * 64}])
        self.assertFalse(snapshot.has_identity("a" * 40, "c" * 64))
        self.assertTrue(snapshot.may_be_identity("a" * 40, "c" * 64))
        self.assertFalse(snapshot.may_be_identity("e" * 40, "d" * 64))

    def test_sent_and_presence_map_to_the_five_visible_states(self):
        self.assertEqual(status_for(False, False), PENDING)
        self.assertEqual(status_for(False, None), PENDING)
        self.assertEqual(status_for(False, True), PRESENT)
        self.assertEqual(status_for(True, True), SENT_PRESENT)
        self.assertEqual(status_for(True, False), SENT_ABSENT)
        self.assertEqual(status_for(True, None), UNCHECKED)

    def test_identity_requires_full_hashes_and_compares_every_shared_version(self):
        v1 = "a" * 40
        v2 = "b" * 64
        self.assertTrue(identities_match(v1, None, v1, None))
        self.assertTrue(identities_match(None, v2, None, v2))
        # Una identidad truncada no demuestra nada.
        self.assertFalse(identities_match(v1, None, v1[:39], None))
        self.assertFalse(identities_match(None, v2, None, v2[:63]))
        # En híbridos, si ambas partes declaran v1 y v2, deben coincidir ambas.
        self.assertTrue(identities_match(v1, v2, v1, v2))
        self.assertFalse(identities_match(v1, v2, v1, "c" * 64))
        # Si solo una versión está disponible en un lado, esa versión basta.
        self.assertTrue(identities_match(v1, v2, v1, None))
        self.assertFalse(identities_match(v1, None, None, v2))

    def test_remote_identity_accepts_qbittorrent_hash_fields(self):
        v1 = "a" * 40
        v2 = "b" * 64
        torrents = [
            {"hash": v1, "name": "DEMO"},
            {"info_hash_v2": v2, "name": "Otra"},
        ]
        self.assertTrue(remote_has_identity(v1, None, torrents))
        self.assertTrue(remote_has_identity(None, v2, torrents))
        self.assertFalse(remote_has_identity("c" * 40, None, torrents))
        self.assertFalse(remote_has_identity(v1[:39], None, torrents))

    def test_remote_limit_is_ten_thousand_entries(self):
        self.assertEqual(MAX_REMOTE_TORRENTS, 10000)

    def test_generic_40_char_hash_is_not_promoted_to_v1_when_a_v2_is_declared(self):
        # qBittorrent puede devolver en «hash» un v2 truncado a 40 caracteres.
        # Con una identidad v2 declarada esa v1 no se inventa.
        v2 = "b" * 64
        entry = {"hash": v2[:40], "infohash_v2": v2}
        self.assertEqual(torrent_identity(entry), (None, v2))
        self.assertTrue(remote_has_identity(None, v2, [entry]))
        # El truncado no prueba una v1: no produce una coincidencia falsa.
        self.assertFalse(remote_has_identity(v2[:40], None, [entry]))
        # Ni siquiera una v1 truncada más corta.
        self.assertFalse(remote_has_identity(v2[:39], None, [entry]))

    def test_exact_v2_and_hybrid_entries_match_with_full_data(self):
        v1 = "a" * 40
        v2 = "b" * 64
        # v2 con solo el hash genérico completo: 64 caracteres son un v2.
        self.assertEqual(torrent_identity({"hash": v2}), (None, v2))
        self.assertTrue(remote_has_identity(None, v2, [{"hash": v2}]))
        # v2 truncado en «hash» y completo en su campo explícito.
        self.assertTrue(remote_has_identity(
            None, v2, [{"hash": v2[:40], "infohash_v2": v2}]
        ))
        # Híbrido con datos completos: coinciden v1 y v2.
        hybrid = {"hash": v1, "infohash_v1": v1, "infohash_v2": v2}
        self.assertEqual(torrent_identity(hybrid), (v1, v2))
        self.assertTrue(remote_has_identity(v1, v2, [hybrid]))
        self.assertFalse(remote_has_identity(v1, "c" * 64, [hybrid]))

    def test_unambiguous_v1_matches_only_with_full_identity(self):
        v1 = "a" * 40
        # La v1 explícita es inequívoca.
        self.assertTrue(remote_has_identity(v1, None, [{"infohash_v1": v1}]))
        # Sin identidad v2 declarada, el hash genérico de 40 sigue siendo v1
        # (API antigua o torrent v1), nunca un valor truncado.
        self.assertEqual(torrent_identity({"hash": v1}), (v1, None))
        self.assertTrue(remote_has_identity(v1, None, [{"hash": v1}]))
        self.assertFalse(remote_has_identity(v1[:39], None, [{"hash": v1}]))

    def test_ambiguous_generic_hash_marks_a_possible_identity(self):
        v1 = "a" * 40
        v2 = "b" * 64
        # Con v2 declarada, el hash de 40 puede ser un v1 real o un v2
        # truncado: la entrada podría ser la identidad local.
        self.assertTrue(remote_may_be_identity(
            v1, None, [{"hash": v1, "infohash_v2": v2}]
        ))
        # Un v2 truncado sin campo v2 explícito solo puede cotejarse por prefijo.
        self.assertTrue(remote_may_be_identity(None, v2, [{"hash": v2[:40]}]))
        self.assertFalse(remote_may_be_identity(
            "c" * 40, None, [{"hash": v1, "infohash_v2": v2}]
        ))
        self.assertFalse(remote_may_be_identity(None, v2, [{"hash": "c" * 64}]))
        # Sin una identidad local completa no hay nada que comparar.
        self.assertFalse(remote_may_be_identity(None, None, [{"hash": v1}]))

    def test_snapshot_requires_a_complete_identity_in_every_entry(self):
        self.assertTrue(snapshot_identities_complete([]))
        self.assertTrue(snapshot_identities_complete([{"hash": "a" * 40}]))
        self.assertFalse(snapshot_identities_complete([{"hash": "a" * 39}]))
        self.assertFalse(snapshot_identities_complete([{"name": "sin hash"}]))
        self.assertFalse(snapshot_identities_complete(None))
        over_limit = [{"hash": f"{i:040x}"} for i in range(MAX_REMOTE_TORRENTS + 1)]
        self.assertFalse(snapshot_identities_complete(over_limit))


if __name__ == "__main__":
    unittest.main()
