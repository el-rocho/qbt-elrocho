"""Orden de incorporación de la revisión local mediante una columna numérica.

La columna «Orden» es solo de vista: el número procede del orden de alta del
catálogo y viaja con el registro al ordenar, sin sustituir su identidad.
"""

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QApplication

from qbt.app import MainWindow
from qbt.config import AppConfig, DirectoryConfig, save as save_config
from qbt.local_review import TYPE_FILTER_MOVIES

DEFAULT_PATHS = ("/library/movies", "/library/series", "/library/books")


def make_torrent(path: Path, name: str = "DEMO Serie", byte: bytes = b"a") -> bytes:
    encoded = name.encode("utf-8")
    info = (b"d6:lengthi1e4:name" + str(len(encoded)).encode() + b":" + encoded
            + b"12:piece lengthi16384e6:pieces20:" + byte * 20 + b"e")
    content = b"d4:info" + info + b"e"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return content


class LocalOrderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.windows = []
        save_config(AppConfig(directories=tuple(
            DirectoryConfig(path, kind) for path, kind in
            zip(DEFAULT_PATHS, ("Película", "Serie", "Libro"))
        ), connection_mode="local"), self.root / "widths.json")

    def window(self):
        settings = QSettings(str(self.root / "widths.ini"), QSettings.Format.IniFormat)
        result = MainWindow(settings=settings, catalog_path=self.root / "review.sqlite3")
        self.windows.append(result)
        return result

    def tearDown(self):
        for window in self.windows:
            window.close()
            window.deleteLater()
        QApplication.processEvents()

    def import_numbered(self, count: int) -> list[Path]:
        sources = []
        for index in range(1, count + 1):
            source = self.root / f"Pelicula.{index:03d}.(2024).1080p.torrent"
            make_torrent(source, f"Pelicula {index:03d} (2024) 1080p",
                         byte=bytes([index]))
            sources.append(source)
        window = self.window()
        window.import_files([str(source) for source in sources])
        return [Path(str(source.resolve())) for source in sources]

    def order_texts(self, table):
        return [table.item(row, 9).text() for row in range(table.rowCount())]

    def test_order_column_is_first_visible_without_row_numbers(self):
        window = self.window()
        table = window.local_table
        window.show()
        QApplication.processEvents()
        header = table.horizontalHeader()
        self.assertTrue(table.verticalHeader().isHidden())
        self.assertEqual(header.logicalIndex(0), 9)
        self.assertEqual(table.horizontalHeaderItem(9).text(), "Nº")
        self.assertLessEqual(header.sectionSize(9), 70)

    def test_last_column_is_a_numeric_incorporation_order(self):
        sources = self.import_numbered(3)
        table = self.window().local_table

        self.assertEqual(table.columnCount(), 10)
        self.assertEqual(table.horizontalHeaderItem(9).text(), "Nº")
        self.assertEqual(self.order_texts(table), ["1", "2", "3"])
        for row, source in enumerate(sources):
            self.assertEqual(table.item(row, 9).data(Qt.ItemDataRole.UserRole),
                             str(source))
            self.assertFalse(table.item(row, 9).flags() & Qt.ItemIsEditable)

    def test_order_column_sorts_numerically_in_both_directions(self):
        self.import_numbered(12)
        table = self.window().local_table

        table.sortItems(9, Qt.SortOrder.DescendingOrder)
        QApplication.processEvents()
        self.assertEqual(self.order_texts(table),
                         [str(value) for value in range(12, 0, -1)])

        table.sortItems(9, Qt.SortOrder.AscendingOrder)
        QApplication.processEvents()
        self.assertEqual(self.order_texts(table),
                         [str(value) for value in range(1, 13)])

    def test_sorting_by_order_restores_incorporation_order_with_identity(self):
        zeta = self.root / "zeta.torrent"
        alfa = self.root / "alfa.torrent"
        make_torrent(zeta, "Zeta")
        make_torrent(alfa, "Alfa", byte=b"b")
        window = self.window()
        window.import_files([str(zeta), str(alfa)])
        table = window.local_table
        group = window.local_group
        zeta_source = str(zeta.resolve())
        alfa_source = str(alfa.resolve())

        table.sortItems(0, Qt.SortOrder.AscendingOrder)
        QApplication.processEvents()
        self.assertEqual([table.item(row, 0).toolTip() for row in range(2)],
                         [alfa_source, zeta_source])

        table.sortItems(9, Qt.SortOrder.AscendingOrder)
        QApplication.processEvents()
        self.assertEqual([table.item(row, 9).text() for row in range(2)],
                         ["1", "2"])
        self.assertEqual([table.item(row, 0).toolTip() for row in range(2)],
                         [zeta_source, alfa_source])
        for row in range(2):
            source = table.item(row, 9).data(Qt.ItemDataRole.UserRole)
            self.assertEqual(source, table.item(row, 0).toolTip())

        # Editar tras ordenar por «Orden» sigue alcanzando el registro real.
        alfa_row = next(row for row in range(2)
                        if table.item(row, 9).data(Qt.ItemDataRole.UserRole)
                        == alfa_source)
        table.item(alfa_row, 2).setText("Título corregido")
        records = {record.source: record for record in group._records}
        self.assertEqual(records[alfa_source].title, "Título corregido")
        self.assertEqual(records[zeta_source].title, "zeta")
        # El redibujado tras editar conserva el orden y la identidad de cada
        # fila; no renumera por el orden visual en que quedaron las celdas.
        self.assertEqual(self.order_texts(table), ["1", "2"])
        self.assertEqual([table.item(row, 0).toolTip() for row in range(2)],
                         [zeta_source, alfa_source])

    def test_order_number_survives_reopening_the_catalog(self):
        sources = self.import_numbered(3)
        first = self.windows[0]
        first.close()
        first.deleteLater()
        QApplication.processEvents()

        table = self.window().local_table
        self.assertEqual(self.order_texts(table), ["1", "2", "3"])
        self.assertEqual([table.item(row, 0).toolTip() for row in range(3)],
                         [str(source) for source in sources])

    def test_order_number_is_stable_when_a_view_filter_hides_rows(self):
        movie = self.root / "Pelicula.Uno.(2024).1080p.torrent"
        series = self.root / "Serie.Dos.S01E01.torrent"
        second_movie = self.root / "Pelicula.Tres.(2024).1080p.torrent"
        make_torrent(movie, "Pelicula Uno (2024) 1080p", byte=b"a")
        make_torrent(series, "Serie Dos S01E01", byte=b"b")
        make_torrent(second_movie, "Pelicula Tres (2024) 1080p", byte=b"c")
        window = self.window()
        window.import_files([str(movie), str(series), str(second_movie)])
        table = window.local_table
        group = window.local_group

        group.type_filter.setCurrentText(TYPE_FILTER_MOVIES)
        QApplication.processEvents()

        visible = [table.item(row, 0).toolTip() for row in range(table.rowCount())]
        self.assertEqual(visible, [str(movie.resolve()), str(second_movie.resolve())])
        # El número identifica la incorporación, no la posición en la vista:
        # ocultar la serie no renumera las películas.
        self.assertEqual(self.order_texts(table), ["1", "3"])


if __name__ == "__main__":
    unittest.main()
