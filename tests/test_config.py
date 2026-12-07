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


def directory(path="/mnt/descargas/peliculas", kind="Película", server="", subfolder=False):
    return DirectoryConfig(path, kind, server, subfolder)


def config(base_url="http://10.0.4.56:8080", directories=()):
    if isinstance(directories, DirectoryConfig):
        directories = (directories,)
    return AppConfig(base_url=base_url, directories=tuple(directories))


def v5_payload(directories, subfolders=None, **extra):
    payload = {
        "version": 5,
        "base_url": "http://servidor:8080",
        "connection_mode": "remote",
        "setup_completed": True,
        "query_on_startup": False,
        "local_url": "http://127.0.0.1:9090",
        "remote_url": "http://192.168.0.50:8080",
        "directories": list(directories),
        "subfolders": [] if subfolders is None else list(subfolders),
    }
    payload.update(extra)
    return payload


def v6_payload(directories, **extra):
    payload = {
        "version": 6,
        "base_url": "",
        "connection_mode": "offline",
        "setup_completed": False,
        "query_on_startup": True,
        "local_url": "",
        "remote_url": "",
        "directories": list(directories),
    }
    payload.update(extra)
    return payload


class ConfigTempDir(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)

    def write_json(self, name, payload):
        path = self.dir / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path


