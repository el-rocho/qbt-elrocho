"""Pruebas de los filtros de la revisión local y del orden de columnas.

Cubren solo la vista: filtros combinables de Estado, Tipo y fecha del último
envío correcto, contador visibles/total, casilla «Incluir» centrada y el
alcance de las acciones cuando hay filas ocultas.
"""

import os
import tempfile
import unittest
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QAbstractItemView, QMessageBox

from qbt.app import MainWindow
from qbt.config import AppConfig, DirectoryConfig, save as save_config
from qbt.local_review import (
    CenteredCheckDelegate,
    DATE_FILTER_7,
    DATE_FILTER_30,
    DATE_FILTER_365,
    DATE_FILTER_ALL,
    DATE_FILTERS,
    STATUS_FILTER_ALL,
    STATUS_FILTER_PENDING,
    STATUS_FILTER_PRESENT,
    STATUS_FILTER_SENT_ABSENT,
    STATUS_FILTER_SENT_ALL,
    STATUS_FILTER_SENT_PRESENT,
    STATUS_FILTER_SENT_UNCHECKED,
    STATUS_FILTERS,
    TYPE_FILTERS,
    TYPE_FILTER_ALL,
    TYPE_FILTER_BOOKS,
    TYPE_FILTER_MOVIES,
    TYPE_FILTER_OTHER,
    TYPE_FILTER_SERIES,
)

DEFAULT_PATHS = ("/library/movies", "/library/series", "/library/books")
SERVER = "http://servidor-a"


def make_torrent(path: Path, name: str = "DEMO Serie", byte: bytes = b"a") -> bytes:
    encoded = name.encode("utf-8")
    info = (b"d6:lengthi1e4:name" + str(len(encoded)).encode() + b":" + encoded
            + b"12:piece lengthi16384e6:pieces20:" + byte * 20 + b"e")
    content = b"d4:info" + info + b"e"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return content


def iso_days_ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def local_timezone():
    """Zona local del sistema, la misma que usa ``astimezone()``.

    Se resuelve el enlace de ``/etc/localtime`` para conservar los cambios de
    horario; si no se puede, se usa el desplazamiento actual.
    """
    try:
        zone = Path("/etc/localtime").resolve().relative_to("/usr/share/zoneinfo")
        return ZoneInfo(str(zone))
    except (OSError, ValueError):
        return datetime.now().astimezone().tzinfo


LOCAL_TZ = local_timezone()


def iso_local_day(days: int, hour: int = 12, minute: int = 0) -> str:
    """Instante UTC de una hora local de hace ``days`` días naturales.

    Los bordes se prueban a medianoche y a las 23:59 locales para fijar que el
    filtro cuenta días del calendario y no una ventana móvil de 24 horas.
    """
    day = datetime.now(LOCAL_TZ).date() - timedelta(days=days)
    return (
        datetime.combine(day, time(hour, minute))
        .replace(tzinfo=LOCAL_TZ)
        .astimezone(timezone.utc)
        .isoformat()
    )


