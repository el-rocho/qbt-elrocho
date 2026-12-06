"""Pruebas del registro diagnóstico de importaciones (privacidad y concurrencia)."""

import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from qbt.import_diagnostics import ImportLog, log_path_for_catalog


class ImportDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "qbt-elrocho.importaciones.log"
        self.log = ImportLog(self.path)

    def test_path_is_next_to_the_catalog_and_absent_in_memory(self):
        self.assertEqual(
            log_path_for_catalog(self.root / "qbt-elrocho.sqlite3"),
            self.root / "qbt-elrocho.importaciones.log",
        )
        self.assertEqual(
            log_path_for_catalog(self.root / "review.sqlite3"),
            self.root / "review.importaciones.log",
        )
        self.assertIsNone(log_path_for_catalog(":memory:"))
        self.assertIsNone(log_path_for_catalog(None))

    def test_roundtrip_has_only_safe_fields(self):
        self.assertTrue(self.log.record("imported", "/privado/peli.torrent", ""))
        entries = self.log.entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["event"], "imported")
        self.assertEqual(entries[0]["file"], "peli.torrent")
        self.assertEqual(entries[0]["reason"], "")
        self.assertEqual(len(entries[0]["ref"]), 12)
        self.assertNotIn("/privado", json.dumps(entries))

    def test_reason_and_controls_cannot_inject_text_or_headers(self):
        self.log.record(
            "imported",
            "nombre\ncon\rcontrol.torrent",
            "http://usuario:clave@servidor/ruta",
        )
        self.log.record("evento inventado", "ok.torrent", "motivo libre")
        raw = self.path.read_text(encoding="utf-8")
        self.assertEqual(len(raw.splitlines()), 2)
        entries = self.log.entries()
        self.assertEqual(entries[0]["file"], "nombre�con�control.torrent")
        self.assertEqual(entries[0]["reason"], "other")
        self.assertEqual(entries[1]["event"], "other")
        self.assertNotIn("clave", raw)
        self.assertNotIn("servidor", raw)

    def test_entries_ignore_foreign_fields_and_broken_lines(self):
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write(
                '{"ts":"t","event":"imported","file":"a.torrent","ref":"x",'
                '"reason":"other","server":"http://secreto","password":"p"}\n'
                "no es json\n"
            )
            handle.write('["lista"]\n')
        entries = self.log.entries()
        self.assertEqual(len(entries), 1)
        self.assertNotIn("server", entries[0])
        self.assertNotIn("password", entries[0])
        self.assertNotIn("secreto", json.dumps(entries))

    def test_concurrent_appends_keep_every_line_intact(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)

        def write(index):
            return self.log.record("imported", f"archivo-{index}.torrent", "")

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(write, range(200)))
        self.assertTrue(all(results))
        entries = self.log.entries(limit=500)
        self.assertEqual(len(entries), 200)
        self.assertEqual(len({entry["file"] for entry in entries}), 200)
        for entry in entries:
            self.assertEqual(entry["event"], "imported")

    def test_write_failure_is_reported_without_raising(self):
        blocker = self.root / "no-es-carpeta"
        blocker.write_text("x", encoding="utf-8")
        failing = ImportLog(blocker / "registro.log")
        self.assertFalse(failing.record("imported", "a.torrent", ""))
        self.assertTrue(failing.last_error)
        self.assertEqual(failing.entries(), [])

    def test_new_log_is_private_to_the_user(self):
        if os.name == "nt":
            self.skipTest("permisos POSIX")
        self.log.record("imported", "a.torrent", "")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_limit_returns_the_newest_entries_in_order(self):
        for index in range(5):
            self.log.record("imported", f"a{index}.torrent", "")
        entries = self.log.entries(limit=2)
        self.assertEqual([entry["file"] for entry in entries],
                         ["a3.torrent", "a4.torrent"])


if __name__ == "__main__":
    unittest.main()
