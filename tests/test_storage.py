"""Inventario persistente de carpetas. Nunca toca un servidor real."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from qbt.catalog import Catalog
from qbt.directory_index import IndexLimits, build_directory_index
from qbt.qbittorrent import QBittorrentError
from qbt.storage import associate


A = "http://one"
B = "http://two"
FILE = dict(name="one", type="file", size=5)
FOLDER = dict(name="show", type="dir")
OTHER = dict(name="other", type="dir")
ROW = dict(hash="a" * 40, name="show", save_path="/r", content_path="/r/show",
           files=[dict(name="show/one", size=5)])


class StorageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "cache.sqlite3"
        self.cat = Catalog(self.path)
        self.addCleanup(self.cat.close)
        self.cache = self.cat.inventory
        self.tree = {"/r": [FOLDER], "/r/show": [FILE]}

    def scan(self, rows=(), roots=("/r",), server=A, **limits):
        def read(path, **kwargs):
            if path not in self.tree:
                raise QBittorrentError("denegado")
            return self.tree[path]
        client = Mock()
        client.directory_content.side_effect = read
        index = build_directory_index(client, roots, server=server, limits=IndexLimits(**limits))
        at = None if rows is None else self.cache.publish(server, list(rows))[0]
        return associate(index, rows, at)

    def test_unread_truncated_and_ambiguous_empty_keep_history_not_links(self):
        self.cache.publish_storage(self.scan([ROW]))
        old = self.cache.load(A, "/r/show")
        for entries in ([], [dict(FILE, name="bad/name")], [FILE, FILE], [dict(FILE, size=6), FILE],
                        [FILE, dict(FILE, name="two"), dict(FILE, name="three")]):
            self.tree["/r/show"] = entries
            scan = self.scan([ROW], max_entries=3)
            result = self.cache.publish_storage(scan)
            saved = self.cache.load(A, "/r/show")
            self.assertEqual(saved.rows, old.rows)
            self.assertEqual(saved.succeeded_at, old.succeeded_at)
            self.assertEqual(saved.coverage, "partial")
            self.assertFalse(result.index.complete)
            self.assertNotIn("/r/show", result.index.entries)
            self.assertFalse(self.cache.linked_hashes(A, "/r/show", "/r/show/one"))
        del self.tree["/r/show"]
        self.cache.publish_storage(self.scan([ROW]))
        self.assertEqual(self.cache.load(A, "/r/show").coverage, "failed")
        self.assertEqual(self.cache.load(A, "/r/show").rows, old.rows)
        self.assertEqual(self.cache.load(A, "/r").rows[0]["type"], "dir")

    def test_nonempty_parent_confirms_removal_without_purging_other_server(self):
        self.tree["/r/show"] = [OTHER]
        self.tree["/r/show/other"] = [FILE]
        for server in (A, B):
            self.cache.publish_storage(self.scan(server=server))
        self.tree["/r"] = [OTHER]
        self.tree["/r/other"] = []
        self.cache.publish_storage(self.scan())
        with closing(Catalog(self.path)) as cat:
            self.assertIsNone(cat.inventory.load(A, "/r/show/other"))
            self.assertIsNone(cat.inventory.load(A, "/r/show"))
            self.assertEqual(cat.inventory.load(A, "/r/other").rows, [])
            self.assertEqual(cat.inventory.load(A, "/r").rows[0]["name"], "other")
            self.assertEqual(cat.inventory.load(B, "/r/show/other").rows[0]["name"], "one")

    def test_move_removes_old_link_even_if_old_branch_fails(self):
        self.cache.publish_storage(self.scan([ROW]))
        self.tree = {"/r": [FOLDER, OTHER], "/r/other": [FILE]}
        moved = dict(ROW, name="other", content_path="/r/other", files=[dict(name="other/one", size=5)])
        scan = self.scan([moved])
        self.assertFalse(self.cache.linked_hashes(A, "/r/show", "/r/show/one"))
        self.cache.publish_storage(scan)
        self.assertEqual(self.cache.linked_hashes(A, "/r/other", "/r/other/one"), [ROW["hash"]])
        self.assertTrue(self.cache.load(A, "/r/show").failure)

    def test_cancel_during_transaction_rolls_back(self):
        self.cache.publish_storage(self.scan())
        old = self.cache.load(A, '/r/show')
        self.tree['/r/show'] = [dict(FILE, size=6)]
        with self.assertRaises(ValueError):
            self.cache.publish_storage(self.scan(), cancelled=Mock(side_effect=[False, True]))
        self.assertEqual(self.cache.load(A, '/r/show'), old)

    def test_package_is_not_physical_evidence(self):
        for row in (dict(ROW, state='moving'), dict(ROW, files=[]),
                    dict(ROW, files=[dict(name='show/one', size=4)])):
            scan = self.scan([row])
            self.assertFalse(scan.links)
            self.assertEqual(scan.unobserved, 1)
        self.assertEqual(self.scan(None).unchecked, {'/r/show/one'})

    @patch("qbt.inventory._timestamp", return_value="2026-01-01T00:00:00+00:00")
    def test_same_clock_tick_cannot_revalidate_old_scan(self, clock):
        first = self.scan([ROW])
        second = self.scan([])
        self.scan([ROW])
        for stale in (first, second):
            with self.assertRaisesRegex(ValueError, "inventario remoto cambió"):
                self.cache.publish_storage(stale)

    def test_rollback_and_stale_remote_snapshot(self):
        self.cache.publish_storage(self.scan())
        old = self.cache.load(A, "/r/show")
        self.tree["/r/show"] = [dict(FILE, size=6)]
        scan = self.scan([ROW])
        self.cache.publish(A, [])
        with self.assertRaises(ValueError):
            self.cache.publish_storage(scan)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TRIGGER broken BEFORE INSERT ON physical_entries
                          BEGIN SELECT RAISE(ABORT, 'prueba'); END""")
        with self.assertRaises(sqlite3.Error):
            self.cache.publish_storage(self.scan())
        self.assertEqual(self.cache.load(A, "/r/show"), old)
