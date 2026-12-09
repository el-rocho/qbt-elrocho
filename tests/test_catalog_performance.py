"""Regresiones estructurales de coste y de identidad; sin datos del usuario."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication

from qbt.catalog import LocalRecord
from qbt.local_review import LocalReviewPanel


class CatalogPerformanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.server = "http://demo.invalid"
        self.panel = LocalReviewPanel(
            None, lambda: [], lambda: {}, ":memory:",
            server=lambda: self.server,
        )
        self.addCleanup(self.dispose)
        for number in range(24):
            self.panel._save(LocalRecord(
                str(self.root / f"DEMO {number:03d}.torrent"), f"{number:040x}",
                None, "Serie", f"Obra {number}", 1, None, "manual",
                f"/demo/{number}", True, server=self.server,
            ))
        self.panel._render()

    def dispose(self):
        self.panel.close_catalog()
        self.panel.close()
        self.panel.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()

    def test_search_keeps_surviving_widgets_and_selection_without_recomparing(self):
        panel = self.panel
        table = panel.table
        table.sortItems(0, Qt.SortOrder.DescendingOrder)
        row = 3
        item = table.item(row, 0)
        assert item is not None and panel._catalog is not None
        source = item.data(Qt.ItemDataRole.UserRole)
        combo = table.cellWidget(row, 5)
        table.selectRow(row)
        before = panel._catalog.list_records()
        with mock.patch.object(panel, "_warnings", wraps=panel._warnings) as warnings:
            panel.search_edit.setText(Path(source).name)
            self.assertEqual(table.rowCount(), 1)
            self.assertIs(table.cellWidget(0, 5), combo)
            self.assertEqual(panel._selected_sources(), [(source, self.server)])
            self.assertEqual(warnings.call_count, 0)
        self.assertEqual(panel._catalog.list_records(), before)
        self.assertEqual(panel.included_outside_filters(panel.included_records()), 23)
        panel.search_clear_button.click()
        self.assertEqual(table.rowCount(), 24)
        self.assertEqual(panel._selected_sources(), [(source, self.server)])
        first = table.item(0, 0)
        assert first is not None
        self.assertEqual(first.text(), "DEMO 023.torrent")

    def test_clearing_search_reuses_cached_combos_for_reappearing_rows(self):
        panel = self.panel
        table = panel.table
        table.sortItems(0, Qt.SortOrder.AscendingOrder)
        item = table.item(0, 0)
        assert item is not None
        source = item.data(Qt.ItemDataRole.UserRole)
        combo_before = table.cellWidget(0, 5)
        assert combo_before is not None
        other = table.item(1, 0)
        assert other is not None
        other_source = other.data(Qt.ItemDataRole.UserRole)
        # La fila 0 sale de la vista (se guarda su desplegable) y otra queda sola.
        panel.search_edit.setText(Path(other_source).name)
        self.assertEqual(table.rowCount(), 1)
        # Igual que entre pulsaciones reales: processEvents por sí solo no
        # garantiza que se entreguen los DeferredDelete pendientes.
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()
        from shiboken6 import isValid
        self.assertTrue(isValid(combo_before), "Qt eliminó un combo en caché")
        panel.search_clear_button.click()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()
        self.assertEqual(table.rowCount(), 24)
        combo_after = None
        for row in range(table.rowCount()):
            candidate = table.item(row, 0)
            assert candidate is not None
            if candidate.data(Qt.ItemDataRole.UserRole) == source:
                combo_after = table.cellWidget(row, 5)
                break
        self.assertIsNotNone(combo_after)
        self.assertIs(combo_after, combo_before)

    def test_fast_clear_does_not_leave_reused_combos_pending_deletion(self):
        from shiboken6 import isValid
        panel = self.panel
        table = panel.table
        before = {}
        for row in range(table.rowCount()):
            item = table.item(row, 0)
            assert item is not None
            before[item.text()] = (table.cellWidget(row, 1), table.cellWidget(row, 5))
        panel.search_edit.setText("DEMO 000")
        self.assertEqual(table.rowCount(), 1)
        panel.search_clear_button.click()
        # Otra intercalación real: los borrados llegan DESPUÉS de reinsertar.
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()
        self.assertEqual(table.rowCount(), 24)
        for row in range(table.rowCount()):
            item = table.item(row, 0)
            assert item is not None
            name = item.text()
            for column, combo in zip((1, 5), before[name]):
                self.assertTrue(isValid(combo))
                self.assertIs(table.cellWidget(row, column), combo)

    def test_combo_transfers_do_not_inherit_a_stylesheet(self):
        table = self.panel.table
        style = table.styleSheet()
        self.assertFalse(style, "QSS heredado hace cuadráticos los cambios de padre")
        transfer_styles = []
        take_combo = table.take_combo
        set_cell = table.setCellWidget

        def take(*args):
            transfer_styles.append(table.styleSheet())
            return take_combo(*args)

        def insert(*args):
            transfer_styles.append(table.styleSheet())
            return set_cell(*args)

        with mock.patch.object(table, "take_combo", side_effect=take), \
                mock.patch.object(table, "setCellWidget", side_effect=insert):
            self.panel.search_edit.setText("DEMO 000")
            QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.panel.search_clear_button.click()
            QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.assertEqual(table.styleSheet(), style)
        self.assertEqual(set(transfer_styles), {""})

    def make_torrents(self):
        files = []
        for number in range(12):
            path = self.root / f"Nueva Obra {number}.S01E01.torrent"
            name = f"DEMO {number}".encode()
            path.write_bytes(b"d4:infod6:lengthi1e4:name" + str(len(name)).encode()
                             + b":" + name + b"12:piece lengthi16384e6:pieces20:"
                             + b"a" * 20 + b"ee")
            files.append(str(path))
        return files

    def test_import_reuses_candidates_instead_of_serializing_all_pairs(self):
        import qbt.local_review as review
        files = self.make_torrents()
        with mock.patch.object(review, "asdict", wraps=review.asdict) as serialize:
            self.panel.import_files(files)
            self.assertEqual(len(self.panel._records), 36)
            self.assertLessEqual(serialize.call_count, 4 * len(self.panel._records))

    def test_import_commits_once(self):
        assert self.panel._catalog is not None
        conn = self.panel._catalog._conn
        assert conn is not None
        statements = []
        conn.set_trace_callback(statements.append)
        self.panel.import_files(self.make_torrents())
        self.assertEqual(len(self.panel._records), 36)
        self.assertEqual(sum(sql == "COMMIT" for sql in statements), 1)

    def test_source_verification_commits_once_for_many_missing_files(self):
        assert self.panel._catalog is not None
        conn = self.panel._catalog._conn
        assert conn is not None
        statements = []
        conn.set_trace_callback(statements.append)
        self.panel._verify_sources()
        self.assertTrue(all(r.error and not r.included for r in self.panel._records))
        self.assertEqual(sum(sql == "COMMIT" for sql in statements), 1)

    def test_remote_refresh_commits_once_for_many_exclusions(self):
        assert self.panel._catalog is not None
        conn = self.panel._catalog._conn
        assert conn is not None
        statements = []
        conn.set_trace_callback(statements.append)
        self.panel.set_remote_torrents([
            {"hash": r.info_hash_v1, "name": r.title} for r in self.panel._records
        ])
        self.assertTrue(all(not r.included for r in self.panel._records))
        self.assertEqual(sum(sql == "COMMIT" for sql in statements), 1)

    def test_failed_import_batch_reloads_persisted_state_and_reports_errors(self):
        from contextlib import contextmanager
        from qbt.catalog import CatalogError
        catalog = self.panel._catalog
        assert catalog is not None
        before = catalog.list_records()
        original_batch = catalog.batch

        @contextmanager
        def failed_commit():
            with original_batch():
                yield catalog
                raise CatalogError("fallo de confirmación simulado")

        with mock.patch.object(catalog, "batch", failed_commit), \
                mock.patch.object(self.panel, "_log_import") as log:
            self.panel.import_files(self.make_torrents())
        self.assertEqual(catalog.list_records(), before)
        self.assertEqual(self.panel._records, before)
        self.panel._summary()
        self.assertIn("confirmación", self.panel.status_label.text())
        self.assertEqual(len(log.call_args_list), 12)
        self.assertTrue(all(call.args[1] == "error" for call in log.call_args_list))

    def test_warning_preparation_serializes_each_candidate_only_once(self):
        import qbt.local_review as review
        self.panel._warning_snapshot = None
        with mock.patch.object(review, "asdict", wraps=review.asdict) as serialize:
            self.panel._render()
            self.assertLessEqual(serialize.call_count, len(self.panel._records))

    def test_history_and_remote_lookup_cost_is_linear_in_visible_rows(self):
        panel = self.panel
        assert panel._catalog is not None
        records = panel._catalog.list_records()
        for record in records:
            panel._catalog.record_send(record, self.server, "2026-01-01T12:00:00Z", "ok")
        panel.set_remote_torrents([
            {"hash": r.info_hash_v1, "name": r.title} for r in records
        ])
        import qbt.local_review as review
        with mock.patch.object(review, "identities_match", wraps=review.identities_match) as compare:
            panel.search_edit.setText("DEMO")
            self.assertLessEqual(compare.call_count, len(records) * 2)
        self.assertTrue(all(panel.status(r) == "Enviado · presente" for r in records))

    def test_marking_does_not_recreate_other_rows_or_recalculate_warnings(self):
        panel = self.panel
        table = panel.table
        combo = table.cellWidget(1, 5)
        with mock.patch.object(panel, "_warnings", wraps=panel._warnings) as warnings:
            item = table.item(0, 7)
            assert item is not None and panel._catalog is not None
            item.setCheckState(Qt.CheckState.Unchecked)
            self.assertIs(table.cellWidget(1, 5), combo)
            self.assertEqual(warnings.call_count, 0)
        self.assertFalse(panel._catalog.list_records()[0].included)


if __name__ == "__main__":
    unittest.main()