class LocalFilterTests(unittest.TestCase):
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

    def tearDown(self):
        for window in self.windows:
            window.close()
            window.deleteLater()
        QApplication.processEvents()

    def window(self, connect: bool = True):
        settings = QSettings(str(self.root / "widths.ini"), QSettings.Format.IniFormat)
        result = MainWindow(settings=settings, catalog_path=self.root / "review.sqlite3")
        self.windows.append(result)
        if connect:
            result.url_edit.setText(SERVER)
        return result

    # --- utilidades de la vista -----------------------------------------

    @staticmethod
    def visible_names(window) -> list[str]:
        table = window.local_table
        names = []
        for row in range(table.rowCount()):
            item = table.item(row, 0)
            source = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
            names.append(Path(source).name if isinstance(source, str) else "")
        return names

    def five_state_window(self):
        """Una fila por estado visible: pendiente, presente, enviado presente,
        enviado ausente y enviado sin comprobar."""
        labels = ["a_pendiente", "b_presente", "c_enviado_presente",
                  "d_enviado_ausente", "e_enviado_sin_comprobar"]
        names = [f"{label}.S0{index}E01.torrent"
                 for index, label in enumerate(labels, start=1)]
        files = {}
        for index, name in enumerate(names):
            path = self.root / name
            # Todas las filas son series: así el filtro de tipo no interfiere y
            # el filtro combinado se puede comprobar con un solo tipo.
            make_torrent(path, f"DEMO Serie S0{index + 1}E01", byte=bytes([97 + index]))
            files[name] = path
        window = self.window()
        window.import_files([str(path) for path in files.values()])
        group = window.local_group
        records = {Path(record.source).name: record for record in group._records}
        catalog = group._catalog
        catalog.record_send(records[names[2]], SERVER, iso_days_ago(2), "ok")
        catalog.record_send(records[names[3]], SERVER, iso_days_ago(2), "ok")
        group.refresh()
        window._fill_torrents([
            {"name": "DEMO 1", "hash": records[names[1]].info_hash_v1},
            {"name": "DEMO 2", "hash": records[names[2]].info_hash_v1},
        ])
        group.record_send(records[names[4]], SERVER, iso_days_ago(1), "ok")
        return window, records, names

    # --- orden y centrado ------------------------------------------------

    def test_status_column_sits_between_destination_and_include(self):
        window = self.window()
        headers = [window.local_table.horizontalHeaderItem(i).text()
                   for i in range(window.local_table.columnCount())]
        self.assertEqual(headers, ["Archivo", "Tipo", "Título", "Temporada", "Confianza",
                                   "Destino", "Estado", "Incluir", "Avisos", "Nº"])
        self.assertEqual(window.local_table.itemDelegateForColumn(7).__class__,
                         CenteredCheckDelegate)

    def test_include_checkbox_is_drawn_centred_in_its_cell(self):
        path = self.root / "centrada.torrent"
        make_torrent(path)
        window = self.window()
        window.import_files([str(path)])
        window.show()
        QApplication.processEvents()
        table = window.local_table
        table.clearSelection()
        item = table.item(0, 7)
        assert item is not None
        self.assertEqual(item.checkState(), Qt.Checked)
        # «Incluir» es la penúltima columna: asegúrate de que está a la vista
        # antes de capturar su celda (la tabla puede tener desplazamiento).
        table.scrollToItem(item, QAbstractItemView.ScrollHint.PositionAtCenter)
        QApplication.processEvents()
        rect = table.visualItemRect(item)
        self.assertGreater(rect.width(), 40)
        image = table.viewport().grab(rect).toImage()
        background = image.pixelColor(2, 2)
        columns = []
        for x in range(image.width()):
            for y in range(image.height()):
                color = image.pixelColor(x, y)
                difference = (abs(color.red() - background.red())
                              + abs(color.green() - background.green())
                              + abs(color.blue() - background.blue()))
                if difference > 60:
                    columns.append(x)
                    break
        self.assertTrue(columns, "no se pintó la casilla de Incluir")
        centre = (min(columns) + max(columns)) / 2
        self.assertLess(abs(centre - image.width() / 2), image.width() * 0.2,
                        f"casilla descentrada: {sorted(set(columns))}")

    @staticmethod
    def dark_pixels(image) -> int:
        """Píxeles claramente oscuros: la marca de la casilla, no su borde."""
        return sum(
            1
            for y in range(image.height())
            for x in range(image.width())
            if sum((
                image.pixelColor(x, y).red(),
                image.pixelColor(x, y).green(),
                image.pixelColor(x, y).blue(),
            )) < 300
        )

    def test_include_checkbox_paints_checked_and_unchecked_states(self):
        """La prueba gráfica debe distinguir marcada de desmarcada.

        Centrar la casilla no basta: con Fusion el estilo decide qué dibujar
        por ``State_On``/``State_Off``, no por ``checkState``. Esta prueba
        captura los dos estados reales y compara los píxeles del indicador.
        """
        app = QApplication.instance()
        previous_style = app.style().objectName()
        app.setStyle("Fusion")
        try:
            window, table = self._include_window(count=2)
            group = window.local_group
            group._change(str(self.root / "demo2.torrent"), included=False)
            table.clearSelection()
            table.scrollToItem(table.item(0, 7),
                               QAbstractItemView.ScrollHint.PositionAtCenter)
            QApplication.processEvents()

            def cell_image(name: str):
                row = next(
                    row for row in range(table.rowCount())
                    if Path(table.item(row, 0).data(Qt.ItemDataRole.UserRole)).name == name
                )
                item = table.item(row, 7)
                rect = table.visualItemRect(item)
                self.assertTrue(rect.isValid() and not rect.isEmpty())
                return item, table.viewport().grab(rect).toImage()

            marked_item, marked = cell_image("demo1.torrent")
            unmarked_item, unmarked = cell_image("demo2.torrent")
            self.assertEqual(marked_item.checkState(), Qt.Checked)
            self.assertEqual(unmarked_item.checkState(), Qt.Unchecked)
            marked_dark = self.dark_pixels(marked)
            unmarked_dark = self.dark_pixels(unmarked)
            self.assertGreaterEqual(
                marked_dark, 10,
                f"la casilla marcada no dibuja la marca: {marked_dark} píxeles oscuros",
            )
            self.assertLessEqual(
                unmarked_dark, 2,
                f"la casilla desmarcada parece marcada: {unmarked_dark} píxeles oscuros",
            )
            differing = sum(
                1
                for y in range(min(marked.height(), unmarked.height()))
                for x in range(min(marked.width(), unmarked.width()))
                if marked.pixel(x, y) != unmarked.pixel(x, y)
            )
            self.assertGreater(differing, 20,
                               "marcada y desmarcada se pintan casi iguales")

            # El dibujo sigue al modelo en ambos sentidos: al volver a marcarla
            # reaparece la marca, sin quedar fijado el estado anterior.
            group._change(str(self.root / "demo2.torrent"), included=True)
            QApplication.processEvents()
            remarked_item, remarked = cell_image("demo2.torrent")
            self.assertEqual(remarked_item.checkState(), Qt.Checked)
            self.assertGreaterEqual(self.dark_pixels(remarked), 10)
        finally:
            app.setStyle(previous_style)

    def _include_window(self, count: int = 1):
        window = self.window()
        paths = []
        for index in range(1, count + 1):
            path = self.root / f"demo{index}.torrent"
            make_torrent(path, f"DEMO Serie S0{index}E01", byte=bytes([96 + index]))
            paths.append(str(path))
        window.import_files(paths)
        window.show()
        QApplication.processEvents()
        table = window.local_table
        table.clearSelection()
        table.scrollToItem(table.item(0, 7),
                           QAbstractItemView.ScrollHint.PositionAtCenter)
        QApplication.processEvents()
        return window, table

    def test_click_on_centred_checkbox_toggles_include(self):
        window, table = self._include_window()
        item = table.item(0, 7)
        self.assertEqual(item.checkState(), Qt.Checked)
        # Gesto real donde se pinta la casilla: el centro de su celda.
        QTest.mouseClick(table.viewport(), Qt.LeftButton, Qt.NoModifier,
                         table.visualItemRect(item).center())
        QApplication.processEvents()
        self.assertEqual(table.item(0, 7).checkState(), Qt.Unchecked)
        record = next(r for r in window.local_group._records
                      if r.source == str(self.root / "demo1.torrent"))
        self.assertFalse(record.included)
        # Y vuelve a marcarla: el fallo era solo del área de clic.
        QTest.mouseClick(table.viewport(), Qt.LeftButton, Qt.NoModifier,
                         table.visualItemRect(table.item(0, 7)).center())
        QApplication.processEvents()
        self.assertEqual(table.item(0, 7).checkState(), Qt.Checked)

    def test_click_outside_the_centred_checkbox_does_not_toggle(self):
        window, table = self._include_window()
        item = table.item(0, 7)
        self.assertEqual(item.checkState(), Qt.Checked)
        rect = table.visualItemRect(item)
        # Borde izquierdo de la celda: zona invisible donde el estilo nativo
        # colocaba su indicador. Ya no debe activar la casilla.
        QTest.mouseClick(table.viewport(), Qt.LeftButton, Qt.NoModifier,
                         QPoint(rect.left() + 2, rect.center().y()))
        QApplication.processEvents()
        self.assertEqual(table.item(0, 7).checkState(), Qt.Checked)
        record = next(r for r in window.local_group._records
                      if r.source == str(self.root / "demo1.torrent"))
        self.assertTrue(record.included)
        # El clic sigue seleccionando la fila como cualquier otra celda.
        self.assertTrue(table.item(0, 7).isSelected())

    def test_space_key_toggles_include_of_the_current_row(self):
        window, table = self._include_window()
        table.setCurrentCell(0, 7)
        QTest.keyClick(table, Qt.Key_Space)
        QApplication.processEvents()
        self.assertEqual(table.item(0, 7).checkState(), Qt.Unchecked)
        record = next(r for r in window.local_group._records
                      if r.source == str(self.root / "demo1.torrent"))
        self.assertFalse(record.included)
        QTest.keyClick(table, Qt.Key_Space)
        QApplication.processEvents()
        self.assertEqual(table.item(0, 7).checkState(), Qt.Checked)

    def test_include_column_sorts_by_check_state(self):
        window, table = self._include_window(count=3)
        group = window.local_group
        middle = str(self.root / "demo2.torrent")
        group._change(middle, included=False)
        QApplication.processEvents()
        self.assertEqual(
            [table.item(row, 7).checkState() for row in range(3)],
            [Qt.Checked, Qt.Unchecked, Qt.Checked],
        )
        table.sortItems(7, Qt.SortOrder.AscendingOrder)
        QApplication.processEvents()
        self.assertEqual(
            [table.item(row, 7).checkState() for row in range(3)],
            [Qt.Unchecked, Qt.Checked, Qt.Checked],
        )
        table.sortItems(7, Qt.SortOrder.DescendingOrder)
        QApplication.processEvents()
        self.assertEqual(
            [table.item(row, 7).checkState() for row in range(3)],
            [Qt.Checked, Qt.Checked, Qt.Unchecked],
        )
        # La casilla sigue viajando con su registro: cada fuente conserva su
        # estado real, no el de la posición que ocupó antes de ordenar.
        records = {record.source: record for record in group._records}
        for row in range(3):
            source = table.item(row, 0).data(Qt.ItemDataRole.UserRole)
            self.assertEqual(records[source].included,
                             table.item(row, 7).checkState() == Qt.Checked,
                             source)


    def test_search_filters_filenames_and_destinations_and_clears(self):
        first = self.root / "Alfa.torrent"
        second = self.root / "Beta.torrent"
        make_torrent(first, "Demo Uno", byte=b"a")
        make_torrent(second, "Demo Dos", byte=b"b")
        window = self.window()
        window.import_files([str(first), str(second)])
        group = window.local_group
        group._change(str(second), destination="/library/series/Carpeta especial")

        group.search_edit.setText("ALFA")
        self.assertEqual(self.visible_names(window), [first.name])
        self.assertEqual(group.count_label.text(), "Mostrando 1 de 2")
        group.search_edit.setText("CARPETA ESPECIAL")
        self.assertEqual(self.visible_names(window), [second.name])
        QTest.mouseClick(group.search_clear_button, Qt.MouseButton.LeftButton)
        self.assertEqual(group.search_edit.text(), "")
        self.assertEqual(set(self.visible_names(window)), {first.name, second.name})

    def test_search_combines_with_filters_sort_and_hidden_send_confirmation(self):
        first = self.root / "alpha.S01E01.torrent"
        second = self.root / "beta.S02E01.torrent"
        make_torrent(first, "Demo Serie S01E01", byte=b"a")
        make_torrent(second, "Demo Serie S02E01", byte=b"b")
        window = self.window()
        window.import_files([str(first), str(second)])
        group = window.local_group
        for record in group._records:
            group._change(record.source, destination="/library/series/demo")
        group.type_filter.setCurrentText(TYPE_FILTER_SERIES)
        window.local_table.sortItems(0, Qt.SortOrder.DescendingOrder)
        group.search_edit.setText("alpha")
        self.assertEqual(self.visible_names(window), [first.name])
        group.type_filter.setCurrentText(TYPE_FILTER_BOOKS)
        self.assertEqual(self.visible_names(window), [])
        group.type_filter.setCurrentText(TYPE_FILTER_SERIES)
        with mock.patch.object(QMessageBox, "question",
                               return_value=QMessageBox.StandardButton.No) as question:
            window._send_torrents()
        self.assertIn("fuera de los filtros", question.call_args.args[2])
        self.assertEqual(len(group._records), 2)
        group.search_clear_button.click()
        self.assertEqual(group.type_filter.currentText(), TYPE_FILTER_SERIES)
        self.assertEqual(self.visible_names(window), [second.name, first.name])

    # --- filtros de estado ----------------------------------------------

    def test_status_filter_options_cover_every_state(self):
        self.assertEqual(STATUS_FILTERS, (
            STATUS_FILTER_ALL, STATUS_FILTER_PENDING, STATUS_FILTER_SENT_ALL,
            STATUS_FILTER_SENT_PRESENT, STATUS_FILTER_SENT_ABSENT,
            STATUS_FILTER_SENT_UNCHECKED, STATUS_FILTER_PRESENT,
        ))
        self.assertEqual(TYPE_FILTERS, (
            TYPE_FILTER_ALL, TYPE_FILTER_MOVIES, TYPE_FILTER_SERIES,
            TYPE_FILTER_BOOKS, TYPE_FILTER_OTHER,
        ))
        self.assertEqual(DATE_FILTERS, (
            DATE_FILTER_ALL, DATE_FILTER_7, DATE_FILTER_30, DATE_FILTER_365,
        ))
        window = self.window()
        self.assertEqual([window.local_group.status_filter.itemText(i)
                          for i in range(window.local_group.status_filter.count())],
                         list(STATUS_FILTERS))
        self.assertEqual(window.local_group.status_filter.currentText(), STATUS_FILTER_ALL)
        self.assertEqual(window.local_group.type_filter.currentText(), TYPE_FILTER_ALL)
        self.assertEqual(window.local_group.date_filter.currentText(), DATE_FILTER_ALL)

    def test_status_filter_uses_the_exact_labels_in_the_requested_order(self):
        window = self.window()
        combo = window.local_group.status_filter
        self.assertEqual(
            [combo.itemText(index) for index in range(combo.count())],
            [
                "Todos los estados",
                "Pendiente",
                "Enviado (todos)",
                "Enviado presente",
                "Enviado ausente",
                "Enviado sin comprobar",
                "En servidor (no enviado)",
            ],
        )

    def test_status_filter_labels_match_every_visible_state(self):
        window, _records, names = self.five_state_window()
        group = window.local_group
        expected = {
            "Pendiente": [names[0]],
            "Enviado (todos)": [names[2], names[3], names[4]],
            "Enviado presente": [names[2]],
            "Enviado ausente": [names[3]],
            "Enviado sin comprobar": [names[4]],
            "En servidor (no enviado)": [names[1]],
        }
        for label, visible in expected.items():
            self.assertIn(label, STATUS_FILTERS)
            group.status_filter.setCurrentText(label)
            self.assertEqual(sorted(self.visible_names(window)), sorted(visible), label)

    def test_status_filter_shows_only_the_selected_state(self):
        window, _records, names = self.five_state_window()
        group = window.local_group
        self.assertEqual(sorted(self.visible_names(window)), sorted(names))
        expected = {
            STATUS_FILTER_ALL: names,
            STATUS_FILTER_PENDING: [names[0]],
            STATUS_FILTER_PRESENT: [names[1]],
            STATUS_FILTER_SENT_PRESENT: [names[2]],
            STATUS_FILTER_SENT_ABSENT: [names[3]],
            STATUS_FILTER_SENT_UNCHECKED: [names[4]],
            STATUS_FILTER_SENT_ALL: [names[2], names[3], names[4]],
        }
        for option, visible in expected.items():
            group.status_filter.setCurrentText(option)
            self.assertEqual(sorted(self.visible_names(window)), sorted(visible), option)

    def test_counter_reports_visible_and_total(self):
        window, _records, names = self.five_state_window()
        group = window.local_group
        self.assertEqual(group.count_label.text(), "Mostrando 5 de 5")
        group.type_filter.setCurrentText(TYPE_FILTER_MOVIES)
        self.assertEqual(window.local_table.rowCount(), 0)
        self.assertEqual(group.count_label.text(), "Mostrando 0 de 5")
        group.type_filter.setCurrentText(TYPE_FILTER_ALL)
        self.assertEqual(group.count_label.text(), "Mostrando 5 de 5")
        self.assertEqual(len(names), 5)

    def test_status_filter_matches_canonical_state_of_unrecorded_send(self):
        # Un envío aceptado sin historial se muestra «… (no registrado)»; el
        # filtro debe comparar el estado canónico, no el texto presentado.
        path = self.root / "sin_historial.torrent"
        make_torrent(path, "DEMO Serie S01E01")
        window = self.window()
        window.import_files([str(path)])
        group = window.local_group
        record = next(iter(group._records))
        group._unrecorded_sends.append(
            (record.server, record.info_hash_v1, record.info_hash_v2)
        )
        window._fill_torrents([
            {"name": "DEMO 1", "hash": record.info_hash_v1},
        ])
        self.assertEqual(group.status(record), "Enviado · presente (no registrado)")
        group.status_filter.setCurrentText(STATUS_FILTER_SENT_PRESENT)
        self.assertEqual(self.visible_names(window), [path.name])
        group.status_filter.setCurrentText(STATUS_FILTER_SENT_UNCHECKED)
        self.assertEqual(self.visible_names(window), [])

    def test_status_column_keeps_the_exact_five_state_texts(self):
        window, records, names = self.five_state_window()
        group = window.local_group
        expected = {
            names[0]: "Pendiente",
            names[1]: "Presente en servidor",
            names[2]: "Enviado · presente",
            names[3]: "Enviado · ausente",
            names[4]: "Sin comprobar",
        }
        for name, text in expected.items():
            self.assertEqual(group.status(records[name]), text, name)
        table = window.local_table
        shown = {
            Path(table.item(row, 0).data(Qt.ItemDataRole.UserRole)).name:
                table.item(row, 6).text()
            for row in range(table.rowCount())
        }
        self.assertEqual(shown, expected)

    def test_status_column_appends_no_registrado_to_every_unrecorded_state(self):
        labels = ["a_no_registrado_presente", "b_no_registrado_ausente",
                  "c_no_registrado_sin_comprobar"]
        names = [f"{label}.S01E01.torrent" for label in labels]
        paths = []
        for index, name in enumerate(names):
            path = self.root / name
            make_torrent(path, f"DEMO Serie S0{index + 1}E01", byte=bytes([100 + index]))
            paths.append(path)
        window = self.window()
        window.import_files([str(path) for path in paths])
        group = window.local_group
        records = {Path(record.source).name: record for record in group._records}
        for name in names:
            record = records[name]
            group._unrecorded_sends.append(
                (record.server, record.info_hash_v1, record.info_hash_v2)
            )
        # Sin consulta remota fiable: envío aceptado pero sin comprobar.
        for name in names:
            self.assertEqual(group.status(records[name]),
                             "Sin comprobar (no registrado)", name)
        # Con foto completa: una identidad presente y dos ausentes.
        window._fill_torrents([
            {"name": "DEMO presente", "hash": records[names[0]].info_hash_v1},
        ])
        expected = {
            names[0]: "Enviado · presente (no registrado)",
            names[1]: "Enviado · ausente (no registrado)",
            names[2]: "Enviado · ausente (no registrado)",
        }
        for name, text in expected.items():
            self.assertEqual(group.status(records[name]), text, name)

    # --- filtro de tipo ---------------------------------------------------

    def test_type_filter_groups_other_and_undetermined(self):
        movie = self.root / "Peli 2020 1080p.torrent"
        serie = self.root / "Serie S01E01.torrent"
        book = self.root / "libros" / "Libro Uno.torrent"
        other = self.root / "Otros.torrent"
        unknown = self.root / "Raro.torrent"
        for index, path in enumerate((movie, serie, book, other, unknown)):
            make_torrent(path, f"DEMO {index}", byte=bytes([97 + index]))
        window = self.window()
        window.import_files([str(path) for path in (movie, serie, book, other, unknown)])
        group = window.local_group
        records = {Path(record.source).name: record for record in group._records}
        group._change(records["Otros.torrent"].source, kind="Otros")
        kinds = {Path(record.source).name: record.kind for record in group._records}
        self.assertEqual(kinds["Peli 2020 1080p.torrent"], "Película")
        self.assertEqual(kinds["Serie S01E01.torrent"], "Serie")
        self.assertEqual(kinds["Libro Uno.torrent"], "Libro")
        self.assertEqual(kinds["Otros.torrent"], "Otros")
        self.assertEqual(kinds["Raro.torrent"], "Sin determinar")

        expected = {
            TYPE_FILTER_ALL: 5,
            TYPE_FILTER_MOVIES: 1,
            TYPE_FILTER_SERIES: 1,
            TYPE_FILTER_BOOKS: 1,
            TYPE_FILTER_OTHER: 2,  # Otros + Sin determinar
        }
        for option, count in expected.items():
            group.type_filter.setCurrentText(option)
            self.assertEqual(window.local_table.rowCount(), count, option)
        group.type_filter.setCurrentText(TYPE_FILTER_OTHER)
        self.assertEqual(sorted(Path(name).stem for name in self.visible_names(window)),
                         ["Otros", "Raro"])
        self.assertIn("Sin determinar", group.type_filter.itemData(
            group.type_filter.currentIndex(), Qt.ItemDataRole.ToolTipRole) or "")

    # --- filtro por fecha del último envío correcto -----------------------

    def test_date_filter_uses_last_successful_send(self):
        recent = self.root / "reciente.torrent"
        older = self.root / "antiguo.torrent"
        failed = self.root / "fallido.torrent"
        for index, path in enumerate((recent, older, failed)):
            make_torrent(path, f"DEMO {index}", byte=bytes([97 + index]))
        window = self.window()
        window.import_files([str(path) for path in (recent, older, failed)])
        group = window.local_group
        records = {Path(record.source).name: record for record in group._records}
        catalog = group._catalog
        catalog.record_send(records["reciente.torrent"], SERVER, iso_days_ago(6), "ok")
        catalog.record_send(records["antiguo.torrent"], SERVER, iso_days_ago(40), "ok")
        catalog.record_send(records["fallido.torrent"], SERVER, iso_days_ago(1), "error")
        group.refresh()

        group.date_filter.setCurrentText(DATE_FILTER_7)
        self.assertEqual(self.visible_names(window), ["reciente.torrent"])
        group.date_filter.setCurrentText(DATE_FILTER_30)
        self.assertEqual(self.visible_names(window), ["reciente.torrent"])
        group.date_filter.setCurrentText(DATE_FILTER_365)
        self.assertEqual(sorted(self.visible_names(window)),
                         ["antiguo.torrent", "reciente.torrent"])
        group.date_filter.setCurrentText(DATE_FILTER_ALL)
        self.assertEqual(len(self.visible_names(window)), 3)
        self.assertEqual(group.count_label.text(), "Mostrando 3 de 3")

    def test_date_filter_boundaries_use_natural_local_days(self):
        """Los bordes 7/30/365 son días naturales locales, no 24 h móviles."""
        limits = ((DATE_FILTER_7, 7), (DATE_FILTER_30, 30), (DATE_FILTER_365, 365))
        paths = []
        for index, (_option, days) in enumerate(limits):
            for suffix, offset, hour, minute in (
                ("dentro", days - 1, 0, 0),
                ("fuera", days, 23, 59),
            ):
                path = self.root / f"{days}_{suffix}.torrent"
                make_torrent(
                    path, f"DEMO {days} {suffix}",
                    byte=bytes([97 + index * 2 + (suffix == "fuera")]),
                )
                paths.append(path)
        window = self.window()
        window.import_files([str(path) for path in paths])
        group = window.local_group
        records = {Path(record.source).name: record for record in group._records}
        for _option, days in limits:
            for suffix, offset, hour, minute in (
                ("dentro", days - 1, 0, 0),
                ("fuera", days, 23, 59),
            ):
                name = f"{days}_{suffix}.torrent"
                group._catalog.record_send(
                    records[name], SERVER,
                    iso_local_day(offset, hour, minute), "ok",
                )
        group.refresh()

        # Cada umbral incluye el día natural completo más antiguo y excluye
        # el siguiente. Los envíos más recientes de otros umbrales también
        # entran, de ahí que los conjuntos crezcan.
        expected = {
            DATE_FILTER_7: {"7_dentro.torrent"},
            DATE_FILTER_30: {"7_dentro.torrent", "7_fuera.torrent",
                             "30_dentro.torrent"},
            DATE_FILTER_365: {f"{days}_{suffix}.torrent"
                              for _option, days in limits
                              for suffix in ("dentro", "fuera")
                              if (days, suffix) != (365, "fuera")},
        }
        for option, visible in expected.items():
            group.date_filter.setCurrentText(option)
            self.assertEqual(set(self.visible_names(window)), visible, option)
        group.date_filter.setCurrentText(DATE_FILTER_7)
        self.assertNotIn("7_fuera.torrent", self.visible_names(window))
        group.date_filter.setCurrentText(DATE_FILTER_30)
        self.assertNotIn("30_fuera.torrent", self.visible_names(window))
        group.date_filter.setCurrentText(DATE_FILTER_365)
        self.assertNotIn("365_fuera.torrent", self.visible_names(window))
        group.date_filter.setCurrentText(DATE_FILTER_ALL)
        self.assertEqual(len(self.visible_names(window)), len(paths))

    def test_date_filter_isolates_server_and_identity(self):
        first = self.root / "primero.torrent"
        second = self.root / "segundo.torrent"
        make_torrent(first, "DEMO primero", byte=b"a")
        make_torrent(second, "DEMO segundo", byte=b"b")
        window = self.window()
        window.import_files([str(first), str(second)])
        group = window.local_group
        records = {Path(record.source).name: record for record in group._records}
        catalog = group._catalog
        # Envío reciente de la misma identidad, pero en otro servidor: no
        # cuenta para la fecha del servidor activo.
        catalog.record_send(records["primero.torrent"], "http://servidor-b",
                            iso_days_ago(1), "ok")
        # Envío reciente del servidor activo, pero de otra identidad: tampoco
        # se atribuye a la primera revisión.
        catalog.record_send(records["segundo.torrent"], SERVER,
                            iso_days_ago(2), "ok")
        group.refresh()
        group.date_filter.setCurrentText(DATE_FILTER_7)
        self.assertEqual(self.visible_names(window), ["segundo.torrent"])

        # Un envío correcto del servidor activo, aunque sea antiguo, sigue sin
        # colarse en «7 días»; sí aparece en «365 días».
        catalog.record_send(records["primero.torrent"], SERVER,
                            iso_days_ago(40), "ok")
        group.refresh()
        group.date_filter.setCurrentText(DATE_FILTER_7)
        self.assertEqual(self.visible_names(window), ["segundo.torrent"])
        group.date_filter.setCurrentText(DATE_FILTER_365)
        self.assertEqual(sorted(self.visible_names(window)),
                         ["primero.torrent", "segundo.torrent"])

    def test_date_filter_uses_latest_successful_send_of_each_record(self):
        paths = [self.root / f"envio{index}.torrent" for index in range(1, 4)]
        for index, path in enumerate(paths, start=1):
            make_torrent(path, f"DEMO envio {index}", byte=bytes([96 + index]))
        window = self.window()
        window.import_files([str(path) for path in paths])
        group = window.local_group
        records = {Path(record.source).name: record for record in group._records}
        catalog = group._catalog
        # Orden de inserción distinto del orden temporal: manda el instante
        # más reciente con resultado correcto, no la última fila del historial.
        catalog.record_send(records["envio1.torrent"], SERVER,
                            iso_days_ago(40), "ok")
        catalog.record_send(records["envio1.torrent"], SERVER,
                            iso_days_ago(2), "ok")
        catalog.record_send(records["envio2.torrent"], SERVER,
                            iso_days_ago(2), "ok")
        catalog.record_send(records["envio2.torrent"], SERVER,
                            iso_days_ago(40), "ok")
        # Un intento fallido reciente no borra la fecha correcta antigua.
        catalog.record_send(records["envio3.torrent"], SERVER,
                            iso_days_ago(40), "ok")
        catalog.record_send(records["envio3.torrent"], SERVER,
                            iso_days_ago(1), "error")
        group.refresh()

        group.date_filter.setCurrentText(DATE_FILTER_7)
        self.assertEqual(sorted(self.visible_names(window)),
                         ["envio1.torrent", "envio2.torrent"])
        group.date_filter.setCurrentText(DATE_FILTER_365)
        self.assertEqual(sorted(self.visible_names(window)),
                         ["envio1.torrent", "envio2.torrent", "envio3.torrent"])

    def test_filters_combine_with_and(self):
        window, _records, names = self.five_state_window()
        group = window.local_group
        group.status_filter.setCurrentText(STATUS_FILTER_SENT_ALL)
        group.type_filter.setCurrentText(TYPE_FILTER_SERIES)
        group.date_filter.setCurrentText(DATE_FILTER_7)
        # Enviados, series y con último envío correcto en la última semana.
        self.assertEqual(self.visible_names(window), names[2:5])
        group.type_filter.setCurrentText(TYPE_FILTER_BOOKS)
        self.assertEqual(self.visible_names(window), [])
        self.assertEqual(group.count_label.text(), "Mostrando 0 de 5")
        group.type_filter.setCurrentText(TYPE_FILTER_ALL)
        group.status_filter.setCurrentText(STATUS_FILTER_ALL)
        group.date_filter.setCurrentText(DATE_FILTER_ALL)
        self.assertEqual(len(self.visible_names(window)), 5)

    # --- filas de controles de la revisión local --------------------------

    def test_action_row_and_search_filters_are_on_separate_rows(self):
        window = self.window()
        window.resize(window.sizeHint().expandedTo(window.minimumSizeHint()))
        window.show()
        QApplication.processEvents()
        group = window.local_group
        layout = group.layout()
        # La barra de acciones es la primera fila del panel, en su propio
        # marco; después van búsqueda, mensajes y tabla.
        self.assertIs(layout.itemAt(0).widget(), group.actions_frame)
        self.assertEqual(layout.itemAt(0).widget().layout(), group.button_row)
        self.assertEqual(layout.itemAt(1).layout(), group.search_row)
        self.assertEqual(layout.itemAt(2).layout(), group.info_row)
        self.assertIs(layout.itemAt(3).widget(), group.table)

        self.assertEqual(group.add_button.text(), "Añadir archivos .torrent")
        self.assertEqual(group.remove_button.text(), "Eliminar seleccionados")
        self.assertEqual(group.send_button.text(), "Enviar a qBitTorrent")
        self.assertFalse(hasattr(group, "clear_button"))
        self.assertEqual(group.search_clear_button.text(), "Limpiar")

        # Añadir y eliminar comparten fila con las acciones del servidor y el
        # envío: dos a la izquierda, el resto a la derecha del hueco flexible.
        buttons = [
            group.button_row.itemAt(index).widget()
            for index in range(group.button_row.count())
            if group.button_row.itemAt(index).widget() is not None
        ]
        self.assertEqual(buttons, [
            group.add_button,
            group.remove_button,
            window.directory_config_button,
            window.refresh_button,
            group.send_button,
            group.force_start_check,
        ])
        stretch = [
            index for index in range(group.button_row.count())
            if group.button_row.itemAt(index).spacerItem() is not None
        ]
        self.assertEqual(stretch, [2])

    def test_filters_are_equally_spaced_after_clear_at_wide_window_size(self):
        window = self.window()
        window.resize(1400, max(800, window.sizeHint().height()))
        window.show()
        QApplication.processEvents()
        group = window.local_group
        controls = (group.status_filter, group.type_filter, group.date_filter)
        search_y = group.search_edit.mapTo(group, QPoint(0, 0)).y() + group.search_edit.height() // 2
        self.assertTrue(all(
            abs(combo.mapTo(group, QPoint(0, 0)).y() + combo.height() // 2 - search_y) <= 2
            for combo in controls
        ))
        self.assertGreater(group.status_filter.mapTo(group, QPoint(0, 0)).x(),
                           group.search_clear_button.geometry().right())
        gaps = [
            controls[0].geometry().left() - group.search_clear_button.geometry().right(),
            *[
                controls[index + 1].geometry().left() - controls[index].geometry().right()
                for index in range(len(controls) - 1)
            ],
        ]
        self.assertTrue(all(gap > 0 for gap in gaps))
        self.assertLessEqual(max(gaps) - min(gaps), 4,
                             f"huecos desiguales tras Limpiar: {gaps}")
        self.assertLessEqual(max(gaps), 20,
                             f"los filtros se expanden con la ventana: {gaps}")

    def test_counter_is_not_crowded_into_the_filter_row(self):
        window = self.window()
        group = window.local_group
        self.assertNotIn(group.count_label, [
            group.search_row.itemAt(index).widget()
            for index in range(group.search_row.count())
        ])
        self.assertEqual(group.count_label.text(), "Mostrando 0 de 0")

    def test_counter_sits_left_of_the_messages_without_overlapping_them(self):
        path = self.root / "contador.torrent"
        make_torrent(path, "DEMO Serie S01E01")
        window = self.window()
        window.import_files([str(path)])
        window.show()
        QApplication.processEvents()
        group = window.local_group
        info_row = group.layout().itemAt(2).layout()
        self.assertIs(info_row.itemAt(0).widget(), group.count_label)
        self.assertIs(info_row.itemAt(1).widget(), group.status_label)
        group.status_label.setText("Mensaje de estado largo. " * 20)
        QApplication.processEvents()
        counter = group.count_label.geometry()
        messages = group.status_label.geometry()
        self.assertLess(counter.left(), messages.left())
        self.assertLessEqual(counter.right(), messages.left(),
                             f"el contador se solapa: {counter} y {messages}")

    # --- pluralización de los mensajes ------------------------------------

    def test_send_confirmation_agrees_in_number(self):
        first = self.root / "uno.torrent"
        make_torrent(first, "Uno", byte=b"a")
        window = self.window()
        window.import_files([str(first)])
        group = window.local_group
        for record in group._records:
            group._change(record.source, destination="/library/series/demo")
        with mock.patch.object(QMessageBox, "question",
                               return_value=QMessageBox.StandardButton.No) as question:
            window._send_torrents()
        text = question.call_args.args[2]
        self.assertIn("Se enviará 1 torrent al servidor:", text)
        self.assertNotIn("torrent(s)", text)

        second = self.root / "dos.torrent"
        make_torrent(second, "Dos", byte=b"b")
        window.import_files([str(second)])
        for record in group._records:
            group._change(record.source, destination="/library/series/demo")
        with mock.patch.object(QMessageBox, "question",
                               return_value=QMessageBox.StandardButton.No) as question:
            window._send_torrents()
        text = question.call_args.args[2]
        self.assertIn("Se enviarán 2 torrents al servidor:", text)
        self.assertNotIn("torrent(s)", text)

    def test_hidden_import_message_agrees_in_number(self):
        one = self.root / "Peli Uno 2020 1080p.torrent"
        make_torrent(one, "Peli Uno", byte=b"a")
        window = self.window()
        group = window.local_group
        group.type_filter.setCurrentText(TYPE_FILTER_SERIES)
        window.import_files([str(one)])
        text = group.status_label.text()
        self.assertIn("Se incorporó 1 archivo", text)
        self.assertIn(
            f"«{one.name}» no cumple los filtros actuales y queda oculto", text
        )
        self.assertIn("Quite los filtros para verlo.", text)

        others = [self.root / f"Peli Otros {year} 1080p.torrent"
                  for year in (2021, 2022)]
        for index, path in enumerate(others):
            make_torrent(path, f"Peli Otros {index}", byte=bytes([98 + index]))
        window.import_files([str(path) for path in others])
        text = group.status_label.text()
        self.assertIn("Se incorporaron 2 archivos", text)
        self.assertIn("2 no cumplen los filtros actuales y quedan ocultos", text)
        self.assertIn("Quite los filtros para verlos.", text)
        self.assertNotIn("verlo.", text)

    # --- acciones con filas ocultas --------------------------------------

    def test_send_confirmation_reports_rows_hidden_by_filters(self):
        first = self.root / "uno.torrent"
        second = self.root / "dos.torrent"
        make_torrent(first, "Uno", byte=b"a")
        make_torrent(second, "Dos", byte=b"b")
        window = self.window()
        window.import_files([str(first), str(second)])
        group = window.local_group
        for record in group._records:
            group._change(record.source, destination="/library/series/demo")
        group.type_filter.setCurrentText(TYPE_FILTER_BOOKS)
        self.assertEqual(window.local_table.rowCount(), 0)
        with mock.patch.object(QMessageBox, "question",
                               return_value=QMessageBox.StandardButton.No) as question:
            window._send_torrents()
        text = question.call_args.args[2]
        self.assertIn("2 torrent", text)
        self.assertIn("fuera de los filtros", text)
        self.assertEqual(question.call_count, 1)

    def test_ctrl_a_with_filters_only_removes_visible_selected_rows(self):
        movie = self.root / "DEMO.Peli.2020.torrent"
        series = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(movie, "DEMO Peli 2020", byte=b"a")
        make_torrent(series, "DEMO Serie S02E01", byte=b"b")
        window = self.window()
        window.import_files([str(movie), str(series)])
        group = window.local_group
        group.type_filter.setCurrentText(TYPE_FILTER_SERIES)
        self.assertEqual(window.local_table.rowCount(), 1)

        QTest.keyClick(window.local_table, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(len(group._selected_sources()), 1)
        group.remove_button.click()

        self.assertEqual(window.local_table.rowCount(), 0)
        self.assertEqual(len(group._records), 1)
        self.assertEqual(Path(group._records[0].source), movie.resolve())

    def test_import_reports_files_hidden_by_active_filters(self):
        movie = self.root / "Peli 2020 1080p.torrent"
        make_torrent(movie, "Peli", byte=b"a")
        window = self.window()
        group = window.local_group
        group.type_filter.setCurrentText(TYPE_FILTER_SERIES)
        window.import_files([str(movie)])
        self.assertEqual(window.local_table.rowCount(), 0)
        self.assertEqual(len(group._records), 1)
        self.assertIn("ocult", group.status_label.text().lower())
        self.assertIn("1", group.status_label.text())


if __name__ == "__main__":
    unittest.main()