class ConfigFileTests(ConfigTempDir):
    def test_save_round_trips_every_field(self):
        path = self.dir / "qbt-elrocho.json"
        saved = config(
            "http://10.0.4.56:8080",
            directories=(
                directory("/mnt/descargas/peliculas", "Película", subfolder=True),
                directory("/mnt/descargas/series", "Serie"),
                directory(r"C:\descargas\otros", "Otros"),
            ),
        )

        save(saved, path)
        reopened = load(path)

        self.assertEqual(reopened, saved)

    def test_v1_config_associates_directories_with_base_url_and_startup_defaults(self):
        path = self.write_json(
            "v1.json",
            {
                "version": 1,
                "base_url": "http://existing:9090",
                "directories": [{"path": "/library", "kind": "Libro"}],
            },
        )
        original = path.read_text(encoding="utf-8")
        loaded = load(path)

        self.assertEqual(loaded.base_url, "http://existing:9090")
        self.assertTrue(loaded.setup_completed)
        self.assertTrue(loaded.query_on_startup)
        self.assertEqual(loaded.connection_mode, "remote")
        self.assertEqual(
            loaded.directories,
            (DirectoryConfig("/library", "Libro", "http://existing:9090", False),),
        )
        self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_v1_config_without_url_does_not_complete_setup(self):
        path = self.write_json("v1-sin-url.json", {"version": 1, "base_url": "", "directories": []})
        loaded = load(path)

        self.assertFalse(loaded.setup_completed)
        self.assertEqual(loaded.connection_mode, "remote")
        self.assertTrue(loaded.query_on_startup)

    def test_v2_config_associates_directories_with_base_url(self):
        path = self.write_json(
            "v2.json",
            {
                "version": 2,
                "base_url": "http://servidor:8080",
                "connection_mode": "local",
                "setup_completed": True,
                "query_on_startup": False,
                "directories": [{"path": "/library", "kind": "Libro"}],
            },
        )
        loaded = load(path)

        self.assertEqual(
            loaded.directories,
            (DirectoryConfig("/library", "Libro", "http://servidor:8080", False),),
        )
        self.assertEqual(loaded.connection_mode, "local")
        self.assertFalse(loaded.query_on_startup)

    def test_v3_and_v4_configs_keep_per_directory_server(self):
        for version in (3, 4):
            with self.subTest(version=version):
                path = self.write_json(
                    f"v{version}.json",
                    {
                        "version": version,
                        "base_url": "http://servidor:8080",
                        "connection_mode": "remote",
                        "setup_completed": True,
                        "query_on_startup": True,
                        "directories": [
                            {"path": "/library", "kind": "Libro",
                             "server": "http://otro:8080"},
                            {"path": "/mnt/a", "kind": "Serie"},
                        ],
                    },
                )
                loaded = load(path)

                self.assertEqual(
                    loaded.directories,
                    (
                        DirectoryConfig("/library", "Libro", "http://otro:8080", False),
                        DirectoryConfig("/mnt/a", "Serie", "", False),
                    ),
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
                path = self.write_json(
                    "invalid.json",
                    v5_payload([], base_url="http://localhost:8080", **{field: value}),
                )
                with self.assertRaises(ConfigError):
                    load(path)

    def test_rejects_non_object_json(self):
        path = self.dir / "lista.json"
        path.write_text("[1, 2, 3]", encoding="utf-8")

        with self.assertRaises(ConfigError) as caught:
            load(path)
        self.assertIn("objeto", str(caught.exception))

    def test_rejects_unknown_schema_version_without_rewriting(self):
        path = self.write_json(
            "ajeno.json",
            {"version": 7, "base_url": "http://x", "directories": []},
        )

        with self.assertRaises(ConfigError) as caught:
            load(path)
        self.assertIn("desconocida", str(caught.exception))
        self.assertIn("7", str(caught.exception))
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["version"], 7)

    def test_corrupt_field_is_rejected_on_read(self):
        path = self.write_json("campo.json", v5_payload([], base_url=123))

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

    def test_invalid_config_does_not_overwrite_existing_file(self):
        path = self.dir / "existente.json"
        save(config("http://valida"), path)
        original = path.read_text(encoding="utf-8")

        with self.assertRaises(ConfigError):
            save(config(directories=directory("relativa")), path)

        self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_load_strips_whitespace_from_paths(self):
        path = self.write_json(
            "espacios.json",
            v5_payload([{"path": "  /mnt/descargas  ", "kind": "Película",
                         "server": "http://x"}]),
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

    def test_rejects_non_boolean_directory_subfolder(self):
        for value in (1, 0, "sí", None, []):
            with self.subTest(value=value):
                bad = config(directories=directory("/mnt/a", "Película", "", value))
                with self.assertRaises(ConfigError) as caught:
                    save(bad, Path(tempfile.mkdtemp()) / "config.json")
                self.assertIn("subcarpeta", str(caught.exception).lower())


class SubfolderPerDirectoryTests(ConfigTempDir):
    """Modelo v6: cada directorio lleva su propia casilla de subcarpeta."""

    def test_defaults_disable_subfolder_per_directory(self):
        entry = DirectoryConfig("/mnt/a", "Película")
        self.assertIs(entry.subfolder, False)
        self.assertIs(AppConfig().directories, ())

    def test_save_v6_writes_subfolder_inside_each_directory_and_no_legacy_list(self):
        path = self.dir / "v6.json"
        saved = AppConfig(
            base_url="http://10.0.4.56:8080",
            directories=(
                DirectoryConfig("/mnt/pelis", "Película", "http://10.0.4.56:8080", True),
                DirectoryConfig("/mnt/series", "Serie", "http://10.0.4.56:8080", False),
            ),
        )
        save(saved, path)
        payload = json.loads(path.read_text(encoding="utf-8"))

        self.assertEqual(payload["version"], 6)
        self.assertEqual(SCHEMA_VERSION, 6)
        self.assertNotIn("subfolders", payload)
        self.assertEqual(
            payload["directories"],
            [
                {"path": "/mnt/pelis", "kind": "Película",
                 "server": "http://10.0.4.56:8080", "subfolder": True},
                {"path": "/mnt/series", "kind": "Serie",
                 "server": "http://10.0.4.56:8080", "subfolder": False},
            ],
        )
        self.assertEqual(load(path), saved)

    def test_legacy_subfolders_field_is_not_persisted(self):
        path = self.dir / "compat.json"
        saved = AppConfig(
            base_url="http://a:8080",
            directories=(DirectoryConfig("/mnt/a", "Serie", "http://a:8080", False),),
            subfolders=(SubfolderConfig("http://a:8080", "Serie", True),),
        )
        save(saved, path)
        payload = json.loads(path.read_text(encoding="utf-8"))

        self.assertNotIn("subfolders", payload)
        self.assertIs(payload["directories"][0]["subfolder"], False)
        self.assertEqual(load(path).subfolders, ())

    def test_v6_load_accepts_missing_subfolder_as_false(self):
        path = self.write_json(
            "v6-sin-campo.json",
            v6_payload([{"path": "/library", "kind": "Libro", "server": "http://x"}]),
        )
        self.assertEqual(
            load(path).directories,
            (DirectoryConfig("/library", "Libro", "http://x", False),),
        )

    def test_v6_rejects_non_boolean_subfolder_without_rewriting(self):
        for value in (1, 0, "true", None, []):
            with self.subTest(value=value):
                path = self.write_json(
                    "v6-invalido.json",
                    v6_payload([{"path": "/library", "kind": "Libro",
                                 "server": "http://x", "subfolder": value}]),
                )
                original = path.read_text(encoding="utf-8")
                with self.assertRaises(ConfigError) as caught:
                    load(path)
                self.assertIn("subcarpeta", str(caught.exception).lower())
                self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_v6_keeps_every_directory_independent(self):
        path = self.write_json(
            "v6-mixto.json",
            v6_payload([
                {"path": "/mnt/pelis", "kind": "Película", "server": "", "subfolder": True},
                {"path": "/mnt/pelis-b", "kind": "Película", "server": "", "subfolder": False},
                {"path": "/mnt/series", "kind": "Serie", "server": "", "subfolder": True},
            ]),
        )
        loaded = load(path)

        self.assertEqual(
            tuple(entry.subfolder for entry in loaded.directories), (True, False, True)
        )

    def test_v6_ignores_a_stray_legacy_subfolders_list(self):
        path = self.write_json(
            "v6-con-lista.json",
            v6_payload(
                [{"path": "/mnt/pelis", "kind": "Película", "server": "", "subfolder": False}],
                subfolders=[{"server": "", "kind": "Película", "enabled": True}],
            ),
        )
        loaded = load(path)

        self.assertEqual(
            loaded.directories, (DirectoryConfig("/mnt/pelis", "Película", "", False),)
        )

    def test_rejects_non_list_directories(self):
        path = self.write_json("directorios.json", v6_payload([]) | {"directories": {}})
        with self.assertRaises(ConfigError) as caught:
            load(path)
        self.assertIn("directories", str(caught.exception))


class ForceStartPreferenceTests(ConfigTempDir):
    """Preferencia ``force_start``: booleana, False por defecto, siempre persistida."""

    def test_defaults_to_false(self):
        self.assertIs(AppConfig().force_start, False)
        self.assertIs(AppConfig.__dataclass_fields__["force_start"].default, False)

    def test_save_writes_force_start_and_round_trips_both_values(self):
        path = self.dir / "force-start.json"
        for value in (False, True):
            with self.subTest(value=value):
                saved = AppConfig(base_url="http://10.0.4.56:8080", force_start=value)
                save(saved, path)
                payload = json.loads(path.read_text(encoding="utf-8"))

                self.assertEqual(payload["version"], 6)
                self.assertIs(payload["force_start"], value)
                self.assertIs(load(path).force_start, value)
                self.assertEqual(load(path), saved)

    def test_previous_schemas_load_with_force_start_disabled_and_unmodified(self):
        for version in (1, 2, 3, 4, 5):
            with self.subTest(version=version):
                path = self.write_json(
                    f"v{version}-sin-force-start.json",
                    {
                        "version": version,
                        "base_url": "http://servidor:8080",
                        "directories": [
                            {"path": "/library", "kind": "Libro",
                             "server": "http://servidor:8080"}
                        ],
                    },
                )
                original = path.read_text(encoding="utf-8")
                loaded = load(path)

                self.assertIs(loaded.force_start, False)
                self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_v6_without_force_start_key_loads_disabled(self):
        path = self.write_json("v6-sin-force-start.json", v6_payload([]))
        self.assertIs(load(path).force_start, False)

    def test_explicit_force_start_is_honoured_in_a_legacy_file(self):
        payload = v5_payload([])
        payload["force_start"] = True
        path = self.write_json("v5-con-force-start.json", payload)

        self.assertIs(load(path).force_start, True)

    def test_migrated_legacy_config_keeps_force_start_when_saved(self):
        payload = v5_payload(
            [{"path": "/library", "kind": "Libro", "server": "http://servidor:8080"}]
        )
        payload["force_start"] = True
        path = self.write_json("v5-force-start-migra.json", payload)

        loaded = load(path)
        save(loaded, path)

        self.assertIs(json.loads(path.read_text(encoding="utf-8"))["force_start"], True)
        self.assertIs(load(path).force_start, True)

    def test_rejects_non_boolean_force_start_on_load_without_rewriting(self):
        for value in (1, 0, "true", None, []):
            with self.subTest(value=value):
                payload = v6_payload([])
                payload["force_start"] = value
                path = self.write_json("v6-force-invalido.json", payload)
                original = path.read_text(encoding="utf-8")

                with self.assertRaises(ConfigError) as caught:
                    load(path)

                self.assertIn("force_start", str(caught.exception))
                self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_rejects_non_boolean_force_start_on_save(self):
        for value in (1, 0, "sí", None):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError) as caught:
                    save(
                        AppConfig(force_start=value),
                        Path(tempfile.mkdtemp()) / "config.json",
                    )
                self.assertIn("force_start", str(caught.exception))

    def test_unknown_version_with_force_start_is_rejected_without_rewriting(self):
        path = self.write_json(
            "v7-force-start.json",
            {"version": 7, "base_url": "http://x", "force_start": True},
        )
        original = path.read_text(encoding="utf-8")

        with self.assertRaises(ConfigError):
            load(path)

        self.assertEqual(path.read_text(encoding="utf-8"), original)


