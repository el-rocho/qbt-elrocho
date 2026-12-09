"""Ciclo de eventos real, filas y propiedad de editores; catálogo sintético RAM."""

import os
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication, QComboBox
from shiboken6 import isValid

from qbt.app import _HistoryAwareReviewPanel
from qbt.catalog import LocalRecord
from qbt.local_review import TYPE_FILTER_ALL, TYPE_FILTER_SERIES


class CatalogWidgetLifetimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.server = "http://synthetic-a.invalid"
        self.panel = _HistoryAwareReviewPanel(
            None, lambda: [], lambda: {}, ":memory:", server=lambda: self.server,
        )
        self.addCleanup(self.dispose)
        self.errors = []
        hook = mock.patch.object(sys, "excepthook", side_effect=lambda *args: self.errors.append(args))
        hook.start()
        self.addCleanup(hook.stop)

    def dispose(self):
        if isValid(self.panel):
            self.panel.close_catalog()
            self.panel.close()
            self.panel.deleteLater()
            self.events()

    @staticmethod
    def events():
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()

    def seed(self, size):
        for number in range(size):
            name = "Nocturno" if number < 7 else "Demo"
            self.panel._save(LocalRecord(
                str(Path("synthetic") / f"{name} {number:04d}.torrent"),
                f"{number + 1:040x}", None,
                "Serie" if number < 7 or number % 2 else "Libro",
                f"Obra {number}", 1, None, "manual", f"/demo/{number}", True,
                server=self.server,
            ))
        self.panel._render()
        self.events()

    def assert_view(self, expected, total):
        self.events()
        self.assertEqual(self.errors, [], "Excepción silenciada por una señal Qt")
        table = self.panel.table
        self.assertEqual(table.rowCount(), len(expected))
        self.assertEqual(self.panel.count_label.text(), f"Mostrando {len(expected)} de {total}")
        actual = []
        for row in range(table.rowCount()):
            item = table.item(row, 0)
            assert item is not None
            source = item.data(Qt.ItemDataRole.UserRole)
            actual.append(source)
            self.assertFalse(table.isRowHidden(row))
            record = expected[source]
            for column, value in ((1, record.kind), (5, record.destination)):
                combo = table.cellWidget(row, column)
                self.assertIsInstance(combo, QComboBox)
                assert isinstance(combo, QComboBox)
                self.assertTrue(isValid(combo))
                self.assertEqual(combo.currentText(), value)
                self.assertFalse(combo.isHidden())
        self.assertEqual(set(actual), set(expected))
        self.assertEqual(len(actual), len(set(actual)))

    def test_nocturno_narrow_broaden_clear_806_rows_and_unchanged_catalog(self):
        self.seed(806)
        catalog = self.panel._catalog
        assert catalog is not None
        original = catalog.list_records()
        catalog.record_send(original[0], self.server, "2026-01-01T00:00:00+00:00", "ok")
        history = catalog.list_sends()
        self.panel._render()
        for column, order in ((0, Qt.SortOrder.AscendingOrder),
                              (9, Qt.SortOrder.DescendingOrder)):
            self.panel.table.sortItems(column, order)
            for text in ("nocturno", "noctur", "", "sin coincidencias", "nocturno", ""):
                self.panel.search_edit.setText(text)
                expected = {r.source: r for r in original if text in Path(r.source).name.casefold()}
                self.assert_view(expected, 806)
            self.assertEqual(self.panel.table.horizontalHeader().sortIndicatorSection(), column)
            self.assertEqual(self.panel.table.horizontalHeader().sortIndicatorOrder(), order)
        self.assertEqual(catalog.list_records(), original)
        self.assertEqual(catalog.list_sends(), history)

    def test_clear_search_preserves_type_filter(self):
        self.seed(24)
        self.panel.type_filter.setCurrentText(TYPE_FILTER_SERIES)
        self.panel.search_edit.setText("nocturno")
        self.events()
        self.panel.search_clear_button.click()
        expected = {r.source: r for r in self.panel._records if r.kind == "Serie"}
        self.assert_view(expected, 24)
        self.panel.type_filter.setCurrentText(TYPE_FILTER_ALL)
        self.assert_view({r.source: r for r in self.panel._records}, 24)

    def test_server_change_disposes_hidden_combos_without_crossing_records(self):
        self.seed(24)
        original_server = self.server
        self.panel.search_edit.setText("nocturno")
        cached = [combo for pair in self.panel._combo_cache.values() for combo in pair]
        self.events()
        self.assertTrue(cached)
        self.assertTrue(all(isValid(combo) for combo in cached))
        self.server = "http://synthetic-b.invalid"
        other = replace(self.panel._records[0], server=self.server, destination="/other")
        self.panel._save(other)
        self.panel._render()
        self.events()
        self.assertFalse(any(isValid(combo) for combo in cached))
        self.assertEqual(self.panel.table.rowCount(), 1)
        combo = self.panel.table.cellWidget(0, 5)
        assert isinstance(combo, QComboBox)
        self.assertEqual(combo.currentText(), "/other")
        self.server = original_server
        self.panel.search_clear_button.click()
        self.events()
        self.assertEqual(self.panel.table.rowCount(), 24)
        self.assertEqual(self.errors, [])

    def test_removing_hidden_record_disposes_its_cached_combos(self):
        self.seed(24)
        self.panel.search_edit.setText("nocturno")
        self.events()
        key, pair = next(iter(self.panel._combo_cache.items()))
        catalog = self.panel._catalog
        assert catalog is not None
        catalog.delete(source=key[1], server=key[0])
        self.panel._records = catalog.list_records()
        self.panel._render()
        self.events()
        self.assertNotIn(key, self.panel._combo_cache)
        self.assertFalse(any(isValid(combo) for combo in pair))
        self.panel.search_clear_button.click()
        self.assert_view({r.source: r for r in self.panel._records}, 23)

    def test_close_releases_visible_and_cached_combos(self):
        self.seed(24)
        combos = [self.panel.table.cellWidget(row, column)
                  for row in range(24) for column in (1, 5)]
        self.panel.search_edit.setText("nocturno")
        self.events()
        self.panel.close_catalog()
        self.panel.close()
        self.panel.deleteLater()
        self.events()
        self.assertFalse(any(isValid(combo) for combo in combos))
