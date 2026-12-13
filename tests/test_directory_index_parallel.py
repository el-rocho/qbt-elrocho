"""Lecturas paralelas acotadas: mismos datos frescos, límites y cierre seguro."""

import threading
import time
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from typing import cast
from unittest import mock

from qbt.directory_index import IndexLimits, build_directory_index
from qbt.qbittorrent import QBittorrentAuthError, QBittorrentError


class TreeClient:
    def __init__(self, tree):
        self.tree = tree
        self.lock = threading.Lock()
        self.calls = []
        self.active = self.peak = 0
        self.cookie = True
        self.cleared_while_active = None

    def directory_content(self, path, with_metadata=True):
        with self.lock:
            self.calls.append(path)
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            value = self.tree[path]
            if callable(value):
                value = value()
            if isinstance(value, Exception):
                raise value
            return list(value)
        finally:
            with self.lock:
                self.active -= 1

    def clear_session(self):
        with self.lock:
            self.cleared_while_active = self.active
            self.cookie = False


class ParallelDirectoryIndexTests(unittest.TestCase):
    def test_parallel_results_match_serial_with_limits_errors_and_unsafe_names(self):
        tree = {
            "/r": [{"name": "A", "type": "dir"}, {"name": "B", "type": "dir"},
                   {"name": "bad/name", "type": "dir"}],
            "/r/A": [{"name": "C", "type": "dir"}, {"name": "a.mkv", "type": "file", "size": 1}],
            "/r/A/C": [{"name": "z.mkv", "type": "file", "size": 2}],
            "/r/B": QBittorrentError("HTTP 500", 500),
            "D:\\media": [{"name": "Film.mkv", "type": "file", "size": 3}],
        }
        roots = ["/r", "/r/", "D:\\media", "D:\\MEDIA"]
        for limits in (IndexLimits(), IndexLimits(max_depth=1),
                       IndexLimits(max_entries=4), IndexLimits(max_directories=2)):
            with self.subTest(limits=limits):
                serial = build_directory_index(TreeClient(tree), roots, limits=limits)
                for workers in (2, 8):
                    client = TreeClient(tree)
                    parallel = build_directory_index(client, roots, limits=limits, max_workers=workers)
                    self.assertEqual(replace(serial, elapsed_seconds=0), replace(parallel, elapsed_seconds=0))
                    self.assertEqual(len(client.calls), len(set(client.calls)))
                    self.assertEqual(client.active, 0)

    def test_only_a_bounded_window_is_submitted_for_a_wide_tree(self):
        release = threading.Event()
        root_done = threading.Event()
        submitted = []
        windows = []

        def leaf():
            if not release.wait(2):
                raise AssertionError("El coordinador no recogió las lecturas")
            return []

        tree = {"/r": [{"name": str(i), "type": "dir"} for i in range(64)]}
        tree.update({f"/r/{i}": leaf for i in range(64)})
        client = TreeClient(tree)
        original_submit, original_result = ThreadPoolExecutor.submit, Future.result

        def submit(pool, operation, path):
            submitted.append(path)
            return original_submit(pool, operation, path)

        def result(future, *args, **kwargs):
            if root_done.is_set() and not release.is_set():
                windows.append(len(submitted) - 1)
                release.set()
            return original_result(future, *args, **kwargs)

        with mock.patch.object(ThreadPoolExecutor, "submit", submit), mock.patch.object(Future, "result", result):
            index = build_directory_index(
                client, ["/r"], max_workers=8, on_progress=lambda *_: root_done.set(),
            )
        self.assertEqual(windows, [8])
        self.assertLessEqual(client.peak, 8)
        self.assertCountEqual(client.calls, tree)
        self.assertTrue(index.complete)
        self.assertEqual(client.active, 0)

    def test_directory_reservations_cannot_exceed_the_limit(self):
        client = TreeClient({f"/r-{i}": [] for i in range(16)})
        index = build_directory_index(
            client, client.tree, max_workers=8, limits=IndexLimits(max_directories=3),
        )
        self.assertEqual(len(client.calls), 3)
        self.assertEqual(index.directories_read, 3)
        self.assertFalse(index.complete)
        self.assertIn("límite de 3 carpetas", index.incomplete_reasons)
        self.assertEqual(client.active, 0)

    def test_cancellation_waits_for_inflight_reads_without_dispatching_more(self):
        started = threading.Event()
        cancel = threading.Event()
        finished = threading.Event()

        def first():
            if not started.wait(2):
                raise AssertionError("No arrancó la petición paralela")
            return []

        def late():
            started.set()
            if not cancel.wait(2):
                raise AssertionError("No llegó la cancelación")
            time.sleep(.02)
            finished.set()
            return []

        client = TreeClient({"/first": first, "/late": late, "/never": []})
        index = build_directory_index(
            client, client.tree, max_workers=2, is_cancelled=cancel.is_set,
            on_progress=lambda *_: cancel.set(),
        )
        self.assertTrue(index.cancelled)
        self.assertFalse(index.complete)
        self.assertTrue(finished.is_set())
        self.assertCountEqual(client.calls, ["/first", "/late"])
        self.assertEqual(client.active, 0)

    def test_invalid_worker_counts_are_rejected_before_io(self):
        client = TreeClient({"/r": []})
        for workers in (False, None, 0, -1, 9, "8", 1.5):
            with self.subTest(workers=workers), self.assertRaises(ValueError):
                build_directory_index(client, ["/r"], max_workers=cast(int, workers))
        self.assertEqual(client.calls, [])

    def test_raw_auth_status_and_statusless_auth_errors_both_abort(self):
        for error in (QBittorrentError("denied", 403), QBittorrentAuthError("denied")):
            with self.subTest(error=type(error)):
                client = TreeClient({"/r": error})
                with self.assertRaises(type(error)) as raised:
                    build_directory_index(client, ["/r"], max_workers=8)
                self.assertEqual(raised.exception.status_code, error.status_code)
                self.assertIn("/r", str(raised.exception))
                self.assertFalse(client.cookie)
                self.assertEqual(client.cleared_while_active, 0)

    def test_time_budget_is_checked_before_each_parallel_submission(self):
        from concurrent.futures import ThreadPoolExecutor
        from qbt.directory_index import IndexLimits

        started = threading.Event()
        tree: dict[str, object] = {f"/root-{i}": [] for i in range(8)}

        def first():
            started.set()
            return []

        tree["/root-0"] = first
        client = TreeClient(tree)
        submit = ThreadPoolExecutor.submit

        def submit_and_wait(pool, *args, **kwargs):
            future = submit(pool, *args, **kwargs)
            if not started.wait(2):
                raise AssertionError("No arrancó la primera lectura")
            return future

        ticks = iter((0., 0., 0., 70.))
        with mock.patch.object(ThreadPoolExecutor, "submit", submit_and_wait):
            index = build_directory_index(
                client, tree, max_workers=8, limits=IndexLimits(max_seconds=60),
                clock=lambda: next(ticks, 70.),
            )
        self.assertEqual(client.calls, ["/root-0"])
        self.assertFalse(index.complete)
        self.assertIn("límite de tiempo (60 s)", index.incomplete_reasons)
        self.assertEqual(client.active, 0)

    def test_auth_failure_during_shutdown_is_not_hidden_by_an_entry_limit(self):
        started = threading.Event()
        release = threading.Event()

        def full():
            if not started.wait(2):
                raise AssertionError("No arrancó la petición paralela")
            return [{"name": str(i), "type": "file", "size": 1} for i in range(3)]

        def denied():
            started.set()
            if not release.wait(2):
                raise AssertionError("No se alcanzó el límite de entradas")
            raise QBittorrentError("acceso rechazado", 401)

        from qbt.directory_index import IndexLimits
        client = TreeClient({"/full": full, "/denied": denied})
        with self.assertRaises(QBittorrentError) as raised:
            build_directory_index(
                client, client.tree, max_workers=2,
                limits=IndexLimits(max_entries=1), on_progress=lambda *_: release.set(),
            )
        self.assertEqual(str(raised.exception), "/denied: acceso rechazado")
        self.assertEqual(raised.exception.status_code, 401)
        self.assertFalse(client.cookie)
        self.assertEqual(client.cleared_while_active, 0)

    def test_auth_failure_preserves_its_path_and_clears_after_late_responses(self):
        waiting = threading.Event()
        failed = threading.Event()
        client = TreeClient({})

        def late_success():
            if not failed.wait(2):
                raise AssertionError("No llegó la lectura concurrente")
            time.sleep(.02)
            client.cookie = True
            return []

        def denied():
            if not waiting.wait(2):
                raise AssertionError("El coordinador no esperó el resultado")
            failed.set()
            raise QBittorrentAuthError("sesión caducada", 403)

        client.tree = {"/slow": late_success, "/denied": denied, "/never": []}
        original_result = Future.result

        def result(future, *args, **kwargs):
            waiting.set()
            return original_result(future, *args, **kwargs)

        with mock.patch.object(Future, "result", result):
            with self.assertRaises(QBittorrentAuthError) as raised:
                build_directory_index(client, client.tree, max_workers=2)
        self.assertEqual(str(raised.exception), "/denied: sesión caducada")
        self.assertEqual(raised.exception.status_code, 403)
        self.assertCountEqual(client.calls, ["/slow", "/denied"])
        self.assertEqual(client.cleared_while_active, 0)
        self.assertFalse(client.cookie)
        self.assertEqual(client.active, 0)


if __name__ == "__main__":
    unittest.main()