class V5MigrationTests(ConfigTempDir):
    """v5 migra la lista (servidor, tipo) a la casilla de cada directorio."""

    def migrate(self, directories, subfolders=None, **extra):
        path = self.write_json("v5.json", v5_payload(directories, subfolders, **extra))
        original = path.read_text(encoding="utf-8")
        loaded = load(path)
        self.assertEqual(path.read_text(encoding="utf-8"), original)
        return path, loaded

    def test_exact_server_and_kind_pair_sets_the_directory_flag(self):
        _, loaded = self.migrate(
            [
                {"path": "/mnt/pelis", "kind": "Película", "server": "http://a:8080"},
                {"path": "/mnt/series", "kind": "Serie", "server": "http://a:8080"},
                {"path": "/mnt/libros", "kind": "Libro", "server": "http://a:8080"},
            ],
            [
                {"server": "http://a:8080", "kind": "Película", "enabled": True},
                {"server": "http://a:8080", "kind": "Serie", "enabled": False},
            ],
        )
        self.assertEqual(
            loaded.directories,
            (
                DirectoryConfig("/mnt/pelis", "Película", "http://a:8080", True),
                DirectoryConfig("/mnt/series", "Serie", "http://a:8080", False),
                DirectoryConfig("/mnt/libros", "Libro", "http://a:8080", False),
            ),
        )

    def test_sin_determinar_entry_only_matches_its_own_directory(self):
        _, loaded = self.migrate(
            [
                {"path": "/mnt/pelis", "kind": "Película", "server": "http://a:8080"},
                {"path": "/mnt/mixto", "kind": "Sin determinar", "server": "http://a:8080"},
                {"path": "/mnt/otros", "kind": "Otros", "server": "http://a:8080"},
            ],
            [{"server": "http://a:8080", "kind": "Sin determinar", "enabled": True}],
        )
        self.assertEqual(
            tuple(entry.subfolder for entry in loaded.directories), (False, True, False)
        )

    def test_sin_determinar_entry_is_not_a_fallback_for_missing_pairs(self):
        _, loaded = self.migrate(
            [
                {"path": "/mnt/pelis", "kind": "Película", "server": "http://a:8080"},
                {"path": "/mnt/series", "kind": "Serie", "server": "http://a:8080"},
            ],
            [
                {"server": "http://a:8080", "kind": "Sin determinar", "enabled": True},
                {"server": "http://a:8080", "kind": "Serie", "enabled": False},
            ],
        )
        self.assertEqual(
            tuple(entry.subfolder for entry in loaded.directories), (False, False)
        )

    def test_entries_from_another_server_are_ignored(self):
        _, loaded = self.migrate(
            [
                {"path": "/mnt/a", "kind": "Libro", "server": "http://a:8080"},
                {"path": "/mnt/b", "kind": "Libro", "server": "http://b:8080"},
                {"path": "/mnt/c", "kind": "Otros", "server": "http://b:8080"},
            ],
            [
                {"server": "http://a:8080", "kind": "Libro", "enabled": True},
                {"server": "http://b:8080", "kind": "Libro", "enabled": False},
            ],
        )
        self.assertEqual(
            tuple(entry.subfolder for entry in loaded.directories), (True, False, False)
        )

    def test_server_trailing_slash_is_normalized_before_matching(self):
        _, loaded = self.migrate(
            [{"path": "/mnt/a", "kind": "Serie", "server": "  http://a:8080/  "}],
            [{"server": "http://a:8080", "kind": "Serie", "enabled": True}],
        )
        self.assertEqual(
            loaded.directories, (DirectoryConfig("/mnt/a", "Serie", "http://a:8080", True),)
        )

    def test_v5_without_subfolders_key_disables_every_directory(self):
        path = self.write_json(
            "v5-sin-lista.json",
            {
                "version": 5,
                "base_url": "http://servidor:8080",
                "directories": [
                    {"path": "/library", "kind": "Libro", "server": "http://servidor:8080"}
                ],
            },
        )
        loaded = load(path)
        self.assertEqual(
            loaded.directories, (DirectoryConfig("/library", "Libro", "http://servidor:8080"),)
        )

    def test_migration_preserves_the_rest_of_the_config(self):
        _, loaded = self.migrate(
            [{"path": "/library", "kind": "Libro", "server": "http://servidor:8080"}],
            [{"server": "http://servidor:8080", "kind": "Libro", "enabled": True}],
        )
        self.assertEqual(loaded.base_url, "http://servidor:8080")
        self.assertEqual(loaded.connection_mode, "remote")
        self.assertTrue(loaded.setup_completed)
        self.assertFalse(loaded.query_on_startup)
        self.assertEqual(loaded.local_url, "http://127.0.0.1:9090")
        self.assertEqual(loaded.remote_url, "http://192.168.0.50:8080")
        self.assertIs(loaded.directories[0].subfolder, True)

    def test_migrated_config_saves_as_v6_without_the_legacy_list(self):
        path, loaded = self.migrate(
            [
                {"path": "/mnt/pelis", "kind": "Película", "server": "http://a:8080"},
                {"path": "/mnt/series", "kind": "Serie", "server": "http://a:8080"},
            ],
            [
                {"server": "http://a:8080", "kind": "Película", "enabled": True},
                {"server": "http://a:8080", "kind": "Serie", "enabled": False},
            ],
        )
        save(loaded, path)
        payload = json.loads(path.read_text(encoding="utf-8"))

        self.assertEqual(payload["version"], 6)
        self.assertNotIn("subfolders", payload)
        self.assertEqual(
            [entry["subfolder"] for entry in payload["directories"]], [True, False]
        )
        self.assertEqual(load(path), loaded)

    def test_rejects_invalid_v5_subfolder_shapes(self):
        for subfolders in (
            "no-lista",
            [1],
            [{"server": "http://a:8080", "kind": "Película", "enabled": "sí"}],
            [{"server": "http://a:8080", "kind": "Música", "enabled": True}],
            [
                {"server": "http://a:8080", "kind": "Serie", "enabled": True},
                {"server": "http://a:8080", "kind": "Serie", "enabled": False},
            ],
        ):
            with self.subTest(subfolders=subfolders):
                path = self.write_json(
                    "v5-invalido.json",
                    v5_payload([], subfolders=subfolders),
                )
                original = path.read_text(encoding="utf-8")
                with self.assertRaises(ConfigError):
                    load(path)
                self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_rejects_unknown_schema_version_beyond_6(self):
        path = self.write_json("futuro.json", {"version": 7})
        with self.assertRaises(ConfigError):
            load(path)


