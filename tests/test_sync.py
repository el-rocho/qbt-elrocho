"""Sincronización sin lecturas parciales ni bajas por error."""

import unittest
from unittest.mock import Mock, patch

from qbt.qbittorrent import QBittorrentAuthError, QBittorrentError
from qbt.sync import synchronize


class SyncTests(unittest.TestCase):
    first = {"hash": "a" * 40, "name": "A"}
    second = {"hash": "b" * 40, "name": "B"}

    def run_sync(self, *answers, cancelled=lambda: False):
        self.client = Mock()
        self.client.torrents_info.side_effect = answers
        return synchronize(self.client, cancelled)

    def test_hybrid_id_must_match_one_declared_family(self):
        row = dict(self.first, infohash_v1="a" * 40, infohash_v2="b" * 64)
        for key in ("a" * 40, "B" * 40):
            rows = [dict(row, hash=key)]
            self.assertEqual(self.run_sync(rows, rows)[0]["hash"], key)
        with self.assertRaisesRegex(QBittorrentError, "listado inicial.*fila 2.*hash"):
            self.run_sync([self.first, dict(row, hash="c" * 40)])

    def test_invalid_detail_reports_stage_and_field_without_private_data(self):
        with self.assertRaisesRegex(QBittorrentError, "manifiestos.*fila 1.*save_path") as ctx:
            self.run_sync([self.first], [dict(self.first, save_path="../privado")])
        self.assertNotIn("privado", str(ctx.exception))

    def test_bad_identity_stops_before_details(self):
        for rows in ([self.first, self.first], [dict(self.first, hash="z" * 40)],
                     [dict(self.first, save_path="/a/../b")], [{}]):
            with self.subTest(rows=rows), self.assertRaises(QBittorrentError):
                self.run_sync(rows)
            self.assertEqual(self.client.torrents_info.call_count, 1)

    @patch("qbt.sync.BATCH_SIZE", 1)
    def test_changed_set_and_incomplete_batches_fail_closed(self):
        start = [self.first, self.second]
        for replies in (([],), ([self.second],), ([self.first], [self.second], [self.first])):
            with self.subTest(replies=replies), self.assertRaises(QBittorrentError):
                self.run_sync(start, *replies)

    def test_auth_failure_and_cancellation_stop_the_operation(self):
        with self.assertRaises(QBittorrentAuthError):
            self.run_sync([self.first], QBittorrentAuthError("sesión"))
        with self.assertRaisesRegex(QBittorrentError, "cancelada"):
            self.run_sync([self.first], cancelled=Mock(side_effect=[False, True]))
        self.assertEqual(self.client.torrents_info.call_count, 1)

    @patch("qbt.sync.MAX_MANIFEST_BYTES", 2)
    def test_manifest_budget_cannot_publish_partial_result(self):
        with self.assertRaisesRegex(QBittorrentError, "límite"):
            self.run_sync([self.first], [dict(self.first, files=[dict(name="x", size=1)])])

    def test_missing_manifest_is_unknown_not_empty(self):
        for files in ([], None, [dict(name="incompleto")]):
            result = self.run_sync([self.first], [dict(self.first, files=files)])
            self.assertIsNone(result[0]["files"])

    def test_details_are_joined_by_hash_not_position_and_keep_only_metadata(self):
        details = [dict(self.second, files=[dict(name="x", size=42, progress=0.1)]), self.first]
        result = self.run_sync([self.first, self.second], details)
        mapping = {row["hash"]: row["files"] for row in result}
        self.assertEqual(mapping[self.second["hash"]], [dict(name="x", size=42)])
        self.assertIsNone(mapping[self.first["hash"]])
