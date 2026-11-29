import os
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from qbt.config import (
    AppConfig,
    DIRECTORY_KINDS,
    DirectoryConfig,
    SubfolderConfig,
    replace_subfolders,
)
from qbt.directory_dialog import DirectoryConfigDialog


class DirectoryDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_server_context_is_visible_including_offline(self):
        from PySide6.QtWidgets import QLabel
        offline = DirectoryConfigDialog([])
        self.assertTrue(any("sin servidor" in x.text().lower() for x in offline.findChildren(QLabel)))
        online = DirectoryConfigDialog([], server="http://servidor-a")
        self.assertTrue(any("http://servidor-a" in x.text() for x in online.findChildren(QLabel)))

    def test_existing_call_still_works_and_defaults_every_kind_disabled(self):
        dialog = DirectoryConfigDialog([DirectoryConfig("/mnt/a", "Película")])

        self.assertEqual(dialog.table.rowCount(), 1)
        self.assertEqual(list(dialog.subfolder_checks), list(DIRECTORY_KINDS))
        self.assertFalse(any(check.isChecked() for check in dialog.subfolder_checks.values()))
        self.assertIsNone(dialog.subfolder_preferences())

        dialog._accept()

        self.assertEqual(dialog.directories(), [DirectoryConfig("/mnt/a", "Película")])
        self.assertEqual(
            dialog.subfolder_preferences(),
            [SubfolderConfig("", kind, False) for kind in DIRECTORY_KINDS],
        )

    def test_loaded_preferences_check_only_kinds_of_the_dialog_server(self):
        dialog = DirectoryConfigDialog(
            [DirectoryConfig("/mnt/a", "Serie", "http://x:8080")],
            subfolders=(
                SubfolderConfig("http://x:8080", "Serie", True),
                SubfolderConfig("http://x:8080", "Libro", True),
                SubfolderConfig("http://otro:8080", "Película", True),
            ),
        )

        self.assertTrue(dialog.subfolder_checks["Serie"].isChecked())
        self.assertTrue(dialog.subfolder_checks["Libro"].isChecked())
        self.assertFalse(dialog.subfolder_checks["Película"].isChecked())

        dialog._accept()

        preferences = dialog.subfolder_preferences()
        assert preferences is not None
        self.assertEqual({item.kind for item in preferences if item.enabled}, {"Serie", "Libro"})
        self.assertEqual({item.server for item in preferences}, {"http://x:8080"})
        self.assertEqual(len(preferences), len(DIRECTORY_KINDS))

    def test_explicit_server_wins_over_directories_and_is_normalized(self):
        dialog = DirectoryConfigDialog(
            [],
            server="  http://otro:8080/  ",
            subfolders=(SubfolderConfig("http://otro:8080", "Otros", True),),
        )

        self.assertTrue(dialog.subfolder_checks["Otros"].isChecked())
        dialog._accept()

        self.assertEqual(
            dialog.subfolder_preferences(),
            [
                SubfolderConfig("http://otro:8080", kind, kind == "Otros")
                for kind in DIRECTORY_KINDS
            ],
        )

    def test_toggling_checkboxes_changes_returned_preferences(self):
        dialog = DirectoryConfigDialog(
            [DirectoryConfig("/mnt/a", "Película", "http://x:8080")]
        )
        dialog.subfolder_checks["Serie"].setChecked(True)
        dialog._accept()

        preferences = dialog.subfolder_preferences()
        assert preferences is not None
        enabled = {item.kind: item.enabled for item in preferences}
        self.assertTrue(enabled["Serie"])
        self.assertFalse(enabled["Película"])

    def test_cancel_exposes_no_preferences(self):
        dialog = DirectoryConfigDialog([DirectoryConfig("/mnt/a", "Película")])
        dialog.reject()
        self.assertIsNone(dialog.subfolder_preferences())

    def test_invalid_directory_keeps_preferences_unset(self):
        dialog = DirectoryConfigDialog([DirectoryConfig("relativa", "Película")])
        with mock.patch("qbt.directory_dialog.QMessageBox.warning") as warning:
            dialog._accept()
        self.assertIsNone(dialog.directories())
        self.assertIsNone(dialog.subfolder_preferences())
        self.assertEqual(warning.call_count, 1)

    def test_dialog_preferences_replace_only_their_server(self):
        config = AppConfig(
            base_url="http://b:8080",
            directories=(
                DirectoryConfig("/mnt/a", "Película", "http://a:8080"),
                DirectoryConfig("/mnt/b", "Serie", "http://b:8080"),
            ),
            subfolders=(
                SubfolderConfig("http://a:8080", "Serie", True),
                SubfolderConfig("http://b:8080", "Libro", True),
            ),
        )
        dialog = DirectoryConfigDialog(
            [DirectoryConfig("/mnt/a", "Película", "http://a:8080")],
            subfolders=config.subfolders_for("http://a:8080"),
        )
        dialog.subfolder_checks["Serie"].setChecked(False)
        dialog.subfolder_checks["Otros"].setChecked(True)
        dialog._accept()

        updated = replace_subfolders(
            config, "http://a:8080", dialog.subfolder_preferences() or ()
        )

        self.assertTrue(updated.subfolder_enabled("http://a:8080", "Otros"))
        self.assertFalse(updated.subfolder_enabled("http://a:8080", "Serie"))
        self.assertTrue(updated.subfolder_enabled("http://b:8080", "Libro"))
        self.assertEqual(updated.directories, config.directories)
        self.assertEqual(updated.base_url, config.base_url)


if __name__ == "__main__":
    unittest.main()
