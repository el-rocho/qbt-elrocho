"""La versión visible y la distribución deben coincidir."""

import pathlib
import tomllib
import unittest

from qbt import __version__


class VersionTests(unittest.TestCase):
    def test_application_version_matches_project_metadata(self):
        project = pathlib.Path(__file__).resolve().parents[1] / "pyproject.toml"
        with project.open("rb") as file:
            version = tomllib.load(file)["project"]["version"]
        self.assertEqual(__version__, version)


if __name__ == "__main__":
    unittest.main()
