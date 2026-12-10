"""El icono Windows se incluye en el ejecutable y en el instalador."""

import pathlib
import struct
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


class PackagingIconTests(unittest.TestCase):
    def test_windows_icon_has_standard_sizes(self):
        data = (ROOT / "packaging" / "qbt-elrocho.ico").read_bytes()
        reserved, image_type, count = struct.unpack_from("<HHH", data)
        self.assertEqual((reserved, image_type), (0, 1))
        sizes = {struct.unpack_from("<BB", data, 6 + 16 * index) for index in range(count)}
        for size in (16, 32, 48, 256):
            value = size % 256
            self.assertIn((value, value), sizes)

    def test_shortcuts_reference_an_installed_icon(self):
        installer = (ROOT / "packaging/qbt-elrocho.iss").read_text(encoding="utf-8")
        self.assertIn('Source: "qbt-elrocho.ico"; DestDir: "{app}"', installer)
        shortcuts = [line for line in installer.splitlines()
                     if line.startswith('Name: "{autoprograms}') or line.startswith('Name: "{autodesktop}')]
        self.assertEqual(len(shortcuts), 2)
        for shortcut in shortcuts:
            self.assertIn('IconFilename: "{app}\\qbt-elrocho.ico"', shortcut)

    def test_existing_installation_warning_says_user_data_is_preserved(self):
        installer = (ROOT / "packaging/qbt-elrocho.iss").read_text(encoding="utf-8")
        self.assertIn(
            "La configuración y los datos actuales no se eliminarán, pero se recomienda hacer una copia de seguridad.",
            installer,
        )
        self.assertNotIn(
            "El catálogo y la configuración del usuario se conservan; se recomienda hacer una copia de seguridad antes.",
            installer,
        )

    def test_build_uses_icon_for_executable_and_installer(self):
        workflow = (ROOT / ".github/workflows/windows-installer.yml").read_text(encoding="utf-8")
        installer = (ROOT / "packaging/qbt-elrocho.iss").read_text(encoding="utf-8")
        self.assertIn("--icon packaging/qbt-elrocho.ico", workflow)
        self.assertIn("SetupIconFile=qbt-elrocho.ico", installer)
