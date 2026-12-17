import os
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from unittest import mock
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QApplication, QAbstractItemView, QComboBox, QLineEdit, QMessageBox
from PySide6.QtTest import QTest

from qbt.app import MainWindow, _SendOutcome
from qbt.local_review import confidence_label

DEFAULT_PATHS = ("/library/movies", "/library/series", "/library/books")
from qbt.catalog import Catalog, CatalogError
from qbt.config import AppConfig, DirectoryConfig, save as save_config
from qbt.torrent import read_torrent


def make_torrent(path: Path, name: str = "DEMO Serie", byte: bytes = b"a") -> bytes:
    encoded = name.encode("utf-8")
    info = (b"d6:lengthi1e4:name" + str(len(encoded)).encode() + b":" + encoded
            + b"12:piece lengthi16384e6:pieces20:" + byte * 20 + b"e")
    content = b"d4:info" + info + b"e"
    path.write_bytes(content)
    return content


class ConfidenceLabelTests(unittest.TestCase):
    """La columna visible solo expone Alta, Media o Baja.

    El nivel interno («alta», «media», «baja») y la procedencia («manual»,
    «catálogo», «título») siguen guardados en el registro; esta función es
    únicamente la traducción a la etiqueta de la tabla.
    """

    def test_high_medium_and_low_keep_their_level_with_capital_letter(self):
        self.assertEqual(confidence_label("alta", "/series/a/T"), "Alta")
        self.assertEqual(confidence_label("media", "/mnt/general"), "Media")
        self.assertEqual(confidence_label("baja", "/series/a"), "Baja")

    def test_manual_choice_is_high_but_a_missing_destination_is_low(self):
        self.assertEqual(confidence_label("manual", "/series/b"), "Alta")
        self.assertEqual(confidence_label("manual", ""), "Baja")

    def test_catalog_and_title_are_high_when_destination_is_unambiguous(self):
        self.assertEqual(confidence_label("catálogo", "/series/a/T"), "Alta")
        self.assertEqual(confidence_label("título", "/series/a/T"), "Alta")

    def test_unknown_confidence_fails_closed_to_low(self):
        self.assertEqual(confidence_label("", "/series/a"), "Baja")
        self.assertEqual(confidence_label("desconocida", "/series/a"), "Baja")


