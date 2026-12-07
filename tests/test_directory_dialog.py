import os
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QCheckBox, QGroupBox, QHeaderView

from qbt.config import DIRECTORY_KINDS, DirectoryConfig
from qbt.directory_dialog import DirectoryConfigDialog

SERVER = "http://servidor:8080"


def make_dialog(directories, **kwargs):
    return DirectoryConfigDialog(list(directories), **kwargs)


def row_check(dialog, row):
    widget = dialog.table.cellWidget(row, 2)
    if isinstance(widget, QCheckBox):
        return widget
    check = widget.findChild(QCheckBox) if widget is not None else None
    assert isinstance(check, QCheckBox), f"la fila {row} no tiene casilla"
    return check


class DirectoryDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_hint_contains_the_configured_directory_instructions(self):
        from PySide6.QtWidgets import QLabel

        dialog = make_dialog([])
        expected = (
            '- El botón "Añadir" y ejecutar doble clic sobre una ruta abre el navegador.\n'
            '- Utilizar rutas absolutas: "/mnt/descargas/series" o "C:\\Users\\Javier\\Downloads"\n'
            '- Definir para cada ruta el tipo de archivo que almacenará.\n'
            '- Definir para cada ruta la opción "Subcarpeta" para organizar archivos relacionados (Series).'
        )

        self.assertIn(expected, [label.text() for label in dialog.findChildren(QLabel)])

    def test_subfolder_checkbox_is_centered_in_its_cell(self):
        dialog = make_dialog([DirectoryConfig("/mnt/series", "Serie", SERVER, True)], server=SERVER)
        dialog.show()
        self.app.processEvents()

        cell = dialog.table.cellWidget(0, 2)
        self.assertIsNotNone(cell)
        self.assertNotIsInstance(cell, QCheckBox)
        check = row_check(dialog, 0)
        self.assertAlmostEqual(
            check.geometry().center().x(),
            cell.rect().center().x(),
            delta=1,
        )

    def test_table_shows_no_initial_horizontal_scroll(self):
        dialog = make_dialog(
            [
                DirectoryConfig("/mnt/descargas/series", "Serie", SERVER, True),
                DirectoryConfig("/mnt/descargas/peliculas", "Película", SERVER, False),
            ],
            server=SERVER,
        )
        dialog.show()
        self.app.processEvents()

        scroll = dialog.table.horizontalScrollBar()
        self.assertEqual(scroll.maximum(), 0)
        self.assertFalse(scroll.isVisible())

    def test_columns_remain_interactively_resizable(self):
        dialog = make_dialog([], server=SERVER)
        header = dialog.table.horizontalHeader()
        for column in range(3):
            self.assertEqual(header.sectionResizeMode(column), QHeaderView.ResizeMode.Interactive)

    def test_rows_show_path_kind_and_subfolder_checkbox(self):
        dialog = make_dialog(
            [
                DirectoryConfig("/mnt/pelis", "Película", SERVER, True),
                DirectoryConfig("/mnt/series", "Serie", SERVER, False),
            ],
            server=SERVER,
        )

        self.assertEqual(dialog.table.columnCount(), 3)
        headers = [
            dialog.table.horizontalHeaderItem(column).text()
            for column in range(dialog.table.columnCount())
        ]
        self.assertEqual(headers, ["Ruta", "Tipo", "Subcarpeta"])

        self.assertEqual(dialog.table.item(0, 0).text(), "/mnt/pelis")
        self.assertEqual(dialog.table.cellWidget(0, 1).currentText(), "Película")
        self.assertTrue(row_check(dialog, 0).isChecked())

        self.assertEqual(dialog.table.item(1, 0).text(), "/mnt/series")
        self.assertEqual(dialog.table.cellWidget(1, 1).currentText(), "Serie")
        self.assertFalse(row_check(dialog, 1).isChecked())

    def test_two_directories_with_same_kind_keep_independent_states(self):
        directories = [
            DirectoryConfig("/mnt/pelis-a", "Película", SERVER, True),
            DirectoryConfig("/mnt/pelis-b", "Película", SERVER, False),
        ]
        dialog = make_dialog(directories, server=SERVER)

        self.assertEqual(dialog.table.cellWidget(0, 1).currentText(), "Película")
        self.assertEqual(dialog.table.cellWidget(1, 1).currentText(), "Película")
        self.assertTrue(row_check(dialog, 0).isChecked())
        self.assertFalse(row_check(dialog, 1).isChecked())

        dialog._accept()

        self.assertEqual(dialog.directories(), directories)

    def test_editing_kind_and_path_keeps_subfolder_state(self):
        dialog = make_dialog(
            [DirectoryConfig("/mnt/origen", "Película", SERVER, True)],
            server=SERVER,
        )

        dialog.table.cellWidget(0, 1).setCurrentText("Serie")
        dialog.table.item(0, 0).setText("/mnt/destino")

        self.assertTrue(row_check(dialog, 0).isChecked())
        dialog._accept()

        self.assertEqual(
            dialog.directories(),
            [DirectoryConfig("/mnt/destino", "Serie", SERVER, True)],
        )

    def test_toggling_one_row_does_not_change_rows_of_the_same_kind(self):
        dialog = make_dialog(
            [
                DirectoryConfig("/mnt/a", "Libro", SERVER, True),
                DirectoryConfig("/mnt/b", "Libro", SERVER, True),
            ],
            server=SERVER,
        )

        row_check(dialog, 0).setChecked(False)

        self.assertFalse(row_check(dialog, 0).isChecked())
        self.assertTrue(row_check(dialog, 1).isChecked())
        dialog._accept()
        self.assertEqual(
            dialog.directories(),
            [
                DirectoryConfig("/mnt/a", "Libro", SERVER, False),
                DirectoryConfig("/mnt/b", "Libro", SERVER, True),
            ],
        )

    def test_new_rows_are_added_unchecked(self):
        dialog = make_dialog(
            [DirectoryConfig("/mnt/a", "Película", SERVER, True)],
            server=SERVER,
        )

        dialog._add_row()

        self.assertEqual(dialog.table.rowCount(), 2)
        self.assertEqual(row_check(dialog, 1).isChecked(), False)
        self.assertEqual(dialog.table.item(1, 0).text(), "")

    def test_new_rows_from_browser_are_added_unchecked(self):
        dialog = make_dialog(
            [DirectoryConfig("/mnt/a", "Película", SERVER, True)],
            server=SERVER,
            browser_opener=lambda _initial: "/mnt/nueva",
        )

        dialog._add_row()

        self.assertEqual(dialog.table.item(1, 0).text(), "/mnt/nueva")
        self.assertFalse(row_check(dialog, 1).isChecked())
        dialog._accept()
        self.assertEqual(
            dialog.directories(),
            [
                DirectoryConfig("/mnt/a", "Película", SERVER, True),
                DirectoryConfig("/mnt/nueva", DIRECTORY_KINDS[0], SERVER, False),
            ],
        )

    def test_removing_a_row_keeps_the_state_of_the_others(self):
        dialog = make_dialog(
            [
                DirectoryConfig("/mnt/a", "Película", SERVER, True),
                DirectoryConfig("/mnt/b", "Película", SERVER, False),
                DirectoryConfig("/mnt/c", "Película", SERVER, True),
            ],
            server=SERVER,
        )

        dialog.table.selectRow(1)
        dialog._remove_rows()
        dialog._accept()

        self.assertEqual(
            dialog.directories(),
            [
                DirectoryConfig("/mnt/a", "Película", SERVER, True),
                DirectoryConfig("/mnt/c", "Película", SERVER, True),
            ],
        )

    def test_legacy_per_kind_block_is_gone(self):
        dialog = make_dialog(
            [DirectoryConfig("/mnt/a", "Película", SERVER, True)], server=SERVER
        )

        self.assertFalse(hasattr(dialog, "subfolder_checks"))
        titles = [box.title() for box in dialog.findChildren(QGroupBox)]
        self.assertNotIn("Subcarpeta propia por tipo", titles)
        labeled = {check.text() for check in dialog.findChildren(QCheckBox) if check.text()}
        self.assertFalse(labeled & set(DIRECTORY_KINDS))

    def test_accept_does_not_return_separate_global_preferences(self):
        dialog = make_dialog(
            [DirectoryConfig("/mnt/a", "Película", SERVER, True)], server=SERVER
        )
        dialog._accept()

        self.assertIsNotNone(dialog.directories())
        self.assertIsNone(dialog.subfolder_preferences())

    def test_explicit_server_is_normalized_and_applied_to_every_row(self):
        dialog = make_dialog(
            [DirectoryConfig("/mnt/a", "Película", "http://otro:8080", True)],
            server="  http://servidor:8080/  ",
            subfolders=(),
        )

        dialog._accept()

        self.assertEqual(
            dialog.directories(),
            [DirectoryConfig("/mnt/a", "Película", SERVER, True)],
        )

    def test_cancel_exposes_no_results(self):
        dialog = make_dialog(
            [DirectoryConfig("/mnt/a", "Película", SERVER, True)], server=SERVER
        )
        dialog.reject()

        self.assertIsNone(dialog.directories())
        self.assertIsNone(dialog.subfolder_preferences())

    def test_invalid_directory_keeps_results_unset(self):
        dialog = make_dialog(
            [DirectoryConfig("relativa", "Película", SERVER, True)], server=SERVER
        )

        with mock.patch("qbt.directory_dialog.QMessageBox.warning") as warning:
            dialog._accept()

        self.assertIsNone(dialog.directories())
        self.assertIsNone(dialog.subfolder_preferences())
        self.assertEqual(warning.call_count, 1)

    def test_empty_list_is_accepted(self):
        dialog = make_dialog([], server=SERVER)

        dialog._accept()

        self.assertEqual(dialog.directories(), [])


if __name__ == "__main__":
    unittest.main()
