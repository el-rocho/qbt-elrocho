"""Comprobación previa de duplicados y verificación posterior del alta."""

import unittest
from dataclasses import dataclass

from qbt.qbittorrent import QBittorrentError
from qbt.recovery import ensure_not_present, verify_add
from qbt.torrent import identify_torrent

from tests.test_recovery import (
    DESTINATION,
    entry,
    generic_entry,
    hybrid_torrent_bytes,
    torrent_bytes,
)

BASE_URL = "http://127.0.0.1:8080"


@dataclass
class Record:
    source: str
    info_hash_v1: str | None
    info_hash_v2: str | None
    destination: str = DESTINATION
    server: str = BASE_URL


class FilteredClient:
    """Cliente guionizado que acepta el filtro por identidad y lo registra."""

    base_url = BASE_URL

    def __init__(self, rows=None, error=None):
        self._rows = [] if rows is None else list(rows)
        self._error = error
        self.queries = []

    def torrents_info(self, include_files=False, *, hashes=None):
        self.queries.append((include_files, hashes))
        if self._error is not None:
            raise self._error
        return self._rows


class VerificationTestCase(unittest.TestCase):
    def setUp(self):
        self.identity = identify_torrent(torrent_bytes())
        self.record = Record(
            source="/tmp/Pelicula.2020.1080p.torrent",
            info_hash_v1=self.identity.info_hash_v1,
            info_hash_v2=self.identity.info_hash_v2,
        )
        self.hybrid_identity = identify_torrent(hybrid_torrent_bytes())
        self.hybrid_record = Record(
            source="/tmp/Pelicula.hybrid.torrent",
            info_hash_v1=self.hybrid_identity.info_hash_v1,
            info_hash_v2=self.hybrid_identity.info_hash_v2,
        )


class EnsureNotPresentTests(VerificationTestCase):
    def test_returns_none_when_filtered_list_is_empty(self):
        client = FilteredClient([])
        ensure_not_present(client, self.record)
        self.assertEqual(client.queries, [(False, [self.identity.info_hash_v1])])

    def test_queries_only_the_complete_hashes(self):
        client = FilteredClient([])
        ensure_not_present(client, self.hybrid_record)
        expected = sorted({
            self.hybrid_identity.info_hash_v1,
            self.hybrid_identity.info_hash_v2,
        })
        self.assertEqual(client.queries[0], (False, expected))

    def test_accepts_unrelated_entries(self):
        other = identify_torrent(torrent_bytes(name="Otra.mkv", piece=b"\x22"))
        client = FilteredClient([entry(other.info_hash_v1, other.info_hash_v2)])
        ensure_not_present(client, self.record)

    def test_rejects_exact_match(self):
        client = FilteredClient([
            entry(self.record.info_hash_v1, self.record.info_hash_v2)
        ])
        with self.assertRaises(QBittorrentError) as caught:
            ensure_not_present(client, self.record)
        self.assertIn("presente", str(caught.exception).lower())

    def test_rejects_conflicting_identity(self):
        client = FilteredClient([
            entry(self.hybrid_record.info_hash_v1, "f" * 64)
        ])
        with self.assertRaises(QBittorrentError) as caught:
            ensure_not_present(client, self.hybrid_record)
        self.assertIn("conflicto", str(caught.exception).lower())

    def test_rejects_ambiguous_truncated_generic_hash(self):
        record = Record(
            source="/tmp/Pelicula.v2.torrent",
            info_hash_v1=None,
            info_hash_v2="ab" * 32,
        )
        client = FilteredClient([generic_entry(("ab" * 32)[:40])])
        with self.assertRaises(QBittorrentError) as caught:
            ensure_not_present(client, record)
        self.assertIn("ambigua", str(caught.exception).lower())

    def test_propagates_query_failure(self):
        client = FilteredClient([], error=QBittorrentError("sin conexión"))
        with self.assertRaises(QBittorrentError):
            ensure_not_present(client, self.record)


class VerifyAddTests(VerificationTestCase):
    def test_confirms_single_match_with_effective_path(self):
        client = FilteredClient([
            entry(self.record.info_hash_v1, self.record.info_hash_v2,
                  state="downloading", save_path="/library/efectiva")
        ])
        result = verify_add(client, self.record)
        self.assertTrue(result.confirmed)
        self.assertEqual(result.torrent.get("save_path"), "/library/efectiva")
        self.assertEqual(result.torrent.get("state"), "downloading")

    def test_does_not_confirm_when_absent(self):
        client = FilteredClient([])
        result = verify_add(client, self.record)
        self.assertFalse(result.confirmed)
        self.assertIn("no aparece", result.reason)

    def test_does_not_confirm_when_duplicated(self):
        match = entry(self.record.info_hash_v1, self.record.info_hash_v2)
        client = FilteredClient([match, dict(match)])
        result = verify_add(client, self.record)
        self.assertFalse(result.confirmed)
        self.assertIn("más de una", result.reason)

    def test_does_not_confirm_on_conflict(self):
        client = FilteredClient([
            entry(self.hybrid_record.info_hash_v1, "f" * 64)
        ])
        result = verify_add(client, self.hybrid_record)
        self.assertFalse(result.confirmed)
        self.assertIn("conflicto", result.reason)

    def test_does_not_confirm_on_transport_error(self):
        client = FilteredClient([], error=QBittorrentError("sin conexión"))
        result = verify_add(client, self.record)
        self.assertFalse(result.confirmed)
        self.assertIn("fallida", result.reason)

    def test_require_stopped_checks_state(self):
        client = FilteredClient([
            entry(self.record.info_hash_v1, self.record.info_hash_v2,
                  state="downloading")
        ])
        self.assertTrue(verify_add(client, self.record).confirmed)
        stopped = verify_add(client, self.record, require_stopped=True)
        self.assertFalse(stopped.confirmed)
        self.assertIn("detenido", stopped.reason)


if __name__ == "__main__":
    unittest.main()