class LocalReviewTests(unittest.TestCase):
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

    def test_progress_holds_modal_until_catalog_rows_are_rendered(self):
        from PySide6.QtWidgets import QProgressDialog
        window = self.window()
        window.show()
        panel = window.local_group
        source = self.root / "DEMO.S01E01.torrent"
        make_torrent(source)
        seen = []
        render = panel._render
        batch = panel._import_into_batch

        def importing(*args):
            args[-1].show()
            batch(*args)

        def render_rows():
            progress = panel.findChild(QProgressDialog)
            QTest.keyClick(progress, Qt.Key.Key_Escape)
            progress.close()
            seen.append((progress.isVisible(), progress.labelText(), progress.isModal()))
            render()
            seen.append((progress.isVisible(), panel.table.rowCount()))

        with mock.patch.object(panel, "_import_into_batch", importing), \
                mock.patch.object(panel, "_render", render_rows):
            panel.import_files([str(source)])
        self.assertTrue(seen[0][0])
        self.assertIn("catálogo", seen[0][1])
        self.assertTrue(seen[0][2])
        self.assertEqual(seen[-1], (True, 1))
        self.assertFalse(any(p.isVisible() for p in panel.findChildren(QProgressDialog)))

    def test_force_start_checkbox_is_next_to_send_button_in_local_files(self):
        window = self.window()
        panel = window.local_group
        self.assertEqual(panel.force_start_check.text(), "Forzar inicio (F)")
        self.assertEqual(
            panel.force_start_check.accessibleName(),
            "Forzar inicio de los torrents enviados",
        )
        widgets = [
            window.main_actions_row.itemAt(index).widget()
            for index in range(window.main_actions_row.count())
            if window.main_actions_row.itemAt(index).widget() is not None
        ]
        self.assertEqual(widgets.index(panel.force_start_check), widgets.index(panel.send_button) + 1)
        tooltip = panel.force_start_check.toolTip().lower()
        self.assertIn("nuevos", tooltip)
        self.assertIn("no cambia los torrents ya existentes", tooltip)
        self.assertIn("2.11.4", tooltip)
        self.assertIn("si no lo permite, se añade normalmente", tooltip)
        self.assertNotIn("no se envía", tooltip)

    def test_identical_torrents_are_excluded_but_similar_titles_are_only_warnings(self):
        first = self.root / "DEMO.Serie.S02E01.torrent"
        duplicate = self.root / "copia.torrent"
        different = self.root / "DEMO.Serie.S02E02.torrent"
        original = make_torrent(first)
        duplicate.write_bytes(original)
        make_torrent(different, byte=b"b")
        window = self.window()
        window.import_files([str(first), str(duplicate), str(different)])
        table = window.local_table
        self.assertEqual(table.item(0, 7).checkState(), Qt.Checked)
        self.assertEqual(table.item(1, 7).checkState(), Qt.Unchecked)
        self.assertIn("idéntico", table.item(1, 8).text())
        self.assertEqual(table.item(2, 7).checkState(), Qt.Checked)
        self.assertIn("parecido", table.item(2, 8).text())
        self.assertTrue(first.exists())
        self.assertTrue(duplicate.exists())

    def test_editing_a_sorted_row_updates_its_own_record(self):
        zeta = self.root / "zeta.torrent"
        alfa = self.root / "alfa.torrent"
        make_torrent(zeta, "Zeta")
        make_torrent(alfa, "Alfa", byte=b"b")
        window = self.window()
        window.import_files([str(zeta), str(alfa)])
        table = window.local_table
        table.sortItems(0, Qt.AscendingOrder)
        QApplication.processEvents()

        sorted_source = table.item(0, 0).toolTip()
        table.item(0, 2).setText("Título ordenado")

        records = {record.source: record for record in window.local_group._records}
        self.assertEqual(records[sorted_source].title, "Título ordenado")
        other_source = str(zeta) if sorted_source == str(alfa) else str(alfa)
        self.assertNotEqual(records[other_source].title, "Título ordenado")

    def test_version5_preferences_reach_dialog_per_directory(self):
        import json
        server = "http://servidor-a"
        payload = {"version": 5, "base_url": server, "connection_mode": "remote",
                   "directories": [{"path": "/series/a", "kind": "Serie", "server": server},
                                   {"path": "/series/b", "kind": "Serie", "server": server}],
                   "subfolders": [{"server": server, "kind": "Serie", "enabled": True}]}
        (self.root / "widths.json").write_text(json.dumps(payload), encoding="utf-8")
        window = self.window()
        window.directory_config_button.click()
        dialog = window._setup_dialog
        dialog.tabs.setCurrentIndex(2)
        seen = dialog.directory_editor.draft()
        dialog.reject()
        self.assertEqual([d.subfolder for d in seen], [True, True])

    def test_directory_dialog_saves_subfolder_for_current_server(self):
        from qbt.config import load
        window = self.window()
        window.url_edit.setText("http://servidor-a")
        window.directory_config_button.click()
        dialog = window._setup_dialog
        dialog.tabs.setCurrentIndex(2)
        dialog.directory_editor._append_row("/series/a", "Serie", True)
        dialog.directory_editor._append_row("/series/b", "Serie", False)
        dialog.save_button.click()
        configured = load(self.root / "widths.json").directories
        self.assertIn(DirectoryConfig("/series/a", "Serie", "http://servidor-a", True), configured)
        self.assertIn(DirectoryConfig("/series/b", "Serie", "http://servidor-a", False), configured)

    def test_destination_popup_stays_open_when_combo_loses_editor_focus(self):
        source = self.root / "Demo.S01E01.torrent"
        make_torrent(source)
        window = self.window()
        window.import_files([str(source)])
        combo = window.local_table.cellWidget(0, 5)
        self.assertIsInstance(combo, QComboBox)
        assert isinstance(combo, QComboBox)

        combo.showPopup()
        QApplication.processEvents()

        self.assertTrue(combo.view().isVisible())

    def test_selecting_configured_root_applies_its_individual_policy(self):
        source = self.root / "Demo.S01E01.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/series/a", "Serie", "", True),
            DirectoryConfig("/series/b", "Serie", "", False),
        ))
        window.import_files([str(source)])
        combo = window.local_table.cellWidget(0, 5)
        self.assertIsInstance(combo, QComboBox)
        assert isinstance(combo, QComboBox)
        index = combo.findText("/series/a")
        combo.setCurrentIndex(index)
        combo.activated.emit(index)
        self.assertEqual(window.local_group._records[0].destination, "/series/a/Demo")
        combo = window.local_table.cellWidget(0, 5)
        assert isinstance(combo, QComboBox)
        index = combo.findText("/series/b")
        combo.setCurrentIndex(index)
        combo.activated.emit(index)
        self.assertEqual(window.local_group._records[0].destination, "/series/b")

    def test_editing_title_refreshes_subfolder_from_selected_root(self):
        source = self.root / "Demo.S01E01.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/series/a", "Serie", "", True),
        ))
        window.import_files([str(source)])

        destination = window.local_table.cellWidget(0, 5)
        assert isinstance(destination, QComboBox)
        destination_editor = destination.lineEdit()
        assert destination_editor is not None
        destination.setEditText("/series/a")
        destination_editor.editingFinished.emit()
        self.assertEqual(window.local_group._records[0].destination, "/series/a/Demo")

        title_item = window.local_table.item(0, 2)
        assert title_item is not None
        title_item.setText("Título corregido")
        self.assertEqual(
            window.local_group._records[0].destination,
            "/series/a/Título corregido",
        )

    def test_selecting_root_reuses_existing_folder_spelling(self):
        source = self.root / "Demo.Serie.S01E01.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/series/a", "Serie", "", True),
            DirectoryConfig("/series/b", "Serie", "", False),
        ))
        window.local_group._dir_cache = lambda: {
            "/series/a": [{"name": "DEMO.Serie", "type": "dir"}]
        }
        window.import_files([str(source)])
        window.local_group._choose_destination(str(source.resolve()), "/series/a")
        self.assertEqual(window.local_group._records[0].destination, "/series/a/DEMO.Serie")

    def test_import_uses_subfolder_policy_for_active_server(self):
        source = self.root / "Demo.S01E01.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/library/series", "Serie", "", True),
        ))
        window.import_files([str(source)])
        self.assertEqual(window.local_group._records[0].destination, "/library/series/Demo")

    def test_changing_title_recomputes_an_automatic_destination(self):
        source = self.root / "Demo.S01E01.torrent"
        make_torrent(source)
        window = self.window()
        window.import_files([str(source)])
        def proposed(kind, title, *args, **kwargs):
            return "/otra/carpeta" if title == "Título corregido" else DEFAULT_PATHS[1]
        with mock.patch("qbt.local_review.propose_destination", side_effect=proposed):
            window.local_table.item(0, 2).setText("Título corregido")
        self.assertEqual(window.local_group._records[0].title, "Título corregido")
        self.assertEqual(window.local_table.cellWidget(0, 5).currentText(), "/otra/carpeta")

    def test_new_unclassified_torrent_reuses_matching_catalog_title_and_type(self):
        first = self.root / "Mi.Serie.S01E01.torrent"
        second = self.root / "Mi.Serie.torrent"
        make_torrent(first)
        make_torrent(second, byte=b"b")
        window = self.window()
        window.import_files([str(first), str(second)])
        self.assertEqual(window.local_group._records[1].kind, "Serie")
        self.assertEqual(window.local_group._records[1].title, "Mi Serie")
        self.assertEqual(window.local_group._records[1].confidence, "título")
        self.assertEqual(window.local_group._records[1].destination, "/library/series")
        # La coincidencia por título conserva la confianza alta del destino;
        # esto no acredita identidad exacta.
        confidence_item = window.local_table.item(1, 4)
        assert confidence_item is not None
        self.assertEqual(confidence_item.text(), "Alta")
        self.assertEqual(confidence_item.toolTip(), "Alta")

    def test_new_season_selects_series_catalog_title_across_character_variants(self):
        first = self.root / "Miénteme.S01.1080p.AMZN.WEB-DL.torrent"
        other_kind = self.root / "Mienteme.S01.1080p.AMZN.WEB-DL.torrent"
        similar_series = self.root / "Mientemelo.S01.1080p.AMZN.WEB-DL.torrent"
        second = self.root / "MIENTEME.S02.1080p.AMZN.WEB-DL.torrent"
        make_torrent(first)
        make_torrent(other_kind, byte=b"b")
        make_torrent(similar_series, byte=b"c")
        make_torrent(second, byte=b"d")
        window = self.window()
        window._app_config = replace(
            window._app_config,
            directories=(
                DirectoryConfig("/library/series", "Serie", "", True),
                DirectoryConfig("/library/movies", "Película", "", True),
            ),
        )
        window.import_files([str(first)])
        window.local_table.item(0, 2).setText("Miénteme-(2009)")
        window.import_files([str(other_kind)])
        other_kind_selector = window.local_table.cellWidget(1, 1)
        assert isinstance(other_kind_selector, QComboBox)
        other_kind_selector.setCurrentText("Película")
        other_kind_title = window.local_table.item(1, 2)
        assert other_kind_title is not None
        other_kind_title.setText("Miénteme-(2009)")
        window.import_files([str(similar_series)])
        similar_series_title = window.local_table.item(2, 2)
        assert similar_series_title is not None
        similar_series_title.setText("Miéntemelo-(2009)")

        window.import_files([str(second)])

        record = next(record for record in window.local_group._records if record.source == str(second))
        self.assertEqual(record.kind, "Serie")
        self.assertEqual(record.title, "Miénteme-(2009)")
        self.assertEqual(record.confidence, "título")
        self.assertEqual(record.destination, "/library/series/Miénteme-(2009)")

    def test_three_seasons_reuse_one_catalog_identity_and_destination(self):
        files = [self.root / f"Mienteme.S0{season}.1080p.torrent" for season in (1, 2, 3)]
        for number, path in enumerate(files):
            make_torrent(path, byte=bytes([97 + number]))
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/series", "Serie", "", True),
        ))
        window.import_files([str(files[0])])
        title_item = window.local_table.item(0, 2)
        assert title_item is not None
        title_item.setText("Miénteme-(2009)")
        window.import_files([str(files[1]), str(files[2])])
        records = window.local_group._records
        self.assertEqual([r.title for r in records], ["Miénteme-(2009)"] * 3)
        self.assertEqual([r.destination for r in records], ["/series/Miénteme-(2009)"] * 3)
        self.assertEqual([r.season for r in records], [1, 2, 3])

    def test_same_year_without_brackets_matches_catalog_identity(self):
        from qbt.local_review import _catalog_title_score
        self.assertGreaterEqual(_catalog_title_score("Miénteme-(2009)", "Mienteme 2009"), 0.9)
        self.assertGreaterEqual(_catalog_title_score("Blade Runner 2049", "Blade Runner 2049 (2017)"), 0.9)
        self.assertEqual(_catalog_title_score("Dune (1984)", "Dune (2021)"), 0.0)
        self.assertEqual(_catalog_title_score("Dune", "Dune (2021)"), 0.0)

    def test_remote_destination_rejects_leading_or_trailing_control_characters(self):
        from qbt.local_review import _remote_save_path
        self.assertEqual(_remote_save_path("/mnt/archivo/series\n"), "")
        self.assertEqual(_remote_save_path("\t/mnt/archivo/series"), "")

    def test_remote_save_path_requires_a_compatible_root(self):
        from qbt.local_review import _remote_save_path
        roots = ["/mnt/archivo/series"]
        self.assertEqual(_remote_save_path("/mnt/archivo/series/Show", roots),
                         "/mnt/archivo/series/Show")
        # Sin raíces no hay forma de saber si la ruta pertenece al servidor.
        self.assertEqual(_remote_save_path("/mnt/archivo/series/Show", []), "")
        # Una ruta absoluta cualquiera no es una raíz configurada.
        self.assertEqual(_remote_save_path("/etc", roots), "")
        # El prefijo de una raíz hermana no cuenta como pertenencia.
        self.assertEqual(_remote_save_path("/mnt/archivo/series-otra/Show", roots), "")

    def test_remote_save_path_rejects_parent_traversal(self):
        from qbt.local_review import _remote_save_path
        roots = ["/mnt/archivo/series"]
        for path in ("/mnt/archivo/series/../etc",
                     "/mnt/archivo/series/Show/../../fuera",
                     "/mnt/archivo/series\\..\\fuera"):
            with self.subTest(path=path):
                self.assertEqual(_remote_save_path(path, roots), "")

    def test_moving_movie_is_not_a_destination(self):
        from qbt.local_review import _remote_destination
        roots = [DirectoryConfig("/mnt/peliculas", "Película", "", True)]
        torrent = {"name": "Dune.2021.1080p.BluRay", "state": "moving",
                   "save_path": "/mnt/peliculas/Dune", "hash": "a" * 40}
        self.assertIsNone(_remote_destination([torrent], "Película", "Dune (2021)", None, roots))

    def test_moving_season_keeps_independent_indexed_evidence(self):
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/mnt/series", "Serie", "", True),
        ))
        episode = "Tierra.de.Mafiosos.S02E08.1080p.mkv"
        class Index:
            def entries_under(self, root):
                yield root + "/T2", {"name": episode, "type": "file"}
                yield root + "/T2-copia", {"name": episode, "type": "file"}
        panel = window.local_group
        panel._dir_cache = lambda: Index()
        torrent = {"name": episode, "hash": "b" * 40, "state": "moving",
                   "save_path": "/mnt/series/T2"}
        window._fill_torrents([torrent])
        proposal = panel._proposed_destination("Serie", "Tierra de Mafiosos", 2)
        self.assertEqual(proposal.destination, "/mnt/series/T2-copia")
        self.assertEqual(proposal.confidence, "alta")
        window._fill_torrents([dict(torrent, state="uploading", save_path="/mnt/series/final")])
        self.assertEqual(panel._proposed_destination("Serie", "Tierra de Mafiosos", 2).destination,
                         "/mnt/series/final")

    def test_remote_movie_year_without_parentheses_matches(self):
        from qbt.local_review import _remote_destination
        roots = [DirectoryConfig("/mnt/peliculas", "Película", "", True)]
        result = _remote_destination([{"name": "Dune.2021.1080p.BluRay", "save_path": "/mnt/peliculas/Dune"}],
                                     "Película", "Dune (2021)", None, roots)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result.destination, "/mnt/peliculas/Dune")

    def test_same_season_index_beats_remote_other_season(self):
        source = self.root / "Tierra.de.Mafiosos.S02E09.1080p.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/mnt/series", "Serie", "", True),
        ))
        class Index:
            def entries_under(self, root):
                yield "/mnt/series/T2", {"name": "Tierra.de.Mafiosos.S02E08.1080p.mkv", "type": "file"}
        window.local_group._dir_cache = lambda: Index()
        window._fill_torrents([{"name": "Tierra.de.Mafiosos.S01E08.1080p.mkv",
                                "save_path": "/mnt/series/T1"}])
        window.import_files([str(source)])
        self.assertEqual(window.local_group._records[0].destination, "/mnt/series/T2")

    def test_import_prefers_remote_torrent_destination_over_local_directory(self):
        source = self.root / "Tierra.de.Mafiosos.S02E09.1080p.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/mnt/descargas/series", "Serie", "", True),
            DirectoryConfig("/mnt/archivo/series", "Serie", "", True),
        ))
        window._fill_torrents([{
            "name": "Tierra.de.Mafiosos.S02E08.1080p.WEB-DL",
            "save_path": "/mnt/archivo/series/Tierra-de-mafiosos",
        }])
        window.import_files([str(source)])
        self.assertEqual(window.local_group._records[0].destination,
                         "/mnt/archivo/series/Tierra-de-mafiosos")

    def test_remote_destination_requires_a_compatible_kind(self):
        # Mismo título, pero el remoto se clasifica como película: no prueba
        # que la serie revisada viva en esa carpeta.
        source = self.root / "Tierra.de.Mafiosos.S02E09.1080p.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/series", "Serie", "", True),
            DirectoryConfig("/pelis", "Película", "", True),
        ))
        window._fill_torrents([{
            "name": "Tierra.de.Mafiosos.2024.1080p.WEB-DL",
            "save_path": "/pelis/Tierra de Mafiosos",
        }])
        window.import_files([str(source)])
        self.assertEqual(window.local_group._records[0].destination,
                         "/series/Tierra de Mafiosos")

    def test_remote_destination_does_not_use_a_similar_title(self):
        # Un título que solo se parece no demuestra que sea la misma serie.
        source = self.root / "Tierra.de.Mafiosos.S02E09.1080p.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/mnt/archivo/series", "Serie", "", True),
        ))
        window._fill_torrents([{
            "name": "Tierra.de.Mafiosos.Extendida.S02E08.1080p.WEB-DL",
            "save_path": "/mnt/archivo/series/Tierra-de-mafiosos",
        }])
        window.import_files([str(source)])
        self.assertEqual(window.local_group._records[0].destination,
                         "/mnt/archivo/series/Tierra de Mafiosos")

    def test_remote_conflicting_save_paths_pick_the_first_with_low_confidence(self):
        source = self.root / "Tierra.de.Mafiosos.S02E09.1080p.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/mnt/archivo/series", "Serie", "", True),
            DirectoryConfig("/mnt/otro/series", "Serie", "", True),
        ))
        window._fill_torrents([
            {"name": "Tierra.de.Mafiosos.S02E08.1080p.WEB-DL",
             "save_path": "/mnt/archivo/series/tierra"},
            {"name": "Tierra.de.Mafiosos.S02E07.1080p.WEB-DL",
             "save_path": "/mnt/otro/series/tierra"},
        ])
        window.import_files([str(source)])
        record = window.local_group._records[0]
        self.assertEqual(record.destination, "/mnt/archivo/series/tierra")
        self.assertEqual(record.confidence, "baja")

    def test_remote_destination_prefers_the_torrent_of_the_same_season(self):
        source = self.root / "Tierra.de.Mafiosos.S02E09.1080p.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/mnt/archivo/series", "Serie", "", True),
        ))
        window._fill_torrents([
            {"name": "Tierra.de.Mafiosos.S01E08.1080p.WEB-DL",
             "save_path": "/mnt/archivo/series/tierra/t1"},
            {"name": "Tierra.de.Mafiosos.S02E08.1080p.WEB-DL",
             "save_path": "/mnt/archivo/series/tierra/t2"},
        ])
        window.import_files([str(source)])
        record = window.local_group._records[0]
        self.assertEqual(record.destination, "/mnt/archivo/series/tierra/t2")
        self.assertEqual(record.confidence, "alta")

    def test_remote_destination_ignores_relative_or_control_save_paths(self):
        source = self.root / "Tierra.de.Mafiosos.S02E09.1080p.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/series", "Serie", "", True),
        ))
        window._fill_torrents([
            {"name": "Tierra.de.Mafiosos.S02E08.1080p.WEB-DL",
             "save_path": "relative/series/tierra"},
            {"name": "Tierra.de.Mafiosos.S02E07.1080p.WEB-DL",
             "save_path": "/mnt/archivo/series\ninyectado"},
        ])
        window.import_files([str(source)])
        self.assertEqual(window.local_group._records[0].destination,
                         "/series/Tierra de Mafiosos")

    def test_remote_destination_ignores_a_path_outside_the_compatible_roots(self):
        source = self.root / "Tierra.de.Mafiosos.S02E09.1080p.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/series", "Serie", "", True),
        ))
        window._fill_torrents([{
            "name": "Tierra.de.Mafiosos.S02E08.1080p.WEB-DL",
            "save_path": "/otro/series/tierra",
        }])
        window.import_files([str(source)])
        self.assertEqual(window.local_group._records[0].destination,
                         "/series/Tierra de Mafiosos")

    def test_remote_destination_ignores_a_sibling_root_prefix(self):
        source = self.root / "Tierra.de.Mafiosos.S02E09.1080p.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/series", "Serie", "", True),
        ))
        window._fill_torrents([{
            "name": "Tierra.de.Mafiosos.S02E08.1080p.WEB-DL",
            "save_path": "/series-otra/tierra",
        }])
        window.import_files([str(source)])
        self.assertEqual(window.local_group._records[0].destination,
                         "/series/Tierra de Mafiosos")

    def test_remote_destination_rejects_parent_traversal_inside_a_root(self):
        source = self.root / "Tierra.de.Mafiosos.S02E09.1080p.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/mnt/archivo/series", "Serie", "", True),
        ))
        window._fill_torrents([{
            "name": "Tierra.de.Mafiosos.S02E08.1080p.WEB-DL",
            "save_path": "/mnt/archivo/series/../fuera",
        }])
        window.import_files([str(source)])
        self.assertEqual(window.local_group._records[0].destination,
                         "/mnt/archivo/series/Tierra de Mafiosos")

    def test_remote_destination_is_not_trusted_without_configured_roots(self):
        source = self.root / "Tierra.de.Mafiosos.S02E09.1080p.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=())
        window._fill_torrents([{
            "name": "Tierra.de.Mafiosos.S02E08.1080p.WEB-DL",
            "save_path": "/mnt/archivo/series/tierra",
        }])
        window.import_files([str(source)])
        self.assertEqual(window.local_group._records[0].destination, "")

    def test_remote_destination_accepts_a_compatible_wildcard_root(self):
        source = self.root / "Tierra.de.Mafiosos.S02E09.1080p.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/mnt/general", "Sin determinar", "", True),
        ))
        window._fill_torrents([{
            "name": "Tierra.de.Mafiosos.S02E08.1080p.WEB-DL",
            "save_path": "/mnt/general/Tierra-de-mafiosos",
        }])
        window.import_files([str(source)])
        self.assertEqual(window.local_group._records[0].destination,
                         "/mnt/general/Tierra-de-mafiosos")

    def test_remote_destination_of_another_season_has_low_confidence(self):
        source = self.root / "Tierra.de.Mafiosos.S02E09.1080p.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/mnt/archivo/series", "Serie", "", True),
        ))
        window._fill_torrents([{
            "name": "Tierra.de.Mafiosos.S01E08.1080p.WEB-DL",
            "save_path": "/mnt/archivo/series/tierra/t1",
        }])
        window.import_files([str(source)])
        record = window.local_group._records[0]
        self.assertEqual(record.destination, "/mnt/archivo/series/tierra/t1")
        self.assertEqual(record.confidence, "baja")

    def test_editing_the_title_recalculates_the_remote_destination(self):
        source = self.root / "Tierra.de.Mafiosos.S02E09.1080p.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/mnt/archivo/series", "Serie", "", True),
        ))
        window._fill_torrents([{
            "name": "Otra.Serie.Nueva.S02E01.1080p.WEB-DL",
            "save_path": "/mnt/archivo/series/otra",
        }])
        window.import_files([str(source)])
        self.assertEqual(window.local_group._records[0].destination,
                         "/mnt/archivo/series/Tierra de Mafiosos")
        window.local_table.item(0, 2).setText("Otra Serie Nueva")
        self.assertEqual(window.local_group._records[0].destination,
                         "/mnt/archivo/series/otra")

    def test_a_manual_destination_survives_a_title_edit_with_a_remote_match(self):
        source = self.root / "Tierra.de.Mafiosos.S02E09.1080p.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/mnt/archivo/series", "Serie", "", True),
        ))
        window._fill_torrents([{
            "name": "Otra.Serie.Nueva.S02E01.1080p.WEB-DL",
            "save_path": "/mnt/archivo/series/otra",
        }])
        window.import_files([str(source)])
        combo = window.local_table.cellWidget(0, 5)
        combo.setEditText("/elegido/a/mano")
        combo.lineEdit().editingFinished.emit()
        window.local_table.item(0, 2).setText("Otra Serie Nueva")
        record = window.local_group._records[0]
        self.assertEqual(record.destination, "/elegido/a/mano")
        self.assertEqual(record.confidence, "manual")

    def test_querying_remote_torrents_does_not_rewrite_existing_destinations(self):
        source = self.root / "Tierra.de.Mafiosos.S02E09.1080p.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/mnt/archivo/series", "Serie", "", False),
        ))
        window.import_files([str(source)])
        before = window.local_group._records[0]
        self.assertEqual(before.destination, "/mnt/archivo/series")
        window._fill_torrents([{
            "name": "Tierra.de.Mafiosos.S02E08.1080p.WEB-DL",
            "save_path": "/mnt/archivo/series/Tierra-de-mafiosos",
        }])
        record = window.local_group._records[0]
        self.assertEqual(record.destination, before.destination)
        self.assertEqual(record.confidence, before.confidence)
        self.assertTrue(record.included)

    def test_distinct_explicit_movie_years_do_not_inherit_catalog_title(self):
        first = self.root / "Dune.(2021).1080p.torrent"
        second = self.root / "Dune.(1984).1080p.torrent"
        make_torrent(first)
        make_torrent(second, byte=b"b")
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/pelis", "Película", "", True),
        ))
        window.import_files([str(first), str(second)])
        records = window.local_group._records
        self.assertEqual(records[1].title, "Dune (1984)")
        self.assertEqual(records[1].destination, "/pelis/Dune (1984)")

    def test_duplicate_does_not_replace_a_known_type_with_undetermined(self):
        first = self.root / "original.torrent"
        duplicate = self.root / "Serie.S01E01.torrent"
        duplicate.write_bytes(make_torrent(first))
        window = self.window()
        window.import_files([str(first), str(duplicate)])
        self.assertEqual(window.local_group._records[0].kind, "Sin determinar")
        self.assertEqual(window.local_group._records[1].kind, "Serie")

    def test_duplicate_inherits_reviewed_title_and_type_from_same_server(self):
        first = self.root / "original.S01E01.torrent"
        duplicate = self.root / "copia.torrent"
        duplicate.write_bytes(make_torrent(first))
        window = self.window()
        window.import_files([str(first)])
        window.local_table.item(0, 2).setText("Título corregido")
        window.import_files([str(duplicate)])
        record = window.local_group._visible_records()[1]
        self.assertEqual(record.title, "Título corregido")
        self.assertEqual(record.kind, "Serie")
        self.assertFalse(record.included)

    def test_remote_exact_duplicates_exclude_rows_and_remote_data_is_discarded_on_url_change(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.url_edit.setText("http://servidor-a")
        window.import_files([str(source)])
        identity = read_torrent(source)
        window._fill_torrents([{"name": "Servidor DEMO", "hash": identity.info_hash_v1}])
        self.assertEqual(window.local_table.item(0, 7).checkState(), Qt.Unchecked)
        self.assertIn("remoto", window.local_table.item(0, 8).text())
        # Cambiar de servidor descarta los datos remotos y oculta el registro anterior.
        window.url_edit.setText("http://servidor-b")
        self.assertEqual(window.local_table.rowCount(), 0)
        self.assertIsNone(window.local_group._remote_torrents)
        self.assertFalse(window.local_group._records[0].included)

    def test_multiple_series_roots_pick_first_with_low_confidence_and_keep_choices(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        other = self.root / "Otra.Serie.S01E01.torrent"
        make_torrent(source)
        make_torrent(other, byte=b"b")
        window = self.window()
        window.import_files([str(source)])
        combo = window.local_table.cellWidget(0, 5)
        combo.setEditText("/archivo/series")
        combo.lineEdit().editingFinished.emit()
        window.import_files([str(other)])
        combo = window.local_table.cellWidget(1, 5)
        # La raíz configurada ocupa el primer lugar; el destino previo del
        # mismo tipo sigue disponible como alternativa manual.
        self.assertEqual(combo.currentText(), DEFAULT_PATHS[1])
        self.assertEqual({combo.itemText(i) for i in range(combo.count())},
                         {DEFAULT_PATHS[1], "/archivo/series"})
        self.assertEqual(window.local_table.item(1, 4).text(), "Baja")
        self.assertNotIn("Elegir destino", window.local_table.item(1, 8).text())
        window.local_table.cellWidget(1, 1).setCurrentText("Película")
        self.assertEqual(window.local_table.cellWidget(1, 5).currentText(), DEFAULT_PATHS[0])

    def test_editing_season_reproposes_destination_for_series(self):
        window = self.window()
        window._app_config = replace(
            window._app_config,
            directories=(DirectoryConfig("/mnt/a", "Serie"), DirectoryConfig("/mnt/b", "Serie")),
        )
        # Dos registros de la misma serie en temporadas y destinos distintos.
        first = self.root / "DEMO.Serie.S01E01.torrent"
        make_torrent(first)
        window.import_files([str(first)])
        window.local_table.cellWidget(0, 5).setEditText("/mnt/a")
        window.local_table.cellWidget(0, 5).lineEdit().editingFinished.emit()
        second = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(second, byte=b"b")
        window.import_files([str(second)])
        window.local_table.cellWidget(1, 5).setEditText("/mnt/b")
        window.local_table.cellWidget(1, 5).lineEdit().editingFinished.emit()
        # Nueva fila de la misma serie en temporada 3: sin coincidencia de
        # temporada cae al destino del título (el primero guardado).
        third = self.root / "DEMO.Serie.S03E01.torrent"
        make_torrent(third, byte=b"c")
        window.import_files([str(third)])
        self.assertEqual(window.local_table.cellWidget(2, 5).currentText(), "/mnt/a")
        # Al corregir la temporada a 2 se reutiliza el destino de esa temporada.
        window.local_table.item(2, 3).setText("2")
        self.assertEqual(window.local_table.cellWidget(2, 5).currentText(), "/mnt/b")

    def test_invalid_destination_does_not_replace_saved_value(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.import_files([str(source)])
        for invalid in ("relativa/series", "/destino\ninyectado"):
            combo = window.local_table.cellWidget(0, 5)
            combo.setEditText(invalid)
            combo.lineEdit().editingFinished.emit()
            self.assertEqual(window.local_table.cellWidget(0, 5).currentText(), DEFAULT_PATHS[1])
            self.assertIn("ruta absoluta", window.local_status_label.text())

    def test_opening_destination_popup_does_not_rebuild_and_close_it(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.import_files([str(source)])
        window.show()
        window.activateWindow()
        QApplication.processEvents()
        combo = window.local_table.cellWidget(0, 5)
        combo.showPopup()
        QApplication.processEvents()
        # Al abrir el popup el lineEdit pierde el foco y emite editingFinished
        # con el texto sin cambios: no debe reconstruirse el desplegable (eso
        # cerraría el popup y haría imposible elegir).
        combo.lineEdit().editingFinished.emit()
        QApplication.processEvents()
        self.assertIs(window.local_table.cellWidget(0, 5), combo)
        self.assertTrue(combo.view().isVisible())

    def test_opening_popup_with_empty_destination_does_not_close_it(self):
        source = self.root / "CON S01E01.torrent"
        self.assertNotEqual(source.name.split('.', 1)[0].upper(), "CON")
        make_torrent(source, name="CON S01E01")
        window = self.window()
        # El título no puede formar una subcarpeta segura: hay una raíz para
        # elegir, pero la propuesta automática queda vacía.
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/series", "Serie", "", True),
        ))
        window.import_files([str(source)])
        window.show()
        window.activateWindow()
        QApplication.processEvents()
        combo = window.local_table.cellWidget(0, 5)
        self.assertIsInstance(combo, QComboBox)
        assert isinstance(combo, QComboBox)
        self.assertEqual(combo.currentText(), "")
        combo.showPopup()
        QApplication.processEvents()
        # editingFinished con el texto vacío sin cambios tampoco debe
        # reconstruir el desplegable ni cerrar el popup.
        editor = combo.lineEdit()
        assert editor is not None
        editor.editingFinished.emit()
        QApplication.processEvents()
        self.assertIs(window.local_table.cellWidget(0, 5), combo)
        self.assertTrue(combo.view().isVisible())
        self.assertEqual(window.local_group._records[0].destination, "")

    def test_missing_or_changed_sources_are_excluded_on_reopen_and_can_be_reimported(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.import_files([str(source)])
        window.local_table.item(0, 2).setText("Mi corrección")
        window.import_files([str(source)])
        self.assertEqual(window.local_table.rowCount(), 1)
        self.assertEqual(window.local_table.item(0, 2).text(), "Mi corrección")
        window.close()
        make_torrent(source, byte=b"b")
        restored = self.window()
        self.assertIn("cambiado", restored.local_table.item(0, 8).text())
        self.assertEqual(restored.local_table.item(0, 7).checkState(), Qt.Unchecked)
        restored.import_files([str(source)])
        self.assertNotIn("cambiado", restored.local_table.item(0, 8).text())
        self.assertEqual(restored.local_table.rowCount(), 1)
        restored.close()
        source.unlink()
        missing = self.window()
        self.assertEqual(missing.local_table.item(0, 7).checkState(), Qt.Unchecked)
        self.assertIn("No se pudo leer", missing.local_table.item(0, 8).text())
        missing.local_table.item(0, 7).setCheckState(Qt.Checked)
        self.assertEqual(missing.local_table.item(0, 7).checkState(), Qt.Unchecked)

    def test_failed_save_reverts_visible_edit_without_claiming_it_was_saved(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.import_files([str(source)])
        title = window.local_table.item(0, 2).text()
        with mock.patch.object(window.local_group._catalog, "save", side_effect=CatalogError("disco lleno")):
            window.local_table.item(0, 2).setText("Corrección que no se pudo guardar")
        self.assertEqual(window.local_table.item(0, 2).text(), title)
        self.assertIn("No se guardó", window.local_status_label.text())
        window.close()
        self.assertEqual(self.window().local_table.item(0, 2).text(), title)

    def test_invalid_torrent_is_retained_as_an_excluded_error_without_altering_source(self):
        source = self.root / "invalido.torrent"
        source.write_bytes(b"no es metainformacion")
        window = self.window()
        window.import_files([str(source)])
        self.assertEqual(window.local_table.rowCount(), 1)
        self.assertEqual(window.local_table.item(0, 7).checkState(), Qt.Unchecked)
        self.assertTrue(window.local_table.item(0, 8).text())
        self.assertEqual(source.read_bytes(), b"no es metainformacion")

    def test_unreadable_catalog_does_not_block_remote_controls_or_get_overwritten(self):
        db = self.root / "review.sqlite3"
        db.write_bytes(b"not a sqlite database")
        window = self.window()
        self.assertFalse(window.local_group.add_button.isEnabled())
        self.assertTrue(window.version_button.isEnabled())
        self.assertIn("No se pudo abrir", window.local_status_label.text())
        self.assertEqual(db.read_bytes(), b"not a sqlite database")

    def test_keyboard_edit_is_saved_after_enter(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.import_files([str(source)])
        window.show()
        window.activateWindow()
        table = window.local_table
        table.setCurrentCell(0, 2)
        table.setFocus()
        QApplication.processEvents()
        QTest.keyClick(table, Qt.Key_F2)
        QApplication.processEvents()
        editor = QApplication.focusWidget()
        self.assertIsInstance(editor, QLineEdit)
        editor.selectAll()
        QTest.keyClicks(editor, "Titulo corregido por teclado")
        QTest.keyClick(editor, Qt.Key_Return)
        QApplication.processEvents()
        self.assertEqual(table.item(0, 2).text(), "Titulo corregido por teclado")
        window.close()
        self.assertEqual(self.window().local_table.item(0, 2).text(), "Titulo corregido por teclado")

    def test_closing_window_commits_the_active_title_editor(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.import_files([str(source)])
        window.show()
        window.activateWindow()
        table = window.local_table
        table.setCurrentCell(0, 2)
        table.setFocus()
        QApplication.processEvents()
        QTest.keyClick(table, Qt.Key_F2)
        QApplication.processEvents()
        editor = QApplication.focusWidget()
        self.assertIsInstance(editor, QLineEdit)
        editor.selectAll()
        QTest.keyClicks(editor, "Pendiente al cerrar")
        window.close()
        QApplication.processEvents()
        self.assertEqual(self.window().local_table.item(0, 2).text(), "Pendiente al cerrar")

    def test_invalid_root_is_not_proposed_and_windows_destinations_remain_verbatim(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        # Sin raíz de series configurada: no se propone ningún destino.
        window._app_config = replace(
            window._app_config,
            directories=(DirectoryConfig("/mnt/descargas/peliculas", "Película"),),
        )
        window.import_files([str(source)])
        self.assertEqual(window.local_table.cellWidget(0, 5).currentText(), "")
        combo = window.local_table.cellWidget(0, 5)
        combo.setEditText(r"D:\Biblioteca\Series")
        combo.lineEdit().editingFinished.emit()
        self.assertEqual(window.local_table.cellWidget(0, 5).currentText(), r"D:\Biblioteca\Series")

    def test_otros_kind_is_selectable_and_proposes_otros_directory(self):
        source = self.root / "DEMO.Documental.torrent"
        make_torrent(source, name="DEMO Documental")
        window = self.window()
        window._app_config = replace(
            window._app_config,
            directories=(DirectoryConfig("/mnt/otros", "Otros"),),
        )
        window.import_files([str(source)])
        kind_combo = window.local_table.cellWidget(0, 1)
        self.assertIn("Otros", [kind_combo.itemText(i) for i in range(kind_combo.count())])
        # El torrent se clasifica como «Sin determinar»; al marcarlo «Otros» se propone su raíz.
        kind_combo.setCurrentText("Otros")
        self.assertEqual(window.local_table.cellWidget(0, 5).currentText(), "/mnt/otros")

    def test_double_click_row_sets_destination_via_browser(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(
            window._app_config,
            directories=(DirectoryConfig("/mnt/descargas/peliculas", "Película"),),
        )
        window.import_files([str(source)])
        window.local_group._browser_opener = lambda _path: "/mnt/descargas/series"
        window.local_group._on_row_double_clicked(0, 0)
        self.assertEqual(window.local_group._records[0].destination, "/mnt/descargas/series")
        self.assertEqual(window.local_table.cellWidget(0, 5).currentText(), "/mnt/descargas/series")

    def test_double_click_title_keeps_editing_and_does_not_open_browser(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=())
        window.import_files([str(source)])
        calls = []
        window.local_group._browser_opener = lambda _path: calls.append(_path) or "/otro"
        window.local_group._on_row_double_clicked(0, 2)  # Título
        self.assertEqual(calls, [])

    def test_double_click_on_a_sorted_row_edits_the_visible_record(self):
        # El orden visual no coincide con el orden de _records tras ordenar:
        # el doble clic debe resolver la fuente de la fila, no su posición.
        sources = []
        for index in range(3):
            source = self.root / f"Pelicula.{index:03d}.2024.1080p.torrent"
            make_torrent(source, f"Pelicula {index:03d} 2024 1080p", byte=bytes([index + 1]))
            sources.append(source)
        window = self.window()
        window.import_files([str(source) for source in sources])
        group = window.local_group
        table = window.local_table
        before = {record.source: record.destination for record in group._records}
        table.sortItems(0, Qt.SortOrder.DescendingOrder)
        QApplication.processEvents()
        visible_source = table.item(0, 0).data(Qt.ItemDataRole.UserRole)
        self.assertEqual(visible_source, str(sources[-1].resolve()))
        opened = []
        group._browser_opener = lambda start: opened.append(start) or "/library/elegido"

        group._on_row_double_clicked(0, 0)

        self.assertEqual(opened, [before[visible_source]])
        after = {record.source: record.destination for record in group._records}
        self.assertEqual(after[visible_source], "/library/elegido")
        for source in sources[:-1]:
            self.assertEqual(after[str(source.resolve())], before[str(source.resolve())])

    def test_remote_refresh_commits_an_active_local_editor(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.import_files([str(source)])
        window.show()
        window.activateWindow()
        table = window.local_table
        table.setCurrentCell(0, 2)
        table.setFocus()
        QApplication.processEvents()
        QTest.keyClick(table, Qt.Key_F2)
        QApplication.processEvents()
        editor = QApplication.focusWidget()
        self.assertIsInstance(editor, QLineEdit)
        editor.selectAll()
        QTest.keyClicks(editor, "Edicion mientras consulta")
        window._fill_torrents([])
        self.assertEqual(table.item(0, 2).text(), "Edicion mientras consulta")

    def test_changing_server_keeps_keyboard_focus_in_the_url_field(self):
        window = self.window()
        window.show()
        window.activateWindow()
        window.url_edit.setFocus()
        QApplication.processEvents()
        window.url_edit.setText("http://127.0.0.1:12345")
        self.assertIs(QApplication.focusWidget(), window.url_edit)

    def test_failed_commit_keeps_window_open_and_error_visible(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.import_files([str(source)])
        window.show()
        window.activateWindow()
        table = window.local_table
        table.setCurrentCell(0, 2)
        table.setFocus()
        QApplication.processEvents()
        QTest.keyClick(table, Qt.Key_F2)
        QApplication.processEvents()
        editor = QApplication.focusWidget()
        editor.selectAll()
        QTest.keyClicks(editor, "No guardado")
        with mock.patch.object(window.local_group._catalog, "save", side_effect=CatalogError("disco lleno")):
            window.close()
        self.assertTrue(window.isVisible())
        self.assertIn("No se guardó", window.local_status_label.text())
        window._fill_torrents([])
        self.assertIn("No se guardó", window.local_status_label.text())

    def test_long_warnings_keep_compact_row_and_full_tooltip(self):
        first = self.root / "DEMO.Serie.S02E01.torrent"
        copy = self.root / "copia.torrent"
        copy.write_bytes(make_torrent(first))
        window = self.window()
        window.import_files([str(first), str(copy)])
        window.local_table.setColumnWidth(7, 150)
        window._fill_torrents([{"name": "DEMO", "hash": read_torrent(first).info_hash_v1}])
        table = window.local_table
        # El texto largo no debe inflar la fila: se recorta y el detalle completo
        # sigue disponible en el tooltip.
        self.assertLessEqual(table.rowHeight(1), table.verticalHeader().defaultSectionSize())
        self.assertEqual(table.item(1, 8).toolTip(), table.item(1, 8).text())

    def test_remove_selected_deletes_rows_without_deleting_torrent_files(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        other = self.root / "DEMO.Otra.S01E01.torrent"
        make_torrent(source)
        make_torrent(other, byte=b"b")
        window = self.window()
        window.import_files([str(source), str(other)])
        self.assertEqual(window.local_table.rowCount(), 2)

        window.local_table.selectRow(0)
        window.local_group.remove_selected()

        self.assertEqual(window.local_table.rowCount(), 1)
        self.assertEqual(window.local_table.item(0, 0).text(), Path(other).name)
        self.assertTrue(source.exists())
        self.assertTrue(other.exists())

    def test_ctrl_a_and_remove_selected_deletes_all_local_rows_only(self):
        first = self.root / "DEMO.Serie.S02E01.torrent"
        second = self.root / "DEMO.Otra.S01E01.torrent"
        make_torrent(first)
        make_torrent(second, byte=b"b")
        window = self.window()
        window.import_files([str(first), str(second)])
        table = window.local_table
        table.setFocus()
        QTest.keyClick(table, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(len(window.local_group._selected_sources()), 2)

        with mock.patch.object(
            QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes,
        ) as question:
            window.local_group.remove_button.click()

        self.assertEqual(question.call_args.args[1], "Eliminar seleccionados")
        self.assertIn("2 revisiones", question.call_args.args[2])
        self.assertTrue(
            question.call_args.args[2].startswith(
                "Se eliminarán 2 revisiones (sin servidor)."
            )
        )
        self.assertIn("otros servidores", question.call_args.args[2])
        self.assertIn("historial de envíos", question.call_args.args[2])
        self.assertEqual(window.local_table.rowCount(), 0)
        self.assertEqual(window.local_group._records, [])
        self.assertTrue(first.exists())
        self.assertTrue(second.exists())

    def test_ctrl_a_bulk_remove_rolls_back_all_rows_on_partial_failure(self):
        first = self.root / "DEMO.Serie.S02E01.torrent"
        second = self.root / "DEMO.Otra.S01E01.torrent"
        make_torrent(first)
        make_torrent(second, byte=b"b")
        window = self.window()
        window.import_files([str(first), str(second)])
        group = window.local_group
        catalog = group._catalog
        assert catalog is not None
        table = window.local_table
        table.setFocus()
        QTest.keyClick(table, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
        real_delete = catalog.delete
        calls = 0

        def fail_second_delete(source, server):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise CatalogError("fallo simulado")
            return real_delete(source, server)

        with mock.patch.object(
            QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes,
        ), mock.patch.object(catalog, "delete", side_effect=fail_second_delete):
            group.remove_button.click()

        self.assertEqual(len(catalog.list_records()), 2)
        self.assertEqual(window.local_table.rowCount(), 2)
        self.assertIn("fallo simulado", group.status_label.text())

    def test_ctrl_a_bulk_remove_can_be_cancelled(self):
        first = self.root / "DEMO.Serie.S02E01.torrent"
        second = self.root / "DEMO.Otra.S01E01.torrent"
        make_torrent(first)
        make_torrent(second, byte=b"b")
        window = self.window()
        window.import_files([str(first), str(second)])
        table = window.local_table
        table.setFocus()
        QTest.keyClick(table, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
        with mock.patch.object(
            QMessageBox, "question", return_value=QMessageBox.StandardButton.No,
        ) as question:
            window.local_group.remove_button.click()

        self.assertEqual(question.call_args.args[1], "Eliminar seleccionados")
        self.assertEqual(window.local_table.rowCount(), 2)
        self.assertEqual(len(window.local_group._records), 2)
        self.assertTrue(first.exists())
        self.assertTrue(second.exists())

    def test_removed_records_do_not_reappear_on_reopen(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.import_files([str(source)])
        window.local_table.selectRow(0)
        window.local_group.remove_selected()
        window.close()
        window.deleteLater()
        QApplication.processEvents()

        reopened = self.window()
        self.assertEqual(reopened.local_table.rowCount(), 0)

    def test_combo_cells_do_not_duplicate_the_item_text(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.import_files([str(source)])
        table = window.local_table
        # El valor lo muestra el desplegable; el item de la celda queda vacío
        # para que no se dibuje un segundo texto (fantasma) debajo.
        self.assertEqual(table.item(0, 1).text(), "")
        self.assertEqual(table.cellWidget(0, 1).currentText(), "Serie")
        self.assertEqual(table.item(0, 5).text(), "")
        self.assertEqual(table.cellWidget(0, 5).currentText(), "/library/series")

    def test_table_applies_item_selection_style(self):
        from PySide6.QtGui import QPalette
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.import_files([str(source)])
        table = window.local_table
        # La selección mantiene los colores activos incluso sin foco, sin
        # QSS heredado por cientos de editores que se mueven al filtrar.
        palette = table.palette()
        for role in (QPalette.ColorRole.Highlight, QPalette.ColorRole.HighlightedText):
            self.assertEqual(palette.color(QPalette.ColorGroup.Inactive, role),
                             palette.color(QPalette.ColorGroup.Active, role))
        table.selectRow(0)
        self.assertIn(0, {index.row() for index in table.selectedIndexes()})

    def _open_cell_editor(self, window, column):
        table = window.local_table
        table.setCurrentCell(0, column)
        table.setFocus()
        QApplication.processEvents()
        QTest.keyClick(table, Qt.Key_F2)
        QApplication.processEvents()
        editor = QApplication.focusWidget()
        self.assertIsInstance(editor, QLineEdit)
        return editor

    def _prepare_window(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.import_files([str(source)])
        window.show()
        window.activateWindow()
        QApplication.processEvents()
        return source, window

    def test_reimporting_a_missing_source_preserves_manual_corrections(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.import_files([str(source)])
        table = window.local_table
        table.item(0, 2).setText("Mi correccion")
        combo = table.cellWidget(0, 5)
        combo.setEditText("/elegido/a/mano")
        combo.lineEdit().editingFinished.emit()
        corrected = window.local_group._records[0]
        self.assertEqual(corrected.title, "Mi correccion")
        self.assertEqual(corrected.destination, "/elegido/a/mano")
        window.close()
        source.unlink()
        restored = self.window()
        restored.import_files([str(source)])
        table = restored.local_table
        record = restored.local_group._records[0]
        self.assertEqual(table.rowCount(), 1)
        self.assertEqual(table.item(0, 2).text(), "Mi correccion")
        self.assertEqual(table.cellWidget(0, 5).currentText(), "/elegido/a/mano")
        self.assertEqual(table.item(0, 7).checkState(), Qt.Unchecked)
        self.assertEqual((record.info_hash_v1, record.info_hash_v2),
                         (corrected.info_hash_v1, corrected.info_hash_v2))
        self.assertIn("No se pudo leer", record.error)
        restored.close()
        again = self.window()
        self.assertEqual(again.local_table.item(0, 2).text(), "Mi correccion")
        self.assertEqual(again.local_table.cellWidget(0, 5).currentText(), "/elegido/a/mano")

    def test_reimporting_a_corrupt_source_preserves_corrections_and_last_identity(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.import_files([str(source)])
        table = window.local_table
        table.item(0, 2).setText("Serie corregida")
        combo = table.cellWidget(0, 5)
        combo.setEditText("/otra/ruta")
        combo.lineEdit().editingFinished.emit()
        corrected = window.local_group._records[0]
        source.write_bytes(b"bytes corruptos")
        window.import_files([str(source)])
        record = window.local_group._records[0]
        self.assertEqual(window.local_table.rowCount(), 1)
        self.assertEqual(record.title, "Serie corregida")
        self.assertEqual(record.destination, "/otra/ruta")
        self.assertEqual((record.info_hash_v1, record.info_hash_v2),
                         (corrected.info_hash_v1, corrected.info_hash_v2))
        self.assertFalse(record.included)
        self.assertIn("Byte inesperado", record.error)
        self.assertIn("Byte inesperado", window.local_table.item(0, 8).text())
        window.close()
        restored = self.window()
        self.assertEqual(restored.local_table.item(0, 2).text(), "Serie corregida")
        self.assertEqual(restored.local_table.cellWidget(0, 5).currentText(), "/otra/ruta")

    def test_reimporting_a_valid_new_identity_resets_proposal_and_exclusion(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.import_files([str(source)])
        window.local_table.item(0, 2).setText("Correccion manual")
        make_torrent(source, byte=b"b")
        window.import_files([str(source)])
        record = window.local_group._records[0]
        self.assertEqual(record.title, "DEMO Serie")
        self.assertEqual(record.destination, DEFAULT_PATHS[1])
        self.assertEqual(record.info_hash_v1, read_torrent(source).info_hash_v1)
        self.assertFalse(record.included)
        self.assertEqual(record.error, "")
        self.assertEqual(window.local_table.item(0, 2).text(), "DEMO Serie")

    def test_closing_with_empty_title_keeps_window_open_and_value_intact(self):
        source, window = self._prepare_window()
        editor = self._open_cell_editor(window, 2)
        editor.selectAll()
        QTest.keyClick(editor, Qt.Key_Backspace)
        window.close()
        QApplication.processEvents()
        self.assertTrue(window.isVisible())
        self.assertIn("título no puede estar vacío", window.local_status_label.text())
        self.assertEqual(window.local_table.item(0, 2).text(), "DEMO Serie")
        self.assertEqual(window.local_group._records[0].title, "DEMO Serie")
        window.close()
        QApplication.processEvents()
        self.assertFalse(window.isVisible())
        self.assertEqual(self.window().local_table.item(0, 2).text(), "DEMO Serie")

    def test_closing_with_invalid_season_keeps_window_open_and_value_intact(self):
        source, window = self._prepare_window()
        editor = self._open_cell_editor(window, 3)
        editor.selectAll()
        QTest.keyClicks(editor, "12a")
        window.close()
        QApplication.processEvents()
        self.assertTrue(window.isVisible())
        self.assertIn("Temporada no válida", window.local_status_label.text())
        self.assertEqual(window.local_table.item(0, 3).text(), "02")
        self.assertEqual(window.local_group._records[0].season, 2)
        window.close()
        QApplication.processEvents()
        self.assertFalse(window.isVisible())
        self.assertEqual(self.window().local_table.item(0, 3).text(), "02")

    def test_closing_with_relative_destination_keeps_window_open_and_value_intact(self):
        source, window = self._prepare_window()
        combo = window.local_table.cellWidget(0, 5)
        line = combo.lineEdit()
        line.setFocus()
        QApplication.processEvents()
        line.selectAll()
        QTest.keyClicks(line, "relativa/series")
        self.assertEqual(combo.currentText(), "relativa/series")
        window.close()
        QApplication.processEvents()
        self.assertTrue(window.isVisible())
        self.assertIn("ruta absoluta", window.local_status_label.text())
        self.assertEqual(window.local_table.cellWidget(0, 5).currentText(), DEFAULT_PATHS[1])
        self.assertEqual(window.local_group._records[0].destination, DEFAULT_PATHS[1])
        window.close()
        QApplication.processEvents()
        self.assertFalse(window.isVisible())
        self.assertEqual(self.window().local_table.cellWidget(0, 5).currentText(), DEFAULT_PATHS[1])

    def test_remote_results_do_not_hide_a_rejected_local_edit(self):
        source, window = self._prepare_window()
        editor = self._open_cell_editor(window, 2)
        editor.selectAll()
        QTest.keyClick(editor, Qt.Key_Backspace)
        window.close()
        QApplication.processEvents()
        self.assertTrue(window.isVisible())
        identity = read_torrent(source)
        window._fill_torrents([{"name": "Remoto DEMO", "hash": identity.info_hash_v1}])
        self.assertIn("título no puede estar vacío", window.local_status_label.text())
        self.assertEqual(window.local_table.item(0, 2).text(), "DEMO Serie")
        self.assertEqual(window.local_table.item(0, 7).checkState(), Qt.Unchecked)

    def test_import_corrections_and_destination_survive_reopening_without_remote_results(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        original = make_torrent(source)
        window = self.window()
        window.import_files([str(source)])
        table = window.local_table
        self.assertEqual(table.rowCount(), 1)
        self.assertEqual(table.cellWidget(0, 5).currentText(), DEFAULT_PATHS[1])
        table.item(0, 2).setText("Serie corregida")
        table.item(0, 3).setText("3")
        destination = table.cellWidget(0, 5)
        destination.setEditText("/biblioteca/conservar/serie personalizada")
        destination.lineEdit().editingFinished.emit()
        window._fill_torrents([{"name": "Dato remoto DEMO", "hash": "b" * 40}])
        window.close()
        restored = self.window()
        table = restored.local_table
        self.assertEqual(table.rowCount(), 1)
        self.assertEqual(table.item(0, 2).text(), "Serie corregida")
        self.assertEqual(table.item(0, 3).text(), "03")
        self.assertEqual(table.cellWidget(0, 5).currentText(), "/biblioteca/conservar/serie personalizada")
        self.assertEqual(restored.torrents_table.rowCount(), 0)
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(restored.torrents_table.editTriggers(), QAbstractItemView.NoEditTriggers)
        for column in (0, 4, 7):
            self.assertFalse(table.item(0, column).flags() & Qt.ItemIsEditable)


    def test_imported_records_are_stamped_with_the_active_server(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.url_edit.setText("http://servidor-a")
        window.import_files([str(source)])
        self.assertEqual(window.local_group._records[0].server, "http://servidor-a")

    def test_destinations_are_not_reused_across_servers(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.url_edit.setText("http://servidor-a")
        window._app_config = replace(
            window._app_config,
            directories=(DirectoryConfig("/mnt/a", "Serie", "http://servidor-a"),),
        )
        window.import_files([str(source)])
        combo = window.local_table.cellWidget(0, 5)
        combo.setEditText("/mnt/a/serie-especifica")
        combo.lineEdit().editingFinished.emit()
        self.assertEqual(window.local_group._records[0].server, "http://servidor-a")
        # Cambia de servidor: el destino anterior no debe ofrecerse.
        window.url_edit.setText("http://servidor-b")
        window._app_config = replace(
            window._app_config,
            directories=(DirectoryConfig("/mnt/b", "Serie", "http://servidor-b"),),
        )
        other = self.root / "DEMO.Serie.S02E02.torrent"
        make_torrent(other, byte=b"b")
        window.import_files([str(other)])
        # Solo el registro del servidor B queda visible; el de A se oculta.
        self.assertEqual(window.local_table.rowCount(), 1)
        combo_b = window.local_table.cellWidget(0, 5)
        self.assertEqual(combo_b.currentText(), "/mnt/b")
        choices = {combo_b.itemText(i) for i in range(combo_b.count())}
        self.assertNotIn("/mnt/a/serie-especifica", choices)

    def test_review_list_shows_only_the_current_server_records(self):
        first = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(first)
        window = self.window()
        window.url_edit.setText("http://servidor-a")
        window.import_files([str(first)])
        self.assertEqual(window.local_table.rowCount(), 1)
        self.assertEqual(window.local_table.item(0, 0).text(), Path(first).name)
        # Cambiar de servidor oculta el registro del servidor anterior.
        window.url_edit.setText("http://servidor-b")
        self.assertEqual(window.local_table.rowCount(), 0)
        second = self.root / "DEMO.Serie.S02E02.torrent"
        make_torrent(second, byte=b"b")
        window.import_files([str(second)])
        self.assertEqual(window.local_table.rowCount(), 1)
        self.assertEqual(window.local_table.item(0, 0).text(), Path(second).name)
        # Volver al servidor A muestra solo su registro.
        window.url_edit.setText("http://servidor-a")
        self.assertEqual(window.local_table.rowCount(), 1)
        self.assertEqual(window.local_table.item(0, 0).text(), Path(first).name)


    def test_confidence_reflects_a_single_root_even_when_type_is_unknown(self):
        source = self.root / "misterio.torrent"
        make_torrent(source, name="misterio")
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/mnt/general", "Sin determinar", "", False),
        ))
        window.import_files([str(source)])
        record = window.local_group._records[0]
        self.assertEqual(record.kind, "Sin determinar")
        self.assertEqual(record.destination, "/mnt/general")
        self.assertEqual(record.confidence, "alta")
        self.assertEqual(window.local_table.item(0, 4).text(), "Alta")

    def test_multiple_roots_pick_the_first_with_low_confidence_and_manual_choice_wins(self):
        source = self.root / "Demo.S01E01.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/series/a", "Serie", "", False),
            DirectoryConfig("/series/b", "Serie", "", False),
        ))
        window.import_files([str(source)])
        record = window.local_group._records[0]
        self.assertEqual(record.destination, "/series/a")
        self.assertEqual(record.confidence, "baja")

        combo = window.local_table.cellWidget(0, 5)
        combo.setEditText("/series/b")
        combo.lineEdit().editingFinished.emit()
        record = window.local_group._records[0]
        self.assertEqual(record.destination, "/series/b")
        self.assertEqual(record.confidence, "manual")

        title_item = window.local_table.item(0, 2)
        assert title_item is not None
        title_item.setText("Otro título")
        record = window.local_group._records[0]
        self.assertEqual(record.title, "Otro título")
        self.assertEqual(record.confidence, "manual")
        self.assertEqual(record.destination, "/series/b")

    def test_unsafe_title_has_no_destination_and_low_confidence(self):
        source = self.root / "CON S01E01.torrent"
        self.assertNotEqual(source.name.split('.', 1)[0].upper(), "CON")
        make_torrent(source, name="CON S01E01")
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/series", "Serie", "", True),
        ))
        window.import_files([str(source)])
        record = window.local_group._records[0]
        self.assertEqual(record.title, "CON")
        self.assertEqual(record.destination, "")
        self.assertEqual(record.confidence, "baja")
        self.assertIn("Elegir destino", window.local_table.item(0, 8).text())

    def test_movie_year_and_quality_produce_a_coherent_title_and_destination(self):
        # El año entre paréntesis es la señal explícita que separa el metadato
        # del título; un año suelto puede formar parte del nombre.
        source = self.root / "Oppenheimer.(2023).1080p.BluRay.torrent"
        make_torrent(source, name="Oppenheimer 2023 1080p BluRay")
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/pelis", "Película", "", True),
        ))
        window.import_files([str(source)])
        record = window.local_group._records[0]
        self.assertEqual(record.kind, "Película")
        self.assertEqual(record.title, "Oppenheimer (2023)")
        self.assertEqual(record.quality, "1080p")
        self.assertEqual(record.destination, "/pelis/Oppenheimer (2023)")
        self.assertEqual(record.confidence, "alta")
        self.assertEqual(window.local_table.item(0, 2).text(), "Oppenheimer (2023)")

    def test_single_fallback_root_has_medium_confidence(self):
        source = self.root / "Peli.2023.1080p.torrent"
        make_torrent(source, name="Peli 2023 1080p")
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/mnt/general", "Sin determinar", "", False),
        ))
        window.import_files([str(source)])
        record = window.local_group._records[0]
        self.assertEqual(record.kind, "Película")
        self.assertEqual(record.destination, "/mnt/general")
        self.assertEqual(record.confidence, "media")


    def test_catalog_title_does_not_hide_an_ambiguous_destination_confidence(self):
        first = self.root / "Mi.Serie.S01E01.torrent"
        second = self.root / "MI_SERIE_S01E01.torrent"
        make_torrent(first)
        make_torrent(second, byte=b"b")
        window = self.window()
        window._app_config = replace(window._app_config, directories=())
        window.import_files([str(first)])
        self.assertEqual(window.local_group._records[0].destination, "")
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/series/a", "Serie", "", False),
            DirectoryConfig("/series/b", "Serie", "", False),
        ))
        window.import_files([str(second)])
        record = window.local_group._records[1]
        self.assertEqual(record.title, "Mi Serie")
        self.assertEqual(record.destination, "/series/a")
        self.assertEqual(record.confidence, "baja")

    def test_editing_season_keeps_low_confidence_for_an_ambiguous_destination(self):
        source = self.root / "Demo.Serie.S01E01.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/series/a", "Serie", "", False),
            DirectoryConfig("/series/b", "Serie", "", False),
        ))
        window.import_files([str(source)])
        self.assertEqual(window.local_group._records[0].confidence, "baja")
        season_item = window.local_table.item(0, 3)
        assert season_item is not None
        season_item.setText("2")
        record = window.local_group._records[0]
        self.assertEqual(record.season, 2)
        self.assertEqual(record.destination, "/series/a")
        self.assertEqual(record.confidence, "baja")
        confidence_item = window.local_table.item(0, 4)
        assert confidence_item is not None
        self.assertEqual(confidence_item.text(), "Baja")

    def test_editing_title_keeps_low_confidence_and_the_next_season_inherits_it(self):
        first = self.root / "Demo.Serie.S01E01.torrent"
        second = self.root / "Demo.Serie.Corregida.S02E01.torrent"
        make_torrent(first)
        make_torrent(second, byte=b"b")
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/series/a", "Serie", "", False),
            DirectoryConfig("/series/b", "Serie", "", False),
        ))
        window.import_files([str(first)])
        title_item = window.local_table.item(0, 2)
        assert title_item is not None
        title_item.setText("Demo Serie Corregida")
        corrected = window.local_group._records[0]
        self.assertEqual(corrected.title, "Demo Serie Corregida")
        self.assertEqual(corrected.destination, "/series/a")
        self.assertEqual(corrected.confidence, "baja")
        window.import_files([str(second)])
        inherited = next(record for record in window.local_group._records
                         if record.source == str(second))
        self.assertEqual(inherited.title, "Demo Serie Corregida")
        self.assertEqual(inherited.destination, "/series/a")
        self.assertEqual(inherited.confidence, "baja")
        inherited_confidence = window.local_table.item(1, 4)
        assert inherited_confidence is not None
        self.assertEqual(inherited_confidence.text(), "Baja")

    def test_editing_kind_keeps_low_confidence_when_the_new_kind_is_ambiguous(self):
        source = self.root / "Demo.Serie.S01E01.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/series/a", "Serie", "", False),
            DirectoryConfig("/series/b", "Serie", "", False),
            DirectoryConfig("/films/a", "Película", "", False),
            DirectoryConfig("/films/b", "Película", "", False),
        ))
        window.import_files([str(source)])
        self.assertEqual(window.local_group._records[0].confidence, "baja")
        kind_selector = window.local_table.cellWidget(0, 1)
        assert isinstance(kind_selector, QComboBox)
        kind_selector.setCurrentText("Película")
        record = window.local_group._records[0]
        self.assertEqual(record.kind, "Película")
        self.assertEqual(record.destination, "/films/a")
        self.assertEqual(record.confidence, "baja")
        confidence_item = window.local_table.item(0, 4)
        assert confidence_item is not None
        self.assertEqual(confidence_item.text(), "Baja")

    def test_editing_title_marks_manual_when_the_destination_is_unambiguous(self):
        source = self.root / "Demo.Serie.S01E01.torrent"
        make_torrent(source)
        window = self.window()
        window.import_files([str(source)])
        self.assertEqual(window.local_group._records[0].confidence, "alta")
        title_item = window.local_table.item(0, 2)
        assert title_item is not None
        title_item.setText("Título corregido")
        record = window.local_group._records[0]
        self.assertEqual(record.destination, DEFAULT_PATHS[1])
        self.assertEqual(record.confidence, "manual")
        # Una decisión del usuario sobre un destino inequívoco se presenta
        # como Alta; la procedencia «manual» solo vive en el registro.
        confidence_item = window.local_table.item(0, 4)
        assert confidence_item is not None
        self.assertEqual(confidence_item.text(), "Alta")

    def test_manual_destination_choice_survives_a_season_edit(self):
        source = self.root / "Demo.Serie.S01E01.torrent"
        make_torrent(source)
        window = self.window()
        window._app_config = replace(window._app_config, directories=(
            DirectoryConfig("/series/a", "Serie", "", False),
            DirectoryConfig("/series/b", "Serie", "", False),
        ))
        window.import_files([str(source)])
        combo = window.local_table.cellWidget(0, 5)
        assert isinstance(combo, QComboBox)
        combo.setEditText("/series/b")
        editor = combo.lineEdit()
        assert editor is not None
        editor.editingFinished.emit()
        self.assertEqual(window.local_group._records[0].confidence, "manual")
        season_item = window.local_table.item(0, 3)
        assert season_item is not None
        season_item.setText("2")
        record = window.local_group._records[0]
        self.assertEqual(record.destination, "/series/b")
        self.assertEqual(record.confidence, "manual")

    def test_cleared_destination_is_not_reproposed_on_a_title_edit(self):
        source = self.root / "Demo.Serie.S01E01.torrent"
        make_torrent(source)
        window = self.window()
        window.import_files([str(source)])
        combo = window.local_table.cellWidget(0, 5)
        assert isinstance(combo, QComboBox)
        combo.setEditText("")
        editor = combo.lineEdit()
        assert editor is not None
        editor.editingFinished.emit()
        self.assertEqual(window.local_group._records[0].destination, "")
        self.assertEqual(window.local_group._records[0].confidence, "manual")
        # Sin destino la etiqueta vuelve a Baja aunque la procedencia siga
        # siendo «manual»: la columna nunca promete más de lo que hay.
        empty_confidence = window.local_table.item(0, 4)
        assert empty_confidence is not None
        self.assertEqual(empty_confidence.text(), "Baja")
        title_item = window.local_table.item(0, 2)
        assert title_item is not None
        title_item.setText("Título corregido")
        record = window.local_group._records[0]
        self.assertEqual(record.destination, "")
        self.assertEqual(record.confidence, "manual")
        warnings_item = window.local_table.item(0, 8)
        assert warnings_item is not None
        self.assertIn("Elegir destino", warnings_item.text())

    # --- estado, bloqueo de edición y reenvío --------------------------

    STATUS_COLUMN = 6

    def _status_text(self, window, row=0):
        item = window.local_table.item(row, self.STATUS_COLUMN)
        assert item is not None
        return item.text()

    def _sent_window(self, name="DEMO.Serie.S02E01.torrent", result="ok"):
        source = self.root / name
        make_torrent(source)
        window = self.window()
        window.url_edit.setText("http://servidor-a")
        window.import_files([str(source)])
        record = next(r for r in window.local_group._records if r.source == str(source.resolve()))
        window.local_group._catalog.record_send(
            record, "http://servidor-a", "2026-12-04T10:00:00+00:00", result
        )
        window.local_group.refresh()
        return source, window, record

    def test_sent_record_blocks_resend_and_location_but_allows_metadata_without_query(self):
        _source, window, _record = self._sent_window()
        table = window.local_table
        self.assertEqual(self._status_text(window), "Sin comprobar")
        self.assertEqual(table.item(0, 7).checkState(), Qt.Unchecked)
        self.assertFalse(table.item(0, 7).flags() & Qt.ItemIsEnabled)
        self.assertTrue(table.item(0, 2).flags() & Qt.ItemIsEditable)
        self.assertTrue(table.item(0, 3).flags() & Qt.ItemIsEditable)
        self.assertTrue(table.cellWidget(0, 1).isEnabled())
        self.assertFalse(table.cellWidget(0, 5).isEnabled())
        self.assertEqual(window.local_group.included_records(), [])
        window.local_group._render()

    def test_sent_metadata_can_be_edited_but_include_and_unchecked_destination_are_rejected(self):
        _source, window, record = self._sent_window()
        group = window.local_group
        group._change(record.source, title="Título cambiado", season=9)
        group._change(record.source, included=True)
        group._choose_destination(record.source, "/otra/ruta")
        # Corregir metadatos no autoriza reenvío ni modifica el historial.
        window.local_table.item(0, 2).setText("Edición por tabla")
        window.local_table.item(0, 7).setCheckState(Qt.Checked)
        saved = next(r for r in group._records if r.source == record.source)
        self.assertEqual(saved.title, "Edición por tabla")
        self.assertEqual(saved.season, 9)
        self.assertEqual(saved.destination, record.destination)
        self.assertFalse(saved.included)
        self.assertIn("se envió", group.status_label.text().lower())
        self.assertEqual(group._catalog.list_sends()[0].title, record.title)
        self.assertEqual(window.local_table.item(0, 2).text(), "Edición por tabla")
        self.assertEqual(window.local_table.item(0, 7).checkState(), Qt.Unchecked)

    def test_sent_record_refreshes_present_absent_and_unreliable(self):
        source, window, record = self._sent_window()
        identity = read_torrent(source)
        window._fill_torrents([{"name": "Servidor DEMO", "hash": identity.info_hash_v1}])
        self.assertEqual(self._status_text(window), "Enviado · presente")
        window._fill_torrents([])
        self.assertEqual(self._status_text(window), "Enviado · ausente")
        self.assertNotIn("ausente", window.local_table.item(0, 8).text().lower())
        self.assertFalse(window.local_group._send_locked(record))
        title_item = window.local_table.item(0, 2)
        checkbox = window.local_table.item(0, 7)
        assert title_item is not None and checkbox is not None
        self.assertTrue(title_item.flags() & Qt.ItemFlag.ItemIsEditable)
        self.assertTrue(window.local_table.cellWidget(0, 5).isEnabled())
        self.assertTrue(checkbox.flags() & Qt.ItemFlag.ItemIsEnabled)
        self.assertEqual(checkbox.checkState(), Qt.CheckState.Unchecked)
        checkbox.setCheckState(Qt.CheckState.Checked)
        self.assertEqual(len(window.local_group.included_records()), 1)
        # Una consulta fallida no puede convertir la ausencia en un hecho.
        window.local_group.set_remote_unreliable()
        self.assertEqual(self._status_text(window), "Sin comprobar")
        self.assertTrue(window.local_table.item(0, 2).flags() & Qt.ItemIsEditable)
        self.assertFalse(window.local_table.cellWidget(0, 5).isEnabled())

    def test_absent_sent_record_can_be_marked_only_until_presence_becomes_unknown(self):
        _source, window, record = self._sent_window()
        group = window.local_group
        history = group._catalog.list_sends()
        window._fill_torrents([])
        group._change(record.source, included=True)
        self.assertEqual(len(group.included_records()), 1)
        group.set_remote_unreliable()
        self.assertFalse(group.included_records())
        window._fill_torrents([])
        self.assertFalse(group.included_records())
        self.assertEqual(group._catalog.list_sends(), history)

    def test_successful_send_does_not_assert_presence_without_a_remote_query(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.url_edit.setText("http://servidor-a")
        window.import_files([str(source)])
        record = window.local_group._records[0]
        window.local_group.record_send(
            record, "http://servidor-a", "2026-12-04T10:00:00+00:00", "ok"
        )
        # El POST aceptado bloquea el reenvío, pero no acredita identidad
        # remota: la presencia solo la confirma una consulta completa.
        self.assertEqual(self._status_text(window), "Sin comprobar")
        self.assertEqual(window.local_group.included_records(), [])
        self.assertTrue(window.local_group._send_locked(record))
        title_item = window.local_table.item(0, 2)
        assert title_item is not None
        self.assertTrue(title_item.flags() & Qt.ItemFlag.ItemIsEditable)

    def test_remote_entry_without_full_identity_cannot_prove_absence(self):
        source, window, _record = self._sent_window()
        # El hash truncado no identifica la entrada: no se puede descartar que
        # sea el torrent buscado, así que tampoco demuestra su ausencia.
        window._fill_torrents([{"name": "Entrada sin hash completo", "hash": "a" * 39}])
        self.assertEqual(self._status_text(window), "Sin comprobar")

    def test_incomplete_local_identity_cannot_prove_remote_absence(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.url_edit.setText("http://servidor-a")
        window.import_files([str(source)])
        record = replace(window.local_group._records[0],
                         info_hash_v1=None, info_hash_v2=None)
        window.local_group.set_remote_torrents([])
        self.assertIsNone(window.local_group._remote_present(record))

    def test_v2_only_record_cannot_be_declared_absent_from_a_truncated_remote_hash(self):
        _source, window, record = self._sent_window()
        v2 = "d" * 64
        v2_record = replace(record, info_hash_v1=None, info_hash_v2=v2)
        # El refresco relee el catálogo: la identidad v2 debe estar persistida,
        # no solo en la copia en memoria, para sobrevivir a esa recarga.
        catalog = window.local_group._catalog
        assert catalog is not None
        catalog.save(v2_record)
        catalog.record_send(
            v2_record, "http://servidor-a", "2026-12-04T10:01:00+00:00", "ok"
        )
        window.local_group.refresh()
        self.assertEqual(self._status_text(window), "Sin comprobar")
        # qBittorrent puede devolver el v2 truncado en «hash»: esa entrada
        # podría ser el torrent buscado, así que no demuestra su ausencia.
        window.local_group.set_remote_torrents([{"name": "v2", "hash": v2[:40]}])
        self.assertEqual(self._status_text(window), "Sin comprobar")
        self.assertIsNone(window.local_group._remote_present(v2_record))
        # Con la identidad v2 completa sí se demuestra la presencia.
        window.local_group.set_remote_torrents([
            {"name": "v2", "hash": v2[:40], "infohash_v2": v2},
        ])
        self.assertEqual(self._status_text(window), "Enviado · presente")

    def test_truncated_v2_does_not_match_a_local_v1_identity(self):
        _source, window, record = self._sent_window()
        v2 = "d" * 64
        # El hash genérico truncado de un torrent v2 no se interpreta como v1:
        # una v1 local igual al prefijo no puede darse por presente.
        window.local_group.set_remote_torrents([
            {"name": "v2", "hash": v2[:40], "infohash_v2": v2},
        ])
        fake_v1 = replace(record, info_hash_v1=v2[:40], info_hash_v2=None)
        self.assertIsNone(window.local_group._remote_present(fake_v1))

    def test_another_window_can_correct_metadata_without_unlocking_a_concurrent_send(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        first, second = self.window(), self.window()
        for window in (first, second):
            window.url_edit.setText("http://servidor-a")
            window.import_files([str(source)])
        record = next(r for r in first.local_group._records if r.source == str(source.resolve()))
        first.local_group.record_send(
            record, "http://servidor-a", "2026-12-04T10:00:00+00:00", "ok"
        )
        # La segunda ventana puede corregir la ficha sin alterar el envío.
        second.local_group._change(record.source, title="Título corregido")
        saved = next(r for r in second.local_group._records if r.source == record.source)
        self.assertEqual(saved.title, "Título corregido")
        self.assertEqual(second.local_table.item(0, 2).text(), "Título corregido")
        self.assertEqual(second.local_group._catalog.list_sends()[0].title, "DEMO Serie")
        second.local_group._change(record.source, included=True)
        self.assertEqual(second.local_group.included_records(), [])
        self.assertIn("se envió", second.local_group.status_label.text().lower())

    def test_stale_window_edit_does_not_revert_another_windows_field(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        first, second = self.window(), self.window()
        for window in (first, second):
            window.import_files([str(source)])
        path = str(source.resolve())
        first.local_group._change(path, destination="/library/otra")
        second.local_group._change(path, title="Título segundo")
        saved = next(r for r in second.local_group._records if r.source == path)
        self.assertEqual(saved.destination, "/library/otra")
        self.assertEqual(saved.title, "Título segundo")

    def test_stale_window_reimport_does_not_overwrite_edits_from_another_window(self):
        # La ventana que reimporta no ha visto la fila creada y corregida por
        # la otra: decidir con su copia vacía reescribiría título y destino.
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        first, second = self.window(), self.window()
        path = str(source.resolve())
        first.import_files([str(source)])
        first.local_group._change(path, title="Título corregido")
        first.local_group._change(path, destination="/library/series/Carpeta")
        self.assertEqual(second.local_group._records, [])

        second.import_files([str(source)])

        saved = next(r for r in second.local_group._catalog.list_records() if r.source == path)
        self.assertEqual(saved.title, "Título corregido")
        self.assertEqual(saved.destination, "/library/series/Carpeta")
        self.assertEqual(second.local_table.item(0, 2).text(), "Título corregido")

    def test_stale_window_reimport_cannot_unlock_a_sent_row(self):
        # Un envío ya auditado no debe quedar «Incluir» en disco aunque la
        # reimportación no pueda completar la conciliación posterior.
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        first, second = self.window(), self.window()
        for window in (first, second):
            window.url_edit.setText("http://servidor-a")
        path = str(source.resolve())
        first.import_files([str(source)])
        record = next(r for r in first.local_group._records if r.source == path)
        first.local_group.record_send(
            record, "http://servidor-a", "2026-12-04T10:00:00+00:00", "ok"
        )
        self.assertEqual(second.local_group._records, [])

        with mock.patch.object(second.local_group, "_reconcile_locks", return_value=False):
            second.import_files([str(source)])

        saved = next(r for r in second.local_group._catalog.list_records() if r.source == path)
        self.assertFalse(saved.included)
        self.assertTrue(second.local_group._send_locked(saved))

    def test_editing_one_server_row_does_not_touch_the_homonymous_row(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.url_edit.setText("http://servidor-a")
        window.import_files([str(source)])
        path = str(source.resolve())
        catalog = window.local_group._catalog
        assert catalog is not None
        record = next(r for r in catalog.list_records() if r.source == path)
        # Otra ventana creó la misma ruta para otro servidor; la fila de A no
        # deja de existir ni se convierte en la de B.
        catalog.save(replace(record, server="http://servidor-b",
                             title="Título B",
                             destination="/library/series/otra-carpeta"))

        window.local_group._change(
            path, title="Título intruso", destination="/library/movies/intruso"
        )

        saved = {r.server: r for r in catalog.list_records() if r.source == path}
        self.assertEqual(set(saved), {"http://servidor-a", "http://servidor-b"})
        self.assertEqual(saved["http://servidor-a"].title, "Título intruso")
        self.assertEqual(saved["http://servidor-a"].destination, "/library/movies/intruso")
        self.assertEqual(saved["http://servidor-b"].title, "Título B")
        self.assertEqual(saved["http://servidor-b"].destination, "/library/series/otra-carpeta")

    def test_remove_selected_does_not_delete_a_row_of_another_server(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.url_edit.setText("http://servidor-a")
        window.import_files([str(source)])
        path = str(source.resolve())
        catalog = window.local_group._catalog
        assert catalog is not None
        record = next(r for r in catalog.list_records() if r.source == path)
        catalog.save(replace(record, server="http://servidor-b"))

        window.local_table.selectRow(0)
        window.local_group.remove_selected()

        remaining = catalog.list_records()
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0].server, "http://servidor-b")
        self.assertEqual(window.local_table.rowCount(), 0)

    def test_same_path_can_have_independent_reviews_on_two_servers(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        path = str(source.resolve())
        window.url_edit.setText("http://servidor-a")
        window.import_files([str(source)])
        group = window.local_group
        group._change(path, title="Título de A")

        window.url_edit.setText("http://servidor-b")
        window.import_files([str(source)])

        by_server = {r.server: r for r in group._records if r.source == path}
        self.assertEqual(set(by_server), {"http://servidor-a", "http://servidor-b"})
        self.assertEqual(by_server["http://servidor-a"].title, "Título de A")
        self.assertNotEqual(by_server["http://servidor-b"].title, "Título de A")

        # Editar B no reescribe A.
        group._change(path, title="Título de B")
        by_server = {r.server: r for r in group._records if r.source == path}
        self.assertEqual(by_server["http://servidor-a"].title, "Título de A")
        self.assertEqual(by_server["http://servidor-b"].title, "Título de B")

        # Desmarcar y borrar B tampoco alcanza a A.
        group._clear_included(path, "http://servidor-b")
        by_server = {r.server: r for r in group._records if r.source == path}
        self.assertTrue(by_server["http://servidor-a"].included)
        self.assertFalse(by_server["http://servidor-b"].included)
        assert group._catalog is not None
        self.assertTrue(group._catalog.delete(path, "http://servidor-b"))
        remaining = group._catalog.list_records()
        self.assertEqual(
            [(r.server, r.source) for r in remaining],
            [("http://servidor-a", path)],
        )

    def test_a_stale_callback_for_another_server_cannot_edit_the_active_row(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        path = str(source.resolve())
        window.url_edit.setText("http://servidor-a")
        window.import_files([str(source)])
        group = window.local_group
        group._change(path, title="Título de A")
        window.url_edit.setText("http://servidor-b")
        window.import_files([str(source)])
        group._change(path, title="Título de B")

        # Una señal capturada al dibujar A llega tarde, ya con B activo.
        group._change(path, "http://servidor-a", title="Intruso")

        by_server = {r.server: r for r in group._records if r.source == path}
        self.assertEqual(by_server["http://servidor-a"].title, "Título de A")
        self.assertEqual(by_server["http://servidor-b"].title, "Título de B")
        # La misma señal, con su servidor correcto, sí edita solo esa fila.
        group._change(path, "http://servidor-b", title="Título de B corregido")
        by_server = {r.server: r for r in group._records if r.source == path}
        self.assertEqual(by_server["http://servidor-a"].title, "Título de A")
        self.assertEqual(by_server["http://servidor-b"].title, "Título de B corregido")

    def test_send_history_is_scoped_by_server_for_the_same_path(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        path = str(source.resolve())
        window.url_edit.setText("http://servidor-a")
        window.import_files([str(source)])
        window.url_edit.setText("http://servidor-b")
        window.import_files([str(source)])
        group = window.local_group
        by_server = {r.server: r for r in group._records if r.source == path}

        group.record_send(
            by_server["http://servidor-a"], "http://servidor-a",
            "2026-12-04T10:00:00+00:00", "ok",
        )

        # Un envío a A no bloquea ni marca la revisión homónima de B.
        self.assertTrue(group._is_sent(by_server["http://servidor-a"]))
        self.assertFalse(group._is_sent(by_server["http://servidor-b"]))
        window.url_edit.setText("http://servidor-a")
        self.assertIsNone(group.send_record(path, "http://servidor-a"))
        window.url_edit.setText("http://servidor-b")
        self.assertEqual(
            group.send_record(path, "http://servidor-b").server,
            "http://servidor-b",
        )

        # Desmarcar A desde B solo cambia la fila de A.
        group._clear_included(path, "http://servidor-a")
        stored = {r.server: r for r in group._catalog.list_records() if r.source == path}
        self.assertFalse(stored["http://servidor-a"].included)
        self.assertTrue(stored["http://servidor-b"].included)

    def test_unreadable_reimport_in_another_server_does_not_mark_the_other_review(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        path = str(source.resolve())
        window.url_edit.setText("http://servidor-a")
        window.import_files([str(source)])
        group = window.local_group
        group._change(path, title="Título de A")
        source.write_bytes(b"no es bencode")

        window.url_edit.setText("http://servidor-b")
        window.import_files([str(source)])

        by_server = {r.server: r for r in group._records if r.source == path}
        self.assertEqual(by_server["http://servidor-a"].title, "Título de A")
        self.assertEqual(by_server["http://servidor-a"].error, "")
        self.assertNotEqual(by_server["http://servidor-b"].error, "")
        self.assertEqual(
            group._catalog.list_records().__len__(),
            len([r for r in group._catalog.list_records() if r.source == path]),
        )

    def test_reimporting_offline_does_not_duplicate_a_review_of_a_server(self):
        # Compatibilidad sin conexión con la misma ruta: la revisión de A sigue
        # guardada, no aparece en la tabla sin conexión y reimportar el archivo
        # no crea un duplicado «sin servidor».
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.url_edit.setText("http://servidor-a")
        window.import_files([str(source)])
        path = str(source.resolve())
        group = window.local_group
        group._change(path, title="Título de A")

        window._app_config = replace(window._app_config, connection_mode="offline")
        group.refresh()
        self.assertEqual(window.local_table.rowCount(), 0)
        self.assertIn("1 de otro servidor", group.count_label.text())

        window.import_files([str(source)])

        catalog = group._catalog
        assert catalog is not None
        stored = [r for r in catalog.list_records() if r.source == path]
        self.assertEqual([r.server for r in stored], ["http://servidor-a"])
        self.assertEqual(stored[0].title, "Título de A")
        self.assertEqual(window.local_table.rowCount(), 0)
        message = group.status_label.text()
        self.assertIn(source.name, message)
        self.assertIn("http://servidor-a", message)

        # Al recuperar la conexión la revisión sigue intacta y visible.
        window._app_config = replace(window._app_config, connection_mode="local")
        group.refresh()
        self.assertEqual(window.local_table.rowCount(), 1)
        title_item = window.local_table.item(0, 2)
        assert title_item is not None
        self.assertEqual(title_item.text(), "Título de A")

    def test_offline_mode_cannot_edit_uncheck_or_remove_another_servers_rows(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.url_edit.setText("http://servidor-a")
        window.import_files([str(source)])
        path = str(source.resolve())
        group = window.local_group
        catalog = group._catalog
        assert catalog is not None
        before = next(r for r in catalog.list_records() if r.source == path)

        window._app_config = replace(window._app_config, connection_mode="offline")
        group.refresh()

        # Ni la edición sin servidor ni una señal tardía con el servidor de la
        # fila alcanzan a la revisión de A.
        group._change(path, title="Intruso sin conexión")
        group._change(path, "http://servidor-a", title="Señal tardía")
        window.local_table.selectRow(0)
        group.remove_selected()

        stored = next(r for r in catalog.list_records() if r.source == path)
        self.assertEqual(stored, before)
        # Sin conexión no se puede enviar una revisión de un servidor.
        self.assertIsNone(group.send_record(path))
        self.assertTrue(group.send_blocked(path))
        self.assertEqual(group.included_records(), [])

    def test_two_windows_edit_the_same_path_on_two_servers_without_mixing(self):
        # Dos ventanas sobre el mismo catálogo, cada una en un servidor: las
        # ediciones y el borrado de una no alcanzan a la fila homónima de la
        # otra, y cada ventana solo dibuja la suya.
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        path = str(source.resolve())
        first, second = self.window(), self.window()
        first.url_edit.setText("http://servidor-a")
        second.url_edit.setText("http://servidor-b")
        first.import_files([str(source)])
        second.import_files([str(source)])

        first.local_group._change(path, title="Título de A")
        second.local_group._change(path, title="Título de B")
        first.local_group._change(path, "http://servidor-a",
                                  destination="/library/movies/para-a")
        second.local_group._change(path, "http://servidor-b",
                                   destination="/library/series/para-b")

        catalog = first.local_group._catalog
        assert catalog is not None
        by_server = {
            r.server: r for r in catalog.list_records() if r.source == path
        }
        self.assertEqual(set(by_server), {"http://servidor-a", "http://servidor-b"})
        self.assertEqual(by_server["http://servidor-a"].title, "Título de A")
        self.assertEqual(by_server["http://servidor-a"].destination,
                         "/library/movies/para-a")
        self.assertEqual(by_server["http://servidor-b"].title, "Título de B")
        self.assertEqual(by_server["http://servidor-b"].destination,
                         "/library/series/para-b")
        self.assertEqual(first.local_table.rowCount(), 1)
        self.assertEqual(second.local_table.rowCount(), 1)
        first_title = first.local_table.item(0, 2)
        second_title = second.local_table.item(0, 2)
        assert first_title is not None and second_title is not None
        self.assertEqual(first_title.text(), "Título de A")
        self.assertEqual(second_title.text(), "Título de B")

        # Quitar en la ventana de A deja intacta la fila de B, que sigue
        # dibujada en la otra ventana.
        first.local_table.selectRow(0)
        first.local_group.remove_selected()
        second.local_group.refresh()
        remaining = catalog.list_records()
        self.assertEqual(
            [(r.server, r.title) for r in remaining],
            [("http://servidor-b", "Título de B")],
        )
        self.assertEqual(second.local_table.rowCount(), 1)
        refreshed_title = second.local_table.item(0, 2)
        assert refreshed_title is not None
        self.assertEqual(refreshed_title.text(), "Título de B")

    def test_a_serverless_review_and_a_server_review_of_the_same_path_stay_independent(self):
        # Una revisión hecha sin conexión no se atribuye en silencio a un
        # servidor al conectar: la misma ruta pasa a tener una fila «sin
        # servidor» y otra del servidor, cada una con su estado.
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        path = str(source.resolve())
        window.url_edit.setText("")
        window.import_files([str(source)])
        group = window.local_group
        group._change(path, title="Título sin conexión")

        window.url_edit.setText("http://servidor-a")
        window.import_files([str(source)])

        catalog = group._catalog
        assert catalog is not None
        by_server = {r.server: r for r in catalog.list_records() if r.source == path}
        self.assertEqual(set(by_server), {"", "http://servidor-a"})
        self.assertEqual(by_server[""].title, "Título sin conexión")
        self.assertNotEqual(by_server["http://servidor-a"].title, "Título sin conexión")
        self.assertEqual(window.local_table.rowCount(), 1)
        self.assertIn("1 de otro servidor", group.count_label.text())

    def test_title_and_destination_in_the_same_edit_keep_the_explicit_destination(self):
        # Un destino indicado junto al título no es una propuesta automática:
        # el recálculo por título no debe descartarlo.
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.url_edit.setText("http://servidor-a")
        window.import_files([str(source)])
        path = str(source.resolve())
        group = window.local_group

        group._change(path, title="Título corregido",
                      destination="/library/series/elegida")

        catalog = group._catalog
        assert catalog is not None
        stored = next(r for r in catalog.list_records() if r.source == path)
        self.assertEqual(stored.title, "Título corregido")
        self.assertEqual(stored.destination, "/library/series/elegida")
        self.assertEqual(stored.confidence, "manual")

    def test_included_records_reflects_delete_uncheck_and_destination_from_another_window(self):
        # La copia dibujada no decide el envío: se relee el catálogo justo
        # antes. Una fila quitada o desmarcada en otra ventana no se envía, y
        # un destino corregido allí es el que debe usarse.
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        first, second = self.window(), self.window()
        for window in (first, second):
            window.url_edit.setText("http://servidor-a")
        first.import_files([str(source)])
        path = str(source.resolve())
        self.assertEqual([r.source for r in second.local_group.included_records()], [path])

        second.local_group._change(path, included=False)
        self.assertEqual(first.local_group.included_records(), [])
        self.assertTrue(first.local_group.send_blocked(path))

        second.local_group._change(path, included=True)
        second.local_group._change(path, destination="/library/serie-b")
        records = first.local_group.included_records()
        self.assertEqual([r.source for r in records], [path])
        self.assertEqual(records[0].destination, "/library/serie-b")
        self.assertEqual(first.local_group.send_record(path), records[0])

        assert second.local_group._catalog is not None
        second.local_group._catalog.delete(path, "http://servidor-a")
        self.assertEqual(first.local_group.included_records(), [])
        self.assertTrue(first.local_group.send_blocked(path))
        self.assertIsNone(first.local_group.send_record(path))

    def test_post_send_keeps_a_destination_edited_in_another_window(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        first, second = self.window(), self.window()
        for window in (first, second):
            window.url_edit.setText("http://servidor-a")
        first.import_files([str(source)])
        path = str(source.resolve())
        second.local_group._change(path, destination="/library/serie-b")
        stale = next(r for r in first.local_group._records if r.source == path)
        self.assertNotEqual(stale.destination, "/library/serie-b")
        first._send_records = {path: stale}
        first._active_id = 101

        first._on_success(101, f"send:{path}", _SendOutcome(None, False, False))

        saved = next(r for r in first.local_group._catalog.list_records() if r.source == path)
        self.assertEqual(saved.destination, "/library/serie-b")
        self.assertEqual(saved.title, "DEMO Serie")
        self.assertFalse(saved.included)
        self.assertEqual(len(first.local_group._catalog.list_sends()), 1)

    def test_post_send_does_not_recreate_a_row_deleted_while_the_post_was_in_flight(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        first, second = self.window(), self.window()
        for window in (first, second):
            window.url_edit.setText("http://servidor-a")
        first.import_files([str(source)])
        path = str(source.resolve())
        stale = next(r for r in first.local_group._records if r.source == path)
        first._send_records = {path: stale}
        first._active_id = 102
        assert second.local_group._catalog is not None
        second.local_group._catalog.delete(path, "http://servidor-a")

        first._on_success(102, f"send:{path}", _SendOutcome(None, False, False))

        self.assertEqual(first.local_group._catalog.list_records(), [])
        self.assertEqual(first.local_group._records, [])
        self.assertEqual(first.local_table.rowCount(), 0)
        # El POST ya ocurrió: su auditoría se conserva aunque la fila ya no exista.
        self.assertEqual(len(first.local_group._catalog.list_sends()), 1)
        self.assertIsNone(first.local_group.send_record(path))
        self.assertTrue(first.local_group.send_blocked(path))

    def test_edit_is_rejected_when_history_cannot_be_reloaded(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.url_edit.setText("http://servidor-a")
        window.import_files([str(source)])
        group = window.local_group
        with mock.patch.object(group, "_reload_sends", return_value=False):
            group._change(str(source.resolve()), title="No debe guardarse")
        saved = next(r for r in group._records if r.source == str(source.resolve()))
        self.assertEqual(saved.title, "DEMO Serie")
        self.assertIn("historial", group.status_label.text().lower())

    def test_unchecking_included_is_allowed_when_history_cannot_be_reloaded(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.import_files([str(source)])
        group = window.local_group
        self.assertTrue(next(r for r in group._records if r.source == str(source.resolve())).included)
        with mock.patch.object(group, "_reload_sends", return_value=False):
            group._change(str(source.resolve()), included=False)
        saved = next(r for r in group._records if r.source == str(source.resolve()))
        self.assertFalse(saved.included)

    def test_remote_present_without_history_blocks_only_resend(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.url_edit.setText("http://servidor-a")
        window.import_files([str(source)])
        identity = read_torrent(source)
        window._fill_torrents([{"name": "Servidor DEMO", "hash": identity.info_hash_v1}])
        table = window.local_table
        self.assertEqual(self._status_text(window), "Presente en servidor")
        self.assertEqual(table.item(0, 7).checkState(), Qt.Unchecked)
        self.assertFalse(table.item(0, 7).flags() & Qt.ItemIsEnabled)
        self.assertTrue(table.item(0, 2).flags() & Qt.ItemIsEditable)
        self.assertTrue(table.cellWidget(0, 1).isEnabled())
        self.assertTrue(table.cellWidget(0, 5).isEnabled())
        self.assertEqual(window.local_group.included_records(), [])
        # La edición no se bloquea para una coincidencia remota no enviada.
        table.item(0, 2).setText("Título permitido")
        self.assertEqual(window.local_group._records[0].title, "Título permitido")

    def test_remote_snapshot_over_limit_is_not_trusted_as_absent(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.url_edit.setText("http://servidor-a")
        window.import_files([str(source)])
        record = window.local_group._records[0]
        window.local_group._catalog.record_send(
            record, "http://servidor-a", "2026-12-04T10:00:00+00:00", "ok"
        )
        window.local_group.refresh()
        identity = read_torrent(source)
        torrents = [{"name": "DEMO", "hash": identity.info_hash_v1}]
        torrents += [{"name": f"Relleno {i}", "hash": f"{i:040x}"} for i in range(10000)]
        window.local_group.set_remote_torrents(torrents)
        self.assertEqual(self._status_text(window), "Sin comprobar")

    def test_history_for_another_server_or_incomplete_identity_does_not_lock(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.url_edit.setText("http://servidor-a")
        window.import_files([str(source)])
        record = window.local_group._records[0]
        catalog = window.local_group._catalog
        catalog.record_send(record, "http://servidor-b", "2026-12-04T10:00:00+00:00", "ok")
        catalog.record_send(record, "http://servidor-a", "2026-12-04T10:01:00+00:00", "error")
        window.local_group.refresh()
        self.assertEqual(self._status_text(window), "Pendiente")
        self.assertTrue(window.local_table.item(0, 2).flags() & Qt.ItemIsEditable)
        self.assertIsNone(window.local_group._sent_identity(record))
        # Una identidad truncada tampoco cuenta como el mismo torrent.
        self.assertFalse(window.local_group._has_sent_identity(
            record.info_hash_v1[:39], record.info_hash_v2, "http://servidor-a"
        ))

    def test_v2_only_history_locks_the_same_v2_identity(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        window = self.window()
        window.url_edit.setText("http://servidor-a")
        window.import_files([str(source)])
        record = window.local_group._records[0]
        fake = replace(record, info_hash_v1=None, info_hash_v2="d" * 64)
        window.local_group._catalog.record_send(
            fake, "http://servidor-a", "2026-12-04T10:00:00+00:00", "ok"
        )
        window.local_group.refresh()
        # La historia v2 no coincide con la identidad v1 del registro real.
        self.assertEqual(self._status_text(window), "Pendiente")
        self.assertTrue(window.local_group._has_sent_identity(
            None, "d" * 64, "http://servidor-a"
        ))

    def test_another_window_reloads_history_before_allowing_a_resend(self):
        source = self.root / "DEMO.Serie.S02E01.torrent"
        make_torrent(source)
        first, second = self.window(), self.window()
        for window in (first, second):
            window.url_edit.setText("http://servidor-a")
            window.import_files([str(source)])
            self.assertEqual(len(window.local_group.included_records()), 1)
        record = next(r for r in first.local_group._records if r.source == str(source.resolve()))
        first.local_group.record_send(
            record, "http://servidor-a", "2026-12-04T10:00:00+00:00", "ok"
        )
        # La segunda ventana relee el historial compartido antes de decidir.
        self.assertEqual(second.local_group.included_records(), [])

    def test_remote_query_never_imports_torrents_into_the_local_catalog(self):
        window = self.window()
        window.url_edit.setText("http://servidor-a")
        window._fill_torrents([{
            "name": "Serie remota", "hash": "a" * 40, "save_path": "/library/series",
        }])
        self.assertEqual(window.local_table.rowCount(), 0)
        self.assertEqual(window.local_group._records, [])
        self.assertEqual(window.local_group._catalog.list_records(), [])

    def test_remove_preserves_send_history_and_torrent_file(self):
        source, window, record = self._sent_window()
        window.local_table.selectRow(0)
        window.local_group.remove_selected()
        self.assertEqual(window.local_table.rowCount(), 0)
        self.assertTrue(source.exists())
        self.assertEqual(len(window.local_group._catalog.list_sends()), 1)
        # Reimportar la misma identidad no permite saltarse el bloqueo.
        window.import_files([str(source)])
        self.assertEqual(self._status_text(window), "Sin comprobar")
        self.assertFalse(window.local_table.item(0, 7).flags() & Qt.ItemIsEnabled)


class WalCatalogWindowTests(unittest.TestCase):
    """Abrir la ventana no debe dejar sidecars propios en el catálogo.

    La conexión del panel es la que se mantiene abierta mientras se prepara una
    restauración; si abriera un catálogo con cabecera WAL en ese modo, sus
    ``-wal``/``-shm`` se rechazarían como si fueran de otro programa.
    """

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    @staticmethod
    def sidecars(catalog):
        catalog = Path(catalog)
        return sorted(
            path.name
            for suffix in ("-wal", "-shm", "-journal")
            if (path := Path(str(catalog) + suffix)).exists()
        )

    def test_opening_the_window_consolidates_a_wal_catalog(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            save_config(
                AppConfig(directories=tuple(
                    DirectoryConfig(path, kind) for path, kind in
                    zip(DEFAULT_PATHS, ("Película", "Serie", "Libro"))
                ), connection_mode="local"),
                root / "widths.json",
            )
            catalog_path = root / "review.sqlite3"
            created = Catalog(catalog_path)
            created.close()
            connection = sqlite3.connect(catalog_path)
            try:
                self.assertEqual(
                    connection.execute("PRAGMA journal_mode=WAL").fetchone()[0],
                    "wal",
                )
            finally:
                connection.close()
            self.assertEqual(self.sidecars(catalog_path), [])

            settings = QSettings(
                str(root / "widths.ini"), QSettings.Format.IniFormat
            )
            window = MainWindow(settings=settings, catalog_path=catalog_path)
            try:
                self.assertEqual(self.sidecars(catalog_path), [])
                self.assertTrue(catalog_path.is_file())
            finally:
                window.close()
                window.deleteLater()
                QApplication.processEvents()


if __name__ == "__main__":
    unittest.main()
