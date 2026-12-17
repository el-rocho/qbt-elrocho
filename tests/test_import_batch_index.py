"""Importaciones con inventario: coste por lote y equivalencia de propuestas."""

import os
import tempfile
import unittest
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from qbt import app, destinations, local_review
from qbt.app import _HistoryAwareReviewPanel
from qbt.catalog import LocalRecord
from qbt.classification import Proposal
from qbt.config import DirectoryConfig
from qbt.destinations import StorageTitleIndex
from qbt.local_review import RemoteTitleIndex, _best_catalog_match


def make_torrent(path, name="Demo", byte=b"a"):
    encoded = name.encode("utf-8")
    info = (b"d6:lengthi1e4:name" + str(len(encoded)).encode() + b":" + encoded
            + b"12:piece lengthi16384e6:pieces20:" + byte * 20 + b"e")
    path.write_bytes(b"d4:info" + info + b"e")


class BatchIndexTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.server = "http://demo.invalid"
        self.panel = _HistoryAwareReviewPanel(
            None, lambda: [DirectoryConfig("/series", "Serie", self.server)], lambda: {},
            self.root / "test.sqlite3", server=lambda: self.server,
        )
        self.addCleanup(self.panel.deleteLater)
        self.addCleanup(self.panel.close)
        self.addCleanup(self.panel.close_catalog)

    def prepare(self, count, physical, remote):
        paths = []
        for i in range(count):
            path = self.root / f"Show{i}x.S01E01.torrent"
            make_torrent(path, name=f"Demo{i}.mkv")
            paths.append(str(path))
        files = [dict(name=f"Other{i}z.S01E01.mkv", type="file", size=50)
                 for i in range(physical)]
        catalog = self.panel._catalog
        assert catalog is not None
        self.assertTrue(catalog.inventory.store(self.server, files, "/series"))
        self.panel.set_remote_torrents([
            dict(hash=f"{i+1:040x}", name=f"Other{i}z.S01E01", save_path="/series")
            for i in range(remote)
        ])
        return paths

    def test_catalog_match_threshold_and_ambiguity_margin_are_preserved(self):
        proposal = Proposal(self.root / "incoming.torrent", "Serie", "Destino", 1,
                            None, "alta")
        records = [
            LocalRecord(str(self.root / f"{name}.torrent"), None, None, "Serie", name,
                        1, None, "título", "/series", False, server=self.server)
            for name in ("Mejor", "Alternativa")
        ]

        def best(scores):
            with patch.object(local_review, "_catalog_title_score",
                              side_effect=lambda title, _target, **_kwargs: scores[title]):
                return _best_catalog_match(records, proposal, self.server)

        self.assertIsNone(best({"Mejor": 0.899, "Alternativa": 0.0}))
        self.assertEqual(best({"Mejor": 0.901, "Alternativa": 0.0}), records[0])
        self.assertEqual(best({"Mejor": 0.941, "Alternativa": 0.900}), records[0])
        self.assertIsNone(best({"Mejor": 0.939, "Alternativa": 0.900}))

    def test_local_title_keys_are_prepared_once_per_batch(self):
        paths = self.prepare(30, 0, 0)
        with patch.object(local_review, "_catalog_title_key",
                          wraps=local_review._catalog_title_key) as normalize:
            self.panel.import_files(paths)
        self.assertEqual(len(self.panel._records), len(paths))
        self.assertLessEqual(normalize.call_count, len(paths))

    def test_episodes_share_lookup_but_not_across_seasons_or_batches(self):
        def episodes(start):
            paths = []
            for i, season in enumerate((1, 1, 2, 2), start):
                path = self.root / f"Niebla.S{season:02d}E{i:02d}.torrent"
                make_torrent(path, name=f"Niebla{i}.mkv")
                paths.append(str(path))
            return paths

        with patch.object(app, "_remote_destination", wraps=app._remote_destination) as lookup:
            for start in (1, 5):
                self.panel.set_remote_torrents([
                    dict(hash=f"{season:040x}", name=f"Niebla.S{season:02d}E20",
                         save_path=f"/series/{start}/{season}") for season in (1, 2)
                ])
                paths = episodes(start)
                self.panel.import_files(paths)
                self.assertEqual([r.destination for r in self.panel._records if r.source in paths],
                                 [f"/series/{start}/{season}" for season in (1, 1, 2, 2)])
        self.assertEqual(lookup.call_count, 4)

    def test_title_buckets_preserve_matching_rules_and_order(self):
        roots = [DirectoryConfig("/films", "Película", self.server, True)]
        names = ["Dune (1984)", "Düne 2021", "Dune (2021)", "Blade Runner 2049", "1917"]
        torrents = [dict(name=name, save_path=f"/films/{i}") for i, name in enumerate(names)]
        torrents.insert(0, dict(name="Dune (2021)", state="moving", save_path="/films/transit"))
        remote = RemoteTitleIndex(torrents)
        for kind in ("file", "dir"):
            entries = {"/films": [dict(type=kind, name=name + (".mkv" if kind == "file" else ""))
                                  for name in names]}
            storage = StorageTitleIndex(entries)
            for title in names + ["Dune", "Dune (2021)", "Blade Runner", "Inexistente"]:
                with self.subTest(kind=kind, title=title):
                    args = ("Película", title, None, roots)
                    self.assertEqual(local_review._remote_destination(remote, *args),
                                     local_review._remote_destination(torrents, *args))
                    self.assertEqual(destinations._folder_matches(title, roots, storage),
                                     destinations._folder_matches(title, roots, entries))
                    self.assertEqual(destinations._file_destinations("Película", title, roots, storage),
                                     destinations._file_destinations("Película", title, roots, entries))

    def test_import_with_inventory(self):
        # QBT_BENCH_1500=1: medir la importación real sin cronometrar el montaje.
        large = os.environ.get("QBT_BENCH_1500") == "1"
        count, physical, remote = (1500, 5000, 600) if large else (15, 50, 6)
        paths = self.prepare(count, physical, remote)
        start = perf_counter()
        self.panel.import_files(paths)
        elapsed = perf_counter() - start
        self.assertEqual(self.panel.table.rowCount(), count)
        self.assertEqual({r.source for r in self.panel._records}, set(paths))
        self.assertTrue(all(not r.error and r.destination == "/series" for r in self.panel._records))
        if large:
            print(f"Importación: {count} originales, {physical} archivos, {remote} torrents: {elapsed:.2f} s")

    def test_inventory_classification_does_not_scale_with_batch_length(self):
        paths = self.prepare(12, 40, 20)
        with patch.object(destinations, "classify", wraps=destinations.classify) as physical, \
                patch.object(local_review, "_remote_metadata", wraps=local_review._remote_metadata) as remote:
            self.panel.import_files(paths)
        self.assertEqual(len(self.panel._records), len(paths))
        self.assertEqual({r.destination for r in self.panel._records}, {"/series"})
        self.assertLessEqual(physical.call_count, 40)
        self.assertLessEqual(remote.call_count, 20)


if __name__ == "__main__":
    unittest.main()