class SubfolderConfigTests(ConfigTempDir):
    """Compatibilidad temporal con la API anterior (la integración la retirará)."""

    def test_defaults_disable_every_kind_for_every_server(self):
        default = AppConfig()
        self.assertEqual(default.subfolders, ())
        self.assertEqual(default.subfolders_for("http://x:8080"), ())
        for kind in DIRECTORY_KINDS:
            with self.subTest(kind=kind):
                self.assertIs(default.subfolder_enabled("http://x:8080", kind), False)
        self.assertIs(default.subfolder_enabled("", DIRECTORY_KINDS[0]), False)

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
        self.assertEqual(AppConfig.__dataclass_fields__["query_on_startup"].default, True)
        self.assertEqual(AppConfig.__dataclass_fields__["force_start"].default, False)
        self.assertEqual(AppConfig.__dataclass_fields__["local_url"].default, "")
        self.assertEqual(AppConfig.__dataclass_fields__["remote_url"].default, "")
        self.assertEqual(AppConfig.__dataclass_fields__["subfolders"].default, ())
        with self.assertRaises(AttributeError):
            config().base_url = "otra"

    def test_force_start_is_a_plain_boolean(self):
        self.assertIs(AppConfig(force_start=True).force_start, True)
        with self.assertRaises(AttributeError):
            AppConfig().force_start = True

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
        self.assertEqual(
            DirectoryConfig("/mnt/a", "Serie", "http://a:8080", True),
            DirectoryConfig(path="/mnt/a", kind="Serie", server="http://a:8080", subfolder=True),
        )


if __name__ == "__main__":
    unittest.main()
