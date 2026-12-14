"""Pruebas del motor de duplicados y de los manifiestos de .torrent.

El motor solo compara metadatos observados: no abre rutas declaradas por un
manifiesto ni comprueba integridad de piezas. Estas pruebas fijan ese contrato.
"""

import hashlib
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from qbt.catalog import LocalRecord
from qbt.duplicates import analyze
from qbt.torrent import (
    TorrentError,
    TorrentIdentity,
    TorrentManifest,
    read_torrent,
    read_torrent_manifest,
)


def bencode(value):
    """Codificador mínimo para construir fixtures, independiente del módulo."""
    if isinstance(value, bytes):
        return str(len(value)).encode() + b":" + value
    if isinstance(value, int) and not isinstance(value, bool):
        return b"i" + str(value).encode() + b"e"
    if isinstance(value, str):
        return bencode(value.encode())
    if isinstance(value, list):
        return b"l" + b"".join(bencode(item) for item in value) + b"e"
    if isinstance(value, dict):
        return b"d" + b"".join(
            bencode(key) + bencode(value[key]) for key in sorted(value)
        ) + b"e"
    raise TypeError(type(value))


def v1_info(name, length=None, files=None, piece=b"\x11" * 20):
    info = {"name": name, "piece length": 16384, "pieces": piece}
    if files is not None:
        info["files"] = [
            {"length": size, "path": [part.encode() for part in path.split("/")]}
            for path, size in files
        ]
    else:
        info["length"] = length
    return info


def v2_info(name, tree, piece=b"\x22" * 32):
    return {
        "name": name,
        "piece length": 16384,
        "meta version": 2,
        "file tree": tree,
    }


def tree_leaf(length):
    return {"": {"length": length, "pieces root": b"\x00" * 32}}


def record(source, v1=None, v2=None, title=None):
    return LocalRecord(
        source=str(source),
        info_hash_v1=v1,
        info_hash_v2=v2,
        kind="Película",
        title=title or Path(str(source)).stem,
        season=None,
        quality=None,
        confidence="alta",
        destination="/destino",
        included=True,
        error="",
        server="http://servidor:8080",
    )


class TorrentManifestTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)

    def write(self, info, name="sample.torrent"):
        path = self.dir / name
        path.write_bytes(b"d4:info" + bencode(info) + b"e")
        return path

    def test_v1_single_file_manifest(self):
        info = v1_info("Pelicula.mkv", length=1234)
        path = self.write(info)

        manifest = read_torrent_manifest(path)

        self.assertEqual(manifest.content_name, "Pelicula.mkv")
        self.assertEqual(manifest.files, (("Pelicula.mkv", 1234),))
        self.assertEqual(manifest.total_size, 1234)
        self.assertEqual(
            manifest.identity.info_hash_v1,
            hashlib.sha1(bencode(info)).hexdigest(),
        )
        self.assertEqual(manifest.identity, read_torrent(path))

    def test_v1_multi_file_manifest_prefixes_content_root(self):
        info = v1_info(
            "Serie",
            files=[
                ("Temporada 1/01.mkv", 10),
                ("leeme.txt", 20),
            ],
        )
        manifest = read_torrent_manifest(self.write(info))

        self.assertEqual(
            manifest.files,
            (("Serie/Temporada 1/01.mkv", 10), ("Serie/leeme.txt", 20)),
        )
        self.assertEqual(manifest.total_size, 30)

    def test_v2_single_file_manifest(self):
        info = v2_info("Pelicula.mkv", {"Pelicula.mkv": tree_leaf(500)})
        manifest = read_torrent_manifest(self.write(info))

        self.assertEqual(manifest.content_name, "Pelicula.mkv")
        self.assertEqual(manifest.files, (("Pelicula.mkv", 500),))
        self.assertIsNone(manifest.identity.info_hash_v1)
        self.assertEqual(
            manifest.identity.info_hash_v2,
            hashlib.sha256(bencode(info)).hexdigest(),
        )

    def test_v2_multi_file_manifest_uses_nested_paths(self):
        tree = {
            "Temporada 1": {"01.mkv": tree_leaf(10)},
            "leeme.txt": tree_leaf(20),
        }
        info = v2_info("Serie", tree)
        manifest = read_torrent_manifest(self.write(info))

        self.assertEqual(
            manifest.files,
            (("Serie/Temporada 1/01.mkv", 10), ("Serie/leeme.txt", 20)),
        )
        self.assertEqual(manifest.total_size, 30)

    def test_hybrid_uses_v1_layout_for_the_manifest(self):
        info = v2_info("Pelicula.mkv", {"Pelicula.mkv": tree_leaf(1234)})
        info["pieces"] = b"\x33" * 20
        info["length"] = 1234

        manifest = read_torrent_manifest(self.write(info))

        self.assertEqual(manifest.files, (("Pelicula.mkv", 1234),))
        self.assertIsNotNone(manifest.identity.info_hash_v1)
        self.assertIsNotNone(manifest.identity.info_hash_v2)

    def test_manifest_rejects_oversized_document(self):
        padding = b"x" * (8 * 1024 * 1024)
        path = self.dir / "grande.torrent"
        path.write_bytes(
            b"d4:junk" + str(len(padding)).encode() + b":" + padding
            + b"4:info" + bencode(v1_info("x", length=1)) + b"e"
        )

        with self.assertRaises(TorrentError) as caught:
            read_torrent_manifest(path)

        self.assertIn("límite", str(caught.exception))


class DuplicateAnalysisTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)

    def write(self, info, name):
        path = self.dir / name
        path.write_bytes(b"d4:info" + bencode(info) + b"e")
        return path

    def test_local_records_with_same_complete_identity_are_both_flagged(self):
        first = self.write(v1_info("A.mkv", length=100), "a.torrent")
        second = self.write(v1_info("A.mkv", length=100), "b.torrent")
        first_record = record(first, *self._hashes(first))
        second_record = record(second, *self._hashes(second))

        result = analyze([first_record, second_record], None, None)

        self.assertEqual(set(result), {str(first), str(second)})
        self.assertIn("identidad completa", result[str(first)])
        self.assertIn(str(second), result[str(first)])
        self.assertIn(str(first), result[str(second)])
        self.assertIn("no comprobado en el servidor remoto", result[str(first)])
        self.assertIn("no comprobado en el índice de archivos", result[str(first)])

    def test_v1_only_and_hybrid_records_with_shared_v1_are_compatible(self):
        first = record("/fuera/a.torrent", v1="a" * 40)
        second = record("/fuera/b.torrent", v1="a" * 40, v2="b" * 64)

        result = analyze([first, second], None, None)

        self.assertIn(str(first.source), result)
        self.assertIn(str(second.source), result)

    def test_records_with_conflicting_v2_are_not_duplicates(self):
        first = record("/fuera/a.torrent", v1="a" * 40, v2="b" * 64)
        second = record("/fuera/b.torrent", v1="a" * 40, v2="c" * 64)

        result = analyze([first, second], None, None)

        self.assertEqual(result, {})

    def test_records_with_conflicting_v1_and_same_v2_are_not_duplicates(self):
        first = record("/fuera/a.torrent", v1="a" * 40, v2="b" * 64)
        second = record("/fuera/b.torrent", v1="c" * 40, v2="b" * 64)

        self.assertEqual(analyze([first, second], None, None), {})

    def test_v2_only_and_hybrid_with_shared_v2_are_compatible(self):
        first = record("/fuera/a.torrent", v2="b" * 64)
        second = record("/fuera/b.torrent", v1="a" * 40, v2="b" * 64)

        result = analyze([first, second], None, None)

        self.assertIn(str(first.source), result)
        self.assertIn(str(second.source), result)

    def test_remote_identity_and_example_path(self):
        local = record("/fuera/a.torrent", v1="a" * 40)
        torrents = [{
            "name": "A.mkv",
            "info_hash_v1": "a" * 40,
            "save_path": "/downloads",
        }]

        result = analyze([local], torrents, None)

        message = result[str(local.source)]
        self.assertIn("identidad completa", message)
        self.assertIn("servidor remoto", message)
        self.assertIn("«A.mkv»", message)
        self.assertIn("/downloads/A.mkv", message)

    def test_remote_content_path_is_preferred_as_example(self):
        local = record("/fuera/a.torrent", v1="a" * 40)
        torrents = [{
            "name": "A.mkv",
            "info_hash_v1": "a" * 40,
            "save_path": "/downloads",
            "content_path": "/datos/A.mkv",
        }]

        message = analyze([local], torrents, None)[str(local.source)]

        self.assertIn("/datos/A.mkv", message)

    def test_generic_remote_hash_of_forty_characters_is_accepted_as_v1(self):
        local = record("/fuera/a.torrent", v1="a" * 40)
        torrents = [{"name": "A.mkv", "hash": "a" * 40, "save_path": "/dl"}]

        result = analyze([local], torrents, None)

        self.assertIn(str(local.source), result)

    def test_same_name_and_total_size_between_local_records(self):
        single = self.write(v1_info("Paquete", length=100), "uno.torrent")
        multi = self.write(
            v1_info("Paquete", files=[("a.mkv", 60), ("b.mkv", 40)]),
            "dos.torrent",
        )
        first = record(single, *self._hashes(single))
        second = record(multi, *self._hashes(multi))

        message = analyze([first, second], None, None)[str(single)]

        self.assertIn("nombre y tamaño", message)
        self.assertIn("registro local", message)
        self.assertIn(str(multi), message)

    def test_same_name_and_size_against_remote_torrent(self):
        local_path = self.write(v1_info("Paquete", length=100), "uno.torrent")
        local = record(local_path, *self._hashes(local_path))
        torrents = [{"name": "Paquete", "size": 100, "save_path": "/dl"}]

        message = analyze([local], torrents, None)[str(local_path)]

        self.assertIn("nombre y tamaño", message)
        self.assertIn("torrent remoto", message)
        self.assertIn("«Paquete»", message)

    def test_identical_manifest_between_local_records(self):
        first_path = self.write(
            v1_info("Misma", length=100, piece=b"\x01" * 20), "uno.torrent"
        )
        second_path = self.write(
            v1_info("Misma", length=100, piece=b"\x02" * 20), "dos.torrent"
        )
        first = record(first_path, *self._hashes(first_path))
        second = record(second_path, *self._hashes(second_path))

        message = analyze([first, second], None, None)[str(first_path)]

        self.assertIn("manifiesto idéntico", message)
        self.assertIn("registro local", message)
        self.assertIn(str(second_path), message)

    def test_partial_manifest_between_local_records(self):
        first_path = self.write(
            v1_info("Serie", files=[("a.mkv", 10), ("b.mkv", 20)]),
            "uno.torrent",
        )
        second_path = self.write(
            v1_info("Serie", files=[("a.mkv", 10), ("c.mkv", 30)]),
            "dos.torrent",
        )
        first = record(first_path, *self._hashes(first_path))
        second = record(second_path, *self._hashes(second_path))

        message = analyze([first, second], None, None)[str(first_path)]

        self.assertIn("parcial", message)
        self.assertIn("1 de 2", message)
        self.assertIn(str(second_path), message)

    def test_episode_shared_by_differently_named_packs(self):
        path = self.write(v1_info("Pack A", files=[("S01E01.mkv", 10), ("b.mkv", 20)]), "a.torrent")
        local = record(path, *self._hashes(path))
        remote = {"name": "Pack B", "files": [{"name": "Pack B/S01E01.mkv", "size": 10}]}
        self.assertIn("1 de 2", analyze([local], [remote], []).get(str(path), ""))

    def test_missing_remote_manifest_without_positive_matches(self):
        path = self.write(v1_info("Libro", length=15), "a.torrent")
        local = record(path, *self._hashes(path))
        result = analyze([local], [{"name": "Otro", "size": 10}], [])
        self.assertIn("no comprobado", result.get(str(path), ""))
        self.assertNotIn("Posible duplicado", result[str(path)])

    def test_identical_remote_manifest_without_matching_identity(self):
        local_path = self.write(
            v1_info("Serie", files=[("a.mkv", 10), ("b.mkv", 20)]),
            "uno.torrent",
        )
        local = record(local_path, *self._hashes(local_path))
        torrents = [{
            "name": "Serie",
            "info_hash_v1": "f" * 40,
            "save_path": "/dl",
            "files": [
                {"name": "Serie/a.mkv", "size": 10},
                {"name": "Serie/b.mkv", "size": 20},
            ],
        }]

        message = analyze([local], torrents, None)[str(local_path)]

        self.assertIn("manifiesto idéntico", message)
        self.assertIn("torrent remoto", message)

    def test_remote_manifest_without_root_prefix_is_normalized(self):
        local_path = self.write(
            v1_info("Serie", files=[("a.mkv", 10), ("b.mkv", 20)]),
            "uno.torrent",
        )
        local = record(local_path, *self._hashes(local_path))
        torrents = [{
            "name": "Serie",
            "hash": "f" * 40,
            "save_path": "/dl",
            "files": [
                {"name": "a.mkv", "size": 10},
                {"name": "b.mkv", "size": 20},
            ],
        }]

        message = analyze([local], torrents, None)[str(local_path)]

        self.assertIn("manifiesto idéntico", message)

    def test_partial_remote_manifest(self):
        local_path = self.write(
            v1_info("Serie", files=[("a.mkv", 10), ("b.mkv", 20)]),
            "uno.torrent",
        )
        local = record(local_path, *self._hashes(local_path))
        torrents = [{
            "name": "Serie",
            "hash": "f" * 40,
            "save_path": "/dl",
            "files": [
                {"name": "Serie/a.mkv", "size": 10},
                {"name": "Serie/c.mkv", "size": 30},
            ],
        }]

        message = analyze([local], torrents, None)[str(local_path)]

        self.assertIn("parcial", message)
        self.assertIn("1 de 2", message)

    def test_physical_files_detected_even_without_remote_torrents(self):
        local_path = self.write(v1_info("Pelicula.mkv", length=1000), "uno.torrent")
        local = record(local_path, *self._hashes(local_path))
        entries = [("/downloads/Pelicula.mkv", 1000)]

        message = analyze([local], None, entries)[str(local_path)]

        self.assertIn("índice del servidor", message)
        self.assertIn("/downloads/Pelicula.mkv", message)
        self.assertIn("no comprobado en el servidor remoto", message)

    def test_physical_windows_path_matches_by_suffix(self):
        local_path = self.write(
            v1_info("Serie", files=[("Temporada 1/01.mkv", 10)]),
            "uno.torrent",
        )
        local = record(local_path, *self._hashes(local_path))
        entries = [(r"C:\Descargas\Serie\Temporada 1\01.mkv", 10)]

        message = analyze([local], None, entries)[str(local_path)]

        self.assertIn("índice del servidor", message)

    def test_partial_physical_files_are_reported_as_partial(self):
        local_path = self.write(
            v1_info("Serie", files=[("a.mkv", 10), ("b.mkv", 20)]),
            "uno.torrent",
        )
        local = record(local_path, *self._hashes(local_path))
        entries = [("/downloads/Serie/a.mkv", 10)]

        message = analyze([local], None, entries)[str(local_path)]

        self.assertIn("parte de los archivos", message)
        self.assertIn("1 de 2", message)

    def test_moving_windows_file_does_not_invalidate_its_siblings(self):
        path = self.write(v1_info("demo.iso", length=10), "a.torrent")
        local = record(path, *self._hashes(path))
        remote = {"state": "moving", "save_path": r"D:\Media", "name": "alias",
                  "files": [{"name": "demo.iso", "size": 10}]}
        locations = {}
        entries = [(r"d:\media\demo.iso", 10), (r"D:\Media\otra\demo.iso", 10)]
        analyze([local], [remote], entries, locations=locations)
        self.assertEqual(locations[str(path)], {r"D:\Media\otra"})

    def test_moving_content_warns_but_only_independent_copy_can_propose(self):
        path = self.write(v1_info("Serie", files=[("ep01.mkv", 10)]), "a.torrent")
        local = record(path, *self._hashes(path))
        remote = {"hash": "f" * 40, "state": "moving", "content_path": "/media/Serie"}
        locations = {}
        entries = [("/media/Serie/ep01.mkv", 10)]
        notes = analyze([local], [remote], entries, locations=locations)
        self.assertIn("/media/Serie/ep01.mkv", notes[str(path)])
        self.assertEqual(locations[str(path)], set())
        entries.append(("/media/copia/Serie/ep01.mkv", 10))
        analyze([local], [remote], entries, locations=locations)
        self.assertEqual(locations[str(path)], {"/media/copia"})

    def test_files_in_renamed_folder_warn_without_suggesting_wrong_root(self):
        path = self.write(v1_info("Season", files=[("ep01.mkv", 10), ("ep02.mkv", 20)]), "a.torrent")
        local = record(path, *self._hashes(path))
        locations = {}
        notes = analyze([local], [], [("/media/otra/ep01.mkv", 10)], locations=locations)
        self.assertIn("/media/otra/ep01.mkv", notes.get(str(path), ""))
        self.assertFalse(locations[str(path)])

    def test_save_path_strips_manifest_root_and_requires_all_files_in_one_place(self):
        path = self.write(v1_info("Serie", files=[("ep01.mkv", 10), ("ep02.mkv", 20)]), "a.torrent")
        local = record(path, *self._hashes(path))
        locations = {}
        entries = [("/media/Serie/ep01.mkv", 10), ("/otro/Serie/ep02.mkv", 20)]
        analyze([local], [], entries, locations=locations)
        self.assertFalse(locations[str(path)])
        entries.append(("/media/Serie/ep02.mkv", 20))
        analyze([local], [], entries, locations=locations)
        self.assertEqual(locations[str(path)], {"/media"})

    def test_physical_file_with_different_size_is_not_a_match(self):
        local_path = self.write(v1_info("Pelicula.mkv", length=1000), "uno.torrent")
        local = record(local_path, *self._hashes(local_path))

        result = analyze([local], None, [("/downloads/Pelicula.mkv", 999)])

        self.assertEqual(result, {})

    def test_physical_file_with_unknown_size_is_marked_unchecked(self):
        local_path = self.write(v1_info("Pelicula.mkv", length=1000), "uno.torrent")
        local = record(local_path, *self._hashes(local_path))

        message = analyze([local], None, [("/downloads/Pelicula.mkv", None)])[
            str(local_path)
        ]

        self.assertIn("índice del servidor", message)
        self.assertIn("tamaño no comprobado", message)

    def test_changed_torrent_identity_is_not_trusted_for_manifests(self):
        # El archivo real corresponde a "Real.mkv", pero el catálogo guarda otra
        # identidad. El manifiesto no debe usarse para afirmar un duplicado.
        actual = self.write(v1_info("Real.mkv", length=100), "real.torrent")
        stale = record(actual, "f" * 40)

        result = analyze([stale], None, [("/downloads/Real.mkv", 100)])

        self.assertEqual(result, {})

    def test_unreadable_source_is_reported_without_losing_identity_match(self):
        broken = record("/fuera/no-existe.torrent", v1="a" * 40)
        other = record("/fuera/otro.torrent", v1="a" * 40)

        message = analyze([broken, other], None, None)[str(broken.source)]

        self.assertIn("identidad completa", message)
        self.assertIn("no comprobado el manifiesto local", message)

    def test_no_matches_returns_empty_mapping_and_stays_linear(self):
        size = 1200
        records = [
            record(f"/fuera/{index}.torrent", v1=f"{index:040x}")
            for index in range(size)
        ]

        def fake_manifest(source):
            index = int(Path(source).stem)
            name = f"Contenido {index}"
            return TorrentManifest(
                identity=TorrentIdentity(f"{index:040x}", None, name),
                content_name=name,
                files=((f"{name}/archivo-{index}.mkv", index),),
                total_size=index,
            )

        with mock.patch(
            "qbt.duplicates.read_torrent_manifest", side_effect=fake_manifest
        ):
            started = time.monotonic()
            result = analyze(records, None, None)
            elapsed = time.monotonic() - started

        self.assertEqual(result, {})
        self.assertLess(elapsed, 2.0)

    def test_conflicting_v2_values_do_not_scan_the_whole_v1_group(self):
        # Todos comparten v1, pero cada v2 es distinto: ninguna pareja es
        # compatible. El índice debe resolverlo sin recorrer el grupo entero.
        size = 1000
        records = [
            record(
                f"/fuera/{index}.torrent",
                v1="a" * 40,
                v2=f"{index:064x}",
            )
            for index in range(size)
        ]

        def fake_manifest(source):
            index = int(Path(source).stem)
            name = f"Contenido {index}"
            return TorrentManifest(
                identity=TorrentIdentity("a" * 40, f"{index:064x}", name),
                content_name=name,
                files=((f"{name}/archivo-{index}.mkv", index),),
                total_size=index,
            )

        with mock.patch(
            "qbt.duplicates.read_torrent_manifest", side_effect=fake_manifest
        ):
            started = time.monotonic()
            result = analyze(records, None, None)
            elapsed = time.monotonic() - started

        self.assertEqual(result, {})
        self.assertLess(elapsed, 2.0)

    def test_mapping_only_contains_records_with_evidence(self):
        lone_path = self.write(v1_info("Sola.mkv", length=10), "sola.torrent")
        lone = record(lone_path, *self._hashes(lone_path))

        self.assertEqual(analyze([lone], [], []), {})

    def test_multiset_overlap_counts_repeated_files(self):
        first_path = self.write(
            v1_info("Serie", files=[("dup.mkv", 10), ("dup.mkv", 10)]),
            "uno.torrent",
        )
        second_path = self.write(
            v1_info("Serie", files=[("dup.mkv", 10), ("otro.mkv", 20)]),
            "dos.torrent",
        )
        first = record(first_path, *self._hashes(first_path))
        second = record(second_path, *self._hashes(second_path))

        message = analyze([first, second], None, None)[str(first_path)]

        self.assertIn("parcial", message)
        self.assertIn("1 de 2", message)

    def test_manifest_paths_are_never_opened(self):
        local_path = self.write(v1_info("Pelicula.mkv", length=1000), "uno.torrent")
        local = record(local_path, *self._hashes(local_path))
        # La ruta del índice coincide con el manifiesto, pero no existe: si el
        # motor intentara abrirla, esta prueba fallaría.
        entries = [(str(self.dir / "Pelicula.mkv"), 1000)]
        opened = []
        real_open = Path.open

        def tracking_open(path_object, *args, **kwargs):
            opened.append(str(path_object))
            return real_open(path_object, *args, **kwargs)

        with mock.patch.object(Path, "open", tracking_open):
            analyze([local], None, entries)

        self.assertEqual(opened, [str(local_path)])

    @staticmethod
    def _hashes(path):
        identity = read_torrent(path)
        return identity.info_hash_v1, identity.info_hash_v2


if __name__ == "__main__":
    unittest.main()
