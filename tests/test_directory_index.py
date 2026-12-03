"""Pruebas del índice recursivo en memoria de carpetas descargadas.

El índice es una segunda fuente de destinos: se construye solo con lecturas de
``getDirectoryContent`` y nunca modifica el servidor. Estas pruebas usan un
cliente falso para verificar los límites, la cancelación cooperativa y la
seguridad de rutas sin red.
"""

import unittest

from qbt.directory_index import (
    DirectoryIndex,
    IndexLimits,
    build_directory_index,
    merge_cached_entries,
    merge_indexes,
)
from qbt.qbittorrent import QBittorrentAuthError, QBittorrentError


class FakeClient:
    """Cliente mínimo: árbol de respuestas y registro exacto de consultas."""

    def __init__(self, tree):
        self.tree = tree
        self.calls = []

    def directory_content(self, path, with_metadata=True, mode="all"):
        self.calls.append(path)
        value = self.tree.get(path, [])
        if isinstance(value, Exception):
            raise value
        return list(value)


def dir_entry(name):
    return {"name": name, "type": "dir"}


def file_entry(name, size=1):
    return {"name": name, "type": "file", "size": size}


class BuildDirectoryIndexTests(unittest.TestCase):
    def test_default_limits_match_the_ui_contract(self):
        limits = IndexLimits()
        self.assertEqual(limits.max_depth, 3)
        self.assertIsNone(limits.max_directories)
        self.assertEqual(limits.max_seconds, 60)

    def test_default_traversal_exceeds_previous_directory_and_time_limits(self):
        client = FakeClient({"/r": [dir_entry(str(i)) for i in range(1100)]})
        index = build_directory_index(client, ["/r"], clock=lambda: len(client.calls) / 20)
        self.assertTrue(index.complete)
        self.assertEqual(index.directories_read, 1101)
        self.assertGreater(index.elapsed_seconds, 30)

    def test_default_budget_stops_between_requests_at_60_seconds(self):
        client = FakeClient({"/r": [dir_entry("A"), dir_entry("B")]})
        def clock():
            return (0, 59, 60)[min(len(client.calls), 2)]
        index = build_directory_index(client, ["/r"], clock=clock)
        self.assertEqual(client.calls, ["/r", "/r/A"])
        self.assertFalse(index.complete)
        self.assertIn("límite de tiempo (60 s)", index.incomplete_reasons)

    def test_final_request_can_finish_after_budget_without_false_partial(self):
        client = FakeClient({"/r": []})
        index = build_directory_index(
            client, ["/r"], clock=lambda: 0.0 if not client.calls else 70.0,
        )
        self.assertTrue(index.complete)
        self.assertEqual(index.elapsed_seconds, 70.0)

    def test_default_depth_reads_three_levels_below_the_root(self):
        client = FakeClient({
            "/r": [dir_entry("A")],
            "/r/A": [dir_entry("B")],
            "/r/A/B": [dir_entry("C")],
            "/r/A/B/C": [dir_entry("D")],
            "/r/A/B/C/D": [file_entry("demasiado.mkv")],
        })
        index = build_directory_index(client, ["/r"])
        self.assertFalse(index.complete)
        self.assertFalse(index.cancelled)
        self.assertEqual(index.failures, ())
        self.assertIn("profundidad", " ".join(index.incomplete_reasons).lower())
        self.assertEqual(client.calls, ["/r", "/r/A", "/r/A/B", "/r/A/B/C"])
        self.assertNotIn("/r/A/B/C/D", index.entries)

    def test_read_failure_keeps_the_real_path_and_error_message(self):
        client = FakeClient({
            "/r": [dir_entry("A")],
            "/r/A": QBittorrentError("HTTP 500: fallo interno", status_code=500),
        })
        index = build_directory_index(client, ["/r"])
        self.assertEqual(index.failed_paths, ("/r/A",))
        self.assertEqual(index.failures, (("/r/A", "HTTP 500: fallo interno"),))

    def test_builds_a_complete_nested_posix_index(self):
        client = FakeClient({
            "/downloads": [dir_entry("Series"), file_entry("suelto.mkv")],
            "/downloads/Series": [dir_entry("Show")],
            "/downloads/Series/Show": [file_entry("S01E01.mkv", 10)],
        })
        index = build_directory_index(
            client, ["/downloads"], server="http://qbt", limits=IndexLimits()
        )
        self.assertTrue(index.complete)
        self.assertFalse(index.cancelled)
        self.assertEqual(index.roots, ("/downloads",))
        self.assertEqual(index.server, "http://qbt")
        self.assertEqual(index.directories_read, 3)
        self.assertEqual(index.entry_count, 4)
        self.assertEqual(index.folder_count, 2)
        self.assertEqual(index.file_count, 2)
        self.assertEqual(client.calls, [
            "/downloads", "/downloads/Series", "/downloads/Series/Show",
        ])
        nested = [entry["name"] for _path, entry in index.entries_under("/downloads")]
        self.assertEqual(nested, ["Series", "suelto.mkv", "Show", "S01E01.mkv"])

    def test_windows_roots_use_windows_separators(self):
        client = FakeClient({
            "D:\\downloads": [dir_entry("Peliculas")],
            "D:\\downloads\\Peliculas": [file_entry("Film.mkv")],
        })
        index = build_directory_index(client, ["D:\\downloads"])
        self.assertTrue(index.complete)
        self.assertEqual(client.calls, ["D:\\downloads", "D:\\downloads\\Peliculas"])
        self.assertEqual(
            list(index.entries_under("D:\\downloads"))[0][0], "D:\\downloads"
        )

    def test_depth_limit_is_partial_and_stops_descending(self):
        client = FakeClient({
            "/r": [dir_entry("A")],
            "/r/A": [dir_entry("B")],
            "/r/A/B": [dir_entry("C")],
        })
        index = build_directory_index(
            client, ["/r"], limits=IndexLimits(max_depth=1)
        )
        self.assertFalse(index.complete)
        self.assertIn("profundidad", " ".join(index.incomplete_reasons).lower())
        self.assertEqual(client.calls, ["/r", "/r/A"])
        self.assertNotIn("/r/A/B", index.entries)

    def test_directory_limit_is_partial(self):
        client = FakeClient({
            "/r": [dir_entry("A"), dir_entry("B")],
            "/r/A": [],
            "/r/B": [],
        })
        index = build_directory_index(
            client, ["/r"], limits=IndexLimits(max_directories=1)
        )
        self.assertFalse(index.complete)
        self.assertIn("carpetas", " ".join(index.incomplete_reasons).lower())
        self.assertEqual(client.calls, ["/r"])
        self.assertEqual(index.directories_read, 1)

    def test_entry_limit_is_partial_and_never_exceeded(self):
        client = FakeClient({
            "/r": [file_entry("a"), file_entry("b"), file_entry("c")],
        })
        index = build_directory_index(
            client, ["/r"], limits=IndexLimits(max_entries=2)
        )
        self.assertFalse(index.complete)
        self.assertIn("entradas", " ".join(index.incomplete_reasons).lower())
        self.assertEqual(index.entry_count, 2)
        self.assertEqual([entry["name"] for _p, entry in index.entries_under("/r")],
                         ["a", "b"])

    def test_cancellation_is_cooperative_and_visible(self):
        client = FakeClient({
            "/r": [dir_entry("A")],
            "/r/A": [dir_entry("B")],
            "/r/A/B": [],
        })

        def cancelled():
            return bool(client.calls)

        index = build_directory_index(
            client, ["/r"], is_cancelled=cancelled, limits=IndexLimits()
        )
        self.assertTrue(index.cancelled)
        self.assertFalse(index.complete)
        self.assertIn("cancelado", " ".join(index.incomplete_reasons).lower())
        self.assertEqual(client.calls, ["/r"])
        self.assertIn("/r", index.entries)
        self.assertNotIn("/r/A", index.entries)

    def test_visited_paths_avoid_reading_duplicate_roots(self):
        client = FakeClient({
            "/r": [dir_entry("A")],
            "/r/A": [file_entry("a.mkv")],
        })
        index = build_directory_index(
            client, ["/r", "/r", "/r/A", "/r/A/"], limits=IndexLimits(max_depth=8)
        )
        self.assertTrue(index.complete)
        self.assertEqual(client.calls, ["/r", "/r/A"])
        self.assertEqual(index.directories_read, 2)

    def test_depth_cap_stops_symlink_like_expansion(self):
        class LoopingClient:
            def __init__(self):
                self.calls = []

            def directory_content(self, path, with_metadata=True, mode="all"):
                self.calls.append(path)
                return [dir_entry("loop")]

        client = LoopingClient()
        index = build_directory_index(
            client, ["/r"], limits=IndexLimits(max_depth=3)
        )
        self.assertFalse(index.complete)
        self.assertIn("profundidad", " ".join(index.incomplete_reasons).lower())
        self.assertEqual(client.calls, [
            "/r", "/r/loop", "/r/loop/loop", "/r/loop/loop/loop",
        ])

    def test_unsafe_names_are_omitted_and_mark_the_index_partial(self):
        client = FakeClient({
            "/r": [dir_entry(".."), dir_entry("a/b"), dir_entry("C:\\x"),
                   dir_entry("ok")],
            "/r/ok": [],
        })
        index = build_directory_index(client, ["/r"])
        self.assertFalse(index.complete)
        self.assertIn("omitidas", " ".join(index.incomplete_reasons).lower())
        self.assertEqual(len(index.unsafe_names), 3)
        self.assertEqual([entry["name"] for _p, entry in index.entries_under("/r")],
                         ["ok"])
        self.assertEqual(client.calls, ["/r", "/r/ok"])

    def test_read_error_in_one_branch_keeps_other_branches_and_is_partial(self):
        client = FakeClient({
            "/r": [dir_entry("A"), dir_entry("B")],
            "/r/A": QBittorrentError("boom", status_code=500),
            "/r/B": [file_entry("b.mkv")],
        })
        index = build_directory_index(client, ["/r"])
        self.assertFalse(index.complete)
        self.assertIn("/r/A", index.failed_paths)
        self.assertIn("/r/B", index.entries)
        self.assertIn("no se pudieron leer", " ".join(index.incomplete_reasons).lower())

    def test_auth_error_aborts_the_whole_index(self):
        client = FakeClient({
            "/r": [dir_entry("A")],
            "/r/A": QBittorrentAuthError("denied", status_code=401),
        })
        with self.assertRaises(QBittorrentAuthError):
            build_directory_index(client, ["/r"])

    def test_auth_error_reports_the_failing_path_without_losing_type_or_status(self):
        client = FakeClient({
            "/r": [dir_entry("A")],
            "/r/A": QBittorrentAuthError("denied", status_code=401),
        })
        with self.assertRaises(QBittorrentAuthError) as raised:
            build_directory_index(client, ["/r"])
        self.assertEqual(raised.exception.status_code, 401)
        self.assertIn("/r/A", str(raised.exception))
        self.assertIn("denied", str(raised.exception))

    def test_forbidden_error_reports_the_failing_path_without_losing_type(self):
        client = FakeClient({
            "/r": [dir_entry("A")],
            "/r/A": QBittorrentError("prohibido", status_code=403),
        })
        with self.assertRaises(QBittorrentError) as raised:
            build_directory_index(client, ["/r"])
        self.assertIs(type(raised.exception), QBittorrentError)
        self.assertEqual(raised.exception.status_code, 403)
        self.assertIn("/r/A", str(raised.exception))

    def test_auth_error_without_status_aborts_the_whole_index(self):
        client = FakeClient({
            "/r": [dir_entry("A")],
            "/r/A": QBittorrentAuthError("denied"),  # sin status_code
        })
        with self.assertRaises(QBittorrentAuthError):
            build_directory_index(client, ["/r"])

    def test_each_build_reads_the_root_fresh(self):
        client = FakeClient({
            "/r": [dir_entry("A")],
            "/r/A": [file_entry("a.mkv")],
        })
        first = build_directory_index(client, ["/r"])
        second = build_directory_index(client, ["/r"])
        self.assertTrue(first.complete)
        self.assertTrue(second.complete)
        # Nada de reutilizar un listado previo: cada pasada consulta el servidor.
        self.assertEqual(client.calls, ["/r", "/r/A", "/r", "/r/A"])

    def test_time_budget_is_checked_between_requests(self):
        client = FakeClient({
            "/r": [dir_entry("A")],
            "/r/A": [dir_entry("B")],
            "/r/A/B": [dir_entry("C")],
        })
        ticks = iter(range(0, 1000, 10))

        index = build_directory_index(
            client, ["/r"], limits=IndexLimits(max_seconds=25),
            clock=lambda: float(next(ticks)),
        )
        self.assertFalse(index.complete)
        self.assertIn("tiempo", " ".join(index.incomplete_reasons).lower())
        # 0 s (inicio), 10 s raíz, 20 s A y 30 s corta antes de pedir B: el
        # presupuesto nunca interrumpe una petición ya iniciada.
        self.assertEqual(client.calls, ["/r", "/r/A"])
        self.assertEqual(index.directories_read, 2)

    def test_merge_preserves_previous_entries_not_reread_by_a_partial_pass(self):
        previous = build_directory_index(
            FakeClient({
                "/r": [dir_entry("A")],
                "/r/A": [file_entry("a.mkv")],
            }),
            ["/r"], server="http://qbt",
        )
        self.assertTrue(previous.complete)
        latest = build_directory_index(
            FakeClient({
                "/r": [dir_entry("A"), dir_entry("B")],
                "/r/A": [file_entry("a.mkv")],
                "/r/B": [file_entry("b.mkv")],
            }),
            ["/r"], server="http://qbt",
            limits=IndexLimits(max_directories=1),
        )
        self.assertFalse(latest.complete)

        merged = merge_indexes(previous, latest)
        self.assertFalse(merged.complete)
        self.assertIn("/r", merged.entries)
        self.assertIn("/r/A", merged.entries)  # conservada del índice anterior
        self.assertNotIn("/r/B", merged.entries)  # no llegó a leerse
        self.assertIn("conservadas del índice anterior",
                      " ".join(merged.incomplete_reasons))
        self.assertEqual(merged.folder_count, 2)
        self.assertEqual(merged.file_count, 1)

    def test_partial_merge_preserves_latest_pass_duration(self):
        previous = build_directory_index(FakeClient({"/r": []}), ["/r"])
        ticks = iter([100.0, 112.3])
        latest = build_directory_index(
            FakeClient({"/r": [dir_entry("A")]}), ["/r"],
            limits=IndexLimits(max_depth=0, max_seconds=None), clock=lambda: next(ticks),
        )
        merged = merge_cached_entries(merge_indexes(previous, latest), {"/r/old": []})
        self.assertAlmostEqual(merged.elapsed_seconds, 12.3)

    def test_merge_cached_entries_keeps_unread_roots_but_stays_partial(self):
        index = build_directory_index(
            FakeClient({"/r": [], "/r2": []}),
            ["/r", "/r2"], limits=IndexLimits(max_directories=1),
        )
        self.assertFalse(index.complete)
        self.assertNotIn("/r2", index.entries)
        cached = {
            "/r": [file_entry("no-debe-usarse.mkv")],
            "/r2": [file_entry("cacheado.mkv")],
            "/fuera": [file_entry("ajeno.mkv")],
        }

        merged = merge_cached_entries(index, cached)

        self.assertFalse(merged.complete)
        self.assertIn("/r2", merged.entries)
        self.assertEqual(merged.entries["/r2"][0]["name"], "cacheado.mkv")
        # La raíz releída manda: el caché no la sobrescribe ni añade rutas fuera.
        self.assertEqual(merged.entries["/r"], ())
        self.assertNotIn("/fuera", merged.entries)
        self.assertIn("caché anterior", " ".join(merged.incomplete_reasons))
        self.assertEqual(merged.file_count, 1)

    def test_merge_keeps_previous_failures_with_their_real_errors(self):
        previous = build_directory_index(
            FakeClient({
                "/r": [dir_entry("A")],
                "/r/A": QBittorrentError("HTTP 500: caído", status_code=500),
            }),
            ["/r"],
        )
        latest = build_directory_index(
            FakeClient({
                "/r": [dir_entry("B")],
                "/r/B": QBittorrentError("HTTP 404: no existe", status_code=404),
            }),
            ["/r"],
        )
        merged = merge_indexes(previous, latest)
        self.assertEqual(merged.failures, (
            ("/r/A", "HTTP 500: caído"),
            ("/r/B", "HTTP 404: no existe"),
        ))

    def test_entries_under_does_not_include_a_sibling_prefix(self):
        index = DirectoryIndex(
            server="", roots=("/r",),
            entries={"/r": (dir_entry("A"),), "/r2": (dir_entry("B"),)},
            complete=True, cancelled=False, incomplete_reasons=(), failed_paths=(),
            directories_read=2, entry_count=2, folder_count=2, file_count=0,
            unsafe_names=(),
        )
        self.assertEqual([entry["name"] for _p, entry in index.entries_under("/r")],
                         ["A"])
        self.assertEqual([entry["name"] for _p, entry in index.entries_under("/r2")],
                         ["B"])

    def test_invalid_entries_from_a_buggy_server_are_skipped(self):
        client = FakeClient({
            "/r": [{"name": "", "type": "dir"}, {"type": "dir"},
                   {"name": "ok", "type": "weird"}, file_entry("fine")],
        })
        index = build_directory_index(client, ["/r"])
        self.assertFalse(index.complete)
        self.assertEqual([entry["name"] for _p, entry in index.entries_under("/r")],
                         ["fine"])
        self.assertIn("no válidas", " ".join(index.incomplete_reasons).lower())

    def test_relative_root_is_rejected(self):
        with self.assertRaises(ValueError):
            build_directory_index(FakeClient({}), ["relative/path"])

    def test_no_roots_is_an_empty_complete_index(self):
        index = build_directory_index(FakeClient({}), [])
        self.assertTrue(index.complete)
        self.assertEqual(index.entry_count, 0)
        self.assertEqual(list(index.entries_under("/r")), [])


if __name__ == "__main__":
    unittest.main()
