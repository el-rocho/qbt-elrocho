"""Pruebas históricas de configuración (recuperadas de git HEAD).

Se conservan los casos de v1 a v4 tal como estaban. Solo se adaptaron los que
dependían del esquema v5 anterior: el guardado ahora produce v6 con la casilla
``subfolder`` dentro de cada directorio y sin la lista ``subfolders``.
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from qbt.config import (
    AppConfig,
    ConfigError,
    DIRECTORY_KINDS,
    DirectoryConfig,
    SCHEMA_VERSION,
    SubfolderConfig,
    load,
    replace_subfolders,
    save,
)


def directory(path="/mnt/descargas/peliculas", kind="Película"):
    return DirectoryConfig(path, kind)


def config(base_url="http://10.0.4.56:8080", directories=()):
    if isinstance(directories, DirectoryConfig):
        directories = (directories,)
    return AppConfig(base_url=base_url, directories=tuple(directories))


class ConfigTempDir(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)


class ConfigFileTests(ConfigTempDir):
    def test_save_round_trips_every_field(self):
        path = self.dir / "qbt-elrocho.json"
        saved = config(
            "http://10.0.4.56:8080",
            directories=(
                directory("/mnt/descargas/peliculas", "Película"),
                directory("/mnt/descargas/series", "Serie"),
                directory(r"C:\descargas\otros", "Otros"),
            ),
        )

        save(saved, path)
        reopened = load(path)

        self.assertEqual(reopened, saved)

    def test_legacy_config_preserves_values_and_enables_existing_startup(self):
        path = self.dir / "legacy.json"
        original = json.dumps({"version": 1, "base_url": "http://existing:9090",
                               "directories": [{"path": "/library", "kind": "Libro"}]})
        path.write_text(original, encoding="utf-8")
        loaded = load(path)
        self.assertTrue(getattr(loaded, "setup_completed", False))
        self.assertTrue(loaded.query_on_startup)
        self.assertEqual(loaded.connection_mode, "remote")
        self.assertEqual(loaded.base_url, "http://existing:9090")
        self.assertEqual(
            loaded.directories, (DirectoryConfig("/library", "Libro", "http://existing:9090"),)
        )
        self.assertEqual(path.read_text(encoding="utf-8"), original)
        save(loaded, path)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["version"], SCHEMA_VERSION)
        self.assertEqual(load(path), loaded)

    def test_v2_config_associates_existing_directories_with_base_url(self):
        path = self.dir / "v2.json"
        path.write_text(
            json.dumps({
                "version": 2,
                "base_url": "http://servidor:8080",
                "connection_mode": "remote",
                "setup_completed": True,
                "query_on_startup": True,
                "directories": [{"path": "/library", "kind": "Libro"}],
            }),
            encoding="utf-8",
        )
        loaded = load(path)
        self.assertEqual(
            loaded.directories,
            (DirectoryConfig("/library", "Libro", "http://servidor:8080"),),
        )

    def test_v3_config_keeps_per_directory_server_and_empty_mode_urls(self):
        path = self.dir / "v3.json"
        path.write_text(
            json.dumps({
                "version": 3,
                "base_url": "http://servidor:8080",
                "connection_mode": "remote",
                "setup_completed": True,
                "query_on_startup": True,
                "directories": [{"path": "/library", "kind": "Libro",
                                 "server": "http://otro:8080"}],
            }),
            encoding="utf-8",
        )
        loaded = load(path)
        self.assertEqual(
            loaded.directories,
            (DirectoryConfig("/library", "Libro", "http://otro:8080"),),
        )
        self.assertEqual(loaded.local_url, "")
        self.assertEqual(loaded.remote_url, "")

    def test_save_round_trips_remembered_mode_urls(self):
        path = self.dir / "urls.json"
        saved = AppConfig(
            base_url="http://10.0.4.56:8080",
            connection_mode="remote",
            local_url="http://127.0.0.1:9090",
            remote_url="http://192.168.0.50:8080",
        )
        save(saved, path)
        self.assertEqual(load(path), saved)

    def test_missing_file_loads_default(self):
        self.assertEqual(load(self.dir / "inexistente.json"), AppConfig())

    def test_creates_missing_parent_directory(self):
        path = self.dir / "datos" / "sub" / "config.json"
        save(config(), path)

        self.assertTrue(path.is_file())
        self.assertEqual(load(path), config())

    def test_legacy_config_without_url_does_not_complete_setup(self):
        path = self.dir / "legacy-sin-url.json"
        path.write_text(json.dumps({"version": 1, "base_url": "", "directories": []}), encoding="utf-8")
        loaded = load(path)
        self.assertFalse(loaded.setup_completed)
        self.assertEqual(loaded.base_url, "")
        self.assertEqual(loaded.directories, ())
        self.assertEqual(loaded.connection_mode, "remote")

    def test_rejects_invalid_json(self):
        path = self.dir / "corrupto.json"
        path.write_text("{esto no es json", encoding="utf-8")

        with self.assertRaises(ConfigError) as caught:
            load(path)
        self.assertIn("JSON", str(caught.exception))

    def test_invalid_encoding_is_a_config_error_without_rewriting(self):
        path = self.dir / "encoding.json"
        path.write_bytes(b"\xff\xfe\x00")
        with self.assertRaises(ConfigError):
            load(path)
        self.assertEqual(path.read_bytes(), b"\xff\xfe\x00")

    def test_rejects_invalid_connection_options(self):
        for field, value in (("connection_mode", "unknown"),
                             ("connection_mode", []),
                             ("setup_completed", "false"),
                             ("query_on_startup", 1)):
            with self.subTest(field=field, value=value):
                path = self.dir / "invalid.json"
                data = {"version": 2, "base_url": "http://localhost:8080", field: value}
                path.write_text(json.dumps(data), encoding="utf-8")
                with self.assertRaises(ConfigError):
                    load(path)

    def test_rejects_non_object_json(self):
        path = self.dir / "lista.json"
        path.write_text("[1, 2, 3]", encoding="utf-8")

        with self.assertRaises(ConfigError) as caught:
            load(path)
        self.assertIn("objeto", str(caught.exception))

    def test_rejects_unknown_schema_version_without_rewriting(self):
        path = self.dir / "ajeno.json"
        path.write_text(
            json.dumps({"version": 7, "base_url": "http://x", "directories": []}),
            encoding="utf-8",
        )

        with self.assertRaises(ConfigError) as caught:
            load(path)
        self.assertIn("desconocida", str(caught.exception))
        self.assertIn("7", str(caught.exception))
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["version"], 7)

    def test_corrupt_field_is_rejected_on_read(self):
        path = self.dir / "campo.json"
        path.write_text(
            json.dumps({"version": 1, "base_url": 123, "directories": []}),
            encoding="utf-8",
        )

        with self.assertRaises(ConfigError) as caught:
            load(path)
        self.assertIn("URL base", str(caught.exception))

    def test_failed_write_keeps_previous_file(self):
        readonly = self.dir / "bloqueado"
        readonly.mkdir()
        readonly_path = readonly / "config.json"
        save(config("http://vieja"), readonly_path)
        # Simula el fallo al sustituir el archivo en cualquier plataforma.
        with mock.patch("qbt.config.os.replace", side_effect=PermissionError("sin permiso")):
            with self.assertRaises(ConfigError):
                save(config("http://nueva"), readonly_path)

        self.assertEqual(
            json.loads(readonly_path.read_text(encoding="utf-8"))["base_url"], "http://vieja"
        )

    def test_v1_and_v2_base_url_servers_are_normalized(self):
        for version in (1, 2):
            with self.subTest(version=version):
                path = self.dir / f"v{version}-barra.json"
                path.write_text(
                    json.dumps({
                        "version": version,
                        "base_url": "http://servidor:8080/",
                        "directories": [{"path": "/library", "kind": "Libro"}],
                    }),
                    encoding="utf-8",
                )
                loaded = load(path)
                self.assertEqual(
                    loaded.directories,
                    (DirectoryConfig("/library", "Libro", "http://servidor:8080", False),),
                )

    def test_v6_config_loads_normally(self):
        path = self.dir / "v6.json"
        path.write_text(
            json.dumps({
                "version": 6,
                "base_url": "http://servidor:8080",
                "directories": [
                    {"path": "/library", "kind": "Libro",
                     "server": "http://servidor:8080", "subfolder": True},
                ],
            }),
            encoding="utf-8",
        )
        loaded = load(path)
        self.assertEqual(
            loaded.directories,
            (DirectoryConfig("/library", "Libro", "http://servidor:8080", True),),
        )

    def test_load_strips_whitespace_from_paths(self):
        path = self.dir / "espacios.json"
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "base_url": "http://x",
                    "directories": [{"path": "  /mnt/descargas  ", "kind": "Película"}],
                }
            ),
            encoding="utf-8",
        )

        self.assertEqual(
            load(path).directories,
            (DirectoryConfig("/mnt/descargas", "Película", "http://x"),),
        )


class ConfigValidationTests(unittest.TestCase):
    def assert_rejected(self, bad_config, fragment):
        with self.assertRaises(ConfigError) as caught:
            save(bad_config, Path(tempfile.mkdtemp()) / "config.json")
        self.assertIn(fragment, str(caught.exception))

    def test_rejects_relative_path(self):
        self.assert_rejected(config(directories=directory("descargas")), "absoluta")

    def test_rejects_empty_path(self):
        self.assert_rejected(config(directories=directory("")), "absoluta")

    def test_rejects_control_char_in_path(self):
        self.assert_rejected(config(directories=directory("/mnt/descargas\n")), "control")

    def test_rejects_unknown_kind(self):
        self.assert_rejected(config(directories=directory(kind="Música")), "Tipo de directorio")

    def test_rejects_non_text_path(self):
        self.assert_rejected(
            AppConfig(base_url="http://x", directories=(DirectoryConfig(123, "Película"),)),
            "ruta",
        )

    def test_rejects_duplicate_path(self):
        self.assert_rejected(
            config(
                directories=(
                    directory("/mnt/descargas/peliculas", "Película"),
                    directory("/mnt/descargas/peliculas", "Serie"),
                ),
            ),
            "duplicado",
        )

    def test_rejects_non_text_base_url(self):
        with self.assertRaises(ConfigError) as caught:
            save(AppConfig(base_url=123), Path(tempfile.mkdtemp()) / "config.json")
        self.assertIn("URL base", str(caught.exception))

    def test_rejects_control_char_in_base_url(self):
        self.assert_rejected(AppConfig(base_url="http://x\n"), "control")

    def test_accepts_empty_base_url_and_no_directories(self):
        self.assertEqual(AppConfig(), AppConfig("", ()))

    def test_accepts_posix_and_windows_absolute_paths(self):
        valid = config(
            directories=(
                directory("/mnt/descargas/peliculas", "Película"),
                directory(r"C:\descargas\libros", "Libro"),
            ),
        )

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            save(valid, path)
            self.assertEqual(load(path), valid)

    def test_all_kinds_are_the_canonical_set(self):
        self.assertEqual(
            DIRECTORY_KINDS, ("Película", "Serie", "Libro", "Otros", "Sin determinar")
        )


class SubfolderConfigTests(ConfigTempDir):
    def test_defaults_disable_every_kind_for_every_server(self):
        default = AppConfig()
        self.assertEqual(default.subfolders, ())
        self.assertEqual(default.subfolders_for("http://x:8080"), ())
        for kind in DIRECTORY_KINDS:
            with self.subTest(kind=kind):
                self.assertIs(default.subfolder_enabled("http://x:8080", kind), False)
        self.assertIs(default.subfolder_enabled("", DIRECTORY_KINDS[0]), False)

    def test_save_round_trips_subfolder_per_directory(self):
        path = self.dir / "subcarpetas.json"
        saved = AppConfig(
            base_url="http://10.0.4.56:8080",
            directories=(
                DirectoryConfig("/mnt/descargas/peliculas", "Película",
                                "http://10.0.4.56:8080", True),
                DirectoryConfig("/mnt/descargas/series", "Serie",
                                "http://10.0.4.56:8080", False),
                DirectoryConfig("/mnt/descargas/libros", "Libro",
                                "http://192.168.0.50:8080", True),
            ),
        )
        save(saved, path)
        self.assertEqual(load(path), saved)
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["version"], SCHEMA_VERSION)
        self.assertNotIn("subfolders", payload)
        self.assertEqual(
            [
                (entry["server"], entry["kind"], entry["subfolder"])
                for entry in payload["directories"]
            ],
            [
                ("http://10.0.4.56:8080", "Película", True),
                ("http://10.0.4.56:8080", "Serie", False),
                ("http://192.168.0.50:8080", "Libro", True),
            ],
        )

    def test_subfolder_enabled_matches_exact_server_and_kind(self):
        configured = AppConfig(
            subfolders=(
                SubfolderConfig("http://servidor:8080", "Serie", True),
                SubfolderConfig("http://servidor:8080", "Libro", False),
            )
        )
        self.assertIs(configured.subfolder_enabled("http://servidor:8080/", "Serie"), True)
        self.assertIs(configured.subfolder_enabled("http://servidor:8080", "Libro"), False)
        self.assertIs(configured.subfolder_enabled("http://servidor:8080", "Película"), False)
        self.assertIs(configured.subfolder_enabled("http://otro:8080", "Serie"), False)
        self.assertEqual(
            configured.subfolders_for("http://servidor:8080/"),
            (
                SubfolderConfig("http://servidor:8080", "Serie", True),
                SubfolderConfig("http://servidor:8080", "Libro", False),
            ),
        )
        self.assertEqual(configured.subfolders_for("http://otro:8080"), ())

    def test_version_4_config_loads_with_every_subfolder_disabled(self):
        path = self.dir / "v4.json"
        original = json.dumps({
            "version": 4,
            "base_url": "http://servidor:8080",
            "connection_mode": "remote",
            "setup_completed": True,
            "query_on_startup": False,
            "local_url": "http://127.0.0.1:9090",
            "remote_url": "http://192.168.0.50:8080",
            "directories": [{"path": "/library", "kind": "Libro",
                             "server": "http://servidor:8080"}],
        })
        path.write_text(original, encoding="utf-8")
        loaded = load(path)
        self.assertEqual(loaded.subfolders, ())
        self.assertFalse(loaded.query_on_startup)
        self.assertEqual(loaded.local_url, "http://127.0.0.1:9090")
        self.assertEqual(loaded.directories,
                         (DirectoryConfig("/library", "Libro", "http://servidor:8080", False),))
        self.assertIs(loaded.directories[0].subfolder, False)
        for kind in DIRECTORY_KINDS:
            self.assertFalse(loaded.subfolder_enabled("http://servidor:8080", kind))
        self.assertEqual(path.read_text(encoding="utf-8"), original)
        save(loaded, path)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["version"], SCHEMA_VERSION)
        self.assertEqual(load(path), loaded)

    def test_rejects_bad_subfolder_shapes_on_load(self):
        for subfolders in ("no-lista", [1], [{"server": "/x", "kind": "Película", "enabled": "sí"}]):
            with self.subTest(subfolders=subfolders):
                path = self.dir / "subcarpetas-invalidas.json"
                path.write_text(
                    json.dumps({"version": 5, "base_url": "", "subfolders": subfolders}),
                    encoding="utf-8",
                )
                with self.assertRaises(ConfigError):
                    load(path)

    def test_rejects_unknown_schema_version_beyond_6(self):
        path = self.dir / "futuro.json"
        path.write_text(json.dumps({"version": 7}), encoding="utf-8")
        with self.assertRaises(ConfigError):
            load(path)

    def test_replace_subfolders_keeps_other_servers_and_the_rest_of_config(self):
        original = AppConfig(
            base_url="http://192.168.0.50:8080",
            directories=(
                DirectoryConfig("/mnt/a", "Película", "http://a:8080"),
                DirectoryConfig("/mnt/b", "Serie", "http://b:8080"),
            ),
            query_on_startup=False,
            subfolders=(
                SubfolderConfig("http://a:8080", "Serie", True),
                SubfolderConfig("http://b:8080", "Libro", True),
            ),
        )
        updated = replace_subfolders(
            original,
            "http://a:8080/",
            (
                SubfolderConfig("http://a:8080", "Serie", False),
                SubfolderConfig("http://a:8080", "Otros", True),
            ),
        )
        self.assertEqual(
            updated.subfolders,
            (
                SubfolderConfig("http://b:8080", "Libro", True),
                SubfolderConfig("http://a:8080", "Serie", False),
                SubfolderConfig("http://a:8080", "Otros", True),
            ),
        )
        self.assertEqual(updated.base_url, original.base_url)
        self.assertEqual(updated.directories, original.directories)
        self.assertFalse(updated.query_on_startup)
        self.assertTrue(updated.subfolder_enabled("http://a:8080", "Otros"))
        self.assertFalse(updated.subfolder_enabled("http://a:8080", "Serie"))
        self.assertTrue(updated.subfolder_enabled("http://b:8080", "Libro"))

    def test_replace_subfolders_rejects_entries_from_another_server(self):
        with self.assertRaises(ConfigError) as caught:
            replace_subfolders(
                AppConfig(),
                "http://a:8080",
                (SubfolderConfig("http://b:8080", "Serie", True),),
            )
        self.assertIn("servidor", str(caught.exception))


class SubfolderValidationTests(unittest.TestCase):
    def assert_rejected(self, subfolders, fragment):
        with self.assertRaises(ConfigError) as caught:
            save(AppConfig(subfolders=subfolders), Path(tempfile.mkdtemp()) / "config.json")
        self.assertIn(fragment, str(caught.exception))

    def test_rejects_duplicate_server_and_kind(self):
        self.assert_rejected(
            (
                SubfolderConfig("http://a:8080", "Serie", True),
                SubfolderConfig("  http://a:8080/  ", "Serie", False),
            ),
            "duplicada",
        )

    def test_rejects_unknown_kind(self):
        self.assert_rejected((SubfolderConfig("http://a:8080", "Música", True),), "Tipo")

    def test_rejects_non_boolean_enabled(self):
        self.assert_rejected((SubfolderConfig("http://a:8080", "Serie", 1),), "booleana")

    def test_rejects_non_text_server(self):
        self.assert_rejected((SubfolderConfig(123, "Serie", True),), "servidor")

    def test_rejects_control_char_in_server(self):
        self.assert_rejected((SubfolderConfig("http://a\n:8080", "Serie", True),), "control")

    def test_rejects_foreign_object(self):
        self.assert_rejected((("http://a:8080", "Serie", True),), "SubfolderConfig")

    def test_normalizes_whitespace_and_trailing_slash_in_server(self):
        validated = replace_subfolders(
            AppConfig(),
            "  http://a:8080/  ",
            (SubfolderConfig("http://a:8080", "Serie", True),),
        )
        self.assertEqual(
            validated.subfolders,
            (SubfolderConfig("http://a:8080", "Serie", True),),
        )


class ContractShapeTests(unittest.TestCase):
    def test_app_config_field_order_defaults_and_immutability(self):
        self.assertEqual(
            list(AppConfig.__dataclass_fields__),
            ["base_url", "directories", "connection_mode", "setup_completed",
             "query_on_startup", "force_start", "local_url", "remote_url", "subfolders"],
        )
        self.assertEqual(AppConfig.__dataclass_fields__["base_url"].default, "")
        self.assertEqual(AppConfig.__dataclass_fields__["directories"].default, ())
        self.assertEqual(AppConfig.__dataclass_fields__["force_start"].default, False)
        self.assertEqual(AppConfig.__dataclass_fields__["local_url"].default, "")
        self.assertEqual(AppConfig.__dataclass_fields__["remote_url"].default, "")
        self.assertEqual(AppConfig.__dataclass_fields__["subfolders"].default, ())
        with self.assertRaises(AttributeError):
            config().base_url = "otra"

    def test_subfolder_config_field_order_and_immutability(self):
        self.assertEqual(list(SubfolderConfig.__dataclass_fields__), ["server", "kind", "enabled"])
        self.assertEqual(SubfolderConfig.__dataclass_fields__["enabled"].default, False)
        with self.assertRaises(AttributeError):
            SubfolderConfig("", "Serie").enabled = True

    def test_directory_config_field_order_and_immutability(self):
        self.assertEqual(
            list(DirectoryConfig.__dataclass_fields__),
            ["path", "kind", "server", "subfolder"],
        )
        self.assertEqual(DirectoryConfig.__dataclass_fields__["server"].default, "")
        self.assertEqual(DirectoryConfig.__dataclass_fields__["subfolder"].default, False)
        with self.assertRaises(AttributeError):
            directory().path = "otra"


if __name__ == "__main__":
    unittest.main()
